import ctypes
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlmodel import Session, select

try:  # Windows-only; wraps the delete's handle as a file descriptor.
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

from pixlstash.database import DBPriority
from pixlstash.db_models.deleted_file_log import DeletedFileLog
from pixlstash.db_models.import_folder import ImportFolder
from pixlstash.db_models.picture import Picture
from pixlstash.utils.caption_file_utils import (
    SIDECAR_TYPE_DESCRIPTION,
    SIDECAR_TYPE_TAGS,
    attach_sidecars,
    known_sidecar_paths,
)
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.path_utils import (
    final_path_of_handle,
    is_within,
    open_folder_nofollow,
    open_within,
    plain_path,
    real_path,
)
from pixlstash.utils.sql_chunking import chunked
from pixlstash.stacking import (
    get_or_create_stack_for_picture,
    parse_stack_tags_from_filename,
    parse_workflow_tag_from_filename,
    place_at_stack_front,
)
from pixlstash.services import import_dedup_service
from pixlstash.services.layout_move_service import resolve_placement
from pixlstash.services.library_settings_service import (
    CaptionReadPlan,
    caption_read_plan,
)
from pixlstash.services.portable_identity import _fsync_file_and_parent
from pixlstash.tasks.base_task import BaseTask
from pixlstash.utils.win32_api import win32


logger = get_logger(__name__)

_CHANGED_SINCE_IMPORT = "it was replaced or changed since the import read it"

# New pictures are saved in batches while the import runs, for the reason and at
# the pace ``picture_import_task`` saves an upload (``_INSERT_BATCH``,
# ``_INSERT_EVERY_S``): the library scan indexes a copy that has waited too long
# for its row, and a row the scan makes knows nothing of the watch folder.
_SAVE_BATCH = 32
_SAVE_EVERY_S = 10.0


def _resolves_within(path: str, folder: str) -> bool:
    """Whether *path* resolves inside *folder*, the path the scan resolved.

    *folder* is not resolved again: a folder replaced by a link since the scan
    would then contain everything the link leads to.
    """
    return is_within(real_path(path), folder)


def _file_state(info: os.stat_result) -> tuple[int, int, int, int]:
    """Which file *info* describes, and its size and modification time: a file
    still being copied stays the same file while its content grows."""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _remove_within(
    file_path: str, folder: str, imported: tuple[int, int, int, int]
) -> None:
    """Remove *file_path*, found under *folder*, if it is still the file that
    was imported, without following a link.

    *imported* is the :func:`_file_state` taken before the import read the
    file. A file put in its place or changed since, or a link, is not what was
    imported and is not removed.

    Each folder from the root down is opened without following a link, and the
    file is checked and removed relative to the last one. *folder* is resolved,
    so a folder on the way that is a link was swapped in since the check, and
    it fails the removal rather than leading it elsewhere.
    """
    if os.name == "nt":
        _remove_by_handle(file_path, folder, imported)
        return
    inside = Path(os.path.relpath(os.path.dirname(file_path), folder)).parts
    fd = open_folder_nofollow(os.path.join(folder, *inside))
    try:
        name = os.path.basename(file_path)
        # Opened, not only looked up: an NFS mount can answer a stat with the
        # size it cached earlier, and asks the server again on an open.
        opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            found = os.fstat(opened)
        finally:
            os.close(opened)
        if _file_state(found) != imported:
            raise OSError(_CHANGED_SINCE_IMPORT)
        os.unlink(name, dir_fd=fd)
    finally:
        os.close(fd)


_DELETE = 0x00010000
_FILE_READ_ATTRIBUTES = 0x80
_FILE_SHARE_ALL = 0x7
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_DISPOSITION_INFO = 4
_INVALID_HANDLE_VALUE = (1 << (8 * ctypes.sizeof(ctypes.c_void_p))) - 1


def _remove_by_handle(
    file_path: str, folder: str, imported: tuple[int, int, int, int]
) -> None:
    """Delete *file_path* through one handle, checked to be inside *folder* and
    to be the file *imported* describes.

    Windows has no ``dir_fd``. The handle is opened on the name itself, not
    where a link there leads, and the path it resolves to and the file it is
    are checked before the delete goes through that same handle.
    """
    api = win32()
    handle = api.CreateFileW(
        file_path,
        _DELETE | _FILE_READ_ATTRIBUTES,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == _INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # A descriptor, so `os.fstat` names the file as it did for the read.
        # It owns the handle from here and closes it.
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except BaseException:
        api.CloseHandle(handle)
        raise
    try:
        resolved = final_path_of_handle(handle)
        if not is_within(resolved, plain_path(folder)):
            raise ValueError(f"it now leads to {resolved}, outside {folder}")
        if _file_state(os.fstat(fd)) != imported:
            raise OSError(_CHANGED_SINCE_IMPORT)
        delete = ctypes.c_ubyte(1)
        if not api.SetFileInformationByHandle(
            handle, _FILE_DISPOSITION_INFO, ctypes.byref(delete), ctypes.sizeof(delete)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        os.close(fd)


class WatchFolderImportTask(BaseTask):
    """Task that imports discovered files from watch folders."""

    def __init__(
        self,
        database,
        candidate_files: list[dict],
        total_candidates: int,
        last_checked_updates: Optional[dict[int, float]] = None,
        finder=None,
    ):
        super().__init__(
            task_type="WatchFolderImportTask",
            params={
                "candidate_count": len(candidate_files or []),
                "total_candidates": int(total_candidates or 0),
            },
        )
        self._db = database
        self._candidate_files = candidate_files or []
        # The finder that produced this task. Used to report back candidate
        # paths that failed to import so it can drop them from its seen-paths
        # set and re-discover them on a later scan (transient-failure retry).
        self._finder = finder
        self._last_checked_updates = {
            int(folder_id): float(last_checked)
            for folder_id, last_checked in (last_checked_updates or {}).items()
        }
        self._total_candidates = int(total_candidates or 0)
        self._processed_count = 0
        self._stop_event = threading.Event()
        # New pictures whose files are written into the library and whose rows
        # are not saved yet. Emptied once the rows commit.
        self._unsaved: list[Picture] = []
        # The pictures whose rows are saved: their ids, and the `changed` entries
        # the finished task reports for them.
        self._imported_ids: list[int] = []
        self._changed: list[tuple] = []
        # Stack id -> the pictures the saved batches put at its front, in order.
        self._stack_fronts: dict[int, list[int]] = {}

    def on_cancel(self) -> None:
        self._stop_event.set()

    @property
    def candidate_paths(self) -> list[str]:
        """The paths this task was handed to import."""
        return [candidate["file_path"] for candidate in self._candidate_files]

    @staticmethod
    def _input_outside_folder(file_path: str, folder: str) -> Optional[str]:
        """The first file importing *file_path* could read that resolves
        outside *folder*, or ``None``.

        A file or sidecar in a watch folder can be a link to anywhere, and the
        hash, the import and the sidecar reads follow it. Every sidecar name
        the import probes is checked by its path before anything reads it, so
        what a file outside holds cannot decide the refusal. A refused file is
        not retried: the finder offers it again only once it changes.
        """
        if not _resolves_within(file_path, folder):
            return file_path
        for sidecar_type in (SIDECAR_TYPE_TAGS, SIDECAR_TYPE_DESCRIPTION):
            for sidecar in known_sidecar_paths(file_path, sidecar_type):
                if not _resolves_within(sidecar, folder):
                    return sidecar
        return None

    def _run_task(self):
        start = 0
        try:
            while True:
                start = self._import_batch(start)
                if start >= len(self._candidate_files):
                    break
        except BaseException as exc:
            # The finder offers the batch again, and each retry would write
            # another copy, which the library scan then indexes as a picture.
            unsaved, self._unsaved = self._unsaved, []
            self._remove_unsaved_copies(unsaved)
            if not self._imported_ids or not isinstance(exc, Exception):
                raise
            # Only a finished task has its pictures announced, and the retry
            # skips the saved ones, so this is the only chance to announce them.
            logger.exception(
                "A watch folder import stopped early with %d pictures saved; "
                "the %d files from %s on are tried again on a later scan",
                len(self._imported_ids),
                len(self._candidate_files) - start,
                self.candidate_paths[start],
            )
            if self._finder is not None:
                self._finder.discard_seen_paths(self.candidate_paths[start:])
        return {
            "changed_count": len(self._changed),
            "changed": self._changed,
            "imported_picture_ids": self._imported_ids,
            "candidate_count": self._total_candidates,
        }

    def _remove_unsaved_copies(self, unsaved: list[Picture]) -> None:
        """Remove the library files and thumbnails of *unsaved*, pictures not saved.

        An import slower than the library scan's settle window can have a copy
        indexed by that scan before the import fails. That copy is the scan's
        picture now, and the retry finds it by its hash, so it stays. A file
        that will not go is logged, so the error that stopped the import is
        the one raised.
        """
        if not unsaved:
            return

        def indexed_paths(session: Session, paths: list[str]) -> set[str]:
            found: set[str] = set()
            for chunk in chunked(paths):
                found.update(
                    session.exec(
                        select(Picture.file_path).where(Picture.file_path.in_(chunk))
                    ).all()
                )
            return found

        try:
            indexed = self._db.run_immediate_read_task(
                indexed_paths, [pic.file_path for pic in unsaved]
            )
        except Exception as exc:
            logger.error(
                "Keeping the %d library files written for watched files whose "
                "pictures were not saved: could not read which of them the "
                "library scan has indexed, and it will index the others: %s",
                len(unsaved),
                exc,
            )
            return
        for pic in unsaved:
            copy = ImageUtils.resolve_picture_path(self._db.image_root, pic.file_path)
            if pic.file_path in indexed:
                logger.warning(
                    "Keeping %s, written for watched file %s: the library scan "
                    "indexed it before its import failed",
                    copy,
                    pic.original_file_name,
                )
                continue
            logger.warning(
                "Removing %s, written for watched file %s: its picture was not saved",
                copy,
                pic.original_file_name,
            )
            try:
                os.remove(copy)
            except OSError as exc:
                logger.error(
                    "Could not remove %s, written for a picture that was not "
                    "saved; the library scan will index it: %s",
                    copy,
                    exc,
                )
            ImageUtils.remove_thumbnail(self._db.image_root, pic.file_path)

    def _import_batch(self, start: int) -> int:
        """Import the candidates from *start* on until a batch is full, and save
        them.

        Returns:
            Where the next batch starts, past the last candidate once the
            import is done.
        """
        next_start = len(self._candidate_files)
        first_copied_at = 0.0
        stack_assignments = []
        delete_paths = []
        # Candidate paths that failed to process this pass, or that a stop came
        # before. They are reported to the finder at the end so it forgets them
        # and retries on a later scan, which keeps a transient hash/import error
        # (e.g. a momentary PermissionError on a just-copied file) from dropping
        # the file forever.
        failed_paths: list[str] = []
        # Full hashes of this batch's new pictures, to the file each came from.
        # They are saved after the loop, so the library lookup below cannot
        # see them.
        pass_full_shas: dict[str, str] = {}
        # Library-file full hashes the lookup below had to read, stored after
        # the loop so the next scan of a kept file need not read them again.
        learned: import_dedup_service.LearnedShas = {}
        # The library's caption switches decide whether a sidecar beside a
        # watched file is read at all (`CaptionReadPlan`). Read once a pass,
        # at the first picture that gets that far.
        plans: list[CaptionReadPlan] = []

        def caption_plan() -> CaptionReadPlan:
            if not plans:
                plans.append(caption_read_plan(self._db))
            return plans[0]

        for index, candidate in enumerate(self._candidate_files[start:], start):
            if self._unsaved and (
                len(self._unsaved) >= _SAVE_BATCH
                or time.monotonic() - first_copied_at >= _SAVE_EVERY_S
            ):
                next_start = index
                break
            if self._stop_event.is_set():
                logger.debug(
                    "WatchFolderImportTask cancelled, stopping early at task %s",
                    self.id,
                )
                failed_paths.extend(
                    unreached["file_path"]
                    for unreached in self._candidate_files[index:]
                )
                break
            file_path = candidate.get("file_path")
            if not file_path:
                continue

            folder = candidate.get("resolved_folder")
            if not folder:
                logger.warning(
                    "Not importing watched file %s: no watch folder to check it in",
                    file_path,
                )
                self._processed_count += 1
                continue
            # A swapped folder's files would fail the file check below as
            # well, but that refusal is not retried; this one is.
            leads_to = real_path(folder)
            if leads_to != folder:
                logger.warning(
                    "Not importing watched file %s: the watch folder %s leads "
                    "to %s since the scan",
                    file_path,
                    folder,
                    leads_to,
                )
                # Retried on a later scan, so the file is imported once the
                # folder is put back.
                failed_paths.append(file_path)
                self._processed_count += 1
                continue
            outside = self._input_outside_folder(file_path, folder)
            if outside is not None:
                logger.warning(
                    "Not importing watched file %s: %s leads outside the watch "
                    "folder %s",
                    file_path,
                    outside,
                    folder,
                )
                self._processed_count += 1
                continue

            # Opened once, and checked on the handle: a link swapped in since
            # the check above fails the open, and the hash, the copy and the
            # file removed after import are all the file that was checked.
            try:
                source = open_within(file_path, folder)
            except Exception as exc:
                logger.warning(
                    "Failed to open watched file %s: %s (will retry on next scan)",
                    file_path,
                    exc,
                )
                failed_paths.append(file_path)
                self._processed_count += 1
                continue
            with source:
                try:
                    # Before the read, so a write during it counts as a change.
                    read_state = _file_state(os.fstat(source.fileno()))
                    image_bytes = source.read()
                    pixel_sha = ImageUtils.calculate_hash_from_bytes(
                        image_bytes, file_path
                    )
                    # The sampled hash leaves most of a large file unread, so a
                    # file is a copy of another only when their full hashes agree.
                    size_bytes = len(image_bytes)
                    full_sha = ImageUtils.calculate_full_hash_from_bytes(image_bytes)
                except Exception as exc:
                    logger.warning(
                        "Failed to hash watched file %s: %s (will retry on next scan)",
                        file_path,
                        exc,
                    )
                    failed_paths.append(file_path)
                    self._processed_count += 1
                    continue

                candidates = self._db.run_task(
                    import_dedup_service.load_match_candidates_in_session,
                    [(pixel_sha, size_bytes)],
                )
                existing = import_dedup_service.confirmed_match(
                    candidates,
                    (pixel_sha, size_bytes, full_sha),
                    self._db.image_root,
                    learned,
                )
                if existing is not None:
                    logger.info(
                        "Not importing watched file %s: the library already has it "
                        "as picture %s",
                        file_path,
                        existing.id,
                    )
                    self._processed_count += 1
                    continue

                def in_deleted_file_log(session: Session, hash_value: str) -> bool:
                    # The finder remembers the files it handed over only while the
                    # server runs, so the ledger is what keeps a kept source of a
                    # picture deleted forever out after a restart. The missing-file
                    # purge writes the ledger too, for a picture whose file went
                    # missing.
                    deleted = session.exec(
                        select(DeletedFileLog.id).where(
                            DeletedFileLog.pixel_sha == hash_value
                        )
                    ).first()
                    return deleted is not None

                # A folder that deletes after import removes each file it takes,
                # so a file there is one put in on purpose, and it is imported.
                if not bool(
                    candidate.get("delete_after_import", False)
                ) and self._db.run_task(in_deleted_file_log, pixel_sha):
                    logger.info(
                        "Not importing watched file %s: its sampled hash matches "
                        "a picture removed from the library, either deleted "
                        "forever or dropped when its file went missing",
                        file_path,
                    )
                    self._processed_count += 1
                    continue

                # A copy written but not yet in self._unsaved, which nothing else
                # removes if this file's import fails.
                unlisted = None
                try:
                    if full_sha in pass_full_shas:
                        logger.info(
                            "Not importing watched file %s: it is a copy of %s, "
                            "imported in the same pass",
                            file_path,
                            pass_full_shas[full_sha],
                        )
                        continue
                    created_at = ImageUtils.extract_created_at_from_metadata(
                        image_bytes
                    ) or datetime.fromtimestamp(
                        os.fstat(source.fileno()).st_mtime, tz=timezone.utc
                    )
                    pic = unlisted = ImageUtils.create_picture_from_bytes(
                        image_root_path=self._db.image_root,
                        image_bytes=image_bytes,
                        pixel_sha=pixel_sha,
                        created_at=created_at,
                        original_file_name=os.path.basename(file_path),
                        # Placement on write (v1.11 Phase 4b). A watch folder knows
                        # nothing about the picture's projects or people, so this is
                        # the unfiled folder in a laid-out library and nothing at
                        # all in one without a layout. The picture leaves the moment
                        # something files it.
                        subfolder=resolve_placement(self._db),
                    )
                    pic.imported_at = datetime.now(timezone.utc)
                    import_source_folder = candidate.get("import_source_folder")
                    if isinstance(import_source_folder, str) and import_source_folder:
                        pic.import_source_folder = import_source_folder

                    # Detect tags + description sidecars next to the source image,
                    # the kinds the library reads; any tags are stashed on the row
                    # for the inserter below. A watch folder has no suffix config
                    # of its own, so it reads by the library's: with a suffix
                    # stored (``_tags.txt``) a ComfyUI prompt ``img.txt`` is not
                    # read as tags; with none, the known conventions are probed.
                    plan = caption_plan()
                    attach_sidecars(
                        pic,
                        file_path,
                        folder,
                        plan.tags_suffixes,
                        plan.description_suffixes,
                        resolved=True,
                    )

                    if not self._unsaved:
                        first_copied_at = time.monotonic()
                    self._unsaved.append(pic)
                    unlisted = None
                    pass_full_shas[full_sha] = file_path

                    # A manual workflow's run tags its output's name (#1688).
                    pic.run_workflow_id = parse_workflow_tag_from_filename(file_path)

                    stack_id, source_id = parse_stack_tags_from_filename(file_path)
                    if stack_id or source_id:
                        stack_assignments.append((pic, stack_id, source_id))
                    if bool(candidate.get("delete_after_import", False)):
                        delete_paths.append(
                            (
                                file_path,
                                folder,
                                read_state,
                                ImageUtils.resolve_picture_path(
                                    self._db.image_root, pic.file_path
                                ),
                            )
                        )
                except ValueError as exc:
                    # The file's content: not a picture, past the pixel limit or
                    # a video with no readable frame. Reading it again gives the
                    # same answer, so the finder keeps its signature and offers
                    # it again only once the file changes or the server restarts.
                    logger.warning(
                        "Not importing watched file %s: %s (tried again when the "
                        "file changes)",
                        file_path,
                        exc,
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to import watched file %s: %s (will retry on next scan)",
                        file_path,
                        exc,
                    )
                    failed_paths.append(file_path)
                    if unlisted is not None:
                        self._remove_unsaved_copies([unlisted])
                finally:
                    self._processed_count += 1

        import_dedup_service.save_full_shas(self._db, learned)

        if self._unsaved:
            # Read before the write: the inserter runs on the writer thread.
            plan = caption_plan()

            def insert_pictures(session: Session, pictures: list[Picture]):
                # A file the library scan indexed while this batch was still
                # copying keeps the scan's row.
                fresh = import_dedup_service.insert_or_adopt_in_session(
                    session, pictures
                )
                for pic in fresh:
                    session.add_all(
                        plan.tag_rows(pic.id, getattr(pic, "_sidecar_tags", None))
                    )
                fresh_ids = {id(pic) for pic in fresh}
                for pic in pictures:
                    sidecar_tags = getattr(pic, "_sidecar_tags", None)
                    if sidecar_tags and id(pic) not in fresh_ids:
                        # Adopted: the scan's row could not see the sidecar,
                        # which stays in the watch folder.
                        import_dedup_service.add_caption_tags(
                            session,
                            pic.id,
                            sidecar_tags,
                            keep_pending=plan.tagger_adds_to_captions,
                        )
                session.commit()
                # Saved: a failure from here on must not remove their files.
                self._unsaved = []
                for pic in fresh:
                    session.refresh(pic)
                return pictures

            inserted = self._db.run_task(
                insert_pictures,
                self._unsaved,
                priority=DBPriority.IMMEDIATE,
            )

            saved = [pic for pic in inserted or [] if pic.id is not None]
            self._imported_ids.extend(pic.id for pic in saved)
            self._changed.extend(
                (Picture, pic.id, "imported_at", pic.imported_at) for pic in saved
            )
            logger.info("Added %d new pictures from watch folders.", len(saved))

            if stack_assignments:

                def apply_stack_assignments(session: Session, assignments: list[tuple]):
                    # Tagged files are a run's edits: they lead their stack, in
                    # the order they were found, as the run's own import does.
                    # Those of an earlier batch were found first, so they stay
                    # ahead of this one's, unless taken out of the stack since.
                    by_stack: dict[int, list[int]] = {}
                    for pic, stack_id, source_id in assignments:
                        if pic.id is None:
                            continue
                        if not stack_id and source_id:
                            stack_id = get_or_create_stack_for_picture(
                                session, source_id
                            )
                        if stack_id:
                            by_stack.setdefault(stack_id, []).append(pic.id)
                    for stack_id, picture_ids in by_stack.items():
                        for earlier_id in reversed(
                            self._stack_fronts.get(stack_id, [])
                        ):
                            earlier = session.get(Picture, earlier_id)
                            if earlier is not None and earlier.stack_id == stack_id:
                                picture_ids.insert(0, earlier_id)
                        place_at_stack_front(session, stack_id, picture_ids)
                    session.commit()
                    return by_stack

                self._stack_fronts.update(
                    self._db.run_task(
                        apply_stack_assignments,
                        stack_assignments,
                        priority=DBPriority.IMMEDIATE,
                    )
                )

            if delete_paths:
                for file_path, folder, imported, copy in delete_paths:
                    # The batch's files are removed once all of it is in, and
                    # by then the watch folder or a folder in it can be a link.
                    file_folder = os.path.dirname(file_path)
                    if not _resolves_within(file_folder, folder):
                        logger.warning(
                            "Not deleting watched file %s: its folder leads to "
                            "%s, outside the watch folder %s, since the scan",
                            file_path,
                            real_path(file_folder),
                            folder,
                        )
                        continue
                    try:
                        # The library copy may still be only in the page
                        # cache, and a power cut then would lose both copies.
                        _fsync_file_and_parent(copy)
                        _remove_within(file_path, folder, imported)
                    except Exception as exc:
                        logger.warning(
                            "Failed to delete watched file %s: %s",
                            file_path,
                            exc,
                        )

        if self._last_checked_updates:

            def update_last_checked(session: Session, updates: dict[int, float]):
                folders = session.exec(
                    select(ImportFolder).where(
                        ImportFolder.id.in_(list(updates.keys()))
                    )
                ).all()
                for folder in folders:
                    next_ts = updates.get(int(folder.id))
                    if next_ts is None:
                        continue
                    folder.last_checked = float(next_ts)
                    session.add(folder)
                session.commit()

            self._db.run_task(
                update_last_checked,
                self._last_checked_updates,
                priority=DBPriority.IMMEDIATE,
            )

        if failed_paths and self._finder is not None:
            self._finder.discard_seen_paths(failed_paths)

        return next_start
