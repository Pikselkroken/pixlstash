"""Add ``picture.drawn_faces_checked`` and its finder's probe index.

The version of the anime face detector that has looked at a picture's faces,
NULL until ``MissingDrawnFaceFinder`` runs it. Every existing picture starts
NULL, so the drawn-face pass backfills the library in the background; it only
adds face rows, so nothing is reset. ``ix_picture_drawn_faces_missing`` serves
the finder's idle probe, partial on the NULL column.

Schema-only and additive.

Revision ID: 0154_add_picture_drawn_faces_checked
Revises: 0153_add_picture_full_sha
Create Date: 2026-11-29
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0154_add_picture_drawn_faces_checked"
down_revision: Union[str, None] = "0153_add_picture_full_sha"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_COLUMN = "drawn_faces_checked"
_INDEX = "ix_picture_drawn_faces_missing"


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
