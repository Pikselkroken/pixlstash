import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { describe, it } from 'node:test';
import { overlayDllDirs, rocmLibraryPath } from '../src/backend/ServerProcess';

describe('overlayDllDirs — a Windows overlay hands torch its CUDA DLLs', () => {
  it('lists each nvidia folder that holds DLLs once, and nothing else', () => {
    const overlay = mkdtempSync(join(tmpdir(), 'overlay-dlls-'));
    try {
      for (const file of [
        // The layout of torch 2.16.0+cu132's Windows dependencies.
        'nvidia/cu13/bin/x86_64/cudart64_13.dll',
        'nvidia/cu13/bin/x86_64/cublas64_13.dll',
        'nvidia/cudnn/bin/cudnn64_9.dll',
        'nvidia/cu13/include/cuda.h',
        // torch adds its own lib folder itself.
        'torch/lib/torch_cuda.dll',
      ]) {
        const path = join(overlay, file);
        mkdirSync(dirname(path), { recursive: true });
        writeFileSync(path, '');
      }
      assert.deepEqual(overlayDllDirs(overlay), [
        join(overlay, 'nvidia', 'cu13', 'bin', 'x86_64'),
        join(overlay, 'nvidia', 'cudnn', 'bin'),
      ]);
    } finally {
      rmSync(overlay, { recursive: true, force: true });
    }
  });

  it('finds nothing in an overlay without nvidia wheels', () => {
    const overlay = mkdtempSync(join(tmpdir(), 'overlay-dlls-'));
    try {
      assert.deepEqual(overlayDllDirs(overlay), []);
    } finally {
      rmSync(overlay, { recursive: true, force: true });
    }
  });
});

describe('rocmLibraryPath — the AMD overlay finds ROCm\'s libraries', () => {
  const migraphx = (overlay: string) => (path: string) =>
    path === join(overlay, 'onnxruntime', 'capi', 'libonnxruntime_providers_migraphx.so');

  it('puts ROCm\'s library folder first for the AMD overlay', () => {
    assert.equal(rocmLibraryPath('/o', undefined, '/opt/rocm/lib', migraphx('/o')), '/opt/rocm/lib');
    assert.equal(rocmLibraryPath('/o', '/usr/local/lib', '/opt/rocm/lib', migraphx('/o')), '/opt/rocm/lib:/usr/local/lib');
  });

  it('leaves the variable alone for another overlay, no overlay, or no ROCm', () => {
    assert.equal(rocmLibraryPath('/o', '/x', '/opt/rocm/lib', () => false), undefined);
    assert.equal(rocmLibraryPath(null, '/x', '/opt/rocm/lib', () => true), undefined);
    assert.equal(rocmLibraryPath('/o', '/x', null, migraphx('/o')), undefined);
  });
});
