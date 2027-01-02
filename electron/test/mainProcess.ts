import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import Module from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

/**
 * Drives the real main process: a fake `electron` module that records the tray
 * menu, the dialogs and the page loads, and a fake backend that writes down
 * when it starts and ends. Not a test file itself. The main process boots when
 * it is imported, so each test file runs one.
 */
const dir = mkdtempSync(join(tmpdir(), 'main-process-'));
const userData = join(dir, 'data');
const config = join(userData, 'server-config.json');
const backend = join(dir, 'backend');
const events = join(dir, 'events');
/** While this file exists, a started backend does not answer. */
export const hold = join(dir, 'hold');
/** While this file exists, a backend that would answer exits with an error. */
export const fail = join(dir, 'fail');
export const activePack = join(userData, 'active-accel.json');

/** Once `hold` is gone it answers /version, or fails if told to. It takes a while to end, as a real one does. */
const BACKEND = `#!${process.execPath}
const fs = require('node:fs');
const note = (what) => fs.appendFileSync(${JSON.stringify(events)}, what + ' ' + process.pid + '\\n');
note('start');
process.on('exit', () => note('end'));
process.on('SIGTERM', () => setTimeout(() => process.exit(0), 150));
setTimeout(() => process.exit(0), 60_000); // never outlives a killed test run by much
const wait = setInterval(() => {
  if (fs.existsSync(${JSON.stringify(hold)})) return;
  clearInterval(wait);
  if (fs.existsSync(${JSON.stringify(fail)})) process.exit(1);
  require('node:http').createServer((req, res) => {
    res.end(JSON.stringify({ desktop_nonce: process.env.PIXLSTASH_DESKTOP_HEALTH_NONCE }));
  }).listen(Number(process.env.PIXLSTASH_PORT), '127.0.0.1');
}, 20);
`;

export const errorBoxes: string[] = [];
export const phases: Record<string, unknown>[] = [];
export const loaded: string[] = [];
export const quits: true[] = [];
/** What the window does with a page of the app; a test may make it slow or fail. */
export const page = { load: async (): Promise<void> => undefined };
/** The folder that is picked in a folder dialog. */
export const folderDialog = { picked: '' };
const handlers = new Map<string, (event: unknown, ...args: unknown[]) => unknown>();
let mainWindow: FakeWindow;
let menu: { label?: string; enabled?: boolean; click?: () => void }[] = [];

/** Any other Electron call the main process makes on its way up: does nothing. */
const inert = (): unknown =>
  new Proxy(function () {}, { get: (_t, key) => (key === 'then' ? undefined : inert()), apply: () => undefined });

class FakeWindow extends EventEmitter {
  static getAllWindows = () => [];
  webContents = Object.assign(new EventEmitter(), {
    send: (_channel: string, payload: Record<string, unknown>) => void phases.push(payload),
    setWindowOpenHandler: () => undefined,
    getURL: () => loaded.at(-1) ?? '',
  });
  constructor() {
    super();
    mainWindow = this;
  }
  async loadFile(path: string): Promise<void> {
    loaded.push(path);
    setImmediate(() => this.webContents.emit('did-finish-load'));
  }
  async loadURL(url: string): Promise<void> {
    loaded.push(url);
    await page.load();
  }
}

export const app = Object.assign(new EventEmitter(), {
  isPackaged: false,
  getPath: (name: string) => join(dir, name),
  setPath: () => undefined,
  getVersion: () => '0.0.0',
  requestSingleInstanceLock: () => true,
  whenReady: async () => undefined,
  quit: () => void quits.push(true),
});

const electron: Record<string, unknown> = {
  app: new Proxy(app, {
    get: (target, key) =>
      key === 'getPath'
        ? (name: string) => (name === 'userData' ? userData : join(dir, name))
        : (Reflect.get(target, key) ?? inert()),
  }),
  BrowserWindow: FakeWindow,
  Tray: class extends EventEmitter {
    setToolTip = () => undefined;
    setContextMenu = () => undefined;
    destroy = () => undefined;
  },
  Menu: {
    setApplicationMenu: () => undefined,
    buildFromTemplate: (template: typeof menu) => {
      menu = template;
      return template;
    },
  },
  nativeImage: { createFromPath: () => ({ isEmpty: () => true }), createEmpty: () => ({}) },
  screen: { getPrimaryDisplay: () => ({ workAreaSize: { width: 1280, height: 860 } }) },
  dialog: {
    showErrorBox: (title: string, text: string) => void errorBoxes.push(`${title}: ${text}`),
    showOpenDialog: async () => ({ canceled: false, filePaths: [folderDialog.picked] }),
  },
  ipcMain: {
    handle: (channel: string, handler: (event: unknown, ...args: unknown[]) => unknown) =>
      void handlers.set(channel, handler),
    on: () => undefined,
    removeHandler: (channel: string) => void handlers.delete(channel),
  },
  session: {
    defaultSession: {
      on: () => undefined,
      setPermissionRequestHandler: () => undefined,
      setPermissionCheckHandler: () => undefined,
      cookies: { set: async () => undefined },
    },
  },
};

const electronId = require.resolve('electron');
const stub = new Module(electronId);
stub.exports = new Proxy(electron, { get: (target, key: string) => target[key] ?? inert() });
require.cache[electronId] = stub;

function backendEvents(): { what: string; pid: string }[] {
  if (!existsSync(events)) return [];
  return readFileSync(events, 'utf8')
    .split('\n')
    .filter(Boolean)
    .map((line) => ({ what: line.split(' ')[0], pid: line.split(' ')[1] }));
}

/** The backends alive now, and the most that were ever alive together. */
export function alive(): { now: string[]; most: number } {
  const now = new Set<string>();
  let most = 0;
  for (const { what, pid } of backendEvents()) {
    if (what === 'start') now.add(pid);
    else now.delete(pid);
    most = Math.max(most, now.size);
  }
  return { now: [...now], most };
}

export const starts = () => backendEvents().filter((event) => event.what === 'start').length;
export const errorPhases = () => phases.filter((p) => p.phase === 'error');

export async function until(what: string, condition: () => boolean): Promise<void> {
  const end = performance.now() + 15_000;
  while (!condition()) {
    assert.ok(performance.now() < end, `timed out waiting until ${what}`);
    await new Promise((r) => setTimeout(r, 10));
  }
}

/** Long enough for a stopped start to be reported, if it wrongly is. */
export const settle = () => new Promise((r) => setTimeout(r, 1200));

/** The tray's "Enable server" item as it is now; `click` is the app's own handler. */
export function enableServerItem(): { enabled?: boolean; click: () => void } {
  const item = menu.find((entry) => entry.label === 'Enable server');
  assert.ok(item?.click, 'the tray has no "Enable server" item');
  return { enabled: item.enabled, click: item.click };
}

/** Call the main process from the page in the window, as the preload script does. */
export async function invoke(channel: string, ...args: unknown[]): Promise<unknown> {
  const handler = handlers.get(channel);
  assert.ok(handler, `nothing handles ${channel}`);
  return handler({ senderFrame: { url: loaded.at(-1) } }, ...args);
}

/** Close the window and open it again, as a click on the macOS dock icon does. */
export function reopenWindow(): void {
  mainWindow.emit('closed');
  app.emit('activate');
}

/** Finish first-run setup, as far as the main process can tell. */
export function writeConfig(): void {
  mkdirSync(userData, { recursive: true });
  writeFileSync(config, '{}');
}

/** Boot the main process with a GPU pack chosen and a backend that does not answer yet. */
export async function startMainProcess(): Promise<void> {
  process.env.PIXLSTASH_DEV_BACKEND = backend;
  process.env.PIXLSTASH_DESKTOP_USER_DATA = userData;
  // On Linux the app makes a tray only where the desktop can show one; these say it can.
  delete process.env.WAYLAND_DISPLAY;
  delete process.env.XDG_CURRENT_DESKTOP;
  writeFileSync(backend, BACKEND);
  chmodSync(backend, 0o755);
  mkdirSync(join(userData, 'backends', 'cu128'), { recursive: true });
  writeFileSync(join(userData, 'backends', 'cu128', 'OVERLAY.json'), JSON.stringify({ appVersion: '0.0.0' }));
  writeFileSync(activePack, JSON.stringify({ accel: 'cu128' }));
  writeFileSync(hold, '');
  await import('../src/main');
}

export function endMainProcess(): void {
  for (const pid of alive().now) process.kill(Number(pid), 'SIGKILL');
  rmSync(dir, { recursive: true, force: true });
}
