"""Finder for the drawn-face pass: pictures with faces the anime detector has not seen."""

import time
from typing import Callable

from sqlalchemy.orm import load_only
from sqlmodel import select

from pixlstash.db_models.picture import Picture
from pixlstash.inference.anime_face_detector import AnimeFaceDetector, model_path
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import TaskCancelledError
from pixlstash.tasks.base_task_finder import SimpleMissingFinder
from pixlstash.tasks.device_release_task import DeviceReleaseTask
from pixlstash.tasks.drawn_face_task import DrawnFaceTask
from pixlstash.tasks.model_file_watch import ModelFileWatch
from pixlstash.tasks.task_type import TaskType
from pixlstash.utils.path_utils import LibraryRootsUnavailable
from pixlstash.utils.service.scope_table import without_ids
from pixlstash.utils.vram_utils import is_vram_oom

logger = get_logger(__name__)

# How long a failed task (the model download, most likely) pauses the pass, so
# an offline machine does not retry the download on every planner sweep.
RETRY_AFTER_FAILURE_S = 600.0


class MissingDrawnFaceFinder(SimpleMissingFinder):
    """Queue :class:`DrawnFaceTask` for pictures whose ``drawn_faces_checked`` is NULL.

    Only pictures that already have face rows (``faces.any()``): face extraction
    writes those, the sentinel included, so the drawn pass always runs after it
    and appends rather than racing it.
    """

    def __init__(self, database, engine_getter: Callable, resolve_source):
        super().__init__(database)
        self._resolve_source = resolve_source
        self._engine_getter = engine_getter
        self._paused_until = 0.0
        self._model_files = ModelFileWatch(model_path)

    def finder_name(self) -> str:
        return "MissingDrawnFaceFinder"

    def depends_on(self) -> "list[TaskType]":
        return [TaskType.FACE_EXTRACTION]

    def _batch_size(self) -> int:
        return DrawnFaceTask.BATCH_SIZE

    def _guard(self) -> bool:
        return self._engine_getter() is not None and (
            time.monotonic() >= self._paused_until or self._model_files.changed()
        )

    def _fetch_candidates(self, session, limit: int) -> list:
        return self.fetch_missing(
            session, limit, self._db.unprocessable_images.active_suppressed_ids()
        )

    @staticmethod
    def fetch_missing(
        session, limit: int, suppressed_ids: set[int] | None = None
    ) -> list:
        """Up to *limit* unchecked pictures with faces, none of *suppressed_ids*."""
        stmt = (
            select(Picture)
            .options(load_only(Picture.id, Picture.file_path))
            .where(Picture.drawn_faces_checked.is_(None))
            .where(Picture.deleted.is_(False))
            .where(Picture.file_path.is_not(None))
            .where(Picture.faces.any())
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        return session.exec(stmt.order_by(Picture.id).limit(limit)).all()

    def _create_task(self, pictures: list):
        return DrawnFaceTask(
            database=self._db,
            engine=self._engine_getter(),
            pictures=pictures,
            resolve_source=self._resolve_source,
        )

    def on_task_complete(self, task, error) -> None:
        # A stop to make room on the GPU, a GPU that was briefly full or a folder
        # list that cannot be read says nothing about the detector.
        if (
            error is not None
            and not isinstance(error, (TaskCancelledError, LibraryRootsUnavailable))
            and not is_vram_oom(error)
        ):
            self._model_files.note_failure()
            self._paused_until = time.monotonic() + RETRY_AFTER_FAILURE_S
            logger.warning(
                "The drawn-face pass failed (%s); pausing it for %d s.",
                error,
                RETRY_AFTER_FAILURE_S,
            )
        super().on_task_complete(task, error)

    def on_all_tasks_complete(self) -> DeviceReleaseTask | None:
        """Release the detector's session once the pass is done, unless kept."""
        if self._keep_models_in_memory():
            return None
        return DeviceReleaseTask(
            "ReleaseDrawnFaceModel",
            AnimeFaceDetector.release,
            when=lambda: not self._keep_models_in_memory(),
        )

    def _keep_models_in_memory(self) -> bool:
        engine = self._engine_getter()
        return engine is not None and getattr(engine, "keep_models_in_memory", False)
