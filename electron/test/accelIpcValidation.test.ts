import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it } from 'node:test';
import { ACCEL_VALUES, requireAccel } from '../src/config';

/**
 * The `accel:*` IPC handlers take an accelerator from the renderer. An `Accel`
 * is a path segment: `overlayDir()` joins it under `backendsRoot()`, and that
 * directory is deleted outright by `accel:remove` and put on the spawned
 * backend's PYTHONPATH by `accel:use`. The parameter's TypeScript type is erased
 * at runtime, so before this guard the renderer could send `../../..` and turn
 * either handler into an arbitrary-path primitive (CWE-22 / CWE-20).
 */
describe('requireAccel', () => {
  it('returns every known accelerator unchanged', () => {
    for (const a of ACCEL_VALUES) assert.equal(requireAccel(a), a);
  });

  it('rejects traversal, wrong types and near-misses', () => {
    for (const bad of [
      '..',
      '../..',
      '../../../../home/me/Pictures',
      'cu128/../..',
      '/etc',
      'C:\\Windows',
      'cuda',
      'CPU',
      '',
      null,
      undefined,
      123,
      // Structured clone carries a BigInt over IPC, and JSON.stringify throws
      // on one: building the rejection message with it would swap this Error
      // for a TypeError raised inside the validator.
      1n,
      // A caller-supplied toString must never be called to describe the value.
      { toString: () => 'cpu' },
    ]) {
      // Described the way requireAccel describes it, and for its reasons: a
      // bare String() would call the `toString` the entry below supplies, and
      // JSON.stringify throws on the BigInt above.
      const shown = typeof bad === 'string' ? JSON.stringify(bad) : typeof bad;
      assert.throws(
        () => requireAccel(bad),
        /Unknown accelerator/,
        `${shown} must not be accepted as an accelerator`,
      );
    }
  });
});

/**
 * accel:install stops a backend running on the overlay it reinstalls. Source
 * text, for the reason given on the next describe.
 */
describe('accel:install leaves a server running when the install fails', () => {
  const main = readFileSync(join(__dirname, '..', '..', 'src', 'main.ts'), 'utf8');
  const start = main.indexOf(`ipcMain.handle('accel:install'`);
  const body = main.slice(start, main.indexOf('ipcMain.handle(', start + 1));

  it('starts the backend again before it reports the error', () => {
    assert.match(
      body,
      /try \{\s*await manager\.installOverlay\([^;]*\);\s*\} catch \((\w+)\) \{[\s\S]*?startWithOverlayFallback\(await activeOverlayAccel\(\)\);[\s\S]*?throw \1;/,
      'an install that throws must not skip the relaunch, or the app is left with no server',
    );
  });

  it('shows the error itself whether or not the restart succeeds', () => {
    assert.match(
      body,
      /await startWithOverlayFallback\(await activeOverlayAccel\(\)\);\s*\} catch \(\w+\) \{[\s\S]*?\);\s*\}\s*(?:\/\/.*\s*)*dialog\.showErrorBox\(/,
      'the restart replaces the Settings page awaiting the install, even when it then fails, so that page cannot show the error',
    );
  });
});

/**
 * Source-text assertions because `main.ts` registers its handlers as a side
 * effect of an Electron app boot and exposes no module boundary to import - the
 * same reason `setupFolderNameEscaping.test.ts` reads `setup.js` as text.
 *
 * What is being pinned is the *shape*: the renderer's value must be named `raw`
 * (i.e. untyped) and reach `requireAccel` before anything else. Declaring the
 * parameter `accel: Accel` again is exactly the regression, and it type-checks.
 */
describe('the accel:* IPC handlers validate before they use the value', () => {
  // __dirname is dist-test/test at run time; the sources are two levels up.
  const main = readFileSync(join(__dirname, '..', '..', 'src', 'main.ts'), 'utf8');

  for (const channel of ['accel:install', 'accel:use', 'accel:remove']) {
    it(`${channel} takes an unknown and narrows it with requireAccel`, () => {
      const start = main.indexOf(`ipcMain.handle('${channel}'`);
      assert.ok(start >= 0, `${channel} handler not found`);
      const next = main.indexOf('ipcMain.handle(', start + 1);
      const body = main.slice(start, next === -1 ? undefined : next);
      assert.match(
        body,
        /\((?:_e|event),\s*raw:\s*unknown\)/,
        `${channel} must accept the renderer's value as unknown, not as a bare Accel`,
      );
      assert.match(body, /requireAccel\(raw\)/, `${channel} must narrow via requireAccel`);
    });
  }

  it('no accel:* handler still declares its parameter as an Accel', () => {
    assert.doesNotMatch(
      main,
      /ipcMain\.handle\('accel:[a-z]+',\s*async\s*\((?:_e|event),\s*\w+:\s*Accel/,
      'a renderer-supplied accelerator must never be typed straight into the handler',
    );
  });
});

/**
 * A backend running on an overlay holds its DLLs open, and on Windows deleting
 * them fails. Source text again, for the reason given above.
 */
describe('accel:remove deletes an overlay only after the backend has left it', () => {
  const main = readFileSync(join(__dirname, '..', '..', 'src', 'main.ts'), 'utf8');
  const start = main.indexOf(`ipcMain.handle('accel:remove'`);
  // The handler's own closing line: it is the last in registerIpc, so the next
  // ipcMain.handle( would not bound it.
  const body = main.slice(start, main.indexOf('\n  });\n', start));

  it('stops the backend before it removes the overlay', () => {
    const stop = body.indexOf('serverProcess?.stop()');
    assert.ok(
      stop >= 0 && stop < body.indexOf('manager.remove('),
      'accel:remove must stop a backend running on the overlay before deleting its files',
    );
  });

  it('starts the backend again when the delete fails', () => {
    assert.match(
      body,
      /try \{\s*await manager\.remove\(accel\);\s*\} catch/,
      'a delete that throws must not skip the relaunch, or the app is left with no server',
    );
  });

  it('shows the error itself once the restart has reloaded the window', () => {
    assert.match(
      body,
      /await startWithOverlayFallback\(await activeOverlayAccel\(\)\);\s*(?:\/\/.*\s*)*if \(removeError\) \{\s*dialog\.showErrorBox\(/,
      'the restart replaces the Settings page awaiting the removal, so it cannot show the error',
    );
  });
});
