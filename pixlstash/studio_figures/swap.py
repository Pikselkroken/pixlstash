"""The face step's pictures (ideas 192, 212, 270 and 278; the crop and paste as idea 102 runs them).

Each person's face is found in the render, cut out as a square three faces
wide at 1024 px, given the person's own face by the face edit workflow, and
pasted back through an oval with a 16 px blend: a wide one over head and hair,
or one that stops at the brows when the outfit puts something on the head, so
the hat the render drew stays (idea 230).

The face comes from the calmest of the person's reference pictures
(:func:`calmest`): the edit copies a laugh or a turned head. A head the render
turned more than MAX_TURN degrees away is left as drawn, since the edit
paints a face on the back of it.

The research found each drawn person with a YOLO person detector first. Here
the person's own 3D figure box stands in for that box: the render draws each
person over their figure, at most about a tenth taller (a little room is left
above and to the sides), so the face is searched in the top of that box with
the same InsightFace detector, on the box enlarged twice as the research did.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import gaussian_filter, grey_dilation, laplace

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.image_processing.transparency import opaque_rgb
from pixlstash.utils.insightface_model_utils import (
    DEFAULT_MODEL_PACK,
    ensure_model_pack_available,
    insightface_root,
)

logger = get_logger(__name__)

SIDE = 1024  # the close crop's side
CROP_FACES = 3.0  # the crop is this many face sizes wide
REF_SIDE = 704  # the head picture the swap is given
HEAD_SIDE = 768  # the head picture the render is given
BIG = dict(width=2.4, above=1.0, below=0.3)  # the paste-back ellipse, in face sizes
BROW = dict(BIG, above=0.0)  # the same, stopping at the face box's top: about the brows
BLEND_PX = 16
# How far past its figure's box a drawn person may reach, as shares of the box.
ROOM_ABOVE, ROOM_SIDE = 0.10, 0.05
MAX_TURN = 75.0  # degrees from the camera; a head turned further keeps its drawn face
# A reference face is clear from this detector score and this height in pixels.
CLEAR_SCORE, CLEAR_HEIGHT = 0.6, 96

_lock = threading.Lock()
_app = None


def face_app():
    """InsightFace's face detector and 68-point landmarks (which also give the
    head's turn), on the CPU, loaded once."""
    global _app
    with _lock:
        if _app is None:
            from insightface.app import FaceAnalysis  # heavy; only loaded for a shoot

            ensure_model_pack_available(DEFAULT_MODEL_PACK)
            app = FaceAnalysis(
                name=DEFAULT_MODEL_PACK,
                root=insightface_root(),
                providers=["CPUExecutionProvider"],
                allowed_modules=["detection", "landmark_3d_68"],
            )
            app.prepare(ctx_id=-1)
            _app = app
        return _app


def own_face(faces: list, near: list[list[float]] | None):
    """Of InsightFace's *faces*, the person's. *near* holds their stored face
    boxes ``[x0, y0, x1, y1]`` in the picture as shown: the first box with a
    face's centre in it gives the face whose centre is nearest the box's
    centre. With no *near*, the biggest. None when no box has a face in it.

    In a group picture the biggest face can be someone else's. A stored box
    this detector finds nothing in (drawn by hand, or found at a lower
    detector threshold) gives nothing: the faces around it are other people's.
    A picture can show the person more than once (a character sheet), so each
    of their boxes is tried.
    """
    if near is None:
        if not faces:
            return None
        return max(
            faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])
        )
    for box in near:
        inside = [
            f
            for f in faces
            if box[0] <= (f.bbox[0] + f.bbox[2]) / 2 <= box[2]
            and box[1] <= (f.bbox[1] + f.bbox[3]) / 2 <= box[3]
        ]
        if inside:
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            return min(
                inside,
                key=lambda f: (
                    ((f.bbox[0] + f.bbox[2]) / 2 - cx) ** 2
                    + ((f.bbox[1] + f.bbox[3]) / 2 - cy) ** 2
                ),
            )
    return None


def _reference_face(path: Path, near: list[list[float]] | None):
    """A reference picture, upright and opaque, and the person's face in it
    (:func:`own_face`).

    Raises:
        ValueError: no face in the picture.
    """
    im = opaque_rgb(exif_transposed(Image.open(path)), source=str(path))
    found = own_face(face_app().get(np.asarray(im)[:, :, ::-1].copy()), near)
    if found is None:
        raise ValueError(f"No face found in the reference picture {path}.")
    return im, found


@dataclass
class FaceMeasure:
    """What :func:`calmest` compares of a reference picture's face."""

    det_score: float
    height: float  # the face box's, pixels
    gap: float  # between the inner lips, as a share of the height
    turn: float  # degrees, signed: 0 looks at the camera
    eyes: float  # eye aspect ratio, the mean of both
    sharpness: float  # Laplacian variance of the grey face at 256 x 256

    @property
    def clear(self) -> bool:
        return self.det_score >= CLEAR_SCORE and self.height >= CLEAR_HEIGHT


def measure(path: Path, *, near: list[list[float]] | None) -> FaceMeasure:
    """The person's face in their reference picture, measured (idea 212).

    Raises:
        ValueError: no face in the picture.
    """
    im, face = _reference_face(path, near)
    x0, y0, x1, y1 = (float(v) for v in face.bbox[:4])
    points = np.asarray(face.landmark_3d_68, np.float64)[:, :2]

    def opening(first: int) -> float:
        p = points[first : first + 6]
        tall = np.linalg.norm(p[1] - p[5]) + np.linalg.norm(p[2] - p[4])
        return float(tall / (2 * np.linalg.norm(p[0] - p[3])))

    inside = (
        max(0, round(x0)),
        max(0, round(y0)),
        min(im.width, round(x1)),
        min(im.height, round(y1)),
    )
    grey = im.convert("L").crop(inside).resize((256, 256))
    return FaceMeasure(
        det_score=float(face.det_score),
        height=y1 - y0,
        gap=float(np.mean(points[[67, 66, 65], 1] - points[[61, 62, 63], 1]))
        / (y1 - y0),
        turn=float(face.pose[1]),
        eyes=(opening(36) + opening(42)) / 2,
        sharpness=float(laplace(np.asarray(grey, np.float32)).var()),
    )


def calmness(face: FaceMeasure, drawn_turn: float) -> float:
    """How well a reference face suits a head drawn at *drawn_turn*, 0 to 1:
    a closed mouth and the same turn first (idea 212's weights)."""
    return (
        0.35 * math.exp(-max(face.gap, 0.0) / 0.03)
        + 0.35 * math.exp(-abs(face.turn - drawn_turn) / 20)
        + 0.15 * min(max((face.eyes - 0.15) / 0.15, 0.0), 1.0)
        + 0.075 * min(face.height / 512, 1.0)
        + 0.075 * min(math.log10(max(face.sharpness, 1.0)) / 3, 1.0)
    )


def calmest(measures: dict[Path, FaceMeasure], drawn_turn: float) -> Path | None:
    """The clear reference picture with the highest :func:`calmness`, or None
    when none is clear."""
    clear = [path for path, face in measures.items() if face.clear]
    return max(clear, key=lambda p: calmness(measures[p], drawn_turn), default=None)


def head_picture(
    path: Path, side: int = HEAD_SIDE, *, near: list[list[float]] | None
) -> Image.Image:
    """The person's head from their reference picture: a square 2.6 faces
    wide, a little above the face's centre, at *side* px. Their face is the
    one at their stored boxes *near* (:func:`own_face`).

    Raises:
        ValueError: no face in the picture.
    """
    im, found = _reference_face(path, near)
    f = [float(v) for v in found.bbox[:4]]
    fh = f[3] - f[1]
    crop = min(2.6 * fh, im.width, im.height)
    cx, cy = (f[0] + f[2]) / 2, (f[1] + f[3]) / 2 - 0.25 * fh
    x0 = min(max(0, cx - crop / 2), im.width - crop)
    y0 = min(max(0, cy - crop / 2), im.height - crop)
    head = im.crop((round(x0), round(y0), round(x0 + crop), round(y0 + crop)))
    return head.resize((side, side), Image.LANCZOS)


def figure_det(box: list[float]) -> list[float]:
    """A figure's ``[x, y, w, h]`` box as the ``[x0, y0, x1, y1]`` fractions a
    drawn person can fill: a little taller and wider, inside the picture."""
    x, y, w, h = box
    return [
        max(0.0, x - ROOM_SIDE * w),
        max(0.0, y - ROOM_ABOVE * h),
        min(1.0, x + w + ROOM_SIDE * w),
        min(1.0, y + h),
    ]


def face_in(im: Image.Image, det: list[float]) -> tuple[list[float], float] | None:
    """The face in the top of person box *det* (fractions), as fractions of
    *im*, and its signed turn from the camera in degrees, found on that part
    enlarged twice; None when there is none."""
    W, H = im.size
    x0, y0, x1, y1 = det
    hh = 0.40 * (y1 - y0)
    side = max(hh * H, (x1 - x0) * W)
    cx = (x0 + x1) / 2 * W
    left, top = cx - side / 2, y0 * H - 0.1 * side
    crop = im.crop((round(left), round(top), round(left + side), round(top + side)))
    crop = crop.resize((round(2 * side),) * 2, Image.LANCZOS)
    found = own_face(
        face_app().get(np.asarray(crop.convert("RGB"))[:, :, ::-1].copy()), None
    )
    if found is None:
        return None
    f = [float(v) for v in found.bbox[:4]]
    k = side / crop.width
    box = [
        (left + f[0] * k) / W,
        (top + f[1] * k) / H,
        (left + f[2] * k) / W,
        (top + f[3] * k) / H,
    ]
    return box, float(found.pose[1])


def crop_box(face: list[float], W: int, H: int) -> list[int]:
    """The square cut around *face* (fractions): three faces wide, in the picture."""
    fx0, fy0, fx1, fy1 = face[0] * W, face[1] * H, face[2] * W, face[3] * H
    side = round(min(CROP_FACES * max(fx1 - fx0, fy1 - fy0), W, H))
    cx, cy = (fx0 + fx1) / 2, (fy0 + fy1) / 2
    x0 = min(max(round(cx - side / 2), 0), W - side)
    y0 = min(max(round(cy - side / 2), 0), H - side)
    return [x0, y0, x0 + side, y0 + side]


def blend_mask(
    face: list[float], W: int, H: int, crop: list[int], shape: dict = BIG
) -> np.ndarray:
    """The paste-back mask at SIDE px: an ellipse of *shape* (BIG or BROW)
    with a soft 16 px edge (at the picture's own scale)."""
    fx0, fx1, fy0, fy1 = face[0] * W, face[2] * W, face[1] * H, face[3] * H
    fw, fh = fx1 - fx0, fy1 - fy0
    top, bot = fy0 - shape["above"] * fh, fy1 + shape["below"] * fh
    cx, cy, w, h = (fx0 + fx1) / 2, (top + bot) / 2, shape["width"] * fw, bot - top
    k = SIDE / (crop[2] - crop[0])
    lx, ly = round((cx - crop[0]) * k), round((cy - crop[1]) * k)
    sw, sh = round(w * k) // 2 * 2, round(h * k) // 2 * 2
    bpx = min(64, round(BLEND_PX * k))
    im = Image.new("L", (SIDE, SIDE), 0)
    ImageDraw.Draw(im).ellipse(
        [(lx - sw // 2, ly - sh // 2), (lx + sw // 2, ly + sh // 2)], fill=255
    )
    a = np.asarray(im, np.float32) / 255
    kk = math.ceil(bpx / 4 * 1.5 + 1)
    a = grey_dilation(a, footprint=np.ones((kk, kk), np.uint8), mode="reflect")
    a = np.clip(gaussian_filter(a, sigma=bpx * 0.5 / 4, mode="reflect"), 0, 1)
    a[a < 0.1] = 0
    return np.clip(gaussian_filter(a, sigma=bpx * 0.5 / 4, mode="reflect"), 0, 1)


def close_crop(im: Image.Image, crop: list[int]) -> Image.Image:
    return im.crop(tuple(crop)).resize((SIDE, SIDE), Image.LANCZOS)


def _mask_at(face: list[float], W: int, H: int, crop: list[int], shape: dict):
    """The paste-back mask at the crop's own size in the picture."""
    side = crop[2] - crop[0]
    a = blend_mask(face, W, H, crop, shape)
    return np.asarray(
        Image.fromarray(a).resize((side, side), Image.BILINEAR), np.float32
    )


def paste(
    im: Image.Image, edits: list[tuple[list[float], list[int], Image.Image, dict]]
) -> Image.Image:
    """*im* with each ``(face, crop, edited, shape)`` pasted back through its mask."""
    W, H = im.size
    px = np.asarray(im.convert("RGB"), np.float32).copy()
    for face, crop, edited, shape in edits:
        x0, y0, x1, _ = crop
        side = x1 - x0
        r = np.asarray(
            edited.convert("RGB").resize((side, side), Image.LANCZOS), np.float32
        )
        al = _mask_at(face, W, H, crop, shape)[..., None]
        px[y0 : y0 + side, x0:x1] = al * r + (1 - al) * px[y0 : y0 + side, x0:x1]
    return Image.fromarray(np.clip(px, 0, 255).round().astype(np.uint8))


def ovals(size: tuple[int, int], edits: list[tuple]) -> np.ndarray:
    """Every pasted face's mask over a *size* picture, 0 to 1: where the grain
    is left out (idea 186)."""
    W, H = size
    out = np.zeros((H, W), np.float32)
    for face, crop, _edited, shape in edits:
        x0, y0, x1, _ = crop
        side = x1 - x0
        window = out[y0 : y0 + side, x0:x1]
        np.maximum(window, _mask_at(face, W, H, crop, shape), out=window)
    return out
