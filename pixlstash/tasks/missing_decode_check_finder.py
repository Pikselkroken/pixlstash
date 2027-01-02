"""Finder for pictures added before every kind of file was read with its right colours."""

from sqlalchemy.orm import load_only
from sqlmodel import select

from pixlstash.db_models.picture import Picture
from pixlstash.tasks.base_task_finder import SimpleMissingFinder
from pixlstash.tasks.decode_check_task import DecodeCheckTask
from pixlstash.utils.service.scope_table import without_ids


class MissingDecodeCheckFinder(SimpleMissingFinder):
    """Queue :class:`DecodeCheckTask` for pictures whose ``decode_version`` is NULL.

    New pictures are added with the version set, so this walks a library once
    after the upgrade, and again what a restored snapshot brings back.
    """

    def __init__(self, database, resolve_source, open_picture=None):
        super().__init__(database)
        self._resolve_source = resolve_source
        self._open_picture = open_picture
        # Pictures without a path to open. Asked again after a restart.
        self._unresolved: set[int] = set()

    def finder_name(self) -> str:
        return "MissingDecodeCheckFinder"

    def max_inflight_tasks(self) -> int:
        return 1

    def _batch_size(self) -> int:
        return DecodeCheckTask.BATCH_SIZE

    def _fetch_candidates(self, session, limit: int) -> list:
        stmt = (
            select(Picture)
            .options(load_only(Picture.id, Picture.file_path))
            .where(*DecodeCheckTask.unchecked_filter())
        )
        stmt = without_ids(
            stmt,
            session,
            self._db.unprocessable_images.active_suppressed_ids() | self._unresolved,
            Picture.id,
        )
        return session.exec(stmt.order_by(Picture.id).limit(limit)).all()

    def _create_task(self, pictures: list):
        return DecodeCheckTask(
            database=self._db,
            pictures=pictures,
            resolve_source=self._resolve_source,
            open_picture=self._open_picture,
            unresolved=self._unresolved,
        )
