import { resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

/**
 * The lookup key for a path, matching the platform's own idea of path identity:
 * resolved, and case-folded on Windows only.
 *
 * THE canonical rule, re-exported by `config.ts` (which cannot own it - it
 * imports `electron` at module load, and this module is loaded by tests that
 * have no Electron). Two copies of this rule is exactly the bug #1206 item 2
 * describes: `config.ts` folded case and this file did not, so a `file://` URL
 * whose drive letter came back in a different case than `RENDERER_DIR` spells
 * it made {@link isBundledRendererPage} answer false for the wizard page
 * itself - and `requireSetupRenderer` then refused every `setup:*` channel,
 * with no way through first-run setup.
 *
 * Windows filesystems are case-insensitive, so `C:\\x` and `c:\\x` are one
 * directory. POSIX is case-SENSITIVE, where folding would let `/opt/Renderer`
 * pass as `/opt/renderer` - a different directory, and one we did not bundle.
 *
 * It does NOT trim, on either platform, and `config.ts`'s two callers trim their
 * own input instead. Trimming a path someone TYPED is that file's job - its
 * readonly wizard field arrives trimmed by the renderer, so padding has to be
 * forgiven there. Here the path was parsed out of a `file://` URL, where
 * forgiving it only widens an equality boundary: on POSIX `setup.html%20`,
 * `%0A` and `%09` are three different files that would each answer true for the
 * bundled wizard page. Win32 does strip a component's trailing spaces, so
 * trimming would be *defensible* there - but nothing we load is padded
 * (`RENDERER_DIR` comes from `__dirname`, the sender URL from Chromium), so
 * refusing a padded spelling costs nothing and one rule is easier to keep right
 * than two. Two different jobs; the one only `config.ts` needs stays there.
 */
export function pathKey(path: string, platform: NodeJS.Platform = process.platform): string {
  const resolved = resolve(path);
  return platform === 'win32' ? resolved.toLowerCase() : resolved;
}

/**
 * A URL safe to write to the log: enough to identify what was blocked, never
 * the `user:password@` userinfo the URL may carry and never a page-authored
 * payload. Schemes with no origin report origin `null`; of those only `file:`
 * has a path worth logging (it names a real file), while a `data:` or
 * `javascript:` "path" IS the attacker-controlled body, so it is dropped and
 * only the scheme (plus the `data:` media type) is kept.
 */
export function redactUrl(target: string): string {
  let url: URL;
  try {
    url = new URL(target);
  } catch {
    return '<unparseable URL>';
  }
  let rendered: string;
  if (url.origin !== 'null') {
    // A share link's file name IS its token.
    rendered = url.pathname.startsWith('/share/')
      ? `${url.origin}/share/<redacted>`
      : url.origin + url.pathname;
  } else if (url.protocol === 'file:') {
    rendered = `file://${url.pathname}`;
  } else if (url.protocol === 'data:') {
    rendered = `data:${url.pathname.split(',')[0]},<redacted>`;
  } else {
    rendered = `${url.protocol}<redacted>`;
  }
  return rendered.length > 200 ? `${rendered.slice(0, 200)}…` : rendered;
}

/**
 * True only when `target` is exactly the bundled renderer file `page`.
 *
 * SECURITY: the first-run wizard and the app share one window and one preload,
 * so `setup.html` and the library page reach the same `ipcMain` handlers and a
 * `webContents` binding cannot tell them apart - the only thing that differs is
 * the document currently loaded in the sender. This answers that question for
 * the `setup:*` channels, which are the wizard's alone: `setup:commit` rewrites
 * the server config (dropping `external_server_enabled` and `port`, setting
 * `require_ssl: false`), repoints the library and restarts the backend.
 *
 * Deliberately stricter than {@link isAllowedNavigation}, which allows the whole
 * renderer directory because every file in it is ours to load. Here one named
 * file is the answer, so `index.html` and `permissions.html` are refused too.
 * The path is resolved and compared whole: a prefix test would accept a sibling
 * directory sharing the prefix, and `fileURLToPath` is what stops a percent-
 * encoded traversal reaching the comparison as text. Compared through
 * {@link pathKey}, so the two halves may disagree about casing on Windows -
 * where they name one directory - and never on POSIX, where they do not.
 */
export function isBundledRendererPage(
  target: string,
  rendererDir: string,
  page: string,
  platform: NodeJS.Platform = process.platform,
): boolean {
  let url: URL;
  try {
    url = new URL(target);
  } catch {
    return false;
  }
  if (url.protocol !== 'file:') return false;
  try {
    const dir = rendererDir.endsWith(sep) ? rendererDir : rendererDir + sep;
    return pathKey(fileURLToPath(url), platform) === pathKey(resolve(dir, page), platform);
  } catch {
    return false;
  }
}

/**
 * True only when `target` is a page served by the running backend itself.
 *
 * SECURITY: the counterpart to {@link isBundledRendererPage}, for the channels
 * that belong to the *app* rather than to the wizard. `server:setSettings`
 * flips `external_server_enabled` on, sets `host` to `0.0.0.0`, can clear
 * `require_ssl`, and restarts the backend - turning a local photo application
 * into a network service. That is the app's Settings dialog's job and nothing
 * else's, so a bundled `file://` page (the wizard, the splash, the permission
 * repair screen) is refused here even though the navigation guard is happy to
 * load it.
 *
 * Stricter than {@link isAllowedNavigation} in the other direction: only the
 * exact origin of the page actually loaded counts, never a `file://` URL and
 * never the pre-backend loopback fallback. Before the backend is up there is no
 * app, so `currentUrl` being null refuses everything.
 *
 * **What this does not do:** it does not defend against hostile JavaScript
 * running *inside* the app's own origin, which would pass. Nothing at this
 * boundary can - the app is the legitimate caller. It removes the other
 * renderer surfaces, and the backend's own refusal to expose an external
 * listener without an owner password (`listeners.py`) is what stands behind it.
 */
export function isBackendOrigin(target: string, currentUrl: string | null): boolean {
  if (!currentUrl) return false;
  let url: URL;
  let current: URL;
  try {
    url = new URL(target);
    current = new URL(currentUrl);
  } catch {
    return false;
  }
  // Same three rules isAllowedNavigation applies, for the same reasons: an
  // embedded credential is never part of anything we loaded, and an opaque
  // scheme can carry a matching origin (`blob:http://127.0.0.1:1234/x`) while
  // being a document the page authored rather than one the backend served.
  if (url.username || url.password) return false;
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return false;
  return url.origin === current.origin;
}

/**
 * Decide whether the window may load `target` - used by BOTH the top-level
 * navigation guard and `setWindowOpenHandler`, so the origin policy lives in one
 * place the way the scheme policy already does. The privileged
 * `pixlstashDesktop` preload bridge stays injected across same-window
 * navigation (and is inherited by a child window), so any off-origin page that
 * loaded here could call high-impact IPC (setServerSettings, commitSetup,
 * installAccelerator, …). We therefore allow ONLY the content we load ourselves
 * and block everything else (deny-by-default):
 *
 *  - `file://` - ONLY files inside our own packaged renderer directory
 *    (renderer/index.html splash, renderer/setup.html, their assets). A blanket
 *    `file:` allow would let a navigated page load any local HTML under the
 *    privileged preload, so we resolve the target path and require it to live
 *    under `rendererDir`.
 *  - the live loopback backend origin - http://127.0.0.1:<ephemeral port>. The
 *    port is chosen fresh per backend launch, so the allowed origin is derived
 *    from the URL we actually loaded (`currentUrl`), never hardcoded. Before the
 *    backend is up `currentUrl` is null; we then permit only the loopback host
 *    (127.0.0.1 / localhost over http) so an in-flight load isn't broken, while
 *    still excluding every non-loopback origin.
 *
 * Every host check compares the PARSED hostname, never a string prefix: a prefix
 * test lets `http://127.0.0.1.example.com/` and `http://localhost.example.com/`
 * through as "loopback" (#1020). The scheme is checked too, because an opaque
 * scheme can carry a matching origin - `new URL('blob:http://127.0.0.1:1234/x')`
 * reports origin `http://127.0.0.1:1234` - and such a document is authored by
 * the page, not served by us.
 */
export function isAllowedNavigation(
  target: string,
  currentUrl: string | null,
  rendererDir: string,
  platform: NodeJS.Platform = process.platform,
): boolean {
  let url: URL;
  try {
    url = new URL(target);
  } catch (e) {
    console.warn(`[nav] blocking navigation to unparseable URL ${redactUrl(target)}:`, e);
    return false;
  }
  // Embedded credentials are never part of anything we load ourselves, and
  // `url.origin` deliberately ignores them - so refuse them rather than let
  // `http://someone@127.0.0.1:<port>/` reach the backend as the loopback origin.
  if (url.username || url.password) {
    console.warn(`[nav] blocking URL carrying embedded credentials: ${redactUrl(target)}`);
    return false;
  }
  // Local bundled pages (splash / setup wizard): allow ONLY our own renderer
  // files, never an arbitrary file:// path (which would still carry the preload).
  // Normalise the trailing separator here rather than trust the caller: without
  // it a sibling directory sharing the prefix (…/renderer-evil) would pass.
  if (url.protocol === 'file:') {
    // Through pathKey for the same reason isBundledRendererPage is: on Windows
    // a differently-cased drive letter names the same directory, and refusing
    // it would block our own bundled pages from loading.
    const base = pathKey(rendererDir, platform);
    try {
      const path = pathKey(fileURLToPath(url), platform);
      return path === base || path.startsWith(base + sep);
    } catch (e) {
      console.warn(`[nav] blocking unresolvable file:// URL ${redactUrl(target)}:`, e);
      return false;
    }
  }
  // Everything else must be a real http(s) document; blob:/data:/about: and any
  // custom scheme are refused before the origin comparison below sees them.
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return false;
  // The running backend, pinned to the exact loopback origin we loaded. Once we
  // know that origin it is the ONLY http one allowed - another port on the same
  // loopback host is a different local service, and letting the window load it
  // would carry the privileged preload bridge onto its pages.
  if (currentUrl) {
    try {
      return url.origin === new URL(currentUrl).origin;
    } catch (e) {
      console.warn(`[nav] could not parse current backend URL ${redactUrl(currentUrl)}:`, e);
    }
  }
  // Fallback before the backend URL is known: only the loopback host over http.
  return url.protocol === 'http:' && (url.hostname === '127.0.0.1' || url.hostname === 'localhost');
}

/**
 * A workflow id, as `?pixlstash_workflow=` carries it: `auto:` and the core
 * hash for an automatic group, or `manual:` and the uuid hex of a manual
 * workflow. The backend's `WORKFLOW_ID_PATTERN`
 * (`pixlstash/utils/workflow_ids.py`) is the same rule.
 */
const WORKFLOW_ID_RE = /^(?:auto:[0-9a-f]{64}|manual:[0-9a-f]{32})$/;

/**
 * What the backend holds a run as for ComfyUI to open, as `?pixlstash_run=`
 * carries it: 32 hex characters (`POST /workflows/run/opening`).
 */
const RUN_OPENING_RE = /^[0-9a-f]{32}$/;

/**
 * The operations a *Clone & edit* link may name, as `?pixlstash_guide=` carries
 * them: the ids in `frontend/src/utils/workflowOperations.js`, held to them by
 * a test.
 */
const GUIDE_OPERATIONS = new Set([
  'character_sheet',
  'object_sheet',
  'img2img',
  'inpaint',
  'outpaint',
  'face_detailer',
]);

/** As much as `?pixlstash_guide_why=` may hold: what the frontend cuts it to. */
const MAX_GUIDE_WHY = 200;

/**
 * Whether the parameters after the workflow are ones a link of ours has:
 * none, *Open original*'s flag, or *Clone & edit*'s operation with, after it,
 * why PixlStash could not change the workflow itself.
 */
function knownWorkflowExtras(extras: [string, string][]): boolean {
  if (extras.length === 0) return true;
  const [[name, value], why] = extras;
  if (name === 'pixlstash_original') return extras.length === 1 && value === '1';
  if (name !== 'pixlstash_guide' || !GUIDE_OPERATIONS.has(value)) return false;
  if (!why) return true;
  return extras.length === 2 && why[0] === 'pixlstash_guide_why' && why[1].length <= MAX_GUIDE_WHY;
}

/**
 * The URL `desktop:openComfyui` may hand to the OS browser, or `null`.
 *
 * `openExternalSafely` refuses plain `http:` because nothing in the app links
 * out over it, and a ComfyUI almost always IS plain `http:`. So the Workflow
 * tab's *Open in ComfyUI* gets its own channel, and this is the whole of what
 * it will open: an `http(s)` address with no credentials in it, no fragment,
 * and one query parameter, `pixlstash_workflow`, holding a workflow id. Beside
 * it only what the ComfyUI-PixlStash node reads (`knownWorkflowExtras`):
 * `pixlstash_original=1`, which *Open original in ComfyUI* adds, or the
 * operation and the reason *Clone & edit* adds. The reason is the one free
 * text in here: it is short, and the node shows it as text.
 * The Run popup's *Open in ComfyUI* is the one other shape: `pixlstash_run`,
 * the run the backend holds, then `pixlstash_of`, the workflow it is of, and
 * nothing beside the two. Comfy Cloud, which has none of our nodes, is opened
 * on the folder a workflow was saved to there: `workflows`, alone.
 * The host is not checked: ComfyUI is wherever the owner configured it, and
 * main cannot read that setting without the renderer's session. What this
 * stops is the channel being a general "open any link" door.
 */
export function comfyuiOpenTarget(raw: unknown): string | null {
  if (typeof raw !== 'string' || raw.length > 2048) return null;
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return null;
  if (url.username || url.password || url.hash) return null;
  const keys = [...url.searchParams.keys()];
  // A workflow's copy on Comfy Cloud: its own site, and a folder we named.
  if (keys[0] === 'workflows') {
    const ours = /^PixlStash-[0-9a-f]{8}$/.test(url.searchParams.get('workflows') ?? '');
    const onCloud = url.origin === 'https://cloud.comfy.org' && url.pathname === '/';
    return keys.length === 1 && ours && onCloud ? url.toString() : null;
  }
  if (keys[0] === 'pixlstash_run') {
    if (keys.length !== 2 || keys[1] !== 'pixlstash_of') return null;
    if (!RUN_OPENING_RE.test(url.searchParams.get('pixlstash_run') ?? '')) return null;
    if (!WORKFLOW_ID_RE.test(url.searchParams.get('pixlstash_of') ?? '')) return null;
    return url.toString();
  }
  if (keys[0] !== 'pixlstash_workflow') return null;
  if (!knownWorkflowExtras([...url.searchParams.entries()].slice(1))) return null;
  if (!WORKFLOW_ID_RE.test(url.searchParams.get('pixlstash_workflow') ?? '')) {
    return null;
  }
  return url.toString();
}

/**
 * Whether a window going from `from` to `to` lands on another origin: a
 * backend restarted on a new port, or a bundled setup page. A URL that does
 * not parse (the empty URL of a window that has loaded nothing yet) leaves
 * nothing behind, so it answers false.
 */
export function changesOrigin(from: string, to: string): boolean {
  if (!URL.canParse(from) || !URL.canParse(to)) return false;
  return new URL(from).origin !== new URL(to).origin;
}
