import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it } from 'node:test';

import { activeLibraryFolder, listingFailureText } from '../src/backend/ActiveLibraryFolder';

function jsonResponse(body: unknown, ok = true, status = 200): Response {
  return { ok, status, json: async () => body } as unknown as Response;
}

/** A cookie jar holding *value* as the session cookie, as the window's session does. */
function cookieJar(value: string) {
  const jar = { value, get: async () => [{ value: jar.value }] };
  return jar;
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

    const folder = await activeLibraryFolder(fetcher, 'http://127.0.0.1:9999', cookieJar('s'));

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

    await activeLibraryFolder(fetcher, 'http://127.0.0.1:9999', cookieJar('abc123'));

    assert.equal(seen, 'http://127.0.0.1:9999/api/v1/libraries');
    assert.match(headers.cookie, /session_id=abc123/);
  });

  it('sends the session the window holds now, not the one seeded at start', async () => {
    // A password change ends every session, the seeded one included. Signing
    // in again gives the window a new cookie, and the shell must use that one.
    let headers: Record<string, string> = {};
    const fetcher = async (_url: string, init?: RequestInit) => {
      headers = (init?.headers as Record<string, string>) ?? {};
      return jsonResponse({ libraries: [] });
    };
    const jar = cookieJar('seeded-at-start');
    jar.value = 'after-sign-in';

    await activeLibraryFolder(fetcher, 'http://127.0.0.1:9999', jar);

    assert.equal(headers.cookie, 'session_id=after-sign-in');
  });

  it('is the library being imported while its first import runs', async () => {
    // The sidebar uses the same rule: that library is not in the list yet.
    const fetcher = async () =>
      jsonResponse({
        libraries: [{ is_active: false, path: '/home/me/Pictures' }],
        importing_path: '/home/me/New',
      });

    assert.equal(await activeLibraryFolder(fetcher, 'http://127.0.0.1:9999', cookieJar('s')), '/home/me/New');
  });

  it('is nothing when the server names no folder', async () => {
    const fetcher = async () => jsonResponse({ libraries: [{ is_active: true, path: null }] });

    assert.equal(await activeLibraryFolder(fetcher, 'http://127.0.0.1:9999', cookieJar('s')), null);
  });

  it('fails loudly when the server refuses, rather than guessing a folder', async () => {
    const fetcher = async () => jsonResponse({}, false, 503);

    await assert.rejects(activeLibraryFolder(fetcher, 'http://127.0.0.1:9999', cookieJar('s')), /503/);
  });

  it('says what stopped it: signed out, a server that refused, or no server', async () => {
    const textFor = async (fetcher: () => Promise<Response>) => {
      try {
        await activeLibraryFolder(fetcher, 'http://127.0.0.1:9999', cookieJar('s'));
      } catch (error) {
        return listingFailureText(error);
      }
      return assert.fail('the listing was served');
    };

    assert.match(await textFor(async () => jsonResponse({}, false, 401)), /no longer signed in/);
    assert.match(await textFor(async () => jsonResponse({}, false, 503)), /Try again in a moment/);
    assert.match(
      await textFor(async () => {
        throw new TypeError('fetch failed');
      }),
      /could not be reached/,
    );
  });
});

/**
 * Source text: `main.ts` boots Electron when imported, so `openLibraryFolder`
 * cannot be called here (the same reason overlayFallback.test.ts reads it).
 */
describe('openLibraryFolder in main.ts', () => {
  const main = readFileSync(join(__dirname, '..', '..', 'src', 'main.ts'), 'utf8');
  const body = main.slice(main.indexOf('async function openLibraryFolder'), main.indexOf('shell.openPath(imageRoot)'));

  it('shows the reason the listing failed', () => {
    assert.match(body, /detail: listingFailureText\(e\),/);
  });

  it('keeps the first-run message for a server that names no folder', () => {
    // A folder that is named but not there, as on an unplugged drive, is not
    // a first run that was left unfinished.
    assert.match(body, /if \(!imageRoot\) \{[^}]*No library folder yet/);
    assert.match(body, /if \(!existsSync\(imageRoot\)\) \{[^}]*Could not open the library folder/);
  });
});
