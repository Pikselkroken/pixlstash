# libpixlstash: a Rust core for the ML and media work

Status: **step 2 started.** Torch is gone from the backend (step 1). The crate
is at `libpixlstash/` with the resizes, EXIF orientation and the CLIP and WD14
preprocessing. The backend does not call it yet. See "Progress" at the end.

## Goal

A Rust library, `libpixlstash`, that does what the backend needs from its ML
and media libraries, and nothing more. It replaces the Python ML stack
(torch, transformers, scikit-learn, OpenCV, most of numpy and scipy) with small
code of our own, and binds to a few native libraries that are not worth
rewriting.

Porting code from the libraries below is fine: a practical Rust rewrite of
parts of PyTorch, ONNX Runtime or scikit-learn is allowed by their licences,
as long as the copyright notices are kept.

## Where we start from

- Before the torch removal, a Linux NVIDIA pip install was about 3.46 GB of
  wheels across 117 packages. torch and its CUDA libraries were about 3.14 GB
  of that (91 %).
- With every model on ONNX Runtime it is about 1.7 GB, most of it
  onnxruntime-gpu's CUDA and cuDNN libraries. The CPU and Mac desktop runtime
  goes from about 450 MB to about 220 MB.
- By then each model is a pinned ONNX export plus a small pre- and
  post-processing step, which is exactly the part a Rust core would own.

## Licences of what we would port

| Source | Licence | Port into GPL-3.0? |
|---|---|---|
| PyTorch | BSD-3-Clause core, plus bundled BSD, MIT, Apache-2.0 and Zlib parts | Yes, keep notices |
| ONNX Runtime | MIT | Yes |
| onnx (format, protobuf schema) | Apache-2.0 | Yes (fits GPL-3, not GPL-2) |
| scikit-learn, numpy, scipy | BSD-3-Clause | Yes |
| OpenCV | Apache-2.0 | Yes |
| Pillow (its resampling code) | MIT-CMU (HPND) | Yes |
| HF tokenizers, safetensors | Apache-2.0 | Already Rust crates; use them |
| ftfy | Apache-2.0 | Yes |

The NVIDIA CUDA and cuDNN libraries are proprietary. A GPU build loads them at
runtime, as onnxruntime-gpu does today; that does not change.

Model weights are not shipped with PixlStash. The user downloads them, so their
licences are the user's concern, not the library's.

## Native code to keep and bind

These are large, hard to match, and already the best tool. Bind, do not rewrite.

| Library | Language, licence | Used for | Rust binding |
|---|---|---|---|
| ONNX Runtime | C++, MIT | Every model, and the GPU providers (CUDA, ROCm/MIGraphX, CoreML, OpenVINO) | `ort` |
| FFmpeg | C, LGPL/GPL by build | Video decoding, frames, video copies | the binary, as now, or `ffmpeg-next` |
| SQLite | C, public domain | The library database | `rusqlite` |
| libheif and codecs | C/C++, LGPL (x265 is GPL) | HEIC images (pillow-heif today) | `libheif-rs` |
| llama.cpp | C++, MIT | JoyCaption, **only if** it moves to GGUF | `llama-cpp-2` or similar |

Pure-Rust inference engines exist. `tract` is CPU only. `candle` has CUDA and
Metal but no ROCm or CoreML. They are worth a look for small models, but are
not the main path.

## Code to replace with our own

We use a small, well-defined slice of each of these.

- **OpenCV.** About 35 distinct `cv2` calls: GaussianBlur, cvtColor, resize,
  dilate/erode/morphologyEx, fillPoly/fillConvexPoly, distanceTransform,
  connectedComponents(WithStats), warpAffine/warpPerspective, remap,
  Sobel/Laplacian/Canny, threshold, convexHull, floodFill, boxFilter and one
  line-segment detector. All are ordinary image processing (`imageproc`,
  `ndarray`, or a few hundred lines of our own). `cv2.VideoCapture` and
  `VideoWriter` move to FFmpeg.
- **Pillow.** `zune-jpeg` and `image` decode JPEG, PNG and WebP in pure Rust.
  EXIF orientation and piexif-style metadata are small.
- **numpy, scipy, scikit-learn.** A small slice of each, in `ndarray`.
- **torch helpers already gone in Python** and so simple to port: mean pooling
  (SBERT), the aesthetic linear head, the `torch.save` reader
  (`pixlstash/utils/torch_checkpoint.py`, about 150 lines), and the PixlStash
  tagger's Grad-CAM, which is a closed-form formula over a forward-pass output
  because its head is pool, LayerNorm, Linear.

## The risk: preprocessing must match exactly

Inference is the easy part; ONNX Runtime does it. The risk is that resizing
and colour conversion differ slightly between libraries, and those differences
change vectors and tags that libraries already store.

- **Pillow's bicubic resize** is CLIP's first step. Port Pillow's
  `ImagingResample` exactly.
- **OpenCV's `INTER_AREA` resize** is WD14's. Port it exactly.
- **`GaussianBlur` and the other filters** feed stored scores in the Studio and
  quality code. Port them exactly or prove the scores do not move.

## Acceptance tests already exist

The torch removal added reference files the Python code must match. A Rust
version has to match the same files, so stored embeddings and scores stay
valid:

- `tests/regression/sbert_reference_vectors.json`: SBERT, within 1e-5.
- `tests/regression/clip_reference_vectors.json`: CLIP images and texts,
  within 1e-5, including odd image shapes and text that needs cleaning.
- `tests/regression/torch_checkpoints/`: torch-written checkpoints, the
  aesthetic scores torch gave, and every tensor kind the reader handles.

Each model still to move (WD14, the PixlStash tagger, Florence-2, the
segmentation and depth models) should get its own reference file in the same
style as it is moved to ONNX Runtime, before any Rust work starts.

## Suggested order

1. Finish removing torch from the Python backend, with a reference file per
   model.
2. Start `libpixlstash` with the image path: decoding, EXIF orientation, the
   exact Pillow and OpenCV resizes, normalisation. Prove it against the
   reference files through Python bindings (PyO3), so the Python backend can
   call it before anything else moves.
3. Move the models one at a time behind the same bindings: CLIP and SBERT
   first (their references exist), then WD14 and the PixlStash tagger.
4. Move the OpenCV-based Studio and quality code.
5. Decide then how much of the server itself moves to Rust.

## Progress

Step 1 is done: every model runs on ONNX Runtime or llama-server, and no
install pulls in torch.

Step 2, in `libpixlstash/` (Rust, PyO3 bindings, built with maturin):

- Done, and byte for byte the same as the Python it replaces:
  - Pillow 13's `Image.resize` for every filter, including the RGBA
    premultiply and the nearest-neighbour path.
  - OpenCV 5.1's `INTER_AREA` resize: the whole-number shrink, the general
    shrink, and the linear path it takes when a side grows.
  - EXIF orientation as `ImageOps.exif_transpose` applies it.
  - CLIP preprocessing (the bicubic resize to 224, the centre crop, the
    normalisation) and WD14's (BGR, white padding to a square, the area
    resize).
- Proved by `libpixlstash/tests/test_parity.py`, which compares exact bytes
  with Pillow, OpenCV and the backend's own preprocessing, including the CLIP
  reference images. The `libpixlstash` workflow runs it with the Rust unit
  tests, clippy and rustfmt.
- `libpixlstash/benches/bench_preprocess.py` compares speed, per picture and
  as throughput. Pillow's passes use vector instructions, with an AVX2 build
  chosen at run time. WD14 reads its padded square a row at a time instead of
  building it. Threads go across pictures (the `_batch` functions), not inside
  one. Every picture is copied in while the GIL is held: reading numpy's
  memory in place was tried and crashed in review. See the crate's README
  for why, and why decoding in Rust is the way to drop that copy.
- Decoding JPEG, PNG and WebP to Pillow's RGB bytes, in pure Rust
  (`zune-jpeg`, `png`, `image-webp`), with the orientation the backend's
  `exif_transposed` reads, including its rules for broken EXIF. Proved by
  `libpixlstash/tests/test_decode.py`. Damaged files are refused where
  Pillow refuses them; the limits are listed in the crate's README.
- The first processing chain, file to vector: `chain::ClipImage` reads,
  decodes, preprocesses and runs CLIP's visual model with ONNX Runtime
  (loaded at run time through `ort`), as the image-embedding task does.
  Proved within 1e-5 by `libpixlstash/tests/test_clip_chain.py`, against
  open_clip's reference vectors and the Python task path.
- The WD14 chain, file to tags: `chain::Wd14` reads, decodes, turns
  upright, preprocesses, runs the tagger and picks and names the tags as
  `WD14Service.tag_images` does. Proved by
  `libpixlstash/tests/test_wd14_chain.py`: the same tags, exactly.
- Not done:
  - GIF, BMP, TIFF and HEIC decoding.
  - GPU execution providers for the Rust sessions.
  - The other models, and video frames for the tagger.
  - Wiring into the backend and shipping the native wheel with the desktop
    app.
