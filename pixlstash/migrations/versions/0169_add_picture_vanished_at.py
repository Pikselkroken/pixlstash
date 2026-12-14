"""Add picture.vanished_at: when a sweep moved a picture with a missing file to the Scrapheap.

The library scan and the missing-file purge now move a picture whose file has vanished into the Scrapheap
instead of deleting its row. This column marks those pictures, so the scan can restore one once its file
is back at its path. See ``db_models/picture.py``.

Schema-only and additive: a nullable column an older build ignores.

Revision ID: 0169_add_picture_vanished_at
Revises: 0168_drop_empty_picture_stacks
Create Date: 2026-12-14
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0169_add_picture_vanished_at"
down_revision: Union[str, None] = "0168_drop_empty_picture_stacks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "picture" not in set(inspector.get_table_names()):
        # Partial databases used by migration tests carry no picture table.
        return
    existing_cols = {col["name"] for col in inspector.get_columns("picture")}
    if "vanished_at" not in existing_cols:
        op.add_column("picture", sa.Column("vanished_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "picture" not in set(inspector.get_table_names()):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("picture")}
    if "vanished_at" in existing_cols:
        op.drop_column("picture", "vanished_at")
