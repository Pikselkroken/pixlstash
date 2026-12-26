import assert from 'node:assert/strict';
import { chmodSync, existsSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import Module from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, describe, it } from 'node:test';

/**
 * Under plain node `require('electron')` is the path of the Electron binary, so
 * `app` is undefined. Stand in the paths a start reads, and a backend that runs
 * but never answers /version.
 */
const dir = mkdtempSync(join(tmpdir(), 'startup-stop-'));
const electronId = require.resolve('electron');
const stub = new Module(electronId);
stub.exports = { app: { isPackaged: false, getPath: () => dir } };
require.cache[electronId] = stub;
const backend = join(dir, 'backend');
writeFileSync(backend, '#!/bin/sh\ntouch "$0.started"\nexec sleep 60\n');
chmodSync(backend, 0o755);

describe('a start that is stopped before the backend answers', () => {
  after(() => rmSync(dir, { recursive: true, force: true }));

  it('asks nothing when its start window closes', { skip: process.platform === 'win32' }, async () => {
    process.env.PIXLSTASH_DEV_BACKEND = backend;
    const realNow = Date.now;
    const { ServerProcess, StartupTimeoutError } = await import('../src/backend/ServerProcess');
    const server = new ServerProcess();
    let asked = 0;
    const starting = server.start(null, undefined, {}, async () => {
      asked += 1;
      return false;
    });
    try {
      while (!existsSync(`${backend}.started`)) await new Promise((r) => setTimeout(r, 20));
      // A restart while the backend is still starting, as a dock click on
      // macOS does after the window was closed.
      await server.stop();
      Date.now = () => realNow() + 121_000; // the stopped start's window closes
      await assert.rejects(starting, StartupTimeoutError);
    } finally {
      Date.now = realNow;
      delete process.env.PIXLSTASH_DEV_BACKEND;
    }
    assert.equal(asked, 0, 'a stopped start must not ask about the server that replaced it');
  });
});
