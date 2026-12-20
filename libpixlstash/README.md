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

Decoding is not here yet. Pillow decodes JPEG with libjpeg-turbo, and a
different decoder gives slightly different pixels, so decoding needs its own
proof before it moves.

Sizes are limited where Pillow limits them: an image may have at most
178,956,970 pixels (twice Pillow's `MAX_IMAGE_PIXELS`) and a side of at most
2^20. WD14 pads pictures with a long side of up to 32,768 pixels, whatever the
pixel count of the square. Anything larger is a `ValueError`. Without these
limits a request for an impossible size would abort the process, because Rust
does not return an error when an allocation fails.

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
