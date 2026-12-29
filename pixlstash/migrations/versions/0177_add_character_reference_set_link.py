"""Add character.reference_set_link_id and reference_cluster_set_id.

``reference_set_link_id`` is the picture set that is the person's reference;
``reference_cluster_set_id`` the set under the person a picked face cluster is
kept in, found by id so a rename does not make another.

A person's reference is automatic until the owner picks one: a picture set
(linked, so the reference follows the set) or a face cluster, which is kept
as a set under the person. See ``services/face_clusters.py``.

Schema-only and additive: nullable columns an older build ignores.

Revision ID: 0177_add_character_reference_set_link
Revises: 0176_add_character_reference_centre
Create Date: 2026-12-29
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0177_add_character_reference_set_link"
down_revision: Union[str, None] = "0176_add_character_reference_centre"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_COLUMNS = ("reference_set_link_id", "reference_cluster_set_id")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "character" not in set(inspector.get_table_names()):
        # Partial databases used by migration tests carry no such table.
        return
    existing_cols = {col["name"] for col in inspector.get_columns("character")}
    for column in _COLUMNS:
        if column not in existing_cols:
            op.add_column("character", sa.Column(column, sa.Integer(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "character" not in set(inspector.get_table_names()):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("character")}
    for column in _COLUMNS:
        if column in existing_cols:
            # Not batch mode: copying the table would break its library triggers.
            op.drop_column("character", column)
