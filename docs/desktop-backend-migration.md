# Desktop backend migration: bundled CPU runtime + on-demand GPU wheels

## Context & goal
Today the Electron app ships a thin shell and, on first run, downloads a full
relocatable "compute backend" (standalone CPython + the `pixlstash` wheel + a
hardware-matched torch) as a multi-GB `.tar.zst` we **build and host** per
`(os, arch, accel)`, indexed by a catalog at `pixlstash.dev/backends/<version>.json`.

We don't need to host anything. The only genuinely heavy, hardware-specific
artifacts — `torch`/`torchvision` and `onnxruntime`/`onnxruntime-gpu` — already
live on PyPI and `download.pytorch.org` with their own CDNs and hashes. So:

- **Bundle a fully-working CPU (and, on macOS, Metal) runtime *inside the installer*** —
  the app runs offline out of the box.
- **Download only the GPU wheels on demand** (NVIDIA/CUDA, AMD/ROCm), straight from
  PyTorch's index, into a user-writable overlay.
- **Host nothing.** Delete the bundle-building matrix, the GitHub release assets,
  the website catalog, and the catalog version/404 problem along with them.

This is option **C** from the design discussion.

## What ships vs. what's fetched (per platform)

| Runner / platform | Bundled in the installer | Fetched on demand (from PyPI/PyTorch) |
| --- | --- | --- |
| Linux x64 | CPython + all deps + **CPU** torch + onnxruntime | NVIDIA → `torch+cu132`, `onnxruntime-gpu`; AMD → `onnxruntime-migraphx` (offered only where ROCm 7 with MIGraphX is installed: the overlay links its `libmigraphx_c.so.3` and `libamdhip64.so.7`) |
| Windows x64 | CPython + all deps + **CPU** torch + onnxruntime | NVIDIA → `torch+cu132`, `onnxruntime-gpu` (driver 580+, compute capability 7.5+ and 3 GB of GPU memory; a machine below any of these is not offered the overlay) |
| macOS arm64 | CPython + all deps + **Metal** torch (default PyPI macOS wheel) + onnxruntime | nothing — MPS is already in the bundled torch |

Notes:
- macOS arm64 is GPU-accelerated *in the bundled env* (default macOS torch includes MPS),
  so Mac users never download anything.
- Intel macOS (`x64`) isn't in the current matrix; out of scope (unchanged).
- AI **model weights** (CLIP, etc.) keep auto-downloading to `userData` at runtime,
  exactly as today — unchanged.

## The one hard constraint: the shipped runtime is read-only
You can't `pip install` into the bundled interpreter — the installed app is
read-only/immutable on every target: AppImage is a read-only squashfs mount, a
notarized macOS `.app` must not be modified, and Windows Program Files needs
elevation. So GPU wheels must land in a **writable overlay under `userData/`**.

**Mechanism (preferred): `pip install --target` + `PYTHONPATH` overlay.**
```
<bundled python> -m pip install --no-cache-dir \
    --target <userData>/backends/<accel> \
    -c <bundled versions> --index-url https://pypi.org/simple \
    onnxruntime-gpu==<pinned> \
    nvidia-cublas==<pinned> nvidia-cuda-nvrtc==<pinned> \
    nvidia-cuda-runtime==<pinned> nvidia-cudnn-cu13==<pinned> \
    nvidia-curand==<pinned>
# launch: PYTHONPATH=<userData>/backends/<accel> prepended so the GPU torch
# shadows the bundled CPU torch (PYTHONPATH precedes base site-packages).
```
On Windows the launch also prepends the overlay's CUDA DLL folders to `PATH`
(`ServerProcess.overlayDllDirs`). From 2.16 torch's Windows wheel leaves the CUDA
DLLs to the `nvidia-*` wheels and finds them through cuda-pathfinder, which
searches the interpreter's own site-packages and `PATH` but not `PYTHONPATH`.
The `nvidia-*` wheels hold the CUDA and cuDNN libraries that ONNX Runtime
needs. ONNX Runtime does not look for them itself, so
`onnx_execution_providers` loads them before a CUDA session.

`--target` is chosen over `python -m venv --system-site-packages` because it has
**no hard-coded path to the base interpreter**, so it survives app updates/moves
without re-downloading multi-GB torch. (venv is the fallback if `--target` shadowing
proves fragile for torch/onnxruntime — to be validated during implementation.)

**Version pinning:** the build writes `resources/runtime.json` recording the exact
`torch`/`torchvision`/`onnxruntime` versions baked into the bundled env. The GPU
installer pins to those same versions (just swapping the `+cpu` build for `+cu132`/
`+rocm`), guaranteeing torch/torchvision ABI compatibility.

**`--target` shadowing did prove fragile — but not for torch.** The fallback
above anticipated the wrong package. `pip install --target` writes the *whole
dependency closure* into the overlay, not just the wheels named on the command
line: torch alone brings `typing_extensions`, `numpy`, `sympy`, `networkx`,
`jinja2`, `filelock` and `fsspec`. Every one of those then precedes the bundled
env on `PYTHONPATH` and shadows the bundle's own copy — for no benefit, since the
constraints file pinned them to the bundle's versions in the first place.

They only have to disagree once. Windows, 2026-09-03: an overlay carrying
`typing_extensions` 4.15.0 over a bundle holding 4.16.0 made the *bundle's* anyio
raise `ImportError: cannot import name 'sentinel'` (4.16 added it), killing the
backend inside the `fastapi` import chain before the server existed. The
overlay-fallback path caught it and ran on CPU, so the symptom was silent loss of
GPU acceleration rather than a dead app.

So the install **prunes** (`BackendManager.pruneOverlay`): after pip finishes,
every distribution the bundled env also provides is deleted from the overlay,
keeping only what the overlay exists for (`torch`, `torchvision`,
`onnxruntime-gpu`, `nvidia-*`, `triton`) plus anything the bundle lacks. That is
the state the overlay would have had if pip could install *only* the wheels we
asked for. Deletion is driven by each distribution's own `RECORD`, and
directories the deletions empty are removed too — an empty directory on
`sys.path` is an implicit namespace package (PEP 420) and shadows just as
effectively as a populated one.

**Overlays are re-pruned after an app update.** An app update replaces the
bundled `site-packages` wholesale, so an overlay pruned against the *previous*
bundle can start shadowing again without anyone touching it. `OVERLAY.json`
therefore records the `appVersion` it was pruned against, and
`BackendManager.repairIfStale` re-prunes on a mismatch at launch. This is a
repair, not a reinstall: the duplicates are exactly what breaks, and the bundle
already holds a correct copy of every one of them, so nothing is re-downloaded.
An overlay whose marker predates pruning has no `appVersion` at all, which reads
as stale and gets the same repair — that is how already-installed overlays heal.

The repair cannot add a library that is missing. Before each launch
`BackendManager.requireCudaLibraries` therefore checks that the overlay still has
a wheel for every CUDA library `onnxruntime-gpu` needs. An overlay that lacks one
takes the usual fallback: the app turns it off, starts on the CPU and asks the
user to reinstall it. Some overlays from 2.1.0 and earlier need this. On Windows
their only CUDA libraries were inside torch, and the repair removes torch.

## Overlay install location (issue #472)

The GPU overlay is a multi-GB download, so *where* it lands matters. Originally it
was hardcoded to `userData/backends/<accel>` — always on the system drive under
AppData/`.config`, even when the user installed the app to another drive. Now the
overlay root is configurable (`config.ts` `backendsRoot()`), with a per-platform
default (`computeDefaultBackendsRoot`):

- **Windows (packaged):** `<installDir>/backends` — i.e. *inside the folder the user
  picked in the installer* (`dirname(process.resourcesPath)`). The NSIS install is
  per-user (`perMachine:false`) and user-writable, so the heavy wheels follow the
  install location and stay off C: when the user chose another drive. Because
  `--target` installs carry no hard-coded base path, the overlay also survives app
  moves.
- **Linux / macOS:** `userData/backends`, unchanged — the AppImage is a read-only
  squashfs mount and a notarized `.app` must not be modified, so there's no writable
  install folder to use.

Users can override the default anywhere: the first-run wizard shows an install-location
picker when GPU is selected, and Settings → GPU & compute → *Install location* changes it later.
Changing it after an overlay is installed **moves** the existing overlay (rename, falling
back to copy+delete across drives) so the multi-GB torch isn't re-downloaded — this also
replaces the "move it manually + symlink" workaround users were doing. The chosen path is
persisted to `userData/backends-location.json`; when it equals the computed default the
override is cleared, so the default keeps tracking the install dir across updates.

> Caveat: on Windows an in-place app update runs the NSIS uninstaller, which removes the
> app's own entries under `<installDir>`, the overlays in `backends` included. The marker
> goes with the overlay and the user re-installs it. Anything else in `<installDir>` stays,
> such as a library kept there; the list is `pixlForEachAppEntry` in
> `electron/assets/installer.nsh`. A folder link (junction) in place of one of those
> entries, or inside one, is removed as a link; the folder it leads to stays. Users who
> want update-proof overlays can point the location at a folder outside the install dir.

## Code changes

### Electron app (`electron/src/`)
- **`config.ts`** — drop `catalogBaseUrl`/`BackendCatalog`/`BackendEntry` catalog types.
  Add path helpers: `bundledRuntimeDir()` (= `process.resourcesPath/python`, dev fallback),
  `overlayDir(accel)` (= `backendsRoot()/<accel>`; the root is configurable — see
  *Overlay install location* above), and an `accel → (torch index
  URL, onnxruntime package)` map (mirrors `TORCH_INDEX`/`ONNX_PACKAGE` in the build script).
  Keep `PIXLSTASH_BACKEND_*` env override, repurposed to override the pip index URL
  (corporate mirrors/proxies).
- **`HardwareDetector.ts`** — keep detection as-is. Replace `recommendBackend`/
  `compatibleBackends` (which took a catalog) with `availableAccelerators(hw)` and a
  flag for which need an on-demand install vs. are covered by the bundled env.
- **`BackendManager.ts`** — replace catalog fetch / download / sha-verify / extract with:
  - `activeRuntime()` → bundled env, or a GPU overlay if one is installed+selected.
  - `installGpu(accel, onProgress)` → `pip install --target` the heavy wheels, parsing
    pip stdout for progress (phase + current line/bytes; pip's own bar is TTY-only).
  - `listInstalled()` / `setActive()` simplified to "which accel overlay is active".
  - `remove(accel)` → `rm -rf` the overlay dir.
- **`ServerProcess.ts`** — `interpreterPath()` resolves the bundled interpreter; when a
  GPU overlay is active, launch the *bundled* python with `PYTHONPATH=<overlay>` injected.
  `devInterpreter()` (repo `.venv`) unchanged.
- **`main.ts`** — `boot()` no longer fetches a catalog. Detect hardware, then **launch the
  bundled CPU/Metal env immediately** (instant, offline). If a GPU is present and no
  overlay is installed, surface a non-blocking "Enable NVIDIA/AMD GPU acceleration"
  action (in the existing Backends window) that runs `installGpu` with progress and
  relaunches the server on the overlay.
- **`preload.ts` / `renderer/`** — first-run UI changes from "choose & download a backend"
  to "running on CPU — [Install GPU acceleration]" with a pip progress view.

### `electron/package.json` (electron-builder config)
- Add `extraResources` to copy the prebuilt runtime dir into the app:
  `{ "from": "resources/python", "to": "python" }` (so it lands at `resourcesPath/python`).
- Gitignore `electron/resources/python` (build output, produced per-platform in CI / locally).

### Build scripts (`scripts/`)
- **Repurpose `build_backend_bundle.py` → `build_desktop_runtime.py`**: keep
  `fetch_standalone_python` + `populate_env` (accel = `cpu` on win/linux, `metal` on mac);
  **drop** `archive_zst` / sha / `.meta.json`. Output the `python/` dir into
  `electron/resources/`, plus `resources/runtime.json` with the pinned torch/onnx versions.
- **Delete** `build_backend_catalog.py`.

### CI (`.github/workflows/electron.yml`)
- **Delete** the `build-backends` matrix job and the `publish-catalog` job.
- **`build-electron`**: before `npm run dist`, run `build_desktop_runtime.py` on the native
  runner (CPU on win/linux, Metal on mac) to populate `electron/resources/python`, then
  electron-builder embeds it. Keep `build-wheel` (the wheel still publishes to PyPI via
  `publish-pypi.yml`).
- The semver/PEP-440 catalog-naming fix discussed earlier becomes **unnecessary** (no catalog).

### Website
- **Delete** `website/backends/` (catalog dir + README). No `pixlstash.dev/backends/*`
  endpoint needed.

## Desktop config: separate file, shared-able library
The desktop app keeps its **own** `server-config.json` under Electron's `userData`
and launches the backend with `--server-config <userData>/server-config.json`. It is
never the same file as a standalone pip/Docker install's config, so the two can't
overwrite each other's host/SSL/device settings. The backend stays config-agnostic;
two ephemeral signals come from the launcher:
- `PIXLSTASH_HOST`/`PIXLSTASH_PORT` — bind a free loopback port (existing).
- `PIXLSTASH_DEFAULT_DEVICE` — the device the *active runtime* provides (CPU bundle vs
  GPU overlay), so the config's `default_device` can't request a device this runtime
  lacks. (The earlier shared-config + force-SSL-off approach is dropped.)

`image_root` in this file is the library the first run chose, not the library open
now: switching library in the app changes the hub's active library and leaves the
file alone. So anything that needs the open library asks the running server.
Settings → Open library folder reads `GET /api/v1/libraries` with the session
cookie the window holds at that moment (a password change ends the seeded
session, and signing in again replaces the cookie), and opens the active entry's `path`, or `importing_path` while a
first import runs, the same rule the sidebar uses
(`electron/src/backend/ActiveLibraryFolder.ts`).

Dev (`PIXLSTASH_DESKTOP_DEV=1`) runs the checkout's interpreter against the same
userData config as a packaged run. With no `server-config.json` it shows first-run
setup, minus the compute step; it never reads or writes the GPU overlay state, which
packaged runs on the same machine share.

## The startup framework (UX)
`renderer/setup.html` is not only the first-run wizard: it is **the screen
PixlStash puts in front of the app whenever it has to ask something before the
library can be trusted to open.** A launch runs a **list of steps**, and the main
process decides the list (`setup:probe` → `steps`). Anything new that must be
settled before the app loads — a question, help, a repair — belongs here as
another step id, not as a dialog thrown over a half-loaded library.

The steps that exist today:

1. **`library`** — *"Do you already have a picture library?"* Two illustrated
   answers, nothing pre-selected: **pictures I already have** (any folder, read
   where it sits) and **start empty**. Choosing one reveals the folder field,
   which then says what is actually in the folder it names (`setup:inspect` →
   `src/setup/InspectFolder.ts`, a bounded read-only walk): a PixlStash library
   (a `vault.db` is there, and it is announced with the padlock and the
   wordmark), a folder of pictures with its count and size, or nothing yet,
   which refuses and points at "start empty". **A vault proves a library was
   made here, not that anything is in it**, so the counts come from the library
   itself — a read-only `sqlite3` query through the bundled interpreter — and a
   library with nothing in it says so ("…and it is empty") instead of reading as
   somebody's pictures. An unreadable vault falls back to the walk's own numbers
   rather than inventing any. Free space is shown in every
   state. **Only "start empty" gets a folder suggested for it**: a prefilled
   path with nothing at it is how someone accepts the wrong folder and opens an
   empty library, so the "already have" answer starts blank and asks, unless a
   standalone pip/Docker library was found (`setup:probe`, via the backend's own
   platformdirs) and still exists. That library's identity consent panel appears
   under the field when the chosen folder is it.
2. **`compute`** — CPU vs GPU, and only on a machine that has something to
   choose between: "GPU" routes through the on-demand overlay install (~2.5 GB).
   Mac = Metal, no GPU = no step, and the rail does not show a step that never
   comes.
3. **`privacy`** — the telemetry question, asked here rather than in the app.
   The answer belongs to the owner's record in a database that does not exist
   yet, so `setup:commit` parks it in `userData/pending-telemetry.json` and the
   app applies it on its first config load (read-and-delete, so it cannot
   re-apply over a later change in Settings). A running app that finds the
   question unanswered with nothing parked calls `startup:askQuestion`, which
   brings the window back here for **that one step** and then returns it.
4. **`install`** — not a question, so it has no rail row: the work the answers
   cause, as named phases rather than one anonymous bar.

The rail on the left is a two-column table of question and answer, so no later
step has to repeat back what an earlier one settled. Back and Continue live in a
footer outside the stacked steps and the steps share one grid cell, so **the
window never changes size** as you move through it.

**The order of a first run is `src/setup/RunSetup.ts`, and it is tested there.**
`setup:commit` is the wiring that hands it the real collaborators; the function
itself takes them as arguments, so every outcome can be driven in a unit test: a
read that returns nothing, throws, or never starts, a download that fails, a
machine with no GPU, an identity import that refuses, and a backend that will
not start. `electron/test/runSetup.test.ts` is that matrix, and it asserts the
ORDER rather than the outcome, because the order is the part with more cases
than anyone can hold in their head.

`setup:commit` writes the desktop config, parks the privacy answer, then — when
a GPU runtime was chosen — **downloads it before starting the backend at all**,
activates it, and starts once on it (`startAndLoad(accel, repair, navigate =
false)`, which brings the server up without taking the window off the setup
screen). **Then** the chosen folder is read, through the app's own
`/folder-structure/read` (`src/setup/ReadLibraryFolder.ts`, with the loopback
session cookie), and only when the read is done does
`navigateToRunningServer()` hand the window over. One backend process per
setup, and it is the GPU one.

**The download and the read used to run at the same time, and that was a loss.**
A backend's device is fixed when the process is spawned — `deviceFor(accel)`
becomes an env var, the overlay is a `PYTHONPATH` prefix, and InsightFace picks
its execution providers the first time it initialises — so a server started
before the overlay lands runs the *whole* read's face pass on CPU, and nothing
can move it afterwards. The read is on setup's critical path: the window is not
handed over until it finishes. Overlapping therefore bought one download's worth
of time and paid for it with a CPU face pass, which on a real library is minutes
slower than the GPU one. Waiting is quicker whenever the CPU read is more than
one download slower than the GPU read.

A completed read's **result** is parked in `userData/pending-mapping.json` — the
result, not its task id, because the task lives in the server process's memory
and a parked id answered "Task not found" back when a restart came between the
read and the app. `SideBar`'s loose-picture offer takes the result and opens the
wizard straight on the mapping questions, which asks the server nothing at all.
A read that fails, stalls or cannot start costs the wizard its head start and
nothing else — the app reads the folder itself, exactly as before, and setup
still hands the window over. The setup screen shows a line for the download and
a line for the server, with a four-slide tour of the app between them; because
the backend now starts only after the download, a `starting` phase is also the
news that the download is finished, which is what marks its line Installed.

**A start that fails during setup is handled here, not thrown at the screen.**
The backend refuses to run against a group-writable library folder (mode 775),
and `boot()` has always known to offer the bounded permission repair; setup
starts the backend itself, so it goes through `startFromSetup`, which offers the
same repair and retries once. Declining puts the setup screen back — the answer
to "I will not open that folder" is to choose another one — and any other
failure leaves the install step on screen with the error under it, Back to
change an answer and Try again to re-run the commit. It must never drop the user
at the first question: the message lives on the install step, so a screen change
is also a message that vanishes.

**The second recoverable failure is a library database that will not open.**
Same shape as the permission repair, and for the same reason: Electron has no
usable stdin, so the backend prints a one-line record
(`PIXLSTASH_VAULT_UNUSABLE=`), exits, and the shell turns it into a typed
`VaultUnusableError` rather than a startup message
(`backend/VaultRecovery.ts`). The offer is a native box — one file, one
sentence of consequence, one decision — and it names what starting over costs
*and* that the old file is renamed rather than deleted, which is the line that
stops somebody deleting it themselves. Accepting relaunches with
`PIXLSTASH_RECREATE_VAULT=1`; the backend does the renaming, so a dismissed
dialog changes nothing on disk. The decline button differs by where it happens:
from setup it is **Choose Another Folder** and returns to the picker (the
backend has taken the failed folder's registration back, so the next start reads
the new choice from the config), from `boot()` there is no picker to return to,
so it is **Quit**. Neither path falls back to the CPU overlay first — the
database has nothing to do with the accelerator, and retrying there would throw
the typed error away.

**The third is an active library that will not open at all** (#2637): its
folder is gone, its `vault.db` is gone, it cannot be read, or it is a different
library. The backend prints `PIXLSTASH_LIBRARY_UNAVAILABLE=` and the shell turns
it into `LibraryUnavailableError` (`backend/LibraryRecovery.ts`). This one gets
a full window (`renderer/library-recovery.html`) rather than a native box,
because there are several answers, not one: **Try again** (relaunch, for a
disconnected drive), **Find it…** (a folder picker, then `libraries relocate
--same-library` through the CLI while the backend is stopped, so a wrong folder
is answered on the screen rather than by another failed start), **Open another
library** (`libraries activate`, only for a library the backend's own report
offered), and **Create a new library…** (writes only `image_root` into the
config and relaunches with `PIXLSTASH_REPLACE_LIBRARY=<uuid>`; the backend
registers the folder the way first run does and then detaches the old
registration; if that relaunch fails, the previous config is written back). A
folder that is, contains or is inside the missing library's is refused on the
screen and again by the backend. The action channels are gated on that page
(`requireLibraryRecoveryRenderer`) and registered only while it waits. A
relaunch that fails the same way, or on the chosen folder (a database that
will not open, a declined permission repair), returns to the screen with a
note; a permission repair is offered first, as `boot()` does. Only an unrelated
failure goes to the splash. The overlay fallback is skipped, for the same
reason as the database case.

**A start has 120 seconds to answer `/version`, except while the library is
upgraded.** Stopping an upgrade does not help: the vault's Alembic upgrade
runs in one transaction and rolls back, so the next start begins it again. So
before the backend upgrades an existing vault or hub it prints
`PIXLSTASH_LIBRARY_UPGRADE=started` on stderr, and `...=finished` when the
upgrade is over (`pixlstash/upgrade_notice.py`; only under
`PIXLSTASH_INSTALL_TYPE=electron`, and only when an upgrade is pending, so a
new library or one that is up to date prints nothing). `ServerProcess` reads
the record line by line on both streams (`UpgradeMarkerReader`), not from the
4000-character output tail, which a long upgrade's log pushes it out of. While
the record says an upgrade runs, `pollHealth` moves its deadline forward, so the
upgrade is never cut off and the start has its full 120 seconds after it. The
splash and the setup screen show "Upgrading your library" in that time (phase
`upgrading`, then `starting` again). A crash still ends the wait at once, and
Quit stops the backend and exits. A start that runs out of time with no upgrade
running fails with `StartupTimeoutError`, and with a GPU overlay active it
falls back to the CPU like a crash, because a GPU runtime that hangs looks
exactly like that. Only the three typed errors above skip the fallback
(`overlayMayBeAtFault`). The overlay is turned off, and the owner told, only
after the CPU start worked. When that start fails too, the overlay stays chosen
and the error shown is the CPU start's (`launchWithOverlayFallback`).

Subsequent launches see the config exists → no steps to run → straight into the
library.

## Phase 2: LAN exposure + SSL (decided, not yet built)
The desktop window **always** talks plain HTTP over a private, ephemeral loopback port —
that never changes, regardless of SSL. LAN exposure adds a *second* uvicorn listener for the
same FastAPI app on the one event loop (`asyncio.gather` over two `uvicorn.Server`s), bound to
`0.0.0.0` on the user's chosen (shareable) port, optionally with SSL using the self-signed
cert we already generate in `_ensure_ssl_certificates`. Rationale (see design discussion):

- SSL is meaningless on loopback, so the window stays on HTTP — **no Electron cert-trust
  code**, and "the app opens" is decoupled from cert validity (an expired self-signed cert
  can't break the window).
- Single-port HTTPS + Electron cert pinning was considered and rejected for that coupling.
- Self-signed ⇒ LAN clients (phones/browsers) see a cert warning — accepted; standard for
  local-hosting users. Warning-free would need a trusted cert (mkcert local CA / real domain);
  out of scope.
- **Ports:** the loopback listener stays an **ephemeral free port** (hidden, conflict-proof,
  as today); the LAN listener defaults to **9537** — the standard, shareable PixlStash port,
  bound to `0.0.0.0`. A fixed port can collide (e.g. a pip/Docker PixlStash already on 9537),
  so a bind failure on the LAN listener must surface as a clear "port in use" message and must
  **not** take down the loopback window — the app still opens, only LAN sharing is unavailable.
  So `_bind_external_listener` (`pixlstash/listeners.py`) opens the port before either listener
  serves. When it can't, it logs why, leaves that listener out and prints
  `PIXLSTASH_REMOTE_ACCESS_OFF=<error code>` on stderr. `ServerProcess` keeps the code
  (`remoteAccessError`), `server:getSettings` returns it as `portError`, and the Server pane
  says why remote access is off. Only the desktop does this: pip and Docker have no other port
  to serve, so a held port still stops them (`_check_port_bindable`).

Backend change is swapping the blocking `uvicorn.run(...)` for the programmatic
`Server`/`gather` form. Wizard gains a Network step (Local only / Local network → SSL
sub-option). Also deferred: wiring automatic update checks.

## Tradeoffs & risks (going in eyes-open)
- **Installer size** grows to ~300–500 MB (CPython + deps + CPU/Metal torch). Acceptable for
  a desktop AI app; comparable to peers.
- **GPU install needs network + working pip** — corporate TLS-interception/proxies can break
  it. Expose an index-URL/proxy override (env + setting). CPU/Metal works fully offline.
- **Less hermetic** than extracting one prebuilt, sha-pinned tarball: we run pip on the user's
  machine against PyTorch's index. Mitigate by pinning exact versions (from `runtime.json`);
  pip still verifies index hashes over TLS.
- **`--target` shadowing** for torch/onnxruntime must be validated (fallback: `venv
  --system-site-packages`, accepting base-path-coupling and recreate-on-update).
- **AMD ROCm**: torch from the rocm index, but `onnxruntime` stays CPU (`onnxruntime-migraphx`
  needs MIGraphX from a system ROCm install) — same limitation as today.

## Verification
- **Local CPU**: `build_desktop_runtime.py --accel cpu` → `npm start` → app opens into the
  library with no network; server runs from the bundled env.
- **Local GPU** (on an NVIDIA box): trigger `installGpu('cu132')` → confirm overlay created,
  `torch.cuda.is_available()` true in the launched server, model inference uses the GPU.
- **Offline**: disconnect network → CPU/Metal launch still works; GPU action fails gracefully
  back to CPU.
- **Packaged**: `npm run dist` on each OS → install → first run offline (CPU/Metal) → GPU
  install online → relaunch on overlay.
- **dev loop** (`npm run dev`, repo `.venv`) unchanged.

## Rollout (phased)
1. `build_desktop_runtime.py` + `extraResources` + `ServerProcess` launches the bundled env
   (no GPU path yet). App works offline on CPU/Metal.
2. `BackendManager.installGpu` (+ overlay launch) + Backends-window GPU action + progress UI.
3. Delete `build_backend_catalog.py`, `website/backends/`, the `build-backends`/
   `publish-catalog` CI jobs; trim `config.ts`/`HardwareDetector` catalog code.
4. Docs: update `electron/README.md` and the backend section of the main `README.md`.
