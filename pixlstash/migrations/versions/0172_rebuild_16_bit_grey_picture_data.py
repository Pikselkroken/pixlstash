"""Compute again what was read from a 16-bit grey PNG or TIFF as near white.

Pillow's ``convert`` clipped a 16-bit grey picture (``I;16``) to near white, so
its thumbnail, embedding and scores were made from a white picture. Every read
that reduces a picture to 8 bits now calls ``pixel_depth.eight_bit`` first. The
stored columns do not say which pictures were 16-bit grey, so this clears, for
every PNG and TIFF, the columns those reads fed and a finder fills again:

- the thumbnail size and square crop (``MissingThumbnailFinder``), and the
  colour summary read from that thumbnail (``MissingColourSharesFinder``);
- the image embedding, aesthetic score and perceptual hash
  (``ImageEmbeddingTask``), with ``size_bin_index``, so the likeness pairs built
  from the old embedding are dropped and built again (as 0123 does);
- the text score (``MissingTextScoreFinder``) and the read text
  (``MissingOcrFinder``);
- the picture's quality metrics (``MissingQualityFinder``);
- the smart score, scored from all of the above (``MissingSmartScoreFinder``).

Tags and descriptions are left alone: a person may have written or edited
them, and nothing stored says which ones a machine made. Face rows are left
alone too: deleting them would drop character assignments.

Data-only.

Revision ID: 0172_rebuild_16_bit_grey_picture_data
Revises: 0171_add_tagger_adds_to_captions
Create Date: 2026-12-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0172_rebuild_16_bit_grey_picture_data"
down_revision: Union[str, None] = "0171_add_tagger_adds_to_captions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_PNG_OR_TIFF = "format IN ('PNG', 'TIFF', 'TIF')"


def upgrade() -> None:
    tables = sa.inspect(op.get_bind()).get_table_names()
    if "picture" not in tables:
        # Partial databases used by migration tests carry no picture table.
        return
    if "quality" in tables:
        op.execute(
            "UPDATE quality SET sharpness = NULL, edge_density = NULL, "
            "contrast = NULL, brightness = NULL, noise_level = NULL, "
            "colorfulness = NULL, luminance_entropy = NULL, dominant_hue = NULL "
            f"WHERE picture_id IN (SELECT id FROM picture WHERE {_PNG_OR_TIFF})"
        )
    op.execute(
        "UPDATE picture SET thumbnail_width = NULL, thumbnail_height = NULL, "
        "square_crop_x = NULL, square_crop_y = NULL, square_crop_side = NULL, "
        "colour_shares = NULL, image_embedding = NULL, aesthetic_score = NULL, "
        "perceptual_hash = NULL, size_bin_index = NULL, text_score = NULL, "
        "ocr_text = NULL, ocr_words = NULL, smart_score = NULL "
        f"WHERE {_PNG_OR_TIFF}"
    )


def downgrade() -> None:
    # The reset only asks for a recompute; there is nothing to restore.
    return
