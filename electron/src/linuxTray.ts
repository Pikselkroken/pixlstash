import { spawnSync } from 'node:child_process';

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
export type RunCommand = (command: string, args: string[]) => string | null;

const runCommand: RunCommand = (command, args) => {
  const result = spawnSync(command, args, { encoding: 'utf8', timeout: 2000 });
  if ((result.error as NodeJS.ErrnoException | undefined)?.code === 'ENOENT') return null;
  return result.status === 0 ? result.stdout : '';
};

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
export function linuxTrayAvailable(
  env: NodeJS.ProcessEnv = process.env,
  run: RunCommand = runCommand,
): boolean {
  for (const [command, args] of QUERIES) {
    const reply = run(command, args);
    if (reply === null) continue;
    if (/\btrue\b/.test(reply)) return true;
    break;
  }
  const isGnome = (env.XDG_CURRENT_DESKTOP ?? '').split(':').includes('GNOME');
  return !env.WAYLAND_DISPLAY && !isGnome;
}
