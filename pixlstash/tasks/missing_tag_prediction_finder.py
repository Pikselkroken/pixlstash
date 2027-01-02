import time
from typing import Callable

from sqlalchemy import and_, func
from sqlalchemy.orm import load_only
from sqlmodel import Session, select

from pixlstash.db_models import (
    Picture,
    Tag,
    TAG_SENTINEL_LIKE_PATTERN,
    TAG_SENTINEL_ESCAPE_CHAR,
)
from pixlstash.db_models.tag_prediction import (
    TagPrediction,
    UNKNOWN_MODEL_VERSION,
    is_plugin_model_version,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import TaskCancelledError
from pixlstash.utils.vram_utils import is_vram_oom
from pixlstash.utils.service.scope_table import without_ids
from pixlstash.utils.service.label_ledger import HUMAN, MANUAL_MODEL_VERSION
from .base_task_finder import SimpleMissingFinder
from .tag_prediction_backfill_task import TagPredictionBackfillTask
from .task_type import TaskType


logger = get_logger(__name__)

# How long a failed backfill (the tagger not loading, most likely) pauses the
# pass, so the load is not tried again on every planner sweep.
RETRY_AFTER_FAILURE_S = 600.0


class MissingTagPredictionFinder(SimpleMissingFinder):
    """Find pictures without tag predictions, or with another model's, and score them.

    Predictions are only ever written by the PixlStash tagger, in the same pass
    that applies tags. Pictures tagged before that became inline (or by another
    engine then) keep their tags but have zero ``tag_prediction`` rows, and
    nothing revisits them: ``MissingTagFinder`` only re-tags pictures carrying a
    retag sentinel. This finder closes that gap by running the tagger for raw
    scores only and writing predictions against the existing tags, without
    re-tagging (which would replace the curated tag set).

    Once no such picture is left, it hands out the pictures whose built-in
    predictions come from another model than the one in use, so a new tagger
    model scores the library once. Tagged or not: tag health and the tag scans
    read the predictions of pictures that lack a tag. Rows the tagger does not
    replace (human-labelled, ``manual`` and plugin ones) make no picture due.
    """

    def __init__(self, database, engine_getter: Callable):
        super().__init__(database)
        self._engine_getter = engine_getter
        self._reset_generation = 0
        self._paused_until = 0.0
        # Outlives each task, so a picture the tagger always fails on is given
        # zero rows after TAGGER_FAILURE_LIMIT backfills.
        self._tagger_failures: dict[int, int] = {}
        # Pictures the model in use could not score. They keep the older rows,
        # so only this keeps them from being handed out again until a restart.
        # Replaced, never changed in place: other threads read it.
        self._unscorable: frozenset[int] = frozenset()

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
        return self._is_tagger_active(engine)

    @staticmethod
    def _is_tagger_active(engine) -> bool:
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
        # Before the ids are free to be handed out again.
        self._unscorable |= task.unscored_ids
        super().on_task_complete(task, error)

    def find_task(self):
        # Before the read: a retag landing between the two must make the task
        # older than the reset, never newer (#1367).
        self._reset_generation = self._db.tag_resets.current()
        return super().find_task()

    def _fetch_candidates(self, session: Session, limit: int) -> list:
        suppressed_ids = self._db.unprocessable_images.active_suppressed_ids()
        # Never both in one batch: of several pictures without an answer the
        # task blames the lowest id, which must be the one handed out first.
        return self._fetch_missing_predictions(
            session, limit, suppressed_ids
        ) or self._fetch_outdated_predictions(session, limit, suppressed_ids)

    def count_outdated_predictions(
        self, session: Session, suppressed_ids: set[int]
    ) -> int:
        """Count the pictures still to score again with the model in use.

        Zero while the settings keep this pass from running. A pause after a
        failure does not change the count.
        """
        engine = self._engine_getter()
        if engine is None or not self._is_tagger_active(engine):
            return 0
        stmt = self._select_outdated(session, suppressed_ids)
        if stmt is None:
            return 0
        return session.exec(stmt.with_only_columns(func.count(Picture.id))).one()

    def _fetch_outdated_predictions(
        self, session: Session, limit: int, suppressed_ids: set[int]
    ) -> list:
        stmt = self._select_outdated(session, suppressed_ids)
        if stmt is None:
            return []
        return session.exec(
            stmt.options(load_only(Picture.id, Picture.file_path))
            .order_by(Picture.id)
            .limit(limit)
        ).all()

    def _select_outdated(self, session: Session, suppressed_ids: set[int]):
        """Select the pictures with rows a pass of the model in use replaces.

        Returns:
            The statement, or ``None`` when every row is the current model's.
        """
        versions = self._outdated_versions(session)
        if not versions:
            return None
        # The rows `TagTask._write_predictions_from_tags` deletes as stale.
        replaced = and_(
            TagPrediction.model_version.in_(versions),
            TagPrediction.label_source.is_distinct_from(HUMAN),
        )
        # A picture waiting for a tag pass gets its rows from that one (#1367).
        has_sentinel = Tag.tag.like(
            TAG_SENTINEL_LIKE_PATTERN, escape=TAG_SENTINEL_ESCAPE_CHAR
        )
        stmt = select(Picture).where(
            Picture.tag_predictions.any(replaced),
            ~Picture.tags.any(has_sentinel),
            Picture.deleted.is_(False),
            Picture.file_path.is_not(None),
        )
        return without_ids(stmt, session, suppressed_ids | self._unscorable, Picture.id)

    def _outdated_versions(self, session: Session) -> list[str]:
        """The stored built-in model versions other than the one in use."""
        stored = []
        # One index step per version. SQLite reads every row for a DISTINCT,
        # and this runs on each planner sweep.
        version = ""
        while version is not None:
            version = session.exec(
                select(func.min(TagPrediction.model_version)).where(
                    TagPrediction.model_version > version
                )
            ).one()
            if version not in (None, MANUAL_MODEL_VERSION) and not (
                is_plugin_model_version(version)
            ):
                stored.append(version)
        engine = self._engine_getter()
        if not stored or engine is None:
            return []
        current = engine.tagging_workflow.active_model_version(
            engine_override="pixlstash_tagger"
        )
        if current == UNKNOWN_MODEL_VERSION:
            return []
        return [version for version in stored if version != current]

    @staticmethod
    def _fetch_missing_predictions(
        session: Session, limit: int, suppressed_ids: set[int] | None = None
    ) -> list:
        has_sentinel = Tag.tag.like(
            TAG_SENTINEL_LIKE_PATTERN, escape=TAG_SENTINEL_ESCAPE_CHAR
        )
        has_real_tag = Picture.tags.any(and_(Tag.tag.is_not(None), ~has_sentinel))
        no_prediction = ~Picture.tag_predictions.any()
        stmt = select(Picture).where(
            has_real_tag,
            no_prediction,
            Picture.deleted.is_(False),
            Picture.file_path.is_not(None),
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        return session.exec(
            stmt.options(load_only(Picture.id, Picture.file_path))
            .order_by(Picture.id)
            .limit(limit)
        ).all()
