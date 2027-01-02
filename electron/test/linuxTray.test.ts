import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import { describe, it } from 'node:test';
import { linuxTrayAvailable } from '../src/linuxTray';

const DBUS_SEND_TRUE = 'method return time=1.2 sender=:1.5\n   variant       boolean true\n';
const DBUS_SEND_FALSE = 'method return time=1.2 sender=:1.5\n   variant       boolean false\n';
const wayland = { WAYLAND_DISPLAY: 'wayland-0', XDG_CURRENT_DESKTOP: 'KDE' };
const x11 = { DISPLAY: ':0', XDG_CURRENT_DESKTOP: 'i3' };

describe('linuxTrayAvailable — closing the window may only hide it behind a tray', () => {
  it('has a tray when the session bus reports a registered host', async () => {
    assert.equal(await linuxTrayAvailable(wayland, async () => DBUS_SEND_TRUE), true);
  });

  it('asks gdbus when dbus-send is not installed', async () => {
    const run = async (command: string) => (command === 'gdbus' ? '(<true>,)\n' : null);
    assert.equal(await linuxTrayAvailable(wayland, run), true);
  });

  it('has none on Wayland without a watcher, without a host, or with nobody to ask', async () => {
    for (const reply of ['', DBUS_SEND_FALSE, null]) {
      assert.equal(await linuxTrayAvailable(wayland, async () => reply), false);
    }
  });

  it('counts on the older X11 tray, but not under GNOME', async () => {
    assert.equal(await linuxTrayAvailable(x11, async () => ''), true);
    assert.equal(await linuxTrayAvailable({ DISPLAY: ':0', XDG_CURRENT_DESKTOP: 'ubuntu:GNOME' }, async () => ''), false);
  });

  // The stand-in is a script with a #! line, which Windows does not run.
  it('leaves the window free while a slow session bus answers', { skip: process.platform === 'win32' }, async () => {
    const dir = mkdtempSync(join(tmpdir(), 'slow-session-bus-'));
    const path = process.env.PATH;
    try {
      writeFileSync(join(dir, 'dbus-send'), '#!/bin/sh\nsleep 0.3\necho "variant boolean true"\n', { mode: 0o755 });
      process.env.PATH = [dir, path].join(delimiter);
      let windowWork = false;
      setImmediate(() => (windowWork = true));
      assert.equal(await linuxTrayAvailable(wayland), true);
      assert.equal(windowWork, true, 'nothing else ran until the session bus had answered');
    } finally {
      process.env.PATH = path;
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
