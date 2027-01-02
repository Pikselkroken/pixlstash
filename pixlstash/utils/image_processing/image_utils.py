"""Image loading, thumbnail generation, metadata extraction, and picture creation utilities."""

import cv2
import functools
import hashlib
import logging
import math
import os
import piexif
import piexif.helper
import re
import shutil
import tempfile
import uuid

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fractions import Fraction
import json

from io import BytesIO
from typing import BinaryIO, Optional

import numpy as np
from PIL import ExifTags, Image, ImageFile, JpegImagePlugin, PngImagePlugin

try:
    from PIL.TiffImagePlugin import IFDRational
except Exception:  # pragma: no cover - optional import
    IFDRational = None

from pixlstash.pixl_logging import get_logger
from pixlstash.db_models.picture import Picture
from pixlstash.services import model_mover
from pixlstash.utils.atomic_write import replace_file
from pixlstash.utils.comfyui_utilities import extract_generation_columns
from pixlstash.utils.image_processing.colour_profile import convert_for_display
from pixlstash.utils.image_processing.orientation import (
    ORIENTATION_TAG,
    exif_transposed,
    opens_upright,
    readable_exif,
)
from pixlstash.utils.image_processing.pixel_depth import eight_bit
from pixlstash.utils.image_processing.transparency import opaque_rgb
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.path_utils import (
    lexically_within,
    may_be_file,
    open_resolved,
    require_regular_file,
)

logger = get_logger(__name__)

# Pillow opens a JPEG that holds a second image (an iPhone portrait's depth
# map, a camera's large preview) as "MPO", with two frames. Its bytes are a
# JPEG and every viewer shows the first image, so it opens as a JPEG here.
Image.register_open(
    "JPEG",
    JpegImagePlugin.JpegImageFile,
    lambda prefix: prefix.startswith(b"\xff\xd8\xff"),
)

THUMBNAIL_FORMAT = "WEBP"
THUMBNAIL_EXTENSION = ".webp"
#: Where every thumbnail lives, under the library root. One hidden folder for
#: managed and reference pictures alike, so the owner's own folders hold only
#: the owner's files and a walk of the library never meets a thumbnail (#1164).
THUMBNAIL_DIR_NAME = ".pixlstash-thumbnails"
#: The folder reference-folder thumbnails lived in before THUMBNAIL_DIR_NAME.
_LEGACY_REF_THUMB_DIR = ".ref_thumbs"
THUMBNAIL_QUALITY = 80
THUMBNAIL_WEBP_METHOD = 2
# A thumbnail is ONE aspect-ratio-preserving bitmap of the whole frame. It is
# sized so the SHORT edge is ``THUMBNAIL_SHORT_EDGE`` px, with the long edge
# capped at ``THUMBNAIL_LONG_EDGE_CAP`` px. For aspect ratios beyond
# (cap / short) the short edge shrinks below the target so the long edge hits the
# cap (extreme panoramas). The bitmap is never upscaled beyond the source.
THUMBNAIL_SHORT_EDGE = 384
THUMBNAIL_LONG_EDGE_CAP = 1024
#: How far above the thumbnail the cheap integer shrink (JPEG ``draft``,
#: ``Image.reduce``) stops before LANCZOS finishes the job. Pillow documents
#: 3.0 as indistinguishable from resampling the full frame in most cases.
_THUMBNAIL_REDUCING_GAP = 3.0
#: EXIF orientation -> the transpose that makes the frame upright, as in
#: ``ImageOps.exif_transpose``; the last four swap width and height.
_EXIF_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}
_SWAPPING_TRANSPOSES = frozenset(
    _EXIF_TRANSPOSE[orientation] for orientation in (5, 6, 7, 8)
)
#: A video's storyboard: this many evenly spaced frames, first to last, laid
#: left to right in one WebP, each scaled to this height (2x for an ~80 CSS px
#: strip). The lightbox mirrors the count.
STORYBOARD_FRAMES = 11
STORYBOARD_TILE_HEIGHT = 160
#: Files derived from a picture's file and kept beside its thumbnail, keyed by
#: the same path hash: kind -> (file-name suffix, folder under the library
#: root). Deleting and moving a picture handle every kind listed here. A kind
#: takes a new suffix whenever what its files hold changes, as the renders do
#: below, so no file an earlier version wrote is served.
DERIVED_MEDIA_KINDS = {
    # "-v2": tiles are the frame on screen at each tile's time.
    "storyboard": ("_storyboard-v2.webp", THUMBNAIL_DIR_NAME),
    "waveform": ("_waveform.json", THUMBNAIL_DIR_NAME),
}
#: Derived files earlier versions wrote under names no version reads any more:
#: (file-name suffix, folder). Deleting or moving a picture removes its own.
RETIRED_DERIVED_MEDIA = (("_storyboard.webp", THUMBNAIL_DIR_NAME),)
#: Playable copies of videos the browser refuses (#2807), one per picture and
#: named by its id, so they are not a derived kind: a move needs no carry. Kept
#: out of backups; their ``video_copy`` rows say which are still fresh.
VIDEO_COPY_DIR = os.path.join(THUMBNAIL_DIR_NAME, "video-copies")
#: A finished copy's file name. Nothing else in the folder is ever deleted as
#: a copy, so a stray file the owner put there is left alone.
VIDEO_COPY_NAME = re.compile(r"^\d+\.mp4$")
# The picture route caches a watermarked or turned render of a picture in the
# vault beside its original, as ``{stem}{suffix}{ext}``. A cached render is
# valid by mtime alone, so a cache takes a new name whenever what its renders
# hold changes, and none written by an earlier version is served.
# "_watermarked" renders could be unmarked (#3047); "_watermarked-v2" and
# "_oriented" ones could keep an orientation in their XMP or EXIF text, or
# drop the EXIF (#3023, #3117). "_watermarked-v3" to "_watermarked-v5" ones
# could show the colour hidden under a clear pixel ("-v4" and "-v5" are the
# names the 16-bit grey fix in #3924 and the CMYK fix in #4252 write).
WATERMARK_CACHE_SUFFIX = "_watermarked-v6"
ORIENTED_CACHE_SUFFIX = "_oriented-v2"
#: Every suffix a cached render has been written under. Only the first two are
#: served; renders under the others stay on disk from earlier versions.
RENDER_CACHE_SUFFIXES = (
    WATERMARK_CACHE_SUFFIX,
    ORIENTED_CACHE_SUFFIX,
    "_watermarked-v5",
    "_watermarked-v4",
    "_watermarked-v3",
    "_watermarked-v2",
    "_watermarked",
    "_oriented",
)


class _PngStreamSkippingLargeText(PngImagePlugin.PngStream):
    """Pillow's PNG chunk reader, but it skips a compressed text chunk whose
    text is over ``PngImagePlugin.MAX_TEXT_CHUNK`` instead of failing.

    Pillow refuses the whole picture over such a chunk, such as a large
    workflow a generation tool wrote as ``zTXt`` or ``iTXt``, so every reader
    here refused a valid picture. Pillow still stops decompressing at the
    limit, so its guard against decompression bombs holds. Only that chunk's
    text is missing from ``info``. Pillow's own way to skip it,
    ``ImageFile.LOAD_TRUNCATED_IMAGES``, also accepts truncated pixel data in
    the whole process.
    """

    def chunk_zTXt(self, pos: int, length: int) -> bytes:
        return self._skip_text_over_limit("zTXt", super().chunk_zTXt, pos, length)

    def chunk_iTXt(self, pos: int, length: int) -> bytes:
        return self._skip_text_over_limit("iTXt", super().chunk_iTXt, pos, length)

    def _skip_text_over_limit(
        self,
        chunk_type: str,
        read_chunk: Callable[[int, int], bytes],
        pos: int,
        length: int,
    ) -> bytes:
        try:
            return read_chunk(pos, length)
        except ValueError as exc:
            if "MAX_TEXT_CHUNK" not in str(exc):
                raise
        # Read again: the CRC check that follows needs the chunk's bytes.
        self.fp.seek(pos)
        data = ImageFile._safe_read(self.fp, length)
        keyword = data[:80].split(b"\0", 1)[0].decode("latin-1")
        name = getattr(self.fp, "name", None)
        # A picture read from memory is read again from its file, which names it.
        logger.log(
            logging.WARNING if name else logging.DEBUG,
            "Skipped the %s text chunk %r of %s: its text is over Pillow's "
            "limit of %d bytes once decompressed",
            chunk_type,
            keyword,
            name or "a PNG read from memory",
            PngImagePlugin.MAX_TEXT_CHUNK,
        )
        return data


# Every Pillow open of a PNG in this process reads its chunks through this.
PngImagePlugin.PngStream = _PngStreamSkippingLargeText

#: IFD0 tags whose value is where a sub-IFD starts in the file.
_SUB_IFD_POINTERS = frozenset({ExifTags.IFD.Exif, ExifTags.IFD.GPSInfo})


@dataclass(frozen=True)
class _OpenedFile:
    """A file the caller opened, as a cache key: the same file, unchanged,
    whichever handle reads it."""

    identity: tuple
    handle: BinaryIO = field(compare=False, repr=False)

    @classmethod
    def of(cls, handle: BinaryIO) -> "_OpenedFile":
        stat = os.fstat(handle.fileno())
        return cls((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns), handle)


class ImageUtils:
    """Utility methods for image loading, thumbnails, metadata, and picture creation."""

    @staticmethod
    def _coerce_metadata_value(value):
        """Coerce a raw metadata value to a JSON-serialisable Python type."""
        # Best-effort coercion: when a numeric/bytes value cannot be converted the
        # str()/repr() fallback below IS the JSON-serialisable result, not an error
        # path (these swallows are allowlisted in the except-hygiene guardrail).
        if IFDRational is not None and isinstance(value, IFDRational):
            try:
                return float(value)
            except Exception:
                return str(value)
        if isinstance(value, Fraction):
            try:
                return float(value)
            except Exception:
                return str(value)
        if hasattr(value, "numerator") and hasattr(value, "denominator"):
            try:
                return float(value)
            except Exception:
                return str(value)
        if isinstance(value, bytes):
            try:
                return value.decode("utf-8", errors="replace")
            except Exception:
                return repr(value)
        if isinstance(value, (list, tuple)):
            return [ImageUtils._coerce_metadata_value(v) for v in value]
        if isinstance(value, dict):
            return {
                str(k): ImageUtils._coerce_metadata_value(v) for k, v in value.items()
            }
        if isinstance(value, datetime):
            return value.isoformat()
        return value

    @staticmethod
    def extract_embedded_metadata(
        file_path: str, handle: Optional[BinaryIO] = None
    ) -> dict:
        """Extract embedded EXIF and PNG metadata from an image file.

        A video answers with the graphs its container's tags carry instead, as
        ``{"comfyui": {"prompt": ..., "workflow": ...}}``. A WebP saved by
        ComfyUI carries the same block beside its EXIF, read from the tags
        ComfyUI writes its graphs into.

        Results are cached in memory keyed by (file_path, mtime) so repeated
        calls for the same unchanged file (e.g. on every overlay open) are free.

        With *handle*, the file the caller opened is read, never the path. It
        is cached by the file itself, and never answers a read by path.
        """
        if handle is not None:
            return ImageUtils._extract_embedded_metadata_cached(
                file_path, None, _OpenedFile.of(handle)
            )
        if not file_path or not os.path.exists(file_path):
            return {}
        try:
            mtime = os.stat(file_path).st_mtime
        except OSError:
            return {}
        return ImageUtils._extract_embedded_metadata_cached(file_path, mtime)

    @staticmethod
    @functools.lru_cache(maxsize=512)
    def _extract_embedded_metadata_cached(
        file_path: str, mtime: Optional[float], opened: Optional[_OpenedFile] = None
    ) -> dict:
        handle = opened and opened.handle
        # Pillow cannot open a video; its tags are read off the container. Only
        # the two ComfyUI writes are kept, in a block of their own: a tag is
        # named by whoever wrote the file, and one called `png` or `exif` would
        # otherwise stand where this dict's own sections do.
        if VideoUtils.is_video_file(file_path):
            tags = VideoUtils.extract_embedded_metadata(file_path, handle)
            graphs = {key: tags[key] for key in ("prompt", "workflow") if key in tags}
            return {"comfyui": graphs} if graphs else {}
        metadata = {}
        try:
            if handle is None:
                require_regular_file(file_path)
            with Image.open(handle or file_path) as img:
                info = img.info or {}
                png_text = {}
                for key, value in info.items():
                    if key == "exif":
                        continue
                    png_text[str(key)] = ImageUtils._coerce_metadata_value(value)
                if png_text:
                    metadata["png"] = png_text

                try:
                    exif_data = img.getexif()
                    if exif_data:
                        exif_map = {}
                        for tag_id, value in exif_data.items():
                            # The Exif and GPS sub-IFD pointers are byte offsets
                            # into the file, not data (#4125).
                            if tag_id in _SUB_IFD_POINTERS:
                                continue
                            tag_name = ExifTags.TAGS.get(tag_id, str(tag_id))
                            exif_map[str(tag_name)] = ImageUtils._coerce_metadata_value(
                                value
                            )
                        comment = ImageUtils._user_comment(exif_data)
                        if comment is not None:
                            exif_map["UserComment"] = comment
                        if exif_map:
                            metadata["exif"] = exif_map
                        graphs = ImageUtils._comfyui_exif_graphs(exif_data)
                        if graphs:
                            metadata["comfyui"] = graphs
                except Exception as exc:
                    logger.debug("Failed to extract EXIF tags from image: %s", exc)
        except Exception as exc:
            logger.warning("Failed to extract embedded metadata: %s", exc)
        return metadata

    @staticmethod
    def _user_comment(exif_data) -> Optional[str]:
        """The EXIF ``UserComment``, decoded, or ``None`` if there is none.

        It lives in the Exif sub-IFD, which ``getexif()`` does not walk, and it
        is where A1111 and its forks put a JPEG's or WebP's generation data
        (``services/a1111_recipe.py``). The value carries its own 8-byte
        encoding tag, so ``piexif`` decodes it rather than the bytes fallback in
        :meth:`_coerce_metadata_value`, which would garble the UTF-16 one.
        """
        try:
            raw = exif_data.get_ifd(ExifTags.IFD.Exif).get(ExifTags.Base.UserComment)
        except Exception as exc:
            logger.debug("Failed to read the EXIF sub-IFD: %s", exc)
            return None
        if isinstance(raw, str) or raw is None:
            return raw
        try:
            return piexif.helper.UserComment.load(raw)
        except Exception as exc:
            # A comment with no encoding tag, or one piexif does not know.
            logger.debug("Failed to decode the EXIF UserComment: %s", exc)
            return None

    @staticmethod
    def camera_details(file_path: str, handle: Optional[BinaryIO] = None) -> dict:
        """The camera, exposure and GPS position a photo's EXIF records.

        Read from the file each time it changes, so a picture imported before
        this existed shows them too. The keys are ``make``, ``model``, ``lens``,
        ``exposure_time`` (seconds), ``f_number``, ``iso``, ``focal_length``
        (mm), ``latitude`` and ``longitude`` (signed degrees); a value the file
        does not hold, or holds in a form that does not make sense, is left
        out. A video, a file with no EXIF or one whose EXIF cannot be read
        answers ``{}``. Cached, and *handle* read, as in
        :meth:`extract_embedded_metadata`.
        """
        if not file_path or VideoUtils.is_video_file(file_path):
            return {}
        if handle is not None:
            return ImageUtils._camera_details_cached(
                file_path, None, _OpenedFile.of(handle)
            )
        try:
            mtime = os.stat(file_path).st_mtime
        except OSError as exc:
            logger.debug("No camera details for %s: %s", file_path, exc)
            return {}
        return ImageUtils._camera_details_cached(file_path, mtime)

    @staticmethod
    @functools.lru_cache(maxsize=512)
    def _camera_details_cached(
        file_path: str, mtime: Optional[float], opened: Optional[_OpenedFile] = None
    ) -> dict:
        handle = opened and opened.handle
        try:
            if handle is None:
                require_regular_file(file_path)
            with Image.open(handle or file_path) as img:
                exif = img.getexif()
                base = dict(exif)
                sub = dict(exif.get_ifd(ExifTags.IFD.Exif))
                gps = dict(exif.get_ifd(ExifTags.IFD.GPSInfo))
        except Exception as exc:
            logger.warning("Failed to read the EXIF of %s: %s", file_path, exc)
            return {}

        def shot(tag):
            # The Exif sub-IFD holds these, but a TIFF may keep them in IFD0.
            value = sub.get(tag)
            return base.get(tag) if value is None else value

        details = {}
        for key, raw in (
            ("make", base.get(ExifTags.Base.Make)),
            ("model", base.get(ExifTags.Base.Model)),
            ("lens", shot(ExifTags.Base.LensModel)),
        ):
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            text = raw.replace("\x00", "").strip() if isinstance(raw, str) else ""
            # ComfyUI's Save WebP keeps its graphs in Make and Model.
            if text and not ImageUtils._comfyui_exif_graphs({key: text}):
                details[key] = text
        for key, tag in (
            ("exposure_time", ExifTags.Base.ExposureTime),
            ("f_number", ExifTags.Base.FNumber),
            ("iso", ExifTags.Base.ISOSpeedRatings),
            ("focal_length", ExifTags.Base.FocalLength),
        ):
            raw = shot(tag)
            if isinstance(raw, (tuple, list)):  # ISO may come as a list
                raw = raw[0] if raw else None
            number = ImageUtils._exif_number(raw)
            if number is not None and number > 0:
                details[key] = int(number) if key == "iso" else number
        position = ImageUtils._gps_position(gps)
        if position is not None:
            details["latitude"], details["longitude"] = position
        return details

    @staticmethod
    def _exif_number(raw) -> Optional[float]:
        """An EXIF number or rational as a finite float, else ``None``."""
        try:
            number = float(raw)
        except (TypeError, ValueError, ZeroDivisionError):
            return None
        return number if math.isfinite(number) else None

    @staticmethod
    def _gps_position(gps: dict) -> Optional[tuple[float, float]]:
        """The signed latitude and longitude of a GPS IFD, or ``None``.

        Each is three rationals (degrees, minutes, seconds) plus a ``N``/``S``
        or ``E``/``W`` reference. A missing part, a bad reference or a value
        off the globe gives ``None``, so a broken tag never shows a place.
        """
        position = []
        for value_tag, ref_tag, positive, negative, limit in (
            (ExifTags.GPS.GPSLatitude, ExifTags.GPS.GPSLatitudeRef, "N", "S", 90),
            (ExifTags.GPS.GPSLongitude, ExifTags.GPS.GPSLongitudeRef, "E", "W", 180),
        ):
            raw, ref = gps.get(value_tag), gps.get(ref_tag)
            if isinstance(ref, bytes):
                ref = ref.decode("ascii", errors="replace")
            ref = (
                ref.replace("\x00", "").strip().upper() if isinstance(ref, str) else ""
            )
            if ref not in (positive, negative):
                return None
            if not isinstance(raw, (tuple, list)) or len(raw) != 3:
                return None
            parts = [ImageUtils._exif_number(part) for part in raw]
            if any(part is None or part < 0 for part in parts):
                return None
            degrees = parts[0] + parts[1] / 60 + parts[2] / 3600
            if degrees > limit:
                return None
            position.append(-degrees if ref == negative else degrees)
        return position[0], position[1]

    @staticmethod
    def _comfyui_exif_graphs(exif_data) -> dict:
        """The graphs ComfyUI wrote into a WebP's EXIF, as their JSON text.

        A WebP has no text chunks, so ComfyUI's Save WebP writes each graph as
        ``"<key>:<json>"`` into a string tag of the main IFD: the API prompt
        into Model (0x0110), the editor workflow into Make (0x010F). Returned
        as ``{"prompt": ..., "workflow": ...}``, the block a video's graphs
        use, so every reader that finds them there finds these too.
        """
        graphs = {}
        for value in exif_data.values():
            if not isinstance(value, str):
                continue
            key, colon, text = value.partition(":")
            if colon and key in ("prompt", "workflow") and key not in graphs:
                graphs[key] = text
        return graphs

    @staticmethod
    def frame_count(file_path: str, handle: Optional[BinaryIO] = None) -> Optional[int]:
        """Number of frames in a video or image file, or ``None`` if unreadable.

        A still image is 1; an animated GIF, WebP or APNG is its frame count.
        A video's is the container's own figure, which some codecs estimate.
        Cached, and *handle* read, as in :meth:`extract_embedded_metadata`.
        """
        info = ImageUtils._frame_info(file_path, handle)
        return info[0] if info else None

    @staticmethod
    def video_duration(
        file_path: str, handle: Optional[BinaryIO] = None
    ) -> Optional[float]:
        """A video's length in seconds, or ``None`` for anything else.

        Its frame count over its frame rate, as ``VideoUtils.describe`` and
        the storyboard (``VideoUtils.extract_storyboard_frames``) measure it,
        so the lightbox seeks a tile to the moment the tile was taken at.
        ``None`` when the file is not a video, cannot be read, or reports no
        frame rate. Cached with :meth:`frame_count`.
        """
        info = ImageUtils._frame_info(file_path, handle)
        return info[1] if info else None

    @staticmethod
    def _frame_info(
        file_path: str, handle: Optional[BinaryIO]
    ) -> Optional[tuple[int, Optional[float]]]:
        if handle is not None:
            return ImageUtils._frame_info_cached(
                file_path, None, _OpenedFile.of(handle)
            )
        if not file_path or not os.path.exists(file_path):
            return None
        try:
            mtime = os.stat(file_path).st_mtime
        except OSError as exc:
            logger.warning("Failed to stat %s for its frame count: %s", file_path, exc)
            return None
        return ImageUtils._frame_info_cached(file_path, mtime)

    @staticmethod
    @functools.lru_cache(maxsize=512)
    def _frame_info_cached(
        file_path: str, mtime: Optional[float], opened: Optional[_OpenedFile] = None
    ) -> Optional[tuple[int, Optional[float]]]:
        """``(frame count, video length in seconds or None)``, or ``None``."""
        handle = opened and opened.handle
        duration = None
        try:
            if VideoUtils.is_video_file(file_path):
                cap = cv2.VideoCapture(*VideoUtils.capture_source(file_path, handle))
                try:
                    count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                    fps = cap.get(cv2.CAP_PROP_FPS)
                finally:
                    cap.release()
                if count > 0 and fps > 0:
                    duration = count / fps
            else:
                if handle is None:
                    require_regular_file(file_path)
                with Image.open(handle or file_path) as img:
                    count = int(getattr(img, "n_frames", 1))
        except Exception as exc:
            logger.warning("Failed to count frames in %s: %s", file_path, exc)
            return None
        return (count, duration) if count > 0 else None

    @staticmethod
    def resolve_picture_path(
        image_root: Optional[str], file_path: Optional[str]
    ) -> Optional[str]:
        """
        Resolve a stored picture path to an absolute file path.

        If file_path is already absolute it is returned unchanged.
        If file_path is relative it is joined with image_root.
        """
        if not file_path:
            return None
        if os.path.isabs(file_path):
            return file_path
        if not image_root:
            return file_path
        return os.path.join(image_root, file_path)

    @staticmethod
    def require_readable(file_path: str) -> None:
        """Read the first byte of *file_path*; raise `OSError` if that fails.

        For a caller whose decoder returned nothing without saying why: it tells
        a file whose bytes cannot be read from one that reads but does not
        decode.
        """
        require_regular_file(file_path)
        with open(file_path, "rb") as handle:
            handle.read(1)

    @staticmethod
    def _hashed_thumbnail_name(file_path: str) -> str:
        return ImageUtils._hashed_name(file_path, f"_thumb{THUMBNAIL_EXTENSION}")

    @staticmethod
    def _hashed_name(file_path: str, suffix: str) -> str:
        path_hash = hashlib.sha256(file_path.encode()).hexdigest()[:16]
        stem = os.path.splitext(os.path.basename(file_path))[0]
        return f"{stem}_{path_hash}{suffix}"

    @staticmethod
    def derived_media_path(
        image_root: Optional[str], file_path: Optional[str], kind: str
    ) -> Optional[str]:
        """Where the *kind* file derived from *file_path* is cached, or ``None``.

        Named like the thumbnail (:meth:`get_thumbnail_path`) with the kind's
        suffix from ``DERIVED_MEDIA_KINDS``, so it is keyed on the STORED path
        too and has to be carried when a picture moves
        (:meth:`carry_derived_media`). ``None`` without a library root: the
        caller then works in memory and caches nothing.
        """
        if not file_path or not image_root:
            return None
        suffix, folder = DERIVED_MEDIA_KINDS[kind]
        return os.path.join(
            image_root, folder, ImageUtils._hashed_name(file_path, suffix)
        )

    @staticmethod
    def _retired_derived_media_paths(
        image_root: Optional[str], file_path: Optional[str]
    ) -> list[str]:
        """Where *file_path*'s derived files under retired names would be."""
        if not file_path or not image_root:
            return []
        return [
            os.path.join(image_root, folder, ImageUtils._hashed_name(file_path, suffix))
            for suffix, folder in RETIRED_DERIVED_MEDIA
        ]

    @staticmethod
    def _remove_retired_derived_media(
        image_root: Optional[str], file_path: Optional[str]
    ) -> None:
        """Delete *file_path*'s derived files under retired names, if any.

        A failure is logged, not raised: no version reads the file, so it is
        only left on disk.
        """
        for path in ImageUtils._retired_derived_media_paths(image_root, file_path):
            try:
                os.remove(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                logger.warning(
                    "Could not delete %s, a derived file under a retired name: %s",
                    path,
                    exc,
                )

    @staticmethod
    def video_copy_path(image_root: str, picture_id: int) -> str:
        """Where picture *picture_id*'s playable copy lives (``VIDEO_COPY_DIR``)."""
        return os.path.join(image_root, VIDEO_COPY_DIR, f"{picture_id}.mp4")

    @staticmethod
    def remove_video_copy(image_root: str, picture_id: int) -> int:
        """Delete a picture's playable copy; its size in bytes, 0 if none.

        A failure is logged, not raised: the copy is only a cache, and the
        start-up sweep removes a copy file that has no row.
        """
        path = ImageUtils.video_copy_path(image_root, picture_id)
        try:
            size = os.path.getsize(path)
            os.remove(path)
            return size
        except FileNotFoundError:
            return 0
        except OSError as exc:
            logger.warning("Failed to delete the video copy %s: %s", path, exc)
            return 0

    @staticmethod
    def carry_derived_media(
        image_root: Optional[str], old_stored: str, new_stored: str
    ) -> None:
        """Rename every derived file of a moved picture to its new path's name.

        Best effort, per kind: a file that is not there is skipped and a rename
        that fails is logged, because a derived file is regenerated on demand
        and nothing sweeps one stranded at the old name.
        """
        ImageUtils._remove_retired_derived_media(image_root, old_stored)
        for kind in DERIVED_MEDIA_KINDS:
            old = ImageUtils.derived_media_path(image_root, old_stored, kind)
            new = ImageUtils.derived_media_path(image_root, new_stored, kind)
            if not old or not new or old == new or not os.path.isfile(old):
                continue
            try:
                os.makedirs(os.path.dirname(new), exist_ok=True)
                os.replace(old, new)
            except OSError as exc:
                logger.warning(
                    "Could not carry the %s %s -> %s (%s); it will be made again "
                    "and %s may be left behind.",
                    kind,
                    old,
                    new,
                    exc,
                    old,
                )

    @staticmethod
    def carry_thumbnail(
        image_root: Optional[str],
        old_stored: str,
        new_stored: str,
        is_picture: Optional[Callable[[str], bool]] = None,
    ) -> bool:
        """Move a moved picture's thumbnail and derived files to its new name.

        **Both arguments are the STORED form of the path, never the absolute
        one**, because every cached file's name is a hash of exactly that
        string: a library picture is keyed by its root-relative path and a
        reference-folder picture by its absolute one, and handing over the
        other form looks for a name nobody wrote and strands the bitmap at the
        old name, where nothing ever collects it. ``find_thumbnail`` also
        brings a pre-#1164 sibling bitmap home before the rename.

        The renders the picture route cached beside the old path are deleted
        when the caller passes *is_picture*, so a different file given the old
        name later is never served one. A file at a render's name may itself be
        a picture, the moved one or another moved there, so *is_picture* must
        answer ``True`` for every stored path a picture holds once the move is
        made, *new_stored* included, and for a file that holds a picture's
        bytes (``layout_move_service.pictures_at_renders`` answers both).
        Without it the renders stay: a caller whose old path can have none
        passes nothing.

        Returns:
            ``True`` when the new path now has the thumbnail, so the caller can
            keep the stored dimensions; ``False`` when there was nothing to
            carry or the rename failed, and the thumbnail is regenerated.
        """
        ImageUtils.carry_derived_media(image_root, old_stored, new_stored)
        if is_picture is not None:
            ImageUtils.remove_renders(image_root, old_stored, keep=is_picture)
        old_thumb = ImageUtils.find_thumbnail(image_root, old_stored)
        new_thumb = ImageUtils.get_thumbnail_path(image_root, new_stored)
        if not old_thumb or not new_thumb:
            return False
        if old_thumb == new_thumb:
            return os.path.exists(new_thumb)
        try:
            os.makedirs(os.path.dirname(new_thumb), exist_ok=True)
            os.replace(old_thumb, new_thumb)
            return True
        except OSError as exc:
            logger.warning(
                "Could not carry the thumbnail %s -> %s (%s); it will be "
                "regenerated and %s may be left behind.",
                old_thumb,
                new_thumb,
                exc,
                old_thumb,
            )
            return False

    @staticmethod
    def get_thumbnail_path(
        image_root: Optional[str], file_path: Optional[str]
    ) -> Optional[str]:
        """Return where the thumbnail for *file_path* belongs.

        ``image_root/.pixlstash-thumbnails/<stem>_<sha256(file_path)[:16]>_thumb.webp``
        for every picture. *file_path* is ``Picture.file_path`` in its STORED
        form - relative for a library picture, absolute for a reference-folder
        one - because the hash is of that string; the two forms of one file
        would hash to two names. The key is the path, so a followed move has to
        carry the bitmap (``_carry_thumbnail`` in the scan task and the move
        engine), which it did before this folder existed too.

        A bitmap written before 1.11.1 may still sit at one of
        :meth:`legacy_thumbnail_paths`; :meth:`find_thumbnail` looks there and
        brings it home. Callers that only READ should use that.
        """
        if not file_path:
            return None
        if not image_root:
            # No root to put the folder under (tests, some tools): the old
            # sibling rule is the only answer that names a real place.
            base, _ = os.path.splitext(file_path)
            return f"{base}_thumb{THUMBNAIL_EXTENSION}"
        return os.path.join(
            image_root, THUMBNAIL_DIR_NAME, ImageUtils._hashed_thumbnail_name(file_path)
        )

    @staticmethod
    def legacy_thumbnail_paths(
        image_root: Optional[str], file_path: Optional[str]
    ) -> list[str]:
        """Where the thumbnail for *file_path* was written before #1164.

        A managed picture's sat beside it as ``<stem>_thumb.webp``; a
        reference-folder picture's sat under ``image_root/.ref_thumbs/`` with the
        same hashed name the new folder uses. Order matters to nobody: at most
        one of them ever existed for a given picture.
        """
        if not file_path or not image_root:
            return []
        if os.path.isabs(file_path):
            return [
                os.path.join(
                    image_root,
                    _LEGACY_REF_THUMB_DIR,
                    ImageUtils._hashed_thumbnail_name(file_path),
                )
            ]
        # Normalised and contained: a row climbing out with `..` (a restored
        # archive's, say) never had a sibling thumbnail in the library, and the
        # deletes and moves that follow this path must act on the path checked.
        resolved = os.path.normpath(
            ImageUtils.resolve_picture_path(image_root, file_path)
        )
        if not lexically_within(resolved, (image_root,)):
            return []
        base, _ = os.path.splitext(resolved)
        return [f"{base}_thumb{THUMBNAIL_EXTENSION}"]

    @staticmethod
    def find_thumbnail(
        image_root: Optional[str], file_path: Optional[str]
    ) -> Optional[str]:
        """Return the path of the existing thumbnail for *file_path*, or ``None``.

        Looks at :meth:`get_thumbnail_path` first. A bitmap still at a legacy
        location is MOVED home and the new path returned, so the library
        migrates itself one picture at a time as thumbnails are read, and no
        thumbnail is ever re-rendered for having moved house. A
        move that fails is logged and the legacy path is served from where it
        is; the next read tries again.
        """
        thumb_path = ImageUtils.get_thumbnail_path(image_root, file_path)
        if not thumb_path:
            return None
        if os.path.isfile(thumb_path):
            return thumb_path
        for legacy in ImageUtils.legacy_thumbnail_paths(image_root, file_path):
            if legacy == thumb_path or not os.path.isfile(legacy):
                continue
            try:
                os.makedirs(os.path.dirname(thumb_path), exist_ok=True)
                os.replace(legacy, thumb_path)
                return thumb_path
            except OSError as exc:
                logger.warning(
                    "Could not move thumbnail %s into %s (%s); serving it from "
                    "where it is.",
                    legacy,
                    THUMBNAIL_DIR_NAME,
                    exc,
                )
                return legacy
        return None

    @staticmethod
    def render_cache_path(
        image_root: Optional[str], file_path: Optional[str], suffix: str
    ) -> Optional[str]:
        """Where the picture route caches a *suffix* render of *file_path*.

        ``{stem}{suffix}{ext}`` beside a picture in the library's own folder.
        ``None`` for a reference-folder picture, whose stored path is absolute:
        nothing is cached beside it, so a file there with a render's name is
        the owner's own. ``None`` too for a stored path that leaves
        *image_root*.
        """
        if not image_root or not file_path or os.path.isabs(file_path):
            return None
        # Normalised and contained like the legacy thumbnail: a row climbing out
        # with `..` never had a render cached in the library.
        resolved = os.path.normpath(os.path.join(image_root, file_path))
        if not lexically_within(resolved, (image_root,)):
            return None
        stem, ext = os.path.splitext(resolved)
        return f"{stem}{suffix}{ext}"

    @staticmethod
    def cached_renders(
        image_root: Optional[str], file_path: Optional[str]
    ) -> list[tuple[str, str]]:
        """The renders the picture route cached for *file_path* that are on disk.

        Each is ``(stored, path)``: the name in *file_path*'s stored form, which
        is what a picture row at that name holds, and where the file is. One the
        disk gives no answer about counts as there.
        """
        if not file_path:
            return []
        stem, ext = os.path.splitext(file_path)
        found = []
        for suffix in (WATERMARK_CACHE_SUFFIX, ORIENTED_CACHE_SUFFIX):
            path = ImageUtils.render_cache_path(image_root, file_path, suffix)
            if path and may_be_file(path):
                found.append((f"{stem}{suffix}{ext}", path))
        return found

    @staticmethod
    def remove_thumbnail(
        image_root: Optional[str],
        file_path: Optional[str],
        keep: Optional[Callable[[str], bool]] = None,
        sibling: bool = True,
    ) -> int:
        """Delete the thumbnail for *file_path* wherever it is; count removed.

        Its derived files (``DERIVED_MEDIA_KINDS``) go with it, and so do the
        renders the picture route cached beside a picture in the vault. Both
        the current home and every legacy location, so deleting a picture
        indexed before #1164 does not leave its bitmap behind in the owner's
        folder. A render, or the legacy thumbnail beside a library picture,
        stays when *keep* answers ``True`` for its stored path: the owner may
        have renamed a picture to that name.

        With *sibling* ``False`` the legacy ``<stem>_thumb.webp`` beside a
        library picture stays. A scan passes that: it only knows the picture's
        file has gone, and a file at that name in the owner's folder may be
        another tool's. Delete forever removes it, because the owner asked for
        the picture to go. Failures are logged, not raised: the picture is
        already gone and a stray bitmap is the lesser problem.
        """
        removed = 0
        candidates = [ImageUtils.get_thumbnail_path(image_root, file_path)]
        legacy = ImageUtils.legacy_thumbnail_paths(image_root, file_path)
        if legacy and not os.path.isabs(file_path):
            stem, _ = os.path.splitext(file_path)
            if not sibling or (
                keep is not None and keep(f"{stem}_thumb{THUMBNAIL_EXTENSION}")
            ):
                legacy = []
        candidates += legacy
        candidates += [
            ImageUtils.derived_media_path(image_root, file_path, kind)
            for kind in DERIVED_MEDIA_KINDS
        ]
        candidates += ImageUtils._retired_derived_media_paths(image_root, file_path)
        for path in dict.fromkeys(p for p in candidates if p):
            if not os.path.isfile(path):
                continue
            try:
                os.remove(path)
                removed += 1
            except OSError as exc:
                logger.warning("Failed to delete thumbnail %s: %s", path, exc)
        return removed + ImageUtils.remove_renders(image_root, file_path, keep)

    @staticmethod
    def remove_renders(
        image_root: Optional[str],
        file_path: Optional[str],
        keep: Optional[Callable[[str], bool]] = None,
    ) -> int:
        """Delete the renders the picture route cached for *file_path*; count removed.

        A render whose stored path *keep* answers ``True`` for is left alone.
        Failures are logged, not raised, as :meth:`remove_thumbnail` does.
        """
        removed = 0
        for stored, path in ImageUtils.cached_renders(image_root, file_path):
            if keep is not None and keep(stored):
                continue
            try:
                os.remove(path)
                removed += 1
            except OSError as exc:
                logger.warning("Failed to delete cached render %s: %s", path, exc)
        return removed

    @staticmethod
    def write_thumbnail_bytes(
        image_root: Optional[str], file_path: Optional[str], thumbnail: bytes
    ) -> Optional[str]:
        """Write thumbnail bytes to disk and return the path, or None on failure.

        The write is atomic: bytes are written to a temp file in the same
        directory and then ``os.replace``d onto the final path. This matters
        because background tasks (e.g. face extraction) overwrite an existing
        thumbnail while the web server may be serving it via ``FileResponse``.
        An in-place ``open(..., "wb")`` truncates first, so a concurrent reader
        can observe a 0-byte or partial file and cache a broken image. A rename
        is atomic on the same filesystem, so readers always see either the old
        or the new complete thumbnail, never a partial one.
        """
        if not thumbnail:
            return None
        thumb_path = ImageUtils.get_thumbnail_path(image_root, file_path)
        return ImageUtils._write_atomic(thumb_path, thumbnail)

    @staticmethod
    def write_derived_media_bytes(
        image_root: Optional[str], file_path: Optional[str], kind: str, data: bytes
    ) -> Optional[str]:
        """Write a derived file atomically and return its path, or None."""
        if not data:
            return None
        path = ImageUtils.derived_media_path(image_root, file_path, kind)
        return ImageUtils._write_atomic(path, data)

    @staticmethod
    def _write_atomic(path: Optional[str], data: bytes) -> Optional[str]:
        """Write *data* to *path* through a temp file and ``os.replace``.

        Returns the path, or ``None`` (logged) when the write failed.
        """
        if not path:
            return None
        directory = os.path.dirname(path)
        tmp_path = None
        try:
            os.makedirs(directory, exist_ok=True)
            # delete=False so we can os.replace it; same dir guarantees the
            # rename stays on one filesystem (a cross-device rename is not
            # atomic and would raise).
            with tempfile.NamedTemporaryFile(
                dir=directory,
                prefix=".thumb-",
                suffix=os.path.splitext(path)[1],
                delete=False,
            ) as handle:
                tmp_path = handle.name
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            replace_file(tmp_path, path)
            return path
        except Exception as exc:
            logger.warning("Failed to write %s: %s", path, exc)
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError as rm_err:
                    logger.warning(
                        "Failed to remove temp file %s: %s", tmp_path, rm_err
                    )
            return None

    @staticmethod
    def load_image_or_video_bgr(file_path: str) -> Optional[np.ndarray]:
        """Load an image or the first video frame as a BGR numpy array."""
        if not file_path or not os.path.exists(file_path):
            return None
        if VideoUtils.is_video_file(file_path):
            return VideoUtils.read_first_video_frame_bgr(file_path)

        try:
            # Opening reads only the header, where Pillow refuses a picture
            # past its pixel limit. OpenCV's own limit is far higher.
            # OpenCV reads a CMYK picture with no colour management, and it
            # drops alpha but keeps the colour hidden under it, so those two
            # go through Pillow.
            with Image.open(file_path) as pil_img:
                if pil_img.mode != "CMYK" and not pil_img.has_transparency_data:
                    img = cv2.imread(file_path)
                    if img is not None:
                        return img
                rgb = np.array(opaque_rgb(exif_transposed(pil_img), source=file_path))
                return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        except Image.DecompressionBombError as exc:
            logger.warning("Could not load image %s: %s", file_path, exc)
            return None
        except Exception as exc:
            logger.debug(
                "Could not load image %s via PIL fallback (%s); returning None.",
                file_path,
                exc,
            )
            return None

    @staticmethod
    def _encode_thumbnail(pil_img: Image.Image) -> Optional[bytes]:
        """Encode a PIL image as a WebP thumbnail and return the bytes."""
        buf = BytesIO()
        try:
            pil_img.save(
                buf,
                format=THUMBNAIL_FORMAT,
                quality=THUMBNAIL_QUALITY,
                method=THUMBNAIL_WEBP_METHOD,
            )
        except Exception as exc:
            logger.error("Error encoding thumbnail bytes: %s", exc)
            return None
        return buf.getvalue()

    @staticmethod
    def clamp_bbox(bbox, width, height):
        """
        Clamp a bounding box [x_min, y_min, x_max, y_max] to image bounds.

        Returns a new list [x_min, y_min, x_max, y_max] or None if invalid.
        """
        if not bbox or len(bbox) != 4:
            return None
        x_min, y_min, x_max, y_max = [int(round(v)) for v in bbox]
        x_min = max(0, min(x_min, width - 1))
        y_min = max(0, min(y_min, height - 1))
        x_max = max(x_min + 1, min(x_max, width))
        y_max = max(y_min + 1, min(y_max, height))
        if x_max <= x_min or y_max <= y_min:
            return None
        return [x_min, y_min, x_max, y_max]

    @staticmethod
    def extract_created_at_from_metadata(
        image_bytes: bytes, fallback_file_path: str = None
    ) -> Optional[datetime]:
        """
        Try to extract the creation datetime from EXIF (for images), or from file
        metadata (for videos / filesystem).

        Returns a timezone-aware datetime in UTC, or None if not found.
        """
        try:
            with Image.open(BytesIO(image_bytes)) as img:
                exif_data = img.info.get("exif")
                if exif_data and piexif:
                    exif_dict = piexif.load(exif_data)
                    date_str = None
                    for tag in ("DateTimeOriginal", "DateTime", "DateTimeDigitised"):
                        val = exif_dict["0th"].get(
                            piexif.ImageIFD.__dict__.get(tag)
                        ) or exif_dict["Exif"].get(piexif.ExifIFD.__dict__.get(tag))
                        if val:
                            date_str = val.decode() if isinstance(val, bytes) else val
                            break
                    if date_str:

                        def _read_exif_offset() -> Optional[str]:
                            try:
                                exif_ifd = exif_dict.get("Exif") or {}
                                offset_tag_ids = [
                                    getattr(piexif.ExifIFD, "OffsetTimeOriginal", None),
                                    getattr(piexif.ExifIFD, "OffsetTime", None),
                                    getattr(
                                        piexif.ExifIFD, "OffsetTimeDigitized", None
                                    ),
                                    36880,
                                    36881,
                                    36882,
                                ]
                                for tag_id in offset_tag_ids:
                                    if tag_id is None:
                                        continue
                                    raw_val = exif_ifd.get(tag_id)
                                    if not raw_val:
                                        continue
                                    text = (
                                        raw_val.decode(errors="replace")
                                        if isinstance(raw_val, bytes)
                                        else str(raw_val)
                                    ).strip()
                                    if text:
                                        return text
                            except Exception as exc:
                                logger.debug(
                                    "Could not read EXIF timezone offset (%s).", exc
                                )
                                return None
                            return None

                        try:
                            offset_text = _read_exif_offset()
                            if offset_text:
                                normalized_offset = offset_text.replace(" ", "")
                                dt = datetime.strptime(
                                    f"{date_str} {normalized_offset}",
                                    "%Y:%m:%d %H:%M:%S %z",
                                )
                                return dt.astimezone(timezone.utc)

                            dt = datetime.strptime(date_str, "%Y:%m:%d %H:%M:%S")
                            local_tz = (
                                datetime.now(timezone.utc).astimezone().tzinfo
                                or timezone.utc
                            )
                            return dt.replace(tzinfo=local_tz).astimezone(timezone.utc)
                        except Exception as exc:
                            logger.debug("Failed to parse EXIF datetime: %s", exc)
        except Exception as exc:
            logger.debug("Failed to extract EXIF metadata from image: %s", exc)

        # Try to read creation time from the video container (MP4/MOV mvhd box)
        # before falling back to the filesystem mtime, which reflects the import
        # time rather than the original recording time for uploaded files.
        try:
            video_dt = VideoUtils.extract_created_at_from_bytes(image_bytes)
            if video_dt is not None:
                return video_dt
        except Exception as exc:
            logger.debug("Failed to extract video container creation time: %s", exc)

        if fallback_file_path and os.path.exists(fallback_file_path):
            try:
                ts = os.path.getmtime(fallback_file_path)
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except Exception as exc:
                logger.debug(
                    "Failed to read file mtime for %s: %s", fallback_file_path, exc
                )
        return None

    @staticmethod
    def load_metadata(file_path):
        """
        Efficiently return ``(height, width, channels)`` for an image or video without
        loading full pixel data.
        """
        try:
            require_regular_file(file_path)
            with Image.open(file_path) as img:
                w, h = img.size
                mode = img.mode
                if mode == "RGB":
                    c = 3
                elif mode == "L":
                    c = 1
                else:
                    c = len(img.getbands())
                return (h, w, c)
        except Image.DecompressionBombError as exc:
            logger.error("Failed to read metadata for %s: %s", file_path, exc)
            return None
        except Exception as exc:
            logger.debug("PIL failed to read metadata for %s: %s", file_path, exc)
        try:
            cap = VideoUtils.open_capture(file_path)
            ret, frame = cap.read()
            cap.release()
            if ret and frame is not None:
                h, w = frame.shape[:2]
                c = frame.shape[2] if len(frame.shape) > 2 else 1
                return (h, w, c)
        except Exception as exc:
            logger.debug("cv2 failed to read metadata for %s: %s", file_path, exc)
        logger.error(f"Failed to read metadata for {file_path}")
        return None

    @staticmethod
    def load_image_or_video(file_path, handle: Optional[BinaryIO] = None):
        """Load an image or video (first frame) and return an RGB numpy array.

        With *handle*, the file the caller opened is read, and *file_path* only
        names it in the log.
        """
        try:
            if handle is None:
                require_regular_file(file_path)
            try:
                with Image.open(handle or file_path) as img:
                    img = exif_transposed(img)
                    return np.array(opaque_rgb(img, source=file_path))
            except Image.DecompressionBombError:
                raise
            except Exception as exc:
                logger.debug(
                    "PIL failed to load image %s; trying video: %s", file_path, exc
                )
            frame = VideoUtils.read_first_video_frame_bgr(file_path, handle)
            if frame is not None:
                return cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            raise ValueError("Could not read image or first frame from video.")
        except Exception as e:
            logger.error(f"Failed to load image at {file_path} for quality worker: {e}")
            return None

    @staticmethod
    def load_image_reduced(file_path: str, max_side: int) -> Optional[np.ndarray]:
        """Load an image at reduced resolution, returning an RGB numpy array.

        For JPEG files, PIL's ``draft()`` instructs the JPEG decoder to use DCT
        subsampling (1/2, 1/4, or 1/8 of the original size), which is much
        faster than decoding at full resolution and then resizing - for a 4K
        JPEG targeting 256 px, this decodes roughly 64× fewer pixels.  For PNG,
        WebP, and other formats ``draft()`` is a no-op and a normal decode +
        cv2 resize is performed instead.

        The returned array has its longest side <= ``max_side``.
        """
        try:
            require_regular_file(file_path)
            arr = None
            try:
                with Image.open(file_path) as img:
                    # Must be called before load()/convert(); no-op for non-JPEG.
                    img.draft("RGB", (max_side, max_side))
                    img = exif_transposed(img)
                    arr = np.array(opaque_rgb(img, source=file_path))
            except Image.DecompressionBombError:
                raise
            except Exception as exc:
                logger.debug(
                    "PIL failed to load image %s for reduced load; trying video: %s",
                    file_path,
                    exc,
                )
            if arr is None:
                frame = VideoUtils.read_first_video_frame_bgr(file_path)
                if frame is None:
                    return None
                arr = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            h, w = arr.shape[:2]
            if max(h, w) > max_side:
                scale = max_side / float(max(h, w))
                new_w = max(1, int(round(w * scale)))
                new_h = max(1, int(round(h * scale)))
                arr = cv2.resize(arr, (new_w, new_h), interpolation=cv2.INTER_AREA)
            return arr
        except Exception as exc:
            logger.error("Failed to load image at %s (reduced): %s", file_path, exc)
            return None

    @staticmethod
    def thumbnail_bitmap_size(
        src_w: int,
        src_h: int,
        short_edge: int = THUMBNAIL_SHORT_EDGE,
        long_edge_cap: int = THUMBNAIL_LONG_EDGE_CAP,
    ) -> Optional[tuple]:
        """Return the aspect-ratio-preserving bitmap ``(w, h)`` for a source size.

        The short edge targets ``short_edge`` px; the long edge is capped at
        ``long_edge_cap`` px, so aspect ratios beyond ``long_edge_cap /
        short_edge`` get a short edge below the target (extreme panoramas). The
        bitmap is never upscaled beyond the source (so a source smaller than the
        target keeps its native size). Returns ``None`` for a degenerate size.
        """
        if src_w <= 0 or src_h <= 0:
            return None
        short = min(src_w, src_h)
        long_edge = max(src_w, src_h)
        scale = short_edge / float(short)
        if long_edge * scale > long_edge_cap:
            scale = long_edge_cap / float(long_edge)
        scale = min(scale, 1.0)  # never upscale beyond the source
        out_w = max(1, int(round(src_w * scale)))
        out_h = max(1, int(round(src_h * scale)))
        return out_w, out_h

    @staticmethod
    def render_thumbnail(
        img,
        face_bboxes: Optional[list] = None,
        short_edge: int = THUMBNAIL_SHORT_EDGE,
        long_edge_cap: int = THUMBNAIL_LONG_EDGE_CAP,
    ) -> Optional[tuple]:
        """Render the whole-frame AR bitmap thumbnail and its square-crop rect.

        Generation is MODE-AGNOSTIC: it always produces ONE
        aspect-ratio-preserving bitmap of the entire frame (no crop baked in),
        sized by :meth:`thumbnail_bitmap_size`, plus the face-weighted square-crop
        rectangle *within* that bitmap for clients that render a square cell.

        Accepts either a PIL Image or a numpy array (OpenCV BGR image). A PIL
        JPEG that is not loaded yet is drafted in place (decoded at reduced
        scale), so its ``size`` afterwards is not the file's: read it first.
        ``face_bboxes`` are ``[x1, y1, x2, y2]`` boxes in the SOURCE image's pixel
        space (optional); when omitted the square crop is landscape-centred and
        portrait-top-anchored.

        Returns ``(thumbnail_bytes, bitmap_w, bitmap_h, square_crop)`` where
        ``square_crop`` is ``{"x", "y", "side"}`` in BITMAP pixel space
        (origin top-left, ``side == min(bitmap_w, bitmap_h)``). Returns ``None``
        on failure.
        """
        from pixlstash.utils.image_processing.face_utils import FaceUtils

        try:
            transpose = None
            if isinstance(img, Image.Image):
                pil_img = img
                # The same tag ``ImageOps.exif_transpose`` reads; applied to the
                # small bitmap at the end instead of to the full frame up front.
                if not opens_upright(pil_img.format):
                    transpose = _EXIF_TRANSPOSE.get(
                        readable_exif(pil_img).get(ORIENTATION_TAG, 1)
                    )
            else:
                pil_img = Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))

            # Size from the upright frame, shrink in the stored one: every
            # full-resolution step left before the resize costs ~0.1-0.3 s on a
            # phone photo, a transpose of the thumbnail almost nothing (#2843).
            swap = transpose in _SWAPPING_TRANSPOSES
            raw_w, raw_h = pil_img.size
            src_w, src_h = (raw_h, raw_w) if swap else (raw_w, raw_h)
            dims = ImageUtils.thumbnail_bitmap_size(
                src_w, src_h, short_edge, long_edge_cap
            )
            if dims is None:
                return None
            bmp_w, bmp_h = dims
            raw_target = (bmp_h, bmp_w) if swap else (bmp_w, bmp_h)
            if raw_target != (raw_w, raw_h):
                # An unloaded JPEG decodes at 1/2-1/8 scale, never below
                # _THUMBNAIL_REDUCING_GAP x the target; a no-op for anything
                # else. It changes the caller's ``img.size``, so read it first.
                pil_img.draft(
                    None, tuple(_THUMBNAIL_REDUCING_GAP * s for s in raw_target)
                )
            if pil_img.has_transparency_data:
                # Laid over white after the resize: it premultiplies RGBA, so
                # the colour under a clear pixel cannot bleed into its edge,
                # and the composite then runs on the small bitmap only.
                pil_img = convert_for_display(pil_img, "RGBA")
            else:
                pil_img = eight_bit(pil_img)
                if pil_img.mode not in ("RGB", "L"):
                    pil_img = convert_for_display(pil_img)
            if pil_img.size != raw_target:
                pil_img = pil_img.resize(
                    raw_target,
                    resample=Image.LANCZOS,
                    reducing_gap=_THUMBNAIL_REDUCING_GAP,
                )
            if pil_img.mode == "RGBA":
                pil_img = opaque_rgb(pil_img)
            if transpose is not None:
                pil_img = pil_img.transpose(transpose)

            thumbnail_bytes = ImageUtils._encode_thumbnail(pil_img)
            if thumbnail_bytes is None:
                return None

            # Map source-space face boxes into bitmap space (uniform scale).
            faces_bitmap = None
            if face_bboxes:
                scale = bmp_w / float(src_w) if src_w else 1.0
                faces_bitmap = [
                    [v * scale for v in bbox]
                    for bbox in face_bboxes
                    if bbox and len(bbox) == 4
                ]
            crop_x, crop_y, crop_side = FaceUtils.square_crop_rect(
                bmp_w, bmp_h, faces_bitmap
            )
            crop = {"x": crop_x, "y": crop_y, "side": crop_side}
            return thumbnail_bytes, bmp_w, bmp_h, crop
        except Exception as e:
            logger.error(f"Error rendering thumbnail: {e}")
            return None

    @staticmethod
    def render_storyboard(
        frames: list, tile_height: int = STORYBOARD_TILE_HEIGHT
    ) -> Optional[bytes]:
        """Lay *frames* left to right, each scaled to *tile_height*, as WebP.

        Every frame of a clip shares one size, so the tiles are equal and the
        client can address tile ``i`` as ``i / (count - 1)`` of the sprite's
        width. Returns ``None`` (logged) for no frames or a failed encode.
        """
        if not frames:
            return None
        first = frames[0]
        # WebP holds at most 16383 px a side: a very wide clip gets lower tiles,
        # and one so wide that even 1px tiles overflow gets narrower ones.
        tile_height = max(
            1, min(tile_height, (16383 * first.height) // (first.width * len(frames)))
        )
        tile_w = max(
            1, min(16383 // len(frames), first.width * tile_height // first.height)
        )
        sheet = Image.new("RGB", (tile_w * len(frames), tile_height))
        for i, frame in enumerate(frames):
            tile = frame.convert("RGB").resize(
                (tile_w, tile_height), resample=Image.LANCZOS
            )
            sheet.paste(tile, (i * tile_w, 0))
        return ImageUtils._encode_thumbnail(sheet)

    @staticmethod
    def generate_thumbnail_bytes(
        img,
        face_bboxes: Optional[list] = None,
    ) -> Optional[bytes]:
        """Return only the encoded whole-frame AR bitmap bytes.

        Thin wrapper over :meth:`render_thumbnail` that discards the dimensions
        and square-crop metadata. Accepts a PIL Image or a numpy (OpenCV BGR)
        array.
        """
        rendered = ImageUtils.render_thumbnail(img, face_bboxes=face_bboxes)
        if rendered is None:
            return None
        return rendered[0]

    @staticmethod
    def _calculate_sha256_digest(
        file_size: int,
        read_chunk,
        source_label: Optional[str] = None,
    ) -> str:
        """Compute a SHA-256 digest by either reading the whole file or sampling it."""
        chunk_size = 8192
        sample_count = 8
        whole_file_threshold = 128 * 1024

        sha256 = hashlib.sha256()
        if file_size <= whole_file_threshold:
            for offset in range(0, file_size, chunk_size):
                chunk = read_chunk(offset, chunk_size)
                if chunk:
                    sha256.update(chunk)
            digest = sha256.hexdigest()
            if source_label:
                logger.debug(f"WHOLE: {source_label} size={file_size} hash={digest}")
            else:
                logger.debug(f"WHOLE: size={file_size} hash={digest}")
            return digest

        offsets = [
            int(i * (file_size - chunk_size) / (sample_count - 1))
            for i in range(sample_count)
        ]
        for offset in offsets:
            chunk = read_chunk(offset, chunk_size)
            if chunk:
                sha256.update(chunk)
        digest = sha256.hexdigest()
        if source_label:
            logger.debug(f"SAMPLED: {source_label} size={file_size} hash={digest}")
        else:
            logger.debug(f"SAMPLED: hash={digest}")
        return digest

    @staticmethod
    def calculate_hash_from_file_path(file_path: str) -> str:
        """Compute a content hash for a file on disk."""
        with open_resolved(file_path) as f:
            return ImageUtils.calculate_hash_from_file(f, file_path)

    @staticmethod
    def calculate_hash_from_file(handle: BinaryIO, source_label: str) -> str:
        """Compute `calculate_hash_from_file_path`'s hash from an open file.

        For a reader that has checked the handle rather than the path it was
        opened by, so that what is hashed is what was checked.
        """
        file_size = os.fstat(handle.fileno()).st_size

        def _read_chunk(offset, size):
            handle.seek(offset)
            return handle.read(size)

        return ImageUtils._calculate_sha256_digest(
            file_size=file_size,
            read_chunk=_read_chunk,
            source_label=source_label,
        )

    @staticmethod
    def calculate_full_hash_from_file_path(file_path: str) -> str:
        """Compute SHA-256 over every byte of a file.

        ``calculate_hash_from_file_path`` deliberately samples files larger than
        128 KiB and is suitable as a cheap candidate key, not as final identity.
        Import de-duplication calls this method only after ``(sampled hash,
        size)`` has selected a small candidate set.
        """
        sha256 = hashlib.sha256()
        with open(file_path, "rb") as file_handle:
            while chunk := file_handle.read(1024 * 1024):
                sha256.update(chunk)
        return sha256.hexdigest()

    @staticmethod
    def thumbnail_cache_version(
        thumbnail_width: Optional[int],
        thumbnail_height: Optional[int],
        orientation: Optional[int] = None,
        *,
        file_path: Optional[str],
    ) -> str:
        """The ``?v=`` cache-buster for a picture's thumbnail URL.

        Keyed on the stored bitmap's own dimensions, so any regeneration that
        repopulates them changes the URL and the browser refetches instead of
        painting a stale bitmap. ``"0"`` until the picture has been processed.

        **The orientation is part of the key, and it is not optional polish.**
        Thumbnails are served ``Cache-Control: private, max-age=3600,
        must-revalidate``, and a 180° in-place rotate - or a 90° one of a square
        picture - regenerates a bitmap with exactly the dimensions it had before.
        On dimensions alone the URL would be identical and the browser would go
        on painting the pre-rotate bitmap for up to an hour.

        **So is the file.** SQLite hands a deleted picture's id to the next
        import, and a new picture the size of the one deleted gets exactly the
        URL it had: the browser then paints the deleted picture's bitmap in its
        place for up to an hour. Every picture has a file of its own, so a
        digest of its path tells two holders of one id apart. Required, so no
        caller can leave it out.

        Single source of truth on purpose: the batch-thumbnail endpoint and the
        duplicate queue both hand this version to the same frontend cache, and two
        independent copies of the formula would eventually disagree and
        reintroduce the stale-thumbnail bug this version exists to fix.

        Args:
            thumbnail_width: Stored bitmap width, or ``None`` when unprocessed.
            thumbnail_height: Stored bitmap height, or ``None`` when unprocessed.
            orientation: The picture's stored EXIF orientation, 1-8, or ``None``
                when it has not been read yet. ``None`` and ``1`` produce the
                same version: an unrotated picture keeps the URL it has always had,
                so backfilling the mirror does not invalidate every thumbnail in
                the library at once.
            file_path: The picture's stored ``file_path``; ``None`` only for a
                row with no file, which has no thumbnail to serve either.

        The orientation is kept while the dimensions are missing too. A rotate
        NULLs them until the thumbnail sweep regenerates the bitmap, so a second
        turn inside that window, or a turn of a picture not yet processed,
        would otherwise leave the URL at ``"0"`` both sides of the turn.

        Returns:
            ``"<width>x<height>"`` for an unrotated picture,
            ``"<width>x<height>o<orientation>"`` for a rotated one, ``"0"`` (or
            ``"0o<orientation>"``) when either dimension is missing, then
            ``-<file digest>``.
        """
        if not (thumbnail_width and thumbnail_height):
            version = "0"
        else:
            version = f"{thumbnail_width}x{thumbnail_height}"
        if orientation and int(orientation) != 1:
            version = f"{version}o{int(orientation)}"
        if not file_path:
            return version
        digest = hashlib.blake2s(file_path.encode("utf-8"), digest_size=4).hexdigest()
        return f"{version}-{digest}"

    @staticmethod
    def calculate_hash_from_bytes(
        image_bytes: bytes, source_label: Optional[str] = None
    ) -> str:
        """Compute a content hash for raw image bytes.

        *source_label* names the file in the debug log line, as
        :meth:`calculate_hash_from_file` does.
        """
        file_size = len(image_bytes)

        def _read_chunk(offset, size):
            return image_bytes[offset : offset + size]

        return ImageUtils._calculate_sha256_digest(
            file_size=file_size,
            read_chunk=_read_chunk,
            source_label=source_label,
        )

    @staticmethod
    def calculate_full_hash_from_bytes(image_bytes: bytes) -> str:
        """Compute SHA-256 over every byte in an in-memory file."""
        return hashlib.sha256(image_bytes).hexdigest()

    @staticmethod
    def create_picture_from_file(
        image_root_path: str,
        source_file_path: str,
        picture_uuid: Optional[str] = None,
        pixel_sha: Optional[str] = None,
        subfolder: Optional[str] = None,
        move_source: bool = False,
    ) -> Picture:
        """
        Create a Picture from a file path, using metadata for created_at if available.

        A video is read and copied a piece at a time, never whole; a picture
        is read whole for its EXIF date.

        Args:
            subfolder: Relative folder under ``image_root_path`` to write into,
                for a library whose root has a v1.11 layout. See
                :meth:`create_picture_from_bytes`.
            move_source: Move the source file into the library instead of
                copying it, for a source nothing reads afterwards.
        """
        if not os.path.exists(source_file_path):
            raise ValueError(f"Source file path does not exist: {source_file_path}")
        if VideoUtils.is_video_file(source_file_path):
            created_at = VideoUtils.extract_created_at_from_file(
                source_file_path
            ) or datetime.fromtimestamp(
                os.path.getmtime(source_file_path), tz=timezone.utc
            )
        else:
            with open(source_file_path, "rb") as f:
                image_bytes = f.read()
            created_at = ImageUtils.extract_created_at_from_metadata(
                image_bytes, fallback_file_path=source_file_path
            )
        with open(source_file_path, "rb") as source:
            return ImageUtils._create_picture(
                image_root_path,
                source,
                pixel_sha=pixel_sha
                or ImageUtils.calculate_hash_from_file(source, source_file_path),
                created_at=created_at,
                picture_uuid=picture_uuid,
                original_file_name=os.path.basename(source_file_path),
                subfolder=subfolder,
                move_from=source_file_path if move_source else None,
            )

    @staticmethod
    def create_picture_from_bytes(
        image_root_path: str,
        image_bytes: bytes,
        picture_uuid: Optional[str] = None,
        pixel_sha: Optional[str] = None,
        created_at: Optional[str] = None,
        original_file_name: Optional[str] = None,
        output_dir: Optional[str] = None,
        reference_folder_id: Optional[int] = None,
        subfolder: Optional[str] = None,
    ) -> Picture:
        """Create a Picture from raw bytes, deriving metadata and saving the file.

        Args:
            image_root_path: The vault's image root directory. Always used for
                thumbnail storage even when ``output_dir`` is set.
            image_bytes: Raw image data to save.
            picture_uuid: Optional filename (with extension) for the saved file.
                ``FileExistsError`` is raised when the name is already taken.
            pixel_sha: Pre-computed pixel hash; computed from bytes if omitted.
            created_at: Optional creation timestamp.
            original_file_name: Original filename to store on the Picture record.
            output_dir: When set, save the image file into this directory instead
                of ``image_root_path``.  The Picture's ``file_path`` is stored as
                the full absolute path, which is what marks a reference-folder
                picture everywhere else.
            reference_folder_id: When set, assigned to the Picture so that the
                reference-folder scan recognises the record as already indexed.
            subfolder: A ``/``-separated relative folder under
                *image_root_path* to write into - where the v1.11 layout says a
                new picture belongs (``services/layout_move_service.render``).
                The stored ``file_path`` stays RELATIVE, so the picture is still
                a library picture and its thumbnail is still a sibling file;
                only ``output_dir`` makes a path absolute, and that means a
                reference folder. Ignored when *output_dir* is given.
        """
        return ImageUtils._create_picture(
            image_root_path,
            BytesIO(image_bytes),
            pixel_sha=pixel_sha or ImageUtils.calculate_hash_from_bytes(image_bytes),
            created_at=created_at
            or ImageUtils.extract_created_at_from_metadata(image_bytes),
            picture_uuid=picture_uuid,
            original_file_name=original_file_name,
            output_dir=output_dir,
            reference_folder_id=reference_folder_id,
            subfolder=subfolder,
        )

    @staticmethod
    def _create_picture(
        image_root_path: str,
        source: BinaryIO,
        pixel_sha: str,
        created_at: Optional[datetime],
        picture_uuid: Optional[str] = None,
        original_file_name: Optional[str] = None,
        output_dir: Optional[str] = None,
        reference_folder_id: Optional[int] = None,
        subfolder: Optional[str] = None,
        move_from: Optional[str] = None,
    ) -> Picture:
        """:meth:`create_picture_from_bytes`, reading the picture from *source*,
        a binary file open for reading. A picture with no *created_at* is dated
        now.

        Args:
            move_from: The file *source* reads, to move into place instead of
                copying it when it is on the destination's filesystem.
                *source* is closed before the move.
        """
        # A video's container is known only by its name: the staged and
        # watch-folder imports pass no ``picture_uuid``, so the source's name
        # says it. Without one a video falls back to MP4 below.
        inferred_ext = ""
        named = picture_uuid or original_file_name
        if named:
            inferred_ext = os.path.splitext(str(named))[1].lower().lstrip(".")

        img_format = None
        width = height = None
        orientation = None
        thumbnail_bytes = None
        # Thumbnail column values (AR-bitmap dims + faceless square crop). Faces
        # are not known at import; ``FaceExtractionTask`` refines the square crop
        # once faces are detected.
        thumb_cols: dict = {}
        is_video = False
        try:
            with Image.open(source) as img:
                img_format = img.format or "PNG"
                width, height = img.size
                # Read here, from the image that is already open, rather than
                # left to `MissingOrientationFinder`. That finder exists to fill
                # rows that predate the column; a NEW picture whose orientation
                # is NULL for an indeterminate window is a value anything reading
                # it right after import races - and the operation log records it
                # as a facet, so a rotate landing in that window would snapshot
                # `None` as the prior state and its undo would have nothing to
                # write back.
                try:
                    raw_orientation = int(readable_exif(img).get(ORIENTATION_TAG, 1))
                except (TypeError, ValueError):
                    raw_orientation = 1
                orientation = raw_orientation if 1 <= raw_orientation <= 8 else 1
                rendered = ImageUtils.render_thumbnail(img)
                if rendered is not None:
                    thumbnail_bytes, bmp_w, bmp_h, crop = rendered
                    thumb_cols = {
                        "thumbnail_width": bmp_w,
                        "thumbnail_height": bmp_h,
                        "square_crop_x": crop["x"],
                        "square_crop_y": crop["y"],
                        "square_crop_side": crop["side"],
                    }
        except Image.DecompressionBombError as exc:
            raise ValueError(str(exc)) from exc
        except Exception:
            is_video = True

        if not is_video and (
            thumbnail_bytes is None or width is None or height is None
        ):
            raise ValueError("Failed to generate thumbnail for image bytes")

        if is_video:
            if inferred_ext:
                img_format = inferred_ext.upper()
            else:
                img_format = "MP4"

        if not picture_uuid:
            picture_uuid = str(uuid.uuid4()) + f".{img_format.lower()}"

        file_name = os.path.basename(picture_uuid)
        if output_dir:
            # Save into the caller-specified directory (e.g. a reference folder).
            # Store the absolute path: that is what marks a reference-folder
            # picture for every reader.
            full_path = os.path.join(output_dir, file_name)
            picture_file_path: str = full_path
        elif subfolder:
            # Placement on write, v1.11 Phase 4b. Relative, so the picture stays
            # a library picture; the layout decided the folder and the caller
            # has already checked that the root has one.
            relative = os.path.join(*subfolder.split("/"), file_name)
            full_path = os.path.join(image_root_path, relative)
            picture_file_path = relative.replace(os.sep, "/")
        else:
            full_path = os.path.join(image_root_path, file_name)
            picture_file_path = file_name
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        # A rename cannot cross filesystems, and a layout folder can be a mount
        # inside the library root.
        # A link would be moved in as a link: its bytes are written instead.
        move = (
            bool(move_from)
            and not os.path.islink(move_from)
            and model_mover.same_device(move_from, os.path.dirname(full_path))
        )
        # "x" claims the name: a file already there, even one written a moment
        # ago by an import given the same name, is neither overwritten nor
        # taken as this picture's. A moved file then replaces only the claim,
        # with os.replace: shutil.move copies over an existing file on Windows.
        claim = open(full_path, "xb")
        try:
            with claim as f:
                if not move:
                    source.seek(0)
                    # The watcher of the library folder takes every write as an
                    # event, so the default pieces of 64 KiB slow a large copy.
                    shutil.copyfileobj(source, f, 1024 * 1024)
            if move:
                # Windows refuses to rename a file that is still open: Python
                # opens files without FILE_SHARE_DELETE.
                source.close()
                replace_file(move_from, full_path)
        except BaseException:
            # An empty or half-written claim would stay in the library as a
            # picture with no row.
            try:
                os.remove(full_path)
            except OSError as rm_err:
                logger.warning(
                    "Could not remove the claimed name %s after a failed import: %s",
                    full_path,
                    rm_err,
                )
            raise
        if move:
            # Fresh, like a written file: the library root scan leaves a
            # file younger than its settle window to the import that put
            # it there, until the import has saved the file's row.
            os.utime(full_path)
        size_bytes = os.path.getsize(full_path)

        if is_video:
            # The first frame comes from the library copy just written rather
            # than from a second, temporary copy of the same bytes (#2844).
            frame = VideoUtils.read_first_video_frame_bgr(full_path)
            rendered = ImageUtils.render_thumbnail(frame) if frame is not None else None
            if rendered is None:
                logger.error(
                    "Could not render a thumbnail from the first frame of %s "
                    "(frame read: %s)",
                    full_path,
                    frame is not None,
                )
                # Leave the library as a rejected import always has: without it.
                try:
                    os.remove(full_path)
                except OSError as rm_err:
                    logger.warning(
                        "Failed to remove unreadable video %s: %s",
                        full_path,
                        rm_err,
                    )
                raise ValueError("Failed to read first frame from video")
            height, width = frame.shape[:2]
            thumbnail_bytes, bmp_w, bmp_h, crop = rendered
            thumb_cols = {
                "thumbnail_width": bmp_w,
                "thumbnail_height": bmp_h,
                "square_crop_x": crop["x"],
                "square_crop_y": crop["y"],
                "square_crop_side": crop["side"],
            }

        if thumbnail_bytes:
            saved_thumb = ImageUtils.write_thumbnail_bytes(
                image_root_path, picture_file_path, thumbnail_bytes
            )
            if not saved_thumb:
                logger.warning("Failed to persist thumbnail for %s", file_name)

        if not created_at:
            created_at = datetime.now(timezone.utc)

        # Extract the generation metadata (a ComfyUI graph, else A1111 text)
        # once at import time so that text-embedding generation can read it
        # from the DB without re-opening the file on every embedding run.
        comfyui_positive_prompt = None
        # Always set to at least "[]" for non-video pictures so that
        # comfyui_models IS NULL can serve as the "not yet checked" sentinel.
        comfyui_models_json = None
        comfyui_loras_json = None
        if not is_video:
            models = []
            loras = []
            try:
                embedded_metadata = ImageUtils.extract_embedded_metadata(full_path)
                workflow_info = extract_generation_columns(embedded_metadata)
                if workflow_info:
                    comfyui_positive_prompt = (
                        workflow_info.get("positive_prompt") or None
                    )
                    models = workflow_info.get("models") or []
                    loras = workflow_info.get("loras") or []
            except Exception as exc:
                logger.debug("ComfyUI extraction failed for %s: %s", full_path, exc)
            comfyui_models_json = json.dumps(models)
            comfyui_loras_json = json.dumps(loras)

        return Picture(
            file_path=picture_file_path,
            format=img_format,
            width=width,
            height=height,
            orientation=orientation,
            size_bytes=size_bytes,
            created_at=created_at,
            pixel_sha=pixel_sha,
            original_file_name=original_file_name,
            reference_folder_id=reference_folder_id,
            comfyui_positive_prompt=comfyui_positive_prompt,
            comfyui_models=comfyui_models_json,
            comfyui_loras=comfyui_loras_json,
            is_video=is_video,
            **thumb_cols,
        )

    @staticmethod
    def cosine_similarity(a: bytes, b: bytes) -> float:
        """Compute cosine similarity between two embedding byte-strings."""
        try:
            if a is None or b is None:
                return 0.0
            arr_a = (
                np.frombuffer(a, dtype=np.float32)
                if isinstance(a, bytes)
                else np.array(a, dtype=np.float32)
            )
            arr_b = (
                np.frombuffer(b, dtype=np.float32)
                if isinstance(b, bytes)
                else np.array(b, dtype=np.float32)
            )
            if arr_a.shape != arr_b.shape or arr_a.size == 0:
                return 0.0
            dot = np.dot(arr_a, arr_b)
            norm_a = np.linalg.norm(arr_a)
            norm_b = np.linalg.norm(arr_b)
            if norm_a == 0 or norm_b == 0:
                return 0.0
            return float(dot / (norm_a * norm_b))
        except Exception as e:
            logger.warning(f"cosine_similarity error: {e}")
            return 0.0

    @staticmethod
    def load_image_bgr_reduced(file_path: str, max_side: int) -> tuple:
        """Load a still image at reduced resolution, returning ``(bgr_array, inv_scale)``.

        ``inv_scale`` converts coordinates in the returned image back to the
        original (exif-corrected) image space: multiply any bbox or pixel
        coordinate by ``inv_scale`` to get the original-space value.

        Uses PIL ``draft()`` for JPEG files so the JPEG decoder subsamples at
        the DCT level - much faster than full decode + resize for large JPEGs.
        For HEIF, PNG, WebP the image is decoded at full resolution and then
        resized with ``cv2.INTER_AREA``.

        Returns ``(None, 1.0)`` on failure.
        """
        try:
            require_regular_file(file_path)
            with Image.open(file_path) as img:
                # The full-size long edge, from the header (no pixel decode). A
                # turn keeps the long edge, so this holds whether ``img.size``
                # reads as stored or, for a TIFF, already turned on open.
                orig_long = max(img.size)

                # draft() tells the JPEG decoder to use DCT subsampling - a no-op
                # for other formats.  Must be called before load()/convert().
                img.draft("RGB", (max_side, max_side))
                img = exif_transposed(img)
                arr = np.array(opaque_rgb(img, source=file_path))

            h, w = arr.shape[:2]
            if max(h, w) > max_side:
                s = max_side / max(h, w)
                new_w = max(1, int(round(w * s)))
                new_h = max(1, int(round(h * s)))
                arr = cv2.resize(arr, (new_w, new_h), interpolation=cv2.INTER_AREA)
                h, w = arr.shape[:2]

            bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
            # inv_scale: multiply loaded-space coords by this to recover original-space
            # coords.  Both axes have the same factor because the resize is proportional.
            inv_scale = orig_long / max(h, w) if w > 0 else 1.0
            return bgr, inv_scale
        except Image.DecompressionBombError as exc:
            logger.warning("load_image_bgr_reduced failed for %s: %s", file_path, exc)
            return None, 1.0
        except Exception as exc:
            logger.debug("load_image_bgr_reduced failed for %s: %s", file_path, exc)
            return None, 1.0
