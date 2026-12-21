# libpixlstash: a Rust core for the ML and media work

Status: **step 3 started.** Torch is gone from the backend (step 1). The crate
at `libpixlstash/` decodes pictures and runs CLIP and WD14 from a file to a
vector or tags (steps 2 and 3). The backend does not call it yet. The next
step is step A of "The background task system in Rust": today's tasks call
the crate for whole batches, off the GIL. "Progress" is at the end.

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
5. Decide then how much of the server itself moves to Rust. Decided: the
   per-picture work leaves the GIL first, inside today's tasks. The
   planner moves only if measurements show the GIL is still the limit.
   The routes, services and database schema stay in Python. See the next
   section.

## The background task system in Rust

The goal is no background work on the GIL. The end state keeps the split
below: Rust runs the per-picture work and, if the numbers call for it, the
scheduling. Python keeps the routes, services and schema. We get there in
measured steps. Each step ships on its own and leaves the server working.

A review of the first version of this plan found that a Rust planner and
Rust writes need far more than three small contracts (see "What a Rust
planner needs first"). So the order is now the other way round. First the
per-picture work leaves the GIL inside today's Python tasks. Then we
measure. Only then do the scheduling and the writes move, if the
measurements show the GIL is still the limit.

### What each side owns in the end

- **Rust:** the per-picture processing (decode, prepare, run the model,
  post-process). If step C goes ahead: the work planner, the finders that
  are plain SQL, and the CPU and GPU queues and workers.
- **Python:** the routes, the services, the ORM models, the Alembic
  migrations, authentication and authorization, the hub, the VRAM arbiter,
  third-party plugins, and the service tasks (see "Each task type").

It runs in the backend's own process, as part of the PyO3 module. A
separate process was considered. It would isolate a Rust abort from the
server, and it would remove the SQLite and ONNX Runtime problems below. But
it needs an IPC protocol, a second binary to ship, and authentication on
the socket. Every call across the line is plain data, never a Python
object, so that move stays open.

### Rules that hold at every step

1. **One copy of SQLite per process.** On Linux and macOS, SQLite's file
   locks belong to the process. Two copies of the library in one process
   do not see each other's locks: both are let in to write at once, and
   the library can be damaged. Nothing logs it, and Windows does not show
   it. Python's SQLite is built into the interpreter, so a Rust binding
   such as `rusqlite` would be a second copy. Until step C settles this,
   Rust does not open the library or the hub. It returns results as plain
   data, and Python's writer thread writes them.
2. **Python's ONNX Runtime runs the models.** The `onnxruntime` Python
   module has ONNX Runtime built in. `libonnxruntime.so` beside it, which
   Rust loads, is a second copy, with its own thread pools and, on the GPU,
   its own memory. So in steps A and B every model runs in Python's ONNX
   Runtime. The one exception is the CPU-only option at the end of step A.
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
   the first file to the last result. Plugins are the exception, and they
   take the GIL only for their own call.

### Step A: batches leave the GIL inside today's tasks

The Python tasks stay. Where a task today decodes and prepares pictures in
Python, it calls one Rust function for the whole batch instead. That
function releases the GIL until every picture is done.

- **New functions:** `clip_prepare_files(paths, workers)` and
  `wd14_prepare_files(paths, size, workers)`. They return one float32 batch
  ready for the model, plus a map of the pictures that failed and why. The
  chain code already does this before it runs the model. The model then
  runs in Python's ONNX Runtime, on the GPU or the CPU as today (rule 2).
- **What stays in Python:** everything else the task does. For the image
  embedding task that is video and animated GIF sampling, the aesthetic
  score, the dHash, the non-finite deferral, the prompt match reset and the
  likeness queue. For the tag task it is the sentinels, the face crop, the
  PixlStash tagger pass, human labels, locked pictures, prediction rows and
  anomaly scores. A file Rust does not handle (video, GIF, a format it does
  not decode) goes down the Python path, picture by picture, as today.
- **Writes do not change.** They stay on the writer thread, through the ORM,
  so the flush hooks still run. A write may move to one Core `executemany`
  only where no hook applies: the image embedding task writes only columns
  the metadata hash skips, so it may. The tag task may not.
- **Parity:** a test runs each task on a fixture library with the Rust
  function and with the Python path, and compares the rows it writes. The
  chain parity tests already prove the tensors.
- **On a CPU-only install** the whole chain (`ClipImageModel`,
  `Wd14Model`) may run the model too, because no Python ONNX Runtime
  session for that model is loaded. The tensors and the tags are proved
  equal already. This is optional and comes after the prepare functions.

### Measure before step B

Nothing in the repository measures time lost to the GIL today. Decoding,
ONNX Runtime, OpenCV and SQLite already release it. What holds it is
Python: the ORM, the hash hook, the finders, the plugins and the event
thread.

- Before and after step A, run `py-spy record --gil` while the server
  imports a few thousand pictures and runs the background tasks. Record
  the share of time each part holds the GIL.
- Record, per task type: pictures per second, batch time split into
  prepare, model and write, and how long writes wait on the writer queue.
- Record how fast routes answer while the tasks run: a grid page, search,
  and a picture's detail.
- Keep the script in `libpixlstash/benches/` so each step can run it
  again.

### Step B: more per-picture work, the same way

The same pattern for each task whose per-picture work is CPU-heavy, in the
order the measurements give. The likely order: quality, text score, colour
shares, pixel SHA and dHash, orientation, thumbnails, then faces
(InsightFace on ONNX Runtime). Each one gets a Rust function that takes
paths or decoded pixels and returns plain data, a parity test against the
Python it replaces, and a line in the measurements.

When a task's per-picture code is all in Rust, its Python helpers are
deleted: for example `image_loading_dataset_prepper.py` and the image half
of the CLIP service.

### Step C: a Rust planner, only if the numbers say so

Step C moves the planner, the queues and the workers to Rust, and lets
Rust write. It goes ahead only if, after step B, the GIL measurements show
Python scheduling or writing as the limit. If it does, it happens in one
step for all scheduling, not task type by task type (rule 3). Python task
types keep running in a Python lane: the Rust planner hands their batches
to Python, which takes the GIL for that batch.

Every item in the next section is decided and written into this plan
before any step C code is written.

### What a Rust planner needs first

**SQLite.** Rule 1 must hold, so pick one of these and prove it with a test
that a second writer is refused across the line, on Linux and macOS:

- Rust owns SQLite, and Python uses the same linked library through a DBAPI
  driver built on it.
- Both link one shared `libsqlite3` that the wheel ships.
- Rust still does not write, and Python's writer thread writes what Rust
  returns. This is the cheapest, and it keeps the writer queue's
  priorities.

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
| Metadata hash tracker and updater | No. It is SHA-256 over Python-formatted values, and snapshots store the digest. A trigger sets `metadata_hash` to NULL when a hashed column changes. Python fills a NULL hash on demand already. Measure what that costs a restore preview. |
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
  the write lock too long. Measure it.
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
| Loaded models, idle unload, "keep models in memory" | Python `InferenceEngine` | Decide per model; one owner per model (rule 2) |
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
`SystemExit` is caught too. An abort inside ONNX Runtime or a decoder still
ends the server. Before each batch Rust writes a crash marker file with
the picture ids, and the next start sets those pictures aside. Rust log lines
reach the same log file and levels without taking the GIL for each line.
The `[PIPELINE_PASS]`, `[PIPELINE_STALL]` and slow-write lines keep their
meaning.

**Tests.** The chain parity tests cover model output. Each task type moved
to the Rust planner also gets a test that runs both planners on one fixture
library and compares the rows written and the events sent: claims, cancel,
out of memory and dependencies included.

### Each task type

There are 41 task types. Most are service work and stay in Python while the
services do. "Rust" means the per-picture work moves into Rust functions
(steps A and B). The task itself stays in Python unless step C happens.

| Where | Task types |
|---|---|
| Rust | image embedding, tagger, quality, text score, colour shares, pixel SHA, orientation, thumbnail generation, face extraction, drawn faces, detection |
| Undecided | description (Florence-2's decode loop; JoyCaption already runs in llama-server), text embedding, OCR, likeness, source face likeness, likeness parameters, smart score, prompt match, stack cohesion, dedup scan |
| Python | picture import, watch folders, reference folder scan, downloads intake, model folder scan, missing file purge, layout move, ghost cascade, GFS snapshot, snapshot identity scrub, scrapheap retention purge, pending score invalidation, tag health auto rebuild, tag prediction backfill, face model refresh, ComfyUI extraction, workflow card backfill, saved recipe convert, checkpoint hash, training preview faces |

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
