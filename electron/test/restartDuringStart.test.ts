import assert from 'node:assert/strict';
import { existsSync, rmSync, writeFileSync } from 'node:fs';
import { after, afterEach, before, describe, it } from 'node:test';
import {
  activePack,
  alive,
  enableServerItem,
  endMainProcess,
  errorBoxes,
  errorPhases,
  fail,
  hold,
  loaded,
  page,
  phases,
  reopenWindow,
  settle,
  startMainProcess,
  starts,
  until,
  writeConfig,
} from './mainProcess';

describe('restarts while the server is still starting', { skip: process.platform === 'win32' }, () => {
  const realNow = Date.now;

  before(async () => {
    writeConfig();
    await startMainProcess();
    await until('the first backend has started', () => starts() === 1);
  });

  afterEach(() => {
    Date.now = realNow;
  });

  after(endMainProcess);

  it('reports a failed start once when the window was opened again meanwhile', async () => {
    reopenWindow();
    await until('the second backend has started', () => starts() === 2);
    writeFileSync(fail, '');
    rmSync(hold);
    await until('the failure is reported', () => errorPhases().length > 0);
    await settle();
    assert.equal(errorPhases().length, 1);
    assert.equal(alive().most, 1, 'two servers were alive at the same time');

    // Leave a start in flight for the next test, on a backend that works.
    rmSync(fail);
    writeFileSync(hold, '');
    phases.length = 0;
    reopenWindow();
    await until('the third backend has started', () => starts() === 3);
  });

  it('leaves one server and the chosen GPU pack, and reports no failure', async () => {
    enableServerItem().click();
    await until('the next backend has started', () => starts() === 4);
    enableServerItem().click();
    enableServerItem().click();
    await settle();
    rmSync(hold, { force: true });
    await until('the window is on a server', () => loaded.some((url) => url.startsWith('http')));
    // The start window of every replaced start closes.
    Date.now = () => realNow() + 121_000;
    await settle();

    const servers = alive();
    assert.equal(servers.most, 1, 'two servers were alive at the same time');
    assert.equal(servers.now.length, 1, 'one server is left running');
    assert.ok(existsSync(activePack), 'the chosen GPU pack was turned off');
    assert.deepEqual(errorBoxes, []);
    assert.deepEqual(errorPhases(), []);
    assert.equal(loaded.filter((url) => url.startsWith('http')).length, 1, 'the window was loaded once');
  });

  it('keeps the GPU pack when the page load of a replaced start breaks', async () => {
    let breakPage: (error: Error) => void = () => undefined;
    page.load = () => new Promise((_, reject) => (breakPage = reject));
    loaded.length = 0;
    enableServerItem().click();
    await until('the page is loading', () => loaded.length === 1);
    page.load = async () => undefined;
    enableServerItem().click();
    breakPage(new Error('ERR_CONNECTION_RESET'));
    await until('the window is on the next server', () => loaded.length === 2);
    await settle();

    assert.equal(alive().most, 1, 'two servers were alive at the same time');
    assert.ok(existsSync(activePack), 'the chosen GPU pack was turned off');
    assert.deepEqual(errorBoxes, []);
  });
});
