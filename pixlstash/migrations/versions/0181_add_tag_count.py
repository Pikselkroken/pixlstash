"""Add ``tag_count``: pictures per tag, kept by triggers on ``tag`` and ``picture``.

``tag_count`` holds, per tag, how many pictures outside the Scrapheap carry it
(``pictures``) and how many binned ones do (``binned``), so the Tags board and
``GET /tags`` read one row per tag rather than walk the ``tag`` index. See
``db_models/tag.py``.

Five triggers keep it: a tag row inserted, deleted or changed, a picture moved
in or out of the Scrapheap, and a picture deleted. A deleted picture's tags go
by cascade after its row is gone, when their trigger can no longer tell
whether the picture was binned, so the picture's own trigger subtracts them
first. Pending-retag sentinels never get a row. A tag no picture carries any
more keeps its row at zero.

The table is filled from the existing rows once. A migration that rebuilds
``tag`` or ``picture`` drops these triggers with the table and has to create
them again.

Revision ID: 0181_add_tag_count
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-11
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_add_tag_count"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

# Pending-retag sentinels: "__tag" and "__tag:<engine>".
_COUNTED = r"NOT LIKE '/_/_tag%' ESCAPE '/'"

_ADD = (
    "INSERT INTO tag_count (tag, pictures, binned) "
    "SELECT NEW.tag, deleted IS NOT 1, deleted IS 1 FROM picture "
    "WHERE id = NEW.picture_id{also} "
    "ON CONFLICT (tag) DO UPDATE SET pictures = pictures + excluded.pictures, "
    "binned = binned + excluded.binned;"
)
_SUBTRACT = (
    "UPDATE tag_count SET "
    "pictures = pictures - (SELECT deleted IS NOT 1 FROM picture WHERE id = OLD.picture_id), "
    "binned = binned - (SELECT deleted IS 1 FROM picture WHERE id = OLD.picture_id) "
    "WHERE tag = OLD.tag AND EXISTS (SELECT 1 FROM picture WHERE id = OLD.picture_id);"
)

_TRIGGERS = {
    "trg_tag_count_tag_insert": (
        f"AFTER INSERT ON tag WHEN NEW.tag {_COUNTED} BEGIN {_ADD.format(also='')} END"
    ),
    "trg_tag_count_tag_delete": f"AFTER DELETE ON tag BEGIN {_SUBTRACT} END",
    "trg_tag_count_tag_update": (
        "AFTER UPDATE OF tag, picture_id ON tag "
        f"BEGIN {_SUBTRACT} {_ADD.format(also=f' AND NEW.tag {_COUNTED}')} END"
    ),
    "trg_tag_count_picture_bin": (
        "AFTER UPDATE OF deleted ON picture "
        "WHEN (OLD.deleted IS 1) IS NOT (NEW.deleted IS 1) BEGIN "
        "UPDATE tag_count SET "
        "pictures = pictures + (NEW.deleted IS NOT 1) - (OLD.deleted IS NOT 1), "
        "binned = binned + (NEW.deleted IS 1) - (OLD.deleted IS 1) "
        "WHERE tag IN (SELECT tag FROM tag WHERE picture_id = NEW.id); END"
    ),
    "trg_tag_count_picture_delete": (
        "BEFORE DELETE ON picture BEGIN "
        "UPDATE tag_count SET pictures = pictures - (OLD.deleted IS NOT 1), "
        "binned = binned - (OLD.deleted IS 1) "
        "WHERE tag IN (SELECT tag FROM tag WHERE picture_id = OLD.id); END"
    ),
}

# Every tag row whose picture exists counted once (a list of ids, not a join,
# so SQLite reads the (picture_id, tag) index), then the binned pictures' rows
# moved across.
_FILL = (
    "INSERT INTO tag_count (tag, pictures, binned) "
    "SELECT tag, SUM(n) - SUM(b), SUM(b) FROM ("
    "SELECT tag, COUNT(*) AS n, 0 AS b FROM tag "
    "WHERE picture_id IN (SELECT id FROM picture) GROUP BY tag "
    "UNION ALL "
    "SELECT tag.tag, 0, COUNT(*) FROM tag JOIN picture ON picture.id = tag.picture_id "
    "WHERE picture.deleted IS 1 GROUP BY tag.tag"
    f") WHERE tag {_COUNTED} GROUP BY tag"
)


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if not {"tag", "picture"} <= tables:
        # Partial databases used by migration tests carry neither.
        return
    if "tag_count" not in tables:
        op.create_table(
            "tag_count",
            sa.Column("tag", sa.String(), primary_key=True),
            sa.Column("pictures", sa.Integer(), nullable=False),
            sa.Column("binned", sa.Integer(), nullable=False),
            sa.Column(
                "library_id",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("1"),
            ),
        )
    bind.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_tag_count_library_id ON tag_count (library_id)"
    )
    for name in _TRIGGERS:
        bind.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
    bind.exec_driver_sql("DELETE FROM tag_count")
    bind.exec_driver_sql(_FILL)
    for name, body in _TRIGGERS.items():
        bind.exec_driver_sql(f"CREATE TRIGGER {name} {body}")


def downgrade() -> None:
    bind = op.get_bind()
    for name in _TRIGGERS:
        bind.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
    if "tag_count" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("tag_count")
