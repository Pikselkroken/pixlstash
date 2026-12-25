"""clip_prepare_files and clip_prepare_frames against the Python they replaced.

Before libpixlstash, the image embedding task read each picture with Pillow,
turned upright by ``exif_transposed``, hashed the full frame (``_python_dhash`` below, the task's code as
it was), reduced it with CLIP's first resize and ran ``preprocess_image``.
Libraries hold the hashes and vectors that made, so the crate must give the
same hash and exactly the same CLIP input, from one decode, for every format
it reads.
"""

import errno
import os

import libpixlstash
import numpy as np
import pillow_heif
import pytest
from PIL import Image

from pixlstash.tagger_plugins.clip_service import _first_resize, preprocess_image
from pixlstash.utils.image_processing.orientation import exif_transposed

pillow_heif.register_heif_opener()


def _pixels(width: int, height: int, seed: int) -> np.ndarray:
    """A gradient with noise, so the hash has bits of both kinds."""
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:height, 0:width]
    base = np.stack(
        [x * 255 // max(width - 1, 1), y * 255 // max(height - 1, 1), (x * y) % 256], -1
    )
    return np.clip(base + rng.integers(-60, 60, (height, width, 3)), 0, 255).astype(
        np.uint8
    )


def _python_dhash(image: Image.Image, hash_size: int = 8) -> str:
    """``ImageEmbeddingTask._compute_dhash`` as the task had it, kept unchanged
    as the reference for the hashes libraries already store."""
    resample = getattr(Image, "Resampling", Image).LANCZOS
    img = image.convert("L").resize((hash_size + 1, hash_size), resample)
    pixels = np.asarray(img, dtype=np.int16)
    diff = pixels[:, 1:] > pixels[:, :-1]
    bits = diff.flatten()
    value = 0
    for bit in bits:
        value = (value << 1) | int(bit)
    return f"{value:0{hash_size * hash_size // 4}x}"


def _task(image: Image.Image) -> tuple[np.ndarray, str]:
    """What the task made from a decoded picture in Python."""
    rgb = exif_transposed(image).convert("RGB")
    dhash = _python_dhash(rgb)
    small = _first_resize(rgb)
    reduced = rgb if small.width * small.height >= rgb.width * rgb.height else small
    return preprocess_image(reduced), dhash


SIZES = [
    (1, 1),
    (2, 3),
    (9, 8),
    (224, 224),
    (225, 223),
    (640, 31),
    (31, 640),
    (1201, 797),
]


def _cases(folder: str) -> list[str]:
    paths = []

    def save(name: str, image: Image.Image, **options) -> None:
        path = os.path.join(folder, name)
        image.save(path, **options)
        paths.append(path)

    for i, (w, h) in enumerate(SIZES):
        rgb = Image.fromarray(_pixels(w, h, i))
        save(f"q{i}.jpg", rgb, quality=85)
        save(f"s{i}.jpg", rgb, quality=90, subsampling=0)
        save(f"p{i}.png", rgb)
        save(f"w{i}.webp", rgb, quality=80)
    big = _pixels(1201, 797, 99)
    save("grey.png", Image.fromarray(big[..., 0], "L"))
    save("rgba.png", Image.fromarray(np.dstack([big, big[..., :1]]), "RGBA"))
    save("palette.png", Image.fromarray(big).quantize(64))
    save("palette.gif", Image.fromarray(big).quantize(200))
    save("picture.bmp", Image.fromarray(big))
    save("picture.tif", Image.fromarray(big), compression="tiff_lzw")
    save("deep.png", Image.fromarray(big[..., 0].astype(np.uint16) * 257))
    save("cmyk.jpg", Image.fromarray(big).convert("CMYK"), quality=90)
    save(
        "lossless.webp",
        Image.fromarray(np.dstack([big, big[..., 1:2]]), "RGBA"),
        lossless=True,
    )
    save("photo.heic", Image.fromarray(big), quality=80)
    save("photo.avif", Image.fromarray(big), quality=75)
    # Turned by its EXIF: the task does not turn it, nor does the crate.
    exif = Image.Exif()
    exif[0x0112] = 6
    save("turned.jpg", Image.fromarray(big), quality=85, exif=exif.tobytes())
    return paths


@pytest.fixture(scope="module")
def cases(tmp_path_factory) -> list[str]:
    return _cases(str(tmp_path_factory.mktemp("prepare")))


def test_every_picture_gives_the_tasks_input_and_hash(cases):
    inputs, hashes, errors = libpixlstash.clip_prepare_files(cases, workers=4)
    assert errors == {}
    assert inputs.shape == (len(cases), 3, 224, 224) and inputs.dtype == np.float32
    for i, path in enumerate(cases):
        with Image.open(path) as image:
            want, want_hash = _task(image)
        assert hashes[i] == want_hash, path
        assert np.array_equal(inputs[i], want), path


def test_the_hash_is_the_tasks_on_any_rgb_frame():
    for seed, (w, h) in enumerate(SIZES + [(4000, 3000), (17, 1)]):
        frame = _pixels(w, h, seed + 100)
        assert libpixlstash.dhash(frame) == _python_dhash(Image.fromarray(frame)), (
            w,
            h,
        )


def test_frames_give_the_tasks_input_and_hash():
    frames = [
        _pixels(w, h, 7 + i)
        for i, (w, h) in enumerate([(1280, 720), (720, 1280), (300, 300)])
    ]
    inputs, hashes, errors = libpixlstash.clip_prepare_frames(frames, threads=2)
    assert errors == {}
    for i, frame in enumerate(frames):
        want, want_hash = _task(Image.fromarray(frame))
        assert hashes[i] == want_hash
        assert np.array_equal(inputs[i], want)


def test_each_failure_is_its_own_exception_and_the_rest_still_finish(cases, tmp_path):
    damaged = tmp_path / "damaged.png"
    (large,) = [path for path in cases if path.endswith("p7.png")]
    with open(large, "rb") as file:
        damaged.write_bytes(file.read()[:2000])
    text = tmp_path / "notes.jpg"
    text.write_text("not a picture")
    paths = [
        cases[0],
        str(tmp_path / "missing.png"),
        str(damaged),
        str(tmp_path),
        str(text),
        cases[1],
    ]
    inputs, hashes, errors = libpixlstash.clip_prepare_files(paths, workers=3)
    assert sorted(errors) == [1, 2, 3, 4]
    assert isinstance(errors[1], OSError) and errors[1].errno == errno.ENOENT
    assert isinstance(errors[2], ValueError)
    assert isinstance(errors[3], OSError)
    assert isinstance(errors[4], ValueError)
    for i in errors:
        assert hashes[i] is None and np.isnan(inputs[i]).all()
    for i in (0, 5):
        with Image.open(paths[i]) as image:
            want, want_hash = _task(image)
        assert hashes[i] == want_hash and np.array_equal(inputs[i], want)


def test_a_cancelled_batch_starts_nothing(cases):
    cancel = libpixlstash.Cancel()
    cancel.set()
    assert cancel.is_set()
    _, hashes, errors = libpixlstash.clip_prepare_files(cases[:5], cancel=cancel)
    assert sorted(errors) == list(range(5))
    assert all(isinstance(e, libpixlstash.Cancelled) for e in errors.values())
    assert hashes == [None] * 5
    cancel.clear()
    assert libpixlstash.clip_prepare_files(cases[:2], cancel=cancel)[2] == {}


def test_a_frame_that_is_not_rgb_is_refused():
    _, hashes, errors = libpixlstash.clip_prepare_frames(
        [np.zeros((8, 8, 4), np.uint8)]
    )
    assert hashes == [None] and isinstance(errors[0], ValueError)
    with pytest.raises(ValueError):
        libpixlstash.dhash(np.zeros((8, 8), np.uint8))


def test_a_read_error_carries_its_errno_from_every_function(tmp_path):
    """The backend's registry decides from errno whether to read again."""
    missing = str(tmp_path / "missing.gif")
    for call in (libpixlstash.read, libpixlstash.gif_is_animated):
        with pytest.raises(FileNotFoundError) as caught:
            call(missing)
        assert caught.value.errno == errno.ENOENT, call
