"""Spawn the host's file manager on a path.

``os.startfile`` on Windows, ``open`` on macOS, ``xdg-open`` everywhere else,
with the POSIX opener's exit status read, which is what makes a headless host an
honest refusal instead of a reported success (below).

:func:`show_in_file_manager` selects a file instead.

Every caller of this is on the ``LOOPBACK_OWNER_ONLY`` red line
(``docs/backend_architecture.md`` §16.3.1) - it drives the server process's own
shell, which is authority over the host rather than over any row.
"""

import ctypes
import os
import subprocess
import sys
from pathlib import Path

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.path_utils import strip_windows_namespace
from pixlstash.utils.system_utils import outside_program_env
from pixlstash.utils.win32_api import win32

logger = get_logger(__name__)

_COINIT_APARTMENTTHREADED = 0x2
# Long enough for a file manager to start from cold, since the call is answered
# only once it has.
_SHOW_ITEMS_TIMEOUT_S = 10


def open_in_file_manager(path: str) -> bool:
    """Open *path* in the host's file manager. ``False`` when it did not.

    **The POSIX openers' exit status is read.** A headless or containerised
    host usually *has* ``xdg-open`` - it is a shell script - and it exits
    non-zero (1–4, documented) when there is no desktop to hand the path to,
    so ignoring the status reports success for the exact deployment where
    nothing opened. ``open`` on macOS behaves the same way.
    Windows' ``os.startfile`` has no status to read and raises instead.

    The opener returns as soon as it has handed the path over, not when the
    window is up, so waiting on it costs a few milliseconds rather than the
    file manager's start-up.

    Args:
        path: An existing directory or file on the server's own disk.

    Returns:
        True when the opener accepted the path. False when there is nothing at
        *path*, or the opener is absent, or it refused - all three are a
        refusal to report rather than a crash.
    """
    if not path or not os.path.exists(path):
        logger.warning("Refusing to open %r: nothing is there.", path)
        return False
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)  # noqa: S606 - Windows' own shell-open verb
            return True
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        completed = subprocess.run(
            [opener, path], env=outside_program_env(), check=False
        )
        if completed.returncode != 0:
            logger.warning(
                "%s refused to open %s (exit %s); this host most likely has no "
                "desktop session to open it in.",
                opener,
                path,
                completed.returncode,
            )
            return False
        return True
    except Exception:
        # With the traceback: what lands here is platform-specific and varies by
        # desktop - a missing opener, a permission error, a Windows shell verb
        # that failed - and the frame is the only thing that says which.
        logger.exception(
            "Failed to open %s in the host file manager (platform %s).",
            path,
            sys.platform,
        )
        return False


def show_in_file_manager(file_path: str) -> bool:
    """Open the file manager on *file_path*'s folder, the file selected.

    A desktop that cannot select the file opens its folder instead, and the
    reason is logged. On Linux that is any file manager without
    ``org.freedesktop.FileManager1``.

    Args:
        file_path: A file on the server's own disk.

    Returns:
        True when a file manager accepted the path, False as
        :func:`open_in_file_manager` reports it.
    """
    if not file_path or not os.path.isfile(file_path):
        logger.warning("Refusing to show %r: no file is there.", file_path)
        return False
    if sys.platform == "darwin":
        try:
            completed = subprocess.run(
                ["open", "-R", file_path], env=outside_program_env(), check=False
            )
        except Exception:
            logger.exception("Failed to show %s in Finder.", file_path)
            return False
        if completed.returncode != 0:
            logger.warning(
                "open -R refused %s (exit %s).", file_path, completed.returncode
            )
            return False
        return True
    try:
        if sys.platform.startswith("win"):
            _select_in_explorer(file_path)
        else:
            _select_over_dbus(file_path)
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(
            "Could not select %s in the file manager, opening its folder: %s %s",
            file_path,
            exc,
            (getattr(exc, "stderr", None) or "").strip()[:500],
        )
    return open_in_file_manager(os.path.dirname(file_path))


def _select_in_explorer(file_path: str) -> None:
    """Select *file_path* through the Windows shell.

    Not ``explorer /select,``: with a path over 260 characters that selects a
    folder instead of the file, and it reports nothing.

    Raises:
        OSError: The shell refused the path.
    """
    api = win32()
    # The shell refuses '/', which folder imports store, and a \\?\ prefix.
    path = os.path.normpath(strip_windows_namespace(file_path))
    api.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
    try:
        item = ctypes.c_void_p()
        api.SHParseDisplayName(path, None, ctypes.byref(item), 0, None)
        try:
            api.SHOpenFolderAndSelectItems(item, 0, None, 0)
        finally:
            api.CoTaskMemFree(item)
    finally:
        api.CoUninitialize()


def _select_over_dbus(file_path: str) -> None:
    """Select *file_path* through the desktop's ``FileManager1`` service.

    Raises:
        OSError: ``gdbus`` is not installed.
        subprocess.SubprocessError: No file manager answered.
    """
    # gdbus comes with gio, which Open with already uses. The URI is percent
    # encoded, so it holds no quote to end the list literal early.
    uri = Path(os.path.abspath(file_path)).as_uri()
    subprocess.run(
        [
            "gdbus",
            "call",
            "--session",
            f"--timeout={_SHOW_ITEMS_TIMEOUT_S}",
            "--dest=org.freedesktop.FileManager1",
            "--object-path=/org/freedesktop/FileManager1",
            "--method=org.freedesktop.FileManager1.ShowItems",
            f"['{uri}']",
            "",
        ],
        capture_output=True,
        text=True,
        timeout=_SHOW_ITEMS_TIMEOUT_S + 5,
        check=True,
    )
