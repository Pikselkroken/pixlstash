import assert from 'node:assert/strict';
import { ChildProcess } from 'node:child_process';
import { once } from 'node:events';
import { afterEach, describe, it, mock } from 'node:test';
import { ServerProcess, spawnBackend } from '../src/backend/ServerProcess';

/**
 * The backend watches the descriptor PIXLSTASH_DESKTOP_SHELL_FD names for the
 * shell's request to stop, and for its exit. If that number and the pipe's place
 * in stdio disagree, it watches some other descriptor, never hears the request
 * and outlives a crashed shell.
 */
describe('spawnBackend: the backend is told where the shell pipe is', () => {
  it('listens for errors on the pipe the backend is told about', async () => {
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
  });
});

/** Saves for a moment after the shell pipe closes, then exits with code 7. */
const STOPS_WHEN_ASKED = `
  require('node:fs')
    .createReadStream(null, { fd: Number(process.env.PIXLSTASH_DESKTOP_SHELL_FD) })
    .resume()
    .on('end', () => setTimeout(() => process.exit(7), 300));
  console.log('ready');
`;

/** Never looks at the shell pipe, like a backend stuck in a long native call. */
const NEVER_STOPS = `setInterval(() => {}, 1000); console.log('ready');`;

describe('ServerProcess.stop', () => {
  let child: ChildProcess;
  afterEach(() => {
    mock.timers.reset();
    child.kill('SIGKILL');
  });

  /** A ServerProcess around a stand-in backend, and what stop() logs about it. */
  async function around(script: string, running: object | null) {
    child = spawnBackend(process.execPath, ['-e', script], process.env, false);
    await once(child.stdout!, 'data');
    const server = new ServerProcess();
    const log: string[] = [];
    const logStream = { write: (line: string) => log.push(line), end: () => {} };
    Object.assign(server, { child, running, logStream });
    child.on('exit', () => Object.assign(server, { exited: true }));
    return { server, log };
  }

  it('lets a backend that is serving finish its work', async () => {
    const { server, log } = await around(STOPS_WHEN_ASKED, { port: 1 });
    await server.stop();
    assert.equal(child.exitCode, 7, `ended by ${child.signalCode}, before it had saved`);
    assert.match(log.join(''), /=== backend stopped ===/);
    assert.doesNotMatch(log.join(''), /killing/);
  });

  it('kills a backend that does not stop, and only after its whole stop time', async () => {
    const { server, log } = await around(NEVER_STOPS, { port: 1 });
    mock.timers.enable({ apis: ['setTimeout'] });
    const stopped = server.stop();
    // The backend's own limits: 5 s for open requests and 60 s for running work.
    mock.timers.tick(65_000);
    await new Promise(setImmediate);
    assert.doesNotMatch(log.join(''), /killing/);
    mock.timers.tick(25_000);
    await stopped;
    assert.match(log.join(''), /still running after 90s\nkilling the backend\n/);
    assert.match(log.join(''), /=== backend stopped ===/);
  });

  it('kills a backend that is still starting at once', async () => {
    const { server, log } = await around(NEVER_STOPS, null);
    mock.timers.enable({ apis: ['setTimeout'] }); // so a wait would never end
    await server.stop();
    assert.match(log.join(''), /killing the backend\n=== backend stopped ===/);
  });
});
