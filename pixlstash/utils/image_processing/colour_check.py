"""Find the pictures libpixlstash reads with other colours than they show.

libpixlstash gives what Pillow's ``convert("RGB")`` gives: a 16-bit grey picture
almost white, a CMYK one without its colour profile, and the colour hidden under
transparency. :func:`~pixlstash.utils.image_processing.transparency.opaque_rgb`
gives the colours the picture shows, so such a picture is read with that. Once
libpixlstash does these steps itself, this module can go.
"""

from PIL import Image

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.path_utils import require_regular_file

logger = get_logger(__name__)


def needs_opaque_rgb(path: str) -> bool:
    """Say from the header of *path* whether it is one of those pictures.

    Pixels are not decoded. A header Pillow cannot read gives False, so
    libpixlstash judges a damaged file.
    """
    try:
        require_regular_file(path)
        with Image.open(path) as img:
            return (
                img.mode == "CMYK"
                or img.mode.startswith("I;16")
                or img.has_transparency_data
            )
    except Exception as exc:
        # Pillow raises many types on a damaged header.
        logger.debug("Could not read the header of %s: %s", path, exc)
        # A file that could not be read just now may be readable a moment later,
        # and libpixlstash would then give the wrong colours without an error.
        return getattr(exc, "errno", None) is not None
