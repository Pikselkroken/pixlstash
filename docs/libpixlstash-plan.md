# libpixlstash: a Rust core for the ML and media work

Status: **step 3 started.** Torch is gone from the backend (step 1). The crate
lives in its own repository, github.com/pikselkroken/libpixlstash, and
PixlStash installs it from PyPI. It decodes pictures and runs CLIP and WD14 from a file to a
vector or tags (steps 2 and 3). The backend does not call it yet. The next
step is step A0 of "The background task system in Rust": measure where the
GIL goes, then let today's tasks call the crate for whole batches.
"Progress" is at the end.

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
| libheif, libde265 | C/C++, LGPL-3.0 (x265, the encoder, is GPL and not built) | HEIC and HEIF | our own FFI in `src/heif.rs`, linked static |
| libavif, dav1d, libyuv | C/C++, BSD-2 and BSD-3 | AVIF | a small C shim, `native/avif_shim.c`, linked static |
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
5. Decide then how much of the server itself moves to Rust. Decided: the
   per-picture work leaves the GIL first, inside today's tasks, and the
   models move to Rust's ONNX Runtime at the end. The planner moves only
   if measurements show the GIL is still the limit. The routes, services
   and database schema stay in Python for now. See the next section.

## The background task system in Rust

The goal is no background work on the GIL, and in the long run no Python
in the backend at all. We get there in measured steps. Each step ships on
its own and leaves the server working.

Two reviews shaped this order. The first found that a Rust planner and
Rust writes need far more than a few small contracts (see "What a Rust
planner needs first"). The second found that the first step must decode
each picture once, cover the default tagger, ship the native module and
handle errors from day one. So:

- **A0:** measure where the GIL goes today, and write down the rule that
  decides step C.
- **A:** today's Python tasks call Rust for whole batches. Each picture is
  decoded once, and Rust returns everything the task makes from it. The
  module ships on every install.
- **B:** more per-picture work moves the same way, including the PixlStash
  tagger's post-processing.
- **C:** a Rust planner and Rust writes, only if A0's rule says so.
- **D:** the models move from Python's ONNX Runtime to Rust's, all at once.

### What each side owns in the end

- **Rust:** the per-picture processing (decode, prepare, run the model,
  post-process) and every model session. If step C goes ahead: the work
  planner, the finders that are plain SQL, and the CPU and GPU queues and
  workers.
- **Python, until the services move:** the routes, the services, the ORM
  models, the Alembic migrations, authentication and authorization, the
  hub, the VRAM arbiter, third-party plugins, and the service tasks (see
  "Each task type").

It runs in the backend's own process, as part of the PyO3 module. A
separate process was considered. It would isolate a Rust abort from the
server, and it would remove the SQLite and ONNX Runtime problems below. But
it needs an IPC protocol, a second binary to ship, and authentication on
the socket. Every call across the line is plain data, never a Python
object, so that move stays open.

### Rules that hold at every step

1. **One copy of SQLite per process.** On Linux and macOS, SQLite's file
   locks belong to the process. Two copies of the library in one process
   do not see each other's locks, for writers or for WAL readers: both are
   let in, and the library can be damaged. Nothing logs it, and Windows
   does not show it. In the desktop runtime SQLite is built into the
   interpreter and exports nothing. On a distribution's Python it is the
   system `libsqlite3`. Either way, a Rust binding such as `rusqlite` would
   be a second copy. Until step C settles this, Rust does not open the
   library or the hub at all. It returns plain data, and Python's writer
   thread writes it.
2. **One ONNX Runtime runs the models at a time.** The `onnxruntime` Python
   module has ONNX Runtime built in. `libonnxruntime.so` beside it, which
   Rust loads, is a second copy, with its own thread pools and, on the GPU,
   its own memory. Until step D every model runs in Python's. Step D moves
   them all to Rust's at once, so the two never both hold a model.
3. **One planner and one GPU lane.** Dependencies between task types
   (`depends_on`), the planner hold, in-flight limits, claimed ids, back-off,
   the idle unload and the CUDA suspend for training all assume one
   planner and one GPU worker. On Metal, two threads on the device end the
   process. So nothing schedules GPU work beside the Python planner until
   step C replaces it, in one step.
4. **Python's verdict on the library is the only one.** Python decides
   whether a library opens, opens as an older build, or is refused
   (`SCHEMA_FLOOR`, `docs/backend_architecture.md` §12.4). It passes that
   verdict to Rust. Rust never decides it on its own.
5. **No Python call on Rust's hot path.** A Rust batch takes no GIL from
   the first file to the last result. Rust functions take file paths, not
   pixels: pixels from Python are copied in while the GIL is held. Plugins
   are the exception, and they take the GIL only for their own call.
   The image embedding task has one more: a still that is 16-bit grey, CMYK
   or transparent is turned to RGB in Python (`opaque_rgb`), because the
   crate would give other colours than the picture shows. The file's header
   decides this before the crate sees the picture, so it is no second try
   after a refusal (rule 6). The exception ends when the crate does these
   steps itself.
6. **No fallback.** The native module is required (see "Shipping"). A
   picture Rust refuses is not handed to Pillow: it is judged by its error,
   as a picture Pillow refused was (step A, "Errors"). A fallback would keep
   the Python decoders, and removing them is the point.

### Step A0: measure first

Nothing in the repository measures time lost to the GIL. Decoding, ONNX
Runtime, OpenCV and SQLite already release it. Today's preloads decode and
prepare off the GIL already, so step A is mostly about speed and memory,
not GIL time. What holds the GIL is Python: the ORM and its flush hooks,
the finders, the planner, the plugins and the event thread.

Measure before any step A code is written, and again after each step. The
script is `scripts/measure_gil.py`, so each step can run it again.

- **Who holds the GIL:** `py-spy record --gil` during each load. Report the
  share of sample ticks with any GIL holder, and that share split into
  buckets: the planner and the finders of the task types step C would move,
  their writer-thread work, routes, the event thread, plugins, everything
  else. py-spy works with the desktop runtime's Python on Linux (checked).
  On macOS it needs root and will not attach to the signed app, so measure
  a development run of the same runtime. In Docker it needs `SYS_PTRACE`.
- **Who waits for it:** one thread that sleeps 5 ms in a loop and records
  how late it wakes. This works on every platform and in the packaged app.
- **Who caused each stall:** a sample every 10 ms cannot say what held the
  GIL during one 300 ms stall. So the waiting thread also writes a
  heartbeat to a shared file, and a watchdog in its own interpreter
  (`gil_watchdog.py`) runs `py-spy dump` when the heartbeat is 100 ms old.
  The dump names the thread that holds the GIL and its stack.
- **Speed:** pictures per second per task type, and each batch split into
  prepare, model and write. The `[EMBED_TIMING]`, `[TAG_PRELOAD]` and
  `[PIPELINE_PASS]` log lines exist already; the script raises the two task
  loggers to DEBUG to get them. The writer thread already times every
  write's wait and run for its slow-write warning; the script records those
  times for every write.
- **Routes:** how fast a grid page, search and a picture's detail answer.
- **Three loads:** an import of a few thousand pictures; a backlog with no
  import (a library whose derived columns are empty); and the routes during
  the backlog. Each on a machine with a GPU and on one without. On a GPU
  the model is quick, so Python is a larger share.
- **Snapshots:** the time a snapshot capture takes during a backlog (the
  script takes a manual one each minute). It computes every empty metadata
  hash, and step C would leave many empty.

**The rule for step C, written before the numbers:** step C goes ahead only
if, during a backlog on either machine, step C's bucket holds the GIL for
more than 25 % of wall time, or the waiting thread is late by more than
20 ms at the 95th percentile and step C's bucket is the largest holder.
The owner may change the thresholds once, before the first measurement,
not after.

### Step A: one decode per picture, off the GIL

The Python tasks stay. Where a task decodes and prepares pictures, it calls
one Rust function for the whole batch. The function releases the GIL until
every picture is done. It decodes each picture once and returns everything
the task makes from it.

**The functions.** Each returns its arrays, per-picture results and a map
of the pictures that failed, with an exception for each.

- `clip_prepare_files(paths, workers, cancel)`, for the image embedding
  task: the CLIP input and the dHash, from one decode, not turned upright
  (the task does not turn it). The dHash is Pillow's `convert("L")` and a
  LANCZOS resize to 9 by 8 of the full frame. The crate has Pillow's
  resize already. It needs `convert("L")` and a parity test on the 16 hex
  digits.
- `pixlstash_tagger_prepare_files(paths, crops, workers, cancel)`, for the
  tag task with the PixlStash tagger, the default: the full-pass input (a
  bilinear resize to 576) and the quality crop, from one upright decode.
  `crops` gives each picture's crop as plain data: the largest face's box
  and the face scale, or "centre". Rust ports `expand_bbox_to_square` and
  its checks (a degenerate box, a box outside the frame, a face too small
  to judge) and returns the crop's kind with its pixels. The crop is cut
  from the full frame and resized bilinear to the target, as today.
- `wd14_prepare_files(paths, size, workers, cancel)`, after that: WD14's
  padded, area-resized square, from one upright decode.
- They return `uint8` pixels where the model takes a late cast, not
  `float32`. A float32 WD14 input is 2.4 MB a picture against 0.6 MB, and
  the batch is held from the time it is queued.

**Getting the input to the model.** The tag task passes pictures to the
plugins as `preloaded`, `{path: PIL.Image}`, and each plugin prepares them
again. A second argument, `prepared`, carries ready arrays for the built-in
PixlStash tagger and WD14, through `TaggingWorkflow.tag_images` to the
plugin. Third-party plugins do not see it, and `preloaded` keeps its
meaning. The model still runs in Python's ONNX Runtime (rule 2), on the GPU
or the CPU as today.

**What goes to Rust and what stays.** The task first splits the batch with
`VideoUtils.is_multiframe_file`: Rust reads only the first frame of an
animation. Videos and animations are read frame by frame in Python, with
OpenCV, and their frames prepared by the crate. GIF, BMP, TIFF,
HEIC, HEIF and AVIF are decoded in the crate; `libpixlstash.gif_is_animated` replaces Pillow's
`is_animated` for GIF. For the image embedding task the
aesthetic score, the non-finite deferral, the prompt match reset and the
likeness queue stay in Python. For the tag task the sentinels, human
labels, locked pictures, prediction rows and anomaly scores stay, until
step B.

**Errors.** These hold from the first release of step A:

- Each failure is an exception the task already understands: `OSError`
  with its errno for a file that cannot be read, `MemoryError` for a
  picture there is no memory for, `ValueError` for one that does not
  decode, `RuntimeError` for a model error or a bug in the crate. The
  unprocessable-image registry decides from these, as it does now.
- A panic in the crate is `libpixlstash.InternalError`, a `RuntimeError`,
  never `PanicException`. In a batch it fails that picture, not the batch.
  Done.
- The JPEG and WebP decoders and the upright turn check their memory first,
  so a picture too large for the memory left is a `MemoryError` that the
  task retries later, as Pillow's is. Large decodes take that check one at
  a time. Done, with one limit: the check reserves the decoder's working
  memory and gives it back, so memory another process takes in between can
  still end the server. `MemoryError` only shows under a memory limit or
  on Windows; elsewhere the system stops the process, as with Pillow.
- A picture Rust refuses is not tried again in Python, even where Pillow
  might open it (Rust and Pillow disagree on some damaged files). The
  registry judges it by its error, as it judged Pillow's: a read that can
  clear by itself is tried again later, and anything else is held as
  undecodable until the file changes. A JPEG Pillow refuses but Rust opens
  is used.
- The embedding task writes a crash marker, a small file in the library
  folder that names the pictures, before each native call, and removes it
  after. Python's `faulthandler` writes a crash of the server to `crash.log`
  beside `server-config.json`. A marker left behind counts only if the same
  run logged a crash after the call began, so a forced quit counts for
  nothing. After a crash the pictures in the marker are read one at a time.
  One that crashes PixlStash again then is set aside, and the log names it,
  until its file or the version of a library that reads it changes:
  libpixlstash, OpenCV, Pillow or pillow-heif.
- The marker has limits. A Rust abort on Windows and, on Linux, a stack
  overflow outside the main thread are not logged, so a picture that causes
  one can still end PixlStash at every start. Two servers with one settings
  folder share the log, so a crash of one can count for a read that was
  forced to quit in the other. A log over 1 MB is emptied at the next start,
  and a library that was not opened since the crash then misses it.
- WebP is decoded in Rust, lossless, with alpha and animated too, so no
  WebP gate is needed. `image-webp` 0.2.5 built every Huffman group up to
  the highest one a picture names, so a 3.8 MB file of one pixel took about
  670 MB. The crate now uses 0.2.5 with upstream pull request #211 from the
  fork, pinned by commit. It builds only the groups the picture uses, as
  libwebp does. A picture can still use 65,536 groups, so `image-webp` is
  held to a memory limit with 160 MiB for its tables, more than libwebp's
  encoder ever writes. A picture over it is refused with a `ValueError`,
  and held as undecodable like any other picture Rust refuses. Done, with
  tests under a memory limit. Go back to crates.io once a release has the
  fix.
- `cancel` is an object Python sets. Rust checks it between pictures and,
  through `zune-jpeg`'s cancel check, inside a large JPEG. A cancelled
  batch returns what it finished.

**Writes.** The tag task's writes do not change: they go through the ORM,
so the flush hooks run. The image embedding task writes only columns the
metadata hash skips, so it uses Core `executemany` on the writer thread.
One statement covers the batch: a picture without a new `aesthetic_score`
keeps the one it has. A `SELECT` first finds the ids that still exist, as
`smart_score_task.py` does, for `updated_ids`. The ORM path also filled an
empty `metadata_hash` on the way. The Core path does not, which is fine:
it is filled on demand. Done.

**Shipping.** The module is required on every install. A server that
cannot import it refuses to start and says why (rule 6).

- Wheels for Linux x64 and arm64, macOS x64 and arm64, and Windows x64, one
  per platform (abi3).
- The PyPI package, the Docker images and the desktop runtime build
  (`scripts/build_desktop_runtime.py`, five targets) install it.
- The `backend` CI job builds and installs the wheel, so the task tests
  run against it. The `libpixlstash` workflow also runs when the tasks or
  the workflows that call the crate change.
- The CI change is reviewed by `chief-security-officer` before it is
  pushed.

**Tests.** The parity tests in libpixlstash's `tests/` compare each Rust
function with the Python it replaces: the CLIP input within 1e-5, the
dHash, tags and prediction rows exactly. The task tests run the task on
the Rust functions, with the read errors each one can give.

### Step B: more per-picture work, the same way

The same pattern for each task whose per-picture work is CPU-heavy, in the
order A0's numbers give. Each gets a Rust function that takes paths and
returns plain data, a parity test, and a line in the measurements.

- The PixlStash tagger's post-processing: thresholds, the anomaly boxes and
  the heatmap. Tag prediction backfill uses the same functions.
- Quality, text score, colour shares, pixel SHA, orientation and
  thumbnails.
- Faces, with InsightFace's pre- and post-processing: face extraction,
  drawn faces, face model refresh and training preview faces.
- The per-file work of picture import: hashing, the size and format probe.

A Python helper is deleted only when no caller is left. Videos are read
with OpenCV until the crate reads them. A format Rust does not decode is
a picture PixlStash cannot open, not a picture for Pillow. Image search
prepares uploaded pixels with the CLIP service's image half until step D.

### Step C: a Rust planner, only if A0's rule says so

Step C moves the planner, the queues and the workers to Rust, and lets
Rust write. It happens in one step for all scheduling, not task type by
task type (rule 3). Python task types keep running in a Python lane: the
Rust planner hands their batches to Python, which takes the GIL for that
batch.

Step C can only take away the planner, the finders that are plain SQL and
the writes of the task types in Rust. The other types stay in the Python
lane with their finders.

Every item in the next section is decided and written into this plan
before any step C code is written.

### What a Rust planner needs first

**SQLite.** Rule 1 must hold, so pick one of these and prove it with a test
that a second writer is refused across the line, on Linux and macOS:

- Rust owns SQLite, and Python uses the same linked library through a DBAPI
  driver built on it.
- Both link one shared `libsqlite3` that the wheel ships. This differs per
  install type, since the desktop runtime has SQLite built in.
- Rust neither reads nor writes with its own copy. Python's writer thread
  writes what Rust returns, and Python runs the reads. This keeps the
  writer queue's priorities, but no finder can move: step C becomes a Rust
  loop that calls Python for every read and write. Say so if it is picked.

A start-up check refuses to run if two copies are loaded.

**The writer thread is a lock today.** Every write goes through one thread
and a priority queue, so a person's edit goes ahead of background writes.
pysqlite only starts a transaction at the first write, so code that reads,
decides and then writes is only safe because no other writer exists. The
tag task, the description task and the snapshot copy all rely on this. If
Rust writes, then for each table it writes:

- list the Python code that reads and then writes that table;
- make each one run under `BEGIN IMMEDIATE`, or repeat its check in the
  `UPDATE` and check the row count;
- say how a person's edit gets ahead of a Rust write, since SQLite's lock
  has no priorities;
- audit every place that treats "on the writer thread" as "nothing else
  is writing": snapshots, the restore of one resource, migrations at
  open, export.

**The flush hooks.** There are seven listeners in `database.py`, making four
rules. Rust writes do not pass through them.

| Rule | As a trigger |
|---|---|
| Metadata hash tracker and updater | No. It is SHA-256 over Python-formatted values, and snapshots store the digest. Triggers set `metadata_hash` to NULL when a hashed input changes: on `picture`, and on insert, update and delete of its tags, faces, set members and project members. Python fills a NULL hash on demand already. |
| Layout tracker and marker | Yes, with care: the "has a layout" check, the old person id for a deleted face, and the debounce time in the trigger text. |
| Face box tracker and smart score reset | Yes. |
| Text embedding reset | Yes. |

And:

- A trigger fires for every writer, migrations included, where the hooks
  only fire for ORM writes. Code that uses Core updates to skip a hook must
  be checked. A migration that rewrites descriptions or face boxes would
  reset every text embedding or smart score.
- Each trigger lists its columns with `UPDATE OF`. The hash covers every
  column not on its skip list, so a new column means rebuilding that
  trigger in the same migration.
- Triggers run per row. The hash hook was batched because per-row work held
  the write lock too long. Measure it, and measure what NULL hashes cost a
  restore preview and a snapshot capture.
- Decide whether the Python hooks stay beside the triggers or go.
- A test runs every migration with the triggers in place. The documented
  downgrade drops them.

**State shared in memory today.** Each item gets an owner and a way across
the line:

| State | Today | With a Rust planner |
|---|---|---|
| Unprocessable-image registry, `hold_if_unreachable`, the "picture has moved" rule | Python memory; tasks, finders, services and progress counts use it | A table in the library, or control calls (`mark`, `discard`, `suppressed_ids`) |
| Tag reset generation | Python memory; services mark it, tag tasks read it | A control call `mark_reset`, read by Rust before a tag batch |
| Claimed ids, deferred ids, failure back-off | In each finder | In Rust; dropped on suspend for restore |
| Watchers for one picture's result (`get_worker_future`) | Planner | An event Python matches to its future |
| Interactive rescore registry, likeness ranking cache | Vault | Stay in Python; fed by events |
| Planner hold (owner, time limit) | Planner | Control calls `hold` and `release` |
| Loaded models, idle unload, "keep models in memory" | Python `InferenceEngine` | Python's until step D, then Rust's, driven by control calls |
| What a finished task changes (`_on_task_completed`, about 290 lines) | Vault | Stays in Python; each task type's "done" event carries what it needs |
| Services and callbacks given to finders (`vault`, `hub`, notifier, share-link revoke, reference roots) | Constructor arguments | The finders that need them stay in the Python lane |

**The VRAM arbiter stays in Python.** It is one per process, about 1,950
lines, and also serves ComfyUI, training and the resource routes. It calls
Python tenant probes, yielders and listeners. A task needs only a light
admission check once per batch, so the Rust planner asks it once per
batch, under the GIL.

**The control API.** Beyond `start`, `stop`, `update_settings`, `wake`,
`submit`, `cancel`, `suspend`, `resume` and `status`, it needs what
`TaskRunner` and `WorkPlanner` give today:

- wait for a task's result, for the six routes that use `submit_and_wait`,
  never waking on an attempt that will be retried;
- hold with an owner and a time limit, and release;
- give up the GPU at the end of a batch, and stop running tasks with a
  deadline;
- turn a task type off and on (many tests detach finders);
- say why a worker is not available;
- send a batch to the CPU when the GPU is full.

**Out of GPU memory.** The same rules as now: three attempts, on the GPU
queue only, for a device error only, a pause between attempts, an event per
attempt, and a last "recovered" or "gave up" event. ONNX Runtime reports
errors to Rust as text, so the "out of device memory" check is ported with
tests.

**Cancel.** A task that returned counts as completed even if it was
cancelled. A cancelled description batch writes nothing. A cancelled task
still in the queue releases its claimed ids.

**The event stream.** One Python thread reads events with
`next_events(timeout)`, waiting without the GIL. Also:

- an event is sent only after its write has committed;
- each event carries the library's generation, so a late event is dropped
  after a switch;
- `origin_client_id` goes from `submit` to the event;
- if Python reads slowly, progress events are merged and other events wait.
  None are dropped.

**Restore and library switch.**

- `suspend()` returns only when every Rust connection to the library and
  the hub, read ones too, is closed. Otherwise it fails with a reason. The
  file swap refuses to run while another handle is open, and a failed swap
  keeps sign-in closed until a restart.
- After a restore, picture ids can name other pictures. Claims, deferred
  ids and queued batches are dropped, not resumed.
- The runtime is per library. The arbiter stays per process. Calling
  `start` twice is an error.
- A snapshot's `VACUUM INTO` is a long read, and the WAL grows while Rust
  writes. Hold Rust for it, or measure how much it grows.

**The schema.** Rust's SQL is text, so an Alembic change can break it while
every Python test passes. A CI test builds a database at Alembic head and
prepares every Rust statement against it. `start()` checks that the native
module and the Python package are the same version.

**Crashes and logs.** A panic in a Rust worker is caught and logged, and
the worker carries on, as the Python worker loop does now. A plugin's
`SystemExit` is caught too. The crash marker from step A moves into the
Rust planner. Rust log lines reach the same log file and levels without
taking the GIL for each line. The `[PIPELINE_PASS]`, `[PIPELINE_STALL]` and
slow-write lines keep their meaning.

**Tests.** Each task type moved to the Rust planner gets a test that runs
both planners on one fixture library and compares the rows written and the
events sent: claims, cancel, out of memory and dependencies included.

### Step D: the models move to Rust's ONNX Runtime

The end state has Rust running every model, and no `onnxruntime` Python
package. Rule 2 means this happens at once, not model by model.

- **Before:** GPU execution providers for the Rust sessions (CUDA, and
  CoreML and DirectML where the Python package uses them today), each
  model's chain proved against its reference file, and A0's measurements
  on both machines.
- **The switch:** one release where every session opens in Rust. Python
  keeps calling models through the module: the tasks, image search and the
  likeness routes use Rust's CLIP session, and the captioners and plugins
  that use built-in models get Rust functions.
- **Unload:** the plugin's `unload`, the idle unload and "keep models in
  memory" become control calls on Rust's sessions. The arbiter still
  decides when.
- **Third-party plugins** that bring their own ONNX models keep loading
  `onnxruntime` themselves. That is their copy, outside rule 2, and the
  plugin documentation says so.
- **After:** the `onnxruntime` package leaves the backend's dependencies.

### Each task type

There are 41 task types. "Rust" means the per-picture work moves into Rust
functions (steps A and B). The task itself stays in Python unless step C
happens.

| Where | Task types |
|---|---|
| Rust | image embedding, tagger, tag prediction backfill, quality, text score, colour shares, pixel SHA, orientation, thumbnail generation, face extraction, drawn faces, face model refresh, training preview faces |
| Python task, Rust per-file work | picture import |
| Undecided | description and detection (both Florence-2, whose decode loop is the question; JoyCaption already runs in llama-server), text embedding, OCR, likeness, source face likeness, likeness parameters, smart score, prompt match, stack cohesion, dedup scan |
| Python | watch folders, reference folder scan, downloads intake, model folder scan, missing file purge, layout move, ghost cascade, GFS snapshot, snapshot identity scrub, scrapheap retention purge, pending score invalidation, tag health auto rebuild, ComfyUI extraction, workflow card backfill, saved recipe convert, checkpoint hash |

Before a task type counts as moved, its section in this plan lists what the
Rust function does not do yet, compared with the Python task.

### Where the GIL is still held

After step B: the ORM and its writer thread, the hash hook, the finders,
the planner, the event thread with `_on_task_completed`, every route and
service, the import and scan tasks, and Python plugins. Step C would take
away the planner, the finders that are plain SQL, and some writes. The rest
stays on the GIL for as long as it is Python. A Rust worker that waits for
the GIL to call a plugin waits like any Python thread.

## Progress

Step 1 is done: every model runs on ONNX Runtime or llama-server, and no
install pulls in torch.

Step 2, in libpixlstash (Rust, PyO3 bindings, built with maturin). Paths
below that start with `libpixlstash/` are now at the root of its own
repository:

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
- Errors: a picture too large for the memory left is a `MemoryError`, not
  an abort, in the JPEG and WebP decoders and the upright turn, and large
  decodes are checked one at a time. A VP8 frame larger than its picture
  is refused before decoding. A panic is `libpixlstash.InternalError` and
  fails one picture, never the batch. Proved under a memory limit by
  `test_decode.py`. A lossless WebP builds only the Huffman groups it uses
  (upstream `image-webp` pull request #211, from the fork), and its tables
  are held to 160 MiB.
- Decoding GIF, BMP and TIFF to Pillow's RGB bytes, with our own decoders
  (TIFF's LZW is ported from libtiff; Deflate uses `miniz_oxide`, JPEG
  strips `zune-jpeg`). Proved by `libpixlstash/tests/test_decode_formats.py`
  on random pictures from Pillow and made by hand, damaged and whole. Rare
  TIFF layouts are refused by name (fax, planar, uncompressed YCbCr, a few
  others). One accepted difference: some broken TIFF directories that
  libtiff refuses open here, when the strips are whole.
- Decoding HEIC and HEIF through libheif and libde265, and AVIF through
  libavif, dav1d and libyuv: the libraries and versions Pillow's plugins
  ship, built static by `libpixlstash/native/build.py` with their symbols
  hidden. AVIF does not go through libheif, as first planned: libheif's
  colour conversion put its pixels up to 90 levels from Pillow's. Proved by
  `libpixlstash/tests/test_decode_heif.py` on generated files (every chroma
  layout, alpha, premultiplied alpha, grey, 10 and 12 bits, grids,
  orientations in boxes, EXIF and XMP, damaged files), and by a one-off run
  over the 312 test files in the libheif and libavif sources, which all
  agreed with Pillow. Checked on x86-64 Linux only.
- Step A's `clip_prepare_files` and `clip_prepare_frames`, with
  `libpixlstash.Cancel`: CLIP's input and the dHash from one decode, equal
  to the task's Python on every format (`libpixlstash/tests/test_prepare.py`).
  A file that cannot be read raises an `OSError` with its `errno` (and
  `winerror` on Windows), which the unprocessable-image registry reads.
- Not done:
  - GPU execution providers for the Rust sessions.
  - The other models, and video frames for the tagger.
  - The tagger's and WD14's prepare functions in the tag task.

libpixlstash 0.1.0 is on PyPI and crates.io, with wheels for Linux x86-64 and
aarch64, Apple Silicon macOS and Windows x64. PixlStash depends on it in
`pyproject.toml`, so Docker, the desktop runtime and CI install the wheel
like any other package.

The background task system:

- A0's script is `scripts/measure_gil.py`, with its watchdog
  `gil_watchdog.py`. A first CPU baseline: 200 made-up pictures on 4 cores
  without a GPU, a backlog of 24 minutes.
  - Any thread held the GIL for 13 % of the backlog. Step C's bucket held it
    for 2.7 %, and the waiting thread was 2.3 ms late at the 95th
    percentile. On this machine the rule says step C is not needed.
  - Most stalls over 100 ms came from one place: the full `gc.collect()`
    that `TaskRunner._handle` ran after every GPU-queue task. 244 of them
    took 63 s, about 0.26 s each, and every route waited behind them. Its
    garbage was a few SQLAlchemy cycles, never picture memory, so it was
    removed.
  - The writer thread's longest runs were the ComfyUI extraction task's
    writes (up to 6 s each); other writes waited up to 5 s behind them.
    Each picture looked up on its own autoflushed the one before, and every
    flush recomputed metadata hashes: 256 statements per batch, each giving
    up the GIL. The task now loads its batch first, and hashes are written
    once per commit.
  - After both fixes, the same run: 9 stalls over 100 ms instead of 249,
    the GIL held for 9.4 % instead of 13.2 %, the longest writer-queue wait
    1.4 s instead of 5.3 s, and the backlog done in 21 minutes instead of
    24.
- A run with a GPU and real pictures: 100 photos from COCO, three times, on a
  laptop with an RTX 3050 Ti (4 GB), under WSL 2. Captions were off, because
  the caption model leaves no room on this card. Each number is the median of
  the three runs, with the lowest and the highest after it.
  - Any thread held the GIL for 10.2 % of the backlog (9.9 to 10.4). Step C's
    bucket held it for 1.1 % (1.0 to 1.3). It would be 3.3 % (3.2 to 3.5) if
    every sample py-spy could not read was its own. The waiting thread was
    1.2 ms late at the 95th percentile (0.8 to 2.1).
  - A backlog took 268 s (260 to 299), and its last 60 s were the wait for
    more work. Without that wait the shares are higher: 12.8 % (12.7 to 13.6)
    for any thread. For step C's bucket, with every unread sample counted as
    its own, it is 4.1 % (4.1 to 4.5).
  - In all three runs the rule says step C is not needed.
  - The largest holder was the tagger plugins, with 3.5 % (3.5 to 3.7).
  - 78 of the 85 stalls over 100 ms came from three places: making an ONNX
    Runtime session from a model in memory, reading the tagger's weights, and
    the full `gc.collect()` in `ModelLifecycleManager.aggressive_unload`. The
    longest stall was 0.8 s.
  - Those three come back with every tag batch, and need not. The CPU copy of
    the tagger should be kept for the next batch. `TagTask` writes the time of
    its last use to the task instead of the class, so the copy looks idle
    after any batch longer than 8 s. Then it is closed, and the next batch
    loads it again. `DescriptionTask` has the same fault. Not fixed yet: a fix
    must also free the copy after the last batch, because nothing else does.
  - The limits: this is not yet the machine where the model is quick. The
    GPU was busy for 3 to 9 % of the time, and all eight tag tasks were moved
    to the CPU. The OCR and text embedding tasks never ran, because the GPU
    had no room for them. Step C's bucket is the planning, and its queries
    can take longer in a larger library. 100 pictures do not show that.
  - Still to run: the same on a card with room for every model, with
    captions, and in a large library.
