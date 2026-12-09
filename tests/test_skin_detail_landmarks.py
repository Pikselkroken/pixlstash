"""Skin detail at apply time on a real picture: InsightFace's 68 and 106 points, the fit, and the drawing.

Runs the buffalo_l landmark models on the CPU, so it needs the model pack; that keeps it out of the gate
(see DEFERRED_FROM_GATE), like the other suites that load InsightFace.
"""

from pathlib import Path

import cv2
import numpy as np
import pytest

from pixlstash.skin_detail import geometry as G
from pixlstash.skin_detail.apply import StackEntry, apply, new_layer
from pixlstash.utils.insightface_landmarks import build_landmark_app, face_landmarks

PICTURE = Path(__file__).resolve().parent.parent / "pictures" / "Reference1.png"


@pytest.fixture(scope="module")
def found():
    app = build_landmark_app()
    img = cv2.imread(str(PICTURE))
    faces = app.get(img)
    assert len(faces) == 1
    box = [float(v) for v in faces[0].bbox]
    return app, img, box


def test_landmarks_are_deterministic_and_fit_inside_the_face(found):
    app, img, box = found
    a = face_landmarks(app, img, box, ref="r1")
    b = face_landmarks(app, img, box, ref="r1")
    assert np.array_equal(a.lm68, b.lm68) and np.array_equal(a.lm106, b.lm106)
    face = G.fit_face(a.lm68, a.lm106)
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    inner = face.pts[:468]
    assert (inner[:, 0] > x0 - 0.2 * w).all() and (inner[:, 0] < x1 + 0.2 * w).all()
    assert (inner[:, 1] > y0 - 0.3 * h).all() and (inner[:, 1] < y1 + 0.2 * h).all()
    assert abs(face.yaw) < 30  # a near-front portrait
    assert 0.5 * w < face.width < 1.5 * w


def test_marks_land_on_the_face_and_redraw_identically(found):
    app, img, box = found
    lm = face_landmarks(app, img, box, ref="r1")
    uv = G.UV_PX
    stack = [
        StackEntry(
            new_layer(
                "moles",
                moles=[
                    dict(id="m1", u=float(uv[205, 0]), v=float(uv[205, 1]), d_mm=3.5)
                ],
            ),
            0.5,
        ),
        StackEntry(
            new_layer(
                "blemishes",
                blemishes=[
                    dict(id="b1", kind="faded", u=262.0, v=702.0, d_mm=3.4, seed=1)
                ],
            ),
            1.0,
        ),
    ]
    out, report = apply(img, [lm], stack)
    assert report.skipped == []
    changed = (out != img).any(-1)
    ys, xs = np.nonzero(changed)
    assert len(xs) > 10
    x0, y0, x1, y1 = box
    assert xs.min() >= x0 and xs.max() <= x1 and ys.min() >= y0 and ys.max() <= y1
    again, _ = apply(img, [face_landmarks(app, img, box, ref="r1")], stack)
    assert np.array_equal(out, again)
