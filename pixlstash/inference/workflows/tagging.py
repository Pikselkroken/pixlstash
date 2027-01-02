"""Tagging workflow: WD14 and PixlStash-tagger inference for batch picture tagging."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image

from pixlstash.inference.vram_budget import (
    PIXLSTASH_TAGGER_CUDA_BASE_MB,
    PIXLSTASH_TAGGER_CUDA_PER_ITEM_MB,
    PIXLSTASH_TAGGER_MPS_BASE_MB,
    PIXLSTASH_TAGGER_MPS_PER_ITEM_FP16_MB,
    PIXLSTASH_TAGGER_MPS_PER_ITEM_MB,
    WD14_BASE_MB,
    WD14_PER_ITEM_MB,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.tagger_plugins.pixlstash_tagger import (
    PIXLSTASH_TAGGER_IMAGE_SIZE_FIXED_QUALITY_CROP,
    PIXLSTASH_TAGGER_IMAGE_SIZE_FULL,
    PIXLSTASH_TAGGER_IMAGE_SIZE_QUALITY_CROP,
)
from pixlstash.utils.accelerator import (
    MPS,
    is_accelerated,
    normalise_device,
    supports_fp16,
)
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.image_processing.transparency import opaque_rgb
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.services.tag_group_defaults import normalise_tag
from pixlstash.utils.service.caption_utils import merge_video_frame_tags
from pixlstash.utils.vram_utils import is_vram_oom

if TYPE_CHECKING:
    from pixlstash.inference.engine import InferenceEngine

logger = get_logger(__name__)

_VIDEO_EXTS = frozenset({".mp4", ".avi", ".mov", ".mkv", ".webm", ".flv", ".wmv"})


def tagger_items(
    path: str, preloaded: Image.Image | None = None
) -> list[tuple[str, Image.Image]]:
    """The ``(key, image)`` items the PixlStash tagger scores for *path*.

    A video or animated GIF gives its representative frame, keyed
    ``<path>#frame<n>``, or nothing when no frame can be extracted. A still
    gives the picture itself, keyed by *path*, and raises when it does not
    decode. *preloaded* is used in place of reading the file.
    """
    if os.path.splitext(path)[1].lower() in _VIDEO_EXTS or VideoUtils.is_animated_gif(
        path
    ):
        if preloaded is not None:
            return [(f"{path}#frame0", preloaded)]
        frames = VideoUtils.extract_representative_video_frames(path, count=1)
        return [(f"{path}#frame{idx}", frame) for idx, frame in enumerate(frames)]
    if preloaded is None:
        preloaded = opaque_rgb(exif_transposed(Image.open(path)))
    return [(path, preloaded)]


class TaggingWorkflow:
    """Runs WD14 and/or PixlStash-tagger inference against a batch of images.

    This workflow wraps the two tag models (WD14 ONNX and the PixlStash
    anomaly tagger) behind a unified API.  Lifecycle management
    (loading / unloading models) is delegated to the engine's
    :class:`~pixlstash.inference.model_lifecycle.ModelLifecycleManager`.

    Args:
        engine: The :class:`~pixlstash.inference.engine.InferenceEngine` that
            holds the already-constructed service instances.
        use_wd14: Whether WD14 inference is enabled.
        use_pixlstash_tagger: Whether the PixlStash tagger is enabled.
        threshold_offset: Score threshold adjustment applied to the PixlStash
            tagger at inference time (positive values raise the bar).
        tagger_settings: The tagger plugin settings.
        undesired_tags: Tags :meth:`tag_images` and :meth:`tag_quality_crops`
            never return, whichever tagger ran, in the form tags are stored
            (the user's ``undesired_tags``).
    """

    def __init__(
        self,
        engine: "InferenceEngine",
        use_wd14: bool,
        use_pixlstash_tagger: bool,
        threshold_offset: float = 0.0,
        tagger_settings: dict | None = None,
        undesired_tags: frozenset[str] = frozenset(),
    ) -> None:
        self._engine = engine
        self._use_wd14 = use_wd14
        self._use_pixlstash_tagger = use_pixlstash_tagger
        self._threshold_offset = threshold_offset
        self._tagger_settings = tagger_settings or {}
        self._undesired_tags = frozenset(undesired_tags)

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def is_pixlstash_tagger_enabled(self) -> bool:
        """Whether the PixlStash tagger is active for this workflow instance."""
        return self._use_pixlstash_tagger

    @property
    def tagger_settings(self) -> dict:
        """The tagger settings this workflow was built with."""
        return self._tagger_settings

    @property
    def undesired_tags(self) -> frozenset[str]:
        """The tags this workflow's results never carry."""
        return self._undesired_tags

    def whole_face_crop(self) -> bool:
        """Whether the quality crop covers the whole face (the user setting)."""
        params = (
            self._tagger_settings.get("plugins", {})
            .get("pixlstash_tagger", {})
            .get("params", {})
        )
        return bool(params.get("whole_face_crop", False))

    def pixlstash_tagger_image_size_quality_crop(self) -> int:
        """Return the quality-crop image size expected by the PixlStash tagger."""
        if self.whole_face_crop():
            return PIXLSTASH_TAGGER_IMAGE_SIZE_QUALITY_CROP
        return PIXLSTASH_TAGGER_IMAGE_SIZE_FIXED_QUALITY_CROP

    def full_pass_input(
        self, image: Image.Image, engine_override: str | None = None
    ) -> Image.Image | None:
        """*image* reduced to what the full-image pass actually reads (#2745).

        A tag task's preload holds this instead of the decoded original, which
        for a 48 MP photo is 144 MB against this one's 1 MB. Each reduction is
        the plugin's own first resize, so the plugin's resize then returns the
        same pixels and the tags are unchanged: the PixlStash tagger's
        ``transforms.Resize`` is a PIL bilinear resize to a fixed square, and
        WD14 pads to a square and area-resizes to 448.

        Returns:
            The reduced image, or **None** when the active plugin reads its
            files itself and takes no preloaded image.
        """
        active = self.active_plugin_name(engine_override)
        if active == "pixlstash_tagger":
            size = PIXLSTASH_TAGGER_IMAGE_SIZE_FULL
            return image.resize((size, size), Image.Resampling.BILINEAR)
        if active == "wd14":
            # Local, as in `wd14._run_preloaded`: the module imports torch.
            from pixlstash.image_loading_dataset_prepper import (
                ImageLoadingDatasetPrepper,
            )

            bgr = ImageLoadingDatasetPrepper.preprocess_image(image)
            return Image.fromarray(np.ascontiguousarray(bgr[:, :, ::-1], np.uint8))
        return None

    def active_plugin_name(self, engine_override: str | None = None) -> str:
        """The plugin :meth:`tag_images` runs for the full-image pass.

        *engine_override* wins when given (``""`` means no tagging); otherwise
        ``tagger_settings['active_tag_plugin']``, defaulting to
        ``'pixlstash_tagger'``.
        """
        if engine_override is not None:
            return engine_override
        return self._tagger_settings.get("active_tag_plugin") or "pixlstash_tagger"

    def active_model_version(self, engine_override: str | None = None) -> str:
        """The ``model_version`` to stamp on predictions from the active plugin.

        This is the sole staleness key for stored predictions - rows whose
        version differs from the current one are deleted and rewritten - so it
        has to change whenever the numbers do.  Plugin versions are qualified
        with the plugin name; the built-in PixlStash tagger keeps its bare
        ``v<n>`` so its existing rows are not orphaned.

        Args:
            engine_override: Same meaning as in :meth:`active_plugin_name`.

        Returns:
            The version string, ``'unknown'`` when nothing can say.
        """
        # Imported here, not at module scope: this is an inference module and
        # pulling a db_models table in at import time is the only such edge in
        # the package. It also reorders native library loading on Windows.
        from pixlstash.db_models.tag_prediction import (
            qualify_plugin_model_version,
            UNKNOWN_MODEL_VERSION,
        )

        active = self.active_plugin_name(engine_override)
        if not active:
            return UNKNOWN_MODEL_VERSION

        if active == "pixlstash_tagger":
            try:
                version_fn = getattr(self._engine, "pixlstash_tagger_version", None)
                if callable(version_fn):
                    return f"v{version_fn()}"
                logger.warning(
                    "[TaggingWorkflow] engine has no pixlstash_tagger_version(); "
                    "predictions will be stamped %r and never go stale.",
                    UNKNOWN_MODEL_VERSION,
                )
            except Exception:
                logger.warning(
                    "pixlstash_tagger_version() failed, using %r model version",
                    UNKNOWN_MODEL_VERSION,
                    exc_info=True,
                )
            return UNKNOWN_MODEL_VERSION

        from pixlstash.tagger_plugins.registry import get_tagger_plugin_manager

        version = ""
        plugin = get_tagger_plugin_manager().get_plugin(active)
        if plugin is None:
            logger.warning(
                "[TaggingWorkflow] active_tag_plugin %r not found while resolving "
                "its model version; predictions will be stamped %r.",
                active,
                UNKNOWN_MODEL_VERSION,
            )
        else:
            try:
                version = plugin.model_version() or ""
            except (Exception, SystemExit):
                logger.warning(
                    "[TaggingWorkflow] %r.model_version() failed; predictions will "
                    "be stamped %r and never go stale.",
                    active,
                    UNKNOWN_MODEL_VERSION,
                    exc_info=True,
                )
        return qualify_plugin_model_version(active, version)

    # ------------------------------------------------------------------
    # Public inference methods
    # ------------------------------------------------------------------

    def tag_images(
        self,
        image_paths,
        stop_event=None,
        preloaded_images=None,
        out_raw_scores: dict | None = None,
        engine_override: str | None = None,
        out_failed_paths: set[str] | None = None,
    ) -> dict[str, list[str]]:
        """Tag a batch of images using the active tag plugin.

        The active plugin is read from ``tagger_settings['active_tag_plugin']``
        unless *engine_override* is supplied.  When neither is set, ``'pixlstash_tagger'``
        is used as a fallback.  Passing ``engine_override=''`` or setting
        ``active_tag_plugin`` to ``None`` returns an empty dict (no tagging).

        Args:
            image_paths: Sequence of absolute image/video file paths.
            stop_event: Optional :class:`threading.Event` to interrupt inference.
            preloaded_images: Optional ``{path: PIL.Image}`` map to skip
                re-loading images from disk.
            out_raw_scores: When provided, per-label confidence scores from
                the full-image pass are written here (``{path: {label: float}}``).
                Populated for the PixlStash tagger and for any third-party
                plugin whose :class:`~pixlstash.tagger_plugins.base.TagResult`
                objects carry a confidence; left empty for a plugin that
                reports none (WD14 thresholds internally and reports none).
            engine_override: If given, run this specific plugin instead of the
                configured ``active_tag_plugin``.
            out_failed_paths: When provided, the paths a third-party plugin
                failed on are added here. They are left out of the answer.

        Returns:
            ``{path: [tag, ...]}`` mapping, without the undesired tags. The
            raw scores keep them: they are the model's own calls, not tags.

        Raises:
            RuntimeError: The PixlStash tagger could not be loaded, or the
                active plugin is not installed or does not tag.
            Exception: Whatever a third-party plugin raised while loading, or
                while tagging when it failed on every one of two or more
                pictures.
        """
        return self._drop_undesired(
            self._tag_images_with(
                image_paths,
                stop_event=stop_event,
                preloaded_images=preloaded_images,
                out_raw_scores=out_raw_scores,
                engine_override=engine_override,
                out_failed_paths=out_failed_paths,
            )
        )

    def tag_quality_crops(
        self,
        items,
        stop_event=None,
        out_raw_scores: dict | None = None,
    ) -> dict:
        """Run the custom tagger on pre-cropped face/quality images.

        The crops should already be sized and centred on a face region at the
        custom tagger's native quality-crop resolution.

        Args:
            items: List of ``(key, PIL.Image)`` pairs.
            stop_event: Optional :class:`threading.Event` to interrupt.
            out_raw_scores: If provided, per-label confidence scores are
                written into this dict during the same GPU pass.

        Returns:
            ``{key: [quality_tag, ...]}`` - keys with no matching whitelist
            tags are omitted.
        """
        if not items:
            return {}
        if not self._engine.pixlstash_tagger_service.is_loaded():
            logger.debug("PixlStash tagger not loaded; skipping quality crop pass.")
            return {}
        return self._drop_undesired(
            self._engine.pixlstash_tagger_service.tag_quality_crop_items(
                items,
                stop_event=stop_event,
                threshold_offset=self._threshold_offset,
                out_raw_scores=out_raw_scores,
                image_size=self.pixlstash_tagger_image_size_quality_crop(),
            )
        )

    def score_images_custom(
        self,
        image_paths,
        preloaded_images=None,
        min_confidence: float = 0.05,
    ) -> dict[str, dict[str, float]]:
        """Return raw custom-tagger confidence scores for a list of images.

        Unlike :meth:`tag_images`, this method bypasses the normal threshold
        so that all labels with confidence ≥ *min_confidence* are returned.
        Used by :class:`~pixlstash.tasks.tag_task.TagTask` to populate
        the ``TagPrediction`` table inline during the tagging pass.

        Args:
            image_paths: Sequence of absolute image/video file paths.
            preloaded_images: Optional ``{path: PIL.Image}`` map.
            min_confidence: Labels below this value are discarded.

        Returns:
            ``{path: {label: confidence}}`` for each image.
        """
        from PIL import Image

        if not self._use_pixlstash_tagger:
            return {}
        self._ensure_ready()

        preloaded_map = preloaded_images or {}
        items = []
        for image_path in image_paths:
            path = str(image_path)
            ext = os.path.splitext(path)[1].lower()
            if ext in _VIDEO_EXTS or VideoUtils.is_animated_gif(path):
                frames = VideoUtils.extract_representative_video_frames(path, count=1)
                if not frames:
                    continue
                items.append((path, frames[0].convert("RGB")))
                continue
            try:
                img = preloaded_map.get(path)
                if img is None:
                    img = opaque_rgb(exif_transposed(Image.open(path)))
                items.append((path, img))
            except Exception as exc:
                logger.error("Could not load %s for scoring: %s", path, exc)
        if not items:
            return {}
        return self._engine.pixlstash_tagger_service.score_items(
            items,
            min_confidence=min_confidence,
            image_size=self._engine.pixlstash_tagger_service._image_size_full,
        )

    def score_quality_crops_raw(
        self,
        items,
        stop_event=None,
        min_confidence: float = 0.05,
    ) -> dict[str, dict[str, float]]:
        """Return raw custom-tagger confidence scores for quality-crop images.

        Mirrors :meth:`score_images_custom` but operates on pre-loaded face
        crops at quality-crop resolution.  Used by
        :class:`~pixlstash.tasks.tag_task.TagTask` to give
        quality-crop-detected tags a real confidence score.

        Args:
            items: List of ``(key, PIL.Image)`` pairs already cropped.
            stop_event: Optional :class:`threading.Event` to interrupt.
            min_confidence: Labels below this floor are discarded.

        Returns:
            ``{key: {label: confidence}}`` for each kept label.
        """
        if not items:
            return {}
        if not self._use_pixlstash_tagger:
            return {}
        self._ensure_ready()
        return self._engine.pixlstash_tagger_service.score_items(
            items,
            stop_event=stop_event,
            min_confidence=min_confidence,
            image_size=self.pixlstash_tagger_image_size_quality_crop(),
        )

    def ensure_active_plugin_ready(self, engine_override: str | None = None) -> None:
        """Pre-load the active tag plugin without running inference.

        Mirrors the loading logic in :meth:`tag_images` but stops before
        calling ``plugin.tag_images()``. Call it from the task that runs the
        inference, once the GPU worker has admitted it, so the load is counted
        in that task's lease.

        Args:
            engine_override: If given, pre-load this specific plugin instead
                of the configured ``active_tag_plugin``.

        Raises:
            RuntimeError: The PixlStash tagger could not be loaded, or the
                active plugin is not installed or does not tag.
        """
        active = self.active_plugin_name(engine_override)
        if not active:
            return

        if active == "wd14":
            self._engine.lifecycle.ensure_tagging_ready(
                self._engine.wd14_service,
                self._engine.pixlstash_tagger_service,
                True,
                False,
            )
        elif active == "pixlstash_tagger":
            if not self._engine.lifecycle.ensure_tagging_ready(
                self._engine.wd14_service,
                self._engine.pixlstash_tagger_service,
                False,
                True,
            ):
                raise RuntimeError("The PixlStash tagger could not be loaded")
        else:
            from pixlstash.tagger_plugins.registry import get_tagger_plugin_manager

            mgr = get_tagger_plugin_manager()
            plugin = mgr.get_plugin(active)
            if plugin is None:
                logger.warning(
                    "[TaggingWorkflow] ensure_active_plugin_ready: plugin %r not found",
                    active,
                )
                return
            plugins_cfg = self._tagger_settings.get("plugins", {})
            cfg = plugins_cfg.get(active, {})
            params = {**plugin.default_params(), **cfg.get("params", {})}
            if hasattr(plugin, "setup"):
                plugin.setup(self._engine.device)
            plugin.init(params)

    # ------------------------------------------------------------------
    # Private helpers

    # Built-in plugins handled by this workflow's dedicated code paths.
    # Any other plugin in the registry that supports_tags will go through
    # _tag_images_single_plugin().
    _BUILTIN_TAG_PLUGIN_NAMES = frozenset({"wd14", "pixlstash_tagger"})

    def _drop_undesired(self, results: dict) -> dict:
        """*results* (``{key: [tag, ...]}``) without the undesired tags.

        A tag is compared in the form it is stored in, so the setting's
        ``male focus`` also matches WD14's raw ``male_focus``. Both sides use
        :func:`normalise_tag`, the form the setting is saved in.
        """
        if not self._undesired_tags:
            return results
        return {
            key: [t for t in tags if normalise_tag(t) not in self._undesired_tags]
            for key, tags in results.items()
        }

    def _tag_images_with(
        self,
        image_paths,
        stop_event=None,
        preloaded_images=None,
        out_raw_scores: dict | None = None,
        engine_override: str | None = None,
        out_failed_paths: set[str] | None = None,
    ) -> dict[str, list[str]]:
        """Run :meth:`tag_images`'s plugin, undesired tags included."""
        active = self.active_plugin_name(engine_override)

        if not active:
            return {}

        preloaded_map = preloaded_images or {}

        if active == "wd14":
            self._engine.lifecycle.ensure_tagging_ready(
                self._engine.wd14_service,
                self._engine.pixlstash_tagger_service,
                True,
                False,
            )
            results = self._engine.wd14_service.tag_images(
                image_paths,
                stop_event=stop_event,
                preloaded_map=preloaded_map,
            )
            return merge_video_frame_tags(results)

        if active == "pixlstash_tagger":
            success = self._engine.lifecycle.ensure_tagging_ready(
                self._engine.wd14_service,
                self._engine.pixlstash_tagger_service,
                False,
                True,
            )
            if not success:
                # Not an empty answer: a caller would read that as "no tags"
                # and treat the pictures as done.
                raise RuntimeError("The PixlStash tagger could not be loaded")
            return self._tag_images_custom(
                image_paths,
                stop_event=stop_event,
                preloaded_images=preloaded_map,
                out_raw_scores=out_raw_scores,
            )

        return self._tag_images_single_plugin(
            active,
            image_paths,
            stop_event=stop_event,
            out_raw_scores=out_raw_scores,
            out_failed_paths=out_failed_paths,
        )

    def _active_extra_plugin_vram_mb(
        self, image_count: int, engine_override: str | None = None
    ) -> int:
        """VRAM in MiB the active third-party tag plugin says a batch costs.

        ``0`` when the active tagger is built in, when the plugin declares
        nothing (the base class returns ``0``), or when it raises: the
        caller's own floor then stands, as it did before plugins were asked.

        Args:
            image_count: Pictures in the task, capped here at the plugin's
                own batch size since only one batch is resident at once.
            engine_override: Same meaning as in :meth:`active_plugin_name`.

        Returns:
            The plugin's estimate in MiB, or ``0``.
        """
        from pixlstash.tagger_plugins.registry import get_tagger_plugin_manager

        active = self.active_plugin_name(engine_override)
        if not active or active in self._BUILTIN_TAG_PLUGIN_NAMES:
            return 0
        try:
            plugin = get_tagger_plugin_manager().get_plugin(active)
            if plugin is None:
                return 0
            cfg = self._tagger_settings.get("plugins", {}).get(active, {})
            params = {**plugin.default_params(), **cfg.get("params", {})}
            batch = min(
                max(1, int(image_count or 1)),
                max(1, int(plugin.effective_batch_size(params))),
            )
            return max(0, int(plugin.estimated_vram_mb(batch, params)))
        except Exception:
            logger.exception(
                "Tag plugin %r could not estimate its VRAM for %s picture(s); "
                "charging the default estimate instead.",
                active,
                image_count,
            )
            return 0

    def _tag_images_single_plugin(
        self,
        plugin_name: str,
        image_paths,
        stop_event=None,
        out_raw_scores: dict | None = None,
        out_failed_paths: set[str] | None = None,
    ) -> dict[str, list[str]]:
        """Dispatch tagging to a single named third-party plugin.

        Args:
            plugin_name: The registered plugin name (e.g. ``'joycaption'``).
            image_paths: Sequence of absolute image/video file paths.
            stop_event: Optional :class:`threading.Event` to interrupt.
            out_raw_scores: When provided, the confidences the plugin reported
                are written here as ``{path: {tag: float}}``.  A plugin that
                returns ``TagResult.confidence=None`` contributes nothing, so
                the caller cannot tell "no confidence" from "scored zero".
            out_failed_paths: When provided, the paths the plugin failed on
                are added here: it answered ``None``, or raised on that
                picture alone.

        Returns:
            ``{path: [tag, ...]}``, without the pictures that failed.

        Raises:
            RuntimeError: No plugin of that name is loaded, it does not tag,
                or it answered ``None`` for every one of two or more pictures.
            Exception: Whatever the plugin raised while loading, or on every
                one of two or more pictures. Then the plugin is at fault
                rather than the pictures.
        """
        from pixlstash.tagger_plugins.registry import get_tagger_plugin_manager

        mgr = get_tagger_plugin_manager()
        plugin = mgr.get_plugin(plugin_name)
        if plugin is None or not plugin.supports_tags:
            # Not an empty answer: the pictures would keep their pending mark,
            # and the finder, which pauses only on a failure, would hand them
            # out on every sweep. The registry loads once, so this lasts until
            # a restart or another tagger is picked.
            raise RuntimeError(
                f"Tagger plugin {plugin_name!r} is not installed or does not "
                "support tags"
            )

        plugins_cfg = self._tagger_settings.get("plugins", {})
        cfg = plugins_cfg.get(plugin_name, {})
        params = {**plugin.default_params(), **cfg.get("params", {})}

        try:
            if hasattr(plugin, "setup"):
                plugin.setup(self._engine.device)
            plugin.init(params)
            raw = self._call_plugin_tagger(
                plugin, plugin_name, image_paths, params, stop_event
            )
        except ModuleNotFoundError as exc:
            # A missing optional dependency (e.g. bitsandbytes) means this plugin
            # can never succeed in the current environment.  Return an empty-but-
            # present result for every requested path so that TagTask calls
            # _add_tags_bulk and removes the __tag:<plugin> sentinel; without this
            # the finder would keep re-queuing the same pictures indefinitely.
            logger.error(
                "[TaggingWorkflow] Plugin %r requires '%s' which is not installed. "
                "Install it with: pip install %s\n"
                "Clearing sentinels for %d picture(s) to prevent infinite retries.",
                plugin_name,
                exc.name,
                exc.name,
                len(image_paths),
            )
            return {str(p): [] for p in image_paths}
        # SystemExit too, so a plugin that quits is logged with its name like
        # one that raises. The task runner fails the task for either.
        except (Exception, SystemExit):
            logger.exception(
                "[TaggingWorkflow] Plugin %r failed during tag_images.", plugin_name
            )
            raise

        combined: dict[str, list[str]] = {}
        failed: set[str] = set()
        for path, tag_results in raw.items():
            path_str = str(path)
            if tag_results is None:
                failed.add(path_str)
                continue
            combined[path_str] = sorted(tr.tag for tr in tag_results)
            if out_raw_scores is not None:
                scores = {
                    tr.tag: float(tr.confidence)
                    for tr in tag_results
                    if tr.confidence is not None
                }
                if scores:
                    out_raw_scores[path_str] = scores
        if failed:
            # Of the whole batch: a stop leaves pictures the plugin never saw.
            if len(failed) == len(image_paths) > 1:
                raise RuntimeError(
                    f"Tagger plugin {plugin_name!r} failed on all {len(failed)} "
                    "pictures of a batch"
                )
            logger.warning(
                "[TaggingWorkflow] Plugin %r could not tag %d of %d picture(s): %s",
                plugin_name,
                len(failed),
                len(image_paths),
                sorted(failed),
            )
            if out_failed_paths is not None:
                out_failed_paths |= failed
        return combined

    def _call_plugin_tagger(
        self, plugin, plugin_name: str, image_paths, params: dict, stop_event
    ) -> dict:
        """Run the loaded *plugin* on *image_paths*, one by one if the batch fails.

        One picture a plugin cannot take fails the whole call, so the others
        are asked for again alone.

        Returns:
            The plugin's answer, with ``None`` for each picture it raised on.

        Raises:
            Exception: The plugin's own error, when it ran out of GPU memory,
                misses a module, or raised on every one of two or more pictures.
        """
        try:
            return plugin.tag_images(
                image_paths, parameters=params, stop_event=stop_event
            )
        except Exception as exc:
            if isinstance(exc, ModuleNotFoundError) or is_vram_oom(exc):
                raise
            logger.warning(
                "[TaggingWorkflow] Plugin %r failed on a batch of %d picture(s).",
                plugin_name,
                len(image_paths),
                exc_info=True,
            )
            if len(image_paths) == 1:
                return {image_paths[0]: None}
        raw: dict = {}
        last_error: Exception | None = None
        for path in image_paths:
            if stop_event is not None and stop_event.is_set():
                return raw
            try:
                raw.update(
                    plugin.tag_images([path], parameters=params, stop_event=stop_event)
                )
            except Exception as exc:
                if is_vram_oom(exc):
                    raise
                logger.warning(
                    "[TaggingWorkflow] Plugin %r failed on %s alone: %s",
                    plugin_name,
                    path,
                    exc,
                )
                raw[path] = None
                last_error = exc
        # Of the whole batch: a stop leaves pictures the plugin never saw.
        if (
            last_error is not None
            and len(raw) == len(image_paths)
            and all(tags is None for tags in raw.values())
        ):
            raise last_error
        return raw

    # ------------------------------------------------------------------

    def _ensure_ready(self) -> bool:
        """Ensure tagging models are loaded.

        Returns:
            ``True`` when the PixlStash tagger is usable after this call,
            ``False`` if loading failed (caller should skip PixlStash tagger inference).
        """
        success = self._engine.lifecycle.ensure_tagging_ready(
            self._engine.wd14_service,
            self._engine.pixlstash_tagger_service,
            self._use_wd14,
            self._use_pixlstash_tagger,
        )
        if not success:
            return False
        return self._use_pixlstash_tagger

    def _tag_images_custom(
        self,
        image_paths,
        stop_event=None,
        preloaded_images=None,
        out_raw_scores: dict | None = None,
    ) -> dict[str, list[str]]:
        """Run the custom tagger on full images and return per-image tag lists."""
        if not self._engine.pixlstash_tagger_service.is_loaded():
            logger.warning(
                "PixlStash tagger not available; skipping PixlStash tagger tags."
            )
            return {}

        preloaded_map = preloaded_images or {}
        items = []
        for image_path in image_paths:
            if stop_event is not None and stop_event.is_set():
                logger.info("Tagging interrupted by stop event.")
                break
            path = str(image_path)
            try:
                path_items = tagger_items(path, preloaded_map.get(path))
            except Exception as exc:
                logger.error("Could not load image %s: %s", path, exc)
                continue
            if not path_items:
                logger.error("No frames extracted from video: %s", path)
                continue
            items.extend(path_items)

        if not items:
            return {}

        if out_raw_scores is not None:
            tags_by_key, scores_by_key = (
                self._engine.pixlstash_tagger_service.tag_and_score_items(
                    items,
                    stop_event=stop_event,
                    threshold_offset=self._threshold_offset,
                    threshold=None,
                    image_size=self._engine.pixlstash_tagger_service._image_size_full,
                    pass_name="full_images",
                )
            )
            for key, scores in scores_by_key.items():
                orig = key.split("#frame")[0] if "#frame" in key else key
                existing = out_raw_scores.get(orig, {})
                for label, conf in scores.items():
                    if conf > existing.get(label, 0.0):
                        existing[label] = conf
                out_raw_scores[orig] = existing
        else:
            tags_by_key = self._engine.pixlstash_tagger_service.tag_items(
                items,
                stop_event=stop_event,
                threshold_offset=self._threshold_offset,
                threshold=None,
                image_size=self._engine.pixlstash_tagger_service._image_size_full,
                pass_name="full_images",
            )

        return merge_video_frame_tags(tags_by_key)

    # ──── VRAM / batch-sizing ────────────────────────────────────────────────

    def _max_concurrent_images(self) -> int:
        """Maximum image concurrency for this engine's device.

        Delegates rather than deciding. This was a second ``== "cuda"`` ladder
        with the opposite polarity to the engine's ``== "cpu"`` one, so the two
        disagreed about every device neither of them named - the engine handed
        a non-CUDA accelerator the 64-image GPU branch while this handed it the
        8-image CPU one.
        """
        return self._engine.max_concurrent_images()

    def _vram_limited_batch_cap(self, base_mb: int, per_item_mb: int) -> int:
        """Delegate VRAM-based batch cap to the engine's budget."""
        return self._engine.vram_budget.limited_batch_cap(base_mb, per_item_mb)

    def effective_wd14_batch_size(self) -> int:
        """Effective WD14 batch size subject to ONNX capacity and VRAM budget."""
        return self._wd14_batch_size(self._engine.wd14_service.batch_capacity())

    def _wd14_batch_size(self, onnx_cap: int) -> int:
        """WD14 batch size for a model that takes *onnx_cap* images at once."""
        max_concurrent = max(1, int(self._max_concurrent_images()))
        wd14_batch = min(max_concurrent, onnx_cap)
        if is_accelerated(self._engine.device):
            wd14_batch = min(
                wd14_batch,
                self._vram_limited_batch_cap(
                    base_mb=WD14_BASE_MB, per_item_mb=WD14_PER_ITEM_MB
                ),
            )
        return max(1, int(wd14_batch))

    def effective_pixlstash_tagger_batch_size(self) -> int:
        # WD14 is the conservative bound; both taggers share the same limit.
        return self.effective_wd14_batch_size()

    def _pixlstash_tagger_memory_model(self) -> tuple[int, int]:
        """Return ``(base_mb, per_item_mb)`` for the tagger on this device.

        Two device models, not one. The CUDA pair is the figure the tagger has
        always used; the MPS pair is sized for Apple Silicon's unified memory
        (see ``vram_budget.py`` for how it was derived), and differs enough
        (450 + 340n against 700 + 90n) that reusing either for the other would
        misprice the batch.

        The MPS per-item figure also follows the dtype, because the tagger runs
        fp16 there and that lowers the per-image cost - which is most of why
        fp16 was adopted on MPS at all.

        Returns:
            Base footprint and per-image cost in MiB.
        """
        if normalise_device(self._engine.device) == MPS:
            per_item = (
                PIXLSTASH_TAGGER_MPS_PER_ITEM_FP16_MB
                if supports_fp16(self._engine.device)
                else PIXLSTASH_TAGGER_MPS_PER_ITEM_MB
            )
            return PIXLSTASH_TAGGER_MPS_BASE_MB, per_item
        return PIXLSTASH_TAGGER_CUDA_BASE_MB, PIXLSTASH_TAGGER_CUDA_PER_ITEM_MB

    def suggested_task_size(self) -> int:
        """VRAM-budget-aware batch size for a TagTask run.

        Uses the tightest cap across enabled taggers.  When only the custom
        tagger is active the WD14 cap would be overly conservative.  Extra
        plugins (e.g. JoyCaption) that report a preferred batch size via
        ``effective_batch_size()`` are also respected so that the task manager
        shows incremental progress instead of a single jump at task completion.
        """
        max_concurrent = max(1, int(self._max_concurrent_images()))
        # Any accelerator, not CUDA alone: on unified memory the budget is the
        # only thing standing between a batch estimate and the machine's RAM,
        # and this gate used to switch it off there entirely.
        if is_accelerated(self._engine.device):
            if self._use_wd14:
                max_concurrent = min(
                    max_concurrent,
                    self._vram_limited_batch_cap(
                        base_mb=WD14_BASE_MB, per_item_mb=WD14_PER_ITEM_MB
                    ),
                )
            if self._use_pixlstash_tagger:
                base_mb, per_item_mb = self._pixlstash_tagger_memory_model()
                max_concurrent = min(
                    max_concurrent,
                    self._vram_limited_batch_cap(
                        base_mb=base_mb, per_item_mb=per_item_mb
                    ),
                )
        # Cap by any extra plugin's preferred batch size so each TagTask covers
        # exactly one inference batch, giving fine-grained progress updates.
        try:
            from pixlstash.tagger_plugins.registry import get_tagger_plugin_manager

            mgr = get_tagger_plugin_manager()
            plugins_cfg = self._tagger_settings.get("plugins", {})
            for plugin in mgr.get_all_plugins():
                if not plugin.supports_tags:
                    continue
                if plugin.name in self._BUILTIN_TAG_PLUGIN_NAMES:
                    continue
                cfg = plugins_cfg.get(plugin.name, {})
                if not cfg.get("enabled", False):
                    continue
                try:
                    params = {**plugin.default_params(), **cfg.get("params", {})}
                    plugin_batch = plugin.effective_batch_size(params)
                except (Exception, SystemExit):
                    # SystemExit too: the tagging finders call this on the
                    # WorkPlanner thread. Caught here, a plugin's sys.exit()
                    # costs only its batch size, not the finder's turn.
                    logger.exception(
                        "Tag plugin %r could not give its batch size; sizing "
                        "tag batches without it.",
                        plugin.name,
                    )
                    continue
                if plugin_batch > 1:
                    max_concurrent = min(max_concurrent, plugin_batch)
        except Exception:
            logger.exception(
                "Failed to query extra tag plugins for batch sizing; ignoring."
            )
        return max(1, max_concurrent)

    def estimated_vram_mb(self, image_count: int) -> int:
        """Total VRAM estimate (including model base) for *image_count* images."""
        image_count = max(1, int(image_count or 1))
        candidates = [1200]
        if self._use_wd14:
            wd14_batch = min(self.effective_wd14_batch_size(), image_count)
            candidates.append(WD14_BASE_MB + WD14_PER_ITEM_MB * wd14_batch)
        if self._use_pixlstash_tagger:
            custom_batch = min(
                self.effective_pixlstash_tagger_batch_size(), image_count
            )
            candidates.append(700 + 90 * custom_batch)
        candidates.append(self._active_extra_plugin_vram_mb(image_count))
        return int(max(candidates))

    def estimated_incremental_vram_mb(
        self, image_count: int, engine_override: str | None = None
    ) -> int:
        """VRAM *image_count* images add to what the card already holds.

        The activations, plus the weights of a built-in tagger that is not
        loaded: the task loads it after admission, so NVML cannot show it yet.

        Args:
            image_count: Pictures in the task.
            engine_override: The plugin the task runs instead of the configured
                one, as in :meth:`active_plugin_name`.
        """
        image_count = max(1, int(image_count or 1))
        use_wd14 = self._use_wd14
        use_pixlstash_tagger = self._use_pixlstash_tagger
        if engine_override is not None:
            use_wd14 = engine_override == "wd14"
            use_pixlstash_tagger = engine_override == "pixlstash_tagger"
        candidates = [256]
        if use_wd14:
            loaded = self._engine.wd14_service.is_loaded()
            # Only a loaded model knows its batch dimension (it says 1 before),
            # so until then assume it takes as many as the budget allows.
            wd14_batch = min(
                self.effective_wd14_batch_size()
                if loaded
                else self._wd14_batch_size(image_count),
                image_count,
            )
            candidates.append(
                (0 if loaded else WD14_BASE_MB) + WD14_PER_ITEM_MB * wd14_batch
            )
        if use_pixlstash_tagger:
            custom_batch = min(
                self.effective_pixlstash_tagger_batch_size(), image_count
            )
            loaded = self._engine.pixlstash_tagger_service.is_loaded()
            candidates.append(
                (0 if loaded else PIXLSTASH_TAGGER_CUDA_BASE_MB)
                + PIXLSTASH_TAGGER_CUDA_PER_ITEM_MB * custom_batch
            )
        # A plugin's figure is its whole cost, weights included, so while its
        # model is resident this over-charges - the safe direction.
        candidates.append(
            self._active_extra_plugin_vram_mb(image_count, engine_override)
        )
        return int(max(candidates))
