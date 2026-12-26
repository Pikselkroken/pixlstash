import json
import os
import threading

from sqlalchemy.orm import load_only
from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.db_models import Generation, Picture
from pixlstash.hub import workflow_versions
from pixlstash.hub.workflow_card_reads import (
    is_run_filed_workflow,
    workflow_of_variant,
)
from pixlstash.hub.workflows import record_api_graph, record_reduction
from pixlstash.pixl_logging import get_logger
from pixlstash.services.a1111_recipe import reduce_a1111
from pixlstash.services.workflow_ghost_service import enqueue_ghost_cascade_in_session
from pixlstash.services.workflow_hash import HASH_VERSION, WorkflowGraphError
from pixlstash.services.workflow_inbox import content_hash as document_content_hash
from pixlstash.tasks.base_task import BaseTask, TaskPriority
from pixlstash.utils.comfyui_utilities import (
    extract_comfy_workflow_info,
    extract_generation_info,
    find_comfy_api_prompt,
    find_comfy_workflow,
    is_api_format,
)
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.workflow_ids import tagged_workflow_id


logger = get_logger(__name__)


class ComfyUIExtractionTask(BaseTask):
    """Backfill task: read ComfyUI workflow metadata from existing picture files and store in DB.

    Runs once per picture on first startup after the 0005 migration.  Any picture
    where new ComfyUI data is found has its text_embedding cleared so that the
    TextEmbeddingTask will regenerate it with the full workflow context.

    It also files the picture's workflow in the **hub** (plan §B3). That happens
    here rather than in a backfill of its own because this task has already
    opened the file and parsed its chunks: a second pass would re-read every
    image in the library to parse what this one just parsed, and would have to
    reinvent the resumability, cancellation, progress and finder it inherits by
    being here. The hub rows are content-addressed and deliberately outlive the
    picture, which is the point of the whole feature -- otherwise dehydrating a
    stack would delete the graph its own rehydrate promise depends on.

    Without a hub (the CLI tools, most tests) the workflow columns are left
    alone, so a vault that later gains one is scanned then rather than being
    marked scanned with nothing recorded.

    **And it records how the picture was made**: the instance row in the hub
    (the parameters, per library) and the ``generation`` row in the vault (the
    seed). Pictures filed before those existed come back through here once,
    migration 0118 having cleared their scanned marker. That revisit **never
    loses a key it already had**: a file that cannot be read now (a stripped
    copy) keeps its hashes, and gets a generation with no seed. A picture on an
    unplugged drive is held until the drive is back, then scanned.
    """

    BATCH_SIZE = 32

    def __init__(
        self,
        database,
        image_root: str,
        pictures: list[Picture],
        hub=None,
        on_hub_failure=None,
        library_uuid=None,
    ):
        picture_ids = [pic.id for pic in (pictures or []) if getattr(pic, "id", None)]
        super().__init__(
            task_type="ComfyUIExtractionTask",
            params={
                "picture_ids": picture_ids,
                "batch_size": len(picture_ids),
            },
        )
        self._db = database
        self._image_root = image_root
        self._pictures = pictures or []
        self._hub = hub
        self._on_hub_failure = on_hub_failure
        self._library_uuid = library_uuid
        self._stop_event = threading.Event()
        # {picture id: content hash of its embedded editor workflow}, read by
        # the scan and compared at persist against the versions of the manual
        # workflow the picture is filed on (`picture.run_workflow_version`).
        self._editor_hashes: dict[int, str] = {}

    def on_cancel(self) -> None:
        self._stop_event.set()

    @property
    def priority(self) -> TaskPriority:
        return TaskPriority.LOW

    def _run_task(self):
        if not self._pictures:
            return {
                "checked": 0,
                "found_comfyui": 0,
                "found_workflow": 0,
                "workflow_ids": [],
            }

        picture_ids = [pic.id for pic in self._pictures]

        def fetch_fresh(session: Session, ids: list[int]) -> list[Picture]:
            return session.exec(
                select(Picture)
                .where(Picture.id.in_(ids))
                .options(
                    load_only(
                        Picture.id,
                        Picture.file_path,
                        Picture.comfyui_models,
                        Picture.workflow_instance_hash,
                    )
                )
            ).all()

        fresh_pictures = self._db.run_immediate_read_task(fetch_fresh, picture_ids)

        # (picture_id, positive_prompt, models_json, loras_json, clear_embedding,
        #  write_comfyui)
        #
        # `write_comfyui` is False for a picture a PRE-B3 run already extracted
        # and which is back here only for the workflow scan. Widening the
        # finder's predicate to `workflow_hash_version IS NULL` re-queues every
        # such picture on a library's first B3 start, and rewriting its ComfyUI
        # columns from a second read is not a no-op: a file that has since moved
        # or been stripped replaces real stored models and LoRAs with the "[]"
        # sentinel. The extraction happened once; the revisit only adds keys.
        updates: list[tuple] = []
        # (picture_id, topology_hash, structural_hash, instance_hash, seed,
        # run_workflow_id). Absent from
        # this list when it was NOT scanned for a workflow -- no hub attached, or
        # a hub write that failed -- so `workflow_hash_version IS NULL` keeps
        # meaning "never scanned" and the finder hands it back later.
        workflow_updates: list[tuple] = []
        checked = 0
        found_comfyui = 0

        for pic in fresh_pictures:
            if self._stop_event.is_set():
                logger.debug(
                    "ComfyUIExtractionTask cancelled, stopping early at task %s",
                    self.id,
                )
                break
            resolved = ImageUtils.resolve_picture_path(self._image_root, pic.file_path)

            # Already extracted by a pre-B3 run: this visit is for the workflow
            # keys alone and must leave the ComfyUI columns exactly as they are.
            write_comfyui = pic.comfyui_models is None
            revisit = pic.workflow_instance_hash is not None

            if not resolved or not os.path.exists(resolved):
                # Held, not marked checked, while its drive is unplugged: the
                # finder looks only for an unchecked picture. Another stage may
                # have held it first.
                if resolved and self._db.unprocessable_images.hold_if_unreachable(
                    pic.id, resolved
                ):
                    continue
                # Write the sentinel so the finder never re-queues this picture.
                updates.append((pic.id, None, "[]", "[]", False, write_comfyui))
                self._record(workflow_updates, pic.id, None, revisit)
                checked += 1
                continue

            positive_prompt = None
            models = []
            loras = []
            embedded_metadata = None
            try:
                embedded_metadata = ImageUtils.extract_embedded_metadata(resolved)
                # Skipped on a revisit: the answer is already in the row, and
                # this is the expensive half of the parse.
                workflow_info = (
                    extract_comfy_workflow_info(embedded_metadata)
                    if write_comfyui
                    else None
                )
                if workflow_info:
                    positive_prompt = workflow_info.get("positive_prompt") or None
                    models = workflow_info.get("models") or []
                    loras = workflow_info.get("loras") or []
            except Exception as exc:
                logger.debug(
                    "ComfyUIExtractionTask: extraction failed for picture %s (%s): %s",
                    pic.id,
                    resolved,
                    exc,
                )

            # Always write at least "[]" so comfyui_models IS NULL remains the
            # "not yet checked" sentinel and this picture is never revisited.
            models_json = json.dumps(models)
            loras_json = json.dumps(loras)

            had_comfyui = bool(positive_prompt or models or loras)
            if had_comfyui:
                found_comfyui += 1

            updates.append(
                (
                    pic.id,
                    positive_prompt,
                    models_json,
                    loras_json,
                    had_comfyui,
                    write_comfyui,
                )
            )
            # Same file read, same parsed chunks: the hub write is the only
            # extra work, and it is a no-op for a graph already filed.
            self._record(workflow_updates, pic.id, embedded_metadata, revisit)
            checked += 1

        if not updates:
            return {
                "checked": 0,
                "found_comfyui": 0,
                "found_workflow": 0,
                "workflow_ids": [],
            }

        scanned_workflows = {pid: keys for pid, *keys in workflow_updates}
        # (run_workflow_id, structural_hash) of each picture filed under a
        # recipe, as persisted: which workflows' covers and counts just moved.
        filed: list[tuple] = []

        def persist(session: Session, rows: list[tuple]):
            vanished: list[str] = []
            # The batch's pictures and generations in one query each, before
            # anything changes. A `session.get` per picture autoflushed the
            # picture before it: a SELECT and a flush per row, with the flush
            # hooks, twice for a picture with a generation. Each statement
            # lets go of the GIL and waits to get it back, which made this
            # write take seconds under load while every other write queued
            # behind it.
            ids = [row[0] for row in rows]
            pictures = {
                pic.id: pic
                for pic in session.exec(select(Picture).where(Picture.id.in_(ids)))
            }
            generations = {
                gen.picture_id: gen
                for gen in session.exec(
                    select(Generation).where(Generation.picture_id.in_(ids))
                )
            }
            for (
                pid,
                pos_prompt,
                models_json,
                loras_json,
                clear_embedding,
                write_comfyui,
            ) in rows:
                db_pic = pictures.get(pid)
                if db_pic is None:
                    # Destroyed while its file was being read. Its delete queued
                    # the cascade already, but that may have run before the
                    # instance row below was written, so it is queued again.
                    if scanned_workflows.get(pid, (None,) * 5)[2]:
                        vanished.append(scanned_workflows[pid][2])
                    continue
                if write_comfyui:
                    if pos_prompt is not None:
                        db_pic.comfyui_positive_prompt = pos_prompt
                        # Scored against whatever prompt was there before.
                        db_pic.prompt_match = None
                    # Always write the sentinel ("[]" at minimum) so this picture
                    # is never re-queued by the finder.
                    db_pic.comfyui_models = models_json
                    db_pic.comfyui_loras = loras_json
                    # Clear the existing embedding so TextEmbeddingTask
                    # regenerates it with the newly stored ComfyUI context.
                    if clear_embedding:
                        db_pic.text_embedding = None
                if pid in scanned_workflows:
                    topology, structural, instance, seed, run_workflow_id = (
                        scanned_workflows[pid]
                    )
                    # A revisit (a migration's rescan) moves no card's covers,
                    # and announcing it would re-read the grid per batch.
                    first_filing = db_pic.workflow_instance_hash is None
                    # The run-filed workflow its ComfyUI run was tagged with. A
                    # value already there is PixlStash's own run's, and stays.
                    # A tag written now files the picture on that workflow even
                    # without a graph, so it is announced either way.
                    newly_tagged = bool(
                        run_workflow_id and db_pic.run_workflow_id is None
                    )
                    if newly_tagged:
                        db_pic.run_workflow_id = run_workflow_id
                    # Which version made it, when ComfyUI ran it rather than a
                    # PixlStash Run (which records the version it submitted):
                    # the version whose content the embedded editor workflow
                    # is, exactly, or nothing.
                    if db_pic.run_workflow_id and db_pic.run_workflow_version is None:
                        db_pic.run_workflow_version = self._version_made_with(
                            db_pic.run_workflow_id, self._editor_hashes.get(pid)
                        )
                    # Never replaced by NULL: nothing found this time is a fact
                    # about the read, and the keys came from a read that worked.
                    # Written for 0118's same-version revisit. A HASH_VERSION
                    # bump must not rely on it: it would stamp old-rule keys
                    # with the new version.
                    if structural is not None or db_pic.workflow_instance_hash is None:
                        db_pic.workflow_topology_hash = topology
                        db_pic.workflow_structural_hash = structural
                        db_pic.workflow_instance_hash = instance
                    # Set last: it is the marker that the other three are final.
                    db_pic.workflow_hash_version = HASH_VERSION
                    if newly_tagged or (
                        first_filing and db_pic.workflow_structural_hash is not None
                    ):
                        filed.append(
                            (db_pic.run_workflow_id, db_pic.workflow_structural_hash)
                        )
                    if db_pic.workflow_instance_hash is not None:
                        generation = generations.get(pid)
                        if generation is None:
                            session.add(Generation(picture_id=pid, seed=seed))
                        elif seed is not None:
                            generation.seed = seed
                session.add(db_pic)
            session.commit()
            if vanished:
                enqueue_ghost_cascade_in_session(session, vanished)

        self._db.run_task(persist, updates, priority=DBPriority.LOW)
        workflow_ids = self._workflows_of(filed)
        found_workflow = sum(1 for keys in scanned_workflows.values() if keys[0])
        logger.debug(
            "ComfyUIExtractionTask: checked=%s, found_comfyui=%s, found_workflow=%s",
            checked,
            found_comfyui,
            found_workflow,
        )
        return {
            "checked": checked,
            "found_comfyui": found_comfyui,
            "found_workflow": found_workflow,
            "workflow_ids": workflow_ids,
        }

    def _workflows_of(self, filed: list[tuple]) -> list[str]:
        """The workflows the batch's pictures landed on, for the finder to announce.

        A picture a manual workflow's run made is on that workflow; any other is
        on the workflow its recipe is in. A recipe in none yet (its card could
        not be derived) is left out: the backfill finder gives it one later and
        the next full read of the grid shows it.
        """
        hub = self._hub
        ids = set()
        for run_workflow_id, structural_hash in filed:
            if run_workflow_id:
                ids.add(run_workflow_id)
            elif hub is not None:
                try:
                    workflow_id = workflow_of_variant(hub, structural_hash)
                except Exception as exc:
                    logger.warning(
                        "ComfyUIExtractionTask: could not read which workflow "
                        "recipe %s is in, so its card is not refreshed: %s",
                        structural_hash,
                        exc,
                    )
                    continue
                if workflow_id:
                    ids.add(workflow_id)
        return sorted(ids)

    def _record(
        self, workflow_updates: list, picture_id: int, embedded_metadata, revisit: bool
    ):
        """File the picture's embedded API graph, or A1111 data, in the hub.

        The rule the two outcomes turn on: **a property of the picture marks it
        scanned; a failure of our own machinery does not.** No graph, an
        unreadable file and a graph the hash layer refuses are all facts about
        the picture and will not change on a re-read, so the marker
        goes down and the finder stops offering it. A hub that could not be
        written is neither, so the picture is left unmarked -- "this could not
        be filed" and "this picture has no workflow" must never be the same row.

        Appends ``(picture_id, topology_hash, structural_hash, instance_hash,
        seed, run_workflow_id)`` when the picture was scanned, and appends
        nothing when it was not. The seed is text; see
        :class:`~pixlstash.db_models.Generation`. ``run_workflow_id`` is
        :meth:`_run_workflow_tag`'s.

        Args:
            workflow_updates: Accumulator for the batch's persist step.
            picture_id: The picture being scanned, for the log lines.
            embedded_metadata: What ``extract_embedded_metadata`` returned, or
                ``None`` for a picture whose file was never opened.
            revisit: The picture already carries keys; see
                :func:`~pixlstash.hub.workflows.record_api_graph`.
        """
        if self._hub is None:
            return
        try:
            run_tag = self._run_workflow_tag(picture_id, embedded_metadata)
            editor_hash = _editor_content_hash(picture_id, embedded_metadata)
            if editor_hash is not None:
                self._editor_hashes[picture_id] = editor_hash
            api_graph = find_comfy_api_prompt(embedded_metadata)
            a1111 = None if api_graph else reduce_a1111(embedded_metadata)
            if api_graph is None and a1111 is None:
                # No executable `prompt` chunk and no A1111 generation data: an
                # imported JPEG or a file whose metadata was stripped. Normal,
                # not a failure, and roughly a third of a real library.
                workflow_updates.append((picture_id, None, None, None, None, run_tag))
                return
            if a1111 is not None:
                keys = record_reduction(
                    self._hub, a1111.nodes, self._library_uuid, revisit=revisit
                )
            else:
                keys = record_api_graph(
                    self._hub, api_graph, self._library_uuid, revisit=revisit
                )
        except WorkflowGraphError as exc:
            # A graph WAS embedded and the hash layer refused it -- malformed
            # `class_type`, non-mapping `inputs`, a cycle. That is permanent, so
            # the picture is marked rather than handed back forever, but it is
            # NOT the same event as carrying no graph and does not get the same
            # silence: the library under-counts by one and somebody has to be
            # able to see why.
            logger.warning(
                "ComfyUIExtractionTask: picture %s carries a workflow the hash "
                "layer refused, so it is filed as having none: %s",
                picture_id,
                exc,
            )
            workflow_updates.append((picture_id, None, None, None, None, run_tag))
            return
        except Exception as exc:
            self._stand_down(picture_id, exc)
            return
        if a1111 is not None:
            seed = a1111.seed
        else:
            seed = extract_generation_info(api_graph).get("seed")
            seed = (
                str(seed)
                if isinstance(seed, int) and not isinstance(seed, bool)
                else None
            )
        workflow_updates.append(
            (
                picture_id,
                keys.topology_hash,
                keys.structural_hash,
                keys.instance_hash,
                seed,
                run_tag,
            )
        )

    def _version_made_with(
        self, workflow_id: str, editor_hash: str | None
    ) -> int | None:
        """The version of *workflow_id* the picture's editor graph is, or ``None``."""
        if editor_hash is None or self._hub is None:
            return None
        try:
            return workflow_versions.version_with_content(
                self._hub, workflow_id, editor_hash
            )
        except Exception as exc:
            # The version is a fact about history, recorded once; a hub read
            # that fails leaves it unknown rather than failing the filing.
            logger.warning(
                "ComfyUIExtractionTask: could not read the versions of workflow "
                "%s, so the version a picture was made with is not recorded: %s",
                workflow_id,
                exc,
            )
            return None

    def _run_workflow_tag(self, picture_id: int, embedded_metadata) -> str | None:
        """The workflow the picture's ComfyUI run was tagged with, if its runs file on it.

        Read off the editor workflow ComfyUI embeds (its ``workflow`` chunk),
        where every document PixlStash stores as a manual workflow carries its
        id. A manual workflow this hub holds, or an automatic one the owner
        saved over (``is_run_filed_workflow``); any other tag (deleted since,
        another machine's, an automatic workflow never saved over) files
        nothing: the picture falls to its automatic workflow.
        """
        if not embedded_metadata:
            return None
        workflow = find_comfy_workflow(embedded_metadata)
        if workflow is None or is_api_format(workflow):
            return None
        tag = tagged_workflow_id(workflow)
        if tag is None:
            return None
        if not is_run_filed_workflow(self._hub, tag):
            logger.info(
                "Picture %s was made by workflow %s, which this hub does not "
                "hold as one its runs file on, so it is filed by its graph instead.",
                picture_id,
                tag,
            )
            return None
        return tag

    def _stand_down(self, picture_id: int, exc: Exception) -> None:
        """Give up on the workflow scan for the rest of this process.

        A hub that cannot be written is not a per-picture problem, and leaving
        the pictures unmarked would otherwise make the finder re-open, re-decode
        and re-parse every image in the library on every planning cycle, forever
        -- reproduced against a read-only hub. So the first failure tells the
        finder to fall back to its pre-B3 predicate, which drains and goes quiet
        exactly as it did before this task learned to hash. One log line, not
        one per picture per cycle. A restart is what tries again, because a
        restart is what proves the hub is writable.
        """
        self._hub = None
        logger.error(
            "ComfyUIExtractionTask: the hub refused picture %s's workflow, so "
            "the workflow scan is standing down for this process and those "
            "pictures stay unscanned. Restart once the hub is writable: %s",
            picture_id,
            exc,
        )
        if self._on_hub_failure is not None:
            self._on_hub_failure()


def _editor_content_hash(picture_id: int, embedded_metadata) -> str | None:
    """The content hash of the editor workflow a picture embeds, or ``None``.

    ``workflow_inbox.content_hash``, the one ``workflow_version.content_hash``
    holds, so a ComfyUI run of a saved version matches that version exactly.
    """
    if not embedded_metadata:
        return None
    workflow = find_comfy_workflow(embedded_metadata)
    if workflow is None or is_api_format(workflow):
        return None
    try:
        return document_content_hash(workflow)
    except (RecursionError, TypeError, ValueError, AttributeError) as exc:
        logger.info(
            "Picture %s: its editor workflow will not hash, so the version it "
            "was made with is not recorded: %s",
            picture_id,
            exc,
        )
        return None
