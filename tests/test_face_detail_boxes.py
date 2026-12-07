"""The Detail face tool's box: a stored face's box without the 64 px round-up.

Pure: :func:`detail_boxes` is handed the stored rows and the detector's boxes,
so no detector runs here. The route that feeds it (``POST
/pictures/{id}/faces/detail-boxes``) only adds the detection.
"""

from pixlstash.db_models.face import Face
from pixlstash.services.face_detail_boxes import (
    CROP_EXPAND_SCALE,
    detail_boxes,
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
