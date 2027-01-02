"""Tests verifying that Alembic migrations run cleanly on a fresh database
and on an upgrade from the pre-snapshots (v1.4.1) schema with real data."""

import contextlib
import copy
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile

import numpy as np
import pytest
from PIL import Image
from sqlmodel import text

from tests.utils import MIGRATIONS_DIR, insert_minimal_row, run_alembic


_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def test_alembic_upgrade_head_fresh_db():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test_vault.db")
        db_url = f"sqlite:///{db_path}"

        result = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert result.returncode == 0, (
            f"alembic upgrade head failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )
        assert os.path.isfile(db_path), "Database file was not created"
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert _rowid_tables_without_autoincrement(conn) == []


def test_alembic_downgrade_and_reupgrade_multi_library_lane():
    """The multi-library lane unwinds off develop's head and comes back cleanly.

    The lane is linear on top of ``0096_add_picture_is_video``, so downgrading
    to that revision unwinds every migration above it at once. Round-tripping
    keeps each ``downgrade()`` honest, and asserting a single stamped revision
    in both directions catches a lane that silently re-merges into more than
    one head.

    The head is read back from the tree rather than named, so adding a
    migration does not break this test.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test_vault.db")
        db_url = f"sqlite:///{db_path}"

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, (
            f"alembic upgrade head failed:\nstdout: {up.stdout}\nstderr: {up.stderr}"
        )

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            head = {
                row[0]
                for row in conn.execute("SELECT version_num FROM alembic_version")
            }
        assert len(head) == 1, f"the lane must resolve to exactly one head, got {head}"

        down = run_alembic(
            ["downgrade", "0096_add_picture_is_video"],
            db_url,
            MIGRATIONS_DIR,
        )
        assert down.returncode == 0, (
            "alembic downgrade below the multi-library lane failed:\n"
            f"stdout: {down.stdout}\nstderr: {down.stderr}"
        )

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            revisions = {
                row[0]
                for row in conn.execute("SELECT version_num FROM alembic_version")
            }
        assert revisions == {"0096_add_picture_is_video"}

        reup = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert reup.returncode == 0, (
            f"alembic re-upgrade failed:\nstdout: {reup.stdout}\nstderr: {reup.stderr}"
        )

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            revisions = {
                row[0]
                for row in conn.execute("SELECT version_num FROM alembic_version")
            }
        assert revisions == head


def test_alembic_upgrade_from_v1_4_1_preserves_data():
    """Simulate a real v1.4.1 install (alembic head = 0048, no snapshot
    infrastructure) populated with picture rows, then upgrade to head and
    verify the 0049 snapshots migration:

    1. preserves existing picture rows (no data loss);
    2. adds the ``metadata_hash`` column to ``picture`` (NULLable, NULL on
       existing rows so the post-flush hook regenerates them);
    3. creates the ``changelog`` and ``snapshot`` tables.

    Regression test: prior to this test, only fresh-DB upgrades were
    exercised, so a future migration that broke pre-existing rows could
    land green. Every user upgrading from 1.4.1 runs these migrations
    against a non-fresh DB.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test_vault.db")
        db_url = f"sqlite:///{db_path}"

        # Step 1 - apply every migration, then strip the snapshot
        # infrastructure to make the DB look like a real v1.4.1 install
        # (baseline migration uses SQLModel.metadata.create_all(), so a
        # plain ``upgrade 0048`` would still create snapshot/changelog/
        # metadata_hash from the *current* model graph - defeating the
        # point of the test).
        up_to_head = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up_to_head.returncode == 0, (
            f"initial upgrade failed:\nstdout: {up_to_head.stdout}\nstderr: {up_to_head.stderr}"
        )

        # contextlib.closing: sqlite3's own context manager commits/rolls
        # back but does NOT close the connection, leaving the DB file locked
        # so the TemporaryDirectory cleanup fails on Windows (WinError 32).
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("DROP TABLE IF EXISTS changelog")
            conn.execute("DROP TABLE IF EXISTS snapshot")
            conn.execute("ALTER TABLE picture DROP COLUMN metadata_hash")
            conn.execute(
                "UPDATE alembic_version SET version_num = '0048_normalize_stack_positions'"
            )
            conn.commit()

            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert "picture" in tables, "picture table must exist at 0048"
            assert "snapshot" not in tables, "snapshot must NOT exist at 0048"
            picture_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(picture)").fetchall()
            }
            assert "metadata_hash" not in picture_cols, (
                "metadata_hash must NOT exist at 0048"
            )

            # Step 2 - insert a couple of real picture rows (fill the
            # NOT NULL columns the schema requires).
            # Note: import_excluded was dropped by migration 0052; the table
            # built above (current model via baseline create_all) no longer has
            # it, so the INSERT must not reference it.
            conn.execute(
                "INSERT INTO picture "
                "(id, file_path, original_file_name, deleted) "
                "VALUES "
                "(1001, 'a/b/c1.jpg', 'c1.jpg', 0), "
                "(1002, 'a/b/c2.jpg', 'c2.jpg', 0)"
            )
            conn.commit()

        # Step 3 - upgrade to head; 0049 must run against the existing DB.
        up_to_head = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up_to_head.returncode == 0, (
            f"alembic upgrade head from 0048 failed:\n"
            f"stdout: {up_to_head.stdout}\nstderr: {up_to_head.stderr}"
        )

        # Step 4 - verify data preservation and new schema.
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rows = list(
                conn.execute("SELECT id, original_file_name FROM picture ORDER BY id")
            )
            assert rows == [(1001, "c1.jpg"), (1002, "c2.jpg")], (
                f"Pre-migration picture rows were lost or mutated: {rows}"
            )

            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert "snapshot" in tables, "0049 must create snapshot table"
            assert "changelog" not in tables, (
                "0049 must NOT create the now-orphaned changelog table"
            )

            picture_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(picture)").fetchall()
            }
            assert "metadata_hash" in picture_cols, (
                "0049 must add metadata_hash column to picture"
            )

            # metadata_hash should be NULL on pre-existing rows so the
            # post-flush hash hook (in database.py) regenerates them on the
            # next ORM-level update.
            hashes = list(
                conn.execute("SELECT id, metadata_hash FROM picture ORDER BY id")
            )
            assert all(h is None for _, h in hashes), (
                f"metadata_hash must be NULL on pre-existing rows: {hashes}"
            )


def test_alembic_0051_migrates_deleted_file_log_to_path_sha():
    """A deployed DB whose ``deleted_file_log`` still has the old cleartext
    ``file_path`` column is migrated to the opaque ``path_sha``: existing paths
    are hashed (so already-logged deletions stay matchable) and the cleartext
    column is dropped (privacy).

    Fresh DBs build the table from the current model, so only a real deployed
    DB ever has ``file_path`` - reproduced here by hand-building it and stamping
    the alembic version to the revision just before 0051.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"

        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE deleted_file_log (
                    id INTEGER NOT NULL PRIMARY KEY,
                    file_path VARCHAR NOT NULL,
                    pixel_sha VARCHAR,
                    deleted_at DATETIME NOT NULL
                );
                CREATE INDEX ix_deleted_file_log_file_path
                    ON deleted_file_log (file_path);
                CREATE TABLE alembic_version (version_num VARCHAR NOT NULL);
                INSERT INTO alembic_version (version_num)
                    VALUES ('0050_reset_metadata_hash_membership');
                INSERT INTO deleted_file_log (file_path, pixel_sha, deleted_at)
                    VALUES ('abcd-1234.jpg', 'pix1', '2026-01-01 00:00:00');
                INSERT INTO deleted_file_log (file_path, pixel_sha, deleted_at)
                    VALUES ('/private/ref/secret.png', NULL, '2026-01-02 00:00:00');
                """
            )
            conn.commit()
        finally:
            conn.close()

        result = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert result.returncode == 0, (
            f"upgrade failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )

        conn = sqlite3.connect(db_path)
        try:
            cols = {
                r[1]
                for r in conn.execute("PRAGMA table_info(deleted_file_log)").fetchall()
            }
            assert "path_sha" in cols, "0051 must add path_sha"
            assert "file_path" not in cols, "0051 must drop the cleartext file_path"

            rows = conn.execute(
                "SELECT path_sha, pixel_sha FROM deleted_file_log ORDER BY id"
            ).fetchall()
            assert rows[0][0] == hashlib.sha256(b"abcd-1234.jpg").hexdigest()
            assert rows[0][1] == "pix1", "pixel_sha must be preserved"
            # Sensitive reference-folder path is now a one-way hash, not cleartext.
            assert rows[1][0] == hashlib.sha256(b"/private/ref/secret.png").hexdigest()
            assert rows[1][0] != "/private/ref/secret.png"
        finally:
            conn.close()


def test_alembic_0075_leaves_existing_ground_truth_null():
    """A deployed tag_health cache upgraded across 0075 gets NULL, never 0.

    The board's zero-yield gate treats ``ground_truth === 0 && est_missing === 0``
    as *proof* that a review would yield nothing and disables "Start review". A
    ``server_default="0"`` backfill would make every pre-existing row assert that
    proof it does not have, disabling the button vault-wide until the next
    rebuild. NULL means "not measured", which the gate leaves alone - absence of
    evidence is not evidence of emptiness.

    Only a real deployed DB ever hits this path: a fresh DB builds tag_health
    from the current model, so the column already exists and 0075 is a no-op.
    Reproduced by hand-building the pre-0075 table and stamping 0074.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"

        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE tag_health (
                    id INTEGER NOT NULL PRIMARY KEY,
                    tag VARCHAR NOT NULL,
                    est_wrong INTEGER NOT NULL,
                    est_missing INTEGER NOT NULL,
                    est_wrong_adj FLOAT,
                    est_missing_adj FLOAT,
                    mismatch INTEGER NOT NULL,
                    verified_pct FLOAT NOT NULL,
                    boundary_pct FLOAT NOT NULL,
                    overturn_rate FLOAT,
                    model_disputes INTEGER NOT NULL,
                    has_model BOOLEAN NOT NULL,
                    last_reviewed_at DATETIME,
                    computed_at DATETIME
                );
                CREATE UNIQUE INDEX ix_tag_health_tag ON tag_health (tag);
                CREATE TABLE alembic_version (version_num VARCHAR NOT NULL);
                INSERT INTO alembic_version (version_num)
                    VALUES ('0074_recompute_tag_health_exclude_human_decisions');
                INSERT INTO tag_health
                    (tag, est_wrong, est_missing, mismatch, verified_pct,
                     boundary_pct, model_disputes, has_model, computed_at)
                    VALUES ('malformed hand', 3, 0, 0, 0.5, 0.1, 0, 1,
                            '2026-07-01 00:00:00');
                """
            )
            conn.commit()
        finally:
            conn.close()

        result = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert result.returncode == 0, (
            f"upgrade failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )

        conn = sqlite3.connect(db_path)
        try:
            info = {
                r[1]: r
                for r in conn.execute("PRAGMA table_info(tag_health)").fetchall()
            }
            assert "ground_truth" in info, "0075 must add ground_truth"
            # notnull flag (index 3) must be 0 and there must be no default (4).
            assert info["ground_truth"][3] == 0, "ground_truth must be nullable"
            assert info["ground_truth"][4] is None, (
                "ground_truth must have no server default - a 0 default is "
                "indistinguishable from a measured zero"
            )
            row = conn.execute(
                "SELECT ground_truth, est_missing, computed_at FROM tag_health"
            ).fetchone()
            assert row[0] is None, (
                "a pre-0075 row must read NULL, not 0: with est_missing == 0 a "
                "backfilled 0 would disable 'Start review' for this tag"
            )
            assert row[1] == 0
            # …and the cache is marked stale so a rebuild fills in the real count.
            assert row[2].startswith("1970-01-01")
        finally:
            conn.close()


def test_alembic_0087_backfills_entity_project_membership():
    """A deployed DB whose characters / picture sets carry the legacy single
    ``project_id`` FK gains one join row per assignment (issue #125).

    The migration is additive: the scalar FKs must survive untouched, because
    they stay the "primary project" pointer until a post-1.12 cleanup drops them.
    A dangling FK (a project row that no longer exists) must be skipped rather
    than inserted, or the new foreign key would be violated.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"

        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE project (
                    id INTEGER NOT NULL PRIMARY KEY,
                    name VARCHAR NOT NULL,
                    description VARCHAR,
                    cover_image_path VARCHAR,
                    extra_metadata VARCHAR,
                    created_at DATETIME NOT NULL
                );
                CREATE TABLE character (
                    id INTEGER NOT NULL PRIMARY KEY,
                    name VARCHAR NOT NULL,
                    description VARCHAR,
                    extra_metadata VARCHAR,
                    reference_picture_set_id INTEGER,
                    project_id INTEGER
                );
                CREATE TABLE pictureset (
                    id INTEGER NOT NULL PRIMARY KEY,
                    name VARCHAR NOT NULL,
                    description VARCHAR,
                    project_id INTEGER,
                    set_icon VARCHAR,
                    set_color VARCHAR,
                    locked BOOLEAN NOT NULL DEFAULT 0
                );
                CREATE TABLE alembic_version (version_num VARCHAR NOT NULL);
                INSERT INTO alembic_version (version_num)
                    VALUES ('0085_recompute_smart_score_restored_builtin_anchors');
                INSERT INTO project (id, name, created_at)
                    VALUES (1, 'Alpha', '2026-01-01 00:00:00');
                INSERT INTO project (id, name, created_at)
                    VALUES (2, 'Beta', '2026-01-01 00:00:00');
                INSERT INTO character (id, name, project_id) VALUES (10, 'C1', 1);
                INSERT INTO character (id, name, project_id) VALUES (11, 'C2', 2);
                INSERT INTO character (id, name, project_id) VALUES (12, 'C3', NULL);
                -- Dangling pointer at a project that no longer exists.
                INSERT INTO character (id, name, project_id) VALUES (13, 'C4', 999);
                INSERT INTO pictureset (id, name, project_id) VALUES (20, 'S1', 1);
                INSERT INTO pictureset (id, name, project_id) VALUES (21, 'S2', NULL);
                """
            )
            conn.commit()
        finally:
            conn.close()

        result = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert result.returncode == 0, (
            f"upgrade failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )

        conn = sqlite3.connect(db_path)
        try:
            char_rows = set(
                conn.execute(
                    "SELECT character_id, project_id FROM characterprojectmember"
                ).fetchall()
            )
            assert char_rows == {(10, 1), (11, 2)}, (
                f"unexpected character membership backfill: {sorted(char_rows)}"
            )

            set_rows = set(
                conn.execute(
                    "SELECT set_id, project_id FROM picturesetprojectmember"
                ).fetchall()
            )
            assert set_rows == {(20, 1)}, (
                f"unexpected set membership backfill: {sorted(set_rows)}"
            )

            # Additive: the legacy pointers are untouched, including the dangling
            # one (the migration never rewrites application data).
            assert conn.execute(
                "SELECT project_id FROM character ORDER BY id"
            ).fetchall() == [(1,), (2,), (None,), (999,)]
            assert conn.execute(
                "SELECT project_id FROM pictureset ORDER BY id"
            ).fetchall() == [(1,), (None,)]
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 0086_reissue_api_tokens: API tokens, guest rows and stored addresses cleared
#
# The migration shipped in v1.8.1 and was spliced into the 1.9 chain ahead of
# ``0086_add_operation_log`` when v1.8.1 was merged in (see §12 of
# docs/backend_architecture.md). It keeps its identifier and its parent because
# released v1.8.1 databases are stamped with exactly that id.
# ---------------------------------------------------------------------------

_REVISION_BEFORE_TOKEN_RESET = "0085_recompute_smart_score_restored_builtin_anchors"
# The revision a 1.9 development install predating the splice is stamped at.
# Alembic walks forward only, so such a database is already downstream of the
# spliced-in reissue migration and will never run it - hence the stamp-back
# recovery route exercised below.
_REVISION_AFTER_THE_SPLICE = "0089_add_dedupverdict_reopen_batch_id"


def _seed_pre_reset_rows(db_path):
    """Populate a 0085 database with tokens, guest rows and stored addresses."""
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        row = conn.execute("SELECT id FROM user ORDER BY id LIMIT 1").fetchone()
        if row is None:
            insert_minimal_row(conn, "user", id=1)
            row = (1,)
        conn.execute(
            "UPDATE user SET public_url = ?, comfyui_url = ? WHERE id = ?",
            ("https://example.invalid", "http://example.invalid:8188", row[0]),
        )
        insert_minimal_row(
            conn,
            "usertoken",
            id=1,
            user_id=row[0],
            token_hash="hash-1",
            token_prefix="prefix1",
            scope="ALL",
            created_at="2026-01-01 00:00:00",
        )
        insert_minimal_row(conn, "picture", id=1, file_path="seed.jpg")
        guest_session_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(guest_session)")
        }
        token_column = (
            "token_id" if "token_id" in guest_session_columns else "token_public_id"
        )
        token_value = 1 if token_column == "token_id" else "seed-public-id"
        conn.execute(
            f"INSERT INTO guest_session (session_id, {token_column}, created_at, "
            "last_active_at, cookie_token) VALUES (?, ?, ?, ?, ?)",
            (
                "sess-1",
                token_value,
                "2026-01-01 00:00:00",
                "2026-01-01 00:00:00",
                "ck-1",
            ),
        )
        conn.execute(
            f"INSERT INTO guest_score (id, session_id, {token_column}, picture_id, "
            "score, scored_at) VALUES (?, ?, ?, ?, ?, ?)",
            (1, "sess-1", token_value, 1, 4, "2026-01-01 00:00:00"),
        )
        conn.commit()


def _counts_and_addresses(db_path):
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        return {
            "usertoken": conn.execute("SELECT COUNT(*) FROM usertoken").fetchone()[0],
            "guest_session": conn.execute(
                "SELECT COUNT(*) FROM guest_session"
            ).fetchone()[0],
            "guest_score": conn.execute("SELECT COUNT(*) FROM guest_score").fetchone()[
                0
            ],
            "addresses": conn.execute(
                "SELECT public_url, comfyui_url FROM user ORDER BY id LIMIT 1"
            ).fetchone(),
            "pictures": conn.execute("SELECT COUNT(*) FROM picture").fetchone()[0],
        }


def test_token_reset_clears_tokens_guest_rows_and_stored_addresses():
    """Upgrading past 0086 empties the token and guest tables and the addresses.

    The guest rows are the point of the child-first order: their foreign keys
    declare a cascade, but it does not run on the migration's connection, and a
    reused integer primary key would otherwise re-attach them to whichever
    token is created next.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test_vault.db")
        db_url = f"sqlite:///{db_path}"

        stepped = run_alembic(
            ["upgrade", _REVISION_BEFORE_TOKEN_RESET], db_url, MIGRATIONS_DIR
        )
        assert stepped.returncode == 0, (
            f"upgrade to {_REVISION_BEFORE_TOKEN_RESET} failed:\n"
            f"stdout: {stepped.stdout}\nstderr: {stepped.stderr}"
        )
        _seed_pre_reset_rows(db_path)

        before = _counts_and_addresses(db_path)
        assert before["usertoken"] == 1
        assert before["guest_session"] == 1
        assert before["guest_score"] == 1
        assert before["addresses"] == (
            "https://example.invalid",
            "http://example.invalid:8188",
        )

        result = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert result.returncode == 0, (
            f"alembic upgrade head failed:\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )

        after = _counts_and_addresses(db_path)
        assert after["usertoken"] == 0, "tokens must be cleared"
        assert after["guest_session"] == 0, "guest sessions must be cleared"
        assert after["guest_score"] == 0, "guest scores must be cleared"
        assert after["addresses"] == (None, None), "stored addresses must be cleared"
        # Nothing beyond those is touched.
        assert after["pictures"] == before["pictures"] == 1


def test_token_reset_runs_on_already_empty_tables():
    """The clear is a no-op on a database with nothing to clear.

    Covers both the empty-table case and re-running the step after a
    downgrade, which is the only way the migration executes twice.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test_vault.db")
        db_url = f"sqlite:///{db_path}"

        first = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert first.returncode == 0, (
            f"first upgrade failed:\nstdout: {first.stdout}\nstderr: {first.stderr}"
        )
        down = run_alembic(
            ["downgrade", _REVISION_BEFORE_TOKEN_RESET], db_url, MIGRATIONS_DIR
        )
        assert down.returncode == 0, (
            f"downgrade failed:\nstdout: {down.stdout}\nstderr: {down.stderr}"
        )
        second = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert second.returncode == 0, (
            f"re-upgrade failed:\nstdout: {second.stdout}\nstderr: {second.stderr}"
        )

        after = _counts_and_addresses(db_path)
        assert after["usertoken"] == 0
        assert after["guest_session"] == 0
        assert after["guest_score"] == 0


def test_a_pre_splice_dev_database_is_recovered_by_stamping_back_to_0085():
    """The stamp-back recovery route for a 1.9-dev database past the splice.

    Alembic walks forward only. A 1.9 development install took the pre-merge
    path ``0085 -> 0086_add_operation_log -> 0087 -> 0088 -> 0089``, so it is
    already downstream of ``0086_reissue_api_tokens`` and upgrading will never
    run it - the tokens would simply stay. The chain does not carry a second
    reissue migration for this; the fix is operational: stamp the database back
    to 0085 and upgrade.

    That only works because ``0086_add_operation_log`` through ``0089`` are all
    guarded (they inspect existing tables / columns / indexes before creating
    anything), so a second pass over them is a no-op rather than an error. This
    test is the check on that claim, and it is the only thing protecting those
    installs - if it fails, the recovery instruction is wrong.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test_vault.db")
        db_url = f"sqlite:///{db_path}"

        stepped = run_alembic(
            ["upgrade", _REVISION_AFTER_THE_SPLICE], db_url, MIGRATIONS_DIR
        )
        assert stepped.returncode == 0, (
            f"upgrade to {_REVISION_AFTER_THE_SPLICE} failed:\n"
            f"stdout: {stepped.stdout}\nstderr: {stepped.stderr}"
        )
        # Seed *after* reaching 0089, so the rows sit in the state a running
        # 1.9-dev install would be in: past the splice, tokens intact.
        _seed_pre_reset_rows(db_path)

        before = _counts_and_addresses(db_path)
        assert before["usertoken"] == 1
        assert before["guest_session"] == 1
        assert before["guest_score"] == 1

        # Upgrading alone changes nothing: the database is already at head.
        untouched = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert untouched.returncode == 0, (
            f"upgrade failed:\nstdout: {untouched.stdout}\nstderr: {untouched.stderr}"
        )
        assert _counts_and_addresses(db_path)["usertoken"] == 1, (
            "a plain upgrade must not be expected to fix this database; if it "
            "does, the splice is reaching further than it can and this test's "
            "premise is wrong"
        )

        # The recovery route: stamp back to 0085, then upgrade.
        stamped = run_alembic(
            ["stamp", _REVISION_BEFORE_TOKEN_RESET], db_url, MIGRATIONS_DIR
        )
        assert stamped.returncode == 0, (
            f"stamp back failed:\nstdout: {stamped.stdout}\nstderr: {stamped.stderr}"
        )
        replayed = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert replayed.returncode == 0, (
            "re-running 0086..0089 over an already-migrated database must be a "
            f"no-op, not an error:\nstdout: {replayed.stdout}\n"
            f"stderr: {replayed.stderr}"
        )

        after = _counts_and_addresses(db_path)
        assert after["usertoken"] == 0, (
            "the stamp-back recovery route must clear a pre-splice dev "
            "database's tokens"
        )
        assert after["guest_session"] == 0
        assert after["guest_score"] == 0
        assert after["addresses"] == (None, None)
        # The replay is otherwise harmless: application data survives.
        assert after["pictures"] == before["pictures"] == 1


# ---------------------------------------------------------------------------
# 0090 - usertoken.public_id
# ---------------------------------------------------------------------------

_REVISION_BEFORE_PUBLIC_ID = "0089_add_dedupverdict_reopen_batch_id"
_REVISION_PUBLIC_ID = "0090_add_usertoken_public_id"
# The three indexes the table already carried. They are asserted after the
# migration because dropping and re-creating the table (the ``AUTOINCREMENT``
# route that was rejected in favour of this additive column) would have taken
# them with it silently - losing ``ix_usertoken_token_prefix`` in particular
# would deoptimise the token lookup path rather than fail visibly.
_PRE_EXISTING_TOKEN_INDEXES = {
    "ix_usertoken_user_id",
    "ix_usertoken_token_hash",
    "ix_usertoken_token_prefix",
}


def _usertoken_shape(db_path):
    """Return the rows, indexes and foreign keys of ``usertoken``."""
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        guest_session_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(guest_session)")
        }
        guest_token_column = (
            "token_id" if "token_id" in guest_session_columns else "token_public_id"
        )
        return {
            "rows": conn.execute(
                "SELECT id, token_hash, public_id FROM usertoken ORDER BY id"
            ).fetchall(),
            "indexes": {
                row[1]: bool(row[2])
                for row in conn.execute("PRAGMA index_list(usertoken)")
            },
            "foreign_keys": conn.execute(
                "PRAGMA foreign_key_list(usertoken)"
            ).fetchall(),
            "guest_session": conn.execute(
                f"SELECT session_id, {guest_token_column} FROM guest_session"
            ).fetchall(),
            "guest_score": conn.execute(
                f"SELECT id, {guest_token_column} FROM guest_score"
            ).fetchall(),
        }


def test_0090_backfills_public_id_without_disturbing_existing_tokens():
    """Existing tokens gain a distinct ``public_id`` and change in no other way.

    The column exists so a reference that outlives a token row cannot come to
    name a *different* token: SQLite hands out the lowest free integer primary
    key, so a deleted token's id is reissued to the next one created. The
    migration is additive precisely so that fixing that costs nothing else -
    the ids, the hashes, the foreign key and all three pre-existing indexes are
    asserted here to pin that no table rebuild happened.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test_vault.db")
        db_url = f"sqlite:///{db_path}"

        stepped = run_alembic(
            ["upgrade", _REVISION_BEFORE_PUBLIC_ID], db_url, MIGRATIONS_DIR
        )
        assert stepped.returncode == 0, (
            f"upgrade to {_REVISION_BEFORE_PUBLIC_ID} failed:\n"
            f"stdout: {stepped.stdout}\nstderr: {stepped.stderr}"
        )
        _seed_pre_reset_rows(db_path)
        # A second and third token, so "every row gets its own id" has
        # something to say.
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            for token_id in (2, 5):
                insert_minimal_row(
                    conn,
                    "usertoken",
                    id=token_id,
                    user_id=1,
                    token_hash=f"hash-{token_id}",
                    token_prefix=f"prefix{token_id}",
                    scope="ALL",
                    created_at="2026-01-01 00:00:00",
                )
            conn.commit()

        result = run_alembic(["upgrade", _REVISION_PUBLIC_ID], db_url, MIGRATIONS_DIR)
        assert result.returncode == 0, (
            f"alembic upgrade head failed:\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )

        shape = _usertoken_shape(db_path)

        # Ids and hashes are untouched - this is an added column, not a rebuild.
        assert [(row[0], row[1]) for row in shape["rows"]] == [
            (1, "hash-1"),
            (2, "hash-2"),
            (5, "hash-5"),
        ]

        public_ids = [row[2] for row in shape["rows"]]
        assert all(pid for pid in public_ids), (
            f"every existing token must be backfilled, got {public_ids}"
        )
        assert len(set(public_ids)) == len(public_ids), (
            f"each token must get its own public id, got {public_ids}"
        )
        assert all(len(pid) == 32 for pid in public_ids), (
            "the backfill must produce the same 32-hex-character shape as the "
            f"application's new_token_public_id, got {public_ids}"
        )

        # The unique index exists and is unique...
        assert shape["indexes"].get("ix_usertoken_public_id") is True
        # ...and the three pre-existing indexes plus the foreign key survived.
        assert _PRE_EXISTING_TOKEN_INDEXES <= set(shape["indexes"])
        assert shape["foreign_keys"] == [
            (0, 0, "user", "user_id", "id", "NO ACTION", "CASCADE", "NONE")
        ]

        # The guest rows still resolve against their token.
        expected_guest_token = shape["guest_session"][0][1]
        assert expected_guest_token in (1, "seed-public-id")
        assert shape["guest_session"] == [("sess-1", expected_guest_token)]
        assert shape["guest_score"] == [(1, expected_guest_token)]


def test_0090_public_id_uniqueness_is_enforced():
    """Two tokens cannot share a public id - the index is a real constraint."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test_vault.db")
        db_url = f"sqlite:///{db_path}"

        result = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert result.returncode == 0, (
            f"alembic upgrade head failed:\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            insert_minimal_row(conn, "user", id=1)
            for token_id in (1, 2):
                insert_minimal_row(
                    conn,
                    "usertoken",
                    id=token_id,
                    user_id=1,
                    token_hash=f"hash-{token_id}",
                    scope="ALL",
                    created_at="2026-01-01 00:00:00",
                    public_id=f"pub-{token_id}",
                )
            conn.commit()
            try:
                conn.execute("UPDATE usertoken SET public_id = 'pub-1' WHERE id = 2")
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError(
                    "usertoken.public_id must be unique; the duplicate was accepted"
                )


def test_0090_replay_does_not_reissue_existing_public_ids():
    """Re-running the migration leaves every existing public id alone.

    The stamp-back recovery route for a pre-splice development database
    (``test_a_pre_splice_dev_database_is_recovered_by_stamping_back_to_0085``)
    replays every revision from 0086 forward over a database that has already
    run them. If the backfill were unconditional it would hand every token a
    *new* identity on that replay, which is exactly the "an identifier came to
    mean something else" failure the column exists to prevent - and it would
    orphan every session the running server had linked to those tokens.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test_vault.db")
        db_url = f"sqlite:///{db_path}"

        assert (
            run_alembic(
                ["upgrade", _REVISION_PUBLIC_ID], db_url, MIGRATIONS_DIR
            ).returncode
            == 0
        )
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            insert_minimal_row(conn, "user", id=1)
            insert_minimal_row(
                conn,
                "usertoken",
                id=1,
                user_id=1,
                token_hash="hash-1",
                scope="ALL",
                created_at="2026-01-01 00:00:00",
                public_id="a" * 32,
            )
            conn.commit()
        before = _usertoken_shape(db_path)["rows"]
        assert before == [(1, "hash-1", "a" * 32)]

        # Stamp back rather than downgrade: a downgrade drops the column, so it
        # could not show whether the backfill respects an existing value. This
        # is the same recovery route the pre-splice test documents.
        stamped = run_alembic(
            ["stamp", _REVISION_BEFORE_PUBLIC_ID], db_url, MIGRATIONS_DIR
        )
        assert stamped.returncode == 0, (
            f"stamp back failed:\nstdout: {stamped.stdout}\nstderr: {stamped.stderr}"
        )
        replayed = run_alembic(["upgrade", _REVISION_PUBLIC_ID], db_url, MIGRATIONS_DIR)
        assert replayed.returncode == 0, (
            "re-running 0090 over an already-migrated database must be a no-op, "
            f"not an error:\nstdout: {replayed.stdout}\nstderr: {replayed.stderr}"
        )
        assert _usertoken_shape(db_path)["rows"] == before, (
            "a replay must not reissue public ids to tokens that already have one"
        )


def test_0093_rebuilds_guest_tables_onto_token_public_id_and_clears_rows():
    """The hub split removes stale integer token references from each vault."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test_vault.db")
        db_url = f"sqlite:///{db_path}"
        before = run_alembic(
            ["upgrade", "0098_add_library_settings"], db_url, MIGRATIONS_DIR
        )
        assert before.returncode == 0, before.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("DROP TABLE guest_score")
            conn.execute("DROP TABLE guest_session")
            conn.execute(
                "CREATE TABLE guest_session (session_id TEXT PRIMARY KEY, "
                "token_id INTEGER NOT NULL, created_at TEXT NOT NULL, "
                "last_active_at TEXT NOT NULL, cookie_token TEXT)"
            )
            conn.execute(
                "CREATE TABLE guest_score (id INTEGER PRIMARY KEY, session_id TEXT "
                "NOT NULL, token_id INTEGER NOT NULL, picture_id INTEGER NOT NULL, "
                "score INTEGER NOT NULL, scored_at TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO guest_session VALUES "
                "('legacy', 1, '2026-01-01', '2026-01-01', 'cookie')"
            )
            conn.execute(
                "INSERT INTO guest_score VALUES (1, 'legacy', 1, 1, 4, '2026-01-01')"
            )
            conn.commit()

        result = run_alembic(
            ["upgrade", "0099_guest_tables_reference_token_public_id"],
            db_url,
            MIGRATIONS_DIR,
        )
        assert result.returncode == 0, result.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            for table in ("guest_session", "guest_score"):
                columns = {
                    row[1] for row in conn.execute(f"PRAGMA table_info({table})")
                }
                assert "token_public_id" in columns
                assert "token_id" not in columns
                assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)


def test_0118_hands_back_only_the_pictures_that_carry_a_workflow():
    """The recipe backfill re-reads what has a workflow and nothing else.

    A library upgraded from 1.11 has no ``generation`` table and every picture
    stamped scanned. Clearing the stamp on a picture with no workflow would
    re-read a third of the library for nothing.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("DROP TABLE generation_input")
            conn.execute("DROP TABLE generation")
            insert_minimal_row(
                conn,
                "picture",
                file_path="made.png",
                workflow_instance_hash="an-instance",
                workflow_hash_version="v1",
            )
            insert_minimal_row(
                conn, "picture", file_path="plain.png", workflow_hash_version="v1"
            )
            conn.execute(
                "UPDATE alembic_version SET version_num = "
                "'0117_add_pending_ghost_cascade'"
            )
            conn.commit()

        # To 0118 alone: 0119 hands unkeyed pictures back for a different reason.
        up = run_alembic(
            ["upgrade", "0118_add_generation_tables"], db_url, MIGRATIONS_DIR
        )
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            stamps = dict(
                conn.execute("SELECT file_path, workflow_hash_version FROM picture")
            )
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        assert stamps == {"made.png": None, "plain.png": "v1"}
        assert {"generation", "generation_input"} <= tables


def test_0119_hands_back_only_pictures_that_carry_no_workflow():
    """An A1111 picture was stamped scanned with no keys; it is read again.

    A ComfyUI picture keeps its keys, and a format A1111 data cannot be read
    from is not re-read at all.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            insert_minimal_row(
                conn,
                "picture",
                file_path="comfy.png",
                workflow_instance_hash="an-instance",
                workflow_hash_version="v1",
            )
            insert_minimal_row(
                conn, "picture", file_path="a1111.PNG", workflow_hash_version="v1"
            )
            insert_minimal_row(
                conn, "picture", file_path="photo.jpg", workflow_hash_version="v1"
            )
            insert_minimal_row(
                conn, "picture", file_path="shot.webp", workflow_hash_version="v1"
            )
            insert_minimal_row(
                conn, "picture", file_path="clip.mp4", workflow_hash_version="v1"
            )
            conn.execute(
                "UPDATE alembic_version SET version_num = '0118_add_generation_tables'"
            )
            conn.commit()

        # To 0119 alone: 0122 hands the keyed pictures back for another reason,
        # and would clear the very stamp this test is about.
        up = run_alembic(
            ["upgrade", "0119_rescan_pictures_for_a1111_recipes"],
            db_url,
            MIGRATIONS_DIR,
        )
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            stamps = dict(
                conn.execute("SELECT file_path, workflow_hash_version FROM picture")
            )
        assert stamps == {
            "comfy.png": "v1",
            "a1111.PNG": None,
            "photo.jpg": None,
            "shot.webp": None,
            "clip.mp4": "v1",
        }


def test_0122_hands_back_every_picture_that_carries_a_workflow():
    """The ControlNet fix changes what a reduction produces, so it is re-read.

    Nothing re-keys a filed picture in place -- the extraction finder selects on
    ``workflow_hash_version IS NULL`` -- so without this every A1111 picture
    already in a library would keep a ControlNet model's name in its instance
    document, which is #1375 itself. Broad on purpose: no column says which
    recipe came from A1111, and a picture with no workflow is left alone.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            insert_minimal_row(
                conn,
                "picture",
                file_path="keyed.png",
                workflow_instance_hash="an-instance",
                workflow_hash_version="v2",
            )
            insert_minimal_row(
                conn, "picture", file_path="plain.png", workflow_hash_version="v2"
            )
            conn.execute(
                "UPDATE alembic_version SET version_num = '0121_add_saved_recipe'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            stamps = dict(
                conn.execute("SELECT file_path, workflow_hash_version FROM picture")
            )
        assert stamps == {"keyed.png": None, "plain.png": "v2"}

        down = run_alembic(
            ["downgrade", "0121_add_saved_recipe"], db_url, MIGRATIONS_DIR
        )
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            # Re-stamped rather than left unstamped, or an older build would
            # re-read it on every run forever.
            assert (
                conn.execute(
                    "SELECT workflow_hash_version FROM picture WHERE file_path = ?",
                    ("keyed.png",),
                ).fetchone()[0]
                is not None
            )


def test_0123_hands_back_every_gif_for_re_embedding():
    """Animated GIFs are now sampled over three frames, so every GIF re-embeds.

    The embedding finder selects on ``image_embedding`` / ``aesthetic_score``
    being NULL, and ``size_bin_index`` is what makes likeness drop the pairs
    built from the frame-0 embedding. A non-GIF keeps all four.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        done = dict(
            image_embedding=b"\x01\x02",
            perceptual_hash="ab" * 8,
            aesthetic_score=0.5,
            size_bin_index=7,
        )
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            insert_minimal_row(conn, "picture", file_path="a/anim.GIF", **done)
            insert_minimal_row(conn, "picture", file_path="a/photo.png", **done)
            conn.execute(
                "UPDATE alembic_version SET version_num = "
                "'0122_rescan_pictures_for_controlnet_model_names'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    "SELECT file_path, image_embedding, perceptual_hash, "
                    "aesthetic_score, size_bin_index FROM picture"
                )
            }
        assert rows == {
            "a/anim.GIF": (None, None, None, None),
            "a/photo.png": (b"\x01\x02", "ab" * 8, 0.5, 7),
        }


def _has_table(conn, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


_SAVED_RECIPE_COLUMNS = {
    "id",
    "name",
    "position",
    "workflow_key",
    "prompt",
    "negative",
    "loras",
    "overrides",
    "seed",
    "keep_seed",
    "source_picture_id",
    "created_at",
    "workflow_id",
    "models",
    "library_id",
}


def _assert_saved_recipe_shape(conn, built_by: str):
    """The columns, the two indexes and the SET NULL, whichever built the table.

    Called against BOTH the baseline's ``create_all()`` table and the
    migration's, because those are two independent definitions of one table and
    nothing else keeps them in step: a fresh vault would otherwise take its
    shape from the model with no assertion on it at all, and the model losing
    ``ondelete="SET NULL"`` would leave every test green while deleting a
    picture a recipe points at started raising.
    """
    assert _has_table(conn, "saved_recipe"), f"no saved_recipe table from {built_by}"
    columns = {row[1] for row in conn.execute("PRAGMA table_info(saved_recipe)")}
    assert columns == _SAVED_RECIPE_COLUMNS, built_by
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(saved_recipe)")}
    assert {
        "ix_saved_recipe_workflow_key",
        "ix_saved_recipe_source_picture_id",
    } <= indexes, f"{built_by}: indexes are {indexes}"
    foreign_keys = {
        (row[2], row[3], row[4], row[6])
        for row in conn.execute("PRAGMA foreign_key_list(saved_recipe)")
    }
    assert foreign_keys == {("picture", "source_picture_id", "id", "SET NULL")}, (
        f"{built_by}: foreign keys are {foreign_keys}"
    )


def test_0121_creates_saved_recipe_on_a_fresh_and_on_an_existing_vault():
    """The table is there both ways round, and a row survives the upgrade.

    A fresh vault gets ``saved_recipe`` from the baseline's ``create_all()``, so
    the migration must find it already there and do nothing; a vault upgraded
    from before B6 has no such table and the migration has to create it. The
    same run covers both, and the shape is asserted **twice**: once against
    the table the baseline built from the model and once against the one the
    migration created, because those are two definitions of one table that
    nothing else holds together. The picture the foreign key points at is left
    in place so the SET NULL has something to be checked against.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            # Fresh: the baseline built it from the model, and the migration ran
            # over a database that already had it.
            _assert_saved_recipe_shape(conn, "the baseline's create_all()")
            conn.execute("DROP TABLE saved_recipe")
            # 0155's trigger on picture names saved_recipe.library_id, which the
            # replayed 0121 does not create; left in place it breaks 0140's
            # ALTER of picture, so rewind it with the table.
            conn.execute("DROP TRIGGER lib_saved_recipe_source_picture_id_parent")
            insert_minimal_row(conn, "picture", file_path="source.png")
            conn.execute(
                "UPDATE alembic_version SET version_num = '0120_add_picture_ocr_text'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            _assert_saved_recipe_shape(conn, "migration 0121")
            # The source picture nulls itself rather than taking the recipe with
            # it: deleting a picture does not unmake the look it taught.
            picture_id = conn.execute("SELECT id FROM picture").fetchone()[0]
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                "INSERT INTO saved_recipe (name, position, workflow_key, prompt, "
                "loras, overrides, keep_seed, source_picture_id) "
                "VALUES ('a look', 0, 'a-key', 'a prompt', '[]', '{}', 0, ?)",
                (picture_id,),
            )
            conn.execute("DELETE FROM picture WHERE id = ?", (picture_id,))
            conn.commit()
            assert conn.execute(
                "SELECT source_picture_id FROM saved_recipe"
            ).fetchone() == (None,)


def test_0124_adds_workflow_id_and_models_on_a_fresh_and_a_populated_vault():
    """Both columns arrive either way, and an existing recipe keeps its row.

    Fresh: the baseline built them from the model and the migration must find
    them there. Populated: a vault at 0123 has a recipe and neither column,
    and the upgrade adds both as NULL - which for ``models`` means "inherit the
    workflow's default recipe", the only honest reading of a recipe saved
    before a recipe could pin a model.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(saved_recipe)")
            }
        assert {"workflow_id", "models"} <= columns

        down = run_alembic(
            ["downgrade", "0123_resample_animated_gifs"], db_url, MIGRATIONS_DIR
        )
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(saved_recipe)")
            }
            assert not {"workflow_id", "models"} & columns
            conn.execute(
                "INSERT INTO saved_recipe (name, position, workflow_key, prompt, "
                "loras, overrides, keep_seed) "
                "VALUES ('a look', 0, 'a-key', 'a prompt', '[]', '{}', 0)"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            _assert_saved_recipe_shape(conn, "migration 0124")
            assert conn.execute(
                "SELECT name, workflow_key, workflow_id, models FROM saved_recipe"
            ).fetchall() == [("a look", "a-key", None, None)]


def test_0126_adds_run_workflow_id_on_a_fresh_and_a_populated_vault():
    """The column and its index arrive either way; existing pictures are NULL.

    NULL is right for every picture the upgrade finds: no manual workflow
    existed to make one.
    """

    def shape(conn):
        columns = {row[1] for row in conn.execute("PRAGMA table_info(picture)")}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(picture)")}
        return "run_workflow_id" in columns, "ix_picture_run_workflow_id" in indexes

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert shape(conn) == (True, True), "the baseline's create_all()"

        down = run_alembic(
            ["downgrade", "0125_refile_recipes_off_hand_made_workflows"],
            db_url,
            MIGRATIONS_DIR,
        )
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert shape(conn) == (False, False)
            insert_minimal_row(conn, "picture", file_path="before.png")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert shape(conn) == (True, True), "migration 0126"
            assert conn.execute(
                "SELECT file_path, run_workflow_id FROM picture"
            ).fetchall() == [("before.png", None)]


def test_0127_adds_run_workflow_version_once_on_a_fresh_and_a_populated_vault():
    """The column arrives either way, existing pictures read NULL (not known),
    and a second upgrade over a vault that has it is a no-op."""

    def has_column(conn):
        return "run_workflow_version" in {
            row[1] for row in conn.execute("PRAGMA table_info(picture)")
        }

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert has_column(conn), "the baseline's create_all()"

        down = run_alembic(
            ["downgrade", "0126_add_picture_run_workflow_id"], db_url, MIGRATIONS_DIR
        )
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert not has_column(conn)
            insert_minimal_row(conn, "picture", file_path="before.png")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert has_column(conn), "migration 0127"
            assert conn.execute(
                "SELECT file_path, run_workflow_version FROM picture"
            ).fetchall() == [("before.png", None)]
            # Stamped back with the column still there: the guard makes the
            # re-run a no-op rather than a duplicate-column error.
            conn.execute(
                "UPDATE alembic_version SET version_num = ?",
                ("0126_add_picture_run_workflow_id",),
            )
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0133_adds_mouse_preferences_on_a_fresh_and_a_populated_vault():
    """Both columns arrive either way, an existing user reads NULL (the model
    default: double-click, wheel zooms), and a re-run is a no-op."""
    columns = ("grid_open_gesture", "viewer_wheel_action")

    def has_columns(conn):
        present = {row[1] for row in conn.execute("PRAGMA table_info(user)")}
        return set(columns) <= present

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert has_columns(conn), "the baseline's create_all()"

        down = run_alembic(
            ["downgrade", "0132_add_picture_pending_person"], db_url, MIGRATIONS_DIR
        )
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert not has_columns(conn)
            insert_minimal_row(conn, "user", username="owner")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert has_columns(conn), "migration 0133"
            assert conn.execute(
                "SELECT username, grid_open_gesture, viewer_wheel_action FROM user"
            ).fetchall() == [("owner", None, None)]
            conn.execute(
                "UPDATE alembic_version SET version_num = ?",
                ("0132_add_picture_pending_person",),
            )
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0140_drops_picture_unseen_and_its_index_keeping_the_pictures():
    """The column and its partial index go, a picture flagged unseen survives
    the drop, and a re-run is a no-op."""
    before = "0139_add_keep_workflow_on_export"

    def unseen_parts(conn):
        cols = {row[1] for row in conn.execute("PRAGMA table_info(picture)")}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(picture)")}
        return "unseen" in cols, "ix_picture_unseen" in indexes

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert unseen_parts(conn) == (False, False), "the baseline"

        down = run_alembic(["downgrade", before], db_url, MIGRATIONS_DIR)
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert unseen_parts(conn) == (True, True)
            insert_minimal_row(conn, "picture", file_path="a.png", unseen=1)
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert unseen_parts(conn) == (False, False), "migration 0140"
            assert conn.execute("SELECT file_path FROM picture").fetchall() == [
                ("a.png",)
            ]
            conn.execute("UPDATE alembic_version SET version_num = ?", (before,))
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0139_adds_keep_workflow_on_export_on_a_fresh_and_a_populated_vault():
    """The column arrives either way, an existing user reads NULL (strip), and
    a re-run is a no-op."""
    before = "0138_add_picture_unseen"

    def has_column(conn):
        present = {row[1] for row in conn.execute("PRAGMA table_info(user)")}
        return "keep_workflow_on_export" in present

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert has_column(conn), "the baseline's create_all()"

        down = run_alembic(["downgrade", before], db_url, MIGRATIONS_DIR)
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert not has_column(conn)
            insert_minimal_row(conn, "user", username="owner")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert has_column(conn), "migration 0139"
            assert conn.execute(
                "SELECT username, keep_workflow_on_export FROM user"
            ).fetchall() == [("owner", None)]
            conn.execute("UPDATE alembic_version SET version_num = ?", (before,))
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0136_adds_comfyui_connections_and_keeps_the_saved_address():
    """The column arrives either way and an existing user's ``comfyui_url`` is
    left as it was, reading NULL for the list (one connection, #2167)."""

    def has_column(conn):
        return "comfyui_connections" in {
            row[1] for row in conn.execute("PRAGMA table_info(user)")
        }

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert has_column(conn), "the baseline's create_all()"

        before = "0135_add_training_presets_auto_check"
        down = run_alembic(["downgrade", before], db_url, MIGRATIONS_DIR)
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert not has_column(conn)
            insert_minimal_row(
                conn, "user", username="owner", comfyui_url="http://127.0.0.1:8188/"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert has_column(conn), "migration 0136"
            assert conn.execute(
                "SELECT comfyui_url, comfyui_connections FROM user"
            ).fetchall() == [("http://127.0.0.1:8188/", None)]
            conn.execute("UPDATE alembic_version SET version_num = ?", (before,))
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0144_adds_review_source_and_existing_reviews_read_near_neighbor():
    """Both columns arrive on a fresh and a populated vault, and a review made
    before the column existed reads the only source there was."""
    columns = ("source", "candidate_limit")

    def present_columns(conn):
        return {row[1] for row in conn.execute("PRAGMA table_info(review)")}

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert set(columns) <= present_columns(conn), "the baseline's create_all()"

        down = run_alembic(
            ["downgrade", "0143_add_whats_changed"], db_url, MIGRATIONS_DIR
        )
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            for column in columns:
                assert column not in present_columns(conn), column
            insert_minimal_row(conn, "review", tag="blurry")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute(
                "SELECT tag, source, candidate_limit FROM review"
            ).fetchall() == [("blurry", "near_neighbor", None)]


def test_0143_adds_whats_changed_on_a_fresh_and_a_populated_vault():
    """Both columns arrive either way, an existing user reads NULL (never seen,
    nothing done), and a re-run is a no-op."""
    columns = ("last_seen_version", "whats_changed")

    def present_columns(conn):
        return {row[1] for row in conn.execute("PRAGMA table_info(user)")}

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert set(columns) <= present_columns(conn), "the baseline's create_all()"

        down = run_alembic(
            ["downgrade", "0142_recompute_smart_score_for_face_resolution"],
            db_url,
            MIGRATIONS_DIR,
        )
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            # Each column on its own: a downgrade that drops only one leaves
            # the other behind, which a combined check would not see.
            for column in columns:
                assert column not in present_columns(conn), column
            insert_minimal_row(conn, "user", username="owner")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            for column in columns:
                assert column in present_columns(conn), column
            assert conn.execute(
                "SELECT username, last_seen_version, whats_changed FROM user"
            ).fetchall() == [("owner", None, None)]
            conn.execute(
                "UPDATE alembic_version SET version_num = ?",
                ("0142_recompute_smart_score_for_face_resolution",),
            )
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0152_adds_guide_welcome_seen_to_a_populated_vault():
    """The column arrives on an existing user as NULL (never welcomed), the
    downgrade drops it, and a re-run is a no-op."""
    previous = "0151_add_studio"

    def present_columns(conn):
        return {row[1] for row in conn.execute("PRAGMA table_info(user)")}

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        down = run_alembic(["downgrade", previous], db_url, MIGRATIONS_DIR)
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert "guide_welcome_seen" not in present_columns(conn)
            insert_minimal_row(conn, "user", username="owner")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute(
                "SELECT username, guide_welcome_seen FROM user"
            ).fetchall() == [("owner", None)]
            conn.execute("UPDATE alembic_version SET version_num = ?", (previous,))
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0161_adds_stack_cover_order_to_a_populated_vault():
    """The column arrives on an existing user as NULL (the default order), the
    downgrade drops it, and a re-run is a no-op."""
    previous = "0160_add_skin_detail_tables"

    def present_columns(conn):
        return {row[1] for row in conn.execute("PRAGMA table_info(user)")}

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        down = run_alembic(["downgrade", previous], db_url, MIGRATIONS_DIR)
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert "stack_cover_order" not in present_columns(conn)
            insert_minimal_row(conn, "user", username="owner")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute(
                "SELECT username, stack_cover_order FROM user"
            ).fetchall() == [("owner", None)]
            conn.execute("UPDATE alembic_version SET version_num = ?", (previous,))
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0173_adds_undesired_tags_to_a_populated_vault():
    """The column arrives on an existing user as NULL (no tags), the downgrade
    drops it, and a re-run is a no-op."""
    previous = "0172_update_saved_freckle_rules"

    def present_columns(conn):
        return {row[1] for row in conn.execute("PRAGMA table_info(user)")}

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        down = run_alembic(["downgrade", previous], db_url, MIGRATIONS_DIR)
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert "undesired_tags" not in present_columns(conn)
            insert_minimal_row(conn, "user", username="owner")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute(
                "SELECT username, undesired_tags FROM user"
            ).fetchall() == [("owner", None)]
            conn.execute("UPDATE alembic_version SET version_num = ?", (previous,))
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0145_adds_control_state_to_a_populated_vault():
    """The column arrives, an existing suggestion reads as not a control, and a
    re-run is a no-op."""
    previous = "0144_add_review_source"

    def columns(conn, table):
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        down = run_alembic(["downgrade", previous], db_url, MIGRATIONS_DIR)
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert "control_state" not in columns(conn, "tag_suggestion")
            insert_minimal_row(conn, "picture", id=1)
            insert_minimal_row(conn, "tag_suggestion", id=1, picture_id=1, tag="t")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute(
                "SELECT control_state FROM tag_suggestion"
            ).fetchall() == [(None,)]
            conn.execute("UPDATE alembic_version SET version_num = ?", (previous,))
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0147_adds_building_to_a_populated_vault_as_finished_sets():
    """The column arrives, an existing set reads as finished (null), and a
    re-run is a no-op."""
    previous = "0146_add_character_reference_cluster"

    def columns(conn, table):
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        down = run_alembic(["downgrade", previous], db_url, MIGRATIONS_DIR)
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert "building" not in columns(conn, "pictureset")
            insert_minimal_row(conn, "pictureset", id=1, name="Old set")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT building FROM pictureset").fetchall() == [
                (None,)
            ]
            conn.execute("UPDATE alembic_version SET version_num = ?", (previous,))
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0128_adds_prompt_match_once_on_a_fresh_and_a_populated_vault():
    """Column and probe index arrive either way, existing pictures read NULL
    (not scored), and a second upgrade over a vault that has both is a no-op."""

    def shape(conn):
        columns = {row[1] for row in conn.execute("PRAGMA table_info(picture)")}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(picture)")}
        return "prompt_match" in columns, "ix_picture_prompt_match_missing" in indexes

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert shape(conn) == (True, True), "the baseline's create_all()"

        down = run_alembic(
            ["downgrade", "0127_add_picture_run_workflow_version"],
            db_url,
            MIGRATIONS_DIR,
        )
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert shape(conn) == (False, False)
            insert_minimal_row(conn, "picture", file_path="before.png")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert shape(conn) == (True, True), "migration 0128"
            assert conn.execute(
                "SELECT file_path, prompt_match FROM picture"
            ).fetchall() == [("before.png", None)]
            conn.execute(
                "UPDATE alembic_version SET version_num = ?",
                ("0127_add_picture_run_workflow_version",),
            )
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0129_hands_back_every_video_and_no_still():
    """A video's container is read for its workflow now, so each is re-offered.

    Both markers are cleared because the extraction finder selects on
    ``workflow_hash_version`` with a hub and on ``comfyui_models`` without one,
    and a NULL ``comfyui_models`` is what lets the revisit write the prompt and
    models it finds. A still keeps both.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        scanned = dict(workflow_hash_version="v2", comfyui_models="[]")
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            insert_minimal_row(
                conn, "picture", file_path="clip.mp4", is_video=1, **scanned
            )
            insert_minimal_row(
                conn, "picture", file_path="still.png", is_video=0, **scanned
            )
            conn.execute(
                "UPDATE alembic_version SET version_num = "
                "'0128_add_picture_prompt_match'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    "SELECT file_path, workflow_hash_version, comfyui_models "
                    "FROM picture"
                )
            }
        assert rows == {"clip.mp4": (None, None), "still.png": ("v2", "[]")}


def test_0130_hands_back_a_picture_with_a_graph_and_no_prompt():
    """The prompt reader follows more graphs now, so the ones it gave up on are
    re-offered: a picture with a graph and no prompt. One that has its prompt,
    and one that carries no graph at all, keep both markers.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        scanned = dict(workflow_hash_version="v2", comfyui_models="[]")
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            insert_minimal_row(
                conn,
                "picture",
                file_path="no-prompt.mp4",
                workflow_instance_hash="a" * 64,
                **scanned,
            )
            insert_minimal_row(
                conn,
                "picture",
                file_path="prompted.png",
                workflow_instance_hash="b" * 64,
                comfyui_positive_prompt="a castle",
                **scanned,
            )
            insert_minimal_row(conn, "picture", file_path="photo.jpg", **scanned)
            conn.execute(
                "UPDATE alembic_version SET version_num = "
                "'0129_rescan_videos_for_embedded_workflows'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    "SELECT file_path, workflow_hash_version, comfyui_models "
                    "FROM picture"
                )
            }
        assert rows == {
            "no-prompt.mp4": (None, None),
            "prompted.png": ("v2", "[]"),
            "photo.jpg": ("v2", "[]"),
        }


def test_0131_rescores_only_pictures_carrying_malformed_eyes():
    """A picture with the tag applied, or a human POS for it, loses its cached
    score; one with only an unapplied model prediction, or another tag, keeps it.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            for name in ("tagged", "human-pos", "predicted-only", "teeth"):
                insert_minimal_row(
                    conn, "picture", file_path=f"{name}.png", smart_score=3.0
                )
            ids = dict(conn.execute("SELECT file_path, id FROM picture"))
            insert_minimal_row(
                conn, "tag", picture_id=ids["tagged.png"], tag="Malformed Eyes"
            )
            insert_minimal_row(
                conn, "tag", picture_id=ids["teeth.png"], tag="malformed teeth"
            )
            insert_minimal_row(
                conn,
                "tag_prediction",
                picture_id=ids["human-pos.png"],
                tag="malformed eyes",
                label_source="human",
                label_state="POS",
            )
            insert_minimal_row(
                conn,
                "tag_prediction",
                picture_id=ids["predicted-only.png"],
                tag="malformed eyes",
                confidence=0.9,
            )
            conn.execute(
                "UPDATE alembic_version SET version_num = "
                "'0130_rescan_pictures_with_a_graph_and_no_prompt'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            scores = dict(conn.execute("SELECT file_path, smart_score FROM picture"))
        assert scores == {
            "tagged.png": None,
            "human-pos.png": None,
            "predicted-only.png": 3.0,
            "teeth.png": 3.0,
        }


def test_0125_resets_only_recipes_on_a_hand_made_workflow():
    """A hand-made group id goes back to NULL for re-filing; an automatic id
    and an already-NULL one are left as they are."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        assert run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR).returncode == 0
        down = run_alembic(
            ["downgrade", "0124_saved_recipe_models_and_workflow_id"],
            db_url,
            MIGRATIONS_DIR,
        )
        assert down.returncode == 0, down.stderr
        automatic = "auto:" + "a" * 64
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.executemany(
                "INSERT INTO saved_recipe (name, position, workflow_key, prompt, "
                "loras, overrides, keep_seed, workflow_id) "
                "VALUES (?, ?, 'k', '', '[]', '{}', 0, ?)",
                [("auto", 0, automatic), ("group", 1, "b" * 32), ("none", 2, None)],
            )
            conn.commit()
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert dict(conn.execute("SELECT name, workflow_id FROM saved_recipe")) == {
                "auto": automatic,
                "group": None,
                "none": None,
            }


def test_the_migration_chain_has_exactly_one_head():
    """The v1.8.1 merge left two 0086 revisions; only one may be a head.

    ``0086_reissue_api_tokens`` has already run on released v1.8.1 installs, so
    it keeps its identifier and its parent, and ``0086_add_operation_log`` (1.9
    only, unreleased) was re-pointed onto it. A second head here means that
    splice was undone.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_url = f"sqlite:///{os.path.join(tmp, 'test_vault.db')}"
        result = run_alembic(["heads"], db_url, MIGRATIONS_DIR)
        assert result.returncode == 0, (
            f"alembic heads failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )
        heads = [line for line in result.stdout.splitlines() if "(head)" in line]
        assert len(heads) == 1, f"expected exactly one head, got: {heads}"


def test_alembic_0094_adds_telemetry_consent_columns_defaulting_off():
    """An existing install upgrading in must land with every category off.

    The columns are added nullable, so the pre-existing user row reads NULL for
    all five; ``serialize_user_config`` maps NULL to the model default. This
    asserts the DDL half of that: the columns exist, the row survives, and
    nothing was written that could read as consent.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test_vault.db")
        db_url = f"sqlite:///{db_path}"

        # A real pre-0094 install: upgrade to the parent revision, then plant a
        # user row the way an existing owner account would look.
        up = run_alembic(
            ["upgrade", "0093_invalidate_stackcohesion_inputs"],
            db_url,
            MIGRATIONS_DIR,
        )
        assert up.returncode == 0, (
            f"upgrade to 0093 failed:\nstdout: {up.stdout}\nstderr: {up.stderr}"
        )

        expected = {
            "telemetry_send_install_id",
            "telemetry_send_feature_usage",
            "telemetry_send_error_reports",
            "telemetry_send_hardware_profile",
            "telemetry_consent_prompted",
        }

        conn = sqlite3.connect(db_path)
        try:
            # The 0001 baseline builds `user` with SQLModel.metadata.create_all,
            # so a fresh DB already carries every *current* model column. Drop
            # the five back off to reproduce the shape a real pre-0094 install
            # actually has on disk. Otherwise this asserts nothing.
            for column in sorted(expected):
                conn.execute(f"ALTER TABLE user DROP COLUMN {column}")

            # Fill every remaining NOT NULL column that has no default, derived
            # from the live schema rather than hardcoded, so a future NOT NULL
            # addition does not silently break this test's setup.
            required = [
                row[1]
                for row in conn.execute("PRAGMA table_info(user)")
                if row[3] and row[4] is None and not row[5]
            ]
            names = ["id", "username", "password_hash"] + [
                name
                for name in required
                if name not in {"id", "username", "password_hash"}
            ]
            values = [1, "owner", "x"] + [0] * (len(names) - 3)
            conn.execute(
                "INSERT INTO user ({}) VALUES ({})".format(
                    ", ".join(names), ", ".join("?" * len(names))
                ),
                values,
            )
            conn.commit()
        finally:
            conn.close()

        head = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert head.returncode == 0, (
            f"upgrade to head failed:\nstdout: {head.stdout}\nstderr: {head.stderr}"
        )

        conn = sqlite3.connect(db_path)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(user)")}
            assert expected <= columns, (
                f"missing telemetry columns: {expected - columns}"
            )

            row = conn.execute(
                "SELECT {} FROM user WHERE id = 1".format(", ".join(sorted(expected)))
            ).fetchone()
            assert row is not None, "the existing user row did not survive the upgrade"
            # NULL, never 1: nothing in the upgrade may look like an opt-in.
            assert all(value is None for value in row), (
                f"telemetry columns were pre-populated on upgrade: {row}"
            )
        finally:
            conn.close()


_E2E_FIXTURE = os.path.join(_PROJECT_ROOT, "test-data", "images", "vault.db")


def test_a_populated_library_upgrades_through_the_picture_table_rebuild():
    """A vault with rows must survive migration 0080's rebuild of ``picture``.

    ``op.batch_alter_table`` is the only way SQLite can drop a column: it
    copies the table, ``DROP``s the original and renames. The vault engine runs
    with ``PRAGMA foreign_keys=ON`` (``database.init_database``), so that
    ``DROP`` raises "FOREIGN KEY constraint failed" as soon as any row
    references the table - which is every real library, and the committed e2e
    fixture. It brought the whole `e2e` lane down: the server could not boot.

    A fresh database has nothing referencing ``picture``, so `upgrade head` on
    an empty file passes either way; only a populated upgrade catches this.
    The fixture is used because it is the artefact that actually failed, and
    the e2e job already treats its absence as a coverage failure.

    Goes through ``VaultDatabase`` deliberately: the standalone
    ``PIXLSTASH_DB_URL`` path builds its engine from ``alembic.ini`` with no
    connect listener, so FK enforcement is off there and the defect is
    invisible.
    """
    from pixlstash.database import VaultDatabase

    assert os.path.isfile(_E2E_FIXTURE), (
        f"committed e2e fixture missing at {_E2E_FIXTURE}"
    )

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        shutil.copyfile(_E2E_FIXTURE, db_path)
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            before = conn.execute("SELECT COUNT(*) FROM picture").fetchone()[0]
        assert before > 0, "fixture must carry pictures for this to mean anything"

        db = VaultDatabase(db_path)
        try:
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                after = conn.execute("SELECT COUNT(*) FROM picture").fetchone()[0]
                # The rebuild copies rows; losing them would be the other
                # failure mode of suspending enforcement around it.
                assert after == before
                violations = conn.execute("PRAGMA foreign_key_check").fetchall()
                assert violations == []

            # Enforcement must be back on for the connection the app then uses;
            # a suspension that leaked would disable it for the whole session.
            enabled = db.run_immediate_read_task(
                lambda session: session.exec(text("PRAGMA foreign_keys")).one()[0]
            )
            assert enabled == 1
        finally:
            db.close()


def test_an_upgrade_needs_room_for_the_database_and_half_again(monkeypatch):
    """A migration rewrites the only copy of the library, so it is refused
    before any step runs unless the database's volume holds its size and half
    again. A database at the newest revision is not checked."""
    from pixlstash.database import VaultDatabase
    from pixlstash.startup_checks import StartupCheckError

    asked = []
    free = {"bytes": 0}

    def disk_usage(path):
        asked.append(path)
        return shutil._ntuple_diskusage(total=1, used=1, free=free["bytes"])

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        shutil.copyfile(_E2E_FIXTURE, db_path)
        size = os.path.getsize(db_path)
        needed = size + size // 2

        def revision():
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                return conn.execute(
                    "SELECT version_num FROM alembic_version"
                ).fetchone()

        before = revision()
        free["bytes"] = needed - 1
        with pytest.raises(StartupCheckError) as refused:
            VaultDatabase(db_path)
        assert f"requires >= {math.ceil(needed / 2**20)} MB" in str(refused.value)
        assert asked == [tmp]
        assert revision() == before

        free["bytes"] = needed
        VaultDatabase(db_path).close()

        free["bytes"] = 0
        asked.clear()
        VaultDatabase(db_path).close()
        assert asked == []


def test_an_upgrade_counts_committed_pages_still_in_the_wal(monkeypatch):
    """Pages that no checkpoint has copied into the database file yet are
    part of the database a migration rewrites, so they count towards its
    size."""
    from pixlstash.database import VaultDatabase
    from pixlstash.startup_checks import StartupCheckError

    free = {"bytes": 0}
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda path: shutil._ntuple_diskusage(total=1, used=1, free=free["bytes"]),
    )
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        shutil.copyfile(_E2E_FIXTURE, db_path)
        # The open holder keeps the writer's close from checkpointing.
        with contextlib.closing(sqlite3.connect(db_path)) as holder:
            holder.execute("PRAGMA journal_mode=WAL")
            with contextlib.closing(sqlite3.connect(db_path)) as writer:
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("CREATE TABLE ballast (data BLOB)")
                writer.execute("INSERT INTO ballast VALUES (zeroblob(8388608))")
                writer.commit()
            (page_size,) = holder.execute("PRAGMA page_size").fetchone()
            (pages,) = holder.execute("PRAGMA page_count").fetchone()
            size = page_size * pages
            needed = size + size // 2
            free["bytes"] = needed - 1
            file_size = os.path.getsize(db_path)
            assert file_size + file_size // 2 <= free["bytes"]

            with pytest.raises(
                StartupCheckError, match=f"requires >= {math.ceil(needed / 2**20)} MB"
            ):
                VaultDatabase(db_path)


def test_a_newer_vault_opens_on_a_full_volume(monkeypatch):
    """A vault a newer build left at a revision this one does not know opens
    as it is, without migrating (``schema_compat``), so the free space a
    migration needs does not stop it."""
    from pixlstash.database import VaultDatabase

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        VaultDatabase(db_path).close()
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE alembic_version SET version_num = '9999_from_a_newer_build'"
            )
            conn.commit()
        monkeypatch.setattr(
            shutil,
            "disk_usage",
            lambda path: shutil._ntuple_diskusage(total=1, used=1, free=0),
        )

        VaultDatabase(db_path).close()


def test_a_vault_without_a_version_table_needs_room_too(monkeypatch):
    """A database without an Alembic version table is stamped and upgraded
    through every migration, so it needs the same free space first."""
    from pixlstash.database import VaultDatabase
    from pixlstash.startup_checks import StartupCheckError

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        shutil.copyfile(_E2E_FIXTURE, db_path)
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("DROP TABLE alembic_version")
            conn.commit()
        size = os.path.getsize(db_path)
        needed = size + size // 2
        monkeypatch.setattr(
            shutil,
            "disk_usage",
            lambda path: shutil._ntuple_diskusage(total=1, used=1, free=needed - 1),
        )

        with pytest.raises(
            StartupCheckError, match=f"requires >= {math.ceil(needed / 2**20)} MB"
        ):
            VaultDatabase(db_path)
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert not _has_table(conn, "alembic_version")


def test_a_library_carrying_dangling_rows_still_opens():
    """Orphan rows that predate the run must not stop a library opening.

    ``PRAGMA foreign_key_check`` reports the whole database, and
    ``command.upgrade`` runs on every vault open, so a guard that refuses any
    violation refuses one it did not cause - permanently, with no repair path.
    Rows written before their FK existed, or by any path with enforcement off,
    are exactly that. The committed fixture already ships some (``guest_score``
    -> ``usertoken``); migration 0093 clears those, so this adds one that
    survives to head.

    Goes through ``VaultDatabase`` because that is where it bites: the vault
    engine runs with enforcement on, so the guard is active there.
    """
    from pixlstash.database import VaultDatabase

    assert os.path.isfile(_E2E_FIXTURE), (
        f"committed e2e fixture missing at {_E2E_FIXTURE}"
    )

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        shutil.copyfile(_E2E_FIXTURE, db_path)
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            insert_minimal_row(conn, "quality", id=999999, picture_id=999999)
            conn.commit()
            assert conn.execute("PRAGMA foreign_key_check").fetchall(), (
                "the row must be an actual violation for this to test anything"
            )

        db = VaultDatabase(db_path)
        try:
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                survived = conn.execute(
                    "SELECT COUNT(*) FROM quality WHERE picture_id = 999999"
                ).fetchone()[0]
                # Left alone, not quietly repaired: deleting rows to satisfy a
                # check the run did not fail is its own kind of data loss.
                assert survived == 1
        finally:
            db.close()


def _rows_by_table(conn):
    """Every row of every table, without the column migration 0052 drops."""
    conn.row_factory = sqlite3.Row
    tables = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    rows = {}
    for (table,) in tables.fetchall():
        rows[table] = [dict(row) for row in conn.execute(f'SELECT * FROM "{table}"')]
        for row in rows[table]:
            row.pop("import_excluded", None)
    return rows


def test_a_library_with_deleted_protected_pictures_opens():
    """0052 takes the rows of the pictures it converts along, and no others.

    v1.1.0 to v1.5.3 kept a picture that was deleted for good from a protected
    reference folder as a hidden row, with its tags, faces and scores. 0052
    turns such a row into a deletion record. Foreign keys are off during a
    migration run, so the child rows stayed behind, the check at the end of the
    run refused them, and the library could not be opened.

    Both directions: every other row is the same after 0052, and a library that
    is past 0052 keeps what the person entered when it goes on to head.

    The committed fixture is a library of that age with rows in the tables that
    point at ``picture``, all but the likeness queue.
    """
    from pixlstash.database import VaultDatabase

    converted = {123, 133}
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        shutil.copyfile(_E2E_FIXTURE, db_path)
        result = run_alembic(
            ["upgrade", "0051_deleted_file_log_path_sha"], db_url, MIGRATIONS_DIR
        )
        assert result.returncode == 0, result.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE picture SET deleted = 1, import_excluded = 1 "
                "WHERE id IN (123, 133)"
            )
            # In the Scrapheap, but not deleted for good: it stays.
            conn.execute("UPDATE picture SET deleted = 1 WHERE id = 127")
            conn.execute("UPDATE picture SET source_picture_id = 133 WHERE id = 134")
            insert_minimal_row(conn, "picturelikenessqueue", picture_id=133)
            conn.commit()
            before = _rows_by_table(conn)

        expected = {}
        for table, rows in before.items():
            link = "id" if table == "picture" else "picture_id"
            expected[table] = [
                row
                for row in rows
                if converted.isdisjoint(
                    {row.get(link), row.get("picture_id_a"), row.get("picture_id_b")}
                )
            ]
            if rows and {"picture_id", "picture_id_a"} & rows[0].keys():
                assert len(expected[table]) < len(rows), (
                    f"no {table} row of a converted picture, so it tests nothing"
                )
        for row in expected["picture"]:
            if row["source_picture_id"] in converted:
                row["source_picture_id"] = None

        result = run_alembic(
            ["upgrade", "0052_drop_import_excluded_sentinel"], db_url, MIGRATIONS_DIR
        )
        assert result.returncode == 0, result.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            after = _rows_by_table(conn)
        logged = {row["path_sha"] for row in after.pop("deleted_file_log")}
        assert {
            hashlib.sha256(row["file_path"].encode()).hexdigest()
            for row in before["picture"]
            if row["id"] in converted
        } <= logged
        del expected["deleted_file_log"], expected["alembic_version"]
        del after["alembic_version"]
        assert after.keys() == expected.keys()
        for table, rows in expected.items():
            assert after[table] == rows, f"0052 changed other rows of {table}"

        VaultDatabase(db_path).close()
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            at_head = _rows_by_table(conn)
        for table, columns in {
            "picture": "id file_path description score deleted source_picture_id",
            "tag": "id picture_id tag",
            "face": "id picture_id character_id",
            "picturesetmember": "set_id picture_id",
            "pictureprojectmember": "project_id picture_id",
        }.items():
            past, head = (
                [[row[column] for column in columns.split()] for row in rows[table]]
                for rows in (after, at_head)
            )
            assert head == past, f"a library past 0052 lost or changed {table} rows"


_BREAKING_MIGRATION = '''"""Orphan a character by deleting its project (test fixture only)."""

from alembic import op

revision = "9999_break_a_foreign_key"
down_revision = "{head}"
branch_labels = None
depends_on = None
__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    op.execute("DELETE FROM project WHERE id = 1")


def downgrade() -> None:
    op.execute("INSERT INTO project (id, name) VALUES (1, 'orphan-maker')")
'''


_FAILING_MIGRATION = '''"""Add a column, then fail (test fixture only)."""

import sqlalchemy as sa
from alembic import op

revision = "9999_fail_after_a_column"
down_revision = "{head}"
branch_labels = None
depends_on = None
__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    op.add_column("project", sa.Column("half_applied", sa.Integer()))
    raise RuntimeError("the step after the column failed")


def downgrade() -> None:
    op.drop_column("project", "half_applied")
'''


_RENUMBERING_MIGRATION = '''"""Rebuild a table, its two keys the other way round (test fixture only)."""

from alembic import op

revision = "9999_renumber_foreign_keys"
down_revision = "{head}"
branch_labels = None
depends_on = None
__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    op.execute(
        "CREATE TABLE rebuilt (id INTEGER PRIMARY KEY,"
        " second_id REFERENCES project(id), first_id REFERENCES project(id))"
    )
    op.execute(
        "INSERT INTO rebuilt (id, first_id, second_id)"
        " SELECT id, first_id, second_id FROM two_keys"
    )
    op.execute("DROP TABLE two_keys")
    op.execute("ALTER TABLE rebuilt RENAME TO two_keys")
    # Row 2 only: mend the key that dangled and break the other one.
    op.execute("UPDATE two_keys SET first_id = NULL, second_id = 8 WHERE id = 2")


def downgrade() -> None:
    pass
'''


def _database_at_head_with_a_character_in_a_project(db_path):
    """Upgrade *db_path* to head and give it one valid character -> project row."""
    result = run_alembic(["upgrade", "head"], f"sqlite:///{db_path}", MIGRATIONS_DIR)
    assert result.returncode == 0, (
        f"alembic upgrade head failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
    )
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        insert_minimal_row(conn, "project", id=1, name="orphan-maker")
        insert_minimal_row(conn, "character", id=1, name="orphan", project_id=1)
        conn.commit()
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == [], (
            "the seed rows must be valid, or the guard has nothing new to catch"
        )


@contextlib.contextmanager
def _migration_tree_with(source):
    """A copy of the real migration tree with the migration *source* on top."""
    from alembic.script import ScriptDirectory

    head = ScriptDirectory(
        os.path.join(MIGRATIONS_DIR, "migrations")
    ).get_current_head()

    with tempfile.TemporaryDirectory() as tree:
        shutil.copytree(
            os.path.join(MIGRATIONS_DIR, "migrations"),
            os.path.join(tree, "migrations"),
        )
        shutil.copyfile(
            os.path.join(MIGRATIONS_DIR, "alembic.ini"),
            os.path.join(tree, "alembic.ini"),
        )
        with open(
            os.path.join(tree, "migrations", "versions", "9999_on_top.py"),
            "w",
            encoding="utf-8",
        ) as handle:
            handle.write(source.format(head=head))
        yield tree


def test_a_migration_that_orphans_a_row_is_refused_and_the_run_rolled_back():
    """Suspending enforcement must not let a migration ship a broken database.

    The vault path is the one that can be prevented rather than merely
    reported: Alembic runs on the caller's open connection, so nothing is
    committed until ``_run_migrations`` says so, and the guard rejects the run
    before that happens.
    """
    from alembic import command
    from alembic.config import Config

    from pixlstash.database import create_configured_engine

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        _database_at_head_with_a_character_in_a_project(db_path)

        with _migration_tree_with(_BREAKING_MIGRATION) as tree:
            config = Config(os.path.join(tree, "alembic.ini"))
            config.set_main_option(
                "script_location", f"{tree}/migrations".replace("%", "%%")
            )
            config.set_main_option(
                "sqlalchemy.url", f"sqlite:///{db_path}".replace("%", "%%")
            )

            engine = create_configured_engine(db_path)
            try:
                with engine.connect() as conn:
                    # database._run_migrations inspects the schema first, which
                    # leaves the transaction open and hands Alembic an external
                    # one. Reproduce that, or the rollback under test is not
                    # the one production gets.
                    conn.exec_driver_sql("SELECT 1")
                    assert conn.in_transaction()
                    config.attributes["connection"] = conn

                    raised = None
                    try:
                        command.upgrade(config, "head")
                    except RuntimeError as exc:
                        raised = exc
                    assert raised is not None, "the broken migration was accepted"
                    assert "introduced dangling foreign keys" in str(raised)
            finally:
                engine.dispose()

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert (
                conn.execute("SELECT COUNT(*) FROM project WHERE id = 1").fetchone()[0]
                == 1
            ), "the rejected migration's delete was committed anyway"
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert (
                conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
                != "9999_break_a_foreign_key"
            )


@pytest.mark.parametrize("existing", [True, False], ids=["existing", "new"])
def test_a_migration_that_fails_part_way_leaves_no_schema_change_behind(existing):
    """A schema change made before a run fails must be rolled back with it.

    Otherwise the next start runs the same migration on a half-changed schema
    and fails at the statement that already went through, on every start.
    Only a data change makes the SQLite driver open a transaction, so the run
    under test changes only the schema before it fails. A new library runs
    every migration, so its failure comes after many that succeeded.
    """
    from alembic import command
    from alembic.config import Config

    from pixlstash.database import create_configured_engine

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        if existing:
            _database_at_head_with_a_character_in_a_project(db_path)

        with _migration_tree_with(_FAILING_MIGRATION) as tree:
            config = Config(os.path.join(tree, "alembic.ini"))
            config.set_main_option(
                "script_location", f"{tree}/migrations".replace("%", "%%")
            )

            engine = create_configured_engine(db_path)
            try:
                with engine.connect() as conn:
                    if existing:
                        # As database._run_migrations hands an existing library
                        # over: inspected, with its transaction left open.
                        conn.exec_driver_sql("SELECT 1")
                    config.attributes["connection"] = conn
                    with pytest.raises(RuntimeError, match="the step after the column"):
                        command.upgrade(config, "head")
            finally:
                engine.dispose()

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(project)")}
        assert "half_applied" not in columns, "the failed run's column was committed"


def test_the_standalone_engine_refuses_a_broken_foreign_key_too():
    """The guard must not be gated on enforcement having been on.

    ``alembic.ini`` builds its own engine with no connect listener, so SQLite
    leaves foreign keys off there - and that is the snapshot upgrade path
    (``services/restore/schema_upgrade``), the one migration input that did not
    come from this process. It cannot roll back (each migration commits as it
    goes, with no external transaction), but it must still refuse: its caller
    discards the scratch file it was upgrading.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        _database_at_head_with_a_character_in_a_project(db_path)

        with _migration_tree_with(_BREAKING_MIGRATION) as tree:
            result = run_alembic(["upgrade", "head"], f"sqlite:///{db_path}", tree)

        assert result.returncode != 0, (
            f"the broken migration was accepted:\nstdout: {result.stdout}"
        )
        assert "introduced dangling foreign keys" in result.stderr, result.stderr


def test_a_rebuild_that_renumbers_foreign_keys_is_judged_by_the_column():
    """A dangling row keeps its identity when a rebuild renumbers its key.

    SQLite numbers a table's foreign keys by the order they are written in, and
    a batch rebuild writes them in any order (0080 does so to ``picture``). A
    row that dangled before the run must not count as new for that, or its
    library is refused on some starts and opens on others. Nor may a row the
    run did break pass for the old one because its key took over the number.
    """
    with tempfile.TemporaryDirectory() as tmp:
        kept_path = os.path.join(tmp, "kept.db")
        _database_at_head_with_a_character_in_a_project(kept_path)
        with contextlib.closing(sqlite3.connect(kept_path)) as conn:
            conn.execute(
                "CREATE TABLE two_keys (id INTEGER PRIMARY KEY,"
                " first_id REFERENCES project(id), second_id REFERENCES project(id))"
            )
            conn.execute("INSERT INTO two_keys VALUES (1, 7, 1)")
            conn.commit()
            before = conn.execute("PRAGMA foreign_key_check").fetchall()
        broken_path = os.path.join(tmp, "broken.db")
        shutil.copyfile(kept_path, broken_path)
        with contextlib.closing(sqlite3.connect(broken_path)) as conn:
            conn.execute("UPDATE two_keys SET id = 2")
            conn.commit()

        with _migration_tree_with(_RENUMBERING_MIGRATION) as tree:
            kept, broken = (
                run_alembic(["upgrade", "head"], f"sqlite:///{path}", tree)
                for path in (kept_path, broken_path)
            )

        assert kept.returncode == 0, (
            f"refused for a row the run did not break:\n{kept.stderr}"
        )
        with contextlib.closing(sqlite3.connect(kept_path)) as conn:
            after = conn.execute("PRAGMA foreign_key_check").fetchall()
        assert [row[:3] for row in after] == [row[:3] for row in before]
        assert after != before, "the key must be renumbered to test anything"

        assert broken.returncode != 0, "a row the run broke passed for the old one"
        assert "introduced dangling foreign keys (1 rows)" in broken.stderr


def _scope_triggers(conn):
    return {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' "
            "AND name LIKE 'lib\\_%' ESCAPE '\\'"
        )
    }


def test_0155_scopes_a_populated_vault_to_its_one_library():
    """Existing rows become library 1, a fresh vault guards every declared edge,
    a row naming a parent in another library is refused, and the downgrade
    takes it all back out."""
    import pixlstash.db_models  # noqa: F401
    from sqlmodel import SQLModel

    from pixlstash.library_scope import scope_edges, scope_trigger_names, scoped_tables

    previous = "0154_add_picture_drawn_faces_checked"
    expected_triggers = {
        name
        for child, column, _parent, _pcol in scope_edges(SQLModel.metadata)
        for name in scope_trigger_names(child, column)
    }
    assert len(expected_triggers) > 100

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            # Read from the live models, so an edge added later without its
            # triggers fails here.
            assert _scope_triggers(conn) == expected_triggers

        down = run_alembic(["downgrade", previous], db_url, MIGRATIONS_DIR)
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert _scope_triggers(conn) == set()
            assert "library_id" not in {
                row[1] for row in conn.execute("PRAGMA table_info(picture)")
            }
            insert_minimal_row(conn, "picture", id=7)
            insert_minimal_row(conn, "tag", picture_id=7, tag="cat")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT id FROM library").fetchall() == [(1,)]
            assert conn.execute("SELECT id, library_id FROM picture").fetchall() == [
                (7, 1)
            ]
            assert conn.execute("SELECT tag, library_id FROM tag").fetchall() == [
                ("cat", 1)
            ]
            assert _scope_triggers(conn) == expected_triggers
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                )
            }
            assert {f"ix_{table}_library_id" for table in scoped_tables()} <= indexes

            # An insert that leaves library_id out still lands in library 1.
            insert_minimal_row(conn, "tag", picture_id=7, tag="dog")
            for statement in (
                "INSERT INTO tag (picture_id, tag, library_id) VALUES (7, 'x', 2)",
                "UPDATE tag SET library_id = 2 WHERE tag = 'cat'",
                "UPDATE picture SET library_id = 2 WHERE id = 7",
            ):
                with pytest.raises(sqlite3.IntegrityError, match="another library"):
                    conn.execute(statement)
            with pytest.raises(sqlite3.IntegrityError, match="ck_library_single"):
                conn.execute("INSERT INTO library (id) VALUES (2)")
            assert conn.execute(
                "SELECT tag, library_id FROM tag ORDER BY tag"
            ).fetchall() == [("cat", 1), ("dog", 1)]
            conn.execute("UPDATE alembic_version SET version_num = ?", (previous,))
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def _rowid_tables_without_autoincrement(conn):
    """Tables whose primary key is one INTEGER column of their own (a rowid
    alias, not a foreign key) but which would reuse a deleted row's id."""
    missing = []
    for name, sql in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' AND name != 'alembic_version'"
    ):
        keys = [row for row in conn.execute(f'PRAGMA table_info("{name}")') if row[5]]
        if len(keys) != 1 or keys[0][2].upper() != "INTEGER":
            continue
        if any(
            fk[3] == keys[0][1]
            for fk in conn.execute(f'PRAGMA foreign_key_list("{name}")')
        ):
            continue
        if "AUTOINCREMENT" not in sql.upper():
            missing.append(name)
    return sorted(missing)


def test_the_models_declare_autoincrement_on_every_rowid_table():
    """The baseline's ``create_all()`` is a fresh vault's only definition of a
    table, so the models themselves must carry ``AUTOINCREMENT``; 0156 only
    rebuilds the tables it names.

    Built in a fresh interpreter, as the baseline is: in the test process other
    modules add scratch tables of their own to ``SQLModel.metadata``.
    """
    script = (
        "import sys, pixlstash.db_models\n"
        "from sqlalchemy import create_engine\n"
        "from sqlmodel import SQLModel\n"
        "SQLModel.metadata.create_all(create_engine('sqlite:///' + sys.argv[1]))\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "models.db")
        result = subprocess.run(
            [sys.executable, "-c", script, db_path],
            cwd=_PROJECT_ROOT,
            env={**os.environ, "PYTHONPATH": _PROJECT_ROOT},
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert _rowid_tables_without_autoincrement(conn) == []
            assert {"picture", "project", "pictureset", "character", "tag"} <= {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE sql LIKE '%AUTOINCREMENT%'"
                )
            }


# Columns migrations after 0156 add. The 0156 test leaves exactly these out of
# its comparison, so a column the rebuild itself added would still fail it.
_COLUMNS_ADDED_AFTER_0156 = {
    ("character", "reference_cluster_set_id"),
    ("character", "reference_set_link_id"),
    ("picture", "vanished_at"),
    ("reference_folder", "mount_points"),
    ("user", "stack_cover_order"),
}


def _schema_and_rows(conn, known=None):
    """The schema and rows of every table.

    ``known`` is an earlier result: given one, only its tables and columns are
    reported, so what a later migration adds is not read as a change. An index
    or trigger on a table it did not have, or naming one (a new table's
    triggers on its parent), is left out for the same reason.
    """
    every_table = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT IN ('sqlite_sequence', 'alembic_version')"
        )
    ]
    tables = [t for t in every_table if known is None or t in known["columns"]]
    new_tables = [t for t in every_table if t not in tables]

    def names_a_new_table(row):
        return row[2] in new_tables or any(
            re.search(rf"\b{re.escape(t)}\b", row[3] or "") for t in new_tables
        )

    columns = {
        t: [
            col
            for col in conn.execute(f'PRAGMA table_info("{t}")').fetchall()
            if known is None or col in known["columns"][t]
        ]
        for t in tables
    }
    return {
        "dependents": sorted(
            row
            for row in conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "WHERE type IN ('index', 'trigger', 'view')"
            ).fetchall()
            if not names_a_new_table(row)
            and (known is None or row[1] not in _DEPENDENTS_ADDED_AFTER_0156)
        ),
        "columns": columns,
        "foreign_keys": {
            t: conn.execute(f'PRAGMA foreign_key_list("{t}")').fetchall()
            for t in tables
        },
        # repr, because a NaN score never compares equal to itself.
        "rows": {
            t: repr(
                conn.execute(
                    "SELECT rowid, "
                    + ", ".join(
                        f'"{col[1]}"'
                        for col in columns[t]
                        if (t, col[1]) not in _VALUES_RESET_AFTER_0156
                    )
                    + f' FROM "{t}" ORDER BY rowid'
                ).fetchall()
            )
            for t in tables
        },
    }


# Set tabs on grid cards (#3320). Added on a line of its own so branches that
# add columns in parallel do not all edit the set literal above.
_COLUMNS_ADDED_AFTER_0156 |= {("user", "show_set_tabs")}
_COLUMNS_ADDED_AFTER_0156 |= {("face", "detail_bbox")}
_COLUMNS_ADDED_AFTER_0156 |= {("library_settings", "tagger_adds_to_captions")}
_COLUMNS_ADDED_AFTER_0156 |= {("user", "undesired_tags")}
_COLUMNS_ADDED_AFTER_0156 |= {
    ("tag", "source"),
    ("tag_suggestion", "removed_tag_source"),
}
_COLUMNS_ADDED_AFTER_0156 |= {("character_reference_member", "is_centre")}
_COLUMNS_ADDED_AFTER_0156 |= {("face", "frame_ms")}

# Indexes and triggers a later migration puts on a table 0156 rebuilt, by name.
_DEPENDENTS_ADDED_AFTER_0156 = {"trg_picturestack_drop_when_empty"}
_DEPENDENTS_ADDED_AFTER_0156 |= {"ix_picture_unscored"}

# Columns whose values a data-only migration after 0156 clears, so that a
# finder computes them again. The 0156 test leaves their values out of its row
# comparison; their schema is still compared. Each migration adds its columns
# on a line of its own, beside its own test.
_VALUES_RESET_AFTER_0156: set[tuple[str, str]] = set()


def test_0156_stops_a_populated_library_reusing_deleted_ids():
    """Every rowid table is rebuilt with AUTOINCREMENT, keeping its rows, ids,
    columns, foreign keys, indexes and triggers, and a deleted newest id is no
    longer handed out again.

    Upgrades through ``VaultDatabase`` because that engine enforces foreign keys,
    where a careless ``DROP TABLE`` would cascade.
    """
    from pixlstash.database import VaultDatabase

    assert os.path.isfile(_E2E_FIXTURE), (
        f"committed e2e fixture missing at {_E2E_FIXTURE}"
    )
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        shutil.copyfile(_E2E_FIXTURE, db_path)
        up = run_alembic(
            ["upgrade", "0155_library_id_on_vault_tables"],
            f"sqlite:///{db_path}",
            MIGRATIONS_DIR,
        )
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            missing = _rowid_tables_without_autoincrement(conn)
            assert {"picture", "project", "pictureset", "character"} <= set(missing)
            assert conn.execute("SELECT COUNT(*) FROM picture").fetchone()[0] > 0
            before = _schema_and_rows(conn)

        VaultDatabase(db_path).close()

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            # ``changelog`` is a table from before the baseline that no code
            # reads; the fixture still carries it and 0156 leaves it alone.
            assert _rowid_tables_without_autoincrement(conn) == ["changelog"]
            added = {
                (t, col[1])
                for t in before["columns"]
                for col in conn.execute(f'PRAGMA table_info("{t}")').fetchall()
                if col not in before["columns"][t]
            }
            assert added == _COLUMNS_ADDED_AFTER_0156
            after = _schema_and_rows(conn, known=before)
            for key in before:
                assert after[key] == before[key], f"the rebuild changed {key}"
            sequence = dict(conn.execute("SELECT name, seq FROM sqlite_sequence"))
            newest = conn.execute("SELECT MAX(id) FROM picture").fetchone()[0]
            assert sequence["picture"] == newest

            conn.execute("PRAGMA foreign_keys = ON")
            insert_minimal_row(conn, "project", name="newest")
            gone = conn.execute("SELECT MAX(id) FROM project").fetchone()[0]
            conn.execute("DELETE FROM project WHERE id = ?", (gone,))
            insert_minimal_row(conn, "project", name="next")
            reissued = conn.execute(
                "SELECT id FROM project WHERE name = 'next'"
            ).fetchone()[0]
            assert reissued > gone


def test_0157_gives_a_video_with_no_format_its_extension():
    """A video row with no format gets its extension, upper-cased, as the scan
    and the folder import store it; a row with any other extension keeps none,
    and a row that already has a format keeps it.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            for path in ("clip.mp4", "CLIP.MOV", "clip.flv"):
                insert_minimal_row(conn, "picture", file_path=path, format=None)
            insert_minimal_row(conn, "picture", file_path="kept.mp4", format="MOV")
            conn.execute(
                "UPDATE alembic_version SET version_num = "
                "'0156_autoincrement_vault_ids'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rows = dict(conn.execute("SELECT file_path, format FROM picture"))
        assert rows == {
            "clip.mp4": "MP4",
            "CLIP.MOV": "MOV",
            "clip.flv": None,
            "kept.mp4": "MOV",
        }


def test_0158_clears_the_thumbnail_of_a_turned_tiff_only():
    """A TIFF with an orientation of 2-8 loses its thumbnail size and square
    crop, so the thumbnail sweep renders it again; an upright TIFF and a turned
    JPEG keep theirs.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        rendered = dict(
            thumbnail_width=256,
            thumbnail_height=192,
            square_crop_x=32,
            square_crop_y=0,
            square_crop_side=192,
        )
        seeded = (
            ("turned.tif", "TIFF", 6),
            ("mirrored.tif", "TIF", 2),
            ("transverse.tif", "TIFF", 8),
            ("upright.tif", "TIFF", 1),
            ("unread.tif", "TIFF", None),
            ("turned.jpg", "JPEG", 6),
        )
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            for path, fmt, orientation in seeded:
                insert_minimal_row(
                    conn,
                    "picture",
                    file_path=path,
                    format=fmt,
                    orientation=orientation,
                    **rendered,
                )
            conn.execute(
                "UPDATE alembic_version SET version_num = '0157_backfill_video_format'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    "SELECT file_path, thumbnail_width, thumbnail_height, "
                    "square_crop_x, square_crop_y, square_crop_side FROM picture"
                )
            }
        cleared = (None,) * 5
        kept = (256, 192, 32, 0, 192)
        assert rows == {
            "turned.tif": cleared,
            "mirrored.tif": cleared,
            "transverse.tif": cleared,
            "upright.tif": kept,
            "unread.tif": kept,
            "turned.jpg": kept,
        }


_PICTURE_DATA_0177_CLEARS = dict(
    thumbnail_width=256,
    thumbnail_height=192,
    square_crop_x=32,
    square_crop_y=0,
    square_crop_side=192,
    colour_shares="[1.0]",
    image_embedding=b"\x01\x02",
    aesthetic_score=0.5,
    perceptual_hash="ab" * 8,
    size_bin_index=7,
    text_score=0.25,
    ocr_text="EXIT",
    ocr_words="[]",
    smart_score=3.5,
)
_QUALITY_0177_CLEARS = dict(
    sharpness=0.1,
    edge_density=0.2,
    contrast=0.3,
    brightness=0.4,
    noise_level=0.5,
    colorfulness=0.0,
    luminance_entropy=0.7,
    dominant_hue=0.8,
)


def test_0177_clears_what_was_read_from_a_16_bit_grey_picture_only():
    """Only a 16-bit grey PNG or TIFF loses the thumbnail, embedding, scores,
    read text and quality metrics read from its pixels. Every other picture
    keeps them, and so does a file that is missing or damaged. Descriptions and
    tags stay.
    """
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as ref:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        grey_16 = Image.fromarray(np.full((4, 6), 30000, dtype=np.uint16))
        big_endian = Image.fromarray(np.full((4, 6), 30000, dtype=">u2"))
        in_reference_folder = os.path.join(ref, "scan.tif")
        cleared = {
            "grey16.png": ("PNG", grey_16),
            "grey16.tiff": ("TIFF", big_endian),
            in_reference_folder: ("TIF", grey_16),
        }
        kept = {
            "grey8.png": ("PNG", Image.new("L", (6, 4), 90)),
            "grey8.tiff": ("TIFF", Image.new("L", (6, 4), 90)),
            "colour.png": ("PNG", Image.new("RGB", (6, 4), "red")),
            "photo.jpg": ("JPEG", Image.new("L", (6, 4), 90)),
            "missing.png": ("PNG", None),
            "damaged.png": ("PNG", None),
        }
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            for path, (fmt, img) in (cleared | kept).items():
                if img is not None:
                    img.save(os.path.join(tmp, path))
                insert_minimal_row(
                    conn,
                    "picture",
                    file_path=path,
                    format=fmt,
                    description="A grey hill.",
                    **_PICTURE_DATA_0177_CLEARS,
                )
                (picture_id,) = conn.execute(
                    "SELECT id FROM picture WHERE file_path = ?", (path,)
                ).fetchone()
                insert_minimal_row(
                    conn, "quality", picture_id=picture_id, **_QUALITY_0177_CLEARS
                )
                insert_minimal_row(conn, "tag", picture_id=picture_id, tag="hill")
            conn.execute(
                "UPDATE alembic_version SET version_num = '0176_add_character_reference_centre'"
            )
            conn.commit()
        with open(os.path.join(tmp, "damaged.png"), "wb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n and nothing more")

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        columns = [f"picture.{c}" for c in _PICTURE_DATA_0177_CLEARS]
        columns += [f"quality.{c}" for c in _QUALITY_0177_CLEARS]
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    "SELECT picture.file_path, picture.description, tag.tag, "
                    + ", ".join(columns)
                    + " FROM picture JOIN tag ON tag.picture_id = picture.id"
                    " JOIN quality ON quality.picture_id = picture.id"
                )
            }
        as_seeded = (
            *_PICTURE_DATA_0177_CLEARS.values(),
            *_QUALITY_0177_CLEARS.values(),
        )
        assert rows == {
            path: ("A grey hill.", "hill")
            + ((None,) * len(columns) if path in cleared else as_seeded)
            for path in cleared | kept
        }


def test_0177_does_not_open_a_picture_scored_as_having_colour():
    """A colour score above zero rules a file out, so a library of colour PNGs
    is not read through at start-up. The file here is damaged: opening it
    would log a warning.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            for path, colour in (("colour.png", 0.4), ("grey.png", 0.0)):
                with open(os.path.join(tmp, path), "wb") as handle:
                    handle.write(b"not a png")
                insert_minimal_row(conn, "picture", file_path=path, format="PNG")
                (picture_id,) = conn.execute(
                    "SELECT id FROM picture WHERE file_path = ?", (path,)
                ).fetchone()
                insert_minimal_row(
                    conn, "quality", picture_id=picture_id, colorfulness=colour
                )
            conn.execute(
                "UPDATE alembic_version SET version_num = '0176_add_character_reference_centre'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        assert "grey.png" in up.stderr
        assert "colour.png" not in up.stderr


_REVISION_BEFORE_BOX_TURN = "0163_add_face_detail_bbox"


def _seed_segment_boxes(db_path, pictures, box):
    """Give each picture in *pictures* (``file_path`` -> column overrides) one
    Segment row carrying *box*, and set the vault back to before 0164.
    """
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        for path, columns in pictures.items():
            insert_minimal_row(conn, "picture", file_path=path, **columns)
            (picture_id,) = conn.execute(
                "SELECT id FROM picture WHERE file_path = ?", (path,)
            ).fetchone()
            insert_minimal_row(
                conn, "detection", picture_id=picture_id, bbox=json.dumps(box)
            )
        conn.execute(
            "UPDATE alembic_version SET version_num = ?", (_REVISION_BEFORE_BOX_TURN,)
        )
        conn.commit()


def _segment_boxes(db_path):
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        return {
            path: json.loads(bbox)
            for path, bbox in conn.execute(
                "SELECT picture.file_path, detection.bbox FROM detection "
                "JOIN picture ON picture.id = detection.picture_id"
            )
        }


def test_0164_turns_segment_boxes_onto_the_picture_as_shown():
    """For each orientation 2-8, a photo's Segment box lands on the same pixels
    of the image ``exif_transpose`` turns; a TIFF, a video, an upright photo and
    a photo with no stored size keep the box as stored.
    """
    from PIL import Image, ImageOps

    width, height = 40, 24
    stored_box = [5, 3, 17, 9]
    photo = dict(format="JPEG", is_video=0, width=width, height=height)
    pictures = {f"o{o}.jpg": dict(photo, orientation=o) for o in range(2, 9)}
    pictures.update(
        {
            "turned.tif": dict(photo, format="TIFF", orientation=6),
            "turned.mp4": dict(photo, format="MP4", is_video=1, orientation=6),
            "upright.jpg": dict(photo, orientation=1),
            "unsized.jpg": dict(photo, width=None, orientation=6),
        }
    )
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        _seed_segment_boxes(db_path, pictures, stored_box)

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        boxes = _segment_boxes(db_path)

    expected = dict.fromkeys(
        ("turned.tif", "turned.mp4", "upright.jpg", "unsized.jpg"), stored_box
    )
    for orientation in range(2, 9):
        stored = Image.new("L", (width, height))
        stored.paste(255, stored_box)
        stored.getexif()[0x0112] = orientation
        shown = ImageOps.exif_transpose(stored)
        expected[f"o{orientation}.jpg"] = list(shown.getbbox())
    assert boxes == expected


def test_0164_downgrade_turns_the_boxes_back_and_a_second_upgrade_matches_the_first():
    """Downgrading puts each turned box back where it was stored, so the build
    before 0164 draws it right and upgrading again does not turn it twice.
    """
    stored_box = [5, 3, 17, 9]
    photo = dict(format="JPEG", is_video=0, width=40, height=24)
    pictures = {f"o{o}.jpg": dict(photo, orientation=o) for o in range(1, 9)}
    pictures["turned.tif"] = dict(photo, format="TIFF", orientation=6)
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        _seed_segment_boxes(db_path, pictures, stored_box)
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        turned = _segment_boxes(db_path)

        down = run_alembic(
            ["downgrade", _REVISION_BEFORE_BOX_TURN], db_url, MIGRATIONS_DIR
        )
        assert down.returncode == 0, down.stderr
        assert _segment_boxes(db_path) == dict.fromkeys(pictures, stored_box)

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        assert _segment_boxes(db_path) == turned


def test_0164_leaves_a_segment_row_with_no_box_alone():
    """A Segment row with a NULL box, on a photo whose boxes 0164 turns, is
    kept as it is and does not stop the upgrade.
    """
    photo = dict(format="JPEG", is_video=0, width=40, height=24, orientation=6)
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        _seed_segment_boxes(db_path, {"unboxed.jpg": photo}, [5, 3, 17, 9])
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("UPDATE detection SET bbox = NULL")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT bbox FROM detection").fetchall() == [(None,)]


def test_0164_deletes_the_segment_boxes_of_a_rotated_picture():
    """A picture named by a rotate in the operation log loses its Segment rows,
    whatever its orientation; a picture no rotate names keeps its row.
    """
    box = [5, 3, 17, 9]
    photo = dict(format="JPEG", is_video=0, width=40, height=24)
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        _seed_segment_boxes(
            db_path,
            {
                "rotated.jpg": dict(photo, orientation=6),
                "rotated_upright.jpg": dict(photo, orientation=1),
                "kept.jpg": dict(photo, orientation=1),
            },
            box,
        )
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rotated_ids = [
                picture_id
                for (picture_id,) in conn.execute(
                    "SELECT id FROM picture WHERE file_path LIKE 'rotated%' ORDER BY id"
                )
            ]
            insert_minimal_row(
                conn,
                "operation",
                op_type="pictures.rotate",
                target_ids=json.dumps(rotated_ids),
                status="applied",
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        assert _segment_boxes(db_path) == {"kept.jpg": box}


# 0173 clears the text score of every fixture picture that scored 0.
_VALUES_RESET_AFTER_0156 |= {("picture", "text_score")}


def test_0173_scores_text_again_only_where_it_scored_zero():
    """A text score of exactly 0 goes back to NULL, which the text score finder
    selects; a failed score, a positive one and an unscored picture keep theirs.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        seeded = {
            "page.png": 0.0,
            "failed.png": -1.0,
            "sign.jpg": 0.4,
            "faint.jpg": 0.0001,
            "unscored.jpg": None,
        }
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            for path, score in seeded.items():
                insert_minimal_row(conn, "picture", file_path=path, text_score=score)
            conn.execute(
                "UPDATE alembic_version SET version_num = '0172_update_saved_freckle_rules'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            scores = dict(conn.execute("SELECT file_path, text_score FROM picture"))
        assert scores == {
            "page.png": None,
            "failed.png": -1.0,
            "sign.jpg": 0.4,
            "faint.jpg": 0.0001,
            "unscored.jpg": None,
        }


def test_0165_clears_every_stored_metadata_hash():
    """The hash leaves out the columns PixlStash recalculates, so a hash stored
    before 0165 is cleared and computed again with the current skip set."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            insert_minimal_row(
                conn, "picture", file_path="hashed.png", metadata_hash="ab" * 32
            )
            conn.execute(
                "UPDATE alembic_version "
                "SET version_num = '0164_turn_segment_boxes_upright'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            stored = conn.execute("SELECT metadata_hash FROM picture").fetchall()
        assert stored == [(None,)]


def _freckle_layer_json(draw):
    """A saved freckle layer around a drawing rule, complete enough for apply.check_layer."""
    from pixlstash.skin_detail import (
        apply as A,
        layers as L,
    )  # heavy: the face model loads on import

    return json.dumps(
        dict(
            kind="freckles",
            schema=A.LAYER_SCHEMA,
            draw=draw,
            seeds={"nose": 1, "face": 2, "face_thin": 3, "map_thin": 4},
            map={"sha256": "test-sha", "master_blur_map_px": 1.0},
            **L.FRECKLE_PRESETS["subtle"],
        )
    )


def test_0172_brings_a_saved_freckle_rule_to_the_one_without_nose_rules():
    """A freckle layer saved with the nose rules (nose_fit, underside, part_share, the old density) is rewritten
    to today's shape and draws again, keeping its own by_skin. A layer already in today's shape, a mole layer
    and a row that is not JSON are left as they were."""
    from pixlstash.skin_detail import (
        apply as A,
        layers as L,
    )  # heavy: the face model loads on import

    today = L.default_rule("freckles")
    old = copy.deepcopy(today)
    del old["by_skin"]
    old["nose_fit"] = {
        "density": {"bridge": 1.05, "tip": 1.0},
        "size": {"bridge": 1.18, "tip": 1.0},
        "by_skin": 0.8,
    }
    old["underside"] = {"density": 0.59, "share": 0.52}
    parts = old["nose_scatter"].pop("parts")
    old["nose_scatter"]["part_share"] = {p: 1.0 for p in parts}
    del old["measured"]["density"]["regular_mm"]
    old["measured"]["density"]["coef"] = [
        c + 0.1 for c in old["measured"]["density"]["coef"]
    ]
    with pytest.raises(ValueError, match="not shaped like"):
        A.check_layer(json.loads(_freckle_layer_json(old)))

    kept = {
        "current": ("freckles", _freckle_layer_json(today)),
        "moles": ("moles", json.dumps({"kind": "moles", "moles": []})),
        "broken": ("freckles", "not json"),
    }
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            insert_minimal_row(
                conn,
                "skin_detail_layer",
                name="old",
                kind="freckles",
                layer_json=_freckle_layer_json(old),
            )
            for name, (kind, text) in kept.items():
                insert_minimal_row(
                    conn, "skin_detail_layer", name=name, kind=kind, layer_json=text
                )
            conn.execute(
                "UPDATE alembic_version "
                "SET version_num = '0171_add_tagger_adds_to_captions'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rows = dict(conn.execute("SELECT name, layer_json FROM skin_detail_layer"))

    layer = json.loads(rows.pop("old"))
    A.check_layer(layer)
    assert layer["draw"]["by_skin"] == 0.8
    assert "nose_fit" not in layer["draw"] and "underside" not in layer["draw"]
    assert layer["draw"]["nose_scatter"]["parts"] == parts
    assert layer["draw"]["measured"]["density"] == today["measured"]["density"]
    assert rows == {name: text for name, (_, text) in kept.items()}


def test_0174_adds_tag_source_to_a_populated_vault():
    """The columns arrive with every existing tag as NULL (no backfill), the
    downgrade drops them, and a re-run is a no-op."""
    previous = "0173_add_undesired_tags"

    def present_columns(conn, table="tag"):
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        down = run_alembic(["downgrade", previous], db_url, MIGRATIONS_DIR)
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert "source" not in present_columns(conn)
            assert "removed_tag_source" not in present_columns(conn, "tag_suggestion")
            insert_minimal_row(conn, "picture", id=1, file_path="tagged.png")
            insert_minimal_row(conn, "tag", picture_id=1, tag="typed")
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT tag, source FROM tag").fetchall() == [
                ("typed", None)
            ]
            assert "removed_tag_source" in present_columns(conn, "tag_suggestion")
            conn.execute("UPDATE alembic_version SET version_num = ?", (previous,))
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


def test_0176_adds_reference_centre_to_a_populated_vault():
    """Every saved reference member arrives as no centre, the downgrade drops
    the column with the rows kept, and a re-run is a no-op."""
    previous = "0175_add_picture_vanished_at"

    def present_columns(conn):
        return {
            row[1]
            for row in conn.execute("PRAGMA table_info(character_reference_member)")
        }

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        down = run_alembic(["downgrade", previous], db_url, MIGRATIONS_DIR)
        assert down.returncode == 0, down.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert "is_centre" not in present_columns(conn)
            insert_minimal_row(conn, "character", id=1, name="Ida")
            insert_minimal_row(
                conn, "character_reference_member", character_id=1, picture_id=5
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute(
                "SELECT picture_id, is_centre FROM character_reference_member"
            ).fetchall() == [(5, 0)]
            conn.execute("UPDATE alembic_version SET version_num = ?", (previous,))
            conn.commit()
        again = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert again.returncode == 0, again.stderr


# 0178 hands back the fixture's pictures, none of which was ever scanned.
_VALUES_RESET_AFTER_0156 |= {
    ("picture", "comfyui_models"),
    ("picture", "workflow_hash_version"),
}


def test_0178_hands_back_a_filed_picture_whose_generation_columns_are_empty():
    """An A1111 picture was filed on its recipe with no prompt, model or LoRA
    stored. It is re-offered. One with any of the three stored, and one filed
    on no recipe, keep both markers."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        scanned = dict(
            workflow_hash_version="v2", comfyui_models="[]", comfyui_loras="[]"
        )
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            insert_minimal_row(
                conn,
                "picture",
                file_path="a1111.png",
                workflow_instance_hash="a" * 64,
                **scanned,
            )
            insert_minimal_row(
                conn,
                "picture",
                file_path="prompted.png",
                workflow_instance_hash="b" * 64,
                comfyui_positive_prompt="a castle",
                **scanned,
            )
            insert_minimal_row(
                conn,
                "picture",
                file_path="lora-only.png",
                workflow_instance_hash="c" * 64,
                **{**scanned, "comfyui_loras": '["example-style.safetensors"]'},
            )
            insert_minimal_row(conn, "picture", file_path="photo.jpg", **scanned)
            conn.execute(
                "UPDATE alembic_version SET version_num = '0177_rebuild_16_bit_grey_picture_data'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    "SELECT file_path, workflow_hash_version, comfyui_models "
                    "FROM picture"
                )
            }
        assert rows == {
            "a1111.png": (None, None),
            "prompted.png": ("v2", "[]"),
            "lora-only.png": ("v2", "[]"),
            "photo.jpg": ("v2", "[]"),
        }


def test_0178_hands_back_a_never_scanned_picture_whose_columns_are_empty():
    """A picture checked once without a hub has empty generation columns and
    no scan marker. With a hub, the scan skips columns that are not NULL, so
    its models and prompt were never read; 0178 clears them. A picture scanned
    on no recipe, such as a photo, keeps both markers."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        empty = dict(comfyui_models="[]", comfyui_loras="[]")
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            insert_minimal_row(
                conn,
                "picture",
                file_path="a1111.png",
                workflow_hash_version=None,
                **empty,
            )
            insert_minimal_row(
                conn,
                "picture",
                file_path="prompted.png",
                workflow_hash_version=None,
                comfyui_positive_prompt="a castle",
                **empty,
            )
            insert_minimal_row(
                conn,
                "picture",
                file_path="photo.jpg",
                workflow_hash_version="v2",
                **empty,
            )
            conn.execute(
                "UPDATE alembic_version SET version_num = '0177_rebuild_16_bit_grey_picture_data'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    "SELECT file_path, workflow_hash_version, comfyui_models "
                    "FROM picture"
                )
            }
        assert rows == {
            "a1111.png": (None, None),
            "prompted.png": (None, "[]"),
            "photo.jpg": ("v2", "[]"),
        }


@pytest.mark.parametrize(
    "stamped, missing",
    [
        (
            "0177_rebuild_16_bit_grey_picture_data",
            {
                "character": ["reference_set_link_id", "reference_cluster_set_id"],
                "face": ["frame_ms"],
            },
        ),
        (
            "0179_add_face_frame_ms",
            {"character": ["reference_set_link_id", "reference_cluster_set_id"]},
        ),
        ("0178_add_character_reference_cluster_set", {"face": ["frame_ms"]}),
    ],
)
def test_0180_upgrades_a_library_from_either_line(stamped, missing):
    """Main and develop each went on from 0176. A library stamped on one line
    gets the columns of the other."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            for table, columns in missing.items():
                for column in columns:
                    conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            conn.execute("UPDATE alembic_version SET version_num = ?", (stamped,))
            conn.commit()

        merged = "0180_merge_reference_sets_and_face_frame_time"
        up = run_alembic(["upgrade", merged], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            for table, columns in missing.items():
                present = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                assert set(columns) <= present
            versions = conn.execute("SELECT version_num FROM alembic_version")
            assert versions.fetchall() == [(merged,)]


def test_0179_adds_the_frame_time_empty_and_keeps_every_face():
    """A library from before the column gets it empty, and each face keeps its
    frame number."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("ALTER TABLE face DROP COLUMN frame_ms")
            conn.execute(
                "UPDATE alembic_version SET version_num = "
                "'0178_rescan_a1111_pictures_for_their_models'"
            )
            insert_minimal_row(conn, "picture", id=1, file_path="clip.mp4")
            for frame in (0, 10, 20):
                insert_minimal_row(
                    conn, "face", picture_id=1, frame_index=frame, face_index=0
                )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rows = conn.execute(
                "SELECT frame_index, frame_ms FROM face ORDER BY frame_index"
            ).fetchall()
        assert rows == [(0, None), (10, None), (20, None)]


def test_0181_stores_an_mpo_picture_as_the_jpeg_it_is():
    """The format is repaired, and a "no face" or "no text" mark the passes left
    on an ``.mpo`` file they had skipped is taken off. What was found, what a
    person removed, and every other picture stay.
    """
    no_face = (-1, "buffalo_l")
    removed_by_hand = (-1, None)
    # path, format, ocr_text, face -> format, ocr_text, face, hash
    cases = {
        "skipped.mpo": (("MPO", "", no_face), ("JPEG", None, None, None)),
        "found.mpo": (
            ("MPO", "a sign", (0, "buffalo_l")),
            ("JPEG", "a sign", (0, "buffalo_l"), None),
        ),
        "by-hand.mpo": (
            ("MPO", None, removed_by_hand),
            ("JPEG", None, removed_by_hand, None),
        ),
        # A reference folder's file keeps its name, so the passes read it.
        "folder.jpg": (("MPO", "", no_face), ("JPEG", "", no_face, None)),
        "plain.jpg": (("JPEG", "", no_face), ("JPEG", "", no_face, "h")),
    }
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "vault.db")
        db_url = f"sqlite:///{db_path}"
        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            for path, ((fmt, text, face), _) in cases.items():
                insert_minimal_row(
                    conn,
                    "picture",
                    file_path=path,
                    format=fmt,
                    ocr_text=text,
                    metadata_hash="h",
                )
                (picture_id,) = conn.execute(
                    "SELECT id FROM picture WHERE file_path = ?", (path,)
                ).fetchone()
                insert_minimal_row(
                    conn,
                    "face",
                    picture_id=picture_id,
                    face_index=face[0],
                    model_pack=face[1],
                )
            conn.execute(
                "UPDATE alembic_version SET version_num = '0180_merge_reference_sets_and_face_frame_time'"
            )
            conn.commit()

        up = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert up.returncode == 0, up.stderr

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            rows = {
                path: (fmt, text, None if index is None else (index, pack), digest)
                for path, fmt, text, index, pack, digest in conn.execute(
                    "SELECT file_path, format, ocr_text, face_index, model_pack, "
                    "metadata_hash FROM picture LEFT JOIN face "
                    "ON face.picture_id = picture.id"
                )
            }
    assert rows == {path: expected for path, (_, expected) in cases.items()}
