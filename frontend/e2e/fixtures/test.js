import { test as base, expect } from '@playwright/test'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { isDeepStrictEqual } from 'node:util'
import { GridPage } from '../pages/GridPage.js'
import { Lightbox } from '../pages/Lightbox.js'
import { SettingsDialog } from '../pages/SettingsDialog.js'
import { SideBar } from '../pages/SideBar.js'
import { ShareDialog } from '../pages/ShareDialog.js'
import { ReviewSessions } from '../pages/ReviewSessions.js'
import { NoticeHost } from '../pages/NoticeHost.js'
import { DuplicateQueuePage } from '../pages/DuplicateQueuePage.js'
import { WorkflowsPage } from '../pages/WorkflowsPage.js'

const __dirname = dirname(fileURLToPath(import.meta.url))
const TOKEN_PATH = resolve(__dirname, '../.auth/token.json')
const SETTINGS_PATH = resolve(__dirname, '../.auth/settings.json')
const SETTINGS_URL = '/api/v1/users/me/config'
// Part of the settings the server sends, but refused when sent back.
const READ_ONLY_SETTINGS = new Set([
  'sort_order',
  'ai_toolkit_configured',
  'ai_toolkit_repo_path',
  'ai_toolkit_python',
  'ai_toolkit_commit',
])

// Per-run credentials minted by global-setup (token + username + password).
// The ALL-scope token authenticates the apiContext; the password lets the
// logout spec mint an isolated session (see loginToFreshSession).
function readCredentials() {
  return JSON.parse(readFileSync(TOKEN_PATH, 'utf8'))
}

/**
 * A request context signed in with the run's ALL-scope token.
 *
 * Each request opens its own connection. The backend closes a connection that
 * was idle for 5 s, and a request sent on it at that moment fails with
 * ECONNRESET.
 */
function ownerApi(playwright, baseURL) {
  const { token } = readCredentials()
  return playwright.request.newContext({
    baseURL,
    extraHTTPHeaders: { Authorization: `Bearer ${token}`, Connection: 'close' },
  })
}

/** Set every user setting to the value it had when global-setup finished. */
export async function putSettingsBack(api) {
  const start = JSON.parse(readFileSync(SETTINGS_PATH, 'utf8'))
  const read = await api.get(SETTINGS_URL)
  expect(read.ok(), await read.text()).toBe(true)
  const now = await read.json()
  const changed = Object.entries(start).filter(
    ([key, value]) =>
      !READ_ONLY_SETTINGS.has(key) && !isDeepStrictEqual(now[key], value),
  )
  if (!changed.length) return
  const saved = await api.patch(SETTINGS_URL, {
    data: Object.fromEntries(changed),
  })
  expect(saved.ok(), await saved.text()).toBe(true)
}

// The e2e suite must never depend on pixlstash.dev being reachable, and a
// context that does reach it is a live check-in against production (see
// issue #1213 and useVersionCheck.js's VERSION_CHECK_STORAGE_KEY — every
// fresh Playwright context starts with empty localStorage, so its 24h
// throttle never applies). Blocked in BOTH fixtures, because neither alone
// reaches every context:
//
//   * `browser` - several specs (auth.spec.js, sharing.spec.js,
//     read-only-features.spec.js, loginToFreshSession below) mint their own
//     storage-less context via `browser.newContext()` directly, which no
//     override of the built-in `context`/`page` fixtures ever sees.
//   * `context` - under `npm run test:e2e:ui` Playwright reuses one context,
//     and the built-in `context` fixture then calls
//     `browserImpl._newContextForReuse()` instead of `browser.newContext()`
//     (playwright/lib/index.js), so the wrapper below never runs. That is the
//     mode a developer iterates in, so it is the worst one to leave open.
//
// The two overlap in the ordinary case and a context gets the route twice,
// which costs nothing: both handlers abort.
const PRODUCTION_HOST_PATTERN = 'https://pixlstash.dev/**'

/**
 * Read the SPA's per-tab client id from sessionStorage. This is the id
 * `apiClient` attaches as `X-Client-Id` on every mutating request, and the id
 * `useGridRealtimeSync` compares against an event's `origin_client_id` to decide
 * own-echo (suppress) vs. foreign (pill). The grid-refresh own-change tests
 * drive a mutation through `apiContext` WITH this header to simulate the user's
 * own action from their own tab. Must be read AFTER the SPA has booted (the id
 * is generated lazily by useWsStore on first store access).
 *
 * @param {import('@playwright/test').Page} page
 * @returns {Promise<string|null>}
 */
export function readClientId(page) {
  return page.evaluate(() => sessionStorage.getItem('pixlstash:clientId'))
}

/**
 * Attach a WebSocket frame sniffer to a page and return a live handle for
 * asserting what the grid actually received. The grid is fully event-driven
 * over /ws/updates, so counting the inbound frames is the direct measurement
 * for both grid-refresh defect classes: "how many refresh-driving events
 * arrived" (continuous-refresh) and "did an event carry origin_client_id"
 * (pill-on-own-change).
 *
 * Attaches `page.on('websocket')` + `ws.on('framereceived')` and parses every
 * inbound text frame as JSON (non-JSON / control frames are ignored). Capture
 * starts the moment this is called, so call it in the test body (or beforeEach)
 * BEFORE the page navigates — the SPA opens /ws/updates during load, and a
 * listener attached during fixture setup (before the per-test page lifecycle)
 * misses that socket on the 2nd+ test of a file. Attaching right before
 * `grid.goto()` is reliable across the whole file.
 *
 * @param {import('@playwright/test').Page} page
 * @returns {{
 *   frames: Array<Object>,
 *   ofType: (type: string) => Array<Object>,
 *   countOfType: (type: string) => number,
 *   gridDriving: () => Array<Object>,
 *   clear: () => void,
 * }}
 */
export function attachWsSniffer(page) {
  // Grid-driving wire types: the message types App.vue routes into the grid
  // realtime-sync decision table or the wsTagUpdate path. These are the frames
  // that can move the grid / raise a pill.
  const GRID_DRIVING_TYPES = new Set([
    'pictures_changed',
    'picture_imported',
    'tags_changed',
    'descriptions_changed',
    'characters_changed',
  ])
  const frames = []

  page.on('websocket', (ws) => {
    // Only the updates socket carries grid events; ignore any other socket.
    if (!ws.url().includes('/ws/updates')) return
    ws.on('framereceived', (data) => {
      const text = typeof data.payload === 'string' ? data.payload : null
      if (text == null) return
      let parsed
      try {
        parsed = JSON.parse(text)
      } catch {
        // Non-JSON frame (heartbeat / control); not grid-relevant.
        return
      }
      frames.push(parsed)
    })
  })

  return {
    frames,
    ofType: (type) => frames.filter((f) => f?.type === type),
    countOfType: (type) => frames.filter((f) => f?.type === type).length,
    gridDriving: () => frames.filter((f) => GRID_DRIVING_TYPES.has(f?.type)),
    clear: () => {
      frames.length = 0
    },
  }
}

/**
 * Mint a brand-new backend session and return a page that uses ONLY that
 * session — never the shared storageState cookie. Use this for any spec that
 * invalidates its own session (logout), so it cannot pop the shared session
 * out of the backend's in-memory active_session_ids map and break other specs.
 */
export async function loginToFreshSession(browser, baseURL) {
  const { username, password } = readCredentials()
  // A storage-less context: POST /login mints a fresh session_id cookie that
  // belongs to this context alone.
  const context = await browser.newContext({ baseURL, storageState: undefined })
  const res = await context.request.post('/api/v1/login', {
    data: { username, password },
  })
  if (!res.ok()) {
    await context.close()
    throw new Error(`fresh login failed (${res.status()}): ${await res.text()}`)
  }
  const page = await context.newPage()
  return { context, page }
}

export const test = base.extend({
  // The specs share one user, and a spec that changes a setting puts it back
  // in a hook. If that hook fails, the value stays, and the retry reads it as
  // the one to put back. Playwright starts a new worker after every failure,
  // so this runs before the retry and before any later spec.
  startSettings: [
    async ({ playwright }, use, workerInfo) => {
      const api = await ownerApi(playwright, workerInfo.project.use.baseURL)
      await putSettingsBack(api)
      await api.dispose()
      await use()
    },
    { scope: 'worker', auto: true },
  ],

  // Wrap the worker's single Browser so every context minted through
  // `newContext` - including the ones specs mint by hand - aborts production.
  browser: async ({ browser }, use) => {
    const newContext = browser.newContext.bind(browser)
    browser.newContext = async (...args) => {
      const context = await newContext(...args)
      await context.route(PRODUCTION_HOST_PATTERN, (route) => route.abort())
      return context
    }
    await use(browser)
  },

  // And the context the built-in fixture hands out, which in UI mode is a
  // reused one that never passed through `newContext` above.
  context: async ({ context }, use) => {
    await context.route(PRODUCTION_HOST_PATTERN, (route) => route.abort())
    await use(context)
  },

  // A spec's route handler that passes a poll through (`route.fetch()`) can
  // still be waiting on the server when the test ends: the context closes
  // under it and the test fails after it passed. Drop the handlers first.
  page: async ({ page }, use) => {
    await use(page)
    await page.unrouteAll({ behavior: 'ignoreErrors' })
  },

  // The minted credentials object: { token, username, password }.
  // Playwright resolves a fixture's dependencies by parsing this destructuring
  // pattern, so a fixture that needs none must still be written `({}, use)`.
  // `(_, use)` is rejected by Playwright at runtime, so the rule is disabled
  // here rather than the code changed.
  // eslint-disable-next-line no-empty-pattern
  credentials: async ({}, use) => {
    await use(readCredentials())
  },

  // An authenticated API request context (ALL scope) for reading entity IDs
  // and asserting backend truth after a UI mutation. Honours the project
  // baseURL so it hits the same e2e backend the browser does.
  apiContext: async ({ playwright, baseURL }, use) => {
    const ctx = await ownerApi(playwright, baseURL)
    await use(ctx)
    await ctx.dispose()
  },

  // Page-object helpers bound to the current page.
  grid: async ({ page }, use) => {
    await use(new GridPage(page))
  },
  lightbox: async ({ page }, use) => {
    await use(new Lightbox(page))
  },
  settings: async ({ page }, use) => {
    await use(new SettingsDialog(page))
  },
  sidebar: async ({ page }, use) => {
    await use(new SideBar(page))
  },
  shareDialog: async ({ page }, use) => {
    await use(new ShareDialog(page))
  },
  reviews: async ({ page }, use) => {
    await use(new ReviewSessions(page))
  },
  // The Duplicates destination (§21). Its own page object rather than an
  // extension of GridPage: the queue replaces the grid rather than layering
  // over it, and shares none of its selectors.
  duplicates: async ({ page }, use) => {
    await use(new DuplicateQueuePage(page))
  },
  // The Workflows screen: its card grid, a card's verb menu and the rail.
  workflows: async ({ page }, use) => {
    await use(new WorkflowsPage(page))
  },
  // The notice surface (NoticeHost.vue). Call `notices.installHooks()` BEFORE
  // the first navigation — the store seam is an addInitScript.
  notices: async ({ page }, use) => {
    await use(new NoticeHost(page))
  },
})

export { expect }
