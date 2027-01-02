import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { BackendManager, buildOverlayPipArgs } from '../src/backend/BackendManager';
import { ACCEL_LABELS, ORT_GPU_PIN, RuntimeInfo, TORCH_INDEX, overlayDownloadGb } from '../src/config';

/** A bundled runtime whose torch matches what the rocm7.1 index publishes. */
const ROCM_RUNTIME: RuntimeInfo = {
  accel: 'cpu',
  torch: '2.10.0+cpu',
  torchvision: '0.25.0+cpu',
  onnxruntime: '1.20.0',
};

/** Find the value immediately following a flag in an args array. */
function flagValue(args: string[], flag: string): string | undefined {
  const i = args.indexOf(flag);
  return i >= 0 ? args[i + 1] : undefined;
}

describe('buildOverlayPipArgs — rocm overlay', () => {
  it('uses the hardcoded rocm7.1 index-url and exact-pins torch 2.10.0', () => {
    // torch 2.10.0 exists on the rocm7.1 index (cp310-cp314 manylinux_2_28_x86_64),
    // so the exact-match branch fires, not the lagging-index fallback.
    const { args, usedFallback } = buildOverlayPipArgs(
      'rocm',
      ROCM_RUNTIME,
      '/tmp/overlay/constraints.txt',
      '/tmp/overlay',
      ['2.10.0', '2.9.1', '2.9.0'],
      undefined,
    );

    assert.equal(usedFallback, false, 'exact match must not trigger the lagging-index fallback');
    assert.equal(
      flagValue(args, '--index-url'),
      'https://download.pytorch.org/whl/rocm7.1',
      'index-url must be the hardcoded TORCH_INDEX.rocm entry',
    );
    // Exact public-version pin, local "+cpu" tag stripped.
    assert.ok(args.includes('torch==2.10.0'), 'torch must be exact-pinned to 2.10.0');
    assert.ok(args.includes('torchvision==0.25.0'), 'torchvision exact-pinned to bundled version');
    // The index-url is exactly the one from config — never caller-derived.
    assert.equal(flagValue(args, '--index-url'), TORCH_INDEX.rocm);
  });

  it('rocm is CPU-ORT, so no onnxruntime-gpu pin is added', () => {
    const { args } = buildOverlayPipArgs('rocm', ROCM_RUNTIME, 'c.txt', 'd', ['2.10.0'], undefined);
    assert.ok(!args.some((a) => a.startsWith('onnxruntime')), 'rocm reuses bundled CPU ORT');
  });

  it('falls back to the index newest only when the exact torch is absent', () => {
    const { args, usedFallback } = buildOverlayPipArgs(
      'rocm',
      ROCM_RUNTIME,
      'c.txt',
      'd',
      ['2.9.1', '2.9.0'], // 2.10.0 not published on the index
      undefined,
    );
    assert.equal(usedFallback, true);
    assert.ok(args.includes('torch==2.9.1'), 'falls back to the index newest');
    assert.ok(args.includes('torchvision'), 'lets pip pick the matching torchvision');
    assert.ok(!args.includes('torchvision==0.25.0'), 'no exact torchvision pin in fallback');
  });

  it('cu132 overlay pins onnxruntime-gpu to its CUDA generation, NOT the bundle version', () => {
    const { args } = buildOverlayPipArgs(
      'cu132',
      { accel: 'cpu', torch: '2.13.0+cpu', torchvision: '0.28.0+cpu', onnxruntime: '1.24.3' },
      'c.txt',
      'd',
      ['2.15.0', '2.14.1', '2.13.0'],
      undefined,
    );
    assert.equal(flagValue(args, '--index-url'), 'https://download.pytorch.org/whl/cu132');
    // The point of the cu132 move (#2755): the index publishes the bundled torch,
    // so the overlay runs the torch CI tests instead of the index's fallback.
    assert.ok(args.includes('torch==2.13.0') && args.includes('torchvision==0.28.0'));
    // Regression for the 2026-07-20 incident: inheriting the bundle's ORT version
    // ignores the CUDA-flavor axis (PyPI serves one CUDA generation per release),
    // and the wrong generation cannot load its CUDA provider. The pin must be a
    // CUDA 13 build (1.27+), from ORT_GPU_PIN.
    assert.equal(ORT_GPU_PIN.cu132, '1.32.0', 'cu132 pin is the verified CUDA-13 PyPI build');
    // With the extra: torch's Linux wheel does not bring libcurand, and ORT's
    // CUDA provider cannot load without it.
    assert.ok(
      args.includes(`onnxruntime-gpu[cuda]==${ORT_GPU_PIN.cu132}`),
      "uses the per-accel CUDA-generation pin, with ORT's own CUDA libraries",
    );
    assert.ok(
      !args.some((a) => a.startsWith('onnxruntime-gpu') && a.endsWith('==1.24.3')),
      "the bundle's onnxruntime version must NOT leak into the gpu package pin",
    );
  });

  it('refuses to install the retired cu128 overlay and names its replacement', async () => {
    const info: RuntimeInfo = { accel: 'cpu', torch: '2.13.0+cpu', torchvision: '0.28.0+cpu', onnxruntime: '1.24.3' };
    await assert.rejects(
      new BackendManager().installOverlay('cu128', info, () => {}, '0.0.0'),
      (e: Error) => e.message.endsWith(`is no longer installed; install ${ACCEL_LABELS.cu132} instead`),
    );
  });

  it('a corporate pip mirror becomes --extra-index-url, never the primary GPU index', () => {
    const { args } = buildOverlayPipArgs(
      'rocm',
      ROCM_RUNTIME,
      'c.txt',
      'd',
      ['2.10.0'],
      'https://mirror.corp/simple',
    );
    // GPU index stays primary; the mirror is only an extra fallback index.
    assert.equal(flagValue(args, '--index-url'), TORCH_INDEX.rocm);
    assert.equal(flagValue(args, '--extra-index-url'), 'https://mirror.corp/simple');
  });
});

describe('filterConstraintsFreeze', () => {
  // Regression for the 2026-07-20 live failure: the bundled env froze
  // setuptools==83.0.0 while the CUDA torch wheels declare `setuptools<82`,
  // making every overlay install ResolutionImpossible. Build tooling must
  // never appear in the constraints.
  it('drops build tooling (setuptools/pip/wheel) so torch metadata cannot conflict', async () => {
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

  it('drops overlay-owned dists, direct references, and option/comment lines', async () => {
    const { filterConstraintsFreeze } = await import('../src/backend/BackendManager');
    const frozen = [
      'torch==2.13.0+cpu',
      'torchvision==0.28.0+cpu',
      'onnxruntime==1.27.0',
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

describe('overlayDownloadGb', () => {
  it('gives each card and system its own size', () => {
    assert.equal(overlayDownloadGb('cu132', 'win32'), 2.5);
    assert.equal(overlayDownloadGb('cu132', 'linux'), 3.5);
    assert.equal(overlayDownloadGb('rocm', 'linux'), 6);
  });
});
