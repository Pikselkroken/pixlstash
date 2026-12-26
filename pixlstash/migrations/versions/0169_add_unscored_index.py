"""Index never-rated and cleared pictures together for the unscored filter.

Revision ID: 0169_add_unscored_index
Revises: 0168_drop_empty_picture_stacks
Create Date: 2026-12-14
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0169_add_unscored_index"
down_revision: Union[str, None] = "0168_drop_empty_picture_stacks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("picture"):
        return
    op.create_index(
        "ix_picture_unscored",
        "picture",
        [
            "deleted",
            "created_at",
            "id",
            "score",
            "imported_at",
            "stack_id",
            "stack_position",
        ],
        sqlite_where=sa.text("score IS NULL OR score = 0"),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_picture_unscored", table_name="picture", if_exists=True)
