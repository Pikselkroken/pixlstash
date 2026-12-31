"""Hand every WebM clip stored as having no face back to face detection.

Face detection did not know ``.webm`` as a video, so it read no frame of one and
stored the "no face" marker (``face_index`` -1 without a box). The finder selects
pictures with no ``face`` row at all, so removing the marker is what brings the
clip back. A face somebody drew on a clip is a row of its own and stays.

Data-only.

Revision ID: 0181_search_webm_clips_for_faces
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-23
"""

import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_search_webm_clips_for_faces"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

logger = logging.getLogger(__name__)


def upgrade() -> None:
    bind = op.get_bind()
    if not {"face", "picture"} <= set(sa.inspect(bind).get_table_names()):
        # Partial databases used by migration tests carry neither table.
        return
    removed = bind.execute(
        sa.text(
            "DELETE FROM face WHERE face_index = -1 AND bbox IS NULL "
            "AND picture_id IN "
            "(SELECT id FROM picture WHERE lower(file_path) LIKE '%.webm')"
        )
    ).rowcount
    logger.info("WebM clips: %d go back to face detection", removed)


def downgrade() -> None:
    # Nothing to restore: an older build stores the marker again the first time
    # it is offered the clip.
    return
