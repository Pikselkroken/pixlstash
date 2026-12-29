import { spawn } from 'node:child_process';
import {
  createWriteStream,
  existsSync,
  lstatSync,
  mkdirSync,
  readdirSync,
  realpathSync,
  statSync,
} from 'node:fs';
import { cp, mkdir, readdir, rename, rm, rmdir, readFile, writeFile, access } from 'node:fs/promises';
import { dirname, join, resolve, sep } from 'node:path';
import { isSameOrInside } from './LibraryRecovery';
import { SAFE_PATH } from './pythonFlags';
import {
  Accel,
  ACCEL_LABELS,
  ONNX_PACKAGE,
  ORT_GPU_CUDA_PINS,
  ORT_GPU_PIN,
  OVERLAY_MARKER,
  RETIRED_ACCELS,
  activeAccelPath,
  bundledInterpreter,
  installLogPath,
  isAccel,
  isRetired,
  isRetiredWithoutReplacement,
  normalizeBackendsRoot,
  ROCM_LIBRARIES,
  rocmLibraryDir,
  overlayDir,
  overlayMarkerPath,
  pipIndexUrl,
} from '../config';

/**
 * Condense a verbose pip "Downloading <wheel> (475.2 MB)" line into
 * "Downloading nvidia_cudnn_cu13 (475.2 MB)" - just the package name (no
 * version/platform tags or %-encoding) and the size, for a readable, short
 * progress caption.
 */
function prettyDownload(line: string): string {
  const m = line.match(/^Downloading\s+(\S+)/i);
  if (!m) return line.slice(0, 120);
  const file = m[1].replace(/%2B/gi, '+').split('/').pop() ?? m[1];
  const pkg = file.replace(/-\d.*$/, '') || file;
  const size = line.match(/\(([\d.]+\s*[KMG]B)\)/i);
  return `Downloading ${pkg}${size ? ` (${size[1]})` : ''}`;
}

export interface InstallProgress {
  phase: 'prepare' | 'download' | 'install' | 'done';
  message: string;
  /** 0..1 within the active download, or -1 when unknown. */
  fraction: number;
  /**
   * Bytes of wheels pip has finished fetching, and the bytes it has announced
   * so far. pip names each wheel's size as it starts it ("Downloading
   * onnxruntime_gpu (239.1 MB)") and, over a pipe, says nothing more until the next one - so
   * "how far through the download are we" is answerable, where "how far through
   * this file" is not. The total grows as new wheels are announced, which is
   * why `bytesDone` is what advances and the pair is reported rather than a
   * single fraction that could walk backwards.
   */
  bytesDone: number;
  bytesTotal: number;
}

/** Bytes named in a pip "Downloading … (239.1 MB)" line, or 0. */
export function announcedBytes(line: string): number {
  const match = line.match(/\(([\d.]+)\s*([KMG]?B)\)/i);
  if (!match) return 0;
  const scale: Record<string, number> = { B: 1, KB: 1024, MB: 1024 ** 2, GB: 1024 ** 3 };
  return Number(match[1]) * (scale[match[2].toUpperCase()] ?? 1);
}

export interface OverlayMeta {
  accel: Accel;
  /**
   * The `onnxruntime-gpu` or `onnxruntime-migraphx` version installed. Absent on overlays written by an
   * app version that installed PyTorch into the overlay; those carried a
   * `torch` field instead, and {@link planOverlayPrune} removes their torch.
   */
  onnxruntimeGpu?: string;
  installedAt: string;
  /**
   * The app version whose bundled env this overlay was pruned against. The
   * bundled site-packages only ever changes with an app update, so a mismatch
   * means the prune below has not been re-run against the current bundle - see
   * {@link BackendManager.repairIfStale}. Absent on overlays written before
   * pruning existed, which is exactly the state that needs repairing.
   */
  appVersion?: string;
}

/** One distribution found in an overlay, read from its `<name>-<version>.dist-info`. */
export interface DistInfo {
  /** Distribution name as the directory spells it, e.g. "typing_extensions". */
  name: string;
  version: string;
  /** The `.dist-info` directory name, relative to the overlay root. */
  dirName: string;
}

/**
 * GPU accelerators that can be layered on top of the bundled CPU/Metal env, plus
 * the retired ones whose overlays may still be on disk (see RETIRED_ACCELS).
 */
export const OVERLAY_ACCELS: Accel[] = ['cu132', 'migraphx', 'cu128', 'rocm'];

/** The only package index an overlay installs from, unless the user set a mirror. */
const PYPI_INDEX = 'https://pypi.org/simple';

/** The first file an install writes into a pack folder; {@link OVERLAY_MARKER} is the last. */
const CONSTRAINTS = 'constraints.txt';

/**
 * Refuse a pack folder that PixlStash did not make. A location can be any
 * folder, so what is called `rocm` there may be the user's own. Every install
 * holds one of the two marks from its first file on; an empty folder is one
 * that stopped before that, and nothing is lost with it.
 */
function requirePackFolder(dir: string): void {
  if (!existsSync(dir)) return;
  if ([OVERLAY_MARKER, CONSTRAINTS].some((mark) => existsSync(join(dir, mark)))) return;
  if (statSync(dir).isDirectory() && readdirSync(dir).length === 0) return;
  throw new Error(
    `${dir} already exists, and PixlStash does not recognise it as one of its GPU installs. Using ` +
      'this location would delete it with everything in it. Choose a different folder, or move or ' +
      'delete that one first.',
  );
}

/**
 * Delete a pack folder, its mark last. A delete that stops half-way then leaves
 * a folder that still counts as PixlStash's own, and no longer as installed.
 */
async function deletePack(dir: string): Promise<void> {
  requirePackFolder(dir);
  // Of a link only the link goes: the files behind it are not looked at.
  if (lstatSync(dir, { throwIfNoEntry: false })?.isDirectory()) {
    const marker = join(dir, OVERLAY_MARKER);
    if (existsSync(marker)) await rename(marker, join(dir, CONSTRAINTS));
    for (const name of await readdir(dir)) {
      if (name !== CONSTRAINTS) await rm(join(dir, name), { recursive: true, force: true });
    }
  }
  await rm(dir, { recursive: true, force: true });
}

/** `path` and every folder above it. */
function withParents(path: string): string[] {
  const parent = dirname(path);
  return parent === path ? [path] : [path, ...withParents(parent)];
}

/**
 * True when `path` is `folder` or lies inside it on the disk, however the two
 * are spelled. A mapped drive, a short name or a letter case the drive ignores
 * does not show in a path, so the folders' own numbers are compared. A drive
 * that numbers nothing gives 0 for every folder; the real paths decide there.
 */
function liesInside(path: string, folder: string): boolean {
  // A path that is not there yet lies where its nearest existing parent does.
  const there = withParents(path).find((p) => existsSync(p));
  if (there === undefined) return false;
  const real = realpathSync(there);
  if (isSameOrInside(real, realpathSync(folder))) return true;
  const { dev, ino } = statSync(folder, { bigint: true });
  if (ino === 0n) return false;
  return withParents(real).some((p) => {
    const at = statSync(p, { bigint: true });
    return at.dev === dev && at.ino === ino;
  });
}

/**
 * Refuse a new overlay location before anything is stopped, moved or recorded.
 * The deletes check the pack folder again ({@link deletePack}).
 *
 * @param target  the folder the user chose
 * @param current the overlay root in use
 * @param def     the per-platform default root
 * @param moving  the installed packs that move from `current` to `target`
 */
export function requireSafeBackendsRoot(
  target: string,
  current: string,
  def: string,
  moving: readonly Accel[],
): void {
  for (const accel of moving) {
    const from = join(current, accel);
    const to = join(target, accel);
    if (liesInside(to, from) || (existsSync(to) && liesInside(from, to))) {
      throw new Error(
        `That folder is, holds or lies inside the current GPU install location (${current}). ` +
          'Moving the GPU files there would delete them, so choose a different folder.',
      );
    }
  }
  // Every pack name, not only the installed ones: a later install empties its
  // folder too. Setup names the root in use or the default even when it installs
  // no pack, so there only the packs that move are checked.
  const own = [current, def].some((root) => normalizeBackendsRoot(target, root) === null);
  for (const accel of own ? moving : OVERLAY_ACCELS) requirePackFolder(join(target, accel));
}

/**
 * Move a pack folder, falling back to copy-then-delete when `rename` can't
 * cross filesystems (EXDEV) - the common case here, since the whole point is
 * letting a user move the multi-GB overlay onto a *different* drive. A missing
 * source is a no-op; a stale pack at the destination is cleared first so the
 * move is clean.
 */
export async function moveDir(from: string, to: string): Promise<void> {
  if (!existsSync(from)) return;
  await mkdir(dirname(to), { recursive: true });
  await deletePack(to);
  try {
    await rename(from, to);
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code !== 'EXDEV') throw e;
    // Cross-filesystem move: copy then delete the source. If the copy fails
    // partway (e.g. the target drive fills up), clear the partial copy so we
    // don't leave multiple GB of orphaned junk behind, then rethrow - the
    // source is still intact for a retry.
    try {
      // The mark goes first, so a copy that is cut off can be cleared by the retry.
      await mkdir(to);
      await writeFile(join(to, CONSTRAINTS), '');
      await cp(realpathSync(from), to, { recursive: true });
    } catch (copyErr) {
      await deletePack(to);
      throw copyErr;
    }
    await deletePack(from);
  }
}

/**
 * Build the `pip install` argument list for a GPU overlay. Pure (no I/O) so the
 * install contract is unit-testable: which index is used and which package is
 * pinned to which version.
 *
 * The overlay exists only to give ONNX Runtime the GPU. For AMD it installs
 * `onnxruntime-migraphx==<pin>` alone: ROCm's libraries come from the system.
 * For NVIDIA it installs `onnxruntime-gpu==<pin>` and the CUDA wheels its models
 * need. {@link ORT_GPU_CUDA_PINS} lists those and says why the package's own
 * `cuda` extra is not used.
 *
 * The packages and their versions ALWAYS come from the hardcoded
 * {@link ONNX_PACKAGE}, {@link ORT_GPU_PIN} and {@link ORT_GPU_CUDA_PINS} maps
 * keyed by the validated `Accel` - never from caller-supplied data. The index is
 * PyPI, or the user's own PIXLSTASH_PIP_INDEX_URL mirror. `--index-url` replaces
 * an index-url from a pip config file, but pip still adds any extra-index-url or
 * find-links the user configured themselves; the exact pins above are what
 * keep those from choosing a different build.
 *
 * @param accel       the (validated) overlay accelerator
 * @param constraints path to the pip constraints file
 * @param dir         the overlay --target directory
 * @param userIndexUrl  optional corporate-mirror pip index (PIXLSTASH_PIP_INDEX_URL)
 */
export function buildOverlayPipArgs(
  accel: Accel,
  constraints: string,
  dir: string,
  userIndexUrl: string | undefined,
): string[] {
  const pkg = ONNX_PACKAGE[accel];
  if (pkg !== 'onnxruntime-gpu' && pkg !== 'onnxruntime-migraphx') {
    // The other accelerators use the bundled CPU onnxruntime, so there is no
    // GPU package to put in an overlay for them.
    throw new Error(`${accel} has no GPU package to install`);
  }
  // NOT the bundle's ORT version: onnxruntime-gpu has a CUDA-flavor axis the
  // version number doesn't express - PyPI serves one flavor per release, and a
  // build of the wrong CUDA generation cannot load its CUDA provider (1.27.0
  // over a CUDA 12 stack even ImportErrored and killed the backend at startup;
  // live incident 2026-07-20). Pin per accel to a build of that accel's CUDA
  // generation instead - see ORT_GPU_PIN in config.ts.
  const ortPin = ORT_GPU_PIN[accel];
  if (!ortPin) {
    // A new GPU accel was mapped to onnxruntime-gpu without recording which
    // CUDA generation it needs. Falling back to the bundle version is exactly
    // the incident above, so fail loudly at install time instead.
    throw new Error(`No ${pkg} pin recorded for ${accel} - add it to ORT_GPU_PIN`);
  }
  const common = [
    SAFE_PATH,
    '-m',
    'pip',
    'install',
    '--no-cache-dir',
    // Wheels only: a source package from a mirror or a pip.conf extra index
    // would run its build code at install time.
    '--only-binary=:all:',
    '--target',
    dir,
    '-c',
    constraints,
    '--index-url',
    userIndexUrl ?? PYPI_INDEX,
  ];
  if (pkg === 'onnxruntime-migraphx') return [...common, `onnxruntime-migraphx==${ortPin}`];
  const cudaPins = ORT_GPU_CUDA_PINS[accel];
  if (!cudaPins) {
    // Without them pip takes whatever CUDA wheels NVIDIA last published.
    throw new Error(`No CUDA wheel pins recorded for ${accel} - add them to ORT_GPU_CUDA_PINS`);
  }
  return [...common, `onnxruntime-gpu==${ortPin}`, ...cudaPins];
}

/**
 * Reduce a `pip freeze` of the bundled env to the pins usable as overlay
 * install constraints. Dropped, two kinds:
 *  - onnxruntime and its GPU builds: the overlay replaces the bundle's CPU build,
 *    so the bundle's pin must not constrain it.
 *  - Build tooling (setuptools/pip/wheel): constraining these serves no runtime
 *    alignment purpose, and it once broke every install. The CUDA torch wheels
 *    the overlay used to install declared `setuptools<82`, and with the bundled
 *    env frozen at setuptools>=82 every overlay install was ResolutionImpossible
 *    (seen live 2026-07-20: bundled 83.0.0 vs torch 2.11.0+cu128). pip is free
 *    to put a satisfying setuptools in the overlay instead.
 * Constraints files also reject direct references (`pkg @ url` / local paths -
 * e.g. the pixlstash wheel) and option/comment lines, so only plain
 * `name==version` pins survive.
 */
export function filterConstraintsFreeze(frozen: string): string {
  const drop = /^(onnxruntime|onnxruntime-gpu|onnxruntime-migraphx|setuptools|pip|wheel)(==|@|\s|$)/i;
  const kept = frozen
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(
      (l) =>
        l && !l.startsWith('-') && !l.startsWith('#') && !l.includes(' @ ') && !drop.test(l),
    );
  return kept.join('\n') + '\n';
}

/**
 * The bundled env's installed versions, keyed by normalized distribution name,
 * read from the same `pip freeze` that produces the install constraints. Used to
 * decide which of the overlay's packages are duplicates of the bundle's - see
 * {@link planOverlayPrune}. Direct references (`pkg @ url`) carry no comparable
 * version and are skipped.
 */
export function parseFreezeVersions(frozen: string): Map<string, string> {
  const versions = new Map<string, string>();
  for (const raw of frozen.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('-') || line.startsWith('#')) continue;
    const match = line.match(/^([A-Za-z0-9._-]+)==(.+)$/);
    if (match) versions.set(normalizeDistName(match[1]), match[2].trim());
  }
  return versions;
}

/** PEP 503 name normalization: case-folded, runs of -_. collapsed to "-". */
export function normalizeDistName(name: string): string {
  return name.toLowerCase().replace(/[-_.]+/g, '-');
}

/**
 * The distributions an overlay exists to provide. Everything else pip puts in
 * there is a dependency the bundled env already ships, and is deleted - see
 * {@link planOverlayPrune} for why that matters.
 *
 * Prefix-matched rather than exact, because the CUDA stack is one wheel per
 * library (`nvidia-cublas`, `nvidia-cudnn-cu13`, ...) and its membership
 * changes with the onnxruntime-gpu release.
 */
export const OVERLAY_OWNED_PREFIXES = ['onnxruntime-gpu', 'onnxruntime-migraphx', 'nvidia-'];

/**
 * Distributions an overlay held while PixlStash ran PyTorch, and no longer
 * holds: PyTorch and its Triton compiler. Nothing imports them now, and the
 * bundle no longer has them either, so without this list a stale overlay would
 * keep gigabytes of them, and put an old torch on the backend's PYTHONPATH.
 * Prefix-matched like {@link OVERLAY_OWNED_PREFIXES}, so the ROCm build
 * (`pytorch-triton-rocm`) goes too.
 */
export const OVERLAY_RETIRED_PREFIXES = ['torch', 'torchvision', 'triton', 'pytorch-triton'];

/** True when `name` matches one of `prefixes`, compared as normalized names. */
function matchesPrefix(name: string, prefixes: readonly string[]): boolean {
  const key = normalizeDistName(name);
  return prefixes.some((p) => key === p || key.startsWith(p));
}

/** True when `name` is a distribution the overlay is *for*, not a duplicate. */
export function overlayOwns(name: string): boolean {
  return matchesPrefix(name, OVERLAY_OWNED_PREFIXES);
}

/** True when `name` is a distribution an older overlay held and must now lose. */
export function overlayRetires(name: string): boolean {
  return matchesPrefix(name, OVERLAY_RETIRED_PREFIXES);
}

/**
 * Decide which of an overlay's distributions must be deleted.
 *
 * `pip install --target` writes the *whole* dependency closure into the overlay,
 * not just the GPU wheels: onnxruntime-gpu drags in numpy, protobuf, packaging
 * and flatbuffers, and the torch older overlays held dragged in typing_extensions,
 * sympy, networkx, jinja2, filelock, fsspec and more. ServerProcess then prepends the
 * overlay to PYTHONPATH, so every one of those copies shadows the bundled env's
 * own - for no benefit, since the constraints file pinned them to the bundle's
 * versions in the first place.
 *
 * The moment the two disagree, the bundle's own code imports the overlay's copy
 * and dies before the server starts. Seen live on Windows 2026-09-03: an overlay
 * carrying typing_extensions 4.15 over a bundle holding 4.16 made the bundle's
 * anyio raise `ImportError: cannot import name 'sentinel'`, killing the backend
 * in the fastapi import chain. `sentinel` exists only in 4.16+.
 *
 * So: delete what older overlays held and no overlay holds now (PyTorch, see
 * {@link OVERLAY_RETIRED_PREFIXES}), keep what the overlay owns (onnxruntime-gpu
 * and the CUDA stack), keep anything the bundle does not have at all, delete the
 * rest. That is the state the overlay would have if pip could install *only* the
 * wheels we asked it for.
 *
 * Pure (no I/O) so the rule is unit-testable without a filesystem.
 */
export function planOverlayPrune(
  overlayDists: readonly DistInfo[],
  bundled: ReadonlyMap<string, string>,
): { remove: DistInfo[]; keep: DistInfo[] } {
  const remove: DistInfo[] = [];
  const keep: DistInfo[] = [];
  for (const dist of overlayDists) {
    const key = normalizeDistName(dist.name);
    if (overlayRetires(key)) remove.push(dist);
    else if (overlayOwns(key) || !bundled.has(key)) keep.push(dist);
    else remove.push(dist);
  }
  return { remove, keep };
}

/** Parse a "typing_extensions-4.15.0.dist-info" directory name, or null. */
export function parseDistInfoDir(dirName: string): DistInfo | null {
  if (!dirName.endsWith('.dist-info')) return null;
  const stem = dirName.slice(0, -'.dist-info'.length);
  const dash = stem.lastIndexOf('-');
  if (dash < 1) return null;
  return { name: stem.slice(0, dash), version: stem.slice(dash + 1), dirName };
}

/**
 * The CUDA libraries onnxruntime-gpu needs that an overlay has no wheel for,
 * by the names in {@link ORT_GPU_CUDA_PINS}.
 *
 * NVIDIA names some wheels after their CUDA generation (`nvidia-cublas-cu12`,
 * `nvidia-cudnn-cu13`), so that suffix is ignored: the CUDA 12 overlays of 2.0
 * need the same five libraries.
 */
function missingCudaLibraries(overlayDists: readonly DistInfo[]): string[] {
  const library = (name: string) => normalizeDistName(name).replace(/-cu\d+$/, '');
  const present = new Set(overlayDists.map((dist) => library(dist.name)));
  return (ORT_GPU_CUDA_PINS.cu132 ?? [])
    .map((pin) => library(pin.split('==')[0]))
    .filter((name) => !present.has(name));
}

/**
 * The files a distribution's RECORD lists, resolved against `dir` and filtered
 * to those that genuinely live inside it.
 *
 * RECORD paths are relative to the install root but may point outside it
 * (`../../Scripts/foo.exe` for console entry points). An overlay is a plain
 * `--target` directory with no siblings we own, so anything escaping it is not
 * ours to delete - and following one would let a crafted RECORD reach the rest
 * of the install. Pure so that containment is testable directly.
 */
export function recordedFilesWithin(dir: string, record: string): string[] {
  const root = resolve(dir);
  const prefix = root.endsWith(sep) ? root : root + sep;
  const files: string[] = [];
  for (const line of record.split(/\r?\n/)) {
    const rel = line.split(',')[0]?.trim();
    if (!rel) continue;
    const full = resolve(dir, rel);
    if (full.startsWith(prefix)) files.push(full);
  }
  return files;
}

/** The message shown when a broken GPU overlay is bypassed at launch. */
export const OVERLAY_FALLBACK_MESSAGE =
  'GPU acceleration failed to load - running on CPU. Reinstall it from Settings.';

/** Injected effects for {@link launchWithOverlayFallback}, so it is unit-testable. */
export interface OverlayFallbackHooks {
  /** Spawn the backend (+ optional overlay) and load the UI; throws on startup failure. */
  start: (accel: Accel | null) => Promise<void>;
  /** Deactivate the active overlay (setActiveAccel(null)). Must NOT delete the dir. */
  deactivateOverlay: () => Promise<void>;
  /** Surface the fallback message to the user (dialog). */
  notify: (message: string) => void;
  /** Diagnostic logging; defaults to console.error. */
  log?: (message: string) => void;
  /** False when the failure is unrelated to the accelerator. */
  shouldFallback?: (error: unknown) => boolean;
}

/**
 * Launch the backend, falling back to the bundled CPU/Metal env when startup
 * fails WITH a GPU overlay active. A broken overlay must never prevent launch:
 * e.g. an overlay whose onnxruntime-gpu is the wrong CUDA generation makes
 * `import onnxruntime` throw at module load, which kills the whole backend
 * during startup (insightface imports it in pixlstash's import chain - live
 * incident 2026-07-20). In that case we retry once without the overlay. When
 * that start works, the overlay was at fault: it is deactivated (the dir is kept
 * on disk for reinstall/inspection - only the active-accel state is cleared) and
 * the user is told.
 *
 * When the retry fails too, the overlay is not to blame: a full disk or a held
 * port stops both starts. It stays the chosen one, and the user sees only why
 * the backend could not start.
 *
 * Cannot loop by construction: the retry is the literal `hooks.start(null)` call
 * in the catch block - there is no recursion and no second catch, so if the
 * bundled-env launch also fails, that error propagates to the caller's existing
 * fatal path. A failure with `accel === null` rethrows immediately: no overlay
 * was involved, so there is nothing to fall back from.
 */
export async function launchWithOverlayFallback(
  accel: Accel | null,
  hooks: OverlayFallbackHooks,
): Promise<void> {
  try {
    await hooks.start(accel);
  } catch (e) {
    if (accel === null) throw e; // bundled env failed - nothing to fall back to
    if (hooks.shouldFallback?.(e) === false) throw e;
    const log = hooks.log ?? ((m: string) => console.error(m));
    log(
      `[overlay-fallback] backend startup failed with the ${accel} overlay active; ` +
        `retrying on the bundled env: ${(e as Error).message}`,
    );
    // Exactly one retry, overlay-free. NOT wrapped in another try - a failure
    // here is not the overlay's, so it must reach the caller's fatal path with
    // the overlay still chosen.
    await hooks.start(null);
    log(
      `[overlay-fallback] the bundled env started: deactivating the ${accel} overlay ` +
        `(dir kept for reinstall/inspection)`,
    );
    await hooks.deactivateOverlay();
    hooks.notify(OVERLAY_FALLBACK_MESSAGE);
  }
}

/**
 * Manages the on-demand GPU wheel overlays. The bundled env (CPU on Windows/
 * Linux, Metal on macOS) always works; this installs onnxruntime-gpu and its
 * CUDA libraries for an NVIDIA GPU into a `<backendsRoot>/<accel>` directory
 * that ServerProcess injects via PYTHONPATH. Nothing is hosted by us - wheels
 * come from PyPI.
 */
export class BackendManager {
  async isInstalled(accel: Accel): Promise<boolean> {
    try {
      await access(overlayMarkerPath(accel));
      return true;
    } catch {
      return false;
    }
  }

  async listInstalled(): Promise<Accel[]> {
    const out: Accel[] = [];
    for (const accel of OVERLAY_ACCELS) {
      if (await this.isInstalled(accel)) out.push(accel);
    }
    return out;
  }

  /**
   * The overlay the backend launches with, or null for the bundled env. An
   * overlay retired with nothing to replace it reads as null, so it is never
   * launched even when the state file still names it.
   */
  async getActiveAccel(): Promise<Accel | null> {
    const accel = await this.storedActiveAccel();
    return accel && !isRetiredWithoutReplacement(accel) ? accel : null;
  }

  async setActiveAccel(accel: Accel | null): Promise<void> {
    if (accel === null) {
      await rm(activeAccelPath(), { force: true });
      return;
    }
    if (isRetiredWithoutReplacement(accel)) {
      throw new Error(
        `${ACCEL_LABELS[accel]} is no longer offered; PixlStash runs on the built-in runtime instead`,
      );
    }
    await writeFile(activeAccelPath(), JSON.stringify({ accel }, null, 2));
  }

  async remove(accel: Accel): Promise<void> {
    await deletePack(overlayDir(accel));
    if ((await this.storedActiveAccel()) === accel) await this.setActiveAccel(null);
  }

  /**
   * Switch off and delete every overlay retired with nothing to replace it (see
   * RETIRED_ACCELS), so the app runs on the bundled env. Such an overlay holds
   * gigabytes nothing uses, and launching it would only put stale packages on
   * the backend's PYTHONPATH. Call it before the backend starts. Never throws:
   * a leftover directory is never launched, so it must not stop the app.
   * Returns the accelerators whose overlay or active state was cleared.
   */
  async retireUnreplaced(): Promise<Accel[]> {
    const cleared: Accel[] = [];
    for (const accel of OVERLAY_ACCELS) {
      if (!isRetiredWithoutReplacement(accel)) continue;
      const dir = overlayDir(accel);
      try {
        const wasActive = (await this.storedActiveAccel()) === accel;
        if (wasActive) await this.setActiveAccel(null);
        // Only a folder PixlStash's install marked is deleted. The overlay
        // folder can be one the owner picked, so a bare `<root>/rocm` may be
        // theirs. An unmarked one is left alone; it is never launched anyway.
        let present = true;
        try {
          await access(overlayMarkerPath(accel));
        } catch {
          present = false;
        }
        if (present) await deletePack(dir);
        if (wasActive || present) {
          cleared.push(accel);
          console.log(
            `[overlay] retired ${accel} overlay cleared (was active: ${wasActive}, ` +
              `removed ${present ? dir : 'nothing'}); running on the bundled env`,
          );
        }
      } catch (e) {
        console.warn(
          `[overlay] could not clear the retired ${accel} overlay at ${dir}: ${(e as Error).message}. ` +
            'It is never launched; Settings still offers Remove for it.',
        );
      }
    }
    return cleared;
  }

  /**
   * Delete the retired overlays `accel` replaces (a CUDA 12.8 overlay once the
   * CUDA 13 one is running), which would otherwise hold gigabytes nothing uses.
   * Call it only once the backend has left the old overlay: on Windows a running
   * backend holds its DLLs open. Never throws: a leftover directory is not worth
   * failing an install that worked, and Settings still offers Remove for it.
   */
  async removeReplaced(accel: Accel): Promise<void> {
    for (const [old, by] of Object.entries(RETIRED_ACCELS) as [Accel, Accel | null][]) {
      if (by !== accel || !(await this.isInstalled(old))) continue;
      try {
        await this.remove(old);
        console.log(`[overlay] removed ${old}, replaced by ${accel}`);
      } catch (e) {
        console.warn(`[overlay] could not remove ${old} after installing ${accel}: ${(e as Error).message}`);
      }
    }
  }

  /**
   * Install the GPU wheels for `accel` into a PYTHONPATH overlay: onnxruntime-gpu
   * or onnxruntime-migraphx at its per-accelerator pin, with CUDA's libraries for
   * NVIDIA (see
   * {@link buildOverlayPipArgs}). Their shared pure-Python deps are pinned to the
   * bundled versions via a constraints file, so only the genuinely-new GPU/CUDA
   * wheels are downloaded. Streams pip output to onProgress; marks + activates
   * the overlay on success. Throws on failure.
   */
  async installOverlay(
    accel: Accel,
    onProgress: (p: InstallProgress) => void,
    appVersion: string,
  ): Promise<OverlayMeta> {
    if (!OVERLAY_ACCELS.includes(accel)) {
      throw new Error(`${accel} is provided by the bundled runtime, not an overlay`);
    }
    if (isRetired(accel)) {
      const replacement = RETIRED_ACCELS[accel];
      throw new Error(
        replacement
          ? `${ACCEL_LABELS[accel]} is no longer installed; install ${ACCEL_LABELS[replacement]} instead`
          : `${ACCEL_LABELS[accel]} is no longer installed; PixlStash runs on the built-in runtime instead`,
      );
    }
    // Checked before anything is deleted or downloaded: without ROCm's own
    // libraries the AMD build cannot load, and the models would stay on the CPU.
    if (accel === 'migraphx' && rocmLibraryDir() === null) {
      throw new Error(
        `${ACCEL_LABELS[accel]} needs ROCm 7 with MIGraphX installed first (${ROCM_LIBRARIES.join(', ')} ` +
          'under $ROCM_PATH/lib or /opt/rocm/lib). Install it from AMD, then try again.',
      );
    }
    // Built before the directory is wiped, so an accelerator with nothing to
    // install fails without deleting anything.
    const dir = overlayDir(accel);
    const constraints = join(dir, CONSTRAINTS);
    const args = buildOverlayPipArgs(accel, constraints, dir, pipIndexUrl());
    await deletePack(dir);
    await mkdir(dir, { recursive: true });

    onProgress({
      phase: 'prepare',
      message: 'Resolving environment…',
      fraction: -1,
      bytesDone: 0,
      bytesTotal: 0,
    });
    const bundled = await this.bundledFreeze();
    await writeFile(constraints, bundled.constraints);

    await this.runPip(args, onProgress);

    onProgress({
      phase: 'install',
      message: 'Removing duplicate packages…',
      fraction: -1,
      bytesDone: 0,
      bytesTotal: 0,
    });
    await this.pruneOverlay(dir, bundled.versions);

    const meta: OverlayMeta = {
      accel,
      onnxruntimeGpu: ORT_GPU_PIN[accel],
      installedAt: new Date().toISOString(),
      appVersion,
    };
    await writeFile(overlayMarkerPath(accel), JSON.stringify(meta, null, 2));
    await this.setActiveAccel(accel);
    onProgress({
      phase: 'done',
      message: `${ACCEL_LABELS[accel]} ready`,
      fraction: 1,
      bytesDone: 0,
      bytesTotal: 0,
    });
    return meta;
  }

  /**
   * Delete every package in the overlay that duplicates one the bundled env
   * already provides, keeping the GPU wheels the overlay exists for and anything
   * the bundle lacks. See {@link planOverlayPrune} for why the duplicates are
   * actively harmful rather than merely wasteful.
   *
   * Driven by each distribution's own RECORD, so a package's files go with its
   * metadata and nothing is left half-deleted. Returns the names removed.
   */
  async pruneOverlay(dir: string, bundled: ReadonlyMap<string, string>): Promise<string[]> {
    let entries: string[];
    try {
      entries = await readdir(dir);
    } catch (e) {
      // No overlay directory means there is nothing to prune - that is the
      // not-installed case repairIfStale asks about, not a failure.
      if ((e as NodeJS.ErrnoException).code === 'ENOENT') return [];
      // Anything else (unreadable, not a directory, permissions) means we cannot
      // tell whether duplicates are present. Reporting success here would let
      // installOverlay mark and activate an unpruned overlay, which is exactly
      // the shadowing this method exists to prevent - so it fails the install.
      // repairIfStale catches it separately so a launch is never blocked.
      throw new Error(`Cannot prune the overlay at ${dir}: ${(e as Error).message}`);
    }
    const dists = entries
      .map(parseDistInfoDir)
      .filter((d): d is DistInfo => d !== null);
    const { remove } = planOverlayPrune(dists, bundled);

    const removed: string[] = [];
    // Directories the deletions may have emptied, deepest first. They cannot be
    // left behind: an empty directory on sys.path is an implicit namespace
    // package (PEP 420), so an emptied `numpy/` still shadows the bundle's real
    // numpy - the very failure this prune exists to remove, in a quieter form.
    const emptied = new Set<string>();
    for (const dist of remove) {
      const distInfo = join(dir, dist.dirName);
      try {
        const record = await readFile(join(distInfo, 'RECORD'), 'utf8');
        for (const file of recordedFilesWithin(dir, record)) {
          await rm(file, { force: true });
          for (let d = dirname(file); d.startsWith(dir) && d !== dir; d = dirname(d)) {
            emptied.add(d);
          }
        }
      } catch (e) {
        // No RECORD (or an unreadable one) means we cannot know which files are
        // this distribution's. Leaving the dist-info in place keeps the overlay
        // describing itself honestly, so a later prune can retry.
        console.warn(
          `[overlay] skipping ${dist.name} ${dist.version}: RECORD unreadable (${(e as Error).message})`,
        );
        continue;
      }
      await rm(distInfo, { recursive: true, force: true });
      removed.push(`${dist.name} ${dist.version}`);
    }
    // Deepest first, so a directory is retried only after its children are gone.
    // rmdir refuses a non-empty one, which is exactly the wanted behaviour: a
    // directory still holding a kept package's files must survive.
    for (const d of [...emptied].sort((a, b) => b.length - a.length)) {
      try {
        await rmdir(d);
      } catch {
        // Non-empty (or already gone): another distribution still lives here.
      }
    }
    if (removed.length) {
      console.log(`[overlay] pruned ${removed.length} bundled duplicates: ${removed.join(', ')}`);
    }
    return removed;
  }

  /**
   * Re-prune an overlay that was built against a different app version.
   *
   * The bundled site-packages is replaced wholesale by an app update, so an
   * overlay's duplicates stop matching what the bundle now holds - which is the
   * shadowing failure in {@link planOverlayPrune}, arriving without anyone
   * touching the overlay. Pruning against the *current* bundle repairs it in
   * place, with no re-download: the duplicates are what break, and the bundle
   * already has correct copies of every one of them.
   *
   * An overlay whose marker predates pruning has no `appVersion` at all, which
   * reads as stale and gets the same repair - that is how already-installed
   * overlays are fixed. The same repair removes the PyTorch an overlay from
   * before the move to ONNX Runtime still holds (see
   * {@link OVERLAY_RETIRED_PREFIXES}): the first launch of a newer app always
   * finds a different `appVersion`.
   *
   * Never throws: a failed repair must not stop the app from launching, since a
   * broken overlay still falls back to the bundled env.
   */
  async repairIfStale(accel: Accel, appVersion: string): Promise<boolean> {
    let meta: OverlayMeta;
    try {
      meta = JSON.parse(await readFile(overlayMarkerPath(accel), 'utf8')) as OverlayMeta;
    } catch {
      return false; // not installed
    }
    if (meta.appVersion === appVersion) return false;
    try {
      const { versions } = await this.bundledFreeze();
      const removed = await this.pruneOverlay(overlayDir(accel), versions);
      await writeFile(
        overlayMarkerPath(accel),
        JSON.stringify({ ...meta, appVersion }, null, 2),
      );
      console.log(
        `[overlay] ${accel} rebuilt for app ${appVersion} (was ${meta.appVersion ?? 'unpruned'}), ` +
          `${removed.length} duplicates removed`,
      );
      return true;
    } catch (e) {
      console.warn(`[overlay] could not re-prune ${accel}: ${(e as Error).message}`);
      return false;
    }
  }

  /**
   * Refuse an installed overlay that lacks a CUDA library (see
   * {@link missingCudaLibraries}), so that its launch ends in
   * {@link launchWithOverlayFallback}: the user is told to reinstall it.
   *
   * Without this check the backend starts, finds no usable GPU, and runs every
   * model on the CPU with nothing but a line in the log. Overlays installed by
   * 2.1.0 and earlier can be in that state. On Windows, torch wheels up to 2.15
   * held the only copy of the CUDA libraries, and {@link repairIfStale} removes
   * torch. On Linux, nothing in the 2.1.0 overlay installed cuRAND.
   */
  async requireCudaLibraries(accel: Accel): Promise<void> {
    // An AMD pack holds no libraries: ROCm's come from the system.
    if (ONNX_PACKAGE[accel] !== 'onnxruntime-gpu') return;
    const dists = (await readdir(overlayDir(accel)))
      .map(parseDistInfoDir)
      .filter((d): d is DistInfo => d !== null);
    const missing = missingCudaLibraries(dists);
    if (missing.length) {
      throw new Error(`the ${accel} overlay has no ${missing.join(', ')}. It must be reinstalled`);
    }
  }

  /**
   * The accelerator the state file names, retired or not, or null when there is
   * none. {@link getActiveAccel} is what decides whether it is launched.
   */
  private async storedActiveAccel(): Promise<Accel | null> {
    try {
      const state = JSON.parse(await readFile(activeAccelPath(), 'utf8'));
      // isAccel, not `typeof === 'string'`: this value becomes a path segment
      // under backendsRoot() and lands on the backend's PYTHONPATH, so a file
      // holding anything but a known accelerator is treated as "no overlay".
      return isAccel(state.accel) ? state.accel : null;
    } catch {
      return null;
    }
  }

  /**
   * `pip freeze` of the bundled env, as both the install constraints (minus the
   * onnxruntime packages, which the overlay replaces) and the version
   * map the post-install prune compares against. One capture serves both, so the
   * pins and the prune can never disagree about what the bundle holds.
   */
  private async bundledFreeze(): Promise<{ constraints: string; versions: Map<string, string> }> {
    const frozen = await this.capture(bundledInterpreter(), [SAFE_PATH, '-m', 'pip', 'freeze']);
    const versions = parseFreezeVersions(frozen);
    if (versions.size === 0) {
      // Every bundled env has dependencies; an empty freeze means we did not read
      // one. Installing on it would pin nothing and prune nothing, which is the
      // silent-wrong-versions failure this whole path exists to prevent.
      throw new Error('Could not read the bundled environment (pip freeze returned nothing)');
    }
    return { constraints: filterConstraintsFreeze(frozen), versions };
  }

  /**
   * Run `cmd` and return its complete stdout.
   *
   * Resolves on 'close', NOT on 'exit'. 'exit' fires when the process ends,
   * which can precede its stdout pipe being drained - so resolving there can
   * return a *truncated* capture with no error of any kind. The one caller that
   * matters is `pip freeze`, whose output feeds the install constraints file,
   * and whose output is alphabetically sorted: a truncated capture silently
   * drops the tail of the alphabet, leaving exactly those packages unpinned
   * while every earlier one looks correctly constrained. 'close' fires only
   * once all stdio streams are closed, so the capture is whole.
   */
  private capture(cmd: string, args: string[]): Promise<string> {
    return new Promise((resolve, reject) => {
      const child = spawn(cmd, args, { stdio: ['ignore', 'pipe', 'pipe'] });
      let out = '';
      let err = '';
      child.stdout.on('data', (d) => (out += d.toString()));
      child.stderr.on('data', (d) => (err += d.toString()));
      child.on('error', reject);
      child.on('close', (code, signal) => {
        if (code === 0) {
          resolve(out);
          return;
        }
        // A signalled child reports code null, so name the signal instead of
        // rejecting with "exited null".
        const how = code === null ? `was killed by ${signal}` : `exited ${code}`;
        const detail = err.trim() ? `: ${err.trim().slice(-500)}` : '';
        reject(new Error(`${cmd} ${args.join(' ')} ${how}${detail}`));
      });
    });
  }

  private runPip(args: string[], onProgress: (p: InstallProgress) => void): Promise<void> {
    return new Promise((resolve, reject) => {
      mkdirSync(dirname(installLogPath()), { recursive: true });
      const log = createWriteStream(installLogPath(), { flags: 'a' });
      // A full disk is likely during a multi-GB install, and an 'error' with no
      // listener throws in the main process. The stream destroys itself on its
      // first error, so this fires once and later writes are dropped.
      let logError: Error | null = null;
      log.on('error', (e) => {
        logError = e;
        console.error(
          `[overlay] cannot write the install log ${installLogPath()}, dropping its output: ${e.message}`,
        );
      });
      log.write(`\n=== ${new Date().toISOString()} pip ${args.join(' ')} ===\n`);
      // Keep the tail of pip's own output so a failure reports the real cause
      // (e.g. an unresolvable version) instead of a bare exit code.
      let tail = '';
      // What pip has named so far, and what it has finished. A wheel counts as
      // done when the next one is announced or the install phase starts, which
      // is the only completion signal a piped pip gives.
      let bytesTotal = 0;
      let bytesDone = 0;
      let inFlight = 0;
      const child = spawn(bundledInterpreter(), args, { stdio: ['ignore', 'pipe', 'pipe'] });
      const onChunk = (raw: string) => {
        log.write(raw);
        tail = (tail + raw).slice(-2000);
        for (const line of raw.split(/\r?\n/)) {
          const t = line.trim();
          if (!t) continue;
          const dl = t.match(/(\d+(?:\.\d+)?)\s*\/\s*(\d+(?:\.\d+)?)\s*([KMG]B)/i);
          if (/^Downloading\b/i.test(t) || dl) {
            const frac = dl ? Number(dl[1]) / Number(dl[2]) : -1;
            if (/^Downloading\b/i.test(t)) {
              bytesDone += inFlight;
              inFlight = announcedBytes(t);
              bytesTotal += inFlight;
            }
            onProgress({
              phase: 'download',
              message: prettyDownload(t),
              fraction: Number.isFinite(frac) ? frac : -1,
              bytesDone,
              bytesTotal,
            });
          } else if (/^Installing collected packages/i.test(t)) {
            bytesDone += inFlight;
            inFlight = 0;
            onProgress({
              phase: 'install',
              message: 'Installing…',
              fraction: -1,
              bytesDone,
              bytesTotal,
            });
          } else if (/^Collecting\b/i.test(t)) {
            onProgress({
              phase: 'prepare',
              message: t.slice(0, 120),
              fraction: -1,
              bytesDone,
              bytesTotal,
            });
          }
        }
      };
      child.stdout.on('data', (d) => onChunk(d.toString()));
      child.stderr.on('data', (d) => onChunk(d.toString()));
      child.on('error', (e) => {
        log.end();
        reject(e);
      });
      // 'close', not 'exit', for the reason given on capture(): pip's last
      // chunk (usually the error) can arrive after 'exit', past log.end().
      child.on('close', (code) => {
        log.end();
        if (code === 0) {
          resolve();
          return;
        }
        const detail = tail.trim() ? `\n\n${tail.trim()}` : '';
        // A log that could not be written does not have this run to show.
        const logLine = logError
          ? `The install log ${installLogPath()} could not be written: ${logError.message}`
          : `Full log: ${installLogPath()}`;
        reject(new Error(`pip install failed (exit ${code}).${detail}\n\n${logLine}`));
      });
    });
  }
}
