"""CLIP service for PixlStash.

Runs CLIP ViT-B-32 (``laion2b_s34b_b79k``) on ONNX Runtime for picture
embeddings, text queries and face crops. The weights are Immich's ONNX export
of the open_clip checkpoint, split into an image half and a text half. The
preprocessing and tokenizing below reproduce open_clip's step for step, so the
embeddings already stored in a library stay comparable with new ones.
``tests/regression/clip_reference_vectors.json`` holds open_clip's own vectors,
and the tests check against them.
"""

from __future__ import annotations

import html
import logging
import os
import re
import threading
from typing import Optional

import numpy as np
from PIL import Image

from pixlstash.inference.vram_budget import ORT_ARENA_SHARE, VramBudget
from pixlstash.utils.accelerator import (
    coreml_cache_dir,
    is_accelerated,
    onnx_execution_providers,
)
from pixlstash.utils.model_utils import hub_files_local_first

logger = logging.getLogger(__name__)

CLIP_MODEL_NAME = "ViT-B-32"
CLIP_MODEL_WEIGHTS = "laion2b_s34b_b79k"

#: Immich's export of the checkpoint, pinned so a change to its ``main`` cannot
#: change the embeddings a fresh install computes. Both halves take a batch of
#: exactly one; the reshapes inside the graphs are fixed to it.
CLIP_ONNX_REPO = "immich-app/ViT-B-32__laion2b-s34b-b79k"
CLIP_ONNX_REVISION = "19a057a0fb927cf239541300e74237cd56c7ffe2"
CLIP_VISUAL_FILE = "visual/model.onnx"
CLIP_TEXTUAL_FILE = "textual/model.onnx"
CLIP_TOKENIZER_FILE = "textual/tokenizer.json"

#: open_clip's preprocessing for this tag: a bicubic resize of the short side
#: to 224, a centre crop, RGB, then OpenAI's mean and standard deviation.
CLIP_IMAGE_SIZE = 224
CLIP_MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
CLIP_STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
#: The text context; longer texts are cut and still end in the end token.
CLIP_CONTEXT_LENGTH = 77

_WHITESPACE = re.compile(r"\s+")


def _first_resize(img: Image.Image) -> Image.Image:
    """Resize *img* so its short side is 224 px, as torchvision's ``Resize``.

    For a PIL image torchvision calls PIL's own ``resize``, so this gives the
    same pixels. The long side is truncated, not rounded, and an image whose
    short side is already 224 px comes back untouched.
    """
    width, height = img.size
    short, long = (width, height) if width <= height else (height, width)
    if short == CLIP_IMAGE_SIZE:
        return img
    new_long = int(CLIP_IMAGE_SIZE * long / short)
    size = (
        (CLIP_IMAGE_SIZE, new_long) if width <= height else (new_long, CLIP_IMAGE_SIZE)
    )
    return img.resize(size, Image.BICUBIC)


def preprocess_image(img: Image.Image) -> np.ndarray:
    """open_clip's preprocessing of one image, as a ``(3, 224, 224)`` array.

    Resize, centre crop, convert to RGB, scale to 0..1 and normalise, in
    open_clip's order. The conversion comes after the resize there too.
    """
    img = _first_resize(img)
    width, height = img.size
    top = int(round((height - CLIP_IMAGE_SIZE) / 2.0))
    left = int(round((width - CLIP_IMAGE_SIZE) / 2.0))
    img = img.crop((left, top, left + CLIP_IMAGE_SIZE, top + CLIP_IMAGE_SIZE))
    if img.mode != "RGB":
        img = img.convert("RGB")
    pixels = np.asarray(img, dtype=np.uint8).astype(np.float32) / 255.0
    pixels = (pixels - CLIP_MEAN) / CLIP_STD
    return np.ascontiguousarray(pixels.transpose(2, 0, 1))


def clean_text(text: str) -> str:
    """open_clip's text cleaning, before the tokenizer sees the text.

    ``ftfy`` repairs mojibake and straightens curly quotes, HTML entities are
    unescaped twice, runs of whitespace become one space, and the text is
    lower-cased.
    """
    # Local import: ftfy is only needed for a text query.
    import ftfy

    text = ftfy.fix_text(text)
    text = html.unescape(html.unescape(text)).strip()
    return _WHITESPACE.sub(" ", text).strip().lower()


def _unit(vectors: np.ndarray) -> np.ndarray:
    """Scale each row of *vectors* to unit length.

    The export already returns unit vectors. Doing it here as well keeps that a
    property of this module rather than of the export.
    """
    norms = np.linalg.norm(vectors, axis=-1, keepdims=True)
    return (vectors / np.clip(norms, 1e-12, None)).astype(np.float32)


def _onnx_failures() -> tuple[type[BaseException], ...]:
    """The exceptions ONNX Runtime raises when a run fails on a device."""
    # Local import: see backend_architecture §3, "ML import discipline".
    from onnxruntime.capi.onnxruntime_pybind11_state import (
        EPFail,
        Fail,
        RuntimeException,
    )

    return (EPFail, Fail, RuntimeException)


def _coreml_cache() -> str | None:
    """Directory CoreML compiles the model into, or ``None`` if it cannot be made.

    Without it ONNX Runtime recompiles both halves on every start-up.
    """
    cache_dir = coreml_cache_dir()
    try:
        os.makedirs(cache_dir, exist_ok=True)
        return cache_dir
    except OSError as exc:
        logger.warning(
            "Could not create the CoreML model cache at %s (%s); CLIP will be "
            "recompiled on every start-up.",
            cache_dir,
            exc,
        )
        return None


def _load_sessions(device: str):
    """Build both ONNX Runtime sessions and the tokenizer for *device*.

    Returns:
        ``(visual_session, textual_session, tokenizer)``.
    """
    # Local imports: see backend_architecture §3, "ML import discipline".
    import onnxruntime as ort
    from tokenizers import Tokenizer

    visual_path, textual_path, tokenizer_path = hub_files_local_first(
        CLIP_ONNX_REPO,
        [CLIP_VISUAL_FILE, CLIP_TEXTUAL_FILE, CLIP_TOKENIZER_FILE],
        CLIP_ONNX_REVISION,
    )
    tokenizer = Tokenizer.from_file(tokenizer_path)
    # Cut to 75 tokens, so the start and end tokens make 77: the same tokens
    # open_clip keeps.
    tokenizer.enable_truncation(max_length=CLIP_CONTEXT_LENGTH)
    providers = onnx_execution_providers(
        device,
        ort.get_available_providers(),
        cuda_options=VramBudget(device).ort_cuda_provider_options(
            ORT_ARENA_SHARE["clip"]
        ),
        coreml_cache=_coreml_cache() if is_accelerated(device) else None,
    )
    visual = ort.InferenceSession(visual_path, providers=providers)
    textual = ort.InferenceSession(textual_path, providers=providers)
    if is_accelerated(device) and visual.get_providers()[0] == "CPUExecutionProvider":
        logger.warning(
            "CLIP asked for %s but ONNX Runtime gave it only the CPU (providers %s).",
            device,
            providers,
        )
    return visual, textual, tokenizer


class ClipService:
    """Manages the CLIP model for text and image embeddings.

    Lazy-loads on first use and falls back to CPU when the accelerator fails a
    run.

    Args:
        device: Initial inference device (``"cuda"``, ``"mps"`` or ``"cpu"``).
    """

    def __init__(self, device: str) -> None:
        self._device = device
        self._visual = None
        self._textual = None
        self._tokenizer = None
        # Reentrant, and held by ``unload`` as well as ``ensure_ready``:
        # ``aggressive_unload`` must not drop the model out from under an
        # in-flight load. See test_model_unload_race.py.
        self._lock = threading.RLock()

    @property
    def device(self) -> str:
        """Current inference device (``"cuda"``, ``"mps"`` or ``"cpu"``)."""
        return self._device

    def is_loaded(self) -> bool:
        """Return True when the model is ready for inference."""
        return (
            self._visual is not None
            and self._textual is not None
            and self._tokenizer is not None
        )

    def ensure_ready(self) -> None:
        """Load the model if not already loaded."""
        if self.is_loaded():
            return
        with self._lock:
            if not self.is_loaded():
                self._load()

    def unload(self) -> None:
        """Release model memory, waiting for any in-flight load to finish."""
        with self._lock:
            self._visual = None
            self._textual = None
            self._tokenizer = None

    def preprocess_images(self, images: list) -> "Optional[list]":
        """Run CLIP's preprocessing (resize, crop, normalise) on the CPU.

        The half of :meth:`encode_image_batch` that costs the time: ~30 ms per
        full-resolution image. Split out so a task can run it in its preload
        threads instead of on the single inference worker. Returns ``None``
        when the model is not loaded - preloading must never be what loads it.

        Args:
            images: List of ``PIL.Image`` objects.

        Returns:
            One ``(3, 224, 224)`` float32 array per image, or ``None`` if the
            model is not loaded.
        """
        if not self.is_loaded():
            return None
        return [preprocess_image(img) for img in images]

    def reduce_for_preprocess(self, images: list) -> list:
        """*images* put through the preprocessing's own first resize (#2748).

        What a preload holds in place of the decoded original: a 24 MP photo
        becomes a 224 px-short-side image, 0.2 MB against 72 MB. The resize
        that follows in the preprocessing then leaves it as it is, so the
        array is the one the original gives. Needs no model, so it works before
        the model is loaded, which is when a preload most often runs.

        An image the resize would enlarge (a short side under 224 px, such as
        a thin strip) is returned as it is: the preprocessing gives the same
        array from either, and the original is the smaller of the two.

        Args:
            images: List of RGB ``PIL.Image`` objects.

        Returns:
            The reduced images, in order.
        """
        reduced = []
        for img in images:
            small = _first_resize(img)
            larger = small.width * small.height >= img.width * img.height
            reduced.append(img if larger else small)
        return reduced

    def encode_image_batch(
        self, images: list, tensors: "Optional[list]" = None
    ) -> "Optional[np.ndarray]":
        """Encode a batch of PIL images into unit-length CLIP image embeddings.

        Preprocesses the images, unless *tensors* carries that work already
        done. Falls back to the CPU when the accelerator fails.

        Args:
            images: List of ``PIL.Image`` objects.
            tensors: Their :meth:`preprocess_images` output, when the caller
                did that on another thread; same order as *images*.

        Returns:
            Float32 numpy array of shape ``(N, 512)`` or ``None`` on failure.
        """
        if not images:
            return None
        self.ensure_ready()
        try:
            if tensors is None or len(tensors) != len(images):
                tensors = [preprocess_image(img) for img in images]
            return self._run_visual(tensors)
        except Exception as exc:
            logger.error(
                "ClipService.encode_image_batch: %d images on %s: %s",
                len(images),
                self._device,
                exc,
            )
            return None

    def encode_text(self, query: str) -> Optional[np.ndarray]:
        """Encode a text query into a unit-length CLIP embedding.

        Args:
            query: Raw query string.

        Returns:
            1-D numpy array or ``None`` on failure.
        """
        if not query:
            return None
        vectors = self.encode_texts([query])
        return None if vectors is None else vectors[0]

    def encode_texts(self, texts: list[str]) -> Optional[np.ndarray]:
        """Encode several texts into unit-length embeddings.

        Each text is cut to CLIP's 77-token context.

        Args:
            texts: Non-empty strings.

        Returns:
            Float32 array of shape ``(len(texts), 512)``, or ``None`` on failure.
        """
        if not texts:
            return None
        self.ensure_ready()
        try:
            return self._run_textual(texts)
        except Exception as exc:
            logger.error(
                "ClipService: failed to encode %d texts on %s: %s",
                len(texts),
                self._device,
                exc,
            )
            return None

    def encode_image_crops(
        self, crops: list, pic_desc: str = ""
    ) -> list[Optional[np.ndarray]]:
        """Encode a list of PIL image crops into unit-length CLIP embeddings.

        Under open_clip these were the raw, unscaled vectors. The ONNX export
        returns them scaled to unit length, and nothing in PixlStash calls this
        today, so no stored vector depends on the difference.

        Args:
            crops: List of PIL.Image objects (or ``None`` for failed crops).
            pic_desc: Human-readable description used in log messages.

        Returns:
            List of 1-D numpy arrays (or ``None`` for failed crops), same
            length as ``crops``.
        """
        self.ensure_ready()
        results: list[Optional[np.ndarray]] = []
        for i, crop in enumerate(crops):
            if crop is None:
                logger.warning("Face crop is None for '%s' (index %d)", pic_desc, i)
                results.append(None)
                continue
            try:
                results.append(self._run_visual([preprocess_image(crop)])[0])
            except Exception as exc:
                logger.error(
                    "ClipService failed for '%s' index %d on %s: %s",
                    pic_desc,
                    i,
                    self._device,
                    exc,
                )
                results.append(None)
        return results

    def _load(self) -> None:
        self._visual, self._textual, self._tokenizer = _load_sessions(self._device)

    def _tokenize(self, texts: list[str]) -> np.ndarray:
        """open_clip's tokens for *texts*: ``(len(texts), 77)`` int32, 0-padded."""
        out = np.zeros((len(texts), CLIP_CONTEXT_LENGTH), dtype=np.int32)
        for row, encoding in enumerate(
            self._tokenizer.encode_batch([clean_text(t) for t in texts])
        ):
            out[row, : len(encoding.ids)] = encoding.ids
        return out

    def _run_visual(self, arrays: list) -> np.ndarray:
        """Run the image half over *arrays*, one at a time, with a CPU retry."""
        batch = np.stack(arrays).astype(np.float32, copy=False)
        return self._run("visual", "image", batch)

    def _run_textual(self, texts: list[str]) -> np.ndarray:
        """Run the text half over *texts*, one at a time, with a CPU retry."""
        return self._run("textual", "text", self._tokenize(texts))

    def _run(self, half: str, input_name: str, batch: np.ndarray) -> np.ndarray:
        """Run one half of the model over *batch*, row by row.

        The export's graphs take a batch of one. A failure on the accelerator
        moves the service to the CPU and runs the whole batch again there, as
        the torch version did for an out-of-memory or device error.
        """
        session = self._visual if half == "visual" else self._textual
        try:
            rows = [
                session.run(None, {input_name: batch[i : i + 1]})[0]
                for i in range(len(batch))
            ]
        except _onnx_failures() as exc:
            if session.get_providers()[0] == "CPUExecutionProvider":
                raise
            logger.warning(
                "ClipService: the %s half failed on %s, retrying on the CPU: %s",
                half,
                self._device,
                exc,
            )
            with self._lock:
                self._device = "cpu"
                self._load()
                session = self._visual if half == "visual" else self._textual
            rows = [
                session.run(None, {input_name: batch[i : i + 1]})[0]
                for i in range(len(batch))
            ]
        return _unit(np.concatenate(rows, axis=0))
