"""Custom (anomaly) tagger service for PixlStash.

Wraps the PixlStash anomaly-detection ConvNext model that generates quality
and content tags beyond what WD14 covers.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import threading
from io import BytesIO
from typing import TYPE_CHECKING, Callable

import cv2
import numpy as np
from PIL import Image

if TYPE_CHECKING:  # annotations only - see the function-local import note below
    from torchvision import transforms

from pixlstash.tagger_plugins.base import TagResult, TaggerPlugin
from pixlstash.utils.accelerator import is_accelerated, supports_fp16
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.image_processing.transparency import opaque_rgb
from pixlstash.utils.model_utils import MODEL_CONSTRUCTION_LOCK
from pixlstash.utils.service.caption_utils import naturalize_tags, sanitise_tag
from pixlstash.utils.vram_utils import empty_device_cache, is_vram_oom

# ML imports (torch / torchvision) are deliberately FUNCTION-LOCAL throughout
# this module. They cost seconds to import, and this module sits on the API
# server's import path - so importing them at module scope would make server
# startup and every single test pay that cost before doing any work.

logger = logging.getLogger(__name__)

PIXLSTASH_TAGGER_HF_REPO = "PersonalJeebus/pixlvault-anomaly-tagger"
PIXLSTASH_TAGGER_FILENAME = "pixlstash-anomaly-tagger.safetensors"
PIXLSTASH_TAGGER_META_FILENAME = "pixlstash-anomaly-tagger_meta.json"
PIXLSTASH_TAGGER_REV_FILENAME = "pixlstash-anomaly-tagger.revision"
# The DINOv3 ViT is built from a config shipped beside the weights, and the
# weights are under the DINOv3 License, shipped beside them too. The repo names
# both generically, so they are stored under the tagger's prefix: the model
# folder is shared with every other model on the shelf.
PIXLSTASH_TAGGER_HF_CONFIG_FILENAME = "dinov3_config.json"
PIXLSTASH_TAGGER_CONFIG_FILENAME = "pixlstash-anomaly-tagger_dinov3_config.json"
PIXLSTASH_TAGGER_HF_LICENSE_FILENAME = "LICENSE.md"
PIXLSTASH_TAGGER_LICENSE_FILENAME = "pixlstash-anomaly-tagger_LICENSE.md"
PIXLSTASH_TAGGER_DINOV3_ARCH = "dinov3_vitb16"
# Pin a specific HuggingFace git commit SHA so the model is re-downloaded
# whenever this value is updated, even if the local file already exists.
# Set to "main" to always use the latest commit on the default branch.
PIXLSTASH_TAGGER_REVISION = "cba5e8ab3674714018b204f09700d4b25441d128"
PIXLSTASH_TAGGER_DEFAULT_THRESHOLD = 0.50
PIXLSTASH_TAGGER_LABEL_THRESHOLD_BIAS = 0.0

# Tags that require close-up face crops to detect reliably at full-image resolution.
# These are collected from face-crop passes and merged into the picture's flat tag list.
QUALITY_CROP_TAG_WHITELIST = frozenset(
    {
        "blocky",
        "malformed teeth",
        "malformed eyes",
        "flux chin",
    }
)
# The subset of the whitelist that only makes sense on a face. When no face is found,
# or only one too small to judge, the quality pass falls back to a centre crop, which contains no face - judging these
# anomalies from it would be meaningless, so they are excluded there.
FACE_QUALITY_CROP_TAGS = frozenset(
    {
        "malformed teeth",
        "malformed eyes",
        "flux chin",
    }
)
# Whitelist for the centre-crop fallback: the high-res quality tags that are not tied
# to a face (e.g. blockiness).
CENTRE_CROP_TAG_WHITELIST = QUALITY_CROP_TAG_WHITELIST - FACE_QUALITY_CROP_TAGS
PIXLSTASH_TAGGER_IMAGE_SIZE_FULL = 576
# The quality crop's input size. By default the crop is a fixed 320px window
# taken at its native size; with the `whole_face_crop` setting on (#1648) it is
# sized by the face and resized to 512.
PIXLSTASH_TAGGER_IMAGE_SIZE_QUALITY_CROP = 512
PIXLSTASH_TAGGER_IMAGE_SIZE_FIXED_QUALITY_CROP = 320

# ------------------------------------------------------------------------- #
# Grad-CAM anomaly-localisation tuning
#
# These drive ``PixlStashTaggerService.localize_anomaly``: a Grad-CAM pass that
# turns an anomaly label into an APPROXIMATE bounding box plus a heatmap overlay
# for the "zoom to the anomaly" review hint. They are deliberately exposed as
# module-level constants so they can be recalibrated without touching logic.
# The values are slightly tighter than the throwaway prototype, chosen after
# eyeballing prototype output.
# ------------------------------------------------------------------------- #
# Fraction-of-peak in the normalised [0,1] heatmap that counts as "hot" when
# deriving the tight box.
PIXLSTASH_ANOMALY_CAM_THRESHOLD = 0.5
# A thresholded box covering more than this fraction of the frame is treated as
# diffuse (no meaningful localised region).
PIXLSTASH_ANOMALY_DIFFUSE_AREA_FRAC = 0.55
# If more than this fraction of pixels are "hot", the activation is too spread
# out to localise -> diffuse.
PIXLSTASH_ANOMALY_DIFFUSE_HOT_FRAC = 0.55
# A high mean activation across the whole frame means a global/surface defect
# rather than a localised one -> diffuse.
PIXLSTASH_ANOMALY_DIFFUSE_MEAN = 0.35
# Pad the tight box by this fraction of the image size so the hint comfortably
# contains the region.
PIXLSTASH_ANOMALY_BOX_PAD_FRAC = 0.08
# A connected hot region smaller than this fraction of the frame is treated as
# noise and dropped (so specks in the CAM don't become boxes).
PIXLSTASH_ANOMALY_MIN_BOX_FRAC = 0.01
# Cap the number of boxes returned (largest regions first) so a busy CAM doesn't
# clutter the image with many tiny hints.
PIXLSTASH_ANOMALY_MAX_BOXES = 5
# Side length (px) of the square RGBA heatmap PNG returned as a data URI.
PIXLSTASH_ANOMALY_HEATMAP_SIZE = 256


def _build_dinov3_tagger(config_path: str, num_labels: int):
    """Build the DINOv3 ViT-B/16 tagger with the trainer's module layout.

    The state-dict keys (``features.embeddings.*``, ``features.model.layer.N.*``,
    ``classifier.{0,2}.*``) are pixltagger's, so a checkpoint loads strictly.
    The head reads ``[CLS, mean patch token]``; the ``Identity`` keeps the
    linear layer at index 2 where the trainer's dropout slot was.

    Args:
        config_path: The ``dinov3_config.json`` shipped beside the weights.
        num_labels: Width of the output layer.

    Returns:
        An untrained ``torch.nn.Module``; the caller loads the weights.
    """
    import torch
    from transformers import DINOv3ViTConfig, DINOv3ViTModel

    class DINOv3Tagger(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            config = DINOv3ViTConfig.from_json_file(config_path)
            self.features = DINOv3ViTModel(config)
            # CLS + register tokens precede the patch tokens.
            self.skip_tokens = 1 + config.num_register_tokens
            self.patch_size = config.patch_size
            width = 2 * config.hidden_size
            self.classifier = torch.nn.Sequential(
                torch.nn.LayerNorm(width),
                torch.nn.Identity(),
                torch.nn.Linear(width, num_labels),
            )

        def forward(self, x):
            out = self.features(pixel_values=x)
            patches = out.last_hidden_state[:, self.skip_tokens :]
            return self.classifier(torch.cat([out.pooler_output, patches.mean(1)], 1))

    return DINOv3Tagger()


def _vit_patch_tokens_to_nchw(tokens, skip_tokens: int, image_hw, patch_size: int):
    """Turn ViT tokens ``(N, skip + h*w, C)`` into a ``(N, C, h, w)`` map.

    Args:
        tokens: The encoder's output tokens, CLS and registers first.
        skip_tokens: How many leading non-patch tokens to drop.
        image_hw: The input's ``(height, width)`` in pixels.
        patch_size: The ViT's patch side in pixels.

    Patch tokens are row-major over the grid (the patch embedding flattens
    ``(h, w)``), so row ``r``, column ``c`` is token ``skip + r * w + c``.
    """
    grid_h, grid_w = image_hw[0] // patch_size, image_hw[1] // patch_size
    patches = tokens[:, skip_tokens:]
    n, _, channels = patches.shape
    return patches.reshape(n, grid_h, grid_w, channels).permute(0, 3, 1, 2)


class UnknownAnomalyLabel(ValueError):
    """Raised when a requested anomaly label is not known to the tagger model."""


class PixlStashTaggerService:
    """Service that manages the PixlStash anomaly/quality tagger model lifecycle.

    Handles model downloading, initialisation, CPU fallback on OOM, and batch
    inference for tag-only, joint tag+score, and score-only passes.

    Args:
        device: Initial inference device ("cuda" or "cpu").
        model_dir: Directory where model files are stored. Paths to the
            checkpoint, meta.json, and revision sidecar are constructed
            internally from ``model_dir`` and this class's filename constants.
        batch_size_fn: Callable that returns the current batch size cap.
    """

    def __init__(
        self,
        device: str,
        model_dir: str,
        batch_size_fn: Callable[[], int],
    ) -> None:
        import torch

        self._device = device
        # What ``unload`` puts back: an out-of-memory error moves ``_device``
        # to the CPU, and the next load would otherwise stay there. The load
        # sets ``_dtype`` from the device, so that needs no restoring.
        self._configured_device = device
        self._model_path = os.path.join(model_dir, PIXLSTASH_TAGGER_FILENAME)
        self._meta_path = os.path.join(model_dir, PIXLSTASH_TAGGER_META_FILENAME)
        self._rev_path = os.path.join(model_dir, PIXLSTASH_TAGGER_REV_FILENAME)
        self._config_path = os.path.join(model_dir, PIXLSTASH_TAGGER_CONFIG_FILENAME)
        self._image_size_full = PIXLSTASH_TAGGER_IMAGE_SIZE_FULL
        self._image_size_quality_crop = PIXLSTASH_TAGGER_IMAGE_SIZE_QUALITY_CROP
        self._batch_size_fn = batch_size_fn
        # Model state - populated by init()
        self._model = None
        self._arch: str | None = None
        self._labels: list | None = None
        self._label_to_idx: dict | None = None
        self._label_thresholds: dict[str, float] = {}
        self._transform = None
        self._transform_cache: dict[int, transforms.Compose] = {}
        self._dtype = torch.float32
        # What `model_name` answers while this model is loaded.
        self._loaded_name: str | None = None
        # Serialises Grad-CAM localisation runs. The CAM needs gradients in
        # fp32, so it briefly upcasts the shared model; the lock keeps two
        # localisations from racing on that upcast/restore (see localize_anomaly).
        self._localize_lock = threading.Lock()
        # Serialises loading against unloading. ``aggressive_unload`` runs from
        # the idle sweep and from shutdown, neither of which knows a load is in
        # flight, and dropping the model mid-load frees device memory the loader
        # is still writing into. Reentrant because ``reload_on_cpu`` calls
        # ``unload`` from its own failure path. See test_model_unload_race.py.
        self._load_lock = threading.RLock()
        # Set by the first `download()`: files from another revision are
        # asked for once, not again at each load after an idle unload.
        self._update_tried = False
        # Held over the check and the download in `download_if_due`, so a
        # second load waits for the files instead of loading the old ones.
        # Never the load lock: a download must not hold up an unload.
        self._download_lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # State queries
    # ------------------------------------------------------------------ #

    @property
    def meta_path(self) -> str:
        """Return the path to the meta.json file for this tagger."""
        return self._meta_path

    def is_loaded(self) -> bool:
        """Return True when the model is ready for inference."""
        return (
            self._model is not None
            and self._labels is not None
            and self._transform is not None
        )

    def version(self) -> int:
        """Return the version integer from the loaded PixlStash tagger meta.json.

        Returns:
            Version integer, or 0 if the file is absent or lacks a version field.
        """
        if not os.path.isfile(self._meta_path):
            logger.warning(
                "PixlStash tagger meta.json not found at %s; using version 0",
                self._meta_path,
            )
            return 0
        try:
            with open(self._meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            version = meta.get("version")
            if version is not None:
                return int(version)
        except Exception:
            logger.debug(
                "PixlStash tagger meta.json has no 'version' field; using version 0"
            )
        return 0

    def model_name(self) -> str | None:
        """Name the model behind this tagger's scores, e.g. ``43-cba5e8ab3674``.

        The loaded model's name, or that of the files on disk when none is
        loaded. Never the pinned revision's as such: a machine that could not
        download it still runs the older files, and must not pass their scores
        off as the new model's. ``None`` when there is no model: the folder can
        be moved away while the server runs.
        """
        if self._loaded_name is None and self.files_missing():
            return None
        return self._loaded_name or self._name_on_disk()

    def _name_on_disk(self) -> str:
        """The files' version, and the commit they came from if one is recorded.

        Two models can share a version number. The commit is left out when the
        sidecar is missing or holds a branch name.
        """
        try:
            with open(self._rev_path, "r", encoding="utf-8") as f:
                revision = f.read().strip()
        except FileNotFoundError:
            revision = ""
        except OSError as exc:
            logger.warning(
                "Could not read %s (%s); predictions are stamped with the "
                "tagger's version number only.",
                self._rev_path,
                exc,
            )
            revision = ""
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            return str(self.version())
        return f"{self.version()}-{revision[:12]}"

    def files_missing(self) -> bool:
        """Return True if the model, meta or DINOv3 config file is missing."""
        return not all(
            os.path.isfile(path)
            for path in (self._model_path, self._meta_path, self._config_path)
        )

    def download_due(self) -> bool:
        """Return True if a load must call :meth:`download` first.

        Missing files always are. Files from another revision are only until
        an update has been tried: without a network, each load after an idle
        unload would wait for it again.
        """
        if self.files_missing():
            return True
        return not self._update_tried and self.needs_download()

    def download_if_due(self) -> None:
        """Call :meth:`download` if :meth:`download_due`; a second caller waits."""
        with self._download_lock:
            if self.download_due():
                self.download()

    def needs_download(self) -> bool:
        """Return True if the model or meta file must be (re-)downloaded.

        Re-download is required when:
        - The model, meta or DINOv3 config file is missing, OR
        - The revision sidecar is absent or records a different revision than
          ``PIXLSTASH_TAGGER_REVISION``, indicating the pinned version has changed.
        """
        if self.files_missing():
            return True
        # Only enforce revision check for explicit commit SHAs.
        if PIXLSTASH_TAGGER_REVISION == "main":
            return False
        if not os.path.isfile(self._rev_path):
            return True
        try:
            with open(self._rev_path, "r", encoding="utf-8") as f:
                cached_rev = f.read().strip()
            return cached_rev != PIXLSTASH_TAGGER_REVISION
        except OSError:
            return True

    # ------------------------------------------------------------------ #
    # Setup / teardown
    # ------------------------------------------------------------------ #

    def download(self) -> None:
        """Download the model weights and metadata from HuggingFace.

        Always passes ``revision=PIXLSTASH_TAGGER_REVISION`` to pin the download
        to a specific git commit SHA.  After a successful download the resolved
        revision is written to a sidecar file for future staleness checks.
        """
        self._update_tried = True
        try:
            from huggingface_hub import hf_hub_download

            dest_dir = os.path.dirname(os.path.abspath(self._model_path))
            os.makedirs(dest_dir, exist_ok=True)
            logger.info(
                "Downloading PixlStash tagger (revision=%s) from %s ...",
                PIXLSTASH_TAGGER_REVISION,
                PIXLSTASH_TAGGER_HF_REPO,
            )
            hf_hub_download(
                repo_id=PIXLSTASH_TAGGER_HF_REPO,
                filename=PIXLSTASH_TAGGER_FILENAME,
                local_dir=dest_dir,
                revision=PIXLSTASH_TAGGER_REVISION,
                force_download=False,
            )
            hf_hub_download(
                repo_id=PIXLSTASH_TAGGER_HF_REPO,
                filename=PIXLSTASH_TAGGER_META_FILENAME,
                local_dir=dest_dir,
                revision=PIXLSTASH_TAGGER_REVISION,
                force_download=False,
            )
            # Fetched into the HF cache and copied, so they land under the
            # tagger's prefix rather than as a bare LICENSE.md in a shared folder.
            for hf_name, local_name in (
                (PIXLSTASH_TAGGER_HF_CONFIG_FILENAME, PIXLSTASH_TAGGER_CONFIG_FILENAME),
                (
                    PIXLSTASH_TAGGER_HF_LICENSE_FILENAME,
                    PIXLSTASH_TAGGER_LICENSE_FILENAME,
                ),
            ):
                cached = hf_hub_download(
                    repo_id=PIXLSTASH_TAGGER_HF_REPO,
                    filename=hf_name,
                    revision=PIXLSTASH_TAGGER_REVISION,
                )
                shutil.copyfile(cached, os.path.join(dest_dir, local_name))
            try:
                with open(self._rev_path, "w", encoding="utf-8") as f:
                    f.write(PIXLSTASH_TAGGER_REVISION)
            except OSError as rev_err:
                logger.warning("Could not write revision sidecar: %s", rev_err)
            logger.info("PixlStash tagger downloaded to %s", self._model_path)
        except Exception as e:
            logger.warning("Failed to download PixlStash tagger: %s", e)

    def init(self) -> None:
        """Load the model checkpoint and metadata from disk into memory."""
        with self._load_lock:
            self._init_locked()

    def _init_locked(self) -> None:
        """Do the load. The caller must hold ``_load_lock``."""
        import torch

        if not os.path.exists(self._model_path):
            raise FileNotFoundError(
                f"PixlStash tagger checkpoint not found: {self._model_path}"
            )
        if not os.path.exists(self._meta_path):
            raise FileNotFoundError(
                f"PixlStash tagger metadata not found: {self._meta_path}"
            )
        name = self._name_on_disk()
        with open(self._meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        labels = meta.get("labels")
        arch = meta.get("arch", "convnext_base")
        if not labels:
            raise ValueError("PixlStash tagger metadata missing labels list.")
        from safetensors.torch import load_file

        state_dict = load_file(self._model_path, device=str(self._device))
        self._labels = labels
        self._label_to_idx = {label: i for i, label in enumerate(labels)}
        self._label_thresholds = {
            k: float(v) for k, v in meta.get("label_thresholds", {}).items()
        }
        if self._label_thresholds:
            logger.debug(
                "Loaded per-label thresholds for %d labels from meta.json",
                len(self._label_thresholds),
            )
        if arch == PIXLSTASH_TAGGER_DINOV3_ARCH and not os.path.exists(
            self._config_path
        ):
            raise FileNotFoundError(
                f"PixlStash tagger DINOv3 config not found: {self._config_path}"
            )
        # Built under the process-wide lock; see MODEL_CONSTRUCTION_LOCK.
        with MODEL_CONSTRUCTION_LOCK:
            self._model = self._build_model(arch, len(labels))
        self._arch = arch
        # Normalise dtype first: safetensors weights may be FP16 while the
        # freshly-built classifier head is FP32.  Cast everything to FP32,
        # load the state dict (now a consistent dtype), then promote to FP16
        # on an accelerator.  CPU always stays FP32.
        #
        # On CUDA fp16 buys speed. On MPS it buys *headroom* - on the ConvNeXt
        # tagger it measured tag-identical to fp32 and to the CPU, no
        # measurable speed change, and ~45 % less device memory at the same
        # batch - which on unified memory is the thing that keeps a batch from
        # taking the machine with it. The DINOv3 ViT is tag-identical in fp16
        # on CUDA; its MPS parity is not yet measured.
        self._model.float()
        self._model.load_state_dict(state_dict)
        self._model.to(self._device)
        if supports_fp16(self._device):
            self._model.half()
            self._dtype = torch.float16
        else:
            self._dtype = torch.float32
        self._model.eval()
        self._transform_cache = {}
        self._transform = self._build_transform(self._image_size_full)
        self._loaded_name = name

    def init_or_cpu_fallback(self) -> bool:
        """Load the model, falling back to CPU on OOM.

        Returns:
            True if the model is successfully loaded, False if loading
            failed on both GPU and CPU.
        """
        if self.is_loaded():
            return True
        try:
            self.init()
            return True
        except Exception as exc:
            if is_vram_oom(exc) and is_accelerated(self._device):
                logger.warning(
                    "PixlStash tagger GPU load failed (OOM); retrying on CPU: %s", exc
                )
                self._device = "cpu"
                try:
                    self.init()
                    logger.info("PixlStash tagger loaded on CPU successfully.")
                    return True
                except Exception as cpu_exc:
                    logger.warning(
                        "PixlStash tagger CPU fallback also failed; disabling: %s",
                        cpu_exc,
                    )
                    return False
            logger.warning(
                "PixlStash tagger reinit failed; disabling PixlStash tagger: %s", exc
            )
            return False

    def reload_on_cpu(self) -> bool:
        """Move the already-loaded model to CPU, freeing GPU memory.

        Holds the load lock for the same reason :meth:`init` does: the move and
        dtype conversion rewrite the model in place, and an ``unload`` landing
        halfway through would free memory the conversion is still using.

        Returns:
            True on success, False if the move failed.
        """
        import torch

        logger.warning("PixlStash tagger GPU inference failed; reloading on CPU...")
        with self._load_lock:
            return self._reload_on_cpu_locked(torch)

    def _reload_on_cpu_locked(self, torch) -> bool:
        """Do the CPU reload. The caller must hold ``_load_lock``."""
        try:
            if self._model is not None:
                # Move to CPU *before* converting dtype so that the FP16→FP32
                # conversion does not allocate extra VRAM (which could itself
                # OOM and leave the model in a partially-converted mixed-dtype
                # state on GPU, causing every subsequent inference to fail).
                self._model.to("cpu")
                self._model.float()
            previous_device = self._device
            self._device = "cpu"
            self._dtype = torch.float32
            # Release the accelerator's cache, not CUDA's specifically: this is
            # the recovery path, and on MPS the old code freed nothing at all,
            # so the retry met the same full device it had just failed on.
            empty_device_cache()
            logger.debug("PixlStash tagger reloaded on CPU from %s", previous_device)
            return True
        except Exception as cpu_error:
            # If the move to CPU itself failed, unload the model entirely so it
            # is not left in a partially-converted, unrunnable state.
            logger.error(
                "Failed to reload PixlStash tagger on CPU: %s",
                cpu_error,
                exc_info=True,
            )
            self.unload()
            return False

    def unload(self) -> None:
        """Release model memory and clear the transform cache.

        Waits for an in-flight load rather than dropping the model underneath
        it, which would free device memory the loader is still writing into.
        """
        with self._load_lock:
            self._model = None
            self._arch = None
            self._labels = None
            self._label_to_idx = None
            self._transform = None
            self._transform_cache = {}
            self._loaded_name = None
            self._device = self._configured_device

    # ------------------------------------------------------------------ #
    # Inference
    # ------------------------------------------------------------------ #

    def tag_items(
        self,
        items,
        stop_event=None,
        threshold_offset: float = 0.0,
        threshold=None,
        image_size: int | None = None,
        pass_name: str = "full_images",
    ) -> dict:
        """Run the PixlStash tagger and return thresholded tags.

        Args:
            items: List of ``(key, PIL.Image)`` pairs.
            stop_event: Optional threading.Event to interrupt inference.
            threshold_offset: Offset added to each label's base threshold.
            threshold: Override the default threshold base value.
            image_size: Override image size for the transform.
            pass_name: Logging label for debug output.

        Returns:
            Dict mapping key to list of tags above threshold, naturalized.
        """
        import torch

        if not items:
            return {}
        if self._model is None or self._labels is None:
            logger.warning("PixlStash tagger model is None; skipping tag_items.")
            return {}

        tag_threshold = (
            float(threshold)
            if threshold is not None and float(threshold) > 0
            else PIXLSTASH_TAGGER_DEFAULT_THRESHOLD
        )
        if image_size is None:
            image_size = self._image_size_full
        transform = self._get_transform(image_size)

        logger.debug(
            "Performing custom tagging (%s) on %d items...",
            pass_name,
            len(items),
        )
        batch_size = self._batch_size_fn()
        results = {}
        for batch_start in range(0, len(items), batch_size):
            if stop_event is not None and stop_event.is_set():
                logger.info("Tagging interrupted by stop event.")
                break
            batch = items[batch_start : batch_start + batch_size]
            batch_paths = []
            batch_tensors = []
            for path, image in batch:
                try:
                    batch_tensors.append(transform(image))
                    batch_paths.append(path)
                except Exception as e:
                    logger.error(
                        "PixlStash tagger failed to preprocess %s: %s", path, e
                    )
            if not batch_tensors:
                continue
            inputs = torch.stack(batch_tensors)
            device = self._device
            try:
                inputs = inputs.to(device=device, dtype=self._dtype)
                with torch.inference_mode():
                    logits = self._model(inputs)
                    probs = torch.sigmoid(logits).cpu().numpy()
            except Exception as exc:
                if is_vram_oom(exc) and is_accelerated(device):
                    logger.warning(
                        "PixlStash tagger CUDA OOM; falling back to CPU for this run."
                    )
                    if self.reload_on_cpu():
                        logger.warning("PixlStash tagger is now running on CPU.")
                        inputs = inputs.to(device="cpu", dtype=torch.float32)
                        with torch.inference_mode():
                            logits = self._model(inputs)
                            probs = torch.sigmoid(logits).cpu().numpy()
                    else:
                        logger.error("PixlStash tagger CPU fallback failed.")
                        break
                else:
                    logger.error("PixlStash tagger inference failed: %s", exc)
                    break
            for path, prob in zip(batch_paths, probs):
                tag_probs = []
                for label, p in zip(self._labels, prob):
                    base = self._label_thresholds.get(label, tag_threshold)
                    per_label_threshold = max(0.01, base + threshold_offset)
                    if p >= per_label_threshold:
                        tag_probs.append((label, float(p)))
                all_tags_sorted = sorted(tag_probs, key=lambda x: x[1], reverse=True)
                results[path] = [tag for tag, _ in all_tags_sorted]

        return naturalize_tags(results)

    def tag_and_score_items(
        self,
        items,
        stop_event=None,
        threshold_offset: float = 0.0,
        threshold=None,
        image_size: int | None = None,
        pass_name: str = "full_images",
        min_confidence: float = 0.05,
    ) -> tuple:
        """Run the PixlStash tagger once and return both thresholded tags and raw scores.

        Identical to calling ``tag_items`` followed by ``score_items`` on the
        same batch, but runs the GPU forward pass only once.

        Args:
            items: List of ``(key, PIL.Image)`` pairs.
            stop_event: Optional threading.Event to interrupt.
            threshold_offset: Offset added to each label's base threshold.
            threshold: Override per-label threshold base value.
            image_size: Override image size for the transform.
            pass_name: Logging label for debug output.
            min_confidence: Floor for raw scores returned in the scores dict.

        Returns:
            Tuple ``(tags_by_key, scores_by_key)`` where:
            - ``tags_by_key``: ``{key: [tag, ...]}`` thresholded and naturalized.
            - ``scores_by_key``: ``{key: {natural_label: float}}`` raw scores.
        """
        import torch

        if not items:
            return {}, {}
        if self._model is None or self._labels is None:
            logger.warning(
                "PixlStash tagger model is None; skipping tag_and_score_items."
            )
            return {}, {}

        tag_threshold = (
            float(threshold)
            if threshold is not None and float(threshold) > 0
            else PIXLSTASH_TAGGER_DEFAULT_THRESHOLD
        )
        if image_size is None:
            image_size = self._image_size_full
        transform = self._get_transform(image_size)

        logger.debug(
            "Performing custom tagging+scoring (%s) on %d items...",
            pass_name,
            len(items),
        )
        batch_size = self._batch_size_fn()
        tags_results: dict = {}
        scores_results: dict = {}

        for batch_start in range(0, len(items), batch_size):
            if stop_event is not None and stop_event.is_set():
                logger.info("Tagging interrupted by stop event.")
                break
            batch = items[batch_start : batch_start + batch_size]
            batch_paths = []
            batch_tensors = []
            for path, image in batch:
                try:
                    batch_tensors.append(transform(image))
                    batch_paths.append(path)
                except Exception as e:
                    logger.error(
                        "PixlStash tagger failed to preprocess %s: %s", path, e
                    )
            if not batch_tensors:
                continue
            inputs = torch.stack(batch_tensors)
            device = self._device
            dtype = self._dtype
            try:
                inputs = inputs.to(device=device, dtype=dtype)
                with torch.inference_mode():
                    logits = self._model(inputs)
                    probs = torch.sigmoid(logits).float().cpu().numpy()
            except Exception as exc:
                if is_vram_oom(exc) and is_accelerated(device):
                    logger.warning(
                        "PixlStash tagger CUDA OOM; falling back to CPU for this run."
                    )
                    if self.reload_on_cpu():
                        logger.warning("PixlStash tagger is now running on CPU.")
                        self._dtype = torch.float32
                        inputs = inputs.to(device="cpu", dtype=torch.float32)
                        with torch.inference_mode():
                            logits = self._model(inputs)
                            probs = torch.sigmoid(logits).float().cpu().numpy()
                    else:
                        logger.error("PixlStash tagger CPU fallback failed.")
                        break
                else:
                    logger.error("PixlStash tagger inference failed: %s", exc)
                    break
            for path, prob in zip(batch_paths, probs):
                tag_probs = []
                scores: dict = {}
                for label, p in zip(self._labels, prob):
                    p_f = float(p)
                    base = self._label_thresholds.get(label, tag_threshold)
                    per_label_threshold = max(0.01, base + threshold_offset)
                    if p_f >= per_label_threshold:
                        tag_probs.append((label, p_f))
                    if p_f >= min_confidence:
                        natural = sanitise_tag(label)
                        if natural:
                            scores[natural] = p_f
                all_tags_sorted = sorted(tag_probs, key=lambda x: x[1], reverse=True)
                tags_results[path] = [tag for tag, _ in all_tags_sorted]
                scores_results[path] = scores

        return naturalize_tags(tags_results), scores_results

    def tag_quality_crop_items(
        self,
        items,
        stop_event=None,
        threshold_offset: float = 0.0,
        out_raw_scores: dict | None = None,
        image_size: int | None = None,
    ) -> dict:
        """Run the PixlStash tagger on quality-crop images and return only whitelist tags.

        Filters results to ``QUALITY_CROP_TAG_WHITELIST`` so that non-quality
        tags detected on zoomed-in face crops do not leak into the Tag table.

        Args:
            items: List of ``(key, PIL.Image)`` pairs (pre-cropped face regions).
            stop_event: Optional threading.Event to interrupt inference.
            threshold_offset: Offset added to each label's base threshold.
            out_raw_scores: When provided, raw confidence scores for every label
                above ``min_confidence`` are merged into this dict
                (``{key: {label: float}}``) during the same GPU pass.
            image_size: Square input size the crops are resized to; defaults
                to ``PIXLSTASH_TAGGER_IMAGE_SIZE_QUALITY_CROP``.

        Returns:
            Dict mapping key to list of whitelist-filtered quality tags.
            Keys with no matching quality tags are omitted.
        """
        if not items:
            return {}
        if out_raw_scores is not None:
            raw, scores_by_key = self.tag_and_score_items(
                items,
                stop_event=stop_event,
                threshold_offset=threshold_offset,
                threshold=None,
                image_size=image_size or self._image_size_quality_crop,
                pass_name="quality_crops",
            )
            out_raw_scores.update(scores_by_key)
        else:
            raw = self.tag_items(
                items,
                stop_event=stop_event,
                threshold_offset=threshold_offset,
                threshold=None,
                image_size=image_size or self._image_size_quality_crop,
                pass_name="quality_crops",
            )
        filtered = {}
        for key, tags in raw.items():
            quality_tags = [t for t in tags if t in QUALITY_CROP_TAG_WHITELIST]
            if quality_tags:
                filtered[key] = quality_tags
        return filtered

    def score_items(
        self,
        items,
        stop_event=None,
        image_size: int | None = None,
        min_confidence: float = 0.05,
    ) -> dict[str, dict[str, float]]:
        """Run the PixlStash tagger and return raw sigmoid scores for each label.

        Unlike ``tag_items``, this method applies no threshold and returns all
        labels whose confidence is >= ``min_confidence`` so that the full
        probability distribution is available for writing to the
        ``TagPrediction`` table.

        Args:
            items: List of ``(path, PIL.Image)`` pairs.
            stop_event: Optional threading.Event to interrupt inference.
            image_size: Override image size for the transform.
            min_confidence: Discard labels below this floor to save storage.

        Returns:
            Dict mapping path to ``{label: confidence}`` for each kept label.
        """
        import torch

        if not items:
            return {}
        if self._model is None or self._labels is None:
            return {}
        if image_size is None:
            image_size = self._image_size_full
        transform = self._get_transform(image_size)

        batch_size = self._batch_size_fn()
        results: dict[str, dict[str, float]] = {}
        for batch_start in range(0, len(items), batch_size):
            if stop_event is not None and stop_event.is_set():
                break
            batch = items[batch_start : batch_start + batch_size]
            batch_paths = []
            batch_tensors = []
            for path, image in batch:
                try:
                    batch_tensors.append(transform(image))
                    batch_paths.append(path)
                except Exception as exc:
                    logger.error("Custom scorer failed to preprocess %s: %s", path, exc)
            if not batch_tensors:
                continue
            inputs = torch.stack(batch_tensors)
            device = self._device
            try:
                inputs = inputs.to(device=device, dtype=self._dtype)
                with torch.inference_mode():
                    logits = self._model(inputs)
                    probs = torch.sigmoid(logits).cpu().numpy()
            except Exception as exc:
                if is_vram_oom(exc) and is_accelerated(device):
                    logger.warning(
                        "Custom scorer CUDA OOM; falling back to CPU for this batch."
                    )
                    if self.reload_on_cpu():
                        inputs = inputs.to(device="cpu", dtype=torch.float32)
                        with torch.inference_mode():
                            logits = self._model(inputs)
                            probs = torch.sigmoid(logits).cpu().numpy()
                    else:
                        logger.error("Custom scorer CPU fallback failed.")
                        break
                else:
                    logger.error("Custom scorer inference failed: %s", exc)
                    break
            for path, prob in zip(batch_paths, probs):
                scores: dict[str, float] = {}
                for label, p in zip(self._labels, prob):
                    p_f = float(p)
                    if p_f >= min_confidence:
                        natural = sanitise_tag(label)
                        if natural:
                            scores[natural] = p_f
                results[path] = scores
        return results

    def resolve_label_index(self, label: str) -> int | None:
        """Map an anomaly tag string to its model label index.

        Tries an exact match against the model's raw labels first, then a
        sanitised comparison (underscores to spaces, lowercased) so review tags
        stored in their naturalised form (e.g. ``"malformed hand"``) resolve to
        the corresponding raw label.

        Args:
            label: The anomaly tag/label to look up.

        Returns:
            The integer label index, or ``None`` if the model does not know it.
        """
        if self._label_to_idx is None or not label:
            return None
        if label in self._label_to_idx:
            return self._label_to_idx[label]
        target = sanitise_tag(label)
        for raw_label, idx in self._label_to_idx.items():
            if sanitise_tag(raw_label) == target:
                return idx
        return None

    def localize_anomaly(self, pil_image: Image.Image, label: str) -> dict:
        """Locate an anomaly label in an image via Grad-CAM (approximate).

        Runs a single Grad-CAM pass on the backbone's last feature map for the
        given label and derives an APPROXIMATE bounding box plus a colourised heatmap
        overlay. Intended as a "zoom to the anomaly" UI hint, not precise
        detection. When the activation is too spread out (a global or surface
        defect), the result is flagged diffuse with no box or heatmap.

        Grad-CAM needs gradients, so this runs OUTSIDE ``torch.inference_mode``
        and forces fp32: the CUDA model is kept in fp16 for the hot tagging
        path, which yields NaN gradients. To stay correct without permanently
        mutating the shared model, the model is temporarily upcast to fp32 for
        the CAM and its original dtype is restored in a ``finally`` block. A
        per-service lock serialises localisation calls so two of them never race
        on that upcast/restore.

        Args:
            pil_image: The source image (any mode; converted to RGB).
            label: The anomaly tag/label to localise.

        Returns:
            ``{"boxes": [[x, y, w, h], ...], "diffuse": bool, "heatmap": str |
            None}`` where each box is normalised to ``[0, 1]`` (one per connected
            hot region) and ``heatmap`` is an RGBA PNG ``data:`` URI. ``boxes`` is
            empty, ``heatmap`` is ``None`` and ``diffuse`` is ``True`` for
            diffuse/non-localisable activations.

        Raises:
            RuntimeError: If the model is not loaded.
            UnknownAnomalyLabel: If ``label`` is not a label the model knows.
        """
        if self._model is None or self._label_to_idx is None:
            raise RuntimeError("PixlStash tagger model is not loaded")
        label_idx = self.resolve_label_index(label)
        if label_idx is None:
            raise UnknownAnomalyLabel(label)

        rgb_image = pil_image.convert("RGB")
        with self._localize_lock:
            cam = self._compute_gradcam(rgb_image, label_idx)

        boxes, diffuse = self._boxes_from_cam(cam)
        if diffuse or not boxes:
            return {"boxes": [], "diffuse": True, "heatmap": None}
        return {
            "boxes": [[round(float(v), 4) for v in b] for b in boxes],
            "diffuse": False,
            "heatmap": self._render_anomaly_heatmap(cam),
        }

    # ------------------------------------------------------------------ #
    # Private helpers
    # ------------------------------------------------------------------ #

    def _build_model(self, arch: str, num_labels: int):
        import torch

        from torchvision.models import convnext_tiny, convnext_base

        if arch == "convnext_tiny":
            model = convnext_tiny(weights=None)
            in_features = model.classifier[2].in_features
            model.classifier[2] = torch.nn.Linear(in_features, num_labels)
            return model
        if arch == "convnext_base":
            model = convnext_base(weights=None)
            in_features = model.classifier[2].in_features
            model.classifier[2] = torch.nn.Linear(in_features, num_labels)
            return model
        if arch == PIXLSTASH_TAGGER_DINOV3_ARCH:
            return _build_dinov3_tagger(self._config_path, num_labels)
        raise ValueError(f"Unsupported PixlStash tagger arch: {arch}")

    def _build_transform(self, image_size: int) -> transforms.Compose:
        from torchvision import transforms

        return transforms.Compose(
            [
                transforms.Resize((image_size, image_size)),
                transforms.ToTensor(),
                transforms.Normalize(
                    mean=[0.485, 0.456, 0.406],
                    std=[0.229, 0.224, 0.225],
                ),
            ]
        )

    def _get_transform(self, image_size: int) -> transforms.Compose:
        transform = self._transform_cache.get(image_size)
        if transform is None:
            transform = self._build_transform(image_size)
            self._transform_cache[image_size] = transform
        return transform

    def _compute_gradcam(self, rgb_image: Image.Image, label_idx: int) -> np.ndarray:
        """Return a normalised ``[0, 1]`` Grad-CAM heatmap for ``label_idx``.

        Hooks the last ConvNeXt stage (or, for the DINOv3 ViT, its final
        layernorm, whose patch tokens are reshaped to a grid), runs one
        forward+backward pass at the full image size, and resizes the
        class-activation map to the input resolution. The shared model is
        temporarily upcast to fp32 (CUDA keeps it in fp16 for the hot path,
        which produces NaN gradients) and restored to its original dtype in ``finally`` so the hot tagging path is
        unaffected.
        """
        import torch.nn.functional as F
        import torch

        model = self._model
        transform = self._get_transform(self._image_size_full)
        inp = (
            transform(rgb_image)
            .unsqueeze(0)
            .to(device=self._device, dtype=torch.float32)
        )

        original_dtype = next(model.parameters()).dtype
        upcast = original_dtype != torch.float32
        activations: dict = {}
        gradients: dict = {}
        if self._arch == PIXLSTASH_TAGGER_DINOV3_ARCH:
            # Tokens out, (1, skip + h*w, C): drop CLS and registers, grid them.
            target_layer = model.features.norm

            def to_nchw(t):
                return _vit_patch_tokens_to_nchw(
                    t, model.skip_tokens, inp.shape[-2:], model.patch_size
                )

        else:
            target_layer = model.features[-1]  # last ConvNeXt stage, NCHW

            def to_nchw(t):
                return t

        def fwd_hook(_m, _i, out):
            activations["v"] = out
            out.register_hook(lambda g: gradients.__setitem__("v", g))

        handle = target_layer.register_forward_hook(fwd_hook)
        try:
            if upcast:
                # Temporary: restored below so the fp16 hot path is unchanged.
                model.float()
            model.eval()
            model.zero_grad(set_to_none=True)
            logits = model(inp)  # (1, num_labels)
            logits[0, label_idx].backward()
            acts = to_nchw(activations["v"])  # (1, C, h, w)
            grads = to_nchw(gradients["v"])  # (1, C, h, w)
            weights = grads.mean(dim=(2, 3), keepdim=True)  # (1, C, 1, 1)
            cam = F.relu((weights * acts).sum(dim=1, keepdim=True))  # (1, 1, h, w)
            cam = F.interpolate(
                cam,
                size=(self._image_size_full, self._image_size_full),
                mode="bilinear",
                align_corners=False,
            )
            cam = cam.squeeze().detach().cpu().numpy()
        finally:
            handle.remove()
            if upcast:
                model.to(original_dtype)
            model.zero_grad(set_to_none=True)

        cam = cam.astype(np.float32)
        cam -= cam.min()
        peak = cam.max()
        if peak > 1e-8:
            cam /= peak
        return cam

    def _boxes_from_cam(self, cam: np.ndarray) -> tuple[list[tuple], bool]:
        """Derive one padded box per connected hot region, plus a diffuse flag.

        Returns ``(boxes, diffuse)`` where ``boxes`` is a list of ``(x, y, w, h)``
        tuples normalised to ``[0, 1]`` (one per connected component in the
        thresholded CAM, largest first, capped). ``diffuse`` is ``True`` when the
        activation is too spread out to localise (large hot fraction or high mean
        activation), in which case ``boxes`` is empty.

        Diffuseness is judged from the hot *fraction* and mean activation, NOT
        the enclosing bounding box: two genuinely separate regions (e.g. both
        hands) span a large enclosing box yet are not diffuse, so the enclosing
        area is the wrong signal once multiple boxes are supported.
        """
        mask = cam >= PIXLSTASH_ANOMALY_CAM_THRESHOLD
        if not mask.any():
            return [], True
        hot_frac = float(mask.mean())
        if (
            hot_frac > PIXLSTASH_ANOMALY_DIFFUSE_HOT_FRAC
            or float(cam.mean()) > PIXLSTASH_ANOMALY_DIFFUSE_MEAN
        ):
            return [], True

        h, w = cam.shape
        num, _labels, stats, _centroids = cv2.connectedComponentsWithStats(
            mask.astype(np.uint8), connectivity=8
        )
        min_area = PIXLSTASH_ANOMALY_MIN_BOX_FRAC * h * w
        pad = int(PIXLSTASH_ANOMALY_BOX_PAD_FRAC * max(h, w))
        comps: list[tuple[tuple, int]] = []
        for i in range(1, num):  # 0 is background
            cx, cy, cw, ch, area = (int(v) for v in stats[i])
            if area < min_area:
                continue  # speck - not a real region
            x0 = max(0, cx - pad)
            y0 = max(0, cy - pad)
            x1 = min(w - 1, cx + cw - 1 + pad)
            y1 = min(h - 1, cy + ch - 1 + pad)
            comps.append(((x0 / w, y0 / h, (x1 - x0) / w, (y1 - y0) / h), area))
        if not comps:
            return [], True
        comps.sort(key=lambda c: c[1], reverse=True)
        boxes = [c[0] for c in comps[:PIXLSTASH_ANOMALY_MAX_BOXES]]
        return boxes, False

    def _render_anomaly_heatmap(self, cam: np.ndarray) -> str:
        """Render a CAM as a warm RGBA PNG data URI (alpha = intensity).

        The overlay blends over the source image on the frontend: RGB is a warm
        colour (orange where cooler, red where hottest) and alpha scales with
        activation so low-intensity areas stay transparent.
        """
        size = PIXLSTASH_ANOMALY_HEATMAP_SIZE
        cam_clamped = np.clip(cam, 0.0, 1.0)
        cam_img = Image.fromarray((cam_clamped * 255).astype(np.uint8)).resize(
            (size, size), Image.BILINEAR
        )
        cam_small = np.asarray(cam_img).astype(np.float32) / 255.0
        rgba = np.zeros((size, size, 4), dtype=np.uint8)
        rgba[..., 0] = 255  # red stays high for a warm map
        rgba[..., 1] = ((1.0 - cam_small) * 160).astype(np.uint8)  # cooler -> orange
        rgba[..., 2] = 0
        rgba[..., 3] = (cam_small * 255).astype(np.uint8)  # alpha = intensity
        out = Image.fromarray(rgba, mode="RGBA")
        buf = BytesIO()
        out.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode(
            "ascii"
        )


class PixlStashTaggerPlugin(TaggerPlugin):
    """TaggerPlugin wrapper around :class:`PixlStashTaggerService`.

    Attributes:
        name: Plugin identifier used in ``tagger_settings``.
        display_name: Human-readable label shown in the UI.
        description: Short description.
        author, license, models: Header fields, see :class:`TaggerPlugin`.
        supports_tags: Produces anomaly/quality tags.
        supports_descriptions: Does not produce captions.
        requires_download: Model must be downloaded on first use.
    """

    name: str = "pixlstash_tagger"
    display_name: str = "PixlStash Tagger"
    description: str = "Custom anomaly/quality tagger trained for PixlStash - detects blur, artefacts, and content-specific tags."
    author: str = "Gaute Lindkvist <lindkvis@gmail.com>"
    license: str = "GPL-3.0-only"
    models: list[dict[str, str]] = [
        {
            "name": "PersonalJeebus/pixlvault-anomaly-tagger",
            "license": "DINOv3 License (LICENSE.md in the model repo)",
        },
    ]
    supports_tags: bool = True
    supports_descriptions: bool = False
    requires_download: bool = True
    default_enabled: bool = True

    def __init__(self) -> None:
        self._service: PixlStashTaggerService | None = None

    # ------------------------------------------------------------------
    # Infrastructure binding
    # ------------------------------------------------------------------

    def setup(
        self,
        device: str,
        model_dir: str,
        batch_size_fn,
    ) -> None:
        """Create the underlying :class:`PixlStashTaggerService`.

        Must be called before any other method.

        Args:
            device: Inference device string (``"cuda"`` or ``"cpu"``).
            model_dir: Root directory for downloaded model files.
            batch_size_fn: Zero-argument callable returning the effective
                inference batch size.
        """
        self._service = PixlStashTaggerService(
            device=device,
            model_dir=model_dir,
            batch_size_fn=batch_size_fn,
        )

    @property
    def service(self) -> PixlStashTaggerService:
        """Return the underlying :class:`PixlStashTaggerService` (raises if not set up)."""
        if self._service is None:
            raise RuntimeError("PixlStashTaggerPlugin.setup() has not been called")
        return self._service

    def bind_service(self, service: PixlStashTaggerService) -> None:
        """Bind an existing :class:`PixlStashTaggerService` instance.

        Used by the :class:`~pixlstash.vault.Vault` to share the engine's
        service with the plugin registry so that ``is_loaded()`` reflects the
        true model state.

        Args:
            service: The already-constructed service to attach.
        """
        self._service = service

    # ------------------------------------------------------------------
    # TaggerPlugin interface
    # ------------------------------------------------------------------

    def parameter_schema(self) -> list:
        """Return parameter definitions for the PixlStash tagger."""
        return [
            {
                "name": "threshold_offset",
                "label": "Threshold offset",
                "type": "number",
                "default": PIXLSTASH_TAGGER_LABEL_THRESHOLD_BIAS,
                "min": -0.5,
                "max": 0.5,
                "step": 0.01,
                # Stored as a fraction but shown/edited in percentage points.
                "scale": 100,
                "unit": "%",
                "description": (
                    "Percentage points added to each label's base threshold. "
                    "Positive values raise the bar; negative values lower it."
                ),
            },
            {
                "name": "whole_face_crop",
                "label": "Whole-face close-up",
                "type": "bool",
                "default": False,
                "description": (
                    "Check faces for malformed eyes, teeth and chins on a close-up "
                    "of the whole face at higher resolution. More accurate, but "
                    "tagging takes longer. Off uses a smaller fixed window that "
                    "can cut off part of a large face."
                ),
            },
        ]

    def default_params(self) -> dict:
        """Return ``{name: default}`` from ``parameter_schema``."""
        return {f["name"]: f["default"] for f in self.parameter_schema()}

    def needs_download(self, parameters=None) -> bool:
        """Return ``True`` if model files are absent or stale."""
        return self.service.needs_download()

    def download(self, parameters=None, progress_callback=None) -> None:
        """Download the PixlStash tagger model from HuggingFace."""
        self.service.download()

    def init(self, parameters: dict) -> None:
        """Load the model checkpoint (idempotent)."""
        self.service.init()

    def unload(self) -> None:
        """Release the model from memory."""
        self.service.unload()

    def is_loaded(self) -> bool:
        """Return ``True`` if the model is ready for inference."""
        if self._service is None:
            return False
        return self._service.is_loaded()

    def list_downloaded_artifacts(self) -> list:
        """Return empty list - PixlStash tagger has a single non-deletable artifact."""
        return []

    def estimated_vram_mb(self, image_count: int, parameters=None) -> int:
        """Return 0 - VRAM is modest and managed by the service internally."""
        return 0

    def effective_batch_size(self, parameters=None) -> int:
        """Return the effective inference batch size."""
        if self._service is None:
            return 1
        return max(1, int(self._service._batch_size_fn()))

    def tag_images(
        self,
        image_paths: list,
        parameters: dict,
        preloaded: dict | None = None,
        stop_event=None,
        out_raw_scores: dict | None = None,
    ) -> dict:
        """Run the PixlStash tagger and return ``{path: [TagResult, ...]}``

        Calls :meth:`PixlStashTaggerService.tag_and_score_items` so that raw
        per-label confidence scores are collected in the same GPU pass.
        Confidence scores are included in each :class:`~pixlstash.tagger_plugins.base.TagResult`.

        Args:
            image_paths: Ordered list of absolute image/video paths.
            parameters: Plugin parameters (uses ``threshold_offset``).
            preloaded: Optional ``{path: PIL.Image}`` map.
            stop_event: Optional :class:`threading.Event` to interrupt.
            out_raw_scores: When provided, raw ``{path: {label: float}}``
                confidence scores are written here.

        Returns:
            ``{path: [TagResult, ...]}`` for each processed image.
        """
        from PIL import Image as PILImage
        from pixlstash.utils.image_processing.video_utils import VideoUtils

        threshold_offset = float(
            parameters.get("threshold_offset", PIXLSTASH_TAGGER_LABEL_THRESHOLD_BIAS)
        )
        preloaded_map = preloaded or {}

        _VIDEO_EXTS = frozenset(
            {".mp4", ".avi", ".mov", ".mkv", ".webm", ".flv", ".wmv"}
        )
        items = []
        for path in image_paths:
            path_str = str(path)
            ext = os.path.splitext(path_str)[1].lower()
            img = preloaded_map.get(path_str)
            if img is None:
                if ext in _VIDEO_EXTS or VideoUtils.is_animated_gif(path_str):
                    frames = VideoUtils.extract_representative_video_frames(
                        path_str, count=1
                    )
                    if not frames:
                        continue
                    img = frames[0].convert("RGB")
                else:
                    try:
                        img = opaque_rgb(exif_transposed(PILImage.open(path_str)))
                    except Exception as exc:
                        logger.warning(
                            "Could not load %s for tagging: %s", path_str, exc
                        )
                        continue
            items.append((path_str, img))

        if not items:
            return {}

        tags_by_path, scores_by_path = self.service.tag_and_score_items(
            items,
            stop_event=stop_event,
            threshold_offset=threshold_offset,
        )
        if out_raw_scores is not None:
            out_raw_scores.update(scores_by_path)

        # Build TagResult list, including confidence for labels that have scores.
        result = {}
        for path_str, tags in tags_by_path.items():
            scores = scores_by_path.get(path_str, {})
            result[path_str] = [
                TagResult(tag=t, confidence=scores.get(t)) for t in tags
            ]
        return result
