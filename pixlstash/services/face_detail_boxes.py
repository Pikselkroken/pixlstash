"""The box a face detailer redraws: a stored face's box without the round-up.

A stored face box is the detector's box widened by ``CROP_EXPAND_SCALE`` and
rounded up to 64 px on the 512 px copy it was found on
(``Face.expand_face_bbox``). For a small face that makes it 2.7 to 7.6 times
the area, and a redraw from it turns the head and repaints collar and hair.
The same box without the round-up overlaps a hand-placed one at 0.95
(research ideas 20 and 27), so that is what the Detail face tool sends as its
mask.

The round-up loses the detector's own size, so it cannot be undone from the
stored box. :func:`detail_boxes` re-runs the detection the extractor ran on the
same reduced copy, rounds each detection the stored way to find its stored
row, and hands that row the unrounded box. ``expand_face_bbox`` itself is left
alone: thumbnails, likeness and smart score read the stored box.
"""

from __future__ import annotations

from sqlmodel import Session, select

from pixlstash.db_models.face import Face
from pixlstash.tasks.face_extraction_task import CROP_EXPAND_SCALE

# A stored box and the rounding of a fresh detection are the same numbers when
# nothing changed; below this the stored row is somebody else's face.
MIN_MATCH_IOU = 0.5


def stored_faces(db, picture_id: int) -> list[dict]:
    """The picture's stored faces on its first frame, as served, with a box."""

    def fetch(session: Session):
        rows = session.exec(
            select(Face)
            .where(
                Face.picture_id == picture_id,
                Face.frame_index == 0,
                Face.face_index >= 0,
            )
            .order_by(Face.face_index)
        ).all()
        return [face.to_public_dict() for face in rows if face.bbox]

    return db.run_immediate_read_task(fetch)


def _iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def unrounded_box(bbox, width: int, height: int, inv_scale: float) -> list[int]:
    """*bbox* (detector, reduced copy) widened about its centre, scaled back.

    The stored box's widening without its 64 px round-up, clamped to the
    reduced copy of *width* x *height* as the stored one is.
    """
    x1, y1, x2, y2 = (float(v) for v in bbox)
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    hw, hh = (x2 - x1) * CROP_EXPAND_SCALE / 2, (y2 - y1) * CROP_EXPAND_SCALE / 2
    box = [
        max(0.0, cx - hw),
        max(0.0, cy - hh),
        min(float(width), cx + hw),
        min(float(height), cy + hh),
    ]
    return [int(round(v * inv_scale)) for v in box]


def detail_boxes(faces, detections, width: int, height: int, inv_scale: float):
    """One entry per stored face: its id, person and the box to redraw.

    *faces* are the picture's stored rows on frame 0 (``id``, ``face_index``,
    ``character_id``, ``bbox``); *detections* the detector's boxes on the
    reduced copy of *width* x *height*. A row whose box no detection rounds
    to (a face drawn by hand, or one detected before the picture was turned)
    keeps its stored box, marked ``detected: false``: a hand-drawn box was
    never rounded.
    """
    rounded = []
    for det in detections:
        box = Face.expand_face_bbox(
            [float(v) for v in det], width, height, CROP_EXPAND_SCALE - 1.0
        )
        rounded.append([v * inv_scale for v in box])
    taken: set[int] = set()
    out = []
    for face in faces:
        stored = face["bbox"]
        best, best_iou = None, MIN_MATCH_IOU
        for i, box in enumerate(rounded):
            score = _iou(stored, box)
            if i not in taken and score >= best_iou:
                best, best_iou = i, score
        if best is not None:
            taken.add(best)
        out.append(
            {
                "face_id": face["id"],
                "face_index": face["face_index"],
                "character_id": face["character_id"],
                "bbox": (
                    unrounded_box(detections[best], width, height, inv_scale)
                    if best is not None
                    else [int(round(v)) for v in stored]
                ),
                "detected": best is not None,
            }
        )
    return out
