import assert from 'node:assert/strict';
import { once } from 'node:events';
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

  it(
    'listens for errors on the pipe the backend is told about',
    { skip: process.platform === 'win32' }, // no shell pipe there, as above
    async () => {
      // An 'error' on the pipe's socket with no listener throws in the main process.
      const child = spawnBackend(
        process.execPath,
        ['-e', 'process.stdout.write(process.env.PIXLSTASH_DESKTOP_SHELL_FD)'],
        process.env,
        false,
      );
      let told = '';
      child.stdout!.on('data', (c) => (told += c));
      await once(child, 'close');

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
