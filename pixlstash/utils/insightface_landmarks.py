"""InsightFace's 3D 68 and 2D 106 landmarks for one known face, as the skin-detail fit needs them.

``BatchedFaceRunner`` skips the landmark models on purpose: face extraction never uses them. Skin detail does,
for the few faces it draws on, so this runs them per face on demand: the picture is cut around the stored
face box (padded 0.6 x its size each side, resized to 1024 px, so a small face is not what fails), the
detector runs on that crop at 640 px, and the face nearest the crop's centre gives its points. This is the
crop the research fitted on, so the fit lands where it was measured.
"""

from __future__ import annotations

import cv2
import numpy as np

from pixlstash.skin_detail.apply import FaceLandmarks
from pixlstash.utils.insightface_model_utils import (
    DEFAULT_MODEL_PACK,
    ensure_model_pack_available,
    insightface_root,
)

CROP_PAD = 0.6
CROP_SIDE = 1024
DET_SIZE = (640, 640)
DET_THRESH = 0.25
LANDMARK_MODULES = ["detection", "landmark_3d_68", "landmark_2d_106"]


def build_landmark_app(model_pack=DEFAULT_MODEL_PACK):
    """A FaceAnalysis that runs only the detector and the two landmark models, on the CPU (about 0.2 s a
    face). A GPU session would have to take its memory cap from the VRAM budget like face extraction's;
    add that with a caller that needs it."""
    from insightface.app import FaceAnalysis  # heavy; only loaded when skin detail runs

    ensure_model_pack_available(model_pack)
    app = FaceAnalysis(
        name=model_pack,
        root=insightface_root(),
        providers=["CPUExecutionProvider"],
        allowed_modules=LANDMARK_MODULES,
    )
    app.prepare(ctx_id=-1, det_thresh=DET_THRESH, det_size=DET_SIZE)
    return app


def enlarge(img, box, pad=CROP_PAD, side=CROP_SIDE):
    """The picture cut around box and resized so its long side is side px: (crop, scale, x0, y0)."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    cx0, cy0 = max(0, int(x0 - w * pad)), max(0, int(y0 - h * pad))
    cx1, cy1 = (
        min(img.shape[1], int(x1 + w * pad)),
        min(img.shape[0], int(y1 + h * pad)),
    )
    crop = img[cy0:cy1, cx0:cx1]
    if crop.size == 0:
        raise ValueError(
            f"face box {box} lies outside the {img.shape[1]}x{img.shape[0]} picture"
        )
    s = side / max(crop.shape[:2])
    return (
        cv2.resize(crop, None, fx=s, fy=s, interpolation=cv2.INTER_LANCZOS4),
        s,
        cx0,
        cy0,
    )


def face_landmarks(app, img, box, ref=None):
    """FaceLandmarks for the face inside box (picture px, x0 y0 x1 y1) of a BGR picture, or None when the
    detector finds no face in the crop. Raises ValueError when the box lies outside the picture."""
    big, s, x0, y0 = enlarge(img, box)
    faces = app.get(big)
    if not faces:
        return None
    c = np.array([big.shape[1] / 2, big.shape[0] / 2])
    f = min(faces, key=lambda f: np.linalg.norm((f.bbox[:2] + f.bbox[2:]) / 2 - c))
    lm68 = np.asarray(f.landmark_3d_68, np.float64).copy()
    lm68[:, :2] = lm68[:, :2] / s + [x0, y0]
    lm68[:, 2] /= s
    lm106 = np.asarray(f.landmark_2d_106, np.float64) / s + [x0, y0]
    return FaceLandmarks(lm68=lm68, lm106=lm106, ref=ref, bbox=[float(v) for v in box])
