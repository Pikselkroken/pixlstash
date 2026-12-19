"""The drawn-face detector: deepghs ``face_detect_v1.4_n`` (YOLOv8 nano, MIT).

InsightFace's SCRFD finds 98% of photo faces and about half of drawn ones, none
at all in flat cartoon. This detector, run beside it, takes drawn faces to 81%
(flat cartoon 0% to 73%) and leaves photo faces exactly where they were, as
long as its boxes are only *added* where no existing face is (:func:`merge`).
Used alone it loses photo faces, so it never replaces SCRFD.

Pre- and post-processing follow dghs-imgutils' ``detect_faces`` defaults, which
is what the measurements used: the long side scaled to at most 640, each side
rounded **up** to a multiple of 32 (a stretch, no letterbox), RGB / 255, greedy
NMS at IoU 0.7, and the model's published cut-off of 0.278.
"""

from __future__ import annotations

import math
import os
import threading

import cv2
import numpy as np

from pixlstash.inference.vram_budget import ORT_ARENA_SHARE
from pixlstash.pixl_logging import get_logger
from pixlstash.services.builtin_models import builtin_model_dir
from pixlstash.utils.accelerator import onnx_execution_providers

logger = get_logger(__name__)

ANIME_FACE_HF_REPO = "deepghs/anime_face_detection"
# The commit the research measured; a moved `main` must not change the model.
ANIME_FACE_HF_REVISION = "784dc4c0bb692351ddcdbe6131a050b17d3025d5"
ANIME_FACE_FILENAME = "face_detect_v1.4_n/model.onnx"
# What `Face.model_pack` says for a row this detector wrote, so it can be told
# apart from an InsightFace row and from a box the owner drew (NULL).
ANIME_FACE_MODEL_PACK = "deepghs/face_detect_v1.4_n"
# Bumped when the detector or its rule changes; `Picture.drawn_faces_checked`.
DRAWN_FACE_DETECTOR_VERSION = 1

MAX_SIDE = 640
ALIGN = 32
SCORE_CUTOFF = 0.278
NMS_IOU = 0.7
# An anime box covering this much of an existing box, or covered this much by
# it (intersection over the smaller box), is the same face.
SAME_FACE = 0.5


def model_dir() -> str:
    """The folder the model is downloaded into, under the built-in model dir."""
    return os.path.join(builtin_model_dir(), ANIME_FACE_HF_REPO.replace("/", "_"))


def model_path() -> str:
    return os.path.join(model_dir(), ANIME_FACE_FILENAME)


def nms(boxes: np.ndarray, scores: np.ndarray, iou_thr: float) -> list[int]:
    """Greedy non-maximum suppression by score; returns the kept indices."""
    order = np.argsort(-scores)
    area = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    keep: list[int] = []
    while order.size:
        i = int(order[0])
        keep.append(i)
        rest = order[1:]
        xx1 = np.maximum(boxes[i, 0], boxes[rest, 0])
        yy1 = np.maximum(boxes[i, 1], boxes[rest, 1])
        xx2 = np.minimum(boxes[i, 2], boxes[rest, 2])
        yy2 = np.minimum(boxes[i, 3], boxes[rest, 3])
        inter = np.clip(xx2 - xx1, 0, None) * np.clip(yy2 - yy1, 0, None)
        iou = inter / (area[i] + area[rest] - inter + 1e-9)
        order = rest[iou <= iou_thr]
    return keep


def input_size(width: int, height: int) -> tuple[int, int]:
    """The ``(width, height)`` the model is fed for a picture of this size."""
    r = min(1.0, MAX_SIDE / max(width, height))
    return (
        int(math.ceil(width * r / ALIGN) * ALIGN),
        int(math.ceil(height * r / ALIGN) * ALIGN),
    )


def decode(
    output: np.ndarray, width: int, height: int, net_w: int, net_h: int
) -> list[list[float]]:
    """Turn one image's raw YOLO output into ``[x1, y1, x2, y2, score]`` boxes.

    Args:
        output: ``(5, N)`` or ``(N, 5)`` rows of ``cx, cy, w, h, score`` in
            network-input pixels; exports differ on which way round it is.
        width, height: The image the boxes are wanted in.
        net_w, net_h: The size the image was stretched to for the network.
    """
    out = np.asarray(output, dtype=np.float32)
    if out.ndim != 2:
        raise ValueError(f"expected a 2-D YOLO output, got shape {out.shape}")
    if out.shape[0] != 5:
        out = out.T
    cx, cy, bw, bh, sc = out
    m = sc >= SCORE_CUTOFF
    cx, cy, bw, bh, sc = cx[m], cy[m], bw[m], bh[m], sc[m]
    if not len(sc):
        return []
    boxes = np.stack([cx - bw / 2, cy - bh / 2, cx + bw / 2, cy + bh / 2], 1)
    boxes *= np.array([width / net_w, height / net_h, width / net_w, height / net_h])
    boxes[:, [0, 2]] = np.clip(boxes[:, [0, 2]], 0, width)
    boxes[:, [1, 3]] = np.clip(boxes[:, [1, 3]], 0, height)
    return [[*map(float, boxes[i]), float(sc[i])] for i in nms(boxes, sc, NMS_IOU)]


def overlap_of_smaller(a, b) -> float:
    """Intersection of two ``[x1, y1, x2, y2, ...]`` boxes over the smaller one."""
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return ix * iy / small if small > 0 else 0.0


def merge(existing: list, anime: list) -> list:
    """The anime boxes that are new faces: those no existing box already covers.

    Existing boxes are never dropped or moved - they are not even returned, so
    the caller cannot lose one. An anime box is the same face as an existing
    one when either covers at least :data:`SAME_FACE` of the other.
    """
    return [
        b for b in anime if all(overlap_of_smaller(b, s) < SAME_FACE for s in existing)
    ]


class AnimeFaceDetector:
    """One process-wide ONNX session for the drawn-face model.

    Class-level like ``FaceExtractionTask``'s InsightFace app: the GPU worker
    is the only caller, and :meth:`release` drops the session so ORT returns
    its CUDA arena.
    """

    _session = None
    _cpu_session = None
    _lock = threading.Lock()

    @classmethod
    def needs_download(cls) -> bool:
        return not os.path.exists(model_path())

    @classmethod
    def download(cls) -> None:
        # Local import: huggingface_hub is only needed the first time.
        from huggingface_hub import hf_hub_download

        os.makedirs(model_dir(), exist_ok=True)
        logger.info(
            "Downloading the drawn-face detector %s/%s (%s) into %s",
            ANIME_FACE_HF_REPO,
            ANIME_FACE_FILENAME,
            ANIME_FACE_HF_REVISION,
            model_dir(),
        )
        hf_hub_download(
            repo_id=ANIME_FACE_HF_REPO,
            filename=ANIME_FACE_FILENAME,
            revision=ANIME_FACE_HF_REVISION,
            local_dir=model_dir(),
        )

    @classmethod
    def session(cls, engine, cpu: bool = False):
        """The loaded session, downloading and building it on first use."""
        with cls._lock:
            current = cls._cpu_session if cpu else cls._session
            if current is not None:
                return current
            if cls.needs_download():
                cls.download()
            # Local import: onnxruntime must not load with the server
            # (docs/backend_architecture.md §3); only this pass needs it.
            import onnxruntime as ort

            # CoreML and OpenVINO are held out for the reason InsightFace's
            # are: the input shape changes per picture, unmeasured there.
            available = [
                p
                for p in ort.get_available_providers()
                if p not in ("CoreMLExecutionProvider", "OpenVINOExecutionProvider")
            ]
            device = "cpu" if cpu or engine.force_cpu else engine.device
            providers = onnx_execution_providers(
                device,
                available,
                cuda_options=engine.vram_budget.ort_cuda_provider_options(
                    ORT_ARENA_SHARE["anime_face"]
                ),
            )
            logger.debug("Drawn-face detector providers: %s", providers)
            built = ort.InferenceSession(model_path(), providers=providers)
            # Advertised is not loaded: ORT drops a provider whose libraries
            # are missing without an error. Only the session knows.
            if providers[0] != "CPUExecutionProvider":
                active = built.get_providers()
                if active and active[0] == "CPUExecutionProvider":
                    logger.warning(
                        "The drawn-face detector asked onnxruntime for device %s, "
                        "but the session loaded with %s: drawn-face detection "
                        "will run on the CPU. The provider's libraries are "
                        "probably not installed.",
                        device,
                        active,
                    )
            if cpu:
                cls._cpu_session = built
            else:
                cls._session = built
            return built

    @classmethod
    def release(cls) -> None:
        """Drop both sessions so ORT can free their memory."""
        with cls._lock:
            cls._session = None
            cls._cpu_session = None

    @staticmethod
    def detect(session, bgr: np.ndarray) -> list[list[float]]:
        """``[x1, y1, x2, y2, score]`` boxes in *bgr*'s own pixels."""
        h, w = bgr.shape[:2]
        net_w, net_h = input_size(w, h)
        x = cv2.resize(bgr, (net_w, net_h), interpolation=cv2.INTER_LINEAR)
        x = x[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0
        name = session.get_inputs()[0].name
        out = session.run(None, {name: np.ascontiguousarray(x)})[0][0]
        return decode(out, w, h, net_w, net_h)
