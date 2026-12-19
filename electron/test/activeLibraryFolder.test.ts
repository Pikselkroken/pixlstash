import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { activeLibraryFolder } from '../src/backend/ActiveLibraryFolder';

function jsonResponse(body: unknown, ok = true, status = 200): Response {
  return { ok, status, json: async () => body } as unknown as Response;
}

describe('the folder "Open library folder" opens', () => {
  it('is the library the server has open, not the one the first run chose', async () => {
    // After a switch the first-run library is still listed, and listed first.
    const fetcher = async () =>
      jsonResponse({
        libraries: [
          { is_active: false, path: '/home/me/Pictures' },
          { is_active: true, path: '/home/me/Holiday' },
        ],
      });

    const folder = await activeLibraryFolder(fetcher, 'http://127.0.0.1:9999', 's');

    assert.equal(folder, '/home/me/Holiday');
  });

  it('asks the libraries listing with the loopback session cookie', async () => {
    let seen = '';
    let headers: Record<string, string> = {};
    const fetcher = async (url: string, init?: RequestInit) => {
      seen = url;
      headers = (init?.headers as Record<string, string>) ?? {};
      return jsonResponse({ libraries: [] });
    };

    await activeLibraryFolder(fetcher, 'http://127.0.0.1:9999', 'abc123');

    assert.equal(seen, 'http://127.0.0.1:9999/api/v1/libraries');
    assert.match(headers.cookie, /session_id=abc123/);
  });

  it('is the library being imported while its first import runs', async () => {
    // The sidebar uses the same rule: that library is not in the list yet.
    const fetcher = async () =>
      jsonResponse({
        libraries: [{ is_active: false, path: '/home/me/Pictures' }],
        importing_path: '/home/me/New',
      });

    assert.equal(await activeLibraryFolder(fetcher, 'http://127.0.0.1:9999', 's'), '/home/me/New');
  });

  it('is nothing when the server names no folder', async () => {
    const fetcher = async () => jsonResponse({ libraries: [{ is_active: true, path: null }] });

    assert.equal(await activeLibraryFolder(fetcher, 'http://127.0.0.1:9999', 's'), null);
  });

  it('fails loudly when the server refuses, rather than guessing a folder', async () => {
    const fetcher = async () => jsonResponse({}, false, 503);

    await assert.rejects(activeLibraryFolder(fetcher, 'http://127.0.0.1:9999', 's'), /503/);
  });
});
