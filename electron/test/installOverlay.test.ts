import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, it } from 'node:test';
import { BackendManager, buildOverlayPipArgs } from '../src/backend/BackendManager';
import * as config from '../src/config';
import { ACCEL_LABELS, ORT_GPU_CUDA_PINS, ORT_GPU_PIN } from '../src/config';

/** Find the value immediately following a flag in an args array. */
function flagValue(args: string[], flag: string): string | undefined {
  const i = args.indexOf(flag);
  return i >= 0 ? args[i + 1] : undefined;
}

describe('buildOverlayPipArgs', () => {
  it('installs only onnxruntime-gpu with its CUDA extras, from PyPI', () => {
    const args = buildOverlayPipArgs('cu132', '/tmp/overlay/constraints.txt', '/tmp/overlay', undefined);

    // The overlay exists only to give ONNX Runtime the GPU: one requirement,
    // whose cuda and cudnn extras bring the CUDA libraries into nvidia/.
    const requirements = args.filter((a) => /^[a-z]/i.test(a) && a.includes('=='));
    assert.deepEqual(requirements, [
      `onnxruntime-gpu[cuda,cudnn]==${ORT_GPU_PIN.cu132}`,
      ...(ORT_GPU_CUDA_PINS.cu132 ?? []),
    ]);
    assert.ok(!args.some((a) => /torch/i.test(a)), `no PyTorch in the overlay: ${args.join(' ')}`);
    assert.ok(args.includes('--only-binary=:all:'), 'wheels only, no build code from a source package');
    // PyPI, named explicitly so a pip config file cannot choose another index.
    assert.equal(flagValue(args, '--index-url'), 'https://pypi.org/simple');
    assert.ok(!args.includes('--extra-index-url'), 'there is no second index');
    assert.equal(flagValue(args, '--target'), '/tmp/overlay');
    assert.equal(flagValue(args, '-c'), '/tmp/overlay/constraints.txt');
  });

  it('pins onnxruntime-gpu to its CUDA generation, NOT the bundle version', () => {
    // Regression for the 2026-07-20 incident: inheriting the bundle's ORT version
    // ignores the CUDA-flavor axis (PyPI serves one CUDA generation per release),
    // and the wrong generation cannot load its CUDA provider. The pin must be a
    // CUDA 13 build (1.27+), from ORT_GPU_PIN.
    const args = buildOverlayPipArgs('cu132', 'c.txt', 'd', undefined);
    assert.equal(ORT_GPU_PIN.cu132, '1.32.0', 'cu132 pin is the verified CUDA-13 PyPI build');
    assert.ok(args.includes('onnxruntime-gpu[cuda,cudnn]==1.32.0'), 'uses the per-accel CUDA-generation pin');
    assert.ok(
      !args.some((a) => a.startsWith('onnxruntime-gpu') && a.endsWith('==1.24.3')),
      "the bundle's onnxruntime version must NOT leak into the gpu package pin",
    );
  });

  it('pins every CUDA wheel the extras bring to one exact build', () => {
    const pins = ORT_GPU_CUDA_PINS.cu132 ?? [];
    const args = buildOverlayPipArgs('cu132', 'c.txt', 'd', undefined);
    // The extras' own ranges, and the unranged cuBLAS and nvJitLink, would
    // otherwise take whatever NVIDIA last published.
    for (const wheel of [
      'nvidia-cublas',
      'nvidia-cuda-nvrtc',
      'nvidia-cuda-runtime',
      'nvidia-cudnn-cu13',
      'nvidia-cufft',
      'nvidia-curand',
      'nvidia-nvjitlink',
    ]) {
      const pin = pins.find((p) => p.startsWith(`${wheel}==`));
      assert.ok(pin, `${wheel} is pinned`);
      assert.ok(args.includes(pin), `${pin} reaches pip`);
    }
    for (const pin of pins) assert.match(pin, /^nvidia-[a-z0-9-]+==\d+(\.\d+)+(\.\*)?$/, pin);
  });

  it('refuses to install an accelerator without CUDA wheel pins', () => {
    const saved = ORT_GPU_CUDA_PINS.cu132;
    delete ORT_GPU_CUDA_PINS.cu132;
    try {
      assert.throws(() => buildOverlayPipArgs('cu132', 'c.txt', 'd', undefined), /No CUDA wheel pins/);
    } finally {
      ORT_GPU_CUDA_PINS.cu132 = saved;
    }
  });

  it('a corporate pip mirror replaces PyPI as the one index', () => {
    const args = buildOverlayPipArgs('cu132', 'c.txt', 'd', 'https://mirror.corp/simple');
    assert.equal(flagValue(args, '--index-url'), 'https://mirror.corp/simple');
    assert.ok(!args.includes('--extra-index-url'));
    // The mirror chooses where the package comes from, never which package.
    assert.ok(args.includes(`onnxruntime-gpu[cuda,cudnn]==${ORT_GPU_PIN.cu132}`));
  });

  it('installs only onnxruntime-migraphx for an AMD GPU, from PyPI', () => {
    const args = buildOverlayPipArgs('migraphx', '/tmp/overlay/constraints.txt', '/tmp/overlay', undefined);
    const requirements = args.filter((a) => /^[a-z]/i.test(a) && a.includes('=='));
    // ROCm's libraries come from the system: no CUDA or other wheels.
    assert.deepEqual(requirements, [`onnxruntime-migraphx==${ORT_GPU_PIN.migraphx}`]);
    assert.ok(args.includes('--only-binary=:all:'), 'wheels only, no build code from a source package');
    assert.match(ORT_GPU_PIN.migraphx ?? '', /^\d+\.\d+\.\d+$/);
    assert.equal(flagValue(args, '--index-url'), 'https://pypi.org/simple');
    assert.ok(!args.includes('--extra-index-url'), 'there is no second index');
    assert.equal(flagValue(args, '--target'), '/tmp/overlay');
    assert.equal(flagValue(args, '-c'), '/tmp/overlay/constraints.txt');
  });

  it('has nothing to install for rocm, which uses the bundled CPU onnxruntime', () => {
    assert.throws(() => buildOverlayPipArgs('rocm', 'c.txt', 'd', undefined), /rocm has no GPU package/);
    assert.throws(() => buildOverlayPipArgs('cpu', 'c.txt', 'd', undefined), /cpu has no GPU package/);
  });

  it('keeps no PyTorch index anywhere in the config', () => {
    assert.equal((config as Record<string, unknown>).TORCH_INDEX, undefined);
  });
});

describe('installOverlay refuses a retired accelerator', () => {
  it('names the replacement for the retired cu128 overlay', async () => {
    await assert.rejects(
      new BackendManager().installOverlay('cu128', () => {}, '0.0.0'),
      (e: Error) => e.message.endsWith(`is no longer installed; install ${ACCEL_LABELS.cu132} instead`),
    );
  });

  it('points rocm at the built-in runtime, as nothing replaces it', async () => {
    await assert.rejects(
      new BackendManager().installOverlay('rocm', () => {}, '0.0.0'),
      (e: Error) =>
        e.message === `${ACCEL_LABELS.rocm} is no longer installed; PixlStash runs on the built-in runtime instead`,
    );
  });
});

describe('installOverlay for an AMD GPU', () => {
  it('refuses without ROCm 7 and MIGraphX, before anything is downloaded', async () => {
    const empty = mkdtempSync(join(tmpdir(), 'no-rocm-'));
    const saved = process.env.ROCM_PATH;
    process.env.ROCM_PATH = empty;
    let pipRan = false;
    try {
      const manager = new BackendManager();
      Object.assign(manager, {
        runPip: async () => {
          pipRan = true;
        },
      });
      await assert.rejects(
        manager.installOverlay('migraphx', () => {}, '0.0.0'),
        (e: Error) => e.message.startsWith(`${ACCEL_LABELS.migraphx} needs ROCm 7 with MIGraphX installed first`),
      );
      assert.equal(pipRan, false, 'nothing is downloaded');
    } finally {
      if (saved === undefined) delete process.env.ROCM_PATH;
      else process.env.ROCM_PATH = saved;
      rmSync(empty, { recursive: true, force: true });
    }
  });
});

describe('filterConstraintsFreeze', () => {
  // Regression for the 2026-07-20 live failure: the bundled env froze
  // setuptools==83.0.0 while the CUDA torch wheels the overlay then installed
  // declared `setuptools<82`, making every overlay install ResolutionImpossible.
  // Build tooling must never appear in the constraints.
  it('drops build tooling (setuptools/pip/wheel) so package metadata cannot conflict', async () => {
    const { filterConstraintsFreeze } = await import('../src/backend/BackendManager');
    const frozen = [
      'numpy==2.4.4',
      'setuptools==83.0.0',
      'pip==25.1',
      'wheel==0.45.0',
      'pillow==12.3.0',
    ].join('\n');
    assert.equal(filterConstraintsFreeze(frozen), 'numpy==2.4.4\npillow==12.3.0\n');
  });

  it('drops the onnxruntime the overlay replaces, direct references, and option/comment lines', async () => {
    const { filterConstraintsFreeze } = await import('../src/backend/BackendManager');
    const frozen = [
      'onnxruntime==1.27.0',
      'onnxruntime-gpu==1.32.0',
      'onnxruntime-migraphx==1.27.1',
      'pixlstash @ file:///build/pixlstash-1.7.0-py3-none-any.whl',
      '-e /some/editable',
      '# a comment',
      'jinja2==3.1.6',
    ].join('\n');
    assert.equal(filterConstraintsFreeze(frozen), 'jinja2==3.1.6\n');
  });

  it('does not over-drop packages that merely start with a dropped name', async () => {
    const { filterConstraintsFreeze } = await import('../src/backend/BackendManager');
    // e.g. "pipdeptree" / "wheel-filename" must survive the pip/wheel drop.
    const frozen = ['pipdeptree==2.23.0', 'wheel-filename==1.4.0', 'setuptools-scm==8.1.0'].join('\n');
    assert.equal(
      filterConstraintsFreeze(frozen),
      'pipdeptree==2.23.0\nwheel-filename==1.4.0\nsetuptools-scm==8.1.0\n',
    );
  });
});
