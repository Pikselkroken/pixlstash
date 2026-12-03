"""Add the Studio's Workbench: ``workbench_item``, one picture on one Workbench.

Each project has a Workbench of pictures to change on the Studio's stage; a
row with no ``project_id`` is on the Workbench of no project (added with *Any
project* chosen). See ``db_models/studio.py``.

Schema-only and additive. The table is library-scoped, so it carries
``library_id`` and 0155's triggers on its two foreign keys, and its key is
``AUTOINCREMENT`` as 0156 made every vault table's.

Revision ID: 0158_add_workbench_item
Revises: 0157_backfill_video_format
Create Date: 2026-12-03
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0158_add_workbench_item"
down_revision: Union[str, None] = "0157_backfill_video_format"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_TABLE = "workbench_item"
_EDGES = (("picture_id", "picture", "id"), ("project_id", "project", "id"))


def _trigger_names(column: str) -> list[str]:
    stem = f"lib_{_TABLE}_{column}"
    return [f"{stem}_ins", f"{stem}_upd", f"{stem}_parent"]


def _trigger_sql(column: str, parent: str, parent_column: str) -> list[str]:
    """0155's three triggers, copied: a child naming a parent in another
    library is refused, and so is moving a parent away from its children."""
    ins, upd, par = _trigger_names(column)
    message = f"{_TABLE}.{column} names a {parent} in another library"
    mismatch = (
        f"NEW.{column} IS NOT NULL AND NEW.library_id != "
        f"(SELECT library_id FROM {parent} WHERE {parent_column} = NEW.{column})"
    )
    refuse = f"BEGIN SELECT RAISE(ABORT, '{message}'); END"
    return [
        f"CREATE TRIGGER IF NOT EXISTS {ins} BEFORE INSERT ON {_TABLE} "
        f"WHEN {mismatch} {refuse}",
        f"CREATE TRIGGER IF NOT EXISTS {upd} BEFORE UPDATE OF library_id, {column} "
        f"ON {_TABLE} WHEN {mismatch} {refuse}",
        f"CREATE TRIGGER IF NOT EXISTS {par} BEFORE UPDATE OF library_id "
        f"ON {parent} WHEN NEW.library_id != OLD.library_id AND EXISTS "
        f"(SELECT 1 FROM {_TABLE} WHERE {column} = OLD.{parent_column} "
        f"AND library_id != NEW.library_id) {refuse}",
    ]


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if not {"picture", "project", "library"} <= tables:
        # Partial databases used by migration tests carry none of these.
        return
    if _TABLE not in tables:
        op.create_table(
            _TABLE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "picture_id",
                sa.Integer(),
                sa.ForeignKey("picture.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "project_id",
                sa.Integer(),
                sa.ForeignKey("project.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("added_at", sa.DateTime(), nullable=False),
            sa.Column(
                "library_id",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("1"),
            ),
            sqlite_autoincrement=True,
        )
    for column in ("picture_id", "project_id", "library_id"):
        bind.exec_driver_sql(
            f"CREATE INDEX IF NOT EXISTS ix_{_TABLE}_{column} ON {_TABLE} ({column})"
        )
    for column, parent, parent_column in _EDGES:
        for statement in _trigger_sql(column, parent, parent_column):
            bind.exec_driver_sql(statement)


def downgrade() -> None:
    bind = op.get_bind()
    for column, _parent, _parent_column in _EDGES:
        for name in _trigger_names(column):
            bind.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
    if _TABLE in set(sa.inspect(bind).get_table_names()):
        op.drop_table(_TABLE)
