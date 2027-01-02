import assert from 'node:assert/strict';
import { rmSync } from 'node:fs';
import { after, before, it } from 'node:test';
import {
  enableServerItem,
  endMainProcess,
  hold,
  loaded,
  reopenWindow,
  startMainProcess,
  until,
  writeConfig,
} from './mainProcess';

const skip = process.platform === 'win32';
before(() => (skip ? undefined : startMainProcess()));
after(endMainProcess);

it('the tray offers the remote server once setup is finished, and not before', { skip }, async () => {
  await until('setup is shown', () => loaded.some((page) => page.endsWith('setup.html')));
  assert.equal(enableServerItem().enabled, false);

  writeConfig();
  rmSync(hold);
  reopenWindow();
  await until('the window is on a server', () => loaded.some((url) => url.startsWith('http')));
  assert.equal(enableServerItem().enabled, true);
});
