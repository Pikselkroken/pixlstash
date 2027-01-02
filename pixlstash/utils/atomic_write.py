"""Atomic file-write helpers.

Writing config via ``open(path, "w")`` truncates the file at open, so a crash
or power loss mid-write leaves a zero-length or half-written file.  For
``server-config.json`` that is fatal: the server cannot parse it on the next
boot.  These helpers stage the new content in a sibling temp file, fsync it,
then ``os.replace`` it over the target (an atomic rename on POSIX and Windows),
and fsync the parent directory so the rename itself survives a crash - matching
the durability the restore subsystem already uses for the DB swap.

:func:`replace_file` is the ``os.replace`` that publishes a file this process
has just written, for every writer that stages a file and renames it into place.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from typing import Any

logger = logging.getLogger(__name__)

# Windows refuses to rename a file over another, or away from its name, while a
# program holds either open without FILE_SHARE_DELETE (WinError 5 or 32). An
# antivirus scanner or the search indexer opens a file just after it is written
# and closed, for a moment, so publishing a file that was written a moment ago
# can fail with nothing wrong. POSIX renames whatever has the file open.
_REPLACE_WAITS_OUT_LOCKS = os.name == "nt"
# The pauses between attempts, 0.75 s in all.
_REPLACE_RETRY_DELAYS_S = (0.05, 0.1, 0.2, 0.4)


def replace_file(src: str | os.PathLike, dst: str | os.PathLike) -> None:
    """``os.replace`` *src* over *dst*, waiting out a brief Windows lock.

    For a file this process has just written and closed. On Windows a
    ``PermissionError`` is retried a few times with a growing pause, each retry
    logged with both paths and the attempt; the last attempt's error is raised
    as it is. Elsewhere this is ``os.replace``.

    Args:
        src: The file to move into place.
        dst: The name it takes, replacing any file already there.

    Raises:
        OSError: The replace failed, on Windows on every attempt.
    """
    attempts = len(_REPLACE_RETRY_DELAYS_S) + 1
    for attempt, delay in enumerate(_REPLACE_RETRY_DELAYS_S, start=1):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            if not _REPLACE_WAITS_OUT_LOCKS:
                raise
            logger.warning(
                "Could not move %s to %s (attempt %d of %d), probably held open "
                "by another program such as a virus scanner; retrying in "
                "%.2f s: %s",
                src,
                dst,
                attempt,
                attempts,
                delay,
                exc,
            )
            time.sleep(delay)
    os.replace(src, dst)


def write_json_atomic(path: str, data: Any, *, indent: int | None = 2) -> None:
    """Serialise *data* as JSON and write it to *path* atomically.

    The file at *path* is either fully replaced with the new content or left
    untouched - it is never observed truncated or half-written, even if the
    process crashes mid-write.

    Args:
        path: Destination file path. Its parent directory must already exist.
        data: JSON-serialisable object.
        indent: ``json.dump`` indent (defaults to 2 to match existing config
            files).

    Raises:
        OSError: If the temp file cannot be written or the replace fails.
        TypeError / ValueError: If *data* is not JSON-serialisable (raised
            before the target is touched, so the existing file is preserved).
    """
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=indent)
            fh.flush()
            os.fsync(fh.fileno())
        replace_file(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            logger.warning(
                "write_json_atomic: failed to clean up temp file %s", tmp_path
            )
        raise

    # fsync the directory so the rename is durable across a crash/power loss.
    # Best-effort: directory fsync isn't supported on every platform/filesystem
    # (e.g. Windows), but the os.replace above is already atomic without it.
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        logger.debug(
            "write_json_atomic: directory fsync skipped for %s: %s", directory, exc
        )
