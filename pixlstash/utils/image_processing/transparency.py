"""Turn a picture with transparency into plain RGB without showing what it hides.

A fully transparent pixel still stores a colour, and it is often not the one
the picture shows: an editor or a ComfyUI matte node may leave black, the
original background or any other colour there. ``convert("RGB")`` drops the
alpha and keeps that hidden colour, so a cut-out on a clear background came
out on black in its thumbnail, its colour summary and its caption.

Every reader that hands a picture to something without an alpha channel (the
thumbnail, the ML loaders, the served watermark render) goes through
:func:`opaque_rgb` instead. It lays the picture over :data:`ALPHA_BACKGROUND`
first, so the result depends only on what the picture shows. It also scales
16-bit grey and takes a CMYK picture through its profile
(:func:`~pixlstash.utils.image_processing.colour_profile.convert_for_display`),
so a reader that uses it needs no other conversion.
"""

from PIL import Image

from pixlstash.utils.image_processing.colour_profile import convert_for_display

# White, as in vLLM's ``rgba_to_rgb`` and kornia's ``rgba_to_rgb`` defaults:
# the paper a logo, sticker or cut-out is usually shown on, and the background
# :func:`pixlstash.utils.image_processing.colour_shares.shares_from_bytes`
# already assumed. The trainer export keeps its own grey on purpose
# (``TRAINER_ALPHA_BACKGROUND`` in ``export_utils``).
ALPHA_BACKGROUND = (255, 255, 255)


def opaque_rgb(img: Image.Image, *, source: str | None = None) -> Image.Image:
    """Return *img* as a new RGB image, laid over white where it is transparent.

    A picture without transparency data is converted as it is. *source* is the
    file *img* was read from, for the warning about an unreadable profile.
    """
    if not img.has_transparency_data:
        return convert_for_display(img, source=source)
    rgba = convert_for_display(img, "RGBA", source=source)
    background = Image.new("RGBA", rgba.size, ALPHA_BACKGROUND + (255,))
    out = Image.alpha_composite(background, rgba).convert("RGB")
    # The compositing drops the colour profile, which still describes these pixels.
    out.info = {k: v for k, v in rgba.info.items() if k != "transparency"}
    return out
