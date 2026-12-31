"""Video frame extraction and metadata utilities."""

import bisect
import ctypes
import cv2
import json
import os
import struct
import sys
from datetime import datetime, timedelta, timezone
from typing import BinaryIO, Callable, Dict, List, Optional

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

# How far before its target ``VideoUtils.frame_at`` first seeks, in ms. A seek
# that lands past the target is moved back by a step measured from where it
# landed, up to ``_FRAME_AT_LATE_CORRECTIONS`` times. Past those, and after a
# seek past the end, the margin doubles each time, which ends at the start.
_FRAME_AT_MARGIN_MS = 1000.0
# One measured step usually lands before the target. The other two cover a
# landing in a stretch at another rate, where the measured rate is wrong.
_FRAME_AT_LATE_CORRECTIONS = 3
# How many frame numbers ``VideoUtils._seek_near`` tries for one moment. Each is
# a seek and up to a keyframe interval of decoding. Clips whose rate changes up
# to eightfold took at most six; the rest is for one that ends before its
# header says it does.
_SEEK_NEAR_TRIES = 10
# Frame times are float ms; a frame this close to a moment counts as at it.
_FRAME_TIME_EPSILON_MS = 0.5
# Frames closer in time than this are one moment, as a browser treats them.
_FRAME_TIME_DEDUP_MS = 1.0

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

# The formats OpenCV's FFmpeg may read: the accepted videos, what else a file
# with such a name may hold, and the stills it is tried on when Pillow gives up,
# such as a cut-off JPEG. FFmpeg goes by what a file holds, and OpenCV sets no
# limit on a file it is handed open. A playlist or a stream description there
# would make it open other files, or wait on the network. None of these does.
_CAPTURE_FORMATS = (
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,"
    "asf,flv,mpeg,mpegts,ogg,"
    "apng,gif,image2,bmp_pipe,dds_pipe,exr_pipe,gif_pipe,hdr_pipe,j2k_pipe,"
    "jpeg_pipe,jpegls_pipe,jpegxl_anim,jpegxl_pipe,png_pipe,psd_pipe,tiff_pipe,"
    "webp_pipe"
)
# OpenCV takes FFmpeg's options from here, at each open. With no pattern type a
# picture named "shot%02d.png" is that file, not shot00.png and on.
_CAPTURE_OPTIONS_ENV = "OPENCV_FFMPEG_CAPTURE_OPTIONS"
_CAPTURE_OPTIONS = f"format_whitelist;{_CAPTURE_FORMATS}|pattern_type;none"
os.environ[_CAPTURE_OPTIONS_ENV] = _CAPTURE_OPTIONS
if os.name == "nt":
    # OpenCV's FFmpeg library is built on the older C runtime, which keeps an
    # environment of its own.
    ctypes.cdll.msvcrt._putenv(f"{_CAPTURE_OPTIONS_ENV}={_CAPTURE_OPTIONS}".encode())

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


def _seek_ratio(cap: cv2.VideoCapture, landed_ms: float) -> float:
    """How far a landing moves per ms of seek, just after *landed_ms*.

    The average rate times the frame interval there, read by grabbing the
    next frame. At least 1: where frames come faster than average the
    landing moves less than the seek, and a full step back is still the
    safe one. That is also the answer when there is no next frame, or no
    reported rate.
    """
    fps = cap.get(cv2.CAP_PROP_FPS)
    if fps <= 0 or not cap.grab():
        return 1.0
    interval = cap.get(cv2.CAP_PROP_POS_MSEC) - landed_ms
    return max(1.0, fps * interval / 1000.0)


def _container_tags(handle: BinaryIO) -> dict:
    """The text tags of an opened MP4/MOV or WebM/Matroska file."""
    file_size = os.fstat(handle.fileno()).st_size
    handle.seek(0)
    if handle.read(4) == _EBML_MAGIC:
        return _matroska_tags(handle, file_size)
    return _mp4_tags(handle, file_size)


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
    def extract_embedded_metadata(
        file_path: str, handle: Optional[BinaryIO] = None
    ) -> dict:
        """The text tags a video's container carries, keyed by lower-cased name.

        This is where ComfyUI's video savers write the graph they ran, as its
        image savers write PNG text chunks: a ``prompt`` and a ``workflow`` tag
        each (SaveVideo, SaveWEBM), or both inside one JSON ``comment``
        (VideoHelperSuite), which is unpacked into its keys so every writer
        reads the same. MP4/MOV and WebM/Matroska are read; any other
        container, and a file that cannot be parsed, answers ``{}``.

        With *handle*, the file the caller opened is read, and *file_path*
        only names it in the log.
        """
        try:
            if handle is None:
                require_regular_file(file_path)
                with open(file_path, "rb") as opened:
                    tags = _container_tags(opened)
            else:
                tags = _container_tags(handle)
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
    def capture_source(
        file_path: str, handle: Optional[BinaryIO] = None, params=()
    ) -> tuple:
        """What to give ``cv2.VideoCapture`` to read a video: the source, the
        backend and *params*, which OpenCV requires beside a handle.

        With *handle*, a file the caller opened, OpenCV reads that one from its
        start and never the path, which only names it in the log. The caller
        keeps the handle open while the capture is read, and closes it.

        Raises:
            OSError: The path is not a regular file: opening a named pipe waits
                for a writer.
        """
        if handle is None:
            require_regular_file(file_path)
            # OpenCV's own picture reader, its last try, takes a "%" as the
            # number of a series and would read another file.
            backend = cv2.CAP_FFMPEG if "%" in file_path else cv2.CAP_ANY
            return file_path, backend, params
        handle.seek(0)
        return handle, cv2.CAP_FFMPEG, params

    @staticmethod
    def describe(file_path: str, handle: Optional[BinaryIO] = None) -> Optional[dict]:
        """What OpenCV says about a video, or ``None`` if it cannot open it.

        ``pixel_frames`` (frames x width x height, the size of a transcode),
        ``frame_pixels`` (width x height of one frame),
        ``duration`` in seconds (``None`` when the frame count or rate is not
        reported) and ``format``, a human name or ``None``. *handle* as for
        ``capture_source``.
        """
        try:
            source = VideoUtils.capture_source(file_path, handle)
        except OSError as exc:
            logger.warning("Not reading %s: %s", file_path, exc)
            return None
        cap = cv2.VideoCapture(*source)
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
    def open_capture(
        file_path: str, handle: Optional[BinaryIO] = None, params=()
    ) -> cv2.VideoCapture:
        """A ``cv2.VideoCapture`` opened with *params*, released unread when
        its frames are larger than Pillow decodes a still (twice
        ``Image.MAX_IMAGE_PIXELS``).

        A released capture reads as one that did not open, which callers
        already handle. Opening decodes one frame to probe the stream; the
        check spares every read after it.

        ``capture_source`` says what is read, with *handle* or without, and
        what is not opened at all.
        """
        source = VideoUtils._readable_source(file_path, handle, params)
        if source is None:
            return cv2.VideoCapture()
        cap = cv2.VideoCapture(*source)
        VideoUtils._release_if_oversized(cap, file_path)
        return cap

    @staticmethod
    def reopen_capture(
        cap: cv2.VideoCapture, file_path: str, handle: Optional[BinaryIO] = None
    ) -> bool:
        """Open *file_path* again in *cap*, to read it from its start, with
        the checks ``open_capture`` makes: the file may have been replaced
        since. ``False`` when it does not open or is refused. *handle* as for
        ``capture_source``."""
        source = VideoUtils._readable_source(file_path, handle)
        return (
            source is not None
            and cap.open(*source)
            and not VideoUtils._release_if_oversized(cap, file_path)
        )

    @staticmethod
    def _readable_source(
        file_path: str, handle: Optional[BinaryIO] = None, params=()
    ) -> Optional[tuple]:
        """``capture_source``, or ``None``, logged, when there is no regular
        file to read."""
        try:
            return VideoUtils.capture_source(file_path, handle, params)
        except FileNotFoundError as exc:
            # A file gone since it was listed is routine; callers already
            # handle the capture that did not open.
            logger.debug("Not reading %s: %s", file_path, exc)
            return None
        except OSError as exc:
            logger.warning("Not reading %s: %s", file_path, exc)
            return None

    @staticmethod
    def _release_if_oversized(cap: cv2.VideoCapture, file_path: str) -> bool:
        """Release *cap* and return ``True`` when its frames are over the
        pixel limit."""
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        limit = VideoUtils.frame_pixel_limit()
        if width * height <= limit:
            return False
        logger.warning(
            "Not reading %s: its %dx%d frames are over the %d-pixel limit "
            "for a picture",
            file_path,
            width,
            height,
            limit,
        )
        cap.release()
        return True

    @staticmethod
    def read_first_video_frame_bgr(
        file_path: str, handle: Optional[BinaryIO] = None
    ) -> Optional[np.ndarray]:
        """Read the first frame of a video file and return it as a BGR numpy array.

        Decodes on one thread. FFmpeg's default frame threading starts a
        decoder per core and fills the whole pipeline before it hands back the
        first frame, then joins the pool on ``release()``; for one frame on a
        busy machine that made the read several times slower than a single
        thread, for the same pixels (#2844). *handle* as for
        ``capture_source``.

        An HDR clip's frame (PQ or HLG) is tone-mapped by ffmpeg, at the time
        OpenCV read it, because OpenCV's own conversion washes it out (#4208).
        Without ffmpeg or its ``zscale`` filter it keeps OpenCV's colours, and
        an SDR clip's frame is OpenCV's unchanged.
        """
        cap = VideoUtils.open_capture(file_path, handle, [cv2.CAP_PROP_N_THREADS, 1])
        ret, frame = cap.read()
        moment = cap.get(cv2.CAP_PROP_POS_MSEC)
        cap.release()
        if not ret or frame is None:
            return None
        return VideoUtils.tone_mapped(file_path, {moment: frame}, handle)[moment]

    @staticmethod
    def tone_mapped(
        file_path: str,
        frames: Dict[float, np.ndarray],
        handle: Optional[BinaryIO] = None,
        max_height: Optional[int] = None,
    ) -> Dict[float, np.ndarray]:
        """*frames*, tone-mapped by ffmpeg when the clip is HDR.

        Args:
            file_path: The clip the frames come from.
            frames: The BGR frames OpenCV read, each under the time it
                reported for it, in ms.
            handle: As for ``capture_source``.
            max_height: The height the caller shows them at: a tone-mapped
                frame is made no taller than this.

        Returns:
            Every frame under the same time. An SDR clip's frames, and an HDR
            clip's when ffmpeg cannot tone-map one of them, are OpenCV's own.
        """
        # Imported here: ffmpeg_utils imports this module.
        from pixlstash.utils.image_processing.ffmpeg_utils import tone_mapped_stills

        height, width = next(iter(frames.values())).shape[:2]
        seconds = [moment / 1000 for moment in frames]
        toned = tone_mapped_stills(
            file_path, seconds, width, height, handle, max_height
        )
        return frames if toned is None else dict(zip(frames, toned))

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
                    if not cap.set(cv2.CAP_PROP_POS_FRAMES, idx):
                        logger.warning(
                            "%s: the decoder refused a seek to frame %d "
                            "(CAP_PROP_POS_FRAMES); that frame is left out",
                            file_path,
                            idx,
                        )
                        continue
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
    def _next_frame_time(cap: cv2.VideoCapture, previous_ms: float) -> float:
        """The time in ms of the frame just grabbed, *previous_ms* being the
        time of the frame before it.

        An AVI keeps no display times, so on one with B-frames (most old
        DivX and Xvid files) the last one or two frames come out of the
        decoder without a time, and OpenCV reads that back as 0. Such a frame
        is one frame interval after the one before it.
        """
        moment = cap.get(cv2.CAP_PROP_POS_MSEC)
        if moment == 0.0 and previous_ms > 0.0:
            fps = cap.get(cv2.CAP_PROP_FPS)
            return previous_ms + (1000.0 / fps if fps > 0 else 0.0)
        return moment

    @staticmethod
    def _read_stopped_early(
        cap: cv2.VideoCapture, last_ms: float, target_ms: float
    ) -> bool:
        """Whether a read that ended at *last_ms*, before *target_ms*, broke
        off in a damaged stretch instead of reaching the end of the clip.

        ``grab()`` fails the same way for both. Only a break has frames
        after it, so this seeks to the end and looks for one more than
        ``_FRAME_AT_MARGIN_MS`` later. Less does not count: a seek can reach
        a few frames that reading on does not, at the end of a file that was
        cut off. Moves the capture, unless the target is that near.
        """
        if target_ms - last_ms <= _FRAME_AT_MARGIN_MS:
            return False
        cap.set(cv2.CAP_PROP_POS_FRAMES, cap.get(cv2.CAP_PROP_FRAME_COUNT) - 1)
        return (
            cap.grab()
            and cap.get(cv2.CAP_PROP_POS_MSEC) > last_ms + _FRAME_AT_MARGIN_MS
        )

    @staticmethod
    def frame_at(
        cap: cv2.VideoCapture,
        file_path: str,
        target_ms: float,
        *,
        to_the_end: bool = False,
        handle: Optional[BinaryIO] = None,
    ) -> Optional[tuple]:
        """The frame on screen at *target_ms* into the clip, and its own time.

        That is the last frame whose timestamp is at or before the target,
        the one a paused player shows: a browser's ``<video>`` and mpv both
        pick it. ``(BGR array, time in ms)``, or ``None`` when that frame, or
        one decoded on the way to it, cannot be read, or when the decoder
        refuses a seek (logged with *file_path*): the capture then stays where
        it was, and the frame there is not the one asked for. A target past
        the last frame gives the last frame, and one before the first gives
        the first, as a player clamps a seek to the clip. With *to_the_end*
        the frames after the target are read too, and the last one is given.
        *handle* is the file *cap* reads, as for ``capture_source``.

        OpenCV's own seeks do not land there on a variable frame rate.
        ``CAP_PROP_POS_MSEC`` and ``CAP_PROP_POS_FRAMES`` both become a frame
        number at the average rate, and then a count of decoded frames, so a
        clip that is 60 fps in one stretch and 5 fps in another lands seconds
        off. Near the end the count can run out, and the seek reports success
        while the next read fails. The time ``CAP_PROP_POS_MSEC`` reads back
        after a ``grab()`` is exact, though: it is the decoded frame's own
        timestamp. So this seeks to a point before the target, checks where
        it landed, and then reads forward to the target. A seek lands late
        in a slow stretch: OpenCV counts frames from the keyframe at the
        average rate, so each second of seek there moves the landing by the
        average rate times the stretch's frame interval. The next seek is
        moved back by how late it landed, plus the margin, divided by that
        ratio, measured from the frame after the landing. Doubling the margin
        instead took up to ten seeks, each decoding from a keyframe. A seek
        that lands nowhere, past the end, is moved back by a doubling margin.
        That costs about one keyframe interval of decoding per call, whatever
        the clip's length.
        """
        margin = _FRAME_AT_MARGIN_MS
        corrections = 0
        start = max(0.0, target_ms - margin)
        while True:
            # The start is reached by opening the file again, not by a seek.
            # On a WebM or MKV without an index, as a browser records one,
            # OpenCV reports every seek done but does not move, or stops
            # decoding, once frames have been read. A seek that fails or
            # lands past its target backs off to here and reads forward.
            if start == 0.0:
                moved = VideoUtils.reopen_capture(cap, file_path, handle)
                how = "reopening the file"
            else:
                moved, how = cap.set(cv2.CAP_PROP_POS_MSEC, start), "CAP_PROP_POS_MSEC"
            if not moved:
                logger.warning(
                    "%s: the decoder refused a seek to %.0f ms (%s), so the "
                    "frame at %.0f ms is not read",
                    file_path,
                    start,
                    how,
                    target_ms,
                )
                return None
            if cap.grab():
                landed = cap.get(cv2.CAP_PROP_POS_MSEC)
                # From the very start, the first frame is the earliest there
                # is, even when its own time is after the target.
                if landed <= target_ms + _FRAME_TIME_EPSILON_MS or start == 0.0:
                    break
                if corrections < _FRAME_AT_LATE_CORRECTIONS:
                    corrections += 1
                    late_by = landed - target_ms + _FRAME_AT_MARGIN_MS
                    ratio = _seek_ratio(cap, landed)
                    start = max(0.0, start - late_by / ratio)
                    continue
            elif start == 0.0:
                return None
            start = max(0.0, start - margin)
            margin *= 2
        ok, frame = cap.retrieve()
        if not ok or frame is None:
            return None
        while cap.grab():
            moment = VideoUtils._next_frame_time(cap, landed)
            if not to_the_end and moment > target_ms + _FRAME_TIME_EPSILON_MS:
                break
            ok, later = cap.retrieve()
            if not ok or later is None:
                # The frame on screen is this one or a later one, so an
                # earlier frame would be the wrong answer.
                return None
            frame, landed = later, moment
        else:
            if VideoUtils._read_stopped_early(cap, landed, target_ms):
                return None
        return frame, landed

    @staticmethod
    def first_frame_and_time(cap: cv2.VideoCapture, file_path: str) -> Optional[tuple]:
        """The clip's first frame and the time ``frame_at`` counts from.

        ``(BGR array, time in ms)``, or ``None`` when no frame can be read.
        The time is ``None`` when the frames carry no usable times: the
        second frame is not later than the first, as on a stream with no
        timestamps, where every frame reads back as 0 ms. ``frame_at`` cannot
        place a moment on such a clip, so only its first frame is known; a
        warning says so. Reads up to two frames, so the next read is not the
        clip's start.
        """
        if not cap.grab():
            return None
        first = cap.get(cv2.CAP_PROP_POS_MSEC)
        ok, frame = cap.retrieve()
        if not ok or frame is None:
            return None
        if cap.grab():
            second = VideoUtils._next_frame_time(cap, first)
            if second <= first + _FRAME_TIME_EPSILON_MS:
                logger.warning(
                    "%s: its frames carry no usable times (the first at %.3f ms, "
                    "the second at %.3f ms); only its first frame can be placed",
                    file_path,
                    first,
                    second,
                )
                return frame, None
        return frame, first

    @staticmethod
    def _last_frame(
        cap: cv2.VideoCapture, file_path: str, first_ms: float
    ) -> Optional[tuple]:
        """The clip's last frame and its time, as ``frame_at`` gives them.

        It is the last frame read from the clip's reported length on, its
        frame count over its frame rate. The last frame can start later than
        that: a GIF whose frames declare no time shows each for 100 ms, but
        reports three of them as 180 ms. ``None``, with a warning, when the
        clip reports no length or that frame cannot be read.
        """
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = cap.get(cv2.CAP_PROP_FPS)
        if total <= 1 or not fps > 0:
            logger.warning(
                "%s reports %d frame(s) at %s fps; only its first frame can be placed",
                file_path,
                total,
                fps,
            )
            return None
        end = VideoUtils.frame_at(
            cap, file_path, first_ms + total * 1000.0 / fps, to_the_end=True
        )
        if end is None:
            logger.warning(
                "Could not read the last frame of %s (near %.0f ms); only its "
                "first frame can be placed",
                file_path,
                total * 1000.0 / fps,
            )
        return end

    @staticmethod
    def frames_by_number(
        cap: cv2.VideoCapture,
        file_path: str,
        frame_numbers,
        transform: Optional[Callable[[np.ndarray], np.ndarray]] = None,
    ) -> List[tuple]:
        """Frame ``n`` of the clip for each of *frame_numbers*, as
        ``(n, BGR array)`` in the order given, or ``[]`` when not even the
        first frame can be read.

        Frame ``n`` of a clip of ``N`` frames is the frame on screen
        ``n / (N - 1)`` of the way from the first frame's time to the last
        frame's (``frame_at``). On a clip with a fixed frame rate that is the
        ``n``-th frame. On a phone clip whose rate varies it is the frame a
        player shows at that point, rather than the one OpenCV's frame-number
        seek lands on, and frame ``N - 1`` is still the last frame. The
        timeline is the clip's own, not ``n / fps``: a GIF whose frames last
        100, 1000 and 100 ms reports 2.5 fps, so ``2 / fps`` is 800 ms, but
        its last frame starts at 1100 ms. A number past the end gives the
        last frame. A number that gives the same frame as an earlier one is
        left out, so no frame is read twice.

        Frame 0 is the first frame. Without usable frame times
        (``first_frame_and_time``) or a last frame (``_last_frame``), no
        other frame can be placed, so only frame 0 is given, with a warning.
        A frame that cannot be read is left out with a warning.

        *transform*, when given, is applied to each frame as soon as it is
        read, before the next one is, and its result is the frame given. A
        caller that shrinks the frames so keeps none at full size while the
        next is read.
        """

        def transformed(found: Optional[tuple]) -> Optional[tuple]:
            if found is None or transform is None:
                return found
            return transform(found[0]), found[1]

        start = transformed(VideoUtils.first_frame_and_time(cap, file_path))
        if start is None:
            return []
        first_frame, first_ms = start
        frames = [(0, first_frame)] if 0 in frame_numbers else []
        later = [n for n in frame_numbers if n > 0]
        if not later or first_ms is None:
            return frames
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        end = transformed(VideoUtils._last_frame(cap, file_path, first_ms))
        if end is None:
            return frames
        span = end[1] - first_ms
        seen = [first_ms] if frames else []
        for n in later:
            offset = span * min(n, total - 1) / (total - 1)
            found = (
                end
                if n >= total - 1
                else transformed(VideoUtils.frame_at(cap, file_path, first_ms + offset))
            )
            if found is None:
                logger.warning(
                    "Could not read frame %d (%.0f ms) of %s", n, offset, file_path
                )
                continue
            frame, landed = found
            if any(abs(landed - t) < _FRAME_TIME_DEDUP_MS for t in seen):
                logger.debug(
                    "Frame %d of %s is the frame at %.0f ms, already read",
                    n,
                    file_path,
                    landed - first_ms,
                )
                continue
            seen.append(landed)
            frames.append((n, frame))
        return frames

    @staticmethod
    def seek_to_frame(
        cap: cv2.VideoCapture, file_path: str, number: int, first_ms: float
    ) -> Optional[float]:
        """Go to the frame OpenCV's seek to frame *number* (above 0) lands on.

        That is what ``Face.frame_index`` counts by. On a variable frame rate
        it is not the ``number``-th frame, but it is always the same one.
        Returns the frame's time in ms after the first frame's, *first_ms*,
        and leaves the capture on it, so ``cap.retrieve()`` gives its
        picture. ``None`` when the decoder refuses the seek, as the capture
        has not moved then, or when there is no frame there.
        """
        if not cap.set(cv2.CAP_PROP_POS_FRAMES, number):
            logger.debug(
                "%s: the decoder refused a seek to frame %d", file_path, number
            )
            return None
        if not cap.grab():
            return None
        moment = cap.get(cv2.CAP_PROP_POS_MSEC)
        if moment == 0.0:
            # A last frame without a time (``_next_frame_time``). Such a file
            # has one rate, and this seek does not reach the first frame.
            fps = cap.get(cv2.CAP_PROP_FPS)
            return number * 1000.0 / fps if fps > 0 else 0.0
        return moment - first_ms

    @staticmethod
    def _seek_near(
        cap: cv2.VideoCapture,
        file_path: str,
        number: int,
        first_ms: float,
        offset_ms: float,
    ) -> Optional[tuple]:
        """Go to the frame nearest *offset_ms* after the first frame that a
        frame-number seek reaches, trying *number* first.

        ``(frame number, ms after the first frame)`` with the capture on that
        frame, or ``None`` when no number tried gives a frame. *number* itself
        is the answer when it lands within one average frame interval, as it
        does on any clip with an even rate. Otherwise the search goes on
        between the numbers known to be too early and too late: it moves by
        the number of frames to the moment, at the interval between the two
        frames there, or to the middle when that leaves the range.
        """
        average = 1000.0 / cap.get(cv2.CAP_PROP_FPS)
        low, high = 0, int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        nearest = None
        for _ in range(_SEEK_NEAR_TRIES):
            landed = VideoUtils.seek_to_frame(cap, file_path, number, first_ms)
            if landed is None:
                high = number  # Past the last frame a seek reaches.
            else:
                off = offset_ms - landed
                if abs(off) <= average:
                    return number, landed
                if nearest is None or abs(off) < abs(offset_ms - nearest[1]):
                    nearest = number, landed
                low, high = (number, high) if off > 0 else (low, number)
                here = first_ms + landed
                interval = (
                    VideoUtils._next_frame_time(cap, here) - here if cap.grab() else 0.0
                )
                number += round(off / (interval if interval > 0 else average))
            if high - low <= 1:
                break
            if not low < number < high:
                number = (low + high) // 2
        if nearest is None:
            return None
        landed = VideoUtils.seek_to_frame(cap, file_path, nearest[0], first_ms)
        return None if landed is None else (nearest[0], landed)

    @staticmethod
    def frames_near_numbers(
        cap: cv2.VideoCapture,
        file_path: str,
        frame_numbers,
        transform: Callable[[np.ndarray], np.ndarray],
    ) -> List[tuple]:
        """The first frame, then for each of *frame_numbers* (above 0) the
        frame ``frames_by_number`` would give or the nearest one to it that a
        frame-number seek reaches: ``(number, ms after the first frame,
        transform(BGR array))``.

        *number* is the one that reaches the frame (``seek_to_frame``), so a
        reader that knows nothing but the number reads the same picture. It
        is the number asked for unless the clip's frame rate varies. On such
        a clip some frames have no number: OpenCV turns one into a time at
        the average rate, and no such time falls on them.

        The first frame is the only one when no other can be placed. A frame
        that cannot be read is left out with a warning, and one given already
        is left out. As in ``frames_by_number``, *transform* is applied to a
        frame before the next one is read.
        """

        def transformed(found: Optional[tuple]) -> Optional[tuple]:
            return found and (transform(found[0]), found[1])

        def picture():
            ok, frame = cap.retrieve()
            return transform(frame) if ok and frame is not None else None

        start = transformed(VideoUtils.first_frame_and_time(cap, file_path))
        if start is None:
            return []
        first_frame, first_ms = start
        frames = [(0, 0.0, first_frame)]
        if not frame_numbers or first_ms is None:
            return frames
        end = transformed(VideoUtils._last_frame(cap, file_path, first_ms))
        if end is None:
            return frames
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        for n in frame_numbers:
            offset = (end[1] - first_ms) * min(n, total - 1) / (total - 1)
            found = VideoUtils._seek_near(cap, file_path, n, first_ms, offset)
            frame = picture() if found else None
            if frame is None:
                logger.warning(
                    "Could not read frame %d (%.0f ms) of %s", n, offset, file_path
                )
                continue
            number, moment = found
            if any(abs(moment - ms) < _FRAME_TIME_DEDUP_MS for _, ms, _ in frames):
                logger.debug(
                    "Frame %d of %s is the frame at %.0f ms, already read",
                    n,
                    file_path,
                    moment,
                )
                continue
            frames.append((number, moment, frame))
        return frames

    @staticmethod
    def storyboard_moments(length_ms: float, count: int) -> List[float]:
        """When each of *count* storyboard tiles is, in ms from the first frame.

        Tile ``i`` is ``i / (count - 1)`` of the clip's length, the moment
        the lightbox seeks to when the tile is clicked, so the first tile is
        the first frame and the last the final one.
        """
        if count <= 1:
            return [0.0]
        return [length_ms * i / (count - 1) for i in range(count)]

    @staticmethod
    def storyboard_frame_indices(
        frame_times: List[float], moments: List[float], file_path: str = ""
    ) -> List[int]:
        """The frame each storyboard tile shows, from every frame's timestamp
        in decoding order, or ``[]`` when the times say nothing.

        Each tile is the last frame at or before its moment, measured from
        the first frame's time: the frame a paused browser shows when the
        tile is clicked. A clip shorter than its tiles repeats frames rather
        than giving fewer.

        A decoder hands frames over in display order, so their times rise.
        A broken file can repeat a time or go back. Such frames are put in
        time order and those within 1 ms of an earlier one dropped, which is
        what a browser does with them, so the tiles still match what it
        shows. Fewer than two distinct times leave no timeline to place
        tiles on: ``[]``, so no strip is made.
        """
        kept = []
        for moment, index in sorted(
            (time, index) for index, time in enumerate(frame_times)
        ):
            if kept and moment - kept[-1][0] < _FRAME_TIME_DEDUP_MS:
                continue
            kept.append((moment, index))
        if len(kept) < 2:
            logger.warning(
                "Storyboard: %s has %d distinct frame time(s) in %d frames; "
                "no storyboard is made",
                file_path,
                len(kept),
                len(frame_times),
            )
            return []
        reordered = [index for _, index in kept] != list(range(len(frame_times)))
        if reordered:
            logger.info(
                "Storyboard: %s repeats or goes back in %d of its %d frame "
                "times; they are ordered by time as a player shows them",
                file_path,
                len(frame_times) - len(kept),
                len(frame_times),
            )
        times = [moment for moment, _ in kept]
        first = times[0]
        return [
            kept[
                max(
                    0,
                    bisect.bisect_right(times, first + moment + _FRAME_TIME_EPSILON_MS)
                    - 1,
                )
            ][1]
            for moment in moments
        ]

    @staticmethod
    def extract_storyboard_frames(
        file_path: str, count: int, handle: Optional[BinaryIO] = None
    ) -> List[Image.Image]:
        """*count* evenly spaced frames of a video, as RGB images, or ``[]``.

        Tile ``i`` is the frame on screen ``i / (count - 1)`` of the clip's
        length after its first frame (``storyboard_moments``), the length
        being its frame count over its frame rate, as ``describe`` reports it.
        All or nothing: a strip with one tile missing would put every later
        tile at the wrong time, so if any tile cannot be read the whole strip
        is refused, with a warning naming the file and the moment.
        A clip of up to ``STORYBOARD_READ_THROUGH_MAX_FRAMES`` is read straight
        through (see there); a longer one is sought tile by tile. Either way a
        clip whose frames carry no usable times gets no strip, since no tile
        could be placed on its timeline. An HDR clip's tiles are tone-mapped
        (``tone_mapped``), at the strip's height. *handle* as for
        ``capture_source``.
        """
        cap = VideoUtils.open_capture(file_path, handle)
        try:
            if not cap.isOpened():
                logger.warning("Storyboard: could not open video %s", file_path)
                return []
            # WebM and MKV may report an estimate here, 0 when there is none.
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            fps = cap.get(cv2.CAP_PROP_FPS)
            if total <= 1 or not fps > 0:
                logger.warning(
                    "Storyboard: %s reports %d frame(s) at %s fps; no "
                    "storyboard is made",
                    file_path,
                    total,
                    fps,
                )
                return []
            moments = VideoUtils.storyboard_moments(total * 1000.0 / fps, count)
            if total <= STORYBOARD_READ_THROUGH_MAX_FRAMES:
                return VideoUtils._read_through_storyboard_frames(
                    file_path, moments, handle
                )
            start = VideoUtils.first_frame_and_time(cap, file_path)
            if start is None:
                logger.warning(
                    "Storyboard: could not read the first frame of %s; no "
                    "storyboard is made",
                    file_path,
                )
                return []
            first = start[1]
            if first is None:
                logger.warning(
                    "Storyboard: %s has no usable frame times; no storyboard is made",
                    file_path,
                )
                return []
            frames = {}
            tile_times = []
            for moment in moments:
                found = VideoUtils.frame_at(
                    cap, file_path, first + moment, handle=handle
                )
                if found is None:
                    logger.warning(
                        "Storyboard: could not read the frame at %.0f ms of %s; "
                        "no storyboard is made",
                        moment,
                        file_path,
                    )
                    return []
                frame, landed = found
                frames.setdefault(landed, frame)
                tile_times.append(landed)
        finally:
            cap.release()
        return VideoUtils._storyboard_tiles(file_path, frames, tile_times, handle)

    @staticmethod
    def _storyboard_tiles(
        file_path: str,
        frames: Dict[float, np.ndarray],
        tile_times: List[float],
        handle: Optional[BinaryIO],
    ) -> List[Image.Image]:
        """The RGB image of each tile, *frames* holding the frame at each time."""
        # Imported here: image_utils imports this module.
        from pixlstash.utils.image_processing.image_utils import (
            STORYBOARD_TILE_HEIGHT,
        )

        frames = VideoUtils.tone_mapped(
            file_path, frames, handle, max_height=STORYBOARD_TILE_HEIGHT
        )
        images = {}
        while frames:  # each full-size frame is let go once it is converted
            moment, frame = frames.popitem()
            images[moment] = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        return [images[moment] for moment in tile_times]

    @staticmethod
    def _read_through_storyboard_frames(
        file_path: str, moments: List[float], handle: Optional[BinaryIO]
    ) -> List[Image.Image]:
        """The storyboard frames of a short clip, read in order, or ``[]``.

        One pass notes when each frame that can really be decoded shows, so
        every tile is the frame at its moment and the last tile the clip's
        true final frame; a second keeps the tiles' frames.
        """
        cap = VideoUtils.open_capture(file_path, handle)
        try:
            times = []
            while cap.grab():
                times.append(
                    VideoUtils._next_frame_time(cap, times[-1] if times else 0.0)
                )
            if times and VideoUtils._read_stopped_early(
                cap, times[-1], times[0] + moments[-1]
            ):
                logger.warning(
                    "Storyboard: could not read past %.0f ms of %s; no "
                    "storyboard is made",
                    times[-1] - times[0],
                    file_path,
                )
                return []
        finally:
            cap.release()
        tile_indices = VideoUtils.storyboard_frame_indices(times, moments, file_path)
        if not tile_indices:
            return []
        wanted = set(tile_indices)
        frames = {}
        cap = VideoUtils.open_capture(file_path, handle)
        try:
            for idx in range(max(wanted) + 1):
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
                        len(times),
                        file_path,
                    )
                    return []
                if frame is not None:
                    frames[times[idx]] = frame
        finally:
            cap.release()
        tile_times = [times[idx] for idx in tile_indices]
        return VideoUtils._storyboard_tiles(file_path, frames, tile_times, handle)

    @staticmethod
    def extract_representative_video_frames(
        file_path: str, count: int = 3
    ) -> List[Image.Image]:
        """
        Extract ``count`` evenly spaced frames from a video (e.g. start, middle, end).

        The frames are spaced along the clip's own timeline, by
        ``frames_by_number``, so on a clip whose frame rate varies, a GIF
        whose frames last different times included, the middle frame is the
        one shown halfway through and the last is the final frame.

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
        if total_frames <= 0:
            cap.release()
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

        try:
            frames = VideoUtils.frames_by_number(cap, file_path, indices)
        finally:
            cap.release()
        return [
            Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            for _, frame in frames
        ]
