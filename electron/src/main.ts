import {
  app,
  BrowserWindow,
  net,
  clipboard,
  ClipboardItem,
  ipcMain,
  Menu,
  nativeImage,
  screen,
  shell,
  session,
  dialog,
  Tray,
} from 'electron';
import { execFile, spawn } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:net';
import { homedir, networkInterfaces } from 'node:os';
import { dirname, join, resolve, sep } from 'node:path';
import { promisify } from 'node:util';
import { randomUUID } from 'node:crypto';
import { detectHardware, gpuUpgrades, Hardware } from './backend/HardwareDetector';
import {
  BackendManager,
  OVERLAY_ACCELS,
  launchWithOverlayFallback,
  moveDir,
  requireSafeBackendsRoot,
} from './backend/BackendManager';
import { uniqueDownloadPath } from './downloads';
import { lightboxWindowBounds, restoredWindowSize } from './windowState';
import { linuxTrayAvailable } from './linuxTray';
import { ipcBytes, pngClipboardPayload, safeMediaFilename } from './mediaIpc';
import { loadBackendPage } from './pageLoad';
import {
  WINDOWS_COPY_FILES_SCRIPT,
  fileClipboardPayload,
  requireShareCopyPaths,
} from './fileClipboard';
import {
  changesOrigin,
  comfyuiOpenTarget,
  isAllowedNavigation,
  isBackendOrigin,
  isBundledRendererPage,
  redactUrl,
} from './urlPolicy';
import {
  ServerProcess,
  StartStoppedError,
  StartupRecovery,
  devInterpreter,
  devPythonPath,
  devRepoRoot,
  overlayMayBeAtFault,
} from './backend/ServerProcess';
import { ServerLane } from './backend/ServerLane';
import { SAFE_PATH } from './backend/pythonFlags';
import {
  isPermissionRepairRequired,
  mkdirPrivateIfMissing,
  permissionRepairDialogDetail,
  PermissionRepairRequiredError,
} from './backend/StartupPermissions';
import {
  isVaultUnusable,
  vaultRecoveryDialogDetail,
  VaultUnusableError,
} from './backend/VaultRecovery';
import {
  activateLibrary,
  isLibraryUnavailable,
  isSameOrInside,
  LibraryUnavailableError,
  LibraryUnavailableReport,
  relocateLibrary,
  withImageRoot,
} from './backend/LibraryRecovery';
import {
  Accel,
  ACCEL_LABELS,
  RuntimeInfo,
  backendsRoot,
  bundledInterpreter,
  defaultBackendsRoot,
  defaultLibraryDir,
  isDevBackend,
  normalizeBackendsRoot,
  offerPath,
  overlayDir,
  parseForcedBackend,
  readRuntimeInfo,
  requireAccel,
  requireOfferedPath,
  requireServerSettings,
  ServerSettings,
  serverConfigPath,
  serverLogPath,
  setBackendsRoot,
  shareCopiesRoot,
  writePrivateFileAtomically,
} from './config';
import { inspectFolder } from './setup/InspectFolder';
import { activeLibraryFolder } from './backend/ActiveLibraryFolder';
import { readLibraryFolder } from './setup/ReadLibraryFolder';
import { overlayStateFor, runFirstRunSetup } from './setup/RunSetup';
import { prepareLegacyIdentity } from './setup/LegacyIdentityPreparation';
import { standaloneConfigPath } from './setup/StandaloneConfig';
import {
  argsAfter,
  cliCommandHint,
  launcherPath,
  shimBlocked,
  shimInstalled,
  shimPath,
  syncShim,
  syncMcpShim,
  mcpShimPath,
  syncUserPath,
} from './cliShim';

const execFileP = promisify(execFile);

/** Window/taskbar icon, bundled with the renderer assets so it resolves in both
 * dev and packaged runs. We load the canonical square 1024² icon (copy-assets
 * places it next to the renderer) rather than the non-square brand Logo.png:
 * Linux alt-tab/taskbar switchers expect a square icon and ignore odd ratios.
 * Loaded as a NativeImage and applied via both the constructor option AND an
 * explicit setIcon() - the constructor `icon` alone is unreliable on Linux. */
const APP_ICON_PATH = join(__dirname, 'renderer', 'icon.png');

/** The packaged renderer directory - the ONLY `file://` location we ever load
 * (splash index.html, first-run setup.html, their bundled assets). Used by the
 * navigation guard to pin allowed local navigation to our own files instead of
 * trusting any `file://` URL. Resolved (symlinks/`..` collapsed) and suffixed
 * with the path separator so a sibling dir sharing the prefix can't slip through. */
const RENDERER_DIR = resolve(__dirname, 'renderer') + sep;

function loadAppIcon(): Electron.NativeImage {
  const img = nativeImage.createFromPath(APP_ICON_PATH);
  if (img.isEmpty()) {
    console.warn(`[icon] could not load window icon from ${APP_ICON_PATH}`);
    return img;
  }
  // Downscale the 1024² source to a modest square so _NET_WM_ICON stays small
  // and the alt-tab/taskbar thumbnail renders crisply.
  return img.resize({ width: 256, height: 256, quality: 'best' });
}

const APP_ICON = loadAppIcon();

/** What a drag-out shows under the pointer: the dragged picture's thumbnail as
 * PNG bytes from the renderer, else the app icon, since macOS refuses a drag
 * without one. A bad icon never stops the drag. */
function shareDragIcon(bytes: unknown): Electron.NativeImage {
  if (bytes != null) {
    try {
      const image = nativeImage.createFromBuffer(pngClipboardPayload(bytes));
      if (!image.isEmpty()) return image;
      console.warn('[drag] the drag icon could not be decoded; using the app icon');
    } catch (err) {
      console.warn('[drag] ignoring an unusable drag icon; using the app icon:', err);
    }
  }
  return APP_ICON.resize({ width: 64, height: 64 });
}

// Keep the desktop app's data dir distinct from a standalone pip/Docker server's
// (~/.config/pixlstash). Electron's default name ('PixlStash') differs from it
// only by case - fine on Linux, but a COLLISION on case-insensitive filesystems
// (Windows, default macOS). Pin it to 'pixlstash-desktop'. Must run before
// anything reads userData (config paths, the single-instance lock).
// PIXLSTASH_DESKTOP_USER_DATA is scripts/desktop-dev.sh's scratch copy, so a
// branch's migrations never touch the real hub and libraries.
app.setPath(
  'userData',
  process.env.PIXLSTASH_DESKTOP_USER_DATA || join(app.getPath('appData'), 'pixlstash-desktop'),
);

const manager = new BackendManager();
let serverProcess: ServerProcess | null = null;
// Everything that starts or stops the server takes its turn here. A server that
// is up (`info`) is not a start to end: the turn under way may be long file work
// that leaves it running, and the new start stops it in its own turn.
const serverLane = new ServerLane(() => {
  if (!serverProcess?.info) void serverProcess?.stop();
});
/** Counts boot() calls: a window opened again boots again. */
let boots = 0;
let mainWindow: BrowserWindow | null = null;
// The detached Lightbox windows (#3331) the main window opened.
const lightboxWindows = new Set<BrowserWindow>();
let tray: Tray | null = null;
// The URL currently loaded in the window, so we can jump straight back to the
// running backend when reopening from the tray (no full re-boot needed).
let currentUrl: string | null = null;
let quitting = false;
// Set once before-quit has finished tearing the backend down, so the deferred
// re-quit is allowed straight through instead of looping.
let teardownComplete = false;
// Desktop-shell preference: when true, closing the window hides it to the tray
// (keeping the backend / remote server alive) instead of quitting. Loaded from
// disk at startup and toggled from Settings → Backend.
let hideToTrayOnClose = true;
// Desktop-shell preference: when true, a `pixlstash` shim is kept pointing at
// this install so the CLI is reachable from a plain shell - `~/.local/bin` on
// Linux and macOS, `%LOCALAPPDATA%\PixlStash\bin` plus a user PATH entry on
// Windows. Opt-in: it writes outside the app's own storage.
let shellCommand = false;
// Whether the bare word `pixlstash` actually resolves right now. On Windows that
// needs the PATH edit to have succeeded as well as the file to exist, and the
// edit can fail on its own (a PATH we could not decode, an unavailable reg.exe).
// Naming a command that does not run is the exact failure #1058 was about, so
// nothing declares the bare word until this says so.
let shimReachable = false;
const pendingMediaSaves = new Map<
  string,
  { filePath: string; webContentsId: number; timeout: NodeJS.Timeout }
>();

// Server-owned source detected by setup:probe. The renderer receives the path
// only to name the consent choice; setup:commit sends a boolean and can never
// substitute a different vault for the privileged preparer invocation.
let detectedLegacyIdentitySource: string | null = null;
// Steps the RUNNING app asked the startup framework to put in front of it (an
// upgrade's new privacy question today). Empty on a first run, which builds its
// own list in `setup:probe`.
let requestedStartupSteps: string[] = [];
// The backend this launch started: its loopback URL and the pre-authenticated
// session cookie. Setup uses it to read the library folder during the download.
let runningServer: { url: string; sessionToken: string } | null = null;

// Cached during boot so the renderer/backend manager can reuse them.
let hardware: Hardware | null = null;
let runtime: RuntimeInfo | null = null;

// Debug/CI override: fake the GPU hardware probe so the backend-download/overlay
// flow can be exercised on a machine without the matching GPU. Validated against
// the Accel enum (invalid values are ignored with a warning); it only flips which
// accelerator detectHardware() reports - it never feeds the install index, which
// stays pinned to the hardcoded TORCH_INDEX map. Parsed once at startup.
const forcedBackend: Accel | null = parseForcedBackend();
if (forcedBackend) {
  console.warn(
    `[force-backend] hardware detection is OVERRIDDEN to '${forcedBackend}' ` +
      `(${ACCEL_LABELS[forcedBackend]}) via --force-backend / PIXLSTASH_FORCE_BACKEND. ` +
      `This is a debug/CI flag: it does NOT guarantee the GPU is actually present or works.`,
  );
}

function sendPhase(payload: Record<string, unknown>): void {
  mainWindow?.webContents.send('app:phase', payload);
}

/** Bind the shared origin policy (see `./urlPolicy`) to this process's state. */
function isAllowedTarget(target: string): boolean {
  return isAllowedNavigation(target, currentUrl, RENDERER_DIR);
}

/**
 * Hand a URL to the OS browser/handler, but ONLY for schemes we trust. Passing
 * attacker-influenced URLs to `shell.openExternal` is a known local code-exec /
 * privilege-escalation vector: `file:`, `smb:`, and custom-handler schemes
 * (`vscode:`, `ms-msdt:`, …) can launch local programs or mount remote shares.
 * Outbound links from app content should only ever be plain web/email links, so
 * we allow `https:` and `mailto:` and block (and log) everything else -
 * deny-by-default. Plain `http:` is intentionally excluded for outbound opens:
 * the only legitimate http target here is the loopback backend, which is handled
 * in-app (setWindowOpenHandler 'allow' / isAllowedTarget), never opened
 * externally. Used by BOTH setWindowOpenHandler and the navigation guard so the
 * scheme policy lives in one place.
 */
function openExternalSafely(url: string): void {
  let protocol: string;
  try {
    ({ protocol } = new URL(url));
  } catch (e) {
    console.warn(`[external] refusing to open unparseable URL ${redactUrl(url)}:`, e);
    return;
  }
  if (protocol === 'https:' || protocol === 'mailto:') {
    void shell.openExternal(url);
    return;
  }
  console.warn(
    `[external] blocked openExternal for disallowed scheme '${protocol}': ${redactUrl(url)}`,
  );
}

/** The accelerator the bundled (installer-shipped) runtime provides. */
function bundledAccel(): Accel {
  return runtime?.accel ?? 'cpu';
}

/** Where the main window's last size is kept between launches. */
function windowStatePath(): string {
  return join(app.getPath('userData'), 'window-state.json');
}

/** Remember the window's size so the next launch reopens at it. */
function saveWindowState(win: BrowserWindow): void {
  // Normal bounds, so a maximized window still remembers the size it restores to.
  const { width, height } = win.getNormalBounds();
  try {
    mkdirSync(dirname(windowStatePath()), { recursive: true });
    writeFileSync(
      windowStatePath(),
      JSON.stringify({ width, height, maximized: win.isMaximized() }, null, 2),
    );
  } catch (e) {
    console.warn(`[window-state] could not save the window size to ${windowStatePath()}:`, e);
  }
}

/**
 * The detached Lightbox window (#3331): frameless like the main window (it
 * draws the same title bar), filling the display the main window is not on,
 * or at the main window's size and place when there is only one display.
 */
function lightboxWindowOptions(): Electron.BrowserWindowConstructorOptions {
  const bounds = mainWindow
    ? lightboxWindowBounds(
        screen.getAllDisplays(),
        screen.getDisplayMatching(mainWindow.getBounds()).id,
        mainWindow.getNormalBounds(),
      )
    : null;
  return {
    ...(bounds ?? {}),
    minWidth: 800,
    minHeight: 600,
    backgroundColor: '#1b1f24',
    icon: APP_ICON,
    ...(process.platform === 'darwin'
      ? { titleBarStyle: 'hidden' as const, titleBarOverlay: { height: 39 } }
      : { frame: false }),
    webPreferences: {
      preload: join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  };
}

/**
 * The main window's smallest size. The title bar folds Tasks and the Guide to
 * glyphs below 1280px (TitleBar.vue, NARROW_QUERY). With a Lightbox open the
 * folded switch and end group take 744px, which leaves the library picker
 * 280px of the ~200px it needs, so the window controls never leave the
 * screen. Change the two together.
 */
const MAIN_WINDOW_MIN = { width: 1024, height: 600 };

function createMainWindow(): void {
  const size = restoredWindowSize(
    existsSync(windowStatePath()) ? readJsonFile(windowStatePath()) : null,
    screen.getPrimaryDisplay().workAreaSize,
    MAIN_WINDOW_MIN,
    { width: 1280, height: 860 },
  );
  mainWindow = new BrowserWindow({
    width: size.width,
    height: size.height,
    minWidth: MAIN_WINDOW_MIN.width,
    minHeight: MAIN_WINDOW_MIN.height,
    backgroundColor: '#1b1f24',
    icon: APP_ICON,
    show: true,
    // Frameless so the app draws its own title bar that blends with the toolbar.
    // macOS keeps native traffic lights (positioned over the custom bar); other
    // platforms get fully custom controls drawn by the renderer.
    // `titleBarOverlay.height` makes Electron centre the traffic lights in a
    // strip that tall, whatever size this macOS draws them (Tahoe's are larger),
    // so they line up with the bar's logo. A fixed `trafficLightPosition` would
    // turn that centring off. 39 = `.titlebar { height }` in TitleBar.vue (40)
    // less its 1px bottom border, the box the logo centres in. Keep them in sync.
    ...(process.platform === 'darwin'
      ? { titleBarStyle: 'hidden' as const, titleBarOverlay: { height: 39 } }
      : { frame: false }),
    webPreferences: {
      preload: join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  // The constructor `icon` option is unreliable on Linux (and a no-op on macOS,
  // which uses the bundled .icns); set it explicitly for Windows/Linux so the
  // alt-tab/taskbar icon actually appears.
  if (process.platform !== 'darwin' && !APP_ICON.isEmpty()) {
    mainWindow.setIcon(APP_ICON);
  }
  if (size.maximized) mainWindow.maximize();
  mainWindow.loadFile(join(__dirname, 'renderer', 'index.html'));
  // With a tray available, closing the window hides it instead of quitting so
  // the backend (and any remote server) keeps running. A real quit goes through
  // `quitting` (tray Quit / app before-quit), which lets the close proceed.
  mainWindow.on('close', (e) => {
    if (mainWindow) saveWindowState(mainWindow);
    if (!quitting && tray && hideToTrayOnClose) {
      e.preventDefault();
      mainWindow?.hide();
    }
  });
  mainWindow.on('closed', () => {
    mainWindow = null;
    // The detached Lightbox (#3331) goes with the window it belongs to, so
    // closing the app's window still quits when there is no tray to hide in.
    for (const win of BrowserWindow.getAllWindows()) win.close();
  });
  // Open external links in the user's browser, not inside the app window. A
  // child window is only allowed for content we load ourselves, decided by the
  // same parsed-origin policy as in-window navigation - a string prefix test
  // would classify http://127.0.0.1.example.com/ as loopback (#1020).
  const openHandler = ({ url, frameName }: { url: string; frameName: string }): Electron.WindowOpenHandlerResponse => {
    if (isAllowedTarget(url)) {
      return frameName === 'pixlstash-lightbox'
        ? { action: 'allow', overrideBrowserWindowOptions: lightboxWindowOptions() }
        : { action: 'allow' };
    }
    openExternalSafely(url);
    return { action: 'deny' };
  };
  mainWindow.webContents.setWindowOpenHandler(openHandler);
  // Lock down TOP-LEVEL navigation so the privileged preload bridge can never
  // end up under an untrusted origin. setWindowOpenHandler above only covers
  // window.open / new windows; in-window navigation (link clicks, meta-refresh,
  // window.location, HTTP redirects) is governed here. Anything that isn't our
  // own local content or the live loopback backend is cancelled and, if it's a
  // real external link, handed to the OS browser instead.
  const guardNavigation = (event: Electron.Event, url: string): void => {
    if (isAllowedTarget(url)) return;
    event.preventDefault();
    console.warn(`[nav] blocked in-window navigation to off-origin URL: ${redactUrl(url)}`);
    // Hand a real external link to the OS browser, but only through the scheme
    // allowlist (https/mailto) - never a raw file:/smb:/custom-handler URL.
    openExternalSafely(url);
  };
  mainWindow.webContents.on('will-navigate', guardNavigation);
  mainWindow.webContents.on('will-redirect', guardNavigation);
  // will-navigate and will-redirect cover the top frame only, and the preload
  // runs in every frame, so an iframe navigated off-origin would keep the
  // bridge. Subframes get the same origin policy, without the external hand-off.
  const guardFrameNavigation = (
    event: Electron.Event<Electron.WebContentsWillFrameNavigateEventParams>,
  ): void => {
    if (event.isMainFrame || isAllowedTarget(event.url)) return;
    event.preventDefault();
    console.warn(`[nav] blocked subframe navigation to off-origin URL: ${redactUrl(event.url)}`);
  };
  mainWindow.webContents.on('will-frame-navigate', guardFrameNavigation);
  // A child window inherits the parent's webPreferences (preload included), so
  // its navigation must be governed too: validating only the URL it opened with
  // would let it navigate off-origin one hop later, bridge and all.
  mainWindow.webContents.on('did-create-window', (child, { frameName }) => {
    if (frameName === 'pixlstash-lightbox') {
      lightboxWindows.add(child);
      child.on('closed', () => lightboxWindows.delete(child));
    }
    child.webContents.setWindowOpenHandler(openHandler);
    child.webContents.on('will-navigate', guardNavigation);
    child.webContents.on('will-redirect', guardNavigation);
    child.webContents.on('will-frame-navigate', guardFrameNavigation);
  });
  // A backend restart (a new port) or a setup page moves the main window to
  // another origin. A Lightbox window left on the old one has its own channel
  // and storage, so it could neither follow nor attach, and it would sit on a
  // dead backend. It goes, as it does when the main window closes. A reload on
  // the same origin keeps it: the reloaded main window finds it again.
  mainWindow.webContents.on('did-start-navigation', (details) => {
    if (!details.isMainFrame || details.isSameDocument) return;
    if (!changesOrigin(mainWindow?.webContents.getURL() ?? '', details.url)) return;
    for (const win of lightboxWindows) win.close();
  });
}

/** Bring the main window to the front, recreating it if it was destroyed. */
function showWindow(): void {
  if (mainWindow) {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
    return;
  }
  // The window was closed while the app stayed alive in the tray; recreate it
  // and jump straight back to the running backend if we have its URL, otherwise
  // run the normal boot flow. (createMainWindow reassigns the module-level
  // mainWindow, which TS can't see through the null-narrowing above.)
  createMainWindow();
  const win = mainWindow as BrowserWindow | null;
  if (currentUrl) {
    void win?.loadURL(currentUrl);
  } else {
    win?.webContents.once('did-finish-load', () => void boot());
  }
}

/**
 * Create the system-tray icon so the app can keep running - and keep serving the
 * optional remote server - after the window is closed. Returns false when the
 * platform has no usable tray (macOS uses the dock; a GNOME session without
 * AppIndicator support can't show one), in which case the caller keeps the
 * default quit-on-close behavior so the app is never left unreachable.
 */
function createTray(): boolean {
  if (process.platform === 'darwin') return false; // macOS keeps the dock icon
  if (process.platform === 'linux' && !linuxTrayAvailable()) {
    console.warn('[tray] this desktop has no system tray; keeping quit-on-close');
    return false;
  }
  try {
    tray = new Tray(APP_ICON.isEmpty() ? nativeImage.createEmpty() : APP_ICON);
  } catch (e) {
    console.warn('[tray] could not create a tray icon; keeping quit-on-close:', e);
    tray = null;
    return false;
  }
  tray.setToolTip('PixlStash');
  // On Linux the context menu is the primary interaction (left-click may not
  // emit 'click'), so it must always be set; on Windows click also reopens.
  tray.setContextMenu(buildTrayMenu());
  tray.on('click', () => showWindow());
  return true;
}

/** Build the tray context menu, reflecting the current remote-server state. */
function buildTrayMenu(): Menu {
  const serverEnabled = readServerSettings().enabled;
  return Menu.buildFromTemplate([
    { label: 'Show window', click: () => showWindow() },
    { label: 'Settings…', click: () => openSettings() },
    { type: 'separator' },
    {
      label: 'Enable server',
      type: 'checkbox',
      checked: serverEnabled,
      // Off until setup has written the config: turning it on would write one
      // without a library folder, and setup would never be shown again.
      enabled: existsSync(serverConfigPath()),
      // Flipping this restarts the backend so the external listener is bound (or
      // dropped); the window reloads onto the new loopback URL, same as Apply.
      click: () => void toggleServerEnabled(!serverEnabled),
    },
    { type: 'separator' },
    {
      label: 'Quit PixlStash',
      click: () => {
        quitting = true;
        app.quit();
      },
    },
  ]);
}

/** Refresh the tray menu so its checkbox states match the current config. */
function refreshTrayMenu(): void {
  if (tray) tray.setContextMenu(buildTrayMenu());
}

/** Toggle the external (remote) server on/off, preserving the port and SSL. */
async function toggleServerEnabled(enabled: boolean): Promise<void> {
  const current = readServerSettings();
  try {
    await writeServerSettings({ enabled, port: current.port, ssl: current.ssl });
  } catch (e) {
    if (e instanceof StartStoppedError) return; // the app is quitting
    console.warn('[tray] failed to toggle the remote server:', e);
    refreshTrayMenu();
  }
}

/**
 * Reveal the active library in the OS file manager.
 *
 * The running server names it. `image_root` in `server-config.json` is only the
 * library the first run chose, and a library switch does not change it.
 */
async function openLibraryFolder(): Promise<void> {
  let imageRoot: string | null = null;
  if (runningServer) {
    try {
      imageRoot = await activeLibraryFolder(
        (url, init) => net.fetch(url, init),
        runningServer.url,
        session.defaultSession.cookies,
      );
    } catch (e) {
      console.warn(`[library] could not ask ${runningServer.url} for the active library:`, e);
      void dialog.showMessageBox({
        type: 'warning',
        message: 'Could not open the library folder',
        detail: 'The PixlStash server could not be reached.',
      });
      return;
    }
  }
  if (!imageRoot || !existsSync(imageRoot)) {
    void dialog.showMessageBox({
      type: 'info',
      message: 'No library folder yet',
      detail: 'Finish first-run setup to choose your library folder.',
    });
    return;
  }
  void shell.openPath(imageRoot);
}

/** The desktop shell's own preferences file (separate from the backend config). */
function desktopPrefsPath(): string {
  return join(app.getPath('userData'), 'desktop-prefs.json');
}

/** Load shell preferences from disk into memory (defaults kept when absent). */
function loadDesktopPrefs(): void {
  const prefs = existsSync(desktopPrefsPath()) ? readJsonFile(desktopPrefsPath()) : null;
  if (prefs && typeof prefs.hideToTrayOnClose === 'boolean') {
    hideToTrayOnClose = prefs.hideToTrayOnClose;
  }
  if (prefs && typeof prefs.shellCommand === 'boolean') {
    shellCommand = prefs.shellCommand;
  }
}

/** Persist the current shell preferences to disk. */
function saveDesktopPrefs(): void {
  try {
    mkdirSync(dirname(desktopPrefsPath()), { recursive: true });
    writeFileSync(
      desktopPrefsPath(),
      JSON.stringify({ hideToTrayOnClose, shellCommand }, null, 2),
    );
  } catch (e) {
    console.warn('[desktop-prefs] could not persist preferences:', e);
  }
}

/**
 * Where the startup screen's privacy answer waits for the app.
 *
 * The answer belongs to the library owner's record in the database, which does
 * not exist until the backend has started and the app has authenticated. So the
 * startup framework parks it here and the app applies it on its first config
 * load, which is also what stops the in-app dialog asking the same question a
 * second time.
 */
function pendingTelemetryPath(): string {
  return join(app.getPath('userData'), 'pending-telemetry.json');
}

/** Park a startup answer for the app, or clear a stale one when there is none. */
function writePendingTelemetry(patch: Record<string, boolean> | null): void {
  try {
    if (!patch) {
      if (existsSync(pendingTelemetryPath())) rmSync(pendingTelemetryPath());
      return;
    }
    mkdirSync(dirname(pendingTelemetryPath()), { recursive: true });
    writeFileSync(pendingTelemetryPath(), JSON.stringify(patch, null, 2));
  } catch (e) {
    console.warn('[startup] could not park the privacy answer:', e);
  }
}

/**
 * Hand the parked answer to the app exactly once. Read-and-delete rather than
 * read: a patch left behind would re-apply on every launch and quietly undo a
 * later change made in Settings.
 */
function takePendingTelemetry(): Record<string, boolean> | null {
  try {
    if (!existsSync(pendingTelemetryPath())) return null;
    const patch = readJsonFile(pendingTelemetryPath());
    rmSync(pendingTelemetryPath());
    return (patch as Record<string, boolean>) ?? null;
  } catch (e) {
    console.warn('[startup] could not read the parked privacy answer:', e);
    return null;
  }
}

/** Where the folder read setup finished waits for the app to pick it up. */
function pendingMappingPath(): string {
  return join(app.getPath('userData'), 'pending-mapping.json');
}

/**
 * Park a finished folder read for the app.
 *
 * The READ'S RESULT, not its task id. The task lives in the server process's
 * memory, and the backend restarts onto the GPU runtime before the app loads,
 * so a parked id resolved to "Task not found" and left the wizard spinning on
 * work that had already been done. With the result in hand the wizard opens on
 * its questions and asks the server nothing.
 */
function writePendingMapping(
  entry: { path: string; result: Record<string, unknown> } | null,
): void {
  try {
    if (!entry) {
      if (existsSync(pendingMappingPath())) rmSync(pendingMappingPath());
      return;
    }
    mkdirSync(dirname(pendingMappingPath()), { recursive: true });
    writeFileSync(pendingMappingPath(), JSON.stringify(entry, null, 2));
  } catch (e) {
    console.warn('[startup] could not park the folder read:', e);
  }
}

/** Hand the parked read to the app exactly once. */
function takePendingMapping(): { path: string; result: Record<string, unknown> } | null {
  try {
    if (!existsSync(pendingMappingPath())) return null;
    const entry = readJsonFile(pendingMappingPath());
    rmSync(pendingMappingPath());
    return (entry as { path: string; result: Record<string, unknown> }) ?? null;
  } catch (e) {
    console.warn('[startup] could not read the parked folder read:', e);
    return null;
  }
}

/**
 * Whether a shell shim is worth offering here: an unpackaged dev run has no
 * durable launcher to point a shim at. Every packaged install does, Windows
 * included since #1060 - it gets a `.cmd` and a PATH entry of its own rather
 * than the per-user bin directory it does not have.
 */
function shimSupported(): boolean {
  return app.isPackaged;
}

/**
 * What the shim forwards to. Windows cannot use the app's own launcher - it is
 * a GUI-subsystem binary no shell waits for (#1058) - so its shim calls the
 * bundled console-subsystem interpreter against this deployment's hub, exactly
 * as {@link runCli} does.
 */
function shimForwardsTo(): { launcher: string; windowsHub?: string } {
  return process.platform === 'win32'
    ? { launcher: bundledInterpreter(), windowsHub: hubPath() }
    : { launcher: launcherPath() };
}

/**
 * What the MCP shim forwards to: the same split, for the same reason.
 *
 * The MCP server takes no hub - it is an HTTP client of the running backend
 * and finds its port in `server-config.json` - so Windows only needs the
 * interpreter.
 */
function mcpShimForwardsTo(): { launcher: string; windowsPython?: string } {
  return process.platform === 'win32'
    ? { launcher: bundledInterpreter(), windowsPython: bundledInterpreter() }
    : { launcher: launcherPath() };
}

/**
 * The command that reaches this CLI, or undefined when we cannot name one.
 *
 * Only a packaged install has a launcher a shell can run: unpackaged,
 * `process.execPath` is the bare Electron binary, and `'<electron>' cli …` does
 * not start the app (a dev run needs `electron . cli …`). Declaring that would
 * put a command that cannot work in front of the user, so dev runs say nothing
 * and let the backend fall back to its own inference, which already knows what
 * a source checkout should type.
 */
function declaredCliCommand(): string | undefined {
  if (!app.isPackaged) return undefined;
  // Windows without the shim declares nothing on purpose (issue #1058). Naming
  // our own launcher there prints a command no shell waits for: PixlStash.exe is
  // linked for the GUI subsystem, so the prompt comes back before the CLI has
  // written a byte and its output then lands on top of it. The backend runs on
  // the bundled python.exe - a console-subsystem binary at a durable path - and
  // can compose that command from itself, so leaving the variable unset gets a
  // *better* answer than we can give. See `desktop_windows_command` in
  // pixlstash/hub/cli_hint.py. With the shim on PATH (#1060) there is finally
  // something shorter and shell-agnostic to name, so we name it.
  if (process.platform === 'win32') return shimReachable ? 'pixlstash' : undefined;
  return cliCommandHint(shimSupported() && shimInstalled(), launcherPath());
}

/**
 * Rewrite (or remove) the shell shim and tell the backend which command works.
 *
 * Run at every startup and on every toggle, because the shim's target moves
 * whenever the user moves the AppImage. Where no shim is installed the plain
 * `<launcher> cli` form is still a working command, so the hint is never a lie.
 * The backend reads PIXLSTASH_CLI_COMMAND from its inherited environment, so a
 * toggle only reaches the Settings hint after the backend next restarts.
 */
function applyShellCommand(): void {
  if (shimSupported()) {
    const { launcher, windowsHub } = shimForwardsTo();
    const installed = syncShim(shellCommand, launcher, shimPath(), windowsHub);
    // The MCP shim rides the same preference and the same directory. Its own
    // success is deliberately not folded into `shimReachable`, which is about
    // the CLI hint shown in Settings.
    const mcp = mcpShimForwardsTo();
    // Its own config path, not the platform default: the desktop keeps a
    // separate server-config.json, and reading the wrong one gets the wrong
    // port and the wrong scheme.
    const mcpInstalled = syncMcpShim(
      shellCommand,
      mcp.launcher,
      serverConfigPath(),
      mcpShimPath(),
      mcp.windowsPython,
    );
    // Follows the shims rather than the preference, so a refused shim never
    // leaves a directory on PATH that holds nothing. Either of them is reason
    // enough to keep the directory: `shimBlocked` is per file, so a user who
    // already has their own `pixlstash` gets the CLI shim refused while the
    // MCP one is written, and taking only the CLI's answer would strip the
    // PATH entry for a file that had just landed in it.
    const onPath = syncUserPath(installed || mcpInstalled, dirname(shimPath()));
    // Elsewhere the directory is on PATH by convention, so the file is the whole
    // answer; on Windows we put it there ourselves and have to have succeeded.
    shimReachable = installed && (process.platform !== 'win32' || onPath);
  } else {
    shimReachable = false;
  }
  const declared = declaredCliCommand();
  // Deleted rather than left stale, so a dev run can never inherit a hint from
  // whatever set the variable before us.
  if (declared) process.env.PIXLSTASH_CLI_COMMAND = declared;
  else delete process.env.PIXLSTASH_CLI_COMMAND;
}

/** The desktop's hub database, which sits beside its own server config. */
function hubPath(): string {
  return join(dirname(serverConfigPath()), 'hub.db');
}

/** Bring the window forward and ask the renderer to open the Settings dialog. */
function openSettings(): void {
  showWindow();
  const wc = mainWindow?.webContents;
  if (!wc) return;
  // If the window was just recreated it is still loading; wait for the renderer
  // (which registers the listener) before sending, otherwise fire immediately.
  if (wc.isLoading()) {
    wc.once('did-finish-load', () => wc.send('app:open-settings'));
  } else {
    wc.send('app:open-settings');
  }
}

/** Reveal the current backend log (handy when attaching it to a bug report). */
function showServerLogs(): void {
  const log = serverLogPath();
  if (existsSync(log)) shell.showItemInFolder(log);
  else void shell.openPath(dirname(log));
}

/** Port offered for the external listener when the config has none yet. */
const DEFAULT_EXTERNAL_PORT = 9537;

/**
 * What `host` goes back to when remote access is turned off. This is the value
 * `Server.init_server_config` writes into a server config that has no `host`
 * (`pixlstash/server.py`), so the file ends up saying what a never-enabled one
 * would have said rather than carrying a desktop-only invention.
 */
const LOOPBACK_HOST = 'localhost';

/** This machine's non-loopback IPv4 addresses, for showing reachable URLs. */
function lanAddresses(): string[] {
  const out: string[] = [];
  for (const addrs of Object.values(networkInterfaces())) {
    for (const addr of addrs ?? []) {
      if (addr.family === 'IPv4' && !addr.internal) out.push(addr.address);
    }
  }
  return out;
}

/**
 * Read the backend's external-listener settings (defaults when absent).
 *
 * `portError` is the OS error code when the running backend could not open the
 * port and serves the window only. No URL reaches it then, so `urls` is empty.
 */
function readServerSettings(): ServerSettings & { urls: string[]; portError: string | null } {
  const configPath = serverConfigPath();
  const cfg = existsSync(configPath) ? readJsonFile(configPath) : null;
  const enabled = Boolean(cfg?.external_server_enabled);
  const port =
    typeof cfg?.port === 'number' && cfg.port > 0 ? (cfg.port as number) : DEFAULT_EXTERNAL_PORT;
  const ssl = Boolean(cfg?.require_ssl);
  const scheme = ssl ? 'https' : 'http';
  const portError = (enabled && serverProcess?.remoteAccessError) || null;
  const urls =
    enabled && !portError ? lanAddresses().map((ip) => `${scheme}://${ip}:${port}`) : [];
  return { enabled, port, ssl, urls, portError };
}

/** Result of probing whether the external listener could bind a given port. */
interface PortCheck {
  available: boolean;
  /** OS error code when unavailable (EADDRINUSE, EACCES, EINVAL, …). */
  code?: string;
}

/**
 * Probe whether `port` can be bound for the external listener. Tries a throwaway
 * bind on 0.0.0.0 (the host the external server uses) and immediately closes it.
 * `available: false` with `code` is returned when the OS refuses the bind - the
 * port is taken (EADDRINUSE) or privileged (EACCES). Used by Settings to warn
 * before the user enables the server on a port that won't come up. Note: if our
 * own external listener is already running on `port`, this reports EADDRINUSE -
 * the caller is responsible for ignoring that self-conflict.
 */
function checkPortAvailable(port: number): Promise<PortCheck> {
  return new Promise((resolvePort) => {
    if (!Number.isInteger(port) || port < 1 || port > 65535) {
      resolvePort({ available: false, code: 'EINVAL' });
      return;
    }
    const tester = createServer();
    tester.once('error', (err: NodeJS.ErrnoException) => {
      tester.close();
      resolvePort({ available: false, code: err.code || 'EUNKNOWN' });
    });
    tester.once('listening', () => {
      tester.close(() => resolvePort({ available: true }));
    });
    tester.listen(port, '0.0.0.0');
  });
}

/**
 * Persist the external-listener settings into the desktop's own server-config
 * and relaunch the backend so the change takes effect. The loopback the window
 * uses is unaffected - run() always serves it on a fresh ephemeral HTTP port -
 * so the window simply reloads onto the new loopback URL, exactly like switching
 * the compute runtime.
 */
async function writeServerSettings(settings: ServerSettings): Promise<void> {
  const configPath = serverConfigPath();
  const cfg = (existsSync(configPath) ? readJsonFile(configPath) : null) ?? {};
  cfg.external_server_enabled = settings.enabled;
  if (Number.isInteger(settings.port) && settings.port > 0 && settings.port <= 65535) {
    cfg.port = settings.port;
  }
  cfg.require_ssl = settings.ssl;
  // Bind all interfaces when remote access is on so other devices can reach it,
  // and put `host` back to the loopback default when it is off. The desktop
  // backend ignores `host` unless `external_server_enabled` is set, so leaving a
  // stale `0.0.0.0` behind was invisible here - but the standalone server binds
  // `config["host"]` directly, and the two read the same file, so turning remote
  // access off had to stop meaning "still listening on every interface if you
  // ever start it the other way". LOOPBACK_HOST is the value server.py writes
  // into a fresh server config, not a new one invented here.
  cfg.host = settings.enabled ? '0.0.0.0' : LOOPBACK_HOST;
  mkdirSync(dirname(configPath), { recursive: true });
  writeServerConfigAtomically(JSON.stringify(cfg, null, 2));
  // Keep the tray's "Enable server" checkbox in sync with the new config.
  refreshTrayMenu();
  await relaunch();
}

function buildMenu(): void {
  // The web app's own toolbar + Settings dialog are the entire UI, so there's no
  // in-window menu bar - it was just chrome (compute backends, library folder
  // and logs now live in the desktop section of the web app's Settings dialog).
  // macOS still needs a menu for Cmd+Q, clipboard shortcuts and About, and it
  // lives in the global bar (no window-space cost), so keep a standard minimal
  // one there; on Windows/Linux drop the menu entirely. Dev runs keep the
  // reload/DevTools accelerators via a hidden role-only menu item.
  if (process.platform === 'darwin') {
    Menu.setApplicationMenu(
      Menu.buildFromTemplate([{ role: 'appMenu' }, { role: 'editMenu' }, { role: 'windowMenu' }]),
    );
    app.setAboutPanelOptions({
      applicationName: 'PixlStash',
      applicationVersion: app.getVersion(),
      website: 'https://pixlstash.dev',
    });
  } else {
    Menu.setApplicationMenu(null);
  }
}

/** Resolve the PYTHONPATH overlay for an accelerator, or null for the bundled env. */
function overlayFor(accel: Accel | null): string | null {
  return accel && accel !== bundledAccel() ? overlayDir(accel) : null;
}

/**
 * Change where GPU overlays are stored, moving any already-installed overlay to
 * the new location so the multi-GB torch download isn't re-fetched (the `--target`
 * install has no hard-coded base path, so it survives the move). When an overlay
 * is *active* the live Python process holds its files open, so we stop the backend
 * before moving and relaunch it on the new path afterwards; an inactive overlay
 * (or none) needs no restart. The chosen location is persisted, except when it
 * equals the per-platform default - then we clear the override so it keeps
 * tracking the install dir across updates.
 */
async function changeBackendsLocation(rawDir: string): Promise<void> {
  const newDir = (rawDir || '').trim();
  if (!newDir) throw new Error('Please choose a folder.');
  // A whole turn: a server started during the move would open files it moves.
  await serverLane.run(() => moveBackends(newDir));
}

async function moveBackends(newDir: string): Promise<void> {
  const oldRoot = backendsRoot();
  const targetRoot = resolve(newDir);
  if (targetRoot === resolve(oldRoot)) return; // unchanged
  requireSafeBackendsRoot(targetRoot, oldRoot, defaultBackendsRoot(), await manager.listInstalled());

  const active = await activeOverlayAccel();
  if (active) {
    // Await teardown: the live backend holds the overlay files open, so the move
    // below would fail until its process tree is actually gone.
    await serverProcess?.stop();
    serverProcess = null;
  }
  let moveError: unknown;
  try {
    for (const accel of await manager.listInstalled()) {
      await moveDir(join(oldRoot, accel), join(targetRoot, accel));
    }
    setBackendsRoot(normalizeBackendsRoot(targetRoot, defaultBackendsRoot()));
  } catch (e) {
    moveError = e;
  }
  // Whether the move succeeded or threw, relaunch the backend if we stopped it.
  // On success it comes up on the new path; on failure backendsRoot() is still
  // the old root (setBackendsRoot wasn't reached), so it uses the original
  // overlay - the user gets the error without losing a running app. A relaunch
  // failure must not mask the original move error, so only surface it when the
  // move itself succeeded.
  if (active) {
    try {
      // Fallback-wrapped: if the (moved) overlay fails to start, the user still
      // gets a running CPU app + the dialog instead of a dead backend.
      await startWithOverlayFallback(active);
    } catch (relaunchErr) {
      if (!moveError) throw relaunchErr;
    }
  }
  if (moveError) throw moveError;
}

/** The pixlstash inference device for an accelerator (GPU overlays → cuda). */
function deviceFor(accel: Accel | null): string | undefined {
  if (isDevBackend()) return undefined; // dev uses the developer's own env/config
  const a = accel ?? bundledAccel();
  if (a === 'cu132' || a === 'cu128' || a === 'rocm') return 'cuda';
  if (a === 'metal') return 'auto';
  return 'cpu';
}

/**
 * Spawn the backend (bundled env + optional GPU overlay), inject the loopback
 * session, load the UI.
 *
 * `navigate: false` starts the server and leaves the window where it is. That
 * is what lets first-run setup read the library on the backend it just started
 * - on the GPU runtime, once one is installed - and hand the window over only
 * when the read is done, with `navigateToRunningServer`.
 */
async function startAndLoad(
  accel: Accel | null,
  recovery: StartupRecovery = {},
  navigate = true,
): Promise<void> {
  sendPhase({ phase: 'starting' });
  // Await teardown so the previous backend has released its port/files before
  // the new one binds (a restart must not race the old process).
  await serverProcess?.stop();
  if (serverLane.replaced) throw new StartStoppedError();
  serverProcess = new ServerProcess(
    (code) => {
      if (!quitting) {
        dialog.showErrorBox(
          'PixlStash backend stopped',
          `The PixlStash server exited unexpectedly (code ${code}). Check the log for details.`,
        );
      }
    },
    (upgrading) => sendPhase({ phase: upgrading ? 'upgrading' : 'starting' }),
  );
  try {
    await openServer(serverProcess, accel, recovery, navigate);
  } catch (error) {
    // Stopping the server also breaks the page load of a start that was nearly
    // done. Whatever broke, a replaced start did not fail.
    if (!serverLane.replaced || error instanceof StartStoppedError) throw error;
    console.warn(`[launch] a start ended by a newer one or by a quit: ${(error as Error).message}`);
    throw new StartStoppedError();
  }
}

/** Start `server` and open the window on it. */
async function openServer(
  server: ServerProcess,
  accel: Accel | null,
  recovery: StartupRecovery,
  navigate: boolean,
): Promise<void> {
  const running = await server.start(overlayFor(accel), deviceFor(accel), recovery);
  // Setup reads the library folder through this server after the launch
  // returns, so where it is and how to authenticate to it outlive this
  // function.
  runningServer = { url: running.url, sessionToken: running.sessionToken };

  // Inject the pre-authenticated loopback session cookie so the window opens
  // straight into the library with no login prompt (backend seeds the matching
  // session from PIXLSTASH_DESKTOP_SESSION).
  await session.defaultSession.cookies.set({
    url: running.url,
    name: 'session_id',
    value: running.sessionToken,
    httpOnly: true,
    sameSite: 'lax',
  });

  currentUrl = running.url;
  if (!navigate) return;
  await navigateToRunningServer();
}

/**
 * Hand the window over to the running backend: the last act of a launch, and
 * the last act of first-run setup.
 *
 * Setup needs it separately from {@link startAndLoad} because it starts the
 * backend without navigating (`navigate: false`) and then reads the library
 * folder on it. The mapping that read parks is collected by the app as it
 * loads, so the window may only be handed over once the read has finished.
 */
async function navigateToRunningServer(): Promise<void> {
  if (!runningServer) return;
  // Setup is over once the window goes to the app, so the tray item comes on.
  refreshTrayMenu();
  sendPhase({ phase: 'ready', url: runningServer.url });
  if (mainWindow) await loadBackendPage(mainWindow, runningServer.url);
}

/** Which accelerator overlay (if any) should we launch with right now? */
async function activeOverlayAccel(): Promise<Accel | null> {
  const active = await manager.getActiveAccel();
  if (active && (await manager.isInstalled(active))) return active;
  if (active) await manager.setActiveAccel(null); // stale (overlay removed/app moved)
  return null;
}

/**
 * Launch (or relaunch) the backend with `accel`, falling back to the bundled
 * CPU/Metal env when startup fails while a GPU overlay is active: retry once on
 * CPU, and when that works deactivate the overlay (dir kept on disk for
 * reinstall/inspection) and show the fallback dialog (see
 * {@link launchWithOverlayFallback}). EVERY launch site that can start with a
 * non-null overlay must go through this wrapper - a broken overlay must never
 * leave the app dead, and because a fallback that worked ends with the
 * active-accel state cleared, a state read AFTER the launch can never report a
 * phantom-active GPU over a CPU backend (the accel:use zombie, 2026-07-20).
 * When the CPU start fails too, the launch throws and the overlay stays chosen.
 * With `accel === null` a failure rethrows unchanged (nothing to fall back from).
 *
 * Only call it inside a turn of {@link serverLane}: outside one it can start a
 * second server on the library.
 */
async function startWithOverlayFallback(
  accel: Accel | null,
  recovery: StartupRecovery = {},
  navigate = true,
): Promise<void> {
  // An app update replaces the bundled site-packages wholesale, leaving an
  // overlay's copies of shared dependencies shadowing versions they were never
  // resolved against - which kills the backend on import without anyone having
  // touched the overlay. Re-prune against the current bundle first; it is a
  // no-op once the marker matches this app version, and it never throws.
  //
  // Here rather than in activeOverlayAccel() because this is the chokepoint
  // EVERY overlay launch passes through, including `accel:use` - which is the
  // path a user takes to re-enable an accelerator the fallback just turned off,
  // i.e. precisely the overlay most likely to need repairing.
  if (accel) await manager.repairIfStale(accel, app.getVersion());
  await launchWithOverlayFallback(accel, {
    start: (candidate) => startAndLoad(candidate, recovery, navigate),
    deactivateOverlay: () => manager.setActiveAccel(null),
    notify: (message) => dialog.showErrorBox('GPU acceleration unavailable', message),
    // Permission failures and an unopenable library database are unrelated to
    // an accelerator: retrying on the CPU env fails identically and throws the
    // typed error away. Preserve the active overlay and let the caller offer
    // the dedicated recovery dialog. A start that runs out of time does fall
    // back: a GPU runtime can hang, and a library upgrade never runs out of
    // time (ServerProcess holds the window open while the backend reports one).
    shouldFallback: overlayMayBeAtFault,
  });
}

/** Restart on the active GPU overlay, in place of every start asked for before. */
function relaunch(recovery: StartupRecovery = {}): Promise<void> {
  return serverLane.launch(async () => {
    await startWithOverlayFallback(await activeOverlayAccel(), recovery);
  });
}

/**
 * Start the backend from first-run setup, offering the permission repair the
 * way `boot()` does.
 *
 * Setup starts the backend itself, so without this a library folder the backend
 * refuses (a group-writable one, mode 775) came back to the setup screen as a
 * bare rejection: the repair the app knows how to offer was never offered, and
 * the reason never reached the person choosing the folder. Declining puts the
 * setup screen back rather than quitting - the answer to "I will not use that
 * folder" is to choose another one.
 *
 * **A decline throws, and does not reload the setup page.** The window is still
 * on `setup.html` (the failure happens inside the launch, before anything
 * navigates), so reloading it destroyed the renderer that was awaiting this
 * call: the message below never arrived, and every answer the person had given
 * went with it. Throwing rejects `setup:commit` on the live page, which keeps
 * the install step up, prints the message, and re-enables Back and Try again.
 */
async function startFromSetup(accel: Accel | null, navigate: boolean): Promise<void> {
  const launch = (recovery: StartupRecovery): Promise<void> =>
    serverLane.launch(() => startWithOverlayFallback(accel, recovery, navigate));
  try {
    await launch({});
  } catch (caught) {
    // A folder holding a database we cannot open is a folder choice, so the
    // refusal returns to the picker rather than quitting: "choose another
    // folder" is the answer, and here it is one click away.
    if (isVaultUnusable(caught)) {
      if (!(await offerVaultRecreation(caught, 'Choose Another Folder'))) {
        throw new Error(
          'PixlStash could not open the library database in that folder. Choose another folder, or let PixlStash start a new one there.',
        );
      }
      await launch({ recreateVault: true });
      return;
    }
    if (!isPermissionRepairRequired(caught)) throw caught;
    if (!(await offerPermissionRepair(caught))) {
      throw new Error(
        'PixlStash will not open a library with those permissions. Choose another folder, or allow the repair.',
      );
    }
    // Exactly one user-authorised retry, as boot() does. Python rechecks
    // ownership, type and inode before changing any recorded path.
    await launch({ repairPermissions: true });
  }
}

/**
 * Ask whether the library database that will not open may be set aside.
 *
 * A native box rather than a styled screen: unlike the permission repair this
 * is one file, one sentence of consequence and one decision, and it can appear
 * over the setup window the user is already looking at. The backend does the
 * renaming - and only when the relaunch carries the flag this returning true
 * sets - so a dismissed dialog changes nothing on disk.
 */
async function offerVaultRecreation(
  error: VaultUnusableError,
  declineLabel: string,
): Promise<boolean> {
  const result = await dialog.showMessageBox({
    type: 'warning',
    title: 'PixlStash',
    message: 'PixlStash could not open the library database',
    detail: vaultRecoveryDialogDetail(error.report),
    buttons: ['Start a New Library Database', declineLabel],
    defaultId: 1,
    cancelId: 1,
    noLink: true,
  });
  return result.response === 0;
}

/**
 * The repair report the permissions screen is currently showing. Held in main
 * (rather than passed through a query string) so the renderer can only ever see
 * a report the backend actually produced this launch.
 */
let pendingPermissionRepair: PermissionRepairRequiredError['request'] | null = null;

/**
 * Ask the user to authorise the backend's bounded permission repair.
 *
 * This is a full window rather than a native message box because the decision
 * is the app's whole first impression when it happens: it has to explain a risk
 * the user did not know they had, name every folder it will touch, and still
 * read as PixlStash. A native dialog can only render one blob of detail text,
 * which is how a list of paths and modes turns into a wall the user dismisses.
 *
 * Falls back to the native box when there is no window to host the page (the
 * repair can be discovered before `createWindow`, e.g. a headless relaunch), so
 * the offer is never silently lost.
 */
async function offerPermissionRepair(error: PermissionRepairRequiredError): Promise<boolean> {
  if (!mainWindow) {
    const result = await dialog.showMessageBox({
      type: 'warning',
      title: 'PixlStash',
      message: 'PixlStash needs safer file permissions',
      detail: permissionRepairDialogDetail(error.request),
      buttons: ['Fix it', 'Quit'],
      defaultId: 0,
      cancelId: 1,
      noLink: true,
    });
    return result.response === 0;
  }

  const window = mainWindow;
  pendingPermissionRepair = error.request;
  try {
    await window.loadFile(join(__dirname, 'renderer', 'permissions.html'));
    return await new Promise<boolean>((resolve) => {
      let settled = false;
      const settle = (accepted: boolean) => {
        if (settled) return;
        settled = true;
        ipcMain.removeHandler('permissions:resolve');
        window.off('closed', onClosed);
        resolve(accepted);
      };
      // Closing the window is a refusal, not a hang: without this the boot
      // promise would never settle and the app would sit dead with no UI.
      const onClosed = () => settle(false);
      window.on('closed', onClosed);
      ipcMain.handle('permissions:resolve', (_e, accepted: unknown) => {
        settle(accepted === true);
      });
    });
  } finally {
    pendingPermissionRepair = null;
  }
}

/**
 * The missing-library report the recovery screen is showing, and a note about
 * the attempt that just failed. Held in main, like the permission report, so
 * the page can only ever act on a library the backend actually named.
 */
let pendingLibraryRecovery: { report: LibraryUnavailableReport; notice: string | null } | null =
  null;

/** What the person chose on the recovery screen; each one ends in a relaunch or a quit. */
type LibraryRecoveryChoice =
  | { quit: true }
  | {
      quit: false;
      recovery: StartupRecovery;
      /** The config as it was before "Create" changed `image_root`, to put back if that fails. */
      previousConfig?: string;
    };

/** Replace the server config in one rename; see {@link writePrivateFileAtomically}. */
function writeServerConfigAtomically(text: string): void {
  writePrivateFileAtomically(serverConfigPath(), text);
}

const LIBRARY_RECOVERY_CHANNELS = [
  'libraryRecovery:find',
  'libraryRecovery:switch',
  'libraryRecovery:create',
  'libraryRecovery:retry',
  'libraryRecovery:quit',
] as const;

/** Refuse a recovery action that did not come from the recovery screen itself. */
function requireLibraryRecoveryRenderer(event: Electron.IpcMainInvokeEvent, channel: string): void {
  const sender = event.senderFrame?.url ?? event.sender.getURL();
  if (isBundledRendererPage(sender, RENDERER_DIR, 'library-recovery.html')) return;
  console.warn(`[ipc] refusing ${channel} from ${redactUrl(sender)}: not the recovery screen`);
  throw new Error(`${channel} is only available on the library recovery screen.`);
}

/** Run a `pixlstash-cli libraries` verb with the backend's interpreter and hub. */
function libraryCliRunner(): (
  file: string,
  args: string[],
  options: { timeout: number },
) => Promise<{ stdout: string; stderr: string }> {
  return (file, args, options) => execFileP(file, args, { ...options, env: backendEnv() });
}

/**
 * Show the recovery screen for a library that will not open, and wait for a
 * choice that ends in a relaunch or a quit.
 *
 * The screen does the work for "Find it" and "Open another library" itself,
 * through the CLI, while the backend is stopped - so a wrong folder is answered
 * on the screen ("that is a different library") instead of by another failed
 * start. "Create a new library" only records the folder; the backend registers
 * it on the relaunch, through exactly the code a first run uses, and detaches
 * the old registration only once the new one exists. Nothing here deletes a
 * file, and nothing creates a database where the missing library belongs.
 */
async function askLibraryRecovery(
  report: LibraryUnavailableReport,
  notice: string | null,
): Promise<LibraryRecoveryChoice> {
  const window = mainWindow;
  if (!window) return { quit: true };
  pendingLibraryRecovery = { report, notice };
  let settle: (choice: LibraryRecoveryChoice) => void = () => undefined;
  const choice = new Promise<LibraryRecoveryChoice>((resolveChoice) => {
    let settled = false;
    settle = (value) => {
      if (settled) return;
      settled = true;
      resolveChoice(value);
    };
  });
  // Closing the window is a quit, not a hang: the boot promise has to settle.
  const onClosed = () => settle({ quit: true });
  window.on('closed', onClosed);

  const interpreter = backendInterpreter();
  const run = libraryCliRunner();
  const failed = (error: unknown) => ({ ok: false, message: (error as Error).message });

  ipcMain.handle('libraryRecovery:find', async (event) => {
    requireLibraryRecoveryRenderer(event, 'libraryRecovery:find');
    const result = await dialog.showOpenDialog(window, {
      title: `Where is "${report.library.name}" now?`,
      defaultPath: existsSync(dirname(report.library.path))
        ? dirname(report.library.path)
        : homedir(),
      properties: ['openDirectory'],
    });
    const folder = result.canceled ? null : result.filePaths[0];
    if (!folder) return { ok: false, canceled: true };
    try {
      await relocateLibrary(interpreter, hubPath(), report.library, folder, run);
    } catch (error) {
      return failed(error);
    }
    settle({ quit: false, recovery: {} });
    return { ok: true };
  });

  ipcMain.handle('libraryRecovery:switch', async (event, uuid: unknown) => {
    requireLibraryRecoveryRenderer(event, 'libraryRecovery:switch');
    // Only a library the backend itself offered - it checked that each opens.
    const target = report.alternatives.find((other) => other.uuid === uuid);
    if (!target) return { ok: false, message: 'That library is not one of those offered.' };
    try {
      await activateLibrary(interpreter, hubPath(), target, run);
    } catch (error) {
      return failed(error);
    }
    settle({ quit: false, recovery: {} });
    return { ok: true };
  });

  ipcMain.handle('libraryRecovery:create', async (event) => {
    requireLibraryRecoveryRenderer(event, 'libraryRecovery:create');
    const result = await dialog.showOpenDialog(window, {
      title: 'Choose a folder for the new library',
      defaultPath: defaultLibraryDir(),
      properties: ['openDirectory', 'createDirectory'],
    });
    const folder = result.canceled ? null : result.filePaths[0];
    if (!folder) return { ok: false, canceled: true };
    if (isSameOrInside(folder, report.library.path) || isSameOrInside(report.library.path, folder)) {
      return {
        ok: false,
        message:
          `That folder is, contains or is inside where "${report.library.name}" belongs. A new ` +
          'library there would hide it if the folder comes back, so choose a different folder.',
      };
    }
    let previousConfig: string;
    try {
      // Only `image_root` changes; the port, remote access and every other
      // setting the person chose stay as they were. The active library still
      // wins over this until the relaunch below replaces it, and if the
      // backend refuses the folder the old config is put back.
      previousConfig = readFileSync(serverConfigPath(), 'utf8');
      writeServerConfigAtomically(withImageRoot(previousConfig, folder));
    } catch (error) {
      return failed(error);
    }
    settle({ quit: false, recovery: { replaceLibrary: report.library.uuid }, previousConfig });
    return { ok: true };
  });

  ipcMain.handle('libraryRecovery:retry', (event) => {
    requireLibraryRecoveryRenderer(event, 'libraryRecovery:retry');
    settle({ quit: false, recovery: {} });
    return { ok: true };
  });

  ipcMain.handle('libraryRecovery:quit', (event) => {
    requireLibraryRecoveryRenderer(event, 'libraryRecovery:quit');
    settle({ quit: true });
    return { ok: true };
  });

  try {
    await window.loadFile(join(__dirname, 'renderer', 'library-recovery.html'));
    return await choice;
  } finally {
    for (const channel of LIBRARY_RECOVERY_CHANNELS) ipcMain.removeHandler(channel);
    window.off('closed', onClosed);
    pendingLibraryRecovery = null;
  }
}

/**
 * Keep offering the recovery screen until the library opens or the person quits.
 *
 * A relaunch that fails the same way comes back to the screen with a note -
 * "Try again" with the drive still unplugged is the obvious case - rather than
 * to a process-exit message. Any other failure is returned for the caller to
 * report on the splash screen.
 */
async function recoverUnavailableLibrary(first: LibraryUnavailableError): Promise<unknown> {
  let current = first;
  let notice: string | null = null;
  for (;;) {
    const choice = await askLibraryRecovery(current.report, notice);
    if (choice.quit) {
      app.quit();
      return null;
    }
    // The splash shows the start-up progress while the backend relaunches.
    await mainWindow?.loadFile(join(__dirname, 'renderer', 'index.html'));
    let recovery = choice.recovery;
    let failure: unknown = null;
    try {
      await retryLaunch(recovery);
      return null;
    } catch (retryError) {
      failure = retryError;
    }
    // A folder the person picked that needs the permission repair gets the
    // same offer boot() makes, once, before anything else.
    if (isPermissionRepairRequired(failure) && (await offerPermissionRepair(failure))) {
      recovery = { ...recovery, repairPermissions: true };
      await mainWindow?.loadFile(join(__dirname, 'renderer', 'index.html'));
      try {
        await retryLaunch(recovery);
        return null;
      } catch (retryError) {
        failure = retryError;
      }
    }
    if (choice.previousConfig !== undefined) {
      // "Create" did not take: the config goes back to naming the library it
      // named before, so a later lost hub cannot register the abandoned folder.
      try {
        writeServerConfigAtomically(choice.previousConfig);
      } catch (restoreError) {
        console.error(`[recovery] could not restore the server config: ${String(restoreError)}`);
      }
    }
    if (isLibraryUnavailable(failure)) {
      current = failure;
      notice =
        'PixlStash tried again and still could not open a library. ' +
        (failure.report.reason || '');
    } else if (isPermissionRepairRequired(failure) || isVaultUnusable(failure)) {
      // Both are about the folder just chosen, not the missing library, so the
      // way forward is still one of this screen's other choices.
      notice = isVaultUnusable(failure)
        ? `That folder holds a library database PixlStash cannot open (${failure.report.reason}). ` +
          'Nothing was changed. Choose another folder.'
        : 'That folder needs its permissions repaired before PixlStash will open it. ' +
          'Nothing was changed.';
    } else {
      return failure;
    }
  }
}

/** Launch: dev passthrough, or the bundled env (+ active GPU overlay), straight into the library. */
async function boot(): Promise<void> {
  const thisBoot = ++boots;
  try {
    sendPhase({ phase: 'detect' });
    hardware = await detectHardware(forcedBackend);

    if (isDevBackend()) {
      // Dev skips the bundled runtime and GPU overlays, not first-run setup:
      // with no config there is still a library folder and privacy to ask.
      if (!existsSync(serverConfigPath())) {
        await mainWindow?.loadFile(join(__dirname, 'renderer', 'setup.html'));
        return;
      }
      await serverLane.launch(() => startAndLoad(null));
      return;
    }

    runtime = readRuntimeInfo();
    if (!runtime) {
      throw new Error('Bundled runtime is missing or unreadable (packaging error).');
    }

    if (!existsSync(serverConfigPath())) {
      // First run: collect the library folder + compute choice before starting.
      // The setup window commits the config (via setup:commit) and then boots.
      await mainWindow?.loadFile(join(__dirname, 'renderer', 'setup.html'));
      return;
    }

    // A broken GPU overlay must never prevent launch (e.g. an onnxruntime-gpu of
    // the wrong CUDA generation kills the backend at import time): if startup
    // fails with an overlay active, deactivate it (dir kept for reinstall), tell
    // the user, and retry once on the bundled CPU/Metal env. If that also fails,
    // the error falls through to the fatal phase below as before.
    await relaunch();
  } catch (caught) {
    let error: unknown = caught;
    // A boot whose start was replaced by a newer boot's gets the same failure;
    // only the newer one asks what to do about it.
    if (thisBoot !== boots) return;
    if (isPermissionRepairRequired(error)) {
      if (!(await offerPermissionRepair(error))) {
        app.quit();
        return;
      }
      try {
        // Exactly one user-authorised retry. Python rechecks ownership, type,
        // and inode before changing any recorded path.
        await retryLaunch({ repairPermissions: true });
        return;
      } catch (retryError) {
        error = retryError;
        // The permissions screen is still loaded and has no handler for the
        // fatal phase, so put the splash back before reporting; otherwise a
        // failed repair leaves the offer on screen with nothing happening.
        await mainWindow?.loadFile(join(__dirname, 'renderer', 'index.html'));
      }
    } else if (isVaultUnusable(error)) {
      // Not first-run: there is no folder picker to send them back to, so the
      // choice is starting over or quitting. Either way it is a question, not
      // a traceback on the splash screen.
      if (!(await offerVaultRecreation(error, 'Quit'))) {
        app.quit();
        return;
      }
      try {
        await retryLaunch({ recreateVault: true });
        return;
      } catch (retryError) {
        error = retryError;
      }
    } else if (isLibraryUnavailable(error)) {
      // The active library's folder or database is gone, unreadable, or a
      // different library. Settings could fix that but needs the server this
      // stops, so the recovery screen offers the ways out instead.
      error = await recoverUnavailableLibrary(error);
      if (error === null) return;
    }
    // Quitting ends the start; the splash has no failure to report.
    if (error instanceof StartStoppedError) return;
    sendPhase({ phase: 'error', message: (error as Error).message });
  }
}

/** The one authorised relaunch a recovery dialog buys, dev passthrough included. */
async function retryLaunch(recovery: StartupRecovery): Promise<void> {
  if (isDevBackend()) {
    await serverLane.launch(() => startAndLoad(null, recovery));
    return;
  }
  await relaunch(recovery);
}

function readJsonFile(path: string): Record<string, unknown> | null {
  try {
    return JSON.parse(readFileSync(path, 'utf8')) as Record<string, unknown>;
  } catch {
    return null;
  }
}

/** The discrete-GPU overlay (if any) we'd offer to install on this machine. */
function gpuUpgrade(): Accel | undefined {
  // A dev run uses the developer's own env, which overlays never apply to.
  if (isDevBackend()) return undefined;
  return hardware ? gpuUpgrades(hardware, bundledAccel())[0] : undefined;
}

/**
 * Install, switch and remove act on GPU overlays a dev run never launches and
 * the packaged app on this machine does: switching would change its saved
 * choice and removing would delete its download.
 */
function refuseAccelChangeInDev(): void {
  if (isDevBackend()) {
    throw new Error(
      'This is a development run: it uses the Python environment it was started from, and GPU add-ons belong to the installed app.',
    );
  }
}

/** The interpreter the backend runs on: the bundled one, or the dev checkout's. */
function backendInterpreter(): string {
  return isDevBackend() ? devInterpreter() : bundledInterpreter();
}

/** Environment for running `pixlstash` on {@link backendInterpreter}. */
function backendEnv(): NodeJS.ProcessEnv {
  if (!isDevBackend()) return process.env;
  return { ...process.env, PYTHONPATH: devPythonPath(devRepoRoot(), process.env.PYTHONPATH) };
}

/** Describe the bundled accelerator + each installable/installed GPU overlay. */
async function acceleratorState() {
  // Dev runs on the checkout's interpreter and never on an overlay, so there is
  // nothing to install or switch here - and the overlays on disk belong to the
  // packaged app that shares this userData.
  if (isDevBackend()) {
    return { dev: true, bundled: { accel: null, label: 'Development environment', active: true }, items: [] };
  }
  const active = await manager.getActiveAccel();
  const upgrades = hardware ? gpuUpgrades(hardware, bundledAccel()) : [];
  const installed = await manager.listInstalled();
  const candidates = new Set<Accel>([...upgrades, ...installed]);
  const items = [];
  for (const accel of OVERLAY_ACCELS) {
    if (!candidates.has(accel)) continue;
    items.push({
      accel,
      label: ACCEL_LABELS[accel],
      installed: installed.includes(accel),
      active: active === accel,
      recommended: upgrades[0] === accel,
    });
  }
  return {
    bundled: { accel: bundledAccel(), label: ACCEL_LABELS[bundledAccel()], active: active === null },
    items,
  };
}

/**
 * The user's Downloads folder, created if missing, or null if the OS has no such
 * path (or we can't create it). Both save paths start here: plain Save writes into
 * it without asking, Save As opens its dialog there.
 */
function downloadsDir(): string | null {
  try {
    const dir = app.getPath('downloads');
    mkdirSync(dir, { recursive: true });
    return dir;
  } catch (e) {
    console.warn(`[download] no usable Downloads folder: ${(e as Error).message}`);
    return null;
  }
}

/**
 * Give every renderer-initiated download an automatic destination.
 *
 * Electron's default for a download with no save path is a native Save dialog,
 * which made plain Save indistinguishable from Save As. Worse, the renderer's
 * "Download started" notice fired while the dialog was still waiting, so the notice
 * lied until the user confirmed. Saving straight into Downloads (browser-style,
 * with " (n)" applied on collision) is what the notice already promises. Save As
 * keeps its own dialog via media:beginSaveAs.
 */
/** What the app window actually uses: clipboard copy and fullscreen. */
const GRANTED_PERMISSIONS = new Set<string>(['clipboard-sanitized-write', 'fullscreen']);

/**
 * Deny every web permission except GRANTED_PERMISSIONS, and those only to the
 * backend origin. Without a handler Electron grants every request, so any
 * frame could get the camera, microphone, geolocation or notifications.
 * An external-protocol link (mailto:) arrives as the openExternal permission
 * and goes through the same scheme allowlist as every other outbound open.
 */
function registerPermissionPolicy(): void {
  const fromApp = (url: string | undefined): boolean =>
    Boolean(url) && isBackendOrigin(url as string, currentUrl);
  session.defaultSession.setPermissionRequestHandler((_wc, permission, callback, details) => {
    if (permission === 'openExternal') {
      const external = (details as Electron.OpenExternalPermissionRequest).externalURL;
      if (external && fromApp(details.requestingUrl)) openExternalSafely(external);
      callback(false);
      return;
    }
    const granted = GRANTED_PERMISSIONS.has(permission) && fromApp(details.requestingUrl);
    if (!granted) {
      console.warn(
        `[permissions] denied ${permission} for ${redactUrl(details.requestingUrl ?? '')}`,
      );
    }
    callback(granted);
  });
  session.defaultSession.setPermissionCheckHandler(
    (_wc, permission, requestingOrigin) =>
      GRANTED_PERMISSIONS.has(permission) && fromApp(requestingOrigin),
  );
}

function registerDownloadHandling(): void {
  session.defaultSession.on('will-download', (_event, item) => {
    const dir = downloadsDir();
    // Without a directory we leave the item untouched: Electron then shows its
    // dialog, which is the old behavior but still lets the user keep the file.
    if (!dir) return;
    const filename = safeMediaFilename(item.getFilename());
    const savePath = uniqueDownloadPath(dir, filename);
    item.setSavePath(savePath);
    item.once('done', (_e, state) => {
      if (state !== 'completed') {
        console.warn(`[download] ${state} while saving ${savePath}`);
      }
    });
  });
}

/**
 * Refuse a `setup:*` call that did not come from the first-run wizard page.
 *
 * SECURITY: the wizard and the library app are the same window behind the same
 * preload (`mainWindow.loadFile(setup.html)` then `loadURL(<backend>)`), so
 * every `setup:*` handler stayed reachable from library-served JavaScript once
 * setup had finished. `setup:commit` alone rewrites the server config through
 * `writeConfig` - which omits `external_server_enabled` and `port` and sets
 * `require_ssl: false` - repoints the library, and restarts the backend
 * (#1177 item 62). Binding to a `webContents` cannot separate them; the
 * document loaded in the sending frame can.
 *
 * `startup:*` is the running app's own family (`useAppConfig.js`,
 * `SideBar.vue`), so gating it HERE would break the upgrade privacy question
 * and the folder-mapping handoff. `startup:askQuestion` is gated on the app
 * window instead (requireAppRenderer, #1206 item 4) because it replaces the
 * document with the wizard; `takePendingTelemetry` and `takePendingMapping`
 * only hand back an answer this process parked for the page that is about to
 * ask, and stay open.
 */
function requireSetupRenderer(event: Electron.IpcMainInvokeEvent, channel: string): void {
  // The frame, not the webContents: a frame the library page created has its
  // own URL, while `getURL()` would report the top document's. Fall back only
  // when the frame is already gone (it is detached mid-call).
  const sender = event.senderFrame?.url ?? event.sender.getURL();
  if (isBundledRendererPage(sender, RENDERER_DIR, 'setup.html')) return;
  console.warn(`[ipc] refusing ${channel} from ${redactUrl(sender)}: not the setup screen`);
  throw new Error(`${channel} is only available during first-run setup.`);
}

/**
 * Refuse a channel that belongs to the running app, not to a bundled page.
 *
 * SECURITY: `server:setSettings` is the one that matters - it writes
 * `external_server_enabled`, `host: '0.0.0.0'` and `require_ssl` and restarts
 * the backend, i.e. it decides whether this machine listens on the network
 * (#1201 F4). Item 57 validated the *shape* of that payload and left the
 * *capability* ungated, so `{enabled: true, ssl: false}` from any renderer page
 * still turned the listener on. The siblings are gated with it:
 * `server:checkPort` briefly binds a caller-named port on all interfaces, and
 * `server:getSettings` returns this machine's LAN addresses.
 *
 * See isBackendOrigin for what this deliberately does NOT stop.
 */
function requireAppRenderer(event: Electron.IpcMainInvokeEvent, channel: string): void {
  const sender = event.senderFrame?.url ?? event.sender.getURL();
  if (isBackendOrigin(sender, currentUrl)) return;
  console.warn(`[ipc] refusing ${channel} from ${redactUrl(sender)}: not the app window`);
  throw new Error(`${channel} is only available from the PixlStash app window.`);
}

function registerIpc(): void {
  ipcMain.handle('app:bootstrap', async () => ({
    version: app.getVersion(),
    hardware,
    runtime,
    bundledAccel: bundledAccel(),
    activeAccel: await manager.getActiveAccel(),
  }));

  // ---- Startup permission recovery ----

  // Read-only: the screen renders the report; `permissions:resolve` is
  // registered only while that screen is actually waiting for an answer.
  ipcMain.handle('permissions:request', () => pendingPermissionRepair);

  // Read-only, likewise: the recovery screen renders the report; its actions
  // are registered only while askLibraryRecovery is waiting for one.
  ipcMain.handle('libraryRecovery:request', () => pendingLibraryRecovery);

  // ---- The startup framework ----
  //
  // One screen, a list of steps, and main decides the list. First run asks all
  // of them; a launch that owes the user only the new privacy question asks
  // only that. Anything else that has to be settled before the app loads gets
  // a step id here rather than a dialog over a half-loaded library.

  ipcMain.handle('setup:probe', async (event) => {
    requireSetupRenderer(event, 'setup:probe');
    // A question the running app asked us to put in front of it: exactly that
    // question, no library or compute step, and no config is rewritten when it
    // is answered.
    if (requestedStartupSteps.length) {
      return {
        steps: [...requestedStartupSteps, 'install'],
        privacyVariant: 'upgrade',
        defaults: {},
        gpu: { available: false },
      };
    }
    const stdPath = await standaloneConfigPath(backendInterpreter());
    const imported = stdPath ? readJsonFile(stdPath) : null;
    const importedImageRoot =
      typeof imported?.image_root === 'string' ? (imported.image_root as string) : null;
    const resolvedImportedRoot = importedImageRoot ? resolve(importedImageRoot) : null;
    // Offered as well: it comes back as `legacyIdentitySource` and the wizard's
    // "pictures I already have" card prefills the folder field from it.
    detectedLegacyIdentitySource = offerPath(
      resolvedImportedRoot && existsSync(join(resolvedImportedRoot, 'vault.db'))
        ? resolvedImportedRoot
        : null,
      'library',
    );
    const gpu = gpuUpgrade();
    const steps = ['library'];
    // The compute question only exists on a machine that has something to
    // choose between; the rail must not show a step that never comes.
    if (gpu) steps.push('compute');
    steps.push('privacy');
    steps.push('install');
    return {
      steps,
      privacyVariant: 'fresh',
      importedFrom: imported ? stdPath : null,
      legacyIdentitySource: detectedLegacyIdentitySource,
      defaults: {
        // Two different answers need two different defaults. "Start empty" may
        // name a folder that does not exist yet - that is the point of it. The
        // "pictures I already have" answer must not: prefilling a path with
        // nothing at it invites someone to accept it and open an empty
        // library, so it is offered only when something is actually there.
        // offerPath on each: the wizard's fields are readonly and prefilled from
        // here, so setup:commit has to accept a default back - see
        // requireOfferedPath.
        existingRoot: offerPath(
          importedImageRoot && existsSync(importedImageRoot) ? importedImageRoot : null,
          'library',
        ),
        newRoot: offerPath(defaultLibraryDir(), 'library'),
        useGpu: Boolean(gpu),
        // Where the GPU runtime would install (only relevant when a GPU is
        // offered). On Windows this is inside the chosen install folder.
        installLocation: offerPath(backendsRoot(), 'backends'),
      },
      gpu: gpu
        ? { available: true, accel: gpu, label: ACCEL_LABELS[gpu], name: hardware?.gpuName ?? null }
        : { available: false },
    };
  });

  // What is in the folder someone picked, for the verdict under the field: a
  // library PixlStash made before, a folder of pictures, or nothing yet.
  //
  // What this channel promises: it never writes, it never follows a symlink out
  // of the tree, it stops at InspectFolder's caps (20k files / 2.5 s) rather
  // than crawling a disk, and it only answers the bundled setup page
  // (requireSetupRenderer).
  //
  // What it does NOT promise, deliberately: the path is not restricted. Unlike
  // `setup:commit`, which takes only a path PixlStash offered
  // (requireOfferedPath), this one inspects whatever it is handed and reports
  // whether it exists, a picture count and byte total, the drive's free space,
  // and - when a `vault.db` is there - counts read from it with the bundled
  // Python's sqlite3 in read-only mode. That is an existence-and-contents oracle
  // over the whole filesystem, and it is fine here: the only caller is the
  // wizard page, whose paths come from our own defaults or from the folder
  // dialog the person at the keyboard drove. There is no remote content and no
  // third party to feed it a path, and refusing arbitrary paths would only risk
  // breaking first-run setup. Revisit if this channel is ever opened to a page
  // that renders content PixlStash did not author.
  ipcMain.handle('setup:inspect', async (event, path?: string) => {
    requireSetupRenderer(event, 'setup:inspect');
    return inspectFolder(path || '', backendInterpreter());
  });

  ipcMain.handle('setup:pickFolder', async (event, current?: string) => {
    requireSetupRenderer(event, 'setup:pickFolder');
    const res = await dialog.showOpenDialog({
      title: 'Choose your PixlStash library folder',
      defaultPath: current || defaultLibraryDir(),
      properties: ['openDirectory', 'createDirectory'],
    });
    // The dialog is the provenance setup:commit checks for; recording the
    // result here is what makes the choice acceptable there.
    return res.canceled || !res.filePaths[0] ? null : offerPath(res.filePaths[0], 'library');
  });

  ipcMain.handle(
    'setup:commit',
    async (
      event,
      // `unknown` for the two path fields: their TypeScript types are erased at
      // run time and both become destinations - `imageRoot` is written into the
      // server config as the library, `installLocation` becomes backendsRoot()
      // and a 2.5 GB download lands under it.
      choices: {
        imageRoot: unknown;
        useGpu: boolean;
        installLocation?: unknown;
        importLegacyIdentity?: boolean;
        telemetry?: Record<string, boolean> | null;
      },
    ) => {
      requireSetupRenderer(event, 'setup:commit');
      // Answering a question the app asked for changes nothing about the
      // install: park the answer and hand the window back. No path is read on
      // this branch, so the paths are validated below it rather than above.
      if (requestedStartupSteps.length) {
        writePendingTelemetry(choices?.telemetry ?? null);
        requestedStartupSteps = [];
        if (currentUrl) await mainWindow?.loadURL(currentUrl);
        return;
      }

      const validatedChoices = {
        ...choices,
        imageRoot: requireOfferedPath(choices?.imageRoot, 'library', 'Library folder'),
        installLocation: choices?.installLocation
          ? requireOfferedPath(choices.installLocation, 'backends', 'GPU install location')
          : undefined,
      };

      if (!runtime && !isDevBackend()) throw new Error('No bundled runtime available');

      const configDir = dirname(serverConfigPath());
      // New credential directories are private even under umask 0002. Existing
      // ones are left to the explicit recovery dialog, never silently changed.
      mkdirPrivateIfMissing(configDir);

      // The order of everything below is `runFirstRunSetup`; this is the wiring
      // that gives it the real collaborators.
      await runFirstRunSetup(validatedChoices, {
        gpu: gpuUpgrade() ?? null,
        legacyIdentitySource: detectedLegacyIdentitySource,
        resolvePath: (path) => resolve(path),
        setBackendsRoot: (location) => {
          // Setup moves no pack, but the install that follows empties `<location>/<pack>`.
          requireSafeBackendsRoot(location, backendsRoot(), defaultBackendsRoot(), []);
          setBackendsRoot(normalizeBackendsRoot(location, defaultBackendsRoot()));
        },
        prepareLegacyIdentity: (source) =>
          prepareLegacyIdentity(backendInterpreter(), hubPath(), source, (file, args, options) =>
            // pixlstash is not installed into the dev env; import it from the checkout.
            execFileP(file, args, { ...options, env: backendEnv() }),
          ),
        recordInstallIdentity: () =>
          execFileP(backendInterpreter(), [SAFE_PATH, '-m', 'pixlstash.telemetry', serverConfigPath()], {
            env: backendEnv(),
            timeout: 30_000,
          }),
        // Loopback HTTP; the active runtime drives the device (default_device
        // left as auto).
        writeConfig: (imageRoot) =>
          writeServerConfigAtomically(
            JSON.stringify(
              {
                host: '127.0.0.1',
                require_ssl: false,
                image_root: imageRoot,
                default_device: 'auto',
              },
              null,
              2,
            ),
          ),
        clearConfig: () => rmSync(serverConfigPath(), { force: true }),
        parkTelemetry: writePendingTelemetry,
        parkMapping: writePendingMapping,
        ...overlayStateFor<Accel>(isDevBackend(), {
          setActiveAccel: (accel) => manager.setActiveAccel(accel),
          activeOverlayAccel,
        }),
        startBackend: startFromSetup,
        installOverlay: (accel) =>
          manager.installOverlay(
            accel,
            runtime as RuntimeInfo,
            (p) => mainWindow?.webContents.send('install:progress', p),
            app.getVersion(),
          ),
        readFolder: async (imageRoot) =>
          runningServer
            ? readLibraryFolder(
                (url, init) => net.fetch(url, init),
                runningServer.url,
                runningServer.sessionToken,
                imageRoot,
                (progress) => sendPhase({ phase: 'reading', ...progress }),
              )
            : null,
        announceReading: () => sendPhase({ phase: 'reading' }),
        navigateToApp: () => navigateToRunningServer(),
      });
    },
  );

  ipcMain.handle('startup:takePendingTelemetry', () => takePendingTelemetry());

  ipcMain.handle('startup:takePendingMapping', () => takePendingMapping());

  // The app asking for a question it cannot answer itself. It hands the window
  // back to the startup framework rather than opening a dialog over a library
  // that is already on screen; `setup:commit` brings the window back.
  //
  // Gated on the app window (#1206 item 4). It writes no config and repoints no
  // library, but it replaces the document with the full-screen wizard, so any
  // page that could reach it could throw the owner out of the library and lose
  // whatever was unsaved. `useAppConfig.js` - which runs in the backend-served
  // app - is the only caller, and `requireAppRenderer` is exactly that audience.
  ipcMain.handle('startup:askQuestion', async (event, step?: string) => {
    requireAppRenderer(event, 'startup:askQuestion');
    if (step !== 'privacy') {
      console.warn(`[startup] refusing an unknown startup step: ${step}`);
      return false;
    }
    requestedStartupSteps = [step];
    await mainWindow?.loadFile(join(__dirname, 'renderer', 'setup.html'));
    return true;
  });

  ipcMain.handle('desktop:openLibraryFolder', (event) => {
    requireAppRenderer(event, 'desktop:openLibraryFolder');
    return openLibraryFolder();
  });
  ipcMain.handle('desktop:showLogs', (event) => {
    requireAppRenderer(event, 'desktop:showLogs');
    return showServerLogs();
  });
  // Search by colour's eyedropper (#2151): one pixel of the asking window, in
  // its own CSS pixels. capturePage returns BGRA at the display's scale, so a
  // 1x1 rectangle comes back as scale x scale and its first pixel is the one.
  ipcMain.handle('desktop:samplePixel', async (event, point: { x?: unknown; y?: unknown }) => {
    requireAppRenderer(event, 'desktop:samplePixel');
    const x = Number(point?.x);
    const y = Number(point?.y);
    if (!Number.isFinite(x) || !Number.isFinite(y) || x < 0 || y < 0) return null;
    const image = await event.sender.capturePage({
      x: Math.floor(x),
      y: Math.floor(y),
      width: 1,
      height: 1,
    });
    const bgra = image.toBitmap();
    if (bgra.length < 4) return null;
    return `#${[bgra[2], bgra[1], bgra[0]].map((v) => v.toString(16).padStart(2, '0')).join('')}`;
  });
  // The Workflow tab's and the Run popup's Open in ComfyUI. Its own channel
  // because ComfyUI is plain http:, which openExternalSafely refuses for every
  // other link; the app window only, and only a URL comfyuiOpenTarget accepts.
  // One a second: a person clicks once, and a loop from a hostile page should
  // not be able to fill the OS browser with tabs.
  let lastComfyuiOpen = 0;
  ipcMain.handle('desktop:openComfyui', async (event, target: unknown) => {
    requireAppRenderer(event, 'desktop:openComfyui');
    const now = Date.now();
    if (now - lastComfyuiOpen < 1000) return false;
    lastComfyuiOpen = now;
    const url = comfyuiOpenTarget(target);
    if (!url) {
      console.warn('[external] refusing desktop:openComfyui for a URL that is not a ComfyUI workflow link');
      return false;
    }
    await shell.openExternal(url);
    return true;
  });

  // The renderer fetches through its authenticated Axios/session path (also
  // preserving read-only share tokens), then hands opaque bytes to these two
  // narrowly-scoped native capabilities. It never supplies a filesystem path.
  ipcMain.handle('media:beginSaveAs', async (event, requestedName: unknown) => {
    // completeSaveAs writes the caller's bytes to the chosen path; only the app
    // may start that. The saveId then binds complete/cancel to this caller.
    requireAppRenderer(event, 'media:beginSaveAs');
    const suggestedName = safeMediaFilename(requestedName);
    const extension = suggestedName.includes('.')
      ? suggestedName.split('.').pop()?.toLowerCase() || ''
      : '';
    const filterExtension = /^[a-z0-9]{1,16}$/.test(extension) ? extension : '';
    // Open in Downloads, where plain Save puts files, instead of letting a bare
    // filename resolve against the process working directory (the home folder).
    const dir = downloadsDir();
    const options: Electron.SaveDialogOptions = {
      title: 'Save as',
      defaultPath: dir ? join(dir, suggestedName) : suggestedName,
      ...(filterExtension
        ? {
            filters: [
              { name: `${filterExtension.toUpperCase()} file`, extensions: [filterExtension] },
            ],
          }
        : {}),
    };
    // The window that asked: Save as… from the detached Lightbox (#3331).
    const owner = BrowserWindow.fromWebContents(event.sender) ?? mainWindow;
    const result = owner
      ? await dialog.showSaveDialog(owner, options)
      : await dialog.showSaveDialog(options);
    if (result.canceled || !result.filePath) return { canceled: true };
    const saveId = randomUUID();
    const timeout = setTimeout(() => pendingMediaSaves.delete(saveId), 10 * 60 * 1000);
    timeout.unref();
    pendingMediaSaves.set(saveId, {
      filePath: result.filePath,
      webContentsId: event.sender.id,
      timeout,
    });
    return { canceled: false, saveId };
  });
  ipcMain.handle(
    'media:completeSaveAs',
    async (event, request: { saveId?: unknown; data?: unknown }) => {
      const saveId = typeof request?.saveId === 'string' ? request.saveId : '';
      const pending = pendingMediaSaves.get(saveId);
      if (!pending || pending.webContentsId !== event.sender.id) {
        throw new Error('That save request is no longer available.');
      }
      pendingMediaSaves.delete(saveId);
      clearTimeout(pending.timeout);
      await writeFile(pending.filePath, ipcBytes(request?.data), { flag: 'w' });
      return { saved: true };
    },
  );
  ipcMain.handle('media:cancelSaveAs', (event, saveId: unknown) => {
    if (typeof saveId !== 'string') return;
    const pending = pendingMediaSaves.get(saveId);
    if (!pending || pending.webContentsId !== event.sender.id) return;
    pendingMediaSaves.delete(saveId);
    clearTimeout(pending.timeout);
  });
  ipcMain.handle('media:copyPng', async (event, data: unknown) => {
    requireAppRenderer(event, 'media:copyPng');
    const image = nativeImage.createFromBuffer(pngClipboardPayload(data));
    if (image.isEmpty()) throw new Error('The PNG image could not be decoded.');
    await clipboard.write([new ClipboardItem({ 'image/png': new Blob([image.toPNG()]) })]);
    return { copied: true };
  });
  // Copy a grid selection as files (#2419): the share copies the backend just
  // staged, checked to be inside shareCopiesRoot() before the OS sees them.
  ipcMain.handle('media:copyFiles', async (event, paths: unknown) => {
    requireAppRenderer(event, 'media:copyFiles');
    const files = await requireShareCopyPaths(paths, shareCopiesRoot());
    if (process.platform === 'win32') {
      const list = join(app.getPath('temp'), `pixlstash-copy-${randomUUID()}.txt`);
      await writeFile(list, files.join('\r\n'), 'utf8');
      try {
        await execFileP(
          'powershell',
          ['-NoProfile', '-NonInteractive', '-Command', WINDOWS_COPY_FILES_SCRIPT],
          { env: { ...process.env, PIXLSTASH_COPY_FILES: list }, windowsHide: true },
        );
      } finally {
        await rm(list, { force: true });
      }
    } else {
      const { format, data } = fileClipboardPayload(
        files,
        process.platform,
        process.env.XDG_CURRENT_DESKTOP,
      );
      // A raw OS format, written verbatim (Electron 45's writeBuffer).
      await clipboard.write([
        new ClipboardItem({
          [`electron application/osclipboard;format="${format}"`]: new Blob([data]),
        }),
      ]);
    }
    return { copied: files.length };
  });
  // Drag a grid selection out as files (#2420): the share copies the backend
  // just staged, under the same check as media:copyFiles. The renderer cancels
  // its own HTML5 drag and asks for this one. Electron's Linux and Windows
  // startDrag run the OS drag to its end before returning, which is how the
  // renderer learns the drag is over; macOS returns at once (shareDrag.js).
  ipcMain.handle(
    'media:startShareDrag',
    async (event, request: { paths?: unknown; icon?: unknown }) => {
      requireAppRenderer(event, 'media:startShareDrag');
      const files = await requireShareCopyPaths(request?.paths, shareCopiesRoot());
      event.sender.startDrag({ file: files[0], files, icon: shareDragIcon(request?.icon) });
      // The resolved paths: a drop back onto the window reports these.
      return { files };
    },
  );

  // Desktop-shell preferences (e.g. hide-to-tray-on-close).
  //
  // shellCommand reports whether the command is *actually there*, not what the
  // preference says, and is null where there is nothing to install (an
  // unpackaged dev run has no durable launcher to point at) so Settings leaves
  // the row out entirely. Enabling can be refused - by a `pixlstash` the user
  // wrote themselves, or an unwritable home - and a switch stuck on over a
  // command that does not exist would be worse than one that snaps back with a
  // reason - and on Windows the PATH edit can fail on its own, so the switch
  // tracks whether the command is *reachable*, not merely written.
  // shellCommandDir is sent so the row can name where the command goes; the home
  // directory is abbreviated because the full path wraps the settings panel,
  // which is the same reason cli_hint._shorten exists.
  const shellCommandState = () => (shimSupported() ? shimReachable : null);
  const shellCommandDir = () => {
    const dir = dirname(shimPath());
    const home = homedir();
    return process.platform !== 'win32' && home && dir.startsWith(home + sep)
      ? `~${dir.slice(home.length)}`
      : dir;
  };

  ipcMain.handle('desktop:getPrefs', (event) => {
    requireAppRenderer(event, 'desktop:getPrefs');
    return {
      hideToTrayOnClose,
      shellCommand: shellCommandState(),
      shellCommandDir: shellCommandDir(),
    };
  });
  ipcMain.handle(
    'desktop:setPrefs',
    (event, prefs: { hideToTrayOnClose?: boolean; shellCommand?: boolean }) => {
      // Writes a shim onto the user's PATH.
      requireAppRenderer(event, 'desktop:setPrefs');
      if (typeof prefs?.hideToTrayOnClose === 'boolean') {
        hideToTrayOnClose = prefs.hideToTrayOnClose;
        saveDesktopPrefs();
      }
      if (typeof prefs?.shellCommand === 'boolean') {
        shellCommand = prefs.shellCommand;
        saveDesktopPrefs();
        applyShellCommand();
        if (shellCommand && !shimReachable) {
          throw new Error(
            shimBlocked()
              ? `${shimPath()} already exists and was not created by PixlStash. ` +
                'Rename or remove it, then try again.'
              : shimInstalled()
                ? // Windows only: the file is there but the PATH edit did not
                  // take, so the bare word would not resolve. The log carries
                  // the reason (see syncUserPath).
                  `${shimPath()} was written, but ${dirname(shimPath())} could not be ` +
                  'added to your PATH. See the log for why.'
                : `Could not write ${shimPath()}.`,
          );
        }
      }
      return {
        hideToTrayOnClose,
        shellCommand: shellCommandState(),
        shellCommandDir: shellCommandDir(),
      };
    },
  );

  // External server (remote access) settings. The loopback the window uses is
  // never affected by these - only the optional second listener.
  ipcMain.handle('server:getSettings', (event) => {
    requireAppRenderer(event, 'server:getSettings');
    return readServerSettings();
  });
  // `enabled` and `ssl` decide whether a listener binds 0.0.0.0 and whether it
  // demands TLS, and both reached the config unchecked before this.
  ipcMain.handle('server:setSettings', async (event, raw: unknown) => {
    requireAppRenderer(event, 'server:setSettings');
    await writeServerSettings(requireServerSettings(raw));
  });
  ipcMain.handle('server:checkPort', (event, port: number) => {
    requireAppRenderer(event, 'server:checkPort');
    return checkPortAvailable(port);
  });

  // Custom title-bar window controls (the window is frameless).
  // They act on the window that asked: the detached Lightbox has them too.
  const senderWindow = (event: Electron.IpcMainInvokeEvent): BrowserWindow | null =>
    BrowserWindow.fromWebContents(event.sender);
  ipcMain.handle('window:minimize', (event) => senderWindow(event)?.minimize());
  ipcMain.handle('window:toggleMaximize', (event) => {
    const win = senderWindow(event);
    if (!win) return;
    if (win.isMaximized()) win.unmaximize();
    else win.maximize();
  });
  ipcMain.handle('window:close', (event) => senderWindow(event)?.close());

  ipcMain.handle('accel:list', async (event) => {
    requireAppRenderer(event, 'accel:list');
    return acceleratorState();
  });

  // Where on-demand GPU overlays are stored. Lets the user keep the multi-GB
  // download off the system drive (the first-run wizard offers the same choice).
  // Gated with setLocation: getLocation hands out offered paths, so an ungated
  // one would let any frame satisfy setLocation's provenance check.
  ipcMain.handle('backend:getLocation', (event) => {
    requireAppRenderer(event, 'backend:getLocation');
    return {
      dir: offerPath(backendsRoot(), 'backends'),
      default: offerPath(defaultBackendsRoot(), 'backends'),
    };
  });

  ipcMain.handle('backend:pickLocation', async (_e, current?: string) => {
    const res = await dialog.showOpenDialog({
      title: 'Choose where to install GPU acceleration',
      defaultPath: current || backendsRoot(),
      properties: ['openDirectory', 'createDirectory'],
    });
    return res.canceled || !res.filePaths[0] ? null : offerPath(res.filePaths[0], 'backends');
  });

  // The destination reaches moveDir, which recursively deletes `<dir>/<accel>`.
  // Item 13 made the last segment a validated Accel; this makes the root one
  // PixlStash itself offered (see requireOfferedPath).
  ipcMain.handle('backend:setLocation', async (event, raw: unknown) => {
    requireAppRenderer(event, 'backend:setLocation');
    await changeBackendsLocation(
      requireOfferedPath(raw, 'backends', 'GPU install location'),
    );
    return {
      dir: offerPath(backendsRoot(), 'backends'),
      default: offerPath(defaultBackendsRoot(), 'backends'),
    };
  });

  // The three handlers below take an accelerator straight from the renderer, and
  // an `Accel` is a path segment (see requireAccel). Validate at the boundary,
  // before the value can reach a directory join.
  // Install downloads gigabytes, and all three restart the backend or delete an
  // overlay: app window only.
  ipcMain.handle('accel:install', async (event, raw: unknown) => {
    requireAppRenderer(event, 'accel:install');
    refuseAccelChangeInDev();
    const accel = requireAccel(raw);
    if (!runtime) throw new Error('No bundled runtime available');
    // installOverlay wipes the target directory first, and a backend running on
    // this overlay holds its DLLs open - on Windows that wipe fails outright.
    // The server stays down for the whole install then, so the install takes the
    // turn with it. Any other install leaves the server up while it downloads.
    const stopFirst = (await manager.getActiveAccel()) === accel;
    const bundled = runtime;
    const install = async (): Promise<void> => {
      try {
        await manager.installOverlay(
          accel,
          bundled,
          (p) => mainWindow?.webContents.send('install:progress', p),
          app.getVersion(),
        );
      } catch (installError) {
        // The stop below left no server: start one on what is still usable, the
        // old overlay or, once the wipe has run, the bundled env.
        if (stopFirst) {
          try {
            await startWithOverlayFallback(await activeOverlayAccel());
          } catch (relaunchError) {
            // The install's error is the one to report.
            console.error(
              `[overlay] backend did not start again after the failed ${accel} install: ${(relaunchError as Error).message}`,
            );
          }
          // The start reloads the window, and can fail after it has, so the
          // Settings page awaiting this call may be gone and cannot show the error.
          dialog.showErrorBox('GPU acceleration install failed', (installError as Error).message);
        }
        throw installError;
      }
    };
    if (!stopFirst) await install();
    await serverLane.launch(async () => {
      if (stopFirst) {
        // Await teardown for the same reason changeBackendsLocation does.
        await serverProcess?.stop();
        serverProcess = null;
        await install();
      }
      // If the freshly-installed overlay fails to start, fall back to CPU - the
      // just-downloaded dir is kept (only the active state is cleared), and the
      // state returned below is computed AFTER, so it reflects the real outcome.
      await startWithOverlayFallback(accel);
    });
    // Only once the new overlay is the one running: the restart above has let go
    // of the old overlay's files, and a fallback to CPU keeps the old one.
    if ((await manager.getActiveAccel()) === accel) await manager.removeReplaced(accel);
    return acceleratorState();
  });

  ipcMain.handle('accel:use', async (event, raw: unknown) => {
    requireAppRenderer(event, 'accel:use');
    // null - and undefined, which is what an argument-less invoke() sends -
    // means "back to the bundled env". Anything else must be a known Accel.
    // Deactivating is the safe reading of a missing argument: it is the one
    // outcome that puts no renderer-supplied segment on a path or a PYTHONPATH.
    refuseAccelChangeInDev();
    const accel = raw === null || raw === undefined ? null : requireAccel(raw);
    // setActiveAccel BEFORE the start is fine only because the fallback wrapper
    // guarantees a failed overlay start ends with the active state cleared
    // (deactivateOverlay) and a CPU backend running, or throws because neither
    // started - and acceleratorState() is computed AFTER, so the UI can never
    // show a phantom-active GPU over a dead backend (the 2026-07-20 zombie:
    // active-accel.json said cu128, no server).
    await serverLane.launch(async () => {
      await manager.setActiveAccel(accel);
      await startWithOverlayFallback(accel);
    });
    return acceleratorState();
  });

  ipcMain.handle('accel:remove', async (event, raw: unknown) => {
    requireAppRenderer(event, 'accel:remove');
    refuseAccelChangeInDev();
    const accel = requireAccel(raw);
    await serverLane.launch(async () => {
      // A backend running on this overlay holds its DLLs open, and on Windows the
      // delete fails on them: stop it first, as accel:install does.
      if ((await manager.getActiveAccel()) === accel) {
        await serverProcess?.stop();
        serverProcess = null;
      }
      let removeError: unknown;
      try {
        await manager.remove(accel);
      } catch (e) {
        removeError = e;
      }
      // Relaunch on whatever remains active (another overlay or null), after a
      // failed delete too, since the stop above may have left no server. A
      // remaining overlay that fails to start falls back to CPU; a null start
      // failure rethrows to the IPC caller, except after a failed delete, whose
      // error is the one reported.
      try {
        await startWithOverlayFallback(await activeOverlayAccel());
        // The start reloaded the window, so the Settings page awaiting this call
        // is gone and cannot show the error.
        if (removeError) {
          dialog.showErrorBox('GPU acceleration removal failed', (removeError as Error).message);
        }
      } catch (relaunchErr) {
        if (!removeError) throw relaunchErr;
        console.error(
          `[overlay] backend did not start again after the failed ${accel} removal: ${(relaunchErr as Error).message}`,
        );
      }
      if (removeError) throw removeError;
    });
    return acceleratorState();
  });
}

/**
 * Run the bundled `pixlstash.cli` and exit with its status.
 *
 * Deliberately ahead of the single-instance lock and `whenReady`: taking the
 * lock would hand a running window our arguments and quit, and a CLI run must
 * work whether or not the app is already open. Nothing here creates a window,
 * so this stays a fast process spawn rather than a full Chromium start.
 *
 * Windowless is not the same as invisible on macOS, though: AppKit reads the
 * bundle's Info.plist and makes every launch a *regular* foreground app before
 * any of this runs, so each CLI invocation left a dock tile behind (#1061).
 *
 * `stdio: 'inherit'` because the CLI writes to the terminal and asks for a y/n
 * on destructive verbs; piping would hang that prompt with nothing shown.
 */
function runCli(args: string[]): void {
  const declared = declaredCliCommand();
  // So the CLI's own usage lines, errors and "add one with:" hints name the
  // command the user actually typed instead of the `pixlstash-cli` console
  // script, which no desktop install puts on PATH. Undefined in a dev run,
  // where we have no runnable command to name (see declaredCliCommand).
  runPython(
    ['-m', 'pixlstash.cli', '--hub', hubPath(), ...args],
    'CLI',
    declared ? { PIXLSTASH_CLI_COMMAND: declared } : {},
  );
}

/**
 * Run the read-only MCP server inside the bundled runtime, as `pixlstash-mcp`.
 *
 * The client owns this process's stdin and stdout: the protocol is
 * newline-delimited JSON-RPC over that pipe, so **nothing else may write to
 * stdout**. Hardware acceleration goes off for the same reason `runCli` does it
 * - Chromium's GPU process otherwise prints driver-probe noise - except that
 * here such a line does not merely look untidy, it corrupts the session.
 *
 * No single-instance lock and no window: this runs alongside a normally
 * launched app, and there may be several at once if the user has more than one
 * MCP client. It is a client of the backend over HTTP, so it needs nothing of
 * the app but its interpreter.
 */
function runMcp(args: string[]): void {
  runPython(['-m', 'pixlstash.mcp_server', ...args], 'MCP server');
}

/**
 * Run `argv` on the backend's interpreter in place of the app, windowless, and
 * exit with its status. `label` names it in the one error this prints.
 */
function runPython(
  argv: string[],
  label: string,
  extraEnv: NodeJS.ProcessEnv = {},
): void {
  // No window is coming, so keep Chromium's GPU process out of it entirely. It
  // otherwise starts anyway and writes driver-probe noise ("MESA-LOADER: failed
  // to open dri...") to the terminal *after* the child's own output.
  app.disableHardwareAcceleration();
  // Same reason, macOS side: drop the regular-app activation policy so this run
  // leaves no dock tile behind. Typed `Dock | undefined`, so the optional call
  // is the platform check - unlike app.setActivationPolicy, which the typings
  // declare unconditionally but which does not exist off macOS.
  app.dock?.hide();
  // Same interpreter and import path the backend gets, so a dev run drives this
  // checkout's code and either branch is exercisable without the bundled env.
  const child = spawn(backendInterpreter(), [SAFE_PATH, ...argv], {
    stdio: 'inherit',
    env: { ...backendEnv(), ...extraEnv },
  });
  // 3 is the CLI's own "hub unavailable" code; a runtime we cannot even launch
  // is the same class of failure from the caller's side. stderr, never stdout:
  // an MCP client is parsing stdout as JSON-RPC.
  child.on('error', (e) => {
    console.error(`Could not run the PixlStash ${label}: ${e.message}`);
    app.exit(3);
  });
  child.on('exit', (code, signal) => app.exit(signal ? 1 : (code ?? 1)));
}

const cliArgs = argsAfter('cli', process.argv);
const mcpArgs = cliArgs === null ? argsAfter('mcp', process.argv) : null;
const gotLock = cliArgs === null && mcpArgs === null && app.requestSingleInstanceLock();
if (cliArgs !== null) {
  runCli(cliArgs);
} else if (mcpArgs !== null) {
  runMcp(mcpArgs);
} else if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    // Relaunching while we're already running just reopens the window (it may be
    // hidden in the tray).
    showWindow();
  });

  app.whenReady().then(() => {
    loadDesktopPrefs();
    // Before boot(), so the backend inherits PIXLSTASH_CLI_COMMAND and the
    // Settings hint names a command that actually runs on this install.
    applyShellCommand();
    buildMenu();
    registerDownloadHandling();
    registerPermissionPolicy();
    registerIpc();
    createMainWindow();
    createTray();
    // Kick off boot once the splash has loaded so phase events aren't missed.
    mainWindow?.webContents.once('did-finish-load', () => {
      void boot();
    });

    app.on('activate', () => {
      // Re-open through showWindow, which recreates the window AND navigates back
      // to the already-running backend (currentUrl) or re-runs boot. Calling
      // createMainWindow directly only loaded the static "Starting" splash, so on
      // macOS (where closing the window destroys it, since there is no tray) a dock
      // click left the app stuck on "Starting" forever with the backend still up.
      showWindow();
    });
  });

  app.on('before-quit', (event) => {
    quitting = true;
    tray?.destroy();
    tray = null;
    serverLane.close();
    // Confirm the backend's process tree is gone BEFORE Electron exits. On
    // Windows the bundled python isn't reaped when we die, so a fire-and-forget
    // stop can orphan it holding resources\python locked - which then wedges the
    // next over-the-top update at "Installing" (issue #486). Defer the quit once
    // while we tear down, then let it through.
    if (teardownComplete || !serverProcess) return;
    event.preventDefault();
    const proc = serverProcess;
    serverProcess = null;
    void proc.stop().finally(() => {
      teardownComplete = true;
      app.quit();
    });
  });

  app.on('window-all-closed', () => {
    // With hide-to-tray active the window only hides (never destroyed), so this
    // normally won't fire. It does fire when the tray is unavailable OR the user
    // turned hide-to-tray off - in both cases closing the window should quit
    // (macOS keeps its usual dock behavior).
    if (process.platform !== 'darwin' && !(tray && hideToTrayOnClose)) app.quit();
  });
}
