"""Read and write a file's EXIF orientation tag without touching its pixels.

Rotating a photo is a *correction*, not a new picture, and the whole decoding
stack already honours the orientation tag: every read path in
:mod:`~pixlstash.utils.image_processing.image_utils` runs
``ImageOps.exif_transpose`` (thumbnails, the ML loaders, the plugin pipeline),
and browsers apply it to the full-size original they are served. So the
cheapest correct rotate is to change the tag and leave the bitmap alone.

**Container surgery, never a re-encode.** Both writers here splice the metadata
block and copy every other byte through:

* JPEG - ``piexif.insert``, which rewrites the APP1 segment only.
* PNG - the ``eXIf`` chunk (PNG spec 1.5.0, 2017), inserted before ``IDAT``.

That is not merely faster than a Pillow round-trip, it is the only *safe*
option. A round-trip re-encodes a JPEG (generational loss on every rotate) and
silently drops PNG text chunks unless every one is threaded back through by
hand - and those chunks are ``metadata["png"]["workflow"]`` / ``["prompt"]``,
how this library recovers ComfyUI provenance
(:mod:`pixlstash.utils.comfyui_utilities`). Surgery cannot lose them because it
never parses them.

**Formats: JPEG and PNG, and only ONE of them is turned by the browser.**
An in-place rotate is only correct if *every* renderer agrees with it, and two
of them are outside this codebase: the backend transposes on decode, while the
browser paints the full-size original itself. Re-measured on 2026-08-18, by
writing a tag with the functions below and reading back ``naturalWidth`` /
``naturalHeight`` in each engine:

===========  ==================  =============  =============  ==========
Format       Writer              Backend        Chromium 148   Firefox 150
===========  ==================  =============  =============  ==========
JPEG         ``piexif.insert``   honours        honours        honours
PNG          ``eXIf`` chunk      honours        **ignores**    **ignores**
WebP         ``piexif.insert``   honours        **ignores**    **ignores**
===========  ==================  =============  =============  ==========

**The PNG row said "honours" on both engines until 2026-08-18, and it was
wrong.** Nothing checked it, so a rotated PNG shipped showing a turned thumbnail
beside an unturned full view - and a ComfyUI library is around five-sixths PNG,
so that was most of the feature. PNG is kept here anyway, because the answer is
not to stop turning PNGs but to stop asking the browser to: the media route
(``routes/pictures/_serving.py``) serves any format outside its
``BROWSER_ORIENTED_FORMATS`` already transposed, disk-cached beside the original
and invalidated by the source's own mtime. The write below stays a metadata
splice, so the rotate stays instant, lossless and undoable.

WebP is still excluded, and for a different reason than it used to be. The
write works perfectly - piexif 1.1.3 handles WebP despite its docstring - and
the serving path above would render it correctly too. It is excluded because
nothing has re-measured whether Pillow round-trips a WebP faithfully enough to
be worth it, and because six pictures in this library are WebP. **Re-run the
measurement rather than the reasoning before moving any row of that table.**
TIFF is out for the ordinary reason - its orientation lives in its own IFD and
nothing here writes that.

Anything not listed falls back to producing a rotated *copy*.
:func:`supports_in_place_rotation` is the one place that answers "can this file
be rotated in place".
"""

from __future__ import annotations

import os
import shutil
import struct
import tempfile
import zlib
from io import BytesIO

import piexif
from PIL import Image, ImageOps, PngImagePlugin

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.atomic_write import replace_file
from pixlstash.utils.path_utils import require_regular_file

logger = get_logger(__name__)

# Standard TIFF/EXIF tag id for the Orientation field.
ORIENTATION_TAG = 0x0112

# The unrotated, unmirrored default, and the value assumed for any file that
# carries no orientation at all.
ORIENTATION_NORMAL = 1

ROTATE_CW = "cw"
ROTATE_CCW = "ccw"
ROTATE_180 = "180"
ROTATE_DIRECTIONS = (ROTATE_CW, ROTATE_CCW, ROTATE_180)

# Composing a 90° clockwise display rotation onto an existing orientation.
#
# The eight orientations are the dihedral group of the square, so a rotation
# permutes them in two 4-cycles - the unmirrored 1→6→3→8 and the mirrored
# 2→7→4→5. The table is *derived*, not remembered: the mirrored cycle is easy
# to get backwards by hand, and getting it backwards would flip mirrored photos
# the wrong way while every ordinary photo kept working.
# ``tests/test_orientation.py::test_rotation_table_matches_pillow`` rebuilds it
# by rotating a real tagged image through Pillow and re-identifying the result,
# so a wrong entry fails the build rather than shipping.
_ROTATE_CW_STEP = {1: 6, 2: 7, 3: 8, 4: 5, 5: 2, 6: 3, 7: 4, 8: 1}
_ROTATE_CCW_STEP = {after: before for before, after in _ROTATE_CW_STEP.items()}

# Extensions whose container we can splice an orientation into.
_IN_PLACE_EXTENSIONS = {".jpg", ".jpeg", ".mpo", ".png"}

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8"

# Chunks that Pillow adds to a PNG's ``info`` only once it has decoded the
# pixels, when they come after them, and that ``getexif`` reads from there:
# EXIF itself, and an orientation in a raw EXIF profile or XMP text.
_PNG_LATE_METADATA_CHUNKS = {b"eXIf", b"tEXt", b"zTXt", b"iTXt"}

# The whole file is read into memory and then copied once more into the spliced
# output, so peak cost is ~2x the file. That runs on the single DB writer thread
# inside the rotate's transaction, so an unbounded file does not merely use
# memory - it stalls every other write in the product for as long as it takes.
# 512 MiB is far above any photograph and far below the point where that stall
# is measurable in minutes.
MAX_IN_PLACE_BYTES = 512 * 1024 * 1024


def rotate_orientation(current: int, direction: str) -> int:
    """Return the orientation showing *current* turned a quarter (or half) turn.

    Args:
        current: The file's existing orientation, 1-8. Anything outside that
            range - including the ``0`` some cameras write - is treated as
            :data:`ORIENTATION_NORMAL`, matching what every decoder does with it.
        direction: One of :data:`ROTATE_DIRECTIONS`.

    Returns:
        The orientation value to store, 1-8.

    Raises:
        ValueError: If *direction* is not a known direction.
    """
    if direction not in ROTATE_DIRECTIONS:
        raise ValueError(
            f"Unknown rotation direction {direction!r}; expected one of {ROTATE_DIRECTIONS}"
        )
    if current not in _ROTATE_CW_STEP:
        current = ORIENTATION_NORMAL
    if direction == ROTATE_CW:
        return _ROTATE_CW_STEP[current]
    if direction == ROTATE_CCW:
        return _ROTATE_CCW_STEP[current]
    return _ROTATE_CW_STEP[_ROTATE_CW_STEP[current]]


def supports_in_place_rotation(file_path: str) -> bool:
    """Whether *file_path* can be rotated in place: right container, sane size.

    The caller uses this to choose between the in-place rotate and producing a
    rotated copy, so it answers from the *name* wherever it can - the choice has
    to be made per picture, in bulk, before anything is opened.

    The size check is therefore best-effort by design: a path that does not
    exist yet (or cannot be stat-ed) is judged on its extension alone, because
    this is also the oracle the API and the UI consult about pictures they are
    only naming. The real enforcement is in :func:`write_orientation`, which
    refuses regardless.
    """
    if not _extension_supported(file_path):
        return False
    try:
        return os.path.getsize(file_path) <= MAX_IN_PLACE_BYTES
    except OSError:
        return True


def _extension_supported(file_path: str) -> bool:
    """Whether the name alone says this container can carry an orientation.

    Kept apart from the size question so each refusal in :func:`write_orientation`
    can name its actual reason - "this format has no writer" and "this file is too
    big" are different problems, and reporting the first for the second sends
    whoever reads the log looking at the wrong thing.
    """
    if not file_path:
        return False
    return os.path.splitext(file_path)[1].lower() in _IN_PLACE_EXTENSIONS


def read_orientation(file_path: str) -> int:
    """Return the orientation stored in *file_path*, or 1 when it has none.

    Never raises: an unreadable or orientation-less file is reported as
    :data:`ORIENTATION_NORMAL`, which is what the decoders assume anyway.
    """
    try:
        require_regular_file(file_path)
        with Image.open(file_path) as img:
            value = (readable_exif(img) or {}).get(ORIENTATION_TAG, ORIENTATION_NORMAL)
    except Exception as exc:
        logger.debug(
            "Could not read EXIF orientation from %s (%s); assuming %d",
            file_path,
            exc,
            ORIENTATION_NORMAL,
        )
        return ORIENTATION_NORMAL
    try:
        value = int(value)
    except (TypeError, ValueError):
        logger.warning(
            "Ignoring non-numeric EXIF orientation %r in %s; assuming %d",
            value,
            file_path,
            ORIENTATION_NORMAL,
        )
        return ORIENTATION_NORMAL
    if value not in _ROTATE_CW_STEP:
        logger.warning(
            "Ignoring out-of-range EXIF orientation %d in %s; assuming %d",
            value,
            file_path,
            ORIENTATION_NORMAL,
        )
        return ORIENTATION_NORMAL
    return value


#: What Pillow's ``getexif()`` raises for an EXIF block it cannot parse:
#: ``SyntaxError`` for a TIFF header that is not one, ``struct.error`` for a
#: block cut short, ``ValueError`` for a PNG ``Raw profile type exif`` that is
#: not hex.
EXIF_PARSE_ERRORS = (SyntaxError, struct.error, ValueError)

#: What Pillow's ``Exif.tobytes()`` raises for a block that parses but holds a
#: value its tag's type cannot write, such as text in a ``SHORT`` tag.
#: ``ImageOps.exif_transpose`` writes the turned block back, so it raises them
#: too.
EXIF_WRITE_ERRORS = (struct.error, TypeError, AttributeError)


def _warn_exif_does_not_parse(img: Image.Image, exc: Exception) -> None:
    logger.warning(
        "EXIF in %s does not parse (%s: %s); shown as stored",
        getattr(img, "filename", "") or "an in-memory image",
        type(exc).__name__,
        exc,
    )


def readable_exif(img: Image.Image) -> Image.Exif:
    """``img.getexif()``, or an empty block when its EXIF does not parse.

    Such a block holds no orientation, so the picture is shown as stored.

    Pillow's PNG ``getexif`` decodes the pixels first, to reach any metadata
    chunk stored after them. A PNG not decoded yet that has no such chunk is
    read without that decode, which could not change the result.
    """
    try:
        if (
            isinstance(img, PngImagePlugin.PngImageFile)
            and img.tile
            and "exif" not in img.info
            and not _png_has_late_metadata(img.fp)
        ):
            return Image.Image.getexif(img)
        return img.getexif()
    except EXIF_PARSE_ERRORS as exc:
        _warn_exif_does_not_parse(img, exc)
        return Image.Exif()


def exif_transposed(img: Image.Image) -> Image.Image:
    """``ImageOps.exif_transpose(img)``, or a copy of *img* as stored and
    without its EXIF block when that does not parse, as for an image without
    one. A block that parses but does not write back gives a turned copy whose
    block holds no tags."""
    try:
        exif = img.getexif()
        # Pillow parses the block once per image and answers every later
        # getexif() from that parse, so only the first read raises, and its
        # JPEG reader may have made that read on open. A fresh parse of the
        # bytes getexif() reads raises whatever read them first.
        raw = img.info.get("exif")
        if raw is None and "Raw profile type exif" in img.info:
            raw = bytes.fromhex(
                "".join(img.info["Raw profile type exif"].split("\n")[3:])
            )
        if raw is not None:
            Image.Exif().load(raw)
    except EXIF_PARSE_ERRORS as exc:
        _warn_exif_does_not_parse(img, exc)
        copy = img.copy()
        copy.info.pop("exif", None)
        copy.info.pop("Raw profile type exif", None)
        return copy
    try:
        return ImageOps.exif_transpose(img)
    except EXIF_WRITE_ERRORS as exc:
        logger.warning(
            "EXIF in %s does not write back (%s: %s); turned without its tags",
            getattr(img, "filename", "") or "an in-memory image",
            type(exc).__name__,
            exc,
        )
    # Turn a copy whose block holds the orientation alone. Pillow writes that
    # one back, and takes the orientation out of the XMP as it does. The
    # orientation can be stored as a float, which a SHORT cannot hold.
    bare = img.copy()
    block = _exif_payload(int(exif[ORIENTATION_TAG]))
    if "exif" in bare.info:
        bare.info["exif"] = block
    else:
        # The only other key Pillow writes the turned block back into.
        bare.info["Raw profile type exif"] = f"\nexif\n{len(block):8}\n{block.hex()}\n"
    return ImageOps.exif_transpose(bare)


def opens_upright(image_format: str | None) -> bool:
    """Whether Pillow applies the EXIF orientation of *image_format* itself.

    Its TIFF reader reports the shown size on open and turns the pixels as it
    loads them, while the tag still reads 5-8 until then. A TIFF's ``size``,
    and the ``Picture.width``/``height`` stored from it, are already as shown,
    so turning it by the tag again turns it twice. A stored ``format`` of
    ``TIF`` is a TIFF too: the quality stage takes a missing format from the
    file's extension.
    """
    return (image_format or "").upper() in ("TIFF", "TIF")


def shown_box(box: list, orientation: int, width: int, height: int) -> list[int]:
    """Return *box*, in the frame of a file's pixels, as the picture is shown.

    The moves ``ImageOps.exif_transpose`` makes on the pixels, clamped to the
    size the picture is shown at.

    Args:
        box: ``[x1, y1, x2, y2]`` in the file's own frame.
        orientation: The file's EXIF orientation, 1-8.
        width: Width of the file's pixels, before the orientation is applied.
        height: Height of the file's pixels, before the orientation is applied.
    """
    x1, y1, x2, y2 = (int(value) for value in box)
    if orientation in (5, 6, 7, 8):
        x1, y1, x2, y2 = y1, x1, y2, x2
        width, height = height, width
    if orientation in (2, 3, 6, 7):
        x1, x2 = width - x2, width - x1
    if orientation in (3, 4, 7, 8):
        y1, y2 = height - y2, height - y1
    return [
        min(max(x1, 0), width),
        min(max(y1, 0), height),
        min(max(x2, 0), width),
        min(max(y2, 0), height),
    ]


def write_orientation(file_path: str, orientation: int) -> None:
    """Write *orientation* into *file_path*, leaving its pixel data untouched.

    The write is atomic: the spliced bytes go to a sibling temp file which is
    then :func:`os.replace`-d over the original, so an interrupted rotate leaves
    the user's photo intact rather than truncated.

    Args:
        file_path: A JPEG or PNG - see :func:`supports_in_place_rotation`.
        orientation: The value to store, 1-8.

    Raises:
        ValueError: If *orientation* is out of range or the format has no
            in-place writer.
        OSError: If the file cannot be read or replaced.
    """
    if orientation not in _ROTATE_CW_STEP:
        raise ValueError(f"EXIF orientation must be 1-8, got {orientation!r}")
    if not _extension_supported(file_path):
        raise ValueError(
            f"No in-place orientation writer for {file_path!r}; "
            f"supported extensions are {sorted(_IN_PLACE_EXTENSIONS)}"
        )

    size = os.path.getsize(file_path)
    if size > MAX_IN_PLACE_BYTES:
        raise ValueError(
            f"Refusing to rotate {file_path!r} in place: {size} bytes exceeds the "
            f"{MAX_IN_PLACE_BYTES}-byte limit. The whole file is buffered twice on "
            f"the DB writer thread, so a larger one stalls every other write."
        )

    with open(file_path, "rb") as handle:
        # Bounded, not a bare read(): the getsize above is a moment earlier, and
        # a file that grows in between would otherwise be read in full anyway.
        # Reading one byte past the limit is what makes the check the real one.
        original = handle.read(MAX_IN_PLACE_BYTES + 1)
    if len(original) > MAX_IN_PLACE_BYTES:
        raise ValueError(
            f"Refusing to rotate {file_path!r} in place: it grew past the "
            f"{MAX_IN_PLACE_BYTES}-byte limit while being read"
        )

    # Trust the bytes, not the name. The extension gate above is what the API and
    # UI consult in bulk, but a file *named* .jpg whose content is something else
    # would otherwise reach piexif, which reads a non-JPEG argument as a FILENAME
    # and raises `OSError: File name too long: b'<the entire file>'` - putting the
    # file's contents into the exception, and from there into the application log.
    if not original.startswith((_PNG_SIGNATURE, _JPEG_SIGNATURE)):
        raise ValueError(
            f"Refusing to rotate {file_path!r} in place: its contents are neither "
            f"PNG nor JPEG despite its extension"
        )

    if original.startswith(_PNG_SIGNATURE):
        updated = _png_with_orientation(original, orientation)
    else:
        updated = _jpeg_with_orientation(original, orientation, file_path)

    # A predictable sibling name opened with plain open(..., "wb") follows a
    # symlink: anyone able to write to the pictures directory could pre-plant
    # `<photo>.rotate.tmp` pointing anywhere, and this would overwrite the target
    # AND then rename the symlink over the user's photo, destroying the original.
    # mkstemp picks an unpredictable name and opens O_CREAT|O_EXCL, which refuses
    # to follow or reuse anything already there. Vaults live on synced and network
    # folders, so "they can already write there" is not the same as "this is safe".
    directory = os.path.dirname(os.path.abspath(file_path))
    handle_fd, temp_path = tempfile.mkstemp(dir=directory, suffix=".rotate.tmp")
    try:
        with os.fdopen(handle_fd, "wb") as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
            # Inside the `with`, so the ownership change goes through the open
            # descriptor rather than the name. Nothing can be substituted for a
            # descriptor we already hold.
            _carry_file_identity(file_path, temp_path, handle.fileno())
        replace_file(temp_path, file_path)
    except Exception:
        # Leaving a stray temp beside a user's photo would show up in their
        # folder and in the next scan, so clean up before re-raising.
        try:
            os.unlink(temp_path)
        except OSError as cleanup_exc:
            logger.warning(
                "Could not remove temp file %s after a failed orientation "
                "write (%s); it may appear in the next folder scan",
                temp_path,
                cleanup_exc,
            )
        raise


def png_text_after_turn(before: dict, after: dict) -> dict:
    """The str values of *after*, the info of a PNG ``exif_transpose`` turned.

    The turn hands back the text it edits (the XMP) as a plain ``str``, which
    ``PngInfo.add_text`` writes as ``tEXt``; a value that was an ``iTXt`` in
    *before* is wrapped again with its language tag and translated keyword.
    """
    text = {}
    for key, value in after.items():
        if not isinstance(value, str):
            continue
        was = before.get(key)
        if isinstance(was, PngImagePlugin.iTXt):
            value = PngImagePlugin.iTXt(value, was.lang, was.tkey)
        text[key] = value
    return text


def _carry_file_identity(
    source_path: str, temp_path: str, temp_fd: int | None = None
) -> None:
    """Give the replacement everything about the original except its mtime.

    ``os.replace`` keeps the *replacement's* metadata, and ``mkstemp`` creates a
    0600 file owned by the server process - so without this a rotate would
    quietly tighten the photo's permissions, drop its extended attributes (Finder
    tags, `user.*` labels) and, on a multi-user vault, change who owns it. This
    change's whole premise is that a rotate preserves everything but one
    enumerated value, and file metadata is part of "everything".

    **mtime is deliberately NOT preserved.** ``copystat`` carries it, and we undo
    that: the bytes genuinely changed, and
    ``ImageUtils._extract_embedded_metadata_cached`` is an ``lru_cache`` keyed on
    ``(path, mtime)``, so restoring the old stamp would serve the pre-rotate EXIF
    out of cache for as long as the entry lived.

    Ownership is best-effort by design: ``chown`` needs privilege the server
    usually does not have, and failing to change it is the *normal* case on a
    single-user install, where the file is already owned correctly.

    Not preserved, and not fixable here: **hard links**. ``os.replace`` gives the
    path a new inode, so other links to the old one keep the pre-rotate bytes.
    Writing in place would preserve them and give up atomicity, which would trade
    a rare surprise for a way to truncate someone's photo.
    """
    try:
        # mode + flags + xattrs (Linux) + times; the times are re-stamped below.
        shutil.copystat(source_path, temp_path)
    except OSError as exc:
        logger.warning(
            "Could not carry file metadata from %s onto the rotated copy (%s); "
            "the photo keeps its contents but may lose extended attributes or "
            "revert to default permissions",
            source_path,
            exc,
        )
    try:
        source_stat = os.stat(source_path)
        if temp_fd is not None:
            # Through the descriptor we opened, not the name: `os.chown` follows
            # symlinks, and a name can be substituted between the two calls.
            os.fchown(temp_fd, source_stat.st_uid, source_stat.st_gid)
        else:
            os.chown(temp_path, source_stat.st_uid, source_stat.st_gid)
    except (OSError, AttributeError) as exc:
        # Expected without privilege, and on platforms with no chown at all.
        logger.debug(
            "Could not carry ownership of %s onto the rotated copy: %s",
            source_path,
            exc,
        )
    try:
        os.utime(temp_path)  # now: the content really did change
    except OSError as exc:
        logger.warning(
            "Could not stamp the rotated %s with the current time (%s); a cache "
            "keyed on (path, mtime) may serve its pre-rotate metadata",
            source_path,
            exc,
        )


def _exif_payload(orientation: int) -> bytes:
    """A minimal TIFF/EXIF block carrying nothing but the orientation."""
    exif = Image.Exif()
    exif[ORIENTATION_TAG] = orientation
    return exif.tobytes()


def _jpeg_with_orientation(data: bytes, orientation: int, file_path: str) -> bytes:
    """Return *data* with its APP1 EXIF segment carrying *orientation*.

    Every other EXIF field the photo already carries is preserved - camera,
    lens, timestamps, GPS - because the existing block is loaded and edited
    rather than replaced. That matters beyond politeness:
    ``ImageUtils.extract_created_at_from_metadata`` reads ``DateTimeOriginal``
    out of it to date the picture. A block piexif cannot parse goes to
    :func:`_jpeg_with_pillow_exif`.
    """
    try:
        exif_dict = piexif.load(data)
    except Exception as exc:
        logger.warning(
            "EXIF in %s does not parse in piexif (%s: %s); rotated keeping the "
            "tags Pillow reads",
            file_path,
            type(exc).__name__,
            exc,
        )
        return _jpeg_with_pillow_exif(data, orientation, file_path)

    exif_dict.setdefault("0th", {})[piexif.ImageIFD.Orientation] = orientation
    # A thumbnail embedded in the EXIF is a second, stale copy of the image that
    # some viewers prefer over the real one; piexif re-emits it unrotated, so
    # dropping it is what keeps the file self-consistent after a rotate.
    exif_dict["thumbnail"] = None
    exif_dict.pop("1st", None)
    return _jpeg_with_exif(data, piexif.dump(exif_dict))


def _jpeg_with_pillow_exif(data: bytes, orientation: int, file_path: str) -> bytes:
    """Return *data* with the EXIF block Pillow reads from it, carrying
    *orientation*.

    Pillow leaves out the tags it cannot read and writes no thumbnail. When it
    cannot carry the block through, the block holds the orientation alone.
    """
    try:
        with Image.open(BytesIO(data)) as img:
            raw = img.info["exif"]
        # Parsed afresh: getexif() can answer from a failed parse made on open
        # (see exif_transposed).
        exif = Image.Exif()
        exif.load(raw)
        exif[ORIENTATION_TAG] = orientation
        return _jpeg_with_exif(data, exif.tobytes())
    except Exception as exc:
        # Broad: a malformed block fails here in several ways, such as
        # SyntaxError for a header that is not TIFF, OverflowError for an
        # out-of-range IFD pointer, and struct.error when the block Pillow
        # writes outgrows an APP1 segment.
        logger.warning(
            "EXIF in %s does not carry through a rotate in Pillow either "
            "(%s: %s); rotated with the orientation alone",
            file_path,
            type(exc).__name__,
            exc,
        )
        return _jpeg_with_exif(data, _exif_payload(orientation))


def _jpeg_with_exif(data: bytes, block: bytes) -> bytes:
    """Return *data* with *block* as its APP1 EXIF segment."""
    # piexif.insert writes to its third argument and returns nothing; handed
    # bytes with no sink it raises instead of returning the new data.
    sink = BytesIO()
    piexif.insert(block, data, sink)
    return sink.getvalue()


def _iter_png_chunks(data: bytes):
    """Yield ``(type, body)`` for each chunk in a PNG, in file order."""
    position = len(_PNG_SIGNATURE)
    total = len(data)
    while position + 8 <= total:
        (length,) = struct.unpack(">I", data[position : position + 4])
        chunk_type = data[position + 4 : position + 8]
        body_start = position + 8
        body_end = body_start + length
        if body_end + 4 > total:
            raise ValueError(
                f"Truncated PNG: chunk {chunk_type!r} claims {length} bytes but "
                f"only {total - body_start} remain"
            )
        yield chunk_type, data[body_start:body_end]
        position = body_end + 4


def _png_has_late_metadata(fp) -> bool:
    """Whether a metadata chunk follows the first ``IDAT`` of the PNG in *fp*.

    Reads only the 8-byte chunk headers, and puts *fp* back where it was. A
    file that ends before ``IEND`` answers ``True``, so Pillow's decode handles
    it.
    """
    start = fp.tell()
    try:
        fp.seek(len(_PNG_SIGNATURE))
        seen_pixels = False
        while True:
            header = fp.read(8)
            if len(header) < 8:
                return True
            length, chunk_type = struct.unpack(">I4s", header)
            if chunk_type == b"IEND":
                return False
            if chunk_type == b"IDAT":
                seen_pixels = True
            elif seen_pixels and chunk_type in _PNG_LATE_METADATA_CHUNKS:
                return True
            fp.seek(length + 4, os.SEEK_CUR)
    finally:
        fp.seek(start)


def _png_with_orientation(data: bytes, orientation: int) -> bytes:
    """Return *data* with an ``eXIf`` chunk carrying *orientation*.

    The ``IDAT`` chunks - the compressed pixels - are copied through byte for
    byte, as are ``tEXt``/``iTXt`` (the ComfyUI prompt and workflow), ``iCCP``
    and everything else. Only the ``eXIf`` chunk is replaced, and it is placed
    before the first ``IDAT`` as the spec requires.
    """
    payload = _png_exif_body(data, orientation)
    out = bytearray(data[: len(_PNG_SIGNATURE)])
    written = False

    def emit(chunk_type: bytes, body: bytes) -> None:
        out.extend(struct.pack(">I", len(body)))
        out.extend(chunk_type)
        out.extend(body)
        out.extend(struct.pack(">I", zlib.crc32(chunk_type + body)))

    for chunk_type, body in _iter_png_chunks(data):
        if chunk_type == b"eXIf":
            continue  # replaced below
        if chunk_type == b"IDAT" and not written:
            emit(b"eXIf", payload)
            written = True
        emit(chunk_type, body)

    if not written:
        raise ValueError("Not a usable PNG: no IDAT chunk to place an eXIf before")
    return bytes(out)


def _png_exif_body(data: bytes, orientation: int) -> bytes:
    """The body of the ``eXIf`` chunk that gives the PNG *data* *orientation*.

    The PNG's own block is edited, so every other tag is kept, as in a JPEG.
    A PNG without one, or whose block does not parse or write back, gets the
    orientation alone. The body is the TIFF block without the ``Exif`` prefix
    that opens a JPEG's block: an ``eXIf`` chunk does not carry it, and piexif,
    which dates the picture, cannot read a chunk that does.
    """
    existing = next(
        (body for chunk_type, body in _iter_png_chunks(data) if chunk_type == b"eXIf"),
        None,
    )
    exif = Image.Exif()
    try:
        if existing is not None:
            exif.load(existing)
        exif[ORIENTATION_TAG] = orientation
        block = exif.tobytes()
    # OverflowError: tobytes() follows a sub-IFD offset too large to seek to.
    except EXIF_PARSE_ERRORS + EXIF_WRITE_ERRORS + (OverflowError,) as exc:
        logger.warning(
            "EXIF in a rotated PNG does not parse or write back (%s: %s); "
            "it keeps the orientation alone",
            type(exc).__name__,
            exc,
        )
        block = _exif_payload(orientation)
    return block.removeprefix(b"Exif\x00\x00")
