import assert from 'node:assert/strict';
import { once } from 'node:events';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it, mock } from 'node:test';
import { backendStdio, spawnBackend } from '../src/backend/ServerProcess';

/**
 * The backend watches the descriptor PIXLSTASH_DESKTOP_SHELL_FD names for the
 * shell's exit. If that number and the pipe's place in stdio disagree, it
 * watches some other descriptor and outlives a crashed shell.
 */
describe('backendStdio — the backend is told where the shell pipe is', () => {
  it('names the pipe after stdin, stdout and stderr on Linux', () => {
    const { stdio, shellFd } = backendStdio('linux');
    assert.ok(Number(shellFd) > 2);
    assert.equal(stdio[Number(shellFd)], 'pipe');
  });

  it('gives no pipe and an empty descriptor on Windows', () => {
    const { stdio, shellFd } = backendStdio('win32');
    assert.equal(shellFd, '');
    assert.equal(stdio.length, 3);
  });

  it('names its own process on Windows instead, for the backend to watch', () => {
    assert.equal(backendStdio('win32').shellPid, String(process.pid));
    assert.equal(backendStdio('linux').shellPid, '');
  });

  it(
    'listens for errors on the pipe the backend is told about',
    { skip: process.platform === 'win32' }, // no shell pipe there, as above
    async () => {
      // An 'error' on the pipe's socket with no listener throws in the main process.
      const child = spawnBackend(
        process.execPath,
        [
          '-e',
          'const { PIXLSTASH_DESKTOP_SHELL_FD: fd, PIXLSTASH_DESKTOP_SHELL_PID: pid } = process.env;' +
            'process.stdout.write(JSON.stringify([fd, pid]))',
        ],
        process.env,
        false,
      );
      let out = '';
      child.stdout!.on('data', (c) => (out += c));
      await once(child, 'close');

      const [told, pid] = JSON.parse(out);
      assert.equal(pid, '', 'with the pipe the backend is given no process to watch');
      const pipe = child.stdio[Number(told)];
      assert.ok(Number(told) > 2 && pipe, `the backend was told descriptor "${told}"`);
      const warn = mock.method(console, 'warn', () => {});
      try {
        assert.doesNotThrow(() => pipe.emit('error', new Error('test-broken-shell-pipe')));
      } finally {
        warn.mock.restore();
      }
      assert.equal(warn.mock.callCount(), 1);
    },
  );
});

/**
 * `start` needs Electron's app paths, so this reads the source, as the main.ts
 * tests do.
 */
describe('a backend that cannot be spawned fails the start at once', () => {
  // __dirname is dist-test/test at run time; the sources are two levels up.
  const source = readFileSync(
    join(__dirname, '..', '..', 'src', 'backend', 'ServerProcess.ts'),
    'utf8',
  );

  it("rejects the start from the child's 'error' event", () => {
    assert.match(source, /this\.child\.on\('error', \(err\) => \{[^}]*failStartup\?\.\(err\);/);
  });
});
