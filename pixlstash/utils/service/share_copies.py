"""Share-ready copies of pictures, written into a staging folder (#2417).

Every way of sharing a picture from the desktop - the Share dialog, copying as
files, dragging out, sending to a folder - hands over a copy made here, never
the vault's own file. See the "Share copies" paragraph in
``docs/backend_architecture.md`` §5 and ``docs/integration_architecture.md`` §2.5.

**Where copies go.** ``<config dir>/share-copies/<batch>/``, beside
``server-config.json`` like the hub and the managed model store. The Electron
main process starts the backend with ``--server-config`` and so already knows
that root without being told by the renderer; it checks every path it is handed
is inside it (``shareCopiesRoot()`` in ``electron/src/config.ts``). A test
Server on a temp config dir gets its own root for the same reason.

**How long they live.** A receiving app may read a dropped or pasted file long
after the gesture, so a batch outlives it; :func:`sweep_share_copies` removes
batches older than :data:`SHARE_COPY_MAX_AGE_SECONDS` at start-up and before
every new batch. :func:`sweep_share_links` does the same for the links inside a
library, when that library is opened. The receiving app may also be an editor,
which then saves into the batch folder: a file PixlStash did not put there
(:data:`BATCH_RECORD` says what it did) keeps the folder.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
from collections.abc import Callable, Iterator
import time
import uuid
from io import BytesIO

from PIL import Image, PngImagePlugin

from pixlstash.pixl_logging import get_logger
from pixlstash.startup_permissions import makedirs_private
from pixlstash.trusted_sqlite import create_private_directory
from pixlstash.utils.image_processing.colour_profile import convert_for_display
from pixlstash.utils.image_processing.generation_data import strip_generation_data
from pixlstash.utils.image_processing.orientation import (
    EXIF_WRITE_ERRORS,
    exif_transposed,
    png_text_after_turn,
    readable_exif,
)
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.media_files import SUPPORTED_MEDIA_EXTS
from pixlstash.utils.path_utils import real_path
from pixlstash.utils.service.export_utils import (
    safe_archive_stem,
    _unique_export_stem,
)
from pixlstash.utils.watermark import apply_watermark

logger = get_logger(__name__)

SHARE_COPIES_DIRNAME = "share-copies"
# Inside a library: where its originals are hard-linked under their share names
# (``link_originals``). A link only works within one drive, and the library's
# drive is the one its originals are on. Every walk of a picture tree skips
# dot-folders (``is_hidden_entry``, the root watcher), so nothing here is ever
# read back as a picture. Electron trusts a file by this shape:
# ``.../.pixlstash-share/<batch>/<name>`` (``requireShareCopyPaths``).
SHARE_LINKS_DIRNAME = ".pixlstash-share"
# In each folder of a batch: ``{name: [size, mtime]}`` of the files put in it.
BATCH_RECORD = ".pixlstash-batch.json"

# ponytail: swept at start-up and on each new batch, not on a timer, so an
# idle app keeps its last batch until the next share or restart.
SHARE_COPY_MAX_AGE_SECONDS = 12 * 60 * 60

FILE_NAMES_ORIGINAL = "original"
FILE_NAMES_PIXLSTASH = "pixlstash"
# ``PixlStash-2026-10-24-14.22.42.png``, ``-2`` on only where two share a
# second: what a drag or a copy names every file (owner ruling, #2420).
FILE_NAMES_MADE = "made"

# What a copy says about its generation data.
METADATA_REMOVED = "removed"
METADATA_KEPT = "kept"
# A format the stripper does not handle (videos, GIF, TIFF, HEIC, AVIF, BMP):
# the copy is the original file, whatever it carries.
METADATA_UNCHANGED = "unchanged"

# What a file manager leaves in any folder it shows (view settings, a thumbnail
# cache), and an office suite's note of who has a file open. None of it is
# somebody's work. Anything less certain counts as a person's file.
_LITTER_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})
_LOCK_FILE = re.compile(r"\.~lock\..*#")
# Folders a sweep has said it keeps, so the log names each once per start.
_logged_kept: set[str] = set()

_REENCODE_FORMATS = {"JPEG", "PNG", "WEBP"}
_REENCODE_EXT = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}


def share_copies_root(config_dir: str) -> str:
    """The staging root for a server whose config file lives in *config_dir*."""
    return os.path.join(config_dir, SHARE_COPIES_DIRNAME)


def share_links_root(image_root: str) -> str:
    """Where *image_root*'s originals are hard-linked for a drag or a copy."""
    return os.path.join(image_root, SHARE_LINKS_DIRNAME)


def sweep_share_copies(
    root: str, max_age_seconds: float = SHARE_COPY_MAX_AGE_SECONDS
) -> int:
    """Remove batches under *root* older than *max_age_seconds*; return how many.

    Only directories named like a batch (32 hex digits) are touched, so a root
    that somehow holds anything else loses nothing. A batch some app saved a
    file in is kept however old it is, and logged once per start.
    """
    try:
        entries = list(os.scandir(root))
    except FileNotFoundError:
        return 0
    except OSError as exc:
        logger.warning("Could not list share copies in %s: %s", root, exc)
        return 0
    cutoff = time.time() - max_age_seconds
    removed = 0
    for entry in entries:
        if not _is_batch_name(entry.name):
            continue
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if entry.stat().st_mtime >= cutoff:
                continue
            persons_file = _persons_file(entry.path)
            if persons_file is not None:
                log_kept_once(entry.path, persons_file)
                continue
            shutil.rmtree(entry.path)
            removed += 1
        except OSError as exc:
            logger.warning("Could not remove share copies %s: %s", entry.path, exc)
    return removed


def sweep_share_links(image_root: str) -> int:
    """:func:`sweep_share_copies` for the links inside the library at *image_root*.

    A link keeps the data of a picture that was since deleted forever, so this
    runs when a library is opened. A share folder that itself leads to another
    folder is left alone: a training job's folder is named like a batch too.
    """
    root = share_links_root(image_root)
    try:
        expected = share_links_root(real_path(image_root))
        actual = real_path(root)
    except OSError as exc:
        # This runs while the app starts: old links that stay cost disk space
        # only, and the next sweep tries again.
        logger.warning("Not sweeping share links %s: %s", root, exc)
        return 0
    if os.path.normcase(actual) != os.path.normcase(expected):
        logger.warning("Not sweeping share links %s: it leads to another folder", root)
        return 0
    return sweep_share_copies(root)


def _persons_file(batch_dir: str) -> str | None:
    """A file in *batch_dir* PixlStash did not put there, or None."""
    try:
        with open(os.path.join(batch_dir, BATCH_RECORD), encoding="utf-8") as fh:
            made = json.load(fh)
    except (OSError, ValueError) as exc:
        logger.debug("No readable record of share copies %s: %s", batch_dir, exc)
        made = None
    for name in files_in(batch_dir):
        if name == BATCH_RECORD:
            continue
        found = os.lstat(os.path.join(batch_dir, name))
        if found.st_nlink > 1:
            # A link whose original is still there: nothing goes with this name.
            continue
        if made is None:
            # Handed out by an older build: only a picture or a video can be ours.
            if (
                os.path.dirname(name)
                or os.path.splitext(name)[1].lower() not in SUPPORTED_MEDIA_EXTS
            ):
                return name
            continue
        size, mtime = made.get(name, (None, 0))
        # A FAT drive keeps times to 2 s.
        if size != found.st_size or abs(mtime - found.st_mtime) > 2:
            return name
    return None


def _record_batch(directory: str) -> None:
    """Write :data:`BATCH_RECORD`: all that is in a batch not yet handed over.

    That includes what a failed copy left, so half a video never counts as
    somebody's file.
    """
    try:
        made = {}
        for entry in os.scandir(directory):
            put = os.stat(entry.path)
            made[entry.name] = [put.st_size, put.st_mtime]
        with open(os.path.join(directory, BATCH_RECORD), "w", encoding="utf-8") as fh:
            json.dump(made, fh)
    except OSError as exc:
        # The copies are good. The sweep then judges the batch by its file types.
        logger.warning("Could not record the share copies in %s: %s", directory, exc)


def files_in(directory: str) -> Iterator[str]:
    """Every file under *directory*, as a relative path, without the litter.

    Litter is what a file manager or a lock leaves (:data:`_LITTER_NAMES`).

    Raises:
        OSError: A folder could not be listed, so what is in it is unknown.
    """

    def refuse(error: OSError) -> None:
        raise error

    for folder, _dirs, names in os.walk(directory, onerror=refuse):
        for name in names:
            if name.lower() not in _LITTER_NAMES and not _LOCK_FILE.fullmatch(name):
                yield os.path.relpath(os.path.join(folder, name), directory)


def log_kept_once(directory: str, name: str) -> None:
    """Say that a sweep keeps *directory* because of *name*, once per start."""
    if directory in _logged_kept:
        return
    _logged_kept.add(directory)
    logger.info(
        "Kept %s past its age: PixlStash neither made nor imported %s in it. "
        "Move the file somewhere else, or delete the folder, when it is not "
        "needed there.",
        directory,
        name,
    )


def make_share_copies(
    pictures: list[dict],
    image_root: str,
    root: str,
    *,
    keep_generation_data: bool = False,
    max_long_edge: int | None = None,
    watermark_bytes: bytes | None = None,
    file_names: str = FILE_NAMES_ORIGINAL,
    link_originals: bool = False,
    link_root: str | None = None,
    resolve_source: Callable[[str | None], str | None],
) -> dict:
    """Write one share-ready copy of each picture into a new batch under *root*.

    Args:
        pictures: ``{"id", "file_path", "original_file_name", "created_at"}``
            per picture, in the order the copies should be named.
        image_root: The vault's image root, to resolve relative file paths.
        root: The staging root (:func:`share_copies_root`).
        keep_generation_data: Leave generation data in. With no resize and no
            watermark the copy is then byte-identical to the original.
        max_long_edge: Shrink images whose longer side exceeds this. Never
            enlarges.
        watermark_bytes: Composite this watermark onto each image.
        file_names: :data:`FILE_NAMES_ORIGINAL` (the imported file's name, or
            for a picture without one when it was made),
            :data:`FILE_NAMES_PIXLSTASH` (the vault's own file name) or
            :data:`FILE_NAMES_MADE` (always when it was made, see
            :func:`_made_name`).
        link_originals: Hand over the originals themselves, generation data and
            all, as hard links under the share names: nothing is copied, so a
            drag of a whole view starts at once (#2420). Overrides resizing,
            watermarking and stripping. Each link goes into *link_root*'s batch
            (the library's drive) or else *root*'s; an original on a drive
            neither is on is copied, and that is logged.
        link_root: :func:`share_links_root` of the library, for ``link_originals``.

    Returns:
        ``{"batch", "directory", "files", "skipped"}``. Each file entry carries
        ``picture_id``, ``path``, ``name``, ``size``, ``metadata`` (one of the
        ``METADATA_*`` values), ``resized`` and ``watermarked``. A video or an
        animated image is copied as it is, so it reports neither.
    """
    batch = uuid.uuid4().hex
    directory = os.path.join(root, batch)
    makedirs_private(root)
    create_private_directory(directory)
    claimed: dict = {}
    files, skipped = [], []
    # Where a link may go, best first. The library's batch is made on first use.
    link_dirs = [os.path.join(link_root, batch)] if link_root else []
    link_dirs.append(directory)
    for pic in pictures:
        source = resolve_source(pic.get("file_path"))
        if not source or not os.path.isfile(source):
            skipped.append({"picture_id": pic["id"], "reason": "missing"})
            continue
        try:
            entry = _copy_one(
                pic,
                source,
                directory,
                claimed,
                keep_generation_data=keep_generation_data,
                max_long_edge=max_long_edge,
                watermark_bytes=watermark_bytes,
                file_names=file_names,
                link_dirs=link_dirs if link_originals else None,
            )
        except Exception as exc:
            logger.warning(
                "Could not make a share copy of picture %s (%s): %s",
                pic["id"],
                source,
                exc,
            )
            skipped.append({"picture_id": pic["id"], "reason": "unreadable"})
            continue
        files.append(entry)
    for made_in in link_dirs:
        if os.path.isdir(made_in):
            _record_batch(made_in)
    return {"batch": batch, "directory": directory, "files": files, "skipped": skipped}


def _is_batch_name(name: str) -> bool:
    return len(name) == 32 and all(c in "0123456789abcdef" for c in name)


def _made_at_stem(created_at) -> str | None:
    """``PixlStash 2026-10-24 14.22.42``, in this machine's local time.

    The name of a picture that has no original file name (one PixlStash made):
    the vault's own name is a UUID, and the prompt would leak the generation
    data the copy was stripped of. A naive timestamp is read as UTC.
    """
    if not isinstance(created_at, datetime.datetime):
        return None
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=datetime.timezone.utc)
    return created_at.astimezone().strftime("PixlStash %Y-%m-%d %H.%M.%S")


def _made_name(pic: dict, ext: str, claimed: dict) -> str:
    """``PixlStash-2026-10-24-14.22.42.png``, when the picture was made.

    Local time, one name per file of a batch: a second picture from the same
    second gets ``-2``, and only then. A picture with no time is named by its
    id, which is just as unique.
    """
    made = pic.get("created_at")
    if isinstance(made, datetime.datetime):
        if made.tzinfo is None:
            made = made.replace(tzinfo=datetime.timezone.utc)
        stem = made.astimezone().strftime("PixlStash-%Y-%m-%d-%H.%M.%S")
    else:
        stem = f"PixlStash-{pic['id']}"
    return f"{_unique_export_stem(stem, claimed, sep='-')}{ext}"


def _copy_name(pic: dict, source: str, ext: str, file_names: str, claimed: dict):
    if file_names == FILE_NAMES_MADE:
        return _made_name(pic, ext, claimed)
    fallback = f"picture_{pic['id']}"
    if file_names == FILE_NAMES_ORIGINAL and pic.get("original_file_name"):
        stem = os.path.splitext(pic["original_file_name"])[0]
    elif file_names == FILE_NAMES_ORIGINAL and _made_at_stem(pic.get("created_at")):
        stem = _made_at_stem(pic.get("created_at"))
    else:
        stem = os.path.splitext(os.path.basename(source))[0]
    # The extension is the copy's real format, never the stored name's.
    stem = _unique_export_stem(safe_archive_stem(stem, fallback), claimed, ext=ext)
    return f"{stem}{ext}"


def _copy_one(
    pic,
    source,
    directory,
    claimed,
    *,
    keep_generation_data,
    max_long_edge,
    watermark_bytes,
    file_names,
    link_dirs=None,
) -> dict:
    ext = os.path.splitext(source)[1].lower()
    entry = {"picture_id": pic["id"], "resized": False, "watermarked": False}

    if link_dirs:
        name = _copy_name(pic, source, ext, file_names, claimed)
        return _finish(
            entry, _link_or_copy(source, name, link_dirs), name, METADATA_KEPT
        )

    if VideoUtils.is_video_file(source):
        # No container metadata writer here, so a video goes as it is.
        name = _copy_name(pic, source, ext, file_names, claimed)
        shutil.copyfile(source, os.path.join(directory, name))
        return _finish(entry, directory, name, METADATA_UNCHANGED)

    if max_long_edge or watermark_bytes:
        reencoded = _reencode(
            source, max_long_edge, watermark_bytes, keep_generation_data
        )
        if reencoded is not None:
            data, fmt, resized = reencoded
            name = _copy_name(pic, source, _REENCODE_EXT[fmt], file_names, claimed)
            with open(os.path.join(directory, name), "wb") as fh:
                fh.write(data)
            entry["resized"] = resized
            entry["watermarked"] = bool(watermark_bytes)
            return _finish(
                entry,
                directory,
                name,
                METADATA_KEPT if keep_generation_data else METADATA_REMOVED,
            )

    with open(source, "rb") as fh:
        data = fh.read()
    if keep_generation_data:
        metadata = METADATA_KEPT
    else:
        stripped = strip_generation_data(data)
        metadata = METADATA_UNCHANGED if stripped is None else METADATA_REMOVED
        data = data if stripped is None else stripped
    name = _copy_name(pic, source, ext, file_names, claimed)
    with open(os.path.join(directory, name), "wb") as fh:
        fh.write(data)
    return _finish(entry, directory, name, metadata)


def _link_or_copy(source: str, name: str, link_dirs: list[str]) -> str:
    """Hard-link *source* as *name* in the first of *link_dirs* that takes it.

    A link is the original under a second name, so removing the batch later
    removes only that name, and making one writes no data. A link only works
    within one drive; an original on a drive none of *link_dirs* is on is
    copied into the last of them, which is logged. Returns the directory used.
    """
    for directory in link_dirs:
        makedirs_private(directory)
        try:
            os.link(source, os.path.join(directory, name))
            return directory
        except OSError as exc:
            logger.debug("Could not hard-link %s into %s: %s", source, directory, exc)
    directory = link_dirs[-1]
    logger.info(
        "Could not hard-link %s into any share folder (%s); copying it instead",
        source,
        ", ".join(link_dirs),
    )
    shutil.copyfile(source, os.path.join(directory, name))
    return directory


def _finish(entry: dict, directory: str, name: str, metadata: str) -> dict:
    path = os.path.join(directory, name)
    entry.update(path=path, name=name, size=os.path.getsize(path), metadata=metadata)
    return entry


def _reencode(
    source, max_long_edge, watermark_bytes, keep_generation_data, keep_alpha=True
):
    """Resize and/or watermark *source*; ``(bytes, format, resized)`` or ``None``.

    ``None`` means "copy it as it is instead": an animated image (re-encoding
    every frame is out of scope), or a picture already within *max_long_edge*
    with no watermark asked for, which a re-encode would only degrade.

    *keep_alpha* false leaves a watermarked picture flat, as the picture route
    serves it: the watermark is drawn into the colour channels only, so a
    transparent corner would hide it.
    """
    with Image.open(source) as img:
        if getattr(img, "is_animated", False):
            return None
        resized = bool(max_long_edge) and max(img.size) > max_long_edge
        if not resized and not watermark_bytes:
            return None
        fmt = img.format if img.format in _REENCODE_FORMATS else "PNG"
        # A CMYK picture leaves as sRGB, through its own profile (below or in
        # the watermark), so the profile that describes its inks stays behind.
        cmyk = img.mode == "CMYK"
        out = exif_transposed(img)
        exif = readable_exif(img)
        # The turned image's: the turn also takes the orientation out of its
        # XMP and a PNG's ``Raw profile type exif`` chunk.
        info = dict(out.info)
        png_text = png_text_after_turn(img.info, out.info)
    if resized:
        out.thumbnail((max_long_edge, max_long_edge), Image.LANCZOS)
    if watermark_bytes:
        # apply_watermark answers RGB; put the picture's own alpha back so a
        # transparent area stays transparent. It then needs the stored colours:
        # laid over white first, a half-clear pixel would keep that white.
        alpha = None
        if keep_alpha and (
            out.mode in ("RGBA", "LA", "PA") or "transparency" in out.info
        ):
            rgba = convert_for_display(out, "RGBA")
            alpha = rgba.getchannel("A")
            out = rgba.convert("RGB")
        out = apply_watermark(out, watermark_bytes)
        if alpha is not None:
            out.putalpha(alpha)

    save_kwargs = {}
    if info.get("icc_profile") and not cmyk:
        save_kwargs["icc_profile"] = info["icc_profile"]
    if keep_generation_data:
        # The pixels are now upright, so the orientation tag would turn them
        # a second time.
        exif.pop(0x0112, None)
        if len(exif):
            try:
                save_kwargs["exif"] = exif.tobytes()
            except EXIF_WRITE_ERRORS as exc:
                png_text.pop("Raw profile type exif", None)
                logger.warning(
                    "EXIF in %s does not write back (%s: %s); copied without it",
                    getattr(img, "filename", "") or "an in-memory image",
                    type(exc).__name__,
                    exc,
                )
        if fmt == "PNG":
            pnginfo = PngImagePlugin.PngInfo()
            for key, value in png_text.items():
                pnginfo.add_text(key, value)
            save_kwargs["pnginfo"] = pnginfo
        elif info.get("xmp"):
            save_kwargs["xmp"] = info["xmp"]
        if fmt == "JPEG" and info.get("comment"):
            save_kwargs["comment"] = info["comment"]
    if fmt == "JPEG" or out.mode == "CMYK":
        out = convert_for_display(out, source=getattr(img, "filename", "") or None)
    if fmt == "JPEG":
        save_kwargs["quality"] = 92
    elif fmt == "WEBP":
        save_kwargs["quality"] = 92
    # Pillow falls back to ``im.info`` for some blocks (XMP, the ICC profile),
    # so the copy carries only what is passed above - and the palette
    # transparency, which is pixels rather than metadata.
    out.info = {k: v for k, v in out.info.items() if k == "transparency"}
    buffer = BytesIO()
    out.save(buffer, format=fmt, **save_kwargs)
    return buffer.getvalue(), fmt, resized
