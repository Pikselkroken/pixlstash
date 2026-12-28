"""Custom (anomaly) tagger service for PixlStash.

Wraps the PixlStash anomaly tagger, a DINOv3 ViT-B/16 with a linear head that
gives quality and content tags beyond what WD14 covers. It runs on ONNX
Runtime as a graph built from the checkpoint's own weights
(``pixlstash.inference.graphs.dinov3``).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import threading
from io import BytesIO
from typing import TYPE_CHECKING, Callable

import cv2
import numpy as np
from PIL import Image

if TYPE_CHECKING:  # annotations only - see the function-local import note below
    from pixlstash.inference.graphs.dinov3 import Dinov3Tagger

from pixlstash.inference.vram_budget import ORT_ARENA_SHARE, VramBudget
from pixlstash.tagger_plugins.base import TagResult, TaggerPlugin
from pixlstash.utils.accelerator import (
    ShapeCompileError,
    coreml_cache_dir,
    is_accelerated,
    onnx_execution_providers,
    onnx_run_failures,
    runs_on_cpu,
)
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.service.caption_utils import naturalize_tags, sanitise_tag
from pixlstash.utils.vram_utils import empty_device_cache, is_vram_oom

# ML imports (onnx, onnxruntime, safetensors and the graph module that needs
# them) are deliberately FUNCTION-LOCAL throughout this module. This module
# sits on the API server's import path, so importing them at module scope
# would make server startup and every test pay for them before doing any work.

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
        cpu_int8: On the CPU, run the int8 graph: a quarter of the weights'
            memory, and 1.3 times faster on a CPU with VNNI instructions, at
            the cost of a few tags near their thresholds changing. See
            ``build_int8_tagger``.
    """

    def __init__(
        self,
        device: str,
        model_dir: str,
        batch_size_fn: Callable[[], int],
        cpu_int8: bool = True,
    ) -> None:
        self._device = device
        self._cpu_int8 = cpu_int8
        # What ``unload`` puts back: an out-of-memory error moves ``_device``
        # to the CPU, and the next load would otherwise stay there. A graph
        # the provider refused (``ShapeCompileError``) sets it to the CPU too:
        # the next load would be refused the same way, after the same compile.
        self._configured_device = device
        self._model_path = os.path.join(model_dir, PIXLSTASH_TAGGER_FILENAME)
        self._meta_path = os.path.join(model_dir, PIXLSTASH_TAGGER_META_FILENAME)
        self._rev_path = os.path.join(model_dir, PIXLSTASH_TAGGER_REV_FILENAME)
        self._config_path = os.path.join(model_dir, PIXLSTASH_TAGGER_CONFIG_FILENAME)
        self._image_size_full = PIXLSTASH_TAGGER_IMAGE_SIZE_FULL
        self._image_size_quality_crop = PIXLSTASH_TAGGER_IMAGE_SIZE_QUALITY_CROP
        self._batch_size_fn = batch_size_fn
        # Model state - populated by init()
        self._model: Dinov3Tagger | None = None
        self._arch: str | None = None
        self._labels: list | None = None
        self._label_to_idx: dict | None = None
        self._label_thresholds: dict[str, float] = {}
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
        return self._model is not None and self._labels is not None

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
        if not os.path.exists(self._model_path):
            raise FileNotFoundError(
                f"PixlStash tagger checkpoint not found: {self._model_path}"
            )
        if not os.path.exists(self._meta_path):
            raise FileNotFoundError(
                f"PixlStash tagger metadata not found: {self._meta_path}"
            )
        with open(self._meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        labels = meta.get("labels")
        arch = meta.get("arch", "convnext_base")
        if not labels:
            raise ValueError("PixlStash tagger metadata missing labels list.")
        if arch != PIXLSTASH_TAGGER_DINOV3_ARCH:
            # The ConvNeXt taggers predate the pinned revision, which the
            # downloader replaces them with. Nothing else can run them.
            raise ValueError(
                f"Unsupported PixlStash tagger arch {arch!r} in {self._meta_path}; "
                "download the tagger again."
            )
        if not os.path.exists(self._config_path):
            raise FileNotFoundError(
                f"PixlStash tagger DINOv3 config not found: {self._config_path}"
            )
        try:
            model = self._build_model(self._device)
        except ShapeCompileError as exc:
            if not is_accelerated(self._device):
                raise
            # The tagger stays on: the CPU runs it, slower. Logged with the
            # provider's own message, which names what it refused.
            logger.warning(
                "PixlStash tagger could not be built for %s; running it on the "
                "CPU instead: %s",
                self._device,
                exc,
            )
            self._device = self._configured_device = "cpu"
            model = self._build_model("cpu")
        if model.num_labels != len(labels):
            raise ValueError(
                f"PixlStash tagger checkpoint has {model.num_labels} outputs but "
                f"its metadata lists {len(labels)} labels."
            )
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
        self._arch = arch
        self._model = model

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
        """Rebuild the session on the CPU, freeing GPU memory.

        Holds the load lock for the same reason :meth:`init` does: an
        ``unload`` landing halfway through would leave a half-built model.

        Returns:
            True on success, False if the CPU session could not be built.
        """
        logger.warning("PixlStash tagger GPU inference failed; reloading on CPU...")
        with self._load_lock:
            previous_device = self._device
            # Drop the GPU session first, so its memory is free for whatever
            # runs next even while the CPU session is being built.
            self._model = None
            self._device = "cpu"
            empty_device_cache(previous_device)
            try:
                self._model = self._build_model("cpu")
            except Exception as cpu_error:
                logger.error(
                    "Failed to reload PixlStash tagger on CPU from %s: %s",
                    previous_device,
                    cpu_error,
                    exc_info=True,
                )
                self._unload_locked()
                return False
            logger.debug("PixlStash tagger reloaded on CPU from %s", previous_device)
            return True

    def unload(self) -> None:
        """Release model memory.

        Waits for an in-flight load rather than dropping the model underneath
        it, which would free device memory the loader is still writing into.
        """
        with self._load_lock:
            self._unload_locked()

    def _unload_locked(self) -> None:
        """Drop the model and its labels. The caller must hold ``_load_lock``."""
        self._model = None
        self._arch = None
        self._labels = None
        self._label_to_idx = None
        # The next load tries the configured device again; see __init__.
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
        if not items:
            return {}
        if self._model is None or self._labels is None:
            logger.warning("PixlStash tagger model is None; skipping tag_items.")
            return {}

        tag_threshold = self._tag_threshold(threshold)
        logger.debug(
            "Performing custom tagging (%s) on %d items...",
            pass_name,
            len(items),
        )
        results = {}
        for batch_paths, probs in self._probability_batches(
            items, image_size, stop_event, "PixlStash tagger"
        ):
            for path, prob in zip(batch_paths, probs):
                results[path] = self._thresholded(prob, tag_threshold, threshold_offset)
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
        same batch, but runs the forward pass only once.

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
        if not items:
            return {}, {}
        if self._model is None or self._labels is None:
            logger.warning(
                "PixlStash tagger model is None; skipping tag_and_score_items."
            )
            return {}, {}

        tag_threshold = self._tag_threshold(threshold)
        logger.debug(
            "Performing custom tagging+scoring (%s) on %d items...",
            pass_name,
            len(items),
        )
        tags_results: dict = {}
        scores_results: dict = {}
        for batch_paths, probs in self._probability_batches(
            items, image_size, stop_event, "PixlStash tagger"
        ):
            for path, prob in zip(batch_paths, probs):
                tags_results[path] = self._thresholded(
                    prob, tag_threshold, threshold_offset
                )
                scores_results[path] = self._scores(prob, min_confidence)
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
        if not items:
            return {}
        if self._model is None or self._labels is None:
            return {}
        results: dict[str, dict[str, float]] = {}
        for batch_paths, probs in self._probability_batches(
            items, image_size, stop_event, "Custom scorer"
        ):
            for path, prob in zip(batch_paths, probs):
                results[path] = self._scores(prob, min_confidence)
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

        Runs a single Grad-CAM pass on the final layer norm's patch tokens for
        the given label and derives an APPROXIMATE bounding box plus a
        colourised heatmap overlay. Intended as a "zoom to the anomaly" UI hint,
        not precise detection. When the activation is too spread out (a global
        or surface defect), the result is flagged diffuse with no box or
        heatmap.

        The gradient is worked out in closed form from the head's weights (see
        ``pixlstash.inference.graphs.dinov3``), so this is one forward pass on
        the shared session and changes nothing on it.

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

        cam = self._compute_gradcam(pil_image.convert("RGB"), label_idx)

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

    def _build_model(self, device: str) -> Dinov3Tagger:
        """Load the checkpoint into a session for *device*.

        Where the provider needs a session per picture size (CoreML), the
        full-picture size is built here, so a provider that refuses the graph
        fails the load and not the first batch.

        Raises:
            ShapeCompileError: The provider could not build the graph.
        """
        # Local import: see the note at the top of this module.
        from pixlstash.inference.graphs.dinov3 import Dinov3Tagger

        providers = self._providers(device)
        model = Dinov3Tagger.from_files(
            self._model_path,
            self._config_path,
            providers,
            int8=self._cpu_int8 and runs_on_cpu(providers),
        )
        model.prepare(self._image_size_full, self._image_size_full)
        if is_accelerated(device) and model.providers[0] == "CPUExecutionProvider":
            logger.warning(
                "PixlStash tagger asked for %s but ONNX Runtime gave it only the "
                "CPU (providers %s).",
                device,
                providers,
            )
        return model

    def _providers(self, device: str) -> list:
        """The provider list for *device*, with the VRAM budget's CUDA options."""
        # Local import: see the note at the top of this module.
        import onnxruntime as ort

        return onnx_execution_providers(
            device,
            ort.get_available_providers(),
            cuda_options=VramBudget(device).ort_cuda_provider_options(
                ORT_ARENA_SHARE["pixlstash_tagger"]
            ),
            coreml_cache=self._coreml_cache() if is_accelerated(device) else None,
        )

    def _coreml_cache(self) -> str | None:
        """Directory CoreML compiles the tagger into, or ``None`` if it cannot
        be made. Without it the tagger is recompiled on every start-up."""
        cache_dir = coreml_cache_dir()
        try:
            os.makedirs(cache_dir, exist_ok=True)
            return cache_dir
        except OSError as exc:
            logger.warning(
                "Could not create the CoreML model cache at %s (%s); the "
                "PixlStash tagger will be recompiled on every start-up.",
                cache_dir,
                exc,
            )
            return None

    def _tag_threshold(self, threshold) -> float:
        """The base threshold for labels that have none of their own."""
        if threshold is not None and float(threshold) > 0:
            return float(threshold)
        return PIXLSTASH_TAGGER_DEFAULT_THRESHOLD

    def _thresholded(
        self, prob: np.ndarray, tag_threshold: float, threshold_offset: float
    ) -> list[str]:
        """The labels at or above their threshold, most confident first."""
        tag_probs = []
        for label, p in zip(self._labels, prob):
            base = self._label_thresholds.get(label, tag_threshold)
            if p >= max(0.01, base + threshold_offset):
                tag_probs.append((label, float(p)))
        tag_probs.sort(key=lambda x: x[1], reverse=True)
        return [tag for tag, _ in tag_probs]

    def _scores(self, prob: np.ndarray, min_confidence: float) -> dict[str, float]:
        """``{natural label: confidence}`` for labels at or above the floor."""
        scores: dict[str, float] = {}
        for label, p in zip(self._labels, prob):
            p_f = float(p)
            if p_f >= min_confidence:
                natural = sanitise_tag(label)
                if natural:
                    scores[natural] = p_f
        return scores

    def _probability_batches(self, items, image_size, stop_event, name: str):
        """Yield ``(keys, probabilities)`` for each batch of *items*.

        A picture that cannot be read is logged and left out. When the GPU
        fails a run, or CoreML cannot build a size, the session is rebuilt on
        the CPU and the batch run again there; any other failure ends the run.

        Args:
            items: ``(key, PIL.Image)`` pairs.
            image_size: The square input size, or ``None`` for the full size.
            stop_event: Optional threading.Event to interrupt.
            name: What to call the run in log lines.
        """
        # Local import: see the note at the top of this module.
        from pixlstash.inference.graphs.dinov3 import pixel_values

        size = image_size or self._image_size_full
        batch_size = max(1, int(self._batch_size_fn()))
        for batch_start in range(0, len(items), batch_size):
            if stop_event is not None and stop_event.is_set():
                logger.info("Tagging interrupted by stop event.")
                return
            keys = []
            rows = []
            for key, image in items[batch_start : batch_start + batch_size]:
                try:
                    rows.append(pixel_values([image], (size, size))[0])
                    keys.append(key)
                except Exception as exc:
                    logger.error("%s failed to preprocess %s: %s", name, key, exc)
            if not rows:
                continue
            values = np.stack(rows)
            device = self._device
            try:
                logits = self._run(values, batch_size)
            except Exception as exc:
                moves = is_vram_oom(exc) or isinstance(
                    exc, (ShapeCompileError, *onnx_run_failures())
                )
                if not (moves and is_accelerated(device)):
                    logger.error("%s inference failed: %s", name, exc)
                    return
                logger.warning(
                    "%s failed on %s; falling back to the CPU for this run: %s",
                    name,
                    device,
                    exc,
                )
                if isinstance(exc, ShapeCompileError):
                    # See ``_configured_device`` in __init__.
                    self._configured_device = "cpu"
                if not self.reload_on_cpu():
                    logger.error("%s CPU fallback failed.", name)
                    return
                logger.warning("%s is now running on the CPU.", name)
                try:
                    logits = self._run(values, batch_size)
                except Exception as cpu_exc:
                    logger.error("%s inference failed on the CPU: %s", name, cpu_exc)
                    return
            yield keys, 1.0 / (1.0 + np.exp(-logits.astype(np.float64)))

    def _run(self, values: np.ndarray, batch_size: int) -> np.ndarray:
        """The logits for one batch, padded for a provider that compiles per
        shape so it sees one shape per picture size."""
        model = self._model
        if model is None:
            raise RuntimeError("PixlStash tagger model is not loaded")
        pad_to = batch_size if model.compiles_per_shape else None
        return model.logits(values, pad_to=pad_to)

    def _compute_gradcam(self, rgb_image: Image.Image, label_idx: int) -> np.ndarray:
        """Return a normalised ``[0, 1]`` Grad-CAM heatmap for ``label_idx``.

        One forward pass at the full image size gives the final layer norm's
        patch tokens; the map is worked out from them and the head's weights,
        then resized to the input size as the PyTorch version did
        (``F.interpolate``, bilinear, without aligned corners).
        """
        # Local import: see the note at the top of this module.
        from pixlstash.inference.graphs.dinov3 import pixel_values

        model = self._model
        if model is None:
            raise RuntimeError("PixlStash tagger model is not loaded")
        size = self._image_size_full
        cam = model.cam(pixel_values([rgb_image], (size, size)), label_idx)
        cam = cv2.resize(
            cam.astype(np.float32), (size, size), interpolation=cv2.INTER_LINEAR
        )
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
                        img = exif_transposed(PILImage.open(path_str)).convert("RGB")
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
