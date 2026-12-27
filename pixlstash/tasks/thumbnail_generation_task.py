"""Background generation of picture thumbnails.

A thumbnail is ONE aspect-ratio-preserving bitmap of the whole frame (short edge
``THUMBNAIL_SHORT_EDGE`` px, long edge capped), plus the face-weighted square-crop
rectangle within it. Generation is MODE-AGNOSTIC - the per-user
``thumbnail_mode`` is a display-only preference the frontend owns and is never
read here.

This task is data-driven off ``Picture.thumbnail_width IS NULL``. New imports
populate the columns at import time, so the rows this task processes are the ones
something reset to NULL: an upgrade (a one-time regeneration of the whole-frame
bitmap) or an in-place rotate and its undo, which change the source file under an
existing thumbnail. Each processed picture is regenerated from its source: the
bitmap file is (re)written and every ``thumbnail_*`` / ``square_crop_*`` column is
set. Faces (when already present) weight the square-crop rectangle.

**Completion is announced.** While a picture sits at NULL it has no stored aspect
ratio, so its card lays out wrong, and its cache token is ``"0"``. Both are fixed
here - but a client cannot know that without being told, and this task used to
tell no one, so the repair reached the disk and the database while the open grid
kept showing the wrong picture until a full reload. See :meth:`_announce`.
"""

import ast
import os

from PIL import Image
from sqlmodel import Session

from pixlstash.database import DBPriority
from pixlstash.db_models import Picture
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import BaseTask
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.path_utils import open_resolved

logger = get_logger(__name__)


class ThumbnailGenerationTask(BaseTask):
    """Generate thumbnails for one batch of pictures (CPU queue)."""

    BATCH_SIZE = 64

    def __init__(
        self,
        database,
        pictures: list,
        resolve_source,
        notifier=None,
        open_picture=None,
    ):
        picture_ids = [pic.id for pic in (pictures or []) if getattr(pic, "id", None)]
        super().__init__(
            task_type="ThumbnailGenerationTask",
            params={
                "picture_ids": picture_ids,
                "batch_size": len(picture_ids),
            },
        )
        self._db = database
        self._pictures = pictures or []
        # `Vault.library_picture_path`: the bitmap is served to anyone with
        # scope on the picture, so it is rendered only from a file the library
        # holds, never from wherever a stored row points.
        self._resolve_source = resolve_source
        # `Vault.open_picture`, so what is rendered is the file that was checked.
        self._open_picture = open_picture or open_resolved
        self._notifier = notifier

    # ── helpers ───────────────────────────────────────────────────────────────
    @staticmethod
    def _face_bboxes(pic) -> list:
        bboxes = []
        for face in getattr(pic, "faces", []) or []:
            bbox = getattr(face, "bbox", None)
            if isinstance(bbox, str):
                try:
                    bbox = ast.literal_eval(bbox)
                except Exception:
                    bbox = None
            if bbox and isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                bboxes.append([float(v) for v in bbox])
        return bboxes

    def _drop_storyboard(self, file_path: str) -> None:
        """Remove a stretched video's cached storyboard, cut before its tiles
        took the shape the video plays at; the storyboard route makes it
        again on the next request."""
        cached = ImageUtils.derived_media_path(
            self._db.image_root, file_path, "storyboard"
        )
        if not cached or not os.path.isfile(cached):
            return
        try:
            os.remove(cached)
        except OSError as exc:
            logger.warning(
                "ThumbnailGenerationTask: could not remove the old storyboard %s "
                "(%s); it keeps showing squeezed tiles until it is removed",
                cached,
                exc,
            )

    def _resolve_columns(self, pic) -> dict | None:
        """Regenerate the whole-frame bitmap for one picture; return column values.

        Writes the thumbnail file as a side effect. Returns ``None`` when the
        source is missing/unreadable (the missing-file purge finder owns cleanup).
        A source whose folder is gone or empty is held until the folder is back.
        """
        file_path = getattr(pic, "file_path", None)
        if not file_path:
            return None
        resolved = self._resolve_source(file_path)
        if not resolved:
            return None
        if not os.path.exists(resolved):
            registry = getattr(self._db, "unprocessable_images", None)
            if registry is not None:
                registry.mark_unreachable(getattr(pic, "id", None), str(resolved))
            return None

        # A video's thumbnail takes the shape it plays at, which differs from
        # its frames' when the pixels are stored stretched.
        display = None
        try:
            with self._open_picture(resolved) as source:
                img = ImageUtils.load_image_or_video(resolved, source)
                if VideoUtils.is_video_file(resolved):
                    display = VideoUtils.display_size(resolved, source)
        except OSError as exc:
            logger.warning(
                "ThumbnailGenerationTask: could not open the source of picture %s: %s",
                getattr(pic, "id", None),
                exc,
            )
            img = None
        if img is None:
            # The file exists but cannot be read or decoded. Returning None leaves
            # thumbnail_width NULL, which is exactly what MissingThumbnailFinder
            # selects on - without marking, the same corrupt picture is
            # re-selected on every sweep forever (#585). The registry logs one
            # warning per file version and _filter_and_claim skips it.
            registry = getattr(self._db, "unprocessable_images", None)
            if registry is not None:
                registry.mark_unprocessable(
                    getattr(pic, "id", None),
                    str(resolved),
                    reason="thumbnail source could not be decoded",
                )
            else:
                logger.warning(
                    "ThumbnailGenerationTask: failed to load source for picture %s (%s)",
                    getattr(pic, "id", None),
                    resolved,
                )
            return None
        self._db.unprocessable_images.read_succeeded(pic.id)
        if not isinstance(img, Image.Image):
            img = Image.fromarray(img)

        rendered = ImageUtils.render_thumbnail(
            img, face_bboxes=self._face_bboxes(pic), display_size=display
        )
        if rendered is None:
            return None
        thumbnail_bytes, bmp_w, bmp_h, crop = rendered
        if display is not None and display != img.size:
            self._drop_storyboard(file_path)

        saved = ImageUtils.write_thumbnail_bytes(
            self._db.image_root, file_path, thumbnail_bytes
        )
        if not saved:
            logger.warning(
                "ThumbnailGenerationTask: failed to persist thumbnail for picture %s",
                getattr(pic, "id", None),
            )
        display_w, display_h = display or (None, None)
        return {
            "display_width": display_w,
            "display_height": display_h,
            "thumbnail_width": bmp_w,
            "thumbnail_height": bmp_h,
            "square_crop_x": crop["x"],
            "square_crop_y": crop["y"],
            "square_crop_side": crop["side"],
        }

    def _run_task(self):
        updates: dict[int, dict] = {}
        for pic in self._pictures:
            pic_id = getattr(pic, "id", None)
            if pic_id is None:
                continue
            try:
                columns = self._resolve_columns(pic)
            except Exception as exc:
                logger.warning(
                    "ThumbnailGenerationTask: error processing picture %s: %s",
                    pic_id,
                    exc,
                )
                continue
            if columns:
                updates[pic_id] = columns

        if not updates:
            return {"changed_count": 0}

        def _persist(session: Session, updates: dict[int, dict]):
            changed = 0
            for pic_id, columns in updates.items():
                db_pic = session.get(Picture, pic_id)
                if db_pic is None:
                    continue
                for key, value in columns.items():
                    setattr(db_pic, key, value)
                session.add(db_pic)
                changed += 1
            session.commit()
            return changed

        changed = self._db.run_task(_persist, updates, priority=DBPriority.LOW)
        logger.debug("ThumbnailGenerationTask updated %s pictures.", changed)
        self._announce(list(updates.keys()))
        return {"changed_count": changed or 0}

    def _announce(self, picture_ids: list[int]) -> None:
        """Tell open clients their tiles have a new bitmap to fetch.

        Regeneration is the *completion* of a change something else started: an
        upgrade that reset these columns to NULL, a reference-folder source swap,
        or an in-place rotate and its undo. Until this ran, those pictures had no
        stored dimensions at all - so a card had no aspect ratio to lay out with
        and rendered stretched, and the cache token was ``"0"``. Both are only
        repaired by re-reading the thumbnail endpoint, which nothing prompted:
        the whole task was silent, so the fix landed on disk and in the database
        and the open grid went on showing the wrong picture until a full reload.

        ``pixels`` is the field name because the picture's own bytes are what the
        client must re-read - the same marker an in-place rotate raises, handled
        by the same branch. Best-effort: a broken notifier must never fail a
        thumbnail batch that has already been persisted.
        """
        if not self._notifier or not picture_ids:
            return
        try:
            from pixlstash.event_types import EventType

            self._notifier(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": picture_ids,
                    "change_kind": "updated",
                    "fields": ["pixels"],
                },
            )
        except Exception as exc:
            logger.warning(
                "ThumbnailGenerationTask could not announce %d regenerated "
                "thumbnails (%s); their cards will look stale until the view is "
                "reloaded",
                len(picture_ids),
                exc,
            )
