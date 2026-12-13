"""A library opened by a newer PixlStash stays usable by this one.

A build writes its schema floor into every vault it migrates. A later build's
vault is opened as it is, without migrating, when this build knows that floor,
and refused as before when it does not (pixlstash/schema_compat.py).
"""

import contextlib
import re
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from pixlstash import schema_compat
from pixlstash.database import VaultDatabase
from pixlstash.hub.bootstrap import HubBootstrapError, prevalidate_opened_library
from pixlstash.services.library_switch_service import (
    LibrarySwitchError,
    assert_vault_not_newer,
)
from pixlstash.services.restore.schema_upgrade import (
    _alembic_head_revisions,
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


def _stamp(path, revision, floor=schema_compat.SCHEMA_FLOOR):
    """Make *path* look like a vault a newer build left at *revision*."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE alembic_version SET version_num = ?", (revision,))
        if floor is None:
            conn.execute("DROP TABLE schema_compat")
        else:
            conn.execute(
                "UPDATE schema_compat SET value = ? WHERE key = 'floor'", (floor,)
            )
        conn.commit()


def _revision_and_floor(path):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return schema_compat.library_revisions(conn), schema_compat.read_floor(conn)


def test_migrating_a_vault_records_this_builds_floor(vault):
    revisions, floor = _revision_and_floor(vault)
    assert revisions == sorted(_alembic_head_revisions())
    assert floor == schema_compat.SCHEMA_FLOOR


def test_opening_an_existing_vault_records_the_floor(vault):
    """Every library from before the floor gets one at its next open."""
    with contextlib.closing(sqlite3.connect(vault)) as conn:
        conn.execute("DROP TABLE schema_compat")
        conn.commit()

    VaultDatabase(str(vault)).close()

    assert _revision_and_floor(vault)[1] == schema_compat.SCHEMA_FLOOR


def test_a_newer_vault_with_a_known_floor_opens_as_it_is(vault):
    _stamp(vault, NEWER_REVISION)

    VaultDatabase(str(vault)).close()

    # Not migrated and not restamped: the newer build finds it as it left it.
    assert _revision_and_floor(vault) == ([NEWER_REVISION], schema_compat.SCHEMA_FLOOR)


@pytest.mark.parametrize("floor", ["9998_a_floor_this_build_never_saw", None])
def test_a_newer_vault_without_a_floor_this_build_knows_is_refused(vault, floor):
    _stamp(vault, NEWER_REVISION, floor=floor)

    with pytest.raises(RuntimeError, match=NEWER_REVISION):
        VaultDatabase(str(vault))

    assert _revision_and_floor(vault)[0] == [NEWER_REVISION]


def test_the_switch_check_follows_the_floor(vault):
    assert_vault_not_newer(str(vault))
    _stamp(vault, NEWER_REVISION)
    assert_vault_not_newer(str(vault))
    _stamp(vault, NEWER_REVISION, floor="9998_a_floor_this_build_never_saw")
    with pytest.raises(LibrarySwitchError, match="newer PixlStash"):
        assert_vault_not_newer(str(vault))


def test_the_registered_library_check_follows_the_floor(vault):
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

    _stamp(vault, NEWER_REVISION, floor="9998_a_floor_this_build_never_saw")
    with contextlib.closing(sqlite3.connect(vault)) as conn:
        with pytest.raises(HubBootstrapError, match="newer PixlStash"):
            prevalidate_opened_library(conn, library)


def test_a_newer_snapshot_with_a_known_floor_needs_no_upgrade(vault):
    _stamp(vault, NEWER_REVISION)
    assert _snapshot_schema_is_current(str(vault))

    _stamp(vault, NEWER_REVISION, floor="9998_a_floor_this_build_never_saw")
    assert not _snapshot_schema_is_current(str(vault))


def _upgrade_body(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    match = re.search(r"^def upgrade\(\).*?(?=^def |\Z)", text, re.M | re.S)
    return match.group(0) if match else ""


# Calls that drop, rename or alter something an older build may still read.
_BREAKING = re.compile(
    r"op\.(drop_column|drop_table|alter_column|rename_table|batch_alter_table)\b"
    r"|DROP\s+(TABLE|COLUMN)\b|RENAME\s+(TO|COLUMN)\b",
    re.IGNORECASE,
)

# A migration above the floor that matches _BREAKING and still keeps older
# builds working, with the reason. Empty until one needs it.
_ALLOWED: dict[str, str] = {}


def test_the_floor_is_a_known_revision():
    assert (MIGRATIONS / f"{schema_compat.SCHEMA_FLOOR}.py").is_file()


def test_no_migration_above_the_floor_breaks_an_older_build():
    """A migration newer than SCHEMA_FLOOR must stay additive. One that has to
    drop, rename or alter something raises SCHEMA_FLOOR to its own revision,
    so the builds it breaks refuse the library instead of misreading it."""
    floor_number = schema_compat.SCHEMA_FLOOR.split("_", 1)[0]
    offenders = []
    for path in sorted(MIGRATIONS.glob("[0-9]*.py")):
        if path.stem.split("_", 1)[0] <= floor_number or path.stem in _ALLOWED:
            continue
        found = _BREAKING.search(_upgrade_body(path))
        if found:
            offenders.append(f"{path.name}: {found.group(0)}")
    assert not offenders, (
        "These migrations break builds older than them; raise SCHEMA_FLOOR in "
        f"pixlstash/schema_compat.py to the newest of them: {offenders}"
    )
