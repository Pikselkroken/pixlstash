import os
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Iterator

import cv2
import numpy as np
from PIL import Image

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.media_files import SUPPORTED_IMAGE_EXTS

IMAGE_SIZE = 448

logger = get_logger(__name__)


class ImageLoadingDatasetPrepper:
    """Decodes and preprocesses images for WD14, one path per index.

    An item is ``(image, path)``, a list of them for a video, or ``None`` when
    the file cannot be read.

    Args:
        image_paths: The files to load.
    """

    def __init__(self, image_paths):
        self.images = image_paths

    def __len__(self):
        return len(self.images)

    def __getitem__(self, idx):
        img_path = str(self.images[idx])
        ext = os.path.splitext(img_path)[1].lower()
        if ext in SUPPORTED_IMAGE_EXTS:
            try:
                image = exif_transposed(Image.open(img_path)).convert("RGB")
                image = self.preprocess_image(image)
            except Exception as e:
                logger.error(f"Could not load image path: {img_path}, error: {e}")
                return None
            return (image, img_path)
        if ext in [".mp4", ".avi", ".mov", ".mkv"]:
            # Extract only the first frame from video and treat it as one image
            try:
                import cv2

                cap = VideoUtils.open_capture(img_path)
                if not cap.isOpened():
                    logger.error(f"Could not open video file: {img_path}")
                    return None
                frame_indices = [0]
                images = []
                for idx_frame in frame_indices:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, idx_frame)
                    ret, frame = cap.read()
                    if not ret:
                        logger.error(
                            f"Could not read frame {idx_frame} from video: {img_path}"
                        )
                        continue
                    frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    pil_img = Image.fromarray(frame_rgb)
                    prepped = self.preprocess_image(pil_img)
                    images.append((prepped, f"{img_path}#frame{idx_frame}"))
                cap.release()
                if not images:
                    logger.error(f"No frames extracted from video: {img_path}")
                    return None
                # Return a single (image, img_path#frameX) tuple list for compatibility
                return images
            except Exception as e:
                logger.error(f"Could not process video file: {img_path}, error: {e}")
                return None
        else:
            logger.error(f"Unsupported file extension for tagging: {img_path}")
            return None

    @staticmethod
    def preprocess_image(image, image_size=IMAGE_SIZE):
        image = np.array(image)
        image = image[:, :, ::-1]  # RGB->BGR

        # pad to square
        size = max(image.shape[0:2])
        pad_x = size - image.shape[1]
        pad_y = size - image.shape[0]
        pad_l = pad_x // 2
        pad_t = pad_y // 2
        image = np.pad(
            image,
            ((pad_t, pad_y - pad_t), (pad_l, pad_x - pad_l), (0, 0)),
            mode="constant",
            constant_values=255,
        )

        image = cv2.resize(
            image, (image_size, image_size), interpolation=cv2.INTER_AREA
        )

        return image.astype(np.float32)


def iter_batches(
    dataset, batch_size: int, workers: int = 0, timeout: float = 0
) -> Iterator[list]:
    """Yield *dataset*'s items in order, *batch_size* at a time, without ``None``.

    With *workers* above zero the items load on that many threads, at most two
    batches ahead of the consumer. Decoding and resizing release the GIL, so
    threads overlap the way worker processes did, without starting any.

    Args:
        dataset: Anything with ``__len__`` and ``__getitem__``.
        batch_size: Items per batch; the last batch may be shorter.
        workers: Loader threads; ``0`` loads on the calling thread.
        timeout: Seconds to wait for one item when *workers* is above zero;
            ``0`` waits for ever.

    Raises:
        RuntimeError: An item took longer than *timeout*.
    """
    batch_size = max(1, int(batch_size))
    if workers <= 0:
        batch: list = []
        for index in range(len(dataset)):
            batch.append(dataset[index])
            if len(batch) == batch_size:
                yield [item for item in batch if item is not None]
                batch = []
        if batch:
            yield [item for item in batch if item is not None]
        return

    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tag-load")
    pending: deque = deque()
    next_index = 0
    window = 2 * batch_size
    try:
        batch = []
        while next_index < len(dataset) or pending:
            while next_index < len(dataset) and len(pending) < window:
                pending.append(executor.submit(dataset.__getitem__, next_index))
                next_index += 1
            try:
                batch.append(pending.popleft().result(timeout=timeout or None))
            except FutureTimeoutError:
                raise RuntimeError(
                    f"a loader thread took more than {timeout} s to load one item"
                ) from None
            if len(batch) == batch_size or not (next_index < len(dataset) or pending):
                yield [item for item in batch if item is not None]
                batch = []
    finally:
        # A consumer that stops early, or a stalled item, must not wait for
        # the rest to load.
        executor.shutdown(wait=False, cancel_futures=True)
