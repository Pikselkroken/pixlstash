"""Watermark compositing utilities shared by the share and pictures routes."""

import os
from io import BytesIO

from PIL import Image

from pixlstash.utils.image_processing.transparency import opaque_rgb

#: Why a token that must carry the watermark is refused a video: the mark is
#: composited onto still images only, so a video would go out unmarked.
VIDEO_WATERMARK_REFUSAL = (
    "This link shows pictures with a watermark, which a video cannot carry."
)


def request_requires_watermark(request) -> bool:
    """Whether every picture served to *request* must carry the watermark.

    True for a scoped token whose grant carries ``watermark``. The owner (a
    cookie session or an unscoped ``ALL`` token) has no ``token_scope`` and is
    never marked.
    """
    token_scope = getattr(request.state, "token_scope", None)
    return bool(token_scope and getattr(token_scope, "watermark", False))


def request_requires_metadata_strip(request) -> bool:
    """Whether every picture served to *request* must leave without metadata.

    True for a scoped token whose grant carries ``strip_metadata`` (#3143):
    EXIF, XMP and the generation text go, the orientation stays. The owner has
    no ``token_scope`` and always gets the file as stored.
    """
    token_scope = getattr(request.state, "token_scope", None)
    return bool(token_scope and getattr(token_scope, "strip_metadata", False))


def get_watermark_bytes(user_watermark_image: bytes | None) -> bytes | None:
    """Return *user_watermark_image* when set, the default Watermark.png otherwise.

    Returns ``None`` when no watermark asset can be found at all.
    """
    if user_watermark_image:
        return user_watermark_image
    return get_default_watermark_bytes()


def get_default_watermark_bytes() -> bytes | None:
    """Return the bytes of the default Watermark.png, searching dev then packaged paths."""
    here = os.path.dirname(__file__)
    candidates = [
        os.path.normpath(
            os.path.join(here, "..", "..", "frontend", "public", "Watermark.png")
        ),
        os.path.normpath(
            os.path.join(here, "..", "..", "frontend", "dist", "Watermark.png")
        ),
        # Installed/Docker layout: dist is copied into pixlstash/frontend/dist/
        os.path.normpath(os.path.join(here, "..", "frontend", "dist", "Watermark.png")),
    ]
    for path in candidates:
        if os.path.isfile(path):
            with open(path, "rb") as f:
                return f.read()
    return None


def apply_watermark(pil_img: Image.Image, watermark_bytes: bytes) -> Image.Image:
    """Composite a watermark onto the bottom-right corner of *pil_img*.

    The watermark is scaled to 25 % of the image width, or to half of its
    height when it would be taller than that, and blended at 80 % opacity.
    Returns a new RGB image, laid over white where *pil_img* is transparent,
    so the colour stored under a clear pixel never shows.
    """
    wm = Image.open(BytesIO(watermark_bytes)).convert("RGBA")

    # Never wider than the image, nor over half as high, so no edge cuts it.
    target_w = min(max(64, pil_img.width // 4), pil_img.width)
    scale = min(target_w / wm.width, max(1, pil_img.height // 2) / wm.height)
    target_w = max(1, round(wm.width * scale))
    target_h = max(1, int(wm.height * scale))
    wm = wm.resize((target_w, target_h), Image.LANCZOS)

    # Apply 80 % opacity to the watermark alpha channel.
    r, g, b, a = wm.split()
    a = a.point(lambda v: int(v * 0.80))
    wm = Image.merge("RGBA", (r, g, b, a))

    base = opaque_rgb(pil_img)
    padding = 16
    x = max(0, base.width - target_w - padding)
    y = max(0, base.height - target_h - padding)
    base.paste(wm, (x, y), wm)
    return base
