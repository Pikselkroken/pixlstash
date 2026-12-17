"""Add ``user.stack_cover_order``, the default order a new stack is sorted in (#3318).

Nullable TEXT holding a JSON list of signals. NULL reads as the shipped default
(favourite, stars, smart score, resolution, newest), which is right for every
existing user.

Schema-only and additive.

Revision ID: 0161_add_stack_cover_order
Revises: 0160_add_skin_detail_tables
Create Date: 2026-12-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0161_add_stack_cover_order"
down_revision: Union[str, None] = "0160_add_skin_detail_tables"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "user" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("user")}
    if "stack_cover_order" not in existing_cols:
        op.add_column(
            "user", sa.Column("stack_cover_order", sa.String(), nullable=True)
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "user" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("user")}
    if "stack_cover_order" in existing_cols:
        op.drop_column("user", "stack_cover_order")
