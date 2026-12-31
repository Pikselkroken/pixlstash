"""Index which model pack embedded each face, for the face refresh.

Revision ID: 0181_add_face_model_pack_index
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0181_add_face_model_pack_index"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("face"):
        return
    op.create_index(
        "ix_face_model_pack",
        "face",
        [sa.text("coalesce(model_pack, '')"), "picture_id"],
        sqlite_where=sa.text("features IS NOT NULL"),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_face_model_pack", table_name="face", if_exists=True)
