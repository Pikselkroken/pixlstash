from __future__ import annotations

import functools
import os
import struct
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from typing import Any

import cv2
import numpy as np
from PIL import ExifTags, Image, PngImagePlugin
from sqlmodel import Session, select

from pixlstash.db_models import (
    Face,
    Picture,
    PictureProjectMember,
    PictureSetMember,
    Tag,
    TAG_PENDING_SENTINEL,
    description_caption_content,
    is_description_sentinel,
)
from pixlstash.db_models.skin_detail import SkinDetailApplied, SkinDetailLayer
from pixlstash.image_plugins.base import ImagePlugin
from pixlstash.services import import_dedup_service
from pixlstash.services.set_lock_service import drop_locked_set_ids
from pixlstash.utils.image_processing.animation import (
    ANIMATED_FORMATS,
    AnimationTooLargeError,
    animation_frames,
    save_animation,
)
from pixlstash.utils.image_processing.colour_profile import convert_for_display
from pixlstash.utils.image_processing.image_utils import ImageUtils, rgb_icc_profile
from pixlstash.utils.image_processing.orientation import (
    exif_transposed,
    png_text_after_turn,
)
from pixlstash.utils.image_processing.transparency import opaque_rgb
from pixlstash.pixl_logging import get_logger
from pixlstash.services.layout_move_service import resolve_placement
from pixlstash.stacking import (
    get_or_create_stack_for_picture,
    place_at_stack_front,
)

logger = get_logger(__name__)

_VIDEO_FORMATS = {"MP4", "WEBM", "MOV", "AVI", "MKV"}

_ANIMATION_EXTENSIONS = {"GIF": ".gif", "WEBP": ".webp", "PNG": ".png"}

# Standard TIFF/EXIF tag id for the Orientation field.
_EXIF_ORIENTATION_TAG = 0x0112

# EXIF fields that describe the *source's* pixel geometry. A plugin is allowed
# to change geometry (scaling upscales, rotate swaps the axes), so carrying
# these onto the output would publish a measurement that is simply wrong.
_EXIF_GEOMETRY_TAGS = (0x0100, 0x0101)  # ImageWidth, ImageLength (IFD0)
_EXIF_SUBIFD_GEOMETRY_TAGS = (0xA002, 0xA003)  # PixelXDimension, PixelYDimension


def _load_input_images(
    server,
    picture_ids: list[int],
) -> list[tuple[Picture, Image.Image, str, str]]:
    def fetch_pictures(session: Session, ids: list[int]):
        return session.exec(select(Picture).where(Picture.id.in_(ids))).all()

    pictures = server.vault.db.run_task(fetch_pictures, picture_ids)
    picture_map = {pic.id: pic for pic in pictures if pic.id is not None}

    loaded: list[tuple[Picture, Image.Image, str, str]] = []
    for picture_id in picture_ids:
        pic = picture_map.get(picture_id)
        if pic is None:
            raise ValueError(f"Picture not found: {picture_id}")
        if not pic.file_path:
            raise ValueError(f"Picture missing file path: {picture_id}")
        resolved_path = server.vault.library_picture_path(pic.file_path)
        if not resolved_path or not os.path.isfile(resolved_path):
            raise ValueError(f"Picture file missing: {picture_id}")
        frame = ImageUtils.load_image_or_video(resolved_path)
        if frame is None:
            raise ValueError(f"Could not load image/video data: {picture_id}")
        try:
            frame_image = Image.fromarray(frame).convert("RGB")
        except Exception as exc:
            raise ValueError(
                f"Could not convert image/video data to PIL image: {picture_id}"
            ) from exc
        source_format = str(pic.format or "").strip().upper() or "PNG"
        if source_format not in _VIDEO_FORMATS:
            frame_image = _with_source_alpha(frame_image, resolved_path)
        loaded.append((pic, frame_image, source_format, resolved_path))
    return loaded


@dataclass
class _Animation:
    """The frames of one animated GIF, WebP or PNG and how they play.

    Attributes:
        format: Pillow's name for the file's format, one of ``ANIMATED_FORMATS``.
        frames: Every frame, whole and upright, all in one mode.
        durations: Each frame's display time in milliseconds.
        loop: The file's loop count, or ``None`` when it gives none.
        poster: Whether the first frame is an APNG still that is not played.
    """

    format: str
    frames: list[Image.Image]
    durations: list[int]
    loop: int | None
    poster: bool


class _AnimationSkipped(ValueError):
    """An animated picture a run cannot keep whole, so it is left as it was.

    The message is the reason, worded to follow "Skipped 2 animated pictures: ".

    Attributes:
        details: More about the failure for the run's error, or ``None``.
    """

    def __init__(self, reason: str, details: dict[str, Any] | None = None):
        super().__init__(reason)
        self.details = details


def _is_animation(source_path: str) -> bool:
    """Whether *source_path* is an animated GIF, WebP or PNG; reads no frames."""
    try:
        with Image.open(source_path) as img:
            return bool(getattr(img, "is_animated", False)) and (
                img.format in ANIMATED_FORMATS
            )
    except (OSError, IndexError, struct.error) as exc:
        # The loader read this file some other way, so Pillow writes no
        # animation of it either: it is a still to the plugin. The last two are
        # a GIF that ends inside the header of its second frame.
        logger.debug(
            "Pillow finds no second frame in %s, so it is a still: %r", source_path, exc
        )
        return False


def _read_animation(source_path: str, picture_id: int | None) -> _Animation:
    """Every frame of the animated picture at *source_path* and how they play.

    Raises:
        _AnimationSkipped: The frames are too large to hold, or cannot be read.
    """
    try:
        with Image.open(source_path) as img:
            img.seek(0)
            # Read before the frames: walking them can change ``img.info``.
            loop = img.info.get("loop")
            poster = img.format == "PNG" and bool(img.info.get("default_image"))
            frames, durations = animation_frames(img, upright=True)
            return _Animation(img.format, frames, durations, loop, poster)
    except (AnimationTooLargeError, Image.DecompressionBombError) as exc:
        logger.warning(
            "Animated picture %s at %s is too large to filter: %s",
            picture_id,
            source_path,
            exc,
        )
        raise _AnimationSkipped("the frames are too many or too large") from exc
    except Exception as exc:
        # Pillow raises whatever its parser hit on a damaged file: OSError,
        # ValueError, SyntaxError, IndexError and struct.error have been seen.
        logger.warning(
            "Could not read the frames of picture %s at %s: %r",
            picture_id,
            source_path,
            exc,
        )
        raise _AnimationSkipped("the frames could not be read") from exc


def _run_on_animation(
    server,
    plugin: ImagePlugin,
    animation: _Animation,
    picture_id: int | None,
    source_path: str,
    caption: str,
    parameters: dict[str, Any],
    notice_kwargs: dict[str, Any],
) -> tuple[Image.Image, tuple[bytes, str] | None, set[int]]:
    """Run *plugin* on every frame of *animation* and encode the result.

    ``notice_kwargs`` holds the ``notice_callback`` keyword, or nothing for a
    plugin that does not report notices.

    Returns:
        The first output frame; the encoded ``(bytes, extension)``, or
        ``None`` when the plugin changed no frame; and the skin-detail layer
        ids the plugin drew on any frame.

    Raises:
        _AnimationSkipped: The plugin reported an error for a frame, which it
            then hands back unfiltered, or gave frames of different sizes.
        ValueError: The plugin did not return one image for each frame.
    """
    frames = [_plugin_input(frame, plugin) for frame in animation.frames]
    extra = dict(notice_kwargs)
    if plugin.needs_picture_context:
        extra["picture_context"] = _picture_contexts(
            server, [picture_id] * len(frames), frames
        )
    frame_errors: list[dict[str, Any]] = []
    outputs = plugin.run(
        frames,
        parameters=parameters,
        # The caller counts pictures, and this is one however many frames it has.
        progress_callback=lambda _payload: None,
        error_callback=frame_errors.append,
        captions=[caption] * len(frames),
        **extra,
    )
    drawn_layers = {
        layer_id
        for context in extra.get("picture_context") or []
        for layer_id in context.get("drawn_layer_ids") or ()
    }
    if len(outputs) != len(frames) or not all(
        isinstance(output, Image.Image) for output in outputs
    ):
        raise ValueError(
            f"Plugin '{plugin.name}' did not return one image for each of the "
            f"{len(frames)} frames of picture {picture_id}"
        )
    label = plugin.display_name or plugin.name
    if frame_errors:
        logger.warning(
            "Plugin '%s' failed on %d of the %d frames of picture %s, first: %s",
            plugin.name,
            len(frame_errors),
            len(frames),
            picture_id,
            frame_errors[0],
        )
        raise _AnimationSkipped(
            f"{label} failed on a frame",
            frame_errors[0].get("details") or {"error": frame_errors[0].get("message")},
        )
    if len({output.size for output in outputs}) > 1:
        raise _AnimationSkipped("the filtered frames have different sizes")
    if plugin.transparency == "restore":
        outputs = [
            _restore_alpha(output, source, plugin.name)
            for output, source in zip(outputs, animation.frames)
        ]
    inputs = animation.frames if plugin.transparency else frames
    if all(
        output.mode == source.mode
        and output.size == source.size
        and output.tobytes() == source.tobytes()
        for output, source in zip(outputs, inputs)
    ):
        return outputs[0], None, drawn_layers
    # Named even when there is none: Pillow's PNG writer would otherwise take
    # over a grey picture's profile, and the frames are RGB by now.
    save_kwargs: dict[str, Any] = {"icc_profile": _source_icc_profile(source_path)}
    if animation.format == "PNG":
        pnginfo = _source_png_text(source_path)
        if pnginfo is not None:
            save_kwargs["pnginfo"] = pnginfo
    elif animation.format == "WEBP":
        exif_bytes = _source_exif_bytes(source_path)
        if exif_bytes:
            save_kwargs["exif"] = exif_bytes
    buffer = BytesIO()
    save_animation(
        buffer,
        outputs,
        animation.durations,
        animation.format,
        loop=animation.loop,
        poster=animation.poster,
        save_kwargs=save_kwargs,
    )
    entry = (buffer.getvalue(), _ANIMATION_EXTENSIONS[animation.format])
    return outputs[0], entry, drawn_layers


def _with_source_alpha(rgb: Image.Image, source_path: str) -> Image.Image:
    """The still picture with its transparency, or *rgb* when it has none.

    ``ImageUtils.load_image_or_video`` lays every picture over white. A picture
    with a pixel that is not fully opaque comes back RGBA with the colours the
    file stores, so a plugin that keeps transparency
    (``ImagePlugin.transparency``) has the alpha to keep, and its half-clear
    pixels hold no white.
    """
    try:
        with Image.open(source_path) as src:
            if not src.has_transparency_data:
                return rgb
            rgba = convert_for_display(exif_transposed(src), "RGBA", source=source_path)
    except (OSError, ValueError) as exc:
        logger.warning(
            "Could not read the transparency of %s, so plugins see it as opaque: %s",
            source_path,
            exc,
        )
        return rgb
    return rgb if rgba.getchannel("A").getextrema()[0] == 255 else rgba


def _plugin_input(image: Image.Image, plugin: ImagePlugin) -> Image.Image:
    """*image* as *plugin* is handed it, by its ``transparency``.

    A ``"restore"`` plugin gets the stored colours, because the alpha goes back
    on them. A plugin that keeps no transparency gets the picture over white, so
    the colour stored under a clear pixel never shows in its opaque output.
    """
    if image.mode == "RGB" or plugin.transparency == "rgba":
        return image
    if plugin.transparency == "restore":
        return image.convert("RGB")
    return opaque_rgb(image)


def _restore_alpha(output: Any, source: Image.Image, plugin_name: str) -> Any:
    """Put *source*'s alpha back on one output of a ``"restore"`` plugin."""
    if source.mode != "RGBA" or not isinstance(output, Image.Image):
        return output
    if output.size != source.size:
        logger.warning(
            "Plugin '%s' returned a %s output for a %s input, so its "
            "transparency cannot be put back; the output is opaque",
            plugin_name,
            output.size,
            source.size,
        )
        return output
    restored = output.convert("RGB")
    restored.putalpha(source.getchannel("A"))
    return restored


def _source_png_text(source_path: str | None) -> PngImagePlugin.PngInfo | None:
    """Rebuild the source PNG's text chunks so provenance follows the output.

    ``metadata["png"]["workflow"]`` / ``["prompt"]`` - the ComfyUI graph this
    product recovers in :mod:`pixlstash.utils.comfyui_utilities` - live in those
    chunks and nowhere else, so a plugin run that dropped them destroyed them.
    Returns ``None`` when the source has no text chunks; never fabricates.
    """
    if not source_path:
        return None
    try:
        with Image.open(source_path) as src:
            text = dict(getattr(src, "text", None) or {})
            if text:
                # The output's pixels are upright (the loader turned them). The
                # same turn here takes the orientation out of the XMP and a
                # ``Raw profile type exif`` chunk, either of which would turn
                # the output again.
                try:
                    upright = exif_transposed(src)
                except Exception as exc:
                    # The loader's turn failed on this file too, so the pixels
                    # kept their orientation and the text keeps it as well.
                    logger.warning(
                        "Kept the PNG text chunks of %s unturned: %s", source_path, exc
                    )
                else:
                    # A text chunk after an animated PNG's frames is not in
                    # ``info`` once Pillow is back on the first frame, so the
                    # turn did not touch it either.
                    after = {
                        key: upright.info.get(key, value) for key, value in text.items()
                    }
                    text = png_text_after_turn(text, after)
                    # Pillow hands a tEXt chunk keyed ``exif`` over as bytes,
                    # which png_text_after_turn leaves out.
                    if isinstance(after.get("exif"), bytes):
                        text["exif"] = after["exif"]
    except Exception as exc:
        logger.warning(
            "Could not read PNG text chunks from %s; plugin output will carry no "
            "embedded metadata: %s",
            source_path,
            exc,
        )
        return None
    if not text:
        return None
    info = PngImagePlugin.PngInfo()
    for key, value in text.items():
        info.add_text(str(key), value)
    return info


def _source_exif_bytes(source_path: str | None) -> bytes | None:
    """Return the source's EXIF minus orientation and geometry, or ``None``.

    Orientation must go: :meth:`ImageUtils.load_image_or_video` runs
    ``ImageOps.exif_transpose`` on load, so the pixels a plugin hands back are
    already upright and re-stamping the source's orientation would rotate the
    output a second time on display.
    """
    if not source_path:
        return None
    try:
        with Image.open(source_path) as src:
            exif = src.getexif()
            if not exif:
                return None
            for tag in (_EXIF_ORIENTATION_TAG, *_EXIF_GEOMETRY_TAGS):
                exif.pop(tag, None)
            sub_ifd = exif.get_ifd(ExifTags.IFD.Exif)
            for tag in _EXIF_SUBIFD_GEOMETRY_TAGS:
                sub_ifd.pop(tag, None)
            return exif.tobytes()
    except Exception as exc:
        logger.warning(
            "Could not read EXIF from %s; plugin output will carry no embedded "
            "metadata: %s",
            source_path,
            exc,
        )
        return None


def _source_icc_profile(source_path: str | None) -> bytes | None:
    """Return the source's RGB colour profile, or ``None``.

    The loader hands a plugin the source's own pixel values, so the output
    needs the same profile to show the same colours.
    """
    if not source_path:
        return None
    try:
        with Image.open(source_path) as src:
            return rgb_icc_profile(src.info)
    except Exception as exc:
        logger.warning(
            "Could not read the colour profile of %s; plugin output will carry "
            "none: %s",
            source_path,
            exc,
        )
        return None


def _video_still_jpeg(image: Image.Image, taken_at: datetime | None) -> bytes:
    """A still from a video, as a JPEG carrying the video's date.

    A video frame has no still-image metadata to inherit, so the one thing
    stamped is the date: ``DateTimeOriginal`` in UTC with its offset, which
    ``ImageUtils.extract_created_at_from_metadata`` reads back as the new
    picture's ``created_at``, so the still sorts beside its clip. A naive
    *taken_at* is UTC, as every stored ``created_at`` is.
    """
    save_kwargs: dict[str, Any] = {"quality": 95}
    if taken_at is not None:
        if taken_at.tzinfo is None:
            taken_at = taken_at.replace(tzinfo=timezone.utc)
        stamp = taken_at.astimezone(timezone.utc).strftime("%Y:%m:%d %H:%M:%S")
        exif = Image.Exif()
        exif[0x0132] = stamp  # DateTime
        sub_ifd = exif.get_ifd(ExifTags.IFD.Exif)
        sub_ifd[0x9003] = stamp  # DateTimeOriginal
        sub_ifd[0x9011] = "+00:00"  # OffsetTimeOriginal
        save_kwargs["exif"] = exif.tobytes()
    buf = BytesIO()
    image.convert("RGB").save(buf, format="JPEG", **save_kwargs)
    return buf.getvalue()


def _save_output_images(
    image: Any,
    source_format: str,
    source_path: str | None = None,
    taken_at: datetime | None = None,
) -> tuple[bytes, str]:
    """Encode one plugin output; *taken_at* dates a still taken from a video."""
    normalized = (source_format or "PNG").upper()

    if (
        isinstance(image, tuple)
        and len(image) == 2
        and isinstance(image[0], (bytes, bytearray))
        and isinstance(image[1], str)
    ):
        ext = image[1] if image[1].startswith(".") else f".{image[1]}"
        return bytes(image[0]), ext

    if normalized in _VIDEO_FORMATS:
        ext = f".{normalized.lower()}"
        if isinstance(image, (bytes, bytearray)):
            return bytes(image), ext
        if not isinstance(image, Image.Image):
            raise ValueError(
                "Plugin output for video sources must be PIL image or encoded bytes"
            )
        return _video_still_jpeg(image, taken_at), ".jpg"

    if isinstance(image, (bytes, bytearray)):
        if normalized in {"JPG", "JPEG"}:
            ext = ".jpg"
        elif normalized == "WEBP":
            ext = ".webp"
        elif normalized == "BMP":
            ext = ".bmp"
        elif normalized in {"TIFF", "TIF"}:
            ext = ".tiff"
        else:
            ext = ".png"
        return bytes(image), ext

    if not isinstance(image, Image.Image):
        raise ValueError("Plugin output must be PIL image or encoded bytes")

    # A transparent output, such as a cut-out, keeps its alpha as a PNG
    # whatever the source's format; flattening it to RGB would lose it.
    keeps_alpha = image.has_transparency_data
    if keeps_alpha:
        ext = ".png"
        save_format = "PNG"
    elif normalized in {"JPG", "JPEG"}:
        ext = ".jpg"
        save_format = "JPEG"
    elif normalized in {"WEBP"}:
        ext = ".webp"
        save_format = "WEBP"
    elif normalized in {"BMP"}:
        ext = ".bmp"
        save_format = "BMP"
    elif normalized in {"TIFF", "TIF"}:
        ext = ".tiff"
        save_format = "TIFF"
    else:
        ext = ".png"
        save_format = "PNG"

    out = image.convert("RGBA" if keeps_alpha else "RGB")
    buf = BytesIO()
    # Passed on when it is None as well: Pillow would otherwise carry a grey or
    # CMYK profile in ``image.info`` into the RGB copy.
    save_kwargs: dict[str, Any] = {
        "icc_profile": rgb_icc_profile(image.info) or _source_icc_profile(source_path)
    }
    if save_format == "PNG":
        pnginfo = _source_png_text(source_path)
        if pnginfo is not None:
            save_kwargs["pnginfo"] = pnginfo
    elif save_format in {"JPEG", "WEBP"}:
        exif_bytes = _source_exif_bytes(source_path)
        if exif_bytes:
            save_kwargs["exif"] = exif_bytes
    if save_format == "JPEG":
        save_kwargs["quality"] = 95
    out.save(buf, format=save_format, **save_kwargs)
    return buf.getvalue(), ext


def _create_edit_picture(
    output_dir: str, stem: str, ext: str, create: Callable[..., Picture]
) -> Picture:
    """Create the picture as ``{stem}_edit{n}{ext}`` with the first n >= 1 free.

    *create* takes the name as ``picture_uuid`` and raises ``FileExistsError``
    when the name is taken, as it is when another edit of the same picture
    wrote it after this one found it free; the next n is then tried.
    """
    n = 1
    while True:
        candidate = f"{stem}_edit{n}{ext}"
        if not os.path.exists(os.path.join(output_dir, candidate)):
            try:
                return create(picture_uuid=candidate)
            except FileExistsError:
                # Raised for something else in the way, such as a file where
                # the folder should be, which no other number gets past.
                if not os.path.lexists(os.path.join(output_dir, candidate)):
                    raise
        n += 1


def _import_output_images(
    server,
    output_entries: list[tuple[bytes, str]],
    output_dirs: list[str | None] | None = None,
    reference_folder_ids: list[int | None] | None = None,
    source_file_names: list[str | None] | None = None,
) -> tuple[list[int], list[int], list[int]]:
    if not output_entries:
        return [], [], []

    shas = [
        ImageUtils.calculate_hash_from_bytes(image_bytes)
        for image_bytes, _ in output_entries
    ]

    fingerprints = [
        (sha, len(image_bytes), ImageUtils.calculate_full_hash_from_bytes(image_bytes))
        for sha, (image_bytes, _) in zip(shas, output_entries)
    ]
    candidates = server.vault.db.run_immediate_read_task(
        import_dedup_service.load_match_candidates_in_session,
        [(sha, size) for sha, size, _full in fingerprints],
        False,
    )
    learned: import_dedup_service.LearnedShas = {}
    existing_map, _scrapheaped = import_dedup_service.partition_confirmed_matches(
        candidates, fingerprints, server.vault.image_root, learned
    )
    import_dedup_service.save_full_shas(server.vault.db, learned)

    # Byte-identical outputs of one run become one picture, which every source
    # then links to, as it would to a match already in the library.
    first_index: dict[import_dedup_service.ContentFingerprint, int] = {}
    for orig_idx, fingerprint in enumerate(fingerprints):
        first_index.setdefault(fingerprint, orig_idx)
    new_entries = [
        (orig_idx, entry, fingerprint)
        for orig_idx, (entry, fingerprint) in enumerate(
            zip(output_entries, fingerprints)
        )
        if fingerprint not in existing_map and first_index[fingerprint] == orig_idx
    ]

    new_pictures = []
    for orig_idx, (img_bytes, ext), fingerprint in new_entries:
        sha, _size, _full = fingerprint
        out_dir = output_dirs[orig_idx] if output_dirs else None
        ref_id = reference_folder_ids[orig_idx] if reference_folder_ids else None
        source_stem = source_file_names[orig_idx] if source_file_names else None
        create = functools.partial(
            ImageUtils.create_picture_from_bytes,
            image_root_path=server.vault.image_root,
            image_bytes=img_bytes,
            pixel_sha=sha,
            output_dir=out_dir,
            reference_folder_id=ref_id,
            # Placement on write (v1.11 Phase 4b). `None` whenever
            # ``out_dir`` is set - an edit written beside its original in a
            # reference folder is already where the owner put it. Otherwise
            # the unfiled folder, and the memberships this service copies
            # from the source picture file it one debounce later.
            subfolder=resolve_placement(server.vault.db, out_dir),
        )
        if out_dir and source_stem:
            new_pictures.append(_create_edit_picture(out_dir, source_stem, ext, create))
        else:
            new_pictures.append(create(picture_uuid=f"{uuid.uuid4()}{ext}"))
        import_dedup_service.stamp_full_sha(
            new_pictures[-1], fingerprint, server.vault.image_root
        )

    def persist(session: Session):
        if not new_pictures:
            return []
        # An edit a reference folder's scan indexed after it was written
        # keeps the scan's row.
        fresh = import_dedup_service.insert_or_adopt_in_session(session, new_pictures)
        for pic in fresh:
            session.add(Tag(tag=TAG_PENDING_SENTINEL, picture_id=pic.id))
        session.commit()
        for pic in fresh:
            session.refresh(pic)
        return new_pictures

    if new_pictures:
        new_pictures = server.vault.db.run_task(persist)

        def mark_imported(session: Session, ids: list[int]):
            now = datetime.now(timezone.utc)
            pictures = session.exec(select(Picture).where(Picture.id.in_(ids))).all()
            for pic in pictures:
                if pic.imported_at is None:
                    pic.imported_at = now
                    session.add(pic)
            session.commit()

        server.vault.db.run_task(
            mark_imported,
            [pic.id for pic in new_pictures if pic.id is not None],
        )

    new_ids = [pic.id for pic in new_pictures if pic.id is not None]
    duplicate_ids = [
        match.id
        for fingerprint in fingerprints
        if (match := existing_map.get(fingerprint)) is not None
    ]

    new_map: dict[import_dedup_service.ContentFingerprint, int] = {}
    for (_orig_idx, _entry, fingerprint), pic in zip(new_entries, new_pictures):
        if pic.id is not None:
            new_map[fingerprint] = pic.id

    ordered_output_ids: list[int] = []
    for fingerprint in fingerprints:
        if fingerprint in new_map:
            ordered_output_ids.append(new_map[fingerprint])
            continue
        existing_match = existing_map.get(fingerprint)
        if existing_match is not None:
            ordered_output_ids.append(existing_match.id)

    return new_ids, duplicate_ids, ordered_output_ids


def _assign_outputs_to_stack_top(server, stack_id: int, picture_ids: list[int]) -> None:
    if not stack_id or not picture_ids:
        return

    def update_stack(session: Session):
        place_at_stack_front(session, stack_id, picture_ids)
        session.commit()

    server.vault.db.run_task(update_stack)


def _propagate_output_picture_sets(
    server,
    source_picture_ids: list[int],
    output_picture_ids: list[int],
) -> None:
    if not source_picture_ids or not output_picture_ids:
        return

    source_to_outputs: dict[int, set[int]] = {}
    for source_id, output_id in zip(source_picture_ids, output_picture_ids):
        if source_id is None or output_id is None:
            continue
        if source_id == output_id:
            continue
        source_to_outputs.setdefault(int(source_id), set()).add(int(output_id))

    if not source_to_outputs:
        return

    source_ids = list(source_to_outputs.keys())
    output_ids = sorted({oid for ids in source_to_outputs.values() for oid in ids})

    def copy_memberships(session: Session):
        source_memberships = session.exec(
            select(PictureSetMember).where(PictureSetMember.picture_id.in_(source_ids))
        ).all()

        source_set_ids: dict[int, set[int]] = {}
        for member in source_memberships:
            source_set_ids.setdefault(int(member.picture_id), set()).add(
                int(member.set_id)
            )

        desired_pairs: set[tuple[int, int]] = set()
        for source_id, out_ids in source_to_outputs.items():
            set_ids = source_set_ids.get(source_id)
            if not set_ids:
                continue
            for out_id in out_ids:
                for set_id in set_ids:
                    desired_pairs.add((set_id, out_id))

        if not desired_pairs:
            return

        # A locked set's membership cannot change. An upscale/edit run is a
        # propagation path, not an explicit set edit, so locked target sets are
        # dropped (and logged) while the unlocked ones still propagate - failing
        # the run would discard outputs the user did ask for.
        allowed_set_ids = set(
            drop_locked_set_ids(
                session,
                {set_id for set_id, _ in desired_pairs},
                "copy plugin outputs into the source picture's sets",
                picture_ids=output_ids,
            )
        )
        desired_pairs = {
            (set_id, out_id)
            for set_id, out_id in desired_pairs
            if set_id in allowed_set_ids
        }
        if not desired_pairs:
            return

        desired_set_ids = sorted({set_id for set_id, _ in desired_pairs})
        existing = session.exec(
            select(PictureSetMember).where(
                PictureSetMember.picture_id.in_(output_ids),
                PictureSetMember.set_id.in_(desired_set_ids),
            )
        ).all()
        existing_pairs = {
            (int(member.set_id), int(member.picture_id)) for member in existing
        }

        inserts = [
            PictureSetMember(set_id=set_id, picture_id=picture_id)
            for set_id, picture_id in sorted(desired_pairs - existing_pairs)
        ]
        if inserts:
            session.add_all(inserts)
            session.commit()

    server.vault.db.run_task(copy_memberships)


def _propagate_output_project_memberships(
    server,
    source_picture_ids: list[int],
    output_picture_ids: list[int],
) -> None:
    if not source_picture_ids or not output_picture_ids:
        return

    source_to_outputs: dict[int, set[int]] = {}
    for source_id, output_id in zip(source_picture_ids, output_picture_ids):
        if source_id is None or output_id is None:
            continue
        if source_id == output_id:
            continue
        source_to_outputs.setdefault(int(source_id), set()).add(int(output_id))

    if not source_to_outputs:
        return

    source_ids = list(source_to_outputs.keys())
    output_ids = sorted({oid for ids in source_to_outputs.values() for oid in ids})

    def copy_project_memberships(session: Session):
        source_memberships = session.exec(
            select(PictureProjectMember).where(
                PictureProjectMember.picture_id.in_(source_ids)
            )
        ).all()

        source_project_ids: dict[int, set[int]] = {}
        for member in source_memberships:
            source_project_ids.setdefault(int(member.picture_id), set()).add(
                int(member.project_id)
            )

        desired_pairs: set[tuple[int, int]] = set()
        for source_id, out_ids in source_to_outputs.items():
            project_ids = source_project_ids.get(source_id)
            if not project_ids:
                continue
            for out_id in out_ids:
                for project_id in project_ids:
                    desired_pairs.add((project_id, out_id))

        if not desired_pairs:
            return

        desired_project_ids = sorted({pid for pid, _ in desired_pairs})
        existing = session.exec(
            select(PictureProjectMember).where(
                PictureProjectMember.picture_id.in_(output_ids),
                PictureProjectMember.project_id.in_(desired_project_ids),
            )
        ).all()
        existing_pairs = {
            (int(member.project_id), int(member.picture_id)) for member in existing
        }

        inserts = [
            PictureProjectMember(project_id=project_id, picture_id=picture_id)
            for project_id, picture_id in sorted(desired_pairs - existing_pairs)
        ]
        if inserts:
            session.add_all(inserts)
            session.commit()

    server.vault.db.run_task(copy_project_memberships)


def _set_source_picture_ids_on_new_outputs(
    server,
    source_picture_ids: list[int],
    ordered_output_ids: list[int],
    new_ids: list[int],
) -> None:
    """Set source_picture_id on newly created output pictures.

    Marks each new output picture with the ID of its source so that
    SourceFaceLikenessTask can assign characters via embedding similarity
    once face extraction completes.
    """
    new_id_set = set(new_ids)
    pairs = [
        (out_id, src_id)
        for src_id, out_id in zip(source_picture_ids, ordered_output_ids)
        if out_id in new_id_set and src_id != out_id
    ]
    if not pairs:
        return

    def update(session: Session):
        for out_id, src_id in pairs:
            pic = session.get(Picture, out_id)
            if pic is not None:
                pic.source_picture_id = src_id
                session.add(pic)
        session.commit()

    server.vault.db.run_task(update)


def _mark_skin_detail_applied(
    server,
    layers_by_picture: dict[int, set[int]],
    copy_from: dict[int, int] | None = None,
) -> None:
    """Record skin-detail layers as drawn on pictures, adding to what each already has.

    Args:
        layers_by_picture: picture id -> layer ids now drawn on it.
        copy_from: output picture id -> source picture id; the source's layers are on the output too.
    """
    copy_from = {
        o: s
        for o, s in (copy_from or {}).items()
        if o is not None and s is not None and o != s
    }
    if not any(layers_by_picture.values()) and not copy_from:
        return

    def write(session: Session):
        wanted = {pid: set(ids) for pid, ids in layers_by_picture.items()}
        if copy_from:
            rows = session.exec(
                select(SkinDetailApplied).where(
                    SkinDetailApplied.picture_id.in_(set(copy_from.values()))
                )
            ).all()
            by_source: dict[int, set[int]] = {}
            for row in rows:
                by_source.setdefault(row.picture_id, set()).add(row.layer_id)
            for out_id, src_id in copy_from.items():
                wanted.setdefault(out_id, set()).update(by_source.get(src_id, ()))
        pairs = {(pid, lid) for pid, ids in wanted.items() for lid in ids}
        if not pairs:
            return
        # A layer deleted since it was drawn has nothing left to leave out.
        live = set(
            session.exec(
                select(SkinDetailLayer.id).where(
                    SkinDetailLayer.id.in_({lid for _, lid in pairs})
                )
            ).all()
        )
        existing = {
            (row.picture_id, row.layer_id)
            for row in session.exec(
                select(SkinDetailApplied).where(
                    SkinDetailApplied.picture_id.in_({pid for pid, _ in pairs})
                )
            ).all()
        }
        new = sorted(p for p in pairs if p[1] in live and p not in existing)
        if not new:
            return
        logger.info("Skin detail: recording %d drawn layer(s): %s", len(new), new)
        session.add_all(
            SkinDetailApplied(picture_id=pid, layer_id=lid) for pid, lid in new
        )
        session.commit()

    server.vault.db.run_task(write)


def _copy_source_faces(
    server,
    source_picture_ids: list[int],
    ordered_output_ids: list[int],
    new_ids: list[int],
) -> None:
    """Give each new output a copy of its source's face rows, people included.

    Only for outputs with the source's faces where they were, at the same size.
    An output that already has faces keeps its own.
    """
    new_id_set = set(new_ids)
    pairs = [
        (out_id, src_id)
        for src_id, out_id in zip(source_picture_ids, ordered_output_ids)
        if out_id in new_id_set and src_id != out_id
    ]
    if not pairs:
        return

    def copy(session: Session):
        copied = 0
        for out_id, src_id in pairs:
            if session.exec(select(Face.id).where(Face.picture_id == out_id)).first():
                continue
            for face in session.exec(
                select(Face).where(Face.picture_id == src_id)
            ).all():
                session.add(
                    Face(
                        picture_id=out_id,
                        frame_index=face.frame_index,
                        face_index=face.face_index,
                        character_id=face.character_id,
                        bbox_=face.bbox_,
                        detail_bbox_=face.detail_bbox_,
                        features=face.features,
                        model_pack=face.model_pack,
                        frame_ms=face.frame_ms,
                    )
                )
                copied += 1
        session.commit()
        logger.info(
            "Plugin outputs: copied %d face row(s) from their sources onto %d picture(s): %s",
            copied,
            len(pairs),
            pairs,
        )

    server.vault.db.run_task(copy)


def import_derived_outputs(
    server,
    sources: list[Picture],
    output_entries: list[tuple[bytes, str]],
    *,
    stack: bool = True,
    keep_skin_detail: bool = False,
    copy_faces: bool = False,
) -> tuple[list[int], list[int], list[int]]:
    """Import encoded outputs as new pictures derived from ``sources``.

    One output per source, in order. A reference-folder source gets its output
    written beside the original as ``{stem}_edit{n}{ext}``; set and project
    memberships are copied from the source, ``source_picture_id`` is set on new
    outputs, and with ``stack`` each output goes to the top of its source's
    stack. Shared by the image plugins and the Open-with edit copies.
    With ``keep_skin_detail`` (a filter or an edit of the same pixels, not a
    newly generated picture) each new output also gets its source's record of
    skin-detail layers already drawn. With ``copy_faces`` (every output has
    its source's faces where they were, at the same size) each new output gets
    a copy of its source's face rows, people included.

    Returns:
        ``(new_ids, duplicate_ids, ordered_output_ids)``.
    """
    output_dirs: list[str | None] = []
    reference_folder_ids: list[int | None] = []
    source_file_names: list[str | None] = []
    source_picture_ids: list[int] = []
    for pic in sources:
        source_picture_ids.append(pic.id)
        if (
            pic.reference_folder_id is not None
            and pic.file_path
            and os.path.isabs(pic.file_path)
        ):
            output_dirs.append(os.path.dirname(pic.file_path))
            reference_folder_ids.append(pic.reference_folder_id)
            raw = pic.original_file_name or os.path.basename(pic.file_path)
            source_file_names.append(os.path.splitext(raw)[0] if raw else None)
        else:
            output_dirs.append(None)
            reference_folder_ids.append(None)
            source_file_names.append(None)

    new_ids, duplicate_ids, ordered_output_ids = _import_output_images(
        server,
        output_entries,
        output_dirs=output_dirs,
        reference_folder_ids=reference_folder_ids,
        source_file_names=source_file_names,
    )

    _propagate_output_picture_sets(server, source_picture_ids, ordered_output_ids)
    _propagate_output_project_memberships(
        server, source_picture_ids, ordered_output_ids
    )
    # Setting source_picture_id above is the WHOLE face story for an output.
    # `MissingFaceExtractionFinder` detects the output's real faces, then
    # `MissingSourceFaceLikenessCharacterFinder` sees a picture with both a
    # source_picture_id and an extracted embedding and runs
    # `SourceFaceLikenessTask`, which inherits a character from the source only
    # where the two faces actually match at >= 0.7 and then clears the marker.
    #
    # Copying the source's face rows here as a shortcut is what this used to do,
    # and it was wrong twice over: a bbox is pixel coordinates, so on an output
    # of a different size the source's numbers describe a different region (on a
    # much larger canvas they collapse into the top-left corner and capture
    # nothing), and copying `features` asserts the output contains that person
    # without ever looking at the output's pixels. Real detection plus a
    # similarity gate answers both questions properly, and it costs one
    # extraction pass the finder was going to be able to do anyway.
    #
    # ``copy_faces`` is the one exception, for a plugin that draws on the faces
    # and never moves them (skin detail): same pixels, same size, so the
    # source's rows are the output's. Without them a person's grid kept showing
    # the old stack leader until detection caught up, seconds later.
    _set_source_picture_ids_on_new_outputs(
        server, source_picture_ids, ordered_output_ids, new_ids
    )
    if copy_faces:
        _copy_source_faces(server, source_picture_ids, ordered_output_ids, new_ids)
    if keep_skin_detail:
        # The source's skin detail is in a filtered or edited copy's pixels too. Only new pictures:
        # a duplicate hit is a picture that already has its own record.
        new_id_set = set(new_ids)
        _mark_skin_detail_applied(
            server,
            {},
            {
                out_id: src_id
                for out_id, src_id in zip(ordered_output_ids, source_picture_ids)
                if out_id in new_id_set
            },
        )

    # Physical stacking is optional. Associations above (set/project/source/face)
    # always run; only the stack placement below is gated. When stack is False,
    # outputs are imported and associated but never placed in a stack.
    if stack:
        # Ensure each source picture has a stack (creating one if needed) and
        # collect the stack_id for each source.  Deduplicating so
        # get_or_create_stack is only called once per unique source id - multiple
        # inputs from the same stack are handled by the grouping below.
        unique_source_ids = list(dict.fromkeys(source_picture_ids))
        stack_by_source: dict[int, int | None] = {}
        for source_id in unique_source_ids:
            stack_id = server.vault.db.run_task(
                get_or_create_stack_for_picture, source_id
            )
            stack_by_source[source_id] = stack_id

        # Read each source's current stack_position so outputs can be placed at
        # the top in the same relative order as their sources.  Stack positions
        # may have changed after the get_or_create calls above (e.g., new stack
        # was created), so we read them fresh here.
        def _read_source_positions(
            session: Session, src_ids: list[int]
        ) -> dict[int, int]:
            pics = session.exec(select(Picture).where(Picture.id.in_(src_ids))).all()
            return {
                int(p.id): (
                    int(p.stack_position) if p.stack_position is not None else 999999
                )
                for p in pics
                if p.id is not None
            }

        pos_by_source: dict[int, int] = server.vault.db.run_immediate_read_task(
            _read_source_positions, unique_source_ids
        )

        # Group outputs by stack, preserving source-position order as the primary
        # sort key and input order as a stable tiebreaker.  This guarantees that
        # the output derived from the original stack leader ends up at position 0
        # even when multiple members of the same stack were selected and filtered.
        outputs_by_stack: dict[int, list[tuple[int, int, int]]] = {}
        for input_order, (source_id, out_id) in enumerate(
            zip(source_picture_ids, ordered_output_ids)
        ):
            sid = stack_by_source.get(source_id)
            if not sid:
                continue
            src_pos = pos_by_source.get(source_id, input_order)
            outputs_by_stack.setdefault(sid, []).append((src_pos, input_order, out_id))

        for sid, items in outputs_by_stack.items():
            items.sort()
            _assign_outputs_to_stack_top(
                server, sid, [out_id for _, _, out_id in items]
            )

    return new_ids, duplicate_ids, ordered_output_ids


def _picture_contexts(server, picture_ids: list[int], images: list[Image.Image]):
    """One picture context per image, for a plugin that asks for them (ImagePlugin.needs_picture_context).

    The context is read from the database here. The plugin receives the plain dict and never opens the database.
    """
    # Lazy: the skin-detail core loads its mesh data, which only a plugin that asks for a context needs.
    from pixlstash.services.skin_detail_service import picture_context

    contexts = []
    for picture_id, image in zip(picture_ids, images):
        bgr = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)
        contexts.append(picture_context(server, picture_id, bgr))
    return contexts


def _kept_size(plugin, loaded, outputs, changed) -> bool:
    """Whether every changed output is its input's size, as a keeps_faces plugin promises."""
    wrong = [
        (loaded[i][0].id, loaded[i][1].size, outputs[i].size)
        for i in changed
        if outputs[i].size != loaded[i][1].size
    ]
    if wrong:
        logger.warning(
            "Plugin %s keeps faces but changed the size of (picture, in, out) %s: their faces are detected again",
            plugin.name,
            wrong,
        )
    return not wrong


def apply_plugin_to_pictures(
    server,
    plugin: ImagePlugin,
    picture_ids: list[int],
    parameters: dict[str, Any] | None,
    captions: list[str] | None = None,
    progress_reporter=None,
    error_reporter=None,
    stack: bool = True,
) -> dict[str, Any]:
    loaded = _load_input_images(server, picture_ids)

    progress_events: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    notices: list[dict[str, Any]] = []

    params = parameters or {}

    # Build per-image captions: use caller-supplied list when provided,
    # otherwise fall back to each picture's stored description (or "").
    # A caller may supply a description it read while it was pending, which
    # holds PixlStash's marker rather than the picture's text.
    if captions and len(captions) == len(loaded):
        resolved_captions: list[str] = [
            "" if is_description_sentinel(c) else str(c or "") for c in captions
        ]
    else:
        resolved_captions = [
            description_caption_content(pic.description) for pic, *_ in loaded
        ]

    def progress_cb(payload):
        progress_events.append(payload)
        if progress_reporter is not None:
            progress_reporter(payload)

    def error_cb(payload):
        errors.append(payload)
        if error_reporter is not None:
            error_reporter(payload)

    def notice_kwargs(run_index):
        """The ``notice_callback`` keyword for one call, or none for a plugin that did not opt in.

        Args:
            run_index: Maps the index the plugin reports, which counts the
                images of that call, to its picture's place in ``picture_ids``.
        """
        if not plugin.reports_notices:
            return {}

        def notice_cb(payload):
            message = payload.get("message") if isinstance(payload, dict) else None
            if not isinstance(message, str) or not message.strip():
                logger.warning(
                    "Plugin %r reported a notice with no text, ignored: %r",
                    plugin.name,
                    payload,
                )
                return
            message = message.strip()
            # Once per run: a filter on three videos without ffmpeg says it once.
            if any(n["message"] == message for n in notices):
                return
            logger.info("Plugin %r notice: %s", plugin.name, message)
            notice: dict[str, Any] = {"plugin": plugin.name, "message": message}
            index = run_index(payload.get("index"))
            if index is not None:
                notice["index"] = index
            notices.append(notice)

        return {"notice_callback": notice_cb}

    outputs: list[Any] = [None] * len(loaded)
    # loaded index -> skin-detail layer ids the plugin drew on that picture (a context's ``drawn_layer_ids``).
    drawn_layers: dict[int, set[int]] = {}
    image_indices: list[int] = []
    image_inputs: list[Image.Image] = []

    # An animated picture is run frame by frame, on its own.
    animated = [
        idx
        for idx, (_pic, _image, source_format, source_path) in enumerate(loaded)
        if source_format not in _VIDEO_FORMATS and _is_animation(source_path)
    ]
    # loaded index -> the encoded animation, or None when no frame changed or
    # the picture was skipped.
    animated_entries: dict[int, tuple[bytes, str] | None] = {}
    # loaded index -> why this animated picture was left as it was.
    skipped: dict[int, str] = {}
    pictures_done = 0

    def report_pictures(done: int) -> None:
        """Progress in pictures, for a run with an animation in it: the plugin's
        own steps would count that one's frames."""
        plugin.report_progress(
            progress_cb,
            current=done,
            total=len(loaded),
            message=f"Processed picture {done}/{len(loaded)}",
        )

    # One animation's frames at a time, so a selection of long GIFs is never
    # all in memory at once.
    for idx in animated:
        pic, image, _source_format, source_path = loaded[idx]
        try:
            if not plugin.supports_animation:
                raise _AnimationSkipped(
                    f"{plugin.display_name or plugin.name} cannot keep the frames "
                    "of an animated picture"
                )
            outputs[idx], animated_entries[idx], layers = _run_on_animation(
                server,
                plugin,
                _read_animation(source_path, pic.id),
                pic.id,
                source_path,
                resolved_captions[idx],
                params,
                notice_kwargs(lambda _index, idx=idx: idx),
            )
            if layers:
                drawn_layers[idx] = layers
        except _AnimationSkipped as exc:
            message = f"Skipped animated picture {pic.id}: {exc}"
            logger.warning("Plugin '%s': %s", plugin.name, message)
            outputs[idx], animated_entries[idx] = image, None
            skipped[idx] = str(exc)
            plugin.report_error(
                error_cb, index=idx, message=message, details=exc.details
            )
        pictures_done += 1
        report_pictures(pictures_done)
    if skipped and len(skipped) == len(loaded):
        raise ValueError(errors[0]["message"])

    for idx, (_pic, pil_image, source_format, source_path) in enumerate(loaded):
        if idx in animated_entries:
            continue
        pil_image = _plugin_input(pil_image, plugin)
        if source_format in _VIDEO_FORMATS and plugin.supports_videos:
            if type(plugin).run_video is not ImagePlugin.run_video:
                outputs[idx] = plugin.run_video(
                    source_path,
                    parameters=params,
                    progress_callback=(lambda _step: None) if animated else progress_cb,
                    error_callback=lambda error, idx=idx: error_cb(
                        {**error, "index": idx}
                    ),
                    **notice_kwargs(lambda _index, idx=idx: idx),
                )
                if animated:
                    pictures_done += 1
                    report_pictures(pictures_done)
            else:
                image_indices.append(idx)
                image_inputs.append(pil_image)
        else:
            image_indices.append(idx)
            image_inputs.append(pil_image)

    def still_progress_cb(payload):
        if animated:
            report_pictures(pictures_done + payload.get("current", 0))
        else:
            progress_cb(payload)

    def still_error_cb(payload):
        # The plugin counts the images it was handed, the caller the selection.
        place = payload.get("index")
        if isinstance(place, int) and 0 <= place < len(image_indices):
            payload = {**payload, "index": image_indices[place]}
        error_cb(payload)

    if image_inputs:
        input_captions = [resolved_captions[i] for i in image_indices]
        # Only a plugin that opts in gets the keyword, so every other plugin's run() is called as before.
        extra = notice_kwargs(
            lambda index: (
                image_indices[index]
                if isinstance(index, int) and 0 <= index < len(image_indices)
                else None
            )
        )
        if plugin.needs_picture_context:
            extra["picture_context"] = _picture_contexts(
                server, [loaded[i][0].id for i in image_indices], image_inputs
            )
        image_outputs = plugin.run(
            image_inputs,
            parameters=params,
            progress_callback=still_progress_cb,
            error_callback=still_error_cb,
            captions=input_captions,
            **extra,
        )
        for out_idx, context in enumerate(extra.get("picture_context") or []):
            if context.get("drawn_layer_ids"):
                drawn_layers[image_indices[out_idx]] = set(context["drawn_layer_ids"])
        if len(image_outputs) != len(image_inputs):
            raise ValueError(
                f"Plugin '{plugin.name}' returned {len(image_outputs)} images for {len(image_inputs)} inputs"
            )
        for out_idx, loaded_idx in enumerate(image_indices):
            output = image_outputs[out_idx]
            if plugin.transparency == "restore":
                output = _restore_alpha(output, loaded[loaded_idx][1], plugin.name)
            outputs[loaded_idx] = output

    if any(output is None for output in outputs):
        raise ValueError(
            f"Plugin '{plugin.name}' did not return outputs for all inputs"
        )

    output_entries: list[tuple[bytes, str]] = []
    changed: list[int] = []
    for idx, output in enumerate(outputs):
        pic, pil_image, source_format, source_path = loaded[idx]
        if idx in animated_entries:
            if animated_entries[idx] is not None:
                changed.append(idx)
                output_entries.append(animated_entries[idx])
            continue
        if not plugin.transparency:
            pil_image = _plugin_input(pil_image, plugin)
        # A filter that found nothing to change hands back its input. Imported,
        # the re-encoded file would never match the original's bytes and would
        # become a second, pixel-identical picture; the source is the output.
        if (
            isinstance(output, Image.Image)
            and output.mode == pil_image.mode
            and output.size == pil_image.size
            and output.tobytes() == pil_image.tobytes()
        ):
            continue
        changed.append(idx)
        # The in-memory PIL image came from ``Image.fromarray`` and so has an
        # empty ``.info``; embedded metadata has to be re-read from the file.
        output_entries.append(
            _save_output_images(
                output, source_format, source_path, taken_at=pic.created_at
            )
        )

    new_ids, duplicate_ids, imported_ids = (
        import_derived_outputs(
            server,
            [loaded[i][0] for i in changed],
            output_entries,
            stack=stack,
            keep_skin_detail=True,
            copy_faces=plugin.keeps_faces
            and _kept_size(plugin, loaded, outputs, changed),
        )
        if changed
        else ([], [], [])
    )
    imported = dict(zip(changed, imported_ids))
    _mark_skin_detail_applied(
        server,
        {
            imported[i]: ids
            for i, ids in drawn_layers.items()
            if imported.get(i) is not None
        },
    )
    ordered_output_ids = [
        imported[i] if i in imported else loaded[i][0].id for i in range(len(loaded))
    ]
    duplicate_ids = duplicate_ids + [
        loaded[i][0].id
        for i in range(len(loaded))
        if i not in imported and i not in skipped
    ]

    return {
        "plugin": plugin.name,
        "picture_ids": picture_ids,
        "created_picture_ids": new_ids,
        "duplicate_picture_ids": duplicate_ids,
        "output_picture_ids": ordered_output_ids,
        "skipped": [
            {"picture_id": loaded[i][0].id, "reason": reason}
            for i, reason in skipped.items()
        ],
        "progress": progress_events,
        "errors": errors,
        "notices": notices,
    }
