"""A selection on a picture, as JSON, and the mask it rasterises to.

The Edit tab's Paint tools (rectangle, ellipse, lasso, brush, eraser, colour
wand, invert) do not send a bitmap. They send the list of steps the owner took,
so an edit can be saved as a small document and repeated on another picture:

    {"version": 1,
     "steps": [{"tool": "rect", "mode": "new", "box": [0.1, 0.2, 0.3, 0.4]},
               {"tool": "brush", "mode": "subtract", "radius": 0.01,
                "points": [[0.2, 0.3], [0.25, 0.31]]},
               {"tool": "wand", "mode": "add", "point": [0.5, 0.5],
                "tolerance": 32},
               {"tool": "invert"}],
     "refine": {"grow": 6, "feather": 8, "fill_holes": 40}}

**Geometry is a fraction of the picture** (``x`` of its width, ``y`` of its
height, a brush ``radius`` of its shorter side), so the same steps land on the
same place of a resized copy. **Refine values are pixels** of the picture the
mask is rendered for, as the Edit tab shows them. White (255) is what the
workflow changes.

This module is the only rasteriser: the Edit tab's preview
(``POST /pictures/{id}/mask``) and a run's ``MASK`` (``POST /workflows/run``
with ``selection``) both come from :func:`render_mask`, so what the owner sees
is what the workflow gets. A segmenter's named pick is meant to join ``tool``
as one more step kind, ``{"tool": "segment", "label": "scarf"}``.
"""

from __future__ import annotations

import io
import os
from functools import lru_cache
from typing import Annotated, Literal

import cv2
import numpy as np
from PIL import Image
from pydantic import BaseModel, Field, model_validator

from pixlstash.utils.image_processing.colour_profile import convert_for_display
from pixlstash.utils.image_processing.orientation import (
    exif_transposed,
    opens_upright,
    readable_exif,
)
from pixlstash.utils.image_processing.transparency import opaque_rgb

MAX_STEPS = 200
MAX_POINTS = 20000
MAX_GROW = 100
MAX_FEATHER = 100
MAX_EXTEND_FEATHER = 200
# An extension adds up to this many times the picture's own size on each side
# (#2812: one picture's size was not far enough). The Fill graph samples a
# 2 MP copy of the canvas, but pads and pastes the original back at full size,
# so ComfyUI holds the whole canvas as float pixels: hence the cap on its area.
# ComfyUI's pad takes at most MAX_PAD_SIDE on a side (its MAX_RESOLUTION).
MAX_EXTEND_FACTOR = 3
MAX_EXTENDED_PIXELS = 64 * 1024 * 1024
MAX_PAD_SIDE = 16384
MAX_FILL_HOLES = 200

# A coordinate, as a fraction of the picture. A gesture may run a little past
# the edge; anything further, or not a number, is refused rather than handed
# to OpenCV.
Fraction = Annotated[float, Field(ge=-1, le=2, allow_inf_nan=False)]


class SelectionStep(BaseModel):
    """One gesture: a shape, a stroke, a wand click or an invert.

    ``box`` is ``[x, y, width, height]`` (rect, ellipse); ``points`` is a
    polygon (lasso) or a path (brush); ``point`` and ``tolerance`` are the
    wand's seed and how far a colour may stray from it per channel (0-255).
    The eraser is a brush with ``mode: "subtract"``.
    """

    tool: Literal["rect", "ellipse", "lasso", "brush", "wand", "invert"]
    mode: Literal["new", "add", "subtract", "intersect"] = "add"
    box: list[Fraction] | None = Field(None, min_length=4, max_length=4)
    points: list[tuple[Fraction, Fraction]] | None = Field(None, max_length=MAX_POINTS)
    radius: float | None = Field(None, gt=0, le=1)
    point: tuple[Fraction, Fraction] | None = None
    tolerance: int = Field(32, ge=0, le=255)

    @model_validator(mode="after")
    def _has_its_geometry(self) -> "SelectionStep":
        needs = {
            "rect": self.box,
            "ellipse": self.box,
            "lasso": self.points,
            "brush": self.points,
            "wand": self.point,
        }
        if self.tool in needs and not needs[self.tool]:
            raise ValueError(f"A {self.tool} step needs its geometry.")
        if self.tool == "lasso" and len(self.points or []) < 3:
            raise ValueError("A lasso step needs at least three points.")
        if self.tool == "brush" and self.radius is None:
            raise ValueError("A brush step needs a radius.")
        return self


class SelectionRefine(BaseModel):
    """What happens to the whole mask after its steps, in this order:
    fill holes (close every gap narrower than the size), grow (negative
    shrinks), feather."""

    grow: int = Field(0, ge=-MAX_GROW, le=MAX_GROW)
    feather: int = Field(0, ge=0, le=MAX_FEATHER)
    fill_holes: int = Field(0, ge=0, le=MAX_FILL_HOLES)


class Selection(BaseModel):
    """A whole selection: its steps, then its refinement."""

    version: Literal[1] = 1
    steps: list[SelectionStep] = Field(default_factory=list, max_length=MAX_STEPS)
    refine: SelectionRefine = Field(default_factory=SelectionRefine)

    @model_validator(mode="after")
    def _bounded(self) -> "Selection":
        if sum(len(step.points or []) for step in self.steps) > MAX_POINTS:
            raise ValueError(f"A selection holds at most {MAX_POINTS} points.")
        return self


def _px(point: tuple[float, float], width: int, height: int) -> tuple[int, int]:
    return int(round(point[0] * width)), int(round(point[1] * height))


def _shape(step: SelectionStep, image: np.ndarray) -> np.ndarray:
    """The pixels one step covers, 0 or 255."""
    height, width = image.shape[:2]
    shape = np.zeros((height, width), dtype=np.uint8)
    if step.tool in ("rect", "ellipse"):
        x, y, w, h = step.box
        x0, y0 = _px((x, y), width, height)
        x1, y1 = _px((x + w, y + h), width, height)
        if step.tool == "rect":
            cv2.rectangle(shape, (x0, y0), (x1 - 1, y1 - 1), 255, thickness=-1)
        else:
            centre = ((x0 + x1) // 2, (y0 + y1) // 2)
            axes = (max(abs(x1 - x0) // 2, 1), max(abs(y1 - y0) // 2, 1))
            cv2.ellipse(shape, centre, axes, 0, 0, 360, 255, thickness=-1)
    elif step.tool == "lasso":
        polygon = np.array([_px(p, width, height) for p in step.points], np.int32)
        cv2.fillPoly(shape, [polygon], 255)
    elif step.tool == "brush":
        radius = max(int(round(step.radius * min(width, height))), 1)
        path = [_px(p, width, height) for p in step.points]
        for point in path:
            cv2.circle(shape, point, radius, 255, thickness=-1)
        for start, end in zip(path, path[1:]):
            cv2.line(shape, start, end, 255, thickness=2 * radius)
    elif step.tool == "wand":
        x, y = _px(step.point, width, height)
        x, y = min(max(x, 0), width - 1), min(max(y, 0), height - 1)
        flood = np.zeros((height + 2, width + 2), dtype=np.uint8)
        diff = (step.tolerance,) * 3
        # MASK_ONLY writes only to *flood*, so *image* is read as it is: it can
        # be load_upright's cached array, which every later request reads. Only a
        # view OpenCV cannot read, such as the skin detail's BGR one, is copied.
        cv2.floodFill(
            np.ascontiguousarray(image),
            flood,
            (x, y),
            (0, 0, 0),
            diff,
            diff,
            4 | cv2.FLOODFILL_FIXED_RANGE | cv2.FLOODFILL_MASK_ONLY | (255 << 8),
        )
        shape = flood[1:-1, 1:-1]
    return shape


# Grow and shrink by a disc through the distance transform rather than
# cv2.dilate/erode: a disc kernel costs its area per pixel, about 1.5 s for a
# 51px radius on a 7680 x 5120 picture, while the transform is one pass at any
# radius. The mask is still 0/255 here, which is all the transform reads.
# Outside the picture is ignored, as with OpenCV's default border: a shrink
# keeps a selection that runs to the edge, a grow does not spill past it.
def _dilate(mask: np.ndarray, radius: int) -> np.ndarray:
    """Every pixel within *radius* of a selected one."""
    dist = cv2.distanceTransform(255 - mask, cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
    return cv2.compare(dist, float(radius), cv2.CMP_LE)


def _erode(mask: np.ndarray, radius: int) -> np.ndarray:
    """Every selected pixel further than *radius* from an unselected one."""
    dist = cv2.distanceTransform(mask, cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
    return cv2.compare(dist, float(radius), cv2.CMP_GT)


def _refine(mask: np.ndarray, refine: SelectionRefine) -> np.ndarray:
    if refine.fill_holes:
        # A closing with a disc of the size fills every gap and enclosed hole
        # the disc cannot fit in, so a speckled wand pick becomes solid.
        radius = refine.fill_holes // 2
        mask = _erode(_dilate(mask, radius), radius)
    if refine.grow > 0:
        mask = _dilate(mask, refine.grow)
    elif refine.grow < 0:
        mask = _erode(mask, -refine.grow)
    if refine.feather:
        mask = cv2.GaussianBlur(mask, (0, 0), refine.feather / 2)
    return mask


def render_mask(selection: Selection, image: np.ndarray) -> np.ndarray:
    """The selection on *image* (``H x W x 3`` RGB) as a ``H x W`` uint8 mask."""
    height, width = image.shape[:2]
    mask = np.zeros((height, width), dtype=np.uint8)
    for step in selection.steps:
        if step.tool == "invert":
            mask = 255 - mask
            continue
        shape = _shape(step, image)
        if step.mode == "new":
            mask = shape
        elif step.mode == "add":
            mask = np.maximum(mask, shape)
        elif step.mode == "subtract":
            mask = np.minimum(mask, 255 - shape)
        else:
            mask = np.minimum(mask, shape)
    return _refine(mask, selection.refine)


class Extension(BaseModel):
    """How far an outpaint run extends the picture (the Edit tab's Extend tool).

    Sides are pixels of the upright picture, rounded up to ComfyUI's 8 px pad
    step; ``feather`` is how far the redraw blends into the original. Written
    into the ``ImagePadForOutpaint`` the open picture's loader feeds.
    """

    left: int = Field(0, ge=0)
    top: int = Field(0, ge=0)
    right: int = Field(0, ge=0)
    bottom: int = Field(0, ge=0)
    feather: int = Field(40, ge=0, le=MAX_EXTEND_FEATHER)

    @model_validator(mode="after")
    def _some_side_on_the_pad_grid(self) -> "Extension":
        sides = ("left", "top", "right", "bottom")
        if not any(getattr(self, side) for side in sides):
            raise ValueError("An extension extends at least one side.")
        for side in sides:
            setattr(self, side, -(-getattr(self, side) // 8) * 8)
        return self

    def past_cap(self, width: int, height: int) -> str | None:
        """Why this extension of a *width* x *height* picture is too large, if
        it is: a side past :data:`MAX_PAD_SIDE` or :data:`MAX_EXTEND_FACTOR`
        times the picture on its axis, or a canvas past
        :data:`MAX_EXTENDED_PIXELS`."""
        for side, size, measure in (
            ("left", width, "wide"),
            ("right", width, "wide"),
            ("top", height, "tall"),
            ("bottom", height, "tall"),
        ):
            grow = getattr(self, side)
            if grow > MAX_PAD_SIDE:
                return (
                    f"{side.capitalize()} adds {grow} px; ComfyUI pads a side "
                    f"by at most {MAX_PAD_SIDE} px."
                )
            if grow > MAX_EXTEND_FACTOR * size:
                return (
                    f"{side.capitalize()} adds {grow} px to a {size} px {measure} "
                    f"picture; a side can add at most {MAX_EXTEND_FACTOR} times "
                    "the picture's own size."
                )
        canvas_w = width + self.left + self.right
        canvas_h = height + self.top + self.bottom
        if canvas_w * canvas_h > MAX_EXTENDED_PIXELS:
            return (
                f"The extended picture would be {canvas_w} x {canvas_h} px; "
                f"PixlStash extends a picture to at most "
                f"{MAX_EXTENDED_PIXELS // (1024 * 1024)} megapixels."
            )
        return None


def upright_size(path: str) -> tuple[int, int]:
    """The picture's width and height as it is shown, read from its header."""
    with Image.open(path) as image:
        width, height = image.size
        # Orientations 5-8 turn the picture a quarter.
        quarter = readable_exif(image).get(0x0112) in (5, 6, 7, 8)
        if quarter and not opens_upright(image.format):
            return height, width
        return width, height


# What reading a picture can raise: not an image, unreadable, or past PIL's
# decompression-bomb limit (which is not an OSError).
UNREADABLE_PICTURE = (OSError, Image.DecompressionBombError)


# ponytail: one picture cached, the one the Edit tab is on; a full-size RGB
# array is the cost, so more would be memory for a reader who stepped away.
@lru_cache(maxsize=1)
def _load_upright(path: str, mtime_ns: int) -> np.ndarray:
    """The picture as the browser shows it: EXIF-rotated RGB. Cached because
    the Edit tab asks again after every gesture."""
    with Image.open(path) as image:
        return np.array(opaque_rgb(exif_transposed(image), source=path))


def load_upright(path: str) -> np.ndarray:
    """:func:`_load_upright` keyed on the file's mtime, so an edit in place is seen."""
    return _load_upright(path, os.stat(path).st_mtime_ns)


def mask_png(selection: Selection, path: str) -> bytes:
    """The selection's mask for the picture at *path*, as a greyscale PNG."""
    buffer = io.BytesIO()
    Image.fromarray(render_mask(selection, load_upright(path)), "L").save(
        buffer, format="PNG"
    )
    return buffer.getvalue()


def write_masked_picture(selection: Selection, path: str, out_path: str) -> None:
    """Write the picture at *path* with the mask in its alpha channel to *out_path*.

    ComfyUI's ``LoadImage`` and the ComfyUI-PixlStash picture loader both read
    ``MASK`` as ``1 - alpha``, so the masked area is written transparent.
    """
    image = load_upright(path)
    alpha = 255 - render_mask(selection, image)
    Image.fromarray(np.dstack([image, alpha]), "RGBA").save(out_path, format="PNG")


# A reference picture's largest area: what MiniMax H3 shows its text encoder
# (a 1024 short edge) and what its video node draws at 1 MP. A larger one only
# adds reference tokens, which ride through every sampling step.
REFERENCE_MAX_PIXELS = 1024 * 1024


def write_reference_picture(path: str, out_path: str) -> bool:
    """Write the picture at *path* shrunk to :data:`REFERENCE_MAX_PIXELS` to *out_path*.

    Upright, its alpha kept (``LoadImage`` reads it as the mask), its shape
    kept. Answers ``False``, writing nothing, when it is already that small or
    is animated (a loader takes every frame, and a shrink would keep one).
    """
    with Image.open(path) as image:
        width, height = image.size
        if width * height <= REFERENCE_MAX_PIXELS or getattr(image, "n_frames", 1) > 1:
            return False
        scale = (REFERENCE_MAX_PIXELS / (width * height)) ** 0.5
        has_alpha = "A" in image.getbands() or "transparency" in image.info
        upright = convert_for_display(
            exif_transposed(image), "RGBA" if has_alpha else "RGB", source=path
        )
        size = (
            max(1, round(upright.width * scale)),
            max(1, round(upright.height * scale)),
        )
        upright.resize(size, Image.Resampling.LANCZOS).save(out_path, format="PNG")
    return True
