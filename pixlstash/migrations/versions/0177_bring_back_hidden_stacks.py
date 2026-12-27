"""Bring back the stacks that lost their cover and vanished from the grid.

The grid shows a stack through its live member at ``stack_position`` 0. Deleting
the row of that picture (a folder scan, a folder removal, a full restore) left
the other members without one, so the whole stack was hidden. Those writes now
renumber the stack; this repairs the libraries they already changed.

Only a stack with live members and none of them at position 0 is renumbered, in
the order ``stacking.normalize_stack_positions`` uses. Every other stack keeps
its positions. Like 0048 this rewrites the rows instead of clearing them to
NULL, because no background task fills ``stack_position`` in again.

``metadata_hash`` covers the position, so a row that gets a new one has its hash
cleared. A kept hash would make a snapshot with the old position look identical.

Data-only.

Revision ID: 0177_bring_back_hidden_stacks
Revises: 0176_add_character_reference_centre
Create Date: 2026-12-23
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0177_bring_back_hidden_stacks"
down_revision: Union[str, None] = "0176_add_character_reference_centre"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    bind = op.get_bind()
    if "picture" not in sa.inspect(bind).get_table_names():
        return
    moved = bind.execute(
        sa.text(
            """
            SELECT id, ROW_NUMBER() OVER (
                PARTITION BY stack_id
                ORDER BY deleted, stack_position IS NULL, stack_position, id
            ) - 1 AS position
            FROM picture
            WHERE stack_id IN (
                SELECT stack_id FROM picture
                WHERE stack_id IS NOT NULL AND deleted = 0
                GROUP BY stack_id
                HAVING COUNT(CASE WHEN stack_position = 0 THEN 1 END) = 0
            )
            """
        )
    ).all()
    if moved:
        bind.execute(
            sa.text(
                "UPDATE picture SET stack_position = :position, metadata_hash = NULL "
                "WHERE id = :id AND stack_position IS NOT :position"
            ),
            [{"position": row.position, "id": row.id} for row in moved],
        )


def downgrade() -> None:
    # The gapped positions are not worth restoring: they hid the stack.
    pass
