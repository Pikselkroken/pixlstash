"""Record how each video face's frame was read.

Adds a nullable ``frame_sampler`` column to ``face``. Face extraction and the
face model refresh now read a video's frame ``n`` by time, and stamp the faces
they store with ``FRAME_SAMPLER_BY_TIME``. Rows made before this stay NULL:
their frame was read by an OpenCV frame-number seek, which on a clip whose
frame rate varies is another frame. The refresh keeps a named NULL face apart
when the two reads differ, and does not need to for a stamped one.

Schema-only, but it gives a video face's ``frame_index`` a new meaning: an
older build reads frame ``n`` by number, which on a clip whose frame rate
varies is another frame, and its face refresh matches on ``frame_index``. So
this migration raises ``schema_compat.SCHEMA_FLOOR`` to itself, and older
builds refuse a vault it has run on.

Revision ID: 0174_add_face_frame_sampler
Revises: 0171_add_tagger_adds_to_captions
Create Date: 2026-12-19 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0174_add_face_frame_sampler"
down_revision: Union[str, None] = "0171_add_tagger_adds_to_captions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "face" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("face")}
    if "frame_sampler" not in existing_cols:
        op.add_column("face", sa.Column("frame_sampler", sa.Integer(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "face" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("face")}
    if "frame_sampler" in existing_cols:
        op.drop_column("face", "frame_sampler")
