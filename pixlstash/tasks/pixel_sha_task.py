"""Backfill ``Picture.pixel_sha`` - the tier-1 exact-duplicate key.

Every current import path computes ``pixel_sha`` as the file is written, so this
task exists for the rows that predate it (and for rows whose file was replaced
under a reference folder). Tier 1 of the duplicate queue is a ``GROUP BY`` on
that indexed column, so a NULL there is a duplicate the queue can never see -
which is the one failure mode that makes the sidebar count untrustworthy.

The digest is ``ImageUtils.calculate_hash_from_file_path``, i.e. exactly what the
import paths write, so a backfilled row and a freshly imported row of the same
file agree.
"""

import time

from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.db_models.picture import Picture
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import BaseTask, TaskPriority
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.service.scope_table import without_ids

logger = get_logger(__name__)


class PixelShaTask(BaseTask):
    """Compute ``pixel_sha`` for a batch of pictures that have none."""

    BATCH_SIZE = 64
    SCAN_LIMIT = 512

    @property
    def priority(self) -> TaskPriority:
        return TaskPriority.LOW

    def __init__(self, database, pictures: list, resolve_source):
        picture_ids = [pic.id for pic in (pictures or []) if getattr(pic, "id", None)]
        super().__init__(
            task_type="PixelShaTask",
            params={"picture_ids": picture_ids, "batch_size": len(picture_ids)},
        )
        self._db = database
        self._resolve_source = resolve_source
        self._pictures = pictures or []

    def _run_task(self):
        start = time.time()
        updates: list[tuple[int, str]] = []
        for pic in self._pictures:
            file_path = self._resolve_source(pic.file_path, raise_if_unknown=True)
            if file_path is None:
                self._db.unprocessable_images.mark_outside_library(
                    pic.id,
                    ImageUtils.resolve_picture_path(self._db.image_root, pic.file_path),
                )
                continue
            try:
                digest = ImageUtils.calculate_hash_from_file_path(str(file_path))
            except (OSError, ValueError) as exc:
                logger.warning(
                    "pixel_sha computation failed for picture_id=%s path=%s: %s. "
                    "The picture stays invisible to tier-1 exact duplicate "
                    "detection until the file is readable again.",
                    pic.id,
                    file_path,
                    exc,
                )
                # Held out of the finders until its folder is back or the file
                # changes: a requested duplicate scan waits for this finder to
                # run out of work.
                registry = self._db.unprocessable_images
                if not registry.mark_unreachable(pic.id, str(file_path)):
                    registry.mark_unprocessable(
                        pic.id,
                        str(file_path),
                        reason="file could not be read",
                        error=exc,
                    )
                continue
            self._db.unprocessable_images.read_succeeded(pic.id)
            updates.append((int(pic.id), digest))

        if not updates:
            return {"changed_count": 0, "changed": []}

        changed = self._db.run_task(
            PixelShaTask._persist_pixel_shas, updates, priority=DBPriority.LOW
        )
        logger.debug(
            "PixelShaTask completed in %.2fs with %s update(s)",
            time.time() - start,
            len(changed or []),
        )
        return {"changed_count": len(changed or []), "changed": changed or []}

    @staticmethod
    def _persist_pixel_shas(session: Session, updates: list[tuple[int, str]]) -> list:
        """Write the digests in one transaction."""
        changed = []
        for picture_id, digest in updates:
            pic = session.get(Picture, picture_id)
            if pic is None:
                continue
            pic.pixel_sha = digest
            session.add(pic)
            changed.append((Picture, picture_id, "pixel_sha", digest))
        session.commit()
        return changed

    @staticmethod
    def missing_pixel_sha_filter() -> tuple:
        """The pictures this task still owes a hash, as WHERE terms; the Tasks
        row counts the same ones."""
        return (
            Picture.pixel_sha.is_(None),
            Picture.deleted.is_(False),
            Picture.file_path.is_not(None),
        )

    @staticmethod
    def find_pictures_missing_pixel_sha(
        session: Session, limit: int, suppressed_ids: set[int]
    ) -> list:
        """Return non-deleted pictures with a file but no ``pixel_sha``.

        *suppressed_ids*, the pictures whose file could not be read, are left
        out so they cannot fill the window.
        """
        stmt = select(Picture).where(*PixelShaTask.missing_pixel_sha_filter())
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        return session.exec(stmt.limit(limit)).all()
