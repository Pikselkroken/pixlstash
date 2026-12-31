"""Score again the pictures whose quality or text score failed.

A picture whose file did not load got -1.0 for its quality and text score, and
the finders select only a missing score, so the -1.0 stood even once the file
read again. Libraries that ran with a drive unplugged carry a set of these. This
clears every -1.0 sharpness and text score, which ``MissingQualityFinder`` and
``MissingTextScoreFinder`` read as a score to compute: a file that now decodes
gets its score, one that still fails gets -1.0 again, and one on a drive still
unplugged is held. A migration cannot tell which files decode now, so each such
file is read once more.

Data-only.

Revision ID: 0181_rescore_failed_scores
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-11
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_rescore_failed_scores"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    # Partial databases used by migration tests carry neither table.
    if "quality" in tables:
        op.execute("UPDATE quality SET sharpness = NULL WHERE sharpness = -1.0")
    if "picture" in tables:
        op.execute("UPDATE picture SET text_score = NULL WHERE text_score = -1.0")


def downgrade() -> None:
    # Nothing to restore: the next sweep scores the cleared pictures.
    return
