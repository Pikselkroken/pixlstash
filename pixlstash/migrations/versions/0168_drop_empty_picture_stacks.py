"""Delete a picture stack when its last picture row is deleted.

Several code paths hard-delete picture rows (delete-forever from the Scrapheap,
the retention sweep, the missing-file purge, the startup cleanup, the
reference-folder scan and removal, and the restore's drop), with ORM deletes
and core deletes alike. None of them looked at the stack, so deleting the last
member of a stack left a ``picturestack`` row nothing points at. Nothing reads
such a row, but nothing removes it either, and they pile up.

As with ``0117_add_pending_ghost_cascade``, the vault does it itself: a
trigger on ``picture`` deletes the stack once no row, live or scrapheaped,
still carries its id. A soft-deleted member keeps its stack, because a
restore puts it back there. Taking a picture out of a stack without deleting
it is not covered here: that is an update, and the stack routes, the undo and
the duplicate review already delete the rows they empty.

The trigger is additive. An older build that opens this library only sees
empty stack rows go away, which it never read.

Empty rows left by earlier builds stay. Migrations here hold schema changes
only.

Revision ID: 0168_drop_empty_picture_stacks
Revises: 0167_add_skin_detail_render
Create Date: 2026-12-14
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0168_drop_empty_picture_stacks"
down_revision: Union[str, None] = "0167_add_skin_detail_render"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_TRIGGER_NAME = "trg_picturestack_drop_when_empty"

_TRIGGER = f"""
    CREATE TRIGGER IF NOT EXISTS {_TRIGGER_NAME}
    AFTER DELETE ON picture
    WHEN OLD.stack_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM picture WHERE stack_id = OLD.stack_id)
    BEGIN
        DELETE FROM picturestack WHERE id = OLD.stack_id;
    END
"""


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if not {"picture", "picturestack"} <= tables:
        # Partial databases used by migration tests carry no picture table, and
        # SQLite cannot create a trigger on a table that is absent.
        return
    op.execute(_TRIGGER)


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER_NAME}")
