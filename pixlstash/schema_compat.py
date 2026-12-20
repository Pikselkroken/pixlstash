"""Which PixlStash builds can open a library.

Every build until this module refuses a vault whose Alembic revision it does
not know, so a library opened once by a newer version is lost to every older
one. From here on, a build opens such a vault as long as it knows the vault's
**floor**: the oldest revision whose code can still use the file. A build
writes its :data:`SCHEMA_FLOOR` into the vault's ``schema_compat`` table each
time it migrates the vault to its head, with every revision that build knows.
A build that finds a vault at a revision it does not know opens it as it is,
and runs no migration on it, only when it knows the floor **and** the writer
knew every revision this build has. The second condition is what tells "a newer
build" from "a sibling": a branch, a renamed release-candidate migration or a
hotfix that added a migration this build lacks. A sibling's vault is refused,
as before, rather than opened without this build's own migration.

An older build that opens a newer vault leaves ``older_open:<its head>`` in the
same table, with the time. It lets a later build find rows an older one wrote
after the newer build's one-off backfills had run
(:func:`forget_older_face_frames`).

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

import json
from datetime import datetime, timezone
from typing import Iterable, Optional

from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)

# The newest migration a build older than it cannot follow: 0164 changed what a
# stored Segment box means. Every build that reads the floor knows it.
SCHEMA_FLOOR = "0164_turn_segment_boxes_upright"

_TABLE = "schema_compat"
_FLOOR_KEY = "floor"
# A JSON array: every revision the build that wrote the floor knew.
_REVISIONS_KEY = "revisions"
_OLDER_OPEN_PREFIX = "older_open:"
# The newest older_open time whose video faces have been looked after.
_FACE_FRAMES_KEY = "face_frames_unstamped_for"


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


def _read(conn, key: str) -> Optional[str]:
    if not _has_table(conn, _TABLE):
        return None
    row = _execute(conn, f"SELECT value FROM {_TABLE} WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def read_floor(conn) -> Optional[str]:
    """The floor a build left in the vault, or None when none has."""
    return _read(conn, _FLOOR_KEY)


def _writer_revisions(conn) -> frozenset[str]:
    """Every revision the build that wrote the floor knew; empty if unrecorded."""
    value = _read(conn, _REVISIONS_KEY)
    try:
        revisions = json.loads(value) if value else []
    except ValueError:
        return frozenset()
    if not isinstance(revisions, list):
        return frozenset()
    return frozenset(rev for rev in revisions if isinstance(rev, str))


def unknown_revisions(conn, known: Iterable[str]) -> list[str]:
    """The vault's revisions this build does not know: it is newer than this one."""
    known = set(known)
    return [rev for rev in library_revisions(conn) if rev not in known]


def blocking_revisions(conn, known: Iterable[str]) -> list[str]:
    """The vault's revisions that stop this build opening it, or [] if none do.

    A revision this build does not know is no obstacle when the vault was
    written by a newer build: one that knew every revision this build knows,
    and left a floor this build knows too.
    """
    known = set(known)
    unknown = unknown_revisions(conn, known)
    if unknown and read_floor(conn) in known and known <= _writer_revisions(conn):
        return []
    return unknown


def write_floor(conn, known: Iterable[str]) -> None:
    """Record this build's floor and every revision it knows (*known*) in a
    vault it has just migrated to its head."""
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
    _execute(
        conn,
        f"INSERT INTO {_TABLE} (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (_REVISIONS_KEY, json.dumps(sorted(known))),
    )


def record_older_open(conn, heads: Iterable[str]) -> None:
    """Leave a mark that a build at *heads* opened this newer vault, and when."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for head in heads:
        _execute(
            conn,
            f"INSERT INTO {_TABLE} (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (f"{_OLDER_OPEN_PREFIX}{head}", now),
        )


def forget_older_face_frames(conn) -> None:
    """Stop trusting video faces' frames after an older build opened the vault.

    A build that reads frames by number writes a new box or embedding into an
    existing ``face`` row and leaves ``frame_sampler`` as it was, so the row
    says it was read by time when it was not. Which rows it wrote is not
    recorded, so every later frame's stamp is cleared, once for each time an
    older build was here. NULL only makes the face refresh compare both reads
    again.
    """
    newest = _execute(
        conn,
        f"SELECT MAX(value) FROM {_TABLE} WHERE key LIKE ?",
        (f"{_OLDER_OPEN_PREFIX}%",),
    ).fetchone()[0]
    if newest is None or newest == _read(conn, _FACE_FRAMES_KEY):
        return
    result = _execute(
        conn,
        "UPDATE face SET frame_sampler = NULL "
        "WHERE frame_index > 0 AND frame_sampler IS NOT NULL",
    )
    logger.info(
        "An older PixlStash opened this library at %s; %d face(s) on later video "
        "frames may have been read by it and will be checked again",
        newest,
        result.rowcount,
    )
    _execute(
        conn,
        f"INSERT INTO {_TABLE} (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (_FACE_FRAMES_KEY, newest),
    )
