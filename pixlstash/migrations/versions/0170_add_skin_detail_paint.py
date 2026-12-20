"""Add skin_detail_paint: body freckles filled into a marked area of one picture.

One row per picture and person: the marked area (a Mark where selection), the freckle layer whose look they take (NULL once that layer is
deleted) and whether they are hidden. See ``db_models/skin_detail.py``.

Library-scoped like 0167, with the same library-scope triggers on its foreign keys, copied here because
migrations stay frozen once they have run.

It also adds ``skin_detail_render.people_json`` (nullable): the people spec a result was drawn with, so the
result can be redrawn in place.

Schema-only and additive.

Revision ID: 0170_add_skin_detail_paint
Revises: 0169_add_unscored_index
Create Date: 2026-12-16
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0170_add_skin_detail_paint"
down_revision: Union[str, None] = "0169_add_unscored_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_TABLE = "skin_detail_paint"
_EDGES = (
    (_TABLE, "picture_id", "picture", "id"),
    (_TABLE, "character_id", "character", "id"),
    (_TABLE, "layer_id", "skin_detail_layer", "id"),
)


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


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if not {"picture", "character", "skin_detail_layer", "library"} <= tables:
        # Partial databases used by migration tests carry none of them.
        return
    if _TABLE not in tables:
        op.create_table(
            _TABLE,
            sa.Column(
                "picture_id",
                sa.Integer(),
                sa.ForeignKey("picture.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column(
                "character_id",
                sa.Integer(),
                sa.ForeignKey("character.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column(
                "layer_id",
                sa.Integer(),
                sa.ForeignKey("skin_detail_layer.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("selection_json", sa.Text(), nullable=False),
            sa.Column("hidden", sa.Boolean(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.Column(
                "library_id",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("1"),
            ),
        )
    bind.exec_driver_sql(
        f"CREATE INDEX IF NOT EXISTS ix_{_TABLE}_character_id ON {_TABLE} (character_id)"
    )
    bind.exec_driver_sql(
        f"CREATE INDEX IF NOT EXISTS ix_{_TABLE}_library_id ON {_TABLE} (library_id)"
    )
    for child, column, parent, parent_column in _EDGES:
        for statement in _trigger_sql(child, column, parent, parent_column):
            bind.exec_driver_sql(statement)
    if "skin_detail_render" in tables:
        existing = {
            c["name"] for c in sa.inspect(bind).get_columns("skin_detail_render")
        }
        if "people_json" not in existing:
            op.add_column(
                "skin_detail_render", sa.Column("people_json", sa.Text(), nullable=True)
            )


def downgrade() -> None:
    bind = op.get_bind()
    for child, column, _parent, _parent_column in _EDGES:
        for name in _trigger_names(child, column):
            bind.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
    if _TABLE in set(sa.inspect(bind).get_table_names()):
        op.drop_table(_TABLE)
    if "skin_detail_render" in set(sa.inspect(bind).get_table_names()):
        existing = {
            c["name"] for c in sa.inspect(bind).get_columns("skin_detail_render")
        }
        if "people_json" in existing:
            # In place (SQLite 3.35+): a batch rebuild drops the table for a moment, and the 0167 triggers on
            # `picture` that name it then fail.
            bind.exec_driver_sql(
                "ALTER TABLE skin_detail_render DROP COLUMN people_json"
            )
