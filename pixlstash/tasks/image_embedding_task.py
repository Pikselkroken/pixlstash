import hashlib
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from typing import Optional

import numpy as np
import requests
from PIL import Image
from sqlalchemy import bindparam, func, or_, update
from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.native import libpixlstash
from pixlstash.db_models import Picture, PictureLikenessQueue
from pixlstash.services.builtin_models import builtin_model_dir
from pixlstash.services.model_mover import discard_partial
from pixlstash.tagger_plugins.clip_service import CLIP_MODEL_NAME

from pixlstash.utils.atomic_write import replace_file
from pixlstash.utils.image_processing.colour_check import needs_opaque_rgb
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.image_processing.transparency import opaque_rgb
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.path_utils import require_regular_file
from pixlstash.utils.torch_checkpoint import CheckpointError, read_state_dict
from pixlstash.utils.vram_utils import is_vram_oom
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import BaseTask, QueueType, TaskPriority
from pixlstash.utils.service.scope_table import without_ids


logger = get_logger(__name__)


class AestheticHead:
    """The aesthetic predictor: one linear layer over a CLIP image embedding.

    Args:
        weight: ``(1, dim)`` weights of the layer.
        bias: ``(1,)`` bias of the layer.
    """

    def __init__(self, weight: np.ndarray, bias: np.ndarray) -> None:
        self._weight = np.asarray(weight, dtype=np.float32)
        self._bias = np.asarray(bias, dtype=np.float32)

    @classmethod
    def from_state_dict(cls, state: dict, dim: int) -> "AestheticHead":
        """The head stored in a ``torch.nn.Linear(dim, 1)`` state dict.

        Raises:
            CheckpointError: The state dict is not that layer's.
        """
        weight, bias = state.get("weight"), state.get("bias")
        if set(state) != {"weight", "bias"} or (
            weight.shape != (1, dim) or bias.shape != (1,)
        ):
            raise CheckpointError(
                f"expected the weight (1, {dim}) and bias (1,) of one linear "
                f"layer, found { {k: v.shape for k, v in state.items()} }"
            )
        return cls(weight, bias)

    def __call__(self, embeddings: np.ndarray) -> np.ndarray:
        """One score per row of *embeddings*, as a 1-D float32 array."""
        rows = np.asarray(embeddings, dtype=np.float32).reshape(
            -1, self._weight.shape[1]
        )
        return rows @ self._weight[0] + self._bias[0]


class EmbeddingBackendError(RuntimeError):
    """CLIP can embed nothing: it did not load, or it failed on every picture
    of a batch of two or more, each one on its own.

    The finder pauses embedding on this error only. Any other failure belongs
    to the batch, and only the batch is set aside.
    """


class ImageEmbeddingTask(BaseTask):
    """Task for generating image embeddings and aesthetic scores for one batch."""

    BATCH_SIZE = 128
    BACKEND_ERROR_LOG_INTERVAL_SECONDS = 60
    #: A batch slower than this logs its [EMBED_TIMING] line at INFO instead of
    #: DEBUG. Same threshold as FaceExtractionTask.SLOW_BATCH_LOG_S.
    SLOW_BATCH_LOG_S = 5.0

    # `filename`, not `path`. This table used to hold absolute paths built at
    # import time from a second copy of the download folder's location, which is
    # what stopped the folder from being relocatable at all: the shelf would have
    # declared the new location while this table kept naming the old one, so a
    # scorer that had just been moved would be downloaded again. The folder is
    # asked for at use time instead - see `_aesthetic_config`.
    AESTHETIC_MODELS = {
        "ViT-L-14": {
            "url": "https://github.com/christophschuhmann/improved-aesthetic-predictor/raw/61f2f07a2b16be5ffb40a10ba5adae4a74c9d0d9/sac%2Blogos%2Bava1-l14-linearMSE.pth",
            "filename": "sac+logos+ava1-l14-linearMSE.pth",
            "dim": 768,
            "sha256": "21dd590f3ccdc646f0d53120778b296013b096a035a2718c9cb0d511bff0f1e0",
        },
        "ViT-B-32": {
            "url": "https://raw.githubusercontent.com/LAION-AI/aesthetic-predictor/814214009feff106add4bb983807704ccdd5a0db/sa_0_4_vit_b_32_linear.pth",
            "filename": "sa_0_4_vit_b_32_linear.pth",
            "dim": 512,
            "sha256": "c7b14cead230694acc7b9447974d3cad78003c72da032e402a303b6c2429e85f",
        },
    }
    AESTHETIC_SUPPORTED_CLIP = set(AESTHETIC_MODELS.keys())
    # A scorer download longer than this many bytes is refused. The larger of
    # the two scorer files is about 4 MB.
    AESTHETIC_MAX_BYTES = 16 * 1024 * 1024
    # How long a scorer that failed to load is left before it is tried again.
    AESTHETIC_RETRY_AFTER_FAILURE_S = 300.0

    _aesthetic_model = None
    _aesthetic_disabled: Optional[bool] = None
    # time.monotonic() before which a failed scorer load is not tried again.
    _aesthetic_retry_at = 0.0

    def __init__(self, database, clip_workflow, batch: list):
        """
        Args:
            clip_workflow: A :class:`~pixlstash.inference.workflows.clip_embedding.ClipEmbeddingWorkflow`
                instance used for CLIP inference, or ``None`` when no tagger is
                available.
            batch: List of ``(picture_id, file_path)`` pairs pre-fetched by the
                finder.  Images are loaded from disk in ``on_queued()`` so that
                I/O overlaps with the previous task's GPU inference.
        """
        picture_ids = [pid for pid, _ in (batch or [])]
        super().__init__(
            task_type="ImageEmbeddingTask",
            params={
                "picture_ids": picture_ids,
                "batch_size": len(picture_ids),
            },
        )
        self._db = database
        self._clip_workflow = clip_workflow
        self._batch = batch or []
        self._last_backend_error_log_at = 0.0
        # Pictures CLIP gave a NaN or infinite vector for, or could not embed
        # even alone; the finder leaves them out for the rest of the session.
        self._non_finite_pids: set[int] = set()
        self._unembeddable_pids: set[int] = set()

        # Preloading state - pictures read in on_queued() so the reads
        # overlap with the previous task's GPU inference. One entry per
        # picture, per frame for a video: (pid, file_path, input, dhash),
        # with CLIP's (3, 224, 224) input, or None for a picture that did not
        # decode. No decoded picture is held (#2748).
        self._preloaded_images: list = []
        self._preload_lock = threading.Lock()
        self._preload_thread: threading.Thread | None = None
        self._preload_cancel = libpixlstash.Cancel()

        if ImageEmbeddingTask._aesthetic_disabled is None:
            ImageEmbeddingTask._aesthetic_disabled = self._aesthetic_config() is None

    def on_queued(self) -> None:
        if self._preload_thread is not None and self._preload_thread.is_alive():
            return
        self._preload_cancel.clear()
        self._preload_thread = threading.Thread(
            target=self._preload_images_task,
            name=f"EmbedPreload-{self.id[:8]}",
            daemon=True,
        )
        self._preload_thread.start()

    def on_cancel(self) -> None:
        self._preload_cancel.set()
        if self._preload_thread is not None:
            self._preload_thread.join(timeout=10)

    _PRELOAD_WORKERS = 4

    def _preload_images_task(self) -> None:
        """Read the batch and prepare it for CLIP, off the GPU worker.

        libpixlstash decodes each picture once, without the GIL, and gives
        CLIP's input and the perceptual hash of the full frame. Measured on
        the GPU worker instead, that CPU work was 4 s of a 4.2 s batch of 128;
        the forward pass is a tenth of a second. Videos and animated GIFs are
        read frame by frame here, and their frames prepared the same way. So is
        a picture whose colours libpixlstash would get wrong.

        A picture that was being read when PixlStash crashed is read alone.
        """
        image_root = self._db.image_root
        markers = self._db.crash_markers
        stills: list[int] = []
        frames: list[int] = []
        alone: list[int] = []
        prepared: dict[int, list] = {}
        for index, (pid, file_path) in enumerate(self._batch):
            full_path = os.path.join(image_root, file_path)
            if markers.is_held(file_path):
                self._db.unprocessable_images.mark_unprocessable(
                    pid,
                    full_path,
                    reason="PixlStash crashed twice while reading it, the second "
                    "time reading nothing else",
                )
                prepared[index] = [(pid, file_path, None, None)]
            elif VideoUtils.is_video_file(full_path) or full_path.lower().endswith(
                ".gif"
            ):
                # Whether a GIF is animated is native code's answer too, so it
                # is asked under the GIF's own marker.
                frames.append(index)
            elif markers.is_suspect(file_path):
                alone.append(index)
            else:
                stills.append(index)
        for group in [stills, *([index] for index in alone)]:
            if not group or self._preload_cancel.is_set():
                continue
            pictures = [self._batch[index] for index in group]
            file_paths = [file_path for _pid, file_path in pictures]
            with markers.reading(file_paths, self._preload_cancel):
                prepared.update(zip(group, self._preload_stills(pictures)))
        if frames:
            with ThreadPoolExecutor(
                max_workers=min(self._PRELOAD_WORKERS, len(frames))
            ) as pool:
                for index, entries in zip(
                    frames,
                    pool.map(lambda i: self._preload_frames(*self._batch[i]), frames),
                ):
                    prepared[index] = entries
        preloaded = [entry for index in sorted(prepared) for entry in prepared[index]]
        with self._preload_lock:
            self._preloaded_images = preloaded
        logger.debug(
            "[EMBED_PRELOAD] task_id=%s preloaded=%d/%d",
            self.id,
            sum(1 for entry in preloaded if entry[2] is not None),
            len(self._batch),
        )

    def _preload_stills(self, pictures: list) -> list[list]:
        """The preload entries of each of *pictures*, in order.

        The caller holds their crash marker. The headers are read under it too:
        Pillow reads some of them in C.
        """
        paths = [os.path.join(self._db.image_root, path) for _pid, path in pictures]
        plain: list[int] = []
        shown: list[int] = []
        for index, path in enumerate(paths):
            (shown if needs_opaque_rgb(path) else plain).append(index)
        inputs, hashes, errors = libpixlstash.clip_prepare_files(
            [paths[index] for index in plain],
            workers=min(self._PRELOAD_WORKERS, len(pictures)),
            cancel=self._preload_cancel,
        )
        with ThreadPoolExecutor(max_workers=self._PRELOAD_WORKERS) as pool:
            entries = pool.map(lambda i: self._preload_shown(*pictures[i]), shown)
            prepared = dict(zip(shown, entries))
        for place, index in enumerate(plain):
            pid, file_path = pictures[index]
            if place in errors:
                prepared[index] = self._read_failed(pid, file_path, errors[place])
                continue
            self._db.unprocessable_images.read_succeeded(pid)
            prepared[index] = [(pid, file_path, inputs[place], hashes[place])]
        return [prepared[index] for index in range(len(pictures))]

    def _preload_shown(self, pid: int, file_path: str) -> list:
        """The preload entry of a picture that needs :func:`opaque_rgb`.

        The caller holds its crash marker.
        """
        if self._preload_cancel.is_set():
            return []
        full_path = os.path.join(self._db.image_root, file_path)
        try:
            require_regular_file(full_path)
            with Image.open(full_path) as img:
                pixels = np.asarray(opaque_rgb(exif_transposed(img), source=full_path))
            inputs, hashes, errors = libpixlstash.clip_prepare_frames(
                [pixels], threads=1
            )
            if errors:
                raise errors[0]
        except Exception as exc:
            return self._read_failed(pid, file_path, exc)
        self._db.unprocessable_images.read_succeeded(pid)
        return [(pid, file_path, inputs[0], hashes[0])]

    def _preload_frames(self, pid: int, file_path: str) -> list:
        """The preload entries of a video or a GIF, one per frame.

        A GIF that is not animated is prepared like any other still.
        """
        if self._preload_cancel.is_set():
            return []
        full_path = os.path.join(self._db.image_root, file_path)
        try:
            with self._db.crash_markers.reading([file_path], self._preload_cancel):
                if not VideoUtils.is_multiframe_file(full_path):
                    return self._preload_stills([(pid, file_path)])[0]
                frames = VideoUtils.extract_representative_video_frames(
                    full_path, count=3
                )
                if not frames:
                    # OpenCV answers a video it cannot open with no frames, not
                    # an error. Raised here, it is judged below like a read that
                    # raises, by the read error if there is one.
                    ImageUtils.require_readable(full_path)
                    raise ValueError("no frames could be read")
                inputs, hashes, errors = libpixlstash.clip_prepare_frames(
                    [np.asarray(frame.convert("RGB")) for frame in frames],
                    threads=1,
                )
            if errors:
                raise next(iter(errors.values()))
        except Exception as exc:
            return self._read_failed(pid, file_path, exc)
        self._db.unprocessable_images.read_succeeded(pid)
        return [(pid, file_path, inputs[i], hashes[i]) for i in range(len(frames))]

    def _read_failed(self, pid: int, file_path: str, exc: BaseException) -> list:
        """The preload entries of a picture whose read or decode raised *exc*.

        A file the machine cannot read just now, MemoryError included, is
        left out of the batch, so nothing is written or marked and it is read
        again later, a few times at most. So is a picture a cancelled batch
        did not reach. Anything else is held as undecodable.
        """
        if isinstance(exc, libpixlstash.Cancelled):
            return []
        if self._db.unprocessable_images.retry_after_read_error(pid, file_path, exc):
            return []
        if isinstance(exc, libpixlstash.InternalError):
            logger.error(
                "EmbedPreload: libpixlstash failed on %s, which is held as "
                "undecodable until the file changes: %s",
                file_path,
                exc,
            )
        else:
            logger.debug("EmbedPreload: failed to load %s: %s", file_path, exc)
        return [(pid, file_path, None, None)]

    def _wait_for_preload(self) -> list:
        if self._preload_thread is not None:
            self._preload_thread.join()
        with self._preload_lock:
            return list(self._preloaded_images)

    @property
    def priority(self) -> TaskPriority:
        return TaskPriority.MEDIUM

    @property
    def queue_type(self) -> QueueType:
        return QueueType.GPU

    def estimated_vram_mb(self) -> int:
        if self._clip_workflow is None:
            return 0
        try:
            return max(0, self._clip_workflow.estimated_vram_mb(len(self._batch)))
        except Exception as exc:
            logger.debug(
                "ImageEmbeddingTask: VRAM estimate failed for %d image(s); "
                "assuming 0: %s",
                len(self._batch),
                exc,
            )
            return 0

    @classmethod
    def _aesthetic_config(cls):
        """The scorer for the active CLIP model, with its path resolved now.

        ``path`` is joined here rather than stored in the table so it follows a
        relocation of the download folder: every reader of the folder asks
        :func:`builtin_model_dir`, which is what makes the folder movable.
        """
        config = cls.AESTHETIC_MODELS.get(CLIP_MODEL_NAME)
        if config is None:
            return None
        return {
            **config,
            "path": os.path.join(builtin_model_dir(), config["filename"]),
        }

    @classmethod
    def _is_aesthetic_disabled(cls):
        """Whether pictures are embedded without a score now: the CLIP model
        has no scorer, or a failed scorer load is waiting to be tried again."""
        if cls._aesthetic_disabled is None:
            cls._aesthetic_disabled = cls._aesthetic_config() is None
        return (
            bool(cls._aesthetic_disabled) or time.monotonic() < cls._aesthetic_retry_at
        )

    @classmethod
    def count_remaining(
        cls,
        session: Session,
        aesthetic_disabled: Optional[bool] = None,
        suppressed_ids: Optional[set] = None,
    ) -> int:
        """Count pictures needing image embedding or aesthetic score work.

        *suppressed_ids* - pictures whose file cannot be decoded (issue #585) -
        are excluded so progress does not stall at a non-zero "remaining" that can
        never drain.
        """
        if aesthetic_disabled is None:
            aesthetic_disabled = cls._is_aesthetic_disabled()

        # Each arm has its own partial index (ix_picture_image_embedding_missing,
        # ix_picture_aesthetic_score_missing); SQLite serves the OR from both.
        missing_embedding = Picture.image_embedding.is_(None)
        if aesthetic_disabled:
            condition = missing_embedding
        else:
            condition = or_(
                missing_embedding,
                Picture.aesthetic_score.is_(None),
            )
        stmt = select(func.count()).select_from(Picture).where(condition)
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        result = session.exec(stmt).one()
        if isinstance(result, tuple):
            return result[0]
        return result or 0

    @classmethod
    def fetch_work(
        cls,
        session: Session,
        aesthetic_disabled: Optional[bool] = None,
        limit: Optional[int] = None,
        suppressed_ids: Optional[set] = None,
    ):
        """Fetch pictures needing image embedding or aesthetic score work.

        *suppressed_ids* - undecodable pictures (issue #585) - are excluded from
        the candidate window so a handful of corrupt files cannot crowd out real
        work and stall the finder.
        """
        if aesthetic_disabled is None:
            aesthetic_disabled = cls._is_aesthetic_disabled()

        # Each arm has its own partial index (ix_picture_image_embedding_missing,
        # ix_picture_aesthetic_score_missing); SQLite serves the OR from both.
        missing_embedding = Picture.image_embedding.is_(None)
        if aesthetic_disabled:
            condition = missing_embedding
        else:
            condition = or_(
                missing_embedding,
                Picture.aesthetic_score.is_(None),
            )

        # width and height size the batch (#2750); the finder hands the task
        # (id, file_path) pairs.
        stmt = select(
            Picture.id, Picture.file_path, Picture.width, Picture.height
        ).where(condition)
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        stmt = stmt.limit(int(limit or cls.BATCH_SIZE))
        return session.exec(stmt).all()

    @classmethod
    def release_models(cls):
        cls._aesthetic_model = None

    def _build_failure_updates(self, pids: set[int]):
        # NULL embedding = "select me again next sweep"; the registry, not the
        # column, is what keeps an undecodable picture out of the finder.
        score = None if self._is_aesthetic_disabled() else -1.0
        return [(pid, None, score, None) for pid in pids]

    def _mark_decode_failures(self, pids: set[int], batch_files: dict) -> None:
        """Suppress pictures that genuinely could not be decoded (issue #585).

        Only the pids whose image failed to open/decode are passed here - never a
        transient inference failure (CLIP/GPU OOM), which must keep retrying. A
        failed picture keeps a NULL embedding, which ``fetch_work`` treats as
        still-missing, so without this a corrupt image is re-selected every sweep.
        A file whose folder is gone cannot be stat'd to pin that mark to, so it
        is held as unreachable instead.
        """
        registry = getattr(self._db, "unprocessable_images", None)
        if registry is None or not pids:
            return
        image_root = getattr(self._db, "image_root", "") or ""
        for pid in pids:
            file_path = batch_files.get(pid)
            if not file_path:
                continue
            path = ImageUtils.resolve_picture_path(image_root, str(file_path))
            if not registry.mark_unreachable(pid, str(path)):
                registry.mark_unprocessable(
                    pid, path, reason="image could not be decoded"
                )

    def _ensure_clip_ready(self) -> bool:
        if self._clip_workflow is None:
            logger.error(
                "ImageEmbeddingTask: ClipEmbeddingWorkflow not available for CLIP embeddings."
            )
            return False

        for attempt in range(1, 4):
            try:
                self._clip_workflow.ensure_ready()
                if self._clip_workflow.is_ready():
                    return True
            except Exception as exc:
                logger.warning(
                    "ImageEmbeddingTask: CLIP init attempt %s/3 failed: %s",
                    attempt,
                    exc,
                )
                if attempt < 3:
                    time.sleep(1.0)

        logger.error(
            "ImageEmbeddingTask: CLIP model unavailable after retries; embeddings cannot be generated."
        )
        return False

    def _ensure_model(self):
        if ImageEmbeddingTask._aesthetic_model is not None:
            return
        if self._is_aesthetic_disabled():
            return

        if CLIP_MODEL_NAME not in self.AESTHETIC_SUPPORTED_CLIP:
            logger.info(
                "ImageEmbeddingTask: Aesthetic model disabled for CLIP model '%s'.",
                CLIP_MODEL_NAME,
            )
            ImageEmbeddingTask._aesthetic_disabled = True
            return

        config = self._aesthetic_config()
        if not config:
            logger.info(
                "ImageEmbeddingTask: No aesthetic model config for CLIP model '%s'.",
                CLIP_MODEL_NAME,
            )
            ImageEmbeddingTask._aesthetic_disabled = True
            return

        try:
            model_path = config["path"]
            model_url = config["url"]
            model_dim = config["dim"]

            if not os.path.exists(model_path):
                logger.info("Downloading aesthetic model from %s...", model_url)
                os.makedirs(os.path.dirname(model_path), exist_ok=True)
                cap = self.AESTHETIC_MAX_BYTES
                with requests.get(model_url, timeout=30, stream=True) as response:
                    response.raise_for_status()
                    # One byte past the cap tells a larger body from one at it.
                    body = response.raw.read(cap + 1, decode_content=True)
                if len(body) > cap:
                    raise ValueError(f"{model_url} sent more than {cap} bytes.")
                # Renamed into place, so a cut-off write never leaves a short
                # file under the scorer's name.
                partial = f"{model_path}.partial"
                try:
                    with open(partial, "wb") as file_handle:
                        file_handle.write(body)
                    replace_file(partial, model_path)
                except OSError:
                    # A full disk would otherwise keep the cut-off file.
                    discard_partial(partial)
                    raise

            with open(model_path, "rb") as file_handle:
                weights = file_handle.read()
            actual = hashlib.sha256(weights).hexdigest()
            if actual != config["sha256"]:
                os.remove(model_path)
                raise ValueError(
                    f"{model_path} has SHA-256 {actual}, not the pinned "
                    f"{config['sha256']}; it is deleted and downloaded again."
                )
            # Read from the bytes that were checked, not from the path again.
            # The reader resolves only the names a state dict of tensors uses,
            # so the file cannot call code (see utils/torch_checkpoint.py).
            model = AestheticHead.from_state_dict(read_state_dict(weights), model_dim)
            ImageEmbeddingTask._aesthetic_model = model
            logger.info("ImageEmbeddingTask: Aesthetic model loaded.")

        except Exception as exc:
            wait = self.AESTHETIC_RETRY_AFTER_FAILURE_S
            logger.error(
                "ImageEmbeddingTask: Failed to load aesthetic model from %s: %s; "
                "pictures are embedded without a score, and it is loaded again "
                "in %.0f s.",
                config["path"],
                exc,
                wait,
            )
            ImageEmbeddingTask._aesthetic_model = None
            ImageEmbeddingTask._aesthetic_retry_at = time.monotonic() + wait

    def _ensure_embedding_backend(self) -> bool:
        if self._clip_workflow is not None and not self._clip_workflow.is_ready():
            try:
                self._clip_workflow.ensure_ready()
            except Exception as exc:
                now = time.time()
                if (
                    now - self._last_backend_error_log_at
                    >= self.BACKEND_ERROR_LOG_INTERVAL_SECONDS
                ):
                    logger.error(
                        "ImageEmbeddingTask: Failed to initialise CLIP backend: %s",
                        exc,
                    )
                    self._last_backend_error_log_at = now

        if self._clip_workflow is not None and self._clip_workflow.is_ready():
            return True

        now = time.time()
        if (
            now - self._last_backend_error_log_at
            >= self.BACKEND_ERROR_LOG_INTERVAL_SECONDS
        ):
            logger.error("ImageEmbeddingTask: No embedding backend available.")
            self._last_backend_error_log_at = now
        return False

    def _run_task(self):
        self._ensure_model()
        if not self._ensure_embedding_backend():
            # A failure, not an empty batch: the finder pauses on it rather
            # than handing out the same pictures again on the next sweep.
            raise EmbeddingBackendError("No embedding backend could be loaded")

        if not self._batch:
            return {"changed_count": 0, "changed": []}

        started_at = time.perf_counter()
        preloaded = self._wait_for_preload()
        preload_wait_s = time.perf_counter() - started_at
        if (
            ImageEmbeddingTask._aesthetic_model is None
            and not ImageEmbeddingTask._aesthetic_disabled
        ):
            # A picture picked for its score alone cannot get one now, and
            # embedding it again would clear its prompt match and queue it for
            # likeness on every retry of a scorer that keeps failing to load.
            pids = [pid for pid, _ in self._batch]
            embedded = set(
                self._db.run_immediate_read_task(
                    lambda session: session.exec(
                        select(Picture.id).where(
                            Picture.id.in_(pids),
                            Picture.image_embedding.is_not(None),
                        )
                    ).all()
                )
            )
            if embedded:
                logger.debug(
                    "ImageEmbeddingTask: skipping %d of %d pictures that already "
                    "have an embedding until the aesthetic scorer loads.",
                    len(embedded),
                    len(pids),
                )
                preloaded = [entry for entry in preloaded if entry[0] not in embedded]
                if not preloaded:
                    return {"changed_count": 0, "changed": []}
        changed = self._process_preloaded(
            preloaded, started_at=started_at, preload_wait_s=preload_wait_s
        )
        return {
            "changed_count": len(changed),
            "changed": changed,
            "deferred": sorted(self._non_finite_pids | self._unembeddable_pids),
        }

    def _process_preloaded(
        self,
        preloaded: list,
        *,
        started_at: float | None = None,
        preload_wait_s: float = 0.0,
    ) -> list:
        """Process the preloaded batch.

        Args:
            preloaded: One entry per picture (per frame for a video):
                ``(pid, file_path, input, dhash)``, with CLIP's
                ``(3, 224, 224)`` input, or ``None`` for a picture that did
                not decode, and the perceptual hash of the full frame.
            started_at: ``time.perf_counter()`` when the task started running;
                ``total_s`` in the timing line is measured from it.
            preload_wait_s: How long the task blocked on the preload thread.

        Returns a list of (model, pic_id, field, value) change tuples.
        """
        if started_at is None:
            started_at = time.perf_counter()
        flat_inputs = []
        flat_pids = []
        flat_hashes = []
        decode_failed_pids = set()
        batch_pids = {entry[0] for entry in preloaded}
        batch_files = {entry[0]: entry[1] for entry in preloaded}

        for entry in preloaded:
            pid, _file_path, clip_input = entry[:3]
            if clip_input is None:
                decode_failed_pids.add(pid)
                continue
            flat_inputs.append(clip_input)
            flat_hashes.append(entry[3])
            flat_pids.append(pid)

        # A None image means the file could not be decoded - suppress those
        # pictures (issue #585) so they are not re-selected every sweep. This is
        # the decode-failure path only: a picture CLIP fails on below says
        # nothing lasting about its file, so it is only deferred for the session.
        self._mark_decode_failures(decode_failed_pids, batch_files)

        if not flat_inputs:
            failure_updates = self._build_failure_updates(batch_pids)
            updated_ids = self._db.run_task(
                self._save_results, failure_updates, priority=DBPriority.LOW
            )
            changed = [(Picture, pid, "image_embedding", None) for pid in updated_ids]
            logger.warning(
                "ImageEmbeddingTask: No images loaded for batch. Marked %s pictures as failed.",
                len(batch_pids),
            )
            if decode_failed_pids:
                logger.warning(
                    "ImageEmbeddingTask: Failed to load %d pictures: %s",
                    len(decode_failed_pids),
                    [batch_files.get(pid) for pid in decode_failed_pids],
                )
            return changed

        inference_start = time.perf_counter()
        clip_ready = self._ensure_clip_ready()
        inputs = np.stack(flat_inputs)
        embeddings = self._encode(inputs, clip_ready)
        if embeddings is None:
            flat_pids, flat_hashes, embeddings = self._encode_one_by_one(
                inputs, flat_pids, flat_hashes, clip_ready
            )

        aesthetic_scores = []
        if ImageEmbeddingTask._aesthetic_model is not None and len(embeddings):
            try:
                aesthetic_scores = ImageEmbeddingTask._aesthetic_model(embeddings)
            except Exception as exc:
                logger.error("ImageEmbeddingTask: Aesthetic scoring failed: %s", exc)
        inference_s = time.perf_counter() - inference_start

        pid_updates = defaultdict(lambda: {"embs": [], "scores": []})
        for pid, emb, score in zip(
            flat_pids,
            embeddings,
            aesthetic_scores if len(aesthetic_scores) else [None] * len(embeddings),
        ):
            pid_updates[pid]["embs"].append(emb)
            if score is not None:
                pid_updates[pid]["scores"].append(score)

        if flat_hashes:
            for pid, phash in zip(flat_pids, flat_hashes):
                if phash and pid_updates[pid].get("phash") is None:
                    pid_updates[pid]["phash"] = phash

        updates = []
        for pid, data in pid_updates.items():
            embs = data["embs"]
            scores = data["scores"]

            final_emb = embs[0] if len(embs) == 1 else np.mean(embs, axis=0)
            if not np.isfinite(final_emb).all():
                # Stored, it would score NaN, which SQLite keeps as NULL: "not
                # scored yet", so the picture is selected again every sweep.
                # It gets a failed picture's row, but the file decoded, so its
                # perceptual hash is kept.
                self._non_finite_pids.add(pid)
                (failure,) = self._build_failure_updates({pid})
                updates.append((*failure[:3], data.get("phash")))
                continue
            norm = np.linalg.norm(final_emb)
            if norm > 0:
                final_emb = final_emb / norm

            final_score = float(np.mean(scores)) if scores else None
            emb_bytes = np.asarray(final_emb, dtype=np.float32).tobytes()
            updates.append((pid, emb_bytes, final_score, data.get("phash")))

        processed_pids = set(pid_updates.keys()) - self._non_finite_pids
        # Nothing is written for a picture CLIP could not embed: its file
        # decoded, and an embedding or hash it had from before stays.
        failed_pids = batch_pids - set(pid_updates.keys()) - self._unembeddable_pids
        if failed_pids:
            updates.extend(self._build_failure_updates(failed_pids))

        db_start = time.perf_counter()
        updated_ids = self._db.run_task(
            self._save_results, updates, priority=DBPriority.LOW
        )
        db_s = time.perf_counter() - db_start
        changed = [(Picture, pid, "image_embedding", None) for pid in updated_ids]

        total_s = time.perf_counter() - started_at
        n = len(processed_pids)
        logger.log(
            logging.INFO if total_s >= self.SLOW_BATCH_LOG_S else logging.DEBUG,
            "[EMBED_TIMING] task_id=%s n=%d device=%s preload_wait_s=%.3f "
            "inference_s=%.3f db_s=%.3f total_s=%.3f throughput=%.1f/s",
            self.id,
            n,
            getattr(self._clip_workflow, "device", "unknown"),
            preload_wait_s,
            inference_s,
            db_s,
            total_s,
            n / total_s if total_s > 0 else 0.0,
        )

        if failed_pids:
            failed_files = [batch_files.get(pid) for pid in failed_pids]
            logger.warning(
                "ImageEmbeddingTask: Marked %s pictures as failed: %s",
                len(failed_pids),
                failed_files,
            )
        if self._non_finite_pids:
            logger.warning(
                "ImageEmbeddingTask: CLIP returned a non-finite embedding for %d "
                "pictures on %s; they are left unembedded until a restart.",
                len(self._non_finite_pids),
                getattr(self._clip_workflow, "device", "unknown"),
            )

        return changed

    def _encode(self, inputs: np.ndarray, clip_ready: bool) -> np.ndarray | None:
        """CLIP vectors for *inputs*, one row each, or None when encoding failed.

        A full GPU is not a failed encode: it says nothing about the pictures
        or the model, so it is raised for the task's retry and the finder.

        Args:
            inputs: CLIP's inputs, ``(N, 3, 224, 224)``, in batch order.
            clip_ready: Whether the CLIP workflow is loaded.
        """
        if not clip_ready:
            return None
        try:
            return self._clip_workflow.encode_inputs(inputs)
        except Exception as exc:
            if is_vram_oom(exc):
                raise
            logger.error(
                "ImageEmbeddingTask: Failed to use the CLIP workflow on %d "
                "pictures: %s",
                len(inputs),
                exc,
            )
            return None

    def _encode_one_by_one(
        self,
        inputs: np.ndarray,
        pids: list[int],
        hashes: list,
        clip_ready: bool,
    ) -> tuple[list[int], list, np.ndarray]:
        """Encode each input of a failed batch on its own.

        A batch is one forward pass, so one picture CLIP cannot take fails
        them all. Alone, the others go through. A picture none of whose inputs
        goes through joins ``_unembeddable_pids``, which the finder defers for
        the session. That holds for a picture alone in its batch too: the
        frames of one video say nothing about the model.

        Args:
            inputs: The batch's CLIP inputs, one per picture or video frame.
            pids: The picture each input belongs to.
            hashes: Each input's perceptual hash.
            clip_ready: As for :meth:`_encode`.

        Returns:
            The pids, hashes and CLIP vectors of the inputs that went through;
            no rows when none did.

        Raises:
            EmbeddingBackendError: No input of two or more pictures went
                through. Then the model is at fault rather than the pictures,
                and the finder pauses.
        """
        kept: list[int] = []
        rows = []
        # One input alone already failed alone: encoding it again tells nothing.
        for index in range(len(inputs) if len(inputs) > 1 else 0):
            one = self._encode(inputs[index : index + 1], clip_ready)
            if one is not None:
                kept.append(index)
                rows.append(one[0])
        if not kept and len(set(pids)) > 1:
            logger.error(
                "ImageEmbeddingTask: CLIP embedded none of %d pictures and "
                "frames, even one at a time (clip_ready=%s).",
                len(inputs),
                clip_ready,
            )
            raise EmbeddingBackendError(
                f"CLIP embedded none of {len(inputs)} images; see the log above"
            )
        through = {pids[index] for index in kept}
        self._unembeddable_pids.update(set(pids) - through)
        logger.warning(
            "ImageEmbeddingTask: CLIP failed on a batch of %d images; one at a "
            "time it embedded %d. %d pictures are left out until a restart: %s",
            len(inputs),
            len(kept),
            len(self._unembeddable_pids),
            sorted(self._unembeddable_pids),
        )
        return (
            [pids[index] for index in kept],
            [hashes[index] for index in kept],
            np.stack(rows) if rows else np.empty((0, 0), dtype=np.float32),
        )

    @staticmethod
    def _save_results(session: Session, updates):
        # Core on Picture.__table__, as in SmartScoreTask: no column written here
        # is part of metadata_hash, so there is nothing for the session hooks to
        # do that would need each picture loaded.
        table = Picture.__table__
        existing = set(
            session.exec(
                select(Picture.id).where(Picture.id.in_([row[0] for row in updates]))
            ).all()
        )
        rows = [
            {"_pid": pid, "_embedding": emb_bytes, "_score": score, "_phash": phash}
            for pid, emb_bytes, score, phash in updates
            if pid in existing
        ]
        if not rows:
            return []
        session.execute(
            update(table)
            .where(table.c.id == bindparam("_pid"))
            .values(
                image_embedding=bindparam("_embedding"),
                # Scored against the embedding just replaced; re-queue it.
                prompt_match=None,
                # No score this time keeps the one the picture has.
                aesthetic_score=func.coalesce(
                    bindparam("_score"), table.c.aesthetic_score
                ),
                perceptual_hash=bindparam("_phash"),
            ),
            rows,
        )
        updated_ids = [row["_pid"] for row in rows]
        PictureLikenessQueue.enqueue(session, updated_ids)
        # One commit, so an embedding is never stored without its likeness work.
        session.commit()
        return updated_ids
