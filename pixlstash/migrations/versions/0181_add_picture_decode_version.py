"""Add ``picture.decode_version`` and its finder's probe index.

NULL is a picture added before CMYK, transparent and 16-bit grey files were
read with their right colours. ``MissingDecodeCheckFinder`` looks at each such
file once in the background and has the wrong ones read again, so the upgrade
opens no file and rewrites no row. ``ix_picture_decode_unchecked`` serves the
finder's idle probe, partial on the NULL column.

Schema-only and additive. An older build leaves the column out of the rows it
adds, which then read as not checked, and that is right.

Revision ID: 0181_add_picture_decode_version
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2027-01-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_add_picture_decode_version"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_COLUMN = "decode_version"
_INDEX = "ix_picture_decode_unchecked"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "picture" not in inspector.get_table_names():
        # Partial databases used by migration tests carry no picture table.
        return
    existing_cols = {col["name"] for col in inspector.get_columns("picture")}
    if _COLUMN not in existing_cols:
        op.add_column("picture", sa.Column(_COLUMN, sa.Integer(), nullable=True))
    if _INDEX not in {ix["name"] for ix in inspector.get_indexes("picture")}:
        op.create_index(
            _INDEX,
            "picture",
            [_COLUMN, "deleted", "id"],
            sqlite_where=sa.text(f"{_COLUMN} IS NULL"),
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "picture" not in inspector.get_table_names():
        return
    if _INDEX in {ix["name"] for ix in inspector.get_indexes("picture")}:
        op.drop_index(_INDEX, table_name="picture")
    existing_cols = {col["name"] for col in inspector.get_columns("picture")}
    if _COLUMN in existing_cols:
        op.drop_column("picture", _COLUMN)
