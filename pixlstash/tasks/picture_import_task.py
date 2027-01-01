import os
import shutil
import statistics
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Optional

from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.db_models.character import Character
from pixlstash.db_models.face import Face
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.picture_project import PictureProjectMember
from pixlstash.db_models.picture_set import PictureSet, PictureSetMember
from pixlstash.db_models.project import Project
from pixlstash.event_types import EventType
from pixlstash.pixl_logging import get_logger
from pixlstash.scoring import match_faces_to_characters
from pixlstash.services import (
    import_dedup_service,
    operation_log_service,
    scrapheap_service,
)
from pixlstash.services.layout_move_service import resolve_placement
from pixlstash.services.library_settings_service import CaptionReadPlan
from pixlstash.services.project_membership_service import (
    character_project_ids,
    picture_set_project_ids,
    reconcile_entity_projects_change,
)
from pixlstash.services.set_lock_service import locked_set_ids
from pixlstash.services.smart_sets import claim_rows_in_session, record_hand_edit
from pixlstash.services.stack_membership import expand_picture_ids_to_stacks
from pixlstash.tasks.base_task import BaseTask, TaskPriority
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.service.scope_table import scope_id_subquery


logger = get_logger(__name__)

# New pictures are saved in batches while the import runs, not once at the end.
# Each file is written to the library as it is built, and the library root scan
# indexes any file that has sat there past its settle window without a row
# (``reference_folder_scan_task._ROOT_SETTLE_S``, 60 s), so rows held back for
# a long import raced it. A batch is saved at this many pictures or this many
# seconds after its first, whichever comes first.
_INSERT_BATCH = 32
_INSERT_EVERY_S = 10.0

# While an import runs it holds the work planner, so background lanes stop
# submitting work and leave the CPU to it (#2842). A lease renewed per file,
# the same pattern as ``_WORKER_HOLD_S`` in ``routes/folder_structure.py``: an
# import that hangs or dies hands the workers back on its own.
IMPORT_YIELD_LEASE_S = 60.0


def _sidecar_stem(name: str) -> str:
    """Basename stem for sidecar matching.

    Mirrors ``routes.pictures._helpers._normalise_sidecar_stem`` verbatim;
    duplicated as a one-liner to avoid a routes→tasks import cycle.
    """
    return os.path.splitext(os.path.basename(name or ""))[0].strip().lower()


class PictureImportTask(BaseTask):
    """Finish an async import server-side, in the safe (background) window.

    The client first streams uploaded files into a per-session staging directory
    during the *unsafe* window (the browser tab must stay open). Once staging is
    complete the route hands off to this task, which runs on the shared
    ``TaskRunner`` so the import completes even after the tab closes (the *safe*
    window). Each staged file is hashed, de-duplicated by ``pixel_sha``, ingested
    into the vault, and inserted as a ``Picture`` row (with a pending-tag
    sentinel so the finders pick it up for downstream processing). The staging
    directory is removed on completion.

    The commit route hands the task a library read lease, so a library switch
    waits for the import instead of stopping it half way. The vault's task
    completion callback gives it back once the task settles, however it
    settled (see ``release_library_lease``).

    **Every staged file lands in exactly one of five disjoint buckets**,
    imported, duplicate (live content already in the vault, including a repeat
    inside this batch), **scrapheaped** (content matches a soft-deleted picture:
    not imported again, the picture is restored instead), failed, cancelled and
    they sum
    to the staged total. A scrapheaped match used to be reported as an ordinary
    duplicate, which told the user nothing about why their file did not appear.
    See :mod:`pixlstash.services.import_dedup_service`.

    Live progress is exposed via ``_total_count`` / ``_processed_count`` and read
    by ``Vault._build_worker_progress_snapshot`` so the import surfaces as a task
    row in the frontend task manager, mirroring the detection / watch-folder
    workers. Completion is announced by ``Vault._on_task_completed`` (a
    ``CHANGED_PICTURES`` + ``PICTURE_IMPORTED`` broadcast).

    Attributes:
        _vault: The ``Vault``; restoring a Scrapheap match records an undoable
            operation and announces it, which needs more than the database.
        _db: The application ``VaultDatabase``.
        _staged_files: List of ``{"file_path", "original_file_name",
            "client_key", "sidecar_folder"}`` staged entries to ingest. The
            folder is the label its captions are matched in.
        _project_id: Optional project the imported pictures are added to.
        _staging_id: The staging-session id (carried into the result/logs).
        _staging_dir: Absolute path of the staging directory to remove when done.
        _library_lease_release: Gives back the commit's library read lease;
            ``None`` once given back, or when the task holds no lease.
        _origin_client_id: The originating tab's client id (for origin-stamped
            WebSocket events), or ``None`` for an external caller.
        outcomes: Per-file outcomes in the order they were decided, read live
            by the staging status route so the grid can mark each arriving
            tile (#2512). Append-only while the task runs.
    """

    def __init__(
        self,
        vault,
        staged_files: list[dict],
        *,
        project_id: Optional[int] = None,
        set_id: Optional[int] = None,
        character_id: Optional[int] = None,
        sidecar_tags_by_key: Optional[dict[tuple[str, str], list[str]]] = None,
        tagger_adds_to_captions: bool = False,
        staging_id: str,
        staging_dir: Optional[str] = None,
        origin_client_id: Optional[str] = None,
        restore_context: Optional[dict] = None,
        library_lease_release: Optional[Callable[[], None]] = None,
    ):
        """Initialise the task.

        Args:
            vault: The application ``Vault``.
            staged_files: Sequence of ``{"file_path", "original_file_name"}``
                dicts for each staged media file on disk.
            project_id: Optional project id to add every imported picture to.
                This and the two targets below also apply to live pictures the
                library already had, but not to ones restored from the
                Scrapheap.
            set_id: Optional picture-set id every imported picture is added to
                (a drop-to-set target).
            character_id: Optional character id every imported picture is
                associated with (a drop-to-character target; deferred via
                ``Picture.pending_character_id`` until face extraction runs).
            sidecar_tags_by_key: Optional map of ``(folder, basename stem) ->
                [tags]`` parsed from ``.txt`` caption sidecars, applied to the
                imported picture with that stem whose staged entry has that
                ``sidecar_folder``. Mirrors the one-shot import. Empty when
                the library's tags switch is off: the commit route reads no
                caption then.
            tagger_adds_to_captions: The library's setting to run the tagger
                on a captioned picture too: its caption tags then keep the
                pending-tag sentinel beside them.
            staging_id: The staging-session id this task finishes.
            staging_dir: Absolute path of the staging directory to remove on
                completion (best-effort cleanup).
            origin_client_id: Originating tab's client id for origin-stamped
                events, or ``None`` for an external client.
            restore_context: ``operation_log_service.request_context`` of the
                commit request, recorded when known pictures join the target
                and on the restore of any Scrapheap match.
            library_lease_release: Gives back the library read lease the
                commit took for this import.
        """
        staged_files = staged_files or []
        super().__init__(
            task_type="PictureImportTask",
            params={
                "staging_id": staging_id,
                "candidate_count": len(staged_files),
                "project_id": project_id,
                "set_id": set_id,
                "character_id": character_id,
                "origin_client_id": origin_client_id,
            },
        )
        self._vault = vault
        self._db = vault.db
        self._staged_files = staged_files
        self._project_id = project_id
        self._set_id = set_id
        self._character_id = character_id
        self._sidecar_tags_by_key = sidecar_tags_by_key or {}
        self._caption_plan = CaptionReadPlan(
            tags_suffixes=None,
            description_suffixes=None,
            tagger_adds_to_captions=tagger_adds_to_captions,
        )
        self._staging_id = staging_id
        self._staging_dir = staging_dir
        self._origin_client_id = origin_client_id
        self._restore_context = restore_context or {}
        # Live progress, read by Vault.get_worker_progress for the task manager.
        self._total_count = len(staged_files)
        self._processed_count = 0
        self.outcomes: list[dict] = []
        self._stop_event = threading.Event()
        # Set by the vault once it has announced the imported pictures. The
        # task is COMPLETED before that (BaseTask.run, then the runner's
        # callbacks), so the staging status waits for this to say "completed".
        self.announced = threading.Event()
        # The planner this import holds, so a renewal reaches the same one.
        self._yield_planner = None
        self._library_lease_release = library_lease_release

    @property
    def priority(self) -> TaskPriority:
        # User-initiated, latency-sensitive ingest - ahead of the finder-driven
        # background lanes, mirroring DetectionTask.
        return TaskPriority.HIGH

    def on_cancel(self) -> None:
        self._stop_event.set()

    def release_library_lease(self) -> None:
        """Give back the commit's library read lease.

        Called once: by the vault when the task settles, or by the commit route
        when the task never reached the runner.
        """
        release, self._library_lease_release = self._library_lease_release, None
        if release is not None:
            release()

    def _record_outcome(
        self, entry: dict, outcome: str, picture_id: Optional[int] = None
    ) -> None:
        """Note one staged file's outcome for the live status (#2512).

        Args:
            entry: The staged entry; its ``client_key`` names the file to the
                client that streamed it.
            outcome: ``new``, ``duplicate``, ``scrapheaped`` or ``failed``.
            picture_id: The picture a duplicate or scrapheaped file matched.
        """
        self.outcomes.append(
            {
                "key": entry.get("client_key"),
                "outcome": outcome,
                "picture_id": picture_id,
            }
        )

    def _run_task(self):
        planner = getattr(self._vault, "_work_planner", None)
        if planner is None:
            return self._import_staged_files()
        owner = f"import:{self.id}"
        self._yield_planner = planner
        planner.hold(owner, IMPORT_YIELD_LEASE_S)
        logger.info(
            "import yield: holding background work (owner=%s staging_id=%s)",
            owner,
            self._staging_id,
        )
        try:
            return self._import_staged_files()
        finally:
            planner.release(owner)
            logger.info("import yield: released (owner=%s)", owner)

    def _renew_yield(self) -> None:
        """Renew this import's hold on the work planner for another lease."""
        if self._yield_planner is not None:
            self._yield_planner.hold(f"import:{self.id}", IMPORT_YIELD_LEASE_S)

    def _import_staged_files(self):
        started = time.monotonic()
        # Seconds each new picture took to build, for the [IMPORT_TIMING] line.
        create_s: list[float] = []
        # New pictures built but not yet saved, each with the folder its
        # caption is matched in, and when the first was built.
        pending: list[tuple[Picture, str]] = []
        pending_since = 0.0
        built_count = 0
        imported_ids: list[int] = []
        duplicate_count = 0
        scrapheaped_count = 0
        failed_count = 0
        cancelled_count = 0
        # Distinct scrapheaped pictures this import matched and restores. Per
        # PICTURE, while ``scrapheaped_count`` is per FILE (the bucket
        # arithmetic): several staged copies of one content name one id once.
        scrapheaped_picture_ids: list[int] = []
        seen_scrapheaped_ids: set[int] = set()
        # Live pictures the staged files matched: not imported again, but they
        # join the drop target like the new ones.
        known_ids: set[int] = set()
        # Content hashes already accepted this run. The DB dedupe below only
        # catches files already committed; pictures are saved in batches, so two
        # byte-identical staged files in one batch would both pass the DB check.
        # Track them here so an intra-batch duplicate is counted, not imported.
        seen_fingerprints: set[tuple[int, str]] = set()
        # Library-file full hashes this run had to read to confirm a match,
        # stored in one write at the end so the next import need not read them.
        learned: import_dedup_service.LearnedShas = {}

        # Placement on write (v1.11 Phase 4b): where the library's layout says
        # a picture with these assignments belongs. Resolved once for the whole
        # batch, because every picture in it gets the same project and set, and
        # empty for a library with no layout - which is every library until its
        # owner chooses one.
        subfolder = resolve_placement(
            self._db, project_id=self._project_id, set_id=self._set_id
        )
        if subfolder:
            logger.info(
                "PictureImportTask: the library layout places this import in "
                "%s/ (staging_id=%s).",
                subfolder,
                self._staging_id,
            )

        for index, entry in enumerate(self._staged_files):
            self._renew_yield()
            if pending and (
                len(pending) >= _INSERT_BATCH
                or time.monotonic() - pending_since >= _INSERT_EVERY_S
            ):
                imported_ids.extend(self._insert_batch(pending))
                pending = []
            if self._stop_event.is_set():
                # Count the untouched tail explicitly. The buckets have to sum
                # to the staged total on a cancelled run too, and deriving that
                # remainder by subtracting the other buckets would report a
                # number nobody measured.
                cancelled_count = len(self._staged_files[index:])
                logger.info(
                    "PictureImportTask %s cancelled; stopping early "
                    "(staging_id=%s, processed=%d/%d, %d staged file(s) never "
                    "reached)",
                    self.id,
                    self._staging_id,
                    self._processed_count,
                    self._total_count,
                    cancelled_count,
                )
                break

            file_path = entry.get("file_path")
            if not file_path:
                # A staged entry with no path can never be ingested; it belongs
                # in the failed bucket, not in no bucket at all.
                logger.warning(
                    "PictureImportTask: staged entry %d has no file_path "
                    "(staging_id=%s); counting it as failed.",
                    index,
                    self._staging_id,
                )
                failed_count += 1
                self._record_outcome(entry, "failed")
                self._processed_count += 1
                continue

            try:
                pixel_sha = ImageUtils.calculate_hash_from_file_path(file_path)
                size_bytes = os.path.getsize(file_path)
                full_sha = ImageUtils.calculate_full_hash_from_file_path(file_path)
            except Exception as exc:
                logger.warning(
                    "PictureImportTask: failed to hash staged file %s "
                    "(staging_id=%s): %s",
                    file_path,
                    self._staging_id,
                    exc,
                )
                failed_count += 1
                self._record_outcome(entry, "failed")
                self._processed_count += 1
                continue

            content_key = (pixel_sha, size_bytes)
            fingerprint = (pixel_sha, size_bytes, full_sha)

            def find_candidates(session: Session, key):
                # Deliberately matches soft-deleted rows too: a scrapheaped
                # picture used to be invisible to import dedup on the one-shot
                # path, which re-imported its file as a second row. Here the
                # match was already found (this query never had a ``deleted``
                # filter) but was reported as an ordinary duplicate, which hid
                # from the user that their file is sitting in the Scrapheap.
                # The service classifies it instead of silently collapsing it.
                return import_dedup_service.load_match_candidates_in_session(
                    session, [key]
                )

            # Submitted on the writer queue, not the immediate read path, so a
            # picture inserted by an earlier batch of this same import is
            # already visible.
            candidates = self._db.run_task(find_candidates, content_key)
            match = import_dedup_service.confirmed_match(
                candidates, fingerprint, self._db.image_root, learned
            )
            if match is not None and match.deleted:
                logger.info(
                    "PictureImportTask: staged file %s matches scrapheaped "
                    "picture %d (sha %s); not importing a second copy, "
                    "restoring it instead (staging_id=%s)",
                    file_path,
                    match.id,
                    pixel_sha,
                    self._staging_id,
                )
                scrapheaped_count += 1
                if match.id not in seen_scrapheaped_ids:
                    seen_scrapheaped_ids.add(match.id)
                    scrapheaped_picture_ids.append(match.id)
                self._record_outcome(entry, "scrapheaped", match.id)
                self._processed_count += 1
                continue
            intra_batch_key = (size_bytes, full_sha)
            if match is not None or intra_batch_key in seen_fingerprints:
                logger.debug(
                    "PictureImportTask: duplicate sha %s already imported; "
                    "skipping staged file %s",
                    pixel_sha,
                    file_path,
                )
                duplicate_count += 1
                if match is not None:
                    known_ids.add(match.id)
                self._record_outcome(
                    entry, "duplicate", match.id if match is not None else None
                )
                self._processed_count += 1
                continue

            try:
                original_file_name = entry.get(
                    "original_file_name"
                ) or os.path.basename(file_path)
                create_started = time.perf_counter()
                pic = ImageUtils.create_picture_from_file(
                    image_root_path=self._db.image_root,
                    source_file_path=file_path,
                    pixel_sha=pixel_sha,
                    subfolder=subfolder,
                    move_source=True,
                )
                create_s.append(time.perf_counter() - create_started)
                pic.imported_at = datetime.now(timezone.utc)
                if original_file_name:
                    pic.original_file_name = original_file_name
                import_dedup_service.stamp_full_sha(
                    pic, fingerprint, self._db.image_root
                )
                if not pending:
                    pending_since = time.monotonic()
                pending.append((pic, entry["sidecar_folder"]))
                built_count += 1
                seen_fingerprints.add(intra_batch_key)
                self._record_outcome(entry, "new")
            except Exception as exc:
                logger.warning(
                    "PictureImportTask: failed to ingest staged file %s "
                    "(staging_id=%s): %s",
                    file_path,
                    self._staging_id,
                    exc,
                )
                failed_count += 1
                self._record_outcome(entry, "failed")
            finally:
                self._processed_count += 1

        if pending:
            imported_ids.extend(self._insert_batch(pending))

        import_dedup_service.save_full_shas(self._db, learned)
        self._join_known_pictures(known_ids)

        if scrapheaped_picture_ids:
            matched_ids = scrapheaped_picture_ids
            # Report what was restored, not what matched: a match the retention
            # sweep purged meanwhile did not come back.
            scrapheaped_picture_ids = scrapheap_service.restore_pictures(
                self._vault, matched_ids, **self._restore_context
            )
            logger.info(
                "PictureImportTask: restored %s of the scrapheaped picture(s) %s "
                "matched by this import (staging_id=%s)",
                scrapheaped_picture_ids,
                matched_ids,
                self._staging_id,
            )

        self._cleanup_staging_dir()

        logger.info(
            "PictureImportTask completed: staging_id=%s imported=%d duplicates=%d "
            "scrapheaped=%d (%d picture(s)) failed=%d cancelled=%d of %d staged",
            self._staging_id,
            len(imported_ids),
            duplicate_count,
            scrapheaped_count,
            len(scrapheaped_picture_ids),
            failed_count,
            cancelled_count,
            self._total_count,
        )
        self._log_timing(create_s, time.monotonic() - started)
        # The five buckets are disjoint and describe every staged file. Each is
        # counted where it happens; none is derived by subtracting the others
        # from the total. If they ever disagree with the staged total the
        # summary the user reads is wrong, so say so instead of shipping it
        # quietly.
        bucket_total = (
            len(imported_ids)
            + duplicate_count
            + scrapheaped_count
            + failed_count
            + cancelled_count
        )
        if bucket_total != self._total_count:
            logger.error(
                "PictureImportTask %s bucket arithmetic is inconsistent "
                "(staging_id=%s): imported=%d + duplicate=%d + scrapheaped=%d + "
                "failed=%d + cancelled=%d = %d, but %d file(s) were staged. "
                "(%d picture(s) were built for insert.)",
                self.id,
                self._staging_id,
                len(imported_ids),
                duplicate_count,
                scrapheaped_count,
                failed_count,
                cancelled_count,
                bucket_total,
                self._total_count,
                built_count,
            )
        return {
            "staging_id": self._staging_id,
            "imported_picture_ids": imported_ids,
            "imported_count": len(imported_ids),
            "duplicate_count": duplicate_count,
            "scrapheaped_count": scrapheaped_count,
            "scrapheaped_picture_ids": scrapheaped_picture_ids,
            "failed_count": failed_count,
            "cancelled_count": cancelled_count,
            "candidate_count": self._total_count,
            "origin_client_id": self._origin_client_id,
        }

    def _log_timing(self, create_s: list[float], wall_s: float) -> None:
        """Log how long each new picture took to build (#2842).

        Creation time follows contention with background work, not the file,
        so this line is how an import's speed is compared across builds.

        Args:
            create_s: Seconds per new picture; duplicates never reach it.
            wall_s: Seconds the whole import took.
        """
        if len(create_s) < 2:
            logger.info(
                "[IMPORT_TIMING] staging_id=%s new=%d create_s=%s wall_s=%.1f",
                self._staging_id,
                len(create_s),
                ",".join(f"{s:.2f}" for s in create_s) or "-",
                wall_s,
            )
            return
        logger.info(
            "[IMPORT_TIMING] staging_id=%s new=%d create_s_p50=%.2f "
            "create_s_p90=%.2f create_s_max=%.2f wall_s=%.1f",
            self._staging_id,
            len(create_s),
            statistics.median(create_s),
            statistics.quantiles(create_s, n=10)[-1],
            max(create_s),
            wall_s,
        )

    def _insert_batch(self, pictures: list[tuple[Picture, str]]) -> list[int]:
        """Save one batch of new pictures and give them the drop targets.

        A picture whose file the library scan already indexed is not saved
        again; it takes that row (``import_dedup_service.insert_or_adopt_in_session``).

        Args:
            pictures: The batch's unsaved pictures, each with the folder its
                caption is matched in.

        Returns:
            The batch's picture ids, adopted ones included.
        """
        sidecar_tags_by_key = self._sidecar_tags_by_key
        plan = self._caption_plan
        folder_of = {id(pic): folder for pic, folder in pictures}

        def caption_tags(pic: Picture) -> Optional[list[str]]:
            # A caption only tags a picture with its stem in its own folder.
            return sidecar_tags_by_key.get(
                (folder_of[id(pic)], _sidecar_stem(pic.original_file_name or ""))
            )

        def insert_pictures(session: Session, batch: list[Picture]) -> list[int]:
            fresh = import_dedup_service.insert_or_adopt_in_session(session, batch)
            for pic in fresh:
                # Apply sidecar caption tags when the picture matches one by
                # folder and basename stem; otherwise seed the pending sentinel
                # so the tagger picks it up (mirrors WatchFolderImportTask).
                session.add_all(plan.tag_rows(pic.id, caption_tags(pic)))
            fresh_ids = {id(pic) for pic in fresh}
            for pic in batch:
                if id(pic) in fresh_ids or pic.id is None:
                    continue
                # Adopted: the scan's row already has the pending sentinel, but
                # it could not see this import's sidecar, which sits in staging.
                # Captions replace the sentinel, as on a fresh row, unless the
                # tagger also runs on captioned pictures.
                tags = caption_tags(pic)
                if tags:
                    import_dedup_service.add_caption_tags(
                        session,
                        pic.id,
                        tags,
                        keep_pending=plan.tagger_adds_to_captions,
                    )
            session.commit()
            for pic in fresh:
                session.refresh(pic)
            return [pic.id for pic in batch if pic.id is not None]

        ids = self._db.run_task(
            insert_pictures,
            [pic for pic, _folder in pictures],
            priority=DBPriority.IMMEDIATE,
        )
        if ids and self._has_target:

            def apply_targets(session: Session, new_ids: list[int]) -> None:
                self._apply_targets(session, new_ids)
                session.commit()

            self._db.run_task(apply_targets, ids, priority=DBPriority.IMMEDIATE)
        return ids

    @property
    def _has_target(self) -> bool:
        """Whether the files were dropped on a project, a set or a person."""
        return any(
            target is not None
            for target in (self._project_id, self._set_id, self._character_id)
        )

    def _join_known_pictures(self, picture_ids: set[int]) -> None:
        """Give the drop targets to live pictures the library already had.

        The same as adding them by hand: whole stacks join, it is one undo
        step, and the other tabs are told.

        Args:
            picture_ids: The live pictures this import's files matched.
        """
        if not picture_ids or not self._has_target:
            return
        if self._set_id is not None:
            op_type = "picture_sets.members.add"
        elif self._character_id is not None:
            op_type = "characters.assign"
        else:
            op_type = "pictures.project"

        def join(session: Session) -> None:
            self._apply_targets(
                session, expand_picture_ids_to_stacks(session, picture_ids)
            )

        def summary(_before: dict, after: dict) -> str:
            n = len(after)
            return f"Added {n} picture{'' if n == 1 else 's'} already in the library"

        _, operation = operation_log_service.run_recorded_metadata_task(
            self._vault,
            join,
            op_type=op_type,
            picture_ids=picture_ids,
            expand_stacks=True,
            summary=summary,
            **self._restore_context,
        )
        if operation is None:
            return
        origin = {"origin_client_id": self._origin_client_id}
        event = {
            "picture_ids": operation["target_ids"],
            "change_kind": "updated",
            **origin,
        }
        self._vault.notify(EventType.CHANGED_PICTURES, event)
        if self._set_id is not None:
            # A card's set tabs are re-read only for an event that names them.
            self._vault.notify(
                EventType.CHANGED_PICTURES, {**event, "fields": ["set_ids"]}
            )
        if self._character_id is not None:
            self._vault.notify(EventType.CHANGED_CHARACTERS, origin)
            self._vault.notify(EventType.CHANGED_FACES, origin)

    def _apply_targets(self, session: Session, picture_ids: list[int]) -> None:
        """Add live pictures to the project, set and person the files were
        dropped on. The caller commits."""
        scope = scope_id_subquery(
            session, picture_ids, name="_pixlstash_import_target_ids"
        )
        pictures = session.exec(
            select(Picture)
            .where(Picture.id.in_(scope), Picture.deleted.is_(False))
            .order_by(Picture.id)
        ).all()
        self._apply_project(session, pictures)
        self._apply_set(session, pictures)
        self._apply_character(session, pictures)

    def _apply_project(self, session: Session, pictures: list[Picture]) -> None:
        """Add pictures to the drop target project (mirrors the one-shot
        import's ``apply_import_context``)."""
        if self._project_id is None:
            return
        if session.get(Project, self._project_id) is None:
            logger.error(
                "PictureImportTask: project %s vanished before association "
                "(staging_id=%s)",
                self._project_id,
                self._staging_id,
            )
            return
        for pic in pictures:
            member = session.exec(
                select(PictureProjectMember).where(
                    PictureProjectMember.picture_id == pic.id,
                    PictureProjectMember.project_id == self._project_id,
                )
            ).first()
            if member is None:
                session.add(
                    PictureProjectMember(picture_id=pic.id, project_id=self._project_id)
                )
            pic.project_id = self._project_id
            session.add(pic)

    def _apply_set(self, session: Session, pictures: list[Picture]) -> None:
        """Add pictures to the drop target set (mirrors
        ``picture_sets.add_picture_to_set``: ``PictureSetMember`` + project
        reconciliation when the set belongs to a project)."""
        if self._set_id is None:
            return
        picture_set = session.get(PictureSet, self._set_id)
        if picture_set is None:
            # Validated at commit; a race that deletes it here is logged, not
            # silently ignored, and does not fail the (already-done) import.
            logger.error(
                "PictureImportTask: set %s vanished before association (staging_id=%s)",
                self._set_id,
                self._staging_id,
            )
            return
        if self._set_id in locked_set_ids(session, [self._set_id]):
            # Checked at commit too, but the set can be locked while the
            # files import, and a locked set's membership cannot change.
            logger.warning(
                "PictureImportTask: set %s was locked before association; "
                "the imported pictures stay out of it (staging_id=%s)",
                self._set_id,
                self._staging_id,
            )
            return
        member_ids = [int(pic.id) for pic in pictures]
        for picture_id in member_ids:
            exists = session.exec(
                select(PictureSetMember).where(
                    PictureSetMember.set_id == self._set_id,
                    PictureSetMember.picture_id == picture_id,
                )
            ).first()
            if exists is None:
                session.add(
                    PictureSetMember(set_id=self._set_id, picture_id=picture_id)
                )
        # A smart set keeps the owner's add over its filter.
        record_hand_edit(picture_set, added=member_ids)
        claim_rows_in_session(session, picture_set, member_ids)
        session.add(picture_set)
        # Issue #125: the set may belong to several projects, so the imported
        # pictures join *all* of them, not just the primary FK.
        reconcile_entity_projects_change(
            session,
            picture_ids=member_ids,
            ensure_project_ids=picture_set_project_ids(session, self._set_id),
            remove_project_ids=[],
        )

    def _apply_character(self, session: Session, pictures: list[Picture]) -> None:
        """Associate pictures with the drop target character.

        Follows ``POST /characters/{id}/faces``. A picture whose faces are not
        extracted yet, as every fresh import, gets
        ``Picture.pending_character_id`` (consumed by
        ``Vault._process_pending_character_assignments`` once face extraction
        runs). Where the faces are in, nothing reads that id any more, so the
        best face takes the character now. Plus project reconciliation when
        the character has a project."""
        if self._character_id is None:
            return
        character = session.get(Character, self._character_id)
        if character is None:
            logger.error(
                "PictureImportTask: character %s vanished before association "
                "(staging_id=%s)",
                self._character_id,
                self._staging_id,
            )
            return
        joined_ids: list[int] = []
        portraits: list[tuple[Picture, list[Face]]] = []
        group_shots: list[tuple[Picture, list[Face]]] = []
        for pic in pictures:
            faces = Face.find(session, picture_id=pic.id)
            if faces:
                (portraits if len(faces) == 1 else group_shots).append((pic, faces))
            elif session.exec(
                select(Face.id).where(Face.picture_id == pic.id).limit(1)
            ).first():
                # Only the "no face found" row: there is nothing to name.
                logger.warning(
                    "PictureImportTask: no face was found in picture %s, so it "
                    "cannot join character %s (staging_id=%s)",
                    pic.id,
                    self._character_id,
                    self._staging_id,
                )
                continue
            else:
                pic.pending_character_id = self._character_id
                session.add(pic)
            joined_ids.append(int(pic.id))
        # Portraits first: for a person without reference faces they are what
        # the faces of a group shot are compared with.
        for batch in (portraits, group_shots):
            matches = [
                match_faces_to_characters(
                    session, faces, [self._character_id], take_named=True
                )
                for _pic, faces in batch
            ]
            for (pic, faces), match in zip(batch, matches, strict=True):
                for face in faces:
                    if face.id in match:
                        face.character_id = self._character_id
                        session.add(face)
                        # The embedded text names the people in the picture.
                        pic.text_embedding = None
                        session.add(pic)
        # Issue #125: the character may belong to several projects, so the
        # imported pictures join *all* of them, not just the primary FK.
        reconcile_entity_projects_change(
            session,
            picture_ids=joined_ids,
            ensure_project_ids=character_project_ids(session, self._character_id),
            remove_project_ids=[],
        )

    def _cleanup_staging_dir(self) -> None:
        """Remove the staging directory once the import has finished."""
        if not self._staging_dir:
            return
        if not os.path.isdir(self._staging_dir):
            return
        try:
            shutil.rmtree(self._staging_dir)
            logger.debug(
                "PictureImportTask: removed staging dir %s (staging_id=%s)",
                self._staging_dir,
                self._staging_id,
            )
        except Exception as exc:
            logger.warning(
                "PictureImportTask: failed to remove staging dir %s "
                "(staging_id=%s): %s",
                self._staging_dir,
                self._staging_id,
                exc,
            )
