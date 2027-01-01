"""Finder that queues scan tasks for reference folders and the library root.

The library's own picture root is scanned by the same task under the folder id
``None``: since v1.11 a layout turns the root into a human-readable folder tree
the owner reorganises by hand, and a rename nobody follows is a row the purge
sweep deletes an hour later, tags and all. The root has no ``ReferenceFolder``
row, so its schedule lives on this finder rather than in a column.
"""

import os
import threading
import time
from collections.abc import Callable, Collection

from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.db_models.reference_folder import ReferenceFolder, ReferenceFolderStatus
from pixlstash.pixl_logging import get_logger
from pixlstash.services.folder_structure_commit_service import root_import_answered
from pixlstash.tasks.base_task_finder import BaseTaskFinder
from pixlstash.tasks.reference_folder_scan_task import ReferenceFolderScanTask
from pixlstash.utils.path_utils import LibraryRootsUnavailable
from pixlstash.utils.reference_folder_validator import (
    own_folder_refusal,
    validate_reference_folder_accessible,
    validate_reference_root,
)

logger = get_logger(__name__)

# Re-scan active folders at most this often (seconds).
_RESCAN_INTERVAL_S: float = 300.0
#: How long a closed import gate is left alone before it is asked again. The
#: planner sweeps up to twenty times a second, and a closed gate never stamps
#: `_root_last_scanned`, so without this its query would run on every sweep.
_GATE_RETRY_S: float = 5.0
# Retry mount_error folders quickly so transient bind/access glitches clear
# from UI without waiting for a full active re-scan interval.
_MOUNT_ERROR_RETRY_INTERVAL_S: float = 15.0


class ReferenceFolderScanFinder(BaseTaskFinder):
    """Discover reference folders that need scanning and queue one scan task at a time.

    Iterates all reference folders in the database and queues a
    :class:`ReferenceFolderScanTask` for the first folder that is either:

    - ``pending_mount`` - has never been scanned since being added; or
    - ``active`` - was last scanned more than ``_RESCAN_INTERVAL_S`` seconds ago.

    Folders with ``mount_error`` status are re-attempted on a shorter interval
    so that a previously missing mount can be picked up quickly without
    requiring a restart.

    Path-map resolution is applied to translate stored host paths to container
    paths before Phase-2 validation (isdir / readable check).
    """

    def __init__(
        self,
        database,
        path_mapper,
        image_root=None,
        revoke_removed=None,
        open_picture=None,
        own_folders=None,
        watch_folder: Callable[[int, str, bool], None] | None = None,
    ) -> None:
        """Initialize the finder.

        Args:
            database: The application database instance.
            path_mapper: A :class:`~pixlstash.utils.path_mapper.PathMapper`
                instance used to translate host paths to container paths
                in Docker deployments.
            image_root: The library's own picture root, scanned like a
                reference folder under the id ``None``. ``None`` disables the
                root scan (tests that build the finder without a root).
            revoke_removed: Handed to each task; see ``ReferenceFolderScanTask``.
            open_picture: Handed to each reference folder's task; see
                ``ReferenceFolderScanTask``.
            own_folders: Returns PixlStash's own folders (``Vault.own_folders``);
                a reference folder that leads into or holds one is not scanned.
                ``None`` protects only *image_root*.
            watch_folder: ``Vault.watch_reference_folder``, asked before each
                scan, so a folder that had no watch, or whose watch ended with
                its drive, gets one. ``None`` leaves the watches alone.
        """
        super().__init__()
        self._db = database
        self._revoke_removed = revoke_removed
        self._open_picture = open_picture
        self._path_mapper = path_mapper
        self._image_root = os.path.abspath(image_root) if image_root else None
        self._own_folders = own_folders or (
            lambda: [self._image_root] if self._image_root else []
        )
        # None means "due now": the first scan after boot follows whatever the
        # owner renamed while the app was closed.
        self._root_last_scanned: float | None = None
        self._root_scanned_once = False
        # When the import gate last said no, and when to ask it again.
        self._gate_retry_at: float | None = None
        # Files the watcher saw change, per folder id (None for the root),
        # until that folder's next scan takes them. Written from the watcher's
        # timer threads, read from the planner's.
        self._changed_files: dict[int | None, set[str]] = {}
        self._changed_files_lock = threading.Lock()
        self._watch_folder = watch_folder

    def mark_root_due(self) -> None:
        """Ask for the library root to be rescanned on the next planning cycle."""
        self._root_last_scanned = None
        self._gate_retry_at = None

    def note_changed_files(self, folder_id: int | None, paths: Collection[str]) -> None:
        """Hand *paths*, files the watcher saw change, to the next scan of
        *folder_id*, which hashes the indexed ones again."""
        with self._changed_files_lock:
            self._changed_files.setdefault(folder_id, set()).update(paths)

    def _take_changed_files(self, folder_id: int | None) -> frozenset[str]:
        with self._changed_files_lock:
            return frozenset(self._changed_files.pop(folder_id, ()))

    def on_task_complete(self, task, error) -> None:
        """Keep the changed files a scan did not read (it was skipped, found
        the folder unreachable, failed, never ran or could not read the file)
        for the folder's next scan."""
        if task.changed_paths:
            self.note_changed_files(task.params["folder_id"], task.changed_paths)
        super().on_task_complete(task, error)

    def root_scan_complete(self) -> bool:
        """Whether the library root has been scanned at least once since boot.

        ``MissingFilePurgeFinder`` waits on this: until the first root scan has
        matched renamed files with their rows, a vanished path is not yet known
        to be a deletion. Always ``True`` when there is no root to scan.
        """
        return self._image_root is None or self._root_scanned_once

    def _note_root_scanned(self) -> None:
        self._root_scanned_once = True

    def finder_name(self) -> str:
        return "ReferenceFolderScanFinder"

    def find_task(self):
        now = time.time()

        def _sort_key(rf: ReferenceFolder) -> tuple[int, float]:
            # Prioritize non-active folders (pending/mount_error) so new or
            # recovered mounts are scanned before routine active re-scans.
            priority = 0 if rf.status != ReferenceFolderStatus.ACTIVE else 1
            last_scanned = float(rf.last_scanned) if rf.last_scanned else 0.0
            return (priority, last_scanned)

        def fetch_folders(session):
            return list(session.exec(select(ReferenceFolder)).all())

        folders: list[ReferenceFolder] = self._db.run_immediate_read_task(fetch_folders)

        for rf in sorted(folders, key=_sort_key):
            last_scanned = float(rf.last_scanned) if rf.last_scanned else 0.0
            if rf.status == ReferenceFolderStatus.PENDING_MOUNT:
                needs_scan = True
            elif rf.status == ReferenceFolderStatus.MOUNT_ERROR:
                needs_scan = (
                    rf.last_scanned is None
                    or (now - last_scanned) >= _MOUNT_ERROR_RETRY_INTERVAL_S
                )
            else:
                needs_scan = (
                    rf.last_scanned is None
                    or (now - last_scanned) >= _RESCAN_INTERVAL_S
                )
            if not needs_scan:
                continue

            # Phase-2 path validation:
            # 1. Resolve host→container mapping.
            resolved = self._path_mapper.resolve(rf.folder)

            # 2. Apply blocklist to the resolved path (defence in depth).
            blocklist_error = validate_reference_root(resolved)
            if blocklist_error:
                logger.warning(
                    "Reference folder %s (resolved: %s) blocked after path-map: %s",
                    rf.folder,
                    resolved,
                    blocklist_error,
                )
                self._mark_mount_error(rf.id)
                continue

            # A folder swapped for a link into PixlStash's own files is refused.
            try:
                own_error = own_folder_refusal(resolved, self._own_folders())
            except LibraryRootsUnavailable as exc:
                logger.warning(
                    "Not scanning reference folder %s: PixlStash's own folders "
                    "could not be listed: %s",
                    rf.folder,
                    exc,
                )
                continue
            if own_error:
                logger.warning(
                    "Reference folder %s (resolved: %s) refused: %s",
                    rf.folder,
                    resolved,
                    own_error,
                )
                self._mark_mount_error(rf.id)
                continue

            # 3. Accessibility check.
            access_error = validate_reference_folder_accessible(resolved)
            if access_error:
                logger.warning(
                    "Reference folder %s inaccessible: %s", rf.folder, access_error
                )
                self._mark_mount_error(rf.id)
                continue

            # If a folder previously failed mount/access checks, reflect that
            # recovery immediately in UI while it waits for the scan task.
            recovered = rf.status == ReferenceFolderStatus.MOUNT_ERROR
            if recovered:
                self._mark_pending_mount(rf.id)
            # Watched before the scan reads it, so no change falls between. This
            # does nothing for a folder whose watch is still running.
            if self._watch_folder is not None:
                self._watch_folder(rf.id, rf.folder, recovered)

            return ReferenceFolderScanTask(
                database=self._db,
                revoke_removed=self._revoke_removed,
                open_picture=self._open_picture,
                folder_id=rf.id,
                folder_path=rf.folder,
                resolved_path=resolved,
                other_resolved_paths=frozenset(
                    self._path_mapper.resolve(other.folder)
                    for other in folders
                    if other.id != rf.id
                ),
                changed_paths=self._take_changed_files(rf.id),
                path_mapper=self._path_mapper,
            )

        return self._root_task(folders, now)

    def _root_task(self, folders: list[ReferenceFolder], now: float):
        """The library-root scan, when it is due. Folders go first: a root scan
        walks the whole library, so it must not push a pending mount back."""
        if self._image_root is None or not os.path.isdir(self._image_root):
            return None
        last = self._root_last_scanned
        if last is not None and (now - last) < _RESCAN_INTERVAL_S:
            return None
        # The root waits for the first import offer to be answered (see
        # `root_import_answered`). Asked only when a scan is otherwise due,
        # and no more than once per `_GATE_RETRY_S` while the answer is no.
        if self._gate_retry_at is not None and now < self._gate_retry_at:
            return None
        if not self._db.run_immediate_read_task(root_import_answered):
            self._gate_retry_at = now + _GATE_RETRY_S
            return None
        self._gate_retry_at = None
        # Stamped when the task is handed out, not when it finishes, so a slow
        # scan is not queued a second time behind itself.
        self._root_last_scanned = now
        return ReferenceFolderScanTask(
            database=self._db,
            revoke_removed=self._revoke_removed,
            folder_id=None,
            folder_path=self._image_root,
            resolved_path=self._image_root,
            # A reference folder registered inside the root is that folder's
            # scan to index, not the root's.
            other_resolved_paths=frozenset(
                self._path_mapper.resolve(rf.folder) for rf in folders
            ),
            on_root_scanned=self._note_root_scanned,
            on_root_skipped=self.mark_root_due,
            changed_paths=self._take_changed_files(None),
        )

    def _mark_mount_error(self, folder_id: int) -> None:
        def update(session: Session) -> None:
            rf = session.get(ReferenceFolder, folder_id)
            if rf is None:
                return
            rf.status = ReferenceFolderStatus.MOUNT_ERROR
            rf.last_scanned = time.time()
            session.add(rf)
            session.commit()

        self._db.run_task(update, priority=DBPriority.MEDIUM)

    def _mark_pending_mount(self, folder_id: int) -> None:
        def update(session: Session) -> None:
            rf = session.get(ReferenceFolder, folder_id)
            if rf is None:
                return
            rf.status = ReferenceFolderStatus.PENDING_MOUNT
            rf.last_scanned = None
            session.add(rf)
            session.commit()

        self._db.run_task(update, priority=DBPriority.MEDIUM)
