"""Turn the Segment boxes of a photo with an EXIF orientation to the shown frame.

Segment stored its boxes in the frame of the file's pixels, while the picture is
shown turned by its EXIF orientation, so on a photo with an orientation of 2-8
the boxes sat in the wrong place. This turns those boxes to the shown frame. A
TIFF (Pillow turns one on open, so its boxes are in the shown frame) and a video
keep theirs, as does a picture with no stored size, which cannot be turned.

A picture with a rotate in the operation log loses its boxes instead: a rotate
rewrites the orientation and turns the boxes with it, and the rows carry no time
that tells which frame they are in. Running Segment again draws them anew. Faces
are in the shown frame already and are left alone.

Rewriting rows, rather than clearing them to NULL, is an exception to the rule
for migrations in CLAUDE.md, approved for this case.

Data-only.

Revision ID: 0164_turn_segment_boxes_upright
Revises: 0163_add_face_detail_bbox
Create Date: 2026-12-10
"""

import json
import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0164_turn_segment_boxes_upright"
down_revision: Union[str, None] = "0163_add_face_detail_bbox"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

logger = logging.getLogger(__name__)

# A point (x, y) of a w x h file, as shown for each EXIF orientation: the moves
# ``ImageOps.exif_transpose`` makes on the pixels. Kept here, not imported, so
# the migration does not change when app code does.
_TO_SHOWN = {
    2: lambda x, y, w, h: (w - x, y),
    3: lambda x, y, w, h: (w - x, h - y),
    4: lambda x, y, w, h: (x, h - y),
    5: lambda x, y, w, h: (y, x),
    6: lambda x, y, w, h: (h - y, x),
    7: lambda x, y, w, h: (h - y, w - x),
    8: lambda x, y, w, h: (y, w - x),
}
_TRANSPOSED = (5, 6, 7, 8)

# ``OP_PICTURES_ROTATE`` in ``services/operation_log_service.py``.
_ROTATE_OP_TYPE = "pictures.rotate"


def _shown_box(box, orientation, width, height):
    """Return the stored *box* as shown for *orientation*, clamped to that size."""
    to_shown = _TO_SHOWN[orientation]
    shown_w, shown_h = width, height
    if orientation in _TRANSPOSED:
        shown_w, shown_h = height, width
    xa, ya = to_shown(box[0], box[1], width, height)
    xb, yb = to_shown(box[2], box[3], width, height)
    return [
        min(max(min(xa, xb), 0), shown_w),
        min(max(min(ya, yb), 0), shown_h),
        min(max(max(xa, xb), 0), shown_w),
        min(max(max(ya, yb), 0), shown_h),
    ]


# A shown point (x, y) of a w x h file, back in the file's frame: the inverse
# of each move in ``_TO_SHOWN``.
_TO_FILE = {
    2: lambda x, y, w, h: (w - x, y),
    3: lambda x, y, w, h: (w - x, h - y),
    4: lambda x, y, w, h: (x, h - y),
    5: lambda x, y, w, h: (y, x),
    6: lambda x, y, w, h: (y, h - x),
    7: lambda x, y, w, h: (w - y, h - x),
    8: lambda x, y, w, h: (w - y, x),
}


def _file_box(box, orientation, width, height):
    """Return a shown *box* in the frame of the w x h file, clamped to it."""
    to_file = _TO_FILE[orientation]
    xa, ya = to_file(box[0], box[1], width, height)
    xb, yb = to_file(box[2], box[3], width, height)
    return [
        min(max(min(xa, xb), 0), width),
        min(max(min(ya, yb), 0), height),
        min(max(max(xa, xb), 0), width),
        min(max(max(ya, yb), 0), height),
    ]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    needed = {
        "picture": {"id", "orientation", "format", "is_video", "width", "height"},
        "detection": {"id", "picture_id", "bbox"},
        "operation": {"op_type", "target_ids"},
    }
    tables = set(inspector.get_table_names())
    for table, columns in needed.items():
        if table not in tables:
            # Partial databases used by migration tests carry no picture table.
            logger.info("Segment boxes: none turned, no %s table", table)
            return
        missing = columns - {col["name"] for col in inspector.get_columns(table)}
        if missing:
            logger.info(
                "Segment boxes: none turned, %s lacks %s", table, sorted(missing)
            )
            return

    rotated = set()
    for (target_ids,) in bind.execute(
        sa.text("SELECT target_ids FROM operation WHERE op_type = :op_type"),
        {"op_type": _ROTATE_OP_TYPE},
    ):
        rotated.update(json.loads(target_ids))

    deletes, updates = [], []
    rows = bind.execute(
        sa.text(
            "SELECT detection.id, detection.picture_id, detection.bbox, "
            "picture.orientation, picture.format, picture.is_video, "
            "picture.width, picture.height "
            "FROM detection JOIN picture ON picture.id = detection.picture_id"
        )
    )
    for det_id, picture_id, bbox, orientation, fmt, is_video, width, height in rows:
        if picture_id in rotated:
            deletes.append({"id": det_id})
        elif (
            orientation in _TO_SHOWN
            and (fmt or "").upper() not in ("TIFF", "TIF")
            and not is_video
            and width
            and height
            and bbox
        ):
            box = _shown_box(json.loads(bbox), orientation, width, height)
            updates.append({"id": det_id, "bbox": json.dumps(box)})

    if deletes:
        bind.execute(sa.text("DELETE FROM detection WHERE id = :id"), deletes)
    if updates:
        bind.execute(
            sa.text("UPDATE detection SET bbox = :bbox WHERE id = :id"), updates
        )
    logger.info(
        "Segment boxes: turned %d to the shown frame, deleted %d on rotated pictures",
        len(updates),
        len(deletes),
    )


def downgrade() -> None:
    """Turn the boxes back to the file's frame, where older builds draw them.

    Left as they are, an older build draws them in the wrong place, and the
    next upgrade turns them a second time. Each box goes through the inverse
    of ``_TO_SHOWN``; rows the upgrade deleted are gone.
    """
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if not {"picture", "detection"} <= tables:
        logger.info("Segment boxes: none turned back, no picture or detection table")
        return
    updates = []
    rows = bind.execute(
        sa.text(
            "SELECT detection.id, detection.bbox, picture.orientation, "
            "picture.format, picture.is_video, picture.width, picture.height "
            "FROM detection JOIN picture ON picture.id = detection.picture_id"
        )
    )
    for det_id, bbox, orientation, fmt, is_video, width, height in rows:
        if (
            orientation in _TO_FILE
            and (fmt or "").upper() not in ("TIFF", "TIF")
            and not is_video
            and width
            and height
            and bbox
        ):
            box = _file_box(json.loads(bbox), orientation, width, height)
            updates.append({"id": det_id, "bbox": json.dumps(box)})
    if updates:
        bind.execute(
            sa.text("UPDATE detection SET bbox = :bbox WHERE id = :id"), updates
        )
    logger.info("Segment boxes: turned %d back to the file's frame", len(updates))
