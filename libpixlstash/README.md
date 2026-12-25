# libpixlstash

The first part of a Rust core for [PixlStash](https://github.com/pikselkroken/pixlstash):
the image steps its models start with, reproduced byte for byte, and the
first processing chains, from a picture's file to its CLIP vector or its
WD14 tags. The plan for the rest is in `docs/libpixlstash-plan.md` in the
PixlStash repository.

PixlStash needs it to start. It reads and prepares pictures with it, so the
stored vectors, tags and scores match those made before. It is published on
its own because it holds native code: one wheel per platform, built once,
instead of a compiler on every machine that installs PixlStash.

```
pip install libpixlstash
```

## What it does

| Function | Reproduces |
|---|---|
| `decode::decode` | `Image.open(...).convert("RGB")` for JPEG, PNG and WebP, plus the orientation `exif_transposed` turns by |
| `pillow::resize` | Pillow's `Image.resize` for `L`, `RGB` and `RGBA` images: box, bilinear, hamming, bicubic and Lanczos |
| `pillow::resize_nearest` | Pillow's nearest neighbour, which it also uses for every `P` and `1` image |
| `opencv::resize_area` | `cv2.resize` with `INTER_AREA`, on all three of OpenCV's paths |
| `orient::exif_transpose` | `ImageOps.exif_transpose`, given the orientation value |
| `preprocess::clip_preprocess` | `clip_service.preprocess_image`: CLIP's resize, crop and normalisation |
| `preprocess::wd14_preprocess` | `ImageLoadingDatasetPrepper.preprocess_image`: WD14's padding and resize |

From Python, `clip_preprocess_batch` and `wd14_preprocess_batch` prepare a
list of pictures into one array, several pictures at a time.

From Python, `decode(data)` and `read(path)` give the RGB pixels and the
orientation; with `upright=True` the pixels come turned upright.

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

## Decoding

Every decoder gives Pillow's bytes. Most are pure Rust; HEIC, HEIF and AVIF
use the C libraries Pillow's plugins use, at the same versions:

- **JPEG**: `zune-jpeg`. It reproduces libjpeg-turbo's integer IDCT and fancy
  upsampling, the decoder Pillow's wheels ship, for every chroma subsampling,
  progressive files, restart markers, grey and CMYK.
- **PNG**: the `png` crate, then Pillow's conversions to RGB: palette lookup,
  alpha dropped, low bit depths scaled, 16-bit colour cut to its high byte,
  and 16-bit grey clipped at 255 (Pillow's `I;16` to `RGB` does that).
- **WebP**: `image-webp`, lossy and lossless, with alpha dropped.
- **GIF**: our own, the first frame with Pillow's palette rules, including
  how its decoder reads on past an early end code.
- **BMP**: our own, the layouts Pillow reads from a file that starts with
  `BM`: 1, 4, 8, 16, 24 and 32 bits, bit fields, RLE4 and RLE8, and the
  OS/2 header.
- **TIFF**: our own, the first image, turned upright as Pillow 13 turns it.
  Uncompressed strips follow Pillow's raw reader, including the memory-mapped
  path and its rows for orientations 5 to 8. Compressed strips follow
  libtiff: PackBits, LZW (both forms, ported from libtiff), Deflate through
  `miniz_oxide` with zlib's rule for the checksum, and JPEG through
  `zune-jpeg`. Fax, planar storage, uncompressed YCbCr and a few rarer
  layouts are refused by name; the list is at the top of `src/tiff.rs`.
- **HEIC and HEIF**: libheif 1.23.7 with libde265 1.1.3, the build
  pillow-heif 1.9.0 ships, called as its plugin calls them (`src/heif.rs`).
  libheif turns and crops the picture; pillow-heif's edits to the EXIF and
  XMP orientation are copied, so the backend does not turn it twice. A HEIF
  holding AV1 is refused, as pillow-heif has no AV1 decoder.
- **AVIF**: libavif 1.4.2 with dav1d 1.5.3 and libyuv, built as Pillow's
  wheels build them, called as Pillow's `_avif.c` calls them
  (`native/avif_shim.c`, `src/avif.rs`). libheif also reads AVIF, but its
  colour conversion is not libyuv's: its pixels were up to 90 levels away
  from Pillow's. The orientation is the one Pillow writes into the EXIF from
  the file's rotation and mirror boxes.

The orientation is read where Pillow reads it (JPEG APP1, the PNG `eXIf` and
text chunks, the WebP `EXIF` and `XMP ` chunks), with Pillow's rules for
broken blocks: the first entry for a tag wins, the first of several values
counts, an entry with no data is skipped, a block that does not parse leaves
the picture as stored, and XMP is read only when the block has no tag.
`tests/test_decode.py` checks random pictures in every mode and random, often
broken, metadata against Pillow and the backend's `exif_transposed`.

Damaged files are refused where Pillow refuses them:

- A truncated JPEG is refused. One with damaged scan data opens, as
  libjpeg-turbo opens it: it is decoded strictly first, and again leniently
  when the file reaches its end-of-image marker.
- A PNG cut after its last row opens, as an interrupted download does in
  Pillow. Damaged pixel data is refused by its chunk's CRC.

Memory is bounded where a small file could ask for much of it:

- `read` takes only a regular file of at most 1 GiB. A named pipe or a
  device is refused before it is opened.
- A PNG's ICC profile, text chunks and their total are held to Pillow's
  limits (1 MiB each, 64 MiB in all) and refused past them, as Pillow
  refuses them. The profile is never unpacked further: `convert("RGB")`
  ignores it.
- The unpacking work for a PNG's compressed chunks is bounded in all
  (128 MiB), including chunks that fail to unpack.
- The size is checked from the header before the pixels are allocated. A
  picture that fits the size limit but not in memory raises `MemoryError`,
  as Pillow's does, and the task reads it again later. The pixels and the
  upright turn's copy are reserved in a way that can fail. `zune-jpeg`
  allocates its own working memory with no way to fail, and `image-webp`
  fails cleanly only at the limit described below, so that memory is
  reserved and given back first. Per pixel: two bytes for
  each component of a progressive JPEG (six for RGB, eight for CMYK), four
  for each component of a baseline JPEG whose components come in separate
  scans, four for lossy WebP without alpha, and eight for WebP with alpha,
  lossless or animated. A WebP also counts one copy of the file, which the
  lossy decoder makes. That is a check, not a guarantee: memory another
  thread takes in between can still stop the process. A decode that needs
  more than 256 MiB waits for any other such decode, so two large pictures
  do not pass the check together and then both allocate.
- Where to expect `MemoryError`: under a process memory limit such as
  `RLIMIT_AS`, and on Windows, where memory is committed when it is
  reserved. On Linux and macOS without a limit, reserving rarely fails, and
  the system stops a process that runs out instead. A container's memory
  limit works that way too. Pillow behaves the same.
- A VP8 frame whose own header gives another size than its picture, or its
  animation frame, is refused before it is decoded, as libwebp refuses it.
  The VP8 decoder would size its planes from that header. A chunk that
  says it runs past the end of the file is checked too, since the decoder
  reads it.
- A memory check can still race below 256 MiB: two smaller decodes can
  pass their checks together. A shared byte budget would close that; it
  is not built.
- A panic in the crate is a bug. Every function and method of the module
  turns it into `libpixlstash.InternalError`, a `RuntimeError`, so
  `except Exception` catches it and a caller can tell it from a model's
  failure. In the processing chains it fails only that picture.

A lossless WebP's Huffman tables are not bounded by its size. A picture
can name up to 65,536 groups of five tables, and a group's tables take up
to 50 KiB, so a file of a few MB could make the decoder take gigabytes.
Two changes bound that:

- The crate uses `image-webp` 0.2.5 with upstream pull request #211
  (image-rs/image-webp), from the fork `Pikselkroken/image-webp`, pinned
  by commit. It builds only the groups the picture uses and still checks
  the others, as libwebp does. A 3.8 MB file of one pixel that names
  65,536 groups took about 670 MB before; now it takes almost nothing. Go
  back to crates.io once a release has the fix.
- A picture can still use all its groups: 65,536 in a 1024x1024 picture
  with 4x4 blocks. So `image-webp` is held to a memory limit: the working
  memory checked above, room for the lossy decoder to grow its buffer for
  the file, and 160 MiB for the tables (`WEBP_TABLE_BYTES`). libwebp's
  encoder writes at most 2,600 groups, at most 130 MiB of tables. Only the
  working memory is checked before decoding. The rest is a ceiling that
  almost no picture comes near, so a small WebP does not need it free. A
  picture that needs more is valid but refused with a `ValueError`
  ("libpixlstash does not decode this picture"), and the backend holds it
  as undecodable until the file changes. Pillow needs about 370 MB for the
  1024x1024 example; here it would take about 670 MB.

`test_huffman_tables_stay_within_the_webp_memory_limit` checks both files
under a 300 MiB limit. Other tests check that each group paints its own
blocks and that a picture with 2,600 groups still decodes.

Known limits, all on damaged files:

- Where libjpeg-turbo repairs damaged scan data, the pixels near the damage
  can differ from Pillow's. In a sweep of random bit flips, 62 of about 700
  damaged JPEGs opened with different pixels, and 14 that Pillow refused
  opened here.
- A PNG cut within the last two bytes of its compressed data opens in Pillow
  and is refused here. A PNG with a bad CRC where Pillow does not check one
  (the pixel chunks' own) is refused here too.
- Only the first frame of an animation is decoded. The backend reads
  animations through its video path.
- libtiff refuses some broken TIFF directories, such as an entry that
  points past the end of the file, that open here when the strips the
  picture needs are whole. A random sweep finds about one in a thousand.
- A TIFF whose strips or tiles declare more than four times the picture's
  data, and more than 256 MiB, is refused. Pillow reads such a file, for
  minutes, decoding data it then throws away: a 1 MB file can keep it busy
  for an hour. Tiles that pad a small picture stay well inside the limit.
  For the same reason a TIFF whose offset lists would outgrow its picture,
  or a tag other than the offsets with more than a million values, is
  refused before the values are read. Pillow opens two rare kinds of such
  files: more than 524,288 tiles smaller than the 16 by 16 pixels TIFF
  allows, and more than 524,288 one-row strips under 43 pixels wide.
- TIFF LZW is 1.4 to 2 times slower than libtiff's, depending on the
  picture. Deflate and PackBits are as fast or faster.
- HEIC, HEIF and AVIF are checked against Pillow on x86-64 Linux only.
  The C libraries pick their own SIMD code for each processor, and are
  written to give the same pixels on each.

## Preparing pictures for a task

`prepare` makes, from one decode, what a backend task makes from each
picture before its model runs. The task keeps its model; only the picture
work moves here, off the GIL.

- `clip_prepare_files(paths, workers, cancel)`, for the image embedding
  task: CLIP's input and the dHash, from the picture as stored (the task
  does not turn it upright). The dHash is the task's: Pillow's
  `convert("L")`, a LANCZOS resize to 9 by 8, and 16 hex digits. It gives
  the inputs, the hashes, and for each picture that failed its exception:
  `OSError` with its `errno` for a file that cannot be read, `MemoryError`,
  `ValueError` for one that does not decode, `Cancelled` for one a
  cancelled batch did not start. The others are still made.
- `clip_prepare_frames(frames)`, the same for frames already decoded, such
  as a video's, and `dhash(image)` for one picture.
- `Cancel()` is the flag a batch checks between pictures.

`tests/test_prepare.py` compares them with the task's own Python on every
format the crate reads.

## Processing chains

The goal is a backend without Python, and the processing chain comes first:
the work every new picture goes through. With the `onnx` feature (on in the
Python module), the crate runs models with ONNX Runtime, and `chain` takes a
picture's file to a model's answer the way a backend task does:

- `chain::ClipImage`, from Python `ClipImageModel`: the image-embedding task.
  It reads the file, decodes it as stored (the task does not turn it
  upright), preprocesses it, runs the CLIP visual model and scales the vector
  to unit length. `embed_files` takes a list of paths and gives the vectors
  and, for each picture that failed, its exception: `OSError` for a file
  that cannot be read, `ValueError` for one that does not decode,
  `RuntimeError` for a failed run. The others are still made.
- `chain::Wd14`, from Python `Wd14Model`: the tagging task. It reads the
  file, decodes it and turns it upright, as the tagger's loader does,
  preprocesses it, runs the WD14 model, and picks the general tags at or
  above the threshold, most probable first, named as the backend names
  them. The tag list is read from `selected_tags.csv` (at most 16 MiB)
  with Python's CSV rules. `tag_files` gives the tags; `probabilities` gives the numbers.
  The threshold is compared in `float32`, as numpy compares it.

A model output that is not finite fails that picture with a
`RuntimeError`, so a NaN row always comes with its error. Videos are not
read here yet: the tagger takes their first frame through OpenCV.

ONNX Runtime is not linked in. `runtime::load` (`load_onnxruntime` in Python)
loads its shared library at run time, once per process; the `onnxruntime`
package's copy works, and so will a copy shipped beside a Rust binary. The
API level is that of 1.24, the oldest the backend allows. Its threads do not
spin between runs, because here they would spin while other threads decode.

`tests/test_clip_chain.py` checks the vectors against open_clip's reference
vectors and against the Python task path, within 1e-5.
`tests/test_wd14_chain.py` checks WD14's probabilities against the Python
tagger's within 1e-5, and its tags exactly, at thresholds of 0.85, 0.35
and 0.05.

`benches/bench_chain.py` times both chains against the Python paths. On 4
CPU cores, 16 JPEG files, in pictures per second. Four runs on a shared
machine varied a lot, so each figure is a range:

| Picture | Step | Python task path | Rust chain |
|---|---|---|---|
| 4000x3000 | CLIP | 5.5 to 10.2 | 7.3 to 13.8 |
| 1920x1080 | CLIP | 5.4 to 19.9 | 12.3 to 17.6 |
| 4000x3000 | WD14 | 1.4 | 1.7 |
| 1920x1080 | WD14 | 1.7 to 1.8 | 1.8 |
| 4000x3000 | decode and prepare only | 7.5 to 14.9 | 12.3 to 25.9 |
| 1920x1080 | decode and prepare only | 69 to 85 | 108 to 138 |

On the CPU the model sets the pace, and neither side is clearly ahead.
Python runs CLIP on all 16 pictures at once; the chain runs one picture
at a time. Without the model, Rust decodes and prepares 1.6 to 1.9 times
as many pictures, and that is what sets the pace on a GPU.

Turning off spinning made the most difference: with it on, the Rust chain was
no faster than Python on camera photos. The Python backend's own sessions
spin, and may gain from the same change.

Not done yet: GPU execution providers, the other models, batches of
several pictures in one run, and the backend calling the chains.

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

The Python module (`--features python`, the default for `maturin`) links the
C libraries for HEIC, HEIF and AVIF, and the plain `cargo test` above does
not. Build them once first:

```
python native/build.py      # needs cmake, ninja, meson, nasm, git and a C++ compiler
cargo test --features native
```

`build.py` fetches each library at a pinned version, checks it, and builds
it static, with its symbols hidden, into `target/native`. `build.rs` reads
`target/native/link.txt`, or the folder in `LIBPIXLSTASH_NATIVE`.

## Licence

GPL-3.0-only, as PixlStash. The Pillow and OpenCV ports keep their sources'
notices; see `THIRD_PARTY_NOTICES.md`. The decoders are dependencies, not
ports: `zune-jpeg` (MIT, Apache-2.0 or Zlib), `png`, `image-webp` and
`miniz_oxide` (each MIT or Apache-2.0), and for models `ort` and `ort-sys`
(MIT or Apache-2.0) and `libloading` (ISC). Their notices must ship with any
built wheel, as must ONNX Runtime's (MIT) when a build ships its library. The
linked C libraries are libheif and libde265 (LGPL-3.0-or-later), libavif and
dav1d (BSD-2-Clause) and libyuv (BSD-3-Clause); their licence files are in
`target/native/licenses` after a build, and a wheel must carry them too.
