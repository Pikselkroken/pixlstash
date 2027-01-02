"""Filesystem browsing API - server-side directory picker for native installs."""

import ctypes
import errno
import os
import re
from typing import Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request
from pydantic import BaseModel

from pixlstash.pixl_logging import get_logger
from pixlstash.services.model_folder_scanner import SHELF_MODEL_SUFFIXES
from pixlstash.utils.media_files import (
    is_storable_name,
    is_supported_media_file,
    warn_unstorable,
)
from pixlstash.utils.reference_folder_validator import validate_reference_folder_path
from pixlstash.utils.path_utils import resolve_path_within

logger = get_logger(__name__)

# Matches any non-empty string that contains no null bytes or newlines.
# Applied with re.fullmatch() after os.path.realpath() so that CodeQL
# recognises the result as a path-injection barrier (realpath itself does
# not break the taint chain in CodeQL's model).
_SAFE_RESOLVED_PATH_RE = re.compile(r"[^\x00\n]+")


class FilesystemEntry(BaseModel):
    name: str
    path: str
    is_dir: bool
    # Files are listed only when the caller asks for them, so this is False on
    # every entry of a plain folder listing rather than merely absent.
    is_file: bool = False
    image_count: int = 0


class FilesystemBrowseResponse(BaseModel):
    path: str
    parent: Optional[str]
    image_count: int
    entries: list[FilesystemEntry]


class FilesystemPlace(BaseModel):
    name: str
    path: str
    # drive, usb, network or disc for a drive; home, pictures or downloads for
    # a place. The picker draws its icon from it.
    kind: str
    # False for a drive that cannot be opened now, such as an empty DVD drive or
    # a card reader with no card. The picker lists it dimmed.
    ready: bool = True
    # A Windows drive's letter, such as "D:", shown beside its name. The path
    # cannot carry it: a mapped or subst drive's path is where it points.
    letter: str = ""


class FilesystemPlacesResponse(BaseModel):
    drives: list[FilesystemPlace]
    places: list[FilesystemPlace]


class FilesystemCreateFolderRequest(BaseModel):
    path: str


class FilesystemCreateFolderResponse(BaseModel):
    status: str
    path: str


# GetDriveTypeW's answers that get their own icon. Anything else is a disk.
_WINDOWS_DRIVE_KINDS = {2: "usb", 4: "network", 5: "disc"}
_WINDOWS_DRIVE_NAMES = {
    "drive": "Local disk",
    "usb": "Removable disk",
    "network": "Network drive",
    "disc": "DVD drive",
}
_SEM_FAILCRITICALERRORS = 1

# Where a disk the owner added is mounted: udisks under /media/<user> and
# /run/media/<user>, by hand under /mnt, and macOS under /Volumes.
_MOUNT_BASES = ("/media", "/run/media", "/mnt", "/Volumes")
_REMOVABLE_MOUNT_BASES = ("/media", "/run/media")

# Windows errors that mean the folder name itself is the problem: a character
# it refuses (123), a bad path (161), a name too long (206) or an invalid
# directory name (267). Python gives most Windows errors it has no errno for
# EINVAL, so on Windows the winerror decides, not the errno.
_WINDOWS_BAD_NAME_ERRORS = frozenset({123, 161, 206, 267})
_POSIX_BAD_NAME_ERRNOS = frozenset({errno.EINVAL, errno.ENAMETOOLONG})


def _is_bad_folder_name_error(exc: OSError) -> bool:
    """Whether *exc*, raised by ``mkdir``, says the name cannot be a folder."""
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in _WINDOWS_BAD_NAME_ERRORS
    return exc.errno in _POSIX_BAD_NAME_ERRNOS


def _windows_drives() -> list[FilesystemPlace]:
    """Every drive letter, with its volume name and whether it can be opened."""
    kernel32 = ctypes.windll.kernel32
    # An empty removable drive must not raise an "insert a disk" box on the
    # server's desktop while it is asked for its volume name.
    old_mode = ctypes.c_uint()
    kernel32.SetThreadErrorMode(_SEM_FAILCRITICALERRORS, ctypes.byref(old_mode))
    try:
        drives = []
        mask = kernel32.GetLogicalDrives()
        for index in range(26):
            if not (mask >> index) & 1:
                continue
            root = f"{chr(ord('A') + index)}:\\"
            kind = _WINDOWS_DRIVE_KINDS.get(kernel32.GetDriveTypeW(root), "drive")
            label = ctypes.create_unicode_buffer(261)
            # ponytail: a disconnected network drive (or, on POSIX, a dead
            # NFS mount) can hold this request for seconds; ask per drive in
            # threads with a timeout if that shows up.
            ready = bool(
                kernel32.GetVolumeInformationW(
                    root, label, len(label), None, None, None, None, 0
                )
            )
            drives.append(
                FilesystemPlace(
                    name=label.value or _WINDOWS_DRIVE_NAMES[kind],
                    letter=root[:2],
                    path=root,
                    kind=kind,
                    ready=ready,
                )
            )
        return drives
    finally:
        kernel32.SetThreadErrorMode(old_mode.value, None)


def _mounts_below(base: str, depth: int) -> list[str]:
    """Mount points in ``base``, looking ``depth`` levels down."""
    try:
        children = sorted(os.scandir(base), key=lambda e: e.name.lower())
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("Cannot list %s for mounted disks: %s", base, exc)
        return []
    warn_unstorable(base, [c.name for c in children if not is_storable_name(c.name)])
    found = []
    for child in children:
        if not is_storable_name(child.name):
            continue
        try:
            is_dir = child.is_dir(follow_symlinks=False)
        except OSError as exc:
            logger.warning("Cannot read %s for mounted disks: %s", child.path, exc)
            continue
        if not is_dir:
            continue
        if os.path.ismount(child.path):
            found.append(child.path)
        elif depth > 1:
            found.extend(_mounts_below(child.path, depth - 1))
    return found


def _posix_drives() -> list[FilesystemPlace]:
    """The root, then every disk mounted where desktops mount them."""
    drives = [FilesystemPlace(name="File system", path="/", kind="drive")]
    for base in _MOUNT_BASES:
        kind = "usb" if base in _REMOVABLE_MOUNT_BASES else "drive"
        for mount in _mounts_below(base, depth=2):
            drives.append(
                FilesystemPlace(name=os.path.basename(mount), path=mount, kind=kind)
            )
    return drives


def _places() -> list[FilesystemPlace]:
    """Home, Pictures and Downloads, where they exist."""
    home = os.path.expanduser("~")
    # ponytail: the plain folder names only; a Pictures folder moved by
    # OneDrive or renamed by a localized XDG setup is not followed.
    candidates = (
        ("Home", home, "home"),
        ("Pictures", os.path.join(home, "Pictures"), "pictures"),
        ("Downloads", os.path.join(home, "Downloads"), "downloads"),
    )
    return [
        FilesystemPlace(name=name, path=os.path.realpath(path), kind=kind)
        for name, path, kind in candidates
        if os.path.isdir(path)
    ]


def create_router(server) -> APIRouter:
    router = APIRouter()

    def _require_owner_filesystem_request(request: Request) -> None:
        # Owner identity + locality (LOCAL_OWNER_ONLY, §16.3) are enforced by the
        # centralised authz gate before this handler runs. This helper now carries
        # only the operational Docker-mode restriction, which is not an authz rule.
        if server.running_in_docker():
            raise HTTPException(
                status_code=403,
                detail="Filesystem browsing is not available in Docker mode.",
            )

    def _allowed_roots() -> list[str]:
        return [
            os.path.realpath(r)
            for r in (server._server_config.get("filesystem_roots") or [])
            if isinstance(r, str) and r
        ]

    def _resolve_safe_directory_path(path: str) -> str:
        validation_error = validate_reference_folder_path(path)
        if validation_error:
            raise HTTPException(status_code=400, detail=validation_error)

        resolved = os.path.realpath(os.path.normpath(path))
        allowed_roots = _allowed_roots()
        if allowed_roots:
            if not any(
                resolved == root or resolved.startswith(root + os.sep)
                for root in allowed_roots
            ):
                raise HTTPException(
                    status_code=403,
                    detail="Path is not within any configured filesystem root.",
                )

        _m = _SAFE_RESOLVED_PATH_RE.fullmatch(resolved)
        if not _m:
            raise HTTPException(status_code=400, detail="Invalid path.")
        return _m.group(0)

    @router.get(
        "/filesystem/browse",
        summary="Browse server filesystem",
        description=(
            "Returns immediate child entries of the requested directory. "
            "Available in native (non-Docker) installs only. "
            "Requires authentication."
        ),
        response_model=FilesystemBrowseResponse,
    )
    def browse_filesystem(
        request: Request,
        path: Optional[str] = Query(
            default=None,
            description="Absolute directory path to list. Defaults to home directory.",
        ),
        show_hidden: bool = Query(
            default=False, description="Include hidden (dot-prefixed) entries."
        ),
        include_model_files: bool = Query(
            default=False,
            description=(
                "Also list model files, for the shelf's `Add file` picker. Off "
                "by default: every other caller is choosing a directory, and a "
                "folder of 1,800 adapters would bury the subfolders in them."
            ),
        ),
    ):
        _require_owner_filesystem_request(request)

        browse_path = path or os.path.expanduser("~")
        # Canonicalize: os.path.realpath resolves all symlinks and '..' segments,
        # guaranteeing an absolute path with no traversal sequences.
        # re.fullmatch().group(0) is the CodeQL-recognised path-injection barrier
        # for Python. We apply it to the canonical resolved string as a whole.
        safe_browse_path = _resolve_safe_directory_path(browse_path)

        if not os.path.isdir(safe_browse_path):
            raise HTTPException(status_code=404, detail="Directory not found.")

        try:
            raw_entries = os.scandir(safe_browse_path)
        except PermissionError:
            raise HTTPException(status_code=403, detail="Permission denied.")

        entries: list[FilesystemEntry] = []
        image_count = 0
        unstorable: list[str] = []
        for entry in sorted(raw_entries, key=lambda e: e.name.lower()):
            if not show_hidden and entry.name.startswith("."):
                continue

            try:
                is_dir = entry.is_dir(follow_symlinks=True)
            except OSError:
                # Skip entries that cannot be accessed (e.g. permission issues).
                continue

            # Keep results constrained to the browsed directory even if an
            # entry is a symlink that points somewhere else.
            try:
                safe_entry_path = resolve_path_within(safe_browse_path, entry.name)
            except (OSError, ValueError):
                # Skip entries that cannot be resolved within the parent directory (e.g. broken symlinks or entries with permission issues).
                #
                # A DIRECTORY symlink leaving the tree is the exception, and it
                # is ordinary rather than suspect: `Models -> /vault/Models` is
                # how a launcher keeps its models off the system disk, and the
                # folder picker was dropping exactly those - silently, so the
                # folder simply was not there to click. Nothing is loosened by
                # listing it: this route browses any directory the owner names,
                # so it is reachable by typing the path already, and the
                # fallback is the same sanitizer the browsed path itself goes
                # through (blocklist, configured roots, then the fullmatch
                # barrier). Files still get containment - a listed file is a
                # file this route is offering to read.
                if not is_dir:
                    continue
                try:
                    safe_entry_path = _resolve_safe_directory_path(
                        os.path.join(safe_browse_path, entry.name)
                    )
                except HTTPException:
                    continue
            if safe_entry_path == safe_browse_path:
                continue
            # The path as well: a folder link can lead to a name of that kind.
            if not (is_storable_name(entry.name) and is_storable_name(safe_entry_path)):
                unstorable.append(entry.name)
                continue
            if is_dir:
                entries.append(
                    FilesystemEntry(
                        name=entry.name,
                        path=safe_entry_path,
                        is_dir=True,
                        image_count=0,
                    )
                )
                continue

            try:
                is_file = entry.is_file(follow_symlinks=True)
            except OSError:
                # Skip entries that cannot be accessed (e.g. permission issues).
                continue
            if is_file and is_supported_media_file(entry.name):
                image_count += 1
            if (
                is_file
                and include_model_files
                and entry.name.lower().endswith(SHELF_MODEL_SUFFIXES)
            ):
                entries.append(
                    FilesystemEntry(
                        name=entry.name,
                        path=safe_entry_path,
                        is_dir=False,
                        is_file=True,
                    )
                )

        warn_unstorable(safe_browse_path, unstorable)

        # Directories first, then files, each by name. A no-op for a listing that
        # holds only directories, which is every listing but the picker's.
        entries.sort(key=lambda item: (not item.is_dir, item.name.lower()))

        # None at the top of a drive (`/`, `C:\`, a UNC share), whose dirname
        # is itself, and at a configured root, whose parent cannot be browsed.
        # The picker shows its up row only when there is somewhere to go.
        parent = os.path.dirname(safe_browse_path)
        if parent == safe_browse_path:
            parent = None
        else:
            try:
                _resolve_safe_directory_path(parent)
            except HTTPException:
                parent = None

        return FilesystemBrowseResponse(
            path=safe_browse_path,
            parent=parent,
            image_count=image_count,
            entries=entries,
        )

    @router.get(
        "/filesystem/places",
        summary="List drives and places for the folder picker",
        description=(
            "Returns the server's drives (drive letters on Windows; the root "
            "and mounted disks elsewhere) and its Home, Pictures and Downloads "
            "folders, leaving out any the picker could not browse. Available "
            "in native (non-Docker) installs only."
        ),
        response_model=FilesystemPlacesResponse,
    )
    def list_filesystem_places(request: Request):
        _require_owner_filesystem_request(request)

        def browsable(items: list[FilesystemPlace]) -> list[FilesystemPlace]:
            # Each path as browse will report it, so the picker can tell which
            # item the open folder is in: a mapped drive resolves to its share.
            # Items the picker could not open (blocklist, roots) are left out.
            kept = []
            for item in items:
                try:
                    item.path = _resolve_safe_directory_path(item.path)
                except HTTPException:
                    continue
                kept.append(item)
            return kept

        drives = _windows_drives() if os.name == "nt" else _posix_drives()
        return FilesystemPlacesResponse(
            drives=browsable(drives), places=browsable(_places())
        )

    @router.post(
        "/filesystem/folders",
        summary="Create a server filesystem folder",
        description=(
            "Creates a new directory for native owner installs. Used by the "
            "folder picker when choosing relocation destinations."
        ),
        response_model=FilesystemCreateFolderResponse,
    )
    def create_filesystem_folder(
        request: Request,
        payload: FilesystemCreateFolderRequest = Body(...),
    ):
        _require_owner_filesystem_request(request)
        target = _resolve_safe_directory_path(payload.path)
        parent = os.path.dirname(target)
        if not os.path.isdir(parent):
            raise HTTPException(status_code=404, detail="Parent folder not found.")
        try:
            target = resolve_path_within(parent, os.path.basename(target))
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid folder path.")
        if os.path.exists(target):
            raise HTTPException(status_code=409, detail="Folder already exists.")
        try:
            os.mkdir(target)
        except PermissionError:
            raise HTTPException(status_code=403, detail="Permission denied.")
        except OSError as exc:
            # The OS text carries the full path and a "[WinError 123]" prefix:
            # it goes to the log, and the picker shows a plain sentence.
            logger.error("Could not create folder %s: %s", target, exc)
            if _is_bad_folder_name_error(exc):
                raise HTTPException(
                    status_code=400,
                    detail="This name cannot be used for a folder. Choose another name.",
                ) from exc
            raise HTTPException(
                status_code=500,
                detail=f"Could not create the folder: {exc.strerror or 'unknown error'}.",
            ) from exc
        return FilesystemCreateFolderResponse(status="success", path=target)

    return router
