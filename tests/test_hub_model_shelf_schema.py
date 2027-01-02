"""The model shelf's hub tables (v1.10.0).

These live in the hub rather than in a vault because what they record is a fact
about the machine: a folder of LoRAs is on this disk. Re-registering the same
folder in every library would be absurd. The only vault-side table is
``adapter_attachment``, which is a different change.

Two rules under test throughout:

1. **Applying the schema twice is a no-op, and a hub that already exists picks
   the tables up on its next open.** That is what lets these land by amending v2
   instead of inventing a v3.
2. **``model`` is what a file is; ``model_file`` is where a copy of it sits.**
   One content table and one location table, for adapters and checkpoints
   alike (integration plan §3). A checkpoint therefore tombstones exactly the
   way an adapter does, which the superseded inline ``checkpoint.local_path``
   could not do.
"""

import re
import sqlite3
import threading
import time

import pytest

from pixlstash.auth import COMFYUI_SCOPE
from pixlstash.hub import dataset_snapshots, training_runs
from pixlstash.hub.db import HubDatabase
from pixlstash.hub.schema import (
    CURRENT_DATA_VERSION,
    CURRENT_SCHEMA_VERSION,
    _V2_MODEL,
    _V2_MODEL_FILE,
    _backfill_base_model_canonical,
    _reidentify_declared_names,
    _reidentify_filename_guesses,
    apply_migrations,
    read_schema_version,
)
from tests.utils import write_safetensors

SHELF_TABLES = (
    "model_folder",
    "model",
    "model_file",
    "adapter_stack",
)

# The shape this replaced. Nothing ever wrote them (the scan is unmerged and no
# released build shipped them), so `_apply_v2` drops rather than migrates.
SUPERSEDED_TABLES = ("adapter", "adapter_file", "checkpoint")


@pytest.fixture
def hub(tmp_path):
    conn = sqlite3.connect(tmp_path / "hub.db")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
    finally:
        conn.close()


def table_names(conn):
    return {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }


def column_names(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def ddl_for(conn, name):
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row[0] if row else None


def add_model(conn, *, file_kind="adapter", sha256="h", **columns):
    """Insert one content row and return its id.

    ``kind`` defaults the way the scanner writes it, an algorithm for an
    adapter and NULL for anything else, so the suite's rows are shaped the way
    real ones are. A helper that left it NULL on an adapter would be the one
    thing that lets a constraint or query regression pass unnoticed.
    """
    columns = {
        "file_kind": file_kind,
        "sha256": sha256,
        "kind": "lora" if file_kind == "adapter" else None,
        "provenance": "external",
        **columns,
    }
    placeholders = ", ".join("?" for _ in columns)
    cursor = conn.execute(
        f"INSERT INTO model ({', '.join(columns)}) VALUES ({placeholders})",
        tuple(columns.values()),
    )
    return int(cursor.lastrowid)


def _install_pre_check_model_table(conn):
    """Put back the `model` shape a hub opened on an earlier develop still has.

    Derived from the shipped DDL with the adapter-kind CHECK cut out, so it
    stays the real pre-CHECK shape column for column instead of drifting from
    it. Both tables go, because `model_file`'s foreign key would block the drop.
    """
    ddl = re.sub(
        r",\s*(--[^\n]*\n\s*)*CHECK \(file_kind <> 'adapter' OR kind IS NOT NULL\)",
        "",
        _V2_MODEL,
    )
    assert "kind IS NOT NULL" not in ddl, "the pre-CHECK DDL still carries the CHECK"
    conn.execute("DROP TABLE model_file")
    conn.execute("DROP TABLE model")
    conn.execute(ddl)
    conn.execute(_V2_MODEL_FILE)


def add_folder(conn, path):
    cursor = conn.execute(
        "INSERT INTO model_folder (path, kind, movable) VALUES (?, 'user', 'per_item')",
        (path,),
    )
    return int(cursor.lastrowid)


def add_file(conn, model_id, folder_id, relpath, state="present"):
    conn.execute(
        "INSERT INTO model_file (model_id, model_folder_id, relpath, state) "
        "VALUES (?, ?, ?, ?)",
        (model_id, folder_id, relpath, state),
    )


class TestFreshHub:
    def test_every_shelf_table_is_created(self, hub):
        apply_migrations(hub)
        assert set(SHELF_TABLES) <= table_names(hub)

    def test_the_superseded_tables_are_gone(self, hub):
        apply_migrations(hub)
        assert not (set(SUPERSEDED_TABLES) & table_names(hub))

    def test_the_hub_stays_on_version_two(self, hub):
        # The whole point of amending v2: a build that predates this change has
        # CURRENT_SCHEMA_VERSION = 2 and would refuse a v3 hub outright, locking
        # a user out of downgrading.
        apply_migrations(hub)
        assert read_schema_version(hub) == 2
        assert CURRENT_SCHEMA_VERSION == 2

    @pytest.mark.parametrize("table", ("model_folder", "model", "adapter_stack"))
    def test_ids_never_recycle(self, hub, table):
        # AUTOINCREMENT, per the library.id precedent. Without it SQLite hands a
        # deleted row's id to the next insert, and a recycled id would silently
        # re-point every model_file row at a different folder or model.
        apply_migrations(hub)
        assert "AUTOINCREMENT" in ddl_for(hub, table)

    def test_the_scan_stack_and_hash_queue_indexes_exist(self, hub):
        apply_migrations(hub)
        indexes = {
            row[0]
            for row in hub.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert {
            "ix_model_file_model",
            "ix_model_file_folder",
            "ix_model_stack_member",
            "ix_model_hash_queue",
        } <= indexes

    def test_the_hash_queue_index_is_partial(self, hub):
        # A full index on sha256 would be almost entirely rows the finder never
        # wants: the queue is a handful of rows in a table of thousands.
        apply_migrations(hub)
        sql = hub.execute(
            "SELECT sql FROM sqlite_master WHERE name='ix_model_hash_queue'"
        ).fetchone()[0]
        assert "WHERE sha256 IS NULL" in sql


class TestComfyuiLinkKeysAreNarrowed:
    """#1811: a link key minted before the ComfyUI scope was a full-access
    token. The next open narrows it, and nothing else."""

    def test_only_a_full_access_token_bound_to_an_address_is_narrowed(self, hub):
        apply_migrations(hub)
        hub.execute("INSERT INTO user (id) VALUES (1)")
        hub.execute(
            "INSERT INTO library (uuid, name, path, created_at, attached_at) "
            "VALUES ('example-library', 'Example', '/home/me/library', '2026-10-01', "
            "'2026-10-01')"
        )
        rows = {
            "link": ("ALL", "testclient"),
            "pending link": ("ALL", "pending"),
            "owner": ("ALL", None),
            "share": ("READ", None),
        }
        for description, (scope, bound) in rows.items():
            hub.execute(
                "INSERT INTO usertoken (user_id, library_uuid, token_hash, "
                "description, scope, created_at, bound_address) "
                "VALUES (1, 'example-library', 'example-hash', ?, ?, '2026-10-01', ?)",
                (description, scope, bound),
            )

        hub.commit()

        def scopes():
            return dict(hub.execute("SELECT description, scope FROM usertoken"))

        assert set(scopes().values()) == {"ALL", "READ"}
        apply_migrations(hub)
        assert scopes() == {
            "link": COMFYUI_SCOPE,
            "pending link": COMFYUI_SCOPE,
            "owner": "ALL",
            "share": "READ",
        }


class TestReRunIsSafe:
    def test_applying_twice_changes_nothing(self, hub):
        apply_migrations(hub)
        before = sorted(
            hub.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
        )
        apply_migrations(hub)
        after = sorted(
            hub.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
        )
        assert before == after

    def test_an_existing_v2_hub_gains_the_tables_on_next_open(self, hub):
        """The case that makes amending v2 legitimate.

        A hub created by an earlier build is already at version 2, so the
        migration loop skips every step. It must still end up with the shelf
        tables, which is what the unconditional re-run at the tail of
        apply_migrations is for.
        """
        apply_migrations(hub)
        for table in ("model_file", "model", "model_folder", "adapter_stack"):
            hub.execute(f"DROP TABLE {table}")
        assert read_schema_version(hub) == 2  # still v2, nothing to upgrade
        assert not (set(SHELF_TABLES) & table_names(hub))

        apply_migrations(hub)
        assert set(SHELF_TABLES) <= table_names(hub)

    def test_an_existing_v2_hub_gains_the_workflow_thumbnail_table(self, hub):
        """A hub made before custom workflow thumbnails gets their table on the
        next open, without a version bump, the way the shelf tables did."""
        apply_migrations(hub)
        hub.execute("DROP TABLE workflow_thumbnail")
        assert read_schema_version(hub) == 2
        assert "workflow_thumbnail" not in table_names(hub)

        apply_migrations(hub)
        assert "workflow_thumbnail" in table_names(hub)

    def test_an_existing_v2_hub_gains_the_icon_column_on_next_open(self, hub):
        """The icon verb's column, added the same way and for the same reason.

        A build shipped before it has `CURRENT_SCHEMA_VERSION = 2` and would
        refuse a v3 hub with `HubSchemaTooNewError`, locking that user out of a
        downgrade - so the column amends v2 in place rather than bumping it.
        The rows already in `model` must survive the amend, which is what makes
        this different from the table case above: those could be dropped and
        recreated because nothing had ever written them.
        """
        apply_migrations(hub)
        ddl = hub.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='model'"
        ).fetchone()[0]
        assert "icon_sha256" in ddl

        # Rebuild `model` as the pre-icon build had it, with a row in it.
        hub.execute("DROP TABLE model")
        hub.execute(re.sub(r"\n\s*icon_sha256\s+TEXT,", "", ddl))
        hub.execute(
            "INSERT INTO model (file_kind, kind, sha256, filename, provenance, "
            "created_at) VALUES ('adapter', 'lora', ?, 'keep.safetensors', "
            "'scanned', '2026-08-11T00:00:00Z')",
            ("a" * 64,),
        )
        # Committed explicitly, and the reason is the same pysqlite behaviour the
        # stack detector's UPDATE guard exists for: with `isolation_level=""` a
        # transaction opens on DML, so this INSERT leaves one open while the
        # DROP/CREATE above did not. `apply_migrations` then fails with "cannot
        # start a transaction within a transaction" - which is how this test
        # first failed.
        hub.commit()
        assert "icon_sha256" not in column_names(hub, "model")
        assert read_schema_version(hub) == 2

        apply_migrations(hub)

        assert "icon_sha256" in column_names(hub, "model")
        kept = hub.execute("SELECT filename, icon_sha256 FROM model").fetchone()
        assert kept == ("keep.safetensors", None)
        assert read_schema_version(hub) == 2, "the amend must not bump to v3"

    def test_the_re_run_takes_the_write_lock_before_it_reads_the_schema(self, tmp_path):
        """The tail is the same read-then-ALTER logic the versioned path guards.

        A server and a ``pixlstash libraries`` CLI can open the same
        pre-model-shelf v2 hub at once. Under sqlite3's default DEFERRED
        transaction both read "column absent", both ALTER, and the loser raises
        ``OperationalError`` ("duplicate column name") straight out of
        ``HubDatabase.__init__``. ``BEGIN IMMEDIATE`` before the read means the
        loser waits and then sees the column the winner added.

        Deterministic, not timing-hopeful: the competitor holds the write lock
        across the whole re-run and only commits once the re-run is provably
        parked on it.
        """
        hub_path = tmp_path / "hub.db"
        conn = sqlite3.connect(hub_path, timeout=30, check_same_thread=False)
        competitor = sqlite3.connect(hub_path, timeout=30)
        errors: list[Exception] = []
        try:
            apply_migrations(conn)
            conn.commit()
            # Put the hub back in the state a pre-telemetry v2 developer hub is
            # in: still version 2, so the migration loop skips every step and
            # only the tail runs, and missing a column the tail wants to add.
            conn.execute("ALTER TABLE user DROP COLUMN telemetry_consent_prompted")
            conn.commit()
            assert read_schema_version(conn) == 2

            competitor.execute("BEGIN IMMEDIATE")

            def rerun():
                try:
                    apply_migrations(conn)
                except Exception as exc:  # pragma: no cover - asserted below
                    errors.append(exc)

            thread = threading.Thread(target=rerun)
            thread.start()
            # The competitor is the other process winning the race: it adds the
            # very column the parked re-run intends to add.
            time.sleep(0.3)
            competitor.execute(
                "ALTER TABLE user ADD COLUMN telemetry_consent_prompted INTEGER"
            )
            competitor.commit()
            thread.join(timeout=30)

            assert not thread.is_alive(), "the re-run never finished"
            assert not errors, f"the losing re-run raised: {errors}"
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(user)").fetchall()
            }
            assert "telemetry_consent_prompted" in columns
        finally:
            conn.close()
            competitor.close()

    def test_existing_rows_survive_a_re_run(self, hub):
        apply_migrations(hub)
        hub.execute(
            "INSERT INTO model_folder (path, kind, movable) VALUES (?, ?, ?)",
            ("/models/loras", "user", "per_item"),
        )
        hub.commit()
        apply_migrations(hub)
        assert hub.execute("SELECT path FROM model_folder").fetchall() == [
            ("/models/loras",)
        ]

    def test_a_pre_reshape_hub_is_reshaped_on_its_next_open(self, hub):
        """A developer hub opened on an earlier develop still gets the new shape.

        ``CREATE TABLE IF NOT EXISTS`` cannot reshape a table, so without the
        drop guard such a hub would keep the superseded three tables and gain
        the new two, with the scan writing to neither.
        """
        apply_migrations(hub)
        hub.execute("DROP TABLE model_file")
        hub.execute("DROP TABLE model")
        hub.execute("CREATE TABLE adapter (sha256 TEXT)")
        hub.execute("CREATE TABLE adapter_file (relpath TEXT)")
        hub.execute("CREATE TABLE checkpoint (local_path TEXT)")
        hub.commit()

        apply_migrations(hub)

        assert not (set(SUPERSEDED_TABLES) & table_names(hub))
        assert {"model", "model_file"} <= table_names(hub)

    def test_a_hub_with_the_pre_check_model_table_keeps_its_rows(self, hub):
        """The adapter-kind CHECK reaches a populated hub without costing it data.

        SQLite has no ``ALTER TABLE ADD CONSTRAINT``, so the table is rebuilt:
        new shape, copy, drop, rename. The copy is the point: ``model.id`` and
        ``sha256`` come across unchanged, so the shelf is not re-hashed and no
        checkpoint is re-queued at 24 GB to recover a digest the hub had.
        """
        apply_migrations(hub)
        _install_pre_check_model_table(hub)
        folder_id = add_folder(hub, "/models")
        adapter_id = add_model(hub, sha256="abc", kind="lora", display_name="Clem v3")
        checkpoint_id = add_model(hub, file_kind="checkpoint", sha256=None, kind=None)
        add_file(hub, adapter_id, folder_id, "clem.safetensors")
        add_file(hub, checkpoint_id, folder_id, "flux.safetensors")
        hub.commit()

        apply_migrations(hub)

        assert hub.execute(
            "SELECT id, sha256, display_name FROM model ORDER BY id"
        ).fetchall() == [(adapter_id, "abc", "Clem v3"), (checkpoint_id, None, None)]
        assert hub.execute(
            "SELECT model_id, relpath, state FROM model_file ORDER BY relpath"
        ).fetchall() == [
            (adapter_id, "clem.safetensors", "present"),
            (checkpoint_id, "flux.safetensors", "present"),
        ]
        assert hub.execute("SELECT id FROM model_folder").fetchall() == [(folder_id,)]
        assert hub.execute("PRAGMA foreign_key_check").fetchall() == []
        # And the constraint the rebuild was for is now live.
        with pytest.raises(sqlite3.IntegrityError):
            add_model(hub, file_kind="adapter", sha256="new", kind=None)

    def test_the_rebuild_leaves_the_indexes_where_they_belong(self, hub):
        # Dropping `model` takes its indexes with it and the rename carries
        # nothing stale over, so the CREATE INDEX block is what puts them back.
        apply_migrations(hub)
        _install_pre_check_model_table(hub)
        hub.commit()

        apply_migrations(hub)

        indexes = {
            row[0]: (row[1], row[2])
            for row in hub.execute(
                "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert indexes["ix_model_stack_member"][0] == "model"
        assert indexes["ix_model_file_model"][0] == "model_file"
        assert indexes["ix_model_file_folder"][0] == "model_file"
        # The partial hash-queue index in particular: a full one would be almost
        # entirely rows MissingCheckpointHashFinder never wants.
        table, sql = indexes["ix_model_hash_queue"]
        assert table == "model"
        assert "WHERE sha256 IS NULL" in sql

    def test_an_adapter_with_no_kind_stops_the_rebuild_loudly(self, hub):
        # Nothing emits that row. If one exists anyway the copy must fail rather
        # than fall back to dropping the table, which is how the rows would be
        # lost quietly.
        apply_migrations(hub)
        _install_pre_check_model_table(hub)
        folder_id = add_folder(hub, "/models")
        model_id = add_model(hub, sha256="abc", kind=None)
        add_file(hub, model_id, folder_id, "clem.safetensors")
        hub.commit()

        with pytest.raises(sqlite3.IntegrityError):
            apply_migrations(hub)

        assert hub.execute("SELECT id, sha256 FROM model").fetchall() == [
            (model_id, "abc")
        ]
        assert hub.execute("SELECT COUNT(*) FROM model_file").fetchone() == (1,)

    def test_the_drop_guard_is_idempotent_and_loses_nothing_after_the_first_open(
        self, hub
    ):
        """Three consecutive opens; only the first may drop anything.

        The guard keys on ``adapter``, which does not exist after the reshape,
        so it must be false on a fresh hub and false on every re-run. If it
        ever fired again it would take a populated ``model``/``model_file`` pair
        with it - the guard drops tables, and a drop cannot be undone.
        """
        apply_migrations(hub)
        folder_id = add_folder(hub, "/models")
        model_id = add_model(hub, display_name="Clementine v3")
        add_file(hub, model_id, folder_id, "clem.safetensors")
        hub.commit()

        for _ in range(2):
            apply_migrations(hub)
            assert hub.execute("SELECT display_name FROM model").fetchone() == (
                "Clementine v3",
            )
            assert hub.execute("SELECT COUNT(*) FROM model_file").fetchone()[0] == 1
            assert hub.execute("SELECT COUNT(*) FROM model_folder").fetchone()[0] == 1


class TestConstraints:
    def test_a_model_is_identified_by_its_hash(self, hub):
        apply_migrations(hub)
        add_model(hub, sha256="abc")
        with pytest.raises(sqlite3.IntegrityError):
            add_model(hub, sha256="abc", provenance="trained")

    def test_an_adapter_may_not_be_stored_without_a_hash(self, hub):
        # The CHECK keeps `adapter`'s old NOT NULL exactly where it was
        # load-bearing: an adapter is hashed on sight, and its sha256 is the
        # interop identity Civitai lookup and `{sha256}/file` both resolve on.
        apply_migrations(hub)
        with pytest.raises(sqlite3.IntegrityError):
            add_model(hub, file_kind="adapter", sha256=None)

    def test_an_adapter_may_not_be_stored_without_a_kind(self, hub):
        # No producer emits it: AdapterInfo.kind is typed str and
        # detect_adapter_kind returns 'unknown' rather than None on every path.
        # The CHECK is what keeps it that way once something else writes rows.
        apply_migrations(hub)
        with pytest.raises(sqlite3.IntegrityError):
            add_model(hub, file_kind="adapter", kind=None)

    def test_a_checkpoint_needs_no_kind(self, hub):
        # The other direction: `kind` names an adapter algorithm, so demanding
        # one of a checkpoint would be its own bug.
        apply_migrations(hub)
        add_model(hub, file_kind="checkpoint", sha256=None, kind=None)
        assert hub.execute("SELECT kind FROM model").fetchone() == (None,)

    def test_a_checkpoint_may_be_registered_before_it_is_hashed(self, hub):
        # Deliberately different from an adapter: a checkpoint can be many
        # gigabytes and is registered in place long before anything hashes it.
        apply_migrations(hub)
        add_model(hub, file_kind="checkpoint", sha256=None, filename="flux1-dev")
        assert hub.execute("SELECT sha256 FROM model").fetchone() == (None,)

    def test_two_unhashed_checkpoints_do_not_collide(self, hub):
        # SQLite treats NULLs as distinct under UNIQUE, which is what allows a
        # whole folder to be registered before any of it is hashed.
        apply_migrations(hub)
        for name in ("a.safetensors", "b.safetensors"):
            add_model(hub, file_kind="checkpoint", sha256=None, filename=name)
        assert hub.execute("SELECT COUNT(*) FROM model").fetchone()[0] == 2

    def test_one_path_per_folder_is_recorded_once(self, hub):
        apply_migrations(hub)
        hub.execute(
            "INSERT INTO model_folder (path, kind, movable) VALUES (?, ?, ?)",
            ("/models", "user", "per_item"),
        )
        with pytest.raises(sqlite3.IntegrityError):
            hub.execute(
                "INSERT INTO model_folder (path, kind, movable) VALUES (?, ?, ?)",
                ("/models", "managed", "root_only"),
            )

    def test_the_same_file_may_sit_in_two_folders(self, hub):
        # One model, many paths. That is what a copy into a second registered
        # folder is, and what a duplicate after an interrupted move is.
        apply_migrations(hub)
        model_id = add_model(hub)
        for path in ("/a", "/b"):
            add_file(hub, model_id, add_folder(hub, path), "x.safetensors")
        assert hub.execute("SELECT COUNT(*) FROM model_file").fetchone()[0] == 2

    def test_a_location_cannot_name_a_model_that_does_not_exist(self, hub):
        # The FK is what keeps `model_file` from outliving its content row.
        apply_migrations(hub)
        folder_id = add_folder(hub, "/models")
        with pytest.raises(sqlite3.IntegrityError):
            add_file(hub, 9999, folder_id, "ghost.safetensors")


class TestUnknownIsFirstClass:
    """``unknown`` is shown, never promoted, and correctable in one statement."""

    def test_an_unknown_file_stores_as_unknown_and_is_not_an_adapter(self, hub):
        apply_migrations(hub)
        add_model(hub, file_kind="unknown", sha256="u", kind=None)
        add_model(hub, file_kind="adapter", sha256="a", kind="lora")

        assert hub.execute(
            "SELECT file_kind FROM model WHERE sha256 = 'u'"
        ).fetchone() == ("unknown",)
        adapters = hub.execute(
            "SELECT sha256 FROM model WHERE file_kind = 'adapter'"
        ).fetchall()
        assert adapters == [("a",)]

    def test_correcting_an_unknown_to_checkpoint_keeps_its_locations(self, hub):
        # The correction is the point of storing `unknown` rather than guessing.
        # Under the superseded shape it was a cross-table move; here it is one
        # UPDATE and the location rows never move.
        apply_migrations(hub)
        model_id = add_model(hub, file_kind="unknown", sha256="u", kind=None)
        add_file(hub, model_id, add_folder(hub, "/a"), "vae.safetensors")
        add_file(hub, model_id, add_folder(hub, "/b"), "vae.safetensors")
        hub.commit()

        hub.execute(
            "UPDATE model SET file_kind = 'checkpoint' WHERE id = ?", (model_id,)
        )

        assert hub.execute("SELECT file_kind FROM model").fetchall() == [
            ("checkpoint",)
        ]
        assert hub.execute(
            "SELECT COUNT(*) FROM model_file WHERE model_id = ?", (model_id,)
        ).fetchone() == (2,)


class TestBlankRecipeAssetBackfill:
    """Clearing the asset rows that name no model (#1416).

    A shelf loader's widget is blank until Browse is clicked, and the PixlStash
    CLIP loader's second encoder is blank on every SD and SDXL graph. Those
    blanks used to be filed as topology assets, and the rows they left cannot
    be reached by "forget model names not on the shelf": an empty value is not
    a digest, so it is never a model ghost.
    """

    def _asset(self, hub, widget, name):
        # Parents first: an asset row references its recipe, which references
        # its topology.
        hub.execute(
            "INSERT OR IGNORE INTO workflow_topology "
            "(topology_hash, hash_version, node_count, first_seen_at) "
            "VALUES (?, 'v1', 1, '2026-09-01T00:00:00Z')",
            ("t" * 64,),
        )
        hub.execute(
            "INSERT OR IGNORE INTO workflow_recipe (structural_hash, topology_hash, "
            "hash_version, node_count, first_seen_at) "
            "VALUES (?, ?, 'v1', 1, '2026-09-01T00:00:00Z')",
            ("a" * 64, "t" * 64),
        )
        hub.execute(
            "INSERT OR IGNORE INTO workflow_recipe_asset "
            "(structural_hash, widget_name, normalized_filename) VALUES (?, ?, ?)",
            ("a" * 64, widget, name),
        )

    def test_a_blank_asset_row_is_dropped_and_a_named_one_is_kept(self, hub):
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 0")
        self._asset(hub, "clip_sha256_2", "")
        self._asset(hub, "vae_sha256", "")
        self._asset(hub, "ckpt_name", "realvisxl.safetensors")
        self._asset(hub, "vae_sha256", "b" * 64)
        hub.commit()

        apply_migrations(hub)

        assert sorted(
            row[0]
            for row in hub.execute(
                "SELECT normalized_filename FROM workflow_recipe_asset"
            ).fetchall()
        ) == ["b" * 64, "realvisxl.safetensors"]

    def test_it_runs_once_and_does_not_refuse_a_hub_that_has_none(self, hub):
        apply_migrations(hub)
        assert hub.execute("PRAGMA user_version").fetchone()[0] == (
            CURRENT_DATA_VERSION
        )
        # A blank filed AFTER the backfill has run stays: the step is one-shot,
        # and the rule in `workflow_hash` is what stops new ones being written.
        self._asset(hub, "clip_sha256_2", "")
        hub.commit()
        apply_migrations(hub)
        assert (
            hub.execute("SELECT COUNT(*) FROM workflow_recipe_asset").fetchone()[0] == 1
        )


class TestBaseModelCanonicalBackfill:
    """Identifying the rows already on a shelf, from columns alone, once."""

    @staticmethod
    def _identified(conn):
        return {
            row[0]: (row[1], row[2])
            for row in conn.execute(
                "SELECT filename, base_model_canonical, base_model_source FROM model"
            )
        }

    def test_the_columns_arrive_on_an_existing_hub(self, hub):
        apply_migrations(hub)
        assert {"base_model_canonical", "base_model_source"} <= column_names(
            hub, "model"
        )

    def test_it_writes_only_exact_declared_matches_and_is_idempotent(self, hub):
        apply_migrations(hub)
        add_model(
            hub, sha256="a", base_model="SDXL_Base_V1-0", filename="x.safetensors"
        )
        # kohya's own spelling for every SD 1.x LoRA: an exact alias, never a
        # near-typo of an SD 2.x one.
        add_model(hub, sha256="b", base_model="sd_v1", filename="y.safetensors")
        # Guesses are left for the scan, which weighs the header's evidence
        # too: a filename guess stored now would stop the header being read.
        add_model(hub, sha256="c", filename="MyFlux2LoRA.safetensors")
        add_model(hub, sha256="d", filename="ilxl_example_v3.safetensors")
        add_model(hub, sha256="e", base_model="ilustrius", filename="z.safetensors")
        add_model(
            hub,
            sha256="f",
            base_model="flux2",
            filename="w.safetensors",
            base_model_canonical=None,
            base_model_source="user",
        )
        expected = {
            "x.safetensors": ("SDXL 1.0", "declared"),
            "y.safetensors": ("SD 1.5", "declared"),
            "MyFlux2LoRA.safetensors": (None, None),
            "ilxl_example_v3.safetensors": (None, None),
            "z.safetensors": (None, None),
            # A person's answer - here "none of these" - is not re-guessed.
            "w.safetensors": (None, "user"),
        }

        assert _backfill_base_model_canonical(hub) == 2
        assert self._identified(hub) == expected
        assert _backfill_base_model_canonical(hub) == 0
        assert self._identified(hub) == expected

    def test_apply_migrations_runs_it_on_a_data_v2_hub(self, hub):
        apply_migrations(hub)
        add_model(hub, sha256="a", base_model="SDXL", filename="x.safetensors")
        hub.execute("PRAGMA user_version = 2")
        hub.commit()

        apply_migrations(hub)

        assert self._identified(hub) == {"x.safetensors": ("SDXL 1.0", "declared")}


class TestStaleFilenameGuesses:
    """Data step 22: filename answers the token-run matcher reads differently."""

    def test_it_rewrites_only_filename_answers_that_now_differ(self, hub):
        apply_migrations(hub)
        rows = {
            # The #1959 cases: the old single-token answers.
            "qwen_image_edit_2511_bf16.safetensors": ("Qwen-Image", "filename"),
            "pony_v7_mystyle.safetensors": ("Pony Diffusion V6 XL", "filename"),
            # Still what the matcher says: left alone.
            "qwen_image_2512.safetensors": ("Qwen-Image", "filename"),
            "myflux2lora.safetensors": ("FLUX.2", "filename_fuzzy"),
            # Its own name says nothing: answered from kohya's training
            # checkpoint name, which this step cannot see, so left alone.
            "my_style_v2.safetensors": ("SDXL 1.0", "filename_fuzzy"),
            # A person's or a declaration's answer is never re-guessed.
            "pony_v7_user.safetensors": ("Pony Diffusion V6 XL", "user"),
            "pony_v7_declared.safetensors": ("Pony Diffusion V6 XL", "declared"),
        }
        for n, (filename, (canonical, source)) in enumerate(rows.items()):
            add_model(
                hub,
                sha256=str(n),
                filename=filename,
                base_model_canonical=canonical,
                base_model_source=source,
            )
        expected = dict(rows)
        expected["qwen_image_edit_2511_bf16.safetensors"] = (
            "Qwen-Image-Edit",
            "filename",
        )
        expected["pony_v7_mystyle.safetensors"] = ("Pony V7", "filename")

        assert _reidentify_filename_guesses(hub) == 2
        assert TestBaseModelCanonicalBackfill._identified(hub) == expected
        assert _reidentify_filename_guesses(hub) == 0

    def test_apply_migrations_runs_it_on_a_data_v21_hub(self, hub):
        apply_migrations(hub)
        add_model(
            hub,
            filename="pony_diffusion_v7.safetensors",
            base_model_canonical="Pony Diffusion V6 XL",
            base_model_source="filename",
        )
        hub.execute("PRAGMA user_version = 21")
        hub.commit()

        apply_migrations(hub)

        assert TestBaseModelCanonicalBackfill._identified(hub) == {
            "pony_diffusion_v7.safetensors": ("Pony V7", "filename")
        }

    def test_apply_migrations_reads_minimax_h3_image_apart_on_a_data_v25_hub(self, hub):
        """Data step 26: H3 Image's own file was a guess of H3, the video
        model, until it was a base model of its own."""
        apply_migrations(hub)
        for n, filename in enumerate(
            (
                "minimax_h3_image_pruned_int8_convrot.safetensors",
                "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
            )
        ):
            add_model(
                hub,
                sha256=str(n),
                filename=filename,
                base_model_canonical="MiniMax H3",
                base_model_source="filename",
            )
        hub.execute("PRAGMA user_version = 25")
        hub.commit()

        apply_migrations(hub)

        assert TestBaseModelCanonicalBackfill._identified(hub) == {
            "minimax_h3_image_pruned_int8_convrot.safetensors": (
                "MiniMax H3 Image",
                "filename",
            ),
            "minimax_h3_ref2va_pruned_int8_convrot.safetensors": (
                "MiniMax H3",
                "filename",
            ),
        }


class TestComponentRoleBackfill:
    """Re-filing support files that were registered before they had kinds.

    Every row on an existing shelf was classified by tensor markers and a
    parameter count, and neither can see a VAE or a text encoder. The folder
    each file sits in can, and it is already in the hub - so this is a data
    backfill over stored columns, not a rescan.

    It runs exactly once per hub, tracked in ``PRAGMA user_version`` rather than
    in ``schema_version``: the schema steps are re-applied on every open by
    design, and a step that rewrote an owner-correctable value on every restart
    would undo the correction each time.
    """

    def test_a_small_vae_stored_as_unknown_is_refiled(self, hub):
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 0")
        model_id = add_model(hub, file_kind="unknown", sha256="v", kind=None)
        add_file(hub, model_id, add_folder(hub, "/models"), "VAE/sdxl_vae.safetensors")
        hub.commit()

        apply_migrations(hub)

        assert hub.execute(
            "SELECT file_kind FROM model WHERE id = ?", (model_id,)
        ).fetchone() == ("vae",)

    def test_a_large_text_encoder_stored_as_checkpoint_is_refiled(self, hub):
        # The 131 GB case: a T5-class encoder clears the checkpoint threshold,
        # so it was filed as a base model and counted as one.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 0")
        model_id = add_model(hub, file_kind="checkpoint", sha256="t", kind=None)
        add_file(
            hub,
            model_id,
            add_folder(hub, "/models"),
            "TextEncoders/t5xxl_fp16.safetensors",
        )
        hub.commit()

        apply_migrations(hub)

        assert hub.execute(
            "SELECT file_kind FROM model WHERE id = ?", (model_id,)
        ).fetchone() == ("text_encoder",)

    def test_an_adapter_is_never_touched(self, hub):
        # Markers are positive evidence. A LoRA kept beside the VAEs is a
        # misfiled LoRA, and the backfill must not "fix" it into a VAE.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 0")
        model_id = add_model(hub, file_kind="adapter", sha256="a", kind="lora")
        add_file(hub, model_id, add_folder(hub, "/models"), "VAE/mislaid.safetensors")
        hub.commit()

        apply_migrations(hub)

        assert hub.execute(
            "SELECT file_kind FROM model WHERE id = ?", (model_id,)
        ).fetchone() == ("adapter",)

    def test_copies_that_disagree_leave_the_row_alone(self, hub):
        # One copy under `VAE/` and one loose in a mixed folder is not evidence.
        # Resolving it by picking a side would be a guess wearing a fact's face.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 0")
        model_id = add_model(hub, file_kind="unknown", sha256="d", kind=None)
        add_file(hub, model_id, add_folder(hub, "/a"), "VAE/thing.safetensors")
        add_file(hub, model_id, add_folder(hub, "/b"), "Downloads/thing.safetensors")
        hub.commit()

        apply_migrations(hub)

        assert hub.execute(
            "SELECT file_kind FROM model WHERE id = ?", (model_id,)
        ).fetchone() == ("unknown",)

    def test_a_tombstone_cannot_veto_what_the_live_copies_agree_on(self, hub):
        # `model_file` is also the tombstone, so a copy deleted months ago leaves
        # its row behind. Counting that dead path as a dissenting voice would
        # block the re-filing every present copy agrees on.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 0")
        model_id = add_model(hub, file_kind="unknown", sha256="t", kind=None)
        add_file(hub, model_id, add_folder(hub, "/a"), "VAE/thing.safetensors")
        add_file(
            hub,
            model_id,
            add_folder(hub, "/b"),
            "Downloads/thing.safetensors",
            state="missing",
        )
        hub.commit()

        apply_migrations(hub)

        assert hub.execute(
            "SELECT file_kind FROM model WHERE id = ?", (model_id,)
        ).fetchone() == ("vae",)

    def test_present_copies_that_disagree_still_veto(self, hub):
        # Preferring the live copies is not the same as ignoring disagreement:
        # two folders we can currently see, naming different roles, is exactly
        # the case that must be left alone.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 0")
        model_id = add_model(hub, file_kind="unknown", sha256="p", kind=None)
        add_file(hub, model_id, add_folder(hub, "/a"), "VAE/thing.safetensors")
        add_file(hub, model_id, add_folder(hub, "/b"), "Downloads/thing.safetensors")
        hub.commit()

        apply_migrations(hub)

        assert hub.execute(
            "SELECT file_kind FROM model WHERE id = ?", (model_id,)
        ).fetchone() == ("unknown",)

    def test_a_model_with_no_present_copy_is_still_refiled(self, hub):
        # An unplugged drive. This runs once, so skipping it here would leave
        # that drive's support files mislabelled for good.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 0")
        model_id = add_model(hub, file_kind="checkpoint", sha256="o", kind=None)
        add_file(
            hub,
            model_id,
            add_folder(hub, "/detached"),
            "TextEncoders/t5xxl.safetensors",
            state="unreachable",
        )
        hub.commit()

        apply_migrations(hub)

        assert hub.execute(
            "SELECT file_kind FROM model WHERE id = ?", (model_id,)
        ).fetchone() == ("text_encoder",)

    def test_it_runs_once_and_never_undoes_a_correction(self, hub):
        # The reason this is not a schema step. `_apply_v2` re-runs on every
        # open; if this did too, an owner who corrected a row would find it
        # reverted on their next restart, silently, forever.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 0")
        model_id = add_model(hub, file_kind="unknown", sha256="c", kind=None)
        add_file(hub, model_id, add_folder(hub, "/models"), "VAE/odd.safetensors")
        hub.commit()

        apply_migrations(hub)
        assert hub.execute(
            "SELECT file_kind FROM model WHERE id = ?", (model_id,)
        ).fetchone() == ("vae",)

        # The owner disagrees: it is really a checkpoint someone filed oddly.
        hub.execute(
            "UPDATE model SET file_kind = 'checkpoint' WHERE id = ?", (model_id,)
        )
        hub.commit()

        apply_migrations(hub)

        assert hub.execute(
            "SELECT file_kind FROM model WHERE id = ?", (model_id,)
        ).fetchone() == ("checkpoint",)

    def test_a_data_v3_hub_refiles_an_unknown_gguf_in_unet_only(self, hub):
        # #1607: `unet/` and `diffusion_models/` came to name `checkpoint`
        # after the first pass had run. The second pass re-files `unknown`
        # in those folders alone: pass 1 already did `VAE/`, so what is left
        # there - `checkpoint` or `unknown` - is the owner's correction.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 3")
        folder_id = add_folder(hub, "/models")
        gguf = add_model(hub, file_kind="unknown", sha256="g", kind=None)
        add_file(hub, gguf, folder_id, "diffusion_models/flux1-dev-Q4_K_M.gguf")
        corrected = add_model(hub, file_kind="checkpoint", sha256="k", kind=None)
        add_file(hub, corrected, folder_id, "VAE/odd.safetensors")
        owner_unknown = add_model(hub, file_kind="unknown", sha256="u", kind=None)
        add_file(hub, owner_unknown, folder_id, "vae/not_a_vae.safetensors")
        hub.commit()

        apply_migrations(hub)

        kinds = dict(hub.execute("SELECT id, file_kind FROM model").fetchall())
        assert (kinds[gguf], kinds[corrected], kinds[owner_unknown]) == (
            "checkpoint",
            "checkpoint",
            "unknown",
        )
        assert hub.execute("PRAGMA user_version").fetchone()[0] == CURRENT_DATA_VERSION

    def test_a_data_v15_hub_refiles_what_sits_in_controlnet(self, hub):
        # `controlnet/` came to name `controlnet` (data version 16). An SDXL
        # ControlNet cleared the checkpoint threshold and an SD 1.5 one did
        # not; both are ControlNets. A Control-LoRA there carries adapter
        # markers and stays an adapter; a `vae/` the earlier pass left alone
        # stays left alone.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 15")
        folder_id = add_folder(hub, "/models")
        big = add_model(hub, file_kind="checkpoint", sha256="c", kind=None)
        add_file(hub, big, folder_id, "ControlNet/sdxl_canny.safetensors")
        small = add_model(hub, file_kind="unknown", sha256="s", kind=None)
        add_file(hub, small, folder_id, "controlnet/sd15_depth.safetensors")
        control_lora = add_model(hub, file_kind="adapter", sha256="a")
        add_file(hub, control_lora, folder_id, "controlnet/control-lora.safetensors")
        owner_unknown = add_model(hub, file_kind="unknown", sha256="u", kind=None)
        add_file(hub, owner_unknown, folder_id, "vae/not_a_vae.safetensors")
        hub.commit()

        apply_migrations(hub)

        kinds = dict(hub.execute("SELECT id, file_kind FROM model").fetchall())
        assert [kinds[i] for i in (big, small, control_lora, owner_unknown)] == [
            "controlnet",
            "controlnet",
            "adapter",
            "unknown",
        ]
        assert hub.execute("PRAGMA user_version").fetchone()[0] == CURRENT_DATA_VERSION

    def test_a_data_v17_hub_refiles_what_sits_in_upscale_models(self, hub):
        # `upscale_models/` came to name `upscaler` (data version 18). Only a
        # `.safetensors` one was shelved before, as `unknown`; one elsewhere
        # stays as it was.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 17")
        folder_id = add_folder(hub, "/models")
        upscaler = add_model(hub, file_kind="unknown", sha256="x", kind=None)
        add_file(hub, upscaler, folder_id, "upscale_models/4x_dat.safetensors")
        elsewhere = add_model(hub, file_kind="unknown", sha256="y", kind=None)
        add_file(hub, elsewhere, folder_id, "misc/4x_dat_copy.safetensors")
        hub.commit()

        apply_migrations(hub)

        kinds = dict(hub.execute("SELECT id, file_kind FROM model").fetchall())
        assert [kinds[upscaler], kinds[elsewhere]] == ["upscaler", "unknown"]
        assert hub.execute("PRAGMA user_version").fetchone()[0] == CURRENT_DATA_VERSION

    def test_a_data_v16_hub_refiles_a_controlnet_by_its_tensors(self, hub, tmp_path):
        # Data version 17: a ControlNet a launcher filed under
        # `diffusion_models/` was a `checkpoint`, and a scan never rewrites
        # `file_kind`, so it stayed one wherever it was moved. Its header says
        # what it is. A real checkpoint, an adapter, a copy that is gone and a
        # GGUF are left as they are.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 16")
        folder_id = add_folder(hub, str(tmp_path))
        (tmp_path / "DiffusionModels").mkdir()

        def shelved(name, tensor, file_kind="checkpoint", state="present"):
            write_safetensors(
                tmp_path / "DiffusionModels" / name,
                {tensor: {"dtype": "F16", "shape": [1]}},
            )
            model_id = add_model(hub, file_kind=file_kind, sha256=name, kind=None)
            add_file(hub, model_id, folder_id, f"DiffusionModels/{name}", state)
            return model_id

        controlnet = shelved("cn.safetensors", "controlnet_blocks.0.weight")
        unknown = shelved(
            "sd15.safetensors", "control_model.input_hint_block.0.weight", "unknown"
        )
        checkpoint = shelved("ckpt.safetensors", "transformer_blocks.0.attn.weight")
        gone = shelved(
            "gone.safetensors", "controlnet_blocks.0.weight", state="missing"
        )
        gguf = shelved("cn.gguf", "controlnet_blocks.0.weight")
        hub.commit()

        apply_migrations(hub)

        kinds = dict(hub.execute("SELECT id, file_kind FROM model").fetchall())
        assert [kinds[i] for i in (controlnet, unknown, checkpoint, gone, gguf)] == [
            "controlnet",
            "controlnet",
            "checkpoint",
            "checkpoint",
            "checkpoint",
        ]
        assert hub.execute("PRAGMA user_version").fetchone()[0] == CURRENT_DATA_VERSION

    def test_a_data_v18_hub_refiles_a_vae_by_its_tensors(self, hub, tmp_path):
        # Data version 19: a VAE downloaded into a flat folder was `unknown`,
        # so a run never loaded it off the shelf. Its header says what it is.
        # A file with one half of an autoencoder is left as it is, and so is a
        # `checkpoint` one: only a folder or the owner could have said that.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 18")
        folder_id = add_folder(hub, str(tmp_path))

        def shelved(name, tensors, file_kind="unknown"):
            header = {t: {"dtype": "F16", "shape": [1]} for t in tensors}
            write_safetensors(tmp_path / name, header)
            model_id = add_model(hub, file_kind=file_kind, sha256=name, kind=None)
            add_file(hub, model_id, folder_id, name)
            return model_id

        vae = shelved(
            "seedvr2_ema_vae_fp16.safetensors",
            ["encoder.conv_in.weight", "decoder.conv_in.weight"],
        )
        half = shelved("taesd_decoder.safetensors", ["decoder.conv_in.weight"])
        corrected = shelved(
            "owner_says_checkpoint.safetensors",
            ["encoder.conv_in.weight", "decoder.conv_in.weight"],
            "checkpoint",
        )
        hub.commit()

        apply_migrations(hub)

        kinds = dict(hub.execute("SELECT id, file_kind FROM model").fetchall())
        assert [kinds[vae], kinds[half], kinds[corrected]] == [
            "vae",
            "unknown",
            "checkpoint",
        ]
        assert hub.execute("PRAGMA user_version").fetchone()[0] == CURRENT_DATA_VERSION

    def test_a_data_v20_hub_refiles_a_text_encoder_by_its_tensors(self, hub, tmp_path):
        # Data version 21: a T5 downloaded into a flat folder cleared the
        # parameter count and was a `checkpoint`, and a CLIP there `unknown`.
        # Their token tables say what they are. A checkpoint carrying its T5
        # under a prefix is left as it is.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 20")
        folder_id = add_folder(hub, str(tmp_path))

        def shelved(name, table, shape, file_kind):
            header = {table: {"dtype": "F16", "shape": shape}}
            write_safetensors(tmp_path / name, header)
            model_id = add_model(hub, file_kind=file_kind, sha256=name, kind=None)
            add_file(hub, model_id, folder_id, name)
            return model_id

        t5 = shelved(
            "flan-t5-xxl_fp8.safetensors",
            "encoder.embed_tokens.weight",
            [32128, 4096],
            "checkpoint",
        )
        clip = shelved(
            "clip_l.safetensors",
            "text_model.embeddings.token_embedding.weight",
            [49408, 768],
            "unknown",
        )
        qwen = shelved(
            "qwen_2.5_vl_7b.safetensors",
            "model.embed_tokens.weight",
            [152064, 3584],
            "checkpoint",
        )
        sd35 = shelved(
            "sd3.5_large.safetensors",
            "text_encoders.t5xxl.transformer.shared.weight",
            [32128, 4096],
            "checkpoint",
        )
        hub.commit()

        apply_migrations(hub)

        kinds = dict(hub.execute("SELECT id, file_kind FROM model").fetchall())
        assert [kinds[t5], kinds[clip], kinds[qwen], kinds[sd35]] == [
            "text_encoder",
            "text_encoder",
            "text_encoder",
            "checkpoint",
        ]
        assert hub.execute("PRAGMA user_version").fetchone()[0] == CURRENT_DATA_VERSION

    def test_a_data_v22_hub_refiles_a_nested_language_model(self, hub, tmp_path):
        # Data version 23: a vision-language encoder saved whole keeps its
        # token table under `model.language_model.` (#2008), which step 21
        # did not know, so it stayed a `checkpoint`. A checkpoint bundling a
        # language model under a prefix is still left as it is.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 22")
        folder_id = add_folder(hub, str(tmp_path))

        def shelved(name, table):
            header = {table: {"dtype": "I8", "shape": [248320, 4096]}}
            write_safetensors(tmp_path / name, header)
            model_id = add_model(hub, file_kind="checkpoint", sha256=name, kind=None)
            add_file(hub, model_id, folder_id, name)
            return model_id

        qwen = shelved(
            "qwen3.5_9b.safetensors", "model.language_model.embed_tokens.weight"
        )
        bundled = shelved(
            "bundled.safetensors",
            "text_encoders.qwen35.model.language_model.embed_tokens.weight",
        )
        hub.commit()

        apply_migrations(hub)

        kinds = dict(hub.execute("SELECT id, file_kind FROM model").fetchall())
        assert [kinds[qwen], kinds[bundled]] == ["text_encoder", "checkpoint"]
        assert hub.execute("PRAGMA user_version").fetchone()[0] == CURRENT_DATA_VERSION

    def test_a_data_v23_hub_refiles_a_wan_layout_vae(self, hub, tmp_path):
        # Data version 24: Wan's VAE layout, which the Qwen Image VAEs share,
        # names its first convolutions `conv1`, which step 19 did not know,
        # so one downloaded into a flat folder stayed `unknown`. One half of
        # it, and a `checkpoint` the owner set, are left as they are.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 23")
        folder_id = add_folder(hub, str(tmp_path))

        def shelved(name, tensors, file_kind="unknown"):
            header = {t: {"dtype": "BF16", "shape": [1]} for t in tensors}
            write_safetensors(tmp_path / name, header)
            model_id = add_model(hub, file_kind=file_kind, sha256=name, kind=None)
            add_file(hub, model_id, folder_id, name)
            return model_id

        wan = ["encoder.conv1.weight", "decoder.conv1.weight", "conv1.weight"]
        vae = shelved("qwen_image_2.1_vae_bf16.safetensors", wan)
        half = shelved("decoder_only.safetensors", ["decoder.conv1.weight"])
        corrected = shelved("owner_says_checkpoint.safetensors", wan, "checkpoint")
        hub.commit()

        apply_migrations(hub)

        kinds = dict(hub.execute("SELECT id, file_kind FROM model").fetchall())
        assert [kinds[vae], kinds[half], kinds[corrected]] == [
            "vae",
            "unknown",
            "checkpoint",
        ]
        assert hub.execute("PRAGMA user_version").fetchone()[0] == CURRENT_DATA_VERSION

    def test_a_data_v24_hub_refiles_a_transformer_decoder_vae(self, hub, tmp_path):
        # Data version 25: MiniMax H3's video VAE decodes with a transformer,
        # which no layout knew, and its 2.6B parameters filed a flat-folder
        # copy as a `checkpoint`. That layout only: a Wan VAE the owner set to
        # `checkpoint` stays one, and so does one half of the new layout.
        apply_migrations(hub)
        hub.execute("PRAGMA user_version = 24")
        folder_id = add_folder(hub, str(tmp_path))

        def shelved(name, tensors, file_kind="checkpoint"):
            header = {t: {"dtype": "BF16", "shape": [1]} for t in tensors}
            write_safetensors(tmp_path / name, header)
            model_id = add_model(hub, file_kind=file_kind, sha256=name, kind=None)
            add_file(hub, model_id, folder_id, name)
            return model_id

        minimax = ["encoder.conv_in.weight", "decoder.x_embedder.weight"]
        vae = shelved("minimax_h3_video_vae_int8_convrot.safetensors", minimax)
        half = shelved("decoder_only.safetensors", ["decoder.x_embedder.weight"])
        wan = shelved(
            "owner_says_checkpoint.safetensors",
            ["encoder.conv1.weight", "decoder.conv1.weight"],
        )
        hub.commit()

        apply_migrations(hub)

        kinds = dict(hub.execute("SELECT id, file_kind FROM model").fetchall())
        assert [kinds[vae], kinds[half], kinds[wan]] == [
            "vae",
            "checkpoint",
            "checkpoint",
        ]
        assert hub.execute("PRAGMA user_version").fetchone()[0] == CURRENT_DATA_VERSION

    def test_a_fresh_hub_records_the_backfill_as_done(self, hub):
        apply_migrations(hub)

        assert hub.execute("PRAGMA user_version").fetchone()[0] == CURRENT_DATA_VERSION


class TestTombstone:
    """Why folder removal needs no confirmation prompt.

    Removing a folder drops ``model_file`` rows and keeps the ``model`` row, so
    the display name the user typed survives and re-adding the folder re-links.
    Nothing a user authored is destroyed, which is the whole basis for not
    interrupting them with a dialog.
    """

    @pytest.mark.parametrize(
        "file_kind, sha256",
        (
            ("adapter", "h"),
            # The case the superseded shape could not do at all: a checkpoint
            # carried its path inline, so removing the folder either destroyed
            # the row or left it pointing at a folder that was gone.
            ("checkpoint", None),
        ),
    )
    def test_dropping_a_folders_files_keeps_the_model_and_its_curation(
        self, hub, file_kind, sha256
    ):
        apply_migrations(hub)
        model_id = add_model(
            hub, file_kind=file_kind, sha256=sha256, display_name="Clementine v3"
        )
        folder_id = add_folder(hub, "/models")
        add_file(hub, model_id, folder_id, "clem.safetensors")
        hub.commit()

        hub.execute("DELETE FROM model_file WHERE model_folder_id = ?", (folder_id,))
        hub.execute("DELETE FROM model_folder WHERE id = ?", (folder_id,))
        hub.commit()

        assert hub.execute("SELECT display_name FROM model").fetchone() == (
            "Clementine v3",
        )
        assert hub.execute("SELECT COUNT(*) FROM model_file").fetchone()[0] == 0


class TestHandMadeWorkflowSets:
    """#1520: the owner's own sets, keyed by sha256 so a member outlives its row."""

    def _set(self, hub):
        return int(
            hub.execute(
                "INSERT INTO model_workflow_set (created_at, updated_at) "
                "VALUES ('t', 't')"
            ).lastrowid
        )

    def _member(self, hub, set_id, sha256, slot):
        hub.execute(
            "INSERT INTO model_workflow_set_member (set_id, sha256, slot, added_at) "
            "VALUES (?, ?, ?, 't')",
            (set_id, sha256, slot),
        )

    def test_the_tables_arrive_on_an_existing_v2_hub(self, hub):
        apply_migrations(hub)
        hub.execute("DROP TABLE model_workflow_set_member")
        hub.execute("DROP TABLE model_workflow_set_decline")
        hub.execute("DROP TABLE model_workflow_set_seen")
        hub.execute("DROP TABLE model_workflow_set")
        apply_migrations(hub)
        assert {
            "model_workflow_set",
            "model_workflow_set_member",
            "model_workflow_set_decline",
            "model_workflow_set_seen",
        } <= table_names(hub)
        assert "AUTOINCREMENT" in ddl_for(hub, "model_workflow_set")
        assert read_schema_version(hub) == 2

    def test_the_verdict_tables_arrive_and_hold_only_their_vocabulary(self, hub):
        """The owner's set verdicts: re-created on an existing v2 hub, and the
        CHECK keeps PixlStash's words out of the owner's columns."""
        apply_migrations(hub)
        hub.execute("DROP TABLE model_set_verdict")
        hub.execute("DROP TABLE model_set_member_verdict")
        apply_migrations(hub)
        assert {"model_set_verdict", "model_set_member_verdict"} <= table_names(hub)
        assert read_schema_version(hub) == 2
        hub.execute(
            "INSERT INTO model_set_verdict (combo_key, verdict, answered_at) "
            "VALUES ('1,2', 'yes', 't')"
        )
        hub.execute(
            "INSERT INTO model_set_member_verdict "
            "(combo_key, model_id, verdict, answered_at) "
            "VALUES ('1,2', 2, 'not_problem', 't')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            hub.execute(
                "INSERT INTO model_set_verdict (combo_key, verdict, answered_at) "
                "VALUES ('1,3', 'pass', 't')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            hub.execute(
                "INSERT INTO model_set_member_verdict "
                "(combo_key, model_id, verdict, answered_at) "
                "VALUES ('1,2', 1, 'yes', 't')"
            )
        # One answer per member per set.
        with pytest.raises(sqlite3.IntegrityError):
            hub.execute(
                "INSERT INTO model_set_member_verdict "
                "(combo_key, model_id, verdict, answered_at) "
                "VALUES ('1,2', 2, 'problem', 't')"
            )

    def test_a_set_holds_two_checkpoints_on_a_hub_that_had_the_one_rule(self, hub):
        """#1690: a two-model workflow's pair. An earlier build's hub carries
        the unique index that held a set to one checkpoint; reopening drops it."""
        apply_migrations(hub)
        hub.execute(
            "CREATE UNIQUE INDEX ux_model_workflow_set_checkpoint "
            "ON model_workflow_set_member(set_id) WHERE slot = 'checkpoint'"
        )
        hub.commit()
        apply_migrations(hub)
        set_id = self._set(hub)
        self._member(hub, set_id, "a", "checkpoint")
        self._member(hub, set_id, "b", "checkpoint")
        assert hub.execute(
            "SELECT COUNT(*) FROM model_workflow_set_member "
            "WHERE set_id = ? AND slot = 'checkpoint'",
            (set_id,),
        ).fetchone() == (2,)

    def test_a_hub_from_before_the_cloned_mark_gains_it(self, hub):
        """Amended into v2: a set made by an earlier build reads as not cloned."""
        apply_migrations(hub)
        set_id = self._set(hub)
        hub.execute("ALTER TABLE model_workflow_set DROP COLUMN cloned")
        hub.commit()
        apply_migrations(hub)
        assert hub.execute(
            "SELECT cloned FROM model_workflow_set WHERE id = ?", (set_id,)
        ).fetchone() == (0,)

    def test_a_hub_from_before_the_replaced_card_gains_it(self, hub):
        """A set made by an earlier build replaces no card: it reads NULL."""
        apply_migrations(hub)
        set_id = self._set(hub)
        hub.execute("ALTER TABLE model_workflow_set DROP COLUMN replaces")
        hub.commit()
        apply_migrations(hub)
        assert hub.execute(
            "SELECT replaces FROM model_workflow_set WHERE id = ?", (set_id,)
        ).fetchone() == (None,)

    def test_a_slot_outside_the_five_is_refused(self, hub):
        apply_migrations(hub)
        with pytest.raises(sqlite3.IntegrityError):
            self._member(hub, self._set(hub), "a", "controlnet")

    def test_a_member_needs_no_model_row_and_is_unique_per_set(self, hub):
        apply_migrations(hub)
        set_id = self._set(hub)
        self._member(hub, set_id, "not-on-the-shelf", "lora")
        with pytest.raises(sqlite3.IntegrityError):
            self._member(hub, set_id, "not-on-the-shelf", "other")


def test_a_card_move_table_without_its_target_is_replaced(hub):
    """#1689: the move table first existed without ``new_workflow_id``; a hub
    that opened that shape gets the current one on its next open."""
    apply_migrations(hub)
    hub.execute("DROP TABLE workflow_card_move")
    hub.execute(
        "CREATE TABLE workflow_card_move (workflow_key TEXT NOT NULL, "
        "old_workflow_id TEXT NOT NULL, PRIMARY KEY (workflow_key, old_workflow_id))"
    )
    hub.commit()
    apply_migrations(hub)
    assert "new_workflow_id" in ddl_for(hub, "workflow_card_move")


def test_data_v11_re_derives_only_the_cached_reference_counts(hub):
    # The count moved from ReferenceLatent nodes to pictures: a cached one is
    # cleared for the variant finder to fill again, and nothing else is.
    apply_migrations(hub)
    rows = {"t1": "two-pass,references:4", "t2": "two-pass", "t3": ""}
    for topology, traits in rows.items():
        hub.execute(
            "INSERT INTO workflow_topology VALUES (?, 'v', 1, '2026-01-01')",
            (topology,),
        )
        hub.execute(
            "INSERT INTO workflow_topology_core "
            "(topology_hash, core_hash, core_version, slots, specials, traits) "
            "VALUES (?, 'c', 'v3', '[]', '', ?)",
            (topology, traits),
        )
    hub.execute("PRAGMA user_version = 10")
    hub.commit()

    apply_migrations(hub)

    assert dict(
        hub.execute("SELECT topology_hash, traits FROM workflow_topology_core")
    ) == {"t1": None, "t2": "two-pass", "t3": ""}
    assert hub.execute("PRAGMA user_version").fetchone()[0] == CURRENT_DATA_VERSION


def test_only_upgrading_an_existing_hub_tells_the_desktop_shell(
    hub, monkeypatch, capsys
):
    """The desktop shell keeps waiting for a server that prints this record.

    Creating a hub is quick and is not announced, and neither is opening one
    that is up to date. A backfill on an existing hub is announced, with its
    end, so a hang after it still reads as one (ServerProcess.ts).
    """
    monkeypatch.setenv("PIXLSTASH_INSTALL_TYPE", "electron")
    apply_migrations(hub)
    apply_migrations(hub)
    assert "PIXLSTASH_LIBRARY_UPGRADE=" not in capsys.readouterr().err

    hub.execute(f"PRAGMA user_version = {CURRENT_DATA_VERSION - 1:d}")
    hub.commit()
    apply_migrations(hub)

    lines = capsys.readouterr().err.splitlines()
    assert [
        line for line in lines if line.startswith("PIXLSTASH_LIBRARY_UPGRADE=")
    ] == [
        "PIXLSTASH_LIBRARY_UPGRADE=started",
        "PIXLSTASH_LIBRARY_UPGRADE=finished",
    ]
    assert hub.execute("PRAGMA user_version").fetchone()[0] == CURRENT_DATA_VERSION


class TestTrainingRunTable:
    """The ``training_run`` table: the record ``model.training_run_id`` names.

    Amended into v2 like the shelf, so a hub that already exists gains it on its
    next open. Nothing references it by foreign key, so the checks are the
    table's own: its identity, its required library, and that ids never recycle.
    """

    def test_a_fresh_hub_has_the_table(self, hub):
        apply_migrations(hub)
        assert "training_run" in table_names(hub)

    def test_the_id_never_recycles(self, hub):
        # A deleted run's id must not be handed to the next one: a model still
        # carrying the old id would silently name a different run.
        apply_migrations(hub)
        assert "AUTOINCREMENT" in ddl_for(hub, "training_run")

    def test_the_uuid_is_unique(self, hub):
        apply_migrations(hub)
        insert = (
            "INSERT INTO training_run (uuid, library_uuid, name, created_at) "
            "VALUES ('same', 'lib', 'a', '2026-10-25T00:00:00+00:00')"
        )
        hub.execute(insert)
        with pytest.raises(sqlite3.IntegrityError):
            hub.execute(insert)

    def test_every_run_names_its_library(self, hub):
        # The set and character ids a run holds are vault ids, meaningful only
        # in the library that owns them.
        apply_migrations(hub)
        with pytest.raises(sqlite3.IntegrityError):
            hub.execute(
                "INSERT INTO training_run (uuid, name, created_at) "
                "VALUES ('no-library', 'a', '2026-10-25T00:00:00+00:00')"
            )

    def test_an_existing_v2_hub_gains_the_table_on_next_open(self, hub):
        apply_migrations(hub)
        hub.execute("DROP TABLE training_run")
        assert read_schema_version(hub) == 2
        assert "training_run" not in table_names(hub)

        apply_migrations(hub)
        assert read_schema_version(hub) == 2, "the amend must not bump to v3"
        assert "training_run" in table_names(hub)

    def test_an_existing_v2_hub_gains_the_measurement_table(self, hub):
        # What this machine measured a training setup to need (#2120), keyed
        # by the setup's fingerprint, one row each.
        apply_migrations(hub)
        hub.execute("DROP TABLE training_profile_measurement")
        apply_migrations(hub)
        assert read_schema_version(hub) == 2
        insert = (
            "INSERT INTO training_profile_measurement (fingerprint, preset, "
            "profile, phase_peaks, source, measured_at) VALUES ('fp', "
            "'zimage-turbo@1', 'q8', '{}', 'probe', '2026-10-26T00:00:00+00:00')"
        )
        hub.execute(insert)
        with pytest.raises(sqlite3.IntegrityError):
            hub.execute(insert)


@pytest.fixture
def store(tmp_path):
    """An open HubDatabase, for the training-run store's own reads and writes."""
    with HubDatabase(str(tmp_path / "store.db")) as database:
        yield database


# A finished run's completed_at; a completed run without one is still busy.
_COMPLETED_AT = "2026-10-26T09:00:00+00:00"


def _new_run(store, library_uuid, uuid):
    return training_runs.create_run(
        store,
        library_uuid=library_uuid,
        uuid=uuid,
        name=uuid,
        set_id=None,
        character_id=None,
        base_model="m",
        trigger_word="t",
    )


class TestTrainingRunStore:
    """Every read and write of a run is scoped to the library that owns it."""

    def test_a_run_is_read_back_only_in_its_own_library(self, store):
        mine = _new_run(store, "lib-a", "run-a")
        theirs = _new_run(store, "lib-b", "run-b")

        assert training_runs.get_run(store, "lib-a", mine)["uuid"] == "run-a"
        assert training_runs.get_run(store, "lib-a", theirs) is None

    def test_a_listing_holds_only_the_libraries_runs(self, store):
        mine = _new_run(store, "lib-a", "run-a")
        _new_run(store, "lib-b", "run-b")

        listed = training_runs.list_runs(store, "lib-a")
        assert [row["id"] for row in listed] == [mine]

    def test_the_worker_claims_its_libraries_oldest_queued_run(self, store):
        _new_run(store, "lib-b", "other")  # older, but not this library's
        first = _new_run(store, "lib-a", "first")
        second = _new_run(store, "lib-a", "second")

        assert training_runs.next_queued_run(store, "lib-a")["id"] == first
        training_runs.update_run(store, "first", status="running")
        assert training_runs.next_queued_run(store, "lib-a")["id"] == second

    def test_startup_reconcile_sees_only_its_libraries_unfinished_runs(self, store):
        _new_run(store, "lib-a", "a-running")
        _new_run(store, "lib-b", "b-running")
        training_runs.update_run(store, "a-running", status="running")
        training_runs.update_run(store, "b-running", status="running")

        found = training_runs.unfinished_runs(store, "lib-a")
        assert [row["uuid"] for row in found] == ["a-running"]

    def test_only_mutable_columns_can_be_updated(self, store):
        _new_run(store, "lib-a", "run-a")
        with pytest.raises(ValueError):
            training_runs.update_run(store, "run-a", library_uuid="lib-b")
        with pytest.raises(ValueError):
            training_runs.update_run(store, "run-a", uuid="other")

        assert training_runs.update_run(store, "run-a", step=7) is True
        assert training_runs.get_run_by_uuid(store, "run-a")["step"] == 7

    def test_delete_refuses_another_librarys_run(self, store):
        theirs = _new_run(store, "lib-b", "run-b")

        assert training_runs.delete_run(store, "lib-a", theirs) is None
        assert training_runs.get_run(store, "lib-b", theirs) is not None
        assert training_runs.delete_run(store, "lib-b", theirs) == "run-b"
        assert training_runs.get_run(store, "lib-b", theirs) is None

    def test_only_finished_delete_leaves_a_live_run_in_place(self, store):
        """The status test is part of the DELETE: a live run is never removed."""
        queued = _new_run(store, "lib-a", "run-queued")
        done = _new_run(store, "lib-a", "run-done")
        training_runs.update_run(
            store, "run-done", status="completed", completed_at=_COMPLETED_AT
        )

        assert (
            training_runs.delete_run(store, "lib-a", queued, only_finished=True) is None
        )
        assert training_runs.get_run(store, "lib-a", queued) is not None
        assert (
            training_runs.delete_run(store, "lib-a", done, only_finished=True)
            == "run-done"
        )
        assert training_runs.get_run(store, "lib-a", done) is None

    def test_only_finished_delete_leaves_a_run_still_being_imported(self, store):
        """Completed with no completed_at: still drawing previews or importing."""
        busy = _new_run(store, "lib-a", "run-busy")
        training_runs.update_run(store, "run-busy", status="completed")

        assert (
            training_runs.delete_run(store, "lib-a", busy, only_finished=True) is None
        )
        assert training_runs.get_run(store, "lib-a", busy) is not None

        training_runs.update_run(store, "run-busy", completed_at=_COMPLETED_AT)
        assert (
            training_runs.delete_run(store, "lib-a", busy, only_finished=True)
            == "run-busy"
        )


def _snapshot(store, library_uuid, run_uuid, captions):
    return dataset_snapshots.record_snapshot(
        store,
        library_uuid=library_uuid,
        run_uuid=run_uuid,
        set_id=3,
        character_id=None,
        trigger_word="ohwx",
        caption_mode="tags",
        items=[
            {
                "picture_id": index + 10,
                "file_name": f"image_{index + 1:05d}.png",
                "sha256": f"{index:064x}",
                "caption": caption,
            }
            for index, caption in enumerate(captions)
        ],
    )


def _snapshot_rows(store):
    return (
        store.fetchone("SELECT COUNT(*) FROM dataset_snapshot")[0],
        store.fetchone("SELECT COUNT(*) FROM dataset_snapshot_item")[0],
    )


class TestDatasetSnapshotStore:
    """A run names one frozen record of its dataset, scoped to its library."""

    def test_a_snapshot_is_recorded_in_order_and_the_run_names_it(self, store):
        run = _new_run(store, "lib-a", "run-a")
        snapshot_id = _snapshot(store, "lib-a", "run-a", ["ohwx, a", None])

        assert training_runs.get_run(store, "lib-a", run)["dataset_snapshot_id"] == (
            snapshot_id
        )
        snapshot = dataset_snapshots.get_snapshot(store, "lib-a", snapshot_id)
        assert snapshot["image_count"] == 2
        assert snapshot["set_id"] == 3
        assert [item["caption"] for item in snapshot["items"]] == ["ohwx, a", None]
        assert [item["picture_id"] for item in snapshot["items"]] == [10, 11]
        assert dataset_snapshots.get_snapshot(store, "lib-b", snapshot_id) is None

    def test_a_rebuilt_dataset_replaces_the_runs_snapshot(self, store):
        run = _new_run(store, "lib-a", "run-a")
        first = _snapshot(store, "lib-a", "run-a", ["one", "two", "three"])
        second = _snapshot(store, "lib-a", "run-a", ["only"])

        assert second != first
        assert training_runs.get_run(store, "lib-a", run)["dataset_snapshot_id"] == (
            second
        )
        assert dataset_snapshots.get_snapshot(store, "lib-a", first) is None
        assert _snapshot_rows(store) == (1, 1)

    def test_another_librarys_run_cannot_be_given_a_snapshot(self, store):
        _new_run(store, "lib-b", "run-b")
        with pytest.raises(LookupError):
            _snapshot(store, "lib-a", "run-b", ["x"])
        assert _snapshot_rows(store) == (0, 0)

    def test_deleting_the_run_deletes_its_snapshot_and_no_other(self, store):
        gone = _new_run(store, "lib-a", "run-gone")
        _new_run(store, "lib-a", "run-kept")
        _snapshot(store, "lib-a", "run-gone", ["a", "b"])
        kept = _snapshot(store, "lib-a", "run-kept", ["c"])
        training_runs.update_run(
            store, "run-gone", status="completed", completed_at=_COMPLETED_AT
        )

        assert training_runs.delete_run(store, "lib-a", gone, only_finished=True)
        assert _snapshot_rows(store) == (1, 1)
        assert dataset_snapshots.get_snapshot(store, "lib-a", kept) is not None

    def test_a_refused_delete_keeps_the_snapshot(self, store):
        live = _new_run(store, "lib-a", "run-live")
        _snapshot(store, "lib-a", "run-live", ["a"])

        assert (
            training_runs.delete_run(store, "lib-a", live, only_finished=True) is None
        )
        assert _snapshot_rows(store) == (1, 1)


class TestDeclaredNamesReadAgain:
    """Data step 28: declared names the matcher now reads differently."""

    ROWS = {
        # (stored base model, canonical, source) -> what step 28 leaves.
        "other_version": (
            ("qwen_image_2", "Qwen-Image", "declared_fuzzy"),
            (None, None),
        ),
        # Read from `modelspec.architecture`, which no column keeps.
        "no_stored_name": ((None, "Wan 2.2", "declared_fuzzy"), (None, None)),
        "typo": (
            ("ilustrius", "Illustrious XL", "declared_fuzzy"),
            ("Illustrious XL", "declared_fuzzy"),
        ),
        "now_exact": (
            ("wan_2.2_14b", "Wan 2.2", "declared_fuzzy"),
            ("Wan 2.2", "declared"),
        ),
        # A new file with this declared name gets no answer from its filename.
        "filename_other_version": (
            ("hunyuan-image-2.1", "HunyuanImage 3.0", "filename"),
            (None, None),
        ),
        "filename_guess_other_version": (
            ("hunyuan-image-2.1", "HunyuanImage 3.0", "filename_fuzzy"),
            (None, None),
        ),
        "filename": (
            ("my own merge", "SDXL 1.0", "filename"),
            ("SDXL 1.0", "filename"),
        ),
        "filename_alone": ((None, "SDXL 1.0", "filename"), ("SDXL 1.0", "filename")),
        "civitai_label": (
            ("Wan Video 2.2 I2V-A14B", None, "civitai"),
            ("Wan 2.2", "civitai"),
        ),
        "civitai_unknown": (("Qwen 2", None, "civitai"), (None, "civitai")),
        # A person's answer stays, "none of these" included.
        "person_none": (("flux2", None, "user"), (None, "user")),
        "person": (("qwen_image_2", "Qwen-Image", "user"), ("Qwen-Image", "user")),
        "declared": (("sdxl", "SDXL 1.0", "declared"), ("SDXL 1.0", "declared")),
    }

    def _fill(self, hub):
        for name, ((base_model, canonical, source), _) in self.ROWS.items():
            add_model(
                hub,
                sha256=name,
                filename=name,
                base_model=base_model,
                base_model_canonical=canonical,
                base_model_source=source,
            )
        return {name: expected for name, (_, expected) in self.ROWS.items()}

    def test_it_changes_only_near_misses_and_unread_civitai_labels(self, hub):
        apply_migrations(hub)
        expected = self._fill(hub)

        assert _reidentify_declared_names(hub) == 6
        assert TestBaseModelCanonicalBackfill._identified(hub) == expected
        assert _reidentify_declared_names(hub) == 0

    def test_apply_migrations_runs_it_on_a_data_v27_hub(self, hub):
        apply_migrations(hub)
        expected = self._fill(hub)
        wan27 = "Wan_Video_2.7_style.safetensors"
        add_model(
            hub,
            sha256="wan27",
            filename=wan27,
            base_model_canonical="Wan 2.2",
            base_model_source="filename",
        )
        hub.execute("PRAGMA user_version = 27")
        hub.commit()

        apply_migrations(hub)

        assert TestBaseModelCanonicalBackfill._identified(hub) == {
            **expected,
            wan27: ("Wan 2.7", "filename"),
        }
