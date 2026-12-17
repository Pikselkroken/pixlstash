"""Give every library-scoped table a ``library_id``, and the vault a ``library`` row.

The first step towards several libraries in one vault. ``library`` holds one row,
``id = 1``. Every table
``pixlstash.library_scope`` classes as scoped gets ``library_id INTEGER NOT NULL
DEFAULT 1`` and an index on it. SQLite adds a column with a constant default
without rewriting the table, so existing rows read as library 1 at no cost; only
the indexes are built. Triggers refuse a row that points at a parent in another
library.

Nothing reads ``library_id`` yet. The table and edge lists and the trigger SQL
are frozen here rather than read from the models or ``library_scope``, so a table added later gets its column and
triggers from its own migration; the guardrail checks a fresh vault has them.

Revision ID: 0155_library_id_on_vault_tables
Revises: 0154_add_picture_drawn_faces_checked
Create Date: 2026-11-29
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0155_library_id_on_vault_tables"
down_revision: Union[str, None] = "0154_add_picture_drawn_faces_checked"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_SCOPED_TABLES = (
    "adapter_attachment",
    "character",
    "character_reference_member",
    "characterprojectmember",
    "dedupgroup",
    "dedupgroupmember",
    "dedupscan",
    "dedupverdict",
    "deleted_file_log",
    "detection",
    "external_move_review",
    "face",
    "folder_mapping_commit",
    "generation",
    "generation_input",
    "import_folder",
    "library_settings",
    "mixedstackdismissal",
    "operation",
    "picture",
    "picture_move",
    "picture_pending_person",
    "picturelikeness",
    "picturelikenessfrontier",
    "picturelikenessqueue",
    "pictureprojectmember",
    "pictureset",
    "picturesetmember",
    "picturesetprojectmember",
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
    "stackcohesion",
    "studio_favourite",
    "studio_item",
    "tag",
    "tag_group",
    "tag_group_member",
    "tag_health",
    "tag_prediction",
    "tag_suggestion",
    "video_copy",
)

_EDGES = (
    ("character", "project_id", "project", "id"),
    ("character", "reference_picture_set_id", "pictureset", "id"),
    ("character_reference_member", "character_id", "character", "id"),
    ("characterprojectmember", "character_id", "character", "id"),
    ("characterprojectmember", "project_id", "project", "id"),
    ("dedupgroupmember", "group_id", "dedupgroup", "id"),
    ("dedupgroupmember", "picture_id", "picture", "id"),
    ("detection", "picture_id", "picture", "id"),
    ("face", "character_id", "character", "id"),
    ("face", "picture_id", "picture", "id"),
    ("generation", "picture_id", "picture", "id"),
    ("generation_input", "input_picture_id", "picture", "id"),
    ("generation_input", "picture_id", "generation", "picture_id"),
    ("mixedstackdismissal", "stack_id", "picturestack", "id"),
    ("picture", "project_id", "project", "id"),
    ("picture", "reference_folder_id", "reference_folder", "id"),
    ("picture", "source_picture_id", "picture", "id"),
    ("picture", "stack_id", "picturestack", "id"),
    ("picture_pending_person", "character_id", "character", "id"),
    ("picture_pending_person", "picture_id", "picture", "id"),
    ("picturelikeness", "picture_id_a", "picture", "id"),
    ("picturelikeness", "picture_id_b", "picture", "id"),
    ("picturelikenessfrontier", "picture_id_a", "picture", "id"),
    ("picturelikenessqueue", "picture_id", "picture", "id"),
    ("pictureprojectmember", "picture_id", "picture", "id"),
    ("pictureprojectmember", "project_id", "project", "id"),
    ("pictureset", "project_id", "project", "id"),
    ("picturesetmember", "picture_id", "picture", "id"),
    ("picturesetmember", "set_id", "pictureset", "id"),
    ("picturesetprojectmember", "project_id", "project", "id"),
    ("picturesetprojectmember", "set_id", "pictureset", "id"),
    ("projectattachment", "project_id", "project", "id"),
    ("quality", "picture_id", "picture", "id"),
    ("saved_recipe", "source_picture_id", "picture", "id"),
    ("scene", "location_set_id", "pictureset", "id"),
    ("scene", "project_id", "project", "id"),
    ("scene_take", "picture_id", "picture", "id"),
    ("scene_take", "scene_id", "scene", "id"),
    ("stackcohesion", "stack_id", "picturestack", "id"),
    ("studio_item", "set_id", "pictureset", "id"),
    ("tag", "picture_id", "picture", "id"),
    ("tag_group_member", "group_id", "tag_group", "id"),
    ("tag_prediction", "picture_id", "picture", "id"),
    ("tag_suggestion", "picture_id", "picture", "id"),
    ("tag_suggestion", "review_id", "review", "id"),
    ("tag_suggestion", "twin_picture_id", "picture", "id"),
    ("video_copy", "picture_id", "picture", "id"),
)


def _index_name(table: str) -> str:
    return f"ix_{table}_library_id"


def _trigger_names(child: str, column: str) -> list[str]:
    stem = f"lib_{child}_{column}"
    return [f"{stem}_ins", f"{stem}_upd", f"{stem}_parent"]


def _trigger_sql(child: str, column: str, parent: str, parent_column: str) -> list[str]:
    """Child insert, child update and parent library change, each refusing a
    parent in another library. A NULL reference, or one naming no parent row,
    is left to the foreign key itself."""
    ins, upd, par = _trigger_names(child, column)
    message = f"{child}.{column} names a {parent} in another library"
    mismatch = (
        f"NEW.{column} IS NOT NULL AND NEW.library_id != "
        f"(SELECT library_id FROM {parent} WHERE {parent_column} = NEW.{column})"
    )
    refuse = f"BEGIN SELECT RAISE(ABORT, '{message}'); END"
    return [
        f"CREATE TRIGGER IF NOT EXISTS {ins} BEFORE INSERT ON {child} "
        f"WHEN {mismatch} {refuse}",
        f"CREATE TRIGGER IF NOT EXISTS {upd} BEFORE UPDATE OF library_id, {column} "
        f"ON {child} WHEN {mismatch} {refuse}",
        f"CREATE TRIGGER IF NOT EXISTS {par} BEFORE UPDATE OF library_id "
        f"ON {parent} WHEN NEW.library_id != OLD.library_id AND EXISTS "
        f"(SELECT 1 FROM {child} WHERE {column} = OLD.{parent_column} "
        f"AND library_id != NEW.library_id) {refuse}",
    ]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "library" not in tables:
        op.create_table(
            "library",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.CheckConstraint("id = 1", name="ck_library_single"),
        )
    if bind.execute(sa.text("SELECT COUNT(*) FROM library")).scalar() == 0:
        bind.execute(sa.text("INSERT INTO library (id) VALUES (1)"))

    columns = {}
    for table in _SCOPED_TABLES:
        if table not in tables:
            # Partial databases used by migration tests lack some tables.
            continue
        columns[table] = {col["name"] for col in inspector.get_columns(table)}
        if "library_id" not in columns[table]:
            op.add_column(
                table,
                sa.Column(
                    "library_id",
                    sa.Integer(),
                    nullable=False,
                    server_default=sa.text("1"),
                ),
            )
            columns[table].add("library_id")
        bind.exec_driver_sql(
            f"CREATE INDEX IF NOT EXISTS {_index_name(table)} ON {table} (library_id)"
        )

    for child, column, parent, parent_column in _EDGES:
        if column not in columns.get(child, ()) or parent not in columns:
            continue
        for statement in _trigger_sql(child, column, parent, parent_column):
            bind.exec_driver_sql(statement)


def downgrade() -> None:
    bind = op.get_bind()
    for child, column, _parent, _parent_column in _EDGES:
        for name in _trigger_names(child, column):
            bind.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    for table in _SCOPED_TABLES:
        if table not in tables:
            continue
        bind.exec_driver_sql(f"DROP INDEX IF EXISTS {_index_name(table)}")
        if "library_id" in {col["name"] for col in inspector.get_columns(table)}:
            op.drop_column(table, "library_id")
    if "library" in tables:
        op.drop_table("library")
