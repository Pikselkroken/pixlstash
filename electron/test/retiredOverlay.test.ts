import assert from 'node:assert/strict';
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import Module from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, beforeEach, describe, it, mock } from 'node:test';

/**
 * Under plain node `require('electron')` is the path of the Electron binary, so
 * `app` is undefined. Stand in what the overlay paths read: every app path is
 * one temporary directory, so the active-accelerator state and the overlays
 * (`<dir>/backends/<accel>`) both live under it, on every platform.
 */
const dir = mkdtempSync(join(tmpdir(), 'retired-overlay-'));
const electronId = require.resolve('electron');
const stub = new Module(electronId);
stub.exports = { app: { isPackaged: true, getPath: () => dir } };
require.cache[electronId] = stub;
Object.defineProperty(process, 'resourcesPath', { value: join(dir, 'resources'), configurable: true });

// Required after the stub, not imported, so config.ts binds to the stub: an
// import statement would be hoisted above it.
const { BackendManager } = require('../src/backend/BackendManager') as typeof import('../src/backend/BackendManager');
const config = require('../src/config') as typeof import('../src/config');

after(() => rmSync(dir, { recursive: true, force: true }));

/** Write a fake overlay with an install marker and one file. */
function fakeOverlay(accel: 'cu132' | 'rocm'): string {
  const overlay = config.overlayDir(accel);
  mkdirSync(join(overlay, 'torch'), { recursive: true });
  writeFileSync(join(overlay, 'torch', '__init__.py'), '# payload\n');
  writeFileSync(config.overlayMarkerPath(accel), JSON.stringify({ accel, torch: '2.10.0+rocm7.1' }));
  return overlay;
}

/** The accelerator the state file names, read as the file holds it. */
function storedActive(): string | null {
  try {
    return JSON.parse(readFileSync(config.activeAccelPath(), 'utf8')).accel;
  } catch {
    return null;
  }
}

describe('a retired overlay with nothing to replace it (rocm)', () => {
  beforeEach(() => {
    rmSync(join(dir, 'backends'), { recursive: true, force: true });
    rmSync(config.activeAccelPath(), { force: true });
  });

  it('is never launched, even while the state file still names it', async () => {
    fakeOverlay('rocm');
    writeFileSync(config.activeAccelPath(), JSON.stringify({ accel: 'rocm' }));

    assert.equal(await new BackendManager().getActiveAccel(), null);
  });

  it('is switched off and deleted at start-up, leaving another overlay alone', async () => {
    const rocm = fakeOverlay('rocm');
    const cu132 = fakeOverlay('cu132');
    writeFileSync(config.activeAccelPath(), JSON.stringify({ accel: 'rocm' }));
    const log = mock.method(console, 'log', () => {});
    try {
      assert.deepEqual(await new BackendManager().retireUnreplaced(), ['rocm']);
    } finally {
      log.mock.restore();
    }

    assert.equal(existsSync(rocm), false, 'the rocm overlay is deleted');
    assert.equal(storedActive(), null, 'and no longer active');
    assert.equal(existsSync(config.overlayMarkerPath('cu132')), true, 'cu132 is not touched');
    assert.equal(existsSync(join(cu132, 'torch', '__init__.py')), true);
  });

  it('leaves the active state alone when it names another overlay', async () => {
    fakeOverlay('rocm');
    writeFileSync(config.activeAccelPath(), JSON.stringify({ accel: 'cu132' }));
    const log = mock.method(console, 'log', () => {});
    try {
      await new BackendManager().retireUnreplaced();
    } finally {
      log.mock.restore();
    }
    assert.equal(storedActive(), 'cu132');
  });

  it('leaves a rocm folder without the install marker alone', async () => {
    // The overlay folder can be one the owner picked, so this may be theirs.
    const folder = config.overlayDir('rocm');
    mkdirSync(folder, { recursive: true });
    writeFileSync(join(folder, 'notes.txt'), 'mine\n');
    assert.deepEqual(await new BackendManager().retireUnreplaced(), []);
    assert.equal(readFileSync(join(folder, 'notes.txt'), 'utf8'), 'mine\n');
  });

  it('does nothing, and does not throw, when there is no rocm overlay', async () => {
    assert.deepEqual(await new BackendManager().retireUnreplaced(), []);
  });

  it('cannot be switched back on', async () => {
    await assert.rejects(
      new BackendManager().setActiveAccel('rocm'),
      /no longer offered; PixlStash runs on the built-in runtime instead/,
    );
    assert.equal(storedActive(), null, 'the refusal writes nothing');
  });
});

describe('an overlay written while PixlStash ran PyTorch', () => {
  it(
    'loses its torch on the first launch of a newer app, and keeps its GPU stack',
    // The bundled interpreter is stood in by a shell script.
    { skip: process.platform === 'win32' },
    async () => {
      // `pip freeze` of the new bundle: no torch, a newer typing_extensions.
      const python = join(dir, 'resources', 'python', 'bin', 'python3');
      mkdirSync(join(python, '..'), { recursive: true });
      writeFileSync(python, "#!/bin/sh\nprintf 'onnxruntime==1.24.3\\ntyping_extensions==4.16.0\\n'\n");
      chmodSync(python, 0o755);

      const overlay = config.overlayDir('cu132');
      rmSync(overlay, { recursive: true, force: true });
      const dists: Record<string, { version: string; files: string[] }> = {
        torch: { version: '2.13.0+cu132', files: ['torch/__init__.py', 'torch/lib/libc10.so'] },
        triton: { version: '3.5.0', files: ['triton/__init__.py'] },
        onnxruntime_gpu: { version: '1.32.0', files: ['onnxruntime/__init__.py'] },
        nvidia_cublas: { version: '13.1.0.3', files: ['nvidia/cublas/lib/libcublas.so.13'] },
        typing_extensions: { version: '4.15.0', files: ['typing_extensions.py'] },
      };
      for (const [name, { version, files }] of Object.entries(dists)) {
        const info = join(overlay, `${name}-${version}.dist-info`);
        mkdirSync(info, { recursive: true });
        for (const rel of files) {
          mkdirSync(join(overlay, rel, '..'), { recursive: true });
          writeFileSync(join(overlay, rel), '# payload\n');
        }
        writeFileSync(join(info, 'RECORD'), files.map((f) => `${f},sha256=x,1`).join('\n') + '\n');
      }
      // The marker an older app wrote: a torch version, no onnxruntime-gpu one.
      writeFileSync(
        config.overlayMarkerPath('cu132'),
        JSON.stringify({ accel: 'cu132', torch: '2.13.0+cpu', installedAt: 'x', appVersion: '2.0.0' }),
      );

      const log = mock.method(console, 'log', () => {});
      let repaired: boolean;
      try {
        repaired = await new BackendManager().repairIfStale('cu132', '2.1.0');
      } finally {
        log.mock.restore();
      }

      assert.equal(repaired, true);
      assert.equal(existsSync(join(overlay, 'torch')), false, 'torch is gone');
      assert.equal(existsSync(join(overlay, 'triton')), false, 'triton is gone');
      assert.equal(existsSync(join(overlay, 'typing_extensions.py')), false, 'the duplicate is gone');
      assert.equal(existsSync(join(overlay, 'onnxruntime', '__init__.py')), true);
      assert.equal(existsSync(join(overlay, 'nvidia', 'cublas', 'lib', 'libcublas.so.13')), true);
      const marker = JSON.parse(readFileSync(config.overlayMarkerPath('cu132'), 'utf8'));
      assert.equal(marker.appVersion, '2.1.0', 'a second launch does not repeat the repair');
    },
  );
});

describe('backendDevice', () => {
  it('starts the CPU runtime on an AMD host with auto, so JoyCaption finds the GPU', () => {
    assert.equal(config.backendDevice('cpu', ['rocm', 'cpu']), 'auto');
  });

  it('starts the CPU runtime with cpu where there is no AMD GPU', () => {
    assert.equal(config.backendDevice('cpu', ['cpu']), 'cpu');
    assert.equal(config.backendDevice('cpu', ['cu132', 'cpu']), 'cpu');
  });

  it('starts the AMD overlay with cuda, and the CPU runtime beside it with auto', () => {
    assert.equal(config.backendDevice('migraphx', ['migraphx', 'rocm', 'cpu']), 'cuda');
    assert.equal(config.backendDevice('cpu', ['migraphx', 'rocm', 'cpu']), 'auto');
  });

  it('starts an NVIDIA overlay with cuda and Metal with auto', () => {
    assert.equal(config.backendDevice('cu132', ['cu132', 'cpu']), 'cuda');
    assert.equal(config.backendDevice('cu132', ['cu132', 'rocm', 'cpu']), 'cuda');
    assert.equal(config.backendDevice('metal', ['metal', 'cpu']), 'auto');
  });
});

describe('rocmLibraryDir', () => {
  const both = (dir: string) => (path: string) =>
    config.ROCM_LIBRARIES.some((name) => path === join(dir, 'lib', name));

  it('finds ROCm 7 under /opt/rocm, or where ROCM_PATH says', () => {
    assert.equal(config.rocmLibraryDir({}, both('/opt/rocm')), join('/opt/rocm', 'lib'));
    assert.equal(config.rocmLibraryDir({ ROCM_PATH: '/srv/rocm-7.1' }, both('/srv/rocm-7.1')), join('/srv/rocm-7.1', 'lib'));
    assert.equal(config.rocmLibraryDir({ ROCM_PATH: '/srv/rocm-7.1' }, both('/opt/rocm')), null);
  });

  it('ignores a relative ROCM_PATH or one with a colon, which would put unchecked folders on the library path', () => {
    assert.equal(config.rocmLibraryDir({ ROCM_PATH: 'rocm' }, both('rocm')), null);
    assert.equal(config.rocmLibraryDir({ ROCM_PATH: 'rocm' }, both('/opt/rocm')), join('/opt/rocm', 'lib'));
    assert.equal(config.rocmLibraryDir({ ROCM_PATH: '/a:/b' }, both('/a:/b')), null);
  });

  it('needs MIGraphX and ROCm 7 HIP both', () => {
    for (const name of config.ROCM_LIBRARIES) {
      const only = (path: string) => path === join('/opt/rocm', 'lib', name);
      assert.equal(config.rocmLibraryDir({}, only), null, `${name} alone is not enough`);
    }
  });
});
