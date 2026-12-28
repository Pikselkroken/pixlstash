import { app } from 'electron';
import { randomBytes } from 'node:crypto';
import {
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { dirname, isAbsolute, join, posix as pathPosix, resolve, win32 as pathWin32 } from 'node:path';
import { pathKey } from './urlPolicy';

/** Compute accelerators a PixlStash runtime can target. */
export type Accel = 'cpu' | 'cu132' | 'cu128' | 'rocm' | 'migraphx' | 'metal';

/**
 * The accepted {@link Accel} values, as a runtime array (the union type is erased
 * at compile time). The single source of truth for validating any externally
 * supplied accelerator string - keep it in step with the `Accel` union above.
 */
export const ACCEL_VALUES: readonly Accel[] = ['cpu', 'cu132', 'cu128', 'rocm', 'migraphx', 'metal'];

/**
 * Accelerators that are no longer offered or installed, each mapped to what
 * replaced it. Neither kind is ever installed afresh.
 *
 * An accelerator mapped to another one keeps working: its overlay on disk
 * still launches, shows in Settings (Use / Remove) and is deleted once its
 * replacement is installed and running.
 *
 * An accelerator mapped to `null` has nothing left to install, and the bundled
 * env replaces it. Its overlay on disk is useless, so it is never launched:
 * `BackendManager.retireUnreplaced` switches it off and deletes it at start-up,
 * and the app runs on the bundled env.
 *
 * cu128: PyTorch stopped publishing to the cu128 index at torch 2.11, so the
 * overlay could no longer match the bundled torch (#2755).
 *
 * rocm: the overlay held only the ROCm build of PyTorch, and PixlStash no
 * longer uses PyTorch. Its folder holds nothing the backend can use, so it is
 * deleted rather than kept until a replacement runs. AMD GPUs now have the
 * `migraphx` overlay, a different package in a different folder.
 */
export const RETIRED_ACCELS: Partial<Record<Accel, Accel | null>> = {
  cu128: 'cu132',
  rocm: null,
};

/** True when `accel` is retired: never offered and never installed. */
export function isRetired(accel: Accel): boolean {
  return Object.prototype.hasOwnProperty.call(RETIRED_ACCELS, accel);
}

/**
 * True when `accel` is retired with nothing to replace it: its overlay must not
 * be launched, and the bundled env runs instead.
 */
export function isRetiredWithoutReplacement(accel: Accel): boolean {
  return isRetired(accel) && RETIRED_ACCELS[accel] === null;
}

/**
 * The inference device the backend is started with, for the runtime that runs.
 *
 * An NVIDIA overlay is `cuda`, and so is the AMD one: the backend names an AMD
 * GPU `cuda` too, and reaches it through MIGraphX. Apple's Metal is `auto`. The
 * CPU runtime is `cpu`, except on a host with an AMD GPU, or with an NVIDIA card
 * too old for cu132 but big enough for JoyCaption (listed as cu128): there it is
 * `auto`, so the backend reads the host itself, as a pip install does, and finds
 * the GPU. The ONNX models then run on the CPU (the CPU runtime has no GPU
 * provider) and JoyCaption on the GPU through llama.cpp's own build. With `cpu`,
 * JoyCaption runs on the CPU too.
 */
export function backendDevice(accel: Accel, hostAccelerators: readonly Accel[]): string {
  if (accel === 'cu132' || accel === 'cu128' || accel === 'migraphx') return 'cuda';
  if (accel === 'metal') return 'auto';
  if (accel === 'cpu' && hostAccelerators.some((a) => a === 'rocm' || a === 'cu128')) return 'auto';
  return 'cpu';
}

/**
 * The ROCm libraries the `migraphx` overlay's ONNX Runtime links against. ROCm
 * itself is not on PyPI, so the user installs it; the overlay holds only ONNX
 * Runtime. `onnxruntime-migraphx` from 1.24 on links ROCm 7's HIP.
 */
export const ROCM_LIBRARIES = ['libmigraphx_c.so.3', 'libamdhip64.so.7'] as const;

/**
 * The folder holding every {@link ROCM_LIBRARIES} file, or null. ROCm installs
 * under `/opt/rocm` unless `ROCM_PATH` says otherwise. The folder goes on
 * LD_LIBRARY_PATH, so a relative `ROCM_PATH` (resolved against each child's own
 * working folder) or one with a `:` (split into unchecked entries) is ignored.
 *
 * @param env  the environment to read `ROCM_PATH` from
 * @param exists  the file check; tests pass their own
 */
export function rocmLibraryDir(
  env: NodeJS.ProcessEnv = process.env,
  exists: (path: string) => boolean = existsSync,
): string | null {
  const root = env.ROCM_PATH;
  const usable = !!root && isAbsolute(root) && !root.includes(':');
  if (root && !usable) console.warn(`[rocm] ignoring ROCM_PATH ${JSON.stringify(root)}: not an absolute path without ':'`);
  const lib = join(usable ? root : '/opt/rocm', 'lib');
  return ROCM_LIBRARIES.every((name) => exists(join(lib, name))) ? lib : null;
}

/** A staging path beside `target` that nobody can guess ahead of the save. */
function randomStagingPath(target: string): string {
  return `${target}.${randomBytes(8).toString('hex')}.tmp`;
}

/**
 * Replace `target` in one rename, so a crash cannot leave half a file. The new
 * text is on disk before the rename, so a power cut cannot either.
 *
 * The staging file is new for each save: a random name beside the target,
 * created exclusively (`wx`, so an existing file or symlink there is never
 * written through) and owner-only (0600) from its first byte, as the backend
 * writes the server config. Windows keeps only the write bit, which 0600
 * leaves on. On failure only the file this save created is removed, and the
 * old target stays as it was.
 *
 * @param staging Where to stage; tests pass a fixed path, callers omit it.
 */
export function writePrivateFileAtomically(
  target: string,
  text: string,
  staging: string = randomStagingPath(target),
): void {
  let created = false;
  try {
    writeFileSync(staging, text, { flag: 'wx', flush: true, mode: 0o600 });
    created = true;
    renameSync(staging, target);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code;
    // EEXIST: the open refused a path that is somebody else's; leave it be.
    if (created || code !== 'EEXIST') {
      try {
        rmSync(staging, { force: true });
      } catch (cleanupErr) {
        console.warn(`[config] could not remove staging file ${staging}: ${String(cleanupErr)}`);
      }
    }
    throw err;
  }
}

/** True only when `value` is one of the known {@link Accel} members. */
export function isAccel(value: unknown): value is Accel {
  return typeof value === 'string' && (ACCEL_VALUES as readonly string[]).includes(value);
}

/**
 * Narrow an accelerator that crossed a trust boundary, or throw.
 *
 * SECURITY: an `Accel` is a path segment ({@link overlayDir} joins it under
 * {@link backendsRoot}) and that directory is both deleted (`accel:remove`) and
 * put on the backend's PYTHONPATH (`accel:use`). A TypeScript parameter type is
 * erased at runtime, so anything arriving over IPC is an arbitrary string until
 * it passes through here: `../..` would escape the overlay root, making the
 * removal an arbitrary recursive delete and the launch an arbitrary-PYTHONPATH
 * code-execution primitive. Every renderer-supplied accelerator MUST go through
 * this before it reaches BackendManager.
 */
export function requireAccel(value: unknown): Accel {
  if (!isAccel(value)) {
    // Never JSON.stringify the value: it throws on a BigInt, and Electron IPC
    // carries BigInt through the structured clone, so a renderer could swap the
    // documented "Unknown accelerator" rejection for a TypeError raised while
    // building the message. Never String() it either - that calls a `toString`
    // the caller supplied. A string is shown (it is the realistic case: a typo
    // like 'cuda128'), anything else is named by type only.
    const shown = typeof value === 'string' ? JSON.stringify(value) : typeof value;
    throw new Error(`Unknown accelerator ${shown}; expected one of ${ACCEL_VALUES.join(', ')}`);
  }
  return value;
}

/**
 * Every path this process has itself put in front of the user: a native file
 * dialog's result, or a default it computed and sent to the setup wizard.
 *
 * SECURITY: `backend:setLocation` and `setup:commit` take a *destination* from
 * the renderer, and the destination is meant to be a folder the user chose - so
 * an allowlist of known-good directories is the wrong shape and would break the
 * feature. What can be checked instead is provenance: only the main process can
 * open a native dialog, so a path it never handed out did not come from one.
 * Without that check `backend:setLocation` reaches `moveDir`, which
 * `rm(..., { recursive: true, force: true })`s `<renderer-chosen root>/<accel>`
 * (item 13 validated the last segment, not the root), and `setup:commit` writes
 * a config naming an arbitrary `imageRoot` and downloads a GPU runtime of over 1 GB into
 * an arbitrary `installLocation`.
 *
 * Session-scoped and additive on purpose: it records what was offered in this
 * run, not a persisted policy, and the wizard's own prefilled defaults have to
 * be in it or accepting the folder on screen would be refused. It is not a
 * containment check - the user may legitimately pick anywhere - so it says only
 * "this exact folder was on offer for this question", never "this folder is
 * safe".
 *
 * Kept per {@link PathPurpose} rather than as one pool, because the two
 * questions have very different consequences and one pool lets an answer to the
 * gentler one be replayed as an answer to the harsher one: a *library* folder
 * accepted as the *GPU install location* makes `setBackendsRoot` point at the
 * user's pictures, and `accel:install` then wipes `<library>/<accel>` and
 * `backend:setLocation` recursively deletes it.
 */
export type PathPurpose = 'library' | 'backends';

/**
 * The lookup key for a path, matching the platform's own idea of path identity.
 *
 * Windows filesystems are case-insensitive, so `C:\\Users\\me\\Pictures` and
 * `c:\\users\\me\\pictures` are one directory and a case-sensitive comparison
 * would refuse a folder the user really did choose - the over-blocking failure
 * this whole guard must not cause. POSIX is case-SENSITIVE, where `~/Pictures`
 * and `~/pictures` are two different directories, so folding there would let a
 * path that was never offered match one that was. Same rule, and the same
 * `process.platform` switch, as {@link normalizeBackendsRoot}.
 *
 * Defined in `urlPolicy.ts` and re-exported here: this file imports `electron`
 * at module load and that one does not, so the renderer-page guards can share
 * the definition rather than keep a second one that disagrees (#1206 item 2).
 *
 * It does NOT trim, and the two callers below trim their own input instead. The
 * readonly wizard field arrives trimmed by the renderer, so this file wants
 * padding forgiven; `urlPolicy.ts` compares paths parsed out of a `file://` URL,
 * where forgiving it would let `setup.html%20` answer for the bundled wizard
 * page on POSIX. Trimming a path someone typed and normalising a URL are two
 * different jobs, so the one that only this file needs stays in this file.
 */
export { pathKey };

// Key -> the path as PixlStash actually offered it. A Map rather than a Set so
// the value that flows on is the one the main process vouched for, never the
// renderer's own spelling of it.
const offeredPaths: Record<PathPurpose, Map<string, string>> = {
  library: new Map(),
  backends: new Map(),
};

/** Record a path as offered to the renderer for *purpose*, and return it. */
export function offerPath<T extends string | null | undefined>(
  path: T,
  purpose: PathPurpose,
  platform: NodeJS.Platform = process.platform,
): T {
  if (typeof path === 'string' && path.trim()) {
    // Trimmed HERE, not inside pathKey: see the note on the re-export above.
    offeredPaths[purpose].set(pathKey(path.trim(), platform), resolve(path.trim()));
  }
  return path;
}

/**
 * Narrow a folder the renderer sent back to one {@link offerPath} recorded for
 * the same *purpose*, or throw. *what* names the field for the message shown.
 *
 * Compared by {@link pathKey} on both sides, so a trailing separator, an
 * `a/../b` spelling, or (on Windows only) a different drive-letter or path
 * casing is accepted while resolving to that same offered path - and nothing
 * else is. Returns the path as it was OFFERED, not as the renderer spelled it.
 */
export function requireOfferedPath(
  value: unknown,
  purpose: PathPurpose,
  what: string,
  platform: NodeJS.Platform = process.platform,
): string {
  // Described the way requireAccel describes a value, and for its reasons: IPC
  // carries a BigInt (JSON.stringify throws on one) and an object may supply
  // its own `toString`.
  const shown = typeof value === 'string' ? JSON.stringify(value) : typeof value;
  if (typeof value !== 'string' || !value.trim()) {
    throw new Error(`${what} must be a folder path, not ${shown}.`);
  }
  // Trimmed HERE, not inside pathKey: see the note on the re-export above.
  const offered = offeredPaths[purpose].get(pathKey(value.trim(), platform));
  if (offered === undefined) {
    throw new Error(
      `${what} ${shown} was not offered by PixlStash for this choice. Choose ` +
        'the folder with the Change\u2026 button and try again.',
    );
  }
  return offered;
}

/** The backend's external-listener settings, as stored in the server config. */
export interface ServerSettings {
  enabled: boolean;
  port: number;
  ssl: boolean;
}

/**
 * Narrow the object `server:setSettings` was handed, or throw.
 *
 * SECURITY: `enabled` and `ssl` are written straight into the server config,
 * which decides whether a second listener binds `0.0.0.0` and whether it
 * demands TLS. A TypeScript parameter type is erased at run time, so before
 * this the renderer could send `ssl: 0` or `ssl: []` - falsy to the Python that
 * reads the config, truthy to the `Boolean(cfg.require_ssl)` this shell reads
 * it back with, i.e. a plaintext LAN listener the desktop's own toggle reports
 * as encrypted. Rejecting rather than coercing keeps the two readings in step
 * (CWE-20).
 *
 * `port` is deliberately NOT rejected here. The port field hands over
 * `Number('')` while it is being typed, and `writeServerSettings` already
 * ignores anything outside 1-65535 and keeps the stored port; throwing on it
 * would turn a half-typed field into an error dialog.
 */
export function requireServerSettings(value: unknown): ServerSettings {
  const settings = value as Record<string, unknown> | null | undefined;
  for (const field of ['enabled', 'ssl'] as const) {
    if (typeof settings?.[field] !== 'boolean') {
      throw new Error(
        `Server setting "${field}" must be true or false, not ${typeof settings?.[field]}.`,
      );
    }
  }
  // The port is TYPE-checked here and RANGE-checked in writeServerSettings.
  // Leniency about the range is what keeps a half-typed field from throwing;
  // it was never a reason to accept a string or a missing value, which is not
  // something the port field can produce. `typeof x === 'number'` is deliberate
  // and Number.isFinite() would be wrong: NaN and 0 are exactly what
  // `Number('')` and `Number('x')` hand over mid-keystroke, and both must
  // still reach writeServerSettings to be ignored there.
  if (typeof settings?.port !== 'number') {
    throw new Error(`Server setting "port" must be a number, not ${typeof settings?.port}.`);
  }
  return {
    enabled: settings.enabled as boolean,
    ssl: settings.ssl as boolean,
    port: settings.port,
  };
}

/**
 * Parse the developer/CI hardware-detection override. The override fakes which
 * GPU the machine appears to have so the backend-download/overlay flow can be
 * exercised on hardware that lacks the matching GPU. It is read from, in order
 * of precedence:
 *
 *   1. a `--force-backend=<accel>` argv flag (wins), and
 *   2. the `PIXLSTASH_FORCE_BACKEND=<accel>` env var (CI convenience).
 *
 * SECURITY: the value is validated against the {@link Accel} enum and anything
 * else is rejected (returns `null` after a warning). This flag must NEVER feed an
 * install index or a package name - the download still resolves only through
 * the hardcoded {@link ONNX_PACKAGE} and {@link ORT_GPU_PIN} maps keyed by the
 * validated `Accel`, so an arbitrary string can never become an
 * arbitrary-wheel-install vector. Returns the validated
 * `Accel`, or `null` when no (valid) override is present.
 */
export function parseForcedBackend(
  argv: readonly string[] = process.argv,
  env: NodeJS.ProcessEnv = process.env,
  warn: (message: string) => void = (m) => console.warn(m),
): Accel | null {
  // argv wins over the env var when both are set.
  const flag = argv.find((a) => a.startsWith('--force-backend='));
  const raw = flag !== undefined ? flag.slice('--force-backend='.length) : env.PIXLSTASH_FORCE_BACKEND;
  if (raw === undefined || raw === '') return null;
  if (!isAccel(raw)) {
    warn(
      `[force-backend] ignoring invalid backend override '${raw}'; ` +
        `expected one of ${ACCEL_VALUES.join(', ')}`,
    );
    return null;
  }
  return raw;
}

/**
 * Versions + accelerator baked into the runtime embedded in the installer.
 * Written by scripts/build_desktop_runtime.py to resources/runtime.json and
 * read at boot. The bundled env always works offline (CPU on Windows/Linux,
 * Metal on macOS); GPU accelerators are added on demand as PYTHONPATH overlays.
 * The bundle carries no PyTorch: every model runs on ONNX Runtime.
 */
export interface RuntimeInfo {
  /** Accelerator the bundled env ships with: 'cpu' (win/linux) or 'metal' (mac). */
  accel: Accel;
  /** The bundled CPU `onnxruntime` version. */
  onnxruntime: string;
}

export const ACCEL_LABELS: Record<Accel, string> = {
  cpu: 'CPU',
  cu132: 'NVIDIA GPU (CUDA 13)',
  cu128: 'NVIDIA GPU (CUDA 12.8, replaced by CUDA 13)',
  rocm: 'AMD GPU (ROCm, no longer offered)',
  migraphx: 'AMD GPU (ROCm 7, MIGraphX)',
  metal: 'Apple Silicon (Metal)',
};

/**
 * onnxruntime distribution per accelerator. `onnxruntime-gpu` (CUDA) and
 * `onnxruntime-migraphx` (AMD) need an overlay; the others reuse the CPU
 * `onnxruntime` already in the bundled env. The overlay installs it from PyPI,
 * with no other package index.
 */
export const ONNX_PACKAGE: Record<Accel, string> = {
  cpu: 'onnxruntime',
  cu132: 'onnxruntime-gpu',
  cu128: 'onnxruntime-gpu',
  rocm: 'onnxruntime', // retired; replaced by migraphx.
  migraphx: 'onnxruntime-migraphx',
  metal: 'onnxruntime',
};

/**
 * Exact `onnxruntime-gpu` version per overlay accelerator. The bundle's ORT
 * version CANNOT be used here because onnxruntime-gpu has a hidden CUDA-flavor
 * axis the version number doesn't express: PyPI serves exactly one CUDA flavor
 * per release, and it moved generations at 1.27.0 (CUDA 13, `libcudart.so.13`).
 * The wrong generation leaves the CUDA provider unloadable, and 1.27.0 itself
 * goes further: its Python module links `libcudart.so.13` directly, so
 * importing it without those libraries on the path raises ImportError, and
 * since insightface imports onnxruntime inside pixlstash's startup import chain
 * the entire backend exits code 1 (live incident, 2026-07-20, on cu128).
 *
 * cu132: 1.32.0, verified over a cu132 overlay with insightface's detection
 * and recognition models both on CUDAExecutionProvider. From 1.28 a missing
 * CUDA library degrades to the CPU provider with a warning instead of failing
 * the import. The CUDA libraries themselves are the wheels in
 * {@link ORT_GPU_CUDA_PINS}; moving this pin means checking that list too.
 * cu128 (retired): 1.26.0, the last CUDA-12 release; kept for the record, as a
 * retired accel is never installed.
 * migraphx: `onnxruntime-migraphx` 1.27.1, the latest. Linux x86-64 only, glibc
 * 2.34 or newer, and it needs ROCm 7 with MIGraphX ({@link ROCM_LIBRARIES}).
 *
 * Deliberately resolved from PyPI with NO extra package index (a new
 * supply-chain trust surface for zero need). Every accel that maps to
 * `onnxruntime-gpu` or `onnxruntime-migraphx` in {@link ONNX_PACKAGE} MUST have
 * an entry here - {@link buildOverlayPipArgs} throws if one is missing.
 */
export const ORT_GPU_PIN: Partial<Record<Accel, string>> = {
  cu132: '1.32.0',
  cu128: '1.26.0',
  migraphx: '1.27.1',
  // rocm: no entry - ONNX_PACKAGE.rocm is the bundled CPU 'onnxruntime'.
};

/** What an overlay downloads, for the install offer. */
export const OVERLAY_DOWNLOAD: Partial<Record<Accel, string>> = {
  cu132: 'ONNX Runtime and CUDA libraries (~1.3 GB)',
  migraphx: 'ONNX Runtime for ROCm 7 (~21 MB)',
};

/**
 * The CUDA wheels installed next to `onnxruntime-gpu`, each pinned to one build
 * so that a new NVIDIA upload cannot reach an install until it is pinned here.
 * pip puts them in the overlay's `nvidia/` folder next to `onnxruntime/`, which
 * is where `onnxruntime.preload_dlls()` looks for them. Resolved from PyPI for
 * 1.32.0; the same builds on Linux and Windows.
 *
 * Listed here instead of asking for `onnxruntime-gpu[cuda,cudnn]`, because the
 * `cuda` extra also brings cuFFT, and cuFFT brings nvJitLink: 210 MB to download
 * that nothing uses. ONNX Runtime opens cuFFT only for the `com.microsoft` Rfft
 * and Irfft operators, and no model the app ships or downloads has them. A model
 * that has them opens and then fails when it runs, so adding one means adding
 * `nvidia-cufft` here.
 *
 * When {@link ORT_GPU_PIN} moves, compare this list with the new wheel's `cuda`
 * and `cudnn` extras and with the libraries its CUDA provider links (`readelf -d`
 * on Linux, the import table on Windows): ONNX Runtime 1.26 still linked cuFFT.
 * Those lists do not show a library that is opened by name, so also search the
 * new provider and cuDNN files for `cufft` and `nvJitLink`. The 1.32.0 provider
 * names cuFFT, for the two operators above. The pip command in the README and in
 * the start-up check names the ONNX Runtime version and the same libraries, so
 * change it too.
 *
 * cuRAND's version is joined from its parts, because written whole it reads as a
 * network address to the push scan. Every accel in {@link ORT_GPU_PIN} that is
 * installed needs an entry - {@link buildOverlayPipArgs} throws if one is
 * missing.
 */
export const ORT_GPU_CUDA_PINS: Partial<Record<Accel, readonly string[]>> = {
  cu132: [
    'nvidia-cublas==13.11.0.59',
    'nvidia-cuda-nvrtc==13.5.79',
    'nvidia-cuda-runtime==13.5.76',
    'nvidia-cudnn-cu13==9.29.0.40',
    `nvidia-curand==${[10, 4, 5, 76].join('.')}`,
  ],
};

/**
 * The read-only Python runtime embedded in the installer. Packaged: under the
 * app's resources dir; dev: electron/resources/python, produced locally by
 * `python scripts/build_desktop_runtime.py`.
 */
export function bundledRuntimeDir(): string {
  if (app.isPackaged) return join(process.resourcesPath, 'python');
  // dev: electron/dist/config.js → electron/resources/python
  return join(__dirname, '..', 'resources', 'python');
}

/** The bundled interpreter inside {@link bundledRuntimeDir}. */
export function bundledInterpreter(): string {
  const dir = bundledRuntimeDir();
  if (process.platform === 'win32') return join(dir, 'python.exe');
  return join(dir, 'bin', 'python3');
}

/**
 * The LGPL ffmpeg shipped in the installer (extraResources `ffmpeg/`, fetched by
 * packaging/ffmpeg/fetch_ffmpeg.py), handed to the backend as PIXLSTASH_FFMPEG.
 * Null when absent (a dev checkout that never fetched it): the backend then
 * falls back to `ffmpeg` on PATH.
 */
export function bundledFfmpeg(): string | null {
  const dir = app.isPackaged
    ? join(process.resourcesPath, 'ffmpeg')
    : join(__dirname, '..', 'resources', 'ffmpeg');
  const exe = join(dir, process.platform === 'win32' ? 'ffmpeg.exe' : 'ffmpeg');
  return existsSync(exe) ? exe : null;
}

/** runtime.json sits next to the bundled python/ directory. */
export function runtimeInfoPath(): string {
  return join(bundledRuntimeDir(), '..', 'runtime.json');
}

export function readRuntimeInfo(): RuntimeInfo | null {
  try {
    return JSON.parse(readFileSync(runtimeInfoPath(), 'utf8')) as RuntimeInfo;
  } catch {
    return null;
  }
}

/**
 * Compute the per-platform *default* parent directory for GPU overlays. Pure (all
 * inputs passed in) so the platform rule is unit-testable without electron.
 *
 * On Windows the packaged app installs to a user-writable, user-chosen location
 * (electron-builder NSIS with perMachine:false + allowToChangeInstallationDirectory),
 * so the heavy GPU wheels go *inside the install folder the user picked* rather
 * than always landing on the system drive under AppData. `resourcesPath` is
 * `<installDir>/resources`, so its parent is the install dir.
 *
 * Everywhere else the installed image is read-only (a Linux AppImage is a squashfs
 * mount, a notarized macOS .app must not be modified) or we're running unpacked in
 * dev - there is no writable "install folder" to use - so overlays stay under the
 * app-data dir, as before. Users who want them elsewhere can still pick a custom
 * location (see {@link backendsRoot}).
 */
export function computeDefaultBackendsRoot(
  platform: NodeJS.Platform,
  isPackaged: boolean,
  resourcesPath: string,
  userData: string,
): string {
  // Use the target platform's path semantics (so the win32 branch is correct -
  // and unit-testable - even when this runs on a POSIX host in CI).
  const p = platform === 'win32' ? pathWin32 : pathPosix;
  if (platform === 'win32' && isPackaged) {
    return p.join(p.dirname(resourcesPath), 'backends');
  }
  return p.join(userData, 'backends');
}

/** The per-platform default overlay location for this run (see {@link computeDefaultBackendsRoot}). */
export function defaultBackendsRoot(): string {
  return computeDefaultBackendsRoot(
    process.platform,
    app.isPackaged,
    process.resourcesPath,
    app.getPath('userData'),
  );
}

/**
 * Where a user-chosen overlay location is persisted. Kept under userData (which
 * always survives app updates/moves) even when the overlays themselves live on a
 * different drive, so the app can always find them again.
 */
export function backendsLocationPath(): string {
  return join(app.getPath('userData'), 'backends-location.json');
}

/**
 * Parent directory for GPU overlays: the user's chosen location if they set one,
 * otherwise the per-platform {@link defaultBackendsRoot}. The default is computed
 * (never stored), so when the user hasn't overridden it the overlays keep tracking
 * the real install dir across updates/moves.
 */
export function backendsRoot(): string {
  try {
    const saved = JSON.parse(readFileSync(backendsLocationPath(), 'utf8'));
    if (typeof saved?.dir === 'string' && saved.dir.trim()) return saved.dir;
  } catch {
    /* not set / unreadable → fall back to the computed default */
  }
  return defaultBackendsRoot();
}

/**
 * Decide what to persist for a chosen overlay location: `null` (meaning "use the
 * computed default") when the choice equals the default, else the resolved path.
 * Pure (platform passed in) so the custom-vs-default rule is unit-testable.
 *
 * Windows paths are case-insensitive, so a choice that differs from the default
 * only by casing (e.g. a different drive-letter case) must still clear the
 * override and keep tracking the install dir; POSIX filesystems are
 * case-sensitive, so there the comparison is exact.
 */
export function normalizeBackendsRoot(
  chosen: string,
  def: string,
  platform: NodeJS.Platform = process.platform,
): string | null {
  const resolved = resolve(chosen);
  const same =
    platform === 'win32'
      ? resolved.toLowerCase() === resolve(def).toLowerCase()
      : resolved === resolve(def);
  return same ? null : resolved;
}

/** Persist (`dir`) or clear (`null`/empty) the user's chosen overlay location. */
export function setBackendsRoot(dir: string | null): void {
  const path = backendsLocationPath();
  if (dir === null || dir.trim() === '') {
    rmSync(path, { force: true });
    return;
  }
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, JSON.stringify({ dir }, null, 2));
}

/**
 * Writable overlay holding on-demand GPU wheels, one directory per accelerator,
 * injected via PYTHONPATH so its onnxruntime-gpu and CUDA libraries are used
 * instead of the bundled CPU build.
 * Lives under {@link backendsRoot} so the multi-GB download can follow the app's
 * install location (Windows) or a folder the user picked.
 */
export function overlayDir(accel: Accel): string {
  return join(backendsRoot(), accel);
}

/** File name of the marker, for a pack under a root that is not in use. */
export const OVERLAY_MARKER = 'OVERLAY.json';

/** Marker written into an overlay once its install completed successfully. */
export function overlayMarkerPath(accel: Accel): string {
  return join(overlayDir(accel), OVERLAY_MARKER);
}

/** JSON state recording the active GPU accelerator (absent => bundled env). */
export function activeAccelPath(): string {
  return join(app.getPath('userData'), 'active-accel.json');
}

/** Log file for the spawned Python server, appended to across launches. */
export function serverLogPath(): string {
  return join(app.getPath('logs'), 'pixlstash-server.log');
}

/** Log file for GPU-overlay pip installs (so failures are diagnosable). */
export function installLogPath(): string {
  return join(app.getPath('logs'), 'pixlstash-install.log');
}

/**
 * The desktop app's own server config, kept under the app data dir and separate
 * from any standalone pip/Docker install's config - the two never overwrite each
 * other. Seeded once by the first-run wizard (which can import an existing
 * config's values), then owned by the app. Its existence marks setup as done.
 */
export function serverConfigPath(): string {
  return join(app.getPath('userData'), 'server-config.json');
}

/**
 * Where the backend stages share-ready copies (`POST /pictures/share-copies`).
 *
 * Main knows this without asking anyone: the backend puts them beside the
 * config file it is started with, and main always starts it with
 * `--server-config serverConfigPath()`. A path to drag or put on the clipboard
 * arrives from the renderer, which main never trusts with a filesystem path, so
 * whoever hands one to the OS must first check it resolves inside this root.
 */
export function shareCopiesRoot(): string {
  return join(dirname(serverConfigPath()), 'share-copies');
}

/** Library location offered on first run when nothing is imported. */
export function defaultLibraryDir(): string {
  let base: string;
  try {
    base = app.getPath('pictures');
  } catch {
    base = app.getPath('home');
  }
  return join(base, 'PixlStash');
}

/** Optional pip index-url override for corporate mirrors / proxies. */
export function pipIndexUrl(): string | undefined {
  return process.env.PIXLSTASH_PIP_INDEX_URL || undefined;
}

/** True when running the dev loop against a local interpreter (see ServerProcess). */
export function isDevBackend(): boolean {
  return Boolean(process.env.PIXLSTASH_DESKTOP_DEV || process.env.PIXLSTASH_DEV_BACKEND);
}
