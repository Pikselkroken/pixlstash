"""Which PixlStash builds can open a library.

Every build until this module refuses a vault whose Alembic revision it does
not know, so a library opened once by a newer version is lost to every older
one. From here on, a build opens such a vault as long as it knows the vault's
**floor**: the oldest revision whose code can still use the file. A build
writes its :data:`SCHEMA_FLOOR` into the vault's ``schema_compat`` table each
time it migrates the vault to its head. A build that finds a newer vault whose
floor it knows opens it as it is, and runs no migration on it.

The floor only holds while migrations stay additive: a new column is nullable
or has a server default, a new foreign key cascades or sets null, a new table
is ignored by code that does not know it, and nothing an older build reads is
dropped, renamed or given a new meaning. A migration that must break that
raises :data:`SCHEMA_FLOOR` to its own revision; builds older than it then
refuse the library as before. ``tests/test_schema_compat.py`` fails on a
migration above the floor that drops, renames or alters a column or table.

The hub keeps the same promise its own way: its schema stays at version 2 and
grows only by tables and columns that older builds ignore (``hub/schema.py``).
"""

from __future__ import annotations

from typing import Iterable, Optional

# The newest migration a build older than it cannot follow: 0164 changed what a
# stored Segment box means. Every build that reads the floor knows it.
SCHEMA_FLOOR = "0164_turn_segment_boxes_upright"

_TABLE = "schema_compat"
_FLOOR_KEY = "floor"


def _execute(conn, sql: str, params: tuple = ()):
    """Run *sql* on a sqlite3 or a SQLAlchemy connection."""
    if hasattr(conn, "exec_driver_sql"):
        return conn.exec_driver_sql(sql, params or None)
    return conn.execute(sql, params)


def _has_table(conn, name: str) -> bool:
    row = _execute(
        conn,
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def library_revisions(conn) -> list[str]:
    """The vault's ``alembic_version`` rows; empty when it has no such table."""
    if not _has_table(conn, "alembic_version"):
        return []
    rows = _execute(conn, "SELECT version_num FROM alembic_version").fetchall()
    return [row[0] for row in rows if row[0]]


def read_floor(conn) -> Optional[str]:
    """The floor a build left in the vault, or None when none has."""
    if not _has_table(conn, _TABLE):
        return None
    row = _execute(
        conn, f"SELECT value FROM {_TABLE} WHERE key = ?", (_FLOOR_KEY,)
    ).fetchone()
    return row[0] if row else None


def unknown_revisions(conn, known: Iterable[str]) -> list[str]:
    """The vault's revisions this build does not know: it is newer than this one."""
    known = set(known)
    return [rev for rev in library_revisions(conn) if rev not in known]


def blocking_revisions(conn, known: Iterable[str]) -> list[str]:
    """The vault's revisions that stop this build opening it, or [] if none do.

    A revision this build does not know is no obstacle when this build knows
    the floor that the newer build left behind.
    """
    known = set(known)
    unknown = unknown_revisions(conn, known)
    if unknown and read_floor(conn) in known:
        return []
    return unknown


def write_floor(conn) -> None:
    """Record this build's floor in a vault it has just migrated to its head."""
    # WITHOUT ROWID: a rowid table without AUTOINCREMENT would fail the check
    # 0156 put on every vault table, and a key/value table needs no rowid.
    _execute(
        conn,
        f"CREATE TABLE IF NOT EXISTS {_TABLE} "
        "(key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID",
    )
    _execute(
        conn,
        f"INSERT INTO {_TABLE} (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (_FLOOR_KEY, SCHEMA_FLOOR),
    )
