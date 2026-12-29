import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { linuxTrayAvailable } from '../src/linuxTray';

const DBUS_SEND_TRUE = 'method return time=1.2 sender=:1.5\n   variant       boolean true\n';
const DBUS_SEND_FALSE = 'method return time=1.2 sender=:1.5\n   variant       boolean false\n';
const wayland = { WAYLAND_DISPLAY: 'wayland-0', XDG_CURRENT_DESKTOP: 'KDE' };
const x11 = { DISPLAY: ':0', XDG_CURRENT_DESKTOP: 'i3' };

describe('linuxTrayAvailable — closing the window may only hide it behind a tray', () => {
  it('has a tray when the session bus reports a registered host', () => {
    assert.equal(linuxTrayAvailable(wayland, () => DBUS_SEND_TRUE), true);
  });

  it('asks gdbus when dbus-send is not installed', () => {
    const run = (command: string) => (command === 'gdbus' ? '(<true>,)\n' : null);
    assert.equal(linuxTrayAvailable(wayland, run), true);
  });

  it('has none on Wayland without a watcher, without a host, or with nobody to ask', () => {
    for (const reply of ['', DBUS_SEND_FALSE, null]) {
      assert.equal(linuxTrayAvailable(wayland, () => reply), false);
    }
  });

  it('counts on the older X11 tray, but not under GNOME', () => {
    assert.equal(linuxTrayAvailable(x11, () => ''), true);
    assert.equal(linuxTrayAvailable({ DISPLAY: ':0', XDG_CURRENT_DESKTOP: 'ubuntu:GNOME' }, () => ''), false);
  });
});
