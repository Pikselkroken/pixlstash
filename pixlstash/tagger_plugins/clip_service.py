"""CLIP service for PixlStash.

Manages the OpenCLIP model used for both text-query embeddings and facial
feature extraction from image crops.
"""

from __future__ import annotations

import functools
import logging
import os
import threading
from dataclasses import asdict
from typing import Optional

import numpy as np

# ML imports (torch / open_clip, which itself pulls torch, torchvision and
# transformers) are deliberately FUNCTION-LOCAL throughout
# this module. They cost seconds to import, and this module sits on the API
# server's import path - so importing them at module scope would make server
# startup and every single test pay that cost before doing any work.

from pixlstash.utils.accelerator import is_device_error, supports_fp16
from pixlstash.utils.model_utils import MODEL_CONSTRUCTION_LOCK, locked_ml_import
from pixlstash.utils.vram_utils import empty_device_cache, is_vram_oom

logger = logging.getLogger(__name__)

CLIP_MODEL_NAME = "ViT-B-32"
CLIP_MODEL_WEIGHTS = "laion2b_s34b_b79k"


@functools.cache
def _unloaded_first_resize():
    """The first step of the preprocessing :meth:`ClipService._load` gets.

    Built without the model, the way ``open_clip.create_model`` merges its
    config: the defaults, then the pretrained tag's, then the vision tower's
    image size. ``tests/test_image_embedding_worker.py`` holds it to the
    transform a real load returns.
    """
    with locked_ml_import():
        import open_clip
        from open_clip.pretrained import get_pretrained_cfg
        from open_clip.transform import (
            PreprocessCfg,
            image_transform_v2,
            merge_preprocess_dict,
        )

    cfg = merge_preprocess_dict(
        asdict(PreprocessCfg()),
        get_pretrained_cfg(CLIP_MODEL_NAME, CLIP_MODEL_WEIGHTS),
    )
    cfg["size"] = open_clip.get_model_config(CLIP_MODEL_NAME)["vision_cfg"][
        "image_size"
    ]
    return image_transform_v2(PreprocessCfg(**cfg), is_train=False).transforms[0]


# The commit of laion/CLIP-ViT-B-32-laion2B-s34B-b79K, the repo of
# CLIP_MODEL_WEIGHTS, the weights are taken from, so a move of its `main` to
# new weights cannot change the embeddings a fresh install computes (`main`
# has been here since 2025-01-22). A new tag needs a new pin.
CLIP_HF_REVISION = "1a25a446712ba5ee05982a381eed697ef9b435cf"

# The names open_clip downloads a checkpoint under when the tag names no file,
# in the order it tries them.
_HF_WEIGHT_FILES = ("open_clip_model.safetensors", "open_clip_pytorch_model.bin")


def _pinned_weights(hf_hub: str) -> str:
    """The tag's checkpoint at :data:`CLIP_HF_REVISION`, downloaded if not cached.

    Looked up with ``local_files_only=True`` first: given the tag, open_clip
    asks the hub for the checkpoint's metadata on every load, cached or not,
    and its own download takes no revision.

    Args:
        hf_hub: The tag's ``hf_hub`` entry: ``"org/repo/"``, or
            ``"org/repo/file"`` for a tag that names its checkpoint.
    """
    from huggingface_hub import hf_hub_download

    # Split as open_clip's download_pretrained does.
    repo_id, named = os.path.split(hf_hub)
    filenames = (named,) if named else _HF_WEIGHT_FILES
    for filename in filenames:
        try:
            return hf_hub_download(
                repo_id=repo_id,
                filename=filename,
                revision=CLIP_HF_REVISION,
                local_files_only=True,
            )
        except OSError as exc:
            # A miss, as from_pretrained_local_first reads one.
            logger.debug("CLIP weights %s/%s not cached: %s", repo_id, filename, exc)
            continue
    logger.info(
        "Downloading the CLIP weights (%s) for the first time...", CLIP_MODEL_WEIGHTS
    )
    return hf_hub_download(
        repo_id=repo_id, filename=filenames[0], revision=CLIP_HF_REVISION
    )


class ClipService:
    """Manages the OpenCLIP model for text and image embeddings.

    Lazy-loads on first use and falls back to CPU on device errors.

    Args:
        device: Initial inference device (``"cuda"``, ``"mps"`` or ``"cpu"``).
    """

    def __init__(self, device: str) -> None:
        self._device = device
        self._model = None
        self._preprocess = None
        self._tokenizer = None
        # Reentrant, and held by ``unload`` as well as ``ensure_ready``: the
        # load side was already serialised, but ``aggressive_unload`` could
        # still drop the model out from under an in-flight load, freeing device
        # memory the loader was writing into. See test_model_unload_race.py.
        self._lock = threading.RLock()

    def is_loaded(self) -> bool:
        """Return True when the model is ready for inference."""
        return (
            self._model is not None
            and self._preprocess is not None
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
            self._model = None
            self._preprocess = None
            self._tokenizer = None

    def _load(self) -> None:
        # Imported and built under the process-wide lock; see
        # MODEL_CONSTRUCTION_LOCK.
        with MODEL_CONSTRUCTION_LOCK:
            import open_clip

            tag = open_clip.get_pretrained_cfg(CLIP_MODEL_NAME, CLIP_MODEL_WEIGHTS)
        # Fetched outside the lock: a first download can take minutes, and
        # every other model load, a search's among them, waits on the lock.
        pretrained = _pinned_weights(tag["hf_hub"])
        with MODEL_CONSTRUCTION_LOCK:
            # Given a path, open_clip takes nothing from the tag; this tag's
            # preprocessing is open_clip's default, so both loads match
            # (tests/test_image_embedding_worker.py holds them equal).
            model, _, preprocess = open_clip.create_model_and_transforms(
                CLIP_MODEL_NAME, pretrained=pretrained
            )
        model = model.to(self._device)
        if supports_fp16(self._device):
            model = model.half()
        self._model = model
        self._preprocess = preprocess
        self._tokenizer = open_clip.get_tokenizer(CLIP_MODEL_NAME)

    @property
    def device(self) -> str:
        """Current inference device (``"cuda"``, ``"mps"`` or ``"cpu"``)."""
        return self._device

    @property
    def model(self):
        """The loaded OpenCLIP model, or ``None`` if not yet loaded."""
        return self._model

    @property
    def tokenizer(self):
        """The CLIP tokenizer, or ``None`` if not yet loaded."""
        return self._tokenizer

    def preprocess_images(self, images: list) -> "Optional[list]":
        """Run CLIP's preprocessing (resize, crop, normalise) on the CPU.

        The half of :meth:`encode_image_batch` that costs the time: ~30 ms per
        full-resolution image, against ~1 ms of GPU forward pass each. Split
        out so a task can run it in its preload threads instead of on the
        single GPU worker, where it was 4 s of every 4.2 s batch. Returns
        ``None`` when the model is not loaded - preloading must never be what
        loads it.

        Args:
            images: List of ``PIL.Image`` objects.

        Returns:
            One CPU tensor per image, or ``None`` if the model is not loaded.
        """
        if not self.is_loaded():
            return None
        return [self._preprocess(img) for img in images]

    def reduce_for_preprocess(self, images: list) -> list:
        """*images* put through the preprocessing's own first resize (#2748).

        What a preload holds in place of the decoded original: a 24 MP photo
        becomes a 224 px-short-side image, 0.2 MB against 72 MB. The resize
        that follows in the preprocessing then leaves it as it is, so the
        tensor is the one the original gives. Works before the model is
        loaded, which is when a preload most often runs.

        An image the resize would enlarge (a short side under 224 px, such as
        a thin strip) is returned as it is: the preprocessing gives the same
        tensor from either, and the original is the smaller of the two.

        Args:
            images: List of RGB ``PIL.Image`` objects.

        Returns:
            The reduced images, in order.
        """
        preprocess = self._preprocess
        resize = (
            preprocess.transforms[0]
            if preprocess is not None
            else _unloaded_first_resize()
        )
        reduced = []
        for img in images:
            small = resize(img)
            larger = small.width * small.height >= img.width * img.height
            reduced.append(img if larger else small)
        return reduced

    def encode_image_batch(
        self, images: list, tensors: "Optional[list]" = None
    ) -> "Optional[np.ndarray]":
        """Encode a batch of PIL images into normalised CLIP visual embeddings.

        Preprocesses the images (unless *tensors* carries that work already
        done), runs a single batched forward pass, and returns row-normalised
        float32 embeddings.  Falls back to CPU on CUDA OOM.

        Args:
            images: List of ``PIL.Image`` objects.
            tensors: Their :meth:`preprocess_images` output, when the caller
                did that on another thread; same order as *images*.

        Returns:
            Float32 numpy array of shape ``(N, D)`` or ``None`` on failure.
        """
        import torch

        if not images:
            return None
        self.ensure_ready()
        try:
            if tensors is None or len(tensors) != len(images):
                tensors = [self._preprocess(img) for img in images]
            tensors = torch.stack(tensors).to(self._device)
            if supports_fp16(self._device):
                tensors = tensors.half()
            with torch.no_grad():
                features = self._model.encode_image(tensors)
                features = features / features.norm(dim=-1, keepdim=True)
            return features.cpu().float().numpy()
        except RuntimeError as exc:
            # The keyword list here was CUDA's vocabulary ("CUDA out of memory",
            # "CUDA error"), which matches nothing an MPS failure says, so on
            # Apple Silicon this retry never fired and the batch was lost.
            if is_vram_oom(exc) or is_device_error(exc, self._device):
                logger.warning(
                    "ClipService.encode_image_batch: %s error, retrying on CPU: %s",
                    self._device,
                    exc,
                )
                # Off the device first: widening the fp16 weights there would
                # allocate their fp32 copy on the device that just ran out.
                self._model = self._model.to("cpu").float()
                previous_device = self._device
                self._device = "cpu"
                empty_device_cache(previous_device)
                try:
                    tensors = torch.stack([self._preprocess(img) for img in images]).to(
                        "cpu"
                    )
                    with torch.no_grad():
                        features = self._model.encode_image(tensors)
                        features = features / features.norm(dim=-1, keepdim=True)
                    return features.cpu().float().numpy()
                except Exception as cpu_exc:
                    logger.error(
                        "ClipService.encode_image_batch: CPU fallback failed: %s",
                        cpu_exc,
                    )
                    return None
            logger.error("ClipService.encode_image_batch: RuntimeError: %s", exc)
            return None
        except Exception as exc:
            logger.error("ClipService.encode_image_batch: %s", exc)
            return None

    def encode_text(self, query: str) -> Optional[np.ndarray]:
        """Encode a text query into a normalised CLIP embedding.

        Args:
            query: Raw query string.

        Returns:
            1-D numpy array or ``None`` on failure.
        """
        import torch

        if not query:
            return None
        self.ensure_ready()
        try:
            tokens = self._tokenizer([query]).to(self._device)
            with torch.no_grad():
                features = self._model.encode_text(tokens)
                features = features / features.norm(dim=-1, keepdim=True)
            return features.cpu().float().numpy()[0]
        except Exception as exc:
            logger.error("ClipService: failed to encode text: %s", exc)
            return None

    def encode_texts(self, texts: list[str]) -> Optional[np.ndarray]:
        """Encode several texts in one forward pass into normalised embeddings.

        Each text is truncated to CLIP's 77-token context by the tokenizer.

        Args:
            texts: Non-empty strings.

        Returns:
            Float32 array of shape ``(len(texts), D)``, or ``None`` on failure.
        """
        import torch

        if not texts:
            return None
        self.ensure_ready()
        try:
            tokens = self._tokenizer(texts).to(self._device)
            with torch.no_grad():
                features = self._model.encode_text(tokens)
                features = features / features.norm(dim=-1, keepdim=True)
            return features.cpu().float().numpy()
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
        """Encode a list of PIL image crops into CLIP visual embeddings.

        Handles CUDA OOM by falling back to CPU for the remainder of the batch.

        Args:
            crops: List of PIL.Image objects (or ``None`` for failed crops).
            pic_desc: Human-readable description used in log messages.

        Returns:
            List of 1-D numpy arrays (or ``None`` for failed crops), same
            length as ``crops``.
        """
        import torch

        self.ensure_ready()
        results: list[Optional[np.ndarray]] = []
        for i, crop in enumerate(crops):
            if crop is None:
                logger.warning("Face crop is None for '%s' (index %d)", pic_desc, i)
                results.append(None)
                continue
            try:
                img_input = self._preprocess(crop).unsqueeze(0).to(self._device)
                with torch.no_grad():
                    features = self._model.encode_image(img_input).cpu().numpy()[0]
                results.append(features)
            except RuntimeError as exc:
                if is_vram_oom(exc) or is_device_error(exc, self._device):
                    logger.warning(
                        "ClipService %s error for '%s' index %d; retrying on CPU: %s",
                        self._device,
                        pic_desc,
                        i,
                        exc,
                    )
                    previous_device = self._device
                    # As in encode_image_batch: off the device before fp32.
                    self._model = self._model.to("cpu").float()
                    self._device = "cpu"
                    empty_device_cache(previous_device)
                    try:
                        img_input = self._preprocess(crop).unsqueeze(0).to("cpu")
                        with torch.no_grad():
                            features = (
                                self._model.encode_image(img_input).cpu().numpy()[0]
                            )
                        results.append(features)
                    except Exception as cpu_exc:
                        logger.error(
                            "ClipService CPU fallback failed for '%s' index %d: %s",
                            pic_desc,
                            i,
                            cpu_exc,
                        )
                        results.append(None)
                else:
                    logger.error(
                        "ClipService RuntimeError for '%s' index %d: %s",
                        pic_desc,
                        i,
                        exc,
                    )
                    results.append(None)
            except Exception as exc:
                logger.error(
                    "ClipService exception for '%s' index %d: %s", pic_desc, i, exc
                )
                results.append(None)
        return results
