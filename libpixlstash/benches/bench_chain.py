"""Time the CLIP chain, file to vector, in Rust against the Python task path.

Run after building the module into the environment, from the repository root::

    python libpixlstash/benches/bench_chain.py

Both sides read the same JPEG files and run the same model on the CPU with
ONNX Runtime, so the difference is decoding and preprocessing, and how the
work is spread over the cores.

- Python is the image-embedding task's path: a thread pool decodes
  (``Image.open(path).convert("RGB")``) and preprocesses each picture, then
  ``ClipService`` runs the model on the batch.
- Rust is ``ClipImageModel.embed_files``: one worker per core reads,
  decodes, preprocesses and runs each picture; runs take turns on the model.

The second table leaves the model out: decoding and preparing only, as
both sides do it on a thread per core. On a machine with a GPU the model
runs far faster than here, and this part sets the pace.

Each figure is the best of a few runs, in pictures per second, after one
untimed run to load everything.
"""

import glob
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import libpixlstash
import numpy as np
import onnxruntime
from PIL import Image

from pixlstash.tagger_plugins.clip_service import (
    CLIP_ONNX_REPO,
    CLIP_ONNX_REVISION,
    CLIP_VISUAL_FILE,
    ClipService,
    preprocess_image,
)
from pixlstash.utils.model_utils import hub_files_local_first

SIZES = {"camera 4000x3000": (4000, 3000), "screenshot 1920x1080": (1920, 1080)}
COUNT = 16
REPEATS = 3


def onnxruntime_library() -> Path:
    capi = Path(onnxruntime.__file__).parent / "capi"
    for pattern in ("libonnxruntime.so.*", "libonnxruntime.*.dylib", "onnxruntime.dll"):
        found = sorted(glob.glob(str(capi / pattern)))
        if found:
            return Path(found[-1]).resolve()
    raise FileNotFoundError(f"no ONNX Runtime library in {capi}")


def make_files(directory: Path, size: tuple[int, int]) -> list[Path]:
    rng = np.random.default_rng(7)
    width, height = size
    y, x = np.mgrid[0:height, 0:width].astype(np.float32)
    base = np.stack([x * 255 / width, y * 255 / height, (x + y) % 256], -1)
    paths = []
    for i in range(COUNT):
        noisy = base + rng.normal(0, 12, base.shape).astype(np.float32)
        path = directory / f"{width}x{height}-{i}.jpg"
        Image.fromarray(np.clip(noisy, 0, 255).astype(np.uint8)).save(path, quality=90)
        paths.append(path)
    return paths


def best(run) -> float:
    run()
    times = []
    for _ in range(REPEATS):
        start = time.perf_counter()
        run()
        times.append(time.perf_counter() - start)
    return min(times)


def main() -> None:
    cores = os.cpu_count() or 1
    libpixlstash.load_onnxruntime(onnxruntime_library())
    (visual,) = hub_files_local_first(
        CLIP_ONNX_REPO, [CLIP_VISUAL_FILE], CLIP_ONNX_REVISION
    )
    rust = libpixlstash.ClipImageModel(visual)
    python = ClipService("cpu")
    python.ensure_ready()

    def python_one(path):
        with Image.open(path) as picture:
            image = picture.convert("RGB")
        return image, preprocess_image(image)

    prepared = {}
    print(f"{COUNT} JPEG files, CPU, {cores} cores; pictures per second")
    print(f"{'Picture':22} {'Python':>8} {'Rust, 1 worker':>15} {'Rust':>8}")
    with tempfile.TemporaryDirectory() as tmp:
        for label, size in SIZES.items():
            paths = make_files(Path(tmp), size)

            def run_python():
                with ThreadPoolExecutor(cores) as pool:
                    prepared = list(pool.map(python_one, paths))
                python.encode_image_batch(
                    [image for image, _ in prepared], tensors=[t for _, t in prepared]
                )

            seconds = {
                "python": best(run_python),
                "rust1": best(lambda: rust.embed_files(paths, workers=1)),
                "rust": best(lambda: rust.embed_files(paths)),
            }
            rates = {k: COUNT / v for k, v in seconds.items()}

            def prepare_python():
                with ThreadPoolExecutor(cores) as pool:
                    list(pool.map(python_one, paths))

            def prepare_rust():
                def one(path):
                    pixels, _ = libpixlstash.read(path)
                    return libpixlstash.clip_preprocess(pixels)

                with ThreadPoolExecutor(cores) as pool:
                    list(pool.map(one, paths))

            prepared[label] = (COUNT / best(prepare_python), COUNT / best(prepare_rust))
            print(
                f"{label:22} {rates['python']:8.1f} {rates['rust1']:15.1f} {rates['rust']:8.1f}"
            )

    print()
    print("Decoding and preparing only, no model; pictures per second")
    print(f"{'Picture':22} {'Python':>8} {'Rust':>8}")
    for label, (python_rate, rust_rate) in prepared.items():
        print(f"{label:22} {python_rate:8.1f} {rust_rate:8.1f}")


if __name__ == "__main__":
    main()
