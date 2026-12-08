"""Add the ``show_set_tabs`` grid overlay preference (#3320).

Nullable boolean. NULL reads as the model default (on), so an existing user
sees the set tabs without a data step.

Schema-only and additive.

Revision ID: 0161_add_show_set_tabs
Revises: 0160_add_skin_detail_tables
Create Date: 2026-12-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0161_add_show_set_tabs"
down_revision: Union[str, None] = "0160_add_skin_detail_tables"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "user" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("user")}
    if "show_set_tabs" not in existing_cols:
        op.add_column("user", sa.Column("show_set_tabs", sa.Boolean(), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "user" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("user")}
    if "show_set_tabs" in existing_cols:
        op.drop_column("user", "show_set_tabs")
