"""Reduce a 16-bit grey picture to 8 bits the way cv2 does.

Pillow opens a 16-bit grey PNG or TIFF as mode ``I;16`` (or ``I;16B`` for a
big-endian TIFF). Its ``convert("RGB")``, ``convert("L")`` and
``convert("RGBA")`` clip every value above 255 to white instead of scaling, so
such a picture comes out almost white. cv2 reads the same file as value / 256.

Every path that reads a library picture with Pillow and reduces it to 8 bits
calls :func:`eight_bit` first. The module imports only Pillow so the tagger
plugins, the watermark and the studio figures can use it without loading
:mod:`~pixlstash.utils.image_processing.image_utils`.
"""

from PIL import Image


def eight_bit(img: Image.Image) -> Image.Image:
    """Return a 16-bit grey picture as 8-bit grey, scaled by 1/256.

    Args:
        img: An opened Pillow image.

    Returns:
        An ``L`` image for any ``I;16`` mode (``I;16``, ``I;16L``, ``I;16B``,
        ``I;16N``), with each value divided by 256 as cv2 does. Any other mode,
        including 32-bit ``I`` and float ``F``, is returned unchanged: a 32-bit
        file can already hold 0-255.
    """
    if not img.mode.startswith("I;16"):
        return img
    grey = img.convert("I").point(lambda v: v / 256).convert("L")
    # A PNG's transparent grey is a 16-bit value, so on the scaled picture it
    # would make a different grey transparent.
    grey.info.pop("transparency", None)
    return grey
