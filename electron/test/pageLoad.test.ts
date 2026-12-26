import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { launchWithOverlayFallback } from '../src/backend/BackendManager';
import { loadBackendPage } from '../src/pageLoad';

const BACKEND = 'http://127.0.0.1:8723/';

/** Start with a GPU overlay when the page load fails with `code`. */
async function startWithFailedLoad(code: string): Promise<{ starts: unknown[]; notices: number }> {
  const starts: unknown[] = [];
  let notices = 0;
  await launchWithOverlayFallback('cu132', {
    start: async (accel) => {
      starts.push(accel);
      if (accel === null) return;
      const error = Object.assign(new Error(`${code} loading '${BACKEND}'`), { code });
      await loadBackendPage({ loadURL: () => Promise.reject(error) }, BACKEND);
    },
    deactivateOverlay: async () => undefined,
    notify: () => {
      notices += 1;
    },
    log: () => undefined,
  });
  return { starts, notices };
}

describe('loadBackendPage', () => {
  it('keeps the GPU overlay when the old page reloads itself during the load', async () => {
    assert.deepEqual(await startWithFailedLoad('ERR_ABORTED'), { starts: ['cu132'], notices: 0 });
  });

  it('still reports a backend that does not answer', async () => {
    assert.deepEqual(await startWithFailedLoad('ERR_CONNECTION_REFUSED'), {
      starts: ['cu132', null],
      notices: 1,
    });
  });
});
