"""In-memory registry of pictures whose image file cannot be decoded.

GitHub issue #585 ("Invalid Images break tasks"): the background pipeline is
data-driven - every ``Missing*Finder`` re-selects any picture whose target
column is still unset. When a picture points at a corrupt/undecodable file the
task can never produce a value, nothing durably marks the row as done (the
image-embedding task leaves the embedding NULL on failure, which ``fetch_work``
treats as missing), so the same picture is picked up on every sweep forever.

The reporter explicitly accepts that such a file may be "ignored for the
remaining duration of the server process lifetime, or until it is modified". This
registry implements exactly that: a process-lifetime, thread-safe set of picture
ids that failed to decode, pinned to the file's ``(mtime, size)`` at the moment of
failure. A finder consults :meth:`is_suppressed` to skip the picture; when the
file is rewritten (the "still being written" / repaired case) its signature moves
and suppression lifts automatically, so the picture is retried.

Nothing here is persisted - a server restart clears the registry, at which point
each such picture is retried exactly once more (re-decoded, fails, re-marked),
which is the accepted behaviour above. Keeping it in memory is deliberate: it
needs no schema change and no migration.
"""

import errno
import os
import threading
import time

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.path_utils import require_regular_file

logger = get_logger(__name__)

# Read failures that can clear without the file changing, so the picture is
# retried rather than held: the machine short of file handles or memory, or a
# network mount or device failing for a moment (EIO, ESTALE, ETIMEDOUT, EBUSY).
# Windows refuses a file another program has open with EACCES, and tells it
# apart only by winerror 32 (a sharing violation).
_TRANSIENT_READ_ERRNOS = frozenset(
    {
        errno.EMFILE,
        errno.ENFILE,
        errno.ENOMEM,
        errno.EAGAIN,
        errno.EINTR,
        errno.EIO,
        errno.ESTALE,
        errno.ETIMEDOUT,
        errno.EBUSY,
    }
)
_ERROR_SHARING_VIOLATION = 32
# The server out of file handles: the process's state, not the picture's, so
# a read that fails this way is retried without counting against the picture.
_OUT_OF_FILE_HANDLES_ERRNOS = frozenset({errno.EMFILE, errno.ENFILE})

#: Stands in for the (mtime, size) of an entry that has no signature because
#: its file could not be stat'd at all. Its own object, not ``None``: ``None``
#: already means "stat failed just now" in :meth:`_stat_signature`, and the two
#: must not be confused.
_UNREACHABLE = object()


def _location_is_unreachable(
    file_path: str, locations: "tuple[tuple[str, ...], tuple[str, ...]]"
) -> bool:
    """``scrapheap_service.file_location_is_unreachable``, imported locally.

    Local because the import is a cycle: ``database`` imports this registry and
    ``scrapheap_service`` imports ``database``. One definition of "the location
    is missing or empty, so say nothing about the file" is worth the indirect
    import, because between them the two decide whether a picture is held or
    purged. *locations* is ``(roots, mount_points)``, as the purge passes
    them, and is required so that no caller judges without them by mistake:
    use :meth:`UnprocessableImageRegistry.location_is_unreachable`. Without
    the library folders it reads the file's own folder, which
    is missing or empty whenever the library folder holding it is, so every
    picture the purge keeps is held here, and so is a deleted file that was
    the only one in its folder.
    """
    from pixlstash.services.scrapheap_service import file_location_is_unreachable

    return file_location_is_unreachable(file_path, *locations)


def read_error_is_transient(exc: BaseException) -> bool:
    """True when *exc* is one of the read failures above, or a MemoryError."""
    return (
        isinstance(exc, MemoryError)
        or getattr(exc, "errno", None) in _TRANSIENT_READ_ERRNOS
        or getattr(exc, "winerror", None) == _ERROR_SHARING_VIOLATION
    )


class UnprocessableImageRegistry:
    """Thread-safe ``picture_id -> (file_path, mtime_ns, size)`` map of undecodable images.

    A picture is *suppressed* only while it is recorded here **and** its file's
    current ``(mtime_ns, size)`` still match what was captured when it was marked.
    Any change to the file (a rewrite, a repair, or the file being replaced) moves
    the signature and lifts suppression, so the picture flows back into the normal
    finder queue and is retried.

    All state is in memory and bounded to *max_entries*. Both the marking side
    (background task threads, on a decode failure) and the suppression side
    (finder threads, on every planning sweep) touch this map, so every method is
    guarded by a single lock. ``os.stat`` is performed under the lock: it is a
    fast syscall and contention is negligible (marks are rare, sweeps are cheap),
    and holding it removes any check-then-act race between marking and pruning.
    """

    # Corrupt images are pathological; this cap only bounds a runaway (e.g. a
    # whole reference tree of unreadable files) while staying far above any
    # realistic count.
    MAX_ENTRIES = 100_000

    # How long an `active_suppressed_ids()` answer is reused before every entry
    # is re-stat'd. Every finder rebuilds the set on each planner sweep, and
    # `Vault` counts with it as well - a full walk of the map for each caller,
    # one after another on the planner thread. That is
    # free while the files are local and it is not free at all for an
    # *unreachable* entry, whose `_entry_is_live` waits on a dead mount for
    # every stat (#1206 item 9b): exactly the case the map fills up with. The
    # window is short enough that a repaired or remounted file is retried
    # within seconds, and any change to the map clears the cache outright, so
    # the staleness only ever delays a *retry* - never a suppression.
    ACTIVE_CACHE_TTL_S = 5.0

    # How many reads of one picture in a row may fail for a reason that clears
    # by itself (:func:`read_error_is_transient`) before it is held like any
    # unreadable file. A file another program keeps open fails that way on every
    # read; a good read in between (:meth:`read_succeeded`) starts the count again.
    # Running out of file handles is not counted (`retry_after_read_error`).
    #
    # The finders skip the picture for this long after its first and its second
    # counted failure. The planner sweeps again as soon as a task ends, so
    # without a pause every try falls within a second, and a virus scanner or a
    # sync tool keeps a file open for longer than that.
    TRANSIENT_RETRY_PAUSES_S = (2.0, 30.0)
    TRANSIENT_MISS_LIMIT = len(TRANSIENT_RETRY_PAUSES_S) + 1

    def __init__(self, max_entries: int = MAX_ENTRIES) -> None:
        self._max_entries = int(max_entries)
        self._lock = threading.Lock()
        # picture_id -> (file_path, mtime_ns, size)
        self._entries: dict[int, tuple[str, int, int]] = {}
        # (monotonic time, ids) of the last full re-validation, or None.
        self._active_cache: "tuple[float, frozenset[int]] | None" = None
        # picture_id -> (reads in a row that failed for a reason that clears by
        # itself, monotonic time until which the finders skip the picture).
        self._transient_misses: dict[int, tuple[int, float]] = {}
        # Whether the current shortage of file handles has had its warning.
        self._out_of_handles_reported = False
        # Reads ``(roots, mount_points)`` (see `use_library_locations`), the
        # last answer, and when it was read.
        self._read_library_locations = None
        self._library_locations: "tuple[tuple[str, ...], tuple[str, ...]]" = ((), ())
        self._library_locations_read_at: "float | None" = None
        # Says whether a picture has moved from a path (see `use_moves`).
        self._moved_from = None

    @staticmethod
    def _stat_signature(file_path: str) -> "tuple[int, int] | None":
        """Return ``(mtime_ns, size)`` for *file_path*, or ``None`` if it cannot be stat'd."""
        try:
            stat = os.stat(file_path)
        except OSError as exc:
            logger.debug(
                "UnprocessableImageRegistry: cannot stat %s: %s", file_path, exc
            )
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def use_library_locations(self, read_locations) -> None:
        """Judge locations by the library folders, as the missing-file purge does.

        Args:
            read_locations: Returns ``(roots, mount_points)``: the image root
                with ``Vault.reference_folder_roots`` and
                ``Vault.reference_folder_mount_points``. It reads the database.
        """
        self._read_library_locations = read_locations

    def use_moves(self, moved_from) -> None:
        """Tell a file that moved from one that is gone.

        Args:
            moved_from: ``(picture_id, file_path) -> bool``: whether the picture
                is, or is being, moved away from that path. It reads the
                database.
        """
        self._moved_from = moved_from

    def _has_moved(self, picture_id: "int | None", file_path: str) -> bool:
        """Whether *file_path* is empty because PixlStash moved the picture.

        Only asked of a file that is not there: one that is there and cannot be
        read is the file's own failure, whatever moved before.
        """
        if self._moved_from is None or picture_id is None or os.path.lexists(file_path):
            return False
        try:
            return bool(self._moved_from(int(picture_id), file_path))
        except Exception as exc:
            logger.warning(
                "UnprocessableImageRegistry: could not read whether picture %s "
                "moved from %s, so it is taken as gone: %s",
                picture_id,
                file_path,
                exc,
            )
            return False

    def location_is_unreachable(self, file_path: str) -> bool:
        """Whether *file_path*'s location is missing or empty, judged by the
        library folder holding it, as the missing-file purge judges it.

        The library folders are read again at most every
        :attr:`ACTIVE_CACHE_TTL_S`. Never call this under ``self._lock`` or
        inside a database session: it may read the database. `_entry_is_live`
        runs in both, so it judges by the folders as last read here.
        """
        read = self._read_library_locations
        read_at = self._library_locations_read_at
        if read is not None and (
            read_at is None or time.monotonic() - read_at >= self.ACTIVE_CACHE_TTL_S
        ):
            try:
                self._library_locations = read()
            except Exception as exc:
                logger.warning(
                    "UnprocessableImageRegistry: could not read the library "
                    "folders, so %s is judged by the folders last read (%s): %s",
                    file_path,
                    self._library_locations,
                    exc,
                )
            self._library_locations_read_at = time.monotonic()
        return _location_is_unreachable(file_path, self._library_locations)

    def retry_after_read_error(
        self, picture_id: int, file_path: str, error: BaseException
    ) -> bool:
        """Whether a picture whose read raised *error* is left to be read again.

        Only an error that can clear by itself (:func:`read_error_is_transient`)
        is retried, and only until :attr:`TRANSIENT_MISS_LIMIT` reads of the
        picture have failed that way. After that the answer is ``False`` and the
        caller treats the failure as lasting. The finders skip the picture
        between those reads (:attr:`TRANSIENT_RETRY_PAUSES_S`), and a read that
        fails in such a pause, by a stage that already had the picture, is not
        counted. Nor is one that failed because the server is out of file
        handles: it is retried every time, without a pause.
        """
        if not read_error_is_transient(error):
            return False
        pid = int(picture_id)
        if getattr(error, "errno", None) in _OUT_OF_FILE_HANDLES_ERRNOS:
            # Every read of every task fails this way until handles are free,
            # so one warning per shortage; a read that works ends it.
            with self._lock:
                reported = self._out_of_handles_reported
                self._out_of_handles_reported = True
            if reported:
                logger.debug(
                    "UnprocessableImageRegistry: %s cannot be read while the "
                    "server is out of file handles (%s); picture id=%s will be "
                    "read again.",
                    file_path,
                    error,
                    pid,
                )
            else:
                logger.warning(
                    "UnprocessableImageRegistry: %s cannot be read while the "
                    "server is out of file handles (%s); picture id=%s will be "
                    "read again. Until a read works, other reads that fail this "
                    "way are logged at debug level.",
                    file_path,
                    error,
                    pid,
                )
            return True
        with self._lock:
            if self._is_paused(pid):
                logger.debug(
                    "UnprocessableImageRegistry: %s cannot be read for now (%s); "
                    "picture id=%s already waits for its next try.",
                    file_path,
                    error,
                    pid,
                )
                return True
            misses = self._transient_misses.get(pid, (0, 0.0))[0] + 1
            lasting = misses >= self.TRANSIENT_MISS_LIMIT
            pause = 0.0 if lasting else self.TRANSIENT_RETRY_PAUSES_S[misses - 1]
            # Capped like the marks: a picture left out is read again each time.
            if (
                pid in self._transient_misses
                or len(self._transient_misses) < self._max_entries
            ):
                self._transient_misses[pid] = (misses, time.monotonic() + pause)
        if lasting:
            return False
        logger.warning(
            "UnprocessableImageRegistry: %s cannot be read for now (%s); picture "
            "id=%s will be read again after %g s (failed read %d of %d).",
            file_path,
            error,
            pid,
            pause,
            misses,
            self.TRANSIENT_MISS_LIMIT,
        )
        return True

    def _is_paused(self, pid: int) -> bool:
        """Whether *pid* waits for its next try. Call under ``self._lock``."""
        return time.monotonic() < self._transient_misses.get(pid, (0, 0.0))[1]

    def read_succeeded(self, picture_id: int) -> None:
        """Start *picture_id*'s count of failed reads again: after a read that
        worked, or once a stage's result for the picture is final."""
        with self._lock:
            self._transient_misses.pop(int(picture_id), None)
            self._out_of_handles_reported = False

    def leave_unread(
        self,
        picture_id: int,
        file_path: str,
        *,
        error: "BaseException | None" = None,
    ) -> bool:
        """Whether a stage that got nothing from *file_path* leaves the picture
        for a later sweep instead of storing "nothing here".

        The question every stage asks before it stores that value, because its
        finder looks only for a missing one. ``True`` when the file cannot be
        opened and the reason can end without the file changing: its location
        is gone or the picture moved (:meth:`hold_if_unreachable`), or the read
        failed in a way that clears by itself (:meth:`retry_after_read_error`).
        Not the second once the registry holds the picture: the finder skips it
        from then on.

        *error* is what the stage's own read raised, if it has one. Without it
        the file is opened again to find the reason, and that can work where
        the stage's read failed.
        """
        if error is None:
            error = self._read_error(file_path)
        if error is not None:
            if self.hold_if_unreachable(picture_id, file_path):
                return True
            with self._lock:
                held = self._is_held(int(picture_id))
            if not held and self.retry_after_read_error(picture_id, file_path, error):
                return True
        self.read_succeeded(picture_id)
        return False

    @staticmethod
    def _read_error(file_path: str) -> "OSError | None":
        """What opening *file_path* raises, or ``None`` when it can be read.

        Most loaders return ``None`` for any failure, so the reason is read here.
        """
        try:
            require_regular_file(file_path)
            with open(file_path, "rb") as handle:
                handle.read(1)
        except OSError as exc:
            return exc
        return None

    def mark_unprocessable(
        self,
        picture_id: "int | None",
        file_path: "str | None",
        *,
        reason: str = "",
        error: "BaseException | None" = None,
    ) -> bool:
        """Record *picture_id* as undecodable, pinned to *file_path*'s current signature.

        A picture already marked for the *same* file version is a no-op (and is not
        re-logged), so repeated sweeps of the same corrupt file do not spam the log.
        A picture whose file can no longer be stat'd is left unmarked - there is
        nothing to pin the suppression to, and the missing-file purge finder owns
        that case. So is one whose file cannot be opened for a reason that clears
        by itself, until :meth:`retry_after_read_error` has no retries left for it.

        Args:
            picture_id: The picture that failed to decode.
            file_path: Absolute path to the file that could not be opened.
            reason: Short description of the failure, for the one-time log line.
            error: What the caller's own read or decode raised, if it has one.
                Without it the file is opened again to find the reason, and
                that open can fail differently.

        Returns:
            ``True`` if a new mark (or a re-mark for a changed file) was recorded.
        """
        if picture_id is None or not file_path:
            return False
        pid = int(picture_id)
        signature = self._stat_signature(file_path)
        if signature is None:
            logger.debug(
                "UnprocessableImageRegistry: not marking picture id=%s - file %s "
                "cannot be stat'd (leaving it to the missing-file purge).",
                pid,
                file_path,
            )
            return False
        if error is None:
            error = self._read_error(file_path)
        if error is not None:
            if self.retry_after_read_error(pid, file_path, error):
                return False
            logger.debug(
                "UnprocessableImageRegistry: %s cannot be read (%s); marking "
                "picture id=%s.",
                file_path,
                error,
                pid,
            )
        mtime_ns, size = signature
        with self._lock:
            existing = self._entries.get(pid)
            if existing is not None and existing[1] == mtime_ns and existing[2] == size:
                return False  # already suppressed for this exact file version
            if existing is None and len(self._entries) >= self._max_entries:
                logger.warning(
                    "UnprocessableImageRegistry: cap (%d) reached; NOT suppressing "
                    "picture id=%s path=%s - it will keep being retried until an "
                    "existing entry is released or the server restarts.",
                    self._max_entries,
                    pid,
                    file_path,
                )
                return False
            self._entries[pid] = (str(file_path), mtime_ns, size)
            self._transient_misses.pop(pid, None)
            self._active_cache = None
        logger.warning(
            "Unprocessable image: picture id=%s path=%s could not be decoded (%s); "
            "skipping it for the rest of this server session (it will be retried "
            "only if the file changes).",
            pid,
            file_path,
            reason or "image could not be decoded",
        )
        return True

    def mark_unreachable(
        self, picture_id: "int | None", file_path: "str | None", *, reason: str = ""
    ) -> bool:
        """Record *picture_id* as unreachable: its file's whole LOCATION is gone.

        The other half of :meth:`mark_unprocessable`, which refuses a file it
        cannot ``stat`` and defers to the missing-file purge - and the purge
        deliberately refuses it too (``MissingFilePurgeTask`` skips a picture
        whose library folder is missing or empty, because purging would write
        ``file_removed=True`` and block a later restore). Between the two, a
        picture on an unplugged drive had no owner at all: every batch finder
        re-selected it on every sweep, produced nothing, and re-selected it
        again.

        Suppression is the right answer and deletion is not, because this
        state ends by itself: the entry lifts the moment the parent directory
        is back, so remounting the drive returns the picture to every stage
        with its pending work intact.

        A stage that only needs to know whether to skip the picture calls
        :meth:`hold_if_unreachable` instead.

        Args:
            picture_id: The picture whose file could not be reached.
            file_path: Absolute path to the file, used to watch its parent.
            reason: Short description, for the one-time log line.

        Returns:
            ``True`` if a new mark was recorded.
        """
        if picture_id is None or not file_path:
            return False
        # May read the database (the library folders): do not call while
        # holding a database session; see `location_is_unreachable`.
        if not self.location_is_unreachable(str(file_path)):
            # The directory is there, so the file is genuinely absent or
            # unopenable for some other reason - not this registry's case.
            return False
        return self._hold_unreachable(int(picture_id), str(file_path), reason)

    def hold_if_unreachable(
        self, picture_id: "int | None", file_path: "str | None", *, reason: str = ""
    ) -> bool:
        """Hold *picture_id* if its file's location is gone; ``True`` if it is,
        or if the picture has moved from *file_path*.

        The part of :meth:`leave_unread` about a file that is not there. ``True``
        means skip the picture and write nothing: it is held now, was held
        before by another stage, or the registry is full. In the last case it is
        not held, so the next sweep picks it again, but writing a sentinel would
        still be wrong. The location is listed once, which on a dead mount is
        one timeout.

        A picture PixlStash moved after the stage read its path is not held
        either: the next sweep reads it at the new one.

        Args:
            picture_id: The picture whose file could not be read.
            file_path: Absolute path to the file.
            reason: Short description, for the one-time log line.
        """
        if not file_path:
            return False
        if not self.location_is_unreachable(str(file_path)):
            return self._has_moved(picture_id, str(file_path))
        if picture_id is not None:
            self._hold_unreachable(int(picture_id), str(file_path), reason)
        return True

    def _hold_unreachable(self, pid: int, file_path: str, reason: str) -> bool:
        """Record *pid* as held for an unreachable location already checked.

        Returns ``True`` if a new mark was recorded.
        """
        with self._lock:
            if pid in self._entries:
                return False
            if len(self._entries) >= self._max_entries:
                logger.warning(
                    "UnprocessableImageRegistry: cap (%d) reached; NOT holding "
                    "picture id=%s path=%s as unreachable - it will keep being "
                    "retried until an existing entry is released.",
                    self._max_entries,
                    pid,
                    file_path,
                )
                return False
            # No signature: an unreachable file cannot be stat'd, and the
            # sentinel is what `_entry_is_live` reads to pick its predicate.
            self._entries[pid] = (file_path, _UNREACHABLE, _UNREACHABLE)
            self._active_cache = None
        logger.warning(
            "Unreachable image: picture id=%s path=%s - its location is not "
            "mounted (%s); holding it out of the work finders until the "
            "directory is back. Nothing is deleted and no work is lost.",
            pid,
            file_path,
            reason or "parent directory missing or empty",
        )
        return True

    def _entry_is_live(self, path: str, mtime_ns: int, size: int) -> bool:
        """Whether a recorded entry still holds its picture out of the finders.

        Two kinds share one map. An *unreachable* entry lives while its
        location is still missing, and is dropped the moment the volume is
        back. An *undecodable* entry lives while the file is byte-for-byte the
        one that failed, and is dropped when it is rewritten or repaired.
        """
        if mtime_ns is _UNREACHABLE:
            return _location_is_unreachable(path, self._library_locations)
        signature = self._stat_signature(path)
        return signature is not None and signature == (mtime_ns, size)

    def is_suppressed(self, picture_id: "int | None") -> bool:
        """Return whether *picture_id* is currently suppressed.

        ``True`` only if the picture is recorded and its stored file's current
        ``(mtime_ns, size)`` still match the marked signature, or if it waits for
        its next try (:meth:`retry_after_read_error`). If the file changed
        or can no longer be stat'd the stale entry is pruned and ``False`` is
        returned, so the picture is retried.

        The signature is re-checked against the registry's OWN stored path, so
        callers never read ``Picture.file_path``: that ORM attribute is often
        deferred and the candidate pictures are detached by the time a finder
        claims, so touching it there raised ``DetachedInstanceError`` (issue #585).
        """
        if picture_id is None:
            return False
        pid = int(picture_id)
        with self._lock:
            return self._is_paused(pid) or self._is_held(pid)

    def _is_held(self, pid: int) -> bool:
        """Whether *pid* has a live entry. Call under ``self._lock``."""
        existing = self._entries.get(pid)
        if existing is None:
            return False
        path, mtime_ns, size = existing
        if self._entry_is_live(path, mtime_ns, size):
            return True
        # Rewritten, repaired, or the volume is back - retry it.
        self._entries.pop(pid, None)
        self._active_cache = None
        return False

    def active_suppressed_ids(self) -> set[int]:
        """Return the set of currently-suppressed picture ids, pruning stale entries.

        Re-validates every stored file signature; entries whose file changed or
        disappeared are dropped. The answer is then reused for
        :attr:`ACTIVE_CACHE_TTL_S`, because every finder asks for it within one
        planner sweep and an unreachable entry costs a mount timeout per stat.
        Any write to the map drops the cache, so a newly marked picture is
        never served from a set built before it. The pictures that wait for
        their next try are added to every answer, cached or not.
        """
        with self._lock:
            paused = {pid for pid in self._transient_misses if self._is_paused(pid)}
            cached = self._active_cache
            if (
                cached is not None
                and time.monotonic() - cached[0] < self.ACTIVE_CACHE_TTL_S
            ):
                return paused.union(cached[1])
            active: set[int] = set()
            for pid, (path, mtime_ns, size) in list(self._entries.items()):
                if self._entry_is_live(path, mtime_ns, size):
                    active.add(pid)
                else:
                    self._entries.pop(pid, None)
            # Stamped after the walk, not before: `_entry_is_live` can take a
            # while on a dead mount, and the window is meant to start when the
            # answer is known. The age is compared against the TTL on every
            # read rather than baked into a deadline, so lowering the TTL takes
            # effect at once.
            self._active_cache = (time.monotonic(), frozenset(active))
        return active | paused

    def discard(self, picture_id: "int | None") -> None:
        """Forget *picture_id*, as when the picture is deleted.

        A row delete never frees its id (``sqlite_autoincrement``), but after a full
        restore the next picture added can take a deleted picture's id, and a hold
        left behind would keep that picture out of every finder.
        """
        if picture_id is None:
            return
        with self._lock:
            self._entries.pop(int(picture_id), None)
            self._transient_misses.pop(int(picture_id), None)
            self._active_cache = None

    def snapshot(self) -> dict[int, tuple[str, int, int]]:
        """Return a copy of the current ``{picture_id: (file_path, mtime_ns, size)}`` map."""
        with self._lock:
            return dict(self._entries)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)
