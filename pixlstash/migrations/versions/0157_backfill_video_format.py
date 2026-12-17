"""Give a video stored with no format the format its extension names.

The reference folder scan and the local folder import store a video's
extension, upper-cased, as its ``format``. Rows they added before that have
none, and the quality task fills it in only for a clip it can decode, so an
undecodable clip keeps none and the frontend builds no URL for it. This sets
the same value on those rows, for the extensions the two writers treat as
video. A row with any other extension keeps no format.

Data-only.

Revision ID: 0157_backfill_video_format
Revises: 0156_autoincrement_vault_ids
Create Date: 2026-12-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0157_backfill_video_format"
down_revision: Union[str, None] = "0156_autoincrement_vault_ids"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

# ``VIDEO_EXTENSIONS`` in ``utils/image_processing/video_utils.py`` at this
# revision, copied so the migration does not change when that list does.
_VIDEO_EXTENSIONS = ("mp4", "webm", "avi", "mov", "mkv")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "picture" not in inspector.get_table_names():
        # Partial databases used by migration tests carry no picture table.
        return
    # SQLite's LIKE ignores ASCII case, so ``CLIP.MOV`` matches ``%.mov``.
    for ext in _VIDEO_EXTENSIONS:
        op.execute(
            sa.text(
                "UPDATE picture SET format = :fmt "
                "WHERE format IS NULL AND file_path LIKE :suffix"
            ).bindparams(fmt=ext.upper(), suffix=f"%.{ext}")
        )


def downgrade() -> None:
    # Nothing to restore: an older build serves a video by its stored format.
    return
