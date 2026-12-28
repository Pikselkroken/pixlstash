/**
 * Interpreter flag that goes before `-m` or `-c` in every Python run the shell
 * starts.
 *
 * Without it Python puts the current folder first on `sys.path`. A `pixlstash`
 * package (or `pip`, `json`, `platformdirs`) in the folder the app, the CLI or
 * an agent's `pixlstash-mcp` was started from is then imported instead of the
 * bundled one, so the runtime runs code from that folder. `-P` (Python 3.11+)
 * drops that entry for this one process. Unlike `PYTHONSAFEPATH` it is not
 * passed on to the processes the backend starts itself. A dev run still imports
 * its checkout, which it puts on `PYTHONPATH` explicitly (see `devPythonPath`).
 */
export const SAFE_PATH = '-P';

/**
 * Take the user's own Python setup out of `env`. A packaged app does this to its
 * environment at start, because every Python run inherits it. The folders of
 * `PYTHONPATH` come before the bundled packages, and `PYTHONHOME` replaces the
 * bundled standard library, so either can keep the runtime from starting.
 */
export function dropUserPythonSetup(env: NodeJS.ProcessEnv): void {
  delete env.PYTHONPATH;
  delete env.PYTHONHOME;
}
