import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { backendStdio } from '../src/backend/ServerProcess';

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
});
