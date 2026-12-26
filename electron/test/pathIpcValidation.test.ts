import assert from 'node:assert/strict';
import {
  existsSync,
  lstatSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  statSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve, sep } from 'node:path';
import { describe, it } from 'node:test';
import {
  offerPath,
  pathKey,
  requireOfferedPath,
  requireServerSettings,
  writePrivateFileAtomically,
} from '../src/config';

/**
 * `backend:setLocation` and `setup:commit` take a folder from the renderer and
 * hand it to code that creates, writes and recursively deletes:
 * `changeBackendsLocation` -> `moveDir` does
 * `rm(to, { recursive: true, force: true })` on `<caller-chosen root>/<accel>`,
 * and `setup:commit` writes the server config's `image_root` and installs a
 * 2.5 GB runtime under `installLocation`.
 *
 * Both are *meant* to take a user-chosen path, so an allowlist of directories
 * would be the wrong control and would break the feature. What is checked is
 * provenance: only the main process can open a native dialog or compute a
 * default, so a path it never handed out did not come from one (CWE-20, the
 * sibling of the item 13 accelerator fix in #1190).
 */
describe('requireOfferedPath', () => {
  it('accepts a path the dialog just handed out', () => {
    const chosen = resolve(sep, 'home', 'me', 'Pictures');
    offerPath(chosen, 'library');
    assert.equal(requireOfferedPath(chosen, 'library', 'Library folder'), chosen);
  });

  it('accepts a different casing on Windows and refuses it on POSIX', () => {
    // Windows filesystems are case-insensitive, so a folder coming back as
    // `c:\\users\\me` when it was offered as `C:\\Users\\me` is the SAME folder and
    // refusing it would break the picker - the over-blocking failure this
    // guard must never cause. POSIX is case-sensitive, where those really are
    // two directories, so the same tolerance there would accept a path that
    // was never offered.
    const win = 'C:\\Users\\me\\Pictures';
    offerPath(win, 'library', 'win32');
    assert.equal(requireOfferedPath('c:\\users\\me\\pictures', 'library', 'Library folder', 'win32'), resolve(win));
    // And it hands back the casing PixlStash offered, not the renderer's.
    assert.equal(requireOfferedPath(win.toLowerCase(), 'library', 'Library folder', 'win32'), resolve(win));

    const posix = resolve(sep, 'home', 'me', 'CaseSensitive');
    offerPath(posix, 'library', 'linux');
    assert.equal(requireOfferedPath(posix, 'library', 'Library folder', 'linux'), posix);
    assert.throws(
      () => requireOfferedPath(posix.toLowerCase(), 'library', 'Library folder', 'linux'),
      /was not offered by PixlStash/,
      'a differently-cased path is a different directory on POSIX',
    );
  });

  it('pathKey folds case only on Windows, and never trims', () => {
    const p = resolve(sep, 'Home', 'Me', 'Pictures');
    assert.equal(pathKey(p, 'win32'), resolve(p).toLowerCase());
    assert.equal(pathKey(p, 'linux'), resolve(p));
    assert.equal(pathKey(p, 'darwin'), resolve(p));
    // Trailing separator and `..` still normalise on every platform.
    assert.equal(pathKey(`${p}${sep}`, 'linux'), resolve(p));
    assert.equal(pathKey(join(p, 'x', '..'), 'linux'), resolve(p));
    // Padding is NOT stripped, on either platform. This key also decides
    // whether a `file://` URL is one of our own bundled pages, and on POSIX
    // `x ` and `x` are two different files - so trimming would let
    // `setup.html%20` answer for `setup.html`. The callers that want a typed
    // path forgiven (offerPath / requireOfferedPath) trim before they get here.
    for (const platform of ['linux', 'win32'] as const) {
      for (const padded of [`${p} `, `${p}\t`, ` ${p}`, `${p}\n`]) {
        assert.notEqual(pathKey(padded, platform), pathKey(p, platform), `${platform} ${padded}`);
      }
    }
  });

  it('refuses a path offered for the OTHER question', () => {
    // One pool would let the library folder be replayed as the GPU install
    // location, which makes setBackendsRoot point at the user's pictures and
    // accel:install / backend:setLocation then recursively delete
    // `<library>/<accel>` inside it.
    const library = resolve(sep, 'home', 'me', 'Pictures');
    const backends = resolve(sep, 'home', 'me', '.cache', 'backends');
    offerPath(library, 'library');
    offerPath(backends, 'backends');
    assert.throws(
      () => requireOfferedPath(library, 'backends', 'GPU install location'),
      /was not offered by PixlStash for this choice/,
    );
    assert.throws(
      () => requireOfferedPath(backends, 'library', 'Library folder'),
      /was not offered by PixlStash for this choice/,
    );
    // Each is still accepted for its own question.
    assert.equal(requireOfferedPath(library, 'library', 'Library folder'), library);
    assert.equal(requireOfferedPath(backends, 'backends', 'GPU install location'), backends);
  });

  it('accepts the same folder spelled differently', () => {
    // The renderer trims the readonly field, and a path may arrive with a
    // trailing separator; both must still resolve to the offered folder.
    const chosen = resolve(sep, 'home', 'me', 'Library Two');
    offerPath(chosen, 'library');
    assert.equal(requireOfferedPath(`  ${chosen}${sep}  `, 'library', 'Library folder'), chosen);
    assert.equal(requireOfferedPath(join(chosen, 'x', '..'), 'library', 'Library folder'), chosen);
  });

  it('refuses a folder nobody offered', () => {
    for (const bad of [
      resolve(sep, 'etc'),
      resolve(sep, 'home', 'me'),
      resolve(sep, 'home', 'me', 'Pictures', 'nested'),
      '../..',
      'C:\\Windows',
    ]) {
      assert.throws(
        () => requireOfferedPath(bad, 'backends', 'GPU install location'),
        /was not offered by PixlStash/,
        `${bad} must not be accepted as a destination`,
      );
    }
  });

  it('refuses anything that is not a non-empty string', () => {
    for (const bad of [
      null,
      undefined,
      '',
      '   ',
      123,
      // Structured clone carries a BigInt over IPC and JSON.stringify throws on
      // one; describing the value must not become the failure.
      1n,
      // A caller-supplied toString must never be called to describe the value.
      { toString: () => resolve(sep, 'home', 'me', 'Pictures') },
      [resolve(sep, 'home', 'me', 'Pictures')],
    ]) {
      assert.throws(
        () => requireOfferedPath(bad, 'library', 'Library folder'),
        /must be a folder path|was not offered by PixlStash/,
        `${typeof bad} must not be accepted as a destination`,
      );
    }
  });

  it('offerPath returns its argument and ignores nothing-values', () => {
    // It sits inline in the handlers' return expressions, so it must be
    // transparent, and a `null` default (no detected legacy library) must not
    // put an empty string on the offered set.
    const chosen = resolve(sep, 'home', 'you', 'Pictures');
    assert.equal(offerPath(chosen, 'library'), chosen);
    assert.equal(offerPath(null, 'library'), null);
    assert.equal(offerPath(undefined, 'library'), undefined);
    assert.throws(
      () => requireOfferedPath('', 'library', 'Library folder'),
      /must be a folder path/,
    );
  });
});

/**
 * `server:setSettings` writes `enabled` and `ssl` into the backend's config.
 * `enabled` binds a second listener on 0.0.0.0 and `ssl` decides whether it
 * demands TLS; both were written unchecked, so a non-boolean could read false
 * to the backend and true to the shell's own `Boolean(...)` - a plaintext LAN
 * listener the toggle reports as encrypted.
 */
describe('requireServerSettings', () => {
  it('passes a well-formed settings object through', () => {
    const settings = { enabled: true, port: 9537, ssl: true };
    assert.deepEqual(requireServerSettings(settings), settings);
    assert.deepEqual(requireServerSettings({ enabled: false, port: 1, ssl: false }), {
      enabled: false,
      port: 1,
      ssl: false,
    });
  });

  it('refuses a non-boolean enabled or ssl', () => {
    for (const bad of [
      { enabled: 1, port: 9537, ssl: true },
      { enabled: true, port: 9537, ssl: 0 },
      { enabled: true, port: 9537, ssl: [] },
      { enabled: true, port: 9537, ssl: 'false' },
      { enabled: 'yes', port: 9537, ssl: false },
      { enabled: true, port: 9537 },
      { port: 9537, ssl: true },
      {},
      null,
      undefined,
      'enabled',
    ]) {
      assert.throws(
        () => requireServerSettings(bad),
        /must be true or false/,
        `${JSON.stringify(bad) ?? String(bad)} must not be accepted`,
      );
    }
  });

  it('refuses a port that is not a number at all', () => {
    // Range leniency is for the field mid-keystroke; it was never a reason to
    // accept a string or a missing value, neither of which the port field can
    // produce. This is the same trust-boundary point as `enabled` and `ssl`.
    for (const bad of [
      { enabled: true, port: '9537', ssl: false },
      { enabled: true, port: undefined, ssl: false },
      { enabled: true, port: null, ssl: false },
      { enabled: true, port: {}, ssl: false },
      { enabled: true, port: [9537], ssl: false },
      { enabled: true, ssl: false },
    ]) {
      assert.throws(
        () => requireServerSettings(bad),
        /"port" must be a number/,
        `${JSON.stringify(bad)} must not be accepted`,
      );
    }
  });

  it('leaves a half-typed port alone rather than throwing', () => {
    // The port field emits Number('') === 0 and Number('x') === NaN while it is
    // being typed, and writeServerSettings already ignores anything outside
    // 1-65535 and keeps the stored port. Refusing here would turn typing into
    // an error dialog - over-blocking is its own regression.
    assert.equal(requireServerSettings({ enabled: true, port: 0, ssl: false }).port, 0);
    assert.ok(Number.isNaN(requireServerSettings({ enabled: true, port: NaN, ssl: false }).port));
  });
});

/**
 * Source-text assertions, because `main.ts` registers its handlers as a side
 * effect of an Electron app boot and exposes no module boundary to import - the
 * same reason `accelIpcValidation.test.ts` reads it as text.
 *
 * What is pinned is the shape. Declaring the parameter `dir: string` again is
 * exactly the regression, and it type-checks.
 */
describe('the path-taking IPC handlers validate before they use the value', () => {
  // __dirname is dist-test/test at run time; the sources are two levels up.
  const main = readFileSync(join(__dirname, '..', '..', 'src', 'main.ts'), 'utf8');

  it('backend:setLocation takes an unknown and narrows it', () => {
    const start = main.indexOf("ipcMain.handle('backend:setLocation'");
    assert.ok(start >= 0, 'backend:setLocation handler not found');
    const body = main.slice(start, main.indexOf('ipcMain.handle(', start + 1));
    assert.match(body, /\((?:_e|event),\s*raw:\s*unknown\)/);
    assert.match(body, /requireOfferedPath\(raw, 'backends',/);
    assert.doesNotMatch(
      body,
      /changeBackendsLocation\(\s*raw\s*\)/,
      'the raw renderer value must never reach changeBackendsLocation',
    );
  });

  it('setup:commit narrows both of its paths before runFirstRunSetup', () => {
    const start = main.indexOf("ipcMain.handle(\n    'setup:commit'");
    assert.ok(start >= 0, 'setup:commit handler not found');
    const body = main.slice(start, main.indexOf("ipcMain.handle('startup:", start));
    assert.match(body, /imageRoot:\s*unknown/, 'imageRoot must not be typed as a string');
    assert.match(body, /installLocation\?:\s*unknown/);
    assert.match(body, /requireOfferedPath\(choices\?\.imageRoot, 'library',/);
    assert.match(body, /requireOfferedPath\(choices\.installLocation, 'backends',/);
    assert.doesNotMatch(
      body,
      /runFirstRunSetup\(\s*choices\s*,/,
      'the unvalidated choices object must never be the one that runs the setup',
    );
  });

  it('every path a handler hands the renderer is recorded with offerPath', () => {
    // The other half of the guard: a dialog result or default that is not
    // offered is refused when it comes back, which breaks the feature rather
    // than opening a hole - but it breaks it silently, so pin it here.
    for (const source of [
      "ipcMain.handle('setup:pickFolder'",
      "ipcMain.handle('backend:pickLocation'",
      "ipcMain.handle('backend:getLocation'",
    ]) {
      const start = main.indexOf(source);
      assert.ok(start >= 0, `${source} not found`);
      const body = main.slice(start, main.indexOf('ipcMain.handle(', start + 1));
      assert.match(body, /offerPath\(/, `${source} must record what it hands out`);
    }
    // The wizard's prefilled defaults, which setup:commit must also accept.
    const probe = main.slice(
      main.indexOf("ipcMain.handle('setup:probe'"),
      main.indexOf("ipcMain.handle('setup:inspect'"),
    );
    for (const field of [
      'existingRoot: offerPath(',
      "newRoot: offerPath(defaultLibraryDir(), 'library')",
      "installLocation: offerPath(backendsRoot(), 'backends')",
    ]) {
      assert.ok(probe.includes(field), `setup:probe must offer ${field}`);
    }
  });

  it('server:setSettings takes an unknown and narrows it', () => {
    const start = main.indexOf("ipcMain.handle('server:setSettings'");
    assert.ok(start >= 0, 'server:setSettings handler not found');
    const body = main.slice(start, main.indexOf('ipcMain.handle(', start + 1));
    // `event`, not `_e`: the handler now also gates on the sending frame, so
    // it needs the event. The payload is still narrowed before it is written.
    assert.match(body, /\(event,\s*raw:\s*unknown\)/);
    assert.match(body, /writeServerSettings\(requireServerSettings\(raw\)\)/);
    assert.match(
      body,
      /requireAppRenderer\(event, 'server:setSettings'\)/,
      'validating the payload shape does not gate the capability',
    );
  });

  /**
   * `host` is written by `writeServerSettings` and read back by the *standalone*
   * server, which binds `config["host"]` directly. The desktop backend ignores
   * it unless `external_server_enabled` is set, so a one-way `if (enabled)
   * cfg.host = '0.0.0.0'` left no visible trace here while leaving the shared
   * config file saying "listen on every interface" after remote access was
   * turned back off.
   *
   * Both directions, because writing the loopback default unconditionally would
   * be the opposite regression - it would quietly stop remote access working.
   */
  it('writeServerSettings sets host both ways, not just on', () => {
    const start = main.indexOf('async function writeServerSettings(');
    assert.ok(start >= 0, 'writeServerSettings not found');
    const body = main.slice(start, main.indexOf('\nfunction ', start));
    assert.match(
      body,
      /cfg\.host = settings\.enabled \? '0\.0\.0\.0' : LOOPBACK_HOST;/,
      'host must be assigned on both branches',
    );
    assert.doesNotMatch(
      body,
      /if \(settings\.enabled\) cfg\.host/,
      'a one-way assignment leaves 0.0.0.0 in the config after remote access is turned off',
    );
    // And the off value is the one the backend itself writes into a fresh
    // config, not a value invented in the desktop shell.
    assert.match(main, /^const LOOPBACK_HOST = 'localhost';$/m);
  });

  it('replaces server-config.json in one rename wherever main writes it', () => {
    // Written in place, a crash partway leaves a truncated file the backend
    // refuses to parse at its next start.
    const start = main.indexOf('async function writeServerSettings(');
    const body = main.slice(start, main.indexOf('\nfunction ', start));
    assert.match(body, /writeServerConfigAtomically\(JSON\.stringify\(cfg, null, 2\)\)/);
    assert.match(main, /writeConfig: \(imageRoot\) =>\s*writeServerConfigAtomically\(/);
  });
});

describe('writePrivateFileAtomically', () => {
  // The backend keeps server-config.json readable by its owner only; a save
  // from the desktop app must not widen it, even for a moment.
  const posixOnly = { skip: process.platform === 'win32' };

  function configDir(): { dir: string; target: string } {
    const dir = mkdtempSync(join(tmpdir(), 'pixl-atomic-'));
    const target = join(dir, 'server-config.json');
    writeFileSync(target, '{"old": true}', { mode: 0o600 });
    return { dir, target };
  }

  it('leaves the file readable by its owner only', posixOnly, () => {
    const { dir, target } = configDir();

    writePrivateFileAtomically(target, '{"a": 1}');

    assert.equal(readFileSync(target, 'utf8'), '{"a": 1}');
    assert.equal(statSync(target).mode & 0o777, 0o600);
    assert.deepEqual(readdirSync(dir), ['server-config.json'], 'no staging file left');
  });

  it('never writes through a file already at the staging path', posixOnly, () => {
    const { target } = configDir();
    const staging = `${target}.stale.tmp`;
    writeFileSync(staging, 'stale', { mode: 0o644 });

    assert.throws(() => writePrivateFileAtomically(target, '{"b": 2}', staging), { code: 'EEXIST' });

    assert.equal(readFileSync(staging, 'utf8'), 'stale', 'the other file is untouched');
    assert.equal(statSync(staging).mode & 0o777, 0o644);
    assert.equal(readFileSync(target, 'utf8'), '{"old": true}');
  });

  it('never writes through a symlink at the staging path', posixOnly, () => {
    const { dir, target } = configDir();
    const victim = join(dir, 'victim.txt');
    writeFileSync(victim, 'victim');
    const staging = `${target}.link.tmp`;
    symlinkSync(victim, staging);

    assert.throws(() => writePrivateFileAtomically(target, '{"c": 3}', staging), { code: 'EEXIST' });

    assert.equal(readFileSync(victim, 'utf8'), 'victim');
    assert.ok(lstatSync(staging).isSymbolicLink(), 'the link is left alone');
    assert.equal(readFileSync(target, 'utf8'), '{"old": true}');
  });

  it('keeps the old config and removes its own staging file when the rename fails', () => {
    const { dir } = configDir();
    // A non-empty directory cannot be replaced by a file.
    const target = join(dir, 'occupied');
    mkdirSync(target);
    writeFileSync(join(target, 'keep.txt'), 'keep');
    const staging = join(dir, 'own.tmp');

    assert.throws(() => writePrivateFileAtomically(target, '{"d": 4}', staging));

    assert.equal(readFileSync(join(target, 'keep.txt'), 'utf8'), 'keep');
    assert.equal(existsSync(staging), false, 'the staging file this save made is gone');
    assert.equal(readFileSync(join(dir, 'server-config.json'), 'utf8'), '{"old": true}');
  });
});
