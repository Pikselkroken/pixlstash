"""Grad-CAM anomaly-region endpoint for the review "zoom to the anomaly" hint.

``GET /pictures/{id}/anomaly_region?tag=<tag>`` runs the PixlStash anomaly
tagger's Grad-CAM localiser for a single picture + anomaly label and returns an
APPROXIMATE bounding box plus a colourised heatmap overlay. Boxes are a UI hint,
not precise detection.

Object scope: this is a per-object data endpoint. It is declared
``PICTURE_SCOPED`` (id_param ``id``) in ``pixlstash/authz/registry.py``; the
centralised authz gate runs ``enforce_picture_scope`` before the handler body on
every request, so no inline scope check lives here (backend refactor plan Step 5).
"""

import os
import threading
from collections import OrderedDict
from typing import Optional

from fastapi import HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from pixlstash.pixl_logging import get_logger
from pixlstash.routes._helpers import picture_path_for
from pixlstash.services import picture_service
from pixlstash.tasks.anomaly_region_task import (
    AnomalyRegionOutcome,
    AnomalyRegionTask,
)
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.service.caption_utils import sanitise_tag

from PIL import Image, UnidentifiedImageError


logger = get_logger(__name__)

# Bounded in-process LRU cache for computed regions, keyed by
# (picture_id, sanitised tag, tagger version, file mtime). The mtime is there
# because a rotate rewrites the file in place and the region turns with it. A
# full Grad-CAM pass per request is wasteful; the result is deterministic for a
# given picture+tag+model, so it is cheap to memoise. lru_cache does not fit
# (the image bytes are not part of the key and are not hashable), so a small
# OrderedDict LRU is used instead.
_ANOMALY_REGION_CACHE_MAX = 512
_anomaly_region_cache: "OrderedDict[tuple, dict]" = OrderedDict()
_anomaly_region_cache_lock = threading.Lock()

# How long a request waits for its task: the GPU task already running and any
# interactive work queued ahead of it, then a tagger load if it was
# idle-unloaded, then the Grad-CAM pass itself.
_ANOMALY_REGION_TIMEOUT_S = 120.0


def _cache_get(key: tuple) -> Optional[dict]:
    with _anomaly_region_cache_lock:
        value = _anomaly_region_cache.get(key)
        if value is not None:
            _anomaly_region_cache.move_to_end(key)
        return value


def _cache_put(key: tuple, value: dict) -> None:
    with _anomaly_region_cache_lock:
        _anomaly_region_cache[key] = value
        _anomaly_region_cache.move_to_end(key)
        while len(_anomaly_region_cache) > _ANOMALY_REGION_CACHE_MAX:
            _anomaly_region_cache.popitem(last=False)


def clear_anomaly_region_cache() -> None:
    """Drop library-derived Grad-CAM results during an active-library switch."""
    with _anomaly_region_cache_lock:
        _anomaly_region_cache.clear()


class AnomalyRegionResponse(BaseModel):
    """Approximate localisation of an anomaly tag within a picture."""

    model_config = ConfigDict(
        extra="allow",
        json_schema_extra={
            "example": {
                "picture_id": 123,
                "tag": "malformed hand",
                "boxes": [[0.28, 0.19, 0.29, 0.31], [0.62, 0.40, 0.20, 0.26]],
                "diffuse": False,
                "heatmap": "data:image/png;base64,iVBORw0KGgo...",
            }
        },
    )

    picture_id: int = Field(..., description="The picture this region belongs to.")
    tag: str = Field(..., description="The anomaly tag that was localised.")
    boxes: list[list[float]] = Field(
        default_factory=list,
        description=(
            "Approximate regions as normalised `[x, y, w, h]` in 0..1, one per "
            "connected hot area (largest first). Empty when the anomaly is "
            "diffuse (no meaningful localised region)."
        ),
    )
    diffuse: bool = Field(
        ...,
        description=(
            "True when the activation is too spread out to localise (a global "
            "or surface defect); `box` and `heatmap` are then null."
        ),
    )
    heatmap: Optional[str] = Field(
        None,
        description=(
            "RGBA PNG overlay as a `data:` URI (warm colour, alpha scales with "
            "intensity) to blend over the image, or null when diffuse."
        ),
    )


def register_routes(router, server):
    @router.get(
        "/pictures/{id}/anomaly_region",
        summary="Locate an anomaly region",
        description=(
            "Runs the PixlStash anomaly tagger's Grad-CAM localiser for the "
            "given anomaly `tag` and returns an APPROXIMATE bounding box plus a "
            "colourised heatmap overlay, powering the review 'zoom to the "
            "anomaly' hint. The box is a UI hint, not precise detection. When "
            "the anomaly is diffuse (a global/surface defect), `box` and "
            "`heatmap` are null and `diffuse` is true. Returns 422 if the tag "
            "is not a label the model knows, 404 if the picture does not exist, "
            "and 503 if the anomaly tagger model cannot be loaded or the GPU "
            "worker does not reach the request in time."
        ),
        response_model=AnomalyRegionResponse,
    )
    def get_picture_anomaly_region(
        request: Request,
        id: str,
        tag: str = Query(
            ...,
            description="Anomaly tag/label to localise (e.g. 'malformed hand').",
        ),
    ):
        try:
            pic_id = int(id)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Invalid picture id") from exc

        tag_clean = (tag or "").strip()
        if not tag_clean:
            raise HTTPException(
                status_code=422, detail="tag query parameter is required"
            )

        engine = getattr(server.vault, "_engine", None)
        service = getattr(engine, "pixlstash_tagger_service", None) if engine else None
        task_runner = getattr(server.vault, "_task_runner", None)
        if service is None or task_runner is None:
            raise HTTPException(
                status_code=503, detail="Anomaly tagger is unavailable."
            )

        tag_key = sanitise_tag(tag_clean)
        rel_path = picture_service.fetch_picture_file_path(server.vault.db, pic_id)
        if rel_path is None:
            raise HTTPException(status_code=404, detail="Picture not found")

        # Before the cache: an answer cached from the owner's read through a
        # link must not reach a request that may not read the file.
        file_path = picture_path_for(server.vault, request, rel_path)
        if not file_path or not os.path.isfile(file_path):
            raise HTTPException(
                status_code=404, detail=f"File not found for picture id={pic_id}"
            )

        # The file can go between the check above and either read below.
        try:
            file_mtime_ns = os.stat(file_path).st_mtime_ns
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail=f"File not found for picture id={pic_id}"
            ) from exc
        cached = _cache_get((pic_id, tag_key, int(service.version()), file_mtime_ns))
        if cached is not None:
            return {"picture_id": pic_id, "tag": tag_clean, **cached}

        try:
            picture_file = server.vault.open_picture(file_path)
        except OSError as exc:
            logger.warning(
                "anomaly_region: picture id=%s could not be opened: %s", pic_id, exc
            )
            raise HTTPException(
                status_code=404, detail=f"File not found for picture id={pic_id}"
            ) from exc
        try:
            with picture_file, Image.open(picture_file) as pil_img:
                # The review card lays the region over the picture as shown.
                rgb_image = exif_transposed(pil_img).convert("RGB")
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail=f"File not found for picture id={pic_id}"
            ) from exc
        except UnidentifiedImageError as exc:
            # The picture is not a still image PIL can decode (e.g. a video that
            # still carries anomaly tags). There is nothing to localise, so the
            # task only validates the tag and answers diffuse - the UI shows
            # nothing rather than a 500.
            logger.debug(
                "anomaly_region: picture id=%s is not a decodable image: %s",
                pic_id,
                exc,
            )
            rgb_image = None

        # The tagger load and the Grad-CAM pass run on the GPU worker, never on
        # this request thread: see AnomalyRegionTask for why.
        task = AnomalyRegionTask(engine, rgb_image, tag_clean)
        try:
            result = task_runner.submit_and_wait(task, _ANOMALY_REGION_TIMEOUT_S)
        except TimeoutError as exc:
            logger.warning(
                "anomaly_region timed out for picture id=%s tag=%s: %s",
                pic_id,
                tag_clean,
                exc,
            )
            raise HTTPException(
                status_code=503,
                detail="Anomaly localisation timed out; the GPU is busy.",
            ) from exc
        except RuntimeError as exc:
            # TaskCancelledError (the runner stopped) is a RuntimeError too.
            logger.error(
                "Anomaly localisation failed for picture id=%s tag=%s: %s",
                pic_id,
                tag_clean,
                exc,
            )
            raise HTTPException(
                status_code=500, detail="Failed to localise anomaly region"
            ) from exc

        if result.outcome == AnomalyRegionOutcome.TAGGER_UNAVAILABLE:
            raise HTTPException(
                status_code=503,
                detail="Anomaly tagger model could not be loaded.",
            )
        if result.outcome == AnomalyRegionOutcome.UNKNOWN_LABEL:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown anomaly tag: '{tag_clean}'",
            )

        _cache_put((pic_id, tag_key, result.version, file_mtime_ns), result.region)
        return {"picture_id": pic_id, "tag": tag_clean, **result.region}
