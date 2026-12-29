"""InferenceEngine: DI root holding the service registry, VRAM budget, and lifecycle."""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING, Callable, Iterator

from pixlstash.inference.cpu_query_encoders import (
    build_cpu_query_encoders,
    cpu_query_encoders,
)
from pixlstash.inference.vram_budget import VramBudget
from pixlstash.inference.model_lifecycle import ModelLifecycleManager
from pixlstash.pixl_logging import get_logger
from pixlstash.resources import cuda_checkpoint
from pixlstash.services.builtin_models import builtin_model_dir
from pixlstash.utils.accelerator import (
    CPU,
    CUDA,
    MPS,
    configure_metal_model_loading,
    normalise_device,
    onnx_card_problem,
    resolve_device,
)

if TYPE_CHECKING:
    from pixlstash.tagger_plugins.clip_service import ClipService
    from pixlstash.tagger_plugins.sbert import SBertService
    from pixlstash.tagger_plugins.pixlstash_tagger import PixlStashTaggerService
    from pixlstash.tagger_plugins.wd14 import WD14Service
    from pixlstash.tagger_plugins.florence2 import Florence2Service
    from pixlstash.inference.workflows.tagging import TaggingWorkflow
    from pixlstash.inference.workflows.description import DescriptionWorkflow
    from pixlstash.inference.workflows.text_embedding import TextEmbeddingWorkflow
    from pixlstash.inference.workflows.face_embedding import FaceEmbeddingWorkflow
    from pixlstash.inference.workflows.clip_embedding import ClipEmbeddingWorkflow

logger = get_logger(__name__)

_MAX_CONCURRENT_GPU = 64
_MAX_CONCURRENT_CPU = 8

#: Images at once on Apple Silicon. Deliberately the CPU figure rather than the
#: CUDA one, and it costs nothing: MPS throughput on the default tagger is
#: **flat** across batch 1-16 (226 +/- 2 ms/image at fp16), so a larger batch
#: buys no speed and only spends memory. It spends a lot of it - the measured
#: model is 443 MB + 162 MB per 576 px image - and the memory is system RAM
#: shared with everything else running. 64 was reproduced as a real OOM at 32:
#: "MPS backend out of memory ... max allowed: 9.07 GiB" on a machine with 8 GiB
#: installed, because torch's default MPS high watermark is 1.7x the
#: recommended working set and therefore above physical RAM.
_MAX_CONCURRENT_MPS = 8

#: Image concurrency per device. A table rather than an if-ladder so a fourth
#: device is one entry, and so this cannot drift from the sibling decision in
#: ``inference/workflows/tagging.py`` the way the two ladders did.
_MAX_CONCURRENT_BY_DEVICE = {
    CUDA: _MAX_CONCURRENT_GPU,
    MPS: _MAX_CONCURRENT_MPS,
}


class InferenceEngine:
    """Dependency-injection root for one worker-process inference context.

    Holds the five service instances, the :class:`VramBudget`, and the
    :class:`ModelLifecycleManager`.  Workflow objects receive this engine
    via constructor injection to access services and configuration.

    Use :meth:`create` to construct a fully-wired engine in one call.

    Args:
        device: Inference device string (``"cuda"`` or ``"cpu"``).
        clip_service: :class:`ClipService` instance (lazy-loaded on first use).
        sbert_service: :class:`SBertService` instance.
        wd14_service: :class:`WD14Service` instance.
        pixlstash_tagger_service: :class:`PixlStashTaggerService` instance.
        florence_service: :class:`Florence2Service` instance (may be ``None``
            during construction; set before use).
        vram_budget: Pre-configured :class:`VramBudget` for this engine.
        lifecycle: :class:`ModelLifecycleManager` for this engine.
        force_cpu: When ``True`` all inference is forced onto the CPU.
        image_root: Filesystem root for picture storage (used by workflows).
        keep_models_in_memory: When ``False`` models are unloaded during idle
            periods.
        insightface_model_pack: Name of the InsightFace model pack used by the
            face pipeline (e.g. ``"buffalo_l"`` or ``"auraface"``).
        wd14_enabled: Whether the WD14 tagger is active.
        pixlstash_tagger_enabled: Whether the PixlStash tagger is active.
        pixlstash_tagger_threshold_offset: Score threshold adjustment for the
            PixlStash tagger.
        tagger_settings: Full plugin settings dict (takes precedence over the
            per-tagger flags when provided).
    """

    def __init__(
        self,
        device: str,
        clip_service: "ClipService",
        sbert_service: "SBertService",
        wd14_service: "WD14Service",
        pixlstash_tagger_service: "PixlStashTaggerService",
        florence_service: "Florence2Service | None",
        vram_budget: VramBudget,
        lifecycle: ModelLifecycleManager,
        force_cpu: bool = False,
        image_root: str | None = None,
        keep_models_in_memory: bool = True,
        insightface_model_pack: str = "buffalo_l",
        wd14_enabled: bool = True,
        pixlstash_tagger_enabled: bool = True,
        pixlstash_tagger_threshold_offset: float = 0.0,
        tagger_settings: dict | None = None,
    ) -> None:
        self.device = device
        # What a tagger plugin is set up on; `create` says when it differs.
        self.plugin_device = device
        self.clip_service = clip_service
        self.sbert_service = sbert_service
        self.wd14_service = wd14_service
        self.pixlstash_tagger_service = pixlstash_tagger_service
        self.florence_service = florence_service
        # CPU copies of the query encoders, so a search never encodes on the
        # inference device while the GPU worker is using it, when using Metal.
        # See inference/cpu_query_encoders.py.
        self.query_encoders = None
        # One query encode at a time; see query_services.
        self._query_lock = threading.Lock()
        # CPU copies for searches while the CUDA context is suspended (#2557).
        self._suspended_query_encoders = None
        self.vram_budget = vram_budget
        self.lifecycle = lifecycle
        self.force_cpu = force_cpu
        self.image_root = image_root
        self._keep_models_in_memory = keep_models_in_memory
        self.insightface_model_pack = insightface_model_pack
        # Tags no tagger's output keeps; see TaggingWorkflow.
        self._undesired_tags: frozenset[str] = frozenset()
        # tagger_settings is the authoritative config; the per-tagger flags are
        # kept for backward compat but derived from settings when settings are set.
        if tagger_settings is not None:
            self._tagger_settings: dict = tagger_settings
        else:
            # Build a minimal settings dict from the legacy flags.
            self._tagger_settings = {
                "active_description_plugin": "florence2",
                "active_tag_plugin": "pixlstash_tagger",
                "plugins": {
                    "wd14": {
                        "enabled": bool(wd14_enabled),
                        "params": {"threshold": 0.85},
                    },
                    "pixlstash_tagger": {
                        "enabled": bool(pixlstash_tagger_enabled),
                        "params": {
                            "threshold_offset": float(pixlstash_tagger_threshold_offset)
                        },
                    },
                    "florence2": {
                        "params": {
                            "max_new_tokens": 120,
                            "fast_mode": False,
                            "model_variant": "base",
                        },
                    },
                },
            }
        # Legacy private flags - kept so existing setters don't break.
        self._wd14_enabled = bool(wd14_enabled)
        self._pixlstash_tagger_enabled = bool(pixlstash_tagger_enabled)
        self._pixlstash_tagger_threshold_offset = float(
            pixlstash_tagger_threshold_offset
        )

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def keep_models_in_memory(self) -> bool:
        """Whether models are kept loaded between inference runs."""
        return self._keep_models_in_memory

    @property
    def tagger_settings(self) -> dict:
        """Full tagger plugin settings dict."""
        return self._tagger_settings

    @property
    def wd14_enabled(self) -> bool:
        """Whether the WD14 tagger is currently enabled."""
        try:
            return bool(
                self._tagger_settings["plugins"]["wd14"].get(
                    "enabled", self._wd14_enabled
                )
            )
        except (KeyError, TypeError):
            return self._wd14_enabled

    @property
    def pixlstash_tagger_enabled(self) -> bool:
        """Whether the PixlStash tagger is currently enabled."""
        try:
            return bool(
                self._tagger_settings["plugins"]["pixlstash_tagger"].get(
                    "enabled", self._pixlstash_tagger_enabled
                )
            )
        except (KeyError, TypeError):
            return self._pixlstash_tagger_enabled

    @property
    def florence_model_variant(self) -> str:
        """The configured Florence-2 checkpoint key (issue #512).

        One setting drives both captioning and object detection because they
        share a single :class:`~pixlstash.tagger_plugins.florence2.Florence2Service`.
        """
        from pixlstash.tagger_plugins.florence2 import DEFAULT_FLORENCE_VARIANT

        try:
            return (
                self._tagger_settings["plugins"]["florence2"]["params"].get(
                    "model_variant", DEFAULT_FLORENCE_VARIANT
                )
                or DEFAULT_FLORENCE_VARIANT
            )
        except (AttributeError, KeyError, TypeError) as exc:
            # A hand-edited or partially-migrated tagger_settings blob must not
            # take captioning down; fall back to base and say why.
            logger.debug(
                "Florence-2 variant not readable from tagger_settings (%s); using %r.",
                exc,
                DEFAULT_FLORENCE_VARIANT,
            )
            return DEFAULT_FLORENCE_VARIANT

    # ------------------------------------------------------------------
    # Workflow accessors
    # ------------------------------------------------------------------

    @property
    def tagging_workflow(self) -> "TaggingWorkflow":
        """Return a :class:`TaggingWorkflow` bound to the current engine config."""
        from pixlstash.inference.workflows.tagging import TaggingWorkflow

        plugins = self._tagger_settings.get("plugins", {})
        pixl_cfg = plugins.get("pixlstash_tagger", {})
        active = (
            self._tagger_settings.get("active_tag_plugin", "pixlstash_tagger")
            or "pixlstash_tagger"
        )
        return TaggingWorkflow(
            engine=self,
            use_wd14=(active == "wd14"),
            use_pixlstash_tagger=(active == "pixlstash_tagger"),
            threshold_offset=float(
                pixl_cfg.get("params", {}).get(
                    "threshold_offset", self._pixlstash_tagger_threshold_offset
                )
            ),
            tagger_settings=self._tagger_settings,
            undesired_tags=self._undesired_tags,
        )

    @property
    def description_workflow(self) -> "DescriptionWorkflow":
        """Return a :class:`DescriptionWorkflow` bound to this engine."""
        from pixlstash.inference.workflows.description import DescriptionWorkflow

        return DescriptionWorkflow(engine=self, image_root=self.image_root)

    @property
    def text_embedding_workflow(self) -> "TextEmbeddingWorkflow":
        """Return a :class:`TextEmbeddingWorkflow` bound to this engine."""
        from pixlstash.inference.workflows.text_embedding import TextEmbeddingWorkflow

        return TextEmbeddingWorkflow(engine=self)

    @property
    def face_embedding_workflow(self) -> "FaceEmbeddingWorkflow":
        """Return a :class:`FaceEmbeddingWorkflow` bound to this engine."""
        from pixlstash.inference.workflows.face_embedding import FaceEmbeddingWorkflow

        return FaceEmbeddingWorkflow(engine=self)

    @property
    def clip_embedding_workflow(self) -> "ClipEmbeddingWorkflow":
        """Return a :class:`ClipEmbeddingWorkflow` bound to this engine."""
        from pixlstash.inference.workflows.clip_embedding import ClipEmbeddingWorkflow

        return ClipEmbeddingWorkflow(engine=self)

    # ------------------------------------------------------------------
    # Configuration setters
    # ------------------------------------------------------------------

    def set_max_vram_usage_gb(self, max_vram_gb: float | None) -> None:
        """Update the VRAM budget cap."""
        self.vram_budget.set_budget_gb(max_vram_gb)

    def set_keep_models_in_memory(self, value: bool) -> None:
        """Control whether models stay loaded between inference runs."""
        self._keep_models_in_memory = bool(value)

    def set_undesired_tags(self, tags) -> None:
        """Set the tags auto-tagging never adds, in the form tags are stored."""
        self._undesired_tags = frozenset(tags or ())

    def set_tagger_settings(self, settings: dict) -> None:
        """Replace the full tagger plugin settings dict.

        Also keeps the legacy per-tagger flags in sync so that existing code
        reading ``engine.wd14_enabled`` / ``engine.pixlstash_tagger_enabled``
        continues to work without changes.
        """
        self._tagger_settings = settings
        plugins = settings.get("plugins", {})
        wd14_cfg = plugins.get("wd14", {})
        pixl_cfg = plugins.get("pixlstash_tagger", {})
        self._wd14_enabled = bool(wd14_cfg.get("enabled", False))
        self._pixlstash_tagger_enabled = bool(pixl_cfg.get("enabled", False))
        self._pixlstash_tagger_threshold_offset = float(
            pixl_cfg.get("params", {}).get("threshold_offset", 0.0)
        )
        # Keep the WD14 service threshold in sync.
        wd14_threshold = wd14_cfg.get("params", {}).get("threshold")
        if wd14_threshold is not None:
            self.wd14_service.set_threshold(float(wd14_threshold))

    def set_wd14_tagger_enabled(self, enabled: bool) -> None:
        """Enable or disable the WD14 tagger."""
        self._wd14_enabled = bool(enabled)
        try:
            self._tagger_settings["plugins"]["wd14"]["enabled"] = self._wd14_enabled
        except (KeyError, TypeError):
            logger.warning(
                "Failed to update tagger_settings when setting WD14 enabled=%s",
                enabled,
            )

    def set_pixlstash_tagger_enabled(self, enabled: bool) -> None:
        """Enable or disable the PixlStash tagger (only if model files exist)."""
        if bool(enabled) and not self._pixlstash_tagger_enabled:
            if os.path.isfile(
                self.pixlstash_tagger_service._model_path
            ) and os.path.isfile(self.pixlstash_tagger_service._meta_path):
                self._pixlstash_tagger_enabled = True
        elif not bool(enabled):
            self._pixlstash_tagger_enabled = False
        try:
            self._tagger_settings["plugins"]["pixlstash_tagger"]["enabled"] = (
                self._pixlstash_tagger_enabled
            )
        except (KeyError, TypeError):
            logger.warning(
                "Failed to update tagger_settings when setting PixlStash tagger enabled=%s",
                enabled,
            )

    def set_wd14_threshold(self, threshold: float) -> None:
        """Update the WD14 inference threshold."""
        self.wd14_service.set_threshold(threshold)
        try:
            self._tagger_settings["plugins"]["wd14"]["params"]["threshold"] = float(
                threshold
            )
        except (KeyError, TypeError):
            logger.warning(
                "Failed to update tagger_settings when setting WD14 threshold=%s",
                threshold,
            )

    def set_pixlstash_tagger_threshold_offset(self, offset: float) -> None:
        """Update the PixlStash tagger score threshold offset."""
        self._pixlstash_tagger_threshold_offset = float(offset)
        try:
            self._tagger_settings["plugins"]["pixlstash_tagger"]["params"][
                "threshold_offset"
            ] = float(offset)
        except (KeyError, TypeError):
            logger.warning(
                "Failed to update tagger_settings when setting PixlStash tagger threshold_offset=%s",
                offset,
            )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Unload all models and release GPU/CPU memory.

        The CPU query encoders go too, unless a search used them in the last
        ``IDLE_UNLOAD_S`` or is encoding now: the lock is only tried, so this
        never waits for a search (it runs on the GPU worker, or inline from
        the event loop when there is none). The next search reloads them.
        """
        if self.query_encoders is not None and self._query_lock.acquire(blocking=False):
            try:
                self.query_encoders.unload_if_idle()
            finally:
                self._query_lock.release()
        self.lifecycle.aggressive_unload(
            clip_service=self.clip_service,
            wd14_service=self.wd14_service,
            sbert_service=self.sbert_service,
            pixlstash_tagger_service=self.pixlstash_tagger_service,
            florence_service=self.florence_service,
        )

    @contextmanager
    def searches_paused(self) -> Iterator[bool]:
        """Keep searches from encoding meanwhile; yields False if one is encoding."""
        paused = self._query_lock.acquire(blocking=False)
        try:
            yield paused
        finally:
            if paused:
                self._query_lock.release()

    def aggressive_unload(self) -> None:
        """Alias for :meth:`close`."""
        self.close()

    @contextmanager
    def query_services(self) -> Iterator[tuple]:
        """Yield ``(clip_service, sbert_service)`` for one search-query encode.

        On Metal these are the CPU copies (:mod:`.cpu_query_encoders`), because
        a query is encoded on a request thread while the GPU worker uses the
        device; everywhere else they are the engine's own services, except
        while the CUDA context is suspended for a training run, when a CUDA
        call would block until the run ends: CPU copies then, built on the
        first search and dropped by the first one after the restore.

        One encode at a time, on every host: the query encodes run on request
        threads and share these service instances, which read their model and
        tokenizer without a lock once loaded. They used to take turns on the
        single database writer thread; this lock is that serialisation, without
        holding the writer.

        Raises:
            CpuQueryEncodersNotReadyError: The CPU copies failed to load, or to
                reload after the idle sweep released them.
        """
        with self._query_lock:
            if self.query_encoders is not None:
                yield self.query_encoders.services()
            elif cuda_checkpoint.enter_device_call():
                # Counted in flight: a suspend waits for this encode to end.
                try:
                    self._suspended_query_encoders = None
                    yield self.clip_service, self.sbert_service
                finally:
                    cuda_checkpoint.leave_device_call()
            else:
                if self._suspended_query_encoders is None:
                    self._suspended_query_encoders = cpu_query_encoders()
                    self._suspended_query_encoders.load()
                yield self._suspended_query_encoders.services()

    def safe_idle_unload(self) -> None:
        """Release non-captioning models during idle periods."""
        self.lifecycle.safe_idle_unload(
            clip_service=self.clip_service,
            wd14_service=self.wd14_service,
            sbert_service=self.sbert_service,
            pixlstash_tagger_service=self.pixlstash_tagger_service,
        )

    # ------------------------------------------------------------------
    # Convenience accessors
    # ------------------------------------------------------------------

    def max_concurrent_images(self) -> int:
        """Return the maximum number of images to process concurrently.

        Named per device rather than "cpu or else", which is how it was written
        and which is a live hazard the moment a third device exists: ``"mps"``
        is not ``"cpu"``, so it inherited the 64-image CUDA branch - a batch the
        memory model puts at roughly 10.8 GB. The sibling decision in
        ``inference/workflows/tagging.py`` was written with the opposite
        polarity ("cuda or else"), so the two disagreed about every device
        neither of them named.
        """
        return _MAX_CONCURRENT_BY_DEVICE.get(
            normalise_device(self.device), _MAX_CONCURRENT_CPU
        )

    def description_batch_size(self) -> int:
        """Return the current Florence-2 description batch size."""
        return self.florence_service.description_batch_size()

    def pixlstash_tagger_version(self) -> int:
        """Return the version integer from the PixlStash tagger meta.json."""
        return self.pixlstash_tagger_service.version()

    def ensure_pixlstash_tagger_ready(self) -> bool:
        """Load the PixlStash anomaly tagger on demand (idempotent).

        ``safe_idle_unload`` releases the tagger between tagging runs, so
        interactive consumers (the review anomaly-region endpoint) must be able
        to bring it back without waiting for a tagging task to keep it resident.
        Downloads the model first if its files are missing, then loads it under
        the tagging init lock via the lifecycle manager.

        Returns:
            ``True`` if the tagger is enabled and ready for inference, ``False``
            if it is disabled or failed to load.
        """
        if not self._pixlstash_tagger_enabled:
            return False
        service = self.pixlstash_tagger_service
        if service.is_loaded():
            return True
        return self.lifecycle.ensure_tagging_ready(
            self.wd14_service,
            service,
            use_wd14=False,
            use_pixlstash_tagger=True,
        )

    def ensure_clip_ready(self) -> None:
        """Load the CLIP model if not already loaded."""
        self.clip_service.ensure_ready()

    def ensure_captioning_ready(self) -> None:
        """Apply the configured Florence-2 variant, then load it if needed.

        This is the single chokepoint for the Florence-native paths (captions
        and Segment). Applying the variant here - rather than only in
        ``Florence2Plugin.init`` - is what keeps the two in step, because
        ``DescriptionWorkflow`` and :meth:`detect_objects` reach the service
        directly and never run the plugin's ``init``. Switching variants
        unloads the resident checkpoint, so the load below picks up the new one.
        """
        self.florence_service.set_model_variant(self.florence_model_variant)
        self.lifecycle.ensure_captioning_ready(self.florence_service)

    def _ensure_captioning_ready(self) -> None:
        """Deprecated alias for :meth:`ensure_captioning_ready`."""
        self.ensure_captioning_ready()

    def detect_objects(self, image_paths: list, prompt: str | None = None) -> dict:
        """Run Florence-2 object detection / phrase grounding on a batch.

        Loads Florence-2 if needed (shared with captioning) and delegates to
        :meth:`~pixlstash.tagger_plugins.florence2.Florence2Service.detect_objects`.

        Args:
            image_paths: Still-image file paths to detect objects in.
            prompt: Optional phrase to ground; empty/None → dense ``<OD>``.

        Returns:
            ``{path: [(label, [x1, y1, x2, y2], score_or_None), ...]}``.
        """
        self.ensure_captioning_ready()
        return self.florence_service.detect_objects(image_paths, prompt=prompt)

    def describe_regions(self, image_paths: list) -> dict:
        """Florence-2's short phrase and box for each thing in each still
        image; see
        :meth:`~pixlstash.tagger_plugins.florence2.Florence2Service.describe_regions`.
        """
        self.ensure_captioning_ready()
        return self.florence_service.describe_regions(image_paths)

    def read_text(self, image_paths: list) -> dict:
        """Read the text in a batch of still images with Florence-2.

        Loads Florence-2 if needed (shared with captioning) and delegates to
        :meth:`~pixlstash.tagger_plugins.florence2.Florence2Service.read_text`.

        Args:
            image_paths: Still-image file paths.

        Returns:
            ``{path: [[{"text": str, "box": [x, y, w, h]}, ...], ...]}``.
        """
        self.ensure_captioning_ready()
        return self.florence_service.read_text(image_paths)

    def _effective_pixlstash_tagger_batch_size(self) -> int:
        """Return the VRAM-constrained batch size for the PixlStash tagger."""
        return self.tagging_workflow.effective_pixlstash_tagger_batch_size()

    def _effective_wd14_batch_size(self) -> int:
        """Return the VRAM-constrained batch size for WD14."""
        return self.tagging_workflow.effective_wd14_batch_size()

    # ------------------------------------------------------------------
    # Factory
    # ------------------------------------------------------------------

    @classmethod
    def create(
        cls,
        device: str | None = None,
        image_root: str | None = None,
        force_cpu: bool = False,
        fast_captions: bool = False,
        max_vram_gb: float | None = None,
        wd14_enabled: bool = True,
        pixlstash_tagger_enabled: bool = True,
        wd14_threshold: float | None = None,
        pixlstash_tagger_threshold_offset: float = 0.0,
        keep_models_in_memory: bool = True,
        insightface_model_pack: str = "buffalo_l",
        tagger_settings: dict | None = None,
        cpu_int8: bool = True,
        stop_requested: Callable[[], bool] = lambda: False,
    ) -> "InferenceEngine":
        """Construct a fully-wired :class:`InferenceEngine`.

        Args:
            device: Inference device (``"cuda"`` or ``"cpu"``).  Auto-detected
                when ``None``.
            image_root: Filesystem root for picture storage.
            force_cpu: When ``True`` forces CPU inference regardless of CUDA
                availability.
            fast_captions: When ``True`` enables fast (lower-quality) caption
                mode in Florence-2.
            max_vram_gb: Optional VRAM budget cap in gigabytes.
            wd14_enabled: Whether to enable WD14 tagging.
            pixlstash_tagger_enabled: Whether to enable the PixlStash tagger.
            wd14_threshold: Optional override for the WD14 inference threshold.
            pixlstash_tagger_threshold_offset: Score threshold adjustment for
                the PixlStash tagger.
            keep_models_in_memory: Whether to keep models loaded between runs.
            insightface_model_pack: Name of the InsightFace model pack used by
                the face pipeline (e.g. ``"buffalo_l"`` or ``"auraface"``).
            tagger_settings: Per-tagger settings, see :class:`InferenceEngine`.
            cpu_int8: Run the PixlStash tagger's int8 graph when it runs on
                the CPU.
            stop_requested: Answers whether the caller is closing. A download
                cannot be stopped once it runs, so the WD14 one, which follows
                the PixlStash tagger's, is not begun after that.

        Returns:
            A fully constructed :class:`InferenceEngine` ready for use.
        """
        from pixlstash.tagger_plugins.clip_service import ClipService
        from pixlstash.tagger_plugins.sbert import SBertService
        from pixlstash.tagger_plugins.pixlstash_tagger import PixlStashTaggerService
        from pixlstash.tagger_plugins.wd14 import WD14Service
        from pixlstash.tagger_plugins.florence2 import Florence2Service

        model_dir = builtin_model_dir()

        configure_metal_model_loading()

        # One resolution, accelerator-blind. ``force_cpu`` wins over everything
        # here as it does everywhere else, which is what keeps CI's --force-cpu
        # honest on a developer machine that has Metal.
        device = resolve_device(device, force_cpu=force_cpu)

        # The whole engine, not session by session, so batch sizes and memory
        # estimates follow. Plugins keep the card: JoyCaption brings its own
        # GPU build (llama.cpp), which still runs on it.
        plugin_device = device
        if device == CUDA and (problem := onnx_card_problem()):
            logger.info("%s. The models run on the CPU.", problem)
            device = CPU

        clip_service = ClipService(device=device)
        sbert_service = SBertService(device=device)

        # Mutable cell so batch_size_fn closures can reference the engine
        # before it is constructed.
        _engine_cell: list[InferenceEngine | None] = [None]

        pixlstash_tagger_service = PixlStashTaggerService(
            device=device,
            model_dir=model_dir,
            cpu_int8=cpu_int8,
            batch_size_fn=lambda: (
                _engine_cell[0]._effective_pixlstash_tagger_batch_size()
                if _engine_cell[0] is not None
                else 1
            ),
        )
        if pixlstash_tagger_enabled:
            if pixlstash_tagger_service.needs_download():
                pixlstash_tagger_service.download()
            missing_tagger_files = [
                path
                for path in (
                    pixlstash_tagger_service._model_path,
                    pixlstash_tagger_service._meta_path,
                    pixlstash_tagger_service._config_path,
                )
                if not os.path.isfile(path)
            ]
            if missing_tagger_files:
                logger.warning(
                    "PixlStash tagger files missing (%s), disabling.",
                    ", ".join(missing_tagger_files),
                )
                pixlstash_tagger_enabled = False
            else:
                logger.info(
                    "PixlStash tagger loaded (version %d) from %s",
                    pixlstash_tagger_service.version(),
                    pixlstash_tagger_service._model_path,
                )

        vram_budget = VramBudget(device)
        vram_budget.set_budget_gb(max_vram_gb)

        wd14_service = WD14Service(
            device=device,
            model_dir=model_dir,
            batch_size_fn=lambda: (
                _engine_cell[0]._effective_wd14_batch_size()
                if _engine_cell[0] is not None
                else 1
            ),
            silent=True,
            vram_budget=vram_budget,
        )
        if wd14_enabled and wd14_service.needs_download() and not stop_requested():
            # Best-effort, mirroring the PixlStash tagger above: a transient
            # model-download failure (e.g. a HuggingFace 429) must disable WD14
            # tagging, not propagate out of engine creation and fail the
            # caller. Tagging is async/best-effort, so a network blip here must
            # never fail a user's import.
            try:
                wd14_service.download()
            except Exception as exc:
                logger.warning("WD14 tagger download failed (%s), disabling.", exc)
        if wd14_enabled and wd14_service.needs_download():
            logger.warning("WD14 tagger model not found in %s, disabling.", model_dir)
            wd14_enabled = False

        lifecycle = ModelLifecycleManager(device)

        # Create engine without florence_service first (chicken-and-egg: Florence
        # needs closures over the engine, so the engine must exist first).
        engine = cls(
            device=device,
            clip_service=clip_service,
            sbert_service=sbert_service,
            wd14_service=wd14_service,
            pixlstash_tagger_service=pixlstash_tagger_service,
            florence_service=None,
            vram_budget=vram_budget,
            lifecycle=lifecycle,
            force_cpu=force_cpu or (device == "cpu"),
            image_root=image_root,
            keep_models_in_memory=keep_models_in_memory,
            insightface_model_pack=insightface_model_pack,
            wd14_enabled=wd14_enabled,
            pixlstash_tagger_enabled=pixlstash_tagger_enabled,
            pixlstash_tagger_threshold_offset=pixlstash_tagger_threshold_offset,
            tagger_settings=tagger_settings,
        )
        engine.plugin_device = plugin_device
        _engine_cell[0] = engine

        florence_service = Florence2Service(
            device=device,
            fast_captions=fast_captions,
            force_cpu_fn=lambda: engine.force_cpu,
            max_concurrent_fn=engine.max_concurrent_images,
            vram_cap_fn=lambda base_mb, per_item_mb: (
                engine.vram_budget.limited_batch_cap(base_mb, per_item_mb)
            ),
        )
        engine.florence_service = florence_service

        if wd14_threshold is not None:
            wd14_service.set_threshold(wd14_threshold)

        # Metal only, and constructed unloaded like every service here. The
        # Vault loads them before it publishes the engine (Vault._create_engine);
        # the CPU spillover engines built on the CPU never get any.
        engine.query_encoders = build_cpu_query_encoders(device)

        return engine
