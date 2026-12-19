"""Tell the desktop shell that a start-up library upgrade is running.

A large library can take longer to upgrade than the desktop shell's start-up
window. The shell stops a server that has not answered by then, and on a GPU
runtime it falls back to the CPU. Neither helps an upgrade: stopping one leaves
the library at its old version, and the next start begins it again. So the
server says when an upgrade starts and when it ends, and the shell keeps
waiting in between (``electron/src/backend/ServerProcess.ts``).
"""

import os
import sys
import time

from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)

LIBRARY_UPGRADE_PREFIX = "PIXLSTASH_LIBRARY_UPGRADE="


class UpgradeNotice:
    """Announce one library upgrade, at most once, and its end.

    Use it as a context manager around the upgrade and call :meth:`start` only
    once there is work to do. Opening a library that is already up to date
    prints nothing. Under the desktop shell (``PIXLSTASH_INSTALL_TYPE`` is
    ``electron``) it also prints ``PIXLSTASH_LIBRARY_UPGRADE=started`` and
    ``...=finished`` to stderr, each on its own line. The end is announced
    whether the upgrade succeeded or failed.

    Args:
        what: What is being upgraded, for the log, e.g. ``"the library"``.
    """

    def __init__(self, what: str):
        self.what = what
        self._started_at: float | None = None

    def __enter__(self) -> "UpgradeNotice":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.finish()

    def start(self) -> None:
        """Announce the upgrade; later calls do nothing."""
        if self._started_at is not None:
            return
        self._started_at = time.monotonic()
        logger.info(
            "Upgrading %s to this version of PixlStash. This can take several "
            "minutes on a large library.",
            self.what,
        )
        _signal_shell("started")

    def finish(self) -> None:
        """Announce the end of an upgrade that :meth:`start` announced."""
        if self._started_at is None:
            return
        logger.info(
            "Finished upgrading %s in %.1f seconds.",
            self.what,
            time.monotonic() - self._started_at,
        )
        self._started_at = None
        _signal_shell("finished")


def _signal_shell(state: str) -> None:
    if os.environ.get("PIXLSTASH_INSTALL_TYPE", "").lower() != "electron":
        return
    # One write, so a line from another thread cannot land inside the record.
    sys.stderr.write(f"{LIBRARY_UPGRADE_PREFIX}{state}\n")
    sys.stderr.flush()
