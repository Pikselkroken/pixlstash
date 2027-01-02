"""Built-in camera filter: film grain, lens fringing and an optional lens flare.

The composed-images research's finishing step (ideas 207, 275, 297), with its
settled strengths unchanged:

- **Grain** about 2 pixels across, stronger in the mid-tones than in shadows and
  highlights. Its seed is the SHA-256 of the picture's own pixels, so the same
  picture always gets the same grain. Skies and other flat bright areas get
  no further weakening: idea 297 tried it and it looked plasticky.
- **Chromatic aberration**: red drawn larger and blue smaller about the centre,
  each moved about 2 pixels at the corners (so about 4 apart), as a real lens
  does.
- **Flare**: a soft glow and a few pale rings from the scene's main light. Its
  position must be given (from the scene, or by the person). It is never
  guessed from the brightest spot, which picked a wall or a shirt in 4 of 6
  pictures (idea 207); with no position there is no flare.
"""

from __future__ import annotations

import hashlib
import math
from typing import Any

import cv2
import numpy as np
from PIL import Image

from pixlstash.image_plugins.base import ImagePlugin

# Idea 207's constants, kept unchanged through ideas 275 and 297.
GRAIN = 0.018
GRAIN_BLUR = 0.7
CHROMA = 0.25
CA_PX = 2.0
FLARE_GLOW = 0.05
FLARE_VEIL = 0.012
FLARE_GHOST = 0.014

# How far off frame a light may be placed, in percent of the frame.
MAX_LIGHT_PERCENT = 1000.0


def grain_seed(rgb8: np.ndarray) -> int:
    """The grain seed: the first 8 bytes of the SHA-256 of the RGB pixels."""
    return int.from_bytes(hashlib.sha256(rgb8.tobytes()).digest()[:8], "little")


def _luma(f: np.ndarray) -> np.ndarray:
    return 0.299 * f[..., 0] + 0.587 * f[..., 1] + 0.114 * f[..., 2]


def grain(f: np.ndarray, seed: int) -> np.ndarray:
    """Add luminance and (a quarter as much) colour grain to RGB floats in 0-1."""
    rng = np.random.default_rng(seed)
    H, W = f.shape[:2]
    n = cv2.GaussianBlur(rng.standard_normal((H, W), np.float32), (0, 0), GRAIN_BLUR)
    n /= n.std() or 1.0  # one pixel has no spread
    c = cv2.GaussianBlur(
        rng.standard_normal((H, W, 3), np.float32), (0, 0), GRAIN_BLUR * 1.6
    )
    c = c[..., ::-1] / (c.std() or 1.0)  # idea 207 drew the colour grain in BGR order
    L = _luma(f)
    amp = GRAIN * (0.35 + 0.65 * 4.0 * L * (1.0 - L))
    return f + amp[..., None] * ((1 - CHROMA) * n[..., None] + CHROMA * c)


def chromatic(f: np.ndarray, alpha: np.ndarray | None = None) -> np.ndarray:
    """Scale red up and blue down about the centre, CA_PX apart at the corners.

    With an *alpha* (HxW uint8), a visible pixel keeps its own red or blue as
    far as the moved one comes from transparent pixels.
    """
    share = None if alpha is None else alpha.astype(np.float32) / 255.0
    H, W = f.shape[:2]
    cx, cy = (W - 1) / 2, (H - 1) / 2
    # The floor only touches pictures a few pixels across, where k would reach 1.
    k = CA_PX / max(np.hypot(cx, cy), 4 * CA_PX)
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    out = f.copy()
    for ch, s in ((0, 1 + k), (2, 1 - k)):
        mx = (cx + (xx - cx) / s).astype(np.float32)
        my = (cy + (yy - cy) / s).astype(np.float32)

        def moved(plane):
            return cv2.remap(
                plane, mx, my, cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REFLECT
            )

        own = f[..., ch]
        if share is None:
            out[..., ch] = moved(own)
        else:
            out[..., ch] = moved(own * share) + (1.0 - moved(share)) * own
    return out


def light_colour(f: np.ndarray, x: float, y: float) -> np.ndarray:
    """The light's colour from its own brightest pixels; warm white off frame."""
    H, W = f.shape[:2]
    if not (0 <= x < W and 0 <= y < H):
        return np.array([1.0, 0.9, 0.75], np.float32)
    r = max(1, int(0.015 * W))
    patch = f[max(0, int(y) - r) : int(y) + r, max(0, int(x) - r) : int(x) + r].reshape(
        -1, 3
    )
    L = _luma(patch)
    col = patch[L >= np.quantile(L, 0.9)].mean(0)
    return col / max(col.max(), 1e-6)


def flare(f: np.ndarray, x: float, y: float, col: np.ndarray) -> np.ndarray:
    """Screen a glow, a veil and four ghost rings from (x, y) in pixels."""
    H, W = f.shape[:2]
    h, w = max(1, H // 4), max(1, W // 4)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    xx, yy = xx * 4, yy * 4

    def blob(px, py, sigma):
        return np.exp(-((xx - px) ** 2 + (yy - py) ** 2) / (2 * sigma**2))

    def disc(px, py, rad, soft):
        d = np.sqrt((xx - px) ** 2 + (yy - py) ** 2)
        return np.clip((rad - d) / soft + 0.5, 0, 1)

    lay = np.zeros((h, w, 3), np.float32)
    lay += (FLARE_GLOW * blob(x, y, 0.04 * W))[..., None] * col
    lay += (FLARE_VEIL * blob(x, y, 0.30 * W))[..., None] * col
    cx, cy = W / 2, H / 2
    tints = [  # RGB (idea 207's BGR tints reversed)
        np.array([0.8, 1.0, 0.75]),
        np.array([1.0, 0.8, 0.55]),
        np.array([0.85, 0.7, 1.0]),
        np.array([1.0, 0.95, 0.9]),
    ]
    for t, rad, tint in zip((0.55, 1.25, 1.6, 2.05), (0.022, 0.05, 0.016, 0.07), tints):
        gx, gy = x + t * (cx - x), y + t * (cy - y)
        lay += (FLARE_GHOST * disc(gx, gy, rad * W, 0.25 * rad * W))[..., None] * (
            col * tint
        )
    lay = cv2.resize(lay, (W, H), interpolation=cv2.INTER_LINEAR)
    return 1.0 - (1.0 - f) * (1.0 - lay)


def camera_filter(
    rgb8: np.ndarray,
    light: tuple[float, float] | None = None,
    alpha: np.ndarray | None = None,
) -> np.ndarray:
    """Grain, aberration and, when *light* is given, a flare.

    Args:
        rgb8: HxWx3 uint8 RGB pixels.
        light: The main light as (x, y) shares of the frame, which may lie
            outside 0-1 for a light off frame; ``None`` for no flare.
        alpha: HxW uint8 alpha of a picture with transparency.
    """
    f = rgb8.astype(np.float32) / 255.0
    f = chromatic(grain(f, grain_seed(rgb8)), alpha)
    if light is not None:
        H, W = f.shape[:2]
        x, y = light[0] * W, light[1] * H
        f = flare(f, x, y, light_colour(rgb8.astype(np.float32) / 255.0, x, y))
    return np.clip(f * 255.0 + 0.5, 0, 255).astype(np.uint8)


def _percent(params: dict[str, Any], name: str) -> float | None:
    value = params.get(name)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = math.nan
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a number of percent, got {value!r}")
    if abs(number) > MAX_LIGHT_PERCENT:
        raise ValueError(
            f"{name} must be within {MAX_LIGHT_PERCENT:g} percent of the picture, "
            f"got {value!r}"
        )
    return number


class CameraFilterPlugin(ImagePlugin):
    name = "camera_filter"
    display_name = "Camera Filter"
    description = (
        "Fine film grain and slight lens colour fringing at the corners, plus a "
        "faint lens flare from the main light when you say where it is."
    )
    author = "Gaute Lindkvist <lindkvis@gmail.com>"
    license = "GPL-3.0-only"
    models = []
    supports_images = True
    supports_videos = False
    supports_animation = True
    transparency = "rgba"

    def parameter_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "light_x",
                "label": "Light across (%)",
                "type": "number",
                "default": None,
                "step": 1,
                "description": (
                    "Where the scene's main light is, from the left edge (0) to "
                    "the right (100); below 0 or above 100 is off the picture. "
                    "Leave both light fields empty for no flare."
                ),
            },
            {
                "name": "light_y",
                "label": "Light down (%)",
                "type": "number",
                "default": None,
                "step": 1,
                "description": "From the top edge (0) to the bottom (100).",
            },
        ]

    def run(
        self,
        images: list[Image.Image],
        parameters: dict[str, Any] | None = None,
        progress_callback=None,
        error_callback=None,
        captions: list[str] | None = None,
    ) -> list[Image.Image]:
        params = parameters or {}
        x, y = _percent(params, "light_x"), _percent(params, "light_y")
        if (x is None) != (y is None):
            raise ValueError(
                "Give the light both across and down, or neither for no flare"
            )
        light = None if x is None else (x / 100.0, y / 100.0)

        out: list[Image.Image] = []
        total = len(images)
        for idx, image in enumerate(images):
            try:
                rgb8 = np.asarray(image.convert("RGB"))
                if image.mode == "RGBA":
                    alpha = image.getchannel("A")
                    result = Image.fromarray(
                        camera_filter(rgb8, light, alpha=np.asarray(alpha))
                    )
                    result.putalpha(alpha)
                else:
                    result = Image.fromarray(camera_filter(rgb8, light))
                out.append(result)
                self.report_progress(
                    progress_callback,
                    current=idx + 1,
                    total=total,
                    message=f"Processed image {idx + 1}/{total}",
                )
            except Exception as exc:
                self.report_error(
                    error_callback,
                    index=idx,
                    message="Failed to apply the camera filter",
                    details={"error": str(exc), "size": list(image.size)},
                )
                out.append(image.copy())
        return out
