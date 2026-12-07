#################################################################
# Adapted from Kohya_ss https://github.com/kohya-ss/sd-scripts/ #
# Under the Apache 2.0 License                                  #
# https://github.com/kohya-ss/sd-scripts/blob/main/LICENSE.md   #
#################################################################
"""WD14 ONNX tagger plugin (SmilingWolf's WD v3 taggers)."""

import csv
import os
import threading

import numpy as np
import onnxruntime as ort
import torch
from tqdm import tqdm

from pixlstash.inference.vram_budget import ORT_ARENA_SHARE, VramBudget
from pixlstash.pixl_logging import get_logger
from pixlstash.tagger_plugins.base import TagResult, TaggerPlugin
from pixlstash.utils.accelerator import (
    CUDA,
    coreml_cache_dir,
    is_accelerated,
    normalise_device,
    onnx_execution_providers,
)
from pixlstash.utils.service.caption_utils import naturalize_tags, sanitise_tag

logger = get_logger(__name__)

WD14_HF_REPO = "SmilingWolf/wd-convnext-tagger-v3"

# Selectable WD v3 checkpoints. All of them read the same tag list and take the
# 448 x 448 input `image_loading_dataset_prepper.IMAGE_SIZE` prepares, so only
# the files differ; each downloads into its own folder. All but the default
# pin a revision, so the files they fetch cannot change unnoticed.
WD14_MODEL_VARIANTS: dict[str, dict] = {
    "convnext": {
        "repo": WD14_HF_REPO,
        "revision": None,
        "label": "ConvNeXt (default, ~400 MB)",
    },
    "vit": {
        "repo": "SmilingWolf/wd-vit-tagger-v3",
        "revision": "7f6b584d0bd3f55c4531f14ba3d4761b2bccdc0f",
        "label": "ViT (~380 MB)",
    },
    "swinv2": {
        "repo": "SmilingWolf/wd-swinv2-tagger-v3",
        "revision": "627aef95638667ddcaa3ac8ae625e88ea5b02f51",
        "label": "SwinV2 (~470 MB)",
    },
    "vit-large": {
        "repo": "SmilingWolf/wd-vit-large-tagger-v3",
        "revision": "ae469aa2e4706a3af08d3673cf73a11d1add314c",
        "label": "ViT-Large (~1.3 GB, needs more VRAM)",
    },
    "eva02-large": {
        "repo": "SmilingWolf/wd-eva02-large-tagger-v3",
        "revision": "b25b82a03f7282e41aa2f257a52c7583b710bd1c",
        "label": "EVA02-Large (~1.3 GB, needs more VRAM)",
    },
}
DEFAULT_WD14_VARIANT = "convnext"
WD14_CSV_FILE = "selected_tags.csv"
WD14_GENERAL_THRESHOLD = 0.85
WD14_UNDESIRED_TAGS = "solo, general, male_focus, meme, sensitive"
WD14_CAPTION_SEPARATOR = ", "
WD14_DATALOADER_TIMEOUT = 30


class WD14Service:
    """WD14 ONNX tagger (one of :data:`WD14_MODEL_VARIANTS`).

    Manages ONNX session lifecycle, tag CSV parsing, model downloading,
    and batched image inference.  Designed as a stateful service object
    owned by ``InferenceEngine``.

    Args:
        device: Inference device string (``"cuda"`` or ``"cpu"``).
        model_dir: Base directory under which each checkpoint gets a
            subdirectory named after its repo, holding ``model.onnx`` and
            ``selected_tags.csv``.
        batch_size_fn: Zero-argument callable returning the effective batch
            size to use for inference (should include any VRAM caps).
        silent: When ``True`` suppress tqdm progress bars.
    """

    def __init__(
        self,
        device: str,
        model_dir: str,
        batch_size_fn,
        silent: bool = True,
        vram_budget: VramBudget | None = None,
    ):
        self._device = device
        # The engine's budget, so a session built after a settings change
        # reads the new ceiling; a service built without one gets the arena
        # strategies and no limit.
        self._vram_budget = vram_budget or VramBudget(device)
        self._model_dir = model_dir
        # The checkpoint the next init() loads, and the one the session holds.
        self._model_variant = DEFAULT_WD14_VARIANT
        self._loaded_variant: str | None = None
        self._model_location = self._variant_location(DEFAULT_WD14_VARIANT)
        self._batch_size_fn = batch_size_fn
        self._silent = silent
        self._threshold = WD14_GENERAL_THRESHOLD

        self._ort_sess = None
        self._input_name: str | None = None
        self._onnx_batch_capacity: int = 1
        self._rating_tags: list | None = None
        self._general_tags: list | None = None
        # Serialises session construction against destruction. ``unload`` drops
        # the last reference to an ONNX Runtime session, which owns native
        # threads and device memory; doing that while ``_init_onnx_session`` is
        # still building one is the crash reproduced in
        # test_model_unload_race.py. ``aggressive_unload`` runs from the idle
        # sweep and from shutdown and cannot see an in-flight load.
        self._load_lock = threading.RLock()

    # ------------------------------------------------------------------ #
    # Public API                                                           #
    # ------------------------------------------------------------------ #

    def is_loaded(self) -> bool:
        """Return ``True`` if the ONNX session and tag list are ready."""
        return self._ort_sess is not None and self._general_tags is not None

    def needs_download(self) -> bool:
        """Return ``True`` if the selected checkpoint's ONNX model or tag CSV is missing."""
        return self._variant_missing(self._model_variant)

    def download(self, force_download: bool = False) -> None:
        """Download the selected checkpoint's ONNX model and tag CSV."""
        self._download_variant(self._model_variant, force_download)

    @property
    def model_variant(self) -> str:
        """Return the selected checkpoint key (see WD14_MODEL_VARIANTS)."""
        return self._model_variant

    def set_model_variant(self, variant: str | None) -> None:
        """Select the checkpoint the next :meth:`init` loads.

        A run already in flight finishes on the session it started with:
        :meth:`init` drops that session and loads this checkpoint. An unknown
        key is logged and ignored.

        Args:
            variant: A key of :data:`WD14_MODEL_VARIANTS`; empty selects the
                default.
        """
        key = str(variant or "").strip() or DEFAULT_WD14_VARIANT
        if key not in WD14_MODEL_VARIANTS:
            logger.warning(
                "Unknown WD14 model variant %r; keeping %r. Known variants: %s",
                variant,
                self._model_variant,
                sorted(WD14_MODEL_VARIANTS),
            )
            return
        if key != self._model_variant:
            logger.info(
                "WD14 model variant set to %r (was %r).", key, self._model_variant
            )
            self._model_variant = key

    def init(self) -> None:
        """Load the selected checkpoint's ONNX session and tag list (idempotent).

        Downloads the checkpoint first when its files are missing, and drops a
        session built from another checkpoint.
        """
        # Read once: the settings route can select another checkpoint while
        # this runs, and the files below must all be one model's.
        variant = self._model_variant
        # Outside the lock, which unload() takes from the idle sweep and at
        # shutdown: neither should wait for a model download.
        if self._variant_missing(variant):
            self._download_variant(variant, force_download=False)
        with self._load_lock:
            if self.is_loaded():
                if variant == self._loaded_variant:
                    return
                self.unload()
            self._model_location = self._variant_location(variant)
            self._init_onnx_session()
            if self._rating_tags is None or self._general_tags is None:
                self._load_tags()
            self._loaded_variant = variant

    def unload(self) -> None:
        """Release the ONNX session and tag list.

        Waits for an in-flight :meth:`init`: dropping the last reference to an
        ONNX Runtime session tears down its native threads, and doing that while
        one is still being constructed crashes the process.
        """
        with self._load_lock:
            if self._ort_sess is not None:
                del self._ort_sess
                self._ort_sess = None
                logger.debug("WD14Service: ONNX session unloaded.")
            self._input_name = None
            self._onnx_batch_capacity = 1
            self._rating_tags = None
            self._general_tags = None

    def batch_capacity(self) -> int:
        """Return the ONNX model's batch dimension (1 when not yet loaded)."""
        return self._onnx_batch_capacity

    def set_threshold(self, threshold: float) -> None:
        """Update the general tag confidence threshold."""
        self._threshold = float(threshold)

    def tag_images(
        self,
        image_paths,
        stop_event=None,
        preloaded_map: dict | None = None,
    ) -> dict:
        """Run WD14 inference and return ``{path: [tag, …]}``.

        Args:
            image_paths: Ordered list of image file paths to tag.
            stop_event: Optional :class:`threading.Event`; inference stops
                when it is set.
            preloaded_map: Optional ``{str_path: preprocessed_array}``
                mapping for images already pre-processed by
                :meth:`ImageLoadingDatasetPrepper._preprocess_image`.
                These bypass the DataLoader.

        Returns:
            Dict mapping each path to its list of tags.
        """
        preloaded_map = preloaded_map or {}
        undesired_tags = {
            t.strip()
            for t in WD14_UNDESIRED_TAGS.split(WD14_CAPTION_SEPARATOR.strip())
            if t.strip()
        }
        logger.debug("WD14: removing tags: %s", ", ".join(sorted(undesired_tags)))

        remaining_paths = [p for p in image_paths if str(p) not in preloaded_map]
        inference_batch_size = max(1, int(self._batch_size_fn()))

        logger.debug(
            "[TAG_PRELOAD] total=%s preloaded_hits=%s dataloader_misses=%s",
            len(image_paths),
            len(image_paths) - len(remaining_paths),
            len(remaining_paths),
        )
        logger.debug(
            "[TAG_BATCH] inference_batch_size=%s onnx_batch_capacity=%s",
            inference_batch_size,
            self._onnx_batch_capacity,
        )

        # Worker count is derived from the work, not from the platform. This
        # used to be an unconditional `worker_count = 0` on Darwin with no
        # stated reason, which on the one platform whose GPU was about to be
        # enabled meant every image was decoded on the calling thread. It also
        # duplicated a fallback that already exists: `_run_dataloader` passes a
        # timeout whenever workers are in play, so a stalled worker surfaces as
        # a RuntimeError and is retried at num_workers=0 rather than hanging.
        worker_count = min(
            inference_batch_size,
            os.cpu_count() // 2 or 1,
            max(1, len(remaining_paths)),
        )

        all_results: dict = {}

        # Run inference on pre-loaded (already pre-processed) images.
        self._run_preloaded(
            image_paths,
            preloaded_map,
            inference_batch_size,
            undesired_tags,
            all_results,
        )

        # Run DataLoader-based inference on remaining paths.
        b_imgs, failed = self._run_dataloader(
            remaining_paths,
            stop_event,
            inference_batch_size,
            worker_count,
            undesired_tags,
            all_results,
        )
        if failed:
            logger.warning(
                "Tagging failed due to dataloader issues; no tags will be returned."
            )
            return {}

        # Flush any remaining images in the accumulation buffer.
        if b_imgs and not (stop_event is not None and stop_event.is_set()):
            b_imgs = [(str(p), img) for p, img in b_imgs]
            batch_result = self._run_batch(b_imgs, undesired_tags)
            if batch_result is None:
                logger.warning("Tagging failed for batch: %s", [p for p, _ in b_imgs])
            else:
                for k, tags in batch_result.items():
                    tags = [sanitise_tag(t) for t in tags]
                    tags = [t for t in tags if t]
                    batch_result[k] = tags
                all_results.update(batch_result)

        logger.debug("Completed WD14 tagging for %s images.", len(all_results))
        return all_results

    # ------------------------------------------------------------------ #
    # Private helpers                                                      #
    # ------------------------------------------------------------------ #

    def _variant_location(self, variant: str) -> str:
        repo = WD14_MODEL_VARIANTS[variant]["repo"]
        return os.path.join(self._model_dir, repo.replace("/", "_"))

    def _variant_missing(self, variant: str) -> bool:
        location = self._variant_location(variant)
        return not (
            os.path.exists(os.path.join(location, "model.onnx"))
            and os.path.exists(os.path.join(location, WD14_CSV_FILE))
        )

    def _download_variant(self, variant: str, force_download: bool) -> None:
        from huggingface_hub import hf_hub_download

        spec = WD14_MODEL_VARIANTS[variant]
        location = self._variant_location(variant)
        os.makedirs(location, exist_ok=True)
        logger.info("Downloading WD14 model %s to %s", spec["repo"], location)
        for filename in ("model.onnx", WD14_CSV_FILE):
            hf_hub_download(
                repo_id=spec["repo"],
                filename=filename,
                revision=spec["revision"],
                local_dir=location,
                force_download=force_download,
            )

    def _init_onnx_session(self) -> None:
        onnx_path = os.path.join(self._model_location, "model.onnx")
        logger.debug("Running WD14 tagger with ONNX")
        logger.debug("Loading ONNX model: %s", onnx_path)
        if not os.path.exists(onnx_path):
            raise FileNotFoundError(
                f"ONNX model not found: {onnx_path}. "
                "Re-download with force_download=True."
            )
        logger.debug("Initialising WD14 tagger with device: %s", self._device)
        # One ladder, in pixlstash.utils.accelerator, rather than a chain of
        # provider tests here: this one knew about OpenVINO, CUDA and ROCm and
        # so fell through to the CPU on a machine whose ONNX Runtime advertises
        # CoreML. The options are computed unconditionally because they are
        # cheap arithmetic, and ignored off CUDA.
        #
        # The share alone is a hard allocation failure below ~1.25 GB of
        # budget: it loads the model and cannot run a single image. So it is
        # floored by what this session's arena actually needs. The floor is the
        # measured need plus ~10 %, and the share only clears that at the 2 GB
        # default and again above ~24 GB - across 3-16 GB the share sits within
        # a few per cent of the true need (at 8 GB, 3276 MiB against 3160) and
        # the floor takes over to keep a margin. WD14 is therefore capped a
        # little above 40 % of budget in that range: a ceiling, not a
        # reservation, and an arena only grows to what a run asks for.
        cuda_options = self._vram_budget.ort_cuda_provider_options(
            ORT_ARENA_SHARE["wd14"],
            min_limit_mb=self._vram_budget.wd14_arena_limit_mb(),
        )
        providers = onnx_execution_providers(
            self._device,
            ort.get_available_providers(),
            cuda_options=cuda_options,
            coreml_cache=self._coreml_cache(),
        )
        logger.debug("WD14 execution providers: %s", providers)
        self._ort_sess = ort.InferenceSession(onnx_path, providers=providers)
        self._warn_if_the_session_fell_back_to_cpu()
        self._input_name = self._ort_sess.get_inputs()[0].name
        self._onnx_batch_capacity = self._resolve_batch_capacity()

    def _coreml_cache(self) -> str | None:
        """Directory CoreML compiles this model into, or ``None``.

        Without it ONNX Runtime recompiles the model on every process start and
        leaves the compiled bundle in a per-process temporary directory that
        nothing cleans up. Best-effort: a cache that cannot be created is worth
        a slower start, not a failed one, so the failure is logged and the
        session is built uncached.

        Returns:
            Absolute path, or ``None`` when the directory could not be made.
        """
        cache_dir = coreml_cache_dir()
        try:
            os.makedirs(cache_dir, exist_ok=True)
            return cache_dir
        except OSError as exc:
            logger.warning(
                "Could not create the CoreML model cache at %s (%s); the model "
                "will be recompiled on every start-up.",
                cache_dir,
                exc,
            )
            return None

    def _warn_if_the_session_fell_back_to_cpu(self) -> None:
        """Say so when the session did not get the accelerator it asked for.

        ``ort.get_available_providers()`` says what the onnxruntime build
        SUPPORTS, not what can load. A provider whose shared libraries are
        missing - the CUDA one needs ``libcublasLt`` - is still listed, still
        requested, and then silently dropped, so the old check passed while
        every tag ran on the CPU at a fraction of the speed with nothing said
        (#1206 item 3b, live on a development box). ``get_providers()`` is the
        session's own answer, so it is the only one worth asking.
        """
        if not is_accelerated(self._device) or self._ort_sess is None:
            return
        active = self._ort_sess.get_providers() or ["CPUExecutionProvider"]
        if active[0] != "CPUExecutionProvider":
            logger.debug("WD14 tagger session is running on %s", active[0])
            return
        if normalise_device(self._device) != CUDA:
            remedy = "pip install --upgrade onnxruntime"
        elif getattr(torch.version, "hip", None):
            # ROCm torch answers as "cuda"; the NVIDIA wheel is no use here.
            remedy = (
                "pip uninstall -y onnxruntime && pip install onnxruntime-migraphx "
                "(needs MIGraphX from your ROCm install)"
            )
        else:
            remedy = "pip uninstall -y onnxruntime && pip install onnxruntime-gpu"
        logger.warning(
            "WD14 tagger asked onnxruntime for device %s, but the session "
            "loaded with %s: tagging will run on the CPU at a fraction of the "
            "speed. The usual cause is an execution provider this build "
            "advertises whose libraries are not installed (the CUDA provider "
            "needs libcublasLt). Fix with: %s",
            self._device,
            active[0],
            remedy,
        )

    def _resolve_batch_capacity(self) -> int:
        if self._ort_sess is None:
            return 1
        try:
            input_meta = self._ort_sess.get_inputs()[0]
            input_shape = getattr(input_meta, "shape", None)
            if not input_shape:
                return 1
            batch_dim = input_shape[0]
            if isinstance(batch_dim, int):
                return max(1, int(batch_dim))
            if batch_dim is None or isinstance(batch_dim, str):
                # Dynamic batch dimension: return a large upper bound.
                # The effective inference batch size is always constrained
                # by batch_size_fn() which applies VRAM and concurrency caps.
                return 512
        except Exception as exc:
            logger.warning("Could not resolve ONNX batch capacity: %s", exc)
        return 1

    def _load_tags(self) -> None:
        csv_path = os.path.join(self._model_location, WD14_CSV_FILE)
        with open(csv_path, "r", encoding="utf-8") as f:
            reader = csv.reader(f)
            lines = list(reader)
        header, rows = lines[0], lines[1:]
        assert (
            header[0] == "tag_id" and header[1] == "name" and header[2] == "category"
        ), f"Unexpected CSV format: {header}"
        self._rating_tags = [row[1] for row in rows if row[2] == "9"]
        self._general_tags = [row[1] for row in rows if row[2] == "0"]

    def _run_batch(self, path_imgs: list, undesired_tags: set) -> dict | None:
        imgs = np.array([im for _, im in path_imgs])
        try:
            probs = self._ort_sess.run(None, {self._input_name: imgs})[0]
        except Exception as exc:
            logger.error("Error running ONNX model: %s", exc)
            logger.error("Images causing error: %s", [p for p, _ in path_imgs])
            return None
        probs = probs[: len(path_imgs)]
        result = {}
        for (image_path, _), prob in zip(path_imgs, probs):
            tag_probs = [
                (self._general_tags[i], p)
                for i, p in enumerate(prob[4 : 4 + len(self._general_tags)])
                if p >= self._threshold and self._general_tags[i] not in undesired_tags
            ]
            combined_tags = [
                tag for tag, _ in sorted(tag_probs, key=lambda x: x[1], reverse=True)
            ]
            result[image_path] = combined_tags
            logger.debug("%s:", image_path)
            logger.debug("\tTags: %s", combined_tags)
        return result

    @staticmethod
    def _collate_fn_remove_corrupted(batch: list) -> list:
        return [x for x in batch if x is not None]

    @staticmethod
    def _flatten_data_entry(data_entry) -> list:
        flat_data = []
        for item in data_entry:
            if isinstance(item, list):
                flat_data.extend(item)
            else:
                flat_data.append(item)
        return flat_data

    def _run_preloaded(
        self,
        image_paths,
        preloaded_map: dict,
        inference_batch_size: int,
        undesired_tags: set,
        out_results: dict,
    ) -> None:
        from pixlstash.image_loading_dataset_prepper import ImageLoadingDatasetPrepper

        if not preloaded_map:
            return
        wd14_batch = []
        for path in image_paths:
            loaded_img = preloaded_map.get(str(path))
            if loaded_img is None:
                continue
            try:
                prepared = ImageLoadingDatasetPrepper.preprocess_image(loaded_img)
            except Exception as exc:
                logger.error("Could not preprocess preloaded image %s: %s", path, exc)
                continue
            wd14_batch.append((str(path), prepared))
            if len(wd14_batch) >= inference_batch_size:
                batch_result = self._run_batch(wd14_batch, undesired_tags)
                if batch_result is not None:
                    out_results.update(naturalize_tags(batch_result))
                wd14_batch.clear()
        if wd14_batch:
            batch_result = self._run_batch(wd14_batch, undesired_tags)
            if batch_result is not None:
                out_results.update(naturalize_tags(batch_result))

    def _run_tagging_loop(
        self,
        data_loader,
        stop_event,
        inference_batch_size: int,
        undesired_tags: set,
    ):
        b_imgs: list = []
        results: dict = {}
        failed = False
        for data_entry in tqdm(data_loader, smoothing=0.0, disable=self._silent):
            if stop_event is not None and stop_event.is_set():
                logger.info("Tagging interrupted by stop event.")
                break
            if failed:
                break
            for data in self._flatten_data_entry(data_entry):
                if stop_event is not None and stop_event.is_set():
                    logger.info("Tagging interrupted by stop event.")
                    failed = True
                    break
                if data is None:
                    continue
                image, image_path = data
                b_imgs.append((image_path, image))
                if len(b_imgs) >= inference_batch_size:
                    b_imgs = [(str(p), img) for p, img in b_imgs]
                    batch_result = self._run_batch(b_imgs, undesired_tags)
                    if batch_result is None:
                        logger.error(
                            "Tagging failed for batch: %s", [p for p, _ in b_imgs]
                        )
                        failed = True
                        break
                    results.update(naturalize_tags(batch_result))
                    b_imgs.clear()
        return failed, b_imgs, results

    def _run_dataloader(
        self,
        remaining_paths,
        stop_event,
        inference_batch_size: int,
        worker_count: int,
        undesired_tags: set,
        out_results: dict,
    ):
        from pixlstash.image_loading_dataset_prepper import ImageLoadingDatasetPrepper

        if not remaining_paths:
            return [], False

        logger.debug(
            "Starting tagger dataloader with worker count: %s and dataset size: %s",
            worker_count,
            len(remaining_paths),
        )

        def make_loader(workers, timeout):
            dataset = ImageLoadingDatasetPrepper(remaining_paths)
            return torch.utils.data.DataLoader(
                dataset,
                batch_size=inference_batch_size,
                shuffle=False,
                num_workers=workers,
                collate_fn=self._collate_fn_remove_corrupted,
                drop_last=False,
                timeout=timeout,
            )

        try:
            loader = make_loader(
                worker_count, WD14_DATALOADER_TIMEOUT if worker_count > 0 else 0
            )
            failed, b_imgs, dataloader_results = self._run_tagging_loop(
                loader, stop_event, inference_batch_size, undesired_tags
            )
            out_results.update(dataloader_results)
            return b_imgs, failed
        except RuntimeError as exc:
            logger.warning("Tagging dataloader stalled: %s", exc)
            if worker_count > 0 and (stop_event is None or not stop_event.is_set()):
                logger.warning(
                    "Retrying tagger dataloader with num_workers=0 for %s items",
                    len(remaining_paths),
                )
                loader = make_loader(0, 0)
                failed, b_imgs, dataloader_results = self._run_tagging_loop(
                    loader, stop_event, inference_batch_size, undesired_tags
                )
                out_results.update(dataloader_results)
                return b_imgs, failed
            return [], True


class WD14Plugin(TaggerPlugin):
    """TaggerPlugin wrapper around :class:`WD14Service`.

    Attributes:
        name: Plugin identifier used in ``tagger_settings``.
        display_name: Human-readable label shown in the UI.
        description: Short description.
        author, license, models: Header fields, see :class:`TaggerPlugin`.
        supports_tags: WD14 produces tags.
        supports_descriptions: WD14 does not produce captions.
        requires_download: Model must be downloaded on first use.
    """

    name: str = "wd14"
    display_name: str = "WD14 Tagger"
    description: str = "WD14 ONNX tagger (SmilingWolf's WD v3 taggers) - broad anime/illustration tag coverage."
    author: str = "Gaute Lindkvist <lindkvis@gmail.com>"
    # Dual: this file adapts Kohya_ss (see the Apache-2.0 attribution at the
    # top of the module) into the GPL-3.0 backend, and Apache-2.0 §4
    # attribution survives that. A header claiming GPL alone would drop
    # Kohya_ss out of any attribution report built from it.
    license: str = "GPL-3.0-only AND Apache-2.0"
    # The repos of WD14_MODEL_VARIANTS, written out: the header is read with
    # `ast`, so a computed list would read as absent.
    models: list[dict[str, str]] = [
        {"name": "SmilingWolf/wd-convnext-tagger-v3", "license": "Apache-2.0"},
        {"name": "SmilingWolf/wd-vit-tagger-v3", "license": "Apache-2.0"},
        {"name": "SmilingWolf/wd-swinv2-tagger-v3", "license": "Apache-2.0"},
        {"name": "SmilingWolf/wd-vit-large-tagger-v3", "license": "Apache-2.0"},
        {"name": "SmilingWolf/wd-eva02-large-tagger-v3", "license": "Apache-2.0"},
    ]
    supports_tags: bool = True
    supports_descriptions: bool = False
    requires_download: bool = True
    default_enabled: bool = False

    def __init__(self) -> None:
        self._service: "WD14Service | None" = None  # noqa: F821

    # ------------------------------------------------------------------
    # Infrastructure binding
    # ------------------------------------------------------------------

    def setup(
        self,
        device: str,
        model_dir: str,
        batch_size_fn,
        silent: bool = True,
    ) -> None:
        """Create the underlying :class:`WD14Service` with runtime infrastructure.

        Must be called before any other method.

        Args:
            device: Inference device string (``"cuda"`` or ``"cpu"``).
            model_dir: Root directory for downloaded model files.
            batch_size_fn: Zero-argument callable returning the effective
                inference batch size.
            silent: When ``True`` suppress tqdm progress bars.
        """
        self._service = WD14Service(
            device=device,
            model_dir=model_dir,
            batch_size_fn=batch_size_fn,
            silent=silent,
        )

    @property
    def service(self) -> WD14Service:
        """Return the underlying :class:`WD14Service` (raises if not set up)."""
        if self._service is None:
            raise RuntimeError("WD14Plugin.setup() has not been called")
        return self._service

    def bind_service(self, service: WD14Service) -> None:
        """Bind an existing :class:`WD14Service` instance.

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
        """Return parameter definitions for WD14."""
        return [
            {
                "name": "threshold",
                "label": "Confidence threshold",
                "type": "number",
                "default": WD14_GENERAL_THRESHOLD,
                "min": 0.01,
                "max": 1.0,
                "step": 0.01,
                "description": "Minimum model confidence required to include a tag.",
            },
            {
                "name": "model_variant",
                "label": "WD tagger model",
                "type": "select",
                "default": DEFAULT_WD14_VARIANT,
                "options": [
                    {"value": key, "label": spec["label"]}
                    for key, spec in WD14_MODEL_VARIANTS.items()
                ],
                "description": (
                    "The larger models tag more accurately, at more VRAM. "
                    "A model is downloaded the first time it is used."
                ),
            },
        ]

    def default_params(self) -> dict:
        """Return ``{name: default}`` from ``parameter_schema``."""
        return {f["name"]: f["default"] for f in self.parameter_schema()}

    def needs_download(self, parameters=None) -> bool:
        """Return ``True`` if model files are absent."""
        return self.service.needs_download()

    def download(self, parameters=None, progress_callback=None) -> None:
        """Download the WD14 model from HuggingFace."""
        self.service.download()

    def init(self, parameters: dict) -> None:
        """Apply *parameters* and load the ONNX session (idempotent)."""
        threshold = float(parameters.get("threshold", WD14_GENERAL_THRESHOLD))
        self.service.set_threshold(threshold)
        self.service.set_model_variant(parameters.get("model_variant"))
        self.service.init()

    def unload(self) -> None:
        """Unload the ONNX session."""
        self.service.unload()

    def is_loaded(self) -> bool:
        """Return ``True`` if the ONNX session is ready."""
        if self._service is None:
            return False
        return self._service.is_loaded()

    def list_downloaded_artifacts(self) -> list:
        """Return empty list - WD14 has a single non-deletable artifact set."""
        return []

    def estimated_vram_mb(self, image_count: int, parameters=None) -> int:
        """WD14 runs via ONNX and has a negligible VRAM footprint."""
        return 0

    def effective_batch_size(self, parameters=None) -> int:
        """Return the ONNX model batch capacity."""
        if self._service is None:
            return 1
        return max(1, self._service.batch_capacity())

    def tag_images(
        self,
        image_paths: list,
        parameters: dict,
        preloaded: dict | None = None,
        stop_event=None,
    ) -> dict:
        """Run WD14 inference and return ``{path: [TagResult, ...]}``.

        WD14 does not expose per-tag confidence scores in its current API,
        so all returned :class:`~pixlstash.tagger_plugins.base.TagResult`
        objects carry ``confidence=None``.

        Args:
            image_paths: Ordered list of image/video paths.
            parameters: Plugin parameters (uses ``threshold``).
            preloaded: Optional ``{path: preprocessed_array}`` map.
            stop_event: Optional :class:`threading.Event` to interrupt.

        Returns:
            ``{path: [TagResult, ...]}`` for each processed image.
        """
        threshold = float(parameters.get("threshold", WD14_GENERAL_THRESHOLD))
        self.service.set_threshold(threshold)
        raw: dict = self.service.tag_images(
            image_paths,
            stop_event=stop_event,
            preloaded_map=preloaded or {},
        )
        return {
            path: [TagResult(tag=t, confidence=None) for t in tags]
            for path, tags in raw.items()
        }
