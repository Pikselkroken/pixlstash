"""Add tag_group.hidden_from_stats: leave a group's tags out of the statistics lists.

Schema-only and additive: a column with a server default an older build ignores.

Revision ID: 0181_add_tag_group_hidden_from_stats
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_add_tag_group_hidden_from_stats"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "tag_group" not in set(inspector.get_table_names()):
        # Partial databases used by migration tests carry no such table.
        return
    existing_cols = {col["name"] for col in inspector.get_columns("tag_group")}
    if "hidden_from_stats" not in existing_cols:
        op.add_column(
            "tag_group",
            sa.Column(
                "hidden_from_stats", sa.Boolean(), nullable=False, server_default="0"
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "tag_group" not in set(inspector.get_table_names()):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("tag_group")}
    if "hidden_from_stats" in existing_cols:
        # Not batch mode: copying the table would break its library triggers.
        op.drop_column("tag_group", "hidden_from_stats")
