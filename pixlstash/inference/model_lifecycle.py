"""Model lifecycle management: load ordering, idle unload, CUDA cleanup."""

from __future__ import annotations

import gc
import threading

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.model_utils import trim_process_memory
from pixlstash.utils.vram_utils import empty_device_cache

logger = get_logger(__name__)


class ModelLifecycleManager:
    """Manages the init lock, ensure-ready policies, and unload strategies
    across a set of inference services.

    Owns one init lock for tagging and one for captioning, so two tasks
    starting at once cannot both load the same model weights. They are
    separate because Florence-2's first load includes its multi-GB download,
    and a WD14 or PixlStash tagger load must not wait for it.

    The key policy encoded here is that Florence-2 stays resident across
    ``safe_idle_unload`` because its reload is expensive and fragile.
        CLIP, WD14, SBERT, and the PixlStash tagger are released on idle.
        device: Inference device (``"cuda"`` or ``"cpu"``).
    """

    def __init__(self, device: str) -> None:
        self._device = device
        self._tagging_init_lock = threading.Lock()
        self._captioning_init_lock = threading.Lock()

    def ensure_tagging_ready(
        self,
        wd14_service,
        pixlstash_tagger_service,
        use_wd14: bool,
        use_pixlstash_tagger: bool,
    ) -> bool:
        """Load WD14 and/or the PixlStash tagger under the tagging init lock.

        A tagger whose model files are missing is downloaded first, outside
        the lock, so no other model load waits behind the download. Files that
        are only out of date are updated once, by the engine build or else by
        the first load: without a network each load would wait for it again.

        Args:
            wd14_service: :class:`WD14Service` instance.
            pixlstash_tagger_service: :class:`PixlStashTaggerService` instance.
            use_wd14: Whether WD14 should be loaded.
            use_pixlstash_tagger: Whether the PixlStash tagger should be loaded.

        Returns:
            ``True`` on success; ``False`` if the PixlStash tagger failed to
            load (caller should set ``use_pixlstash_tagger = False``).
        """
        if use_wd14 and not wd14_service.is_loaded() and wd14_service.needs_download():
            wd14_service.download()
        if (
            use_pixlstash_tagger
            and not pixlstash_tagger_service.is_loaded()
            and pixlstash_tagger_service.download_due()
        ):
            pixlstash_tagger_service.download()
        pixlstash_tagger_failed = False
        with self._tagging_init_lock:
            if use_wd14:
                wd14_service.init()
            if use_pixlstash_tagger and not pixlstash_tagger_service.is_loaded():
                if not pixlstash_tagger_service.init_or_cpu_fallback():
                    pixlstash_tagger_failed = True
        return not pixlstash_tagger_failed

    def ensure_captioning_ready(self, florence_service) -> None:
        """Load Florence-2 under the captioning init lock if not already loaded.

        Args:
            florence_service: :class:`Florence2Service` instance.
        """
        if florence_service.is_loaded():
            return
        with self._captioning_init_lock:
            if not florence_service.is_loaded():
                florence_service.ensure_ready()

    def aggressive_unload(
        self,
        clip_service=None,
        wd14_service=None,
        sbert_service=None,
        pixlstash_tagger_service=None,
        florence_service=None,
    ) -> None:
        """Unload all models and release all GPU/CPU memory.

        Args:
            clip_service: Optional :class:`ClipService` to unload.
            wd14_service: Optional :class:`WD14Service` to unload.
            sbert_service: Optional :class:`SBertService` to unload.
            pixlstash_tagger_service: Optional :class:`PixlStashTaggerService` to unload.
            florence_service: Optional :class:`Florence2Service` to unload.
        """
        logger.warning("ModelLifecycleManager.aggressive_unload() called.")
        try:
            if clip_service is not None:
                clip_service.unload()
            if wd14_service is not None:
                wd14_service.unload()
            if sbert_service is not None:
                sbert_service.unload()
            if pixlstash_tagger_service is not None:
                pixlstash_tagger_service.unload()
            if florence_service is not None:
                florence_service._model = None
                florence_service._processor = None
                florence_service._model_device = None
        except Exception as exc:
            logger.warning("Exception during aggressive unload: %s", exc)

        empty_device_cache()
        gc.collect()
        trim_process_memory()

    def safe_idle_unload(
        self,
        clip_service=None,
        wd14_service=None,
        sbert_service=None,
        pixlstash_tagger_service=None,
    ) -> None:
        """Release non-captioning models during idle periods.

        Florence-2 is intentionally kept resident because reloading it is
        expensive and can be fragile on some CUDA setups.  CLIP, WD14,
        SBERT, and the PixlStash tagger are released.

        Args:
            clip_service: Optional :class:`ClipService` to unload.
            wd14_service: Optional :class:`WD14Service` to unload.
            sbert_service: Optional :class:`SBertService` to unload.
            pixlstash_tagger_service: Optional :class:`PixlStashTaggerService` to unload.
        """
        logger.warning(
            "ModelLifecycleManager.safe_idle_unload() called, releasing non-captioning models."
        )
        try:
            if clip_service is not None:
                clip_service.unload()
                logger.debug("Released CLIP service models.")
            if wd14_service is not None:
                wd14_service.unload()
                logger.debug("Released WD14 service models.")
            if sbert_service is not None:
                sbert_service.unload()
                logger.debug("Released SBERT service models.")
            if pixlstash_tagger_service is not None:
                pixlstash_tagger_service.unload()
                logger.debug("Released PixlStash tagger service models.")
        except Exception as exc:
            logger.warning("Exception during safe idle unload: %s", exc)

        empty_device_cache()
        gc.collect()
        trim_process_memory()
