"""Reduce a grey picture of more than 8 bits to 8 bits.

Pillow opens a 16-bit grey PNG or TIFF as mode ``I;16`` (or ``I;16B`` for a
big-endian TIFF), a 32-bit whole-number one as ``I`` and a floating-point one
as ``F``. Its ``convert("RGB")``, ``convert("L")`` and ``convert("RGBA")`` clip
every value above 255 to white instead of scaling, so a 16-bit picture comes
out almost white, and a floating-point one, whose white is 1.0, almost black.
cv2 reads the 16-bit file as value / 256.

Every path that reads a library picture with Pillow and reduces it to 8 bits
calls :func:`eight_bit` first. The module imports only NumPy and Pillow so the
tagger plugins, the watermark and the studio figures can use it without loading
:mod:`~pixlstash.utils.image_processing.image_utils`.
"""

import numpy as np
from PIL import Image

#: The values a grey picture can use for white: 1.0 only in a floating-point one.
_WHITES = {"I": (255.0, 65535.0), "F": (1.0, 255.0, 65535.0)}


def eight_bit(img: Image.Image) -> Image.Image:
    """Return a grey picture of more than 8 bits as 8-bit grey.

    A 32-bit file does not say which value is white. It is the first of 1.0
    (floating point only), 255 and 65535 that the picture's highest value stays
    below twice of, since sharpening and highlights go a little over white, or
    else that highest value itself.

    Args:
        img: An opened Pillow image.

    Returns:
        An ``L`` image for any ``I;16`` mode (``I;16``, ``I;16L``, ``I;16B``,
        ``I;16N``), with each value divided by 256 as cv2 does, and for a
        32-bit picture (``I`` or ``F``) that is not on a scale to 255 already.
        Any other image is returned unchanged.
    """
    if img.mode in _WHITES:
        return _eight_bit_from_32(img)
    if not img.mode.startswith("I;16"):
        return img
    grey = img.convert("I").point(lambda v: v / 256).convert("L")
    # A PNG's transparent grey is a 16-bit value, so on the scaled picture it
    # would make a different grey transparent.
    grey.info.pop("transparency", None)
    return grey


def _eight_bit_from_32(img: Image.Image) -> Image.Image:
    """:func:`eight_bit` for a 32-bit whole-number or floating-point picture."""
    values = np.asarray(img, dtype=np.float32)
    # A depth map can hold infinity for the sky and NaN where nothing was
    # measured. Neither says anything about the scale.
    peak = float(values.max(initial=0.0, where=np.isfinite(values)))
    white = next((w for w in _WHITES[img.mode] if peak < 2 * w), peak)
    if peak == 0.0 or white == 255.0:
        return img
    scaled = np.nan_to_num(values * (255.0 / white), nan=0.0, posinf=255.0, neginf=0.0)
    grey = Image.fromarray(np.rint(scaled).clip(0, 255).astype(np.uint8))
    grey.info = dict(img.info)
    return grey
