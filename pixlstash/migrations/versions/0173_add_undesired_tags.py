"""Add the ``undesired_tags`` tagging preference (#4269).

A JSON list of tags auto-tagging never adds. It replaces a list that was
built into the WD14 tagger. NULL reads as an empty list, so an existing user
needs no data step.

Schema-only and additive.

Revision ID: 0173_add_undesired_tags
Revises: 0173_rescore_text_where_it_scored_zero
Create Date: 2026-12-21
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0173_add_undesired_tags"
down_revision: Union[str, None] = "0173_rescore_text_where_it_scored_zero"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "user" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("user")}
    if "undesired_tags" not in existing_cols:
        op.add_column("user", sa.Column("undesired_tags", sa.Text(), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "user" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("user")}
    if "undesired_tags" in existing_cols:
        op.drop_column("user", "undesired_tags")
