import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it } from 'node:test';

import { CRASH_LIMIT, CRASH_WINDOW_MS, PageCrashes } from '../src/pageCrash';

const CRASHED = { reason: 'crashed' as const, exitCode: 5 };

/** A window's page that counts its reloads; a reload brings it back. */
function fakePage(url = 'http://127.0.0.1:9537/library?token=secret') {
  const page = {
    reloads: 0,
    crashed: false,
    destroyed: false,
    loading: false,
    getURL: () => url,
    isCrashed: () => page.crashed,
    isDestroyed: () => page.destroyed,
    isLoadingMainFrame: () => page.loading,
    reload: () => {
      page.reloads += 1;
      page.crashed = false;
    },
  };
  return page;
}

function setup() {
  const host = { quitting: false, lines: [] as string[], questions: 0, quits: 0 };
  let answer: (reload: boolean) => void = () => assert.fail('no question is open');
  const crashes = new PageCrashes({
    quitting: () => host.quitting,
    log: (line) => host.lines.push(line),
    askToReload: () => {
      host.questions += 1;
      return new Promise((resolve) => (answer = resolve));
    },
    quit: () => (host.quits += 1),
  });
  const crash = (page: ReturnType<typeof fakePage>, now: number) => {
    page.crashed = true;
    crashes.onGone(page, CRASHED, now);
  };
  return {
    host,
    crashes,
    crash,
    reply: async (reload: boolean) => {
      answer(reload);
      await new Promise(setImmediate);
    },
  };
}

describe('PageCrashes', () => {
  it('loads a crashed page again and logs why it was gone', () => {
    const { host, crash } = setup();
    const page = fakePage();
    crash(page, 0);
    assert.equal(page.reloads, 1);
    assert.deepEqual(host.lines, [
      'the page http://127.0.0.1:9537/library crashed: crashed, exit code 5',
    ]);
  });

  it('ignores a normal exit, and any exit while the app quits', () => {
    const { host, crashes } = setup();
    const page = fakePage();
    crashes.onGone(page, { reason: 'clean-exit', exitCode: 0 }, 0);
    host.quitting = true;
    crashes.onGone(page, CRASHED, 0);
    assert.equal(page.reloads, 0);
    assert.deepEqual(host.lines, []);
  });

  it('leaves a window alone that is already loading its next page', () => {
    const { host, crash } = setup();
    const page = fakePage();
    page.loading = true;
    for (let i = 0; i < CRASH_LIMIT; i += 1) crash(page, i);
    assert.equal(page.reloads, 0);
    assert.equal(host.questions, 0);
    assert.equal(host.lines.length, CRASH_LIMIT);
  });

  it('asks instead of loading a page that keeps crashing', async () => {
    const { host, crash, reply } = setup();
    const page = fakePage();
    for (let i = 0; i < CRASH_LIMIT; i += 1) crash(page, i);
    assert.equal(page.reloads, CRASH_LIMIT - 1);
    assert.equal(host.questions, 1);

    // Reload starts the count again.
    await reply(true);
    assert.equal(page.reloads, CRASH_LIMIT);
    assert.equal(host.quits, 0);
    crash(page, 10);
    assert.equal(page.reloads, CRASH_LIMIT + 1);
    assert.equal(host.questions, 1);
  });

  it('quits when that is the answer', async () => {
    const { host, crash, reply } = setup();
    const page = fakePage();
    for (let i = 0; i < CRASH_LIMIT; i += 1) crash(page, i);
    await reply(false);
    assert.equal(host.quits, 1);
    assert.equal(page.reloads, CRASH_LIMIT - 1);
  });

  it('never asks about crashes that are far apart', () => {
    const { host, crash } = setup();
    const page = fakePage();
    for (let i = 0; i < CRASH_LIMIT * 2; i += 1) crash(page, i * CRASH_WINDOW_MS);
    assert.equal(page.reloads, CRASH_LIMIT * 2);
    assert.equal(host.questions, 0);
  });

  it('asks once for windows that crash together, and skips one that is gone or back', async () => {
    const { host, crash, reply } = setup();
    const pages = [fakePage(), fakePage(), fakePage()];
    for (let i = 0; i < CRASH_LIMIT; i += 1) for (const page of pages) crash(page, i);
    assert.equal(host.questions, 1);

    pages[1].destroyed = true;
    pages[2].crashed = false;
    await reply(true);
    assert.deepEqual(
      pages.map((page) => page.reloads),
      [CRASH_LIMIT, CRASH_LIMIT - 1, CRASH_LIMIT - 1],
    );
  });

  it('does not ask again when the page crashes once more while its question is open', async () => {
    const { host, crash, reply } = setup();
    const page = fakePage();
    for (let at = 0; at < CRASH_LIMIT; at += 1) crash(page, at);
    // The person reloaded the page from the menu, behind the question.
    page.reload();
    crash(page, CRASH_LIMIT);
    assert.equal(host.questions, 1);

    const before = page.reloads;
    await reply(true);
    assert.equal(page.reloads, before + 1);
    assert.equal(host.quits, 0);
  });
});

// main.ts can't be imported here (it touches `electron` at module load), so the
// wiring is pinned by source.
describe('main.ts page crash wiring', () => {
  const source = readFileSync(join(__dirname, '..', '..', 'src', 'main.ts'), 'utf8');

  it('listens on the app, so every window is covered, before the first one opens', () => {
    assert.match(
      source,
      /app\.on\('render-process-gone', \(_event, page, details\) => crashes\.onGone\(page, details\)\)/,
    );
    assert.match(source, /registerPageCrashHandling\(\);[\s\S]*?\n    createMainWindow\(\);/);
  });

  it('does not take a page that crashed while it loaded for a failed start', () => {
    const body = /async function navigateToRunningServer[\s\S]*?\n}/.exec(source)?.[0] ?? '';
    assert.match(body, /await loadBackendPage\(mainWindow, runningServer\.url\);\n  } catch \(error\) \{/);
    assert.match(body, /\.code !== 'ERR_FAILED'\) throw error;/);
  });
});
