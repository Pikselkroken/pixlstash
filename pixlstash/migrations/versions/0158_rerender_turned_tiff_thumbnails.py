"""Re-render the thumbnail of a TIFF that opens turned.

``v2.1.0-dev.1`` turned a TIFF's thumbnail by its orientation twice, so a TIFF
with an orientation of 2-8 rendered then has a thumbnail turned the wrong way,
and nothing renders it again. This clears the thumbnail size and square crop of
every such TIFF, which ``MissingThumbnailFinder`` reads as a thumbnail to
render. A TIFF rendered correctly is rendered again too: the stored size cannot
tell which ones were turned.

Data-only.

Revision ID: 0158_rerender_turned_tiff_thumbnails
Revises: 0157_backfill_video_format
Create Date: 2026-12-05
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0158_rerender_turned_tiff_thumbnails"
down_revision: Union[str, None] = "0157_backfill_video_format"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "picture" not in inspector.get_table_names():
        # Partial databases used by migration tests carry no picture table.
        return
    op.execute(
        "UPDATE picture SET thumbnail_width = NULL, thumbnail_height = NULL, "
        "square_crop_x = NULL, square_crop_y = NULL, square_crop_side = NULL "
        "WHERE format IN ('TIFF', 'TIF') AND orientation BETWEEN 2 AND 8"
    )


def downgrade() -> None:
    # Nothing to restore: the next sweep renders the cleared thumbnails.
    return
