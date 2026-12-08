"""Add the skin-detail tables: a person's saved layers, sets and set memberships.

``skin_detail_layer`` holds each saved layer (its core dict as JSON and, for a freckle layer, the vault-relative
path of its map file). ``skin_detail_set`` holds the named sets, and ``skin_detail_set_layer`` which layers a set
uses and at what strength. See ``db_models/skin_detail.py``.

Each table carries ``library_id`` like the other library-scoped tables (migration 0155), its id is AUTOINCREMENT
(migration 0156), and every foreign key between two scoped tables gets the same three library-scope triggers 0155
writes. The trigger SQL is copied here, not imported, because migrations stay frozen once they have run.

Schema-only and additive.

Revision ID: 0160_add_skin_detail_tables
Revises: 0159_add_reference_folder_mount_points
Create Date: 2026-12-07
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0160_add_skin_detail_tables"
down_revision: Union[str, None] = "0159_add_reference_folder_mount_points"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_EDGES = (
    ("skin_detail_layer", "character_id", "character", "id"),
    ("skin_detail_set", "character_id", "character", "id"),
    ("skin_detail_set_layer", "set_id", "skin_detail_set", "id"),
    ("skin_detail_set_layer", "layer_id", "skin_detail_layer", "id"),
)


def _index_name(table: str) -> str:
    return f"ix_{table}_library_id"


def _trigger_names(child: str, column: str) -> list[str]:
    stem = f"lib_{child}_{column}"
    return [f"{stem}_ins", f"{stem}_upd", f"{stem}_parent"]


def _trigger_sql(child: str, column: str, parent: str, parent_column: str) -> list[str]:
    """As migration 0155: a child insert or update, or a parent library change, must not cross libraries."""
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


def _library_id():
    return sa.Column(
        "library_id", sa.Integer(), nullable=False, server_default=sa.text("1")
    )


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if not {"character", "library"} <= tables:
        # Partial databases used by migration tests carry none of these.
        return
    if "skin_detail_layer" not in tables:
        op.create_table(
            "skin_detail_layer",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "character_id",
                sa.Integer(),
                sa.ForeignKey("character.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("layer_json", sa.String(), nullable=False),
            sa.Column("map_file", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            _library_id(),
            sqlite_autoincrement=True,
        )
        op.create_index(
            "ix_skin_detail_layer_character_id", "skin_detail_layer", ["character_id"]
        )
    if "skin_detail_set" not in tables:
        op.create_table(
            "skin_detail_set",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "character_id",
                sa.Integer(),
                sa.ForeignKey("character.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("colour", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            _library_id(),
            sqlite_autoincrement=True,
        )
        op.create_index(
            "ix_skin_detail_set_character_id", "skin_detail_set", ["character_id"]
        )
    if "skin_detail_set_layer" not in tables:
        op.create_table(
            "skin_detail_set_layer",
            sa.Column(
                "set_id",
                sa.Integer(),
                sa.ForeignKey("skin_detail_set.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column(
                "layer_id",
                sa.Integer(),
                sa.ForeignKey("skin_detail_layer.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("strength", sa.Float(), nullable=False),
            _library_id(),
        )
        op.create_index(
            "ix_skin_detail_set_layer_layer_id", "skin_detail_set_layer", ["layer_id"]
        )

    for table in ("skin_detail_layer", "skin_detail_set", "skin_detail_set_layer"):
        bind.exec_driver_sql(
            f"CREATE INDEX IF NOT EXISTS {_index_name(table)} ON {table} (library_id)"
        )
    for child, column, parent, parent_column in _EDGES:
        for statement in _trigger_sql(child, column, parent, parent_column):
            bind.exec_driver_sql(statement)


def downgrade() -> None:
    bind = op.get_bind()
    for child, column, _parent, _parent_column in _EDGES:
        for name in _trigger_names(child, column):
            bind.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
    tables = set(sa.inspect(bind).get_table_names())
    # Children first, so the foreign keys never point at a missing table.
    for table in ("skin_detail_set_layer", "skin_detail_set", "skin_detail_layer"):
        if table in tables:
            op.drop_table(table)
