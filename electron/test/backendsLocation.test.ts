import assert from 'node:assert/strict';
import fs, {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs';
import { rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { describe, it, mock, type TestContext } from 'node:test';
import { dirname, join, posix, resolve, sep, win32 } from 'node:path';
import { requireSafeBackendsRoot } from '../src/backend/BackendManager';
import { computeDefaultBackendsRoot, normalizeBackendsRoot } from '../src/config';

describe('requireSafeBackendsRoot refuses a location where files would be deleted', () => {
  /** A temporary folder with an installed cu132 pack under `current`. */
  function setUp(t: TestContext) {
    const base = mkdtempSync(join(tmpdir(), 'pixlstash-location-'));
    t.after(() => rmSync(base, { recursive: true, force: true }));
    const root = (name: string, files: string[]) => {
      for (const file of files) {
        mkdirSync(dirname(join(base, name, file)), { recursive: true });
        writeFileSync(join(base, name, file), 'x');
      }
      mkdirSync(join(base, name), { recursive: true });
      return join(base, name);
    };
    const current = root('current', ['cu132/OVERLAY.json', 'cu132/torch/rocm/a.py']);
    const def = root('default', []);
    return { root, current, def };
  }

  it('a folder named like a pack that PixlStash did not make, and its files stay', async (t) => {
    const { root, current, def } = setUp(t);
    // cu132 is installed and would move there; rocm is not, but could be installed there later.
    for (const pack of ['cu132', 'cu128', 'rocm']) {
      const target = root(`own-${pack}`, [`${pack}/thesis/notes.txt`]);
      const choose = async () => {
        requireSafeBackendsRoot(target, current, def, ['cu132']);
        await rm(join(target, pack), { recursive: true, force: true }); // what a move or install does next
      };
      await assert.rejects(choose, (e: Error) => e.message.startsWith(`${join(target, pack)} already exists`));
      assert.ok(existsSync(join(target, pack, 'thesis', 'notes.txt')), 'the files must stay');
    }
    const file = root('own-file', ['cu132']);
    assert.throws(() => requireSafeBackendsRoot(file, current, def, []), /already exists/);
  });

  it('the pack itself under another name, a folder that holds it, or one inside it', (t) => {
    const { root, current, def } = setUp(t);
    const link = join(root('links', []), 'link');
    symlinkSync(current, link, 'junction');
    assert.throws(() => requireSafeBackendsRoot(link, current, def, ['cu132']), /is, holds or lies inside/);

    const nested = root('cu132', ['cu132/OVERLAY.json']);
    assert.throws(() => requireSafeBackendsRoot(dirname(nested), nested, def, ['cu132']), /is, holds or lies inside/);

    const rocm = root('amd', ['rocm/OVERLAY.json', 'rocm/torch/rocm/a.py']);
    assert.throws(
      () => requireSafeBackendsRoot(join(rocm, 'rocm', 'torch'), rocm, def, ['rocm']),
      /is, holds or lies inside/,
    );
    // No `rocm` folder is in the way there yet, and the second one is not made yet either.
    for (const inside of [join(rocm, 'rocm'), join(rocm, 'rocm', 'new', 'folder')]) {
      assert.throws(() => requireSafeBackendsRoot(inside, rocm, def, ['rocm']), /is, holds or lies inside/);
    }
  });

  it('the pack itself on a drive that is another name for its folder', (t) => {
    const { root, current, def } = setUp(t);
    // Stands in for a mapped drive, a short name or letter case the drive ignores:
    // no path shows that both are one folder, only the file's own number does.
    const drive = root('drive', ['cu132/OVERLAY.json', 'cu132/torch/rocm/a.py']);
    const stat = fs.statSync;
    const onDisk = (path: string) => (path.startsWith(drive) ? current + path.slice(drive.length) : path);
    const numbers = mock.method(fs, 'statSync', ((path: string, options: fs.StatSyncOptions) =>
      stat(onDisk(path), options)) as typeof stat);
    t.after(() => numbers.mock.restore());
    for (const target of [drive, join(drive, 'cu132'), join(drive, 'cu132', 'torch')]) {
      assert.throws(() => requireSafeBackendsRoot(target, current, def, ['cu132']), /is, holds or lies inside/);
    }

    // A drive that numbers no file: 0 for all of them does not make them one folder.
    const older = root('older', ['cu132/OVERLAY.json']);
    numbers.mock.mockImplementation(((path: string, options: fs.StatSyncOptions) =>
      Object.assign(stat(path, options) as object, { dev: 0n, ino: 0n })) as typeof stat);
    assert.doesNotThrow(() => requireSafeBackendsRoot(older, current, def, ['cu132']));
    assert.throws(() => requireSafeBackendsRoot(current, current, def, ['cu132']), /is, holds or lies inside/);
  });

  it("a folder of the user's own where a pack would move, in the default location too", (t) => {
    const { root, current, def } = setUp(t);
    root('default', ['cu132/thesis/notes.txt']);
    assert.throws(() => requireSafeBackendsRoot(def, current, def, ['cu132']), /already exists/);
    // Setup without a GPU moves and installs nothing, so it goes on.
    assert.doesNotThrow(() => requireSafeBackendsRoot(def, current, def, []));
  });

  it('but takes a new folder, an empty one, an older pack, and its own unfinished install', (t) => {
    const { root, current, def } = setUp(t);
    const accepts = (target: string, inUse = current) =>
      assert.doesNotThrow(() => requireSafeBackendsRoot(target, inUse, def, ['cu132']));

    accepts(join(def, '..', 'not-there-yet'));
    accepts(root('other-files', ['thesis/notes.txt']));
    const empty = root('empty', []);
    mkdirSync(join(empty, 'cu132'));
    accepts(empty);
    accepts(root('older', ['cu132/OVERLAY.json', 'cu132/torch/a.py']));

    // pip was stopped: constraints.txt and some packages, no marker.
    root('default', ['cu132/constraints.txt', 'cu132/torch/a.py']);
    accepts(def);
    const retry = root('retry', ['rocm/constraints.txt']);
    assert.doesNotThrow(() => requireSafeBackendsRoot(retry, retry, def, []));
    // An install or a move that was stopped in a location that is no longer in use.
    accepts(root('stopped', ['cu132/constraints.txt', 'cu132/torch/a.py']));
  });
});

/**
 * Source text: `main.ts` registers its handlers as a side effect of an Electron
 * app boot and exposes no module boundary to import.
 */
describe('both places that choose a location check it first', () => {
  const main = readFileSync(join(__dirname, '..', '..', 'src', 'main.ts'), 'utf8');

  it('Settings checks before it stops the backend', () => {
    const start = main.indexOf('async function changeBackendsLocation(');
    assert.match(
      main.slice(start, main.indexOf('\n}\n', start)),
      /requireSafeBackendsRoot\([\s\S]*await activeOverlayAccel\(\)/,
      'a refusal after the stop leaves the app restarting for nothing',
    );
  });

  it('first-run setup checks before it records the location', () => {
    assert.match(
      main,
      /setBackendsRoot: \(location\) => \{[^}]*requireSafeBackendsRoot\([^}]*setBackendsRoot\(/,
      'the install that follows empties <location>/<pack>',
    );
  });
});

describe('computeDefaultBackendsRoot — where GPU overlays default to', () => {
  it('Windows packaged installs next to the app (inside the chosen install folder)', () => {
    // process.resourcesPath is <installDir>/resources, so the overlay sits in
    // <installDir>/backends — following the location the user picked in the
    // installer instead of always landing under AppData on the system drive.
    const root = computeDefaultBackendsRoot(
      'win32',
      true,
      'D:\\Apps\\PixlStash\\resources',
      'C:\\Users\\me\\AppData\\Roaming\\pixlstash-desktop',
    );
    assert.equal(root, win32.join('D:\\Apps\\PixlStash', 'backends'));
    // The system-drive AppData path must NOT be used as the default on Windows.
    assert.ok(!root.includes('AppData'), 'Windows default must escape AppData');
  });

  it('Windows in dev (unpackaged) falls back to userData — no real install dir', () => {
    const userData = 'C:\\Users\\me\\AppData\\Roaming\\pixlstash-desktop';
    const root = computeDefaultBackendsRoot('win32', false, 'C:\\whatever\\resources', userData);
    assert.equal(root, win32.join(userData, 'backends'));
  });

  it('Linux keeps overlays under userData (the AppImage image is read-only)', () => {
    const userData = '/home/me/.config/pixlstash-desktop';
    const root = computeDefaultBackendsRoot('linux', true, '/tmp/.mount_x/resources', userData);
    assert.equal(root, posix.join(userData, 'backends'));
  });

  it('macOS keeps overlays under userData (the notarized .app must not be modified)', () => {
    const userData = '/Users/me/Library/Application Support/pixlstash-desktop';
    const root = computeDefaultBackendsRoot(
      'darwin',
      true,
      '/Applications/PixlStash.app/Contents/Resources',
      userData,
    );
    assert.equal(root, posix.join(userData, 'backends'));
  });
});

/**
 * Source text: `main.ts` registers its handlers as a side effect of an Electron
 * app boot and exposes no module boundary to import.
 */
describe('changeBackendsLocation undoes a move that fails partway', () => {
  const main = readFileSync(join(__dirname, '..', '..', 'src', 'main.ts'), 'utf8');
  const start = main.indexOf('async function changeBackendsLocation(');
  const body = main.slice(start, main.indexOf('\n}\n', start));

  it('moves the packs it already moved back to the folder the setting still names', () => {
    assert.match(
      body,
      /await moveDir\(join\(oldRoot, accel\), join\(targetRoot, accel\)\);\s*moved\.push\(accel\);/,
      'only a pack whose move finished may be moved back',
    );
    assert.match(
      body,
      /moveError = e;[\s\S]*for \(const accel of moved\)[\s\S]*moveDir\(join\(targetRoot, accel\), join\(oldRoot, accel\)\)[\s\S]*startWithOverlayFallback\(active\)/,
      'a pack left in the new folder reads as not installed while the setting names the old one',
    );
  });
});

describe('normalizeBackendsRoot — custom vs default persistence rule', () => {
  const def = resolve('/data/backends');

  it('returns null when the choice equals the default (so it keeps tracking the install dir)', () => {
    assert.equal(normalizeBackendsRoot('/data/backends', def), null);
  });

  it('treats a trailing-separator path as the same as the default', () => {
    assert.equal(normalizeBackendsRoot(`/data/backends${sep}`, def), null);
  });

  it('returns the resolved path when the choice differs from the default', () => {
    assert.equal(normalizeBackendsRoot('/mnt/big/backends', def), resolve('/mnt/big/backends'));
  });

  it('on Windows, a choice differing only by case still clears the override', () => {
    // Windows filesystems are case-insensitive, so /Data/Backends and
    // /data/backends are the same folder — the override must be cleared so the
    // default keeps tracking the install dir.
    assert.equal(normalizeBackendsRoot('/Data/Backends', def, 'win32'), null);
  });

  it('on POSIX, a choice differing only by case is a genuinely different folder', () => {
    assert.equal(
      normalizeBackendsRoot('/Data/Backends', def, 'linux'),
      resolve('/Data/Backends'),
    );
  });
});
