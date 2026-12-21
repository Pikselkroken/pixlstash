"""What the chain tests share: ONNX Runtime's library and sample files."""

import glob
import random
from pathlib import Path

import numpy as np
import onnxruntime
from PIL import Image


def onnxruntime_library() -> Path:
    """The shared library inside the ``onnxruntime`` package."""
    capi = Path(onnxruntime.__file__).parent / "capi"
    for pattern in ("libonnxruntime.so.*", "libonnxruntime.*.dylib", "onnxruntime.dll"):
        found = sorted(glob.glob(str(capi / pattern)))
        if found:
            return Path(found[-1]).resolve()
    raise FileNotFoundError(f"no ONNX Runtime library in {capi}")


def sample_files(directory: Path) -> list[Path]:
    """JPEG, PNG and WebP files in the modes the task meets, some with an
    EXIF orientation."""
    rng = np.random.default_rng(3)
    r = random.Random(3)
    y, x = np.mgrid[0:300, 0:420]
    base = np.stack([x * 255 / 419, y * 255 / 299, (x + y) % 256], -1)
    photo = Image.fromarray(
        np.clip(base + rng.normal(0, 20, base.shape), 0, 255).astype(np.uint8)
    )
    paths = []
    for i, (mode, fmt) in enumerate(
        [
            ("RGB", "JPEG"),
            ("L", "JPEG"),
            ("CMYK", "JPEG"),
            ("RGBA", "PNG"),
            ("P", "PNG"),
            ("RGB", "WEBP"),
            ("RGBA", "WEBP"),
        ]
    ):
        picture = photo.convert(mode)
        exif = Image.Exif()
        exif[0x0112] = r.choice([1, 3, 6, 8])
        path = directory / f"{i}.{fmt.lower()}"
        options = {"exif": exif.tobytes()} if fmt != "PNG" else {}
        picture.save(path, fmt, **options)
        paths.append(path)
    return paths
