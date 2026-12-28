import assert from 'node:assert/strict';
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import Module from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, describe, it } from 'node:test';
import type * as Backend from '../src/backend/ServerProcess';

const dir = mkdtempSync(join(tmpdir(), 'remote-access-port-'));

/**
 * Answers /version as the real backend does, after what `FAKE_STDERR` says.
 * With `FAKE_LEFTOVER` it exits at once and leaves that shell script running on
 * its output.
 */
const BACKEND = `#!${process.execPath}
process.stderr.write(process.env.FAKE_STDERR || '');
if (process.env.FAKE_LEFTOVER) {
  require('node:child_process').spawn('/bin/sh', ['-c', process.env.FAKE_LEFTOVER], { stdio: 'inherit' });
  process.exit(1);
}
require('node:http')
  .createServer((_req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ desktop_nonce: process.env.PIXLSTASH_DESKTOP_HEALTH_NONCE }));
  })
  .listen(Number(process.env.PIXLSTASH_PORT), '127.0.0.1');
setTimeout(() => process.exit(0), 60_000);
`;

const electronId = require.resolve('electron');
const stub = new Module(electronId);
stub.exports = { app: { isPackaged: false, getPath: () => dir } };
require.cache[electronId] = stub;

// The fake backend is a script with a #! line, which Windows does not run.
describe('a backend that has trouble starting', { skip: process.platform === 'win32' }, () => {
  let backend: typeof Backend;

  before(async () => {
    process.env.PIXLSTASH_DEV_BACKEND = join(dir, 'backend');
    process.env.PIXLSTASH_DESKTOP_USER_DATA = dir;
    writeFileSync(process.env.PIXLSTASH_DEV_BACKEND, BACKEND);
    chmodSync(process.env.PIXLSTASH_DEV_BACKEND, 0o755);
    backend = await import('../src/backend/ServerProcess');
  });
  after(() => {
    delete process.env.PIXLSTASH_DEV_BACKEND;
    delete process.env.PIXLSTASH_DESKTOP_USER_DATA;
    delete process.env.FAKE_STDERR;
    rmSync(dir, { recursive: true, force: true });
  });

  it('starts without the remote access port, and its server knows the reason until the next start', { timeout: 20_000 }, async () => {
    process.env.FAKE_STDERR = 'PIXLSTASH_REMOTE_ACCESS_OFF=EADDRINUSE\n';
    const held = new backend.ServerProcess();
    try {
      await held.start(null);
      // Its stderr is read apart from its answers, so it can come a little later.
      for (let i = 0; i < 200 && !held.remoteAccessError; i++) await new Promise((r) => setTimeout(r, 10));
      assert.equal(held.remoteAccessError, 'EADDRINUSE');
    } finally {
      await held.stop();
    }

    process.env.FAKE_STDERR = 'Uvicorn running on http://0.0.0.0:9537\n';
    const open = new backend.ServerProcess();
    try {
      await open.start(null);
      assert.equal(open.remoteAccessError, null);
    } finally {
      await open.stop();
    }
  });

  const crash = async (leftover: string) => {
    process.env.FAKE_LEFTOVER = leftover;
    try {
      await new backend.ServerProcess().start(null);
    } finally {
      delete process.env.FAKE_LEFTOVER;
    }
  };

  it('reports what a crash wrote last, also when that is read after the exit', { timeout: 20_000 }, async () => {
    await assert.rejects(crash('sleep 0.2; echo test-last-words >&2'), /test-last-words/);
  });

  it('reports a crash soon while a process it left behind keeps the output open', { timeout: 20_000 }, async () => {
    const started = Date.now();
    await assert.rejects(crash('echo test-last-words >&2; sleep 8'), /test-last-words/);
    assert.ok(Date.now() - started < 6000, 'the report waited for the process left behind');
  });

  it('reports a crash also when its health check is answered after the exit', { timeout: 20_000 }, async () => {
    const answers = 'FAKE_LEFTOVER= "$PIXLSTASH_DEV_BACKEND" & sleep 3; kill $!';
    await assert.rejects(crash(`echo test-last-words >&2; ${answers}`), /test-last-words/);
  });
});
