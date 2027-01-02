import concurrent
import ctypes
import platform

import datetime
import os
import re
import time
import threading
import numpy as np

from functools import partial
from pathlib import Path
from typing import BinaryIO, Callable, Collection, Optional
from concurrent.futures import Future

from platformdirs import user_config_dir, user_data_dir
from sqlmodel import Session, select
from sqlalchemy import func, and_, or_, update


from .database import DBPriority, VaultDatabase
from .db_models import (
    MetaData,
    Character,
    Face,
    Picture,
    PicturePendingPerson,
    PictureSet,
    ReferenceFolder,
    Snapshot,
    Tag,
    TAG_SENTINEL_LIKE_PATTERN,
    TAG_SENTINEL_ESCAPE_CHAR,
    DESCRIPTION_SENTINEL_LIKE_PATTERN,
    DESCRIPTION_SENTINEL_ESCAPE_CHAR,
    make_description_sentinel,
)
from .pixl_logging import get_logger
from .scoring import match_faces_to_characters
from .scoring.likeness_ranking_cache import LikenessRankingCache
from pixlstash.startup_permissions import mkdir_private
from pixlstash.inference.engine import InferenceEngine
from .utils.image_processing.image_utils import ImageUtils
from .tasks.face_extraction_task import FaceExtractionTask
from .tasks.face_model_refresh_task import _bbox_iou
from .tasks.image_embedding_task import ImageEmbeddingTask
from .tasks.layout_move_task import LayoutMoveTask
from .tasks.likeness_task import LikenessTask
from .tasks.missing_face_model_refresh_finder import MissingFaceModelRefreshFinder
from .tasks.missing_prompt_match_finder import MissingPromptMatchFinder
from .tasks.missing_source_face_likeness_finder import (
    MissingSourceFaceLikenessCharacterFinder,
)
from .tasks.ocr_task import OcrTask
from .tasks.pixel_sha_task import PixelShaTask
from .tasks.quality_task import QualityTask
from .tasks.smart_score_task import SmartScoreTask
from .utils.likeness.likeness_parameter_utils import LikenessParameterUtils
from .tasks.base_task import TaskStatus
from .tasks.device_release_task import DeviceReleaseTask
from .task_runner import TaskRunner
from .resources import cuda_checkpoint
from .resources.aitoolkit_tenant import AiToolkitProbe
from .resources.arbiter import Lease, LeaseKind, Tenant, arbiter
from .resources.comfyui_tenant import probe as comfyui_probe
from .resources.ledger import ledger
from .work_planner import WorkPlanner
from .tasks import TaskType
from .utils.reference_folder_watcher import ReferenceFolderWatcher
from .utils.accelerator import CPU, normalise_device
from .utils.vram_utils import empty_device_cache
from . import worker_config

from pixlstash.event_types import EventType
from pixlstash.utils.service.scope_table import without_ids
from pixlstash.utils.service.smart_score_invalidation import InteractiveRescoreRegistry
from pixlstash.tagger_plugins.registry import (
    get_tagger_plugin_manager,
    unload_loaded_tagger_plugins,
)
from pixlstash.services.set_lock_service import (
    enforce_pictures_not_locked,
    locked_picture_id_subquery,
)
from pixlstash.utils.sql_chunking import chunked
from pixlstash.services.scrapheap_service import DEFAULT_RETENTION_DAYS
from pixlstash.services.workflow_ghost_service import DEFAULT_GHOST_RETENTION
from pixlstash.services.snapshot_service import SnapshotService
from pixlstash.utils.service.export_utils import ExportUtils
from pixlstash.services.training_service import ADOPT_QUIET_S, TrainingService
from pixlstash.services.comfyui_service import RUN_CLIENT_ID
from pixlstash.services.stack_detector import set_cover
from pixlstash.services import face_clusters, mixed_stack_service
from pixlstash.hub import training_runs
from pixlstash.services.run_importer import STATUS_IMPORTED, RunImporter
from pixlstash.services.model_mover import (
    SHELF_IO_LOCK,
    file_digest,
    publish_no_clobber,
)
from pixlstash.utils.training_run_folder import read_run
from pixlstash.training.registry import DEFAULT_TRAINER
from pixlstash.services.managed_model_store import (
    find_download_folder,
    refused_by_path_rules,
)
from pixlstash.services.model_shelf_service import move_attachment
from pixlstash.db_models.adapter_attachment import ENTITY_CHARACTER, ENTITY_SET
from pixlstash.services.restore import RestoreService
from pixlstash.hub.registry import VAULT_FILENAME, LibraryRegistry
from pixlstash.trusted_sqlite import TrustedSQLiteLocation
from pixlstash.utils.library_roots import library_folders
from pixlstash.utils.path_utils import (
    LibraryRootsUnavailable,
    lexically_within,
    open_checked,
    open_resolved,
    real_path,
)
from pixlstash.utils.reference_folder_validator import (
    OwnFolders,
    ReferenceLinkRefused,
    folder_holding,
    folder_keys,
    open_reference_picture,
    own_folder_overlap,
    reference_link_refusal,
    validate_reference_root,
)
from pixlstash.tasks.missing_saved_recipe_workflow_finder import (
    MissingSavedRecipeWorkflowFinder,
)
from pixlstash.tasks.downloads_intake_finder import DownloadsIntakeFinder
from pixlstash.tasks.model_folder_scan_finder import ModelFolderScanFinder
from pixlstash.services.model_folder_scanner import (
    SHELF_MODEL_SUFFIXES,
    STATE_MISSING,
    STATE_REMOVED,
)


logger = get_logger(__name__)

#: How long a reference folder that was not there is left unlooked-up by a
#: cached thumbnail. Reading a path of another computer can take milliseconds
#: (an automounter, a network share), and every thumbnail lists the reference
#: folders. Nothing else uses the shortcut.
MISSING_REFERENCE_FOLDER_RECHECK_S = 5


class _OwnFoldersChanged(Exception):
    """A folder of PixlStash's own is not the folder it was when looked up."""


#: How long PixlStash's own folders are matched as they were looked up while
#: their list stays the same, so a library moved and replaced by a link is
#: seen without a restart.
OWN_FOLDER_RECHECK_S = 300


#: How long making room waits, on the arbiter's thread, for the GPU batch in
#: flight to end and the models to unload; past it they unload when the batch
#: ends, without the arbiter waiting.
YIELD_WAIT_S = 2.0

#: The GPU worker task that unloads the models and suspends the CUDA context
#: while a training run has the card (#2557).
CUDA_SUSPEND_TASK = "SuspendCuda"

#: A face of an edit's picture overlapping its source's face of a person by at
#: least this much is taken to be that person's face.
SOURCE_FACE_MIN_IOU = 0.3


def _face_where_the_source_has(
    session: Session, picture: Picture, character_id: int, faces: list[Face]
) -> Optional[Face]:
    """Of *faces*, the one where *picture*'s source shows *character_id*.

    An edit of a picture, such as Detail face, keeps its size and leaves its
    people where they were, so the person its LoRA names is the face over
    theirs in the source, whatever its size. The largest face is the wrong
    one when that person is not the largest in the picture. None when the
    picture has no source, the sizes differ, or no face overlaps theirs.
    """
    if picture.source_picture_id is None:
        return None
    source = session.get(Picture, picture.source_picture_id)
    if source is None or not picture.width or not picture.height:
        return None
    if (source.width, source.height) != (picture.width, picture.height):
        return None
    theirs = [
        face.bbox
        for face in Face.find(
            session, picture_id=source.id, character_id=character_id, frame_index=0
        )
    ]
    best, best_iou = None, SOURCE_FACE_MIN_IOU
    for face in faces:
        if face.frame_index != 0:
            continue
        for box in theirs:
            iou = _bbox_iou(face.bbox, box)
            if iou >= best_iou:
                best, best_iou = face, iou
    return best


def _move_trained_attachment(
    vault, run: dict, old_shas: Collection[str], new_sha: str
) -> None:
    """Attach *new_sha* to the run's set or character, and none of *old_shas*.

    Every other attachment each model carries is kept, and the move is one
    writer task, so an edit made while the run finishes is not undone. A run of
    neither a set nor a character attaches nothing.
    """
    if run.get("character_id") is not None:
        entity = (ENTITY_CHARACTER, run["character_id"])
    elif run.get("set_id") is not None:
        entity = (ENTITY_SET, run["set_id"])
    else:
        return
    move_attachment(vault, entity, old_shas, new_sha)


def _take_holding(run_dir: str, names: set[str], sha256: str) -> Optional[str]:
    """The ``take-<n>`` folder of a run that holds a shelf copy's file, or None.

    Compared by content, because every take writes the same names again.
    """
    for folder in sorted(Path(run_dir).glob("take-*")):
        for path in (folder / name for name in names):
            if path.is_file() and file_digest(str(path)) == sha256:
                return folder.name
    return None


def _brought_in(hub, run_dir: str, run_id: int, folder_id: int) -> set[str]:
    """The files of a run folder that the shelf holds already, under their names.

    Some are there after an import that was cut short, as when the app closed.
    Compared by content, because a run trained longer writes a name again.
    """
    names = set()
    for row in hub.fetchall(
        "SELECT mf.relpath, m.sha256 FROM model_file mf "
        "JOIN model m ON m.id = mf.model_id "
        "WHERE mf.model_folder_id = ? AND m.training_run_id = ?",
        (folder_id, run_id),
    ):
        name = os.path.basename(row["relpath"])
        path = os.path.join(run_dir, name)
        if os.path.isfile(path) and file_digest(path) == row["sha256"]:
            names.add(name)
    return names


def _stack_to_join(hub, run_id: int) -> dict:
    """Where the importer adds a run's next files: the stack its models are in,
    after the last of them. Empty when none of them is in a stack.
    """
    stack = hub.fetchone(
        "SELECT stack_id, MAX(stack_position) AS last FROM model "
        "WHERE training_run_id = ? AND stack_id IS NOT NULL "
        "GROUP BY stack_id ORDER BY COUNT(*) DESC, stack_id DESC LIMIT 1",
        (run_id,),
    )
    if stack is None:
        return {}
    return {
        "stack_id": stack["stack_id"],
        "first_position": (stack["last"] or 0) + 1,
    }


def _uncovered_run_lora(hub, run_id: int):
    """The LoRA of a trained run whose stack has no cover: its final, or its
    highest step without one (``id``, ``sha256``).

    The stack has none when the import's first file was already on the shelf:
    that row keeps the stack it was in.
    """
    return hub.fetchone(
        "SELECT id, sha256 FROM model WHERE training_run_id = ? "
        "ORDER BY training_step IS NOT NULL, training_step DESC, id DESC LIMIT 1",
        (run_id,),
    )


def _settle_trained_cover(vault, info: dict, stack_id: int) -> Optional[str]:
    """Make the step chosen while the run trained its stack's cover, and attach
    the cover to the job's character or set.

    What a trained run's import does once its files are on the shelf. Running it
    again changes nothing: a chosen step already the cover is not moved, and an
    attachment already made is kept.

    Args:
        vault: The vault whose hub holds the stack.
        info: The run's fields (``id``, ``uuid``, ``name``, ``set_id``,
            ``character_id``).
        stack_id: The ``adapter_stack`` the run's import made.

    Returns:
        The cover's ``sha256``, or None when the run has no model to attach.
    """
    hub = vault._hub
    members = hub.fetchall(
        "SELECT id, training_step, stack_position FROM model WHERE stack_id = ? "
        "ORDER BY stack_position",
        (stack_id,),
    )
    cover = next((m for m in members if m["stack_position"] == 0), None)
    # The row is read again: the one the worker claimed predates a step chosen
    # in the live view.
    run = training_runs.get_run_by_uuid(hub, info["uuid"]) if info.get("uuid") else None
    chosen = run.get("cover_step") if run else None
    if chosen is not None:
        final_step = run.get("total_steps")
        picked = next(
            (
                m
                for m in members
                if m["training_step"] == chosen
                or (m["training_step"] is None and chosen == final_step)
            ),
            None,
        )
        if picked is None:
            # The final's step: the final kept another stack, and is the
            # cover `_uncovered_run_lora` finds below.
            if chosen != final_step:
                logger.warning(
                    "Step %s chosen as the cover of %s has no imported checkpoint "
                    "(pruned by the trainer?); the final stays the cover.",
                    chosen,
                    info.get("name"),
                )
        elif cover is None or picked["id"] != cover["id"]:
            set_cover(hub, stack_id, picked["id"])
            cover = picked
    if cover is None:
        cover = _uncovered_run_lora(hub, info["id"])
    if cover is None:
        logger.warning(
            "The cover of %s did not import; no LoRA is attached to the job's "
            "character or set.",
            info.get("name"),
        )
        return None
    cover_row = hub.fetchone("SELECT sha256 FROM model WHERE id = ?", (cover["id"],))
    if cover_row is None:
        # The files have landed, so do not fail the run for a row that vanished
        # after the import: the cover just has no hash to attach.
        logger.warning(
            "Cover model %s of %s landed but its row is gone; its hash is not "
            "attached to the job's character or set.",
            cover["id"],
            info.get("name"),
        )
        return None
    _move_trained_attachment(vault, info, (), cover_row["sha256"])
    return cover_row["sha256"]


def _load_search_models(
    engine: InferenceEngine, stop_requested: Callable[[], bool]
) -> None:
    """Load the engine's CLIP and SBERT on a CPU host, where searches encode.

    Left to the first search after start-up, the load ran on that request's
    thread, behind any model the worker was building, and could pass the
    app's 60 s request limit. Called before the engine is published, so no other
    model load runs beside it.

    Not on CUDA, where the load would take VRAM the GPU arbiter has not granted,
    nor on Metal, whose searches use CPU copies that load anyway. A model that
    fails here is logged and stays unloaded; the first search that needs it
    tries the load again, as it did before.

    A first start downloads both here, so neither is begun once
    *stop_requested* says the library is closing: the close waits for them.
    """
    if normalise_device(engine.device) != CPU or engine.query_encoders is not None:
        return
    for label, service in (
        ("CLIP", engine.clip_service),
        ("SBERT", engine.sbert_service),
    ):
        if stop_requested():
            return
        try:
            service.ensure_ready()
        except Exception:
            logger.exception(
                "Could not load %s for search at start-up; the first search "
                "that needs it will try again",
                label,
            )


class Vault:
    AGGRESSIVE_UNLOAD_INTERVAL = 180

    def __enter__(self):
        # Allow use as a context manager for robust cleanup
        return self

    def __exit__(self, _, __, ___):
        self.close()

    """
    Represents a vault for storing images and metadata.

    The vault contains a database that manages a SQLite database and stores the vault description in the metadata table.
    """

    def __init__(
        self,
        image_root: str,
        description: Optional[str] = None,
        server_config_path: Optional[str] = None,
        path_mapper=None,
        disable_background_workers: bool = False,
        planner_finders: Optional[Collection[TaskType]] = None,
        force_cpu: bool = False,
        fast_captions: bool = False,
        daily_snapshots_enabled: bool = True,
        insightface_model_pack: str = "buffalo_l",
        scrapheap_retention_days: Optional[int] = DEFAULT_RETENTION_DAYS,
        scrapheap_retention_reduced_at: Optional[datetime.datetime] = None,
        db_filename: Optional[str] = None,
        ghost_retention: str = DEFAULT_GHOST_RETENTION,
    ):
        """
        Initialize a Vault instance.

        Args:
            db_path (str): Path to the SQLite database file.
            image_root (Optional[str]): Path to the image root directory.
            description (Optional[str]): Description of the vault.
            disable_background_workers (bool): When True, the TaskRunner,
                WorkPlanner and ReferenceFolderWatcher are not started and
                no models are ever loaded.  Intended for read-only deployments
                where all processing is already complete.
            planner_finders (Optional[Collection[TaskType]]): Register only
                these finders with the work planner; ``None`` registers all of
                them. A restricted vault also builds no inference engine, so a
                model finder kept in the set registers but never queues work:
                the import routes refuse unless FACE_EXTRACTION is registered,
                and an e2e run must not load models. Only the e2e backend sets
                it (``e2e_planner_finders``, under ``enable_test_hooks``).
            db_filename (Optional[str]): Name of the database file inside
                *image_root*. ``None`` takes it from the hub registration when
                the vault is opened through one, which is what puts a library
                still on its first import onto the temporary name without any
                caller having to know. Falls back to ``vault.db``.
        """
        registered_hub = getattr(image_root, "hub", None)
        registered_library = getattr(image_root, "library", None)
        self.image_root = str(image_root)
        logger.debug(f"Image root: {self.image_root}")
        assert self.image_root is not None, "image_root cannot be None"
        logger.debug(f"Using image_root: {self.image_root}")
        # Creation only: existing directories keep their modes, whatever they
        # are - the user may deliberately share their image folder with a media
        # server or sync agent. Not makedirs(mode=0o700): since Python 3.7 that
        # mode reaches only the LEAF, so intermediates of a deep new image_root
        # came out 0775 under Ubuntu's umask 002 and the guarded open then
        # refused the namespace the app itself had just created (W21).
        mkdir_private(Path(self.image_root))
        assert os.path.exists(self.image_root), (
            f"Image root path does not exist: {self.image_root}"
        )

        # The registration is the single source of truth for which file this
        # library's database is: a first import runs against the temporary
        # name and the promotion renames it. Reading it here means start-up,
        # the library switch and the switch's own recovery path all open the
        # right file without passing the name around.
        if db_filename is None:
            db_filename = (
                registered_library.vault_filename
                if registered_library is not None
                else VAULT_FILENAME
            )
        self._db_path = os.path.join(self.image_root, db_filename)
        if registered_hub is not None and registered_library is not None:
            from pixlstash.hub.bootstrap import (
                finalize_library_connection,
                prevalidate_opened_library,
            )

            # The engine's connect hook legitimately creates WAL/SHM before
            # verification. That is handled inside the guard now, for every
            # caller, rather than by this one site opting out of a directory
            # check the other three still paid for.
            location_guard = TrustedSQLiteLocation.open(
                self._db_path,
                create=not os.path.exists(self._db_path),
            )
            self.db = VaultDatabase(
                self._db_path,
                location_guard=location_guard,
                pre_migration_hook=lambda connection: prevalidate_opened_library(
                    connection, registered_library
                ),
                post_migration_hook=lambda connection: finalize_library_connection(
                    registered_hub, registered_library, connection
                ),
            )
        else:
            self.db = VaultDatabase(self._db_path)
        self.set_description(description or "")

        self.snapshot_service = SnapshotService(self)
        self.snapshot_service.settle_unlisted_files()
        self.restore_service = RestoreService(self)
        # The server's AuthService, attached by ``Server.__init__`` once it has
        # been constructed (it takes ``self.db``, so it cannot exist yet here).
        # The restore path needs it: a full restore replaces the database file,
        # which invalidates every piece of authentication state held in memory
        # (see AuthService.reset_after_restore and §18.5). Stays ``None`` for a
        # Vault built without a Server - tests, the CLI tools - and the restore
        # path treats that as "nothing to reset".
        self.auth_service = None

        self._engine: InferenceEngine | None = None
        # Two imports can both find no engine; one builds it, the other waits.
        self._engine_build_lock = threading.Lock()
        self._force_cpu = force_cpu
        self._fast_captions = fast_captions
        self._insightface_model_pack = insightface_model_pack
        self._last_aggressive_unload_at = 0.0
        # Two progress polls can reach the sweep at once; one queues it.
        self._aggressive_unload_lock = threading.Lock()
        self._idle_release_stop = threading.Event()
        self._idle_release_thread: threading.Thread | None = None
        self._keep_models_in_memory = True
        self._max_vram_gb = None
        self._wd14_tagger_enabled = False
        self._pixlstash_tagger_enabled = True
        self._wd14_threshold = None
        self._pixlstash_tagger_threshold_offset = None
        self._tagger_settings: dict | None = None
        self._undesired_tags: list[str] = []
        # Single-entry memo for resolve_anomaly_apply_thresholds: (key, resolved_map),
        # keyed on (meta_path, offset, default_threshold) so it self-invalidates when any
        # of those move. Declared before the disable_background_workers early-return so
        # both modes carry it.
        self._anomaly_apply_thresholds_memo: tuple | None = None
        self._server_config_path = server_config_path
        self._disable_background_workers = disable_background_workers
        self._planner_finders = (
            frozenset(planner_finders) if planner_finders is not None else None
        )
        self._daily_snapshots_enabled: bool = daily_snapshots_enabled
        # Scrapheap auto-purge retention window (days) or None = "Never", plus
        # the instant it was last LOWERED (puts a +1 day floor under EVERY
        # picture's purge deadline, however old). See scrapheap_service.
        # Defaults to None: auto-purge stays off until the user turns it on.
        self._scrapheap_retention_days: Optional[int] = scrapheap_retention_days
        self._scrapheap_retention_reduced_at: Optional[datetime.datetime] = (
            scrapheap_retention_reduced_at
        )
        # The hub this vault was opened through, and which library it is, or
        # None for both (the CLI tools, most tests). The purge needs them:
        # ghosts live in the hub, ``deleted_file_log`` does not reach across,
        # and a ghost is scoped to the library whose vault holds its cover
        # (§B4).
        self._hub = registered_hub
        self._library_uuid: Optional[str] = getattr(registered_library, "uuid", None)
        # What the reference-folder checks compare with, kept until it changes:
        # see _own_folder_checks and reference_folder_roots.
        self._own_folder_cache: Optional[tuple] = None
        self._root_checks: tuple = (None, {})
        self._root_keys: dict[str, tuple] = {}
        self._missing_roots: tuple[str, ...] = ()
        # Built after the hub and library are known: training runs live in the
        # hub, scoped to this library.
        self.training_service = self._build_training_service(disable_background_workers)
        self._ghost_retention: str = ghost_retention

        self._planner_watchers = {}
        self._planner_watchers_lock = threading.Lock()
        self._changed_tags_notify_lock = threading.Lock()
        self._changed_tags_pending_ids: set[int] = set()
        self._changed_tags_flush_timer: threading.Timer | None = None
        self._changed_tags_flush_delay_s = 2.0
        self._event_listeners = []
        self._event_listeners_lock = threading.Lock()
        # Character-likeness rankings shared by the pages of one grid load
        # (#2870). Every event in notify() may invalidate it.
        self.likeness_rankings = LikenessRankingCache()
        self._path_mapper = path_mapper
        # Bridges an interactive tag edit that NULLs a smart_score to the immediate,
        # origin-stamped grid refresh emitted when its background rescore lands - so the
        # edited card updates in place instead of waiting for the whole backfill to drain
        # (see _on_task_completed's SmartScoreTask branch). Created before the
        # disable_background_workers early-return because the mutation handlers that
        # record into it run in both modes.
        self.interactive_rescore_registry = InteractiveRescoreRegistry()

        if disable_background_workers:
            logger.info(
                "disable_background_workers=True: TaskRunner, WorkPlanner and "
                "ReferenceFolderWatcher will not be started. No models will be loaded."
            )
            self._task_runner = None
            self._planner_work_finders = {}
            self._work_planner = None
            self._ref_folder_watcher = None
            self._model_folder_watcher = None
            self._closed = False
            self._started = False
            return

        # The machine's one VRAM arbiter. It outlives this vault: a library
        # switch builds a new vault and the leases ComfyUI holds stay put.
        self._arbiter = arbiter()
        self._arbiter.set_pixlstash_on_gpu(not force_cpu)
        # Lease ids PixlStash made room for, each holding the planner.
        self._yield_holds: set[str] = set()
        self._cuda_suspend_task: Optional[DeviceReleaseTask] = None
        self._task_runner = TaskRunner(
            name="vault-task-runner",
            num_workers=worker_config.NUM_WORKERS,
            # So a GPU out-of-memory retry can raise a toast instead of only a
            # log line. Bound method, like the finders' notifier below.
            notifier=self.notify,
            resource_arbiter=self._arbiter,
        )
        self._planner_work_finders = WorkPlanner.work_finders(
            database=self.db,
            engine_getter=lambda: self._engine,
            image_root=self.image_root,
            path_mapper=path_mapper,
            # So a regenerated thumbnail can announce itself. Passed as the bound
            # method rather than the vault, to keep the finders' surface to what
            # they actually use.
            notifier=self.notify,
            # The two sweeps that move vanished pictures to the Scrapheap revoke
            # their share links on the spot: a link does not follow a picture
            # into the Scrapheap.
            revoke_share_links=self.revoke_share_links,
            # The purge judges a missing file by the library folder holding it.
            reference_folder_roots=lambda: self.reference_folder_roots(validated=False),
            reference_folder_mount_points=self.reference_folder_mount_points,
            # A regenerated thumbnail is served, so it reads only contained files.
            library_picture_path=self.library_picture_path,
            # The reference scan refuses a link into any of these.
            open_picture=self.open_picture,
            # The reference scan refuses a folder that leads into one of these.
            own_folders=self.own_folders,
        )
        # A picture is held while its library folder is unreachable, judged by
        # the same folders as the purge, so a picture is held exactly when the
        # purge keeps it.
        self.db.unprocessable_images.use_library_locations(
            lambda: (
                (self.image_root, *self.reference_folder_roots(validated=False)),
                self.reference_folder_mount_points(),
            )
        )
        # A picture that moved is not missing; by the root the stages read from.
        self.db.unprocessable_images.use_moves(
            partial(self.db.picture_moved_from, self.image_root)
        )
        from pixlstash.tasks import (
            TaskType,
            EnsureGfsSnapshotFinder,
            ScrapheapRetentionPurgeFinder,
            TagHealthAutoRebuildFinder,
        )

        self._planner_work_finders[TaskType.GFS_SNAPSHOT] = EnsureGfsSnapshotFinder(
            vault=self
        )
        # Needs a full Vault to read the retention settings (and to notify on
        # purge); same reason GFS_SNAPSHOT is registered here rather than in
        # WorkPlanner.work_finders().
        self._planner_work_finders[TaskType.SCRAPHEAP_RETENTION_PURGE] = (
            ScrapheapRetentionPurgeFinder(vault=self)
        )
        # Needs a full Vault (not just `database`) to reach its service
        # layer's vault-facing wrapper (start_rebuild), same reason
        # GFS_SNAPSHOT is registered here rather than in
        # WorkPlanner.work_finders().
        self._planner_work_finders[TaskType.TAG_HEALTH_AUTO_REBUILD] = (
            TagHealthAutoRebuildFinder(vault=self)
        )
        # Needs a full Vault to resolve the tagger's per-label acceptance thresholds
        # (meta.json path + user threshold offset) for the anomaly penalty; same reason
        # as the two finders above.
        from pixlstash.tasks.missing_smart_score_finder import MissingSmartScoreFinder

        self._planner_work_finders[TaskType.SMART_SCORE] = MissingSmartScoreFinder(
            vault=self
        )
        # Repairs the one window the hub/vault split opened: a penalised-tag
        # weight change commits its setting to the hub and its score
        # invalidation to the vault, and those cannot share a transaction. The
        # settings handler records the invalidation durably first and applies it
        # inline; this finder is what completes it if the process died in
        # between. Registered here, like the finders above, because it needs the
        # Vault rather than just the database.
        from pixlstash.tasks.pending_score_invalidation_finder import (
            PendingScoreInvalidationFinder,
        )

        self._planner_work_finders[TaskType.PENDING_SCORE_INVALIDATION] = (
            PendingScoreInvalidationFinder(vault=self)
        )
        self._model_folder_watcher = None
        # The one finder here that works on the HUB rather than on this vault:
        # a model folder is a fact about the machine, so the checkpoints it
        # registers are shared by every library. Registered only when the vault
        # was opened through a hub registration (a Vault built without one - the
        # CLI tools, most tests - has no hub to reach), and harmless in the
        # multi-library case because only one vault is live at a time.
        if registered_hub is not None:
            # Every permanent delete of a picture row, on whatever path, leaves
            # its instance hash in ``pending_ghost_cascade`` (a vault trigger,
            # migration 0117), and this finder is what runs the covered-ghost
            # cascade over them (§B4). Hub-only because ghosts live in the hub;
            # a hubless vault keeps the queue until a hub opens it.
            from pixlstash.tasks.ghost_cascade_finder import GhostCascadeFinder

            self._planner_work_finders[TaskType.GHOST_CASCADE] = GhostCascadeFinder(
                vault=self
            )
            from pixlstash.tasks.missing_checkpoint_hash_finder import (
                MissingCheckpointHashFinder,
            )

            self._planner_work_finders[TaskType.CHECKPOINT_HASH] = (
                MissingCheckpointHashFinder(hub=registered_hub)
            )
            # The watched Downloads folder, a hub fact for the same reason.
            self._planner_work_finders[TaskType.DOWNLOADS_INTAKE] = (
                DownloadsIntakeFinder(hub=registered_hub, notifier=self.notify)
            )
            # And the model folders themselves: rescanned when a model file in
            # one changes, and every ten minutes besides. There is no Rescan.
            self._model_folder_watcher = ReferenceFolderWatcher(
                on_folder_changed=self._on_model_folder_fs_changed,
                extensions=frozenset(SHELF_MODEL_SUFFIXES),
                # A download writes for minutes; one scan after it goes quiet.
                debounce_s=5.0,
            )
            self._planner_work_finders[TaskType.MODEL_FOLDER_SCAN] = (
                ModelFolderScanFinder(
                    hub=registered_hub,
                    watcher=self._model_folder_watcher,
                    notifier=self.notify,
                )
            )
            # The workflow-card backfill (§B2). Hub-only in the strongest sense:
            # it reads stored documents and never a picture, so it keys the
            # recipes of libraries that are not even attached, and the pictures
            # a trimmed library no longer has still have their workflow.
            from pixlstash.tasks.workflow_card_backfill_finder import (
                WorkflowCardBackfillFinder,
            )

            self._planner_work_finders[TaskType.WORKFLOW_CARD_BACKFILL] = (
                WorkflowCardBackfillFinder(hub=registered_hub, vault=self)
            )
            # The cut-over (#1623): saved recipes naming a card are put on the
            # workflow it became. Needs the hub's `workflow_key_successor`.
            self._planner_work_finders[TaskType.SAVED_RECIPE_CONVERT] = (
                MissingSavedRecipeWorkflowFinder(vault=self)
            )
            # And the workflow library's store is the hub too, so the ComfyUI
            # extraction can file a picture's graph where it outlives the
            # picture (§B3). Replaces the hubless finder work_finders() built:
            # that one still extracts ComfyUI metadata, on the pre-B3
            # `comfyui_models IS NULL` predicate -- it is only the WORKFLOW scan
            # it cannot do, because without a hub there is nowhere to file a
            # graph.
            from pixlstash.tasks.missing_comfyui_extraction_finder import (
                MissingComfyUIExtractionFinder,
            )

            self._planner_work_finders[TaskType.COMFYUI_EXTRACTION] = (
                MissingComfyUIExtractionFinder(
                    database=self.db,
                    image_root=self.image_root,
                    hub=registered_hub,
                    library_uuid=self._library_uuid,
                    vault=self,
                )
            )
            # Replaces the hubless one too: the scan checks each watch folder
            # against the libraries, which only the hub lists.
            from pixlstash.tasks.missing_watch_folder_import_finder import (
                MissingWatchFolderImportFinder,
            )

            self._planner_work_finders[TaskType.WATCH_FOLDERS] = (
                MissingWatchFolderImportFinder(database=self.db, vault=self)
            )
            # A training run's previews are files in its folder, so nothing
            # else finds their faces; the live view scores them against the
            # run's character (#2522).
            if self._library_uuid:
                from pixlstash.tasks.training_preview_faces_finder import (
                    TrainingPreviewFacesFinder,
                )

                self._planner_work_finders[TaskType.TRAINING_PREVIEW_FACES] = (
                    TrainingPreviewFacesFinder(
                        hub=registered_hub,
                        library_uuid=self._library_uuid,
                        image_root=self.image_root,
                        engine_getter=lambda: self._engine,
                    )
                )
        if self._planner_finders is not None:
            self._planner_work_finders = {
                task_type: finder
                for task_type, finder in self._planner_work_finders.items()
                if task_type in self._planner_finders
            }
        self._work_planner = WorkPlanner(
            task_runner=self._task_runner,
            task_finders=self._planner_work_finders,
        )
        self._task_runner.add_task_complete_callback(self._on_task_completed)
        self._task_runner.add_task_complete_callback(
            self._work_planner.on_task_complete
        )
        # Last, so a staged import keeps the library until the callbacks above
        # have announced it.
        self._task_runner.add_task_complete_callback(self._release_import_lease)

        self._ref_folder_watcher = ReferenceFolderWatcher(
            on_folder_changed=self._on_reference_folder_fs_changed,
        )
        self._closed = False
        self._started = False

    def ensure_ready(self, load_search_models: bool = False):
        """Initialise the picture tagger so the planner can process work immediately.

        The server boots it on a background thread (:meth:`start_engine_build`).
        Call it before work that needs the engine without waiting on a worker,
        as a one-shot import does. Tests that do not need the tagger can skip
        it.

        On Metal this blocks for a few seconds while the CPU query encoders
        load; see :meth:`_create_engine`.

        Args:
            load_search_models: Also load CLIP and SBERT before the engine is
                published, on a CPU host. The start-up build asks for it; see
                :func:`_load_search_models`.
        """
        if self._disable_background_workers or self._planner_finders is not None:
            return
        with self._engine_build_lock:
            # stop() releases the engine under this lock, so a build that is
            # already running is released there, before the next library
            # starts. One that would start after the close must not run.
            if self._closed or self._engine:
                return
            engine = self._create_engine()
            if load_search_models:
                _load_search_models(engine, lambda: self._closed)
            self._engine = engine
            self._bind_engine_services()
            self._reapply_engine_settings()

    def start_engine_build(self) -> threading.Thread:
        """Build the inference engine on a background thread.

        The server boots with this so it answers while the build runs. On a
        first start the build downloads the taggers, which can take longer
        than the desktop app waits for an answer. The planner's model finders
        queue nothing until the engine is published, so no other model load
        runs beside the build.

        A failed build is logged and the library serves without tagging,
        descriptions, face extraction or embeddings, as after a library switch
        whose build failed. The next import that brings pictures in, or the
        next restart, builds it again.

        Returns:
            The started build thread.
        """
        thread = threading.Thread(
            target=self._build_engine_in_background,
            name="engine-build",
            daemon=True,
        )
        thread.start()
        return thread

    def start(self) -> None:
        """Start background workers.

        Must be called once after configuration is complete (e.g. from
        ``Server.lifespan``).  Idempotent: subsequent calls are no-ops.
        When ``disable_background_workers=True`` it only gives older cluster
        picks their reference set.
        """
        if self._started:
            return
        # Before any reader or background task asks for a person's reference;
        # with or without workers, as training reads only the link.
        face_clusters.link_picked_clusters(self)
        if self._disable_background_workers:
            return
        # A trainer that outlived the restart gets its card before PixlStash's
        # own GPU workers start, so none of them loads a model under it.
        self.training_service.adopt_live_runs()
        self._task_runner.start()
        self._work_planner.start()
        self._arbiter.add_yielder(self._yield_gpu)
        self._arbiter.add_listener(self._on_resource_lease)
        self._arbiter.set_suspender(self._queue_cuda_suspend)
        self._ref_folder_watcher.start()
        self._start_existing_folder_watches()
        if self._model_folder_watcher is not None:
            self._model_folder_watcher.start()
        # Reconcile before the training worker starts: a trainer that survived a
        # restart is re-attached (or finalized, if it died) before the worker can
        # claim a queued job and ask the arbiter for the card. The yielder is
        # registered above, so the arbiter can move PixlStash's GPU work off the
        # card for either.
        self.training_service.reconcile_on_startup()
        self.training_service.start()
        self._idle_release_thread = threading.Thread(
            target=self._idle_release_loop, name="idle-model-release", daemon=True
        )
        self._idle_release_thread.start()
        self._started = True

    def _create_engine(self) -> InferenceEngine:
        """Build the inference engine, with its CPU query encoders loaded.

        The caller publishes the result to ``self._engine`` only after this
        returns, and that order is the point. The planner's model finders queue
        nothing while ``self._engine`` is ``None``, so loading the copies here
        (Metal hosts only) runs no other model load beside them, even at boot,
        where ``Server.__init__`` has already started the planner. A load beside
        another one races transformers' and accelerate's imports. See
        ``inference/cpu_query_encoders.py``.

        Returns:
            The engine, ready to publish.
        """
        engine = InferenceEngine.create(
            image_root=self.image_root,
            force_cpu=self._force_cpu,
            fast_captions=self._fast_captions,
            max_vram_gb=self._max_vram_gb,
            wd14_enabled=self._wd14_tagger_enabled,
            pixlstash_tagger_enabled=self._pixlstash_tagger_enabled,
            wd14_threshold=self._wd14_threshold,
            pixlstash_tagger_threshold_offset=self._pixlstash_tagger_threshold_offset
            or 0.0,
            keep_models_in_memory=self._keep_models_in_memory,
            insightface_model_pack=self._insightface_model_pack,
            tagger_settings=self._tagger_settings,
            stop_requested=lambda: self._closed,
        )
        if engine.query_encoders is not None and not self._closed:
            engine.query_encoders.load()
        return engine

    def _build_engine_in_background(self) -> None:
        """Run :meth:`ensure_ready` for :meth:`start_engine_build`, then wake the planner."""
        started = time.perf_counter()
        try:
            self.ensure_ready(load_search_models=True)
        except KeyboardInterrupt:
            # huggingface_hub stops its own download on Ctrl-C and raises this
            # here, on the build thread. The server is stopping too.
            logger.info("A model download was stopped by Ctrl-C.")
            return
        except Exception:
            logger.exception(
                "Could not build the inference engine after %.1fs; the library "
                "serves without tagging, descriptions, face extraction or "
                "embeddings until an import or a restart builds it again",
                time.perf_counter() - started,
            )
            return
        # Closed while it built: the close releases the engine, not the planner.
        if self._engine is None or self._closed:
            return
        logger.info(
            "[boot] inference engine ready (models loaded): %.3fs",
            time.perf_counter() - started,
        )
        # The planner swept while there was no engine and queued no model work.
        self.wake()

    def _reapply_engine_settings(self) -> None:
        """Push the stored settings into the engine just published.

        The engine reads the settings when its build starts. A setter that ran
        during the build found no engine and only stored its value. Each setter
        stores its value before it looks for the engine, so a change made while
        the engine is published reaches it either there or here.
        """
        engine = self._engine
        if engine is None:
            return
        # Tagger settings first: a per-tagger setter called after them is newer.
        if self._tagger_settings is not None:
            engine.set_tagger_settings(self._tagger_settings)
        engine.set_keep_models_in_memory(self._keep_models_in_memory)
        engine.set_max_vram_usage_gb(self._max_vram_gb)
        engine.set_undesired_tags(self._undesired_tags)
        engine.set_wd14_tagger_enabled(self._wd14_tagger_enabled)
        engine.set_pixlstash_tagger_enabled(self._pixlstash_tagger_enabled)
        wd14_threshold = self._wd14_threshold
        engine.set_wd14_threshold(
            wd14_threshold if wd14_threshold is not None else 0.85
        )
        offset = self._pixlstash_tagger_threshold_offset
        engine.set_pixlstash_tagger_threshold_offset(
            offset if offset is not None else 0.0
        )

    def _bind_engine_services(self) -> None:
        """Inject the engine's service instances into registry plugins.

        Built-in tagger plugins (WD14, PixlStash Tagger, Florence-2) have their
        own ``_service`` attribute that stays ``None`` on the registry instance
        because the engine creates its own dedicated service objects.  Binding
        those services here makes ``plugin.is_loaded()`` reflect reality so the
        Settings UI shows the correct loaded state.
        """
        if self._engine is None:
            return
        mgr = get_tagger_plugin_manager()
        bindings = [
            ("wd14", self._engine.wd14_service),
            ("pixlstash_tagger", self._engine.pixlstash_tagger_service),
            ("florence2", self._engine.florence_service),
        ]
        for plugin_name, service in bindings:
            plugin = mgr.get_plugin(plugin_name)
            if (
                plugin is not None
                and service is not None
                and hasattr(plugin, "bind_service")
            ):
                plugin.bind_service(service)

    def emit_event(self, event_type: EventType, data=None):
        """Emit an event to all registered listeners and wake the work planner.

        Alias for ``notify()`` used by the service layer.

        Args:
            event_type: The event type to emit.
            data: Optional data payload.
        """
        self.notify(event_type, data)

    def notify(self, event_type: EventType, data=None):
        """
        Notify all relevant workers for a given event type.

        Example:
            vault.notify(Vault.VaultEventType.NEW_PICTURE)
        """
        # Waking the planner means "there may be work to pick up". A VRAM_OOM is
        # the opposite statement - the GPU is full - and waking on it would send
        # the planner looking for more GPU work three times per failing task, at
        # the one moment there is no room for any. A RESOURCE_LEASE is the same
        # kind of statement, and arrives on every heavy lease's state change.
        if (
            event_type not in (EventType.VRAM_OOM, EventType.RESOURCE_LEASE)
            and self._work_planner
            and self._work_planner.is_running()
        ):
            self._work_planner.wake()
        self.likeness_rankings.on_event(event_type, data)
        with self._event_listeners_lock:
            listeners = list(self._event_listeners)
        for listener in listeners:
            try:
                listener(event_type, data)
            except Exception as exc:
                logger.warning("Event listener failed for %s: %s", event_type, exc)

    def wake(self) -> None:
        """Wake the work planner without emitting an event.

        This preserves compatibility with older call sites that used
        ``vault.wake()`` to resume background work after DB mutations.
        """
        if self._work_planner and self._work_planner.is_running():
            self._work_planner.wake()

    def add_event_listener(self, listener):
        """Register a callback to be invoked when vault events occur."""
        if not callable(listener):
            raise ValueError("listener must be callable")
        with self._event_listeners_lock:
            if listener not in self._event_listeners:
                self._event_listeners.append(listener)

    # -------------------------------------------------------------------------
    # Reference folder filesystem watching
    # -------------------------------------------------------------------------

    def _start_existing_folder_watches(self) -> None:
        """Start filesystem watches for all reference folders already in the DB."""
        if self._ref_folder_watcher is None:
            return
        from pixlstash.db_models.reference_folder import ReferenceFolder
        from pixlstash.utils.path_mapper import PathMapper

        effective_mapper = (
            self._path_mapper if self._path_mapper is not None else PathMapper()
        )

        def fetch(session: Session) -> list[ReferenceFolder]:
            return list(session.exec(select(ReferenceFolder)).all())

        try:
            folders = self.db.run_task(fetch, priority=DBPriority.IMMEDIATE)
        except Exception as exc:
            logger.warning("Could not fetch reference folders for FS watching: %s", exc)
            return

        # The library's own root is watched under the id None, the same key
        # layout_move_service.layout_roots gives it. A rename the owner makes
        # in the laid-out tree is otherwise a row the purge sweep deletes.
        try:
            self._ref_folder_watcher.watch_folder(None, self.image_root)
        except Exception as exc:
            logger.warning(
                "Could not start FS watch for the library root %s: %s",
                self.image_root,
                exc,
            )

        for rf in folders:
            # The same check the roots are read through: a restored row of "/"
            # must not put an FS watch on the whole disk.
            refusal = validate_reference_root(rf.folder)
            if refusal:
                logger.warning(
                    "Not watching reference folder %s: %s", rf.folder, refusal
                )
                continue
            try:
                resolved = effective_mapper.resolve(rf.folder)
                self._ref_folder_watcher.watch_folder(rf.id, resolved)
            except Exception as exc:
                logger.warning(
                    "Could not start FS watch for reference folder %d (%s): %s",
                    rf.id,
                    rf.folder,
                    exc,
                )

    def reference_folder_roots(
        self, *, validated: bool = True, trust_missing_folders: bool = False
    ) -> tuple[str, ...]:
        """Return the roots pictures may legitimately live under besides image_root.

        Each configured reference folder contributes its stored (host-side)
        path and, when a path mapper is configured, its mapped
        (container-side) form: stored ``Picture.file_path`` values are written
        under the mapped form in Docker deployments, while the
        ``reference_folder`` row keeps the host form.

        **A read failure raises; it is never an empty answer.** The two things
        this list is used for want opposite behaviour from the same value:
        :func:`~pixlstash.services.scrapheap_service.remove_picture_files`
        treats it as an *allowlist* of places a purge may delete from, where
        empty is safe, while the folder-export destination check treats it as
        a *blocklist* of places nothing may be written to, where empty silently
        permits what it exists to refuse
        (#1177 item 59). Returning ``()`` on error therefore fails closed for
        one caller and open for the other. Only the caller knows which
        direction is safe, so the error is made distinguishable from "no
        reference folders are configured" and the allowlist caller is the one
        that catches it.

        Args:
            trust_missing_folders: Only for serving a thumbnail or another
                bitmap already built from a picture, which never reads the
                original. A folder that was missing at a look less than
                :data:`MISSING_REFERENCE_FOLDER_RECHECK_S` ago is then not
                looked up again. Every other caller (a delete, a read of the
                original) leaves it False and has each folder looked up.
            validated: True (the default) drops any row that fails
                :func:`~pixlstash.utils.reference_folder_validator.validate_reference_root`
                or that leads into or holds one of :meth:`own_folders`,
                for the allowlists: a root that may not exist is not one a
                delete or a serve may follow a path into. False keeps every
                row, for the blocklists and the "is this location reachable"
                verdicts, where dropping an invalid row would shrink the
                protection - a restored root of ``/`` must still block an
                export into it and still count as a place a missing file
                may be unreachable from.

        Returns:
            The root directories; an empty tuple only when no reference folder
            is configured.

        Raises:
            LibraryRootsUnavailable: The folder list could not be read.
        """
        from pixlstash.db_models.reference_folder import ReferenceFolder

        def fetch(session: Session) -> list[str]:
            return [
                row.folder
                for row in session.exec(select(ReferenceFolder)).all()
                if row.folder
            ]

        try:
            folders = self.db.run_immediate_read_task(fetch)
        except Exception as exc:
            logger.warning(
                "Could not read the reference folders of %s; refusing to "
                "answer rather than reporting none, because an empty answer "
                "reads as 'nothing to protect' to some callers: %s",
                self.image_root,
                exc,
            )
            raise LibraryRootsUnavailable(
                f"Could not read the reference folders of {self.image_root}: {exc}"
            ) from exc

        if not validated:
            return self._judge_reference_folders(folders, None, {}, False, False)
        try:
            own = self._own_folder_checks()[1]
            known = self._root_checks[1] if self._root_checks[0] is own else {}
            return self._judge_reference_folders(
                folders, own, known, trust_missing_folders, True
            )
        except _OwnFoldersChanged as changed:
            logger.info(
                "PixlStash's folder %s changed on disk since it was looked up; "
                "looking PixlStash's folders up again",
                changed,
            )
            self._own_folder_cache = None
            # Believed as they are now looked up, so this cannot repeat.
            return self._judge_reference_folders(
                folders, self._own_folder_checks()[1], {}, trust_missing_folders, False
            )

    def _judge_reference_folders(
        self,
        folders: list[str],
        own: Optional[OwnFolders],
        known: dict,
        trust_missing: bool,
        verify: bool,
    ) -> tuple[str, ...]:
        """:meth:`reference_folder_roots` of these rows; *own* ``None`` keeps
        every row, unchecked.

        Raises:
            _OwnFoldersChanged: With *verify*, a folder that refused a row was
                no longer the folder it was when it was looked up.
        """
        checks: dict[tuple[str, str], tuple] = {}
        roots: list[str] = []
        root_keys: dict[str, tuple] = {}
        missing: list[str] = []
        for folder in folders:
            mapped = (
                self._path_mapper.resolve(folder)
                if self._path_mapper is not None
                else folder
            )
            if own is not None:
                check = self._reference_root_check(
                    folder,
                    mapped,
                    own,
                    known.get((folder, mapped)),
                    trust_missing,
                    verify,
                )
                checks[(folder, mapped)] = check
                keys, refusal, _, present, _ = check
                if refusal:
                    continue
                root_keys.update(keys)
                if not present:
                    missing.extend(dict.fromkeys((folder, mapped)))
            roots.append(folder)
            if mapped != folder:
                roots.append(mapped)
        if own is not None:
            self._root_checks = (own, checks)
            self._root_keys = root_keys
            self._missing_roots = tuple(missing)
        return tuple(roots)

    def _own_folder_is_current(self, folder: str) -> bool:
        """Whether *folder*, one of :meth:`data_folders`, is still matched on
        what it was looked up with.

        A deleted folder's file number is often given to the next folder made,
        so a match with a kept number is believed only after this. Matches are
        rare: one lookup of one folder each.
        """
        cached = self._own_folder_cache
        return cached is None or folder_keys([folder])[folder] == cached[2].get(folder)

    def _own_folders_changed(self) -> bool:
        """Whether one of :meth:`data_folders` changed on disk since it was
        looked up. If so they are looked up again at the next check."""
        cached = self._own_folder_cache
        if cached is None or folder_keys(cached[0]) == cached[2]:
            return False
        logger.info(
            "PixlStash's folders changed on disk since they were looked up; "
            "looking them up again"
        )
        self._own_folder_cache = None
        return True

    def in_missing_reference_folder(self, path: str) -> bool:
        """Whether *path* lies in a reference folder that was not there when
        :meth:`reference_folder_roots` last looked (an unplugged drive, a path
        of another computer). Nothing is read from disk."""
        target = os.path.normcase(os.path.normpath(path))
        return any(
            target == root or target.startswith(os.path.join(root, ""))
            for root in map(os.path.normcase, self._missing_roots)
        )

    def _reference_root_check(
        self,
        folder: str,
        mapped: str,
        own: OwnFolders,
        previous: Optional[tuple],
        trust_missing: bool,
        verify: bool,
    ) -> tuple[dict[str, tuple], Optional[str], float, bool, Optional[str]]:
        """Look up one reference folder, or reuse *previous*, its last lookup.

        Every consumer reads the roots as the places a file may be deleted from
        or served out of, so a stored row is checked rather than trusted: a
        restored archive can carry any row it likes, the add-time check never
        ran on it, and a folder can be swapped for a link after it was added.

        Each folder is looked up on each call (one ``realpath`` and one
        ``stat``), so one swapped for a link is judged again at once. Its
        verdict is kept while it leads to the same folder, so the full check
        runs, and a refusal or a missing folder is logged, once per change.
        With *trust_missing*, a folder that was not there at a look less than
        :data:`MISSING_REFERENCE_FOLDER_RECHECK_S` ago (an unplugged drive, a
        path of another computer) is not looked up: a path the system must ask
        a network or an automounter about made every cached thumbnail slow.

        A refusal because the folder overlaps one of PixlStash's own is
        believed, with *verify*, only once that folder is looked up again and
        found unchanged (:meth:`_own_folder_is_current`).

        Returns:
            What :func:`folder_holding` matches the folder and its mapped form
            on, why it is no root (or ``None``), when it was looked up, whether
            the folder was there, and the folder of PixlStash's own it overlaps.

        Raises:
            _OwnFoldersChanged: That folder of PixlStash's own changed.
        """
        now = time.monotonic()
        if (
            trust_missing
            and previous is not None
            and not previous[3]
            and now - previous[2] < MISSING_REFERENCE_FOLDER_RECHECK_S
        ):
            return previous
        keys = folder_keys(dict.fromkeys((folder, mapped)))
        # Without a file number the lookup failed, or the filesystem has none:
        # only then is the folder asked about once more.
        present = len(keys[mapped]) > 1 or os.path.exists(mapped)
        if previous is not None and previous[0] == keys and previous[3] == present:
            holder = previous[4]
            if (
                verify
                and holder is not None
                and not self._own_folder_is_current(holder)
            ):
                raise _OwnFoldersChanged(holder)
            return keys, previous[1], now, present, holder
        refusal = validate_reference_root(folder)
        holder = None
        if not refusal:
            # In Docker the stored host path does not exist; its mapped form is
            # where a link would lead.
            holder = own.holder(folder) or (
                own.holder(mapped) if mapped != folder else None
            )
            if holder is not None:
                if verify and not self._own_folder_is_current(holder):
                    raise _OwnFoldersChanged(holder)
                refusal = own_folder_overlap(holder)
        if refusal:
            logger.warning(
                "Not using reference folder %s as a library root: %s", folder, refusal
            )
        elif not present:
            logger.warning(
                "Reference folder %s is not on this computer now. Its pictures "
                "keep their cached thumbnails.",
                mapped,
            )
        return keys, refusal, now, present, holder

    def own_folders(self) -> list[str]:
        """Every folder PixlStash keeps its own files in.

        Every registered library's folder, and the per-user configuration and
        data folders, the desktop app's included. Not the folder of a custom
        ``--server-config``: that is any folder the owner chose, often the
        parent of their photos, and the files PixlStash keeps there beside a
        library (``hub.db``, the config) are not pictures a scan would index. A vault opened without a hub (the CLI, most tests)
        knows no other library than its own.

        Raises:
            LibraryRootsUnavailable: The hub's library list could not be read.
        """
        if self._hub is None:
            folders = [self.image_root]
        else:
            folders = library_folders(LibraryRegistry(self._hub), self)
        return [
            *folders,
            user_config_dir("pixlstash"),
            # Electron keeps its folder in the roaming profile on Windows.
            user_config_dir("pixlstash-desktop", appauthor=False, roaming=True),
            user_data_dir("pixlstash"),
        ]

    def reference_folder_mount_points(self) -> tuple[str, ...]:
        """The mount points the reference-folder scan has recorded, as absolute paths.

        A drive mounted at or below a reference folder looks like an ordinary
        folder once unplugged, so the "is this location reachable" verdicts
        (:func:`~pixlstash.services.scrapheap_service.file_location_is_unreachable`)
        need this record to keep its pictures' rows. Each one is given in the
        same forms as :meth:`reference_folder_roots`. Unvalidated: an extra
        entry can only make a missing file read as unreachable, which keeps it.

        Raises:
            LibraryRootsUnavailable: The folder list could not be read.
        """
        from pixlstash.db_models.reference_folder import (
            ReferenceFolder,
            parse_mount_points,
        )

        def fetch(session: Session) -> list[tuple[str, str]]:
            return [
                (row.folder, row.mount_points)
                for row in session.exec(select(ReferenceFolder)).all()
                if row.folder and row.mount_points
            ]

        try:
            rows = self.db.run_immediate_read_task(fetch)
        except Exception as exc:
            logger.warning(
                "Could not read the reference folders' mount points of %s: %s",
                self.image_root,
                exc,
            )
            raise LibraryRootsUnavailable(
                f"Could not read the reference folders of {self.image_root}: {exc}"
            ) from exc

        mounts: list[str] = []
        for folder, recorded in rows:
            bases = {folder}
            if self._path_mapper is not None:
                bases.add(self._path_mapper.resolve(folder))
            for relative in parse_mount_points(recorded):
                mounts.extend(
                    os.path.normpath(os.path.join(base, relative)) for base in bases
                )
        return tuple(mounts)

    def library_picture_roots(self) -> tuple[str, ...]:
        """Every directory a stored ``Picture.file_path`` may legitimately resolve into.

        Library pictures are stored relative to ``image_root``; reference-folder
        pictures are stored absolute under a reference root (in whichever form
        the path mapper gives). Nothing else writes a picture row, so a stored
        path that resolves outside these is not a picture this library holds.

        Raises:
            LibraryRootsUnavailable: The reference folder list could not be read.
        """
        return (self.image_root, *self.reference_folder_roots())

    def data_folders(self) -> list[str]:
        """Every folder a link in a reference folder may not lead into.

        :meth:`own_folders`, and the folder of ``server-config.json``, where
        ``hub.db`` is. A reference folder inside that last one stays readable,
        but a link from it to a file beside the configuration is refused.

        Raises:
            LibraryRootsUnavailable: The hub's library list could not be read.
        """
        return list(self._own_folder_checks()[0])

    def _own_folder_checks(self) -> tuple[tuple[str, ...], OwnFolders, dict]:
        """:meth:`data_folders`, and how the reference-folder checks match them.

        Every read of a reference picture compares it with these folders, and
        looking each one up resolves and reads every folder above it. That cost
        more than the read itself, and far more for a hub that names folders of
        another computer. So the lookup is kept while the list stays the same:
        the hub's list is read every time, and a changed list is looked up anew.
        The folders are also looked up again every :data:`OWN_FOLDER_RECHECK_S`.

        Returns:
            The data folders, :class:`OwnFolders` of :meth:`own_folders`, and
            :func:`folder_keys` of the data folders.

        Raises:
            LibraryRootsUnavailable: The hub's library list could not be read.
        """
        own = self.own_folders()
        data = tuple(own)
        if self._server_config_path:
            data += (os.path.dirname(os.path.abspath(self._server_config_path)),)
        cached = self._own_folder_cache
        now = time.monotonic()
        if cached is None or cached[0] != data:
            cached = (data, OwnFolders(own), folder_keys(data), now)
        elif now - cached[3] > OWN_FOLDER_RECHECK_S:
            # A folder moved away and replaced by a link leads elsewhere now.
            # Unchanged keys keep the same OwnFolders, and so the reference
            # folders' verdicts.
            keys = folder_keys(data)
            own_folders = cached[1] if keys == cached[2] else OwnFolders(own)
            cached = (data, own_folders, keys, now)
        self._own_folder_cache = cached
        return cached[:3]

    def picture_link_refusal(
        self, path: str, reference_folders: Optional[tuple[str, ...]] = None
    ) -> Optional[str]:
        """Why the picture at *path* may not be read, or ``None``.

        A reference picture is refused when it is a link into a folder of
        PixlStash's own or a system folder (:func:`reference_link_refusal`). A
        picture under ``image_root`` is the library's own file and is not
        checked.

        Args:
            path: The absolute path of the picture.
            reference_folders: :meth:`reference_folder_roots`, from a caller
                that has already read them.

        Raises:
            LibraryRootsUnavailable: The library or reference folder list could
                not be read.
        """
        if lexically_within(path, (self.image_root,)):
            return None
        if reference_folders is None:
            reference_folders = self.reference_folder_roots()
        for _ in range(2):
            data, _, known = self._own_folder_checks()
            known = {**known, **self._root_keys}
            refusal = reference_link_refusal(path, data, reference_folders, known)
            # A refusal by a kept file number is believed once the folders are
            # looked up again unchanged; a second refusal is by fresh ones.
            if refusal is None or not self._own_folders_changed():
                return refusal
        return refusal

    def open_picture(self, path: str) -> BinaryIO:
        """Open the picture at *path* to read, refused as
        :meth:`picture_link_refusal` says.

        The file is opened at its resolved target, as :func:`open_resolved`
        does, and its type is checked on the open handle: a named pipe in a
        picture's place raises ``shutil.SpecialFileError`` instead of holding
        the reader until something writes to it.

        Raises:
            OSError: The file is refused, is not a regular file or cannot be
                opened.
            LibraryRootsUnavailable: The library or reference folder list could
                not be read.
        """
        if not lexically_within(path, (self.image_root,)):
            roots = self.reference_folder_roots()
            data, _, known = self._own_folder_checks()
            try:
                return open_reference_picture(
                    path, data, roots, {**known, **self._root_keys}
                )
            except ReferenceLinkRefused:
                # Believed once the folders are looked up again unchanged.
                if not self._own_folders_changed():
                    raise
            data, _, known = self._own_folder_checks()
            return open_reference_picture(
                path, data, roots, {**known, **self._root_keys}
            )
        return open_resolved(path)

    def library_picture_path(self, stored_path: Optional[str]) -> Optional[str]:
        """The on-disk path of a stored picture path, when this library holds it.

        The one resolution for a sink that reads a picture's original or builds
        a derivative from it. A relative path is joined to ``image_root``; the
        result, with ``..`` collapsed, must lie under
        :meth:`library_picture_roots` by its spelling (:func:`lexically_within`).
        A link is served to the owner, by design, unless it is in a reference
        folder and leads into a protected folder (:meth:`picture_link_refusal`;
        §13, "Stored path containment"); a share link's recipient reads through
        :meth:`open_contained_picture`.
        Anything else answers ``None``, which every caller already reads as a
        missing source. So does a list that cannot be read: for an allowlist an
        unknown answer refuses.

        Args:
            stored_path: ``Picture.file_path`` as stored.

        Returns:
            The path to open, or ``None``.
        """
        return self._picture_path(stored_path, cached_bitmap=False)

    def cached_bitmap_source(self, stored_path: Optional[str]) -> Optional[str]:
        """:meth:`library_picture_path` for serving a bitmap already built from
        the picture (a thumbnail, a storyboard, a waveform, a video copy).

        The one difference: a picture in a reference folder that was missing at
        a look less than :data:`MISSING_REFERENCE_FOLDER_RECHECK_S` ago answers
        its path with no folder looked up and no link walked. Such a route only
        compares times with the path; it reads the original through
        :meth:`open_picture`, which does both. Never read a file by this path.
        """
        return self._picture_path(stored_path, cached_bitmap=True)

    def _picture_path(
        self, stored_path: Optional[str], cached_bitmap: bool
    ) -> Optional[str]:
        """:meth:`library_picture_path`, or :meth:`cached_bitmap_source`."""
        joined = ImageUtils.resolve_picture_path(self.image_root, stored_path)
        if not joined:
            return None
        # Normalised before the check and returned normalised, so the value
        # checked is the value opened: a `..` through a symlinked component
        # would otherwise mean one path to the check and another to the read.
        resolved = os.path.normpath(joined)
        if lexically_within(resolved, (self.image_root,)):
            # The library's own file: no reference folder has a say in it.
            return resolved
        try:
            reference_folders = self.reference_folder_roots(
                trust_missing_folders=cached_bitmap
            )
            within = lexically_within(resolved, (self.image_root, *reference_folders))
            if cached_bitmap and within and self.in_missing_reference_folder(resolved):
                # Nothing is read by this path, and asking a path of another
                # computer about its links can take milliseconds per picture.
                return resolved
            refusal = self.picture_link_refusal(resolved, reference_folders)
        except LibraryRootsUnavailable as exc:
            logger.warning(
                "Not reading picture %s: the library's folders could not be listed: %s",
                stored_path,
                exc,
            )
            return None
        if within and refusal is None:
            return resolved
        logger.error(
            "Refusing picture %s: %s",
            stored_path,
            refusal or "it resolves outside the library and its reference folders",
        )
        return None

    def open_contained_picture(self, stored_path: Optional[str]) -> BinaryIO:
        """Open a stored picture for a share link's recipient.

        :meth:`library_picture_path` with every link in the path resolved: the
        file must lie inside one of :meth:`library_picture_roots` (a reference
        picture inside one of :meth:`reference_folder_roots`), each resolved
        too, or nothing is opened. :func:`open_checked` opens it, so a link
        swapped in after the check fails the open, and what is read from the
        handle is the file that was checked.

        Raises:
            OSError: The path is not one of this library's pictures, leads
                outside every root, or cannot be opened.
        """
        path = self.library_picture_path(stored_path)
        if path is None:
            raise FileNotFoundError(f"{stored_path} is not a picture of this library")
        target = self._target_in_library(path)
        if target is None:
            raise OSError(
                f"{stored_path} leads to {real_path(path)}, outside the library"
            )
        return open_checked(target)

    def contained_picture_path(self, stored_path: Optional[str]) -> Optional[str]:
        """:meth:`library_picture_path` for a share link's recipient.

        Also ``None`` when, with every link in the path resolved, the file lies
        outside every one of :meth:`library_picture_roots` (for a reference
        picture, every one of :meth:`reference_folder_roots`), each resolved too.
        It decides whether something already built from the picture may be sent.
        The file itself is read through :meth:`open_contained_picture`, never by
        this path: it can lead elsewhere by the time it is opened. A missing
        file inside the library still answers its path, so an offline drive
        keeps its cached thumbnails.
        """
        path = self.library_picture_path(stored_path)
        if path is None or self._target_in_library(path) is not None:
            return path
        logger.warning(
            "Not reading picture %s for a share link: it leads to %s, outside the library",
            stored_path,
            real_path(path),
        )
        return None

    def _target_in_library(self, path: str) -> Optional[str]:
        """*path* with its links resolved, when a library root holds that.

        A reference picture (one outside ``image_root``) is held only by a
        reference folder that does not hold ``image_root``. A folder of
        PixlStash's own nearer to the file than the root is refused, as
        :meth:`picture_link_refusal` does.
        """
        if lexically_within(path, (self.image_root,)):
            roots = list(self.library_picture_roots())
        else:
            roots = [
                root
                for root in self.reference_folder_roots()
                if folder_holding(self.image_root, [root]) is None
            ]
        target = real_path(path)
        for _ in range(2):
            data, _, known = self._own_folder_checks()
            held = folder_holding(target, [*roots, *data], {**known, **self._root_keys})
            if held is not None and held[0] in roots:
                return target
            # Held by a folder of PixlStash's own: believed once the folders
            # are looked up again unchanged.
            if held is None or not self._own_folders_changed():
                return None
        return None

    def watch_reference_folder(self, folder_id: int, folder_path: str) -> None:
        """Start watching *folder_path* for reference folder *folder_id*.

        Should be called after a new reference folder is created so that
        filesystem changes are picked up immediately.

        Args:
            folder_id: Primary key of the reference folder.
            folder_path: Stored (host) path of the folder.
        """
        from pixlstash.utils.path_mapper import PathMapper

        effective_mapper = (
            self._path_mapper if self._path_mapper is not None else PathMapper()
        )
        if self._ref_folder_watcher is None:
            return
        try:
            resolved = effective_mapper.resolve(folder_path)
            self._ref_folder_watcher.watch_folder(folder_id, resolved)
        except Exception as exc:
            logger.warning(
                "Could not start FS watch for new reference folder %d (%s): %s",
                folder_id,
                folder_path,
                exc,
            )

    def unwatch_reference_folder(self, folder_id: int) -> None:
        """Stop watching the directory for *folder_id*.

        Should be called after a reference folder is deleted.

        Args:
            folder_id: Primary key of the reference folder to stop watching.
        """
        if self._ref_folder_watcher is None:
            return
        self._ref_folder_watcher.unwatch_folder(folder_id)

    def rescan_library_root(self) -> None:
        """Ask for the library's own picture root to be rescanned now: the pass
        that reads existing caption files in and writes the missing ones out
        once caption sync is turned on."""
        self._on_reference_folder_fs_changed(None)

    def mark_reference_folder_changed(self, folder_id: int) -> bool:
        """Do what the filesystem watcher does when a file in a reference
        folder changes: mark the folder due, so the next scan is now.

        Only the e2e test hook calls this. The e2e specs call it after every
        change they make on disk rather than wait on the watcher, which needs
        an inotify instance a busy machine may not have.

        Args:
            folder_id: Primary key of the reference folder.

        Returns:
            bool: False when there is no such folder, and nothing was marked.
        """
        exists = self.db.run_immediate_read_task(
            lambda session: session.get(ReferenceFolder, folder_id) is not None
        )
        if exists:
            self._on_reference_folder_fs_changed(folder_id)
        return exists

    def _on_model_folder_fs_changed(
        self, folder_id: int, _paths: Collection[str]
    ) -> None:
        """A model file in a registered model folder changed: scan it now."""
        finder = self._planner_work_finders.get(TaskType.MODEL_FOLDER_SCAN)
        if finder is None:
            return
        finder.mark_due(folder_id)
        if self._work_planner is not None:
            self._work_planner.wake()

    def _on_reference_folder_fs_changed(
        self, folder_id: int | None, paths: Collection[str] = ()
    ) -> None:
        """Callback invoked by the filesystem watcher when a relevant file changes.

        Resets ``last_scanned`` to zero so the
        :class:`~pixlstash.tasks.reference_folder_scan_finder.ReferenceFolderScanFinder`
        schedules an immediate rescan, then wakes the work-planner thread.
        ``None`` is the library root, whose schedule the finder keeps itself.
        *paths* are the files the watcher saw change, handed to that rescan.
        """
        from pixlstash.db_models.reference_folder import ReferenceFolder

        def reset_last_scanned(session: Session, fid: int) -> None:
            rf = session.get(ReferenceFolder, fid)
            if rf is not None:
                rf.last_scanned = 0.0
                session.commit()

        finder = self._planner_work_finders.get(TaskType.REFERENCE_FOLDER_SCAN)
        if finder is not None:
            finder.note_changed_files(folder_id, paths)
        if folder_id is None:
            if finder is not None:
                finder.mark_root_due()
        else:
            try:
                self.db.run_task(
                    reset_last_scanned, folder_id, priority=DBPriority.IMMEDIATE
                )
            except Exception as exc:
                logger.warning(
                    "Failed to reset last_scanned for reference folder %d: %s",
                    folder_id,
                    exc,
                )
        if self._work_planner and self._work_planner.is_running():
            self._work_planner.wake()

    def __repr__(self):
        """
        Return a string representation of the Vault instance.

        Returns:
            str: String representation.
        """
        return f"Vault(db_path='{self._db_path}')"

    @property
    def is_open(self) -> bool:
        return not self._closed and self.db is not None and self.db.is_open

    def close(self):
        """
        Cleanly close the vault, including stopping background workers and closing DB connection.
        """
        if self._closed:
            return
        self._closed = True
        self.stop()

    def stop(self) -> None:
        """Stop background workers and release all resources.

        Safe to call multiple times; subsequent calls after the first are no-ops.
        Called automatically by ``close()``.
        """
        with self._changed_tags_notify_lock:
            timer = self._changed_tags_flush_timer
            self._changed_tags_flush_timer = None
            self._changed_tags_pending_ids.clear()
        if timer is not None:
            timer.cancel()
        if self._started:
            # Before the task runner: the sweep queues its unload there.
            self._idle_release_stop.set()
            self._idle_release_thread.join(timeout=10)
            # Stop the training poll thread first.  This does NOT kill a running
            # external trainer (by policy): it survives the restart and is
            # re-attached by reconcile_on_startup on the next start().
            if self.training_service is not None:
                self.training_service.stop()
            if self._ref_folder_watcher is not None:
                self._ref_folder_watcher.stop()
            if self._model_folder_watcher is not None:
                self._model_folder_watcher.stop()
            if self._task_runner is not None:
                self._arbiter.remove_yielder(self._yield_gpu)
                self._arbiter.remove_listener(self._on_resource_lease)
                self._arbiter.set_suspender(None)
            if self._work_planner is not None:
                self._work_planner.stop()
            if self._task_runner is not None:
                self._task_runner.stop()
        # stop() gives up on a worker after 60 s. Releasing ends in a device-
        # cache flush, and on Metal a flush beside a worker still running a
        # model kills the process, so the models are left for the process exit.
        worker_alive = (
            self._task_runner is not None and self._task_runner.gpu_worker_alive()
        )
        if worker_alive:
            logger.warning(
                "The GPU worker is still running after the task runner stopped; "
                "leaving the models loaded rather than flushing the device under "
                "it. They stay resident until the process exits."
            )
        # Waits for an engine build still running (the boot build runs on its
        # own thread). Its models are released here, before a library switch
        # brings up the next library, and never flushed beside that library's
        # model loads, which on Metal kills the process.
        if self._engine_build_lock.locked():
            logger.info(
                "Closing the library: waiting for the AI model that is being "
                "downloaded or loaded. On a first start this can take minutes."
            )
        with self._engine_build_lock:
            # Suspended for a training run, releasing a model is a CUDA call
            # that blocks until the run ends; they were unloaded before the
            # suspend.
            keep_off_device = worker_alive or cuda_checkpoint.suspended()
            if not self._disable_background_workers and not keep_off_device:
                FaceExtractionTask.release_detection_models()
                ImageEmbeddingTask.release_models()
            if self._engine:
                if not keep_off_device:
                    self._engine.close()
                del self._engine
                self._engine = None
        if self.db:
            self.db.close()
            del self.db
            self.db = None
        self._started = False

    def set_daily_snapshots_enabled(self, enabled: bool) -> None:
        """Enable or disable automatic (GFS) snapshots at runtime.

        This is the master switch for the whole DAILY/WEEKLY/MONTHLY schedule.
        Takes effect immediately; the next EnsureGfsSnapshotFinder cycle will
        skip snapshot creation when ``enabled`` is False.

        Args:
            enabled: True to allow automatic snapshots, False to suppress them.
        """
        self._daily_snapshots_enabled = bool(enabled)

    @property
    def daily_snapshots_enabled(self) -> bool:
        """Whether automatic (GFS) snapshots are enabled."""
        return self._daily_snapshots_enabled

    def set_scrapheap_retention(
        self,
        retention_days: Optional[int],
        reduced_at: Optional[datetime.datetime],
    ) -> None:
        """Set the scrapheap auto-purge window at runtime.

        Takes effect on the next ScrapheapRetentionPurgeFinder cycle. It never
        purges anything synchronously - a config save must not destroy files.

        Args:
            retention_days: Days an UNPROTECTED soft-deleted picture stays in
                the scrapheap, or None for "Never" (auto-purge disabled).
            reduced_at: When the window was last lowered, or None if it never
                was. Puts a floor of ``reduced_at + 1 day`` under every
                picture's deadline, so a lowering never purges anything within
                a day of the save, however old it is.
        """
        self._scrapheap_retention_days = (
            None if retention_days is None else int(retention_days)
        )
        self._scrapheap_retention_reduced_at = reduced_at

    @property
    def disable_background_workers(self) -> bool:
        """Whether this vault was opened with its background workers off."""
        return self._disable_background_workers

    @property
    def hub(self):
        """The hub database this vault was opened through, or None."""
        return self._hub

    @property
    def library_uuid(self) -> Optional[str]:
        """Which library this vault is, in the hub's registry, or None."""
        return self._library_uuid

    def revoke_share_links(self, resource_type: str, resource_ids) -> None:
        """Revoke this library's tokens scoped to objects that were just deleted.

        Call after the delete commits, from every path that removes a picture
        (for good, not to the Scrapheap), a set, a person or a project: SQLite
        reuses the id, so a link left behind opens the next object to get it.

        Never raises: the delete has already happened, and failing the request
        or the task over the revoke would only hide that. A failure is logged
        with the ids; the open-time sweep
        (``AuthService.revoke_stale_resource_tokens``) retries what it can.

        Args:
            resource_type: The token ``resource_type`` of the deleted objects.
            resource_ids: Their ids.
        """
        ids = [int(rid) for rid in resource_ids if rid is not None]
        if not ids:
            return
        auth = self.auth_service
        if auth is None:
            logger.warning(
                "No auth service attached; cannot revoke share links for %d "
                "deleted %s row(s) %s in library %s. Links to them stay live "
                "until revoked by hand.",
                len(ids),
                resource_type,
                ids[:20],
                self._library_uuid,
            )
            return
        try:
            auth.revoke_resource_tokens(resource_type, ids, self._library_uuid)
        except Exception:
            logger.exception(
                "Could not revoke share links for %d deleted %s row(s) %s in "
                "library %s. They stay live until the library is next opened "
                "or they are revoked by hand.",
                len(ids),
                resource_type,
                ids[:20],
                self._library_uuid,
            )

    def set_ghost_retention(self, retention: str) -> None:
        """Set the picture-ghost retention position at runtime.

        Takes effect on the next purge. It never destroys anything
        synchronously: turning the setting down is a statement about what future
        purges may keep, and clearing what is ALREADY kept is its own request,
        ``DELETE /server-config/ghost-retention/ghosts``.
        """
        self._ghost_retention = retention

    @property
    def ghost_retention(self) -> str:
        """Which picture ghosts a purge may keep: off / covered / on."""
        return self._ghost_retention

    @property
    def scrapheap_retention_days(self) -> Optional[int]:
        """Scrapheap auto-purge window in days; None means "Never"."""
        return self._scrapheap_retention_days

    @property
    def scrapheap_retention_reduced_at(self) -> Optional[datetime.datetime]:
        """When the retention window was last lowered, or None."""
        return self._scrapheap_retention_reduced_at

    @property
    def unprocessable_images(self):
        """Registry of pictures whose image file cannot be decoded (issue #585).

        Lives on the database so task threads (which mark decode failures) and
        finder threads (which suppress them) reach the same instance via their
        ``self._db``; exposed here for discoverability.
        """
        return self.db.unprocessable_images

    def set_keep_models_in_memory(self, keep_models_in_memory: bool):
        previous = self._keep_models_in_memory
        self._keep_models_in_memory = bool(keep_models_in_memory)

        if self._engine:
            self._engine.set_keep_models_in_memory(self._keep_models_in_memory)

        if previous and not self._keep_models_in_memory:
            logger.info(
                "keep_models_in_memory disabled; attempting immediate model unload."
            )
            self._last_aggressive_unload_at = 0.0
            progress = self._build_worker_progress_snapshot()
            self._maybe_aggressive_unload(progress)

    # -------------------------------------------------------------------------
    # Training service
    # -------------------------------------------------------------------------

    def _build_training_service(
        self, disable_background_workers: bool
    ) -> TrainingService:
        """Construct the TrainingService with vault-bound dependencies injected.

        The service is decoupled from the Vault: it takes callables, not the
        Vault itself.  Here we bind those callables to this vault: the VRAM
        lease request, the event emitter, the owner-config reader, and the dataset
        builder (``ExportUtils.build_training_dataset``, which needs an object
        exposing ``.vault``; a tiny shim provides that).

        Args:
            disable_background_workers: Forwarded so the service's worker is a
                no-op for read-only deployments.

        Returns:
            A configured :class:`TrainingService` (not yet started).
        """
        vault = self

        class _DatasetServerShim:
            """Minimal ``server`` stand-in exposing only ``.vault``.

            ``ExportUtils.build_training_dataset`` reads only ``server.vault.*``
            (db + image_root); the training dataset path never touches the
            request/query branches, so this is sufficient and keeps the service
            free of any HTTP-server coupling.
            """

            vault = None

        shim = _DatasetServerShim()
        shim.vault = vault

        def dataset_builder(**kwargs):
            return ExportUtils.build_training_dataset(shim, **kwargs)

        # What the trainer holds is AI Toolkit's to the arbiter, not other
        # apps', so a lease shrunk to a run's peak is not counted twice.
        tenant = None
        if not disable_background_workers:
            tenant = AiToolkitProbe()
            # The process's arbiter: self._arbiter is bound after this runs.
            arbiter().register_probe(Tenant.AITOOLKIT, tenant)

        return TrainingService(
            self._hub,
            self._library_uuid,
            self.image_root,
            request_gpu=self._request_training_gpu,
            import_run=self._import_training_run,
            settle_cover=lambda info, stack_id: _settle_trained_cover(
                self, info, stack_id
            ),
            notify=self.notify,
            config_provider=self.training_config,
            dataset_builder=dataset_builder,
            disable_background_workers=disable_background_workers,
            adopt_gpu=self._adopt_training_gpu,
            tenant=tenant,
        )

    def training_config(self, trainer_name: str = DEFAULT_TRAINER) -> dict:
        """Read the owner's settings for a training plugin from the owner row.

        The ai-toolkit paths are owner-level machine settings, so they live on
        the hub's ``user`` row (the AuthService reads it), not on this vault's
        legacy ``user`` table. No other plugin has settings yet.

        Args:
            trainer_name: The training plugin's registry name.

        Returns:
            For ai-toolkit ``{"repo_path", "python"}`` (empty values if unset,
            or ``{}`` when no owner row or AuthService is attached yet); ``{}``
            for any other plugin.
        """
        if trainer_name != DEFAULT_TRAINER:
            return {}
        auth = self.auth_service
        if auth is None:
            return {}
        try:
            user = auth.get_user()
        except Exception as exc:
            logger.warning("Could not read ai-toolkit owner config: %s", exc)
            return {}
        if user is None:
            return {}
        return {
            "repo_path": user.ai_toolkit_repo_path,
            "python": user.ai_toolkit_python,
        }

    def _import_training_run(self, run_dir: str, info: dict) -> dict:
        """Bring a finished ai-toolkit run onto the model shelf as the job's LoRA.

        The one path a trained LoRA takes onto the shelf: the run importer, into
        the download folder's ``loras/`` subfolder when it has one (the rule a
        LoRA download follows), with provenance ``trained``. The cover (stack
        position 0) is then attached to the job's character or set.

        An import that was cut short, as when the app closed, goes on with the
        files that did not land, in the same stack.

        Args:
            run_dir: The ai-toolkit run folder holding the checkpoints.
            info: The run's fields (``id``, ``name``, ``set_id``,
                ``character_id``). ``id`` is the hub ``training_run`` row every
                imported model is stamped with.

        Returns:
            ``{"stack_id", "imported", "cover_sha256"}``. ``cover_sha256`` is
            ``None`` when the cover itself did not import.

        Raises:
            RuntimeError: No shelf or download folder to receive the run, or no
                checkpoint of it imported.
            MoveRefused: The importer refused the batch before writing anything.
        """
        hub = self._hub
        if hub is None:
            raise RuntimeError("No model shelf is open to receive the trained LoRA.")
        folder = find_download_folder(hub)
        if folder is None:
            raise RuntimeError("No model folder is set up to receive the trained LoRA.")
        refusal = refused_by_path_rules(folder)
        if refusal is not None:
            raise RuntimeError(
                f"{folder['path']} is not allowed now ({refusal}), so the trained "
                "LoRA was not imported."
            )
        subfolder = (
            "loras" if os.path.isdir(os.path.join(folder["path"], "loras")) else None
        )
        # The run sits in the shelf's ai-toolkit folder, so that folder's
        # `delete_after_import` decides whether its files stay, exactly as for
        # an import the owner starts from the shelf.
        run_real = os.path.realpath(run_dir)
        delete_source = False
        for row in hub.fetchall(
            "SELECT path, delete_after_import FROM model_folder WHERE kind = 'source'"
        ):
            root = os.path.realpath(row["path"])
            try:
                under_root = os.path.commonpath([root, run_real]) == root
            except ValueError as exc:
                # Windows: a source folder on another drive has no common path
                # with the run, so it cannot be the run's folder. Logged, since
                # it is the reason this source is skipped.
                logger.warning(
                    "Source folder %s and run folder %s share no common path (%s); "
                    "the source is not the run's folder.",
                    root,
                    run_real,
                    exc,
                )
                under_root = False
            if under_root:
                delete_source = bool(row["delete_after_import"])
                break
        if info.get("continued_from_step") is not None and hub.fetchone(
            "SELECT 1 FROM model WHERE training_run_id = ?", (info["id"],)
        ):
            return self._import_trained_longer(
                run_dir, info, folder, subfolder, delete_source
            )
        with SHELF_IO_LOCK:
            brought_in = _brought_in(hub, run_dir, info["id"], folder["id"])
            report = RunImporter(hub).import_run(
                run_dir,
                folder["id"],
                steps=[
                    c.step
                    for c in read_run(run_dir).checkpoints
                    if c.filename not in brought_in
                ],
                subfolder=subfolder,
                delete_source=delete_source,
                training_run_id=info["id"],
                **_stack_to_join(hub, info["id"]),
            )
        landed = [o for o in report.outcomes if o.status == STATUS_IMPORTED]
        if not landed:
            raise RuntimeError(f"No checkpoint of {report.run_name} could be imported.")
        return {
            "stack_id": report.stack_id,
            "imported": len(brought_in) + len(landed),
            "cover_sha256": _settle_trained_cover(self, info, report.stack_id),
        }

    def _import_trained_longer(
        self,
        run_dir: str,
        info: dict,
        folder,
        subfolder: Optional[str],
        delete_source: bool,
    ) -> dict:
        """Add a run trained longer to the stack its first import made.

        The shelf's own copies give their names up first, as the run folder's
        did: the bare final becomes its stamped step, so the longer-trained
        final takes ``<stem>.safetensors`` and everything that loads that name
        gets it. After a rewind, the copies of steps set aside are renamed into
        the take that holds them (``<stem>_take-1_<step>``), because the new
        take writes the same steps again. That can be more than one take: a
        rewind whose training broke off set its files aside too. Only the steps
        past the one it trained on from, the steps set aside and the new final
        are imported, after the stack's members, so the cover stays where the
        owner put it.

        Returns:
            ``{"stack_id", "imported", "cover_sha256"}`` as
            :meth:`_import_training_run`; ``cover_sha256`` is None, since the
            cover and its attachment are left as they are.

        Raises:
            RuntimeError: No checkpoint imported, or a shelf copy could not be
                renamed out of the way.
            MoveRefused: The importer refused the batch.
        """
        hub = self._hub
        from_step = int(info["continued_from_step"])
        stem = os.path.basename(os.path.normpath(run_dir))
        # The names the trainer writes. A copy named for its take keeps its name.
        written = re.compile(rf"{re.escape(stem)}(_\d+)?\.safetensors")
        set_aside_steps = set()
        with SHELF_IO_LOCK:
            locations = hub.fetchall(
                "SELECT mf.relpath, mf.state, m.id AS model_id, m.sha256, "
                "m.training_step "
                "FROM model_file mf JOIN model m ON m.id = mf.model_id "
                "WHERE mf.model_folder_id = ? AND m.training_run_id = ?",
                (folder["id"], info["id"]),
            )
            taken = {os.path.basename(location["relpath"]) for location in locations}
            brought_in = _brought_in(hub, run_dir, info["id"], folder["id"])
            for location in locations:
                name = os.path.basename(location["relpath"])
                step = location["training_step"]
                if step is None or name in brought_in or not written.fullmatch(name):
                    continue
                stamped = f"{stem}_{step:09d}.safetensors"
                take = _take_holding(run_dir, {name, stamped}, location["sha256"])
                if take or step > from_step:
                    if take is None:
                        take = info.get("set_aside_take") or "take-1"
                        logger.warning(
                            "No take folder of run %s holds the file of %s; the "
                            "copy is named for %s, or for the next free take.",
                            info["uuid"],
                            name,
                            take,
                        )
                    # The number of a take folder the owner deleted is given
                    # out again, so its name can be on the shelf already.
                    takes = [take, *(f"take-{n + 1}" for n in range(len(taken) + 1))]
                    renamed = next(
                        free
                        for label in takes
                        if (free := f"{stem}_{label}_{step:09d}.safetensors")
                        not in taken
                    )
                    set_aside_steps.add(step)
                elif name != stamped:
                    renamed = stamped
                else:
                    continue
                taken.add(renamed)
                source = os.path.join(folder["path"], location["relpath"])
                relpath = os.path.join(os.path.dirname(location["relpath"]), renamed)
                relpath = relpath.replace(os.sep, "/")
                # A copy the owner deleted has only its row to rename.
                gone = not os.path.lexists(source) and location["state"] in (
                    STATE_MISSING,
                    STATE_REMOVED,
                )
                try:
                    if not gone:
                        publish_no_clobber(
                            source, os.path.join(folder["path"], relpath)
                        )
                except OSError as exc:
                    logger.error(
                        "Could not rename %s to %s on the shelf for run %s: %s",
                        source,
                        renamed,
                        info["uuid"],
                        exc,
                    )
                    raise RuntimeError(
                        f"The shelf's copy of {name} could not make room for the "
                        "longer-trained file."
                    ) from exc
                try:
                    with hub.transaction() as conn:
                        conn.execute(
                            "UPDATE model_file SET relpath = ? "
                            "WHERE model_folder_id = ? AND relpath = ?",
                            (relpath, folder["id"], location["relpath"]),
                        )
                        conn.execute(
                            "UPDATE model SET filename = ? WHERE id = ?",
                            (renamed, location["model_id"]),
                        )
                except Exception:
                    # The rows still name the old file: give it its name back.
                    try:
                        if not gone:
                            os.rename(os.path.join(folder["path"], relpath), source)
                    except OSError as undo_exc:
                        logger.error(
                            "Could not rename %s back to %s after the shelf rows "
                            "for run %s refused the new name (%s); the model's "
                            "file is missing under its recorded name.",
                            relpath,
                            source,
                            info["uuid"],
                            undo_exc,
                        )
                    raise
            wanted = [
                c
                for c in read_run(run_dir).checkpoints
                if c.step is None or c.step > from_step or c.step in set_aside_steps
            ]
            steps = [c.step for c in wanted if c.filename not in brought_in]
            report = RunImporter(hub).import_run(
                run_dir,
                folder["id"],
                steps=steps,
                subfolder=subfolder,
                delete_source=delete_source,
                training_run_id=info["id"],
                **_stack_to_join(hub, info["id"]),
            )
        landed = [o for o in report.outcomes if o.status == STATUS_IMPORTED]
        if not landed:
            raise RuntimeError(f"No checkpoint of {report.run_name} could be imported.")
        return {
            "stack_id": report.stack_id,
            "imported": len(wanted) - len(steps) + len(landed),
            "cover_sha256": None,
        }

    def choose_training_cover(self, run: dict, step: int) -> bool:
        """Make the checkpoint at *step* the cover of a trained run on the shelf.

        The stack's cover moves (``stack_detector.set_cover``) and the LoRA
        attached to the run's set or character moves with it, so the set uses
        the step the owner chose rather than the last one. A run not on the
        shelf yet is left to its import, which reads ``cover_step``.

        Args:
            run: The ``training_run`` row (``id``, ``total_steps``, ``set_id``,
                ``character_id``).
            step: The step chosen; the run's last step names its bare final.

        Returns:
            True when the shelf was changed, False when the run has no models
            on it yet.

        Raises:
            LookupError: The run is on the shelf but kept no checkpoint at
                *step*.
        """
        hub = self._hub
        if hub is None:
            return False
        rows = hub.fetchall(
            "SELECT id, sha256, stack_id, stack_position, training_step FROM model "
            "WHERE training_run_id = ? ORDER BY stack_position IS NULL, "
            "stack_position, id",
            (run["id"],),
        )
        if not rows:
            return False
        target = next(
            (
                row
                for row in rows
                if row["training_step"] == step
                or (row["training_step"] is None and step == run.get("total_steps"))
            ),
            None,
        )
        if target is None or target["stack_id"] is None:
            raise LookupError(f"No checkpoint of this run was kept at step {step}.")
        set_cover(hub, target["stack_id"], target["id"])
        if target["sha256"]:
            # Every other model of the run, not the cover of the target's
            # stack: a final already on the shelf keeps the stack it was in.
            others = {row["sha256"] for row in rows} - {target["sha256"], None}
            _move_trained_attachment(self, run, others, target["sha256"])
        return True

    def _request_training_gpu(
        self, label: str, job_uuid: str, vram_mb: int, ram_mb: int
    ) -> Lease:
        """Ask the arbiter for a training run's card: the one PixlStash uses.

        Exclusive, so PixlStash yields its own GPU work first and an idle
        ComfyUI frees its cache; the run's own process then has the card. The
        needs are those of the run's resolved memory profile.
        """
        self._watch_comfyui()
        return self._arbiter.request(
            Tenant.AITOOLKIT,
            label,
            need_mb=vram_mb,
            ram_mb=ram_mb,
            kind=LeaseKind.EXCLUSIVE,
            device=ledger().pixlstash_device(),
            job_id=job_uuid,
        )

    def _watch_comfyui(self) -> None:
        """Point the arbiter's ComfyUI probe at the owner's ComfyUI.

        Unpointed, the arbiter sees no ComfyUI: a run queued by Train longer
        or resumed at start-up, before any ComfyUI run or the training dialog
        pointed it, then never has ComfyUI cleared or offers to quit it, and
        an adopted run counts ComfyUI's memory as other apps'.
        """
        auth = self.auth_service
        if auth is None:
            logger.warning(
                "No owner attached yet; the training run waits without "
                "ComfyUI's memory in view"
            )
            return
        try:
            user = auth.get_user()
        except Exception as exc:
            logger.warning(
                "Could not read the owner's ComfyUI address; the training run "
                "waits without ComfyUI's memory in view: %s",
                exc,
            )
            return
        url = (getattr(user, "comfyui_url", None) or "").rstrip("/")
        if url:
            comfyui_probe(RUN_CLIENT_ID, url)

    def _adopt_training_gpu(
        self, label: str, job_uuid: str, vram_mb: int, ram_mb: int
    ) -> Lease:
        """Grant a trainer that outlived the restart its card at once.

        See :meth:`ResourceArbiter.adopt`: exclusive and unshrinkable for
        ``ADOPT_QUIET_S``, so PixlStash's own work keeps off the card.
        """
        self._watch_comfyui()
        return self._arbiter.adopt(
            Tenant.AITOOLKIT,
            label,
            vram_mb,
            ledger().pixlstash_device(),
            quiet_s=ADOPT_QUIET_S,
            ram_mb=ram_mb,
            job_id=job_uuid,
        )

    def training_room(self) -> dict:
        """What a training run could be given now: ``{vram_mb, ram_mb}``.

        On the card training leases (PixlStash's own); see
        :meth:`ResourceArbiter.training_room`.
        """
        return self._arbiter.training_room(ledger().pixlstash_device())

    def set_max_vram_usage_gb(self, max_vram_gb: Optional[float]):
        """The most PixlStash's own GPU work may hold, and its batch sizing.

        Caps the PIXLSTASH tenant's granted leases in the arbiter; ComfyUI and
        training are not limited by it. The engine sizes batches from it too.
        """
        self._max_vram_gb = max_vram_gb
        if self._task_runner is not None:
            self._arbiter.set_pixlstash_cap_gb(max_vram_gb)
        if self._engine:
            self._engine.set_max_vram_usage_gb(max_vram_gb)

    def set_tagger_settings(self, settings: dict) -> None:
        """Replace the full tagger plugin settings and propagate to the engine."""

        settings = get_tagger_plugin_manager().fill_defaults(settings)
        self._tagger_settings = settings
        # Keep legacy fields in sync so existing code paths work unchanged.
        plugins = settings.get("plugins", {})
        wd14_cfg = plugins.get("wd14", {})
        pixl_cfg = plugins.get("pixlstash_tagger", {})
        self._wd14_tagger_enabled = bool(wd14_cfg.get("enabled", False))
        self._pixlstash_tagger_enabled = bool(pixl_cfg.get("enabled", False))
        wd14_threshold = wd14_cfg.get("params", {}).get("threshold")
        if wd14_threshold is not None:
            self._wd14_threshold = float(wd14_threshold)
        threshold_offset = pixl_cfg.get("params", {}).get("threshold_offset")
        if threshold_offset is not None:
            self._pixlstash_tagger_threshold_offset = float(threshold_offset)
        if self._engine:
            self._engine.set_tagger_settings(settings)
        # A tagger or captioner turned back on, or set up anew, may load now.
        self.resume_tagging()

    def resume_tagging(self, tagger: Optional[str] = None) -> None:
        """End the pause a failure put on tagging or captioning, and wake the planner.

        Called when the tagger settings, which hold the captioner's too, are
        saved and when a plugin's download finishes, so the work starts then
        rather than when the pause runs out.

        Args:
            tagger: The plugin that may load now, or None for every one.
        """
        for task_type in (
            TaskType.TAGGER,
            TaskType.TAG_PREDICTION_BACKFILL,
            TaskType.DESCRIPTION,
        ):
            finder = self._planner_work_finders.get(task_type)
            if finder is not None:
                finder.resume(tagger)
        self.wake()

    def set_undesired_tags(self, tags: list[str]) -> None:
        """The tags auto-tagging never adds (the owner's ``undesired_tags``).

        Pictures tagged before keep their tags until they are re-tagged; a
        re-tag deletes a picture's tags first, so they are gone after it.
        """
        self._undesired_tags = list(tags or [])
        if self._engine:
            self._engine.set_undesired_tags(self._undesired_tags)

    def set_wd14_tagger_enabled(self, enabled: bool):
        self._wd14_tagger_enabled = bool(enabled)
        if self._engine:
            self._engine.set_wd14_tagger_enabled(self._wd14_tagger_enabled)

    def set_pixlstash_tagger_enabled(self, enabled: bool):
        self._pixlstash_tagger_enabled = bool(enabled)
        if self._engine:
            self._engine.set_pixlstash_tagger_enabled(self._pixlstash_tagger_enabled)

    def set_wd14_threshold(self, threshold: Optional[float]):
        self._wd14_threshold = threshold
        if self._engine:
            value = threshold if threshold is not None else 0.85
            self._engine.set_wd14_threshold(value)

    def set_pixlstash_tagger_threshold_offset(self, offset: Optional[float]):
        self._pixlstash_tagger_threshold_offset = offset
        if self._engine:
            value = offset if offset is not None else 0.0
            self._engine.set_pixlstash_tagger_threshold_offset(value)

    def get_pixlstash_tagger_threshold_offset(self) -> float:
        return self._pixlstash_tagger_threshold_offset or 0.0

    def get_pixlstash_tagger_meta_path(self):
        if self._engine is None:
            return None
        tagger = self._engine.pixlstash_tagger_service
        return tagger.meta_path if tagger is not None else None

    def get_pixlstash_acceptance_threshold(self) -> float:
        from pixlstash.tagger_plugins.pixlstash_tagger import (
            PIXLSTASH_TAGGER_DEFAULT_THRESHOLD,
        )

        bias = self._pixlstash_tagger_threshold_offset or 0.0
        return max(0.01, float(PIXLSTASH_TAGGER_DEFAULT_THRESHOLD) + bias)

    def retag_picture_interactive(
        self, picture_id: int, engine_name: str | None = None
    ) -> None:
        if self._engine is None:
            return
        from pixlstash.tasks.tag_task import TagTask

        def _fetch_pic(session: Session):
            return session.get(Picture, picture_id)

        reset_generation = self.db.tag_resets.current()
        pic = self.db.run_immediate_read_task(_fetch_pic)
        if pic is not None:
            task = TagTask(
                database=self.db,
                tagging_workflow=self._engine.tagging_workflow,
                pictures=[pic],
                interactive=True,
                engine_override=engine_name,
                reset_generation=reset_generation,
            )
            self.submit_task(task)

    def redescribe_picture_interactive(
        self, picture_id: int, engine_name: str | None = None
    ) -> None:
        """Queue an immediate description-generation pass for a single picture.

        Args:
            picture_id: Primary key of the picture to describe.
            engine_name: Optional plugin name to use for this picture.  When
                ``None``, the current ``active_description_plugin`` setting is used.
        """
        if self._engine is None:
            return
        from pixlstash.tasks.description_task import DescriptionTask

        def _fetch_pic(session: Session):
            return session.get(Picture, picture_id)

        pic = self.db.run_immediate_read_task(_fetch_pic)
        if pic is not None:
            task = DescriptionTask(
                database=self.db,
                workflow=self._engine.description_workflow,
                pictures=[pic],
                engine_override=engine_name,
                interactive=True,
            )
            self.submit_task(task)

    def reset_description_interactive(
        self,
        picture_id: int,
        engine_name: str | None = None,
        origin_client_id: str | None = None,
    ) -> bool:
        """Request a fresh description pass for a picture by writing a sentinel.

        Sets ``description`` to a ``__description::<engine>`` sentinel value
        (or ``__description::`` for the default plugin).  The
        :class:`~pixlstash.tasks.missing_description_finder.MissingDescriptionFinder`
        picks up pictures with this sentinel and creates a
        :class:`~pixlstash.tasks.description_task.DescriptionTask` with the
        appropriate engine override.  Using a sentinel instead of ``NULL``
        prevents the background finder from racing with an interactive request
        and substituting the wrong plugin's output.

        Args:
            picture_id: Primary key of the picture to reset.
            engine_name: Optional plugin name to embed in the sentinel.
            origin_client_id: Opaque ``X-Client-Id`` of the originating tab,
                threaded from the route handler so the CHANGED_PICTURES echo is
                recognised as the user's own change (targeted reconcile, no pill)
                instead of being treated as external.

        Returns:
            ``True`` if the picture was found and updated, ``False`` otherwise.
        """
        sentinel = make_description_sentinel(engine_name)

        def _set_sentinel(session: Session) -> bool:
            pic = session.get(Picture, picture_id)
            if pic is None:
                return False
            # Resetting the description overwrites frozen label/curation data with
            # a redescribe sentinel - refuse on a picture in a locked set.
            enforce_pictures_not_locked(
                session, [picture_id], "reset the description of a locked picture"
            )
            pic.description = sentinel
            session.commit()
            return True

        found = self.db.run_task(_set_sentinel)
        if not found:
            return False
        announcement = {
            "picture_ids": [picture_id],
            "origin_client_id": origin_client_id,
            "change_kind": "updated",
        }
        self.notify(EventType.CHANGED_PICTURES, dict(announcement))
        # The rail and an open lightbox re-read the description on this event,
        # so they show the "Generating description" state straight away.
        self.notify(EventType.CHANGED_DESCRIPTIONS, dict(announcement))
        self.redescribe_picture_interactive(picture_id, engine_name=engine_name)
        return True

    def reset_descriptions(
        self,
        picture_ids: list[int],
        engine_name: str | None = None,
        origin_client_id: str | None = None,
    ) -> int:
        """Queue a fresh description pass for many pictures in one write.

        Writes the ``__description::<engine>`` sentinel on every picture in one
        transaction and wakes the planner; ``MissingDescriptionFinder`` then
        captions them in properly sized batches. Unlike
        :meth:`reset_description_interactive` no per-picture task is submitted:
        one urgent single-image task per picture ran the captioner N times at
        batch size 1 while the finder, which cannot tell those sentinels from
        its own, captioned the same pictures a second time (#1162).

        Args:
            picture_ids: Primary keys of the pictures to reset.
            engine_name: Optional plugin name to embed in the sentinel.
            origin_client_id: Opaque ``X-Client-Id`` of the originating tab.

        Returns:
            How many pictures were found and reset.
        """
        ids = sorted({int(pid) for pid in picture_ids})
        if not ids:
            return 0
        sentinel = make_description_sentinel(engine_name)

        def _set_sentinels(session: Session) -> list[int]:
            found: list[int] = []
            # Chunked: "all pictures" can exceed SQLite's bound-parameter cap.
            for chunk in chunked(ids):
                enforce_pictures_not_locked(
                    session, chunk, "reset the description of a locked picture"
                )
                present = list(
                    session.exec(select(Picture.id).where(Picture.id.in_(chunk))).all()
                )
                if not present:
                    continue
                session.exec(
                    update(Picture)
                    .where(Picture.id.in_(present))
                    .values(description=sentinel, metadata_hash=None)
                )
                found.extend(present)
            session.commit()
            return found

        reset_ids = self.db.run_task(_set_sentinels)
        if not reset_ids:
            return 0
        announcement = {
            "picture_ids": reset_ids,
            "origin_client_id": origin_client_id,
            "change_kind": "updated",
        }
        self.notify(EventType.CHANGED_PICTURES, dict(announcement))
        self.notify(EventType.CHANGED_DESCRIPTIONS, dict(announcement))
        return len(reset_ids)

    def generate_text_embedding(self, query: str) -> Optional[np.ndarray]:
        """
        Generate a text embedding using InferenceEngine.

        Args:
            text (str): Input text to generate embedding for.

        Returns:
            Optional[np.ndarray]: Generated text embedding or None if failed.
        """
        if self._engine is None:
            return None
        embedding = self._engine.text_embedding_workflow.encode_query(query)
        return embedding[0] if embedding is not None and len(embedding) > 0 else None

    def generate_clip_text_embedding(self, query: str) -> Optional[np.ndarray]:
        """
        Generate a CLIP text embedding for the provided query text.
        """
        if self._engine is None:
            return None
        return self._engine.text_embedding_workflow.encode_clip_query(query)

    def set_description(self, description: str):
        def op(session: Session):
            metadata = session.exec(
                select(MetaData).where(
                    MetaData.schema_version == MetaData.CURRENT_SCHEMA_VERSION
                )
            ).first()
            if metadata is None:
                metadata = MetaData(
                    schema_version=MetaData.CURRENT_SCHEMA_VERSION,
                    description=description,
                )
            else:
                metadata.description = description
            session.add(metadata)
            session.commit()

        self.db.submit_task(op, priority=DBPriority.IMMEDIATE)

    def submit_task(self, task):
        """Submit an in-memory task to the shared task runner."""
        if self._task_runner is None:
            return None
        return self._task_runner.submit(task)

    @staticmethod
    def _release_import_lease(task, error):
        """Give back a staged import's library read lease, however it settled."""
        if task.type == "PictureImportTask":
            task.release_library_lease()

    def _on_task_completed(self, task, error):
        if error is not None or task.status != TaskStatus.COMPLETED:
            return

        result = task.result if isinstance(task.result, dict) else {}

        # These commit face or picture writes that no event below announces;
        # the likeness rankings must not outlive them.
        if (
            (task.type == "ReferenceFolderScanTask" and result.get("removed_count"))
            or (task.type == "MissingFilePurgeTask" and result.get("purged"))
            or (task.type == "SourceFaceLikenessTask" and result.get("assigned"))
            or (task.type == "FaceModelRefreshTask" and result.get("picture_ids"))
        ):
            self.likeness_rankings.clear()

        if task.type in ("ReferenceFolderScanTask", "MissingFilePurgeTask"):
            # A picture whose file vanished goes to the Scrapheap, and comes back
            # out when its file returns. Announced as the grid's own Delete and
            # Restore are, so open grids drop or re-insert the cards.
            for key, change_kind in (
                ("scrapheaped_picture_ids", "removed"),
                ("returned_picture_ids", "restored"),
            ):
                changed = result.get(key) or []
                if changed:
                    self.notify(
                        EventType.CHANGED_PICTURES,
                        {
                            "picture_ids": changed,
                            "origin_client_id": None,
                            "change_kind": change_kind,
                        },
                    )

        if task.type == "ReferenceFolderScanTask":
            imported_ids = result.get("imported_picture_ids") or []
            if imported_ids:
                self.notify(EventType.CHANGED_PICTURES, imported_ids)
                self.notify(EventType.PICTURE_IMPORTED, imported_ids)
            # A followed move changed file_path on an existing row: the grid has
            # to refetch it, but nothing was imported, so no PICTURE_IMPORTED.
            moved_ids = result.get("moved_picture_ids") or []
            if moved_ids:
                self.notify(EventType.CHANGED_PICTURES, moved_ids)
            # v1.11 Phase 5: moves this scan could not attribute to PixlStash
            # itself, in a root laid out enough to have something to say about
            # them. The sidebar strip listens for this rather than polling
            # GET /moves/pending.
            queued_for_review = result.get("external_moves_queued_for_review") or []
            if queued_for_review:
                self.notify(EventType.EXTERNAL_MOVES_PENDING, queued_for_review)
            picture_ids = result.get("caption_updated_picture_ids") or []
            if picture_ids:
                self._queue_changed_tags_notification(picture_ids)
            described_ids = result.get("description_updated_picture_ids") or []
            if described_ids:
                self.notify(
                    EventType.CHANGED_DESCRIPTIONS, {"picture_ids": described_ids}
                )
            return

        if task.type == "SmartScoreTask":
            changed_count = int(result.get("changed_count") or 0)
            picture_ids = list(task.params.get("picture_ids") or [])
            persisted_ids = [
                int(pid)
                for pid in (result.get("persisted_ids") or [])
                if pid is not None
            ]
            if changed_count > 0 and picture_ids:
                smart_score_changes = [
                    (Picture, int(pic_id), "smart_score", None)
                    for pic_id in picture_ids
                    if pic_id is not None
                ]
                if smart_score_changes:
                    self._notify_worker_ids_processed(
                        TaskType.SMART_SCORE,
                        smart_score_changes,
                    )
                # INTERACTIVE path: rescored ids that a user tag edit invalidated get an
                # immediate, origin-stamped CHANGED_PICTURES so the initiating tab
                # reconciles the card in place - independent of the global drain gate
                # below. Only *persisted* ids are consulted, so an id the CAS in
                # _persist_scores skipped (still NULL) is never announced as rescored.
                # Ids that were never registered (background-only rescores, or interactive
                # ids demoted when the registry was full) are left to the bulk drain emit.
                announced_ids: set[int] = set()
                for origin, ids in self.interactive_rescore_registry.consume(
                    persisted_ids
                ).items():
                    announced_ids.update(ids)
                    self.notify(
                        EventType.CHANGED_PICTURES,
                        {
                            "picture_ids": sorted(ids),
                            "fields": ["smart_score"],
                            "origin_client_id": origin,
                        },
                    )
                remaining = int(
                    self.db.run_immediate_read_task(
                        SmartScoreTask.count_remaining,
                        self.db.unprocessable_images.active_suppressed_ids(),
                    )
                    or 0
                )
                if remaining == 0:
                    # Exclude ids already announced origin-stamped above: re-announcing
                    # them origin-less here would raise the "view changed externally" pill
                    # on the very tab that made the edit (a self-pill). Unregistered
                    # ids - genuine background rescores, or interactive ids demoted when
                    # the registry was full - still ride this bulk emit so their cards
                    # refresh; over-suppressing them would strand real external changes.
                    drain_ids = [
                        pid for pid in picture_ids if int(pid) not in announced_ids
                    ]
                    if drain_ids:
                        # Tag the event with the changed field so the SPA only
                        # reloads the grid when it is actually sorting/filtering by
                        # smart_score; under any other sort this change is invisible.
                        self.notify(
                            EventType.CHANGED_PICTURES,
                            {"picture_ids": drain_ids, "fields": ["smart_score"]},
                        )
                    else:
                        logger.debug(
                            "SmartScoreTask drained with all %s rescored id(s) announced "
                            "origin-stamped; no origin-less drain event emitted.",
                            len(announced_ids),
                        )
                else:
                    logger.debug(
                        "SmartScoreTask updated %s pictures; deferring CHANGED_PICTURES event with %s smart scores remaining.",
                        changed_count,
                        remaining,
                    )
            return

        if task.type == "PictureImportTask":
            imported_ids = result.get("imported_picture_ids") or []
            origin_client_id = result.get("origin_client_id") or task.params.get(
                "origin_client_id"
            )
            # Mirror the streaming-upload import: a genuine PixlStash tab carries
            # an origin_client_id (slick in-place insert); an external caller does
            # not (raise the New-pictures pill instead).
            import_source = "ui" if origin_client_id else "external"
            self.notify(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": imported_ids,
                    "source": import_source,
                    "origin_client_id": origin_client_id,
                    "change_kind": "added",
                },
            )
            if imported_ids:
                self.notify(
                    EventType.PICTURE_IMPORTED,
                    {
                        "ids": imported_ids,
                        "source": import_source,
                        "origin_client_id": origin_client_id,
                        "change_kind": "added",
                    },
                )
            task.announced.set()  # notify logs a listener's error, never raises
            return

        if task.type == "DetectionTask":
            picture_ids = result.get("picture_ids") or []
            if picture_ids:
                # Attribute to the originating tab and tag the change as the
                # (grid-invisible) "detections" field, so the SPA refreshes
                # detection overlays without raising the external-change pill or
                # reshuffling the grid.
                self.notify(
                    EventType.CHANGED_PICTURES,
                    {
                        "picture_ids": picture_ids,
                        "change_kind": "updated",
                        "fields": ["detections"],
                        "origin_client_id": task.params.get("origin_client_id"),
                    },
                )
            return

        if task.type == "DrawnFaceTask":
            picture_ids = result.get("picture_ids") or []
            if picture_ids:
                # "faces" is card content: the grid re-reads the boxes in place.
                self.notify(
                    EventType.CHANGED_PICTURES,
                    {
                        "picture_ids": picture_ids,
                        "change_kind": "updated",
                        "fields": ["faces"],
                    },
                )
            return

        if task.type == "FaceModelRefreshTask" and task.params.get("redetect"):
            picture_ids = result.get("picture_ids") or []
            # The asking tab waits for every request of a large selection. A
            # request that read no picture still answers, with what it asked.
            asked_ids = picture_ids or task.params.get("picture_ids") or []
            if asked_ids:
                # "faces" is card content: the grid re-reads the boxes in place.
                self.notify(
                    EventType.CHANGED_PICTURES,
                    {
                        "picture_ids": asked_ids,
                        "change_kind": "updated",
                        "fields": ["faces"],
                        "origin_client_id": task.params.get("origin_client_id"),
                        "new_faces": result.get("new_faces", 0),
                    },
                )
            if picture_ids:
                self.notify(EventType.CHANGED_FACES)
            return

        changed = result.get("changed") if isinstance(result, dict) else None
        if not changed:
            return

        if task.type == "TagTask":
            self._notify_worker_ids_processed(TaskType.TAGGER, changed)
            picture_ids = [pic_id for _, pic_id, _, _ in changed]
            if picture_ids:
                self._queue_changed_tags_notification(picture_ids)
            return

        if task.type == "QualityTask":
            self._notify_worker_ids_processed(TaskType.QUALITY, changed)
            self.notify(EventType.QUALITY_UPDATED)
            return

        if task.type == "LikenessParametersTask":
            self._notify_worker_ids_processed(TaskType.LIKENESS_PARAMETERS, changed)
            return

        if task.type == "LikenessTask":
            self._notify_worker_ids_processed(TaskType.LIKENESS, changed)
            return

        if task.type == "FaceExtractionTask":
            # New faces join the Unassigned and All likeness rankings, and this
            # branch fires no event for them, so drop the rankings here and
            # again as each of the task's deferred face writes lands.
            self.likeness_rankings.clear()
            for future in getattr(task, "pending_writes", None) or []:
                future.add_done_callback(lambda _future: self.likeness_rankings.clear())
            self._notify_worker_ids_processed(TaskType.FACE_EXTRACTION, changed)
            picture_ids = result.get("picture_ids") or []
            if picture_ids:
                # Do NOT fire CHANGED_FACES here: newly-extracted faces always
                # have character_id=None so no character sidebar data changes.
                # _process_pending_character_assignments fires CHANGED_FACES
                # itself only when it actually assigns a face to a character.
                # Matched once every deferred face write has landed: ahead of
                # them the match finds no face and drops the person.
                def _match_once_written(writes):
                    if writes:
                        writes[0].add_done_callback(
                            lambda _future: _match_once_written(writes[1:])
                        )
                    else:
                        self._process_pending_character_assignments(picture_ids)

                _match_once_written(getattr(task, "pending_writes", None) or [])
            return

        if task.type == "DescriptionTask":
            self._notify_worker_ids_processed(TaskType.DESCRIPTION, changed)
            picture_ids = [pic_id for _, pic_id, _, _ in changed]
            self.notify(
                EventType.CHANGED_DESCRIPTIONS, picture_ids if picture_ids else None
            )
            return

        if task.type == "OcrTask":
            self._notify_worker_ids_processed(TaskType.OCR, changed)
            picture_ids = [pic_id for _, pic_id, _, _ in changed]
            if picture_ids:
                # Not visible in the grid and no sort reads it: the open
                # overlay refetches, nothing else moves.
                self.notify(
                    EventType.CHANGED_PICTURES,
                    {
                        "picture_ids": picture_ids,
                        "change_kind": "updated",
                        "fields": ["ocr_text"],
                    },
                )
            return

        if task.type == "TextEmbeddingTask":
            self._notify_worker_ids_processed(TaskType.TEXT_EMBEDDING, changed)
            return

        if task.type == "ImageEmbeddingTask":
            self._notify_worker_ids_processed(TaskType.IMAGE_EMBEDDING, changed)
            return

        if task.type == "WatchFolderImportTask":
            picture_ids = result.get("imported_picture_ids") or []
            if picture_ids:
                self.notify(EventType.CHANGED_PICTURES, picture_ids)
                self.notify(EventType.PICTURE_IMPORTED, picture_ids)

    def _process_pending_character_assignments(self, picture_ids: list[int]) -> Future:
        """Honour deferred face-to-character assignments after face extraction runs.

        When POST /characters/{id}/faces is called before face extraction has run
        for a picture, the endpoint stores the target character id in
        Picture.pending_character_id.  This method is called after
        FaceExtractionTask completes and queues a write that runs once the face
        rows the task queued are written. That write gives the stored character
        the face that names nobody where the picture's source shows them (an
        edit of the same size, such as Detail face), else the picture's largest
        face that names nobody, then clears the field. A face
        that names someone else is never taken, and a picture with a face
        already naming the character is left as it is.

        A picture of several people (a run loading their LoRAs) waits in
        ``PicturePendingPerson`` rows instead; its faces are matched to them
        by likeness (``match_faces_to_characters``) and the rows deleted.

        Returns the queued write's future.
        """

        def _assign_if_pending(session: Session) -> bool:
            pending = session.exec(
                select(Picture).where(
                    Picture.id.in_(picture_ids),
                    Picture.pending_character_id.is_not(None),
                )
            ).all()
            assigned_any = False
            for pic in pending:
                character_id = pic.pending_character_id
                pic.pending_character_id = None
                session.add(pic)
                faces = session.exec(
                    select(Face)
                    .where(
                        Face.picture_id == pic.id,
                        Face.face_index != -1,
                    )
                    .order_by(Face.id)
                ).all()
                if any(face.character_id == character_id for face in faces):
                    continue
                unnamed = [face for face in faces if face.character_id is None]
                if not unnamed:
                    # No real face, or every one names someone; discard pending.
                    if faces:
                        logger.info(
                            "Picture %s: every face already names someone, so "
                            "pending person %s is dropped.",
                            pic.id,
                            character_id,
                        )
                    else:
                        logger.info(
                            "Picture %s: no face was found, so pending person %s "
                            "is dropped.",
                            pic.id,
                            character_id,
                        )
                    continue
                best_face = _face_where_the_source_has(
                    session, pic, character_id, unnamed
                )
                if best_face is not None:
                    logger.info(
                        "Picture %s: pending person %s goes to face %s, where "
                        "source picture %s shows them.",
                        pic.id,
                        character_id,
                        best_face.id,
                        pic.source_picture_id,
                    )
                else:
                    best_face = max(
                        unnamed, key=lambda f: (f.width or 0) * (f.height or 0)
                    )
                best_face.character_id = character_id
                session.add(best_face)
                assigned_any = True
            people_by_picture: dict[int, list[int]] = {}
            for row in session.exec(
                select(PicturePendingPerson).where(
                    PicturePendingPerson.picture_id.in_(picture_ids)
                )
            ).all():
                people_by_picture.setdefault(row.picture_id, []).append(
                    row.character_id
                )
                session.delete(row)
            session.flush()
            for picture_id, people in people_by_picture.items():
                faces = Face.find(session, picture_id=picture_id)
                by_id = {face.id: face for face in faces}
                pairs = match_faces_to_characters(session, faces, sorted(people))
                for face_id, character_id in pairs.items():
                    by_id[face_id].character_id = character_id
                    session.add(by_id[face_id])
                    assigned_any = True
                logger.info(
                    "Picture %s of people %s: faces %s matched to them by likeness.",
                    picture_id,
                    sorted(people),
                    pairs,
                )
            session.commit()
            return assigned_any

        def _notify_if_assigned(future) -> None:
            try:
                assigned = future.result()
            except Exception:
                logger.exception(
                    "Failed to process pending character assignments for pictures %s",
                    picture_ids,
                )
                return
            if assigned:
                self.notify(EventType.CHANGED_CHARACTERS)
                self.notify(EventType.CHANGED_FACES)

        # Queued, not awaited: the completion hook calls this on the GPU worker
        # thread, or on the writer thread as the task's last face write lands,
        # where waiting would deadlock. HIGH, so other stages' LOW writes do
        # not hold it up.
        future = self.db.submit_task(_assign_if_pending, priority=DBPriority.HIGH)
        future.add_done_callback(_notify_if_assigned)
        return future

    def _notify_worker_ids_processed(self, worker_type: TaskType, changed):
        self._notify_planner_ids_processed(worker_type, changed)

    def _queue_changed_tags_notification(self, picture_ids: list[int]) -> None:
        with self._changed_tags_notify_lock:
            self._changed_tags_pending_ids.update(
                int(pid) for pid in picture_ids if pid is not None
            )
            if self._changed_tags_flush_timer is not None:
                return
            self._changed_tags_flush_timer = threading.Timer(
                self._changed_tags_flush_delay_s,
                self._flush_changed_tags_notification,
            )
            self._changed_tags_flush_timer.daemon = True
            self._changed_tags_flush_timer.start()

    def _flush_changed_tags_notification(self) -> None:
        with self._changed_tags_notify_lock:
            pending_ids = list(self._changed_tags_pending_ids)
            self._changed_tags_pending_ids.clear()
            self._changed_tags_flush_timer = None
        if pending_ids:
            self.notify(EventType.CHANGED_TAGS, pending_ids)

    def _planner_attr_current_value(self, cls: type, object_id: int, attr: str):
        def fetch(session: Session):
            obj = session.get(cls, object_id)
            if obj is None:
                return False, None
            value = getattr(obj, attr, None)
            if attr in {"faces", "tags"}:
                try:
                    return len(value or []) > 0, value
                except Exception:
                    # Relationship-length guard: a non-lenable value is simply
                    # "not populated"; (False, value) IS the answer.
                    return False, value
            return value is not None, value

        return self.db.run_task(fetch, priority=DBPriority.IMMEDIATE)

    def _notify_planner_ids_processed(self, worker_type: TaskType, changed):
        with self._planner_watchers_lock:
            for cls, object_id, attr, payload in changed:
                future = self._planner_watchers.pop(
                    (worker_type, cls, object_id, attr),
                    None,
                )
                if future:
                    future.set_result((object_id, payload))

    def get_worker_future(
        self, worker_type: TaskType, cls: type, object_id: int, attr: str
    ) -> "concurrent.futures.Future":
        """
        Returns a Future that will be set when the specified worker has processed the given object ID.
        Args:
            worker_type (TaskType): The type of worker to wait for.
        Returns:
            concurrent.futures.Future: Future set to True when completed.
        """
        if not self._engine and self._planner_finders is None:
            with self._engine_build_lock:
                if not self._engine:
                    self._engine = self._create_engine()
                    self._bind_engine_services()
                    self._reapply_engine_settings()

        # Register the watcher BEFORE checking the DB to avoid a TOCTOU race where
        # the task completes (and fires _notify_planner_ids_processed) in the gap
        # between the "already done?" check and registering the watcher, causing the
        # notification to be silently dropped and the future to never resolve.
        future = Future()
        with self._planner_watchers_lock:
            self._planner_watchers[(worker_type, cls, object_id, attr)] = future

        # Double-check: if the value is already in the DB (either it was ready all
        # along, or the task completed before we registered the watcher), resolve
        # the future ourselves.  If _notify_planner_ids_processed already fired and
        # resolved it, the pop will return None and we skip the duplicate set_result.
        is_ready, payload = self._planner_attr_current_value(cls, object_id, attr)
        if is_ready:
            with self._planner_watchers_lock:
                popped = self._planner_watchers.pop(
                    (worker_type, cls, object_id, attr), None
                )
            if popped is not None:
                future.set_result((object_id, payload))

        return future

    def is_worker_running(self, worker_type: TaskType) -> bool:
        """Whether *worker_type* will actually be scheduled right now.

        Both conditions matter and used to be conflated: the planner thread has
        to be alive, and a finder for this task type has to still be registered
        with it. Ignoring the argument meant a dead planner and a detached
        finder produced the same answer, and callers reported whichever symptom
        they happened to name.
        """
        if not self._work_planner or not self._work_planner.is_running():
            return False
        return self._work_planner.has_finder(worker_type)

    def worker_unavailable_reason(self, worker_type: TaskType) -> str | None:
        """Why *worker_type* is not schedulable, or None when it is.

        Callers that refuse a request need to say which of the two conditions
        failed; "the worker is not running" reads as a configuration choice and
        has sent every investigation of a dead planner thread down the wrong
        path.
        """
        if not self._work_planner:
            return "the background work planner was never started"
        if not self._work_planner.is_running():
            return (
                "the background work planner thread is not alive (it was "
                "stopped, or it died); restart the server"
            )
        if not self._work_planner.has_finder(worker_type):
            return f"no {worker_type} finder is registered with the work planner"
        return None

    def _is_worker_active(self, worker_type: TaskType) -> bool:
        if not self._work_planner or not self._work_planner.is_running():
            return False
        finder = self._planner_work_finders.get(worker_type)
        if finder is None:
            return False
        finder_name = finder.finder_name()
        return self._work_planner.inflight_count(finder_name) > 0

    def _build_worker_progress_snapshot(self) -> dict:
        progress = {}
        # Built before the reads: on a cache miss it stats every held file,
        # which on a dropped network share waits for the mount to time out.
        suppressed_ids = self.db.unprocessable_images.active_suppressed_ids()
        for worker_type in TaskType.all():
            # When set by a branch below, this overrides the finder-based
            # activity check (used by user-triggered tasks that have no finder).
            worker_active_override = None
            total = int(
                self.db.run_immediate_read_task(self._count_total_pictures) or 0
            )
            if worker_type == TaskType.DESCRIPTION:
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_descriptions, suppressed_ids
                    )
                    or 0
                )
                label = "descriptions_generated"
            elif worker_type == TaskType.TAGGER:
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_tags, suppressed_ids
                    )
                    or 0
                )
                label = "pictures_tagged"
            elif worker_type == TaskType.TAG_PREDICTION_BACKFILL:
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_tag_predictions, suppressed_ids
                    )
                    or 0
                )
                label = "tag_prediction_backfill"
            elif worker_type == TaskType.QUALITY:
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_quality, suppressed_ids
                    )
                    or 0
                )
                label = "quality_scored"
            elif worker_type == TaskType.FACE_EXTRACTION:
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_feature_extractions, suppressed_ids
                    )
                    or 0
                )
                label = "faces_extracted"
            elif worker_type == TaskType.FACE_MODEL_REFRESH:
                missing = self.db.run_immediate_read_task(
                    self._count_pictures_where,
                    suppressed_ids,
                    MissingFaceModelRefreshFinder.stale_pack_filter(
                        self._insightface_model_pack
                    ),
                )
                label = "planner_managed"
            elif worker_type == TaskType.DRAWN_FACES:
                # A whole-library backfill; `planner_managed` would read finished.
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_drawn_faces, suppressed_ids
                    )
                    or 0
                )
                label = "drawn_faces"
            elif worker_type == TaskType.TEXT_EMBEDDING:
                described = int(
                    self.db.run_immediate_read_task(self._count_total_described) or 0
                )
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_text_embeddings, suppressed_ids
                    )
                    or 0
                )
                total = max(described, 0)
                label = "text_embeddings"
            elif worker_type == TaskType.IMAGE_EMBEDDING:
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_image_embeddings, suppressed_ids
                    )
                    or 0
                )
                label = "image_embeddings"
            elif worker_type == TaskType.LIKENESS_PARAMETERS:
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_pending_likeness_parameters, suppressed_ids
                    )
                    or 0
                )
                label = "likeness_parameters"
            elif worker_type == TaskType.LIKENESS:
                total = int(
                    self.db.run_immediate_read_task(
                        self._count_total_likeness_candidates
                    )
                    or 0
                )
                missing = int(
                    self.db.run_immediate_read_task(self._count_pending_likeness_queue)
                    or 0
                )
                label = "likeness_pairs"
            elif worker_type == TaskType.SOURCE_FACE_LIKENESS:
                missing = self.db.run_immediate_read_task(
                    self._count_pictures_where,
                    suppressed_ids,
                    MissingSourceFaceLikenessCharacterFinder.candidate_filter(),
                )
                label = "planner_managed"
            elif worker_type == TaskType.WATCH_FOLDERS:
                label = "watch_folder_import"
                active_wf_tasks = (
                    self._task_runner.get_active_tasks_of_type("WatchFolderImportTask")
                    if self._task_runner is not None
                    else []
                )
                if active_wf_tasks:
                    total = sum(
                        int(getattr(t, "_total_candidates", 0)) for t in active_wf_tasks
                    )
                    processed = sum(
                        int(getattr(t, "_processed_count", 0)) for t in active_wf_tasks
                    )
                    missing = max(0, total - processed)
                else:
                    total = 0
                    missing = 0
            elif worker_type == TaskType.PICTURE_IMPORT:
                # User-triggered (no finder): surface live progress straight from
                # the running task(s), mirroring the WATCH_FOLDERS / DETECTION
                # handling so an async streaming import (#459) renders as a task
                # row in the frontend task manager.
                label = "picture_import"
                active_import_tasks = (
                    self._task_runner.get_active_tasks_of_type("PictureImportTask")
                    if self._task_runner is not None
                    else []
                )
                if active_import_tasks:
                    total = sum(
                        int(getattr(t, "_total_count", 0)) for t in active_import_tasks
                    )
                    processed = sum(
                        int(getattr(t, "_processed_count", 0))
                        for t in active_import_tasks
                    )
                    missing = max(0, total - processed)
                    worker_active_override = True
                else:
                    total = 0
                    missing = 0
                    worker_active_override = False
            elif worker_type == TaskType.MODEL_FOLDER_SCAN:
                # Live counters straight off the running task(s), whether the
                # finder or a registration queued them, the PICTURE_IMPORT /
                # DETECTION shape. Counted
                # in model files, not pictures - the shelf lives in the hub and
                # the generic library total would be meaningless here.
                label = "model_folder_scan"
                active_scan_tasks = (
                    self._task_runner.get_active_tasks_of_type("ModelFolderScanTask")
                    if self._task_runner is not None
                    else []
                )
                if active_scan_tasks:
                    total = sum(
                        int(getattr(t, "_total_count", 0)) for t in active_scan_tasks
                    )
                    processed = sum(
                        int(getattr(t, "_processed_count", 0))
                        for t in active_scan_tasks
                    )
                    missing = max(0, total - processed)
                    worker_active_override = True
                else:
                    total = 0
                    missing = 0
                    worker_active_override = False
            elif worker_type == TaskType.COMFYUI_EXTRACTION:
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_comfyui_extraction, suppressed_ids
                    )
                    or 0
                )
                label = "comfyui_extraction"
            elif worker_type == TaskType.MISSING_FILE_PURGE:
                total = 0
                missing = 0
                label = "missing_file_purge"
            elif worker_type == TaskType.SNAPSHOT_IDENTITY_SCRUB:
                # Counted in snapshot archives, not pictures. This is a one-time
                # migration with a real finish line, so the generic picture total
                # would claim "N / N, nothing remaining" while the scrub still
                # has archives to rewrite: the same misleading shape the dedup
                # scan avoids below, but worse here because the user is waiting
                # for it to end.
                total = int(
                    self.db.run_immediate_read_task(self._count_total_snapshots) or 0
                )
                missing = int(
                    self.db.run_immediate_read_task(self._count_unscrubbed_snapshots)
                    or 0
                )
                label = "snapshot_identity_scrub"
            elif worker_type == TaskType.TEXT_SCORE:
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_text_score, suppressed_ids
                    )
                    or 0
                )
                label = "text_score"
            elif worker_type == TaskType.PROMPT_MATCH:
                missing = self.db.run_immediate_read_task(
                    self._count_pictures_where,
                    suppressed_ids,
                    MissingPromptMatchFinder.candidate_filter(),
                )
                label = "planner_managed"
            elif worker_type == TaskType.OCR:
                # Counted over the pictures that qualify for reading, not the
                # library: most pictures are never read at all.
                total, missing = self.db.run_immediate_read_task(
                    self._count_ocr_progress, suppressed_ids
                ) or (0, 0)
                label = "text_read"
            elif worker_type == TaskType.DETECTION:
                # User-triggered (no finder): surface live progress straight from
                # the running task(s), mirroring the WATCH_FOLDERS handling.
                label = "object_detection"
                active_detection_tasks = (
                    self._task_runner.get_active_tasks_of_type("DetectionTask")
                    if self._task_runner is not None
                    else []
                )
                if active_detection_tasks:
                    total = sum(
                        int(getattr(t, "_total_count", 0))
                        for t in active_detection_tasks
                    )
                    processed = sum(
                        int(getattr(t, "_processed_count", 0))
                        for t in active_detection_tasks
                    )
                    missing = max(0, total - processed)
                    worker_active_override = True
                else:
                    total = 0
                    missing = 0
                    worker_active_override = False
            elif worker_type == TaskType.DEDUP_SCAN:
                # A duplicate scan keeps working after it has enumerated every
                # picture: near buckets and embedding components still remain.
                # Use the task's cooperative phase counters instead of the
                # generic library total, which otherwise renders a misleading
                # "N / N" while the active task is still running.
                label = "duplicate_scan"
                active_dedup_tasks = (
                    self._task_runner.get_active_tasks_of_type("DedupScanTask")
                    if self._task_runner is not None
                    else []
                )
                if active_dedup_tasks:
                    snapshots = [task.task_progress() for task in active_dedup_tasks]
                    total = max(1, sum(snapshot[1] for snapshot in snapshots))
                    processed = sum(snapshot[0] for snapshot in snapshots)
                    # The task remains active for a tiny interval after its final
                    # DB slice returns. Never advertise terminal progress until
                    # TaskRunner has actually removed it from the active set.
                    processed = min(processed, total - 1)
                    missing = total - processed
                    worker_active_override = True
                else:
                    total = 0
                    missing = 0
                    worker_active_override = False
            elif worker_type == TaskType.STACK_COHESION:
                total, missing = self.db.run_immediate_read_task(
                    self._count_stack_cohesion
                )
                label = "planner_managed"
            elif worker_type == TaskType.CHECKPOINT_HASH:
                # The one worker here whose denominator is the model shelf and
                # not the picture library. Left in the `planner_managed` default
                # below it inherited the library's picture count as its own
                # total and a hardcoded `missing = 0`, so reading tens of
                # gigabytes off disk for minutes rendered as "N / N, nothing
                # remaining, 0/s" on a row that still said running - which is
                # what made a healthy long task look like a stuck one.
                finder = self._planner_work_finders.get(TaskType.CHECKPOINT_HASH)
                total, missing = finder.progress() if finder is not None else (0, 0)
                label = "checkpoints_hashed"
            elif worker_type == TaskType.WORKFLOW_CARD_BACKFILL:
                # Counted over the hub's recipes, not this library's pictures.
                # Left in `planner_managed` below it would inherit the picture
                # count and a hardcoded `missing = 0` - the "N / N, nothing
                # remaining" row the two branches above exist to correct.
                finder = self._planner_work_finders.get(TaskType.WORKFLOW_CARD_BACKFILL)
                total, missing = finder.progress() if finder is not None else (0, 0)
                label = "workflows_carded"
            elif worker_type == TaskType.TRAINING_PREVIEW_FACES:
                # Counted over the training previews, not the library's pictures.
                finder = self._planner_work_finders.get(TaskType.TRAINING_PREVIEW_FACES)
                total, missing = finder.progress() if finder is not None else (0, 0)
                label = "training_previews_scored"
            elif worker_type == TaskType.ORIENTATION:
                # Without its own count this row fell into `planner_managed`
                # below - `missing = 0`, so it read "12,094 / 12,094, 0.00/s"
                # while 6,462 pictures were still NULL and the finder was
                # working through them 128 at a time; every batch made the
                # row pop back in, apparently finished.
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_orientations, suppressed_ids
                    )
                    or 0
                )
                label = "orientations_read"
            elif worker_type == TaskType.PIXEL_SHA:
                missing = self.db.run_immediate_read_task(
                    self._count_pictures_where,
                    suppressed_ids,
                    PixelShaTask.missing_pixel_sha_filter(),
                )
                label = "planner_managed"
            elif worker_type == TaskType.COLOUR_SHARES:
                # The colour backfill (#2151) walks the whole library once; in
                # `planner_managed` it would read finished all the way through.
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_colour_shares, suppressed_ids
                    )
                    or 0
                )
                label = "colours_counted"
            elif worker_type == TaskType.SMART_SCORE:
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_smart_scores, suppressed_ids
                    )
                    or 0
                )
                label = "smart_scored"
            elif worker_type == TaskType.LAYOUT_MOVE:
                missing = self.db.run_immediate_read_task(
                    self._count_pictures_where,
                    suppressed_ids,
                    LayoutMoveTask.due_filter(time.time()),
                )
                label = "planner_managed"
            elif worker_type == TaskType.THUMBNAIL_GENERATION:
                # Whole-frame bitmap regeneration (MissingThumbnailFinder). After
                # the v1.8.0 upgrade this counted the entire library; a fresh
                # import does the same. The Tasks tab and Appearance read it.
                missing = int(
                    self.db.run_immediate_read_task(
                        self._count_missing_thumbnails, suppressed_ids
                    )
                    or 0
                )
                label = "thumbnails_generated"
            else:
                missing = 0
                label = "planner_managed"
            worker_active = (
                worker_active_override
                if worker_active_override is not None
                else self._is_worker_active(worker_type)
            )
            progress[worker_type.value] = {
                "label": label,
                "current": max(total - missing, 0),
                "total": total,
                "remaining": max(missing, 0),
                "updated_at": time.time(),
                "status": "running" if worker_active else "idle",
                "running": worker_active,
                "active": worker_active,
            }
        return progress

    @staticmethod
    def _count_total_pictures(session: Session) -> int:
        result = session.exec(select(func.count()).select_from(Picture)).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_stack_cohesion(session: Session) -> tuple[int, int]:
        """Live stacks, and those the cohesion finder still owes a cached row;
        its unit is a stack, not a picture."""
        total = len(mixed_stack_service.live_stack_ids_in_session(session))
        missing = len(
            mixed_stack_service.stale_cohesion_stack_ids_in_session(session, total)
        )
        return total, missing

    @staticmethod
    def _count_pictures_where(
        session: Session, suppressed_ids: set[int], conditions: tuple
    ) -> int:
        """Pictures matching a finder's own WHERE terms, leaving out the held
        ones as the finder does, so its row can reach 0."""
        stmt = select(func.count()).select_from(Picture).where(*conditions)
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        return session.exec(stmt).one()

    @staticmethod
    def _count_total_snapshots(session: Session) -> int:
        """Every registered snapshot, scrubbed or not."""
        result = session.exec(select(func.count()).select_from(Snapshot)).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_unscrubbed_snapshots(session: Session) -> int:
        """Legacy archives the identity scrub still owes work to.

        Mirrors ``MissingSnapshotIdentityScrubFinder._fetch_next``: keyed on
        ``identity_scrubbed_at IS NULL``, which means a pre-hub archive and
        nothing else, because snapshots created since are stamped at creation.
        """
        result = session.exec(
            select(func.count())
            .select_from(Snapshot)
            .where(Snapshot.identity_scrubbed_at.is_(None))
        ).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_missing_orientations(session: Session, suppressed_ids: set[int]) -> int:
        """Mirrors ``OrientationTask.find_pictures_missing_orientation``, so the
        row can reach 0."""
        stmt = (
            select(func.count())
            .select_from(Picture)
            .where(Picture.orientation.is_(None))
            .where(Picture.deleted.is_(False))
            .where(Picture.file_path.is_not(None))
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        result = session.exec(stmt).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_missing_colour_shares(session: Session, suppressed_ids: set[int]) -> int:
        """Mirrors ``MissingColourSharesFinder.fetch_missing``, so the row can reach 0."""
        stmt = (
            select(func.count())
            .select_from(Picture)
            .where(Picture.colour_shares.is_(None))
            .where(Picture.deleted.is_(False))
            .where(Picture.thumbnail_width.is_not(None))
            .where(Picture.file_path.is_not(None))
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        result = session.exec(stmt).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_missing_drawn_faces(session: Session, suppressed_ids: set[int]) -> int:
        """Mirrors ``MissingDrawnFaceFinder.fetch_missing``, so the row can reach 0."""
        stmt = (
            select(func.count())
            .select_from(Picture)
            .where(Picture.drawn_faces_checked.is_(None))
            .where(Picture.deleted.is_(False))
            .where(Picture.file_path.is_not(None))
            .where(Picture.faces.any())
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        result = session.exec(stmt).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_missing_thumbnails(session: Session, suppressed_ids: set[int]) -> int:
        """Pictures awaiting whole-frame thumbnail (re)generation.

        Mirrors ``MissingThumbnailFinder.fetch_missing``: keyed on
        ``thumbnail_width IS NULL`` for live, file-backed pictures. Excludes
        undecodable pictures (issue #585) so the thumbnail worker's
        `remaining` can reach 0 instead of stalling on files that can never
        produce a thumbnail.
        """
        stmt = (
            select(func.count())
            .select_from(Picture)
            .where(Picture.thumbnail_width.is_(None))
            .where(Picture.deleted.is_(False))
            .where(Picture.file_path.is_not(None))
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        result = session.exec(stmt).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_missing_descriptions(session: Session, suppressed_ids: set[int]) -> int:
        # The same predicate MissingDescriptionFinder selects on: NULL or a
        # ``__description::`` sentinel, never a picture frozen by a locked
        # set, and never a held one. A reset writes the sentinel, not NULL, so
        # counting NULL alone read "N / N" through an entire regeneration (#1162).
        stmt = (
            select(func.count())
            .select_from(Picture)
            .where(
                or_(
                    Picture.description.is_(None),
                    Picture.description.like(
                        DESCRIPTION_SENTINEL_LIKE_PATTERN,
                        escape=DESCRIPTION_SENTINEL_ESCAPE_CHAR,
                    ),
                ),
                ~Picture.id.in_(locked_picture_id_subquery()),
            )
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        result = session.exec(stmt).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_missing_tags(session: Session, suppressed_ids: set[int]) -> int:
        """Leaves out held pictures, as ``MissingTagFinder`` does."""
        has_sentinel = Tag.tag.like(
            TAG_SENTINEL_LIKE_PATTERN, escape=TAG_SENTINEL_ESCAPE_CHAR
        )
        stmt = (
            select(func.count())
            .select_from(Picture)
            .where(Picture.tags.any(has_sentinel))
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        result = session.exec(stmt).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_missing_tag_predictions(
        session: Session, suppressed_ids: set[int] | None = None
    ) -> int:
        """Count pictures with real tags but no tag-prediction rows, leaving out
        *suppressed_ids* as the finder does.

        These were tagged before predictions were written inline (or by a
        different engine then); the MissingTagPredictionFinder back-fills them.
        """
        has_sentinel = Tag.tag.like(
            TAG_SENTINEL_LIKE_PATTERN, escape=TAG_SENTINEL_ESCAPE_CHAR
        )
        has_real_tag = Picture.tags.any(and_(Tag.tag.is_not(None), ~has_sentinel))
        no_prediction = ~Picture.tag_predictions.any()
        stmt = (
            select(func.count())
            .select_from(Picture)
            .where(has_real_tag, no_prediction, Picture.deleted.is_(False))
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        result = session.exec(stmt).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_missing_feature_extractions(
        session: Session, suppressed_ids: set[int]
    ) -> int:
        """Mirrors ``MissingFaceExtractionFinder.fetch_missing_features``, so the
        row can reach 0."""
        stmt = select(func.count()).select_from(Picture).where(~Picture.faces.any())
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        result = session.exec(stmt).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_missing_quality(session: Session, suppressed_ids: set[int]) -> int:
        """Mirrors ``MissingQualityFinder.find_task``, so the row can reach 0."""
        return QualityTask.count_missing_quality(session, suppressed_ids)

    @staticmethod
    def _count_total_described(session: Session) -> int:
        result = session.exec(
            select(func.count())
            .select_from(Picture)
            .where(Picture.description.is_not(None))
        ).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_missing_text_embeddings(
        session: Session, suppressed_ids: set[int]
    ) -> int:
        """Leaves out held pictures, as ``MissingTextEmbeddingFinder`` does."""
        stmt = (
            select(func.count())
            .select_from(Picture)
            .where(Picture.description.is_not(None))
            .where(Picture.text_embedding.is_(None))
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        result = session.exec(stmt).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_missing_comfyui_extraction(
        session: Session, suppressed_ids: set[int]
    ) -> int:
        """Leaves out held pictures, as the finder does, so the row can reach 0."""
        stmt = (
            select(func.count())
            .select_from(Picture)
            .where(Picture.comfyui_models.is_(None))
            .where(Picture.deleted.is_(False))
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        result = session.exec(stmt).one()
        if isinstance(result, (tuple, list)):
            return result[0]
        return result or 0

    @staticmethod
    def _count_missing_image_embeddings(
        session: Session, suppressed_ids: set[int]
    ) -> int:
        # Exclude undecodable pictures (issue #585) so "remaining" can reach 0
        # instead of stalling on files that can never produce an embedding.
        return ImageEmbeddingTask.count_remaining(
            session, suppressed_ids=suppressed_ids
        )

    @staticmethod
    def _count_missing_smart_scores(session: Session, suppressed_ids: set[int]) -> int:
        """Mirrors ``MissingSmartScoreFinder._fetch_candidates``, so the row can reach 0."""
        return SmartScoreTask.count_remaining(session, suppressed_ids)

    @staticmethod
    def _count_pending_likeness_parameters(
        session: Session, suppressed_ids: set[int]
    ) -> int:
        return LikenessParameterUtils.count_pending_parameters(session, suppressed_ids)

    @staticmethod
    def _count_missing_text_score(session: Session, suppressed_ids: set[int]) -> int:
        """Mirrors ``MissingTextScoreFinder._fetch_candidates``, so the row can reach 0."""
        from pixlstash.tasks.text_score_task import TextScoreTask

        return TextScoreTask.count_missing_text_score(session, suppressed_ids)

    @staticmethod
    def _count_ocr_progress(
        session: Session, suppressed_ids: set[int]
    ) -> tuple[int, int]:
        """Mirrors ``MissingOcrFinder._fetch_candidates``, so the row can reach 0."""
        return OcrTask.count_progress(session, suppressed_ids)

    @staticmethod
    def _count_pending_likeness_queue(session: Session) -> int:
        return LikenessTask.count_queue(session)

    @staticmethod
    def _count_total_likeness_candidates(session: Session) -> int:
        return LikenessTask.count_total_candidates(session)

    def get_worker_progress(self) -> dict:
        progress = self._build_worker_progress_snapshot()
        self._maybe_aggressive_unload(progress)
        return progress

    def _idle_release_loop(self) -> None:
        """Run the idle sweep every ``AGGRESSIVE_UNLOAD_INTERVAL`` seconds.

        The worker-progress poll runs it only while PixlStash is open in a
        browser; this runs it on a server nobody is watching.
        """
        while not self._idle_release_stop.wait(self.AGGRESSIVE_UNLOAD_INTERVAL):
            # The sweep would return here too, after the snapshot's reads.
            if self._keep_models_in_memory:
                continue
            try:
                self._maybe_aggressive_unload(self._build_worker_progress_snapshot())
            except Exception:
                logger.exception(
                    "The idle sweep failed; trying again in %ss.",
                    self.AGGRESSIVE_UNLOAD_INTERVAL,
                )

    def _maybe_aggressive_unload(self, progress: dict):
        """Queue an unload of every model when all the workers are idle.

        Reached from the worker-progress poll (a request thread), from the
        idle timer (:meth:`_idle_release_loop`, its own thread) and from
        switching "keep models in memory" off (the event loop), so it only
        queues the unload on the GPU worker (:meth:`_unload_models_on_worker`)
        and never waits for it.
        """
        if self._keep_models_in_memory:
            return
        if not self._engine:
            return
        with self._aggressive_unload_lock:
            now = time.time()
            if now - self._last_aggressive_unload_at < self.AGGRESSIVE_UNLOAD_INTERVAL:
                return
            for snapshot in progress.values():
                status = snapshot.get("status")
                running = bool(snapshot.get("running"))
                if not running:
                    continue
                if status in ("idle", "stopped", "uninitialized"):
                    continue

                current = int(snapshot.get("current") or 0)
                total = int(snapshot.get("total") or 0)
                remaining = snapshot.get("remaining")
                if remaining is None:
                    remaining = max(0, total - current)
                else:
                    remaining = max(0, int(remaining))

                if remaining > 0 or (total > 0 and current < total):
                    return
            # The snapshot only sees planner in-flight counts. A task submitted
            # straight to the runner (an interactive retag or redescribe) is
            # invisible to it. The unload could not land under it - it waits
            # for the running task on the worker - but it would cost the next
            # batch a reload. GPU-queue tasks only: a dedup scan or an import
            # holds no model.
            if (
                self._task_runner is not None
                and self._task_runner.has_active_gpu_tasks()
            ):
                return
            self._last_aggressive_unload_at = now

        logger.warning("All workers idle; aggressively unloading models.")
        # The setting can be switched back on while the unload waits.
        self._unload_models_on_worker(when=lambda: not self._keep_models_in_memory)

    def _unload_models_on_worker(self, when=None) -> Optional[DeviceReleaseTask]:
        """Queue :meth:`unload_models` on the GPU worker; inline if there is none.

        It ends in a device-cache flush, and on Metal a flush on any other
        thread while the worker runs a model kills the process
        (``docs/apple-metal-thread-safety.md``, cause 3). Without a running
        GPU worker nothing else is on the device, so it runs here.

        Args:
            when: Checked just before unloading; ``False`` skips it.

        Returns:
            The queued task, or ``None`` when it ran inline or could not be
            queued.
        """
        runner = self._task_runner
        if runner is None or not runner.gpu_worker_alive():
            if when is None or when():
                self.unload_models()
            return None
        task = DeviceReleaseTask("UnloadModels", self.unload_models, when=when)
        try:
            runner.submit(task)
        except RuntimeError as exc:
            # The runner is closed. Vault.stop() releases the models once the
            # GPU worker has exited; if the worker outlives the stop it skips
            # the release rather than flush under it, and nothing unloads them.
            logger.warning(
                "Model unload not queued, the task runner is stopped. Vault.stop() "
                "releases the models if the GPU worker exits; if it outlived the "
                "stop they stay resident until the process exits: %s",
                exc,
            )
            return None
        return task

    def unload_models(self) -> None:
        """Unload every model PixlStash holds, whatever ``keep_models_in_memory`` says.

        The engine's services, tagger plugins, face detection and the embedding
        models, then a malloc_trim. The one exception is the CPU query encoders
        on Metal, kept while a search is encoding or used them in the last
        ``IDLE_UNLOAD_S`` (``InferenceEngine.close``). Runs on the GPU worker, queued by
        :meth:`_unload_models_on_worker`: unloading under a running caption
        batch makes it return nothing for every picture in it, and on Metal
        the flush at the end kills the process beside a running model.
        """
        if not self._engine or cuda_checkpoint.suspended():
            # Suspended (#2557), they were unloaded before it and a CUDA call
            # would block until the training run ends.
            return
        try:
            self._engine.aggressive_unload()
        except Exception as exc:
            logger.warning("Aggressive unload failed for InferenceEngine: %s", exc)
        # The engine unloads the services it owns by name; a tagger plugin's
        # model is reachable only through the registry, and until this it was
        # not reachable at all - a plugin captioner stayed resident for the
        # life of the process and this setting could not free it (#967).
        try:
            unload_loaded_tagger_plugins()
        except Exception as exc:
            logger.warning("Aggressive unload failed for tagger plugins: %s", exc)
        try:
            FaceExtractionTask.release_detection_models()
        except Exception as exc:
            logger.warning(
                "Aggressive unload failed for feature extraction models: %s", exc
            )
        try:
            ImageEmbeddingTask.release_models()
        except Exception as exc:
            logger.warning(
                "Aggressive unload failed for image embedding models: %s", exc
            )
        if platform.system().lower().startswith("linux"):
            try:
                ctypes.CDLL("libc.so.6").malloc_trim(0)
            except Exception as exc:
                logger.debug("malloc_trim call failed: %s", exc)
        empty_device_cache()

    def _yield_gpu(self, lease) -> list[str]:
        """Make room on the GPU for *lease*: the first rung of the reclaim ladder.

        Holds the planner so nothing new is queued, stops the GPU work in
        flight at a task boundary (``TaskRunner.preempt_gpu``), waits for the
        GPU worker to finish its batch, and unloads every model. The hold ends
        once *lease* is granted or released (``_on_resource_lease``), and the
        finders find the pictures that were not processed again.

        Returns:
            The worker types stopped, for the snapshot's ``preempted`` entries.
        """
        if self._task_runner is None or self._closed:
            return []
        if self._work_planner is not None:
            self._yield_holds.add(lease.id)
            self._work_planner.hold(lease.id, None)
            if lease.state.value != "waiting":
                # Granted or withdrawn while the hold was being taken: nothing
                # needs the room any more, so no GPU work is stopped. Released
                # here even if the listener already ended it, since its
                # release can land before this hold does.
                self._yield_holds.discard(lease.id)
                self._work_planner.release(lease.id)
                return []
        stopped = self._task_runner.preempt_gpu(f"preempted by {lease.label}")
        # The unload runs on the GPU worker once the batch in flight ends; the
        # planner hold keeps new work off, so that batch is the last before
        # the room is made. A lease granted meanwhile has its room, and
        # unloading then would only cost the next batch a reload.
        task = self._unload_models_on_worker(
            when=lambda: lease.state.value == "waiting" and not self._closed
        )
        # Briefly: this runs on the arbiter's one thread, which every other
        # lease waits on.
        if task is not None and not task.wait(YIELD_WAIT_S):
            logger.info(
                "The GPU worker is still finishing its batch; the models are "
                "unloaded once it does, for %s (%s)",
                lease.id,
                lease.label,
            )
        return stopped

    def _queue_cuda_suspend(self) -> None:
        """Have the GPU worker unload the models and suspend the CUDA context.

        Called by the arbiter's poll thread while a training run has the card
        to itself (#2557). On the GPU worker, nothing of PixlStash's is using
        the device when the context goes; one request at a time.
        """
        runner = self._task_runner
        pending = self._cuda_suspend_task
        if (
            self._closed
            or runner is None
            or not runner.gpu_worker_alive()
            or (pending is not None and not pending.wait(0))
        ):
            return
        task = DeviceReleaseTask(
            CUDA_SUSPEND_TASK,
            self._unload_and_suspend,
            # Checked on the worker: no unload under PixlStash's own GPU work.
            when=lambda: self._arbiter.wants_suspend(CUDA_SUSPEND_TASK),
        )
        try:
            runner.submit(task)
        except RuntimeError as exc:
            logger.warning(
                "Could not queue the CUDA suspend, the task runner is stopped: %s",
                exc,
            )
            return
        self._cuda_suspend_task = task

    def _unload_and_suspend(self) -> None:
        self.unload_models()
        self._arbiter.suspend_pixlstash(CUDA_SUSPEND_TASK)

    def _release_yield_hold(self, lease_id: str) -> None:
        if lease_id in self._yield_holds:
            self._yield_holds.discard(lease_id)
            if self._work_planner is not None:
                self._work_planner.release(lease_id)

    def _on_resource_lease(self, payload: dict) -> None:
        """Forward an arbiter event to the clients; end a make-room hold."""
        if payload.get("change") in ("granted", "released"):
            self._release_yield_hold(payload.get("lease_id"))
        self.notify(EventType.RESOURCE_LEASE, payload)

    def import_default_data(self, add_tagger_test_images: bool = False):
        """
        Import default data into the vault.
        Extend this method to add default pictures or metadata as needed.
        """
        # Add Logo.png to every vault

        logo_src = os.path.join(os.path.dirname(os.path.dirname(__file__)), "Logo.png")
        logo_dest_folder = self.image_root
        logger.debug(f"logo_dest_folder in _import_default_data: {logo_dest_folder}")

        characters = [
            "Esmeralda Vault",
            "Barbara Vault",
            "Barry Vault",
            "Cassandra Vault",
        ]

        def add_character(session: Session, character: Character):
            session.add(character)
            session.commit()
            session.refresh(character)
            char_id = character.id
            char_name = character.name
            # Create reference picture set for this character, using character name
            reference_set = PictureSet(
                name="reference_pictures", description=str(char_name)
            )
            session.add(reference_set)
            session.commit()
            session.refresh(reference_set)
            return char_id, char_name

        for character_name in characters:
            self.db.run_task(
                lambda session: add_character(
                    session,
                    Character(
                        name=character_name, description="Built-in vault character"
                    ),
                ),
                priority=DBPriority.IMMEDIATE,
            )

        picture = ImageUtils.create_picture_from_file(
            image_root_path=logo_dest_folder,
            source_file_path=logo_src,
        )
        picture.description = "PixlStash Logo"
        picture.imported_at = datetime.datetime.now(datetime.timezone.utc)

        assert picture.file_path

        def add_picture(session: Session, picture: Picture):
            session.add(picture)
            session.commit()
            session.refresh(picture)
            return picture

        picture = self.db.run_task(
            lambda session: add_picture(session, picture),
            priority=DBPriority.IMMEDIATE,
        )

        if add_tagger_test_images:
            # Add all pictures/TaggerTest*.png
            for file in os.listdir(
                os.path.join(os.path.dirname(os.path.dirname(__file__)), "pictures")
            ):
                if file.startswith("TaggerTest") and file.endswith(".png"):
                    src_path = os.path.join(
                        os.path.dirname(os.path.dirname(__file__)),
                        "pictures",
                        file,
                    )
                    pic = ImageUtils.create_picture_from_file(
                        image_root_path=logo_dest_folder,
                        source_file_path=src_path,
                    )
                    pic.description = os.path.basename(src_path)
                    pic.imported_at = datetime.datetime.now(datetime.timezone.utc)
                    assert pic.file_path
                    self.db.run_task(
                        add_picture,
                        pic,
                        priority=DBPriority.IMMEDIATE,
                    )
                    logger.debug(f"Imported default picture: {pic.file_path}")
        logger.info("Imported default data into the vault.")
