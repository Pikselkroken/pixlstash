"""Score text again on every picture whose text score is exactly 0.

The text scorer used to give a sharp document or screenshot a score of 0, so
OCR skipped it and its words were never read (fixed in #3919). The stored score
does not say which zeros were wrong, so this clears every ``text_score`` that is
exactly 0. ``MissingTextScoreFinder`` selects ``text_score IS NULL`` and scores
those pictures again. A picture whose new score reaches ``OCR_MIN_TEXT_SCORE``
is then read by ``MissingOcrFinder``. A picture with no text scores 0 again.

A failed score (-1.0) and any score above 0 are left alone.

Data-only.

Revision ID: 0173_rescore_text_where_it_scored_zero
Revises: 0171_add_tagger_adds_to_captions
Create Date: 2026-12-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0173_rescore_text_where_it_scored_zero"
down_revision: Union[str, None] = "0171_add_tagger_adds_to_captions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    if "picture" not in sa.inspect(op.get_bind()).get_table_names():
        # Partial databases used by migration tests carry no picture table.
        return
    op.execute("UPDATE picture SET text_score = NULL WHERE text_score = 0")


def downgrade() -> None:
    # The reset only asks for a recompute; there is nothing to restore.
    return
