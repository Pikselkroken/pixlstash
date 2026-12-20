# libpixlstash

The first part of a Rust core for PixlStash: the image steps its models start
with, reproduced byte for byte. The plan for the rest is in
`docs/libpixlstash-plan.md`.

The backend does not use it yet. This crate and its tests come first, so the
switch can be made knowing the stored vectors, tags and scores stay valid.

## What it does

| Function | Reproduces |
|---|---|
| `pillow::resize` | Pillow's `Image.resize` for `L`, `RGB` and `RGBA` images: box, bilinear, hamming, bicubic and Lanczos |
| `pillow::resize_nearest` | Pillow's nearest neighbour, which it also uses for every `P` and `1` image |
| `opencv::resize_area` | `cv2.resize` with `INTER_AREA`, on all three of OpenCV's paths |
| `orient::exif_transpose` | `ImageOps.exif_transpose`, given the orientation value |
| `preprocess::clip_preprocess` | `clip_service.preprocess_image`: CLIP's resize, crop and normalisation |
| `preprocess::wd14_preprocess` | `ImageLoadingDatasetPrepper.preprocess_image`: WD14's padding and resize |

From Python, `clip_preprocess_batch` and `wd14_preprocess_batch` prepare a
list of pictures into one array, several pictures at a time.

Decoding is not here yet. Pillow decodes JPEG with libjpeg-turbo, and a
different decoder gives slightly different pixels, so decoding needs its own
proof before it moves.

Sizes are limited where Pillow limits them: an image may have at most
178,956,970 pixels (twice Pillow's `MAX_IMAGE_PIXELS`) and a side of at most
2^20. WD14 pads pictures with a long side of up to 32,768 pixels, whatever the
pixel count of the square: it never builds the square, but reads it a row at a
time. Anything larger is a `ValueError`. Without these limits a request for an
impossible size would abort the process, because Rust does not return an error
when an allocation fails.

## Speed: vectors within a picture, threads across pictures

- **Vector instructions.** Pillow's two passes are integer dot products. They
  are written so the compiler vectorises them, and built twice on x86-64: for
  any x86-64 CPU, and for AVX2, chosen at run time (`src/simd.rs`). The base
  x86-64 set has no 32-bit vector multiply, so AVX2 more than halves them.
  Integer sums do not depend on their order, so both builds give Pillow's
  bytes; a test compares them. OpenCV's area resize sums floats, whose result
  depends on the order, so it keeps OpenCV's order and stays scalar. It is
  still a little faster than OpenCV on one thread.
- **No copies WD14 does not need.** The Python code copies the picture to BGR
  and then onto a white square before resizing. Here the resize reads the
  square a row at a time, swapping and padding each row as it goes.
- **Threads across pictures, not within one.** One picture's work is a few
  milliseconds, and pictures are independent. So the batch functions give each
  thread a whole picture, and each function releases the GIL, so the backend's
  own loader threads run side by side too. Splitting one picture across
  threads would add coordination for no gain in throughput.
- **Every picture is copied in, while the GIL is held.** Reading numpy's
  memory in place, with the GIL released, was tried and is not safe. No
  check from Python's side holds: clearing the array's writeable flag leaves
  other views and the array it views writeable; and even a read-only array
  over a `bytes` object can change, because numpy makes writeable arrays over
  `bytes` (an unpickled array is one), and `ndarray.__setstate__` from
  another thread frees the memory mid-call, which crashed the process.
  `tests/test_parity.py` keeps that case as a test.
- **The copy is cheap where it counts.** Much of the cost of copying a
  12-megapixel picture was the kernel handing out the pages of a fresh
  buffer, and the copy holds the GIL, so a batch's threads queued behind it.
  Each batch thread now reuses one buffer. On 12-megapixel photos that took
  CLIP's batch from 59 to 94 pictures a second on 4 cores. Reading in place
  would give about 200; decoding in Rust gets there safely, since the
  pixels never pass through numpy.

## Why byte for byte

People's libraries already hold vectors, tags and scores made from Pillow's
and OpenCV's resizes. A resize that is one level off in one pixel changes
them. So the ports keep the originals' arithmetic exactly: Pillow's 22-bit
fixed-point weights and 8-bit intermediate image, OpenCV's `f32` area sums in
their original order and its 11-bit linear weights. Each is commented where it
looks odd.

The tests in `tests/test_parity.py` compare every function with Pillow,
OpenCV and PixlStash's Python, with no tolerance. They include the images the
stored CLIP reference vectors were made from.

## Build and test

```
cd libpixlstash
cargo test                                    # the Rust tests, no Python needed
pip install maturin && maturin develop --release
cd ..
python -m pytest libpixlstash/tests           # the parity tests
python libpixlstash/benches/bench_preprocess.py
```

`maturin develop` needs a virtual environment with PixlStash installed
(`pip install -e .` in the repository root), because the tests compare with its
Python code.

## Licence

GPL-3.0-only, as PixlStash. The Pillow and OpenCV ports keep their sources'
notices; see `THIRD_PARTY_NOTICES.md`.
