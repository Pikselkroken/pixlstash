"""Video frame extraction and metadata utilities."""

import cv2
import json
import os
import struct
import sys
from datetime import datetime, timedelta, timezone
from typing import BinaryIO, List, Optional

import numpy as np
from PIL import Image

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.path_utils import require_regular_file

logger = get_logger(__name__)

# MP4/MOV timestamps count seconds since midnight, 1 January 1904 (UTC).
_MP4_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)
# 1 January 1970 in those seconds. Some encoders count from there, the Unix
# epoch, instead; a time below it is read as such, as ffmpeg and ExifTool do.
_UNIX_EPOCH_MP4_SECONDS = 2_082_844_800
# How far past the present a movie date may lie and still be kept. Many
# cameras write local time where the format wants UTC, and clocks run as far
# as UTC+14; a day covers that and a clock set a little fast.
_MOVIE_DATE_LEEWAY = timedelta(days=1)

# Supported video file extensions (lowercase).
VIDEO_EXTENSIONS = (".mp4", ".webm", ".avi", ".mov", ".mkv")

# A clip this short is read straight through for its storyboard rather than
# sought frame by frame. On some short generated mp4s a seek near the end lands
# a few frames late and cannot reach the last ones at all, and the reported
# frame count can overstate what is there, so the strip was refused. Reading
# through costs well under a second at this length; longer clips seek.
STORYBOARD_READ_THROUGH_MAX_FRAMES = 600

# The most of a file `extract_embedded_metadata` will read: the `moov` box or
# the `Tags` element. Either is kilobytes, a few megabytes with a large
# workflow in it. It is read once and walked through views, never copied.
_MAX_TAG_BYTES = 64 * 1024 * 1024

# What to call a video's format when the browser refuses it ("This browser
# can't play ProRes"): its codec by the FOURCC OpenCV reports, lowercased, for
# codecs browsers rarely play, else its container by extension.
_CODEC_NAMES = {
    **dict.fromkeys(("apch", "apcn", "apcs", "apco", "ap4h", "ap4x"), "ProRes"),
    **dict.fromkeys(("hevc", "hvc1", "hev1"), "HEVC"),
    **dict.fromkeys(("avdn", "avdh"), "DNxHD"),
    **dict.fromkeys(("mp4v", "fmp4"), "MPEG-4"),
    "xvid": "Xvid",
    "divx": "DivX",
    "mjpg": "Motion JPEG",
}
_CONTAINER_NAMES = {".mov": "MOV", ".mkv": "MKV", ".avi": "AVI"}

_EBML_MAGIC = b"\x1a\x45\xdf\xa3"
# Matroska element ids, as written (the length marker is part of an id).
_MKV_SEGMENT = 0x18538067
_MKV_TAGS = 0x1254C367
_MKV_CLUSTER = 0x1F43B675
_MKV_TAG = 0x7373
_MKV_SIMPLE_TAG = 0x67C8
_MKV_TAG_NAME = 0x45A3
_MKV_TAG_STRING = 0x4487


def _text(data) -> str:
    return str(data, "utf-8", "replace")


def _boxes(data):
    """Yield ``(type, payload)`` for each ISO-BMFF box laid end to end in *data*."""
    pos = 0
    while pos + 8 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        header = 8
        if size == 1:
            if pos + 16 > len(data):
                return
            size, header = struct.unpack_from(">Q", data, pos + 8)[0], 16
        elif size == 0:
            size = len(data) - pos
        if size < header or pos + size > len(data):
            return
        yield kind, data[pos + header : pos + size]
        pos += size


def _find_box(handle, start: int, end: int, kind: bytes):
    """The offset and size of the payload of the first *kind* box among the
    boxes laid end to end in *handle* from *start* to *end*, or ``None``.

    Boxes are stepped over by their size, so no payload is read.
    """
    pos = start
    while pos + 8 <= end:
        handle.seek(pos)
        header = handle.read(16)
        size, found = struct.unpack_from(">I4s", header)
        skip = 8
        if size == 1:
            size, skip = struct.unpack_from(">Q", header, 8)[0], 16
        elif size == 0:
            size = end - pos
        if size < skip:
            break
        if found == kind:
            return pos + skip, size - skip
        pos += size
    return None


def _read_moov(handle, file_size: int):
    """The payload of an MP4 or MOV file's top-level ``moov`` box, or ``b""``.

    The media data is never read, whichever side of it ``moov`` is on.
    """
    box = _find_box(handle, 0, file_size, b"moov")
    if box is None:
        return b""
    offset, size = box
    if size > _MAX_TAG_BYTES:
        raise ValueError(f"its moov box is {size} bytes")
    handle.seek(offset)
    return memoryview(handle.read(size))


def _movie_created_at(header) -> Optional[datetime]:
    """The recording time in a movie header (``mvhd``) payload, if it has one.

    Args:
        header: The payload, or at least its first 12 bytes; ``None`` when the
            file has no movie header.
    """
    if header is None:
        return None
    # [version:1][flags:3][creation_time:4, or 8 in version 1]
    width = {0: 4, 1: 8}.get(header[0]) if header else None
    if width is None or len(header) < 4 + width:
        logger.warning(
            "Not dating a movie from its damaged header: %d bytes, version %s",
            len(header),
            header[0] if header else None,
        )
        return None
    seconds = int.from_bytes(header[4 : 4 + width], "big")
    if seconds == 0:
        return None  # Not recorded.
    if seconds < _UNIX_EPOCH_MP4_SECONDS:
        logger.info(
            "A movie header records %d, before 1970; reading it as Unix time",
            seconds,
        )
        seconds += _UNIX_EPOCH_MP4_SECONDS
    latest = datetime.now(timezone.utc) + _MOVIE_DATE_LEEWAY - _MP4_EPOCH
    if seconds > latest.total_seconds():
        logger.warning(
            "Not dating a movie from its header: %d seconds since 1904 is "
            "in the future",
            seconds,
        )
        return None
    return _MP4_EPOCH + timedelta(seconds=seconds)


def _mp4_tags(handle, file_size: int) -> dict:
    """The text tags of an MP4 or MOV file, read off its ``moov`` box."""
    moov = _read_moov(handle, file_size)
    tags: dict = {}
    top = dict(_boxes(moov))
    user = dict(_boxes(top.get(b"udta", b"")))
    # QuickTime's own comment atom: [length:2][language:2][text]. The length
    # is 16 bits and wraps on a longer text, which a workflow usually is, so
    # the box's own size is what bounds it.
    comment = user.get(b"\xa9cmt", b"")
    if len(comment) > 4:
        tags["comment"] = _text(comment[4:])
    for meta in (user.get(b"meta"), top.get(b"meta")):
        if not meta:
            continue
        # A full box in MP4 (version and flags first), a plain one in QuickTime.
        inner = dict(_boxes(meta if meta[4:8] == b"hdlr" else meta[4:]))
        # `keys` names the items `ilst` then numbers from 1; without it the
        # items are iTunes atoms, of which the comment is the one read.
        names = [name for _, name in _boxes(inner.get(b"keys", b"")[8:])]
        for kind, item in _boxes(inner.get(b"ilst", b"")):
            data = dict(_boxes(item)).get(b"data")
            if data is None or data[:4] != b"\x00\x00\x00\x01":
                continue  # Not UTF-8 text: cover art, a number.
            index = int.from_bytes(kind, "big")
            if kind == b"\xa9cmt":
                name = b"comment"
            elif 1 <= index <= len(names):
                name = names[index - 1]
            else:
                continue
            tags.setdefault(_text(name).lower(), _text(data[8:]))
    return tags


def _ebml_header(data, pos: int) -> tuple:
    """Read an EBML element's id and size at *pos*.

    Returns ``(id, size, payload position)``; the size is ``None`` when the
    element was written without one (a live stream's).
    """
    values = []
    for _ in range(2):
        if pos >= len(data) or not data[pos]:
            raise ValueError("a truncated or malformed EBML element")
        length = 9 - data[pos].bit_length()
        if pos + length > len(data):
            raise ValueError("a truncated EBML element")
        values.append((int.from_bytes(data[pos : pos + length], "big"), length))
        pos += length
    (ident, _), (size, length) = values
    mask = (1 << (7 * length)) - 1
    size &= mask
    return ident, None if size == mask else size, pos


def _ebml(data):
    """Yield ``(id, payload)`` for each EBML element laid end to end in *data*."""
    pos = 0
    while pos < len(data):
        ident, size, pos = _ebml_header(data, pos)
        end = len(data) if size is None else pos + size
        yield ident, data[pos:end]
        pos = end


def _matroska_tags(handle, file_size: int) -> dict:
    """The text tags of a WebM or Matroska file, read off its ``Tags`` elements.

    The segment's children are stepped over by their size, so no cluster is
    read. ffmpeg upper-cases the names; they come back lower-cased.
    """
    tags: dict = {}
    pos = 0
    while pos < file_size:
        handle.seek(pos)
        ident, size, used = _ebml_header(handle.read(12), 0)
        pos += used
        if ident == _MKV_SEGMENT:
            continue  # Its children are the elements this loop is after.
        if size is None:
            break  # Unsized: nothing past it can be stepped to.
        if ident == _MKV_CLUSTER and tags:
            break  # ffmpeg writes its tags ahead of the media; they are read.
        if ident == _MKV_TAGS:
            if size > _MAX_TAG_BYTES:
                raise ValueError(f"its Tags element is {size} bytes")
            handle.seek(pos)
            for tag_id, tag in _ebml(memoryview(handle.read(size))):
                if tag_id != _MKV_TAG:
                    continue
                for simple_id, simple in _ebml(tag):
                    if simple_id != _MKV_SIMPLE_TAG:
                        continue
                    fields = dict(_ebml(simple))
                    if _MKV_TAG_NAME in fields and _MKV_TAG_STRING in fields:
                        # An EBML string may be padded with NULs.
                        name, value = (
                            _text(fields[key]).rstrip("\x00")
                            for key in (_MKV_TAG_NAME, _MKV_TAG_STRING)
                        )
                        tags.setdefault(name.lower(), value)
        pos += size
    return tags


class VideoUtils:
    """Utility methods for video file handling."""

    @staticmethod
    def is_video_file(file_path: str) -> bool:
        """Return True if the file is a supported video format."""
        ext = os.path.splitext(file_path)[1].lower()
        return ext in VIDEO_EXTENSIONS

    @staticmethod
    def is_animated_gif(file_path: str) -> bool:
        """Return True for a .gif with more than one frame.

        Only the frame-sampling sites consult this; a GIF stays a picture
        everywhere else (thumbnails, export, ``is_video``).
        """
        if os.path.splitext(file_path)[1].lower() != ".gif":
            return False
        try:
            require_regular_file(file_path)
            with Image.open(file_path) as img:
                # is_animated only looks for a second frame; n_frames walks
                # the whole file.
                return bool(getattr(img, "is_animated", False))
        except Exception as exc:
            logger.debug(
                "Could not open %s to check for animation, treating it as a still: %s",
                file_path,
                exc,
            )
            return False

    @staticmethod
    def is_multiframe_file(file_path: str) -> bool:
        """Return True for a video or an animated GIF."""
        return VideoUtils.is_video_file(file_path) or VideoUtils.is_animated_gif(
            file_path
        )

    @staticmethod
    def extract_embedded_metadata(file_path: str) -> dict:
        """The text tags a video's container carries, keyed by lower-cased name.

        This is where ComfyUI's video savers write the graph they ran, as its
        image savers write PNG text chunks: a ``prompt`` and a ``workflow`` tag
        each (SaveVideo, SaveWEBM), or both inside one JSON ``comment``
        (VideoHelperSuite), which is unpacked into its keys so every writer
        reads the same. MP4/MOV and WebM/Matroska are read; any other
        container, and a file that cannot be parsed, answers ``{}``.
        """
        try:
            require_regular_file(file_path)
            with open(file_path, "rb") as handle:
                file_size = os.fstat(handle.fileno()).st_size
                if handle.read(4) == _EBML_MAGIC:
                    tags = _matroska_tags(handle, file_size)
                else:
                    tags = _mp4_tags(handle, file_size)
        except (OSError, struct.error, ValueError) as exc:
            logger.warning(
                "Could not read the container tags of %s, so it is read as "
                "carrying none: %s",
                file_path,
                exc,
            )
            return {}
        comment = tags.get("comment", "")
        if comment.lstrip().startswith("{"):
            try:
                envelope = json.loads(comment)
            except (ValueError, RecursionError):
                # Somebody's own comment that happens to open with a brace.
                envelope = None
            if isinstance(envelope, dict):
                del tags["comment"]
                for key, value in envelope.items():
                    tags.setdefault(str(key).lower(), value)
        return tags

    @staticmethod
    def extract_created_at_from_bytes(data: bytes) -> Optional[datetime]:
        """Extract the recording creation time from MP4/MOV container bytes.

        Reads the ``creation_time`` field of the ``mvhd`` (movie header) box
        inside the top-level ``moov`` box, converting from the MP4 epoch
        (1904-01-01 UTC) to a timezone-aware UTC datetime. Top-level boxes are
        stepped over by their size, so the media data is never read as a
        header, and a file that is not a movie has no ``moov`` box to find.
        The first ``moov`` is the one read, as ffmpeg does and as the tags are.
        A time before 1970 is read as counting from 1970, as ffmpeg and
        ExifTool read it. A time more than a day ahead of now is refused.

        Args:
            data: Raw file bytes.

        Returns:
            UTC datetime if found, or None if no valid timestamp is present.
        """
        moov = next(
            (box for kind, box in _boxes(memoryview(data)) if kind == b"moov"), b""
        )
        return _movie_created_at(dict(_boxes(moov)).get(b"mvhd"))

    @staticmethod
    def extract_created_at_from_file(file_path: str) -> Optional[datetime]:
        """The recording time in an MP4 or MOV file's movie header, as
        ``extract_created_at_from_bytes`` reads it, but off the file: only box
        headers and the start of the movie header are read, so neither the
        media data nor the sample tables in ``moov`` are.

        Returns ``None`` when the file carries no time or its header cannot be
        parsed. A file that cannot be read raises ``OSError``: it cannot be
        imported either, so it is not given its modified time as a date.
        """
        with open(file_path, "rb") as handle:
            return VideoUtils.extract_created_at_from_handle(handle, file_path)

    @staticmethod
    def extract_created_at_from_handle(
        handle: BinaryIO, file_path: str
    ) -> Optional[datetime]:
        """``extract_created_at_from_file`` for a file the caller opened;
        *file_path* only names it in the log.
        """
        try:
            file_size = os.fstat(handle.fileno()).st_size
            moov = _find_box(handle, 0, file_size, b"moov")
            if moov is None:
                return None
            offset, size = moov
            header = _find_box(handle, offset, offset + size, b"mvhd")
            if header is None:
                return None
            handle.seek(header[0])
            # Version, flags and the creation time are the first 12 bytes.
            return _movie_created_at(handle.read(min(header[1], 12)))
        # A 64-bit box size can be an offset no seek takes (ValueError).
        except (struct.error, ValueError) as exc:
            logger.debug("Could not read the movie header of %s: %s", file_path, exc)
            return None

    @staticmethod
    def describe(file_path: str) -> Optional[dict]:
        """What OpenCV says about a video, or ``None`` if it cannot open it.

        ``pixel_frames`` (frames x width x height, the size of a transcode),
        ``frame_pixels`` (width x height of one frame),
        ``duration`` in seconds (``None`` when the frame count or rate is not
        reported) and ``format``, a human name or ``None``.
        """
        cap = cv2.VideoCapture(file_path)
        try:
            if not cap.isOpened():
                return None
            frames = max(0, int(cap.get(cv2.CAP_PROP_FRAME_COUNT)))
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            fps = cap.get(cv2.CAP_PROP_FPS)
            code = int(cap.get(cv2.CAP_PROP_FOURCC))
        finally:
            cap.release()
        fourcc = "".join(chr((code >> 8 * i) & 0xFF) for i in range(4)).lower()
        ext = os.path.splitext(file_path)[1].lower()
        return {
            "pixel_frames": frames * width * height,
            "frame_pixels": width * height,
            "duration": frames / fps if frames and fps > 0 else None,
            "format": _CODEC_NAMES.get(fourcc) or _CONTAINER_NAMES.get(ext),
        }

    @staticmethod
    def frame_pixel_limit() -> int:
        """The most pixels a video frame may have to be decoded: twice what
        Pillow decodes as a still, and no limit when Pillow has none."""
        if Image.MAX_IMAGE_PIXELS is None:
            return sys.maxsize
        return 2 * Image.MAX_IMAGE_PIXELS

    @staticmethod
    def open_capture(file_path: str, *args) -> cv2.VideoCapture:
        """``cv2.VideoCapture(file_path, *args)``, released unread when its
        frames are larger than Pillow decodes a still (twice
        ``Image.MAX_IMAGE_PIXELS``).

        A released capture reads as one that did not open, which callers
        already handle. Opening decodes one frame to probe the stream; the
        check spares every read after it.

        Anything but a regular file, such as a named pipe, is not opened at
        all: opening a pipe waits for a writer.
        """
        try:
            require_regular_file(file_path)
        except FileNotFoundError as exc:
            # A file gone since it was listed is routine; callers already
            # handle the capture that did not open.
            logger.debug("Not reading %s: %s", file_path, exc)
            return cv2.VideoCapture()
        except OSError as exc:
            logger.warning("Not reading %s: %s", file_path, exc)
            return cv2.VideoCapture()
        cap = cv2.VideoCapture(file_path, *args)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        limit = VideoUtils.frame_pixel_limit()
        if width * height > limit:
            logger.warning(
                "Not reading %s: its %dx%d frames are over the %d-pixel limit "
                "for a picture",
                file_path,
                width,
                height,
                limit,
            )
            cap.release()
        return cap

    @staticmethod
    def read_first_video_frame_bgr(file_path: str) -> Optional[np.ndarray]:
        """Read the first frame of a video file and return it as a BGR numpy array.

        Decodes on one thread. FFmpeg's default frame threading starts a
        decoder per core and fills the whole pipeline before it hands back the
        first frame, then joins the pool on ``release()``; for one frame on a
        busy machine that made the read several times slower than a single
        thread, for the same pixels (#2844).
        """
        cap = VideoUtils.open_capture(
            file_path, cv2.CAP_ANY, [cv2.CAP_PROP_N_THREADS, 1]
        )
        ret, frame = cap.read()
        cap.release()
        if ret and frame is not None:
            return frame
        return None

    @staticmethod
    def extract_video_frames(file_path: str, frame_indices=None) -> List[Image.Image]:
        """
        Extract frames from a video file and return them as PIL Images.

        Args:
            file_path: Path to video file.
            frame_indices: List of specific frame indices to extract (0-based).
                           If None, all frames are extracted.

        Returns:
            List of PIL.Image objects.
        """
        frames = []
        cap = VideoUtils.open_capture(file_path)
        frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

        if frame_indices is not None:
            sorted_indices = sorted(list(set(frame_indices)))
            for idx in sorted_indices:
                if 0 <= idx < frame_count:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                    ret, frame = cap.read()
                    if ret and frame is not None:
                        frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                        pil_img = Image.fromarray(frame_rgb)
                        frames.append(pil_img)
            cap.release()
            return frames

        for idx in range(frame_count):
            ret, frame = cap.read()
            if not ret or frame is None:
                continue
            frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            pil_img = Image.fromarray(frame_rgb)
            frames.append(pil_img)
        cap.release()
        return frames

    @staticmethod
    def storyboard_frame_indices(total_frames: int, count: int) -> List[int]:
        """The frame each of *count* storyboard tiles shows, first to last.

        Tile ``i`` is frame ``round(i * (total - 1) / (count - 1))``, so the
        first tile is frame 0 and the last the clip's final frame, and tile
        ``i`` sits at ``i / (count - 1)`` of the clip's length - the time the
        lightbox seeks to when the tile is clicked. A clip shorter than
        *count* repeats frames rather than giving fewer tiles.
        """
        if count <= 1:
            return [0]
        return [round(i * (total_frames - 1) / (count - 1)) for i in range(count)]

    @staticmethod
    def extract_storyboard_frames(file_path: str, count: int) -> List[Image.Image]:
        """*count* evenly spaced frames of a video, as RGB images, or ``[]``.

        All or nothing: a strip with one tile missing would put every later
        tile at the wrong time, so if any needed frame cannot be read the
        whole strip is refused, with a warning naming the file and the frame.
        ``extract_video_frames`` is not reused because it drops failures
        without saying which, so its frames cannot be mapped back to tiles.
        A clip of up to ``STORYBOARD_READ_THROUGH_MAX_FRAMES`` is read straight
        through (see there); a longer one is sought tile by tile.
        """
        cap = VideoUtils.open_capture(file_path)
        try:
            if not cap.isOpened():
                logger.warning("Storyboard: could not open video %s", file_path)
                return []
            # WebM and MKV may report an estimate here, 0 when there is none.
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if total <= 1:
                logger.warning(
                    "Storyboard: %s reports %d frame(s); no storyboard is made",
                    file_path,
                    total,
                )
                return []
            if total <= STORYBOARD_READ_THROUGH_MAX_FRAMES:
                return VideoUtils._read_through_storyboard_frames(file_path, count)
            tile_indices = VideoUtils.storyboard_frame_indices(total, count)
            frames = {}
            for idx in sorted(set(tile_indices)):
                ok = cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                ret, frame = cap.read() if ok else (False, None)
                if not ret or frame is None:
                    logger.warning(
                        "Storyboard: could not read frame %d of %d in %s; no "
                        "storyboard is made",
                        idx,
                        total,
                        file_path,
                    )
                    return []
                frames[idx] = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            return [frames[idx] for idx in tile_indices]
        finally:
            cap.release()

    @staticmethod
    def _read_through_storyboard_frames(
        file_path: str, count: int
    ) -> List[Image.Image]:
        """The storyboard frames of a short clip, read in order, or ``[]``.

        One pass counts the frames that can really be decoded, so the last tile
        is the clip's true final frame; a second keeps the tiles' frames.
        """
        cap = VideoUtils.open_capture(file_path)
        try:
            total = 0
            while cap.grab():
                total += 1
        finally:
            cap.release()
        if total <= 1:
            logger.warning(
                "Storyboard: %s decodes %d frame(s); no storyboard is made",
                file_path,
                total,
            )
            return []
        tile_indices = VideoUtils.storyboard_frame_indices(total, count)
        wanted = set(tile_indices)
        frames = {}
        cap = VideoUtils.open_capture(file_path)
        try:
            for idx in range(tile_indices[-1] + 1):
                ret = cap.grab()
                frame = None
                if ret and idx in wanted:
                    ret, frame = cap.retrieve()
                    ret = ret and frame is not None
                if not ret:
                    logger.warning(
                        "Storyboard: could not read frame %d of %d in %s; no "
                        "storyboard is made",
                        idx,
                        total,
                        file_path,
                    )
                    return []
                if frame is not None:
                    frames[idx] = Image.fromarray(
                        cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    )
        finally:
            cap.release()
        return [frames[idx] for idx in tile_indices]

    @staticmethod
    def extract_representative_video_frames(
        file_path: str, count: int = 3
    ) -> List[Image.Image]:
        """
        Extract ``count`` evenly spaced frames from a video (e.g. start, middle, end).

        Args:
            file_path: Path to video file.
            count: Number of frames to extract (evenly spaced).

        Returns:
            List of PIL.Image objects.
        """
        cap = VideoUtils.open_capture(file_path)
        if not cap.isOpened():
            return []

        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        cap.release()

        if total_frames <= 0:
            # A WebM or MKV written without a duration, as a browser's
            # recorder writes one, reports no frame count or a negative one.
            # There is nothing to space frames over, so the first is read.
            frame = VideoUtils.read_first_video_frame_bgr(file_path)
            if frame is None:
                return []
            return [Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))]

        if count == 1:
            indices = [0]
        else:
            step = (total_frames - 1) / (count - 1)
            indices = sorted(list(set([int(i * step) for i in range(count)])))

        return VideoUtils.extract_video_frames(file_path, frame_indices=indices)
