"""Add ``reference_folder.mount_points``.

The mount points the reference-folder scan has seen at or below each folder,
as a JSON list of paths relative to it. A drive mounted below a reference
folder and then unplugged leaves an ordinary-looking folder behind; this record
is what lets the missing-file checks keep its pictures' rows. NULL until the
next scan fills it in.

Schema-only and additive.

Revision ID: 0159_add_reference_folder_mount_points
Revises: 0158_rerender_turned_tiff_thumbnails
Create Date: 2026-12-06
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0159_add_reference_folder_mount_points"
down_revision: Union[str, None] = "0158_rerender_turned_tiff_thumbnails"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_TABLE = "reference_folder"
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
