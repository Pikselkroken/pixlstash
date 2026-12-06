import ctypes
import functools
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.db_models.import_folder import ImportFolder
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.tag import Tag, TAG_PENDING_SENTINEL
from pixlstash.utils.caption_file_utils import (
    SIDECAR_TYPE_DESCRIPTION,
    SIDECAR_TYPE_TAGS,
    attach_sidecars,
    known_sidecar_paths,
)
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.path_utils import real_path
from pixlstash.stacking import (
    assign_picture_to_stack,
    get_or_create_stack_for_picture,
    parse_stack_tags_from_filename,
    parse_workflow_tag_from_filename,
)
from pixlstash.services.layout_move_service import resolve_placement
from pixlstash.tasks.base_task import BaseTask


logger = get_logger(__name__)


def _resolves_within(path: str, folder: str) -> bool:
    """Whether *path* resolves inside *folder*, the path the scan resolved.

    *folder* is not resolved again: a folder replaced by a link since the scan
    would then contain everything the link leads to.
    """
    return _is_within(real_path(path), folder)


def _is_within(resolved: str, folder: str) -> bool:
    """Whether the resolved path *resolved* lies inside *folder*, as spelled."""
    try:
        return os.path.commonpath([folder, resolved]) == folder
    except ValueError:  # on another drive
        return False


def _remove_within(file_path: str, folder: str) -> None:
    """Remove *file_path*, found under *folder*, without following a link.

    Each folder from *folder* down is opened without following a link, and the
    file is removed relative to the last one. A folder on the way replaced by a
    link since the check fails the removal rather than leading it elsewhere.
    """
    if os.name == "nt":
        _remove_by_handle(file_path, folder)
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(folder, flags)
    try:
        for name in Path(os.path.relpath(os.path.dirname(file_path), folder)).parts:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        os.unlink(os.path.basename(file_path), dir_fd=fd)
    finally:
        os.close(fd)


_DELETE = 0x00010000
_FILE_READ_ATTRIBUTES = 0x80
_FILE_SHARE_ALL = 0x7
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_DISPOSITION_INFO = 4
_INVALID_HANDLE_VALUE = (1 << (8 * ctypes.sizeof(ctypes.c_void_p))) - 1


@functools.lru_cache(maxsize=1)
def _kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword, wchar = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p
    kernel32.CreateFileW.restype = handle
    kernel32.CreateFileW.argtypes = [wchar, dword, dword, handle, dword, dword, handle]
    kernel32.GetFinalPathNameByHandleW.restype = dword
    kernel32.GetFinalPathNameByHandleW.argtypes = [handle, wchar, dword, dword]
    kernel32.SetFileInformationByHandle.restype = ctypes.c_int
    kernel32.SetFileInformationByHandle.argtypes = [handle, ctypes.c_int, handle, dword]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [handle]
    return kernel32


def _remove_by_handle(file_path: str, folder: str) -> None:
    """Delete *file_path* through one handle, checked to be inside *folder*.

    Windows has no ``dir_fd``. The handle is opened on the name itself, not
    where a link there leads, and the path it resolves to is checked before
    the delete goes through that same handle.
    """
    kernel32 = _kernel32()
    handle = kernel32.CreateFileW(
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
        buffer = ctypes.create_unicode_buffer(32768)
        if not kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        resolved = buffer.value
        # The same prefixes os.path.realpath strips, so it compares with
        # *folder* as the scan resolved it.
        if resolved.startswith("\\\\?\\UNC\\"):
            resolved = "\\\\" + resolved[8:]
        elif resolved.startswith("\\\\?\\"):
            resolved = resolved[4:]
        if not _is_within(resolved, folder):
            raise ValueError(f"it now leads to {resolved}, outside {folder}")
        delete = ctypes.c_ubyte(1)
        if not kernel32.SetFileInformationByHandle(
            handle, _FILE_DISPOSITION_INFO, ctypes.byref(delete), ctypes.sizeof(delete)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(handle)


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

    def on_cancel(self) -> None:
        self._stop_event.set()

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
        new_pictures = []
        stack_assignments = []
        delete_paths = []
        # Candidate paths that failed to process this pass. They are reported to
        # the finder at the end so it forgets them and retries on a later scan,
        # which keeps a transient hash/import error (e.g. a momentary
        # PermissionError on a just-copied file) from dropping the file forever.
        failed_paths: list[str] = []
        # Full hashes of this pass's new pictures, to the file each came from.
        # They are saved after the loop, so the library lookup below cannot
        # see them.
        pass_full_shas: dict[str, str] = {}

        for candidate in self._candidate_files:
            if self._stop_event.is_set():
                logger.debug(
                    "WatchFolderImportTask cancelled, stopping early at task %s",
                    self.id,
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

            # The checks above and the reads below each resolve the path anew,
            # so a swap landing between them is still read through (#3040).
            try:
                pixel_sha = ImageUtils.calculate_hash_from_file_path(file_path)
            except Exception as exc:
                logger.warning(
                    "Failed to hash watched file %s: %s (will retry on next scan)",
                    file_path,
                    exc,
                )
                failed_paths.append(file_path)
                self._processed_count += 1
                continue

            def find_existing(session: Session, hash_value: str):
                return session.exec(
                    select(Picture).where(Picture.pixel_sha == hash_value)
                ).first()

            existing = self._db.run_task(find_existing, pixel_sha)
            if existing:
                logger.info(
                    "Not importing watched file %s: the library already has it "
                    "as picture %s",
                    file_path,
                    existing.id,
                )
                self._processed_count += 1
                continue

            try:
                # The sampled hash leaves most of a large file unread, so two
                # new files are the same picture only when their full hashes
                # agree.
                full_sha = ImageUtils.calculate_full_hash_from_file_path(file_path)
                if full_sha in pass_full_shas:
                    logger.info(
                        "Not importing watched file %s: it is a copy of %s, "
                        "imported in the same pass",
                        file_path,
                        pass_full_shas[full_sha],
                    )
                    continue
                pic = ImageUtils.create_picture_from_file(
                    image_root_path=self._db.image_root,
                    source_file_path=file_path,
                    pixel_sha=pixel_sha,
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

                # Detect tags + description sidecars next to the source image.
                # Import folders have no per-folder suffix config, so probe the
                # known conventions; any tags are stashed on the row for the
                # inserter below.
                attach_sidecars(pic, file_path, folder)

                new_pictures.append(pic)
                pass_full_shas[full_sha] = file_path

                # A manual workflow's run tags its output's name (#1688).
                pic.run_workflow_id = parse_workflow_tag_from_filename(file_path)

                stack_id, source_id = parse_stack_tags_from_filename(file_path)
                if stack_id or source_id:
                    stack_assignments.append((pic, stack_id, source_id))
                if bool(candidate.get("delete_after_import", False)):
                    delete_paths.append((file_path, folder))
            except Exception as exc:
                logger.warning(
                    "Failed to import watched file %s: %s (will retry on next scan)",
                    file_path,
                    exc,
                )
                failed_paths.append(file_path)
            finally:
                self._processed_count += 1

        changed = []
        imported_ids = []
        if new_pictures:

            def insert_pictures(session: Session, pictures: list[Picture]):
                session.add_all(pictures)
                session.flush()
                for pic in pictures:
                    sidecar_tags = getattr(pic, "_sidecar_tags", None)
                    if sidecar_tags and pic.id is not None:
                        for tag_str in sidecar_tags:
                            session.add(Tag(picture_id=pic.id, tag=tag_str))
                    else:
                        session.add(Tag(picture_id=pic.id, tag=TAG_PENDING_SENTINEL))
                session.commit()
                for pic in pictures:
                    session.refresh(pic)
                return pictures

            inserted = self._db.run_task(
                insert_pictures,
                new_pictures,
                priority=DBPriority.IMMEDIATE,
            )

            if stack_assignments:

                def apply_stack_assignments(session: Session, assignments: list[tuple]):
                    for pic, stack_id, source_id in assignments:
                        if pic.id is None:
                            continue
                        if stack_id:
                            assign_picture_to_stack(session, pic.id, stack_id)
                            continue
                        if source_id:
                            resolved_stack_id = get_or_create_stack_for_picture(
                                session, source_id
                            )
                            if resolved_stack_id:
                                assign_picture_to_stack(
                                    session,
                                    pic.id,
                                    resolved_stack_id,
                                )

                self._db.run_task(
                    apply_stack_assignments,
                    stack_assignments,
                    priority=DBPriority.IMMEDIATE,
                )

            for pic in inserted or []:
                if getattr(pic, "id", None) is None:
                    continue
                imported_ids.append(pic.id)
                changed.append((Picture, pic.id, "imported_at", pic.imported_at))

            logger.info("Added %d new pictures from watch folders.", len(imported_ids))

            if delete_paths:
                for file_path, folder in delete_paths:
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
                        _remove_within(file_path, folder)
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

        return {
            "changed_count": len(changed),
            "changed": changed,
            "imported_picture_ids": imported_ids,
            "candidate_count": self._total_candidates,
        }
