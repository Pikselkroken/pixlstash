"""Finds older pictures whose colours were read wrong and has them read again.

Data-driven off ``Picture.decode_version IS NULL``, which is a picture added
before CMYK, transparent and 16-bit grey files were read with their right
colours. Each such file is looked at once. For one of those kinds the columns
measured from its pixels are cleared, and the finder of each fills it again.
"""

import os
from typing import BinaryIO

from PIL import Image
from sqlalchemy import update
from sqlmodel import Session

from pixlstash.database import DBPriority
from pixlstash.db_models.picture import DECODE_VERSION, Picture
from pixlstash.db_models.quality import Quality
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import BaseTask, TaskPriority
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.path_utils import open_resolved

logger = get_logger(__name__)

# Everything measured from a picture's pixels, each column with a finder that
# fills it again. Tags, descriptions and faces stay: a person may have set them.
_PICTURE_COLUMNS = (
    "thumbnail_width",
    "thumbnail_height",
    "square_crop_x",
    "square_crop_y",
    "square_crop_side",
    "colour_shares",
    "image_embedding",
    "aesthetic_score",
    "perceptual_hash",
    "size_bin_index",
    "text_score",
    "ocr_text",
    "ocr_words",
    "smart_score",
)
_QUALITY_COLUMNS = (
    "sharpness",
    "edge_density",
    "contrast",
    "brightness",
    "noise_level",
    "colorfulness",
    "luminance_entropy",
    "dominant_hue",
)


def was_read_wrong(source: BinaryIO) -> bool:
    """Whether the picture in *source* is of a kind once read with wrong colours.

    Those are CMYK (its profile was ignored), 16-bit grey (shown white) and
    pictures with a transparent part (shown with the colour hidden under it).
    Only a file with transparency data is decoded, the rest answer from the
    header.
    """
    with Image.open(source) as img:
        if img.mode == "CMYK" or img.mode.startswith("I;16"):
            return True
        if not img.has_transparency_data:
            return False
        return img.convert("RGBA").getchannel("A").getextrema()[0] < 255


class DecodeCheckTask(BaseTask):
    """Check one batch of older pictures and clear what was read wrong."""

    BATCH_SIZE = 64

    @property
    def priority(self) -> TaskPriority:
        return TaskPriority.LOW

    def __init__(
        self,
        database,
        pictures: list,
        resolve_source,
        open_picture=None,
        unresolved: set[int] | None = None,
    ):
        """
        Args:
            database: The library's database.
            pictures: The pictures to check.
            resolve_source: Turns a stored path into the path to open, or None.
            open_picture: Opens a resolved path for reading.
            unresolved: Collects the ids of pictures without a path to open.
        """
        picture_ids = [pic.id for pic in pictures or [] if getattr(pic, "id", None)]
        super().__init__(
            task_type="DecodeCheckTask",
            params={"picture_ids": picture_ids, "batch_size": len(picture_ids)},
        )
        self._db = database
        self._pictures = pictures or []
        # As in ThumbnailGenerationTask: only a file the library holds is read.
        self._resolve_source = resolve_source
        self._open_picture = open_picture or open_resolved
        self._unresolved = set() if unresolved is None else unresolved

    @staticmethod
    def unchecked_filter() -> tuple:
        """WHERE terms for the pictures this task has not looked at yet."""
        return (
            Picture.decode_version.is_(None),
            Picture.deleted.is_(False),
            Picture.file_path.is_not(None),
        )

    def _run_task(self):
        checked: list[int] = []
        wrong: list[int] = []
        for pic in self._pictures:
            answer = self._was_read_wrong(pic)
            if answer is None:
                continue
            checked.append(pic.id)
            if answer:
                wrong.append(pic.id)

        if not checked:
            return {"changed_count": 0}
        self._db.run_task(self._persist, checked, wrong, priority=DBPriority.LOW)
        if wrong:
            logger.info(
                "%d of %d older picture(s) had their colours read wrong and are "
                "read again",
                len(wrong),
                len(checked),
            )
        return {"changed_count": len(checked)}

    def _was_read_wrong(self, pic) -> bool | None:
        """Whether *pic* has to be read again; ``None`` to ask again later.

        ``False`` also for a file that no later stage could read again either:
        a video, a file that is gone, a damaged one.
        """
        if VideoUtils.is_video_file(pic.file_path):
            return False
        path = self._resolve_source(pic.file_path)
        if not path:
            # Outside the library, or its folders could not be listed just now.
            self._unresolved.add(pic.id)
            return None
        registry = self._db.unprocessable_images
        if not os.path.exists(path):
            return None if registry.hold_if_unreachable(pic.id, path) else False
        try:
            with self._open_picture(path) as source:
                answer = was_read_wrong(source)
        except Exception as exc:
            if isinstance(exc, MemoryError) or getattr(exc, "errno", None) is not None:
                # The machine failed, which says nothing about the picture. The
                # registry decides when it is read again.
                registry.mark_unprocessable(
                    pic.id, path, reason="unreadable for its colour check", error=exc
                )
                return None
            # Pillow raises many types on a damaged file.
            logger.warning(
                "Picture %s (%s) could not be read to check its colours, so its "
                "thumbnail stays as it is: %s",
                pic.id,
                path,
                exc,
            )
            return False
        registry.read_succeeded(pic.id)
        return answer

    @staticmethod
    def _persist(session: Session, checked: list[int], wrong: list[int]) -> None:
        """Mark *checked* as looked at and clear what was measured from *wrong*."""
        if wrong:
            session.exec(
                update(Quality)
                .where(Quality.picture_id.in_(wrong))
                .values(dict.fromkeys(_QUALITY_COLUMNS))
            )
            session.exec(
                update(Picture)
                .where(Picture.id.in_(wrong))
                .values(dict.fromkeys(_PICTURE_COLUMNS))
            )
        session.exec(
            update(Picture)
            .where(Picture.id.in_(checked))
            .values(decode_version=DECODE_VERSION)
        )
        session.commit()
