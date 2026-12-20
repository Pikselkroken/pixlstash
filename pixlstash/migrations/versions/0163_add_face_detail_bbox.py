"""Store the box a face detailer redraws on each face.

Adds a nullable ``detail_bbox`` column to ``face``: the detector's box widened
like ``bbox`` but without its 64 px round-up. Face extraction writes it, so the
Detail face tool no longer runs face detection again. Rows made before this
stay NULL; the Detail face tool fills a picture's rows the first time it is
used on it.

Revision ID: 0163_add_face_detail_bbox
Revises: 0162_merge_user_preferences
Create Date: 2026-12-09 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0163_add_face_detail_bbox"
down_revision: Union[str, None] = "0162_merge_user_preferences"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "face" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("face")}
    if "detail_bbox" not in existing_cols:
        op.add_column("face", sa.Column("detail_bbox", sa.String(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "face" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("face")}
    if "detail_bbox" in existing_cols:
        op.drop_column("face", "detail_bbox")
