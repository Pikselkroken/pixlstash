"""Finder for model files that have finished downloading into the Downloads folder."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Optional

from pixlstash.event_types import EventType
from pixlstash.hub.db import HubDatabase
from pixlstash.pixl_logging import get_logger
from pixlstash.services.downloads_intake import (
    candidates,
    find_downloads_folder,
    safetensors_complete,
)
from pixlstash.tasks.base_task_finder import BaseTaskFinder
from pixlstash.tasks.downloads_intake_task import DownloadsIntakeTask
from pixlstash.utils.reference_folder_validator import validate_reference_folder_path

logger = get_logger(__name__)

# How often the folder is listed. One ``scandir`` of one directory, so the cost
# is nothing; the interval only bounds how soon a finished download is noticed.
_CHECK_INTERVAL_S = 2.0

# The longest a file given back by the task waits before it is offered again.
_MAX_RETRY_WAIT_S = 3600.0


class DownloadsIntakeFinder(BaseTaskFinder):
    """Hand out the settled model files at the top of the Downloads folder.

    A file qualifies once its ``(size, mtime)`` has stayed the same for
    ``SETTLE_SECONDS`` and, for a ``.safetensors``, once it is as long as its
    header says (:func:`~pixlstash.services.downloads_intake.safetensors_complete`).
    The same wall-clock settle the picture watch folders use
    (``MissingWatchFolderImportFinder``), and longer, because a download that
    pauses is common and a model moved half-written is a model that cannot load.

    A file handed out is remembered with the signature it had. One that stays in
    Downloads because of the file itself - its name is taken in the default
    folder, or it does not read as a model - is therefore not retried every
    sweep, only once it changes. One that stayed for a reason that may pass (a
    busy shelf, a default folder that is missing or unplugged, a failed copy)
    is forgotten when the task ends (:meth:`on_task_complete`), so it settles
    again and is retried until it goes. Each time it comes back it must stay
    unchanged twice as long as the time before, up to an hour, so a cause that
    does not pass is tried once an hour, not every few seconds.

    Registered in ``vault.py`` with the hub finders, because the shelf is a hub
    fact; only one vault is live at a time.
    """

    SETTLE_SECONDS = 15.0

    def __init__(
        self,
        hub: HubDatabase,
        notifier: Optional[Callable[[EventType, Any], None]] = None,
    ) -> None:
        """Initialise the finder.

        Args:
            hub: The hub database holding ``model_folder``.
            notifier: ``Vault.notify``, passed on to the task.
        """
        super().__init__()
        self._hub = hub
        self._notifier = notifier
        # path -> (signature, monotonic time the signature was first seen).
        self._pending: dict[str, tuple[tuple[int, int], float]] = {}
        # path -> the signature it had when it was handed out, or when it had
        # settled and was still not complete. Either way it is not looked at
        # again until that signature changes.
        self._dispatched: dict[str, tuple[int, int]] = {}
        # path -> how long it must stay unchanged before it is offered again,
        # for a path the task gave back. Others wait ``SETTLE_SECONDS``.
        self._retry_wait: dict[str, float] = {}
        # ``on_task_complete`` may run on the task runner's thread.
        self._lock = threading.Lock()
        # Why the path rules refuse the folder, so a refusal is logged once.
        self._refused: Optional[str] = None

    def finder_name(self) -> str:
        return "DownloadsIntakeFinder"

    def find_task(self):
        if not self._due(_CHECK_INTERVAL_S):
            return None
        folder = find_downloads_folder(self._hub)
        if folder is not None and not self._allowed_by_path_rules(folder["path"]):
            folder = None
        if folder is None:
            with self._lock:
                self._pending.clear()
                self._dispatched.clear()
                self._retry_wait.clear()
            return None
        now = time.monotonic()
        ready: list[str] = []
        seen: set[str] = set()
        for path in candidates(folder["path"]):
            try:
                stat = os.stat(path)
            except OSError:
                continue
            signature = (stat.st_size, stat.st_mtime_ns)
            seen.add(path)
            if not self._settled(path, signature, now):
                continue
            complete = safetensors_complete(path)
            with self._lock:
                self._pending.pop(path, None)
                self._dispatched[path] = signature
            if complete:
                ready.append(path)
            # Settled and short: a stalled download, or a corrupt one. It waits
            # for its signature to change rather than being re-read (and
            # re-logged) every sweep; a download that resumes changes it.
        with self._lock:
            for table in (self._pending, self._dispatched, self._retry_wait):
                for path in [p for p in table if p not in seen]:
                    del table[path]
        if not ready:
            return None
        return DownloadsIntakeTask(self._hub, ready, notifier=self._notifier)

    def on_task_complete(self, task, error) -> None:
        """Forget what the task did not get to, so it is offered again."""
        retry = (task.params or {}).get("paths", []) if error else task.retry_paths
        with self._lock:
            for path in retry:
                self._dispatched.pop(path, None)
                self._retry_wait[path] = min(
                    2 * self._retry_wait.get(path, self.SETTLE_SECONDS),
                    _MAX_RETRY_WAIT_S,
                )

    def _allowed_by_path_rules(self, path: str) -> bool:
        """Whether the path rules allow the Downloads folder to be read.

        The add route checks them once; a folder saved before a rule existed,
        or one on its path since replaced by a link, is treated as no folder.
        """
        refusal = validate_reference_folder_path(path)
        if refusal is not None and refusal != self._refused:
            logger.warning(
                "Not taking files from Downloads folder %s: %s", path, refusal
            )
        self._refused = refusal
        return refusal is None

    def _settled(self, path: str, signature: tuple[int, int], now: float) -> bool:
        with self._lock:
            if path in self._dispatched:
                if self._dispatched[path] == signature:
                    return False
                # Changed since it was handed out: it settles again.
                del self._dispatched[path]
                self._retry_wait.pop(path, None)
            first = self._pending.get(path)
            if first is None or first[0] != signature:
                self._pending[path] = (signature, now)
                return False
            return now - first[1] >= self._retry_wait.get(path, self.SETTLE_SECONDS)
