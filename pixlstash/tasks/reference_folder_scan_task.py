"""Task that scans a reference folder and indexes new image files in place."""

import concurrent.futures
import io
import json
import os
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from PIL import Image
from sqlmodel import Session, delete, select

from pixlstash.database import DBPriority
from pixlstash.db_models.deleted_file_log import DeletedFileLog
from pixlstash.db_models.library_settings import LibrarySettings
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.picture_move import REASON_FOLDER, RETENTION_S, PictureMove
from pixlstash.db_models.reference_folder import (
    ReferenceFolder,
    ReferenceFolderStatus,
    parse_mount_points,
)
from pixlstash.db_models.tag import (
    Tag,
    description_caption_content,
    is_tag_sentinel,
)
from pixlstash.services.scrapheap_service import (
    file_location_is_unreachable,
    is_vanished,
    forget_replaced_vanished_pictures_in_session,
    restore_returned_pictures_in_session,
    scrapheap_vanished_pictures_in_session,
    take_out_of_scrapheap,
)
from pixlstash.services.set_lock_service import locked_picture_ids
from pixlstash.stacking import normalize_stack_positions
from pixlstash.tasks.base_task import BaseTask
from pixlstash.tasks.missing_file_purge_task import MissingFilePurgeTask
from pixlstash.services.folder_structure_commit_service import root_import_answered
from pixlstash.services.library_settings_service import CaptionReadPlan
from pixlstash.utils.caption_file_utils import (
    DEFAULT_DESCRIPTION_SUFFIX,
    DEFAULT_TAGS_SUFFIX,
    REPLACEMENT_CHARACTER,
    SIDECAR_TYPE_DESCRIPTION,
    SIDECAR_TYPE_TAGS,
    attach_sidecars,
    detect_folder_suffixes,
    get_sidecar_mtime,
    is_safe_sidecar_suffix,
    parse_caption_tags,
    read_caption_text,
    recorded_sidecar,
    resolve_typed_sidecar,
    restore_misread_description,
    restore_misread_tags,
    suffixes_collide,
    write_sidecar,
    writeback_path,
    writeback_target,
)
from pixlstash.utils.image_processing.image_utils import ImageUtils, THUMBNAIL_EXTENSION
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.media_files import (
    has_hidden_component,
    in_library_data_folder,
    is_cached_render,
    is_hidden_entry,
    is_supported_media_file,
    library_data_folders,
    walk_storable,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.services.layout_move_service import (
    claim_own_moves,
    pictures_at_renders,
    prune_move_journal,
)
from pixlstash.services.move_reconciliation_service import record_pending_reviews
from pixlstash.utils.library_layout import DEFAULT_LAYOUT, parse_layout
from pixlstash.utils.reference_folder_watcher import ROOT_INTERNAL_DIRS, _DEBOUNCE_S
from pixlstash.utils.path_utils import (
    LibraryRootsUnavailable,
    open_resolved,
    path_is_within,
    real_path,
)
from pixlstash.utils.reference_folder_validator import (
    OwnFolders,
    folder_unreadable,
    open_reference_picture,
    stored_root_refusal,
)
from pixlstash.utils.service.caption_utils import replace_tags_from_caption_file
from pixlstash.utils.service.smart_score_invalidation import (
    invalidate_on_anomaly_change,
)

logger = get_logger(__name__)

#: Marker file the removed PixlStash Views feature wrote at the root of a
#: published tree. The feature is gone, but its API was live in v1.11 and any
#: tree it published is still on disk, so the scan still refuses to descend one.
#: Removing this check would double-import every picture under such a folder.
VIEWS_MARKER_NAME = ".pixlstash-views"

_BUILD_CHUNK_SIZE = 128
_MAX_BUILD_WORKERS = 8

# Top-level directories PixlStash itself writes under the library root, and so
# must never be indexed by a root scan; the watcher ignores the same set.
# Dot-directories (.pixlstash-thumbnails, .staging) are pruned by name shape.
# vault.db and friends are not media and fall out on extension.
_ROOT_INTERNAL_DIRS = ROOT_INTERNAL_DIRS

# A file in the library root younger than this is left alone by a root scan.
# PixlStash's own imports write the file first and insert the row a moment
# later (longer under load), and a scan landing in between would index the
# file as the owner's and leave the import to insert a second row. A file the
# owner drops in is picked up once it has settled, on the next scan. A rename
# keeps the mtime, so a moved file is followed at once.
_ROOT_SETTLE_S = 60.0


# Stands in for the watcher's 0.0 in ``last_scanned`` while the scan it woke runs:
# still long overdue, so a scan that never finishes is retried, but told apart
# from a wake that comes while the scan is running.
_WAKE_TAKEN = 1.0


def _last_write(path: str) -> float:
    """When *path* was last written, for the settle checks.

    A file dated in the future (a camera's wrong clock, a drive that stores
    local time) would never settle by its own date, so its change time is used.
    """
    stat = os.stat(path)
    return stat.st_ctime if stat.st_mtime > time.time() else stat.st_mtime


def _is_supported_file(file_path: str) -> bool:
    return is_supported_media_file(file_path)


def _changed_since_read(session: Session, update: dict) -> bool:
    """Whether the picture's recorded sidecars, or the tags or description
    compared, differ from what the scan read for *update*."""
    pic = session.get(Picture, update["pic_id"])
    if pic is None:
        return False
    recorded = (
        pic.tags_file,
        pic.tags_file_mtime,
        pic.description_file,
        pic.description_file_mtime,
    )
    if recorded != update["read"]:
        return True
    if "read_description" in update and pic.description != update["read_description"]:
        return True
    if "read_tags" not in update:
        return False
    tags = session.exec(select(Tag.tag).where(Tag.picture_id == pic.id)).all()
    return (
        sorted(t for t in tags if t and not is_tag_sentinel(t)) != update["read_tags"]
    )


class ReferenceFolderScanTask(BaseTask):
    """Task that scans a single reference folder and indexes new image files in place.

    New files found on disk are inserted as Picture rows with their absolute
    paths so that PixlStash serves them directly from their original location.
    Files that have been removed from disk since the last scan have their DB
    records deleted, unless the same pixels turned up at a new path in the same
    pass: that is a move, and the existing record follows the file rather than
    being replaced by a fresh one.

    Phase-2 path validation (resolve mapping → blocklist → isdir/access) is
    performed before any filesystem work.  On failure the folder status is set
    to ``mount_error`` and the task exits without touching the picture table.

    A followed move is attributed before it is reported: a pair the move
    journal claims was made by PixlStash itself (v1.11 Phase 4b), and every
    other pair was made by the owner.  ``external_moved_picture_ids`` in the
    result is that second list, and it is what Phase 5 reconciles.  Without the
    split, PixlStash's own writes come back through this scan as owner intent
    and the two flip each other for ever.

    Of that list, only the moves inside a root that has a *layout* are queued
    for review (``external_moves_queued_for_review``,
    ``move_reconciliation_service.record_pending_reviews``): a root with no
    layout has no vocabulary a folder name could contradict, so there is
    nothing for Phase 5 to reconcile even though the file still moved.

    **The library's own picture root is scanned by this same task** with
    ``folder_id=None``. A laid-out root is a folder tree the owner reorganises
    in their file manager, and without this scan a rename there is a row the
    purge sweep deletes an hour later. The root differs from a reference folder
    in exactly the ways ``layout_move_service.LayoutRoot`` names: pictures are
    the ``reference_folder_id IS NULL`` rows, ``Picture.file_path`` is stored
    relative to the root (:meth:`_stored`), the layout and the caption-file
    sync settings come from ``LibrarySettings`` and there is no status.
    Everything else - move following by pixel hash, the move journal, the
    review queue, the thumbnail carry, the sidecar reconcile - is shared
    unchanged.
    """

    def __init__(
        self,
        database,
        folder_id: int | None,
        folder_path: str,
        resolved_path: str,
        other_resolved_paths: frozenset[str] = frozenset(),
        on_root_scanned=None,
        on_root_skipped=None,
        revoke_removed=None,
        open_picture=None,
        root_refusal=None,
        changed_paths: frozenset[str] = frozenset(),
        path_mapper=None,
    ):
        super().__init__(
            task_type="ReferenceFolderScanTask",
            params={
                "folder_id": folder_id,
                "folder_path": folder_path,
                "resolved_path": resolved_path,
            },
        )
        self._db = database
        self._folder_id = folder_id
        self._folder_path = folder_path
        self._resolved_path = resolved_path
        # Where the folder leads, resolved once at the start of _run_task().
        # That place is judged, and caption files are read and written inside
        # it only, so a folder replaced by a link during the scan does not move
        # the scan to where the link leads.
        self._bound = resolved_path
        self._other_resolved_paths = other_resolved_paths
        # ``None`` is the library's own picture root (see the class docstring).
        self._is_root = folder_id is None
        self._on_root_scanned = on_root_scanned
        self._on_root_skipped = on_root_skipped
        # Sidecar filename suffixes for this folder, loaded at the start of
        # _run_task(); None means "use known conventions / module defaults".
        self._tags_suffix: str | None = None
        self._description_suffix: str | None = None
        # What a NEW picture reads from the caption files beside it, set once
        # the suffixes are known in _run_task(). The root reads only the kinds
        # whose switch is on; a reference folder reads as it always has.
        self._caption_plan: CaptionReadPlan | None = None
        # The folder's layout, loaded at the start of _run_task(); None means
        # "no layout", same as an unset column (v1.11 Phase 5).
        self._layout = None
        # ``Vault.revoke_share_links``, called the moment pictures are moved to
        # the Scrapheap (a share link does not follow a picture there) and when
        # a binned row gives its path up to a different file.
        self._revoke_removed = revoke_removed
        # ``Vault.open_picture``, which refuses a reference folder's link into a
        # protected folder, so it is not indexed. Without a vault, only this
        # library's own folder and the system folders are protected.
        self._open_picture = open_picture or (
            lambda path: open_reference_picture(
                path, [database.image_root], [resolved_path]
            )
        )
        # ``Vault.reference_root_refusal``: why the folder may not be used now.
        # Without a vault, the same folders are protected as above.
        self._root_refusal = root_refusal or (
            lambda _, place=None: stored_root_refusal(
                resolved_path,
                OwnFolders([database.image_root]),
                lambda: [database.image_root],
                place,
            )
        )
        # Files the watcher saw change since the folder's last scan; see
        # _rehash_changed_files(). Left holding only the files it could not
        # read: the finder keeps what a scan hands back for the folder's next
        # scan.
        self.changed_paths = changed_paths
        # See MissingFilePurgeTask._repair_moved_pictures().
        self._path_mapper = path_mapper

    def _run_task(self):
        resolved = self._resolved_path
        folder_id = self._folder_id

        # The finder asked before handing this out; asked again now the scan
        # is starting, so a local import accepted while the task sat in the
        # queue closes the gate instead of being walked over. See
        # `root_import_answered`.
        if self._is_root and not self._db.run_immediate_read_task(root_import_answered):
            logger.info(
                "Library root scan skipped: a local import is unanswered. "
                "Retried on the next cycle."
            )
            if self._on_root_skipped:
                self._on_root_skipped()
            return {"status": "skipped", "folder_id": folder_id}

        # The finder asked this too, but the folder can be replaced by a link
        # while the task waits in the queue.
        self._bound = real_path(resolved)
        if self._folder_refused():
            return {"status": "mount_error", "folder_id": folder_id}

        if not os.path.isdir(resolved):
            logger.warning(
                "Reference folder %s (resolved: %s) is not a directory - marking mount_error",
                self._folder_path,
                resolved,
            )
            self._set_status(ReferenceFolderStatus.MOUNT_ERROR)
            return {"status": "mount_error", "folder_id": folder_id}

        if folder_unreadable(resolved):
            logger.warning(
                "Reference folder %s (resolved: %s) is not readable - marking mount_error",
                self._folder_path,
                resolved,
            )
            self._set_status(ReferenceFolderStatus.MOUNT_ERROR)
            return {"status": "mount_error", "folder_id": folder_id}

        # Load the folder's sidecar configuration once. The suffixes drive how
        # tags/description sidecars are resolved for new and existing pictures;
        # the sync flags decide whether missing sidecars are exported to disk.
        def fetch_folder_config(session: Session):
            if self._is_root:
                settings = session.exec(select(LibrarySettings)).first()
                if settings is None:
                    return (None, None, False, False, False, None, None, False, False)
                return (
                    settings.tags_suffix,
                    settings.description_suffix,
                    bool(settings.sync_tags),
                    bool(settings.sync_descriptions),
                    False,
                    settings.layout,
                    settings.layout_unfiled,
                    bool(settings.tagger_adds_to_captions),
                    False,
                )
            rf = session.get(ReferenceFolder, folder_id)
            if rf is None:
                return None
            if rf.last_scanned == 0.0:
                rf.last_scanned = _WAKE_TAKEN
                session.commit()
            return (
                rf.tags_suffix,
                rf.description_suffix,
                bool(rf.sync_tags),
                bool(rf.sync_descriptions),
                bool(rf.pending_reimport),
                rf.layout,
                rf.layout_unfiled,
                False,
                rf.last_scanned is None,
            )

        config = self._db.run_task(fetch_folder_config, priority=DBPriority.LOW)
        (
            self._tags_suffix,
            self._description_suffix,
            sync_tags,
            sync_descriptions,
            pending_reimport,
            layout_text,
            layout_unfiled,
            tagger_adds_to_captions,
            scan_requested,
        ) = config or (None, None, False, False, False, None, None, False, False)
        # v1.11 Phase 5: only a laid-out root has a vocabulary a folder name
        # can contradict, so only a laid-out root's moves are worth queuing for
        # reconciliation at all (see move_reconciliation_service.record_pending_reviews).
        try:
            self._layout = parse_layout(
                layout_text, layout_unfiled or DEFAULT_LAYOUT.unfiled
            )
        except ValueError as exc:
            logger.error(
                "Reference folder %s: layout %r is not usable: %s. Moves made "
                "outside PixlStash will not be reconciled until it is corrected.",
                self._folder_path,
                layout_text,
                exc,
            )
            self._layout = None

        # When a synced folder has no explicit suffix yet (a migrated folder or a
        # Docker folder added before its mount was reachable), detect the naming
        # convention already on disk and lock it in.  This keeps exports aligned
        # with any existing sidecars instead of creating duplicates under the
        # default names.  Only runs while a suffix is unset and sync is on.
        if (sync_tags or sync_descriptions) and (
            self._tags_suffix is None or self._description_suffix is None
        ):
            # Detected over what this scan walks: a convention read out of a
            # nested reference folder or PixlStash's own directories is not
            # this folder's, and persisting it names every sidecar written.
            skip_dirs = set(self._other_resolved_paths)
            if self._is_root:
                skip_dirs |= {
                    os.path.join(resolved, name) for name in _ROOT_INTERNAL_DIRS
                }
                skip_dirs |= library_data_folders(resolved)
            detected = detect_folder_suffixes(
                resolved, skip_dirs=skip_dirs, bound=self._bound
            )
            seed: dict[str, str] = {}
            if self._tags_suffix is None:
                self._tags_suffix = detected["tags_suffix"] or DEFAULT_TAGS_SUFFIX
                seed["tags_suffix"] = self._tags_suffix
            if self._description_suffix is None:
                self._description_suffix = (
                    detected["description_suffix"] or DEFAULT_DESCRIPTION_SUFFIX
                )
                if suffixes_collide(self._tags_suffix, self._description_suffix):
                    # One `.txt` convention detected as both kinds: it is the
                    # tags file, and descriptions take the default name.
                    self._description_suffix = DEFAULT_DESCRIPTION_SUFFIX
                seed["description_suffix"] = self._description_suffix
            # Behind a link nothing is detected, and the default names would stay.
            if seed and not self._folder_refused():
                self._persist_suffixes(seed)

        def read_suffixes(on: bool, suffix: str | None) -> list[str] | None:
            # A configured suffix is read at exactly that name; an unset one
            # probes the known conventions; a root kind switched off reads
            # nothing (`CaptionReadPlan`).
            if self._is_root and not on:
                return []
            return [suffix] if suffix else None

        self._caption_plan = CaptionReadPlan(
            tags_suffixes=read_suffixes(sync_tags, self._tags_suffix),
            description_suffixes=read_suffixes(
                sync_descriptions, self._description_suffix
            ),
            tagger_adds_to_captions=tagger_adds_to_captions,
        )

        # Collect all supported files currently on disk.
        # Skip PixlStash-generated thumbnail files (e.g. foo_thumb.webp) that
        # may have been written next to source files by an older version - they
        # are not real pictures and would cause infinite re-indexing churn.
        _thumb_suffix = f"_thumb{THUMBNAIL_EXTENSION}"
        other_roots = self._other_resolved_paths
        disk_paths: set[str] = set()
        # Files too young to be anyone's but the writer's. On disk, so never
        # "removed"; not indexed, so never "new". For the root see
        # _ROOT_SETTLE_S. A new file in a reference folder may still be being
        # copied in, and its last write wakes the watcher, which scans again
        # once the folder has been quiet for _DEBOUNCE_S.
        settling: set[str] = set()
        settle_before = time.time() - (_ROOT_SETTLE_S if self._is_root else _DEBOUNCE_S)
        # Every subtree this walk did not look inside. "Absent from disk_paths"
        # is what this task hard-deletes a Picture row for -- tags, scores,
        # memberships and all -- so a subtree nobody looked in must never be
        # read as "the owner deleted everything under it". Each one is
        # REMEMBERED, not merely skipped: a kept row costs one stale record
        # until the next scan, a wrong delete costs the pictures.
        unscanned_roots: list[str] = []

        def _walk_error(exc: OSError) -> None:
            # os.walk swallows listdir/scandir failures silently by default,
            # which turns an unreadable directory into an empty one.
            failed = getattr(exc, "filename", None) or resolved
            unscanned_roots.append(failed)
            logger.warning(
                "Reference folder %s: could not list %s (%s); the records under "
                "it are kept rather than removed.",
                self._folder_path,
                failed,
                exc,
            )

        # Mount points at or below the folder (ReferenceFolder.mount_points):
        # the ones recorded by earlier scans, and the ones this walk sees.
        recorded_mounts = set() if self._is_root else self._fetch_mount_points()
        found_mounts: set[str] = set()
        if not self._is_root and os.path.ismount(os.path.realpath(resolved)):
            found_mounts.add(".")

        for root, dirs, files in walk_storable(resolved, onerror=_walk_error):
            # Prune subdirectories that are roots of other reference folders so
            # their files are only indexed by their own scan task; dot-folders,
            # which are nobody's pictures - a vault's own caches or something
            # the owner hid, and which the Phase 2 folder-structure read prunes
            # too, so the read that counts a root and the scan that indexes it
            # cannot disagree about what is in it; and, under the library root,
            # the non-dot folders PixlStash writes itself.
            kept: list[str] = []
            for name in dirs:
                full = os.path.join(root, name)
                if (
                    full in other_roots
                    or is_hidden_entry(name)
                    or (
                        self._is_root
                        and (
                            (root == resolved and name in _ROOT_INTERNAL_DIRS)
                            or in_library_data_folder(full, resolved)
                        )
                    )
                ):
                    unscanned_roots.append(full)
                    continue
                if os.path.islink(full):
                    # os.walk does not descend a directory symlink, so nothing
                    # under it was looked at either.
                    unscanned_roots.append(full)
                    continue
                if not self._is_root and os.path.ismount(full):
                    found_mounts.add(os.path.relpath(full, resolved))
                kept.append(name)
            dirs[:] = kept
            # Prune a PixlStash Views tree. Every file under it is a link to a
            # picture indexed somewhere else already, and os.walk lists a
            # symlinked *file* in ``files`` -- only symlinked directories are
            # skipped by default -- so without this each picture would be
            # indexed a second time under its view path. The feature that wrote
            # these trees has been removed, but its API shipped in v1.11 and any
            # tree it published is still on disk.
            #
            # Remembered like every other unscanned subtree above: pruning
            # alone would turn a marker file appearing over an indexed folder
            # into a silent library deletion, which is a far worse failure than
            # the double indexing this prune exists to prevent.
            if VIEWS_MARKER_NAME in files:
                dirs[:] = []
                unscanned_roots.append(root)
                continue
            for file_name in files:
                if is_hidden_entry(file_name) or file_name.endswith(_thumb_suffix):
                    continue
                full_path = os.path.join(root, file_name)
                if os.path.islink(full_path) and not os.path.exists(full_path):
                    # os.walk sorts entries with is_dir(), which follows links,
                    # so a link whose target is missing lands here even when it
                    # is a folder on an unplugged drive.
                    unscanned_roots.append(full_path)
                if _is_supported_file(full_path):
                    disk_paths.add(full_path)
                    if self._is_root:
                        try:
                            if _last_write(full_path) > settle_before:
                                settling.add(full_path)
                        except OSError as exc:
                            # Gone between listing and stat - the next scan
                            # sees whatever is true then.
                            logger.debug(
                                "Root scan: could not stat %s: %s", full_path, exc
                            )

        # Asked again before anything found by the walk is hashed or recorded.
        if self._folder_refused():
            return {"status": "mount_error", "folder_id": folder_id}

        # An unplugged drive leaves its mount point behind as an ordinary
        # folder, empty or holding a guard file, so nothing under it was
        # really looked at.
        for relative in sorted(recorded_mounts - found_mounts):
            mount = os.path.normpath(os.path.join(resolved, relative))
            if not os.path.ismount(os.path.realpath(mount)):
                unscanned_roots.append(mount)
                logger.warning(
                    "Reference folder %s: %s was a mount point and is not "
                    "mounted now; the records under it are kept rather than "
                    "removed.",
                    self._folder_path,
                    mount,
                )
        if found_mounts - recorded_mounts:
            self._record_mount_points(recorded_mounts | found_mounts)

        # Fetch all picture paths already indexed for this reference folder,
        # including scrapheap (deleted=True) pictures.  Scrapheap pictures must
        # be present in existing_by_path so their file paths are subtracted from
        # `new_paths`; without them, the scan would re-import the same file every
        # time it ran while the picture sat in the scrapheap.
        def fetch_existing(session: Session) -> list[Picture]:
            owner = (
                Picture.reference_folder_id.is_(None)
                if self._is_root
                else Picture.reference_folder_id == folder_id
            )
            return list(session.exec(select(Picture).where(owner)).all())

        existing_pictures: list[Picture] = self._db.run_task(
            fetch_existing, priority=DBPriority.LOW
        )
        # Keyed by the path os.walk produces. For a reference folder that is
        # the stored absolute path as-is; for the root the stored path is
        # relative, so it is resolved here and a row whose path escapes the
        # root is left out - not in disk_paths either, so never "removed".
        existing_by_path: dict[str, Picture] = {}
        for p in existing_pictures:
            if not p.file_path:
                continue
            key = p.file_path
            if self._is_root:
                key = os.path.normpath(os.path.join(resolved, p.file_path))
                if not path_is_within(key, resolved):
                    continue
            existing_by_path[key] = p
        self.changed_paths = self._rehash_changed_files(
            existing_by_path, disk_paths, unscanned_roots
        )

        # Fetch the permanent-deletion ledger.  When a user empties the
        # scrapheap and the reference folder forbids file deletion
        # (allow_delete_file=False), the Picture row is removed but the file
        # stays on disk; a DeletedFileLog row records the path hash so the file
        # is never re-imported.  Match disk paths against the ledger by the same
        # path_sha used by the writer so a still-present file is skipped.
        def fetch_deleted_path_shas(session: Session) -> set[str]:
            rows = session.exec(select(DeletedFileLog.path_sha)).all()
            return {sha for sha in rows if sha}

        deleted_path_shas: set[str] = self._db.run_task(
            fetch_deleted_path_shas, priority=DBPriority.LOW
        )

        # A folder's first scan takes every file: a folder mapping is applied to
        # what that scan indexed, so a file left for later would miss it.
        first_scan = scan_requested and not existing_by_path
        if not self._is_root and not first_scan:
            for path in disk_paths - existing_by_path.keys():
                try:
                    if _last_write(path) > settle_before:
                        settling.add(path)
                except OSError as exc:
                    logger.debug(
                        "Reference folder %s: could not stat %s: %s",
                        self._folder_path,
                        path,
                        exc,
                    )

        # Determine what is new and what has been removed.  A disk path is new
        # only if it is not already indexed.
        candidate_new = disk_paths - set(existing_by_path.keys()) - settling

        # An *explicit* (re-)import overrides the ledger; a routine background
        # sync does not.  The signal is the dedicated ``pending_reimport`` flag,
        # set only by the deliberate folder (re-)add endpoint and cleared by this
        # scan once it completes (see the end of _run_task).  No routine path
        # (sync-toggle, rename, relocate, mount-recovery, watcher, periodic
        # re-scan) ever sets it, so a routine scan can never override the ledger
        # - this closes the edge where an already-emptied folder whose
        # last_scanned was reset would have resurfaced removed-but-kept files.
        # On the explicit path we re-import ledger-listed files that are actually
        # present on disk and clear their ledger entries so restore resurfaces
        # them.  Because every cleared path is drawn from disk_paths,
        # genuinely-gone content (absent on disk, never in disk_paths) is never
        # resurfaced or restored.
        is_explicit_import = pending_reimport
        if is_explicit_import:
            new_paths = set(candidate_new)
            # A settling file is indexed by a later, routine scan, which still
            # honours the ledger, so its entry is cleared now as well.
            override_path_shas = {
                DeletedFileLog.hash_path(self._stored(p))
                for p in candidate_new | settling
            } & deleted_path_shas
        else:
            new_paths = {
                p
                for p in candidate_new
                if DeletedFileLog.hash_path(self._stored(p)) not in deleted_path_shas
            }
            override_path_shas = set()
        removed_paths = set(existing_by_path.keys()) - disk_paths
        # Hidden paths first, and separately from the unscanned subtrees below:
        # `unscanned_roots` records pruned DIRECTORIES, and the file loop skips
        # hidden FILES as well, which nothing above remembers. Same reasoning
        # either way - a path that was never looked for says nothing about
        # whether its file is still there, and "absent from disk_paths" is what
        # this task hard-deletes a row for. A folder indexed before the prune
        # existed keeps its pictures instead of losing them on the next scan.
        hidden_kept = {p for p in removed_paths if has_hidden_component(p, resolved)}
        if hidden_kept:
            logger.info(
                "Reference folder %s: %d indexed pictures lie under a hidden "
                "folder that is no longer scanned, so their records are kept "
                "rather than removed.",
                self._folder_path,
                len(hidden_kept),
            )
            removed_paths -= hidden_kept
        # Same again for a file this walk would never list: an import path that
        # accepts more formats than the scan (GIF and TIFF did, until #1349)
        # leaves rows whose files are on disk but absent from disk_paths.
        # An unsupported extension is only evidence that this walk would not
        # list the file.  It does not mean the file still exists: retain a
        # legacy row only after confirming its path is still on disk.
        unlisted_kept = {
            p for p in removed_paths if not _is_supported_file(p) and os.path.exists(p)
        }
        if unlisted_kept:
            logger.info(
                "Reference folder %s: %d indexed pictures have a file type this "
                "scan does not list, so their records are kept rather than "
                "removed.",
                self._folder_path,
                len(unlisted_kept),
            )
            removed_paths -= unlisted_kept
        if removed_paths and unscanned_roots:
            # A path under a subtree this walk did not enter was not looked
            # for, so its absence from disk_paths says nothing about whether
            # the file is there. Deleting its row would be acting on a question
            # never asked.
            skipped = {
                path
                for path in removed_paths
                if any(path_is_within(path, skip_root) for skip_root in unscanned_roots)
            }
            if skipped:
                logger.info(
                    "Reference folder %s: %d indexed picture(s) lie under a "
                    "subtree this scan did not enter, so their records are kept "
                    "rather than removed.",
                    self._folder_path,
                    len(skipped),
                )
                removed_paths -= skipped
        if removed_paths and not disk_paths:
            # Nothing at all was found where a whole library is indexed. An
            # empty directory is exactly what an unmounted drive looks like -
            # Vault.__init__ creates the mount point, so the path exists and is
            # readable - and "the owner deleted every single file" is the far
            # less likely reading. Keep the rows; a mounted drive brings them
            # back for free, and there is no coming back from the alternative.
            logger.warning(
                "Reference folder %s: no files at all were found while %d "
                "picture(s) are indexed there. Treating this as an unmounted or "
                "unreadable location, not as a deletion, and keeping the records.",
                self._folder_path,
                len(removed_paths),
            )
            removed_paths = set()

        # --- Override the ledger on an explicit re-import ---
        # Clear the permanent-deletion ledger rows for the re-imported paths so a
        # subsequent restore no longer treats them as deleted.  Safe by
        # construction: every path_sha here belongs to a file found on disk in
        # this scan, so the content is present - clearing cannot resurrect gone
        # content.
        if override_path_shas:

            def clear_ledger(session: Session, shas: list[str]) -> int:
                result = session.exec(
                    delete(DeletedFileLog).where(DeletedFileLog.path_sha.in_(shas))
                )
                session.commit()
                return int(result.rowcount or 0)

            cleared = self._db.run_task(
                clear_ledger, sorted(override_path_shas), priority=DBPriority.LOW
            )
            logger.info(
                "Reference folder %s: explicit re-import cleared %d permanent-"
                "deletion ledger entries for files present on disk.",
                self._folder_path,
                cleared,
            )

        # --- Bring back vanished pictures whose files have returned ---
        # A sweep moves a picture whose file vanished into the Scrapheap. Once
        # a file is back at its path the scan knows the path and imports
        # nothing. Without this the picture would stay binned until retention
        # empties it and removes the file the owner put back.
        returned_picture_ids, replaced_paths = self._settle_returned_paths(
            existing_by_path, disk_paths
        )
        # Before move pairing: a file renamed onto a replaced path is a move of
        # its own picture, which pairing only sees once the path is new.
        new_paths |= replaced_paths

        # --- Follow moved files before anything is deleted ---
        # A file moved inside the folder is one path in ``removed_paths`` and
        # another in ``new_paths``, same bytes.  Handled in that order it is a
        # delete plus a re-add: the row goes and with it everything keyed to the
        # picture id (tags, smart score, faces, likeness pairs, project/set
        # membership, stack membership, review state).  The pixels survive and
        # everything PixlStash added does not, so the only safe way to use a
        # reference folder was to never reorganize it.  Both halves are already
        # in this same pass, so match them and move the row instead.
        #
        # Runs before the removal block by necessity: the delete is what
        # destroys the row being rescued.
        moved_paths = self._match_moved_paths(
            existing_by_path, new_paths, removed_paths
        )
        # What this scan has done so far. One that stops part-way reports it too:
        # it is in the library by then, and nothing else announces it.
        moved_picture_ids: list[int] = []
        # The moves this scan attributes to the OWNER, i.e. everything the move
        # journal did not claim. v1.11 Phase 5 reconciles these into assignment
        # changes; Phase 4b's job is only to make sure PixlStash's own writes
        # are never in the list.
        external_moved_picture_ids: list[int] = []
        # Moves whose source a sweep had put in the Scrapheap: the file is back.
        moved_back_picture_ids: list[int] = []
        removed_ids: list[int] = []
        imported_picture_ids: list[int] = []
        caption_updated_picture_ids: list[int] = []
        description_updated_picture_ids: list[int] = []

        def report(status: str) -> dict:
            return {
                "status": status,
                "folder_id": folder_id,
                "new_count": len(imported_picture_ids),
                # What was actually moved to the Scrapheap, not what merely
                # vanished from the listing: a repaired or deferred row is neither.
                "removed_count": len(removed_ids),
                "scrapheaped_picture_ids": removed_ids,
                # Vanished pictures whose files are back, taken out of the
                # Scrapheap where they waited, at the same path or followed to a
                # new one.
                "returned_picture_ids": returned_picture_ids + moved_back_picture_ids,
                "caption_updated_count": len(caption_updated_picture_ids),
                "caption_updated_picture_ids": caption_updated_picture_ids,
                # The subset whose description was read in, for descriptions_changed.
                "description_updated_picture_ids": description_updated_picture_ids,
                "imported_picture_ids": imported_picture_ids,
                "moved_picture_ids": moved_picture_ids,
                "external_moved_picture_ids": external_moved_picture_ids,
                # v1.11 Phase 5: which of those were actually queued for
                # reconciliation review - empty whenever this root has no layout,
                # even though external_moved_picture_ids is not.
                "external_moves_queued_for_review": (
                    external_moved_picture_ids if self._layout is not None else []
                ),
            }

        if moved_paths:
            # The thumbnail is stored under sha256(file_path), so the bitmap
            # follows the file rather than being abandoned at the old name.
            # Carrying it beats blanking the dimensions and letting
            # MissingThumbnailFinder regenerate: nothing is re-rendered, no
            # unreachable file is left behind in .ref_thumbs (the only cleanup
            # that exists derives its paths from each row's *current*
            # file_path, so an orphan there is permanent), and the row never
            # becomes NULL-width, which is what an in-flight
            # ThumbnailGenerationTask would otherwise be free to overwrite.
            # The renders cached beside each old path go, except a file there
            # that is a picture: one this pass moves there or imports, one a
            # row names, or one holding an indexed picture's bytes. That last is
            # an owner's rename this pass could not follow, whose row the
            # removal below deletes and whose file is never imported. Read off
            # the writer, since it hashes what sits at those names.
            landing = (
                *moved_paths.values(),
                *(path for path in new_paths if not is_cached_render(path)),
            )
            pictures = (
                self._db.run_immediate_read_task(
                    pictures_at_renders,
                    self._db.image_root,
                    [self._stored(path) for path in moved_paths],
                    [self._stored(path) for path in landing],
                )
                if self._is_root
                else set()
            )
            carried_thumbnails = {
                old: self._carry_thumbnail(
                    self._stored(old),
                    self._stored(new),
                    lambda stored: stored.casefold() in pictures,
                )
                for old, new in moved_paths.items()
            }

            def apply_moves(
                session: Session, pairs: list[tuple[int, str, bool, str]]
            ) -> list[int]:
                # Which of these moves did PixlStash make itself? The layout
                # engine (v1.11 Phase 4b) journals every file it moves, and a
                # move that is ours is NOT the owner reorganising their library:
                # reading it as intent is what makes our write come back as a
                # change, unfile the picture, and start the two flipping each
                # other for ever over real files. Claimed here, at the one place
                # that has both paths and a session.
                ours = claim_own_moves(
                    session,
                    [
                        (self._stored(old_path), self._stored(new_path))
                        for _, new_path, _, old_path in pairs
                    ],
                )
                # The journal's only other reader is ``LayoutMoveTask``, which
                # runs only when a picture is due a check - so in a library
                # where the owner only ever renames things, nothing would ever
                # prune the rows a rename writes. This scan runs on its own
                # schedule and is the journal's other consumer, so it is where
                # the retention window is actually enforced.
                prune_move_journal(session)
                external: list[int] = []
                external_moves: list[tuple[int, str, str]] = []
                moved_back: list[int] = []
                back_stacks: set[int] = set()
                for pic_id, new_path, thumbnail_carried, old_path in pairs:
                    pic = session.get(Picture, pic_id)
                    if pic is None:
                        # The row went between the scan's read and this write -
                        # the purge sweep is the likely author.  The pair has
                        # already been taken out of removed_paths and new_paths,
                        # so the file is now neither moved nor imported until the
                        # next scan; say so rather than losing it silently.
                        logger.warning(
                            "Reference folder %s: picture %d vanished before its "
                            "move to %s could be applied; the file will be "
                            "re-imported on the next scan.",
                            self._folder_path,
                            pic_id,
                            new_path,
                        )
                        continue
                    if is_vanished(pic):
                        # Moved to the Scrapheap when its file vanished; the
                        # file is back under this new name.
                        take_out_of_scrapheap(pic)
                        moved_back.append(pic_id)
                        if pic.stack_id is not None:
                            back_stacks.add(pic.stack_id)
                    pic.file_path = self._stored(new_path)
                    # The explicit move route (routes/reference_folders.py) sets
                    # this from the destination basename, and _build_picture
                    # initialises it from the path.  Leaving it alone would make
                    # a renamed file download under its old name.
                    pic.original_file_name = os.path.basename(new_path)
                    if not thumbnail_carried:
                        # No bitmap to carry, so point the sweep at it instead of
                        # at a thumbnail that is not there.
                        pic.thumbnail_width = None
                        pic.thumbnail_height = None
                    session.add(pic)
                    stored_pair = (self._stored(old_path), self._stored(new_path))
                    if stored_pair not in ours:
                        external.append(pic_id)
                        external_moves.append((pic_id, *stored_pair))
                if external_moves and self._layout is not None:
                    # Only a laid-out root has a vocabulary this move could
                    # contradict (v1.11 Phase 5); see
                    # move_reconciliation_service.record_pending_reviews.
                    record_pending_reviews(session, external_moves)
                for stack_id in back_stacks:
                    normalize_stack_positions(session, stack_id)
                session.commit()
                return external, moved_back

            move_pairs = sorted(
                (
                    existing_by_path[old].id,
                    new,
                    carried_thumbnails.get(old, False),
                    old,
                )
                for old, new in moved_paths.items()
                if existing_by_path[old].id is not None
            )
            external_moved_picture_ids, moved_back_picture_ids = self._db.run_task(
                apply_moves, move_pairs, priority=DBPriority.LOW
            ) or ([], [])
            # A followed move changes file_path (and with it the thumbnail URL
            # and the download name) on a row an open grid may already be
            # showing, and nothing else in this task reports it: without this the
            # grid keeps the old state until the next full reload.
            moved_picture_ids = [pic_id for pic_id, _, _, _ in move_pairs]
            logger.info(
                "Reference folder %s: followed %d moved file(s), %d of them "
                "moved by PixlStash itself.",
                self._folder_path,
                len(moved_paths),
                len(moved_paths) - len(external_moved_picture_ids),
            )
            # A moved file is neither removed nor new.  ``existing_by_path`` is
            # re-keyed as well as narrowed, because the sidecar pass below walks
            # it by path and would otherwise reconcile at the old location.
            for old_path, new_path in moved_paths.items():
                picture = existing_by_path.pop(old_path)
                picture.file_path = new_path
                existing_by_path[new_path] = picture
            removed_paths -= moved_paths.keys()
            new_paths -= set(moved_paths.values())

        # --- Handle removed files ---
        if removed_paths:
            # A picture already in the Scrapheap is left to its retention. This
            # scan moves a vanished picture there, and deleting it on the next
            # scan would lose what keeping it was for.
            candidates = [
                existing_by_path[p]
                for p in removed_paths
                if existing_by_path[p].id is not None
                and not existing_by_path[p].deleted
            ]
            # Consult the move journal before deleting anything, with the same
            # reader the purge sweep uses so the two cannot disagree about
            # whose move a vanished path was. A row the layout engine moved but
            # had not finished repointing is repaired here; a move still in
            # flight defers to a later scan. Without this, a root scan landing
            # inside LayoutMoveTask's rename-then-repoint window hard-deletes
            # exactly the rows the engine is about to repoint, whenever hash
            # pairing refused to call it a move.
            repairs, deferred, still_missing = MissingFilePurgeTask(
                database=self._db, pictures=[]
            )._separate_our_own_moves(candidates)
            if repairs:
                repaired = self._db.run_task(
                    MissingFilePurgeTask._repair_moved_pictures,
                    repairs,
                    self._db.image_root,
                    self._path_mapper,
                    priority=DBPriority.LOW,
                )
                # The file is at the repointed path, so it is that row's file
                # and not a new import.
                new_paths -= {self._on_disk(path) for _, path, _ in repairs}
                logger.info(
                    "Reference folder %s: repointed %d picture(s) PixlStash "
                    "itself had moved rather than deleting them.",
                    self._folder_path,
                    repaired,
                )
            if deferred:
                logger.info(
                    "Reference folder %s: %d vanished picture(s) have a move "
                    "PixlStash recorded and has not finished; keeping their "
                    "records until it settles.",
                    self._folder_path,
                    deferred,
                )
            if still_missing and settling:
                # After move matching and after the journal, so a rename is
                # still followed and our own move is still repaired: what is
                # deferred is only the delete. A file copied across
                # filesystems inside the folder is a removal plus a young file,
                # and deleting the row now would lose the pairing the next scan
                # makes once the copy has settled.
                logger.info(
                    "Reference folder %s: %d indexed path(s) vanished while %d "
                    "file(s) are still settling; keeping their records until "
                    "the next scan.",
                    self._folder_path,
                    len(still_missing),
                    len(settling),
                )
                still_missing = []
            # Each id carries the stored path the removal was decided on. The
            # removal rests on the file being absent from a folder that could
            # be read, and either can change after the walk: a file put back
            # at the same path leaves the row unchanged, and a share that
            # listed a folder short and then dropped makes every file in it
            # read as deleted. Both are looked at again just before the write
            # is queued. Here rather than inside the write: a stat on a hung
            # share would hold up every write.
            mounts = tuple(
                real_path(os.path.join(resolved, relative))
                for relative in recorded_mounts | found_mounts
            )
            removals: list[tuple[int, str]] = []
            unplugged = 0
            # A path that is gone, link included, is judged by its folder
            # alone, so each folder is asked about once: on a share every ask
            # lists the folder over the network. The ask comes after the last
            # look in its folder, since a share that drops after the answer
            # makes every later look in it find nothing.
            vanished_by_folder: dict[str, list[tuple[Picture, str]]] = {}
            for pic in still_missing:
                on_disk = self._on_disk(pic.file_path)
                # lexists, because the walk lists symlinked files, dangling
                # ones included.
                if os.path.lexists(on_disk):
                    logger.info(
                        "Reference folder %s: not deleting picture %d - its "
                        "file is back at %s.",
                        self._folder_path,
                        pic.id,
                        pic.file_path,
                    )
                    continue
                vanished_by_folder.setdefault(os.path.dirname(on_disk), []).append(
                    (pic, on_disk)
                )
            for vanished in vanished_by_folder.values():
                _, on_disk = vanished[-1]
                if file_location_is_unreachable(on_disk, (resolved,), mounts):
                    unplugged += len(vanished)
                    continue
                # A share that came back after the looks above has its files.
                removals.extend(
                    (pic.id, pic.file_path)
                    for pic, on_disk in vanished
                    if not os.path.lexists(on_disk)
                )
            if unplugged:
                logger.warning(
                    "Reference folder %s: %d vanished picture(s) became "
                    "unreachable after the scan listed the folder; keeping "
                    "their records.",
                    self._folder_path,
                    unplugged,
                )

            def scrapheap_removed(
                session: Session, decisions: list[tuple[int, str]]
            ) -> list[int]:
                # Into the Scrapheap, not deleted: a file the owner moved out of
                # the library in a file manager looks exactly like a deleted
                # one, and deleting the row took its tags, score and sets with
                # it. Only a row still at the path the scan read is moved; the
                # next scan judges the rest.
                return scrapheap_vanished_pictures_in_session(
                    session, decisions, f"Reference folder {self._folder_path}"
                )

            # Asked again: in a folder replaced by a link during this scan, no
            # file is where its record says, and nothing was deleted.
            if removals and self._folder_refused():
                return report("mount_error")

            if removals:
                # The thumbnail and renders stay: the Scrapheap shows the
                # thumbnail, and emptying it removes both.
                removed_ids = self._db.run_task(
                    scrapheap_removed, removals, priority=DBPriority.LOW
                )
                if self._revoke_removed is not None and removed_ids:
                    self._revoke_removed("picture", removed_ids)
                # A hold judged the file unreadable; the picture is binned
                # now, and a file that comes back is judged afresh.
                for picture_id in removed_ids:
                    self._db.unprocessable_images.discard(picture_id)
                logger.info(
                    "Reference folder %s: moved %d picture(s) whose files are "
                    "gone to the Scrapheap.",
                    self._folder_path,
                    len(removed_ids),
                )

        # --- Handle new files ---
        if self._is_root:
            # The picture route caches its renders beside the pictures. They are
            # listed above so that a picture renamed to one is followed as a
            # move, and are never imported as pictures of their own.
            new_paths = {p for p in new_paths if not is_cached_render(p)}
        if new_paths:
            pending_paths = sorted(new_paths)
            for i in range(0, len(pending_paths), _BUILD_CHUNK_SIZE):
                chunk_paths = pending_paths[i : i + _BUILD_CHUNK_SIZE]
                chunk_pictures = self._build_picture_chunk(chunk_paths, folder_id)
                if not chunk_pictures:
                    continue
                imported_picture_ids.extend(self._insert_pictures(chunk_pictures))

        if imported_picture_ids:
            logger.info(
                "Reference folder %s: indexed %d new pictures.",
                self._folder_path,
                len(imported_picture_ids),
            )

        # Asked again: hashing and importing take long, and the captions of a
        # folder replaced meanwhile are not this folder's.
        if self._folder_refused():
            return report("mount_error")

        # --- Handle sidecar changes (and exports) for existing pictures ---
        # For each picture we reconcile the tags sidecar and the description
        # sidecar independently in both directions:
        #   read  - an external file that appeared or changed is imported (cheap
        #           os.stat() gate so content is only read when mtime differs);
        #   write - when the folder syncs that type and a picture with content
        #           has no sidecar yet, the file is created on disk (export).
        # An empty sidecar is never created.
        # A caption read in before files that are not UTF-8 were decoded
        # properly still holds U+FFFD; its characters are restored from the
        # file (`_restore_misread_captions`).
        tags_by_pic: dict[int, list[str]] = {}
        if sync_tags or not self._is_root:
            tags_by_pic = self._fetch_folder_tags(folder_id, misread_only=not sync_tags)

        caption_updates: list[dict] = []
        # The root reconciles an already-indexed picture only once the owner
        # turned sync on: with it off, a stray .txt that appears beside a
        # managed picture is not a caption, and reading it as one would retag
        # the picture. The same holds for a picture's FIRST indexing under the
        # root (`_build_picture` reads by `CaptionReadPlan`); a reference
        # folder reads the sidecars beside a new picture either way.
        sidecar_candidates = (
            ()
            if self._is_root and not (sync_tags or sync_descriptions)
            else existing_by_path.items()
        )
        for file_path, pic in sidecar_candidates:
            if file_path in removed_paths or pic.deleted:
                # Don't touch sidecar data for removed/scrapheap pictures.
                continue
            update: dict = {"pic_id": pic.id}
            self._reconcile_sidecar(
                update,
                file_path,
                SIDECAR_TYPE_TAGS,
                self._tags_suffix,
                stored_path=pic.tags_file,
                stored_mtime=pic.tags_file_mtime,
                sync=sync_tags,
                export_content=", ".join(tags_by_pic.get(pic.id, [])),
            )
            self._reconcile_sidecar(
                update,
                file_path,
                SIDECAR_TYPE_DESCRIPTION,
                self._description_suffix,
                stored_path=pic.description_file,
                stored_mtime=pic.description_file_mtime,
                sync=sync_descriptions,
                export_content=description_caption_content(pic.description),
            )
            self._restore_misread_captions(
                update,
                file_path,
                pic,
                tags_by_pic.get(pic.id, []),
                sync_tags=sync_tags,
                sync_descriptions=sync_descriptions,
            )
            if len(update) > 1:
                # What this read was made against, for the apply to compare.
                # With sync off a changed tags file replaces the tags, edits
                # made in PixlStash included, so only a synced folder's tags
                # are compared. A restored caption was built from the picture's
                # own, so it always is.
                update["read"] = (
                    pic.tags_file,
                    pic.tags_file_mtime,
                    pic.description_file,
                    pic.description_file_mtime,
                )
                restored = update.get("restored", ())
                if "new_tags" in update and (
                    sync_tags or SIDECAR_TYPE_TAGS in restored
                ):
                    update["read_tags"] = sorted(tags_by_pic.get(pic.id, []))
                if SIDECAR_TYPE_DESCRIPTION in restored:
                    update["read_description"] = pic.description
                caption_updates.append(update)

        # In a folder replaced during the loop above, each caption file looks
        # deleted, and forgetting it would read it in again over later edits.
        # The files the loop wrote are recorded for the same reason.
        refused = bool(caption_updates) and self._folder_refused()
        if refused:
            caption_updates = [
                {"pic_id": u["pic_id"], "read": u["read"], **u["written"]}
                for u in caption_updates
                if "written" in u
            ]
        if caption_updates:

            def apply_caption_updates(
                session: Session,
                updates: list[dict],
            ) -> list[int]:
                # A sidecar re-sync writes confirmed tags/description onto EXISTING
                # pictures; a picture frozen by a locked set is read-only, so skip
                # it (background task - skip-and-log rather than raising 423).
                locked = locked_picture_ids(session, [u["pic_id"] for u in updates])
                if locked:
                    logger.info(
                        "Reference-folder sync: skipping %d locked picture(s) %s",
                        len(locked),
                        sorted(locked),
                    )
                # Another scan, a write-back or a tag edit may have changed a
                # picture since this scan read it; applying the read would undo
                # that. The next scan reads such a picture again.
                changed = {
                    u["pic_id"]
                    for u in updates
                    if u["pic_id"] not in locked and _changed_since_read(session, u)
                }
                if changed:
                    logger.info(
                        "Reference-folder sync: leaving %d picture(s) changed "
                        "since this scan read them for the next scan %s",
                        len(changed),
                        sorted(changed),
                    )
                skipped = locked | changed
                # A Tag row feeds the scorer's anomaly penalty and a cached
                # smart score is never recomputed on its own, so a sidecar
                # edit is wrapped like every other tag mutation.
                retagged = [
                    u["pic_id"]
                    for u in updates
                    if "new_tags" in u and u["pic_id"] not in skipped
                ]
                applied: list[int] = []
                with invalidate_on_anomaly_change(
                    session, retagged, context="sidecar tag sync"
                ):
                    for u in updates:
                        if u["pic_id"] in skipped:
                            continue
                        pic_db = session.get(Picture, u["pic_id"])
                        if pic_db is None:
                            continue
                        if "tags_file" in u:
                            pic_db.tags_file = u["tags_file"]
                            pic_db.tags_file_mtime = u["tags_file_mtime"]
                        if "description_file" in u:
                            pic_db.description_file = u["description_file"]
                            pic_db.description_file_mtime = u["description_file_mtime"]
                        if "new_description" in u:
                            # Presence, not truthiness: the key is set only after
                            # a successful read, and "" there is the owner
                            # having emptied a sidecar this picture tracks.
                            pic_db.description = u["new_description"]
                        session.add(pic_db)
                        if "new_tags" in u:
                            # Replace tags - an empty list means all tags were
                            # removed. A caption file the picture never tracked
                            # only adds: with the library's tags switch off, the
                            # root indexes a picture without recording the file
                            # beside it, and the tagger and the owner tag it.
                            # Switching tags on later must not swap those tags
                            # for the file's.
                            replace_tags_from_caption_file(
                                session,
                                u["pic_id"],
                                u["new_tags"],
                                keep_own=bool(u.get("merge_tags")),
                            )
                        self._write_restored_captions(pic_db, u)
                        applied.append(u["pic_id"])
                    session.flush()
                session.commit()
                self._db.tag_resets.mark_reset(retagged)
                return applied

            caption_updated_picture_ids = self._db.run_task(
                apply_caption_updates, caption_updates, priority=DBPriority.LOW
            )
            applied = set(caption_updated_picture_ids)
            description_updated_picture_ids = [
                u["pic_id"]
                for u in caption_updates
                if "new_description" in u and u["pic_id"] in applied
            ]
            logger.info(
                "Reference folder %s: reconciled sidecar data for %d existing pictures.",
                self._folder_path,
                len(caption_updated_picture_ids),
            )

        if refused:
            return report("mount_error")

        # Clear the one-shot explicit-re-import flag now that a scan has
        # consumed it (same transaction as the status update). A mount_error
        # exit above does NOT clear it, so the explicit intent survives until a
        # real scan runs.
        self._set_status(
            ReferenceFolderStatus.ACTIVE,
            update_last_scanned=True,
            clear_pending_reimport=is_explicit_import,
        )
        return report("active")

    def _settle_returned_paths(
        self, existing_by_path: dict[str, Picture], disk_paths: set[str]
    ) -> tuple[list[int], set[str]]:
        """Restore vanished pictures whose files are back; free replaced paths.

        A vanished picture (``is_vanished``) whose path holds a file again is
        restored when the file has its bytes, by the same ``(pixel_sha,
        size_bytes)`` key a followed move uses, or when the row has no hash to
        compare. A different file there is not the picture's: the row is
        deleted, its share links ended and its cached renders removed, so the
        new file is imported in this pass instead of hiding behind the binned
        row.

        Returns:
            ``(restored_ids, replaced_paths)``: the pictures taken out of the
            Scrapheap, and the on-disk paths now free to import.
        """
        same: list[tuple[int, str]] = []
        different: list[tuple[int, str, str]] = []
        for path, picture in existing_by_path.items():
            if path not in disk_paths or picture.id is None:
                continue
            if not is_vanished(picture):
                continue
            try:
                key = (
                    ImageUtils.calculate_hash_from_file_path(path),
                    os.path.getsize(path),
                )
            except OSError as exc:
                logger.warning(
                    "Reference folder %s: could not read %s, back at the path of "
                    "picture %d in the Scrapheap (%s); leaving it there until the "
                    "next scan.",
                    self._folder_path,
                    path,
                    picture.id,
                    exc,
                )
                continue
            # A row never hashed, or with no size, cannot be told apart from
            # its own file come back. Restore it: deleting it loses its
            # curation, and leaving it binned hides the file behind the row.
            if not picture.pixel_sha or (
                key[0] == picture.pixel_sha and picture.size_bytes in (None, key[1])
            ):
                same.append((picture.id, picture.file_path))
            else:
                different.append((picture.id, picture.file_path, path))

        # Asked again: in a folder replaced by a link meanwhile, the files just
        # read are not the ones its records name.
        if (same or different) and self._folder_refused():
            return [], set()

        who = f"Reference folder {self._folder_path}"
        restored: list[int] = []
        if same:
            restored = self._db.run_task(
                restore_returned_pictures_in_session,
                same,
                who,
                priority=DBPriority.LOW,
            )
        replaced: set[str] = set()
        if different:
            decisions = [(pic_id, stored) for pic_id, stored, _ in different]
            # A file at a render's name may be a picture and stays, as for a
            # removal. Read before the rows go.
            pictures = (
                self._db.run_immediate_read_task(
                    pictures_at_renders,
                    self._db.image_root,
                    [stored for _, stored in decisions],
                )
                if self._is_root
                else set()
            )
            deleted = set(
                self._db.run_task(
                    forget_replaced_vanished_pictures_in_session,
                    decisions,
                    who,
                    priority=DBPriority.LOW,
                )
            )
            # A link can be minted for a picture in the Scrapheap, and the new
            # file imported below may take the freed id.
            if self._revoke_removed is not None and deleted:
                self._revoke_removed("picture", sorted(deleted))
            for pic_id, stored, path in different:
                if pic_id not in deleted:
                    continue
                # A render or thumbnail left at the path would be served for
                # the new file.
                ImageUtils.remove_thumbnail(
                    self._db.image_root,
                    stored,
                    lambda name: name.casefold() in pictures,
                    sibling=False,
                )
                replaced.add(path)
        return restored, replaced

    def _on_disk(self, stored: str) -> str:
        """The walked path for a stored ``Picture.file_path``, inverse of :meth:`_stored`."""
        if not self._is_root:
            return stored
        return os.path.normpath(os.path.join(self._resolved_path, stored))

    def _stored(self, path: str) -> str:
        """The value ``Picture.file_path`` holds for an on-disk *path*.

        Absolute for a reference folder, root-relative with ``/`` for the
        library root - the two conventions ``ImageUtils.get_thumbnail_path``
        and ``layout_move_service.stored_form`` already read.
        """
        if not self._is_root:
            return path
        return os.path.relpath(path, self._resolved_path).replace(os.sep, "/")

    def _fetch_folder_tags(
        self, folder_id: int, *, misread_only: bool = False
    ) -> dict[int, list[str]]:
        """Return ``{picture_id: [tag, ...]}`` for this folder's pictures.

        Tells the export step what to write into newly-created sidecars, and
        `_restore_misread_captions` what a picture's tags are; with
        *misread_only*, only pictures with a tag holding U+FFFD are read.
        Sentinel/placeholder tags are excluded.  A single join avoids the
        SQLite bound-variable limit.
        """

        def fetch(session: Session) -> dict[int, list[str]]:
            owner = (
                Picture.reference_folder_id.is_(None)
                if folder_id is None
                else Picture.reference_folder_id == folder_id
            )
            query = (
                select(Tag.picture_id, Tag.tag)
                .join(Picture, Tag.picture_id == Picture.id)
                .where(owner)
            )
            if misread_only:
                query = query.where(
                    Picture.id.in_(
                        select(Tag.picture_id).where(
                            Tag.tag.contains(REPLACEMENT_CHARACTER)
                        )
                    )
                )
            rows = session.exec(query).all()
            out: dict[int, list[str]] = {}
            for pic_id, tag in rows:
                if tag and not is_tag_sentinel(tag):
                    out.setdefault(pic_id, []).append(tag)
            return out

        return self._db.run_task(fetch, priority=DBPriority.LOW)

    def _reconcile_sidecar(
        self,
        update: dict,
        file_path: str,
        sidecar_type: str,
        suffix: str | None,
        *,
        stored_path: str | None,
        stored_mtime: float | None,
        sync: bool,
        export_content: str,
    ) -> None:
        """Reconcile one sidecar type for one picture, mutating *update* in place.

        Read direction: when the file exists and its (path, mtime) differs from
        what was last recorded, queue an import of its content.  Write direction:
        when *sync* is on, the file is missing, and *export_content* is non-empty,
        create the file on disk now and record its new path/mtime.  A vanished
        file only clears the stored reference (the database data is kept).

        The picture's *recorded* file wins while it exists: the configured
        suffix names the files this scan creates, not the ones the owner
        already had. The root reconciles per kind, not per folder: with
        descriptions on and tags off, a prompt ``.txt`` beside a managed
        picture is not the tag set. A file that will not open is left for the
        next pass rather than imported as empty, and an empty file other than
        the one the picture tracks is nothing to import, not a cleared caption.
        """
        if self._is_root and not sync:
            return
        is_tags = sidecar_type == SIDECAR_TYPE_TAGS
        path_key = "tags_file" if is_tags else "description_file"
        mtime_key = "tags_file_mtime" if is_tags else "description_file_mtime"

        current_path = recorded_sidecar(
            file_path, stored_path
        ) or resolve_typed_sidecar(
            file_path, sidecar_type, suffix, self._bound, resolved=True
        )
        if current_path is not None:
            current_mtime = get_sidecar_mtime(current_path)
            if current_path != stored_path or current_mtime != stored_mtime:
                raw = read_caption_text(current_path, self._bound, resolved=True)
                if raw is None:
                    return
                content = raw.strip()
                # An empty file is a clear only when it is the one the picture
                # tracks: another one, found because that file is gone, was
                # never read in.
                if not content and current_path != stored_path:
                    return
                update[path_key] = current_path
                update[mtime_key] = current_mtime
                if is_tags:
                    update["new_tags"] = parse_caption_tags(raw)
                    if self._is_root and stored_path is None:
                        # A root picture indexed while tags were off never
                        # tracked the file already beside it: switching tags
                        # on adds its tags to the picture's own rather than
                        # replacing them. A reference folder reads on first
                        # indexing, so a new file there is a reset (#1361).
                        update["merge_tags"] = True
                else:
                    # Empty only when the picture tracks this file: an emptied
                    # one is a cleared description, not NULL ("caption it
                    # again"), and PixlStash writes one for a clear.
                    update["new_description"] = content
            return

        # No sidecar on disk. Drop a stale stored reference (keep the DB data).
        if stored_path is not None:
            update[path_key] = None
            update[mtime_key] = None

        # Export: create the file from the database when there is content to write.
        if sync and export_content:
            target = writeback_path(file_path, sidecar_type, suffix, None)
            if target is None:
                return
            new_mtime = self._write_sidecar(target, export_content)
            if new_mtime is not None:
                written = {path_key: target, mtime_key: new_mtime}
                update.update(written)
                # Also apart from what was read, for a scan that stops here.
                update.setdefault("written", {}).update(written)

    def _restore_misread_captions(
        self,
        update: dict,
        file_path: str,
        pic: Picture,
        tags: list[str],
        *,
        sync_tags: bool,
        sync_descriptions: bool,
    ) -> None:
        """Queue back the characters an earlier read of a sidecar lost.

        Only for a recorded file `_reconcile_sidecar` had nothing to do for:
        one that changed is read in whole instead. A caption the owner edited
        while it was damaged was kept out of its file (`write_sidecar`), so a
        synced one is queued to be written once it is applied.
        """
        for sidecar_type, stored_path, content, sync, restore, new_key in (
            (
                SIDECAR_TYPE_TAGS,
                pic.tags_file,
                tags,
                sync_tags,
                restore_misread_tags,
                "new_tags",
            ),
            (
                SIDECAR_TYPE_DESCRIPTION,
                pic.description_file,
                pic.description or "",
                sync_descriptions,
                restore_misread_description,
                "new_description",
            ),
        ):
            if f"{sidecar_type}_file" in update or (self._is_root and not sync):
                continue
            recorded = recorded_sidecar(file_path, stored_path)
            if recorded is None:
                continue
            restored = restore(content, recorded, self._bound, resolved=True)
            if restored is None:
                continue
            update[new_key], edited = restored
            update["file_path"] = file_path
            update.setdefault("restored", {})[sidecar_type] = edited and sync

    def _write_restored_captions(self, pic_db: Picture, update: dict) -> None:
        """Write the captions `_restore_misread_captions` queued for *pic_db*.

        Run with the restored captions set on *pic_db*, in the task that saves
        them, so no edit can land between the two.
        """
        for sidecar_type, write_back in update.get("restored", {}).items():
            logger.info(
                "Picture %s: restored characters of its %s from %s",
                pic_db.id,
                sidecar_type,
                getattr(pic_db, f"{sidecar_type}_file"),
            )
            if not write_back:
                continue
            if sidecar_type == SIDECAR_TYPE_TAGS:
                content, suffix = ", ".join(update["new_tags"]), self._tags_suffix
            else:
                content, suffix = update["new_description"], self._description_suffix
            path_key = f"{sidecar_type}_file"
            target = writeback_target(
                update["file_path"],
                sidecar_type,
                suffix,
                getattr(pic_db, path_key),
                getattr(pic_db, f"{path_key}_mtime"),
                bool(content),
            )
            if target is None:
                continue
            new_mtime = self._write_sidecar(target, content)
            if new_mtime is not None:
                setattr(pic_db, path_key, target)
                setattr(pic_db, f"{path_key}_mtime", new_mtime)

    def _write_sidecar(self, target: str, content: str) -> float | None:
        """Write one caption file, inside the place the scan was judged by.

        The library's own folder is not bounded: a folder below it may be a
        link the owner made, and its pictures' captions are written there.
        """
        return write_sidecar(target, content, self._bound, resolved=not self._is_root)

    def _carry_thumbnail(
        self,
        old_path: str,
        new_path: str,
        is_picture: Callable[[str], bool] | None = None,
    ) -> bool:
        """Move a followed picture's thumbnail bitmap to its new path-derived name.

        Thumbnails live at ``sha256(file_path)`` under
        ``image_root/.pixlstash-thumbnails`` (``ImageUtils.get_thumbnail_path``),
        so a followed move renames the bitmap rather than re-rendering it, and
        its derived files (a video's storyboard) with it.
        Nothing sweeps that directory by anything but a row's current
        ``file_path``, so a bitmap left at the old name would never be reachable
        and never be collected.

        Returns:
            ``True`` when the new path now has the bitmap, so the caller can keep
            the stored dimensions.  ``False`` when there was nothing to carry or
            the rename failed, in which case the caller blanks the dimensions and
            ``MissingThumbnailFinder`` renders a fresh one.
        """
        return ImageUtils.carry_thumbnail(
            self._db.image_root, old_path, new_path, is_picture
        )

    def _rehash_changed_files(
        self,
        existing_by_path: dict[str, Picture],
        disk_paths: set[str],
        unscanned_roots: list[str],
    ) -> frozenset[str]:
        """Store the current ``pixel_sha`` and ``size_bytes`` of the indexed
        files the watcher reported as changed, and return the ones it could not
        read or that lie under a subtree this scan did not enter, for the
        folder's next scan.

        A rename is paired with its row by those two columns
        (:meth:`_match_moved_paths`), so a file saved over after it was indexed
        would match nothing at its next rename, and its row would be deleted.
        Each reported file is hashed again, size changed or not: the hash
        reads at most 128 KiB of a file. An edit made while nothing was
        watching is not reported, and is not seen here.

        A picture in the scrapheap keeps the hash it was binned with: Delete
        forever removes a reference-folder file only while its content still
        matches that hash, so a file saved over a binned one is kept.
        """
        found: list[tuple[Picture, str, int]] = []
        unread: set[str] = set()
        for path in sorted(self.changed_paths):
            picture = existing_by_path.get(path)
            if picture is None:
                continue
            if path not in disk_paths:
                # Not looked for, so its row is kept and its edit waits too.
                if any(path_is_within(path, root) for root in unscanned_roots):
                    unread.add(path)
                continue
            try:
                size_bytes = os.path.getsize(path)
                pixel_sha = ImageUtils.calculate_hash_from_file_path(path)
            except OSError as exc:
                logger.warning(
                    "Reference folder %s: could not hash changed file %s: %s",
                    self._folder_path,
                    path,
                    exc,
                )
                unread.add(path)
                continue
            if (pixel_sha, size_bytes) != (picture.pixel_sha, picture.size_bytes):
                found.append((picture, pixel_sha, size_bytes))
        if not found:
            return frozenset(unread)

        def store(session: Session, rows: list[tuple[int, str, str, int]]) -> set[int]:
            stored: set[int] = set()
            for pic_id, read_path, pixel_sha, size_bytes in rows:
                pic = session.get(Picture, pic_id)
                # Checked at the write, so a picture binned or repointed by
                # another writer since the scan read it is left alone.
                if pic is None or pic.deleted or pic.file_path != read_path:
                    continue
                pic.pixel_sha = pixel_sha
                pic.size_bytes = size_bytes
                session.add(pic)
                stored.add(pic_id)
            session.commit()
            return stored

        stored = self._db.run_task(
            store,
            [(p.id, p.file_path, sha, size) for p, sha, size in found],
            priority=DBPriority.LOW,
        )
        for picture, pixel_sha, size_bytes in found:
            if picture.id in stored:
                picture.pixel_sha = pixel_sha
                picture.size_bytes = size_bytes
        if stored:
            logger.info(
                "Reference folder %s: stored a new hash for %d changed file(s).",
                self._folder_path,
                len(stored),
            )
        return frozenset(unread)

    def _match_moved_paths(
        self,
        existing_by_path: dict[str, Picture],
        new_paths: set[str],
        removed_paths: set[str],
    ) -> dict[str, str]:
        """Pair vanished indexed paths with new disk paths holding the same pixels.

        Args:
            existing_by_path: This folder's indexed pictures, keyed by file path.
            new_paths: Disk paths not yet indexed, after ledger filtering.
            removed_paths: Indexed paths no longer present on disk.

        Returns:
            ``{old_path: new_path}`` for each unambiguous move.  Empty when
            either side is empty, so the expensive case costs nothing: a first
            scan of a large folder has no removals and never hashes here, and a
            folder losing files without gaining any never hashes either.

        Only a 1:1 match on ``(pixel_sha, size_bytes)`` counts as a move, and
        only when no unchanged file in the folder shares that key either.
        Scrapheap rows are never the *source* of a move (a hidden soft-deleted
        row would otherwise swallow an unrelated new file of the same content)
        but do count as unchanged files blocking one, since their file is still
        on disk.  A present file whose ``pixel_sha`` has not been backfilled yet
        blocks every candidate of its own size, since it could be a copy of any
        of them.
        Identical pixels at several paths are genuine copies, and the rows
        behind them can differ in tags, sets and scores - pairing them by guess
        would move one picture's work onto another picture's file, which is the
        loss this exists to prevent.  Ambiguous groups fall through to the
        delete-and-re-add path, which is no worse than the behaviour before
        this existed.

        The confirmation stops at the size.  Import de-duplication follows a
        ``(sampled hash, size)`` candidate match with a full-byte hash of both
        sides; here one side is a file that no longer exists, so its bytes are
        unavailable and the stored columns are all there is to compare.

        Scoped to one reference folder, because the scan is: a file moved
        between two reference folders is a removal in one scan and an addition
        in another, with no shared pass to match them in.  Since the scan walks
        the whole tree under the root, moving between subfolders - the case
        this is for - is within scope.
        """
        if not removed_paths or not new_paths:
            return {}

        # ponytail: os.walk is not atomic, so a file moved mid-walk from an
        # unvisited directory into a visited one is in neither set and still
        # reads as a removal.  Deferring deletion by one scan (mark and sweep)
        # would close it; not worth the state for a race this narrow.
        # The key is ``(pixel_sha, size_bytes)``, never ``pixel_sha`` alone.
        # ``calculate_hash_from_file_path`` samples 8 x 8 KiB windows of
        # anything over 128 KiB and does not mix the size into the digest, so
        # on its own it is a candidate key and not an identity -- its own
        # docstring says so, and import de-duplication pairs it with the size
        # for exactly this reason.  Here a false pair is worse than the bug
        # being fixed: a lost row is visible, one picture's tags and
        # memberships silently rebound onto another picture's file are not.
        # Scrapheap rows are not move candidates.  ``fetch_existing`` loads
        # ``deleted=True`` pictures on purpose, so without this a hidden
        # scrapheap row whose file really was deleted would swallow an unrelated
        # new file of the same content: the arrival is taken out of
        # ``new_paths`` as "a move", and what the user gets is not a new picture
        # but a soft-deleted one they cannot see.  Leaving them in
        # ``removed_paths`` keeps the ordinary cleanup path unchanged.
        #
        # The exception is a row a sweep moved to the Scrapheap because its
        # file vanished (``is_vanished``). Its file is away by definition, and
        # the same bytes arriving is that file coming back, so it may be a
        # move's source; ``apply_moves`` takes it out of the Scrapheap.
        gone_by_key: dict[tuple[str, int | None], list[str]] = {}
        for path in removed_paths:
            picture = existing_by_path[path]
            if picture.pixel_sha and (not picture.deleted or is_vanished(picture)):
                key = (picture.pixel_sha, picture.size_bytes)
                gone_by_key.setdefault(key, []).append(path)
        if not gone_by_key:
            return {}

        # An unchanged file sharing the key makes the group ambiguous too, and
        # the stable rows cost nothing to count: their hash is already loaded.
        # Without this, deleting A and separately adding an identical C while
        # an identical B sits untouched in the folder reads as a clean 1:1.
        #
        # Scrapheap rows *do* count here, unlike above.  Their file is still on
        # disk, so it is a real identical file the arrival could be a copy of;
        # counting it only ever refuses a match, which is the safe direction.
        stable_counts: dict[tuple[str, int | None], int] = {}
        # ``pixel_sha`` is nullable, so a present, unchanged file can be
        # invisible to the count above.  That is exactly the file whose
        # existence would have refused the match, so a NULL there is not "no
        # collision", it is "unknown", and every key of that file's SIZE is
        # refused.  Scoped to the size and not to the whole root on purpose:
        # ``MissingPixelShaFinder`` only backfills non-deleted rows, so one
        # scrapheap row with a NULL hash would otherwise turn every rename in
        # the library into a delete plus a re-import, for ever.
        unknown_sizes: set[int] = set()
        unknown_any = False
        for path, picture in existing_by_path.items():
            if path in removed_paths:
                continue
            if not picture.pixel_sha:
                size = picture.size_bytes
                if size is None:
                    try:
                        size = os.path.getsize(path)
                    except OSError as exc:
                        # Neither hash nor size: it could collide with
                        # anything, so nothing can be followed this pass.
                        logger.warning(
                            "Reference folder %s: %s has no pixel hash and could "
                            "not be sized (%s), so no move can be told from a "
                            "copy in this pass.",
                            self._folder_path,
                            path,
                            exc,
                        )
                        unknown_any = True
                        continue
                unknown_sizes.add(size)
                continue
            key = (picture.pixel_sha, picture.size_bytes)
            stable_counts[key] = stable_counts.get(key, 0) + 1

        arrived_by_key: dict[tuple[str, int | None], list[str]] = {}
        for path in sorted(new_paths):
            try:
                size_bytes = os.path.getsize(path)
                pixel_sha = ImageUtils.calculate_hash_from_file_path(path)
            except Exception as exc:
                # Not fatal: an unhashable file simply cannot be matched, and
                # _build_picture_chunk reports it again when it tries to import.
                logger.warning(
                    "Reference folder scan: failed to hash %s while looking for "
                    "moved files: %s",
                    path,
                    exc,
                )
                continue
            if pixel_sha:
                arrived_by_key.setdefault((pixel_sha, size_bytes), []).append(path)

        moved: dict[str, str] = {}
        for key, old_paths in gone_by_key.items():
            candidates = arrived_by_key.get(key, ())
            if not candidates:
                continue
            if unknown_any or key[1] in unknown_sizes:
                logger.info(
                    "Reference folder %s: an unchanged file of the same size has "
                    "no pixel hash yet, so this move cannot be told from a copy; "
                    "re-importing until the hash backfill catches up.",
                    self._folder_path,
                )
                continue
            stable = stable_counts.get(key, 0)
            if len(old_paths) == 1 and len(candidates) == 1 and stable == 0:
                moved[old_paths[0]] = candidates[0]
            else:
                logger.info(
                    "Reference folder %s: %d vanished, %d new and %d unchanged "
                    "file(s) share one pixel hash and size; too ambiguous to "
                    "call a move, re-importing.",
                    self._folder_path,
                    len(old_paths),
                    len(candidates),
                    stable,
                )
        return moved

    def _build_picture_chunk(
        self,
        file_paths: list[str],
        folder_id: int,
    ) -> list[Picture]:
        def _build(file_path: str) -> Picture | None:
            try:
                pixel_sha = ImageUtils.calculate_hash_from_file_path(file_path)
            except Exception as exc:
                logger.warning(
                    "Reference folder scan: failed to hash %s: %s", file_path, exc
                )
                return None

            try:
                return self._build_picture(file_path, pixel_sha, folder_id)
            except Exception as exc:
                logger.warning(
                    "Reference folder scan: failed to build picture for %s: %s",
                    file_path,
                    exc,
                )
                return None

        if not file_paths:
            return []

        max_workers = min(
            _MAX_BUILD_WORKERS,
            max(1, len(file_paths)),
            max(1, os.cpu_count() or 1),
        )
        if max_workers <= 1:
            return [
                pic for pic in (_build(path) for path in file_paths) if pic is not None
            ]

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            return [pic for pic in executor.map(_build, file_paths) if pic is not None]

    def _insert_pictures(self, pictures: list[Picture]) -> list[int]:
        def insert_pictures(
            session: Session, pictures_batch: list[Picture]
        ) -> list[int]:
            # Re-check inside the write transaction. The root scan and a
            # folder-structure commit into the same root both walk the disk,
            # compare against the table and insert, and the single writer is
            # the only place their check-then-insert cannot interleave. Whoever
            # got here first owns the row; the other's build is dropped.
            paths = [p.file_path for p in pictures_batch]
            taken = set(
                session.exec(
                    select(Picture.file_path).where(Picture.file_path.in_(paths))
                ).all()
            )
            # A route moves a folder's files before it repoints their rows, and
            # moves them back if it fails, so a file at either end of an open
            # move already has a row.
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=RETENTION_S)
            for end in (PictureMove.old_path, PictureMove.new_path):
                taken.update(
                    session.exec(
                        select(end)
                        .where(end.in_(paths))
                        .where(PictureMove.reason == REASON_FOLDER)
                        .where(PictureMove.moved_at >= cutoff)
                    ).all()
                )
            if taken:
                logger.info(
                    "Reference folder %s: %d file(s) were indexed or are being "
                    "moved by another writer; keeping its rows.",
                    self._folder_path,
                    len(taken),
                )
                pictures_batch = [p for p in pictures_batch if p.file_path not in taken]
                if not pictures_batch:
                    return []
            session.add_all(pictures_batch)
            session.commit()
            for pic in pictures_batch:
                session.refresh(pic)

            imported_ids: list[int] = []
            tags_to_add: list[Tag] = []
            for pic in pictures_batch:
                if pic.id is None:
                    continue
                imported_ids.append(int(pic.id))
                tags_to_add += self._plan().tag_rows(
                    pic.id, getattr(pic, "_sidecar_tags", None)
                )

            if tags_to_add:
                session.add_all(tags_to_add)
                session.commit()
            return imported_ids

        return self._db.run_task(insert_pictures, pictures, priority=DBPriority.MEDIUM)

    def _build_picture(self, file_path: str, pixel_sha: str, folder_id: int) -> Picture:
        """Read image metadata and build a Picture for a reference folder file.

        Args:
            file_path: Absolute path to the source image file.
            pixel_sha: Pre-computed pixel hash of the file.
            folder_id: Primary key of the owning ReferenceFolder.

        Returns:
            An unsaved Picture instance ready for insertion.
        """
        if self._is_root:
            source = open_resolved(file_path)
        else:
            source = self._open_picture(file_path)
        with source as fh:
            if VideoUtils.is_video_file(file_path):
                created_at = VideoUtils.extract_created_at_from_handle(
                    fh, file_path
                ) or datetime.fromtimestamp(
                    os.fstat(fh.fileno()).st_mtime, tz=timezone.utc
                )
            else:
                image_bytes = fh.read()
                created_at = ImageUtils.extract_created_at_from_metadata(
                    image_bytes, fallback_file_path=file_path
                )

        width = height = None
        img_format = None
        thumbnail_bytes = None
        # AR-bitmap dims + faceless square crop; faces refine the crop later.
        thumb_cols: dict = {}

        # A video is not PIL's to open; the thumbnail finder renders its frame.
        if not VideoUtils.is_video_file(file_path):
            try:
                with Image.open(io.BytesIO(image_bytes)) as img:
                    img_format = img.format or "PNG"
                    width, height = img.size
                    rendered = ImageUtils.render_thumbnail(img)
                    if rendered is not None:
                        thumbnail_bytes, bmp_w, bmp_h, crop = rendered
                        thumb_cols = {
                            "thumbnail_width": bmp_w,
                            "thumbnail_height": bmp_h,
                            "square_crop_x": crop["x"],
                            "square_crop_y": crop["y"],
                            "square_crop_side": crop["side"],
                        }
            except Exception as exc:
                logger.warning(
                    "Reference scan: could not decode %s for a thumbnail (%s: %s); "
                    "the picture is indexed without one for now.",
                    file_path,
                    type(exc).__name__,
                    exc,
                )
        else:
            # The lightbox and grid build no URL for a video without a format.
            img_format = os.path.splitext(file_path)[1].lstrip(".").upper()

        # The thumbnail goes to image_root/.pixlstash-thumbnails/, never
        # inside the reference folder where the next scan would index it.
        if thumbnail_bytes:
            ImageUtils.write_thumbnail_bytes(
                self._db.image_root, self._stored(file_path), thumbnail_bytes
            )

        size_bytes = os.path.getsize(file_path)

        pic = Picture(
            file_path=self._stored(file_path),
            reference_folder_id=folder_id,
            pixel_sha=pixel_sha,
            format=img_format,
            width=width,
            height=height,
            size_bytes=size_bytes,
            imported_at=datetime.now(timezone.utc),
            original_file_name=os.path.basename(file_path),
            is_video=VideoUtils.is_video_file(file_path),
            **thumb_cols,
        )
        if created_at:
            pic.created_at = created_at

        # Which kinds are read, and at which names, is the caption plan's
        # answer. Any tags read are stashed on the row for `_insert_pictures`
        # to persist once it has an id.
        plan = self._plan()
        attach_sidecars(
            pic,
            file_path,
            self._bound,
            plan.tags_suffixes,
            plan.description_suffixes,
            resolved=True,
        )

        return pic

    def _plan(self) -> CaptionReadPlan:
        """The caption plan `_run_task` set; never read before it runs."""
        if self._caption_plan is None:
            raise RuntimeError(
                f"Reference folder {self._folder_path}: a picture was built "
                "before the scan loaded its caption settings."
            )
        return self._caption_plan

    def _persist_suffixes(self, suffixes: dict[str, str]) -> None:
        """Store auto-detected sidecar suffixes on the folder (only fills NULLs).

        A detected suffix is written straight into the folder's configuration
        and is thereafter appended to image stems to build sidecar paths, so it
        must clear the same bar as a suffix supplied through the API. Validate
        here too: this is the second door into that column, and skipping the
        check would let the scan persist a value the API would have rejected.
        """

        def _accepted(key: str) -> str | None:
            value = suffixes.get(key)
            if not value:
                return None
            if not is_safe_sidecar_suffix(value):
                logger.warning(
                    "Refusing to persist unsafe detected %s %r for folder %s; "
                    "leaving it unset so the module default is used.",
                    key,
                    value,
                    self._folder_id,
                )
                return None
            return value

        tags_suffix = _accepted("tags_suffix")
        description_suffix = _accepted("description_suffix")
        if tags_suffix is None and description_suffix is None:
            return

        def update(session: Session) -> None:
            rf = (
                session.exec(select(LibrarySettings)).first()
                if self._is_root
                else session.get(ReferenceFolder, self._folder_id)
            )
            if rf is None:
                return
            if tags_suffix and rf.tags_suffix is None:
                rf.tags_suffix = tags_suffix
            if description_suffix and rf.description_suffix is None:
                if suffixes_collide(rf.tags_suffix, description_suffix):
                    logger.warning(
                        "Not persisting detected description suffix %r for %s: it "
                        "would name the same file as the tags suffix.",
                        description_suffix,
                        self._folder_path,
                    )
                else:
                    rf.description_suffix = description_suffix
            session.add(rf)
            session.commit()

        self._db.run_task(update, priority=DBPriority.LOW)

    def _fetch_mount_points(self) -> set[str]:
        """The mount points earlier scans recorded for this folder."""

        def fetch(session: Session):
            rf = session.get(ReferenceFolder, self._folder_id)
            return rf.mount_points if rf is not None else None

        return parse_mount_points(self._db.run_task(fetch, priority=DBPriority.LOW))

    def _record_mount_points(self, mounts: set[str]) -> None:
        """Store the folder's mount points.

        Only ever added to: a mount point whose drive is unplugged looks like a
        plain folder, so a scan that no longer sees it must not forget it.
        """
        # ponytail: a mount point removed for good stays recorded, so files
        # deleted under the plain folder left behind keep their rows; add a
        # way to forget one if that turns up in practice.
        logger.info(
            "Reference folder %s: recording mount points %s",
            self._folder_path,
            sorted(mounts),
        )

        def update(session: Session) -> None:
            rf = session.get(ReferenceFolder, self._folder_id)
            if rf is None:
                return
            rf.mount_points = json.dumps(
                sorted(mounts | parse_mount_points(rf.mount_points))
            )
            session.add(rf)
            session.commit()

        self._db.run_task(update, priority=DBPriority.LOW)

    def _folder_refused(self) -> bool:
        """Whether this reference folder may no longer be used as it is on disk.

        It may not when it overlaps a folder of PixlStash's own, or leads
        anywhere else than it did at the start of this scan. Logs the reason and
        marks the folder like one on an unplugged drive. While PixlStash's own
        folders cannot be listed the scan stops too, but the folder is not
        marked: nothing is known to be wrong with it. The library's own folder
        is always scanned.
        """
        if self._is_root:
            return False
        place = real_path(self._resolved_path)
        if place == self._bound:
            try:
                refusal = self._root_refusal(self._folder_path, place)
            except LibraryRootsUnavailable as exc:
                logger.warning(
                    "Reference folder %s: the scan stops, because PixlStash's own "
                    "folders could not be listed: %s",
                    self._folder_path,
                    exc,
                )
                return True
        else:
            refusal = f"it led to {self._bound} when the scan began, now to {place}"
        if refusal is None:
            return False
        logger.warning(
            "Reference folder %s is not scanned, and its pictures are kept: %s",
            self._folder_path,
            refusal,
        )
        self._set_status(ReferenceFolderStatus.MOUNT_ERROR)
        return True

    def _set_status(
        self,
        status: str,
        *,
        update_last_scanned: bool = False,
        clear_pending_reimport: bool = False,
    ) -> None:
        if self._is_root:
            # No row to stamp; the finder keeps the root's schedule. A finished
            # scan (not a mount_error exit) is what the purge sweep waits for.
            if status == ReferenceFolderStatus.ACTIVE and self._on_root_scanned:
                self._on_root_scanned()
            return

        def update(session: Session) -> None:
            rf = session.get(ReferenceFolder, self._folder_id)
            if rf is None:
                return
            rf.status = status
            # A wake that came while this scan ran may be for a file it left to
            # settle, so the folder stays due.
            if update_last_scanned and rf.last_scanned != 0.0:
                rf.last_scanned = time.time()
            if clear_pending_reimport:
                rf.pending_reimport = False
            session.add(rf)
            session.commit()

        self._db.run_task(update, priority=DBPriority.LOW)
