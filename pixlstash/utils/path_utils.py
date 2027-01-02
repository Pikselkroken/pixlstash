"""Path safety utilities for server-side file I/O."""

import ctypes
import errno
import ntpath
import os
import re
import shutil
import stat
from pathlib import Path
from typing import BinaryIO, Iterable

try:  # Windows-only; turns a file descriptor into the handle Windows checks.
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.win32_api import win32

logger = get_logger(__name__)

# Windows' extended-length prefixes, and a drive path after the first one.
_EXTENDED_PREFIX = "\\\\?\\"
_EXTENDED_UNC_PREFIX = "\\\\?\\UNC\\"
_DRIVE_PATH = re.compile(r"[A-Za-z]:\\")
# A Win32 namespace prefix (``\\?\`` or ``\\.\``) before a drive or a UNC
# share, as ``ntpath.normpath`` leaves it. Case-insensitive, as Windows is.
_NAMESPACE_DRIVE = re.compile(r"^\\\\[?.]\\(?=[A-Za-z]:(?:\\|$))")
_NAMESPACE_UNC = re.compile(r"^\\\\[?.]\\UNC\\", re.IGNORECASE)


class LibraryRootsUnavailable(RuntimeError):
    """A list of the library's own roots could not be read.

    Raised by the helpers that answer "which directories belong to this
    library" - :meth:`pixlstash.vault.Vault.reference_folder_roots` and
    :func:`pixlstash.services.config_service.get_import_folder_paths` - instead
    of returning an empty collection, because "there are none" and "we do not
    know" are the same value with opposite safety (#1177 items 59, and the
    import-folder sibling found in its review).

    Each list is read as an **allowlist** in one place and a **blocklist** in
    another. The scrapheap purge asks which roots its unattended ``os.remove``
    may follow a stored path into, where empty means "only ``image_root``" and
    is safe. The folder-export destination check asks which roots nothing may
    be written into, where empty means "nothing to avoid" and permits exactly
    what the check exists to refuse. No single value
    is safe in both directions, so the failure is made distinguishable and the
    caller picks the direction.
    """


def _without_added_prefix(path: str, resolved: str) -> str:
    """*resolved* without a ``\\\\?\\`` prefix Windows' ``realpath`` added.

    ``realpath`` keeps the prefix it added to a missing path when a parent
    appears in between, so the plain spelling is resolved again. A prefix the
    caller wrote, and a volume GUID path (which has no plain spelling), are kept.
    """
    # Normalised first, as realpath does, so ``//?/C:/`` is a prefix as given.
    given_prefix = ntpath.normpath(path).startswith(_EXTENDED_PREFIX)
    if given_prefix or not resolved.startswith(_EXTENDED_PREFIX):
        return resolved
    if resolved.startswith(_EXTENDED_UNC_PREFIX):
        plain = "\\\\" + resolved[len(_EXTENDED_UNC_PREFIX) :]
    elif _DRIVE_PATH.match(resolved, len(_EXTENDED_PREFIX)):
        plain = resolved[len(_EXTENDED_PREFIX) :]
    else:
        return resolved
    return os.path.realpath(plain)


def real_path(path: str | os.PathLike[str]) -> str:
    """``os.path.realpath``, spelled plainly on Windows whatever raced it.

    Use it wherever a resolved path is compared with another (containment, or
    the same file named twice) and may not exist yet.
    """
    path = os.fspath(path)
    resolved = os.path.realpath(path)
    if os.name != "nt":
        return resolved
    return _without_added_prefix(path, resolved)


def resolve_path_within(base_dir: str, *segments: str) -> str:
    """Resolve a path and confirm it remains strictly within *base_dir*.

    Args:
        base_dir: The permitted root directory.
        *segments: Path segments to join under *base_dir*. These may contain
            user-supplied values (e.g. filenames from HTTP requests or DB
            rows) and must not escape the root even through ``..`` components
            or symbolic links.

    Returns:
        The resolved absolute path.

    Raises:
        ValueError: If the resolved path would escape *base_dir*.

    Note:
        Some call sites pass values that are structurally incapable of path
        traversal - for example, integer IDs formatted into a fixed filename
        template such as ``f"character_{id}.png"`` where FastAPI has already
        validated the ``int`` type.  Those uses are redundant from a security
        standpoint but are kept intentionally so that CodeQL's taint-tracking
        analysis sees a recognised sanitizer at every path-construction site
        and does not emit false-positive findings that would need to be
        manually dismissed.
    """
    joined = os.path.join(base_dir, *segments)
    resolved = real_path(joined)
    safe_base = real_path(base_dir)
    try:
        common = os.path.commonpath([resolved, safe_base])
    except ValueError as exc:
        # Different drives / roots (not within base).
        raise ValueError(
            f"Path would escape allowed directory: {segments!r} is not within {base_dir!r}"
        ) from exc

    if common != safe_base:
        raise ValueError(
            f"Path would escape allowed directory: {segments!r} is not within {base_dir!r}"
        )
    return resolved


def strip_windows_namespace(path: str) -> str:
    """*path* in its plain Windows spelling, without a namespace prefix.

    ``\\\\?\\C:\\x`` and ``\\\\.\\C:\\x`` become ``C:\\x``;
    ``\\\\?\\UNC\\srv\\share`` becomes ``\\\\srv\\share``. Windows' ``realpath``
    keeps a prefix the caller wrote, and ``commonpath`` reads ``\\\\?\\C:`` as
    another drive than ``C:``, so a folder spelled with the prefix was never
    "within" the same folder spelled plainly. A guard that refuses an overlap
    then let it through. A path with no plain spelling (a volume GUID,
    ``GLOBALROOT``, a device) is returned as given.

    A pure ``ntpath`` string operation, so it behaves the same on any platform;
    callers apply it only on Windows (`plain_path`).
    """
    normalised = ntpath.normpath(path)
    unc = _NAMESPACE_UNC.match(normalised)
    if unc:
        return "\\\\" + normalised[unc.end() :]
    match = _NAMESPACE_DRIVE.match(normalised)
    if match:
        plain = normalised[match.end() :]
        # ``\\?\C:`` names the drive's root; a bare ``C:`` is its working folder.
        return plain + "\\" if len(plain) == 2 else plain
    return path


def plain_path(path: str) -> str:
    """*path* without a Windows namespace prefix; unchanged on other systems.

    For comparing two folders, where one spelling must not hide that they
    are the same folder or one holds the other.
    """
    if os.name != "nt" or not path:
        return path
    return strip_windows_namespace(path)


def _comparable(path: str) -> str:
    r"""*path*, already normalised, as ``path_is_within`` compares it.

    ``\\nas\pics`` and ``\\nas\pics\`` are one folder, the root of a network share.
    ``commonpath`` reads the first as a relative path and will not compare it
    with a folder on the share, so it gets the separator.
    """
    path = os.path.normcase(path)
    drive, rest = os.path.splitdrive(path)
    return path + "\\" if drive.startswith("\\\\") and not rest else path


def path_is_within(path: str, base: str) -> bool:
    """Whether *path* lies within *base*, lexically or after symlink resolution.

    Unlike :func:`resolve_path_within` this answers a question instead of
    raising, and it does not rewrite the path. Use it where a caller holds an
    already-absolute path and must decide whether to act on it.

    The lexical check (``normpath``) neutralises ``..`` components without
    resolving symlinks, so a library whose *content* is reached through a
    symlink is not refused. The ``realpath`` check then additionally accepts a
    path spelled through a different alias of the same directory (e.g. a
    symlinked root). A symlink planted *inside* an allowed root that points
    outside it is therefore accepted: planting one requires filesystem write
    access, which is a bigger problem than this check is for.

    Args:
        path: The path to test. An empty value is never within anything.
        base: The directory *path* must be under.

    Returns:
        True when *path* is contained in *base*.
    """
    if not path or not base:
        return False
    try:
        # Both spellings plain first: a ``\\?\`` prefix on one side read as
        # another drive, so "not within", and an overlap guard let it through.
        norm_path = _comparable(os.path.normpath(plain_path(path)))
        norm_base = _comparable(os.path.normpath(plain_path(base)))
        if os.path.commonpath([norm_path, norm_base]) == norm_base:
            return True
        resolved_path = _comparable(plain_path(real_path(path)))
        resolved_base = _comparable(plain_path(real_path(base)))
        return os.path.commonpath([resolved_path, resolved_base]) == resolved_base
    except ValueError:
        # Mixed absolute/relative paths or different drives: not within.
        return False


def lexically_within(path: str, bases: "Iterable[str]") -> bool:
    """Whether *path* lies under one of *bases*, judged by its spelling alone.

    The stored path is what is checked, because a backup or a row controls it:
    ``..`` components are collapsed first, so a path cannot climb out of a root,
    but no symlink in the path is followed. A symlink the owner made inside a
    root is therefore served, and what it points at is not the question here.

    Each base is accepted in its lexical form and in its resolved form, so a
    root the owner reached through a symlink still matches the paths spelled
    either way. Only the roots are resolved; the path is never resolved.

    Args:
        path: An absolute path (a picture's joined stored path).
        bases: The roots the path may lie under.

    Returns:
        True when the normalised *path* is a root or lies below one.
    """
    if not path:
        return False
    target = os.path.normcase(os.path.normpath(path))
    bases = [base for base in bases if base]

    def under(spelling: str) -> bool:
        root = os.path.normcase(spelling)
        if not root.endswith(os.sep):
            root += os.sep
        return target + os.sep == root or target.startswith(root)

    # Every spelling first, then the resolved forms: resolving reads the disk,
    # and a path of another computer can take milliseconds to ask about.
    return any(under(os.path.normpath(base)) for base in bases) or any(
        under(real_path(base)) for base in bases
    )


def require_regular_file(path: str) -> None:
    """Raise unless *path* is a regular file, following a symlink as ``open`` does.

    For a reader handed a path it found in a folder: opening a named pipe to
    read waits for a writer, so one named like a picture or a model would hold
    the reader for good. The error is ``shutil.SpecialFileError``, an
    ``OSError``, so a caller's ``except OSError`` treats the path as
    unreadable; a missing path raises ``FileNotFoundError`` as ``open`` does.
    """
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise shutil.SpecialFileError(f"{path} is not a regular file")


#: Errors that say a path names no file. After any other one the disk gave no
#: answer, and the file may well be there.
NO_SUCH_FILE_ERRNOS = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG)


def may_be_file(path: str) -> bool:
    """Whether a file is at *path*, or the disk gave no answer.

    ``os.path.isfile`` says ``False`` to both a missing file and a failed look,
    so a caller that is about to delete would take one for the other.
    """
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError as exc:
        if exc.errno in NO_SUCH_FILE_ERRNOS:
            return False
        logger.warning("Cannot tell whether a file is at %s: %s", path, exc)
        return True


# The reparse tag of a Windows junction. ``stat`` names it only on Windows.
JUNCTION_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def is_junction(path: str) -> bool:
    """Whether *path* is a Windows junction, which ``os.path.islink`` does not see.

    What ``os.path.isjunction`` does on 3.12, spelled out so 3.11 gets it too.
    Only the junction tag counts, not every reparse point: a cloud placeholder
    directory is one too.

    Raises:
        OSError: *path* cannot be read.
    """
    return getattr(os.lstat(path), "st_reparse_tag", 0) == JUNCTION_TAG


# Windows has no O_NONBLOCK, and opening a named pipe there does not wait.
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def open_unchanged(path: str, size: int, mtime_ns: int) -> BinaryIO:
    """Open *path* to read, if it still has the size and mtime recorded for it.

    Compared on the open descriptor rather than the name, so a link repointed
    after the comparison cannot swap in another file: what is read is what was
    compared. A changed file raises ``OSError``, as an unreadable one does.
    The type is checked on the descriptor too, after an open that does not
    wait, so a named pipe raises ``shutil.SpecialFileError`` instead of holding
    the reader for a writer.
    """
    handle = open(
        path, "rb", opener=lambda name, flags: os.open(name, flags | _NONBLOCK)
    )
    try:
        status = os.fstat(handle.fileno())
        if not stat.S_ISREG(status.st_mode):
            raise shutil.SpecialFileError(f"{path} is not a regular file")
        if (status.st_size, status.st_mtime_ns) != (size, mtime_ns):
            raise OSError(f"{path} has changed since it was recorded")
        if _NONBLOCK:
            os.set_blocking(handle.fileno(), True)
    except BaseException:
        handle.close()
        raise
    return handle


def is_within(resolved: str, folder: str) -> bool:
    """Whether the resolved path *resolved* lies inside *folder*, as spelled."""
    try:
        return os.path.commonpath([folder, resolved]) == folder
    except ValueError:  # on another drive
        return False


# O_PATH needs only search permission, so a folder on the way that can be
# passed through but not listed (another user's 0711 home) does not stop a
# walk. macOS has no O_PATH, but from macOS 13 O_SEARCH asks for the same. On an
# older macOS each folder must be readable.
_WALK_FLAGS = (
    getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
)


def open_folder_nofollow(folder: str) -> int:
    """A descriptor on the resolved *folder*, walked from the root without
    following a link.

    Each folder from ``/`` down is opened relative to the one before, so a
    folder on the way swapped for a link fails the walk (``ELOOP`` or
    ``ENOTDIR``) instead of leading it elsewhere. POSIX only: Windows has no
    ``dir_fd``.
    """
    fd = os.open("/", _WALK_FLAGS)
    try:
        for name in Path(folder).parts[1:]:
            child = os.open(name, _WALK_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def final_path_of_handle(handle: int) -> str:
    """The path Windows resolves an open *handle* to, spelled as ``realpath``
    spells it, so it compares with a path resolved that way."""
    api = win32()
    buffer = ctypes.create_unicode_buffer(32768)
    if not api.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return plain_path(buffer.value)


def open_within(path: str, folder: str) -> BinaryIO:
    """Open the regular file *path* to read, checked on the handle to lie
    inside *folder*.

    *folder* is already resolved and is not resolved again. A path check
    followed by an open by name lets a file swapped for a link in between be
    read where the link leads. Here what is read is what was checked:

    - POSIX: *path* is resolved, must lie inside *folder*, and is then opened
      by walking that resolved path from the root without following any link.
      A link swapped in anywhere on it after the resolve fails the open. A
      link to a file inside *folder* still opens, as its target.
    - Windows: *path* is resolved and must lie inside *folder*; the file is
      then opened, and the path its handle resolves to must lie inside
      *folder* too.

    A hard link is the file itself and passes either way.

    Raises ``OSError`` when the file leads outside *folder*, is not a regular
    file (``shutil.SpecialFileError``, after an open that does not wait for a
    named pipe's writer) or cannot be opened.
    """
    resolved = real_path(path)
    # A plain startswith() on the realpath, inline before the opens: the
    # containment check CodeQL's path-injection model recognises.
    if not resolved.startswith(os.path.join(folder, "")):
        raise OSError(f"{path} leads to {resolved}, outside {folder}")
    if os.name == "nt":
        # Opened by its resolved name; the handle's own path is what counts.
        handle = open(resolved, "rb")
        try:
            resolved = final_path_of_handle(msvcrt.get_osfhandle(handle.fileno()))
            if not is_within(resolved, plain_path(folder)):
                raise OSError(f"{path} leads to {resolved}, outside {folder}")
        except BaseException:
            handle.close()
            raise
    else:
        parent = open_folder_nofollow(os.path.dirname(resolved))
        try:
            fd = os.open(
                os.path.basename(resolved),
                os.O_RDONLY | os.O_NOFOLLOW | _NONBLOCK,
                dir_fd=parent,
            )
        finally:
            os.close(parent)
        try:
            handle = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
    try:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise shutil.SpecialFileError(f"{path} is not a regular file")
        if _NONBLOCK:
            os.set_blocking(handle.fileno(), True)
    except BaseException:
        handle.close()
        raise
    return handle


def open_resolved(path: str) -> BinaryIO:
    """Open the file *path* leads to, wherever that is, as :func:`open_within`
    does: links are followed once, before the open, and anything but a regular
    file raises ``OSError`` without waiting for it."""
    target = real_path(path)
    return open_within(target, os.path.dirname(target))


def open_checked(target: str) -> BinaryIO:
    """Open *target*, a path that was resolved and then checked by the caller.

    A link or another file that took its place, or that of a folder above it,
    after the check is not read. ``open_within`` alone would follow a link to a
    file further down in the same folder, so the handle is also compared with
    what ``os.lstat`` finds at *target*.

    Raises:
        OSError: The file changed after the check, is not a regular file or
            cannot be opened.
    """
    checked = os.lstat(target)
    handle = open_within(target, os.path.dirname(target))
    if not os.path.samestat(os.fstat(handle.fileno()), checked):
        handle.close()
        raise OSError(f"{target} changed after it was checked, so it was not read.")
    return handle
