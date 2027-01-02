import { execFile } from 'node:child_process';

const WATCHER = 'org.kde.StatusNotifierWatcher';
const PROPERTY = 'IsStatusNotifierHostRegistered';
const PROPERTIES_GET = 'org.freedesktop.DBus.Properties.Get';

/** The same property read with either tool; a desktop has at least one of them. */
const QUERIES: [string, string[]][] = [
  [
    'dbus-send',
    ['--session', '--print-reply', `--dest=${WATCHER}`, '/StatusNotifierWatcher', PROPERTIES_GET, `string:${WATCHER}`, `string:${PROPERTY}`],
  ],
  [
    'gdbus',
    ['call', '--session', '--dest', WATCHER, '--object-path', '/StatusNotifierWatcher', '--method', PROPERTIES_GET, WATCHER, PROPERTY],
  ],
];

/** Run a command: its stdout, '' when it failed, or null when it is not installed. */
export type RunCommand = (command: string, args: string[]) => Promise<string | null>;

// Not spawnSync: a session bus that hangs would hold up the window until the timeout.
const runCommand: RunCommand = (command, args) =>
  new Promise((resolve) => {
    execFile(command, args, { encoding: 'utf8', timeout: 2000 }, (error, stdout) => {
      if (error?.code === 'ENOENT') resolve(null);
      else resolve(error ? '' : stdout);
    });
  });

/**
 * Whether this Linux desktop can show a tray icon. Electron does not say: with
 * no tray `new Tray()` succeeds and shows nothing. This repeats Chromium's own
 * two attempts:
 *
 * 1. The session bus has a StatusNotifierWatcher with a registered host.
 * 2. Otherwise the older X11 tray. It cannot be queried without an X client, so
 *    it is assumed on X11 (small window managers have only that one), except
 *    where it cannot exist: a Wayland session, and GNOME, which removed it.
 */
export async function linuxTrayAvailable(
  env: NodeJS.ProcessEnv = process.env,
  run: RunCommand = runCommand,
): Promise<boolean> {
  for (const [command, args] of QUERIES) {
    const reply = await run(command, args);
    if (reply === null) continue;
    if (/\btrue\b/.test(reply)) return true;
    break;
  }
  const isGnome = (env.XDG_CURRENT_DESKTOP ?? '').split(':').includes('GNOME');
  return !env.WAYLAND_DISPLAY && !isGnome;
}
