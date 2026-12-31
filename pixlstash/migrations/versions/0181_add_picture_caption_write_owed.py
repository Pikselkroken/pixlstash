"""Add picture.caption_write_owed: an edit whose caption files are still to be written.

An edit writes no caption file while the picture's own file is not there. This
column marks those pictures, so the scan that finds the file again can write the
picture's tags and description. See ``db_models/picture.py``.

Schema-only and additive: a nullable column an older build ignores.

Revision ID: 0181_add_picture_caption_write_owed
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-27
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_add_picture_caption_write_owed"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "picture" not in set(inspector.get_table_names()):
        # Partial databases used by migration tests carry no picture table.
        return
    existing_cols = {col["name"] for col in inspector.get_columns("picture")}
    if "caption_write_owed" not in existing_cols:
        op.add_column(
            "picture", sa.Column("caption_write_owed", sa.Boolean(), nullable=True)
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "picture" not in set(inspector.get_table_names()):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("picture")}
    if "caption_write_owed" in existing_cols:
        op.drop_column("picture", "caption_write_owed")
