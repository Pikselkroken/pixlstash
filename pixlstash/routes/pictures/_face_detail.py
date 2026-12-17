"""The boxes the Detail face tool redraws, one per stored face of a picture.

``POST /pictures/{id}/faces/detail-boxes`` answers each stored face's box
without the 64 px round-up (:mod:`pixlstash.services.face_detail_boxes`), with
the picture's size as shown, so the Edit tab can send a face as a run's
``selection``. Face extraction stores that box, so this reads it. Only a face
stored before it was kept has none: then it re-runs face detection on the same
reduced copy the extractor used and keeps the boxes it finds. A POST: it can
queue GPU work and write, and a read-only token is held to GETs.

``PICTURE_SCOPED`` (id_param ``id``) in ``pixlstash/authz/registry.py``; the
authz gate checks scope before the handler runs.
"""

import os

from fastapi import HTTPException, Request
from pydantic import BaseModel

from pixlstash.pixl_logging import get_logger
from pixlstash.services import picture_service
from pixlstash.services.edit_selection import UNREADABLE_PICTURE, upright_size
from pixlstash.services.face_detail_boxes import (
    detail_boxes,
    save_detail_boxes,
    stored_detail_boxes,
    stored_faces,
)
from pixlstash.tasks.face_detection_task import FaceDetectionTask
from pixlstash.tasks.face_extraction_task import FaceExtractionTask
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.field_allowlist import FACE_CROSS_OBJECT_FIELDS
from pixlstash.utils.service.filter_helpers import narrow_cross_object_ids

logger = get_logger(__name__)

DETECTION_TIMEOUT_S = 60.0


class FaceDetailBox(BaseModel):
    """One stored face and the box a face detailer redraws for it."""

    face_id: int
    face_index: int
    character_id: int | None = None
    bbox: list[int]
    detected: bool


class FaceDetailBoxes(BaseModel):
    """The picture's size as shown, and one box per stored face."""

    width: int
    height: int
    faces: list[FaceDetailBox]


def register_routes(router, server):
    @router.post(
        "/pictures/{id}/faces/detail-boxes",
        summary="Face boxes to redraw",
        description=(
            "For each stored face on the picture's first frame: `face_id`, "
            "`face_index`, `character_id` and the pixel `xyxy` `bbox` a face "
            "detailer redraws - the detector's box widened as stored, without "
            "the stored box's round-up to 64 px. `detected: false` means the "
            "box is the stored one: a face drawn by hand, or one no detection "
            "matched. `width` and `height` are the "
            "picture's size as shown. Face extraction stores these boxes; only "
            "for a face stored before that does this run face detection, which "
            "takes a moment, and keep what it finds."
        ),
        response_model=FaceDetailBoxes,
    )
    def face_detail_boxes(request: Request, id: int):
        # Sync: FastAPI runs it on its thread pool, so waiting on the GPU queue
        # blocks no other request.
        file_path = picture_service.fetch_picture_file_path(server.vault.db, id)
        path = server.vault.library_picture_path(file_path) if file_path else None
        if not path or not os.path.isfile(path):
            raise HTTPException(status_code=404, detail="Picture not found")

        faces = stored_faces(server.vault.db, id)
        try:
            width, height = upright_size(path)
        except UNREADABLE_PICTURE as exc:
            logger.warning("Face detail boxes: picture %s (%s): %s", id, path, exc)
            raise HTTPException(status_code=422, detail="Picture unreadable") from exc
        if not faces:
            return {"width": width, "height": height, "faces": []}
        boxes = stored_detail_boxes(faces)
        if boxes is not None:
            narrow_cross_object_ids(server, request, boxes, FACE_CROSS_OBJECT_FIELDS)
            return {"width": width, "height": height, "faces": boxes}

        img, inv_scale = ImageUtils.load_image_bgr_reduced(
            path, FaceExtractionTask.INFERENCE_MAX_SIDE
        )
        engine = getattr(server.vault, "_engine", None)
        runner = getattr(server.vault, "_task_runner", None)
        if img is None or engine is None or runner is None:
            logger.warning(
                "Face detail boxes: picture %s cannot be detected again "
                "(image read: %s, engine: %s, runner: %s)",
                id,
                img is not None,
                engine is not None,
                runner is not None,
            )
            raise HTTPException(status_code=503, detail="Face detection unavailable.")
        try:
            (found,) = runner.submit_and_wait(
                FaceDetectionTask(engine, [img]), DETECTION_TIMEOUT_S
            )
        except (TimeoutError, RuntimeError) as exc:
            logger.error("Face detail boxes: detection on picture %s: %s", id, exc)
            raise HTTPException(
                status_code=503, detail="Face detection failed."
            ) from exc
        boxes = detail_boxes(
            faces,
            [det.bbox for det in found],
            img.shape[1],
            img.shape[0],
            inv_scale,
        )
        logger.info(
            "Face detail boxes: picture %s had faces stored without a detail box; "
            "detected again and keeping %d box(es).",
            id,
            len(boxes),
        )
        save_detail_boxes(server.vault.db, faces, boxes)
        narrow_cross_object_ids(server, request, boxes, FACE_CROSS_OBJECT_FIELDS)
        return {"width": width, "height": height, "faces": boxes}
