"""Read every frame of an animated GIF, WebP or PNG, and write frames back.

An export at a reduced size and an image plugin both re-encode an animated
picture frame by frame. They share these two steps, so the frame timings, the
loop count and the transparency come out the same way from both.
"""

import math
from io import BytesIO
from typing import Any

from PIL import Image, ImageSequence, PngImagePlugin

from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.image_processing.video_utils import VideoUtils

# The formats Pillow writes every frame of. Any other multi-frame file (a
# phone's MPO JPEG, a multi-page TIFF) is a still to its callers.
ANIMATED_FORMATS = frozenset({"GIF", "WEBP", "PNG"})

# The palette index an animated GIF keeps for a transparent pixel.
GIF_CLEAR_INDEX = 255


class AnimationTooLargeError(ValueError):
    """An animation whose frames together are too many pixels to hold at once."""


def animation_frames(
    img: Image.Image, scale: float = 1.0, *, upright: bool = False, copies: int = 1
) -> tuple[list[Image.Image], list[int]]:
    """Every frame of animated *img*, scaled by *scale*, and its duration.

    Pillow hands each frame over whole (earlier frames already drawn in), so
    each is resized as a picture of its own. All frames share one mode, RGBA
    when any of them has a transparent pixel and RGB otherwise, as the PNG and
    WebP writers give every frame the first one's.

    Args:
        img: An open animated image.
        scale: A resolution factor below 1.0 shrinks every frame; 1.0 keeps
            the size.
        upright: Turn every frame by the file's EXIF orientation, as the
            loader turns a still. False keeps the frames as stored.
        copies: How many times the caller will hold the frames at once. The
            limit is for all copies together.

    Returns:
        ``(frames, durations)``: the frames in order, and each one's display
        time in milliseconds (0 where the file gives none).

    Raises:
        AnimationTooLargeError: The copies of the scaled frames together hold
            more pixels than one picture may
            (:meth:`VideoUtils.frame_pixel_limit`).
    """

    def scaled(size: tuple[int, int]) -> tuple[int, int]:
        if scale >= 1.0:
            return size
        return max(1, int(size[0] * scale)), max(1, int(size[1] * scale))

    # Every frame is in memory at once, so the limit is on all of them. The
    # file's own frame count and size refuse most before a frame is decoded.
    check_pixels(img.n_frames * math.prod(scaled(img.size)), copies)
    frames = []
    durations = []
    pixels = 0
    for frame in ImageSequence.Iterator(img):
        # Counted again as they come: a GIF frame that reaches outside the
        # picture makes it larger from there on.
        pixels += math.prod(scaled(frame.size))
        check_pixels(pixels, copies)
        whole = (exif_transposed(frame) if upright else frame).convert("RGBA")
        # After the decode: the WebP reader sets a frame's duration then.
        durations.append(frame.info.get("duration", 0))
        if scale < 1.0:
            whole = whole.resize(scaled(whole.size), resample=Image.LANCZOS)
        frames.append(whole if _has_clear_pixel(whole) else whole.convert("RGB"))
    return _one_mode(frames), durations


def save_animation(
    buffer: BytesIO,
    frames: list[Image.Image],
    durations: list[int],
    fmt: str,
    *,
    loop: int | None = None,
    poster: bool = False,
    save_kwargs: dict[str, Any] | None = None,
) -> None:
    """Write *frames* to *buffer* as one animated picture in *fmt*.

    Args:
        buffer: Where the encoded file goes.
        frames: Whole frames in order, as :func:`animation_frames` gives them.
        durations: Each frame's display time in milliseconds.
        fmt: ``"GIF"``, ``"WEBP"`` or ``"PNG"``.
        loop: The source's loop count, or ``None`` when it gives none.
        poster: True for an APNG that opens on a still shown only where
            animation is not played: its first frame, which has no place in
            the timing.
        save_kwargs: Other options for Pillow's writer.
    """
    frames = _one_mode(frames)
    kwargs = dict(save_kwargs or {})
    kwargs.update(
        save_all=True,
        append_images=frames[1:],
        duration=durations[1:] if poster else durations,
    )
    if fmt == "PNG":
        # Each frame is already the whole picture, so it replaces the one
        # before: blending it over that again, as the source's own blend and
        # disposal would, changes a translucent frame.
        kwargs.update(
            default_image=poster,
            blend=PngImagePlugin.Blend.OP_SOURCE,
            disposal=PngImagePlugin.Disposal.OP_NONE,
        )
    if loop is not None:
        kwargs["loop"] = loop
    if fmt == "GIF" and frames[0].mode == "RGBA":
        # Each frame is the whole picture, so clear the last one before
        # drawing it: a pixel that turns transparent must not keep showing the
        # frame before. Clearing needs a transparent index from the first
        # frame on, even an opaque first frame, and palette optimisation would
        # drop it there as unused.
        frames = [_gif_frame(frame) for frame in frames]
        kwargs.update(
            append_images=frames[1:],
            disposal=2,
            transparency=GIF_CLEAR_INDEX,
            optimize=False,
        )
    frames[0].save(buffer, format=fmt, **kwargs)


def check_pixels(pixels: int, copies: int = 1) -> None:
    """Refuse frames of *pixels* in all, held *copies* times at once, when that
    is over the limit for one picture."""
    limit = VideoUtils.frame_pixel_limit() // copies
    if pixels > limit:
        raise AnimationTooLargeError(
            f"its frames hold {pixels} pixels or more, over the limit of {limit}"
        )


def _has_clear_pixel(frame: Image.Image) -> bool:
    """Whether any pixel of *frame* is not fully opaque."""
    return (
        frame.has_transparency_data
        and frame.convert("RGBA").getchannel("A").getextrema()[0] < 255
    )


def _one_mode(frames: list[Image.Image]) -> list[Image.Image]:
    """*frames* all RGBA if any has a transparent pixel, else all RGB.

    A frame already in that mode is not copied.
    """
    mode = "RGBA" if any(_has_clear_pixel(frame) for frame in frames) else "RGB"
    return [frame if frame.mode == mode else frame.convert(mode) for frame in frames]


def _gif_frame(frame: Image.Image) -> Image.Image:
    """An RGBA frame as a GIF palette frame with a transparent index.

    GIF transparency is one bit: a pixel under half opacity becomes
    :data:`GIF_CLEAR_INDEX`, and the other 255 indices hold the frame's
    colours.
    """
    paletted = frame.convert("RGB").quantize(colors=GIF_CLEAR_INDEX)
    palette = paletted.getpalette() or []
    paletted.putpalette(palette + [0] * (768 - len(palette)))
    clear = frame.getchannel("A").point(lambda a: 255 if a < 128 else 0, "1")
    paletted.paste(GIF_CLEAR_INDEX, mask=clear)
    paletted.info["transparency"] = GIF_CLEAR_INDEX
    return paletted
