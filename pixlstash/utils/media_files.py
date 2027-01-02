"""Which files PixlStash counts as pictures, and how many sit under a folder.

The extension set lived in two copies (the filesystem picker and the reference
folder scanner) before the library picker needed a third. One copy, because the
three answers have to agree: a folder the picker calls "1,200 pictures" is the
folder the scanner is about to index.
"""

import glob
import os
import re
from collections.abc import Callable, Iterable, Iterator

from pixlstash.hub.registry import LIBRARY_MADE_ENTRIES
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.image_processing.image_utils import (
    RENDER_CACHE_SUFFIXES,
    THUMBNAIL_EXTENSION,
)
from pixlstash.utils.image_processing.video_utils import VIDEO_EXTENSIONS

logger = get_logger(__name__)

SUPPORTED_IMAGE_EXTS: frozenset[str] = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".mpo",  # a JPEG that holds more than one image
        ".png",
        ".webp",
        ".gif",
        ".bmp",
        ".tiff",
        ".tif",
        ".heic",
        ".heif",
        ".avif",
    }
)

#: Everything a picture can be: what the importer accepts and every scan lists.
SUPPORTED_MEDIA_EXTS: frozenset[str] = SUPPORTED_IMAGE_EXTS | frozenset(
    VIDEO_EXTENSIONS
)

# How many directory entries a count is allowed to visit before it gives up and
# says so. A folder picker must answer while somebody is looking at it, and a
# network share holding a few hundred thousand files does not.
DEFAULT_ENTRY_CAP = 200_000


#: The suffix every thumbnail PixlStash writes carries.
THUMBNAIL_SUFFIX = f"_thumb{THUMBNAIL_EXTENSION}"

# The render suffixes in RENDER_CACHE_SUFFIXES with no version number.
_UNVERSIONED_RENDER_SUFFIXES = ("_watermarked", "_oriented")


#: Top-level folders under a library's own root that hold PixlStash's files,
#: not the owner's pictures: the snapshot tree, and the ``tmp/`` cache the
#: set and character thumbnail routes write into. Every walk of a library's
#: root skips these; the dot-folder rule covers the rest
#: (``.pixlstash-thumbnails``, the older ``.ref_thumbs``, ``.staging``). Found
#: the hard way: an import of a library's
#: own root indexed 24 set and face thumbnails as pictures.
#: The entries in :data:`~pixlstash.hub.registry.LIBRARY_MADE_ENTRIES` a walk
#: has to prune by name. The hidden ones are already pruned by the dot rule
#: every walk here applies, so this is the same list minus those - derived
#: rather than repeated, because a folder missing from one of the two lists
#: is either indexed as if it were the owner's or left behind on a discard.
LIBRARY_OWN_FOLDERS = tuple(
    name for name in LIBRARY_MADE_ENTRIES if not name.startswith(".")
)

#: Folders deeper under a library's own root that hold PixlStash's data: a
#: project's uploaded files (``projects/<id>/attachments``) and a training run
#: (``training/<run uuid>``). Matched by shape, because ``projects`` and
#: ``training`` are ordinary names for a folder of the owner's pictures.
_LIBRARY_DATA_FOLDER = re.compile(
    r"(?:projects/[0-9]+/attachments|training/[0-9a-f]{32})(?:/|$)"
)


def in_library_data_folder(path: str, root: str) -> bool:
    """True when *path* is, or lies under, such a folder of the library *root*."""
    try:
        relative = os.path.relpath(path, root).replace(os.sep, "/")
    except ValueError:
        # Windows: a reference folder on another drive is never in the library.
        return False
    return _LIBRARY_DATA_FOLDER.match(relative) is not None


def library_data_folders(root: str) -> set[str]:
    """Every such folder now on disk, for a walk that takes a set to skip."""
    return {
        path
        for pattern in ("projects/*/attachments", "training/*")
        for path in glob.glob(os.path.join(glob.escape(root), *pattern.split("/")))
        if in_library_data_folder(path, root)
    }


def is_pixlstash_thumbnail(name_or_path: str) -> bool:
    """True when this file is a thumbnail PixlStash itself wrote.

    Until #1164 a managed picture kept its thumbnail *beside* the original as
    ``<name>_thumb.webp``, so a walk of a library's own folder finds them, and
    ``.webp`` is a supported extension. Indexing one makes it a picture, which
    earns it a thumbnail of its own - ``<name>_thumb_thumb.webp`` - which the
    next walk indexes in turn. That is not a slow leak: it is a generation per
    pass, and it was found four deep in a real library. New thumbnails live in
    ``.pixlstash-thumbnails/``, a dot-folder every walk prunes, but a library
    is migrated one picture at a time, so the old siblings stay excluded.
    """
    return name_or_path.lower().endswith(THUMBNAIL_SUFFIX)


def is_cached_render(path: str) -> bool:
    """True when the file at *path* is a render the picture route cached.

    The route writes ``{stem}{suffix}{ext}`` beside a picture in the library's
    own folder only, so only a walk of that folder needs this: in a reference
    folder a file with such a name is the owner's. The unversioned suffixes
    also end ordinary names (``beach_oriented.jpg``), so a file with one is a
    render only when the picture it renders is beside it.
    """
    stem, ext = os.path.splitext(path)
    for suffix in RENDER_CACHE_SUFFIXES:
        if stem.endswith(suffix):
            if suffix in _UNVERSIONED_RENDER_SUFFIXES:
                picture = stem[: -len(suffix)] + ext
                if not os.path.isfile(picture):
                    return False
                # The owner may have named this pair, so say which file went.
                logger.debug("Leaving out %s as a cached render of %s", path, picture)
            return True
    return False


#: Folders a NAS or an operating system keeps on a share or drive for its own
#: thumbnails, recycle bin and snapshots, in lower case. The pictures in them
#: are copies or deleted files, not the owner's library.
SYSTEM_FOLDER_NAMES = frozenset(
    {
        "@eadir",  # Synology thumbnails
        "#recycle",  # Synology recycle bin
        "#snapshot",  # Synology snapshots
        "@recycle",  # QNAP recycle bin
        "@recently-snapshot",  # QNAP snapshots
        "$recycle.bin",  # Windows recycle bin
        "system volume information",  # Windows restore points
        "lost+found",  # files recovered by a Linux disk check
    }
)


def is_hidden_entry(name: str) -> bool:
    """True for a dot-prefixed name and for a name in ``SYSTEM_FOLDER_NAMES``.

    The one rule every walk of a picture tree has to agree on: the Phase 2
    folder-structure read, ``local_import_pictures``, and
    ``ReferenceFolderScanTask``. The watch folder scan prunes folders by it
    too. A dot-folder is either a vault's own cache
    (``.pixlstash-thumbnails/``, the older ``.ref_thumbs/``, ``.pixlstash``
    sidecar stores) or something the owner deliberately hid; neither is content
    to index. Two of the three pruned them and the scan did not, so a
    reference-mode commit's read and its indexing pass disagreed about what was
    under one root - the read's count excluded the cache and the scan indexed
    it as pictures, which the mapping then filed.
    """
    return name.startswith(".") or name.lower() in SYSTEM_FOLDER_NAMES


def has_hidden_component(path: str, root: str) -> bool:
    """True when *path* is, or lies under, a hidden entry below *root*.

    The pruning rule asked of a whole path rather than one name, for the caller
    that has to decide what a *pruned* walk did not look at. *root* itself is
    not examined: a library whose own folder happens to be dotted is still a
    library.

    Two spellings ``relpath`` produces that are not names at all:

    * ``path == root`` gives ``"."``, which is dot-prefixed and so read as
      hidden - the exact opposite of the sentence above. Answered ``False``
      explicitly rather than left to ``is_hidden_entry``.
    * a *path outside root* gives leading ``".."`` components, also read as
      hidden. That one is left as ``True`` on purpose. The caller subtracts
      this set from the rows it is about to hard-delete, so ``True`` means
      "keep the row"; a path the walk never covered is exactly the case where
      absence from the walk's results proves nothing, and answering ``False``
      would turn a keep into a delete.
    """
    relative = os.path.relpath(path, root)
    if relative == os.curdir:
        return False
    return any(is_hidden_entry(part) for part in relative.split(os.sep))


def is_supported_media_file(name_or_path: str) -> bool:
    """True when *name_or_path* names an image or video PixlStash can index.

    The one chokepoint for that question, so the count a folder picker shows,
    the count a library card shows, and the files an import actually indexes
    cannot disagree - including about our own thumbnails, which none of them
    should ever count as pictures.
    """
    if is_pixlstash_thumbnail(name_or_path):
        return False
    return os.path.splitext(name_or_path)[1].lower() in SUPPORTED_MEDIA_EXTS


#: Folders a file system or a NAS keeps for itself at the top of a drive or a
#: share. Often nobody may list them, and no one moves a picture into one.
_SYSTEM_FOLDERS = frozenset(
    {
        "lost+found",
        "system volume information",
        "$recycle.bin",
        "#recycle",
        "@recycle",
    }
)


def is_in_system_folder(path: str, root: str) -> bool:
    """True when *path* is, or lies under, a system's own folder below *root*.

    For a caller that must know whether it could look at all of *root*: one of
    these that cannot be listed is no part of the library it missed.
    """
    parts = os.path.relpath(path, root).split(os.sep)
    return any(part.lower() in _SYSTEM_FOLDERS for part in parts)


def is_storable_name(name: str) -> bool:
    """True when *name* can go into the database and into a JSON answer.

    A Linux file name is bytes, and Python hands over the bytes that are not
    UTF-8 as lone surrogates. SQLite, JSON and a hash all refuse those.
    """
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _shown(names: list[str]) -> str:
    """The first of *names* for the log, escaped: a UTF-8 log refuses them raw."""
    shown = [os.fsencode(n).decode("utf-8", "backslashreplace") for n in names[:5]]
    return ", ".join(shown) + (", ..." if len(names) > 5 else "")


def warn_unstorable(folder: str, names: Iterable[str]) -> None:
    """Log the entries of *folder* left out for a name that cannot be stored."""
    names = list(names)
    if names:
        logger.warning(
            "Leaving out %d file(s) or folder(s) in %s whose names are not valid "
            "UTF-8 and cannot be stored; rename them to use them: %s",
            len(names),
            folder,
            _shown(names),
        )


def warn_missing_kept(root: str, left_out: list[str]) -> None:
    """Log why the pictures missing from *root* are not removed from the library."""
    logger.warning(
        "Keeping the pictures missing from %s: one of them may have been moved to "
        "a name that is not valid UTF-8. Rename or remove: %s",
        root,
        _shown(left_out),
    )


def warn_search_incomplete(root: str, unseen: object) -> None:
    """Log that pictures missing from *root* stay, since *unseen* was not looked at."""
    logger.warning(
        "Keeping the pictures missing from %s: one of them may have been moved to "
        "a place that could not be looked at: %s",
        root,
        unseen,
    )


def walk_storable(
    root: str, onerror: Callable[[OSError], None] | None = None
) -> Iterator[tuple[str, list[str], list[str]]]:
    """``os.walk`` without the entries whose names cannot be stored.

    For every walk of a picture folder, so one odd name costs that file (or that
    folder) and not the whole walk. A picture renamed to such a name reads as
    gone: the scan moves it to the Scrapheap, and only a step that deletes rows
    for good holds back (``scrapheap_service.unstorable_rename_check``).
    """
    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror):
        unstorable = [n for n in dirnames + filenames if not is_storable_name(n)]
        if unstorable:
            warn_unstorable(dirpath, unstorable)
            dirnames[:] = [n for n in dirnames if is_storable_name(n)]
            filenames = [n for n in filenames if is_storable_name(n)]
        yield dirpath, dirnames, filenames


def _walkable(dirpath: str, root: str, dirnames: list[str]) -> list[str]:
    """The subfolders a count descends into: not hidden, not the root's own."""
    at_root = dirpath == root
    return [
        name
        for name in dirnames
        if not is_hidden_entry(name)
        and not (at_root and name in LIBRARY_OWN_FOLDERS)
        and not in_library_data_folder(os.path.join(dirpath, name), root)
    ]


def has_media_files(root: str, *, entry_cap: int = DEFAULT_ENTRY_CAP) -> bool:
    """True as soon as one indexable file is found under *root*.

    The question ``POST /libraries`` asks: does this folder hold pictures the
    owner has not answered for yet, or is starting a library here the whole of
    what they meant? It cannot use :func:`count_media_files` with a cap, because
    that cap bounds directory entries *visited*, not matches found, so a small
    one on a folder of documents returns zero and calls it empty.

    Same walk and the same pruning as its sibling below - hidden directories
    skipped, symlinked directories not followed - and it stops at the first
    match, so the usual answer costs one directory read rather than a walk of
    the whole library.
    """
    visited = 0

    def _note(error: OSError) -> None:
        logger.warning(
            "Skipping %s while looking for pictures under %s: %s",
            error.filename,
            root,
            error,
        )

    for dirpath, dirnames, filenames in walk_storable(root, onerror=_note):
        dirnames[:] = _walkable(dirpath, root, dirnames)
        visited += len(dirnames)
        for name in filenames:
            if is_supported_media_file(name):
                return True
            visited += 1
            if visited >= entry_cap:
                return False
        if visited >= entry_cap:
            return False
    return False


def count_media_files(
    root: str, *, entry_cap: int = DEFAULT_ENTRY_CAP
) -> tuple[int, bool]:
    """Count indexable files under *root*, recursively.

    Hidden directories are skipped, which is what keeps ``.pixlstash`` sidecars
    and a vault's own thumbnail cache out of the total. Symlinked directories
    are not followed, so a link back up the tree cannot make the walk unbounded.

    Args:
        root: Folder to walk.
        entry_cap: Give up after visiting this many directory entries.

    Returns:
        ``(count, capped)``. ``capped`` is True when the walk stopped early, so
        the caller can say "at least" rather than state a number it did not
        finish counting.
    """
    count = 0
    visited = 0

    def _note(error: OSError) -> None:
        # os.walk's default is to swallow this, which would turn an unreadable
        # subtree into a smaller number with nothing to say about it - and a
        # folder of pictures whose top level is unreadable into "Empty".
        logger.warning(
            "Skipping %s while counting under %s: %s", error.filename, root, error
        )

    for dirpath, dirnames, filenames in walk_storable(root, onerror=_note):
        dirnames[:] = _walkable(dirpath, root, dirnames)
        visited += len(dirnames)
        for name in filenames:
            # Counted per entry, not per directory: a flat folder of half a
            # million images is one iteration of the outer loop, so a cap
            # tested only out here would never fire on the shape this exists
            # to bound.
            visited += 1
            if is_supported_media_file(name):
                count += 1
            if visited >= entry_cap:
                return count, True
        if visited >= entry_cap:
            return count, True
    return count, False
