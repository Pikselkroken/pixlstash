import assert from 'node:assert/strict';
import { existsSync } from 'node:fs';
import { after, before, describe, it } from 'node:test';
import {
  activePack,
  alive,
  app,
  enableServerItem,
  endMainProcess,
  errorBoxes,
  errorPhases,
  quits,
  settle,
  startMainProcess,
  starts,
  until,
  writeConfig,
} from './mainProcess';

describe('a quit while the server is still starting', { skip: process.platform === 'win32' }, () => {
  before(async () => {
    writeConfig();
    await startMainProcess();
  });
  after(endMainProcess);

  it('ends the start when the app quits, and starts nothing after it', async () => {
    await until('the backend has started', () => starts() === 1);
    enableServerItem().click(); // waits for its turn when the quit comes
    app.emit('before-quit', { preventDefault: () => undefined });
    await until('the app quits', () => quits.length > 0);
    assert.deepEqual(alive().now, [], 'the app quit while a server was still running');
    await settle();

    assert.equal(starts(), 1, 'a server was started after the quit');
    assert.ok(existsSync(activePack), 'the chosen GPU pack was turned off');
    assert.deepEqual(errorBoxes, []);
    assert.deepEqual(errorPhases(), []);
  });
});
