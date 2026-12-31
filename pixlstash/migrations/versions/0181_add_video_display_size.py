"""Add picture.display_width and display_height: the size a video plays at.

A video can store its pixels stretched (a sample aspect ratio other than 1:1):
320x240 at 2:1 plays at 640x240. ``width``/``height`` keep the decoded frame's
size, the space face boxes and crops are in; these two nullable columns hold
the size it plays at, and its thumbnail takes that shape.

It also clears the thumbnail size and square crop of every video, which
``MissingThumbnailFinder`` reads as a thumbnail to render: that fills the two
columns and re-renders a stretched video's thumbnail in the shape it plays at.
A video with square pixels is rendered again too: the stored size cannot tell
which ones are stretched.

Additive: an older build ignores the two columns.

Revision ID: 0181_add_video_display_size
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_add_video_display_size"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_COLUMNS = ("display_width", "display_height")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "picture" not in inspector.get_table_names():
        # Partial databases used by migration tests carry no picture table.
        return
    existing_cols = {col["name"] for col in inspector.get_columns("picture")}
    for name in _COLUMNS:
        if name not in existing_cols:
            op.add_column("picture", sa.Column(name, sa.Integer(), nullable=True))
    if "is_video" in existing_cols:
        op.execute(
            "UPDATE picture SET thumbnail_width = NULL, thumbnail_height = NULL, "
            "square_crop_x = NULL, square_crop_y = NULL, square_crop_side = NULL "
            "WHERE is_video = 1"
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "picture" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("picture")}
    for name in _COLUMNS:
        if name in existing_cols:
            # In place (SQLite 3.35+): a batch rebuild drops the table for a
            # moment, and the 0167 triggers that name it then fail.
            bind.exec_driver_sql(f"ALTER TABLE picture DROP COLUMN {name}")
