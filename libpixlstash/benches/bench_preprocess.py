"""Time libpixlstash's preprocessing against the Python it replaces.

Run after building the module into the environment, from the repository root::

    python libpixlstash/benches/bench_preprocess.py

Each step is timed on one thread for the same pictures, best of several runs,
so the figures compare the code rather than the machine's load. OpenCV uses
its own threads for a resize; the "1 thread" column turns those off.
"""

import time

import cv2
import libpixlstash
import numpy as np
from PIL import Image

from pixlstash.image_loading_dataset_prepper import ImageLoadingDatasetPrepper
from pixlstash.tagger_plugins.clip_service import preprocess_image as clip_preprocess_py

SIZES = {
    "camera 4000x3000": (3000, 4000),
    "screenshot 1920x1080": (1080, 1920),
    "thumbnail 512x512": (512, 512),
}
REPEATS = 7


def best(function, *args) -> float:
    """The fastest of several runs, in milliseconds."""
    times = []
    for _ in range(REPEATS):
        start = time.perf_counter()
        function(*args)
        times.append(time.perf_counter() - start)
    return min(times) * 1000


def main() -> None:
    rng = np.random.default_rng(0)
    print(f"{'picture':22} {'step':6} {'python':>9} {'py 1 thread':>12} {'rust':>8}")
    for label, (h, w) in SIZES.items():
        yy, xx = np.mgrid[0:h, 0:w]
        pixels = np.stack([xx % 256, yy % 256, (xx + yy) % 256], -1).astype(np.uint8)
        pixels ^= rng.integers(0, 16, pixels.shape, np.uint8)
        picture = Image.fromarray(pixels)
        cv2.setNumThreads(-1)
        clip_py = best(clip_preprocess_py, picture)
        wd14_py = best(ImageLoadingDatasetPrepper.preprocess_image, picture)
        cv2.setNumThreads(1)
        wd14_py_1 = best(ImageLoadingDatasetPrepper.preprocess_image, picture)
        cv2.setNumThreads(-1)
        clip_rs = best(libpixlstash.clip_preprocess, pixels)
        wd14_rs = best(libpixlstash.wd14_preprocess, pixels)
        print(f"{label:22} {'CLIP':6} {clip_py:8.1f}  {clip_py:11.1f}  {clip_rs:7.1f}")
        print(
            f"{label:22} {'WD14':6} {wd14_py:8.1f}  {wd14_py_1:11.1f}  {wd14_rs:7.1f}"
        )


if __name__ == "__main__":
    main()
