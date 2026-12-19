"""Add tag.source: whether the tagger or a person put the tag on the picture.

``"model"`` for the tagger's rows, ``"human"`` for a tag a person added or
confirmed, NULL when the origin is unknown. Reset tags deletes the ``"model"``
and NULL rows and keeps the ``"human"`` ones, so a tag added by hand survives
a retag.

No backfill: nothing records who wrote an existing row, so every row already
in the library stays NULL, and Reset removes it as it did before. An older
build ignores the column and its new rows land as NULL.

Schema-only and additive.

Revision ID: 0175_add_tag_source
Revises: 0170_add_skin_detail_paint
Create Date: 2026-12-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0175_add_tag_source"
down_revision: Union[str, None] = "0170_add_skin_detail_paint"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "tag" not in inspector.get_table_names():
        # Partial databases used by migration tests carry no tag table.
        return
    existing_cols = {col["name"] for col in inspector.get_columns("tag")}
    if "source" not in existing_cols:
        op.add_column("tag", sa.Column("source", sa.String(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "tag" not in inspector.get_table_names():
        return
    existing_cols = {col["name"] for col in inspector.get_columns("tag")}
    if "source" in existing_cols:
        op.drop_column("tag", "source")
