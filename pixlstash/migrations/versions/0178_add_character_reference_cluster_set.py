"""Add character.reference_cluster_set_id: the set a picked face cluster is kept in.

The set under the person that holds their picked cluster is found by this id,
not by its name, so renaming the person does not make a second one. See
``services/face_clusters.py``.

Schema-only and additive: a nullable column an older build ignores.

Revision ID: 0178_add_character_reference_cluster_set
Revises: 0177_add_character_reference_set_link
Create Date: 2026-12-29
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0178_add_character_reference_cluster_set"
down_revision: Union[str, None] = "0177_add_character_reference_set_link"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "character" not in set(inspector.get_table_names()):
        # Partial databases used by migration tests carry no such table.
        return
    existing_cols = {col["name"] for col in inspector.get_columns("character")}
    if "reference_cluster_set_id" not in existing_cols:
        op.add_column(
            "character",
            sa.Column("reference_cluster_set_id", sa.Integer(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "character" not in set(inspector.get_table_names()):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("character")}
    if "reference_cluster_set_id" in existing_cols:
        # Not batch mode: copying the table would break its library triggers.
        op.drop_column("character", "reference_cluster_set_id")
