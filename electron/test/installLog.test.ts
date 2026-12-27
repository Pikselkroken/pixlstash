import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, rmSync, symlinkSync } from 'node:fs';
import Module from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, describe, it, mock } from 'node:test';

/**
 * Under plain node `require('electron')` is the path of the Electron binary, so
 * `app` is undefined. Stand in the two things the install-log path reads, and
 * point the bundled interpreter at node so a "pip" run really runs.
 */
const dir = mkdtempSync(join(tmpdir(), 'install-log-'));
const logsDir = join(dir, 'logs');
const electronId = require.resolve('electron');
const stub = new Module(electronId);
stub.exports = { app: { isPackaged: true, getPath: () => logsDir } };
require.cache[electronId] = stub;
Object.defineProperty(process, 'resourcesPath', { value: dir, configurable: true });

/**
 * The install log on Linux's /dev/full, which fails every write with ENOSPC as
 * a full disk does. Called from each test, not a before hook: skipping a test
 * does not skip its suite's hooks, and Windows refuses a symlink without a
 * privilege.
 */
function logOnAFullDisk(): string {
  const path = join(logsDir, 'pixlstash-install.log');
  if (!existsSync(path)) {
    mkdirSync(logsDir);
    mkdirSync(join(dir, 'python', 'bin'), { recursive: true });
    symlinkSync(process.execPath, join(dir, 'python', 'bin', 'python3'));
    symlinkSync('/dev/full', path);
  }
  return path;
}

describe('the install log', () => {
  after(() => rmSync(dir, { recursive: true, force: true }));

  it(
    'reports a full disk once, rather than throwing, and the install goes on',
    { skip: process.platform === 'win32' || !existsSync('/dev/full') },
    async () => {
      const path = logOnAFullDisk();
      const { BackendManager } = await import('../src/backend/BackendManager');
      const report = mock.method(console, 'error', () => {});
      const pip = 'for (let i = 0; i < 20; i++) { console.log("Collecting a" + i); console.error("b" + i); }';
      try {
        await new BackendManager()['runPip'](['-e', pip], () => {});
        await new Promise((resolve) => setTimeout(resolve, 50)); // let a late failure surface
      } finally {
        report.mock.restore();
      }

      assert.equal(report.mock.callCount(), 1);
      const message = String(report.mock.calls[0].arguments[0]);
      assert.ok(message.includes(path), `the report names the log: ${message}`);
      assert.match(message, /ENOSPC/);
    },
  );

  it(
    'is named with its error, not as the full log, when the install fails',
    { skip: process.platform === 'win32' || !existsSync('/dev/full') },
    async () => {
      const path = logOnAFullDisk();
      const { BackendManager } = await import('../src/backend/BackendManager');
      const report = mock.method(console, 'error', () => {});
      const pip = 'console.error("ERROR: No matching distribution found for torch"); process.exit(1);';
      try {
        await assert.rejects(new BackendManager()['runPip'](['-e', pip], () => {}), (e: Error) => {
          assert.match(e.message, /No matching distribution/);
          assert.ok(!e.message.includes('Full log:'), e.message);
          assert.ok(e.message.includes(path), e.message);
          assert.match(e.message, /ENOSPC/);
          return true;
        });
      } finally {
        report.mock.restore();
      }
    },
  );
});
