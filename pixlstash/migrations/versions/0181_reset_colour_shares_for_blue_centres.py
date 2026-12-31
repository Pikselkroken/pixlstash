"""Reset picture.colour_shares so every picture is summarised with the new blue centres.

The colour summary now has two extra centres that count toward "blue"
(``_EXTRA_CENTRES`` in ``utils/image_processing/colour_shares.py``), so deep blues
no longer read as purple. A summary stored before this was computed with one
blue centre, and old and new pictures would answer the same colour search
differently. Setting the column to NULL hands every picture back to
``MissingColourSharesFinder``, which recomputes it from the thumbnail. The
twelve names and their stored order do not change. Data-only; no schema change.

Revision ID: 0181_reset_colour_shares_for_blue_centres
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_reset_colour_shares_for_blue_centres"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "picture" not in inspector.get_table_names():
        # Partial databases used by migration tests carry no picture table.
        return
    if "colour_shares" not in {col["name"] for col in inspector.get_columns("picture")}:
        return
    op.execute(
        "UPDATE picture SET colour_shares = NULL WHERE colour_shares IS NOT NULL"
    )


def downgrade() -> None:
    """Data-only reset: the old summaries cannot be restored, and an older build
    recomputes the NULL rows with its own centres, so there is nothing to undo."""
