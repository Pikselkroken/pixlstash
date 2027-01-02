"""Finder for pictures whose text has not been read."""

from typing import Callable

from pixlstash.tasks.base_task import TaskCancelledError
from pixlstash.utils.path_utils import LibraryRootsUnavailable

from .base_task_finder import BaseDeferringFinder, SimpleMissingFinder
from .ocr_task import OcrTask
from .task_type import TaskType


class MissingOcrFinder(SimpleMissingFinder, BaseDeferringFinder):
    """Find text-heavy pictures with no ``ocr_text`` and create OcrTasks.

    Waits for text scoring, which decides which pictures qualify. It does not
    wait for captioning and is not switched off with it: the planner only gives
    a finder its turn once every finder it ``depends_on`` has reported no work
    left, so depending on captioning meant reading never started until the whole
    library was captioned, and the captioning switch then closed the guard in
    its place. Reading loads Florence-2 through ``InferenceEngine.read_text``
    whatever captioning is set to; ``ensure_captioning_ready`` does not consult
    the setting. Both queue on the GPU, and a background read is
    ``TaskPriority.LOW``, so captioning keeps the card.

    Background reading therefore has no off switch, and the captioning setting
    was serving as one: with it unset nothing loaded the checkpoint. The cost
    is bounded rather than continuous, since the finder runs out of work once
    the qualifying pictures are read and only wakes for new ones, but a library
    that wants no model loaded at all cannot say so today. That wants a setting
    of reading's own rather than captioning's borrowed back.

    A task that fails defers its pictures for the rest of the session
    (:class:`BaseDeferringFinder`): the pictures stay unread, and without
    this a reader that cannot load would be handed the same batch every planner
    cycle. Read again reaches a deferred picture without the finder.
    """

    _IDS_PARAM = "picture_ids"
    _TRANSIENT = (TaskCancelledError, LibraryRootsUnavailable)
    _WHAT = "Reading the text in pictures"

    def __init__(self, database, engine_getter: Callable, resolve_source):
        super().__init__(database)
        self._resolve_source = resolve_source
        self._engine_getter = engine_getter

    def finder_name(self) -> str:
        return "MissingOcrFinder"

    def depends_on(self) -> list[TaskType]:
        return [TaskType.TEXT_SCORE]

    def _guard(self) -> bool:
        # An engine is all reading needs: ``read_text`` loads Florence-2 itself.
        return self._engine_getter() is not None

    def _batch_size(self) -> int:
        return OcrTask.BATCH_SIZE

    def _fetch_candidates(self, session, limit: int) -> list:
        pictures = OcrTask.find_unread_pictures(
            session,
            limit + len(self._deferred),
            self._db.unprocessable_images.active_suppressed_ids(),
        )
        return [pic for pic in pictures if pic.id not in self._deferred]

    def _create_task(self, pictures: list):
        return OcrTask(
            database=self._db,
            engine=self._engine_getter(),
            pictures=pictures,
            resolve_source=self._resolve_source,
        )
