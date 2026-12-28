"""Path validation helpers for reference folders."""

import ipaddress
import ntpath
import os
import socket
import sys
from functools import cache
from typing import TYPE_CHECKING, BinaryIO, Callable, Iterable, Iterator, Mapping

from sqlmodel import select

from pixlstash.db_models.reference_folder import ReferenceFolder
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.path_utils import (
    open_checked,
    plain_path,
    real_path,
    strip_windows_namespace,
)

if TYPE_CHECKING:
    from sqlmodel import Session

logger = get_logger(__name__)

# Paths that must never be used as reference folder roots.
# Applied on both Linux and macOS; extended lists handle platform differences.
_LINUX_BLOCKLIST: frozenset[str] = frozenset(
    [
        "/proc",
        "/sys",
        "/dev",
        "/run",
        "/etc",
        "/boot",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/lib32",
        "/libx32",
        "/snap",
    ]
)

_MACOS_BLOCKLIST: frozenset[str] = frozenset(
    [
        "/private",
        "/System",
        "/Library",
        "/Applications",
        "/usr",
        "/bin",
        "/sbin",
        "/etc",
        "/dev",
        "/cores",
        "/Volumes/Recovery",
    ]
)

# Prefixes that a *resolved* path legitimately lands under even though a
# blocklist entry contains them. The blocklist was written for the strings
# people type; resolving turns three ordinary locations into system ones:
# macOS resolves `/tmp` to `/private/tmp` and `$TMPDIR` to
# `/private/var/folders/...`, both of which `/private` would then swallow - and
# `/private` has to stay, because it is the only entry that catches `/etc`
# once that resolves to `/private/etc`. FreeBSD and TrueNAS ship `/home` as a
# symlink to `/usr/home`, which `/usr` would swallow, stranding the whole
# `/tmp/x` and `/home/me/x` were accepted before paths were resolved and stay
# accepted. Their resolved spellings - `/private/tmp/x`, `/usr/home/me/x` - were
# refused when typed literally, and now pass, so this is a small widening rather
# than a pure restoration: it makes one directory answer the same way under both
# of its names, which is what resolving is for.
_RESOLVED_ALIASES: frozenset[str] = frozenset(
    [
        "/private/tmp",
        "/private/var/folders",
        "/usr/home",
    ]
)

# udisks2 mounts removable drives under `/run/media/<user>` on Fedora, Arch and
# openSUSE. Debian and Ubuntu mount them under `/media/<user>`, which no entry
# blocks. The rest of `/run` is runtime state and stays blocked.
_REMOVABLE_MEDIA = "/run/media"

_WINDOWS_BLOCKLIST: frozenset[str] = frozenset(
    [
        "C:\\Windows",
        "C:\\Program Files",
        "C:\\Program Files (x86)",
    ]
)


# Every folder named above, for `folder_holding`, which looks each up once.
_SYSTEM_FOLDERS: frozenset[str] = (
    _LINUX_BLOCKLIST
    | _MACOS_BLOCKLIST
    | _WINDOWS_BLOCKLIST
    | _RESOLVED_ALIASES
    | {_REMOVABLE_MEDIA}
)

NUL_PATH_ERROR = "Path must not contain a NUL character."


def _get_blocklist() -> frozenset[str]:
    if sys.platform.startswith("win"):
        return _WINDOWS_BLOCKLIST
    if sys.platform == "darwin":
        return _LINUX_BLOCKLIST | _MACOS_BLOCKLIST
    return _LINUX_BLOCKLIST


def canonical_path(path: str) -> str:
    """One canonical spelling of *path*, for comparing two paths as strings.

    ``realpath`` never raises: an unmounted or not-yet-created path resolves as
    far as it exists, which keeps the Docker pending-mount callers working.

    ``normcase`` last, and it is not cosmetic: Windows and macOS spell one
    directory in several cases, so without it ``C:\\Photos`` and ``c:\\photos``
    compare unequal and every containment check below walks straight past a
    registered root - the overlap this function exists to catch, reached by
    spelling instead of by symlink. It is identity on POSIX, so the gate cannot
    see the difference, which is exactly why it is applied unconditionally
    rather than per-platform. A Windows ``\\\\?\\`` prefix is dropped for the
    same reason: ``\\\\?\\C:\\Photos`` is ``C:\\Photos`` spelled another way.

    Comparison only. The value is never stored or shown: a row keeps the real
    case so the scan walks the directory the owner named, and every refusal
    message quotes the caller's own spelling.
    """
    return os.path.normcase(plain_path(os.path.realpath(os.path.normpath(path))))


def folder_holding(
    path: str,
    folders: Iterable[str],
    known: Mapping[str, tuple[object, ...]] | None = None,
) -> tuple[str, str] | None:
    """The one of *folders* that *path* leads into, or ``None``.

    The nearest one wins, and of two names for one folder the one listed first.
    So a caller lists the folders it allows before the ones it refuses, and a
    folder nested in the other kind is judged by itself.

    Every link in *path* and in *folders* is resolved. Each folder above the
    target is then compared by its device and file number as well as by its
    spelling. The spelling alone is not enough: ``realpath`` keeps the letter
    case it was given, so on a Mac, whose drive ignores case, ``/PRIVATE/etc``
    names a folder that no comparison with ``/private`` finds. A folder that
    does not exist has only its spelling.

    Args:
        path: The file to place.
        folders: The folders to look for, in order of preference.
        known: :func:`folder_keys` of some of *folders*, looked up earlier by a
            caller that asks about them for every picture.

    Returns:
        The folder as given, and its path as spelled in the resolved *path*.
    """
    folders = list(folders)
    known = known or {}
    order: dict[object, int] = {}
    for index, folder in enumerate(folders):
        if folder in known:
            keys = known[folder]
        elif folder in _SYSTEM_FOLDERS:
            keys = _system_folder_keys(folder)
        else:
            keys = _folder_keys(folder)
        for key in keys:
            order.setdefault(key, index)
    for step, keys in _folders_above(path):
        found = [order[key] for key in keys if key in order]
        if found:
            return folders[min(found)], step
    return None


def _folders_above(path: str) -> Iterator[tuple[str, tuple[object, ...]]]:
    """Where *path* leads, then each folder above that, with what it is matched on."""
    step = os.path.realpath(os.path.normpath(path))
    while True:
        spelling, number = os.path.normcase(plain_path(step)), _file_number(step)
        yield step, (spelling,) if number is None else (spelling, number)
        parent = os.path.dirname(step)
        if parent == step:
            return
        step = parent


def _folder_keys(folder: str) -> tuple[object, ...]:
    """What a folder above a target is matched on: its spelling, then its number."""
    if "\x00" in folder:
        # `realpath` raises on it. No folder has such a name, so it matches none.
        return (folder,)
    spelling = canonical_path(folder)
    number = _file_number(spelling)
    return (spelling,) if number is None else (spelling, number)


def folder_keys(folders: Iterable[str]) -> dict[str, tuple[object, ...]]:
    """What :func:`folder_holding` matches each of *folders* on, looked up now."""
    return {folder: _folder_keys(folder) for folder in folders}


# Every picture that is read asks about these folders, several times over, and
# they stay where they are while the server runs. One that is mounted later is
# still matched by its spelling.
_system_folder_keys = cache(_folder_keys)


def _file_number(path: str) -> tuple[int, int] | None:
    """The device and file number of *path*, or ``None`` when it has none."""
    try:
        found = os.stat(path)
    except OSError as exc:
        # Ordinary for an unmounted folder or one of another platform.
        logger.debug("No file number for %s: %s", path, exc)
        return None
    # A filesystem without file numbers reports 0 for every file.
    return (found.st_dev, found.st_ino) if found.st_ino else None


def validate_reference_folder_path(path: str) -> str | None:
    """Validate a proposed reference folder path.

    Args:
        path: Candidate folder path supplied by the user.

    Returns:
        An error message string if the path is invalid, or ``None`` if it
        passes all Phase-1 checks (absolute + not on the blocklist).
    """
    # Before anything touches the filesystem: `realpath` raises on a NUL, and
    # no file name holds one, so the route would answer 500 for a bad request.
    if "\x00" in path:
        return NUL_PATH_ERROR
    if not os.path.isabs(path):
        return "Path must be absolute."

    # Compared where it leads, not as given: `~/to-etc` matches no entry, and
    # the route behind this check then operates on `/etc`. Callers pass every
    # shape - some resolve first, most do not - so the resolution belongs here
    # rather than at each call site, which is how seven of them came to be
    # missing it. An unmounted or not-yet-created path resolves as far as it
    # exists, which keeps the Docker pending-mount callers working.
    allowed = (*_RESOLVED_ALIASES, _REMOVABLE_MEDIA)
    held = folder_holding(path, (*allowed, *_get_blocklist()))
    if held is None or held[0] in allowed:
        return None
    return f"Path is in a restricted system directory: {held[0]}"


# Directories that hold every account's folders but are not a folder anyone
# means to index as one. Matched exactly: their children are fine. On Windows
# the one container is ``Users`` on the system drive (see `whole_disk_refusal`).
_CONTAINER_ROOTS: frozenset[str] = frozenset(["/home", "/Users"])

_ROOT_REFUSAL = (
    "The filesystem root cannot be a reference folder. Choose a folder inside it."
)
_CONTAINER_REFUSAL = (
    "A folder holding every user's files cannot be a reference folder. "
    "Choose one folder inside it."
)


def _is_this_machine(host: str) -> bool:
    """Whether a UNC host name (already case-folded) is this machine."""
    if host in {
        "localhost",
        ".",
        "0--1.ipv6-literal.net",
        socket.gethostname().lower(),
    }:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def whole_disk_refusal(
    path: str, pathmod=os.path, system_drive: str | None = None
) -> str | None:
    r"""Refuse a path that is the whole disk or every account's folders.

    A string check, nothing is read from disk, so a test can hand it ``ntpath``
    on any platform. POSIX: ``/``, ``/home`` and ``/Users``. Windows: the system
    drive's root and its ``Users``, case-insensitively and through a ``\\?\``
    prefix, an admin share on this machine (``\\localhost\C$``) and trailing
    dots and spaces. Any other drive root (``E:\``) and any share root
    (``\\nas\photos``) is allowed: a photo drive or a whole NAS share is an
    ordinary reference folder there.

    Args:
        path: An absolute path, already resolved by the caller.
        pathmod: ``os.path``, or ``ntpath``/``posixpath`` in a test.
        system_drive: The Windows system drive; ``%SystemDrive%`` (else ``C:``)
            when omitted. Ignored for POSIX paths.

    Returns:
        An error message, or ``None``.
    """
    norm = pathmod.normcase(pathmod.normpath(path))
    if pathmod is not ntpath:
        if pathmod.dirname(norm) == norm:
            return _ROOT_REFUSAL
        if norm in {pathmod.normcase(c) for c in _CONTAINER_ROOTS}:
            return _CONTAINER_REFUSAL
        return None
    norm = strip_windows_namespace(norm)
    # Windows drops trailing dots and spaces from a name: `Users.` is `Users`.
    norm = "\\".join(part.rstrip(". ") or part for part in norm.split("\\"))
    drive, tail = ntpath.splitdrive(norm)
    # An admin share on this machine (`\\localhost\c$`) is that drive.
    if drive.startswith("\\\\"):
        host, _, share = drive[2:].partition("\\")
        if _is_this_machine(host) and len(share) == 2 and share.endswith("$"):
            drive = share[0] + ":"
    system = ntpath.normcase(
        system_drive or os.environ.get("SystemDrive") or "C:"
    ).rstrip("\\")
    if drive != system:
        return None
    if tail in ("", "\\"):
        return _ROOT_REFUSAL
    if tail == "\\users":
        return _CONTAINER_REFUSAL
    return None


def leads_elsewhere(folder: str, place: str | None = None) -> bool:
    """Whether *folder*, or a folder above it, is a link to another place.

    Every way of adding a reference folder stores the resolved path, so a stored
    one that leads elsewhere was replaced by a link since, or was stored by an
    older version under a link's own name.

    Args:
        folder: The stored path.
        place: Where *folder* leads, from a caller that resolved it already.
            ``None`` resolves it now.
    """
    spelled = os.path.normcase(plain_path(os.path.normpath(folder)))
    if place is not None:
        led = os.path.normcase(plain_path(os.path.normpath(place)))
        # Only other capitals: the same folder on a Mac's drive, another one
        # where case counts. The spelling cannot tell, so look at the folder.
        if led == spelled or led.casefold() != spelled.casefold():
            return led != spelled
    return canonical_path(folder) != spelled


def replaced_root_refusal(
    folder: str, place: str, data_folders: Iterable[str]
) -> str | None:
    """Why the stored reference *folder* may not be used at *place*, or ``None``.

    Judges the place a caller resolved and goes on to use. Looking at *folder*
    a second time would judge another place when the folder is replaced by a
    link in between.

    Args:
        folder: The reference folder as stored.
        place: Where it led when the caller resolved it.
        data_folders: PixlStash's own folders (``Vault.data_folders``).
    """
    if not leads_elsewhere(folder, place):
        return None
    refusal = own_folder_refusal(place, data_folders)
    return f"The path is a link to {place}. {refusal}" if refusal else None


def validate_reference_root(
    path: str,
    data_folders: Callable[[], Iterable[str]] | None = None,
    place: str | None = None,
) -> str | None:
    """Validate *path* as a reference folder: a directory, never the whole disk.

    ``validate_reference_folder_path`` is also the check for browsing, where the
    filesystem root and the account container are exactly what the owner walks
    through, so they stay allowed there. A reference folder is indexed and, on
    a scrapheap purge, deleted from, so it must be one directory the owner
    chose: the filesystem root or ``/home`` (``/Users``, ``C:\\Users``) would make
    the whole disk or every account's files the library's. This is the check
    every path that *becomes* a reference root goes through, and the one a
    stored row is checked against before it is used
    (``Vault.reference_root_refusal``).

    A stored row is also refused when it now leads to a folder PixlStash keeps
    its own files in, or to one that contains such a folder: whoever can write
    beside a reference folder could otherwise replace it with a link and have
    the library, the settings or the hub read as reference pictures. A folder
    that leads nowhere else is judged by :func:`stored_root_refusal`.

    Args:
        path: The candidate, or the stored path.
        data_folders: For a stored row, ``Vault.data_folders``. Called only when
            *path* leads elsewhere, because it reads the hub.
        place: Where *path* leads, from a caller that resolved it and goes on to
            use that place. ``None`` resolves it now.

    Returns:
        An error message, or ``None`` when *path* may be a reference folder.
    """
    error = validate_reference_folder_path(path)
    if error is None and place is not None:
        error = validate_reference_folder_path(place)
    if error:
        return error
    real = os.path.realpath(os.path.normpath(path)) if place is None else place
    error = whole_disk_refusal(real)
    if error or data_folders is None or not leads_elsewhere(path, real):
        return error
    return replaced_root_refusal(path, real, data_folders())


def stored_root_refusal(
    folder: str,
    own_folders: "OwnFolders",
    data_folders: Callable[[], Iterable[str]],
    place: str | None = None,
) -> str | None:
    """Why a stored reference folder may not be used now, or ``None``.

    A folder that overlaps one of *own_folders* is refused, link or not. A
    folder that leads to another place is also refused when that place overlaps
    one of *data_folders*, which adds the folder of ``server-config.json``: with
    a custom one, reference folders are often registered beside it.

    Args:
        folder: The reference folder, as it is looked up on this disk.
        own_folders: ``Vault.own_folders``, looked up once by the caller.
        data_folders: ``Vault.data_folders``, read only for a link.
        place: See :func:`validate_reference_root`.
    """
    return validate_reference_root(folder, data_folders, place) or own_folders.refusal(
        folder if place is None else place
    )


def resolve_and_validate_folder_path(path: str) -> tuple[str, str | None]:
    """Resolve *path* once and validate what it resolved to.

    For a route that goes on to use the path: it must use the returned
    ``resolved``, the string that was checked, never resolve the input again (a
    symlink swapped in between would be validated as one directory and used as
    another). A NUL is refused before ``realpath``, which raises on one.

    Returns:
        ``(resolved, error)``: ``error`` is a message to answer 400 with, or
        ``None``; ``resolved`` is ``""`` when the path was refused unresolved.
    """
    if "\x00" in path:
        return "", NUL_PATH_ERROR
    if not os.path.isabs(path):
        return "", "Path must be absolute."
    resolved = os.path.realpath(os.path.normpath(path))
    return resolved, validate_reference_folder_path(resolved)


def reference_link_refusal(
    path: str,
    data_folders: Iterable[str],
    reference_folders: Iterable[str] = (),
    known: Mapping[str, tuple[object, ...]] | None = None,
) -> str | None:
    """Why a reference picture at *path* may not be read, or ``None``.

    A reference folder may hold links, and a link to an ordinary location is
    followed. One whose target lies inside a folder PixlStash keeps its own
    files in, or inside a system folder, is refused: anyone who can write to the
    reference folder could otherwise expose that file as a reference picture, to
    a share link scoped to it among others. The same holds for a reference
    folder that is itself a link into such a folder by now: it is judged by the
    place *path* really goes through (:func:`replaced_root_refusal`).

    Args:
        path: An absolute path to a file in a reference folder.
        data_folders: PixlStash's own folders (``Vault.data_folders``).
        reference_folders: The reference folders. One that lies inside a data
            folder is not refused for that.
        known: :func:`folder_keys` of the data folders, from a caller that
            looked them up earlier.

    Returns:
        The reason, or ``None`` when the file may be read.
    """
    allowed, own = list(reference_folders), list(data_folders)
    held = folder_holding(path, [*allowed, *own], known)
    if held is not None:
        if held[0] not in allowed:
            return f"it leads into a folder of PixlStash's own ({held[0]})"
        refusal = replaced_root_refusal(*held, own)
        if refusal is not None:
            return refusal
    return validate_reference_folder_path(path)


class ReferenceLinkRefused(OSError):
    """A reference picture that :func:`reference_link_refusal` refuses."""


def open_reference_picture(
    path: str,
    data_folders: Iterable[str],
    reference_folders: Iterable[str] = (),
    known: Mapping[str, tuple[object, ...]] | None = None,
) -> BinaryIO:
    """Open a reference picture to read, refused as :func:`reference_link_refusal` says.

    What is read is what was checked (:func:`open_checked`).

    Raises:
        OSError: The file is refused, changed after the check or cannot be
            opened.
    """
    target = real_path(path)
    refusal = reference_link_refusal(target, data_folders, reference_folders, known)
    if refusal is not None:
        raise ReferenceLinkRefused(f"{path} is refused: {refusal}")
    return open_checked(target)


def data_folder_conflict_detail(
    image_root: str, inside: bool, contains: bool
) -> str | None:
    """The refusal for a folder that overlaps the library's own storage.

    Names the data folder and which way round the overlap is, because a bare
    "overlaps" left the owner guessing which folder was meant - a library kept
    inside Downloads makes Downloads unusable, and nothing said so (#1986).
    Shared by every folder kind that refuses the data folder, so they agree.

    Args:
        image_root: The active library's storage, as it should be shown.
        inside: The candidate is ``image_root`` or lies within it.
        contains: The candidate is ``image_root`` or contains it.

    Returns:
        The message, or ``None`` when neither holds.
    """
    if inside and contains:
        return f"This is the PixlStash data folder ({image_root})."
    if inside:
        return f"This folder is inside the PixlStash data folder ({image_root})."
    if contains:
        return (
            f"The PixlStash data folder ({image_root}) is inside this folder. "
            "Pick a folder that does not contain your library."
        )
    return None


def _is_below(path: str, folder: str) -> bool:
    """Whether *path* lies somewhere below *folder*, both canonical.

    ``join`` adds the separator only where *folder* has none: a whole drive
    (``E:\\``) already ends in one, and a second one matched nothing.
    """
    return path.startswith(os.path.join(folder, ""))


class OwnFolders:
    """The folders PixlStash keeps its files in, to compare reference folders with.

    They are looked up once, here, because every read of a reference picture
    compares every reference folder with them.

    Args:
        folders: PixlStash's own folders (``Vault.own_folders``).
    """

    def __init__(self, folders: Iterable[str]):
        self._folders = list(folders)
        # What each of them, and each folder above one, is matched on.
        self._own: dict[object, int] = {}
        self._above: dict[object, int] = {}
        for index, folder in enumerate(self._folders):
            above = [keys for _, keys in _folders_above(folder)]
            for key in above[0]:
                self._own.setdefault(key, index)
            for keys in above:
                for key in keys:
                    self._above.setdefault(key, index)

    def refusal(self, path: str) -> str | None:
        """Refuse a reference folder that is, lies in or holds one of them.

        Compared where *path* leads, so a reference folder that was replaced by
        a link after it was added is judged by its target: a link into the hub
        or config folder would otherwise serve and index PixlStash's own files.
        Folders are matched as :func:`folder_holding` does, so one in other
        letter case and a whole drive are found too.

        Args:
            path: The reference folder. Any shape; resolved here.

        Returns:
            An error message, or ``None`` when *path* overlaps none of them.
        """
        own = self.holder(path)
        if own is None:
            return None
        return own_folder_overlap(own)

    def holder(self, path: str) -> str | None:
        """The one of the folders that *path* is, lies in or holds, or ``None``.

        For :meth:`refusal`, and for a caller that keeps this object: a folder
        it names may have been deleted since, and its file number given to
        another folder, so the caller looks it up again before it believes
        the answer.
        """
        above = [keys for _, keys in _folders_above(path)]
        found = [self._above[key] for key in above[0] if key in self._above]
        found += [self._own[key] for keys in above for key in keys if key in self._own]
        return self._folders[min(found)] if found else None


def own_folder_overlap(own: str) -> str:
    """The refusal of a reference folder that overlaps *own*, one of
    PixlStash's own folders."""
    return f"It overlaps a folder PixlStash keeps its own files in ({own})."


def own_folder_refusal(path: str, own_folders: Iterable[str]) -> str | None:
    """:meth:`OwnFolders.refusal` for a single reference folder."""
    return OwnFolders(own_folders).refusal(path)


def validate_reference_folder_conflicts(
    session: "Session",
    folder: str,
    image_root: str,
    *,
    exclude_id: int | None = None,
) -> str | None:
    """Check a candidate root against the library's storage and every other root.

    One definition, because the two entry points that register a root have to
    answer this identically: ``routes.reference_folders`` (the "add a reference
    folder" routes) and
    ``services.folder_structure_commit_service.register_reference_folder`` (a
    reference-mode folder-structure commit). The commit path used to check
    nothing at all, so a root that *contains* ``image_root``, or that contains
    - or sits inside - another reference folder, was accepted and then indexed
    by two scans that each believe they own the files.

    Every path is resolved before it is compared, for the reason
    `validate_reference_folder_path` resolves its own: these are string
    comparisons, and two names for one directory do not compare equal. The
    "add a reference folder" route stores rows resolved, the commit path did
    not, so a symlink to a registered root - or to one containing
    ``image_root`` - matched no row and was accepted as a free path, and two
    scans then indexed the same files each believing it owned them. Resolving
    here rather than at each call site is the same argument that comment makes:
    a call site is where it gets forgotten.

    Args:
        session: Open session, used to read the registered folders.
        folder: Candidate root. Any shape; resolved here.
        image_root: The active library's own storage; ``""`` when unset.
        exclude_id: A reference folder row to ignore - the one being edited, or
            the row a resumed commit registered for itself.

    Returns:
        An error message, or ``None`` when the path is free to use.
    """
    folder = canonical_path(folder)
    if image_root:
        # Compared canonical, shown as configured: ``normcase`` lowercases the
        # whole path on Windows.
        root = canonical_path(image_root)
        error = data_folder_conflict_detail(
            image_root,
            inside=folder == root or _is_below(folder, root),
            contains=folder == root or _is_below(root, folder),
        )
        if error:
            return error
    for other in session.exec(select(ReferenceFolder)).all():
        if exclude_id is not None and other.id == exclude_id:
            continue
        other_norm = canonical_path(other.folder)
        if folder == other_norm:
            return "A reference folder with this path already exists."
        if _is_below(folder, other_norm):
            return f"Path is inside an existing reference folder: {other.folder}"
        if _is_below(other_norm, folder):
            return f"An existing reference folder is inside this path: {other.folder}"
    return None


def folder_unreadable(path: str) -> bool:
    """Whether the server may not list or enter the folder at *path*.

    The folder is opened for listing rather than asked about with
    ``os.access``: on Windows that reads only the read-only flag, not the
    folder's access list, and on macOS it does not see a privacy (TCC) denial.
    ``os.X_OK`` still applies: a folder that lists but cannot be entered
    (POSIX ``r`` without ``x``) opens none of its files.
    """
    try:
        with os.scandir(path):
            pass
    except OSError as exc:
        logger.debug("Folder %s cannot be listed: %s", path, exc)
        return True
    return not os.access(path, os.X_OK)


def validate_reference_folder_accessible(path: str) -> str | None:
    """Check that a reference folder path is readable at scan time.

    Args:
        path: Resolved (container-side) folder path.

    Returns:
        An error message string if the path is inaccessible, or ``None`` when
        the path is a readable directory.
    """
    if not os.path.isabs(path):
        return "Path must be absolute."

    # Canonicalize before touching the filesystem so checks operate on a
    # normalized, symlink-resolved path.
    secured_path = os.path.realpath(os.path.normpath(path))
    restricted_error = validate_reference_folder_path(secured_path)
    if restricted_error:
        return restricted_error

    if not os.path.isdir(secured_path):
        return f"Path is not a directory or does not exist: {secured_path}"
    if folder_unreadable(secured_path):
        return f"Path is not readable: {secured_path}"
    return None
