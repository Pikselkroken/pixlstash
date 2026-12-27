import assert from 'node:assert/strict';
import { createServer, Server } from 'node:http';
import { AddressInfo } from 'node:net';
import { after, describe, it } from 'node:test';
import {
  pollHealth,
  StartupTimeoutError,
  UpgradeMarkerReader,
} from '../src/backend/ServerProcess';

/**
 * The window's session cookie and preload bridge go to whatever passes
 * pollHealth, and the backend port is predictable. A squatter that answers
 * /version with a plain 200 must not pass; only the child we started knows the
 * nonce, because it is in that child's environment and nowhere else.
 */
function serve(body: unknown): Promise<{ url: string; server: Server }> {
  return new Promise((resolve) => {
    const server = createServer((_req, res) => {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify(body));
    });
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address() as AddressInfo;
      resolve({ url: `http://127.0.0.1:${port}/version`, server });
    });
  });
}

describe('pollHealth trusts only the backend it started', () => {
  const servers: Server[] = [];
  after(() => servers.forEach((s) => s.close()));

  it('resolves when /version echoes this launch nonce', async () => {
    const { url, server } = await serve({ version: '1', desktop_nonce: 'test-nonce' });
    servers.push(server);
    await pollHealth(url, 2_000, 'test-nonce', 'server.log');
  });

  it('refuses a 200 without the nonce, or with the wrong one', async () => {
    for (const body of [{ version: '1' }, { version: '1', desktop_nonce: 'other' }, 'not json']) {
      const { url, server } = await serve(body);
      servers.push(server);
      await assert.rejects(
        pollHealth(url, 600, 'test-nonce', 'server.log'),
        /did not finish starting/,
      );
    }
  });

  it('says at the deadline how long it waited and where the log is, and promises no retry', async () => {
    // A pack that hangs ends here (no upgrade record). Starting again does not
    // help a start that is too slow, so the message must not suggest it.
    const { url, server } = await serve({ version: '1' });
    servers.push(server);
    await assert.rejects(pollHealth(url, 600, 'test-nonce', 'server.log'), (e: Error) => {
      assert.ok(e instanceof StartupTimeoutError, `a plain ${e.name} for a timeout`);
      assert.match(e.message, /did not finish starting within 0\.6 seconds/);
      assert.doesNotMatch(e.message, /again|once more|retry/i);
      assert.match(e.message, /Full log: server\.log$/);
      return true;
    });
  });
});

describe('pollHealth at the start deadline', () => {
  const servers: Server[] = [];
  after(() => servers.forEach((s) => s.close()));

  it('keeps polling when told to keep waiting', async () => {
    const body: { version: string; desktop_nonce?: string } = { version: '1' };
    const { url, server } = await serve(body);
    servers.push(server);
    let asked = 0;
    await pollHealth(url, 600, 'test-nonce', 'server.log', () => false, async () => {
      asked += 1;
      body.desktop_nonce = 'test-nonce'; // the server came up while the question was up
      return true;
    });
    assert.equal(asked, 1);
  });

  it('passes a server that comes up while the question is still open', async () => {
    const { url, server } = await serveAfter(1_000);
    servers.push(server);
    const unanswered = () => new Promise<boolean>(() => {});
    const ready = pollHealth(url, 300, 'test-nonce', 'server.log', () => false, unanswered);
    const late = new Promise((_, reject) => {
      setTimeout(() => reject(new Error('it stopped polling behind the question')), 5_000).unref();
    });
    await Promise.race([ready, late]);
  });

  it('gives up at the deadline when told to quit', async () => {
    const { url, server } = await serve({ version: '1' });
    servers.push(server);
    let asked = 0;
    const quit = async () => {
      asked += 1;
      return false;
    };
    await assert.rejects(pollHealth(url, 600, 'test-nonce', 'server.log', () => false, quit), StartupTimeoutError);
    assert.equal(asked, 1, 'the deadline must ask before giving up');
  });
});

/** Answers /version without the nonce until `readyAfterMs`, then with it. */
function serveAfter(readyAfterMs: number): Promise<{ url: string; server: Server }> {
  const readyAt = Date.now() + readyAfterMs;
  return new Promise((resolve) => {
    const server = createServer((_req, res) => {
      const body = Date.now() >= readyAt ? { version: '1', desktop_nonce: 'test-nonce' } : {};
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify(body));
    });
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address() as AddressInfo;
      resolve({ url: `http://127.0.0.1:${port}/version`, server });
    });
  });
}

describe('pollHealth waits out a library upgrade', () => {
  const servers: Server[] = [];
  after(() => servers.forEach((s) => s.close()));

  it('keeps waiting past the deadline while the backend reports an upgrade', async () => {
    // The upgrade outlasts the 0.6 s window by far; stopping it would leave the
    // library at its old version.
    const { url, server } = await serveAfter(2_000);
    servers.push(server);
    await pollHealth(url, 600, 'test-nonce', 'server.log', () => true);
  });

  it('gives the whole window again once the upgrade ends', async () => {
    // Ready 0.3 s after the upgrade ends, which is past the first deadline but
    // inside the window counted from the upgrade's end.
    const upgradeEndsAt = Date.now() + 1_000;
    const { url, server } = await serveAfter(1_300);
    servers.push(server);
    await pollHealth(url, 1_000, 'test-nonce', 'server.log', () => Date.now() < upgradeEndsAt);
  });

  it('times out as before once the upgrade has ended and the server hangs', async () => {
    const upgradeEndsAt = Date.now() + 1_000;
    const { url, server } = await serve({ version: '1' });
    servers.push(server);
    const began = Date.now();
    await assert.rejects(
      pollHealth(url, 600, 'test-nonce', 'server.log', () => Date.now() < upgradeEndsAt),
      StartupTimeoutError,
    );
    assert.ok(Date.now() - began >= 1_000, 'it stopped waiting during the upgrade');
  });
});

describe('UpgradeMarkerReader', () => {
  it('reads the upgrade record from whole lines, however the output is split', () => {
    const seen: boolean[] = [];
    const reader = new UpgradeMarkerReader((upgrading) => seen.push(upgrading));
    for (const chunk of [
      'INFO starting\nPIXLSTASH_LIB',
      'RARY_UPGRADE=started\r\nINFO step 1\n',
      'a line quoting PIXLSTASH_LIBRARY_UPGRADE=finished\n',
      'PIXLSTASH_LIBRARY_UPGRADE=finished',
      '\n',
    ]) {
      reader.push(Buffer.from(chunk));
    }
    assert.deepEqual(seen, [true, false]);
  });

  it('drops a line too long to be the record, and keeps reading after it', () => {
    const seen: boolean[] = [];
    const reader = new UpgradeMarkerReader((upgrading) => seen.push(upgrading));
    reader.push('x'.repeat(10_000));
    reader.push('\nPIXLSTASH_LIBRARY_UPGRADE=started\n');
    assert.deepEqual(seen, [true]);
  });

  it('reports why the remote access port could not be opened, only from its own line', () => {
    const codes: string[] = [];
    const reader = new UpgradeMarkerReader(
      () => assert.fail('not an upgrade record'),
      (code) => codes.push(code),
    );
    reader.push('see PIXLSTASH_REMOTE_ACCESS_OFF=EINVAL in the log\nPIXLSTASH_REMOTE_ACC');
    reader.push('ESS_OFF=EADDRINUSE\r\n');
    assert.deepEqual(codes, ['EADDRINUSE']);
  });
});
