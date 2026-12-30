"""Whether a render kept the location's room (idea 227).

Qwen-Image 2.1 sometimes draws the room as white line art. ``score`` compares
the render with the location picture outside the planned 3D figures, so it
needs no person detector. On the research's 22 renders every lost room scored
at most 0.443 and every kept one at least 0.737. A small lost area does not
show in the score: a blank floor alone still scored 0.814.
"""

from __future__ import annotations

import numpy as np
from PIL import Image
from scipy.ndimage import maximum_filter, uniform_filter

LOST_BELOW = 0.59  # the middle of the research's gap
# The long side both pictures are compared at. LOST_BELOW was measured at this
# size, and the score depends on it: change them together.
SIDE = 1024
GROW = 0.02  # the figures grow by this share of the height: shadows and halos


def _ssim_map(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Structural similarity per pixel of two grey pictures in 0-1: 7 px
    uniform windows and the sample covariance, as scikit-image's default."""
    n = 7
    c1, c2 = 0.01**2, 0.03**2
    ma, mb = uniform_filter(a, n), uniform_filter(b, n)
    unbiased = n * n / (n * n - 1)
    va = unbiased * (uniform_filter(a * a, n) - ma * ma)
    vb = unbiased * (uniform_filter(b * b, n) - mb * mb)
    vab = unbiased * (uniform_filter(a * b, n) - ma * mb)
    return ((2 * ma * mb + c1) * (2 * vab + c2)) / (
        (ma * ma + mb * mb + c1) * (va + vb + c2)
    )


def score(
    render: Image.Image, location: Image.Image, figures: list[np.ndarray]
) -> float:
    """How much of the room the render kept: 1 is all of it, and below
    LOST_BELOW it is lost.

    Args:
        render: The picture the model drew.
        location: The location in the same framing, at any size.
        figures: Each planned figure's silhouette, as a (height, width) bool
            array in the same framing.
    """
    scale = SIDE / max(render.size)
    size = (round(render.width * scale), round(render.height * scale))

    def grey(im: Image.Image) -> np.ndarray:
        small = im.convert("RGB").resize(size, Image.LANCZOS)
        return np.asarray(small, np.float64).mean(-1) / 255

    people = np.zeros((size[1], size[0]), bool)
    for mask in figures:
        im = Image.fromarray(np.asarray(mask, np.uint8) * 255)
        people |= np.asarray(im.resize(size, Image.NEAREST)) > 0
    room = ~maximum_filter(people, 2 * max(1, round(GROW * size[1])) + 1)
    if not room.any():
        return 1.0  # the figures fill the frame: there is no room to lose
    return float(_ssim_map(grey(render), grey(location))[room].mean())
