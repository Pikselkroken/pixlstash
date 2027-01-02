"""Finder for pictures with a thumbnail whose colour summary is not computed yet."""

from sqlalchemy.orm import load_only
from sqlmodel import select

from pixlstash.db_models.picture import Picture
from pixlstash.tasks.base_task_finder import SimpleMissingFinder
from pixlstash.tasks.colour_shares_task import ColourSharesTask
from pixlstash.utils.service.scope_table import without_ids


class MissingColourSharesFinder(SimpleMissingFinder):
    """Queue :class:`ColourSharesTask` for pictures whose ``colour_shares`` is NULL.

    The probe is served by ``ix_picture_colour_shares_missing``; the thumbnail
    term keeps pictures still waiting for their bitmap out of the candidates.
    One task at a time: decoding a thumbnail is cheap, and the whole backfill
    should take the CPU lightly.
    """

    def __init__(self, database, resolve_source):
        super().__init__(database)
        self._resolve_source = resolve_source

    def finder_name(self) -> str:
        return "MissingColourSharesFinder"

    def max_inflight_tasks(self) -> int:
        return 1

    def _batch_size(self) -> int:
        return ColourSharesTask.BATCH_SIZE

    def _fetch_candidates(self, session, limit: int) -> list:
        return self.fetch_missing(
            session, limit, self._db.unprocessable_images.active_suppressed_ids()
        )

    @staticmethod
    def fetch_missing(
        session, limit: int, suppressed_ids: set[int] | None = None
    ) -> list:
        """Up to *limit* thumbnailed pictures with no colour shares, by id.

        *suppressed_ids*, the pictures whose thumbnail could not be read, stay
        NULL and are left out so they cannot crowd the window (as
        ``MissingThumbnailFinder``).
        """
        stmt = (
            select(Picture)
            .options(load_only(Picture.id, Picture.file_path))
            .where(Picture.colour_shares.is_(None))
            .where(Picture.deleted.is_(False))
            .where(Picture.thumbnail_width.is_not(None))
            .where(Picture.file_path.is_not(None))
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        return session.exec(stmt.order_by(Picture.id).limit(limit)).all()

    def _create_task(self, pictures: list):
        return ColourSharesTask(
            database=self._db,
            pictures=pictures,
            resolve_source=self._resolve_source,
        )
