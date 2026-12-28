from sqlmodel import Session, select

from .base_task_finder import BaseTaskFinder
from .likeness_task import LikenessTask
from pixlstash.database import DBPriority
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.picture_likeness import PictureLikeness, PictureLikenessQueue
from pixlstash.utils.likeness.likeness_parameter_utils import LikenessParameterUtils
from pixlstash.utils.likeness.likeness_utils import LikenessUtils, BulkCandidateArrays
from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)


class MissingLikenessFinder(BaseTaskFinder):
    """Find pending likeness work and create a LikenessTask.

    Caches the decoded bulk candidate arrays (``BulkCandidateArrays``) for the
    duration of each sweep.  With 28k pictures × 2 KB embeddings the cache
    eliminates ~57 MB of repeated SQLite reads and blob deserialization from
    every task cycle.  The cache is invalidated when the queue drains to zero
    (sweep complete) so a fresh DB state is used for the next sweep.
    """

    def __init__(self, database):
        super().__init__()
        self._db = database
        self._bulk_cache: BulkCandidateArrays | None = None
        self._seeded = False
        self._engine = None

    def finder_name(self) -> str:
        return "MissingLikenessFinder"

    def find_task(self):
        # A full restore swaps the database file under this finder and builds
        # a new engine for it (FullRestoreMixin._swap_database). The cache and
        # the seeded flag describe the old file, so a new engine starts over.
        if self._db._engine is not self._engine:
            self._engine = self._db._engine
            self._bulk_cache = None
            self._seeded = False

        # Block pairs until *all* findable parameter work is done.
        has_pending = self._db.run_immediate_read_task(
            LikenessParameterUtils.has_pending_work,
            self._db.unprocessable_images.active_suppressed_ids(),
        )
        if has_pending:
            return None

        has_queue, has_candidates, has_pairs = self._db.run_immediate_read_task(
            self._likeness_state
        )
        logger.debug(
            "MissingLikenessFinder: queue=%s candidates=%s pairs=%s",
            has_queue,
            has_candidates,
            has_pairs,
        )

        # Require at least one fully-ready candidate (embedding + parameters +
        # phash all set).  A queued picture alone is not sufficient because
        # ImageEmbeddingTask enqueues pictures immediately after writing their
        # embeddings, before likeness_parameters or perceptual_hash are ready.
        # Without this guard, the finder spams "building bulk candidate cache…"
        # every planning cycle whenever newly-enqueued pictures lack the other
        # two fields (build_bulk_arrays returns None → cache stays None → loop).
        # No pairs stands for "never swept", but a sweep can also find none:
        # start one sweep per stretch without pairs, not one per turn.
        if has_pairs:
            self._seeded = False
        has_work = has_candidates and (
            has_queue or (not has_pairs and not self._seeded)
        )
        if not has_work:
            # Sweep done - drop the cache so the next sweep gets fresh data.
            self._bulk_cache = None
            return None

        # Build (or reuse) the bulk candidate array cache.
        if self._bulk_cache is None:
            # Seed the queue once at the start of a new sweep.
            self._db.result_or_throw(
                self._db.submit_task(LikenessUtils.seed_queue, priority=DBPriority.LOW)
            )
            self._seeded = True
            logger.info("MissingLikenessFinder: building bulk candidate cache…")
            self._bulk_cache = self._db.run_immediate_read_task(
                LikenessUtils.build_bulk_arrays
            )
            if self._bulk_cache is None:
                return None
            logger.info(
                "MissingLikenessFinder: cache built (%d candidates)",
                len(self._bulk_cache.ids),
            )

        return LikenessTask(database=self._db, bulk_arrays=self._bulk_cache)

    @staticmethod
    def _likeness_state(session: Session) -> tuple[bool, bool, bool]:
        """Whether a ready queued picture, a ready candidate and a pair exist."""

        def any_row(statement) -> bool:
            return session.exec(statement.limit(1)).first() is not None

        return (
            any_row(
                select(PictureLikenessQueue.picture_id).where(LikenessTask.READY_QUEUED)
            ),
            any_row(select(Picture.id).where(*LikenessTask.READY_CANDIDATE)),
            any_row(select(PictureLikeness.picture_id_a)),
        )
