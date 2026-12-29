"""Reading the room once: horizon, focal length, camera height and the floor.

This is step 1 of the Studio's 3D-figure route, ported from the research
notebook's idea 117 (``build117.py`` ``camera()``). Everything runs on the CPU
and nothing is written by a language model:

- the horizon is the vanishing point of the receding straight lines (idea 82,
  LSD segments and RANSAC), or the middle of the frame when the lines disagree;
  the camera's centre is the frame's centre (idea 219);
- the ADE20K SegFormer-B5 labels the floor pixels, outdoor ground included
  (idea 194);
- Apple Depth Pro gives the metric depth and its own focal length on those
  floor pixels, and the eye height is the median floor height above the
  horizon (or the stated defaults when Depth Pro fails);
- Depth-Anything-V2-Small gives the room's relative depth, and the floor's
  depth line is a RANSAC fit over the floor rows.

Each sub-step is recorded in ``Room.steps`` with status ``rule``, ``default``
or ``failed``, so a caller can show what was measured and what was assumed.

Depth Pro's camera is not always believable. ``with_layout_camera`` swaps in
the camera the Studio's layout boxes imply when it is not (idea 194).
"""

from __future__ import annotations

import json
import math
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import torch
from PIL import Image

from pixlstash.pixl_logging import get_logger
from pixlstash.resources.ledger import fits_in_ram
from pixlstash.utils.atomic_write import replace_file
from pixlstash.utils.model_utils import from_pretrained_local_first, locked_ml_import

logger = get_logger(__name__)

ADE_MODEL = "nvidia/segformer-b5-finetuned-ade-640-640"
# 'floor' and 'rug', then the outdoor ground: 'road', 'grass', 'sidewalk',
# 'earth', 'field', 'sand' and 'path'.
ADE_FLOOR = (3, 28, 6, 9, 11, 13, 29, 46, 52)
DEPTH_PRO_MODEL = "apple/DepthPro-hf"
_DEPTH_PRO_FULL_MB = 3800  # its weights in full precision
DEPTH_ANYTHING_MODEL = "depth-anything/Depth-Anything-V2-Small-hf"

# The research defaults, used only when the measurement cannot be made.
HORIZON_FRAC = 0.5  # if no vanishing point is found
EYE_M = 1.5  # if Depth Pro fails (idea 82's cafe value)
FOCAL_PER_WIDTH = (
    1800.0 / 2560
)  # idea 82's assumed focal, in widths, if Depth Pro fails
# A camera Depth Pro gives outside these is not believed (idea 194): its
# height in metres, and its field of view across, in degrees.
EYE_RANGE_M = (1.0, 3.0)
FOV_RANGE_DEG = (40.0, 100.0)
# The height a layout box stands for, when the camera is read from the boxes:
# about the middle of the adult defaults the figures use (1.76 m and 1.63 m).
LAYOUT_HEIGHT_M = 1.7

_models: dict[str, Any] = {}
_models_lock = threading.Lock()


@dataclass
class Room:
    """The room's camera, floor and depth, measured from one frame.

    Attributes:
        width: The frame's width in pixels.
        height: The frame's height in pixels.
        vp_x: Horizon point x, in pixels.
        vp_y: Horizon point y, in pixels.
        f_px: Focal length in pixels.
        eye_m: Camera height in metres.
        floor: Boolean (height, width) mask of the ADE20K floor and rug labels.
        depth_m: Float32 (height, width) Depth Pro metric depth, or None when
            Depth Pro failed (then f_px and eye_m are the defaults).
        depth_rel: Float32 (height, width) Depth-Anything-V2-Small depth,
            0-255, near is bright.
        floor_a: Slope of the floor depth line, v = a * (row - vp_y) + b.
        floor_b: Offset of the floor depth line.
        steps: One record per sub-step: step, item, status (rule, default or
            failed), detail and seconds.
    """

    width: int
    height: int
    vp_x: float
    vp_y: float
    f_px: float
    eye_m: float
    floor: np.ndarray
    depth_m: np.ndarray | None
    depth_rel: np.ndarray
    floor_a: float
    floor_b: float
    steps: list[dict] = field(default_factory=list)


def _cached(key: str, build):
    """Build a model once per process, behind a lock, and return the cached one."""
    with _models_lock:
        if key not in _models:
            _models[key] = build()
        return _models[key]


def _segformer(name: str):
    """Return the (processor, model) pair of a SegFormer checkpoint."""

    def build():
        with locked_ml_import():
            from transformers import (
                AutoImageProcessor,
                SegformerForSemanticSegmentation,
            )
        # Outside the import lock, so a first download does not hold it.
        proc = from_pretrained_local_first(AutoImageProcessor, name)
        model = from_pretrained_local_first(
            SegformerForSemanticSegmentation, name
        ).eval()
        return proc, model

    return _cached(f"segformer:{name}", build)


def parse(im: Image.Image, name: str) -> np.ndarray:
    """Per-pixel class map of a SegFormer at the picture's own size.

    Args:
        im: An RGB picture.
        name: The Hugging Face model name of the SegFormer.

    Returns:
        An int (height, width) array of class ids.
    """
    proc, model = _segformer(name)
    with torch.no_grad():
        lg = model(**proc(images=im, return_tensors="pt")).logits
        lg = torch.nn.functional.interpolate(
            lg, size=im.size[::-1], mode="bilinear", align_corners=False
        )
    return lg.argmax(1)[0].numpy()


def _depth_pro():
    """Return the (processor, model) pair of Apple Depth Pro."""

    def build():
        with locked_ml_import():
            from transformers import (
                DepthProForDepthEstimation,
                DepthProImageProcessorFast,
            )
        # Outside the import lock, so a first download does not hold it.
        proc = from_pretrained_local_first(DepthProImageProcessorFast, DEPTH_PRO_MODEL)
        # Its files are stored in half precision, which most CPUs compute many
        # times slower than full precision. Full precision needs twice the RAM.
        dtype = torch.float32
        if not fits_in_ram(_DEPTH_PRO_FULL_MB, "Depth Pro in full precision"):
            logger.warning(
                "Too little RAM is free to run Depth Pro in full precision "
                "(~%d MB of weights). It runs in the precision of its files, "
                "which can take many minutes.",
                _DEPTH_PRO_FULL_MB,
            )
            dtype = "auto"
        model = from_pretrained_local_first(
            DepthProForDepthEstimation, DEPTH_PRO_MODEL, dtype=dtype
        ).eval()
        return proc, model

    return _cached(f"depth_pro:{DEPTH_PRO_MODEL}", build)


def depth_pro(im: Image.Image) -> tuple[np.ndarray, float]:
    """Apple Depth Pro: metric depth (m) and its own focal length estimate (px), on the CPU.

    Args:
        im: An RGB picture.

    Returns:
        The float64 (height, width) metric depth and the focal length in pixels.
    """
    proc, model = _depth_pro()
    with torch.no_grad():
        out = model(**proc(images=im, return_tensors="pt"))
    post = proc.post_process_depth_estimation(
        out, target_sizes=[(im.height, im.width)]
    )[0]
    return post["predicted_depth"].numpy().astype(np.float64), float(
        post["focal_length"]
    )


def depth_pipeline():
    """Return the cached Depth-Anything-V2-Small depth-estimation pipeline."""

    def build():
        with locked_ml_import():
            from transformers import (
                AutoImageProcessor,
                AutoModelForDepthEstimation,
                pipeline,
            )
        # Outside the import lock, so a first download does not hold it.
        proc = from_pretrained_local_first(AutoImageProcessor, DEPTH_ANYTHING_MODEL)
        model = from_pretrained_local_first(
            AutoModelForDepthEstimation, DEPTH_ANYTHING_MODEL
        ).eval()
        with locked_ml_import():
            return pipeline(
                "depth-estimation", model=model, image_processor=proc, device="cpu"
            )

    return _cached(f"depth_pipeline:{DEPTH_ANYTHING_MODEL}", build)


def depth_rel(im: Image.Image) -> np.ndarray:
    """Idea 82's depth: Depth-Anything-V2-Small, min-max normalised to 0-255 (near = bright).

    Args:
        im: An RGB picture.

    Returns:
        A float32 (height, width) array.
    """
    d = np.asarray(
        depth_pipeline()(im)["depth"].resize(im.size, Image.BICUBIC), np.float32
    )
    return (d - d.min()) / max(1e-6, d.max() - d.min()) * 255


def vanishing_point(g: np.ndarray):
    """Idea 82's vanishing point: LSD segments of 120 px or more, neither near-horizontal nor near-vertical, RANSAC.

    Args:
        g: A uint8 grey picture.

    Returns:
        The vanishing point (x, y) or None, the number of receding lines that
        agree with it, the median tilt of the verticals in degrees (nan when
        there are none) and the number of verticals.
    """
    lsd = cv2.createLineSegmentDetector()
    found = lsd.detect(g)[0]
    if found is None:
        return None, 0, float("nan"), 0
    L = found.reshape(-1, 4)
    d = L[:, 2:] - L[:, :2]
    ln = np.hypot(*d.T)
    ang = np.degrees(np.arctan2(d[:, 1], d[:, 0])) % 180
    vert = (ln > 120) & (np.abs(ang - 90) < 3)
    tilt = float(np.median(ang[vert] - 90)) if vert.any() else float("nan")
    keep = (ln > 120) & (np.abs(ang - 90) > 10) & (np.minimum(ang, 180 - ang) > 4)
    L = L[keep]
    if len(L) < 6:
        return None, 0, tilt, int(vert.sum())
    rng = np.random.default_rng(0)
    p1, p2 = np.c_[L[:, :2], np.ones(len(L))], np.c_[L[:, 2:], np.ones(len(L))]
    lines = np.cross(p1, p2)
    lines /= np.hypot(lines[:, 0], lines[:, 1])[:, None]
    mid = (L[:, :2] + L[:, 2:]) / 2
    dseg = L[:, 2:] - L[:, :2]
    best, bi = None, -1
    for _ in range(4000):
        i, j = rng.choice(len(L), 2, replace=False)
        v = np.cross(lines[i], lines[j])
        if abs(v[2]) < 1e-9:
            continue
        r = v[:2] / v[2] - mid
        cosang = np.abs((r * dseg).sum(1)) / (np.hypot(*r.T) * np.hypot(*dseg.T) + 1e-9)
        inl = cosang > np.cos(np.radians(0.6))
        if inl.sum() > bi:
            bi, best = inl.sum(), inl
    if best is None:  # every pair parallel: no point to meet at
        return None, 0, tilt, int(vert.sum())
    v, *_ = np.linalg.lstsq(lines[best][:, :2], -lines[best][:, 2], rcond=None)
    return v, int(bi), tilt, int(vert.sum())


def ransac_line(x: np.ndarray, y: np.ndarray, tol: float, it: int = 2000):
    """Fit y = a x + b by RANSAC over random pairs, then least squares on the inliers.

    Args:
        x: The abscissae, at least two distinct values.
        y: The ordinates.
        tol: The inlier distance.
        it: The number of random pairs to try.

    Returns:
        The slope a, the offset b and the boolean inlier mask.
    """
    rng = np.random.default_rng(0)
    best, bi = None, -1
    for _ in range(it):
        i, j = rng.choice(len(x), 2, replace=False)
        if x[i] == x[j]:
            continue
        a = (y[j] - y[i]) / (x[j] - x[i])
        b = y[i] - a * x[i]
        inl = np.abs(a * x + b - y) < tol
        if inl.sum() > bi:
            bi, best = inl.sum(), inl
    a, b = np.polyfit(x[best], y[best], 1)
    return float(a), float(b), best


def _step(
    steps: list[dict], name: str, item: str, status: str, detail: str, t0: float
) -> None:
    """Append one step record and log it."""
    seconds = round(time.time() - t0, 2)
    steps.append(
        dict(step=name, item=item, status=status, detail=detail, seconds=seconds)
    )
    logger.info(
        "Studio room [%s] %s: %s (%.2f s) %s", name, item, status, seconds, detail
    )


def camera(frame: Image.Image, steps: list[dict]) -> dict:
    """Step 1: horizon, focal, eye height, floor mask, room depth and the floor's depth line.

    Args:
        frame: The RGB frame.
        steps: The list the step records are appended to.

    Returns:
        A dict with vp_x, vp_y, f_px, eye_m, floor, depth_m (or None),
        depth_rel, floor_a and floor_b.
    """
    w, h = frame.size
    out: dict[str, Any] = {}
    t0 = time.time()
    g = cv2.cvtColor(np.asarray(frame), cv2.COLOR_RGB2GRAY)
    v, inl, tilt, nvert = vanishing_point(g)
    # The camera's centre is the frame's centre; only the horizon's row is
    # read from the lines.
    if v is not None and inl >= 10 and abs(tilt) < 1.5:
        out.update(vp_y=float(v[1]), vp_x=w / 2)
        _step(steps, "1a horizon", "vanishing point", "rule",
              f"{inl} receding lines agree at ({v[0]:.0f}, {v[1]:.0f}) px = row {v[1] / h:.3f}; {nvert} verticals tilt {tilt:.2f} deg (level)", t0)  # fmt: skip
    else:
        out.update(vp_y=HORIZON_FRAC * h, vp_x=w / 2)
        _step(steps, "1a horizon", "vanishing point", "default", f"only {inl} lines / tilt {tilt:.2f}: horizon at mid-height", t0)  # fmt: skip

    t0 = time.time()
    lab = parse(frame, ADE_MODEL)
    floor = np.isin(lab, ADE_FLOOR)
    out["floor"] = floor
    _step(steps, "1b floor", "ADE20K SegFormer", "rule" if floor.sum() > 0.01 * w * h else "failed",
          f"floor pixels {floor.mean():.3f} of the frame", t0)  # fmt: skip

    t0 = time.time()
    try:
        Z, fpx = depth_pro(frame)
        rows = np.arange(h)[:, None] * np.ones((1, w))
        sel = floor & (rows > out["vp_y"] + 0.04 * h)
        est = Z[sel] * (rows[sel] - out["vp_y"]) / fpx
        est = est[np.isfinite(est)]
        if est.size < 10:  # the defaults below, as for a Depth Pro failure
            raise ValueError(f"only {est.size} usable floor pixels for the eye height")
        eye = float(np.median(est))
        q1, q3 = np.percentile(est, [25, 75])
        out.update(f_px=fpx, eye_m=eye, depth_m=Z.astype(np.float32))
        _step(steps, "1b eye height", "Depth Pro on floor pixels", "rule",
              f"focal {fpx:.0f} px ({math.degrees(2 * math.atan(w / 2 / fpx)):.0f} deg across), eye {eye:.3f} m (IQR {q1:.2f}-{q3:.2f}) from {sel.sum()} floor px", t0)  # fmt: skip
    except Exception as e:  # the step is recorded as a default, with the error
        logger.warning("Depth Pro failed on a %dx%d room frame; using focal %.0f px and eye %.2f m: %r",
                       w, h, FOCAL_PER_WIDTH * w, EYE_M, e)  # fmt: skip
        out.update(f_px=FOCAL_PER_WIDTH * w, eye_m=EYE_M, depth_m=None)
        _step(steps, "1b eye height", "Depth Pro on floor pixels", "default", f"Depth Pro failed ({e!r}); eye 1.5 m", t0)  # fmt: skip

    t0 = time.time()
    dep = depth_rel(frame)
    out["depth_rel"] = dep
    # Idea 82's floor line: every row's median over the floor pixels (rows with at least 40 of them), RANSAC.
    rows_ok = [r for r in range(int(out["vp_y"] + 0.04 * h), h) if floor[r].sum() >= 40]
    if len(rows_ok) < 2:
        out.update(floor_a=float("nan"), floor_b=float("nan"))
        _step(steps, "1c room depth", "Depth-Anything-V2-Small + floor line", "failed",
              f"{len(rows_ok)} floor rows with 40 or more floor pixels: no floor line", t0)  # fmt: skip
        return out
    med = np.array([np.median(dep[r][floor[r]]) for r in rows_ok])
    x = np.array(rows_ok) - out["vp_y"]
    a, b, ok = ransac_line(x, med, tol=3.0)
    out.update(floor_a=a, floor_b=b)
    _step(steps, "1c room depth", "Depth-Anything-V2-Small + floor line", "rule" if ok.mean() > 0.6 else "failed",
          f"v = {a:.4f} * (row - horizon) + {b:.1f}; {ok.mean():.2f} of {len(rows_ok)} floor rows within 3 levels", t0)  # fmt: skip
    return out


def read_room(frame: Image.Image) -> Room:
    """Run step 1 on one RGB frame.

    Args:
        frame: The frame to read. Converted to RGB if it is not already.

    Returns:
        The room's camera, floor, depth and the step records.
    """
    frame = frame.convert("RGB")
    steps: list[dict] = []
    m = camera(frame, steps)
    return Room(
        width=frame.width,
        height=frame.height,
        vp_x=float(m["vp_x"]),
        vp_y=float(m["vp_y"]),
        f_px=float(m["f_px"]),
        eye_m=float(m["eye_m"]),
        floor=m["floor"],
        depth_m=m["depth_m"],
        depth_rel=m["depth_rel"],
        floor_a=float(m["floor_a"]),
        floor_b=float(m["floor_b"]),
        steps=steps,
    )


def fov_deg(width: float, f_px: float) -> float:
    """The field of view across a frame *width* px wide, in degrees."""
    return math.degrees(2 * math.atan(width / 2 / f_px))


def with_layout_camera(
    room: Room, boxes: list[tuple[float, float]]
) -> tuple[Room, str | None]:
    """*room* with the camera the layout implies when Depth Pro's is not
    believable (idea 194), and a note that says so. Otherwise *room* and None.

    A box from head row *top* to feet row *feet* (frame pixels), seen by a
    level camera, is a LAYOUT_HEIGHT_M person. Its camera height is
    ``LAYOUT_HEIGHT_M * (feet - horizon) / (feet - top)``, and the median over
    the boxes is taken, held to EYE_RANGE_M. The boxes say nothing of the
    focal length, so a field of view Depth Pro got wrong is replaced by the
    stated default. Depth Pro's metric depth belongs to the camera it measured,
    so it is dropped from the returned room: the floor check and the furniture
    in front rule then do not run for this shoot.

    Args:
        room: The room as read (and cached) from the frame.
        boxes: Each person's ``(top, feet)`` rows, in the frame's pixels.
    """
    fov = fov_deg(room.width, room.f_px)
    eye_ok = EYE_RANGE_M[0] <= room.eye_m <= EYE_RANGE_M[1]
    fov_ok = FOV_RANGE_DEG[0] <= fov <= FOV_RANGE_DEG[1]
    if room.depth_m is not None and eye_ok and fov_ok:
        return room, None
    eyes = [
        LAYOUT_HEIGHT_M * (feet - room.vp_y) / (feet - top)
        for top, feet in boxes
        if feet > room.vp_y and feet - top > 1
    ]
    if not eyes:
        logger.warning(
            "The room's camera (eye %.2f m, %.0f deg) is not believable and no "
            "layout box stands below the horizon; keeping it",
            room.eye_m,
            fov,
        )
        return room, None
    eye = float(np.clip(np.median(eyes), *EYE_RANGE_M))
    f_px = room.f_px if fov_ok else FOCAL_PER_WIDTH * room.width
    why = (
        "no camera was measured"
        if room.depth_m is None
        else (
            f"the measured camera ({room.eye_m:.1f} m high, {fov:.0f} degrees "
            "across) is not believable"
        )
    )
    logger.info(
        "Room camera from the layout boxes: eye %.2f m, focal %.0f px (%s)",
        eye,
        f_px,
        why,
    )
    note = (
        f"Room: {why}, so the camera height ({eye:.1f} m) was read from the "
        "people's boxes."
    )
    return replace(room, eye_m=eye, f_px=f_px, depth_m=None), note


def save_room(room: Room, path: Path) -> None:
    """Write the room to one .npz file, atomically (a temporary file, then os.replace).

    Args:
        room: The room to save.
        path: The .npz path to write.
    """
    path = Path(path)
    meta = dict(
        width=room.width, height=room.height, vp_x=room.vp_x, vp_y=room.vp_y, f_px=room.f_px,
        eye_m=room.eye_m, floor_a=room.floor_a, floor_b=room.floor_b, steps=room.steps,
        has_depth_m=room.depth_m is not None,
    )  # fmt: skip
    arrays = dict(
        floor=room.floor, depth_rel=room.depth_rel, meta=np.array(json.dumps(meta))
    )
    if room.depth_m is not None:
        arrays["depth_m"] = room.depth_m
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        np.savez_compressed(f, **arrays)
    replace_file(tmp, path)


def load_room(path: Path) -> Room | None:
    """Read a room saved by save_room.

    Args:
        path: The .npz path.

    Returns:
        The room, or None when the file is missing or cannot be read (logged).
    """
    path = Path(path)
    if not path.exists():
        logger.info("No saved room at %s", path)
        return None
    try:
        with np.load(path, allow_pickle=False) as z:
            meta = json.loads(str(z["meta"]))
            return Room(
                width=int(meta["width"]), height=int(meta["height"]),
                vp_x=float(meta["vp_x"]), vp_y=float(meta["vp_y"]),
                f_px=float(meta["f_px"]), eye_m=float(meta["eye_m"]),
                floor=z["floor"].astype(bool),
                depth_m=z["depth_m"] if meta["has_depth_m"] else None,
                depth_rel=z["depth_rel"],
                floor_a=float(meta["floor_a"]), floor_b=float(meta["floor_b"]),
                steps=list(meta["steps"]),
            )  # fmt: skip
    except (
        Exception
    ) as e:  # a corrupt or foreign file: logged, and the caller re-reads the frame
        logger.warning("Could not read the saved room at %s: %r", path, e)
        return None
