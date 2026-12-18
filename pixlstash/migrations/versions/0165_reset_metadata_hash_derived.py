"""Reset picture.metadata_hash so it is recomputed without recalculated columns.

``database._HASH_SKIP_COLS`` now also leaves out the columns PixlStash
recalculates on its own (likeness data, prompt match, tag uncertainty, pixel
hashes, layout bookkeeping, workflow fingerprints, thumbnail size and crop).
Existing hashes were computed with those columns folded in, and a snapshot
copies the stored hash, so a picture's first write after the update would make
it differ from every snapshot taken before that write, including ones taken
after the update. Reset them to NULL so they
are recomputed with the current algorithm. The hash is repopulated lazily - by
the ``after_flush`` hook on the next write, by
``RestoreService.compare_hashes`` on demand and by the next snapshot capture -
and the full restore preview computes a missing one on the spot, so no
application logic belongs here. Data-only; no schema change.

Revision ID: 0165_reset_metadata_hash_derived
Revises: 0164_turn_segment_boxes_upright
Create Date: 2026-12-10 00:00:00.000000

"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0165_reset_metadata_hash_derived"
down_revision: Union[str, None] = "0164_turn_segment_boxes_upright"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    # Force a recompute with the current skip set. No-op on a fresh DB where
    # the column is already NULL.
    if "picture" in sa.inspect(op.get_bind()).get_table_names():
        op.execute("UPDATE picture SET metadata_hash = NULL")


def downgrade() -> None:
    # Data-only reset; the prior hash values cannot be restored, and the older
    # code recomputes its own hashes on demand, so this is a no-op.
    pass
