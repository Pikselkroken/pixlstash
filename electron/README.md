# PixlStash Desktop (Electron)

A native desktop shell (Windows/Linux) around the local PixlStash server.
Following the **LM Studio model** for the shell (a local server + a hardware-matched
runtime manager), but with one key difference: the heavy ML stack is **not** an
artifact we host. Instead:

- The installer **bundles a fully-working runtime** — standalone CPython + the
  `pixlstash` wheel + all deps + **CPU** torch on Windows/Linux. The app runs
  offline out of the box.
- **GPU acceleration is added on demand.** If a discrete GPU is detected, the app
  pip-installs the heavy wheels (`torch+cu132`/`torch+rocm`, `onnxruntime-gpu`)
  straight from PyPI / PyTorch into a writable overlay — **we host nothing**.

## How it works

1. **HardwareDetector** picks the accelerators available on this machine
   (NVIDIA/CUDA, Apple/Metal, AMD/ROCm, or CPU).
2. **ServerProcess** launches the bundled interpreter (`resources/python`) and
   spawns `python -Ps -m pixlstash.app` on a free `127.0.0.1` port with a one-time
   `PIXLSTASH_DESKTOP_SESSION` token, polling `/version` until healthy. `-P`
   keeps the folder the app was started from off `sys.path`, so a `pixlstash`
   package there cannot replace the bundled one. Every Python run the shell
   starts passes it, the CLI and `pixlstash-mcp` included. The runtime's own
   `sitecustomize.py`, written by `scripts/build_desktop_runtime.py`, makes the
   bundled packages win over those in the user's folder
   (`~/.local/lib/python3.12/site-packages`). That folder stays in use, last,
   because pip puts a plugin's packages there when the bundle is read-only. On
   macOS and Linux the shell also passes a pipe as file descriptor 3 and sets
   `PIXLSTASH_DESKTOP_SHELL_FD=3` (empty on Windows). Nothing is sent over the
   pipe. However the shell ends, a crash included, the kernel closes it, and the
   backend then stops (`pixlstash/listeners.py`). Windows gets no pipe; there
   the shell sets `PIXLSTASH_DESKTOP_SHELL_PID` to its own process id, and the
   backend stops when that process ends.

   `-s` leaves the user's package folder out while Python starts, and
   `sitecustomize.py` then adds it last. So a `.pth` file there that imports a
   package gets the bundled one.
3. The main window injects that token as the `session_id` cookie and loads the
   server URL — opening **straight into the library, no login prompt**. This is
   instant: no download on first run (Macs are GPU-accelerated immediately).
4. **BackendManager** (the Backends window, Cmd/Ctrl+Shift+R) offers any GPU
   accelerator the bundled env doesn't already cover. Installing one runs
   `pip install --target userData/backends/<accel> torch… onnxruntime-gpu…`
   (pinned to the bundled versions via a constraints file), then relaunches the
   server with that overlay prepended to `PYTHONPATH` so the GPU torch shadows the
   bundled CPU build. The bundled env stays immutable; everything mutable lives in
   `userData/`.

AI **model weights** keep auto-downloading to the user data dir on first server
run, exactly as the pip/Docker installs do.

## Develop

```bash
npm install
# Run against a local interpreter (the repo .venv) — no bundled runtime needed:
npm run dev
```

On Linux distributions that restrict unprivileged user namespaces (Ubuntu 23.10
and later), Electron aborts at launch with "The SUID sandbox helper binary was
found, but is not configured correctly". Electron's `chrome-sandbox` helper has
to be owned by root and setuid. Do this after every fresh `npm install` or
`npm ci`, because a new download resets it. A newer Electron version does not
fix it:

```bash
sudo chown root:root node_modules/electron/dist/chrome-sandbox
sudo chmod 4755 node_modules/electron/dist/chrome-sandbox
```

`npm run dev` sets `PIXLSTASH_DESKTOP_DEV=1`, which makes `ServerProcess` launch
the repo's `../.venv` interpreter (override with `PIXLSTASH_DEV_BACKEND=/path/to/python`)
and skips the bundled runtime entirely. The checkout the app was built from goes
first on the backend's `PYTHONPATH`, so an interpreter shared between checkouts
runs this checkout's code, not whichever branch its venv has pixlstash installed from.
The interpreter needs its packages in its own environment: the shell starts it with
`-s`, which leaves out what `pip install --user` installed.
First-run setup still shows when `server-config.json` is missing from the app's
userData folder (`~/.config/pixlstash-desktop` on Linux), minus the GPU step;
delete it to walk through setup again.

From a git worktree (no `.venv`, no `node_modules`, nothing built), use
`scripts/desktop-dev.sh build` then `scripts/desktop-dev.sh run` from the repo
root. It finds a `.venv` in the worktree, the main checkout, or beside it, and
puts the worktree first on `PYTHONPATH` so the backend runs the worktree's code
even when the venv has another checkout installed editable.

`desktop-dev.sh run` never opens the real data. Each run it refreshes a scratch
copy (`scripts/desktop_dev_scratch.py`): the app's settings, hub and the hub's
`icons/` store (workflow thumbnails and model icons) go to
`~/.config/pixlstash-desktop-dev-scratch`, and every library is copied into a
hidden `.<folder>.pixlstash-dev-scratch` beside it, its `vault.db` copied and its
pictures hard-linked (the caches the backend writes in place, `tmp/` and the
`_watermarked-v3`/`_oriented-v2` twins, are left out and regenerated). A branch's
migrations therefore only upgrade the copy, and the next run starts again from
the real data at the revision the installed app reads. A copied library that
another branch already migrated past this checkout is migrated back down on the
copy, using that branch's migration files from a local or `origin` branch (the
hub has no downgrades, so a hub ahead of the checkout still refuses).
`run --keep-data` reuses the last finished copy, to restart without losing a test's
state; a refresh refuses while another dev run holds the copy. Model, reference
and import folders are shared with the real app, not copied: delete-after-import
is switched off for import and model folders in the copy, but deleting or
downloading a model in a dev run changes the real folder.

To exercise the **bundled** path locally (what `npm start` / installers use), first
build the runtime into `electron/resources/` once, then run/package as usual:

```bash
python ../scripts/build_desktop_runtime.py \
  --wheel ../dist/pixlstash-*.whl \
  --os linux --arch x64 --accel cpu \
  --output-dir resources
npm start            # bundled env, or `npm run dist` to package
```

Useful env vars:

| Var | Purpose |
| --- | --- |
| `PIXLSTASH_DESKTOP_DEV=1` | Dev passthrough to a local interpreter (repo `.venv`). |
| `PIXLSTASH_DEV_BACKEND` | Explicit interpreter path for dev. |
| `PIXLSTASH_DESKTOP_USER_DATA` | Use this folder as the app's userData (set by `desktop-dev.sh run`). |
| `PIXLSTASH_PIP_INDEX_URL` | Override the pip index for GPU installs (corporate mirror/proxy). |

## Build installers

```bash
npm run dist          # electron-builder for the current OS
```

CI (`.github/workflows/electron.yml`) builds the wheel once, then per OS builds the
bundled runtime with `scripts/build_desktop_runtime.py` and embeds it via
electron-builder `extraResources` before packaging. The version is mirrored from the
repo `pyproject.toml` (PEP 440 → semver) by `scripts/sync-version.mjs` during
`npm run build`.

[python-build-standalone]: https://github.com/astral-sh/python-build-standalone
