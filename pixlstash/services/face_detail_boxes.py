"""The box a face detailer redraws: a stored face's box without the round-up.

A stored face box is the detector's box widened by ``CROP_EXPAND_SCALE`` and
rounded up to 64 px on the 512 px copy it was found on
(``Face.expand_face_bbox``). For a small face that makes it 2.7 to 7.6 times
the area, and a redraw from it turns the head and repaints collar and hair.
The same box without the round-up overlaps a hand-placed one at 0.95
(research ideas 20 and 27), so that is what the Detail face tool sends as its
mask.

Face extraction stores that box beside the rounded one (``Face.detail_bbox``),
so :func:`stored_detail_boxes` answers from the rows. A row made before the
column has none, and the round-up cannot be undone from the stored box: for
those :func:`detail_boxes` re-runs the detection the extractor ran on the same
reduced copy, rounds each detection the stored way to find its stored row, and
hands that row the unrounded box, which :func:`save_detail_boxes` keeps.
``expand_face_bbox`` itself is left alone: thumbnails, likeness and smart score
read the stored box.
"""

from __future__ import annotations

from sqlmodel import Session, select

from pixlstash.db_models.face import Face
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.face_extraction_task import CROP_EXPAND_SCALE

logger = get_logger(__name__)

# A stored box and the rounding of a fresh detection are the same numbers when
# nothing changed; below this the stored row is somebody else's face.
MIN_MATCH_IOU = 0.5


def stored_faces(db, picture_id: int) -> list[dict]:
    """The picture's stored faces on its first frame, as served, with a box,
    each with its stored ``detail_bbox`` (None on a row made before it)."""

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
        return [
            {**face.to_public_dict(), "detail_bbox": face.detail_bbox}
            for face in rows
            if face.bbox
        ]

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
    box = Face.widen_face_bbox(bbox, width, height, CROP_EXPAND_SCALE - 1.0)
    return [int(round(v * inv_scale)) for v in box]


def _answer(face, bbox, detected: bool) -> dict:
    return {
        "face_id": face["id"],
        "face_index": face["face_index"],
        "character_id": face["character_id"],
        "bbox": [int(round(v)) for v in bbox],
        "detected": detected,
    }


def stored_detail_boxes(faces):
    """:func:`detail_boxes`'s answer read off the rows, with no detection.

    None when a row has no ``detail_bbox`` (made before it was stored). A row
    whose detail box is its stored box (drawn by hand) is ``detected: false``.
    """
    if any(not face.get("detail_bbox") for face in faces):
        return None
    return [
        _answer(face, face["detail_bbox"], face["detail_bbox"] != face["bbox"])
        for face in faces
    ]


def save_detail_boxes(db, faces, boxes) -> None:
    """Keep *boxes* (:func:`detail_boxes`'s answer) on the rows that had none.

    Queued and not waited for: the answer is already made, and a write waits
    behind background work. A row whose box changed since it was read keeps
    NULL and is detected again next time. A row no detection matched keeps
    its stored box, on purpose: detection answers the same on the same
    picture, so leaving it NULL would load the face models on every call.
    """
    stored = {face["id"]: face for face in faces if not face.get("detail_bbox")}
    todo = {
        box["face_id"]: (stored[box["face_id"]]["bbox"], box["bbox"])
        for box in boxes
        if box["face_id"] in stored
    }
    if not todo:
        return

    def write(session: Session):
        rows = session.exec(select(Face).where(Face.id.in_(list(todo)))).all()
        for row in rows:
            read_bbox, detail = todo[row.id]
            if row.detail_bbox is None and row.bbox == read_bbox:
                row.detail_bbox = detail
                session.add(row)
        session.commit()

    def done(future):
        if future.cancelled() or future.exception() is not None:
            logger.warning(
                "Face detail boxes: could not keep the boxes of faces %s; they "
                "are detected again next time: %s",
                sorted(todo),
                "cancelled" if future.cancelled() else future.exception(),
            )

    db.submit_task(write).add_done_callback(done)


def detail_boxes(faces, detections, width: int, height: int, inv_scale: float):
    """One entry per stored face: its id, person and the box to redraw.

    *faces* are the picture's stored rows on frame 0 (``id``, ``face_index``,
    ``character_id``, ``bbox``); *detections* the detector's boxes on the
    reduced copy of *width* x *height*. A row whose box no detection rounds
    to (a face drawn by hand, or one detected before the picture was turned)
    keeps its stored ``detail_bbox`` if it has one (a drawn face this detector
    cannot see), else its stored box, marked ``detected: false``: a
    hand-drawn box was never rounded.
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
            _answer(
                face,
                unrounded_box(detections[best], width, height, inv_scale)
                if best is not None
                else face.get("detail_bbox") or stored,
                best is not None,
            )
        )
    return out
