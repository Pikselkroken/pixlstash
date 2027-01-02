"""The drawn-face pass: add the faces SCRFD missed in anime and cartoon pictures.

Runs the anime face detector (:mod:`pixlstash.inference.anime_face_detector`)
on every still that already has face rows, and **adds** the boxes no existing
face covers. It never deletes or moves a row it did not write; the one row it
may remove is the "no face" sentinel (``face_index -1``, no box), and only when
the picture gains a face.

The rows it adds have a box and no embedding: ArcFace does not tell drawn
characters apart and the landmarks to align them are mostly wrong, so clustering,
likeness and face search (all ``features IS NOT NULL``) leave them alone. They
carry :data:`ANIME_FACE_MODEL_PACK` so they can be told from a box the owner drew.

Videos and animated GIFs are marked checked and skipped.
"""

import os
import time

from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.db_models.face import Face
from pixlstash.db_models.picture import Picture
from pixlstash.inference.anime_face_detector import (
    ANIME_FACE_MODEL_PACK,
    DRAWN_FACE_DETECTOR_VERSION,
    MAX_SIDE,
    AnimeFaceDetector,
    merge,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import BaseTask, QueueType, TaskPriority
from pixlstash.tasks.face_extraction_task import CROP_EXPAND_SCALE, FaceExtractionTask
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.service.turned_pictures import turned_since
from pixlstash.utils.vram_utils import is_vram_oom

logger = get_logger(__name__)


class DrawnFaceTask(BaseTask):
    """Run the drawn-face detector on a batch of pictures and add what it finds."""

    BATCH_SIZE = 64

    def __init__(self, database, engine, pictures: list):
        picture_ids = [pic.id for pic in (pictures or []) if getattr(pic, "id", None)]
        super().__init__(
            task_type="DrawnFaceTask",
            params={"picture_ids": picture_ids, "batch_size": len(picture_ids)},
        )
        self._db = database
        self._engine = engine
        self._pictures = pictures or []
        self._cpu_spillover = False

    @property
    def priority(self) -> TaskPriority:
        # Below face extraction (HIGH): a new picture gets its SCRFD faces first.
        return TaskPriority.MEDIUM

    @property
    def queue_type(self) -> QueueType:
        return QueueType.GPU

    def allow_cpu_spillover(self) -> bool:
        return True

    def enable_cpu_spillover(self) -> None:
        self._cpu_spillover = True

    def _run_task(self):
        start = time.time()
        session = AnimeFaceDetector.session(self._engine, cpu=self._cpu_spillover)
        # picture_id -> None (nothing to look at: mark checked) or
        # (candidates, loaded_w, loaded_h, inv_scale).
        found: dict = {}
        for pic in self._pictures:
            if self._cancel_event.is_set():
                break
            path = str(
                ImageUtils.resolve_picture_path(self._db.image_root, pic.file_path)
            )
            ext = os.path.splitext(path)[1].lower()
            if (
                ext not in FaceExtractionTask._IMAGE_EXTS
                or FaceExtractionTask._is_multiframe(path)
            ):
                found[pic.id] = None
                continue
            img, inv_scale = ImageUtils.load_image_bgr_reduced(path, MAX_SIDE)
            if img is None:
                self._mark_unreadable(pic, path, "could not be decoded")
                continue
            h, w = img.shape[:2]
            try:
                boxes = AnimeFaceDetector.detect(session, img)
            except Exception as exc:
                # A full card is worth the batch's retry; anything else is this
                # picture's alone, and must not hold the rest of the pass back.
                if is_vram_oom(exc):
                    raise
                self._mark_unreadable(
                    pic,
                    path,
                    f"failed detection at {w}x{h} ({type(exc).__name__}: {exc})",
                    error=exc,
                )
                continue
            # After detection, not the decode: a detection that fails for a
            # reason that clears by itself counts toward the same limit.
            self._db.unprocessable_images.read_succeeded(pic.id)
            candidates = []
            for x1, y1, x2, y2, score in boxes:
                # Widened and quantised in loaded pixels, exactly as
                # FaceExtractionTask stores its own boxes, then to source pixels.
                expanded = Face.expand_face_bbox(
                    [x1, y1, x2, y2], w, h, max(0.0, CROP_EXPAND_SCALE - 1.0)
                )
                detail = Face.widen_face_bbox(
                    [x1, y1, x2, y2], w, h, max(0.0, CROP_EXPAND_SCALE - 1.0)
                )
                candidates.append(
                    (
                        x1 * inv_scale,
                        y1 * inv_scale,
                        x2 * inv_scale,
                        y2 * inv_scale,
                        score,
                        [v * inv_scale for v in expanded],
                        [v * inv_scale for v in detail],
                    )
                )
            found[pic.id] = (candidates, w, h, inv_scale)

        if not found:
            return {"changed_count": 0, "picture_ids": []}
        gained = self._db.run_task(
            DrawnFaceTask.persist,
            found,
            {pic.id: pic.orientation for pic in self._pictures},
            priority=DBPriority.MEDIUM,
        )
        logger.debug(
            "DrawnFaceTask: %d picture(s) checked, %d gained faces, in %.2fs",
            len(found),
            len(gained),
            time.time() - start,
        )
        return {"changed_count": len(gained), "picture_ids": gained}

    def _mark_unreadable(self, pic, path: str, why: str, *, error=None) -> None:
        """Skip the picture until its file changes, and say why.

        A file whose folder is gone or empty is held until the folder is back.
        """
        registry = getattr(self._db, "unprocessable_images", None)
        reason = f"{why} in the drawn-face pass"
        if registry is not None:
            if not registry.mark_unreachable(pic.id, path):
                registry.mark_unprocessable(pic.id, path, reason=reason, error=error)
            return
        logger.warning(
            "DrawnFaceTask: picture %s (%s) %s; it will be tried again",
            pic.id,
            path,
            reason,
        )

    @staticmethod
    def persist(
        session: Session, found: dict, orientations: dict[int, int | None]
    ) -> list[int]:
        """Write each picture's new faces and its marker; return who gained faces.

        One commit per picture, so one that cannot be written costs only itself.
        A picture someone else already marked is left alone. One turned since it
        was read stays unchecked, so the finder offers it again.
        """
        gained: list[int] = []
        turned = turned_since(session, orientations, "drawn faces")
        for picture_id, entry in found.items():
            if picture_id in turned:
                continue
            try:
                if DrawnFaceTask._persist_one(session, picture_id, entry):
                    gained.append(picture_id)
                session.commit()
            except Exception as exc:
                session.rollback()
                logger.warning(
                    "DrawnFaceTask: could not add drawn faces to picture %s "
                    "(%s: %s); marking it checked without them so it is not "
                    "retried forever.",
                    picture_id,
                    type(exc).__name__,
                    exc,
                )
                picture = session.get(Picture, picture_id)
                if picture is not None:
                    picture.drawn_faces_checked = DRAWN_FACE_DETECTOR_VERSION
                    session.add(picture)
                    session.commit()
        return gained

    @staticmethod
    def _persist_one(session: Session, picture_id: int, entry) -> bool:
        picture = session.get(Picture, picture_id)
        if picture is None or picture.drawn_faces_checked is not None:
            return False
        picture.drawn_faces_checked = DRAWN_FACE_DETECTOR_VERSION
        session.add(picture)
        if entry is None:
            return False
        candidates, loaded_w, loaded_h, inv_scale = entry
        faces = session.exec(
            select(Face).where(Face.picture_id == picture_id, Face.frame_index == 0)
        ).all()
        existing = [f.bbox for f in faces if f.bbox and len(f.bbox) == 4]
        new = sorted(merge(existing, candidates), key=lambda c: (c[1], c[0]))
        if not new:
            return False

        next_index = max([f.face_index for f in faces] + [-1]) + 1
        for offset, candidate in enumerate(new):
            session.add(
                Face(
                    picture_id=picture_id,
                    frame_index=0,
                    face_index=next_index + offset,
                    bbox=candidate[5],
                    detail_bbox=candidate[6],
                    character_id=None,
                    features=None,
                    model_pack=ANIME_FACE_MODEL_PACK,
                )
            )
        for face in faces:
            if face.face_index == -1 and face.bbox is None:
                session.delete(face)

        boxes = existing + [c[5] for c in new]
        crop = FaceExtractionTask.square_crop_update(
            loaded_w,
            loaded_h,
            inv_scale,
            [[v / inv_scale for v in b] for b in boxes],
        )
        if crop is not None:
            picture.thumbnail_width = crop["width"]
            picture.thumbnail_height = crop["height"]
            picture.square_crop_x = crop["x"]
            picture.square_crop_y = crop["y"]
            picture.square_crop_side = crop["side"]
        return True
