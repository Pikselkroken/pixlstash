import assert from 'node:assert/strict';
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, it } from 'node:test';
import { RotatingLogFile } from '../src/backend/ServerProcess';

function end(log: RotatingLogFile): Promise<void> {
  return new Promise((resolve) => log.end(resolve));
}

/**
 * Writes to a log that cannot be written, ends it, and returns the errors the
 * log itself emitted. An 'error' from the file underneath with no listener is
 * an uncaught exception, which in the desktop app takes down the main process.
 */
async function writeToBrokenLog(log: RotatingLogFile): Promise<Error[]> {
  const errors: Error[] = [];
  log.on('error', (e) => errors.push(e));
  for (let i = 0; i < 5; i++) log.write('z'.repeat(100));
  await new Promise((resolve) => setTimeout(resolve, 50)); // let the file fail
  log.write('after the failure\n');
  await end(log);
  return errors;
}

/**
 * The desktop shell copies everything the backend prints into one log file,
 * for as long as the app runs and across launches. The file and its one older
 * copy must stay bounded however much the backend writes.
 */
describe('the server log stays bounded', () => {
  let dir: string;
  let path: string;

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'server-log-'));
    path = join(dir, 'pixlstash-server.log');
  });

  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  it('keeps the newest output in two files of at most maxBytes each', async () => {
    writeFileSync(path, 'x'.repeat(1000)); // left by earlier launches
    const log = new RotatingLogFile(path, 1000);
    let written = '';
    for (let i = 0; i < 100; i++) {
      const line = `line ${String(i).padStart(4, '0')} ${'y'.repeat(89)}\n`;
      written += line;
      log.write(line);
    }
    await end(log);

    assert.ok(statSync(path).size <= 1000, `server log is ${statSync(path).size} bytes`);
    assert.deepEqual(readdirSync(dir).sort(), ['pixlstash-server.log', 'pixlstash-server.log.1']);
    assert.equal(statSync(`${path}.1`).size, 1000, 'the older log holds a full maxBytes of output');
    const kept = readFileSync(`${path}.1`, 'utf8') + readFileSync(path, 'utf8');
    assert.ok(written.endsWith(kept), 'the two files hold the newest output, in order');
  });

  it('keeps writing to the same file, and says why, when the rollover is refused', async () => {
    mkdirSync(join(`${path}.1`, 'in-use'), { recursive: true }); // rename onto it fails
    const log = new RotatingLogFile(path, 100);
    log.write('a'.repeat(100));
    log.write('b'.repeat(100));
    await end(log);

    assert.match(readFileSync(path, 'utf8'), /^a{100}\n=== could not roll over this log, .+ ===\nb{100}$/);
  });

  it('drops the output, rather than throwing, when the disk is full', { skip: !existsSync('/dev/full') }, async () => {
    // Linux's /dev/full fails every write with ENOSPC, as a full disk does.
    const errors = await writeToBrokenLog(new RotatingLogFile('/dev/full', 1_000_000));
    assert.deepEqual(errors, []);
  });

  it('drops the output, rather than throwing, when the log cannot be opened', async () => {
    mkdirSync(path); // a folder where the log file should be
    const errors = await writeToBrokenLog(new RotatingLogFile(path, 1_000_000)); // under the cap: no rollover
    assert.deepEqual(errors, []);
  });
});
