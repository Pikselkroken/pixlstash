"""Store when in its video a face's frame is.

Adds a nullable ``frame_ms`` column to ``face``: the time of the frame the face
was found on, in ms from the video's first frame. Face extraction and the face
model refresh set it for the frames they read. Rows made before it stay NULL,
as faces on a still do.

``frame_index`` keeps its meaning for every row, old and new: it is the number
an OpenCV frame-number seek reads the face's frame at. So a build without this
migration opens the vault and works as before.

Revision ID: 0178_add_face_frame_ms
Revises: 0177_rescan_a1111_pictures_for_their_models
Create Date: 2026-12-24 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0178_add_face_frame_ms"
down_revision: Union[str, None] = "0177_rescan_a1111_pictures_for_their_models"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "face" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("face")}
    if "frame_ms" not in existing_cols:
        op.add_column("face", sa.Column("frame_ms", sa.Float(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "face" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("face")}
    if "frame_ms" in existing_cols:
        op.drop_column("face", "frame_ms")
