"""Index picture.file_path, so finding a picture by its path reads no other row.

Imports, folder scans and purges ask which of a list of paths the library
already holds. Without an index each of those reads the whole table. ``deleted``
is the second column because the import also asks for it, and SQLite without
table statistics would otherwise take ``ix_picture_deleted`` for that read.

Schema-only and additive: no row is touched, and an older build still opens the
library. Declared on the model too, so the create is guarded on the index name.

Revision ID: 0181_add_picture_file_path_index
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-27
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_add_picture_file_path_index"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("picture"):
        # Partial databases used by migration tests carry no such table.
        return
    op.create_index(
        "ix_picture_file_path_deleted",
        "picture",
        ["file_path", "deleted"],
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_picture_file_path_deleted", table_name="picture", if_exists=True)
