"""Converting a CMYK picture to screen colours through its own colour profile.

Pillow's plain ``convert("RGB")`` inverts the inks with no colour management,
so a print-ready or scanned CMYK JPEG comes out in neon colours. A browser
applies the embedded profile, so every picture PixlStash draws itself (a
thumbnail, a turned or watermarked copy, a share or export copy) must too.

This module imports only Pillow, logging and :mod:`.pixel_depth`, so any module
can use it without an import cycle.
"""

from io import BytesIO

from PIL import Image, ImageCms

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.image_processing.pixel_depth import eight_bit

logger = get_logger(__name__)

#: The screen colour space a CMYK picture's own profile converts it to.
_SRGB_PROFILE = ImageCms.createProfile("sRGB")


def convert_for_display(
    img: Image.Image, mode: str = "RGB", *, source: str | None = None
) -> Image.Image:
    """Return *img* converted to *mode*, a CMYK picture through its profile.

    A CMYK picture is taken through its embedded ICC profile to sRGB first. A
    CMYK picture without a profile, or with one lcms cannot read, keeps the
    plain conversion; the unreadable case is logged with the file name. The
    result carries no ``icc_profile``: its pixels are sRGB, and the CMYK
    profile would be wrong on them. 16-bit and 32-bit grey is scaled to 8
    bits first (:func:`eight_bit`); every other mode is a plain ``img.convert(mode)``.

    Args:
        img: The picture to convert.
        mode: The Pillow mode wanted, such as ``"RGB"`` or ``"RGBA"``.
        source: The file *img* was read from, for the warning; a turned or
            cropped copy no longer knows it. Defaults to ``img.filename``.

    Returns:
        The converted picture.
    """
    if img.mode != "CMYK":
        return eight_bit(img).convert(mode)
    icc = img.info.get("icc_profile")
    rgb = None
    if icc:
        try:
            rgb = ImageCms.profileToProfile(
                img,
                ImageCms.ImageCmsProfile(BytesIO(icc)),
                _SRGB_PROFILE,
                outputMode="RGB",
            )
        except (ImageCms.PyCMSError, OSError, ValueError) as exc:
            logger.warning(
                "Could not apply the CMYK colour profile of %s (%dx%d); "
                "converting it without the profile, so its colours may be off: %s",
                source or getattr(img, "filename", "") or "an image",
                img.width,
                img.height,
                exc,
            )
    if rgb is None:
        rgb = img.convert("RGB")
    rgb.info = {key: value for key, value in img.info.items() if key != "icc_profile"}
    return rgb if mode == "RGB" else rgb.convert(mode)
