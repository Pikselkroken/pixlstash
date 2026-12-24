"""Compute again what was read from a 16-bit grey PNG or TIFF as near white.

Pillow's ``convert`` clipped a 16-bit grey picture (``I;16``) to near white, so
its thumbnail, embedding and scores were made from a white picture. Every read
that reduces a picture to 8 bits now calls ``pixel_depth.eight_bit`` first. For
the pictures it changes, this clears the columns those reads fed and a finder
fills again:

- the thumbnail size and square crop (``MissingThumbnailFinder``), and the
  colour summary read from that thumbnail (``MissingColourSharesFinder``);
- the image embedding, aesthetic score and perceptual hash
  (``ImageEmbeddingTask``), with ``size_bin_index``, so the likeness pairs built
  from the old embedding are dropped and built again (as 0123 does);
- the text score (``MissingTextScoreFinder``) and the read text
  (``MissingOcrFinder``);
- the picture's quality metrics (``MissingQualityFinder``);
- the smart score, scored from all of the above (``MissingSmartScoreFinder``).

No stored column says which pictures are 16-bit grey, so this reads the header
of the file, without decoding it. A picture that was scored as having colour
cannot be one, so only the PNG and TIFF files without a colour score above zero
are opened. A file that is not there, or cannot be read, keeps its data.

Tags and descriptions are left alone: a person may have written or edited
them, and nothing stored says which ones a machine made. Face rows are left
alone too: deleting them would drop character assignments.

Data-only.

Revision ID: 0174_rebuild_16_bit_grey_picture_data
Revises: 0173_rescore_text_where_it_scored_zero
Create Date: 2026-12-19
"""

import logging
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op
from PIL import Image

# revision identifiers, used by Alembic.
revision: str = "0174_rebuild_16_bit_grey_picture_data"
down_revision: Union[str, None] = "0173_rescore_text_where_it_scored_zero"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

logger = logging.getLogger(__name__)


def _is_16_bit_grey(path: str) -> bool:
    """Say whether the PNG or TIFF at *path* is 16-bit grey, from its header."""
    try:
        with Image.open(path, formats=("PNG", "TIFF")) as img:
            return img.mode.startswith("I;16")
    except Exception as exc:
        # Pillow raises many types on a damaged header, and an exception here
        # would stop the library from opening.
        logger.warning("16-bit grey: could not read %s, left as it is: %s", path, exc)
        return False


def upgrade() -> None:
    bind = op.get_bind()
    tables = sa.inspect(bind).get_table_names()
    if "picture" not in tables:
        # Partial databases used by migration tests carry no picture table.
        return
    # A snapshot is upgraded in a scratch folder, so its caller says where the
    # pictures are. A library's own database lies beside them.
    image_root = context.config.attributes.get("image_root") or os.path.dirname(
        bind.engine.url.database
    )
    candidates = (
        "SELECT id, file_path FROM picture WHERE format IN ('PNG', 'TIFF', 'TIF')"
    )
    if "quality" in tables:
        candidates += (
            " AND id NOT IN (SELECT picture_id FROM quality"
            " WHERE colorfulness > 0 AND picture_id IS NOT NULL)"
        )
    rows = bind.execute(sa.text(candidates)).fetchall()
    grey, absent = [], 0
    for checked, (picture_id, file_path) in enumerate(rows):
        if checked and checked % 5000 == 0:
            # Slow on a network drive, so say that the upgrade still moves.
            logger.info("16-bit grey: checked %d of %d files", checked, len(rows))
        path = os.path.join(image_root, file_path or "")
        if not os.path.isfile(path):
            absent += 1
        elif _is_16_bit_grey(path):
            grey.append({"id": picture_id})
    logger.info(
        "16-bit grey: %d picture(s) are read again; %d file(s) were not there to check",
        len(grey),
        absent,
    )
    if not grey:
        return
    if "quality" in tables:
        bind.execute(
            sa.text(
                "UPDATE quality SET sharpness = NULL, edge_density = NULL, "
                "contrast = NULL, brightness = NULL, noise_level = NULL, "
                "colorfulness = NULL, luminance_entropy = NULL, dominant_hue = NULL "
                "WHERE picture_id = :id"
            ),
            grey,
        )
    bind.execute(
        sa.text(
            "UPDATE picture SET thumbnail_width = NULL, thumbnail_height = NULL, "
            "square_crop_x = NULL, square_crop_y = NULL, square_crop_side = NULL, "
            "colour_shares = NULL, image_embedding = NULL, aesthetic_score = NULL, "
            "perceptual_hash = NULL, size_bin_index = NULL, text_score = NULL, "
            "ocr_text = NULL, ocr_words = NULL, smart_score = NULL WHERE id = :id"
        ),
        grey,
    )


def downgrade() -> None:
    # The reset only asks for a recompute; there is nothing to restore.
    return
