import assert from 'node:assert/strict';
import {
  chmodSync,
  existsSync,
  linkSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs';
import fsp from 'node:fs/promises';
import Module from 'node:module';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { describe, it, mock, type TestContext } from 'node:test';
import type { RuntimeInfo } from '../src/config';

/** Under plain node there is no `app`, so stand in the paths that name the install location. */
let userData = '';
const electronId = require.resolve('electron');
const stub = new Module(electronId);
stub.exports = { app: { isPackaged: false, getPath: () => userData } };
require.cache[electronId] = stub;

const RUNTIME = { accel: 'cpu', torch: '2.13.0+cpu', torchvision: '0.28.0+cpu', onnxruntime: '1.24.0' } as RuntimeInfo;

/** A temporary folder, and a way to put files under the install location in use. */
function setUp(t: TestContext) {
  userData = mkdtempSync(join(tmpdir(), 'pixlstash-pack-'));
  const base = userData;
  t.after(() => rmSync(base, { recursive: true, force: true }));
  t.after(() => mock.restoreAll());
  return (dir: string, files: string[]) => {
    const path = join(base, dir);
    mkdirSync(path, { recursive: true });
    for (const file of files) {
      mkdirSync(dirname(join(path, file)), { recursive: true });
      writeFileSync(join(path, file), 'old');
    }
    return path;
  };
}

/** A manager whose install does everything but run Python and reach the network. */
async function managerWith(pip: () => Promise<void> = async () => {}) {
  const { BackendManager } = await import('../src/backend/BackendManager');
  const manager = new BackendManager();
  Object.assign(manager, {
    bundledFreeze: async () => ({ constraints: 'numpy==2.4.0', versions: new Map([['numpy', '2.4.0']]) }),
    indexVersions: async () => ['2.13.0'],
    runPip: pip,
  });
  return manager;
}

const install = async (pip?: () => Promise<void>) =>
  (await managerWith(pip)).installOverlay('cu132', RUNTIME, () => {}, '2.1.2');

/** Every state a pack folder of PixlStash's own can be in. */
const OWN_PACKS: [string, string[]][] = [
  ['a finished install', ['OVERLAY.json', 'constraints.txt', 'torch/old.py']],
  ['an install that pip did not finish', ['constraints.txt', 'torch/old.py']],
  ['an install stopped before its first file', []],
];

describe('an install, a removal and a move only delete a pack folder PixlStash made', () => {
  it("a folder of the user's own with a pack's name stays, and the message says so", async (t) => {
    const folder = setUp(t);
    const { moveDir } = await import('../src/backend/BackendManager');
    const own = folder('backends/cu132', ['thesis/notes.txt']);
    const pack = folder('elsewhere/cu132', ['OVERLAY.json', 'constraints.txt']);
    const refusal = (e: Error) => e.message.startsWith(`${own} already exists, and PixlStash does not recognise it`);

    await assert.rejects(install(), refusal);
    await assert.rejects(moveDir(pack, own), refusal);
    await assert.rejects((await managerWith()).remove('cu132'), refusal);
    assert.deepEqual(readdirSync(own), ['thesis']);
    assert.ok(existsSync(join(own, 'thesis', 'notes.txt')), 'the file must stay');
    assert.ok(existsSync(join(pack, 'OVERLAY.json')), 'the pack that could not move must stay');
  });

  for (const [state, files] of OWN_PACKS) {
    it(`${state} is replaced by an install and by a move, and can be removed`, async (t) => {
      const folder = setUp(t);
      const { moveDir } = await import('../src/backend/BackendManager');
      const dir = folder('backends/cu132', files);
      await install();
      assert.deepEqual(readdirSync(dir).sort(), ['OVERLAY.json', 'constraints.txt']);

      const target = folder('elsewhere/cu132', files);
      await moveDir(dir, target);
      assert.ok(!existsSync(dir));
      assert.deepEqual(readdirSync(target).sort(), ['OVERLAY.json', 'constraints.txt']);

      folder('backends/cu132', files);
      await (await managerWith()).remove('cu132');
      assert.ok(!existsSync(dir));
    });
  }

  it('an install that fails can be started again', async (t) => {
    const folder = setUp(t);
    const dir = folder('backends/cu132', []);
    const stopped = install(async () => {
      writeFileSync(join(dir, 'torch.whl'), 'half');
      throw new Error('pip was stopped');
    });
    await assert.rejects(stopped, /pip was stopped/);
    await install();
    assert.deepEqual(readdirSync(dir).sort(), ['OVERLAY.json', 'constraints.txt']);
  });

  it(
    'a delete that stops half-way can be started again, and leaves no pack that counts as installed',
    { skip: process.platform === 'win32' || process.getuid?.() === 0 },
    async (t) => {
      const folder = setUp(t);
      const dir = folder('backends/cu132', ['OVERLAY.json', 'constraints.txt', 'torch/old.py']);
      chmodSync(join(dir, 'torch'), 0o500); // its file cannot be deleted
      t.after(() => existsSync(join(dir, 'torch')) && chmodSync(join(dir, 'torch'), 0o700));
      const manager = await managerWith();

      await assert.rejects(manager.remove('cu132'), /EACCES/);
      assert.equal(await manager.isInstalled('cu132'), false);
      chmodSync(join(dir, 'torch'), 0o700);
      await install();
      assert.deepEqual(readdirSync(dir).sort(), ['OVERLAY.json', 'constraints.txt']);
    },
  );

  it('a move to another drive that stops half-way can be started again', async (t) => {
    const folder = setUp(t);
    const { moveDir } = await import('../src/backend/BackendManager');
    const from = folder('backends/cu132', ['OVERLAY.json', 'constraints.txt', 'torch/old.py']);
    const to = join(userData, 'drive', 'cu132');
    const { cp, rename } = fsp;
    mock.method(fsp, 'rename', async (a: string, b: string) => {
      if (a === from) throw Object.assign(new Error('cross-device link'), { code: 'EXDEV' });
      return rename(a, b);
    });
    let copied: string[] = [];
    const copy = mock.method(fsp, 'cp', async () => {
      mkdirSync(join(to, 'torch'), { recursive: true });
      copied = readdirSync(to);
      throw new Error('no space left on device');
    });
    await assert.rejects(moveDir(from, to), /no space left/);
    assert.ok(copied.includes('constraints.txt'), 'a copy must be known as a pack from its first file');
    assert.ok(!existsSync(to), 'the partial copy goes');
    assert.ok(existsSync(join(from, 'torch', 'old.py')), 'the pack stays');

    copy.mock.mockImplementation(cp as never);
    await moveDir(from, to);
    assert.ok(!existsSync(from));
    assert.deepEqual(readdirSync(to).sort(), ['OVERLAY.json', 'constraints.txt', 'torch']);
  });

  it('a pack folder that is a link loses the link, not the files behind it', async (t) => {
    const folder = setUp(t);
    const files = folder('big-drive/cu132', ['OVERLAY.json', 'constraints.txt', 'torch/old.py']);
    symlinkSync(files, join(folder('backends', []), 'cu132'), 'junction');
    await (await managerWith()).remove('cu132');
    assert.ok(!existsSync(join(userData, 'backends', 'cu132')));
    assert.deepEqual(readdirSync(files).sort(), ['OVERLAY.json', 'constraints.txt', 'torch']);
  });
});

describe('a saved GPU setting is replaced in one step', () => {
  /** Save over an existing setting, and read the old file through a second name for it. */
  async function replace(file: string, save: () => void | Promise<void>) {
    const path = join(userData, file);
    writeFileSync(path, 'old');
    linkSync(path, `${path}.before`);
    await save();
    return { now: JSON.parse(readFileSync(path, 'utf8')), before: readFileSync(`${path}.before`, 'utf8') };
  }

  it('the pack in use, and the folder the packs are in', async (t) => {
    setUp(t);
    const manager = await managerWith();
    const { setBackendsRoot } = await import('../src/config');
    const dir = join(userData, 'drive');

    // Written in place, a full disk or a crash leaves a file nobody can read,
    // and the app then starts without the pack.
    assert.deepEqual(await replace('active-accel.json', () => manager.setActiveAccel('cu132')), {
      now: { accel: 'cu132' },
      before: 'old',
    });
    assert.deepEqual(await replace('backends-location.json', () => setBackendsRoot(dir)), {
      now: { dir },
      before: 'old',
    });
  });
});
