"""Add skin_detail_render: which picture a skin-detail result was drawn from.

A skin-detail Apply draws on the original picture every time and replaces its earlier result, so a result has to
keep which picture it was drawn on. See ``db_models/skin_detail_render.py``.

The table carries ``library_id`` like the other library-scoped tables (migration 0155), and both its foreign keys
get the same three library-scope triggers 0155 writes. The trigger SQL is copied here, not imported, because
migrations stay frozen once they have run.

Schema-only and additive.

Revision ID: 0167_add_skin_detail_render
Revises: 0166_add_skin_detail_applied
Create Date: 2026-12-12
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0167_add_skin_detail_render"
down_revision: Union[str, None] = "0166_add_skin_detail_applied"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_TABLE = "skin_detail_render"
_EDGES = (
    (_TABLE, "original_id", "picture", "id"),
    (_TABLE, "picture_id", "picture", "id"),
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
    if not {"picture", "library"} <= tables:
        # Partial databases used by migration tests carry neither.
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
                "original_id",
                sa.Integer(),
                sa.ForeignKey("picture.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "library_id",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("1"),
            ),
        )
    bind.exec_driver_sql(
        f"CREATE INDEX IF NOT EXISTS ix_{_TABLE}_original_id ON {_TABLE} (original_id)"
    )
    bind.exec_driver_sql(
        f"CREATE INDEX IF NOT EXISTS ix_{_TABLE}_library_id ON {_TABLE} (library_id)"
    )
    for child, column, parent, parent_column in _EDGES:
        for statement in _trigger_sql(child, column, parent, parent_column):
            bind.exec_driver_sql(statement)


def downgrade() -> None:
    bind = op.get_bind()
    for child, column, _parent, _parent_column in _EDGES:
        for name in _trigger_names(child, column):
            bind.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
    if _TABLE in set(sa.inspect(bind).get_table_names()):
        op.drop_table(_TABLE)
