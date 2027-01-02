"""Backfill ``Picture.orientation`` - the mirrored EXIF orientation tag.

The operation log records orientation as a reversible facet (§21), and it
captures that facet from the **column**, never from the file: capture runs for
every recorded operation over every affected picture, so opening two files per
picture would make a 2,700-row tag edit do 5,400 file opens on the single DB
writer thread.

A NULL column is therefore a picture whose rotate could not be recorded honestly
- the ``before_state`` would say ``null`` and undo would have nothing to write
back. Every row predating the column is NULL, so this task exists to fill them.
The rotate endpoint does not wait for it (it primes its own targets first); this
is what keeps the rest of the library ready.

The value written is exactly what ``read_orientation`` returns, i.e. what every
decoder in the stack assumes, including ``1`` for a file that carries no
orientation at all and for one whose tag is unreadable. That is deliberate: the
column has to describe what the renderers do, not what the container says.

Segment boxes of a picture with no stored orientation are in the frame of the
file's pixels: they predate v2.1.0, and migration 0164 could not turn them
without the orientation. :func:`store_first_orientation` turns them as it fills
the column.
"""

import os
import time

from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.db_models.detection import Detection
from pixlstash.db_models.picture import Picture
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import BaseTask, TaskPriority
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.orientation import (
    ORIENTATION_NORMAL,
    opens_upright,
    read_orientation,
    shown_box,
)
from pixlstash.utils.service.scope_table import without_ids

logger = get_logger(__name__)


def store_first_orientation(
    session: Session, picture: Picture, orientation: int
) -> None:
    """Store the orientation of a picture that had none, and turn the Segment
    boxes it has to the frame it is shown in.

    A TIFF keeps its boxes, since Pillow turns one on open. Faces were always
    stored as shown. Does not commit.
    """
    picture.orientation = orientation
    session.add(picture)
    if orientation == ORIENTATION_NORMAL or opens_upright(picture.format):
        return
    detections = [
        row
        for row in Detection.find(session, picture_id=picture.id)
        if row.bbox and len(row.bbox) == 4
    ]
    if not detections:
        return
    if not picture.width or not picture.height:
        logger.warning(
            "Picture %s has no stored size, so its %d Segment box(es) cannot be "
            "turned to orientation %s; they stay sideways until Segment runs again",
            picture.id,
            len(detections),
            orientation,
        )
        return
    for row in detections:
        row.bbox = shown_box(row.bbox, orientation, picture.width, picture.height)
        session.add(row)


class OrientationTask(BaseTask):
    """Read the EXIF orientation of a batch of pictures that have none stored."""

    BATCH_SIZE = 128

    @property
    def priority(self) -> TaskPriority:
        return TaskPriority.LOW

    def __init__(self, database, pictures: list, resolve_source):
        picture_ids = [pic.id for pic in (pictures or []) if getattr(pic, "id", None)]
        super().__init__(
            task_type="OrientationTask",
            params={"picture_ids": picture_ids, "batch_size": len(picture_ids)},
        )
        self._db = database
        self._resolve_source = resolve_source
        self._pictures = pictures or []

    def _run_task(self):
        start = time.time()
        updates: list[tuple[int, int]] = []
        for pic in self._pictures:
            if not pic.file_path:
                continue
            file_path = self._resolve_source(pic.file_path, raise_if_unknown=True)
            if file_path is None:
                self._db.unprocessable_images.mark_outside_library(
                    pic.id,
                    ImageUtils.resolve_picture_path(self._db.image_root, pic.file_path),
                )
                continue
            # Held, not stored as 1, while its drive is unplugged: the finder
            # looks only for a NULL orientation. Another stage may have held it
            # first.
            if not os.path.exists(
                file_path
            ) and self._db.unprocessable_images.hold_if_unreachable(pic.id, file_path):
                continue
            # read_orientation never raises: an unreadable or orientation-less
            # file reports 1, which is what the decoders assume anyway. Writing
            # that is what makes the probe terminate instead of re-selecting the
            # same rows for ever.
            updates.append((int(pic.id), read_orientation(str(file_path))))

        if not updates:
            return {"changed_count": 0, "changed": []}

        changed = self._db.run_task(
            OrientationTask._persist_orientations, updates, priority=DBPriority.LOW
        )
        logger.debug(
            "OrientationTask completed in %.2fs with %s update(s)",
            time.time() - start,
            len(changed or []),
        )
        return {"changed_count": len(changed or []), "changed": changed or []}

    @staticmethod
    def _persist_orientations(session: Session, updates: list[tuple[int, int]]) -> list:
        """Write the orientations in one transaction.

        Only a row that is still NULL is written. A rotate that landed between
        this task's file reads and its write already stored the *new* value, and
        overwriting it with the value read before the rotate would leave the
        mirror describing a file that no longer exists.
        """
        changed = []
        for picture_id, orientation in updates:
            pic = session.get(Picture, picture_id)
            if pic is None or pic.orientation is not None:
                continue
            store_first_orientation(session, pic, orientation)
            changed.append((Picture, picture_id, "orientation", orientation))
        session.commit()
        return changed

    @staticmethod
    def find_pictures_missing_orientation(
        session: Session, limit: int, suppressed_ids: set[int] | None = None
    ) -> list:
        """Return non-deleted pictures with a file but no stored orientation,
        leaving out *suppressed_ids*."""
        stmt = (
            select(Picture)
            .where(Picture.orientation.is_(None))
            .where(Picture.deleted.is_(False))
            .where(Picture.file_path.is_not(None))
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        return session.exec(stmt.order_by(Picture.id).limit(limit)).all()
