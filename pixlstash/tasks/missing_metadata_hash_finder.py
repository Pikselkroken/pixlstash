"""Finder for pictures whose ``metadata_hash`` is NULL."""

from sqlmodel import select

from pixlstash.db_models.picture import Picture
from pixlstash.tasks.base_task_finder import BaseTaskFinder
from pixlstash.tasks.metadata_hash_backfill_task import MetadataHashBackfillTask

# How long to wait before looking again once a look found less than a full
# batch. ``metadata_hash`` has no index, so each look walks the picture table
# until it has a batch. Nothing waits on a stored hash: a snapshot or a hash
# compare works out a NULL one itself, so a few minutes' delay costs nothing.
_CHECK_INTERVAL_S: float = 300.0


class MissingMetadataHashFinder(BaseTaskFinder):
    """Queue :class:`MetadataHashBackfillTask` for pictures with no hash.

    One task at a time. While each look returns a full batch the next look
    follows as soon as that task is done; after a short or failed batch it
    waits ``_CHECK_INTERVAL_S``, so a write that keeps failing is not retried
    on every planning cycle. The rows of a failed batch come up again in the
    next pass.
    """

    def __init__(self, database):
        super().__init__()
        self._db = database
        self._more = False
        # The last id handed out in this pass. Each look starts after it, so a
        # pass walks the table once rather than over the stored rows again for
        # every batch; a look that finds less than a full batch ends the pass.
        self._after = 0

    def finder_name(self) -> str:
        return "MissingMetadataHashFinder"

    def max_inflight_tasks(self) -> int:
        return 1

    def find_task(self):
        if not self._more and not self._due(_CHECK_INTERVAL_S):
            return None
        self._more = False
        picture_ids = self._db.run_immediate_read_task(
            self._fetch_missing, self._after, MetadataHashBackfillTask.BATCH_SIZE
        )
        full = len(picture_ids) == MetadataHashBackfillTask.BATCH_SIZE
        self._after = picture_ids[-1] if full else 0
        if not picture_ids:
            return None
        return MetadataHashBackfillTask(database=self._db, picture_ids=picture_ids)

    @staticmethod
    def _fetch_missing(session, after: int, limit: int) -> list[int]:
        return list(
            session.exec(
                select(Picture.id)
                .where(Picture.id > after, Picture.metadata_hash.is_(None))
                .order_by(Picture.id)
                .limit(limit)
            ).all()
        )

    def on_task_complete(self, task, error) -> None:
        self._more = (
            error is None
            and len(task.params["picture_ids"]) == MetadataHashBackfillTask.BATCH_SIZE
        )
