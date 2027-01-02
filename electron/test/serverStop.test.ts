import assert from 'node:assert/strict';
import { chmodSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import Module from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, beforeEach, describe, it } from 'node:test';
import type * as Backend from '../src/backend/ServerProcess';

const dir = mkdtempSync(join(tmpdir(), 'server-stop-'));
const pidFile = join(dir, 'pid');

/** Never answers, and takes a while to end, as a backend loading torch does. */
const BACKEND = `#!${process.execPath}
process.on('SIGTERM', () => setTimeout(() => process.exit(0), 150));
setTimeout(() => process.exit(0), 60_000);
require('node:fs').writeFileSync(${JSON.stringify(pidFile)}, String(process.pid));
`;

const electronId = require.resolve('electron');
const stub = new Module(electronId);
stub.exports = { app: { isPackaged: false, getPath: () => dir } };
require.cache[electronId] = stub;

function isAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    assert.equal((error as NodeJS.ErrnoException).code, 'ESRCH');
    return false;
  }
}

describe('stopping a server that is still starting', { skip: process.platform === 'win32' }, () => {
  let backend: typeof Backend;

  before(async () => {
    process.env.PIXLSTASH_DEV_BACKEND = join(dir, 'backend');
    process.env.PIXLSTASH_DESKTOP_USER_DATA = dir;
    writeFileSync(process.env.PIXLSTASH_DEV_BACKEND, BACKEND);
    chmodSync(process.env.PIXLSTASH_DEV_BACKEND, 0o755);
    backend = await import('../src/backend/ServerProcess');
  });
  beforeEach(() => rmSync(pidFile, { force: true }));
  after(() => {
    delete process.env.PIXLSTASH_DEV_BACKEND;
    delete process.env.PIXLSTASH_DESKTOP_USER_DATA;
    rmSync(dir, { recursive: true, force: true });
  });

  it('ends the start at once, and every stop waits until the process is gone', { timeout: 20_000 }, async () => {
    const server = new backend.ServerProcess();
    const start = server.start(null);
    start.catch(() => undefined); // asserted below
    while (!existsSync(pidFile) || !readFileSync(pidFile, 'utf8')) await new Promise((r) => setTimeout(r, 10));
    const pid = Number(readFileSync(pidFile, 'utf8'));

    void server.stop();
    await assert.rejects(start, (error) => {
      assert.ok(error instanceof backend.StartStoppedError);
      assert.equal(backend.overlayMayBeAtFault(error), false);
      return true;
    });
    assert.ok(isAlive(pid), 'the start waited for the process to end');
    await server.stop();
    assert.equal(isAlive(pid), false, 'a second stop returned while the process still ran');
  });

  it('starts no process when the stop comes before there is one', { timeout: 20_000 }, async () => {
    const server = new backend.ServerProcess();
    const start = server.start(null);
    await server.stop();
    await assert.rejects(start, backend.StartStoppedError);
    await new Promise((r) => setTimeout(r, 300));
    assert.equal(existsSync(pidFile), false);
  });
});
