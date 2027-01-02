import assert from 'node:assert/strict';
import { existsSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import fsp from 'node:fs/promises';
import { join } from 'node:path';
import { after, before, describe, it, mock } from 'node:test';
import {
  activePack,
  alive,
  app,
  enableServerItem,
  endMainProcess,
  errorBoxes,
  folderDialog,
  hold,
  invoke,
  loaded,
  quits,
  settle,
  startMainProcess,
  starts,
  until,
  writeConfig,
} from './mainProcess';

const packIn = (root: string) => existsSync(join(root, 'cu128', 'OVERLAY.json'));
const packRoot = async () => ((await invoke('backend:getLocation')) as { dir: string }).dir;

/** Pick `folder` for the GPU packs while a restart is under way: the move waits for its turn. */
async function moveDuringRestart(folder: string): Promise<{ moved: Promise<unknown> }> {
  folderDialog.picked = folder;
  const picked = await invoke('backend:pickLocation');
  writeFileSync(hold, '');
  const before = starts();
  enableServerItem().click();
  await until('the restart is under way', () => starts() === before + 1);
  return { moved: invoke('backend:setLocation', picked) };
}

describe('moving the GPU packs while the server restarts', { skip: process.platform === 'win32' }, () => {
  const first = app.getPath('first');
  const second = app.getPath('second');

  before(async () => {
    writeConfig();
    await startMainProcess();
    rmSync(hold);
    await until('the window is on a server', () => loaded.some((url) => url.startsWith('http')));
  });
  after(endMainProcess);

  it('leaves the running server up until a restart asked for during the move has its turn', async () => {
    const chosen = readFileSync(activePack);
    rmSync(activePack); // a move stops the server only for the pack in use
    let release = (): void => undefined;
    const held = new Promise<void>((resolve) => (release = resolve));
    const { rename } = fsp;
    const move = mock.method(fsp, 'rename', async (from: string, to: string) => {
      await held;
      await rename(from, to);
    });
    const running = alive().now;
    folderDialog.picked = app.getPath('other');
    const moved = invoke('backend:setLocation', await invoke('backend:pickLocation'));
    await until('the move is under way', () => move.mock.callCount() === 1);
    enableServerItem().click();
    await settle();
    const during = alive().now;
    release();
    await moved;
    await until('the restart is done', () => loaded.filter((url) => url.startsWith('http')).length === 2);
    move.mock.restore();
    writeFileSync(activePack, chosen);

    assert.deepEqual(during, running, 'the server was stopped during the move');
    assert.ok(packIn(app.getPath('other')), 'the pack is not in the new folder');
    assert.deepEqual([starts(), alive().now.length, alive().most], [2, 1, 1]);
  });

  it('moves them when the restart is done, and starts the server on them again', async () => {
    const old = await packRoot();
    const { moved } = await moveDuringRestart(first);
    await settle();
    assert.ok(packIn(old), 'the move did not wait for the restart');
    rmSync(hold);
    await moved;

    assert.ok(packIn(first), 'the pack is not in the new folder');
    assert.equal(packIn(old), false, 'the pack is still in the old folder');
    assert.equal(await packRoot(), first);
    assert.deepEqual([alive().now.length, alive().most], [1, 1]);
    assert.deepEqual(errorBoxes, []);
  });

  it('leaves them where they are when the app quits before the move had its turn', async () => {
    const { moved } = await moveDuringRestart(second);
    const outcome = moved.then(
      () => 'moved',
      (error: Error) => error.name,
    );
    const before = starts();
    app.emit('before-quit', { preventDefault: () => undefined });
    await until('the app quits', () => quits.length > 0);
    await settle();

    assert.ok(packIn(first), 'the pack was moved after the quit');
    assert.equal(packIn(second), false, 'the pack was moved after the quit');
    assert.equal(await packRoot(), first);
    assert.equal(await outcome, 'StartStoppedError');
    assert.equal(starts(), before, 'a server was started after the quit');
    assert.deepEqual(alive().now, []);
    assert.deepEqual(errorBoxes, []);
  });
});
