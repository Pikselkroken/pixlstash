import time
from typing import Callable

from .base_task_finder import BaseTaskFinder
from .image_embedding_task import EmbeddingBackendError, ImageEmbeddingTask
from pixlstash.worker_config import (
    IMAGE_EMBEDDING_MAX_INFLIGHT,
    IMAGE_TASK_PIXEL_BUDGET,
)

from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import TaskCancelledError
from pixlstash.utils.vram_utils import is_vram_oom

logger = get_logger(__name__)

# How long CLIP failing to embed anything pauses the pass, so the load is not
# tried again on every planner sweep.
RETRY_AFTER_FAILURE_S = 600.0


class MissingImageEmbeddingFinder(BaseTaskFinder):
    """Find pending image embedding work and create an ImageEmbeddingTask."""

    def __init__(self, database, engine_getter: Callable, resolve_source):
        super().__init__()
        self._paused_until = 0.0
        self._db = database
        self._resolve_source = resolve_source
        self._engine_getter = engine_getter
        # Pictures a task reported as ``deferred`` (CLIP gave them a non-finite
        # vector, or could not embed them), or whose batch failed: left out for
        # the session, or each is embedded again every sweep.
        self._deferred: set[int] = set()

    def finder_name(self) -> str:
        return "MissingImageEmbeddingFinder"

    def max_inflight_tasks(self) -> int:
        return IMAGE_EMBEDDING_MAX_INFLIGHT

    def find_task(self):
        engine = self._engine_getter()
        if engine is None or time.monotonic() < self._paused_until:
            return None

        batch_size = ImageEmbeddingTask.BATCH_SIZE
        try:
            batch_size = max(
                1, int(engine.clip_embedding_workflow.suggested_batch_size())
            )
        except Exception:
            logger.warning(
                "clip_embedding_workflow.suggested_batch_size() failed, using default batch size",
                exc_info=True,
            )

        # Fetch more than one task worth so _filter_and_claim can skip claimed IDs.
        # Exclude undecodable pictures (issue #585) and deferred ones at the
        # query so they cannot crowd the candidate window and stall real work.
        suppressed_ids = (
            self._db.unprocessable_images.active_suppressed_ids() | self._deferred
        )
        candidates = self._db.run_immediate_read_task(
            lambda session: ImageEmbeddingTask.fetch_work(
                session=session,
                limit=batch_size * IMAGE_EMBEDDING_MAX_INFLIGHT,
                suppressed_ids=suppressed_ids,
            )
        )
        if not candidates:
            return None

        selected = self._filter_and_claim(
            candidates, batch_size, pixel_budget=IMAGE_TASK_PIXEL_BUDGET
        )
        # A task that ended during the query may have deferred some of these
        # after `suppressed_ids` was read, and released them before the claim.
        # They keep the claim just taken: they stay out for the session.
        selected = [row for row in selected if row.id not in self._deferred]
        if not selected:
            return None

        return ImageEmbeddingTask(
            database=self._db,
            clip_workflow=engine.clip_embedding_workflow,
            batch=[(row.id, row.file_path) for row in selected],
            resolve_source=self._resolve_source,
        )

    def on_task_complete(self, task, error) -> None:
        # Recorded before the claims are released: the planner may run
        # `find_task` in between and would hand the pictures straight back.
        self._deferred.update((getattr(task, "result", None) or {}).get("deferred", []))
        if isinstance(error, EmbeddingBackendError):
            # CLIP embeds nothing: every batch would fail the same way.
            self._paused_until = time.monotonic() + RETRY_AFTER_FAILURE_S
            logger.warning(
                "Image embedding failed (%s); pausing it for %d s.",
                error,
                RETRY_AFTER_FAILURE_S,
            )
        elif (
            error is not None
            and not isinstance(error, TaskCancelledError)
            and not is_vram_oom(error)
        ):
            # A stop to make room on the GPU, or a GPU that was briefly full,
            # says nothing about the pictures. Any other failure belongs to
            # this batch: the next sweep would hand the same one out again.
            picture_ids = (getattr(task, "params", None) or {}).get("picture_ids", [])
            self._deferred.update(picture_ids)
            logger.warning(
                "Image embedding failed on a batch of %d pictures (%s); they are "
                "left out until a restart: %s",
                len(picture_ids),
                error,
                picture_ids,
            )
        super().on_task_complete(task, error)
