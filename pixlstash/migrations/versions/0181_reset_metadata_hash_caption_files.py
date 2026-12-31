"""Reset picture.metadata_hash where it holds caption file names and times.

``database._HASH_SKIP_COLS`` now also leaves out ``tags_file``,
``tags_file_mtime``, ``description_file`` and ``description_file_mtime``. A
restore writes the restored tags and description to the caption files, which
gives them a new time, so a picture just restored would differ from its
snapshot for good. Every stored hash that covers one of these values is reset
to NULL and computed again as after 0165. A picture without caption files keeps
its hash: these columns count as empty in the digest, which is what they are on
its row. Data-only; no schema change.

Revision ID: 0181_reset_metadata_hash_caption_files
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-23 00:00:00.000000

"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_reset_metadata_hash_caption_files"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    if "picture" in sa.inspect(op.get_bind()).get_table_names():
        op.execute(
            "UPDATE picture SET metadata_hash = NULL "
            "WHERE tags_file IS NOT NULL OR tags_file_mtime IS NOT NULL "
            "OR description_file IS NOT NULL OR description_file_mtime IS NOT NULL"
        )


def downgrade() -> None:
    # Data-only reset; the older code computes its own hashes on demand.
    pass
