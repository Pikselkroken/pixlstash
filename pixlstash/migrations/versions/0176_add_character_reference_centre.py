"""Add character_reference_member.is_centre: the face a reference cluster was picked round.

The cluster view now ranks a saved reference cluster against the face the owner centred on,
not against the centre of all its faces. See ``db_models/character_reference.py``.

Schema-only and additive: a column with a server default an older build ignores.

Revision ID: 0176_add_character_reference_centre
Revises: 0175_add_picture_vanished_at
Create Date: 2026-12-27
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0176_add_character_reference_centre"
down_revision: Union[str, None] = "0175_add_picture_vanished_at"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "character_reference_member" not in set(inspector.get_table_names()):
        # Partial databases used by migration tests carry no such table.
        return
    existing_cols = {
        col["name"] for col in inspector.get_columns("character_reference_member")
    }
    if "is_centre" not in existing_cols:
        op.add_column(
            "character_reference_member",
            sa.Column("is_centre", sa.Boolean(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "character_reference_member" not in set(inspector.get_table_names()):
        return
    existing_cols = {
        col["name"] for col in inspector.get_columns("character_reference_member")
    }
    if "is_centre" in existing_cols:
        # Not batch mode: copying the table would break its library triggers.
        op.drop_column("character_reference_member", "is_centre")
