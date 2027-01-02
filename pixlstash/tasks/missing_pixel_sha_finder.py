"""Finder for pictures missing the tier-1 exact-duplicate hash."""

from pixlstash.tasks.base_task_finder import SimpleMissingFinder
from pixlstash.tasks.pixel_sha_task import PixelShaTask


class MissingPixelShaFinder(SimpleMissingFinder):
    """Queue :class:`PixelShaTask` for pictures whose ``pixel_sha`` is NULL.

    Tier 1 of the duplicate queue groups on ``picture.pixel_sha``; a NULL there
    is a duplicate nobody can find. Reading a file to digest it is cheap next to
    the embedding pipeline, so this runs at one task in flight and gets out of
    the way.
    """

    def __init__(self, database, resolve_source):
        super().__init__(database)
        self._resolve_source = resolve_source
        self._suppressed_ids: set[int] = set()

    def finder_name(self) -> str:
        return "MissingPixelShaFinder"

    def max_inflight_tasks(self) -> int:
        return 1

    def _batch_size(self) -> int:
        return PixelShaTask.BATCH_SIZE

    def find_task(self):
        # Built before the read: on a cache miss it stats every held file, which
        # on a dropped network share waits for the mount to time out.
        self._suppressed_ids = self._db.unprocessable_images.active_suppressed_ids()
        return super().find_task()

    def _fetch_candidates(self, session, limit: int) -> list:
        return PixelShaTask.find_pictures_missing_pixel_sha(
            session, limit, self._suppressed_ids
        )

    def _create_task(self, pictures: list):
        return PixelShaTask(
            database=self._db, pictures=pictures, resolve_source=self._resolve_source
        )
