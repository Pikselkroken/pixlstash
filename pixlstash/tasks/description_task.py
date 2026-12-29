from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Iterator

from sqlmodel import Session

from pixlstash.database import DBPriority
from pixlstash.db_models import Picture
from pixlstash.inference.workflows.description import DescriptionWorkflow
from pixlstash.pixl_logging import get_logger
from pixlstash.services.set_lock_service import locked_picture_ids
from pixlstash.tagger_plugins.registry import (
    plugin_allows_cpu_spillover,
    plugin_display_name,
    plugin_loaded_vram_mb,
)
from pixlstash.tasks.base_task import BaseTask, QueueType, TaskPriority
from pixlstash.utils.accelerator import is_accelerated
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.vram_utils import is_vram_oom

if TYPE_CHECKING:
    from pixlstash.inference.engine import InferenceEngine


logger = get_logger(__name__)


class DescriptionTask(BaseTask):
    """Task for generating and persisting description batches.

    Args:
        database: Vault database instance.
        workflow: :class:`~pixlstash.inference.workflows.description.DescriptionWorkflow`
            used to generate captions.
        pictures: Pictures to process in this batch.
    """

    CPU_SPILLOVER_REUSE_GRACE_S = 8.0
    _cpu_spillover_engine: "InferenceEngine | None" = None
    _cpu_spillover_last_used_at: float = 0.0
    _cpu_spillover_lock = threading.Lock()

    def __init__(
        self,
        database,
        workflow: DescriptionWorkflow,
        pictures: list[Picture],
        engine_override: str | None = None,
        interactive: bool = False,
        captioner: str | None = None,
    ):
        picture_ids = [pic.id for pic in (pictures or []) if getattr(pic, "id", None)]
        super().__init__(
            task_type="DescriptionTask",
            params={
                "picture_ids": picture_ids,
                "batch_size": len(picture_ids),
            },
        )
        self._db = database
        self._workflow = workflow
        self._pictures = pictures or []
        self._cpu_spillover_enabled = False
        self._engine_override = engine_override
        self._interactive = interactive
        # The captioner the batch counts for: the one it was handed out for,
        # then, once it starts, the one the workflow runs.
        self.captioner = captioner

    @property
    def priority(self) -> TaskPriority:
        return TaskPriority.URGENT if self._interactive else TaskPriority.LOW

    @property
    def queue_type(self) -> QueueType:
        return QueueType.GPU

    def _plugin_name(self) -> str:
        if self._engine_override is not None:
            return self._engine_override
        return self._workflow.tagger_settings.get(
            "active_description_plugin", "florence2"
        )

    def model_name(self) -> str:
        return plugin_display_name(self._plugin_name())

    def allow_cpu_spillover(self) -> bool:
        return plugin_allows_cpu_spillover(
            self._plugin_name(), self._workflow.tagger_settings
        )

    def enable_cpu_spillover(self) -> None:
        # Not when the model is on the CPU already (a card too old for ONNX
        # Runtime): a second engine would only load it into RAM twice.
        self._cpu_spillover_enabled = is_accelerated(
            self._workflow.device_for(self._plugin_name())
        )

    @classmethod
    def _acquire_cpu_spillover_engine(
        cls, image_root: str, tagger_settings: dict
    ) -> "InferenceEngine":
        with cls._cpu_spillover_lock:
            if cls._cpu_spillover_engine is None:
                from pixlstash.inference.engine import InferenceEngine

                logger.debug("DescriptionTask: creating CPU spillover InferenceEngine.")
                cls._cpu_spillover_engine = InferenceEngine.create(
                    device="cpu",
                    image_root=image_root,
                )
            # A copy kept across a library switch would read the old folder.
            cls._cpu_spillover_engine.image_root = image_root
            # The configured captioner and its settings, not the defaults.
            cls._cpu_spillover_engine.set_tagger_settings(tagger_settings)
            cls._cpu_spillover_last_used_at = time.perf_counter()
            return cls._cpu_spillover_engine

    @classmethod
    def release_idle_cpu_spillover_engine(cls, force: bool = False) -> None:
        with cls._cpu_spillover_lock:
            engine = cls._cpu_spillover_engine
            if engine is None:
                return
            if not force:
                idle_s = time.perf_counter() - cls._cpu_spillover_last_used_at
                if idle_s < cls.CPU_SPILLOVER_REUSE_GRACE_S:
                    return
            cls._cpu_spillover_engine = None
        try:
            engine.close()
        except Exception as exc:
            logger.debug("DescriptionTask CPU spillover engine close failed: %s", exc)

    def estimated_vram_mb(self) -> int:
        try:
            return max(
                0,
                self._workflow.estimate_vram_mb(
                    len(self._pictures), plugin_name=self._engine_override
                ),
            )
        except Exception as exc:
            logger.debug(
                "DescriptionTask: VRAM estimate failed for %d picture(s); "
                "assuming 0: %s",
                len(self._pictures),
                exc,
            )
            return 0

    def loaded_vram_mb(self) -> int:
        return plugin_loaded_vram_mb(self._plugin_name())

    def _run_task(self):
        if not self._pictures:
            return {"changed_count": 0, "changed": []}

        # The description each picture was handed with, taken before the batch
        # overwrites ``pic.description`` with what it generated.
        read = {pic.id: pic.description for pic in self._pictures}
        descriptions_generated = self._generate_descriptions_batch(self._pictures)
        if not descriptions_generated:
            return {"changed_count": 0, "changed": []}

        def update_descriptions(session: Session, pics):
            # Defense in depth: a picture frozen by a locked set has a read-only
            # description (rule 3) - never persist a machine-regenerated caption
            # onto it, even if one was generated for an in-flight task.
            locked = locked_picture_ids(session, [pic.id for pic in pics])
            changed = []
            kept = []
            for pic in pics:
                if pic.id in locked:
                    continue
                db_pic = session.get(Picture, pic.id)
                if db_pic is None:
                    continue
                # Written only over the description the batch read. A batch can
                # run for minutes, and a caption a person types meanwhile, or a
                # request for another engine's caption, is a write on this same
                # writer thread: it is already in the row here, or lands after.
                if db_pic.description != read[pic.id]:
                    kept.append(pic.id)
                    continue
                db_pic.description = pic.description
                session.add(db_pic)
                changed.append((Picture, pic.id, "description", pic.description))
            session.commit()
            if kept:
                logger.info(
                    "DescriptionTask: ids=%s were given a description while the "
                    "batch ran; theirs is kept",
                    kept,
                )
            return changed

        changed = self._db.run_task(
            update_descriptions,
            descriptions_generated,
            priority=DBPriority.LOW,
        )

        return {
            "changed_count": len(changed),
            "changed": changed,
        }

    def _generate_descriptions_batch(self, pictures: list[Picture]) -> list[Picture]:
        picture_ids = [pic.id for pic in pictures]
        # Drop pictures frozen by a locked set: their description is read-only
        # (rule 3), so never machine-regenerate it. MissingDescriptionFinder also
        # excludes them; this covers the interactive/detection dispatch path too.
        locked = self._db.run_immediate_read_task(locked_picture_ids, picture_ids)
        if locked:
            logger.info(
                "DescriptionTask: skipping %d locked picture(s) %s "
                "(frozen description)",
                len(locked),
                sorted(locked),
            )
            pictures = [pic for pic in pictures if pic.id not in locked]
            picture_ids = [pid for pid in picture_ids if pid not in locked]
            if not pictures:
                return []
        logger.debug(
            "DescriptionTask: Generating descriptions for batch_size=%s ids=%s",
            len(pictures),
            picture_ids,
        )

        if not self._cpu_spillover_enabled:
            self.release_idle_cpu_spillover_engine(force=False)
        active_workflow = self._workflow
        cpu_spillover_engine = None
        if self._cpu_spillover_enabled:
            logger.debug(
                "DescriptionTask %s: using CPU spillover for ids=%s",
                self.id,
                picture_ids,
            )
            cpu_spillover_engine = self._acquire_cpu_spillover_engine(
                self._db.image_root, self._workflow.tagger_settings
            )
            active_workflow = cpu_spillover_engine.description_workflow
        if self._engine_override is None:
            # The active captioner can change while the task waits.
            self.captioner = active_workflow.tagger_settings.get(
                "active_description_plugin", "florence2"
            )

        descriptions_generated = []
        try:
            # The event is the task's own, not the workflow's: with CPU
            # spillover the batch runs on a workflow object built fresh on
            # access (InferenceEngine.description_workflow), so a cancel stored
            # on the workflow would be set on something nobody is running.
            batch_results = active_workflow.generate_batch(
                pictures,
                engine_override=self._engine_override,
                stop_event=self._cancel_event,
            )
        except Exception as exc:
            if is_vram_oom(exc):
                # The GPU was full, so nothing is known about these pictures.
                # Raising leaves every description exactly as it was and hands
                # the batch to BaseTask.run's retry; clearing them here would
                # destroy captions over a transient condition.
                logger.warning(
                    "DescriptionTask ran out of GPU memory for ids=%s; "
                    "descriptions left unchanged: %s",
                    picture_ids,
                    exc,
                )
                raise
            import traceback

            logger.error(
                "DescriptionTask failed for ids=%s: %s\n%s",
                picture_ids,
                exc,
                traceback.format_exc(),
            )
            # The exception says nothing about these pictures (a captioner
            # that did not load, a driver error), so nothing is written:
            # blanking them would exclude them from captioning for good.
            raise
        finally:
            if cpu_spillover_engine is not None:
                # On the class, where the next batch looks: not on this task.
                with DescriptionTask._cpu_spillover_lock:
                    DescriptionTask._cpu_spillover_last_used_at = time.perf_counter()

        # Blanking is how a picture the model genuinely cannot caption stops
        # being retried for ever - MissingDescriptionFinder selects only NULL
        # or a ``__description::`` sentinel, so an empty string is a permanent
        # exclusion. A cancel is not a failure: it says nothing about these
        # pictures, so leave them exactly as they were and let the finder pick
        # them up on the next run. Nor is an unplugged drive: such a picture is
        # held until its folder is back, and the finder leaves it out meanwhile.
        cancelled = self._cancel_event.is_set()

        if not batch_results:
            if cancelled:
                return []
            if self._engine_override:
                logger.error(
                    "DescriptionTask: plugin %r failed for ids=%s; "
                    "description will be cleared.",
                    self._engine_override,
                    picture_ids,
                )
            for pic in pictures:
                if self._hold_if_unreachable(pic):
                    continue
                pic.description = ""
                descriptions_generated.append(pic)
            return descriptions_generated

        for pic in pictures:
            description = batch_results.get(pic.id)
            if description:
                pic.description = description
            elif cancelled or self._hold_if_unreachable(pic):
                # Skipped by the cancel, never attempted, or on an unplugged
                # drive. Persist nothing.
                continue
            else:
                logger.error("Failed to generate description for picture %s", pic.id)
                pic.description = ""
            descriptions_generated.append(pic)
        return descriptions_generated

    def _hold_if_unreachable(self, pic: Picture) -> bool:
        """Hold *pic* when its drive is unplugged; ``True`` if it is held.

        Another stage may have held it first, so an existing hold counts too.
        """
        file_path = ImageUtils.resolve_picture_path(self._db.image_root, pic.file_path)
        if file_path is None:
            return False
        return self._db.unprocessable_images.hold_if_unreachable(pic.id, file_path)


class Florence2CpuSpillover:
    """Lets a task that runs Florence-2 on ``self._engine`` move to the CPU.

    Segment and text reading run captioning's model, so a batch the GPU has no
    room for uses captioning's CPU engine: one copy in RAM serves all three.
    """

    _cpu_spillover_enabled = False

    def allow_cpu_spillover(self) -> bool:
        return plugin_allows_cpu_spillover("florence2", self._engine.tagger_settings)

    def enable_cpu_spillover(self) -> None:
        # As in DescriptionTask: no second copy of a model already on the CPU.
        self._cpu_spillover_enabled = is_accelerated(self._engine.device)

    @contextmanager
    def _florence_engine(self) -> "Iterator[InferenceEngine]":
        """The engine this batch runs on: the task's own, or the CPU copy."""
        if not self._cpu_spillover_enabled:
            DescriptionTask.release_idle_cpu_spillover_engine()
            yield self._engine
            return
        try:
            yield DescriptionTask._acquire_cpu_spillover_engine(
                self._db.image_root, self._engine.tagger_settings
            )
        finally:
            with DescriptionTask._cpu_spillover_lock:
                DescriptionTask._cpu_spillover_last_used_at = time.perf_counter()
