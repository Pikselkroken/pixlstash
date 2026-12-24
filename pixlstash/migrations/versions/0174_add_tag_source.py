"""Add tag.source: whether the tagger or a person put the tag on the picture.

``"model"`` for the tagger's rows, ``"human"`` for a tag a person added or
confirmed, NULL when the origin is unknown. Reset tags deletes the ``"model"``
and NULL rows and keeps the ``"human"`` ones, so a tag added by hand survives
a retag.

No backfill: nothing records who wrote an existing row, so every row already
in the library stays NULL, and Reset removes it as it did before. An older
build ignores the column and its new rows land as NULL.

Also adds tag_suggestion.removed_tag_source: the source of the tag row a
review decision deleted, so reopening the decision puts the row back as it
was. NULL on every existing suggestion, whose reopen keeps working as before.

Schema-only and additive.

Revision ID: 0174_add_tag_source
Revises: 0173_rescore_text_where_it_scored_zero
Create Date: 2026-12-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0174_add_tag_source"
down_revision: Union[str, None] = "0173_rescore_text_where_it_scored_zero"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


# (table, column) pairs this migration adds, all nullable strings.
_COLUMNS = (("tag", "source"), ("tag_suggestion", "removed_tag_source"))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    for table, column in _COLUMNS:
        if table not in tables:
            # Partial databases used by migration tests lack some tables.
            continue
        existing_cols = {col["name"] for col in inspector.get_columns(table)}
        if column not in existing_cols:
            op.add_column(table, sa.Column(column, sa.String(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    for table, column in _COLUMNS:
        if table not in tables:
            continue
        existing_cols = {col["name"] for col in inspector.get_columns(table)}
        if column in existing_cols:
            op.drop_column(table, column)
