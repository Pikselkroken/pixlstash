"""libpixlstash gives the same bytes as Pillow, OpenCV and PixlStash's Python.

Vectors, tags and scores already stored in libraries came from Pillow's and
OpenCV's resizes. A port that differs by one level in one pixel changes them,
so every comparison here is exact: ``assert_array_equal``, never a tolerance.

The cases are chosen per code path, not at random: each resize has paths that
random sizes almost never reach (OpenCV's whole-number shrink, its linear
fallback when a side grows, Pillow's vertical-first order), and each is named
below.

Run after building the module into the environment::

    cd libpixlstash && maturin develop --release
    python -m pytest libpixlstash/tests
"""

import subprocess
import sys

import cv2
import libpixlstash
import numpy as np
import pytest
from PIL import Image, ImageOps

from pixlstash.image_loading_dataset_prepper import ImageLoadingDatasetPrepper
from pixlstash.tagger_plugins.clip_service import preprocess_image as clip_preprocess_py
from tests.test_clip_text_embedding_similarity import clip_reference_images

PILLOW_FILTERS = {
    "nearest": Image.Resampling.NEAREST,
    "box": Image.Resampling.BOX,
    "bilinear": Image.Resampling.BILINEAR,
    "hamming": Image.Resampling.HAMMING,
    "bicubic": Image.Resampling.BICUBIC,
    "lanczos": Image.Resampling.LANCZOS,
}


def _pictures(height: int, width: int, channels: int) -> dict[str, np.ndarray]:
    """Three pictures of one size: noise, a smooth gradient, and hard edges.

    Noise drives the filters' negative lobes into clipping. The gradient is
    what photographs mostly are. The checkerboard puts the largest steps next
    to each other, where rounding differences show first.
    """
    rng = np.random.default_rng(height * 7919 + width * 31 + channels)
    shape = (height, width) if channels == 1 else (height, width, channels)
    yy, xx = np.mgrid[0:height, 0:width]
    ramp = (xx * 255 // max(width - 1, 1) + yy * 97 // max(height - 1, 1)) % 256
    checker = ((xx // 3 + yy // 3) % 2) * 255
    pictures = {
        "noise": rng.integers(0, 256, shape, dtype=np.uint8),
        "gradient": np.broadcast_to(ramp[..., None] if channels > 1 else ramp, shape),
        "checker": np.broadcast_to(
            checker[..., None] if channels > 1 else checker, shape
        ),
    }
    pictures = {
        name: np.ascontiguousarray(p, dtype=np.uint8) for name, p in pictures.items()
    }
    if channels == 4:
        # Real alpha: a ramp with fully transparent and fully opaque runs, so
        # the premultiply round trip meets 0, 255 and everything between.
        alpha = np.clip(xx * 300 // max(width - 1, 1) - 20, 0, 255).astype(np.uint8)
        for picture in pictures.values():
            picture[..., 3] = alpha
    return pictures


# (source width, source height, target width, target height), one per path.
PILLOW_SIZES = [
    (640, 480, 298, 224),  # CLIP's landscape shrink, horizontal pass first
    (300, 900, 224, 672),  # CLIP's portrait shrink
    (500, 2000, 400, 100),  # height shrinks far more: vertical pass first
    (50, 100, 224, 448),  # enlarged
    (1, 1, 7, 5),  # a single pixel
    (97, 3, 1, 1),  # to a single pixel
    (1201, 77, 3491, 224),  # a thin strip, enlarged
    (37, 53, 37, 20),  # one side unchanged
    (4000, 3000, 1024, 768),  # a camera picture
    # Nearest neighbour steps by adding, and here the sums' rounding picks a
    # different row than multiplying would.
    (20, 216, 7, 375),
]


@pytest.mark.parametrize("filter_name", sorted(PILLOW_FILTERS))
@pytest.mark.parametrize("channels", [1, 3, 4])
@pytest.mark.parametrize("size", PILLOW_SIZES, ids=lambda s: "{}x{}-{}x{}".format(*s))
def test_pillow_resize_is_byte_for_byte_pillows(size, channels, filter_name):
    width, height, out_w, out_h = size
    for name, pixels in _pictures(height, width, channels).items():
        want = np.asarray(
            Image.fromarray(pixels).resize((out_w, out_h), PILLOW_FILTERS[filter_name])
        )
        got = libpixlstash.resize_pillow(pixels, out_w, out_h, filter_name)
        np.testing.assert_array_equal(got, want, err_msg=f"{name}, {filter_name}")


AREA_SIZES = [
    (896, 896, 448, 448),  # whole-number shrink by 2: OpenCV's rounding shortcut
    (1344, 1344, 448, 448),  # whole-number shrink by 3
    (1792, 896, 448, 224),  # whole-number shrink by 4 and 4
    (1000, 1000, 448, 448),  # any other shrink: overlap weights
    (2048, 1536, 448, 336),  # a camera picture
    (449, 449, 448, 448),  # shrunk by one pixel
    (300, 300, 448, 448),  # enlarged: the linear fallback
    (1, 1, 448, 448),  # a single pixel, enlarged
    (100, 50, 50, 100),  # one side shrinks, the other grows
    (7, 5, 2, 2),  # a shrink that leaves a partial cell
    (640, 480, 64, 36),  # the location-angle thumbnail
]


@pytest.mark.parametrize("channels", [1, 3, 4])
@pytest.mark.parametrize("size", AREA_SIZES, ids=lambda s: "{}x{}-{}x{}".format(*s))
def test_area_resize_is_byte_for_byte_opencvs(size, channels):
    width, height, out_w, out_h = size
    for name, pixels in _pictures(height, width, channels).items():
        want = cv2.resize(pixels, (out_w, out_h), interpolation=cv2.INTER_AREA)
        got = libpixlstash.resize_area(pixels, out_w, out_h)
        np.testing.assert_array_equal(got, want, err_msg=name)


def test_many_random_sizes_agree_with_both_libraries():
    """A sweep of random sizes, for the cases nobody thought to list."""
    rng = np.random.default_rng(20261220)
    for _ in range(150):
        h, w, out_h, out_w = (int(v) for v in rng.integers(1, 600, 4))
        channels = int(rng.choice([1, 3, 4]))
        shape = (h, w) if channels == 1 else (h, w, channels)
        pixels = rng.integers(0, 256, shape, dtype=np.uint8)
        np.testing.assert_array_equal(
            libpixlstash.resize_area(pixels, out_w, out_h),
            cv2.resize(pixels, (out_w, out_h), interpolation=cv2.INTER_AREA),
            err_msg=f"area {shape} to {out_w}x{out_h}",
        )
        np.testing.assert_array_equal(
            libpixlstash.resize_pillow(pixels, out_w, out_h, "bicubic"),
            np.asarray(
                Image.fromarray(pixels).resize((out_w, out_h), Image.Resampling.BICUBIC)
            ),
            err_msg=f"bicubic {shape} to {out_w}x{out_h}",
        )


@pytest.mark.parametrize("orientation", range(1, 9))
def test_exif_transpose_is_pillows(orientation):
    pixels = _pictures(5, 7, 3)["noise"]
    picture = Image.fromarray(pixels)
    picture.getexif()[0x0112] = orientation
    want = np.asarray(ImageOps.exif_transpose(picture))
    np.testing.assert_array_equal(
        libpixlstash.exif_transpose(pixels, orientation), want
    )


def _clip_input(picture: Image.Image) -> tuple[np.ndarray, bool]:
    """The pixels and the nearest flag the Rust side takes for *picture*."""
    if picture.mode in ("P", "1"):
        return np.asarray(picture.convert("RGB")), True
    return np.asarray(picture), False


def test_clip_reproduces_the_preprocessing_of_the_reference_images():
    """The images the stored CLIP reference vectors were made from.

    The same model input means the same vectors, so this proves the reference
    vectors hold for the Rust preprocessing without downloading the model.
    Each image is a case the preprocessing treats differently: landscape,
    RGBA portrait, grey smaller than 224, a thin strip, a palette image and a
    224 square.
    """
    for name, picture in clip_reference_images().items():
        pixels, nearest = _clip_input(picture)
        np.testing.assert_array_equal(
            libpixlstash.clip_preprocess(pixels, nearest=nearest),
            clip_preprocess_py(picture),
            err_msg=name,
        )


@pytest.mark.parametrize(
    "size", [(225, 224), (224, 999), (223, 301), (1000, 1001), (3, 2000), (513, 512)]
)
@pytest.mark.parametrize("mode", ["L", "RGB", "RGBA", "P"])
def test_clip_matches_python_for_odd_sizes_and_modes(size, mode):
    """Odd sizes reach the crop's round-half-to-even; each mode its own resize."""
    width, height = size
    pixels = _pictures(height, width, 3)["gradient"]
    picture = Image.fromarray(pixels).convert(mode)
    if mode == "RGBA":
        picture.putalpha(Image.fromarray(_pictures(height, width, 1)["noise"]))
    rust_pixels, nearest = _clip_input(picture)
    np.testing.assert_array_equal(
        libpixlstash.clip_preprocess(rust_pixels, nearest=nearest),
        clip_preprocess_py(picture),
    )


@pytest.mark.parametrize(
    "size",
    [
        (448, 448),
        (1024, 768),
        (768, 1024),
        (300, 200),
        (4000, 3000),
        (449, 1),
        (1, 449),
        (896, 600),
        # An odd amount of padding: the extra row or column goes after.
        (1001, 600),
        (600, 1001),
    ],
)
def test_wd14_matches_python(size):
    width, height = size
    for name, pixels in _pictures(height, width, 3).items():
        want = ImageLoadingDatasetPrepper.preprocess_image(Image.fromarray(pixels))
        got = libpixlstash.wd14_preprocess(pixels)
        assert got.dtype == np.float32
        np.testing.assert_array_equal(got, want, err_msg=name)


def test_a_strided_view_is_read_in_logical_order():
    pixels = _pictures(40, 30, 3)["noise"]
    view = pixels[::-1, ::2, ::-1]
    np.testing.assert_array_equal(
        libpixlstash.resize_area(view, 7, 9),
        cv2.resize(np.ascontiguousarray(view), (7, 9), interpolation=cv2.INTER_AREA),
    )


@pytest.mark.parametrize(
    "call",
    [
        lambda: libpixlstash.resize_area(np.zeros((4, 4, 2), np.uint8), 2, 2),
        lambda: libpixlstash.resize_area(np.zeros((4,), np.uint8), 2, 2),
        lambda: libpixlstash.resize_area(np.zeros((4, 4), np.uint8), 0, 2),
        lambda: libpixlstash.resize_pillow(np.zeros((4, 4), np.uint8), 2, 2, "cubic"),
        lambda: libpixlstash.exif_transpose(np.zeros((4, 4), np.uint8), 9),
        lambda: libpixlstash.wd14_preprocess(np.zeros((4, 4), np.uint8)),
        # Sizes whose buffers cannot be allocated. A failed allocation aborts
        # the whole process, so each must be refused before it is tried.
        lambda: libpixlstash.resize_area(np.zeros((4, 4), np.uint8), 1 << 20, 1 << 20),
        lambda: libpixlstash.resize_pillow(
            np.zeros((4, 4), np.uint8), 1 << 20, 1 << 20
        ),
        lambda: libpixlstash.wd14_preprocess(np.zeros((1, 1 << 20, 3), np.uint8)),
        lambda: libpixlstash.wd14_preprocess(np.zeros((4, 4, 3), np.uint8), 1 << 20),
    ],
    ids=[
        "two-channels",
        "one-axis",
        "zero-width",
        "unknown-filter",
        "orientation-9",
        "wd14-grey",
        "area-terapixel",
        "pillow-terapixel",
        "wd14-long-strip",
        "wd14-terapixel-output",
    ],
)
def test_bad_input_is_a_value_error(call):
    with pytest.raises(ValueError):
        call()


def _batch_pictures() -> list[Image.Image]:
    """Pictures of different sizes and modes, so threads finish out of order."""
    rng = np.random.default_rng(7)
    pictures = [
        Image.fromarray(rng.integers(0, 256, (h, w, 3), np.uint8))
        for h, w in [(1200, 900), (37, 401), (224, 224), (500, 1999), (3, 3)]
    ]
    pictures.append(Image.fromarray(rng.integers(0, 256, (300, 260), np.uint8)))
    pictures.append(Image.fromarray(rng.integers(0, 256, (90, 640, 4), np.uint8)))
    pictures.append(pictures[0].convert("P", palette=Image.ADAPTIVE, colors=12))
    return pictures


@pytest.mark.parametrize("threads", [None, 1, 3, 64])
def test_clip_batch_is_each_picture_in_order(threads):
    pictures = _batch_pictures()
    inputs = [_clip_input(p) for p in pictures]
    batch = libpixlstash.clip_preprocess_batch(
        [pixels for pixels, _ in inputs],
        nearest=[nearest for _, nearest in inputs],
        threads=threads,
    )
    assert batch.shape == (len(pictures), 3, 224, 224)
    for i, picture in enumerate(pictures):
        np.testing.assert_array_equal(batch[i], clip_preprocess_py(picture))


@pytest.mark.parametrize("threads", [None, 1, 3])
def test_wd14_batch_is_each_picture_in_order(threads):
    pictures = [p for p in _batch_pictures() if p.mode == "RGB"]
    batch = libpixlstash.wd14_preprocess_batch(
        [np.asarray(p) for p in pictures], threads=threads
    )
    assert batch.shape == (len(pictures), 448, 448, 3)
    for i, picture in enumerate(pictures):
        np.testing.assert_array_equal(
            batch[i], ImageLoadingDatasetPrepper.preprocess_image(picture)
        )


def test_an_empty_batch_is_an_empty_array():
    assert libpixlstash.clip_preprocess_batch([]).shape == (0, 3, 224, 224)
    assert libpixlstash.wd14_preprocess_batch([], size=32).shape == (0, 32, 32, 3)


def test_a_bad_picture_names_its_place_in_the_batch():
    good = np.zeros((40, 40, 3), np.uint8)
    grey = np.zeros((40, 40), np.uint8)
    with pytest.raises(ValueError, match="picture 2:"):
        libpixlstash.wd14_preprocess_batch([good, good, grey, good, grey], threads=2)
    with pytest.raises(ValueError, match="picture 1:") as raised:
        libpixlstash.clip_preprocess_batch([good, "not an array"])
    assert isinstance(raised.value.__cause__, TypeError)


@pytest.mark.parametrize(
    "call",
    [
        lambda: libpixlstash.clip_preprocess_batch(
            [np.zeros((4, 4), np.uint8)], threads=0
        ),
        lambda: libpixlstash.clip_preprocess_batch(
            [np.zeros((4, 4), np.uint8)], nearest=[True, False]
        ),
        lambda: libpixlstash.wd14_preprocess_batch(
            [np.zeros((4, 4, 3), np.uint8)], size=0
        ),
    ],
    ids=["zero-threads", "flags-length", "zero-size"],
)
def test_bad_batch_arguments_are_value_errors(call):
    with pytest.raises(ValueError):
        call()


def _bytes_backed(pixels: np.ndarray) -> np.ndarray:
    """A read-only array over a bytes object, as np.asarray(picture) gives."""
    return np.frombuffer(pixels.tobytes(), np.uint8).reshape(pixels.shape)


# Run in its own process: each failure mode crashed the interpreter. While a
# call runs, another thread swaps the array's memory with __setstate__, which
# frees the old memory. Reading the array in place crashed on the freed
# memory; holding rust-numpy's borrow across the call aborted when the borrow
# was released.
_FREED_DURING_A_CALL = """
import threading, time
import numpy as np
import libpixlstash as lp
side = 4096
calls = {
    "resize_pillow": lambda a: lp.resize_pillow(a, 300, 300),
    "resize_area": lambda a: lp.resize_area(a, 4000, 4000),
    "exif_transpose": lambda a: lp.exif_transpose(a, 6),
    "clip_preprocess": lambda a: lp.clip_preprocess(a),
    "wd14_preprocess": lambda a: lp.wd14_preprocess(a),
    "clip_preprocess_batch": lambda a: lp.clip_preprocess_batch([a, a]),
    "wd14_preprocess_batch": lambda a: lp.wd14_preprocess_batch([a, a]),
}
for name, call in calls.items():
    arr = np.ndarray((side, side, 3), np.uint8, buffer=bytes(side * side * 3))
    def swap():
        time.sleep(0.002)
        arr.__setstate__((1, (1, 1, 3), np.dtype(np.uint8), False, bytes(3)))
    thread = threading.Thread(target=swap)
    thread.start()
    try:
        call(arr)
    except ValueError:
        pass  # the swap won the race: a 1 x 1 picture, refused or resized
    thread.join()
    print("survived", name, flush=True)
"""


def test_memory_freed_by_another_thread_during_a_call_is_not_read():
    """Pictures are copied, and released by rust-numpy, before the GIL is."""
    for _ in range(2):
        done = subprocess.run(
            [sys.executable, "-c", _FREED_DURING_A_CALL],
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        assert done.stdout.count("survived") == 7, done.stdout


@pytest.mark.parametrize("backing", ["bytes", "writeable", "fortran"])
def test_every_way_of_handing_over_pixels_gives_the_same_bytes(backing):
    pixels = np.random.default_rng(4).integers(0, 256, (61, 47, 3), np.uint8)
    given = {
        "bytes": _bytes_backed(pixels),
        "writeable": pixels.copy(),
        "fortran": np.asfortranarray(pixels),
    }[backing]
    np.testing.assert_array_equal(
        libpixlstash.resize_area(given, 13, 29),
        cv2.resize(pixels, (13, 29), interpolation=cv2.INTER_AREA),
    )
    np.testing.assert_array_equal(
        libpixlstash.resize_pillow(given, 13, 29),
        np.asarray(Image.fromarray(pixels).resize((13, 29), Image.Resampling.BICUBIC)),
    )
    np.testing.assert_array_equal(
        libpixlstash.exif_transpose(given, 6),
        np.asarray(Image.fromarray(pixels).transpose(Image.Transpose.ROTATE_270)),
    )
    picture = Image.fromarray(pixels)
    np.testing.assert_array_equal(
        libpixlstash.clip_preprocess(given), clip_preprocess_py(picture)
    )
    np.testing.assert_array_equal(
        libpixlstash.wd14_preprocess(given),
        ImageLoadingDatasetPrepper.preprocess_image(picture),
    )
    batch = libpixlstash.wd14_preprocess_batch([given, given], size=64, threads=2)
    np.testing.assert_array_equal(batch[1], libpixlstash.wd14_preprocess(pixels, 64))


def test_a_grey_fortran_array_is_read_in_row_order():
    pixels = np.random.default_rng(5).integers(0, 256, (40, 30), np.uint8)
    np.testing.assert_array_equal(
        libpixlstash.resize_area(np.asfortranarray(pixels), 7, 9),
        cv2.resize(pixels, (7, 9), interpolation=cv2.INTER_AREA),
    )
