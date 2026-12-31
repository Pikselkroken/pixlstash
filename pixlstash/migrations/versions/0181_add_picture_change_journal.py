"""Let the database record which pictures changed what a text search reads.

The text search can keep the embeddings in memory and the words of the texts
in an index (``pixlstash/search``). Both copies need to know which pictures
changed since they were made. Many code paths write these columns, some with
plain SQL, so the vault records it itself, as ``pending_ghost_cascade`` does.

``picture_change`` holds one row per picture, and ``seq`` grows with every
change. A copy made at ``seq`` N is right for every picture without a row
above N. AUTOINCREMENT guarantees that a number is never given out twice, also
when the newest rows are gone.

The triggers delete and insert. ``INSERT OR REPLACE`` would keep the old row
when the outer statement says ``OR IGNORE``, because SQLite then applies the
outer rule inside the trigger too.

Pictures from before this migration have no row, and need none: no copy is
older than the table.

Revision ID: 0181_add_picture_change_journal
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_add_picture_change_journal"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_TABLE = """
    CREATE TABLE IF NOT EXISTS picture_change (
        seq         INTEGER PRIMARY KEY AUTOINCREMENT,
        picture_id  INTEGER NOT NULL UNIQUE
    )
"""

_RECORD = """
            DELETE FROM picture_change WHERE picture_id = {row}.id;
            INSERT INTO picture_change (picture_id) VALUES ({row}.id);
"""

_TRIGGERS = {
    "trg_picture_change_insert": ("INSERT", ("NEW",)),
    "trg_picture_change_delete": ("DELETE", ("OLD",)),
    "trg_picture_change_update": (
        "UPDATE OF id, text_embedding, image_embedding, description, ocr_text,"
        " comfyui_positive_prompt",
        ("OLD", "NEW"),
    ),
}


def upgrade() -> None:
    op.execute(_TABLE)
    if "picture" not in set(sa.inspect(op.get_bind()).get_table_names()):
        # Partial databases used by migration tests carry no picture table, and
        # SQLite cannot create a trigger on a table that is absent.
        return
    for name, (event, rows) in _TRIGGERS.items():
        body = "".join(_RECORD.format(row=row) for row in rows)
        op.execute(
            f"CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON picture"
            f" BEGIN {body} END"
        )


def downgrade() -> None:
    for name in _TRIGGERS:
        op.execute(f"DROP TRIGGER IF EXISTS {name}")
    op.execute("DROP TABLE IF EXISTS picture_change")
