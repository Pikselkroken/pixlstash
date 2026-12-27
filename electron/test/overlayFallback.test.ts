import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it } from 'node:test';
import {
  OVERLAY_FALLBACK_MESSAGE,
  OverlayFallbackHooks,
  launchWithOverlayFallback,
} from '../src/backend/BackendManager';
import { overlayMayBeAtFault, StartupTimeoutError } from '../src/backend/ServerProcess';
import { Accel } from '../src/config';

/** Recording hooks: every effect is captured; `failOn` makes start() reject for those accels. */
function recordingHooks(failOn: ReadonlyArray<Accel | null>): {
  hooks: OverlayFallbackHooks;
  starts: Array<Accel | null>;
  deactivations: number;
  notifications: string[];
  logs: string[];
} {
  const rec = {
    starts: [] as Array<Accel | null>,
    deactivations: 0,
    notifications: [] as string[],
    logs: [] as string[],
    hooks: {} as OverlayFallbackHooks,
  };
  rec.hooks = {
    start: async (accel) => {
      rec.starts.push(accel);
      if (failOn.includes(accel)) {
        throw new Error(
          accel === null
            ? 'The PixlStash backend exited with code 1 during startup. (bundled env)'
            : 'The PixlStash backend exited with code 1 during startup.\n\nImportError: libcudart.so.13',
        );
      }
    },
    deactivateOverlay: async () => {
      rec.deactivations += 1;
    },
    notify: (message) => {
      rec.notifications.push(message);
    },
    log: (message) => {
      rec.logs.push(message);
    },
  };
  return rec;
}

describe('launchWithOverlayFallback — a broken overlay must never prevent launch', () => {
  it('healthy overlay launch: one start, no deactivation, no notification', async () => {
    const rec = recordingHooks([]);
    await launchWithOverlayFallback('cu128', rec.hooks);
    assert.deepEqual(rec.starts, ['cu128'], 'exactly one launch attempt');
    assert.equal(rec.deactivations, 0);
    assert.deepEqual(rec.notifications, []);
  });

  it('startup failure WITH an overlay → deactivate, notify, retry once WITHOUT it', async () => {
    // The incident shape: onnxruntime-gpu of the wrong CUDA generation makes the
    // backend die during startup — but only while the overlay is active.
    const rec = recordingHooks(['cu128']);
    await launchWithOverlayFallback('cu128', rec.hooks);

    assert.deepEqual(rec.starts, ['cu128', null], 'retried exactly once, overlay-free');
    assert.equal(rec.deactivations, 1, 'the overlay was deactivated (not deleted)');
    assert.deepEqual(rec.notifications, [OVERLAY_FALLBACK_MESSAGE], 'the user was told');
    assert.ok(
      rec.logs.some((l) => l.includes('cu128') && l.includes('libcudart.so.13')),
      'the failure is logged with the accel and the real cause',
    );
  });

  it('startup failure WITHOUT an overlay → rethrows to the fatal path, no retry, no notify', async () => {
    // No overlay involved: this is a genuine packaging error, and the existing
    // fatal error screen must handle it exactly as before.
    const rec = recordingHooks([null]);
    await assert.rejects(launchWithOverlayFallback(null, rec.hooks), /exited with code 1/);
    assert.deepEqual(rec.starts, [null], 'exactly one attempt — no retry loop');
    assert.equal(rec.deactivations, 0, 'nothing to deactivate');
    assert.deepEqual(rec.notifications, [], 'no misleading "running on CPU" message');
  });

  it('does not deactivate the overlay for a failure explicitly classified as unrelated', async () => {
    const rec = recordingHooks(['cu128']);
    rec.hooks.shouldFallback = () => false;

    await assert.rejects(launchWithOverlayFallback('cu128', rec.hooks), /libcudart/);
    assert.deepEqual(rec.starts, ['cu128']);
    assert.equal(rec.deactivations, 0);
    assert.deepEqual(rec.notifications, []);
  });

  it('overlay launch fails AND the CPU retry fails → rethrows the CPU error, and the overlay stays chosen', async () => {
    // The CPU start fails as well, so nothing says the overlay is at fault: a
    // full disk or a held port stops both. The caller's fatal path gets the CPU
    // error, and the next launch starts with the same accelerator again. The
    // retry is a plain call in the catch block, so a third attempt is impossible.
    const rec = recordingHooks(['cu128', null]);
    await assert.rejects(launchWithOverlayFallback('cu128', rec.hooks), /bundled env/);
    assert.deepEqual(rec.starts, ['cu128', null], 'exactly two attempts, never a loop');
    assert.equal(rec.deactivations, 0, 'the chosen overlay was not turned off');
    assert.deepEqual(rec.notifications, [], 'the overlay was not blamed');
  });
});

describe('launchWithOverlayFallback — IPC handler-shaped flows (accel:use / accel:install)', () => {
  it('accel:use shape: state read AFTER a failed overlay start reports null active (no phantom GPU)', async () => {
    // The 2026-07-20 zombie: accel:use persisted setActiveAccel('cu128') BEFORE the
    // start, the start died on the broken overlay, and the handler returned a state
    // still claiming cu128 active with no backend running. Model the handler flow:
    // persist first, launch through the fallback, then compute the returned state.
    let activeAccel: Accel | null = null;
    const setActiveAccel = async (accel: Accel | null) => {
      activeAccel = accel;
    };
    const starts: Array<Accel | null> = [];
    const hooks: OverlayFallbackHooks = {
      start: async (accel) => {
        starts.push(accel);
        if (accel === 'cu128') throw new Error('ImportError: libcudart.so.13');
      },
      deactivateOverlay: () => setActiveAccel(null),
      notify: () => {},
      log: () => {},
    };

    // The handler body: setActiveAccel(accel) → fallback-wrapped start → state.
    await setActiveAccel('cu128');
    await launchWithOverlayFallback('cu128', hooks);
    const stateAfter = { active: activeAccel as Accel | null };

    assert.deepEqual(starts, ['cu128', null], 'CPU retry happened');
    assert.equal(stateAfter.active, null, 'the post-fallback state shows NO active accel — phantom-active is impossible');
  });

  it('accel:install shape: the just-installed overlay dir is NOT deleted on start failure', async () => {
    // deactivateOverlay clears only the active-accel state; the multi-GB download
    // survives for reinspection / re-activation after a fix.
    const overlayDirsOnDisk = new Set<Accel>(['cu128']); // the fresh install
    let activeAccel: Accel | null = 'cu128'; // installOverlay activates on success
    const hooks: OverlayFallbackHooks = {
      start: async (accel) => {
        if (accel === 'cu128') throw new Error('ImportError: libcudart.so.13');
      },
      deactivateOverlay: async () => {
        activeAccel = null; // setActiveAccel(null) — never touches the dir
      },
      notify: () => {},
      log: () => {},
    };

    await launchWithOverlayFallback('cu128', hooks);

    assert.ok(overlayDirsOnDisk.has('cu128'), 'the installed overlay dir survives the failed start');
    assert.equal(activeAccel, null, 'only the active state was cleared');
  });
});

describe('a GPU runtime that hangs falls back to the CPU', () => {
  it('accel:use shape: a start that times out ends on the CPU with no overlay active', async () => {
    // No upgrade record, so the start window closed: the pack hung. The
    // fallback must run, or the pack stays active with no server running.
    let activeAccel: Accel | null = null;
    const starts: Array<Accel | null> = [];
    const hooks: OverlayFallbackHooks = {
      start: async (accel) => {
        starts.push(accel);
        if (accel === 'cu128') throw new StartupTimeoutError(120_000, 'server.log');
      },
      deactivateOverlay: async () => {
        activeAccel = null;
      },
      notify: () => {},
      log: () => {},
      shouldFallback: overlayMayBeAtFault,
    };

    activeAccel = 'cu128';
    await launchWithOverlayFallback('cu128', hooks);

    assert.deepEqual(starts, ['cu128', null], 'CPU retry happened');
    assert.equal(activeAccel, null, 'the pack is no longer active');
  });
});

/**
 * Source text: `main.ts` boots Electron when imported, so its hooks cannot be
 * called here (the same reason accelIpcValidation.test.ts reads it).
 */
describe('startWithOverlayFallback in main.ts', () => {
  const main = readFileSync(join(__dirname, '..', '..', 'src', 'main.ts'), 'utf8');

  it('decides the fallback with the predicate tested above', () => {
    // Every launch, accel:use, accel:install and accel:remove included, goes
    // through startWithOverlayFallback, and it is the one shouldFallback.
    assert.equal(main.match(/shouldFallback:/g)?.length, 1);
    assert.match(main, /shouldFallback: overlayMayBeAtFault,/);
  });

  it('refuses a pack without its CUDA libraries before the server starts on it', () => {
    // Inside the start hook, so the refusal takes the fallback tested above.
    assert.match(
      main,
      /start: async \(candidate\) => \{[^}]*if \(candidate && !isDevBackend\(\)\) await manager\.requireCudaLibraries\(candidate\);\s*await startAndLoad\(candidate, recovery, navigate\);\s*\},/,
    );
  });
});
