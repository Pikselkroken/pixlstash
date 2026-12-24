"""Monocular depth on ONNX Runtime: Depth-Anything-V2-Small and Depth Pro.

Both run the ``onnx-community`` exports with the pre- and post-processing
``transformers`` applied to them.

Depth-Anything gets the ``depth-estimation`` pipeline's: an aspect-keeping
bicubic resize to about 518 px in multiples of 14, ImageNet normalisation,
and a bicubic upsample of the depth back to the picture's size.

Depth Pro gets ``DepthProImageProcessor``'s: a bilinear resize to 1536 px
square, normalisation to -1..1, then the inverse depth resized bilinearly
back to the picture's size and the focal length scaled to its width. Only
the float16 export fits in one protobuf file, and ONNX Runtime's CPU kernels
mostly lack float16, so it runs from a float32 copy made once in the cache
folder (:func:`pixlstash.inference.graphs.float16.float32_copy`).
"""

from __future__ import annotations

import math

import cv2
import numpy as np
from PIL import Image

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.accelerator import coreml_session_arguments
from pixlstash.utils.model_utils import hub_files_local_first

logger = get_logger(__name__)

DEPTH_ANYTHING_REPO = "onnx-community/depth-anything-v2-small"
DEPTH_ANYTHING_REVISION = "4472b7362082ad9968fee890ca0f1e5aca36b93d"
DEPTH_ANYTHING_FILE = "onnx/model.onnx"

#: ``DPTImageProcessor`` for this checkpoint: the target side, the multiple
#: each side is rounded to, and ImageNet normalisation.
_TARGET_SIDE = 518
_MULTIPLE = 14
_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)

DEPTH_PRO_REPO = "onnx-community/DepthPro-ONNX"
DEPTH_PRO_REVISION = "feefb662b967b477367485dc4f133aeecd638ba4"
DEPTH_PRO_FILE = "onnx/model_fp16.onnx"
#: Depth Pro's fixed input side, and the clamp ``transformers`` puts on its
#: inverse depth before turning it back into metres.
_DEPTH_PRO_SIDE = 1536
_INVERSE_DEPTH_RANGE = (1e-4, 1e4)


class DepthAnything:
    """Depth-Anything-V2-Small: relative depth, larger is nearer."""

    def __init__(self, model_path: str, providers: list) -> None:
        # Local import: see backend_architecture §3, "ML import discipline".
        import onnxruntime as ort

        self._session = ort.InferenceSession(
            model_path, providers=providers, **coreml_session_arguments(providers)
        )
        self._input = self._session.get_inputs()[0].name

    @classmethod
    def from_hub(cls, providers: list) -> "DepthAnything":
        """Load the pinned export from the Hub cache, downloading it on a miss."""
        (path,) = hub_files_local_first(
            DEPTH_ANYTHING_REPO, [DEPTH_ANYTHING_FILE], DEPTH_ANYTHING_REVISION
        )
        return cls(path, providers)

    def predict(self, image: Image.Image) -> np.ndarray:
        """Float32 ``(height, width)`` relative depth at the picture's own size."""
        image = image.convert("RGB")
        height, width = model_input_size(image.height, image.width)
        resized = image.resize((width, height), Image.BICUBIC)
        pixels = (np.asarray(resized, dtype=np.float32) / 255.0 - _MEAN) / _STD
        depth = self._session.run(
            None, {self._input: pixels.transpose(2, 0, 1)[None].astype(np.float32)}
        )[0][0]
        return cv2.resize(
            depth, (image.width, image.height), interpolation=cv2.INTER_CUBIC
        )

    def depth_map(self, image: Image.Image) -> np.ndarray:
        """The pipeline's ``"depth"`` picture: uint8, min-max scaled to 0-255."""
        depth = self.predict(image)
        span = float(depth.max() - depth.min())
        scaled = (depth - depth.min()) / span if span > 0 else np.zeros_like(depth)
        return (scaled * 255).astype(np.uint8)


def model_input_size(height: int, width: int) -> tuple[int, int]:
    """``DPTImageProcessor``'s output size: scale as little as possible to reach
    518 on one side, keep the aspect ratio, and round each side to a multiple
    of 14."""
    scale_h = _TARGET_SIDE / height
    scale_w = _TARGET_SIDE / width
    if abs(1 - scale_w) < abs(1 - scale_h):
        scale_h = scale_w
    else:
        scale_w = scale_h
    return _to_multiple(scale_h * height), _to_multiple(scale_w * width)


def _to_multiple(value: float) -> int:
    rounded = round(value / _MULTIPLE) * _MULTIPLE
    if rounded < 0:
        rounded = math.ceil(value / _MULTIPLE) * _MULTIPLE
    return int(rounded)


class DepthPro:
    """Apple's Depth Pro: metric depth in metres, and the focal length."""

    def __init__(self, model_path: str, providers: list) -> None:
        # Local import: see backend_architecture §3, "ML import discipline".
        import onnxruntime as ort

        options = ort.SessionOptions()
        # The arena keeps the largest activations' memory after the run; with
        # it on, a run peaks at about 10.5 GB rather than 6.6 GB.
        options.enable_cpu_mem_arena = False
        options.enable_mem_pattern = False
        self._session = ort.InferenceSession(
            model_path,
            sess_options=options,
            providers=providers,
            **coreml_session_arguments(providers),
        )
        self._input = self._session.get_inputs()[0].name

    @classmethod
    def from_hub(cls, providers: list) -> "DepthPro":
        """Load the pinned export, downloading it on a miss and converting it
        to float32 on the first load."""
        # Local import: onnx is only needed to make the float32 copy.
        from pixlstash.inference.graphs.float16 import float32_copy

        (path,) = hub_files_local_first(
            DEPTH_PRO_REPO, [DEPTH_PRO_FILE], DEPTH_PRO_REVISION
        )
        name = f"depthpro-{DEPTH_PRO_REVISION[:12]}.onnx"
        copy = float32_copy(path, name)
        try:
            return cls(copy, providers)
        except Exception as exc:
            # A copy damaged on disk would otherwise fail every load for good.
            logger.warning(
                "Depth Pro's float32 copy %s did not load (%s: %s); converting "
                "it again",
                copy,
                type(exc).__name__,
                exc,
            )
            return cls(float32_copy(path, name, fresh=True), providers)

    def predict(self, image: Image.Image) -> tuple[np.ndarray, float]:
        """Metric depth in metres at the picture's size, and the focal length
        in pixels at its width."""
        image = image.convert("RGB")
        side = _DEPTH_PRO_SIDE
        resized = image.resize((side, side), Image.BILINEAR)
        pixels = (np.asarray(resized, dtype=np.float32) / 255.0 - 0.5) / 0.5
        depth, focal = self._session.run(
            None, {self._input: pixels.transpose(2, 0, 1)[None]}
        )
        # The export gives metres; transformers resizes the inverse depth.
        # Clamping first keeps a zero from becoming an infinity, which the
        # resize would spread as NaN; the clamp after it is transformers' own.
        inverse = 1.0 / np.clip(depth[0].astype(np.float64), *_INVERSE_DEPTH_RANGE)
        inverse = cv2.resize(
            inverse, (image.width, image.height), interpolation=cv2.INTER_LINEAR
        )
        metric = 1.0 / np.clip(inverse, *_INVERSE_DEPTH_RANGE)
        return metric, float(np.ravel(focal)[0]) * image.width / side
