"""A library opened by a newer PixlStash stays usable by this one.

A build writes its schema floor, and every revision it knows, into each vault
it migrates. A later build's vault is opened as it is, without migrating, when
this build knows that floor and the writer knew all of this build's revisions.
Otherwise it is refused as before (pixlstash/schema_compat.py).
"""

import ast
import contextlib
import json
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command as alembic_command

from pixlstash import schema_compat
from pixlstash.database import VaultDatabase
from pixlstash.hub.bootstrap import HubBootstrapError, prevalidate_opened_library
from pixlstash.services.library_switch_service import (
    LibrarySwitchError,
    assert_vault_not_newer,
)
from pixlstash.services.restore.schema_upgrade import (
    _alembic_head_revisions,
    _alembic_known_revisions,
    _snapshot_schema_is_current,
)

MIGRATIONS = Path(__file__).resolve().parent.parent / "pixlstash/migrations/versions"
NEWER_REVISION = "9999_from_a_newer_build"


@pytest.fixture(scope="module")
def migrated_vault(tmp_path_factory):
    """One vault migrated to head by this build; each test takes a copy."""
    path = tmp_path_factory.mktemp("schema-compat") / "vault.db"
    VaultDatabase(str(path)).close()
    return path


@pytest.fixture
def vault(migrated_vault, tmp_path):
    path = tmp_path / "vault.db"
    shutil.copy(migrated_vault, path)
    return path


UNKNOWN_FLOOR = "9998_a_floor_this_build_never_saw"


def _stamp(path, revision, floor=schema_compat.SCHEMA_FLOOR, writer="newer"):
    """Make *path* look like a vault another build left at *revision*.

    *writer* is that build: ``newer`` knew every revision this build has,
    ``sibling`` lacks this build's head (a branch beside it), and
    ``unrecorded`` left no list of what it knew.
    """
    ours = set(_alembic_known_revisions())
    revisions = {
        "newer": ours | {revision},
        "sibling": (ours - set(_alembic_head_revisions())) | {revision},
    }.get(writer)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE alembic_version SET version_num = ?", (revision,))
        if floor is None:
            conn.execute("DROP TABLE schema_compat")
        else:
            conn.execute(
                "UPDATE schema_compat SET value = ? WHERE key = 'floor'", (floor,)
            )
            if revisions is None:
                conn.execute("DELETE FROM schema_compat WHERE key = 'revisions'")
            else:
                conn.execute(
                    "UPDATE schema_compat SET value = ? WHERE key = 'revisions'",
                    (json.dumps(sorted(revisions)),),
                )
        conn.commit()


def _revision_and_floor(path):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return schema_compat.library_revisions(conn), schema_compat.read_floor(conn)


def _compat_rows(path):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return dict(conn.execute("SELECT key, value FROM schema_compat").fetchall())


# The ways a vault at an unknown revision must still be refused.
REFUSED = [
    pytest.param({"floor": UNKNOWN_FLOOR}, id="unknown-floor"),
    pytest.param({"floor": None}, id="no-floor"),
    pytest.param({"writer": "sibling"}, id="sibling-branch"),
    pytest.param({"writer": "unrecorded"}, id="writer-revisions-unrecorded"),
]


def test_migrating_a_vault_records_this_builds_floor_and_revisions(vault):
    revisions, floor = _revision_and_floor(vault)
    assert revisions == sorted(_alembic_head_revisions())
    assert floor == schema_compat.SCHEMA_FLOOR
    recorded = json.loads(_compat_rows(vault)["revisions"])
    assert set(recorded) == set(_alembic_known_revisions())


def test_opening_an_existing_vault_records_the_floor(vault):
    """Every library from before the floor gets one at its next open."""
    with contextlib.closing(sqlite3.connect(vault)) as conn:
        conn.execute("DROP TABLE schema_compat")
        conn.commit()

    VaultDatabase(str(vault)).close()

    assert _revision_and_floor(vault)[1] == schema_compat.SCHEMA_FLOOR


def test_only_a_pending_upgrade_tells_the_desktop_shell(vault, monkeypatch, capsys):
    """The desktop shell keeps waiting for a server that prints this record.

    It comes before the upgrade and its end after it. A vault already at head
    prints nothing, so a server that hangs there still falls back.
    """
    monkeypatch.setenv("PIXLSTASH_INSTALL_TYPE", "electron")
    VaultDatabase(str(vault)).close()
    assert "PIXLSTASH_LIBRARY_UPGRADE=" not in capsys.readouterr().err

    older = sorted(set(_alembic_known_revisions()) - set(_alembic_head_revisions()))
    with contextlib.closing(sqlite3.connect(vault)) as conn:
        conn.execute("UPDATE alembic_version SET version_num = ?", (older[-1],))
        conn.commit()

    def upgrade(config, revision):
        # Only where the upgrade runs, not the migrations themselves.
        sys.stderr.write("the upgrade ran\n")

    monkeypatch.setattr(alembic_command, "upgrade", upgrade)
    VaultDatabase(str(vault)).close()

    lines = [
        line
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("PIXLSTASH_LIBRARY_UPGRADE=") or line == "the upgrade ran"
    ]
    assert lines == [
        "PIXLSTASH_LIBRARY_UPGRADE=started",
        "the upgrade ran",
        "PIXLSTASH_LIBRARY_UPGRADE=finished",
    ]


def test_a_newer_vault_with_a_known_floor_opens_as_it_is(vault):
    _stamp(vault, NEWER_REVISION)

    VaultDatabase(str(vault)).close()

    # Not migrated and not restamped: the newer build finds it as it left it.
    assert _revision_and_floor(vault) == ([NEWER_REVISION], schema_compat.SCHEMA_FLOOR)


def test_an_older_build_opening_a_newer_vault_leaves_a_trace(vault):
    _stamp(vault, NEWER_REVISION)

    VaultDatabase(str(vault)).close()

    rows = _compat_rows(vault)
    for head in _alembic_head_revisions():
        assert f"older_open:{head}" in rows


def test_video_faces_lose_their_stamp_once_after_an_older_build(vault):
    """An older build writes a new box into a stamped face and leaves the stamp,
    so after each time it was here no later frame's stamp can be trusted."""

    def stamps(**update):
        with contextlib.closing(sqlite3.connect(vault)) as conn:
            for name, value in update.items():
                conn.execute(f"UPDATE {name} SET {value}")
            conn.commit()
            return [
                row[0]
                for row in conn.execute(
                    "SELECT frame_sampler FROM face ORDER BY frame_index"
                )
            ]

    with contextlib.closing(sqlite3.connect(vault)) as conn:
        conn.executemany(
            "INSERT INTO face (picture_id, frame_index, face_index, frame_sampler) "
            "VALUES (1, ?, 0, 1)",
            [(0,), (10,)],
        )
        conn.commit()
    VaultDatabase(str(vault)).close()
    assert stamps() == [1, 1]

    (head,) = _alembic_head_revisions()
    _stamp(vault, NEWER_REVISION)
    VaultDatabase(str(vault)).close()  # the older build
    assert stamps(alembic_version=f"version_num = '{head}'") == [1, 1]

    VaultDatabase(str(vault)).close()  # the newer build again
    assert stamps() == [1, None]

    # Read by time again since: the next plain open leaves it alone.
    assert stamps(face="frame_sampler = 1") == [1, 1]
    VaultDatabase(str(vault)).close()
    assert stamps() == [1, 1]


@pytest.mark.parametrize("case", REFUSED)
def test_a_vault_this_build_cannot_safely_open_is_refused(vault, case):
    _stamp(vault, NEWER_REVISION, **case)

    with pytest.raises(RuntimeError, match=NEWER_REVISION):
        VaultDatabase(str(vault))

    assert _revision_and_floor(vault)[0] == [NEWER_REVISION]


@pytest.mark.parametrize("case", REFUSED)
def test_the_switch_check_follows_the_floor(vault, case):
    assert_vault_not_newer(str(vault))
    _stamp(vault, NEWER_REVISION)
    assert_vault_not_newer(str(vault))
    _stamp(vault, NEWER_REVISION, **case)
    with pytest.raises(LibrarySwitchError, match="newer PixlStash"):
        assert_vault_not_newer(str(vault))


@pytest.mark.parametrize("case", REFUSED)
def test_the_registered_library_check_follows_the_floor(vault, case):
    with contextlib.closing(sqlite3.connect(vault)) as conn:
        (observed,) = conn.execute(
            "SELECT library_uuid FROM library_settings LIMIT 1"
        ).fetchone() or (None,)
    library = SimpleNamespace(
        vault_uuid=None,
        uuid=observed or "test-library-uuid",
        name="test-library",
        path=str(vault.parent),
        vault_path=str(vault),
    )

    _stamp(vault, NEWER_REVISION)
    with contextlib.closing(sqlite3.connect(vault)) as conn:
        prevalidate_opened_library(conn, library)

    _stamp(vault, NEWER_REVISION, **case)
    with contextlib.closing(sqlite3.connect(vault)) as conn:
        with pytest.raises(HubBootstrapError, match="newer PixlStash"):
            prevalidate_opened_library(conn, library)


@pytest.mark.parametrize("case", REFUSED)
def test_a_newer_snapshot_with_a_known_floor_needs_no_upgrade(vault, case):
    _stamp(vault, NEWER_REVISION)
    assert _snapshot_schema_is_current(str(vault))

    _stamp(vault, NEWER_REVISION, **case)
    assert not _snapshot_schema_is_current(str(vault))


def _forward_source(path: Path) -> str:
    """The migration's source without its ``downgrade()``: the upgrade and
    every helper it may call, wherever in the file they are."""
    text = path.read_text(encoding="utf-8")
    for node in ast.parse(text).body:
        if isinstance(node, ast.FunctionDef) and node.name == "downgrade":
            lines = text.splitlines(keepends=True)
            return "".join(lines[: node.lineno - 1] + lines[node.end_lineno :])
    return text


def _not_null_columns_without_default(source: str) -> list[str]:
    """``op.add_column`` calls adding a NOT NULL column with no server default:
    an older build's INSERT, which never names the column, would fail."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_column"
        ):
            continue
        for column in node.args[1:2]:
            if not isinstance(column, ast.Call):
                continue
            keywords = {kw.arg: kw.value for kw in column.keywords}
            nullable = keywords.get("nullable")
            if (
                isinstance(nullable, ast.Constant)
                and nullable.value is False
                and "server_default" not in keywords
            ):
                found.append(ast.unparse(column))
    return found


# Calls that drop, rename or alter something an older build may still read.
_BREAKING = re.compile(
    r"op\.(drop_column|drop_table|alter_column|rename_table|batch_alter_table)\b"
    r"|DROP\s+(TABLE|COLUMN)\b|RENAME\s+(TO|COLUMN)\b",
    re.IGNORECASE,
)

# A migration above the floor that the checks below flag and that still keeps
# older builds working, with the reason. Empty until one needs it.
_ALLOWED: dict[str, str] = {}


def test_the_floor_is_a_known_revision():
    assert (MIGRATIONS / f"{schema_compat.SCHEMA_FLOOR}.py").is_file()


def test_no_migration_above_the_floor_breaks_an_older_build():
    """A migration newer than SCHEMA_FLOOR must stay additive. One that has to
    drop, rename or alter something raises SCHEMA_FLOOR to its own revision,
    so the builds it breaks refuse the library instead of misreading it."""
    floor_number = schema_compat.SCHEMA_FLOOR.split("_", 1)[0]
    revisions = {path.stem for path in MIGRATIONS.glob("[0-9]*.py")}
    assert set(_ALLOWED) <= revisions, "an _ALLOWED entry names no migration"
    offenders = []
    for path in sorted(MIGRATIONS.glob("[0-9]*.py")):
        if path.stem.split("_", 1)[0] <= floor_number or path.stem in _ALLOWED:
            continue
        source = _forward_source(path)
        found = _BREAKING.search(source)
        if found:
            offenders.append(f"{path.name}: {found.group(0)}")
        offenders.extend(
            f"{path.name}: NOT NULL without a server default: {column}"
            for column in _not_null_columns_without_default(source)
        )
    assert not offenders, (
        "These migrations break builds older than them; raise SCHEMA_FLOOR in "
        f"pixlstash/schema_compat.py to the newest of them: {offenders}"
    )
