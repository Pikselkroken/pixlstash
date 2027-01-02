"""The directories a PixlStash installation reads or writes as library content.

One list, several callers, because it used to be three partial ones and the
gaps were exactly the routes that move files:

* ``POST /pictures/export/folder`` knew every root (#1177 item 2, #1206 item 1).
* ``POST /import-folders`` knew only the active vault's ``image_root``, so a
  watch folder could be pointed at another library's folder or at one of this
  library's own reference folders - and one carrying ``delete_after_import``
  then copies every file into the active library and unlinks the original,
  leaving the owning library's rows pointing at files that are gone.
* The reference-folder create/update/relocate routes knew ``image_root`` and
  the other reference-folder rows, so a relocation would physically move
  pictures into another library's folder, or into a ``delete_after_import``
  watch folder that then eats them.

Issue #1206 item 1 asked for one shared list. This is it.

Two rules read it, because writing files and naming a folder to read are
different acts (#1223):

* The folder export may not write inside any of these roots.
* A watch or reference folder may not equal, sit inside or contain a library's
  folder or another watch or reference folder; and a library may not be added
  inside, or around, a watch or reference folder of any registered library
  (``LibraryRegistry``, so the CLI too).

Watch and reference folders were allowed to overlap each other for one release
and the allowance bought nothing. Whichever worker reaches a shared file first
decides what happens to it: ``WatchFolderImportTask`` copies it into
``image_root`` while ``ReferenceFolderScanTask`` indexes the original in place
under its own row, so the same pixels land twice; and a watch folder carrying
``delete_after_import`` unlinks the original, which is a file the owner asked
to have indexed where it lies. The third outcome is the scan winning the race
and the import skipping the file on its hash, i.e. nothing at all. Duplicate,
destroy or no-op (#1223).
"""

import functools
import os

from fastapi import HTTPException

from pixlstash.hub.registry import FOLDER_OVERLAP_LOCK, read_vault_folder_roots
from pixlstash.pixl_logging import get_logger
from pixlstash.services.config_service import get_import_folder_paths
from pixlstash.utils.path_utils import LibraryRootsUnavailable, path_is_within
from pixlstash.utils.reference_folder_validator import canonical_path

logger = get_logger(__name__)

#: Said to a folder export aimed inside anything the library reads.
PATH_INSIDE_LIBRARY_DETAIL = (
    "That folder is part of your library - PixlStash reads it - so anything "
    "put there would be imported straight back in, or moved out from under "
    "the library that owns it. Choose a folder outside your libraries and "
    "outside their reference folders and import folders."
)


#: The lists below are a *blocklist*, so one that cannot be read must refuse.
#: Treating a failed read as an empty list turns the check off silently and
#: permits exactly what it exists to refuse (#1177 item 59).
ROOTS_UNAVAILABLE_DETAIL = (
    "PixlStash could not check your reference folders, watched folders and "
    "libraries just now, so it cannot confirm this folder is outside them. "
    "Try again in a moment."
)


def folder_overlaps_library_detail(library: str) -> str:
    """Said to a watch or reference folder that overlaps the library at *library*.

    Named for the reason :func:`folder_overlaps_folder_detail` names its folder:
    a library kept inside Downloads refused Downloads without saying which
    library was in the way (#1986).
    """
    return (
        f"That folder overlaps a library's folder ({library}). Watch folders and "
        "reference folders must sit outside every library and must not contain "
        "one. Choose a folder outside your libraries."
    )


def folder_overlaps_folder_detail(other: str) -> str:
    """Said to a watch or reference folder that overlaps *other*.

    *other* is named because this refusal replaced messages that named it
    (``validate_reference_folder_conflicts`` still produces those for the
    reference-folder routes, one step later), and a refusal that will not say
    which of a dozen registered folders is in the way cannot be acted on.
    """
    return (
        "That folder overlaps one of your watch folders or reference folders "
        f"({other}). Two of them covering the same files index those files "
        "twice, and a watch folder set to delete after import would take files "
        "a reference folder indexes where they lie. Choose a folder outside "
        "your watch and reference folders."
    )


#: Said of an added watch folder, on its row, when it overlaps a library. Every
#: owner can read the row, and ``GET /libraries`` keeps a library's path from a
#: remote owner, so the library is not named.
ADDED_FOLDER_OVERLAPS_LIBRARY_DETAIL = (
    "This folder overlaps a library's folder. A watch folder must not "
    "be inside a library or contain one."
)


#: Said of an added watch folder that deletes after import, on its row, when it
#: overlaps a reference folder of another library. That folder is not named, for
#: the reason above.
ADDED_FOLDER_WOULD_DELETE_ANOTHER_LIBRARYS_FILES_DETAIL = (
    "Another library shows the pictures in this folder from where they are, and "
    "this watch folder deletes the originals after import, so nothing is "
    "imported from it. Set After import to Keep original to import them."
)


def added_folder_overlaps_folder_detail(other: str) -> str:
    """Said of an added watch folder, on its row, when it overlaps *other*.

    Watch and reference folders are listed to every owner, so *other* is named.
    """
    return (
        f"This folder overlaps another watch or reference folder ({other}). "
        "Two of them must not cover the same files."
    )


def library_folders(registry, vault) -> list[str]:
    """The active library's own folder and every registered library's folder.

    Args:
        registry: The hub's library registry.
        vault: The vault holding the active lease.

    Returns:
        The folders, not resolved. Compare with
        :func:`~pixlstash.utils.path_utils.path_is_within`.

    Raises:
        LibraryRootsUnavailable: The registry could not be read.
    """
    try:
        # Every OTHER registered library is the same hazard as this one: a
        # library's folder IS its image_root (it is where `vault.db` lives), so
        # files written into one come back as new pictures the moment that
        # library is opened, and only the active lease's vault is open here.
        #
        # `include_detached=True`: a detached library is not being read *today*,
        # but re-attaching it is one click and everything written into it then
        # imports as new pictures. One keyword, no extra read.
        libraries = registry.list_libraries(include_detached=True)
    except Exception as exc:
        logger.warning("Could not list the registered libraries: %s", exc)
        raise LibraryRootsUnavailable(
            f"Could not list the registered libraries: {exc}"
        ) from exc
    roots = [getattr(vault, "image_root", None)]
    roots.extend(library.path for library in libraries)
    return [root for root in roots if root]


def watch_and_reference_folders(vault) -> list[str]:
    """The active library's watch (import) folders and reference folders.

    Raises:
        LibraryRootsUnavailable: A folder list could not be read.
    """
    return [
        *vault.reference_folder_roots(validated=False),
        *get_import_folder_paths(vault),
    ]


def other_libraries_watch_and_reference_folders(
    registry, vault, kinds: tuple[str, ...] = ("import_folder", "reference_folder")
) -> list[str]:
    """The watch and reference folders of every registered library but *vault*.

    Read from each library's vault file, as the registry's own overlap check
    reads them. A folder export into another library's reference folder comes
    back as duplicates on that library's next scan, and into its watch folder
    is imported, or deleted after import, there (#4574). Detached libraries
    count, for the reason :func:`library_folders` gives. *kinds* is passed to
    :func:`~pixlstash.hub.registry.read_vault_folder_roots`.

    Raises:
        LibraryError: A vault could not be read just now (locked, busy).
            :func:`library_content_roots` turns that into a refusal.
    """
    active = os.path.realpath(vault.image_root) if vault.image_root else None
    roots: list[str] = []
    for library in registry.list_libraries(include_detached=True):
        # The active library's folders come from its open vault instead.
        if os.path.realpath(library.path) == active:
            continue
        roots.extend(read_vault_folder_roots(library.path, kinds))
    return roots


def library_content_roots(server, vault) -> list[str]:
    """Every directory this installation reads or writes as library content.

    The library folders plus the watch and reference folders of every
    registered library: the active one's through its open vault, the others'
    from their vault files.

    Args:
        server: The running server, for the hub's library registry.
        vault: The vault whose reference and import folders to include.

    Returns:
        The root directories, in no particular order and not resolved.

    Raises:
        LibraryRootsUnavailable: A list could not be read, so the answer is
            "we do not know" rather than "there are none".
    """
    roots = library_folders(server.library_registry, vault)
    try:
        roots.extend(watch_and_reference_folders(vault))
        roots.extend(
            other_libraries_watch_and_reference_folders(server.library_registry, vault)
        )
    except Exception as exc:
        # Including LibraryRootsUnavailable, deliberately: one failure shape for
        # the caller to map, and the original is chained for the log.
        logger.warning(
            "Could not list the roots this installation owns, so no path can "
            "be shown to be outside them: %s",
            exc,
        )
        raise LibraryRootsUnavailable(
            f"Could not list the roots this installation owns: {exc}"
        ) from exc
    return [root for root in roots if root]


def _roots_or_503(read, path: str) -> list[str]:
    """*read()*'s roots, or a 503: a blocklist that cannot be read must refuse."""
    try:
        return read()
    except LibraryRootsUnavailable as exc:
        logger.warning(
            "Refusing %s: the roots this installation owns could not be "
            "listed, so it cannot be shown to be outside them: %s",
            path,
            exc,
        )
        raise HTTPException(status_code=503, detail=ROOTS_UNAVAILABLE_DETAIL) from exc


def refuse_path_inside_a_library(
    path: str,
    server,
    vault,
    *,
    status_code: int = 409,
) -> None:
    """Refuse a destination for written files inside anything the library reads.

    For the folder export: files written into a library folder, a watch folder
    or a reference folder come straight back as pictures, or are eaten by a
    ``delete_after_import`` watcher.

    Args:
        path: An absolute path a caller wants files written to.
        server: The running server.
        vault: The vault holding the active lease.
        status_code: The refusal's status. The folder export has answered 400
            since #1177 and its callers read that.

    Raises:
        HTTPException: 503 when the roots could not be listed, *status_code*
            when *path* is inside one of them.
    """
    for root in _roots_or_503(lambda: library_content_roots(server, vault), path):
        if path_is_within(path, root):
            raise HTTPException(
                status_code=status_code, detail=PATH_INSIDE_LIBRARY_DETAIL
            )


def _overlaps(path: str, root: str) -> bool:
    """Whether *path* and *root* cover any of the same files, either way round."""
    return path_is_within(path, root) or path_is_within(root, path)


def overlapping_folder(
    path: str, libraries: list[str], folders: list[str]
) -> tuple[str, bool] | None:
    """The first of *libraries* or *folders* that *path* overlaps, and whether
    it is a library, or None.

    The rule :func:`refuse_overlapping_folder` applies: *path* may not equal,
    sit inside or contain one of *libraries* (:func:`library_folders`) or of
    *folders*, the other watch and reference folders.
    """
    for root in libraries:
        if _overlaps(path, root):
            return root, True
    for root in folders:
        if _overlaps(path, root):
            return root, False
    return None


def folder_overlap_detail(
    path: str, libraries: list[str], folders: list[str]
) -> str | None:
    """Why the watch or reference folder *path* may not be used, or None
    (:func:`overlapping_folder`)."""
    found = overlapping_folder(path, libraries, folders)
    if found is None:
        return None
    root, is_library = found
    if is_library:
        return folder_overlaps_library_detail(root)
    return folder_overlaps_folder_detail(root)


def refuse_overlapping_folder(
    path: str,
    server,
    vault,
    *,
    exclude: str | None = None,
) -> None:
    """Refuse a watch or reference folder that overlaps one of the others.

    A watch or reference folder may not equal, sit inside or contain a
    library's folder, nor another watch or reference folder: two roots over one
    file index it twice, and a ``delete_after_import`` watcher unlinks it
    (#1223). The reverse rule, a library added over one of these folders, is
    :meth:`~pixlstash.hub.registry.LibraryRegistry.refuse_overlapping_watch_or_reference_folder`.
    Callers hold :data:`~pixlstash.hub.registry.FOLDER_OVERLAP_LOCK` from this
    check until their write commits; see :func:`holding_folder_overlap_lock`.

    Only the active library's watch and reference folders are checked: two
    libraries may show the same folder. The one harmful pair, a watch folder that
    deletes after import over another library's reference folder, is refused by
    the scan
    (:func:`~pixlstash.tasks.missing_watch_folder_import_finder.watch_folder_refusal`),
    since deleting can be turned on later.

    Args:
        path: The folder a caller wants to register or repoint to.
        server: The running server, for the hub's library registry.
        vault: The vault holding the active lease.
        exclude: A registered folder that is the caller's OWN row and therefore
            not a conflict with itself - the reference folder being repointed,
            or the one a resumed folder-structure commit registered last time.
            Matched by canonical path, so an alias of it is excluded too.

    Raises:
        HTTPException: 503 when a list could not be read, 409 when *path*
            overlaps a library, a watch folder or a reference folder.
    """
    libraries = _roots_or_503(
        lambda: library_folders(server.library_registry, vault), path
    )
    excluded = canonical_path(exclude) if exclude else None
    folders = [
        root
        for root in _roots_or_503(lambda: watch_and_reference_folders(vault), path)
        if excluded is None or canonical_path(root) != excluded
    ]
    detail = folder_overlap_detail(path, libraries, folders)
    if detail is not None:
        raise HTTPException(status_code=409, detail=detail)


def holding_folder_overlap_lock(func):
    """Run *func* holding :data:`~pixlstash.hub.registry.FOLDER_OVERLAP_LOCK`.

    For the watch and reference folder writes: the overlap check and the row it
    protects must be one step, or a concurrent library add passes this check
    and this write passes its check (#1223). ``functools.wraps`` keeps the
    signature FastAPI reads.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with FOLDER_OVERLAP_LOCK:
            return func(*args, **kwargs)

    return wrapper
