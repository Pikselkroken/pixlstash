"""Add ``library_settings.mount_points``.

The mount points the root scan has seen inside the library's own picture
folder, as ``reference_folder.mount_points`` (0159) holds them for a reference
folder. A drive mounted there and then unplugged leaves an ordinary-looking
folder behind; this record is what lets the scan and the missing-file checks
keep its pictures' rows. NULL until the next scan fills it in.

Schema-only and additive.

Revision ID: 0181_add_library_mount_points
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-23
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_add_library_mount_points"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_TABLE = "library_settings"
_COLUMN = "mount_points"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        # Partial databases used by migration tests carry no such table.
        return
    existing_cols = {col["name"] for col in inspector.get_columns(_TABLE)}
    if _COLUMN not in existing_cols:
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns(_TABLE)}
    if _COLUMN in existing_cols:
        op.drop_column(_TABLE, _COLUMN)
