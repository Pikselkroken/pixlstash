"""Utilities for reading, writing, and detecting sidecar caption files.

A sidecar file sits next to an image and carries either comma-separated **tags**
(training-data convention) or a free-form **description**.  Unlike the original
single-file scheme, PixlStash now treats tags and descriptions as two
independent sidecars, each with its own filename *suffix* applied to the image
stem:

    image.png  ->  image_tags.txt          (tags,        suffix "_tags.txt")
    image.png  ->  image_description.txt    (description, suffix "_description.txt")

Suffixes are configurable per reference folder.  When a folder has no explicit
suffix configured, known conventions are probed and each candidate file is
classified by its name (and, for an ambiguous bare ``.txt``, by its content).
"""

import codecs
import os
import re
import shutil
import stat
import threading
import uuid
from collections import Counter
from collections.abc import Collection

from pixlstash.pixl_logging import get_logger
from pixlstash.services.tag_group_defaults import normalise_tag
from pixlstash.utils.atomic_write import replace_file
from pixlstash.utils.image_processing.video_utils import VIDEO_EXTENSIONS
from pixlstash.utils.media_files import (
    SUPPORTED_IMAGE_EXTS,
    is_hidden_entry,
    walk_storable,
)
from pixlstash.utils.path_utils import (
    is_within,
    open_within,
    real_path,
    resolve_path_within,
)
from pixlstash.utils.reference_folder_validator import validate_reference_folder_path

logger = get_logger(__name__)

# Sidecar type identifiers.
SIDECAR_TYPE_TAGS = "tags"
SIDECAR_TYPE_DESCRIPTION = "description"

# Default suffixes used when creating a brand-new sidecar for a folder that has
# no explicit suffix configured and no existing convention to inherit.
DEFAULT_TAGS_SUFFIX = "_tags.txt"
DEFAULT_DESCRIPTION_SUFFIX = "_description.txt"

# What an earlier read put in a caption for each byte it could not decode.
REPLACEMENT_CHARACTER = "\ufffd"

# Known suffixes probed (in priority order) when a folder has no suffix
# configured for the given type.  ``.txt`` is last for both because it is
# ambiguous and only kept after a content check.
_KNOWN_SUFFIXES = {
    SIDECAR_TYPE_TAGS: ("_tags.txt", "_tag.txt", "_wd14.txt", ".txt"),
    SIDECAR_TYPE_DESCRIPTION: (
        "_description.txt",
        "_desc.txt",
        "_caption.txt",
        "_prompt.txt",
        ".caption",
        ".txt",
    ),
}
_ALL_KNOWN_SUFFIXES = frozenset().union(*_KNOWN_SUFFIXES.values())

# Filename-suffix patterns that unambiguously indicate a type (matched against
# the suffix that follows the image stem, e.g. ``_tags.txt``).
_TAGS_NAME_RE = re.compile(r"_(tags?|wd14|booru)\.txt$", re.IGNORECASE)
_DESCRIPTION_NAME_RE = re.compile(
    r"(_(description|desc|caption|prompt)\.txt|\.caption)$", re.IGNORECASE
)

# A sidecar suffix is appended directly to an image's path stem to locate and
# write its sidecar (see ``sidecar_path``), so it must stay a bare filename
# fragment. A value carrying a path separator or ".." would redirect the write
# outside the image's own directory (CWE-22 path traversal -> arbitrary file
# write). This is the single definition of that rule: the API validates it at
# the trust boundary, the folder scan validates it before persisting a detected
# suffix, and ``sidecar_path`` enforces it again at the point of use.
_SAFE_SUFFIX_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# A suffix ending in a media extension names a picture, not a caption:
# ``photo.jpg`` + ``.png`` is ``photo.png``, and a write-back there replaces
# a picture with text.
_MEDIA_EXTS = tuple(sorted(SUPPORTED_IMAGE_EXTS | frozenset(VIDEO_EXTENSIONS)))


def is_safe_sidecar_suffix(suffix: str | None) -> bool:
    """Return True when *suffix* is a bare filename fragment safe to append.

    Args:
        suffix: The candidate sidecar suffix, e.g. ``"_tags.txt"``.

    Returns:
        True when appending *suffix* to an image stem cannot leave the image's
        directory and cannot name a picture or video; False for empty values,
        ``..``, any path separator, or a media extension.
    """
    if not suffix or ".." in suffix:
        return False
    if "/" in suffix or "\\" in suffix:
        return False
    if os.sep in suffix or (os.altsep and os.altsep in suffix):
        return False
    if suffix.lower().endswith(_MEDIA_EXTS):
        return False
    return bool(_SAFE_SUFFIX_RE.match(suffix))


def suffixes_collide(tags_suffix: str | None, description_suffix: str | None) -> bool:
    """Whether tags and descriptions would end up in the same file.

    One suffix for both kinds is one file for both: the two write-backs
    overwrite each other. An unset suffix means the module default, so the
    defaults take part; compared case-insensitively because Windows and macOS
    name one file by both spellings.
    """
    return (tags_suffix or DEFAULT_TAGS_SUFFIX).lower() == (
        description_suffix or DEFAULT_DESCRIPTION_SUFFIX
    ).lower()


def get_sidecar_mtime(path: str) -> float | None:
    """Return the modification time of *path* as a Unix timestamp, or ``None``."""
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def changed_since_recorded(path: str, stored_mtime: float | None) -> bool:
    """Whether *path* was edited since PixlStash recorded *stored_mtime* for it."""
    if stored_mtime is None:
        return False
    mtime = get_sidecar_mtime(path)
    return mtime is None or mtime != stored_mtime


def sidecar_path(image_path: str, suffix: str) -> str:
    """Return the sidecar path for *image_path* using *suffix*.

    The image extension is stripped and *suffix* appended, so
    ``("photo.png", "_tags.txt")`` -> ``"photo_tags.txt"`` and
    ``("photo.png", ".txt")`` -> ``"photo.txt"``.

    *suffix* must be a bare filename fragment (``is_safe_sidecar_suffix``). The
    API validates this at the trust boundary and the folder scan validates a
    detected suffix before persisting it; this is the defence-in-depth guard at
    the point of use, so a malicious suffix can never redirect a read/write
    outside the image's own directory (path traversal to arbitrary file write).

    The check is on the suffix rather than on the resulting path: a fragment
    with no separator provably cannot leave the directory, whereas comparing
    the joined path's dirname is blind to symlinks in the traversal.

    Raises:
        ValueError: If *suffix* is not a bare filename fragment.
    """
    if not is_safe_sidecar_suffix(suffix):
        raise ValueError(f"Sidecar suffix escapes the image directory: {suffix!r}")
    return os.path.splitext(image_path)[0] + suffix


def classify_sidecar(path: str, folder: str, *, resolved: bool = False) -> str | None:
    """The kind `sniff_caption` reads out of *path*, or ``None`` for a non-caption."""
    sniffed = sniff_caption(path, folder, resolved=resolved)
    return sniffed and sniffed[0]


# Why each caption path was last refused. A scan asks about the same file on
# every pass, so a refusal is logged once, and again after the path has read in
# bounds or is refused for another reason. The reason leaves out the folder, so
# two callers spelling the same folder differently do not log it again. A path
# deleted while refused is never read again to drop its entry, so the map is
# cleared when it grows past the cap; that costs one more log line per path.
_REFUSED_CAPTIONS_CAP = 10_000
_refused_captions: dict[str, str] = {}
_refused_captions_lock = threading.Lock()


def _bound(folder: str, resolved: bool) -> str:
    """The folder a caption read is bounded by: *folder* as given when the
    caller resolved it already, so a folder swapped for a link since then does
    not move the bound to where the link leads."""
    return folder if resolved else real_path(folder)


def _out_of_bounds(path: str, folder: str, *, resolved: bool = False) -> bool:
    """Whether *path*, through any link on it, resolves outside *folder* or into
    a restricted system directory (`validate_reference_folder_path`) that
    *folder* is not itself in; logged the first time it is refused.

    A caption is text, so nothing in a file tells a caption from any other file
    a link may lead to: the folder the caption was found in is the bound, and
    the blocklist too, because a folder can hold a system directory (a folder
    read rooted at ``/``). A folder inside one, such as a library configured
    under ``/run/media``, is bounded by itself alone, or none of its captions
    would be read.

    *resolved*: *folder* is already resolved and is not resolved again.
    """
    try:
        if resolved:
            target = real_path(path)
            if not is_within(target, folder):
                raise ValueError(f"{path} is not within {folder}")
        else:
            target = resolve_path_within(folder, path)
    except ValueError:
        reason = "outside"
        refusal = f"it leads outside the folder {folder}"
    else:
        reason = refusal = (
            None
            if validate_reference_folder_path(folder)
            else validate_reference_folder_path(target)
        )
    with _refused_captions_lock:
        if not refusal:
            _refused_captions.pop(path, None)
            return False
        if _refused_captions.get(path) == reason:
            return True
        if len(_refused_captions) >= _REFUSED_CAPTIONS_CAP:
            _refused_captions.clear()
        _refused_captions[path] = reason
    logger.warning("Not reading caption file %s: %s", path, refusal)
    return True


#: How much of a caption file the sniff reads. A caption is a line or a
#: paragraph; anything that needs more than this to classify is not one.
_SNIFF_BYTES = 4096
_EXCERPT_CHARS = 100


def sniff_caption(
    path: str, folder: str, *, resolved: bool = False
) -> tuple[str, str] | None:
    """Classify one caption file and say what it starts with.

    The one place a kind is decided from a file: the folder read's caption
    card and the suffix probe both come through here, so what the owner is
    shown and what the import reads agree by construction.

    Returns ``(kind, excerpt)`` with *kind* ``"tags"`` or ``"description"``
    and *excerpt* the first line or so, whitespace collapsed. ``None`` when
    the file is not a caption at all: unreadable, binary (a NUL byte in the
    head), JSON or markup (a generator's metadata, an XMP sidecar), or empty
    without a name that says what it is. An unambiguous name (``_tags.txt``,
    ``.caption`` ...) decides before the content does, an empty file
    included; a bare ``.txt`` is decided by `_looks_like_tags`. ``None``
    without reading it, too, when *path* leads outside *folder*, the folder
    being read, or into a restricted system directory *folder* is not in.
    """
    name = os.path.basename(path)
    if _out_of_bounds(path, folder, resolved=resolved):
        return None
    try:
        with open_within(path, _bound(folder, resolved)) as fh:
            head = fh.read(_SNIFF_BYTES)
    except OSError as exc:
        logger.warning("Could not read caption file %s: %s", path, exc)
        return None
    if b"\x00" in head:
        return None
    text = _decode_caption(head, path, final=len(head) < _SNIFF_BYTES).strip()
    if text[:1] in ("{", "[", "<"):
        return None
    excerpt = " ".join(text.split())[:_EXCERPT_CHARS]
    if _TAGS_NAME_RE.search(name):
        return SIDECAR_TYPE_TAGS, excerpt
    if _DESCRIPTION_NAME_RE.search(name):
        return SIDECAR_TYPE_DESCRIPTION, excerpt
    if not text:
        return None
    kind = SIDECAR_TYPE_TAGS if _looks_like_tags(text) else SIDECAR_TYPE_DESCRIPTION
    return kind, excerpt


def known_sidecar_suffixes(sidecar_type: str) -> tuple[str, ...]:
    """The known suffixes of a *sidecar_type* sidecar, in the order
    `resolve_typed_sidecar` probes them."""
    return _KNOWN_SUFFIXES.get(sidecar_type, ())  # type: ignore[arg-type]


def known_sidecar_paths(image_path: str, sidecar_type: str) -> list[str]:
    """The paths the known conventions give a *sidecar_type* sidecar of
    *image_path*, in the order `resolve_typed_sidecar` probes them."""
    return [
        sidecar_path(image_path, suffix)
        for suffix in known_sidecar_suffixes(sidecar_type)
    ]


def resolve_typed_sidecar(
    image_path: str,
    sidecar_type: str,
    configured_suffix: str | None,
    folder: str,
    *,
    resolved: bool = False,
) -> str | None:
    """Return the existing sidecar path of *sidecar_type* for *image_path*.

    When *configured_suffix* is set, the file at exactly that suffix is used.
    Otherwise the known suffixes for the type are probed in priority order and
    the first existing file that *classifies* as the requested type is returned
    (so a bare ``.txt`` is only treated as tags when its content looks like
    tags, and as a description otherwise).  Returns ``None`` when nothing exists.
    *folder* is the folder being read (see `sniff_caption`).
    """
    if configured_suffix:
        try:
            candidate = sidecar_path(image_path, configured_suffix)
        except ValueError as exc:
            # A folder configured before the suffix rule was enforced on every
            # write path. There is no resolvable sidecar for an unusable
            # suffix; say so loudly rather than wedging the caller's scan.
            logger.warning(
                "Cannot resolve %s sidecar for %s: %s", sidecar_type, image_path, exc
            )
            return None
        return candidate if os.path.isfile(candidate) else None

    for candidate in known_sidecar_paths(image_path, sidecar_type):
        if not os.path.isfile(candidate):
            continue
        # Unambiguous suffixes classify by name; the trailing ".txt" needs the
        # content check so it is only claimed by the matching type.
        if classify_sidecar(candidate, folder, resolved=resolved) == sidecar_type:
            return candidate
    return None


def _has_namesake(path: str, listed: dict) -> bool:
    """Whether a file beside *path* has its name with another extension.

    That is another picture, or the raw file it was made from. Caption files and
    XMP files do not count. The file system is asked for each name, so one that
    ignores case finds ``PHOTO.CR2`` beside ``photo.jpg``.

    *listed* keeps the extensions found in each folder, so a folder is listed once
    for all its pictures. The caller starts with an empty dict, and with a new one
    when files have moved. What cannot be looked at counts as a namesake.
    """
    folder = os.path.dirname(path)
    if folder not in listed:
        try:
            listed[folder] = {os.path.splitext(n)[1] for n in os.listdir(folder)}
        except OSError as exc:
            logger.warning(
                "Could not list %s (%s); an XMP or caption file that may be about "
                "another file than its picture stays where it is.",
                folder,
                exc,
            )
            listed[folder] = None
    if listed[folder] is None:
        return True
    stem, own = os.path.splitext(path)
    for ext in listed[folder]:
        if ext == own or ext.lower() in ("", ".xmp", ".txt", ".caption"):
            continue
        if not os.path.lexists(stem + ext):
            continue
        if ext.lower() != own.lower():
            return True
        try:
            # ``photo.JPG`` can be ``photo.jpg`` itself.
            if not os.path.samefile(stem + ext, path):
                return True
        except OSError as exc:
            logger.warning(
                "Could not compare %s with %s (%s); they count as two files, so "
                "the XMP and caption files of that name stay where they are.",
                stem + ext,
                path,
                exc,
            )
            return True
    return False


def xmp_files_beside(image_path: str) -> list[str]:
    """The files about *image_path* that a move takes along although no row may
    name them, as far as they exist.

    These are the XMP files of other photo programs, ``photo.jpg.xmp`` and
    ``photo.xmp``, and the caption files under every known name. The scan records
    a caption file only while its type is kept in sync.
    """
    stem = os.path.splitext(image_path)[0]
    names = [f"{image_path}.xmp", f"{stem}.xmp"]
    names += [stem + suffix for suffix in sorted(_ALL_KNOWN_SUFFIXES)]
    return [path for path in names if os.path.isfile(path)]


def xmp_is_ambiguous(xmp_path: str, image_path: str, listed: dict) -> bool:
    """Whether *xmp_path*, one of the names of :func:`xmp_files_beside`, could be
    about another file than *image_path*.

    ``photo.jpg.xmp`` never is. ``photo.xmp`` and ``photo.txt`` are when the
    picture has a namesake such as ``photo.cr2``. ``photo_tags.txt`` also is when
    there are both a ``photo.jpg`` and a ``photo_tags.jpg``. A move asks for the
    old names before the first picture leaves, and for the new names once every
    picture has landed, each time with its own *listed* (see
    :func:`_has_namesake`).
    """
    if xmp_path == f"{image_path}.xmp":
        return False
    if _has_namesake(image_path, listed):
        return True
    stems = {
        xmp_path.removesuffix(suffix)
        for suffix in _ALL_KNOWN_SUFFIXES
        if xmp_path.endswith(suffix)
    }
    stems.discard(os.path.splitext(image_path)[0])
    return any(_has_namesake(f"{stem}.txt", listed) for stem in stems)


def xmp_sidecars(image_path: str, listed: dict) -> list[str]:
    """The files of :func:`xmp_files_beside` that are to move with a picture."""
    return [
        path
        for path in xmp_files_beside(image_path)
        if not xmp_is_ambiguous(path, image_path, listed)
    ]


def is_recorded_sidecar_shape(image_path: str, path: str | None) -> bool:
    """Whether *path* is a sidecar a legitimate row could have recorded: exactly
    the image stem plus a safe suffix (#776). One rule for every recorded path,
    read or write, so a fabricated column cannot direct a file write elsewhere.
    """
    if not path:
        return False
    stem = os.path.splitext(image_path)[0]
    tail = path[len(stem) :] if path.startswith(stem) else ""
    return bool(tail) and is_safe_sidecar_suffix(tail)


def recorded_sidecar(image_path: str, stored_path: str | None) -> str | None:
    """The picture's own recorded sidecar, when it still exists.

    A configured suffix names the files PixlStash *creates*; a picture whose
    file was found under another name keeps that file.
    """
    if not is_recorded_sidecar_shape(image_path, stored_path):
        return None
    return stored_path if os.path.isfile(stored_path) else None


def writeback_target(
    image_path: str,
    sidecar_type: str,
    configured_suffix: str | None,
    stored_path: str | None,
    stored_mtime: float | None,
    has_content: bool,
) -> str | None:
    """The file an edit may write *sidecar_type* back to, or ``None`` to skip.

    The picture's recorded file is the one an edit replaces, unless it was
    edited outside PixlStash since it was last read or written
    (`changed_since_recorded`), and the folder scan imports that edit. A file
    that exists beside the picture but is *not* recorded is one nothing has
    read in yet (sync was just turned on and the scan that reads files in has
    not run), and replacing it would destroy a caption; it is skipped and
    logged. A new file is created from *configured_suffix* or the default only
    when *has_content*.
    """
    recorded = recorded_sidecar(image_path, stored_path)
    if recorded:
        if changed_since_recorded(recorded, stored_mtime):
            logger.info(
                "Skipping the %s write-back to %s: it changed on disk since it "
                "was read in; the folder scan imports it.",
                sidecar_type,
                recorded,
            )
            return None
        return recorded
    if not has_content:
        return None
    target = writeback_path(image_path, sidecar_type, configured_suffix, None)
    if target is None or not os.path.isfile(target):
        return target
    logger.info(
        "Skipping the %s write-back for %s: %s exists but is not this picture's "
        "recorded sidecar; a scan reads it in before an edit replaces it.",
        sidecar_type,
        image_path,
        target,
    )
    return None


def writeback_path(
    image_path: str,
    sidecar_type: str,
    configured_suffix: str | None,
    existing_path: str | None,
) -> str | None:
    """Return the path to write a sidecar of *sidecar_type* to.

    Prefers an already-resolved *existing_path*; otherwise builds one from the
    *configured_suffix* (or the module default for the type).

    *existing_path* is typically the ``tags_file`` / ``description_file``
    column, so it is a database value and is only honoured when it is exactly
    the image stem plus a safe suffix, the one shape a legitimately recorded
    sidecar path can have. Anything else is ignored (logged) and the standard
    suffix-derived path is used instead, so a fabricated column cannot direct
    a file write somewhere else (#776).

    Returns ``None`` when the folder's configured suffix is not a usable
    filename fragment, so a folder configured before the rule was enforced on
    every write path skips its write-back (logged) instead of raising through
    the caller and wedging a scan or returning a 500. Callers must handle it.
    """
    if existing_path:
        if is_recorded_sidecar_shape(image_path, existing_path):
            return existing_path
        logger.warning(
            "Ignoring recorded %s sidecar path %r for %s: not the image "
            "stem plus a safe suffix; using the configured suffix instead",
            sidecar_type,
            existing_path,
            image_path,
        )
    suffix = configured_suffix or (
        DEFAULT_TAGS_SUFFIX
        if sidecar_type == SIDECAR_TYPE_TAGS
        else DEFAULT_DESCRIPTION_SUFFIX
    )
    try:
        return sidecar_path(image_path, suffix)
    except ValueError as exc:
        logger.warning(
            "Skipping %s write-back for %s: %s", sidecar_type, image_path, exc
        )
        return None


def read_caption_text(path: str, folder: str, *, resolved: bool = False) -> str | None:
    """The raw text of a caption file, or ``None`` when it could not be read.

    An empty file reads as ``""``, so callers can tell the owner clearing a
    caption from a read that failed. ``None`` without reading it when *path*
    leads outside *folder*, the folder being read, or into a restricted system
    directory *folder* is not in. *resolved*: *folder* is already resolved.
    """
    raw = _read_caption_bytes(path, folder, resolved=resolved)
    return None if raw is None else _decode_caption(raw, path)


def _read_caption_bytes(
    path: str, folder: str, *, resolved: bool = False
) -> bytes | None:
    """The bytes of a caption file, by the rules of `read_caption_text`."""
    if _out_of_bounds(path, folder, resolved=resolved):
        return None
    try:
        # Checked on the handle as well, so a link swapped in since the check
        # above is not read through.
        with open_within(path, _bound(folder, resolved)) as handle:
            return handle.read()
    except OSError as exc:
        logger.warning("Could not read sidecar %s: %s", path, exc)
        return None


def _decode_caption(raw: bytes, path: str, *, final: bool = True) -> str:
    """The text of caption file *path* from its bytes *raw*.

    UTF-8 when *raw* is valid UTF-8; else Windows-1252; else Latin-1, which
    decodes any byte. A UTF-8 BOM is dropped whichever is used (it would
    otherwise become part of the first tag). Never a replacement character:
    the text is written back over the file, and one in place of a byte
    would lose that character. Line endings read as ``\\n``, as a text-mode
    read gives them. *final* ``False`` is for the head of a longer file: a
    character the cut splits is left out instead of making the head read as
    Windows-1252.
    """
    try:
        text = codecs.getincrementaldecoder("utf-8-sig")().decode(raw, final)
    except UnicodeDecodeError:
        body = raw.removeprefix(codecs.BOM_UTF8)
        try:
            text, encoding = body.decode("cp1252"), "Windows-1252"
        except UnicodeDecodeError:
            text, encoding = body.decode("latin-1"), "Latin-1"
        logger.debug("Caption file %s is not UTF-8; read it as %s", path, encoding)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def parse_caption_tags(raw_text: str) -> list[str]:
    """Parse a comma-separated tag string into a deduplicated, normalised list."""
    text = (raw_text or "").strip()
    if not text:
        return []

    parts = [p.strip() for p in text.replace("\n", ",").split(",")]
    seen: set[str] = set()
    result: list[str] = []
    for raw_tag in parts:
        normalised = normalise_tag(raw_tag)
        if normalised and normalised not in seen:
            seen.add(normalised)
            result.append(normalised)
    return result


def _decode_misfit(exc: UnicodeError) -> tuple[str, int]:
    """Decode the bytes UTF-8 refused as Windows-1252, else as Latin-1."""
    if not isinstance(exc, UnicodeDecodeError):
        raise exc
    misfit = exc.object[exc.start : exc.end]
    try:
        return misfit.decode("cp1252"), exc.end
    except UnicodeDecodeError:
        return misfit.decode("latin-1"), exc.end


codecs.register_error("pixlstash-misfit", _decode_misfit)


def _misread_caption(
    path: str, folder: str, pattern: bytes
) -> tuple[str, list[tuple[str, str]]] | None:
    """Caption file *path* as an older build read it, and what it got wrong.

    Captions used to be decoded as UTF-8 with U+FFFD for each byte that did not
    fit. Only those bytes are decoded again here: a character the old read got
    right in the same file is not read as Windows-1252.

    Args:
        path: The caption file.
        folder: The folder it is in, as for `read_caption_text`.
        pattern: What one piece of the caption is. It must end at ASCII bytes
            only, so that it never splits a character.

    Returns:
        ``(text, pieces)``, *pieces* being ``(as misread, as written)`` for
        each damaged piece in file order, or ``None`` when the file could not
        be read.
    """
    raw = _read_caption_bytes(path, folder)
    if raw is None:
        return None
    raw = raw.removeprefix(codecs.BOM_UTF8)
    text = raw.decode("utf-8", errors="replace")
    pieces = [
        (piece.decode("utf-8", errors="replace"), written)
        for piece in re.findall(pattern, raw)
        if (written := piece.decode("utf-8", errors="pixlstash-misfit"))
        != piece.decode("utf-8", errors="replace")
    ]
    return text.replace("\r\n", "\n").replace("\r", "\n"), pieces


def restore_misread_tags(
    tags: list[str], path: str, folder: str
) -> tuple[list[str], bool] | None:
    """*tags* with the characters an earlier read of tags file *path* lost.

    Only a tag holding U+FFFD that the file accounts for is changed, so tags
    added or removed since stay that way. Two tags the read turned into one
    both come back.

    Returns:
        ``(tags, edited)``, *edited* telling whether *tags* were changed since
        the file was read, or ``None`` when there is nothing to restore.
    """
    if not any(REPLACEMENT_CHARACTER in tag for tag in tags):
        return None
    misread = _misread_caption(path, folder, rb"[^,\r\n]+")
    if misread is None:
        return None
    text, pieces = misread
    written: dict[str, list[str]] = {}
    for old, new in pieces:
        # A piece that is only a no-break space is no tag.
        written.setdefault(normalise_tag(old), []).extend(parse_caption_tags(new))
    # Keyed by the normalised tag: the owner may have added the right one since.
    restored = {normalise_tag(t): t for t in tags if normalise_tag(t) not in written}
    if len(restored) == len({normalise_tag(t) for t in tags}):
        return None
    for tag in tags:
        for new in written.get(normalise_tag(tag), []):
            restored.setdefault(new, new)
    edited = {normalise_tag(t) for t in tags} != set(parse_caption_tags(text))
    return list(restored.values()), edited


def restore_misread_description(
    description: str, path: str, folder: str
) -> tuple[str, bool] | None:
    """*description* with the characters an earlier read of *path* lost.

    Works word by word, so an edit made since stays. A damaged word that
    stands for several different words of the file is left as it is, unless
    the damaged words are still exactly the file's, in its order.

    Returns:
        ``(description, edited)`` as `restore_misread_tags` does.
    """
    if REPLACEMENT_CHARACTER not in description:
        return None
    word = r"(?:[0-9A-Za-z]|[^\x00-\x7f])+"
    misread = _misread_caption(path, folder, word.encode())
    if misread is None:
        return None
    text, pieces = misread
    damaged = [w for w in re.findall(word, description) if REPLACEMENT_CHARACTER in w]
    if damaged == [old for old, _ in pieces]:
        in_order = iter([new for _, new in pieces])

        def written(old: str) -> str:
            return next(in_order)
    else:
        candidates: dict[str, set[str]] = {}
        for old, new in pieces:
            candidates.setdefault(old, set()).add(new)

        def written(old: str) -> str:
            news = candidates.get(old, ())
            return next(iter(news)) if len(news) == 1 else old

    restored = re.sub(
        word,
        lambda m: written(m[0]) if REPLACEMENT_CHARACTER in m[0] else m[0],
        description,
    )
    if restored == description:
        return None
    return restored, description.strip() != text.strip()


def read_tags_sidecar(path: str, folder: str) -> list[str]:
    """Read a tags sidecar into a normalised, de-duplicated list of tags."""
    raw = read_caption_text(path, folder)
    return parse_caption_tags(raw) if raw is not None else []


def read_description_sidecar(path: str, folder: str) -> str | None:
    """Read a description sidecar into stripped text, or ``None`` when empty."""
    raw = read_caption_text(path, folder)
    if raw is None:
        return None
    text = raw.strip()
    return text or None


def _first_existing_sidecar(
    image_path: str,
    sidecar_type: str,
    suffixes: list[str] | None,
    folder: str,
    resolved: bool,
) -> str | None:
    """The sidecar of *sidecar_type* beside *image_path*, by the owner's rule.

    ``None`` probes the known conventions (a bare ``.txt`` is content-sniffed);
    a list is tried in order and the first existing file wins, so ``[]`` reads
    nothing of that kind.
    """
    if suffixes is None:
        return resolve_typed_sidecar(
            image_path, sidecar_type, None, folder, resolved=resolved
        )
    for suffix in suffixes:
        try:
            candidate = sidecar_path(image_path, suffix)
        except ValueError as exc:
            logger.warning("Cannot resolve sidecar for %s: %s", image_path, exc)
            continue
        if os.path.isfile(candidate):
            return candidate
    return None


def attach_sidecars(
    pic,
    file_path: str,
    folder: str,
    tags_suffixes: list[str] | None = None,
    description_suffixes: list[str] | None = None,
    *,
    resolved: bool = False,
) -> list[str]:
    """Record the sidecars beside *file_path* on an unsaved picture.

    Sets ``tags_file`` / ``description_file`` and their mtimes when a sidecar
    exists and could be read, fills ``description`` from the description
    sidecar when the picture has none, and returns the tags read. The list is
    empty when there is no tags sidecar and when the file is empty; the caller
    decides what that means (the scan and the local import both fall back to
    the pending-tag sentinel so the tagger runs). A file that would not open
    is not recorded at all, so the next scan tries it again.

    Tags cannot be set on an unsaved `Picture` (they are a relationship), so
    they are stashed on ``pic._sidecar_tags`` for the inserter to persist.

    *folder* is the folder being read: a sidecar that leads outside it is not
    read (`read_caption_text`). *resolved*: *folder* is already resolved, as
    a watch folder's is by its scan, and is not resolved again.

    *tags_suffixes* / *description_suffixes*: ``None`` probes the known
    conventions; a list is the suffixes the owner confirmed for that kind, in
    order of preference; ``[]`` reads nothing of that kind.
    """
    tags: list[str] = []
    tags_path = _first_existing_sidecar(
        file_path, SIDECAR_TYPE_TAGS, tags_suffixes, folder, resolved
    )
    if tags_path:
        text = read_caption_text(tags_path, folder, resolved=resolved)
        if text is not None:
            pic.tags_file = tags_path
            pic.tags_file_mtime = get_sidecar_mtime(tags_path)
            tags = parse_caption_tags(text)

    description_path = _first_existing_sidecar(
        file_path, SIDECAR_TYPE_DESCRIPTION, description_suffixes, folder, resolved
    )
    if description_path:
        raw = read_caption_text(description_path, folder, resolved=resolved)
        if raw is not None:
            pic.description_file = description_path
            pic.description_file_mtime = get_sidecar_mtime(description_path)
            if raw.strip() and not pic.description:
                pic.description = raw.strip()

    if tags:
        pic._sidecar_tags = tags  # type: ignore[attr-defined]
    return tags


def write_sidecar(path: str, content: str, folder: str) -> float | None:
    """Write *content* to *path* atomically (temp file + rename).

    Returns the modification time of the written file as a Unix timestamp, or
    ``None`` on failure.  Callers should persist this so the next folder scan
    does not re-import their own write-back as an external change.

    Writing is skipped when the file's text, decoded as `read_caption_text`
    decodes it, is already *content*, so a no-op write-back (e.g. tags changed
    but the description did not) leaves the file and its mtime untouched.

    A file that is not UTF-8 is not replaced by *content* holding U+FFFD:
    that is the mark an earlier read left for a character it could not
    decode, and writing it would lose the character the file still holds.
    Returns ``None`` then, as for a failed write.

    *folder* is the folder the caption is in, as for `read_caption_text`: the
    compare read does not follow a link out of it, and a file it does not read
    is written over.
    """
    try:
        with open_within(path, real_path(folder)) as fh:
            raw = fh.read()
        if _decode_caption(raw, path) == content:
            return get_sidecar_mtime(path)
        if REPLACEMENT_CHARACTER in content:
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError:
                logger.warning(
                    "Not writing caption file %s: it is not UTF-8, and the "
                    "new text holds U+FFFD where an earlier read could not "
                    "decode a character, so writing would lose it.",
                    path,
                )
                return None
    except OSError as exc:
        # Missing, unreadable or not a regular file - fall through and (re)write
        # it. Logged at DEBUG so it satisfies the no-silent-failure policy
        # without noising up a normal first-time write (there is nothing to
        # read yet).
        logger.debug(
            "Could not read sidecar %s for compare (will rewrite): %s", path, exc
        )

    # Not ``mkstemp``: its file is for this user only, and the caption would keep
    # that mode, so no other user or container could read it.
    tmp_path = os.path.join(os.path.dirname(path), f"{uuid.uuid4().hex}.tmp")
    # A caption that is there keeps its permissions. A new one, or one that
    # replaces a link, gets those of any new file.
    keep = os.name == "posix" and os.path.isfile(path) and not os.path.islink(path)
    # Private until it has them, so nobody reads a private caption meanwhile.
    create_mode = 0o600 if keep else 0o666
    try:
        fh = open(
            tmp_path,
            "x",
            encoding="utf-8",
            opener=lambda name, flags: os.open(name, flags, create_mode),
        )
        try:
            with fh:
                fh.write(content)
            if keep:
                same_group = True
                try:
                    # Its group first: the mode says what that group may do.
                    os.chown(tmp_path, -1, os.stat(path).st_gid)
                except OSError as exc:
                    # Only a member may give a file to a group.
                    same_group = False
                    logger.warning(
                        "Could not keep the group of caption file %s: %s", path, exc
                    )
                try:
                    if same_group:
                        # The mode, and on Linux the access list with it.
                        shutil.copystat(path, tmp_path)
                    else:
                        # To the group it is in now, the old file gave only what
                        # it gave everyone. Its access list is not copied
                        # either, so users it named lose their extra access;
                        # that errs on the safe side.
                        mode = stat.S_IMODE(os.stat(path).st_mode)
                        os.chmod(tmp_path, mode & ~0o070 | (mode & 0o007) << 3)
                except OSError as exc:
                    # Some network and FAT drives refuse it. The text matters
                    # more than the mode, so the write goes on.
                    logger.warning(
                        "Could not keep the permissions of caption file %s: %s",
                        path,
                        exc,
                    )
                # ``copystat`` copies the old modification time too.
                os.utime(tmp_path)
            replace_file(tmp_path, path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError as cleanup_exc:
                # Best effort to clean up the temp file; record at DEBUG and
                # still re-raise the original write failure below.
                logger.debug(
                    "Could not remove temp sidecar %s after write failure: %s",
                    tmp_path,
                    cleanup_exc,
                )
            raise
    except OSError as exc:
        logger.warning("Could not write sidecar %s: %s", path, exc)
        return None
    return get_sidecar_mtime(path)


def detect_folder_suffixes(
    folder: str, sample_limit: int = 200, skip_dirs: Collection[str] = ()
) -> dict:
    """Infer the sidecar naming convention already in use inside *folder*.

    Walks the folder, matches each sidecar text file to its image, derives the
    suffix that follows the image stem, classifies the sidecar (filename then
    content), and returns the most common suffix observed for each type.
    Hidden entries and the absolute directories in *skip_dirs* (subtrees the
    caller's own scan does not index) are not walked: a convention found in
    one of those is not this folder's.

    Returns a dict ``{"tags_suffix", "description_suffix", "found_tags",
    "found_descriptions"}``; the suffix values are ``None`` when that type was
    not found.
    """
    skipped = {os.path.normpath(path) for path in skip_dirs}
    image_stems: set[str] = set()
    sidecar_files: list[str] = []
    seen_images = 0
    for root, dirs, files in walk_storable(folder):
        dirs[:] = [
            name
            for name in dirs
            if not is_hidden_entry(name)
            and os.path.normpath(os.path.join(root, name)) not in skipped
        ]
        for name in files:
            if is_hidden_entry(name):
                continue
            full = os.path.join(root, name)
            ext = os.path.splitext(name)[1].lower()
            if ext in _IMAGE_EXTS_FOR_DETECTION:
                image_stems.add(os.path.splitext(full)[0])
                seen_images += 1
            elif ext in _SIDECAR_EXTS_FOR_DETECTION:
                sidecar_files.append(full)
        if seen_images >= sample_limit:
            break

    tag_suffixes: Counter = Counter()
    desc_suffixes: Counter = Counter()
    for sidecar in sidecar_files:
        suffix = _suffix_for_sidecar(sidecar, image_stems)
        if suffix is None:
            continue
        kind = classify_sidecar(sidecar, folder)
        if kind == SIDECAR_TYPE_TAGS:
            tag_suffixes[suffix] += 1
        elif kind == SIDECAR_TYPE_DESCRIPTION:
            desc_suffixes[suffix] += 1

    tags_suffix = tag_suffixes.most_common(1)[0][0] if tag_suffixes else None
    description_suffix = desc_suffixes.most_common(1)[0][0] if desc_suffixes else None
    return {
        "tags_suffix": tags_suffix,
        "description_suffix": description_suffix,
        "found_tags": bool(tag_suffixes),
        "found_descriptions": bool(desc_suffixes),
    }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_IMAGE_EXTS_FOR_DETECTION = SUPPORTED_IMAGE_EXTS
_SIDECAR_EXTS_FOR_DETECTION = frozenset({".txt", ".caption"})


def _suffix_for_sidecar(sidecar_path_str: str, image_stems: set[str]) -> str | None:
    """Return the suffix of *sidecar_path_str* relative to its image stem.

    Matches the longest image stem that is a prefix of the sidecar path (so
    ``foo_tags.txt`` is read as ``foo_tags`` + ``.txt`` when an image
    ``foo_tags.png`` exists, otherwise as ``foo`` + ``_tags.txt``).  Returns
    ``None`` when no image in the folder owns this sidecar.

    Only stems in the sidecar's *own directory* are considered. ``os.walk``
    spans subdirectories, so a bare prefix match would let image ``/root/a.png``
    claim sidecar ``/root/ab/c.txt`` and yield the suffix ``"b/c.txt"`` - a
    separator-bearing value that must never reach the folder's configuration.
    The result is validated for the same reason before it is returned.
    """
    sidecar_dir = os.path.dirname(sidecar_path_str)
    base = os.path.splitext(sidecar_path_str)[0]
    best_stem: str | None = None
    for stem in image_stems:
        if os.path.dirname(stem) != sidecar_dir:
            continue
        if base == stem or base.startswith(stem):
            if best_stem is None or len(stem) > len(best_stem):
                best_stem = stem
    if best_stem is None:
        return None
    suffix = sidecar_path_str[len(best_stem) :]
    if not is_safe_sidecar_suffix(suffix):
        logger.warning(
            "Ignoring unsafe detected sidecar suffix %r for %s",
            suffix,
            sidecar_path_str,
        )
        return None
    return suffix


def _looks_like_tags(text: str) -> bool:
    """Heuristic: does *text* read as a comma-separated tag list (vs prose)?

    Used only to disambiguate a bare ``.txt`` sidecar.  Defaults to tags when
    unsure (the WD14 training convention).
    """
    t = (text or "").strip()
    if not t:
        return True

    parts = [p.strip() for p in re.split(r"[,\n]+", t) if p.strip()]
    # Prose typically ends sentences with punctuation mid-text or at the end.
    has_sentence_punct = bool(re.search(r"[.!?](\s|$)", t))
    word_count = len(t.split())

    # Many short comma/newline chunks with no sentence punctuation -> tags.
    if len(parts) >= 3:
        avg_words = sum(len(p.split()) for p in parts) / len(parts)
        if avg_words <= 4 and not has_sentence_punct:
            return True

    # A long, sentence-like run reads as a description.
    if word_count >= 10:
        return False
    if has_sentence_punct and word_count >= 5:
        return False

    # Short content without prose signals -> tags.
    return not has_sentence_punct
