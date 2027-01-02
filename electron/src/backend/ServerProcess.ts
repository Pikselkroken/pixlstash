import { spawn, ChildProcess, execFile, IOType } from 'node:child_process';
import { createServer } from 'node:net';
import { get as httpGet } from 'node:http';
import { createWriteStream, globSync, renameSync, statSync, WriteStream } from 'node:fs';
import { mkdir } from 'node:fs/promises';
import { randomBytes } from 'node:crypto';
import { join, dirname, delimiter } from 'node:path';
import { Writable } from 'node:stream';
import { existsSync } from 'node:fs';
import { bundledFfmpeg, bundledInterpreter, isDevBackend, serverConfigPath, serverLogPath } from '../config';
import {
  isPermissionRepairRequired,
  parsePermissionRepairRequest,
  PermissionRepairRequiredError,
} from './StartupPermissions';
import { isVaultUnusable, parseUnusableVaultReport, VaultUnusableError } from './VaultRecovery';
import { SAFE_PATH } from './pythonFlags';
import {
  isLibraryUnavailable,
  LibraryUnavailableError,
  parseLibraryUnavailableReport,
} from './LibraryRecovery';

/**
 * One-shot authorisations carried into a relaunch, each standing for a native
 * dialog the user has already answered "yes" to. Never defaulted on: a launch
 * that sets neither is the ordinary one.
 */
export interface StartupRecovery {
  /** Tighten the file modes the backend refused to start with. */
  repairPermissions?: boolean;
  /** Set the unopenable library database aside and start with a new one. */
  recreateVault?: boolean;
  /**
   * The uuid of the active library that will not open, which the user chose to
   * replace with a new library at the configured folder. The old registration
   * is detached, never deleted; naming the library rather than passing "1"
   * means the flag can only ever act on the one the screen was showing.
   */
  replaceLibrary?: string;
}

export interface RunningServer {
  url: string;
  port: number;
  /** The pre-authenticated loopback session token to inject as a cookie. */
  sessionToken: string;
}

/** The checkout this dev build was built from: electron/dist/backend is three levels down. */
export function devRepoRoot(): string {
  return join(__dirname, '..', '..', '..');
}

/**
 * In dev (PIXLSTASH_DESKTOP_DEV=1) we run against a local interpreter - the
 * repo's .venv by default, or PIXLSTASH_DEV_BACKEND if set. This is the loop
 * used to iterate on the shell without building the bundled runtime.
 */
export function devInterpreter(): string {
  if (process.env.PIXLSTASH_DEV_BACKEND) return process.env.PIXLSTASH_DEV_BACKEND;
  const repoRoot = devRepoRoot();
  const unix = join(repoRoot, '.venv', 'bin', 'python');
  const win = join(repoRoot, '.venv', 'Scripts', 'python.exe');
  return process.platform === 'win32' ? win : unix;
}

/**
 * PYTHONPATH for a dev backend or CLI: the checkout first, then whatever the
 * shell already had. Without it `-m pixlstash...` imports whichever pixlstash
 * the interpreter has installed, and a venv shared between checkouts has one
 * installed from some other branch, so a dev launch silently ran that
 * branch's code (and its migrations) instead of this one's.
 */
export function devPythonPath(
  repoRoot: string,
  existing: string | undefined,
  separator: string = delimiter,
): string {
  const rest = (existing ?? '').split(separator).filter((entry) => entry && entry !== repoRoot);
  return [repoRoot, ...rest].join(separator);
}

/**
 * The PATH entries a Windows GPU overlay needs: every folder of its `nvidia-*`
 * wheels that holds DLLs. From 2.16 torch's Windows wheel no longer carries the
 * CUDA DLLs itself. It asks cuda-pathfinder for them, which looks in the
 * interpreter's own site-packages and then on PATH, never on PYTHONPATH, so an
 * overlay's DLLs were invisible and `import torch` failed. Found by scanning,
 * because the folders differ per wheel and CUDA release (`cu13/bin/x86_64`,
 * `cudnn/bin`). Linux needs nothing here: torch searches sys.path itself.
 */
export function overlayDllDirs(overlayDir: string): string[] {
  const dlls = globSync('nvidia/**/*.dll', { cwd: overlayDir });
  return [...new Set(dlls.map((dll) => join(overlayDir, dirname(dll))))].sort();
}

/**
 * The backend's stdio, and the values that tell the backend how to see this
 * process die. Nothing else tells it: a crash or kill skips the quit handlers,
 * a detached backend is not in our process group, and Windows does not end a
 * child with its parent. On macOS and Linux PIXLSTASH_DESKTOP_SHELL_FD names a
 * pipe whose end the kernel closes however we end; on Windows, which gets no
 * pipe, PIXLSTASH_DESKTOP_SHELL_PID names this process for the backend to wait
 * on. The backend stops itself when either says we are gone (listeners.py).
 * The value not in use is explicitly empty, so a parent-shell value never names
 * a descriptor or process the backend was not given.
 */
export function backendStdio(platform: NodeJS.Platform): {
  stdio: IOType[];
  shellFd: string;
  shellPid: string;
} {
  return platform === 'win32'
    ? { stdio: ['ignore', 'pipe', 'pipe'], shellFd: '', shellPid: String(process.pid) }
    : { stdio: ['ignore', 'pipe', 'pipe', 'pipe'], shellFd: '3', shellPid: '' };
}

/**
 * Spawn the backend with the shell pipe where {@link backendStdio} puts it, and
 * tell the backend how to see this process die.
 */
export function spawnBackend(
  python: string,
  args: string[],
  env: NodeJS.ProcessEnv,
  detached: boolean,
): ChildProcess {
  const { stdio, shellFd, shellPid } = backendStdio(process.platform);
  const child = spawn(python, args, {
    env: { ...env, PIXLSTASH_DESKTOP_SHELL_FD: shellFd, PIXLSTASH_DESKTOP_SHELL_PID: shellPid },
    detached,
    stdio,
  });
  // Nothing is sent over the shell pipe, but an 'error' on its socket with no
  // listener would throw in the main process.
  if (shellFd) {
    child.stdio[Number(shellFd)]?.on('error', (e) =>
      console.warn(`[backend] shell pipe: ${e.message}`),
    );
  }
  return child;
}

/** True if *port* can be bound on loopback right now. */
function portIsFree(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const srv = createServer();
    srv.unref();
    srv.on('error', () => resolve(false));
    srv.listen(port, '127.0.0.1', () => srv.close(() => resolve(true)));
  });
}

async function findFreePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const srv = createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      const port = typeof addr === 'object' && addr ? addr.port : 0;
      srv.close(() => resolve(port));
    });
  });
}

/**
 * Loopback port for this install, stable across launches.
 *
 * A fresh ephemeral port every launch changed the window's origin every launch,
 * and localStorage is keyed by origin: every `localStorage` value the SPA owns -
 * the 24h version-check throttle, dismissed-update state, one-time notices - was
 * silently discarded on restart. The version check therefore fired on every
 * single app start, which inflated the desktop cohort against Docker installs
 * that genuinely report once a day.
 *
 * Derived from the server-config path (which lives under userData) rather than
 * remembered in a file: no state to write, read back, corrupt or clean up, and
 * two installs on one machine get different ports because their userData
 * differs. Falls back to an ephemeral port when the derived one is taken (a
 * second instance, or an unrelated process), so stability is best-effort and
 * never blocks startup. Same derivation as the e2e port in
 * frontend/playwright.config.js, for the same reason: two copies must not collide.
 *
 * 61000-64999 sits above the well-known and registered ports and clear of the
 * 32768-60999 ephemeral range Linux allocates from, so a transient outbound
 * socket is unlikely to be holding it. Windows' dynamic range does overlap; the
 * fallback covers that.
 *
 * This makes the port predictable, which is not a property anything relied on:
 * the backend's boundary is the one-time desktop session token, and a local
 * process could always have swept all 65535 loopback ports in under a second.
 */
async function stableLoopbackPort(): Promise<number> {
  const seed = serverConfigPath();
  const hash = [...seed].reduce((h, ch) => (h * 31 + ch.charCodeAt(0)) % 4000, 7);
  const derived = 61000 + hash;
  if (await portIsFree(derived)) return derived;
  return findFreePort();
}

/**
 * The backend was still running but had not answered /version when the start
 * window closed; the caller stops it. A GPU runtime that hangs ends here, so the
 * overlay fallback treats it like a crash. A library upgrade does not: the
 * window is held open while one runs (see {@link UpgradeMarkerReader}).
 */
export class StartupTimeoutError extends Error {
  constructor(timeoutMs: number, logPath: string) {
    super(
      `PixlStash did not finish starting within ${timeoutMs / 1000} seconds, so it was stopped. ` +
        'The log shows the last step it reached.' +
        `\n\nFull log: ${logPath}`,
    );
    this.name = 'StartupTimeoutError';
  }
}

/**
 * Whether a failed start may be the GPU overlay's fault, so a CPU retry can
 * help. A refused file permission or a library that will not open fails the
 * same way on the CPU, and the retry would throw away the typed error that
 * offers the user a way out.
 */
export function overlayMayBeAtFault(error: unknown): boolean {
  return (
    !isPermissionRepairRequired(error) && !isVaultUnusable(error) && !isLibraryUnavailable(error)
  );
}

/**
 * The record the backend prints, on a line of its own, before it upgrades an
 * existing library (`PIXLSTASH_LIBRARY_UPGRADE=started`) and after
 * (`...=finished`). See pixlstash/upgrade_notice.py.
 */
export const LIBRARY_UPGRADE_PREFIX = 'PIXLSTASH_LIBRARY_UPGRADE=';

/**
 * The record the backend prints, on a line of its own, when it could not open
 * the remote access port and serves the window only. The OS error code follows
 * (`EADDRINUSE`). See `_bind_external_listener` in pixlstash/listeners.py.
 */
export const REMOTE_ACCESS_OFF_PREFIX = 'PIXLSTASH_REMOTE_ACCESS_OFF=';

/**
 * Follows the backend's records on one output stream: the upgrade record and
 * the remote access one. The output tail cannot: a long upgrade logs enough to
 * push the record out of it. A chunk can end inside a line, so the unfinished
 * line is kept for the next chunk, up to a length no record reaches.
 */
export class UpgradeMarkerReader {
  private static readonly MAX_LINE = 4096;
  private partial = '';

  constructor(
    private readonly onChange: (upgrading: boolean) => void,
    private readonly onRemoteAccessOff?: (code: string) => void,
  ) {}

  push(chunk: Buffer | string): void {
    const lines = (this.partial + chunk.toString()).split('\n');
    this.partial = lines.pop() ?? '';
    if (this.partial.length > UpgradeMarkerReader.MAX_LINE) this.partial = '';
    for (const line of lines) {
      const record = line.trim();
      if (record === `${LIBRARY_UPGRADE_PREFIX}started`) this.onChange(true);
      else if (record === `${LIBRARY_UPGRADE_PREFIX}finished`) this.onChange(false);
      else if (record.startsWith(REMOTE_ACCESS_OFF_PREFIX)) {
        this.onRemoteAccessOff?.(record.slice(REMOTE_ACCESS_OFF_PREFIX.length));
      }
    }
  }
}

/**
 * Wait until the backend WE started answers /version.
 *
 * A 200 alone is not enough: the port is predictable and released between the
 * free-port probe and the child's bind, so another local process can answer
 * first. Whatever passes this check receives the session cookie and the
 * window with its preload bridge, so it must echo the per-launch nonce that
 * only our child was given in its environment.
 *
 * While `keepWaiting()` is true the deadline moves on with the clock, so a
 * library upgrade is never cut off and the server still has the whole window
 * once the upgrade ends. When `timeoutMs` has passed without one it asks
 * `askAtDeadline`, and keeps polling meanwhile, so a server that comes up while
 * the question is open still passes. Yes gives another `timeoutMs`, no rejects
 * with a {@link StartupTimeoutError} naming `logPath`.
 */
export function pollHealth(
  url: string,
  timeoutMs: number,
  nonce: string,
  logPath: string,
  keepWaiting: () => boolean = () => false,
  askAtDeadline: () => Promise<boolean> = async () => false,
): Promise<void> {
  let deadline = Date.now() + timeoutMs;
  let asking = false;
  let gaveUp = false;
  return new Promise((resolve, reject) => {
    const giveUp = (e: Error) => {
      gaveUp = true;
      reject(e);
    };
    const attempt = () => {
      if (gaveUp) return;
      const req = httpGet(url, (res) => {
        if (res.statusCode !== 200) {
          res.resume();
          retry();
          return;
        }
        let body = '';
        res.setEncoding('utf8');
        res.on('data', (chunk: string) => {
          body += chunk;
          if (body.length > 64 * 1024) req.destroy();
        });
        res.on('end', () => {
          let echoed: unknown;
          try {
            echoed = JSON.parse(body)?.desktop_nonce;
          } catch {
            echoed = undefined;
          }
          if (echoed === nonce) {
            resolve();
          } else {
            console.warn(`[backend] ${url} answered without this launch's nonce; not trusting it`);
            retry();
          }
        });
        res.on('error', retry);
      });
      req.on('error', retry);
      req.setTimeout(2000, () => req.destroy());
    };
    const retry = () => {
      if (keepWaiting()) deadline = Math.max(deadline, Date.now() + timeoutMs);
      if (Date.now() > deadline && !asking) {
        asking = true;
        askAtDeadline().then(
          (wait) => {
            asking = false;
            deadline = Date.now() + timeoutMs;
            if (!wait) giveUp(new StartupTimeoutError(timeoutMs, logPath));
          },
          (e) => giveUp(e),
        );
      }
      setTimeout(attempt, 500);
    };
    attempt();
  });
}

/**
 * A rolling tail of a process's combined stdout+stderr, capped in size. When the
 * backend dies during startup we replay this so the user sees the real cause
 * (e.g. a failed startup check) instead of a bare health-check timeout.
 */
class OutputTail {
  private static readonly MAX_CHARS = 4000;
  private buf = '';

  push(chunk: Buffer | string): void {
    this.buf += chunk.toString();
    if (this.buf.length > OutputTail.MAX_CHARS) {
      this.buf = this.buf.slice(this.buf.length - OutputTail.MAX_CHARS);
    }
  }

  text(): string {
    return this.buf.trim();
  }
}

/** Size at which the server log is rolled over to `<log>.1`. */
const SERVER_LOG_MAX_BYTES = 10 * 1024 * 1024;

/**
 * An append-only log file that keeps one older file beside it: once it holds
 * `maxBytes`, the next write renames it to `<path>.1` (replacing the previous
 * one) and starts a new file, so the two take at most about twice `maxBytes`.
 * The size it opens with counts, so a file left large by earlier launches is
 * rolled over too.
 *
 * Once the file cannot be written (a full disk, a log that cannot be opened)
 * it drops the output and never emits 'error'. The backend's output is piped
 * here, and an unhandled 'error' would throw in the main process.
 */
export class RotatingLogFile extends Writable {
  private file: WriteStream;
  private size: number;
  private failed = false;

  constructor(
    private readonly path: string,
    private readonly maxBytes = SERVER_LOG_MAX_BYTES,
  ) {
    super();
    this.size = statSync(path, { throwIfNoEntry: false })?.size ?? 0;
    this.file = this.open();
  }

  _write(chunk: Buffer, _encoding: BufferEncoding, done: (error?: Error | null) => void): void {
    // ponytail: dropped until the next backend start opens the log again; reopen here if a freed disk should resume it.
    if (this.failed) return done();
    if (this.size >= this.maxBytes) this.rollOver();
    this.size += chunk.length;
    this.file.write(chunk, () => done()); // a failed write is reported by open()'s listener
  }

  _final(done: (error?: Error | null) => void): void {
    if (this.failed) return done();
    this.file.end(() => done());
  }

  private open(): WriteStream {
    const file = createWriteStream(this.path, { flags: 'a' });
    file.on('error', (e) => {
      if (this.failed) return;
      if (file !== this.file) {
        // The rolled-over file lost its last writes; the current one still works.
        console.warn(`[backend] server log ${this.path}.1 lost its last output: ${e.message}`);
        return;
      }
      this.failed = true;
      console.error(`[backend] cannot write the server log, dropping its output: ${e.message}`);
    });
    return file;
  }

  private rollOver(): void {
    try {
      // Renaming the open file works on Windows too: Node opens files there with
      // FILE_SHARE_DELETE. Another program holding it open can still refuse it.
      renameSync(this.path, `${this.path}.1`);
    } catch (e) {
      // Into the log itself, the file someone reads when it keeps growing.
      this.file.write(
        `\n=== could not roll over this log, still appending to it: ${(e as Error).message} ===\n`,
      );
      this.size = 0; // try again after another maxBytes, not on every write
      return;
    }
    this.file.end();
    this.file = this.open();
    this.size = 0;
  }
}

/** Human-readable reason a backend process died before it became healthy. */
function startupFailureMessage(
  code: number | null,
  signal: NodeJS.Signals | null,
  tail: string,
): string {
  const how = signal ? `was killed by ${signal}` : `exited with code ${code}`;
  const detail = tail ? `\n\n${tail}` : '';
  return (
    `The PixlStash backend ${how} during startup.${detail}` +
    `\n\nFull log: ${serverLogPath()}`
  );
}

/** Preserve recoverable startup failures as typed desktop-shell events. */
export function startupFailureError(
  code: number | null,
  signal: NodeJS.Signals | null,
  tail: string,
): Error {
  const request = parsePermissionRepairRequest(tail);
  if (request) return new PermissionRepairRequiredError(request);
  const unusableVault = parseUnusableVaultReport(tail);
  if (unusableVault) return new VaultUnusableError(unusableVault);
  const unavailable = parseLibraryUnavailableReport(tail);
  if (unavailable) return new LibraryUnavailableError(unavailable);
  return new Error(startupFailureMessage(code, signal, tail));
}

/**
 * Issue a kill against the backend's whole process tree. Resolves with a human
 * message when the kill reported a real problem (so the caller can record it -
 * no silent failures), else null.
 *
 * On Windows the backend is spawned non-detached and Windows does NOT reap a
 * child when its parent dies (there is no kill-on-close job object), so an
 * un-awaited stop can leave the bundled python orphaned, holding
 * `resources\python\*.pyd/.dll` open - which is exactly what wedges a later
 * over-the-top update at the "Installing" step (issue #486). We therefore both
 * await the kill here and confirm the exit in `stop()`.
 */
function killTree(child: ChildProcess, detached: boolean): Promise<string | null> {
  const pid = child.pid;
  if (pid === undefined) return Promise.resolve(null);
  if (process.platform === 'win32') {
    return new Promise((resolve) => {
      execFile('taskkill', ['/pid', String(pid), '/T', '/F'], (err, _stdout, stderr) => {
        const detail = (stderr || err?.message || '').trim();
        // taskkill exits non-zero (128) when the process already exited - that's
        // success for us. Surface anything else so a stuck kill is diagnosable.
        if (err && !/not found|128|no (running )?tasks/i.test(detail)) {
          resolve(`taskkill for backend pid ${pid} failed: ${detail}`);
        } else {
          resolve(null);
        }
      });
    });
  }
  const signal = (sig: NodeJS.Signals): void => {
    try {
      // When we spawned the backend detached it leads its own process group, so
      // a negative pid takes down the whole tree (uvicorn + any workers). When
      // it shares our group (the dev supervisor case) we must target the single
      // pid - a negative pid would refer to a non-existent group and ESRCH.
      process.kill(detached ? -pid : pid, sig);
    } catch {
      try {
        child.kill(sig);
      } catch {
        /* already gone */
      }
    }
  };
  // Ask politely first so uvicorn can close the DB and sockets cleanly...
  signal('SIGTERM');
  // ...but a backend still importing torch can't service a Python-level SIGTERM
  // (its handler is deferred behind the long native call), so escalate to an
  // unmaskable SIGKILL shortly after. No-op once the process is already gone.
  setTimeout(() => signal('SIGKILL'), 1500).unref();
  return Promise.resolve(null);
}

/** Resolve once the child has actually exited, or after `timeoutMs` either way. */
function waitForExit(child: ChildProcess, timeoutMs: number): Promise<void> {
  if (child.exitCode !== null || child.signalCode !== null) return Promise.resolve();
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, timeoutMs);
    child.once('exit', () => {
      clearTimeout(timer);
      resolve();
    });
  });
}

/**
 * Owns the lifecycle of one PixlStash backend process: spawn it on a stable
 * loopback port with a one-time desktop session token, wait until /version is
 * healthy, stream its logs to a file, and tear the whole process tree down on
 * stop/quit.
 */
export class ServerProcess {
  private child: ChildProcess | null = null;
  private logStream: RotatingLogFile | null = null;
  private running: RunningServer | null = null;
  private exited = false;
  /** Set by stop() so the exit handler treats the death as intentional (e.g. a
   * settings-driven restart or app quit) and does NOT surface an error. */
  private stopping = false;
  /** Whether the backend was spawned in its own process group (see `start`). */
  private detached = false;
  /** Aborted when the start in flight ends, or by stop(); see `start`. */
  private startSettled: AbortController | null = null;
  private remoteAccessCode: string | null = null;

  /**
   * @param onExit Called when the backend dies after a healthy start.
   * @param onUpgrade Called when the backend starts (true) or ends (false) a
   *   library upgrade during start-up.
   */
  constructor(
    private readonly onExit?: (code: number | null) => void,
    private readonly onUpgrade?: (upgrading: boolean) => void,
  ) {}

  get info(): RunningServer | null {
    return this.running;
  }

  /**
   * The OS error code (`EADDRINUSE`, …) that stopped this backend from opening
   * the remote access port, or null. It then serves the window only.
   */
  get remoteAccessError(): string | null {
    return this.remoteAccessCode;
  }

  /**
   * Launch the server. In production we always run the bundled interpreter;
   * `overlayDir` (a GPU wheel overlay from BackendManager) is prepended to
   * PYTHONPATH so its torch/onnxruntime shadow the bundled CPU build, and on
   * Windows its CUDA DLL folders to PATH (see {@link overlayDllDirs}). `null`
   * runs the bundled CPU/Metal env as-is.
   *
   * `askAtDeadline` is asked when the start window closes with the backend still
   * running; true waits another window. Its signal aborts once the start has
   * succeeded or failed, so a question still on screen can be closed.
   */
  async start(
    overlayDir: string | null,
    device?: string,
    recovery: StartupRecovery = {},
    askAtDeadline: (settled: AbortSignal) => Promise<boolean> = async () => false,
  ): Promise<RunningServer> {
    const python = isDevBackend() ? devInterpreter() : bundledInterpreter();
    if (!existsSync(python)) {
      throw new Error(`Backend interpreter not found: ${python}`);
    }

    const port = await stableLoopbackPort();
    const sessionToken = randomBytes(32).toString('hex');
    const healthNonce = randomBytes(16).toString('hex');
    const url = `http://127.0.0.1:${port}`;

    await mkdir(dirname(serverLogPath()), { recursive: true });
    this.logStream = new RotatingLogFile(serverLogPath());
    this.logStream.write(`\n=== ${new Date().toISOString()} starting ${python}${overlayDir ? ` (overlay ${overlayDir})` : ''} ===\n`);

    const pythonPath = isDevBackend()
      ? devPythonPath(devRepoRoot(), process.env.PYTHONPATH)
      : overlayDir
        ? [overlayDir, process.env.PYTHONPATH].filter(Boolean).join(delimiter)
        : process.env.PYTHONPATH;
    const dllDirs =
      process.platform === 'win32' && overlayDir && !isDevBackend() ? overlayDllDirs(overlayDir) : [];

    const ffmpeg = bundledFfmpeg();
    const env = {
      ...process.env,
      PYTHONPATH: pythonPath,
      // Ahead of the machine's own PATH, so a separately installed CUDA toolkit
      // cannot supply a mismatched DLL.
      ...(dllDirs.length ? { PATH: [...dllDirs, process.env.PATH].filter(Boolean).join(delimiter) } : {}),
      PIXLSTASH_HOST: '127.0.0.1',
      // The installer's own LGPL ffmpeg, unless the user pointed at another.
      ...(ffmpeg && !process.env.PIXLSTASH_FFMPEG ? { PIXLSTASH_FFMPEG: ffmpeg } : {}),
      PIXLSTASH_PORT: String(port),
      // Stays 'electron' even on a developer's machine: the backend reads this
      // exact value as a runtime switch, not just a telemetry label - it gates
      // cookie_secure, the loopback listener and the external-listener startup
      // check. Declaring 'dev' here would stop the window being able to reach or
      // authenticate against its own backend.
      PIXLSTASH_INSTALL_TYPE: 'electron',
      // So the machine is labelled separately from the channel. A desktop build
      // running the repo's backend is by construction one of ours, and without
      // this it reported as a real Electron install: the shell's env wins over
      // the developer's own PIXLSTASH_INSTALL_TYPE, so a dev launch could never
      // declare itself. See Server.DEV_MACHINE_ENV_VAR.
      ...(isDevBackend() ? { PIXLSTASH_TELEMETRY_DEV: '1' } : {}),
      PIXLSTASH_DESKTOP_SESSION: sessionToken,
      // Echoed by /version so pollHealth can tell our backend from a squatter.
      PIXLSTASH_DESKTOP_HEALTH_NONCE: healthNonce,
      // Set only after the user accepts the native repair dialog. An explicit
      // value prevents a parent-shell variable from authorising it accidentally.
      PIXLSTASH_REPAIR_PERMISSIONS: recovery.repairPermissions ? '1' : '0',
      // Likewise: only after the user has been shown what starting over costs
      // and has agreed. The backend renames the old database rather than
      // deleting it, but this is still the one flag that abandons a library.
      PIXLSTASH_RECREATE_VAULT: recovery.recreateVault ? '1' : '0',
      // Only after "Create a new library" on the recovery screen. Explicitly
      // empty otherwise, so a parent-shell value never reaches the backend.
      PIXLSTASH_REPLACE_LIBRARY: recovery.replaceLibrary ?? '',
      // Force the inference device to match this runtime (the bundled env is
      // CPU-only); overrides default_device in the shared on-disk config.
      ...(device ? { PIXLSTASH_DEFAULT_DEVICE: device } : {}),
    };

    // The desktop app always runs its OWN config (under the pixlstash-desktop
    // app-data dir), in both dev and packaged runs - never the standalone
    // server's config. A standalone pip/Docker server (launched without
    // --server-config) keeps using the plain `pixlstash` config, so the two
    // installs stay fully separate and never read or clobber each other.
    const args = [SAFE_PATH, '-m', 'pixlstash.app', '--server-config', serverConfigPath()];

    // Normally we detach the backend into its own process group so we can take
    // down the whole tree with one signal. But under the dev supervisor
    // (scripts/dev-run.mjs) we deliberately DON'T: staying in the supervisor's
    // Electron process group lets it sweep the backend together with Electron's
    // own helpers on Ctrl-C. A terminal SIGINT never reaches a detached backend,
    // which is exactly how the dev server used to get orphaned.
    this.detached =
      process.platform !== 'win32' && process.env.PIXLSTASH_DESKTOP_SUPERVISED !== '1';

    this.child = spawnBackend(python, args, env, this.detached);
    this.exited = false;
    this.child.stdout?.pipe(this.logStream, { end: false });
    this.child.stderr?.pipe(this.logStream, { end: false });

    // Keep the tail of the backend's output so a startup crash (e.g. an
    // incompatible server-config.json that fails a startup check) reports its
    // real cause rather than a bare timeout.
    const tail = new OutputTail();
    this.child.stdout?.on('data', (c) => tail.push(c));
    this.child.stderr?.on('data', (c) => tail.push(c));

    // While the backend says it is upgrading the library, the start window is
    // held open: stopping an upgrade leaves the library at its old version, so
    // the next start would only begin it again. A crash still ends the wait at
    // once (startupCrash below). Quit stops the backend and then exits the app;
    // a stop() also lets the window close again.
    let upgrading = false;
    const onUpgradeRecord = (value: boolean) => {
      if (value === upgrading) return;
      upgrading = value;
      this.onUpgrade?.(value);
    };
    const onRemoteAccessOff = (code: string) => {
      this.remoteAccessCode = code;
    };
    const stdoutRecords = new UpgradeMarkerReader(onUpgradeRecord, onRemoteAccessOff);
    const stderrRecords = new UpgradeMarkerReader(onUpgradeRecord, onRemoteAccessOff);
    this.child.stdout?.on('data', (c) => stdoutRecords.push(c));
    this.child.stderr?.on('data', (c) => stderrRecords.push(c));

    // If the process dies before it is healthy, reject startup immediately
    // instead of waiting out the health-check window.
    let ready = false;
    let failStartup: ((e: Error) => void) | null = null;
    const startupCrash = new Promise<never>((_, reject) => {
      failStartup = reject;
    });
    this.child.on('exit', (code, signal) => {
      this.exited = true;
      this.running = null;
      if (this.stopping) {
        // We asked it to stop (settings restart / quit) - death is expected.
        return;
      }
      if (ready) {
        // Crashed after a healthy start - let the owner surface it (dialog).
        this.onExit?.(code);
      } else {
        // Crashed during startup - fail fast with the captured reason.
        failStartup?.(startupFailureError(code, signal, tail.text()));
      }
    });

    // A backend that crashed after the question went up must not be asked
    // about again: the poll outlives a lost race. stop() aborts it too, since a
    // stopped start's poll runs on to its deadline.
    const settled = new AbortController();
    this.startSettled = settled;
    const askUnlessSettled = async () =>
      !settled.signal.aborted && (await askAtDeadline(settled.signal));
    try {
      // The first launch loads torch and runs startup checks; allow a generous
      // window, held open during a library upgrade. /version is auth-excluded
      // so it answers as soon as uvicorn binds. Race it against an early exit
      // so a crashing backend reports at once rather than after the full
      // timeout.
      const keepWaiting = () => upgrading && !this.exited && !this.stopping;
      await Promise.race([
        pollHealth(
          `${url}/version`,
          120_000,
          healthNonce,
          serverLogPath(),
          keepWaiting,
          askUnlessSettled,
        ),
        startupCrash,
      ]);
    } catch (e) {
      failStartup = null; // the kill below must not re-reject settled startup
      void this.stop(); // best-effort cleanup; don't delay surfacing the error
      throw e;
    } finally {
      settled.abort();
    }

    ready = true;
    this.running = { url, port, sessionToken };
    return this.running;
  }

  /**
   * Stop the backend and *await* confirmation its process tree is gone, so a
   * caller (app quit, settings restart, overlay move) can rely on the files
   * being released before it proceeds. Records the teardown into the server log
   * so a kill that misbehaves is diagnosable.
   */
  async stop(): Promise<void> {
    this.stopping = true;
    this.startSettled?.abort();
    const child = this.child;
    const stream = this.logStream;
    this.child = null;
    this.running = null;
    this.logStream = null;
    try {
      if (child && !this.exited) {
        stream?.write(`\n=== ${new Date().toISOString()} stopping backend (pid ${child.pid}) ===\n`);
        const problem = await killTree(child, this.detached);
        if (problem) stream?.write(`${problem}\n`);
        await waitForExit(child, 5000);
        stream?.write(
          `=== backend ${this.exited ? 'stopped cleanly' : 'did NOT confirm exit within 5s'} ===\n`,
        );
      }
    } finally {
      // Output still in the pipes after the exit would be a write after end,
      // an unhandled 'error' in the main process. It is dropped instead.
      child?.stdout?.unpipe();
      child?.stderr?.unpipe();
      stream?.end();
    }
  }
}
