"""Stop the library reusing deleted row ids: ``AUTOINCREMENT`` on every vault table.

A bare ``INTEGER PRIMARY KEY`` hands out ``max(id) + 1``, so deleting a table's
newest row gives its id to the next insert, and anything that remembered the id
(a project's ``projects/<id>/attachments`` folder, a snapshot, the frontend's
saved state, a finder's in-memory claim) silently names a different row. With
``AUTOINCREMENT`` the high-water mark lives in ``sqlite_sequence`` and an id
issued from now on is never handed out again in this file. The models declare it
(``db_models/__init__.py``), so a fresh vault's baseline already has it; this
rebuilds the tables of an existing one.

SQLite cannot add ``AUTOINCREMENT`` in place, so each table goes through its own
documented rebuild (sqlite.org/lang_altertable.html, section 7): create the new
shape under a temporary name, copy the rows, drop the original, rename, then
re-run the original's stored ``CREATE INDEX`` and ``CREATE TRIGGER`` statements.
Not ``op.batch_alter_table``: it rebuilds from reflection, which drops the
library-scope triggers 0155 put on these tables. The new ``CREATE TABLE`` is the
stored one with only the primary key clause moved inline, and the run refuses
if SQLite then reads back different columns or foreign keys. Copying the rows
with their ids seeds ``sqlite_sequence`` with each table's ``max(id)``, so an id
above it that was deleted before this ran can still be issued once more, and ids
already reused stay as they are. FK enforcement is suspended
and re-checked around the whole run by ``migrations/env.py``.

The table list is frozen here: a table added later declares ``AUTOINCREMENT``
in its own migration, and ``tests/test_migrations.py`` checks a fresh and an
upgraded vault for any rowid table without it.

Revision ID: 0156_autoincrement_vault_ids
Revises: 0155_library_id_on_vault_tables
Create Date: 2026-11-30
"""

import re
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0156_autoincrement_vault_ids"
down_revision: Union[str, None] = "0155_library_id_on_vault_tables"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

# Every vault table whose primary key is one INTEGER column of its own (not a
# foreign key, whose value comes from the parent's sequence).
_TABLES = (
    "character",
    "dedupgroup",
    "dedupscan",
    "dedupverdict",
    "deleted_file_log",
    "detection",
    "external_move_review",
    "face",
    "folder_mapping_commit",
    "guest_score",
    "import_folder",
    "library",
    "library_settings",
    "metadata",
    "mixedstackdismissal",
    "operation",
    "pending_score_invalidation",
    "picture",
    "picture_move",
    "pictureset",
    "picturestack",
    "project",
    "projectattachment",
    "quality",
    "reference_folder",
    "review",
    "saved_recipe",
    "scene",
    "scene_take",
    "snapshot",
    "tag",
    "tag_group",
    "tag_health",
    "tag_prediction",
    "tag_suggestion",
    "tagger_run",
    "user",
    "usertoken",
)

_TEMP_PREFIX = "_autoincrement_rebuild_"


def _sub_once(pattern: str, replacement: str, sql: str, table: str) -> str:
    new_sql, count = re.subn(pattern, replacement, sql, flags=re.IGNORECASE)
    if count != 1:
        raise RuntimeError(
            f"0156: cannot rewrite the primary key of {table}: pattern {pattern!r} "
            f"matched {count} times in {sql!r}"
        )
    return new_sql


def _with_autoincrement(sql: str, table: str, pk: str) -> str:
    """``pk INTEGER NOT NULL, ..., PRIMARY KEY (pk)`` as SQLAlchemy emits it,
    with the key moved inline and ``AUTOINCREMENT`` added. A key already
    inline (``downgrade`` leaves it so) only gains ``AUTOINCREMENT``."""
    col = re.escape(pk)
    inline = rf"([(,]\s*\"?{col}\"?\s+INTEGER(?:\s+NOT\s+NULL)?\s+PRIMARY\s+KEY\b)"
    if re.search(inline, sql, flags=re.IGNORECASE):
        return _sub_once(inline, r"\1 AUTOINCREMENT", sql, table)
    sql = _sub_once(rf",\s*PRIMARY KEY\s*\(\s*\"?{col}\"?\s*\)", "", sql, table)
    return _sub_once(
        rf"([(,]\s*\"?{col}\"?\s+INTEGER\b)",
        r"\1 PRIMARY KEY AUTOINCREMENT",
        sql,
        table,
    )


def _without_autoincrement(sql: str, table: str, pk: str) -> str:
    return _sub_once(r"\s+AUTOINCREMENT\b", "", sql, table)


def _shape(bind, table: str):
    quoted = f'"{table}"'
    return (
        bind.exec_driver_sql(f"PRAGMA table_info({quoted})").all(),
        bind.exec_driver_sql(f"PRAGMA foreign_key_list({quoted})").all(),
    )


def _rebuild(bind, table: str, rewrite) -> None:
    """Rebuild ``table`` from ``rewrite(stored_sql)``, keeping rows, ids,
    indexes and triggers."""
    stored = bind.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).scalar()
    info = bind.exec_driver_sql(f'PRAGMA table_info("{table}")').all()
    pks = [row for row in info if row[5]]
    if len(pks) != 1 or pks[0][2].upper() != "INTEGER":
        raise RuntimeError(f"0156: {table} has no single INTEGER primary key")
    temp = f"{_TEMP_PREFIX}{table}"
    new_sql = rewrite(stored, table, pks[0][1])
    new_sql = _sub_once(
        rf"^\s*CREATE\s+TABLE\s+\"?{re.escape(table)}\"?\s*\(",
        f'CREATE TABLE "{temp}" (',
        new_sql,
        table,
    )
    dependents = [
        row[0]
        for row in bind.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE tbl_name = ? "
            "AND type IN ('index', 'trigger') AND sql IS NOT NULL ORDER BY type, name",
            (table,),
        )
    ]

    bind.exec_driver_sql(f'DROP TABLE IF EXISTS "{temp}"')
    bind.exec_driver_sql(new_sql)
    if _shape(bind, temp) != _shape(bind, table):
        raise RuntimeError(
            f"0156: the rebuilt {table} would not keep its columns and foreign "
            f"keys; refusing. Stored: {stored!r}. Rebuilt: {new_sql!r}"
        )
    columns = ", ".join(f'"{row[1]}"' for row in info)
    bind.exec_driver_sql(
        f'INSERT INTO "{temp}" ({columns}) SELECT {columns} FROM "{table}"'
    )
    bind.exec_driver_sql(f'DROP TABLE "{table}"')
    # Triggers on other tables (0155's library-scope ``_parent`` triggers) name
    # ``table``, which is gone until the rename lands; the modern RENAME
    # re-parses them and refuses. Nothing else names the temporary table, so
    # the legacy rename has nothing to rewrite.
    bind.exec_driver_sql("PRAGMA legacy_alter_table = ON")
    try:
        bind.exec_driver_sql(f'ALTER TABLE "{temp}" RENAME TO "{table}"')
    finally:
        bind.exec_driver_sql("PRAGMA legacy_alter_table = OFF")
    for statement in dependents:
        bind.exec_driver_sql(statement)


def _tables_to_rebuild(bind, want_autoincrement: bool) -> list[str]:
    stored = dict(
        bind.exec_driver_sql(
            "SELECT name, sql FROM sqlite_master WHERE type = 'table'"
        ).all()
    )
    return [
        table
        for table in _TABLES
        # Partial databases used by migration tests lack some tables; a fresh
        # vault's baseline already built them with AUTOINCREMENT.
        if table in stored
        and ("AUTOINCREMENT" in stored[table].upper()) != want_autoincrement
    ]


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    for table in _tables_to_rebuild(bind, want_autoincrement=True):
        _rebuild(bind, table, _with_autoincrement)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    for table in _tables_to_rebuild(bind, want_autoincrement=False):
        _rebuild(bind, table, _without_autoincrement)
