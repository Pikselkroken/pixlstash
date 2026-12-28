import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, it } from 'node:test';
import {
  anyCardRunsCuda13,
  detectHardware,
  driverRunsCuda13,
  gpuUpgrades,
  Hardware,
} from '../src/backend/HardwareDetector';
import { ACCEL_LABELS } from '../src/config';

/**
 * These tests run on whatever the CI box is — they must not depend on a real
 * nvidia-smi / rocminfo / AMD PCI device being present. We only assert the
 * forced-accel injection contract, which holds regardless of what the real
 * probes return (they fail closed to "not detected" on a box without the tools).
 */
describe('detectHardware forced-accel injection', () => {
  it('injects a forced GPU accelerator and sets a synthetic gpuName', async () => {
    const hw = await detectHardware('cu132');
    assert.ok(hw.accelerators.includes('cu132'), 'forced cu132 must be available');
    // CPU stays the universal fallback at the end of the list.
    assert.equal(hw.accelerators.at(-1), 'cpu');
    // gpuName is set: either the real probe's name, or our synthetic label.
    assert.ok(hw.gpuName, 'a forced GPU should yield a gpuName');
  });

  it('sets a synthetic "[forced]" gpuName when no real GPU probe supplied a name', async () => {
    const hw = await detectHardware('rocm');
    assert.ok(hw.accelerators.includes('rocm'), 'forced rocm must be injected regardless of probes');
    // gpuName precedence intentionally matches the existing rocm logic
    // (`gpuName = gpuName ?? …`): a real probe (e.g. an NVIDIA card on this box)
    // keeps its name; only when nothing real was detected do we fall back to the
    // synthetic forced label. Assert the synthetic value's exact format whenever
    // it is the one in effect.
    if (hw.gpuName?.endsWith('[forced]')) {
      assert.equal(hw.gpuName, `${ACCEL_LABELS.rocm} [forced]`);
    } else {
      // A real GPU was probed: gpuName came from hardware, not our injection.
      assert.ok(hw.gpuName, 'a real probe must have supplied a non-empty gpuName');
    }
  });

  it('synthetic label format is "<ACCEL_LABELS value> [forced]" on a probe-free machine', async () => {
    // Force metal on a non-mac: no real probe sets a name for metal, and (unless
    // an NVIDIA/AMD GPU is present) gpuName is purely our synthetic injection.
    const hw = await detectHardware('metal');
    assert.ok(hw.accelerators.includes('metal'));
    if (hw.gpuName?.endsWith('[forced]')) {
      assert.equal(hw.gpuName, `${ACCEL_LABELS.metal} [forced]`);
    }
  });

  it('does not duplicate the accelerator if it is already detected', async () => {
    const hw = await detectHardware('rocm');
    const count = hw.accelerators.filter((a) => a === 'rocm').length;
    assert.equal(count, 1, 'rocm must appear exactly once even if forced + detected');
  });

  it('forcing cpu is a no-op (cpu is always present, exactly once)', async () => {
    const hw = await detectHardware('cpu');
    const count = hw.accelerators.filter((a) => a === 'cpu').length;
    assert.equal(count, 1);
    assert.equal(hw.accelerators.at(-1), 'cpu');
  });

  it('without an override, never injects a synthetic accelerator', async () => {
    const hw = await detectHardware(null);
    // Whatever is in the list came from a real probe; the synthetic "[forced]"
    // label must never appear.
    if (hw.gpuName) {
      assert.doesNotMatch(hw.gpuName, /\[forced\]/);
    }
    assert.ok(hw.accelerators.includes('cpu'));
  });

  it('keeps cpu last so the forced accel is preferred over the fallback', async () => {
    const hw = await detectHardware('cu132');
    const cuIdx = hw.accelerators.indexOf('cu132');
    const cpuIdx = hw.accelerators.indexOf('cpu');
    assert.ok(cuIdx >= 0 && cuIdx < cpuIdx, 'forced accel must rank ahead of cpu');
  });
});

describe('driverRunsCuda13', () => {
  it('offers CUDA 13 from the 580 driver branch up, Linux and Windows numbering alike', () => {
    assert.equal(driverRunsCuda13('615.71.09'), true);
    assert.equal(driverRunsCuda13('580.65.06'), true);
    assert.equal(driverRunsCuda13('581.57'), true);
  });

  it('withholds it on an older branch, where the CUDA 13 libraries cannot initialise CUDA', () => {
    assert.equal(driverRunsCuda13('570.133.07'), false);
    assert.equal(driverRunsCuda13('576.88'), false);
  });

  it('offers it when the version is unreadable rather than hiding the GPU', () => {
    assert.equal(driverRunsCuda13(undefined), true);
    assert.equal(driverRunsCuda13(''), true);
    assert.equal(driverRunsCuda13('[N/A]'), true);
  });
});

describe('anyCardRunsCuda13', () => {
  it('withholds the download when every card is older than compute capability 7.5', () => {
    assert.equal(anyCardRunsCuda13('6.1\n'), false); // GTX 10
    assert.equal(anyCardRunsCuda13('5.2\r\n7.0\r\n'), false); // GTX 900 and Titan V
  });

  it('offers it when one card is new enough, whichever nvidia-smi lists first', () => {
    assert.equal(anyCardRunsCuda13('7.5\n'), true);
    assert.equal(anyCardRunsCuda13('6.1\n12.0\n'), true);
  });

  it('offers it when the value is unreadable rather than hiding the GPU', () => {
    assert.equal(anyCardRunsCuda13(''), true);
    assert.equal(anyCardRunsCuda13('[N/A]\n'), true);
  });
});

describe('detectHardware on an NVIDIA card too old for CUDA 13', () => {
  // The probe runs whatever nvidia-smi is on PATH, so a script stands in for it.
  it('names the card but does not offer cu132', { skip: process.platform !== 'linux' }, async () => {
    const dir = mkdtempSync(join(tmpdir(), 'pixlstash-nvidia-smi-'));
    const path = process.env.PATH;
    try {
      writeFileSync(
        join(dir, 'nvidia-smi'),
        '#!/bin/sh\ncase "$1" in\n*compute_cap*) echo 6.1 ;;\n*) echo "NVIDIA GeForce GTX 1080, 580.65.06" ;;\nesac\n',
        { mode: 0o755 },
      );
      process.env.PATH = `${dir}:${path}`;
      const hw = await detectHardware(null, () => null, async () => null);
      assert.equal(hw.gpuName, 'NVIDIA GeForce GTX 1080');
      assert.deepEqual(hw.accelerators, ['cu128', 'cpu']);
      assert.deepEqual(gpuUpgrades(hw, 'cpu'), []);
    } finally {
      process.env.PATH = path;
      rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe('gpuUpgrades', () => {
  it('offers cu132 but never the retired cu128, even when it is forced', () => {
    const hw: Hardware = { os: 'linux', arch: 'x64', accelerators: ['cu132', 'cu128', 'cpu'] };
    assert.deepEqual(gpuUpgrades(hw, 'cpu'), ['cu132']);
  });

  it('never offers rocm, which is retired with nothing to replace it', () => {
    // RETIRED_ACCELS maps rocm to null, so a truthiness check would offer it.
    const hw: Hardware = { os: 'linux', arch: 'x64', accelerators: ['rocm', 'cpu'] };
    assert.deepEqual(gpuUpgrades(hw, 'cpu'), []);
  });
});

describe('detectHardware offers the AMD GPU download only with ROCm 7', () => {
  const amd = async () => 'AMD GPU (ROCm)';

  it('offers migraphx when ROCm 7 with MIGraphX is installed', { skip: process.arch !== 'x64' }, async () => {
    const hw = await detectHardware(null, () => '/opt/rocm/lib', amd);
    assert.deepEqual(
      hw.accelerators.filter((a) => a === 'migraphx' || a === 'rocm'),
      ['migraphx', 'rocm'],
    );
    assert.ok(gpuUpgrades(hw, 'cpu').includes('migraphx'));
    assert.ok(!gpuUpgrades(hw, 'cpu').includes('rocm'), 'the retired rocm is never offered');
  });

  it('offers nothing for an AMD GPU without ROCm, but still names the GPU', async () => {
    const hw = await detectHardware(null, () => null, amd);
    assert.ok(!hw.accelerators.includes('migraphx'));
    assert.ok(hw.accelerators.includes('rocm'));
    assert.ok(!gpuUpgrades(hw, 'cpu').includes('migraphx'));
  });

  it('offers nothing without an AMD GPU, whatever ROCm says', async () => {
    const hw = await detectHardware(null, () => '/opt/rocm/lib', async () => null);
    assert.ok(!hw.accelerators.includes('migraphx'));
    assert.ok(!hw.accelerators.includes('rocm'));
  });
});
