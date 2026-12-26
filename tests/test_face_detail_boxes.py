"""The Detail face tool's box: a stored face's box without the 64 px round-up.

:func:`detail_boxes` is handed the stored rows and the detector's boxes, so no
detector runs here. The route that feeds it (``POST
/pictures/{id}/faces/detail-boxes``) answers from the stored ``detail_bbox``
and adds the detection only for rows stored without one.
"""

from concurrent.futures import Future

from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from pixlstash.db_models.face import Face
from pixlstash.services.face_detail_boxes import (
    CROP_EXPAND_SCALE,
    detail_boxes,
    save_detail_boxes,
    stored_detail_boxes,
    unrounded_box,
)

# A 512 x 384 reduced copy of a 1536 x 1152 picture.
WIDTH, HEIGHT, SCALE = 512, 384, 3.0
SMALL = [100.0, 100.0, 140.0, 150.0]  # 40 x 50 on the copy
OTHER = [300.0, 120.0, 360.0, 190.0]


def _stored(det, face_id, face_index, character_id=None):
    box = Face.expand_face_bbox(det, WIDTH, HEIGHT, CROP_EXPAND_SCALE - 1.0)
    return {
        "id": face_id,
        "face_index": face_index,
        "character_id": character_id,
        "bbox": [v * SCALE for v in box],
    }


def test_each_stored_face_gets_its_own_unrounded_box():
    """Wrong if a face gets the other's box, or the rounded one back."""
    faces = [_stored(SMALL, 7, 0, character_id=3), _stored(OTHER, 8, 1)]
    # Detections in another order than the rows: matched by box, not position.
    out = detail_boxes(faces, [OTHER, SMALL], WIDTH, HEIGHT, SCALE)
    assert [row["face_id"] for row in out] == [7, 8]
    assert out[0]["character_id"] == 3
    # 40 x 50 widened 1.25x is 50 x 62.5 about (120, 125), times 3.
    assert out[0]["bbox"] == [285, 281, 435, 469]
    assert out[0]["bbox"] == unrounded_box(SMALL, WIDTH, HEIGHT, SCALE)
    assert out[1]["bbox"] == unrounded_box(OTHER, WIDTH, HEIGHT, SCALE)
    assert all(row["detected"] for row in out)
    # The stored (rounded) box is 64 x 64 on the copy: far larger.
    stored_w = faces[0]["bbox"][2] - faces[0]["bbox"][0]
    assert stored_w > (out[0]["bbox"][2] - out[0]["bbox"][0]) * 1.2


def test_a_face_no_detection_matches_keeps_its_stored_box():
    """A box drawn by hand was never rounded; nothing is borrowed for it."""
    drawn = {"id": 9, "face_index": 0, "character_id": None, "bbox": [10, 10, 60, 70]}
    out = detail_boxes([drawn], [OTHER], WIDTH, HEIGHT, SCALE)
    assert out == [
        {
            "face_id": 9,
            "face_index": 0,
            "character_id": None,
            "bbox": [10, 10, 60, 70],
            "detected": False,
        }
    ]


def test_one_detection_serves_one_face():
    """Two rows over one detection: the second keeps its stored box."""
    faces = [_stored(SMALL, 1, 0), _stored(SMALL, 2, 1)]
    out = detail_boxes(faces, [SMALL], WIDTH, HEIGHT, SCALE)
    assert [row["detected"] for row in out] == [True, False]


def _row(face_id, bbox, detail_bbox):
    return {
        "id": face_id,
        "face_index": face_id,
        "character_id": None,
        "bbox": bbox,
        "detail_bbox": detail_bbox,
    }


def test_stored_detail_boxes_answer_without_detection():
    """Wrong if a stored detail box is ignored, or a drawn box reads as detected."""
    detected = _stored(SMALL, 1, 0)["bbox"]
    detail = Face.widen_face_bbox(SMALL, WIDTH, HEIGHT, CROP_EXPAND_SCALE - 1.0)
    detail = [v * SCALE for v in detail]
    drawn = [10, 10, 60, 70]
    out = stored_detail_boxes([_row(1, detected, detail), _row(2, drawn, drawn)])
    assert out[0]["bbox"] == unrounded_box(SMALL, WIDTH, HEIGHT, SCALE)
    assert out[0]["detected"] is True
    assert out[1] == {
        "face_id": 2,
        "face_index": 2,
        "character_id": None,
        "bbox": drawn,
        "detected": False,
    }


def test_a_row_without_a_detail_box_needs_detection():
    """One row stored before the column sends the whole picture to the detector."""
    drawn = [10, 10, 60, 70]
    assert stored_detail_boxes([_row(1, drawn, drawn), _row(2, drawn, None)]) is None


def test_face_keeps_its_detail_box():
    face = Face(bbox=[0, 0, 64, 64], detail_bbox=[4.5, 6.0, 50.0, 58.25])
    assert face.detail_bbox == [4.5, 6.0, 50.0, 58.25]
    assert Face(bbox=[0, 0, 64, 64]).detail_bbox is None


class _Db:
    """Runs a submitted write at once on an in-memory face table."""

    def __init__(self, engine):
        self.engine = engine

    def submit_task(self, func):
        future = Future()
        with Session(self.engine) as session:
            future.set_result(func(session))
        return future


def test_detected_boxes_are_kept_only_where_none_was_and_the_box_is_unchanged():
    """Wrong if a stored detail box is overwritten, or one is kept on a moved face."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine, tables=[Face.__table__])
    old, moved, done = [0, 0, 64, 64], [0, 0, 128, 128], [1.0, 2.0, 30.0, 40.0]
    with Session(engine) as session:
        for face_id, bbox, detail in (
            (1, old, None),
            (2, moved, None),
            (3, old, done),
        ):
            session.add(
                Face(
                    id=face_id,
                    picture_id=1,
                    face_index=face_id,
                    library_id=1,
                    bbox=bbox,
                    detail_bbox=detail,
                )
            )
        session.commit()
    # As read before the write: face 2 has moved since, face 3 been filled.
    read = [_row(1, old, None), _row(2, old, None), _row(3, old, None)]
    answer = [
        {"face_id": i, "bbox": [5, 6, 50, 60], "detected": True} for i in (1, 2, 3)
    ]
    save_detail_boxes(_Db(engine), read, answer)
    with Session(engine) as session:
        kept = {f.id: f.detail_bbox for f in session.exec(select(Face)).all()}
    assert kept == {1: [5, 6, 50, 60], 2: None, 3: done}


def test_a_face_no_detection_matches_keeps_its_stored_box_for_good():
    """Kept on purpose: the detector answers the same next time, so leaving it
    NULL would load the face models on every Detail face for that picture."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine, tables=[Face.__table__])
    drawn = [10, 10, 60, 70]
    with Session(engine) as session:
        session.add(Face(id=1, picture_id=1, face_index=0, library_id=1, bbox=drawn))
        session.commit()
    read = [_row(1, drawn, None)]
    out = detail_boxes(read, [], WIDTH, HEIGHT, SCALE)
    save_detail_boxes(_Db(engine), read, out)
    with Session(engine) as session:
        assert session.get(Face, 1).detail_bbox == drawn
    assert stored_detail_boxes([_row(1, drawn, drawn)])[0]["detected"] is False


def test_an_unmatched_face_with_a_detail_box_keeps_it_on_a_mixed_picture():
    """A drawn face added to an old picture: its stored detail box, not the
    rounded one, while the old row beside it is detected."""
    drawn_style = _stored(OTHER, 2, 1)
    detail = [v * SCALE for v in [295.0, 111.25, 365.0, 198.75]]
    faces = [
        {**_stored(SMALL, 1, 0), "detail_bbox": None},
        {**drawn_style, "detail_bbox": detail},
    ]
    out = detail_boxes(faces, [SMALL], WIDTH, HEIGHT, SCALE)
    assert out[0]["detected"] is True
    assert out[1]["bbox"] == [int(round(v)) for v in detail]
    assert out[1]["detected"] is False
