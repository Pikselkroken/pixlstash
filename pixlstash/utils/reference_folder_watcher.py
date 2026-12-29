"""Filesystem watcher for reference folders.

Uses watchdog to monitor reference folder directories, and the library's own
picture root, for new, changed, or deleted image files and sidecar caption
files. The root is watched under the id ``None``, the same key
``layout_move_service.layout_roots`` gives it.  When a relevant change is
detected the owning folder's ``last_scanned`` timestamp is reset to zero so
the :class:`~pixlstash.tasks.reference_folder_scan_finder.ReferenceFolderScanFinder`
schedules an immediate rescan, and the work-planner is woken so the scan task
runs without waiting for the normal 5-minute poll interval.

Events are debounced per folder so that rapid sequences (e.g. an editor doing
an atomic write via temp-file → rename) are collapsed into a single rescan.

The model shelf watches its registered model folders with a second instance,
given the model suffixes instead of the picture ones
(:class:`~pixlstash.tasks.model_folder_scan_finder.ModelFolderScanFinder`).
"""

import os
import threading

from watchdog.events import (
    EVENT_TYPE_CLOSED_NO_WRITE,
    EVENT_TYPE_OPENED,
    FileSystemEventHandler,
)
from watchdog.observers import Observer

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.media_files import (
    SUPPORTED_MEDIA_EXTS,
    has_hidden_component,
    in_library_data_folder,
    is_cached_render,
)

logger = get_logger(__name__)

# File extensions that should trigger a rescan when they change.
_SIDECAR_EXTS: frozenset[str] = frozenset({".txt", ".caption"})
_WATCHED_EXTS: frozenset[str] = _SIDECAR_EXTS | SUPPORTED_MEDIA_EXTS

# Top-level directories under the library root that PixlStash writes itself
# (snapshots, the set/face thumbnail caches under tmp). A change there is never
# the owner reorganising pictures, so the root watch ignores it, as does the
# root scan's walk; dot-directories (.pixlstash-thumbnails, .staging) likewise.
# Shared with the scan task so the two cannot disagree about what is internal.
ROOT_INTERNAL_DIRS: frozenset[str] = frozenset({"snapshots", "tmp"})

# Seconds to wait after the last filesystem event before triggering a rescan.
# Coalesces rapid event bursts (editor saves, atomic renames, etc.).
_DEBOUNCE_S: float = 2.0

# watchdog reports a file being opened and closed unwritten too. Neither changes
# anything, and both happen whenever something READS the file: a thumbnail
# pass, ComfyUI loading a LoRA, or the scan this watch triggers, which would
# otherwise wake itself again forever.
_READ_ONLY_EVENTS: frozenset[str] = frozenset(
    {EVENT_TYPE_OPENED, EVENT_TYPE_CLOSED_NO_WRITE}
)


class ReferenceFolderWatcher:
    """Watches reference folder directories for filesystem changes.

    On changes to relevant files (image files or sidecar caption files) the
    caller-supplied *on_folder_changed* callback is invoked with the
    ``folder_id`` of the affected reference folder and the paths that changed.
    Calls are debounced so that burst events produce at most one callback per
    folder per ``_DEBOUNCE_S`` window.

    Args:
        on_folder_changed: Called with ``folder_id: int`` and the ``set[str]``
            of file paths reported since the last call when a relevant
            filesystem change is detected for that folder.
        extensions: The lower-cased suffixes whose changes count. Pictures and
            sidecars by default; the model shelf passes its model suffixes.
        debounce_s: How long a folder must stay quiet before the callback.
    """

    def __init__(
        self,
        on_folder_changed,
        extensions: frozenset[str] = _WATCHED_EXTS,
        debounce_s: float = _DEBOUNCE_S,
    ) -> None:
        self._on_folder_changed = on_folder_changed
        self._extensions = frozenset(extensions)
        self._debounce_s = debounce_s
        self._observer = Observer()
        self._watches: dict[int | None, object] = {}  # folder_id → watchdog Watch
        self._timers: dict[
            int | None, threading.Timer
        ] = {}  # folder_id → debounce timer
        self._changed_paths: dict[int | None, set[str]] = {}  # folder_id → paths
        self._lock = threading.Lock()

    def start(self) -> None:
        """Start the underlying filesystem observer thread."""
        self._observer.start()

    def stop(self) -> None:
        """Stop the observer and cancel any pending debounce timers."""
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()
        self._observer.stop()
        self._observer.join()

    def watch_folder(self, folder_id: int | None, resolved_path: str) -> None:
        """Begin watching *resolved_path* for the given *folder_id*.

        No-ops if *resolved_path* is not a directory or if the folder is
        already being watched. A watch the system has ended is replaced.

        Args:
            folder_id: Primary key of the :class:`~pixlstash.db_models.reference_folder.ReferenceFolder`.
            resolved_path: Absolute host-local (or container-local) path to watch.
        """
        if not os.path.isdir(resolved_path):
            logger.debug(
                "ReferenceFolderWatcher: skipping watch for folder %s - "
                "path is not a directory: %s",
                folder_id,
                resolved_path,
            )
            return
        with self._lock:
            ended = self._watches.get(folder_id)
            if folder_id in self._watches and not self._has_ended(ended):
                return
            # Reserve the id so a concurrent caller cannot schedule it twice.
            self._watches[folder_id] = None
        handler = _ChangeHandler(
            folder_id,
            self._schedule_rescan,
            # Only the library root has internal folders of ours to ignore.
            root=resolved_path if folder_id is None else None,
            extensions=self._extensions,
        )
        # Never call into the observer while holding `self._lock`: watchdog
        # dispatches events to handlers while holding ITS lock, and
        # `_schedule_rescan` takes ours from inside that dispatch, so scheduling
        # a watch under our lock deadlocked against a file event landing at the
        # same moment (seen as a hung library switch, `_start_existing_folder_
        # watches` waiting forever).
        try:
            if ended is not None:
                self._observer.unschedule(ended)
            watch = self._observer.schedule(handler, resolved_path, recursive=True)
        except Exception:
            with self._lock:
                self._watches.pop(folder_id, None)
            raise
        with self._lock:
            if folder_id not in self._watches:
                # Unwatched while the watch was being scheduled.
                stale = watch
            else:
                self._watches[folder_id] = watch
                stale = None
        if stale is not None:
            self._observer.unschedule(stale)
            return
        logger.debug(
            "ReferenceFolderWatcher: watching folder %s at %s",
            folder_id,
            resolved_path,
        )

    def watched_ids(self) -> set[int | None]:
        """The folder ids with a watch that is running right now."""
        with self._lock:
            return {
                fid
                for fid, watch in self._watches.items()
                if watch is not None and not self._has_ended(watch)
            }

    def unwatch_folder(self, folder_id: int | None, keep_pending: bool = False) -> None:
        """Stop watching the directory for *folder_id*.

        Args:
            folder_id: Primary key of the reference folder to stop watching.
            keep_pending: Still report the changes seen so far. For a folder
                that stays registered and only its watch has to go.
        """
        with self._lock:
            watch = self._watches.pop(folder_id, None)
            timer = None if keep_pending else self._timers.pop(folder_id, None)
            if timer:
                timer.cancel()
        # Outside our lock, for the reason given in `watch_folder`.
        if watch:
            self._observer.unschedule(watch)

    def _has_ended(self, watch) -> bool:
        """Whether the system ended *watch*, as it does when the folder goes.

        Asks watchdog's threads, not the disk. A deleted folder ends the watch's
        own thread. A drive unmounted on Linux ends only the one that reads
        inotify for it, and watchdog reports nothing. Neither comes back when
        the folder does. ``None``, a watch still being set up, has not ended.
        """
        for emitter in self._observer.emitters.copy():
            if emitter.watch == watch:
                reader = getattr(emitter, "_inotify", None)
                return any(
                    thread.ident is not None and not thread.is_alive()
                    for thread in (emitter, reader)
                    if thread is not None
                )
        return False

    def _schedule_rescan(self, folder_id: int | None, path: str) -> None:
        """Debounce a rescan notification for *folder_id*, which *path* is in."""
        with self._lock:
            self._changed_paths.setdefault(folder_id, set()).add(path)
            timer = threading.Timer(
                self._debounce_s, self._trigger_rescan, args=(folder_id,)
            )
            timer.daemon = True
            # Start first: a timer that cannot start must not cancel the pending one.
            timer.start()
            existing = self._timers.pop(folder_id, None)
            if existing:
                existing.cancel()
            self._timers[folder_id] = timer

    def _trigger_rescan(self, folder_id: int | None) -> None:
        """Invoke the caller's callback after the debounce window has elapsed."""
        with self._lock:
            self._timers.pop(folder_id, None)
            paths = self._changed_paths.pop(folder_id, set())
        logger.debug(
            "ReferenceFolderWatcher: change detected - triggering rescan for folder %s",
            folder_id,
        )
        try:
            self._on_folder_changed(folder_id, paths)
        except Exception as exc:
            logger.warning(
                "ReferenceFolderWatcher: on_folder_changed callback failed for folder %s: %s",
                folder_id,
                exc,
            )


class _ChangeHandler(FileSystemEventHandler):
    """Handles filesystem events for a single reference folder directory."""

    def __init__(
        self,
        folder_id: int | None,
        callback,
        root: str | None = None,
        extensions: frozenset[str] = _WATCHED_EXTS,
    ) -> None:
        self._folder_id = folder_id
        self._callback = callback
        self._root = root
        self._extensions = extensions

    def _is_internal(self, path: str) -> bool:
        """Whether *path* is a file PixlStash writes itself (root only).

        Every thumbnail write lands under ``.pixlstash-thumbnails``, so without
        this a face pass or an import would wake a root rescan every couple of
        seconds for nothing the owner did. The picture route caches its renders
        beside the pictures, so viewing one would wake it too.
        A hidden entry at any depth is skipped, as the scan's walk prunes it,
        which covers the dotted temp file of an atomic write beside a picture.
        """
        if self._root is None:
            return False
        relative = os.path.relpath(path, self._root)
        top = relative.split(os.sep, 1)[0]
        return (
            has_hidden_component(path, self._root)
            or top in ROOT_INTERNAL_DIRS
            or in_library_data_folder(path, self._root)
            or is_cached_render(path)
        )

    def dispatch(self, event) -> None:
        if event.is_directory or getattr(event, "event_type", None) in (
            _READ_ONLY_EVENTS
        ):
            return
        # For move events watchdog exposes `dest_path`; use that so a file
        # moved *into* the watched directory also triggers a rescan, and the
        # source too, so a picture moved to a hidden name does.
        path: str = getattr(event, "dest_path", None) or event.src_path
        # watchdog ends the observer's dispatch thread on an exception, and
        # with it every folder this observer watches.
        try:
            if any(
                os.path.splitext(end)[1].lower() in self._extensions
                and not self._is_internal(end)
                for end in {path, event.src_path}
            ):
                self._callback(self._folder_id, path)
        except Exception:
            logger.exception(
                "ReferenceFolderWatcher: could not handle a change to %s in folder "
                "%s; still watching.",
                path,
                self._folder_id,
            )
