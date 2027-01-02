import time
from typing import Callable

from sqlalchemy import and_
from sqlalchemy.orm import aliased, load_only
from sqlmodel import Session, select

from pixlstash.db_models import (
    Picture,
    Tag,
    TAG_SENTINEL_LIKE_PATTERN,
    TAG_SENTINEL_ESCAPE_CHAR,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import TaskCancelledError
from pixlstash.utils.vram_utils import is_vram_oom
from pixlstash.utils.service.scope_table import without_ids
from .base_task_finder import SimpleMissingFinder
from .tag_prediction_backfill_task import TagPredictionBackfillTask
from .task_type import TaskType


logger = get_logger(__name__)

# How long a failed backfill (the tagger not loading, most likely) pauses the
# pass, so the load is not tried again on every planner sweep.
RETRY_AFTER_FAILURE_S = 600.0


class MissingTagPredictionFinder(SimpleMissingFinder):
    """Find pictures that have real tags but no tag predictions and back-fill them.

    Predictions are only ever written by the PixlStash tagger, in the same pass
    that applies tags. Pictures tagged before that became inline (or by another
    engine then) keep their tags but have zero ``tag_prediction`` rows, and
    nothing revisits them: ``MissingTagFinder`` only re-tags pictures carrying a
    retag sentinel. This finder closes that gap by running the tagger for raw
    scores only and writing predictions against the existing tags, without
    re-tagging (which would replace the curated tag set).
    """

    def __init__(self, database, engine_getter: Callable):
        super().__init__(database)
        self._engine_getter = engine_getter
        self._reset_generation = 0
        self._paused_until = 0.0
        # Outlives each task, so a picture the tagger always fails on is given
        # zero rows after TAGGER_FAILURE_LIMIT backfills.
        self._tagger_failures: dict[int, int] = {}

    def finder_name(self) -> str:
        return "MissingTagPredictionFinder"

    def depends_on(self) -> list[TaskType]:
        # Stay out of the way of live work: face extraction has GPU priority, and
        # new-import tagging should always run before this catch-up backfill.
        return [TaskType.FACE_EXTRACTION, TaskType.TAGGER]

    def _guard(self) -> bool:
        engine = self._engine_getter()
        if engine is None or time.monotonic() < self._paused_until:
            return False
        try:
            # Tagging turned off entirely (no active tag plugin) means no
            # background inference at all - mirror MissingTagFinder, which bails on
            # a falsy ``active_tag_plugin``. Without this the workflow's
            # ``active or "pixlstash_tagger"`` fallback reports the PixlStash tagger
            # as "enabled" even when the user cleared the active plugin, so this
            # backfill would keep running GPU inference against a disabled tagger.
            active_tag_plugin = (getattr(engine, "tagger_settings", None) or {}).get(
                "active_tag_plugin"
            )
            if not active_tag_plugin:
                return False
            # Only the PixlStash tagger produces the raw scores predictions are
            # built from, so this backfill only applies when it is the active tagger.
            return bool(engine.tagging_workflow.is_pixlstash_tagger_enabled)
        except Exception:
            logger.warning(
                "MissingTagPredictionFinder guard check failed; skipping cycle",
                exc_info=True,
            )
            return False

    def _batch_size(self) -> int:
        engine = self._engine_getter()
        if engine is None:
            return 8
        return max(1, int(engine.tagging_workflow.suggested_task_size()))

    def _create_task(self, pictures: list):
        engine = self._engine_getter()
        if engine is None:
            return None
        return TagPredictionBackfillTask(
            database=self._db,
            tagging_workflow=engine.tagging_workflow,
            pictures=pictures,
            reset_generation=self._reset_generation,
            tagger_failures=self._tagger_failures,
        )

    def resume(self, tagger: str | None = None) -> None:
        """End a pause before its timer: the PixlStash tagger may load now.

        Args:
            tagger: The tagger that may load now, or None for every tagger.
                Only the PixlStash tagger's pause is this finder's.
        """
        if tagger in (None, "pixlstash_tagger"):
            self._paused_until = 0.0

    def on_task_complete(self, task, error) -> None:
        # A stop to make room on the GPU, or a GPU that was briefly full, says
        # nothing about the tagger.
        if (
            error is not None
            and not isinstance(error, TaskCancelledError)
            and not is_vram_oom(error)
        ):
            self._paused_until = time.monotonic() + RETRY_AFTER_FAILURE_S
            logger.warning(
                "The tag prediction backfill failed (%s); pausing it for %d s.",
                error,
                RETRY_AFTER_FAILURE_S,
            )
        super().on_task_complete(task, error)

    def find_task(self):
        # Before the read: a retag landing between the two must make the task
        # older than the reset, never newer (#1367).
        self._reset_generation = self._db.tag_resets.current()
        return super().find_task()

    def _fetch_candidates(self, session: Session, limit: int) -> list:
        return self._fetch_missing_predictions(
            session, limit, self._db.unprocessable_images.active_suppressed_ids()
        )

    @staticmethod
    def _fetch_missing_predictions(
        session: Session, limit: int, suppressed_ids: set[int] | None = None
    ) -> list:
        has_sentinel = Tag.tag.like(
            TAG_SENTINEL_LIKE_PATTERN, escape=TAG_SENTINEL_ESCAPE_CHAR
        )
        # The checks run on an alias walked through the covering
        # ix_picture_deleted, so a picture row, embeddings and all, is read only
        # for an id with no predictions. SQLite runs the checks in the order
        # written, so the prediction check, which rejects nearly every id, is first.
        candidate = aliased(Picture)
        stmt = (
            select(Picture)
            .join(candidate, candidate.id == Picture.id)
            .where(
                candidate.deleted.is_(False),
                ~candidate.tag_predictions.any(),
                candidate.tags.any(and_(Tag.tag.is_not(None), ~has_sentinel)),
                Picture.file_path.is_not(None),
            )
        )
        stmt = without_ids(stmt, session, suppressed_ids, candidate.id)
        return session.exec(
            stmt.options(load_only(Picture.id, Picture.file_path))
            .order_by(candidate.id)
            .limit(limit)
        ).all()
