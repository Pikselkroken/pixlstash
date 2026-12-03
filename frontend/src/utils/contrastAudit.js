/**
 * Contrast audit for the status-colour and olive-foreground token families in
 * `src/main.js`.
 *
 * Why this exists: on 2026-07-26 the dark-mode status hues were deepened in one
 * pass. That was right for the FILL tier and wrong for `dark-surface-<status>`,
 * which is a FOREGROUND family - it styles 11px semibold labels on chrome that
 * stays dark in both themes. Three of the four dropped to 2.48:1 – 2.97:1 and
 * nothing caught it, because a token pair is only measured if some test happens
 * to render it. The Playwright suite covers the notice card and nothing else.
 *
 * So the hues are parsed straight out of `main.js` rather than duplicated here:
 * a value that changes there is re-measured here on the next run, and cannot
 * drift out of sync the way the hand-written `// 5.51:1` comments did.
 *
 * Run it:      npm run audit:contrast
 * Enforced by: src/utils/contrastAudit.test.js
 */

import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, resolve } from 'node:path'

const HERE = dirname(fileURLToPath(import.meta.url))
const MAIN_JS = resolve(HERE, '../main.js')

const LEVELS = ['error', 'warning', 'success', 'info']

/**
 * The ink a hovered row washes itself with (`--hover-wash`, style.css): the
 * text colour at 16%. A `surface-<status>` label on a hovered `panel` row is
 * the tightest ground the foreground family is drawn on.
 */
const HOVER_INK = { light: '#23211d', dark: '#f2e5da' }
const HOVER_WASH = 0.16

/**
 * The deliberately-dark surfaces. These stay dark in BOTH themes, which is the
 * whole reason `dark-surface-<status>` is a separate family.
 */
const DARK_CHROME = { light: '#242628', dark: '#181b20' }

/** Tint alphas the notice host composites a status hue at (NoticeHost.vue). */
const TINT_ON_THEME_SURFACE = 0.08
const TINT_ON_DARK_CHROME = 0.14

/**
 * WCAG floors. 4.5 is the normal-text floor: `dark-surface-<status>` styles
 * `--text-2xs` (11px) semibold labels in the Tags view, which is not large
 * text. 2.5 is the notice rail's authored floor - it is decorative
 * reinforcement (the glyph carries the variant) but must still read as a mark.
 */
const FLOOR_TEXT = 4.5
const FLOOR_RAIL = 2.5
/**
 * The app's own text floor (design system `tokens/colors.css`: "text 4:1"),
 * for the foreground families `surface-<status>`, `selected-ink` and
 * `surface-tertiary`. A hovered
 * row costs a lifted hue most of its margin, which is why this is 4 and not
 * the 4.5 the older pairs above were authored against.
 */
const FLOOR_SURFACE_TEXT = 4

/**
 * The teal wash of the Workflow tab's shelf of unsaved changes: `tertiary` at
 * this alpha over the rail (`.wftab-draft`, WorkflowTab.vue). The tightest
 * ground `surface-tertiary` is drawn on.
 */
const UNSAVED_WASH = 0.26

const STYLE_CSS = resolve(HERE, '../style.css')

/**
 * The drive meter's empty track against the chrome it sits on and against the
 * `surface-<status>` fill beside it. 3:1 on both sides does not fit between
 * the canvas and the fill (light tops out at 2.43 each), so this is the floor
 * a drawn track must still clear; the old black trough measured 1.17 - 1.25.
 */
const FLOOR_METER_TRACK = 2.3

/** `#rrggbb` → `{r,g,b}`. Tolerates stray whitespace in the source value. */
export function parseHex(value) {
  const h = String(value).trim().replace(/^#/, '')
  if (!/^[0-9a-f]{6}$/i.test(h)) {
    throw new Error(`Not a 6-digit hex colour: ${JSON.stringify(value)}`)
  }
  return {
    r: parseInt(h.slice(0, 2), 16),
    g: parseInt(h.slice(2, 4), 16),
    b: parseInt(h.slice(4, 6), 16),
  }
}

/** WCAG 2.x relative luminance. Matches `frontend/e2e/pages/NoticeHost.js`. */
function luminance(c) {
  const ch = [c.r, c.g, c.b].map((v) => {
    const s = v / 255
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4
  })
  return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]
}

/** Accept either `#rrggbb` or an already-parsed `{r,g,b}`. */
function toRgb(value) {
  return typeof value === 'string' ? parseHex(value) : value
}

/** WCAG contrast ratio between two opaque colours, either order. */
export function contrastRatio(a, b) {
  const la = luminance(toRgb(a))
  const lb = luminance(toRgb(b))
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05)
}

/**
 * Composite a translucent hue over an opaque background.
 *
 * Channels stay FRACTIONAL. The e2e helper does the same, and rounding to 8-bit
 * here would shift a ratio by ~0.002 - enough for this audit and the Playwright
 * assertion to disagree about a pair sitting on its floor. Use `toHex` when a
 * composited colour needs to be displayed.
 */
export function composite(fg, bg, alpha) {
  const f = toRgb(fg)
  const b = toRgb(bg)
  const mix = (x, y) => x * alpha + y * (1 - alpha)
  return { r: mix(f.r, b.r), g: mix(f.g, b.g), b: mix(f.b, b.b) }
}

/** `{r,g,b}` → `#rrggbb`, rounding to 8-bit only at the point of display. */
export function toHex(c) {
  return (
    '#' +
    [c.r, c.g, c.b]
      .map((v) => Math.round(v).toString(16).padStart(2, '0'))
      .join('')
  )
}

/**
 * Pull the two `colors: { … }` blocks out of `main.js`.
 *
 * A regex rather than an import because `main.js` boots the whole app (Vue,
 * Vuetify, the router) the moment it is evaluated. The block is a flat map of
 * string literals, so there is nothing here a parser would do better.
 */
export function readThemeColors(source = readFileSync(MAIN_JS, 'utf8')) {
  const themes = {}
  for (const [name, marker] of [
    ['light', 'pixlStashLight'],
    ['dark', 'pixlStashDark'],
  ]) {
    const start = source.indexOf(`const ${marker} = {`)
    if (start === -1) throw new Error(`Could not find "const ${marker}" in main.js`)
    const open = source.indexOf('colors: {', start)
    if (open === -1) throw new Error(`Could not find the colors block for ${marker}`)
    const close = source.indexOf('\n  },', open)
    if (close === -1) throw new Error(`Unterminated colors block for ${marker}`)

    const block = source.slice(open, close)
    const colors = {}
    // `key: "#hex"` or `"quoted-key": "#hex"`, ignoring trailing comments.
    for (const m of block.matchAll(/^\s*"?([\w-]+)"?:\s*"([^"]+)"/gm)) {
      colors[m[1]] = m[2]
    }
    if (Object.keys(colors).length === 0) {
      throw new Error(`Parsed no colours for ${marker} - has main.js changed shape?`)
    }
    themes[name] = colors
  }
  return themes
}

/**
 * `--drive-meter-track` per theme, read from the two theme blocks in
 * `style.css` so the audit measures the alpha that ships.
 *
 * @returns {{light:{key,alpha}, dark:{key,alpha}}} the ink key and its alpha.
 */
export function readDriveMeterTrack(source = readFileSync(STYLE_CSS, 'utf8')) {
  const tracks = {}
  for (const [name, marker] of [
    ['light', '.v-theme--pixlStashLight {'],
    ['dark', '.v-theme--pixlStashDark {'],
  ]) {
    const start = source.indexOf(marker)
    if (start === -1) throw new Error(`Could not find "${marker}" in style.css`)
    const block = source.slice(start, source.indexOf('\n}', start))
    const m = block.match(
      /--drive-meter-track:\s*rgba\(var\(--v-theme-([\w-]+)\),\s*([\d.]+)\)/,
    )
    if (!m) throw new Error(`No --drive-meter-track in the ${name} theme block`)
    tracks[name] = { key: m[1], alpha: Number(m[2]) }
  }
  return tracks
}

/**
 * Measure every status pair in both themes.
 *
 * @returns {Array<{group,name,fg,bg,ratio,floor,pass}>} one row per pair.
 */
export function auditContrast(
  themes = readThemeColors(),
  meterTracks = readDriveMeterTrack(),
) {
  const rows = []
  const add = (group, name, fg, bg, floor) => {
    const ratio = contrastRatio(fg, bg)
    rows.push({
      group,
      name,
      fg: typeof fg === 'string' ? fg : toHex(fg),
      bg: typeof bg === 'string' ? bg : toHex(bg),
      ratio,
      floor,
      pass: ratio >= floor,
    })
  }

  for (const theme of ['light', 'dark']) {
    const c = themes[theme]
    const chrome = DARK_CHROME[theme]

    const need = (key) => {
      const v = c[key]
      if (!v) throw new Error(`${theme} theme is missing "${key}"`)
      return v
    }
    // The ground a status hue is rendered against: the theme's own surface.
    const surface = need('surface')

    // The authored label on its solid fill. This is the pair the stale
    // `// 5.51:1` comments described, and the one nothing was checking.
    for (const level of LEVELS) {
      add(
        `${theme} · fill label`,
        `on-${level} on ${level}`,
        need(`on-${level}`),
        need(level),
        FLOOR_TEXT,
      )
    }

    // The notice rail: the hue against the card it tints. Mirrors
    // NoticeHost.vue's `--notice-status` over `--notice-tint`. A level with a
    // `surface-<level>` foreground draws its rail with that; the tint stays
    // the fill.
    for (const level of LEVELS) {
      const fill = need(level)
      add(
        `${theme} · notice rail`,
        `${level} rail`,
        c[`surface-${level}`] ?? fill,
        composite(fill, surface, TINT_ON_THEME_SURFACE),
        FLOOR_RAIL,
      )
    }

    // Status hues as TEXT on the theme's own grounds: resting `surface`,
    // resting `panel`, and a hovered `panel` row.
    const grounds = [
      ['surface', need('surface')],
      ['panel', need('panel')],
      ['hovered panel', composite(HOVER_INK[theme], need('panel'), HOVER_WASH)],
    ]
    for (const level of LEVELS) {
      for (const [where, ground] of grounds) {
        add(
          `${theme} · status text`,
          `surface-${level} on ${where}`,
          need(`surface-${level}`),
          ground,
          FLOOR_SURFACE_TEXT,
        )
      }
    }

    // The loss chart's not-finite marker, a bar of `surface-error`, on the
    // grounds the chart is drawn on: the run page and the shelf (`background`)
    // and the rail (`sidebar`).
    for (const where of ['background', 'sidebar']) {
      add(
        `${theme} · not-finite loss marker`,
        `surface-error on ${where}`,
        need('surface-error'),
        need(where),
        FLOOR_SURFACE_TEXT,
      )
    }

    // Olive as a foreground (a selected option). Resting grounds only: a
    // selected row carries the selection wash, not the hover ink.
    for (const [where, ground] of grounds.slice(0, 2)) {
      add(
        `${theme} · selected ink`,
        `selected-ink on ${where}`,
        need('selected-ink'),
        ground,
        FLOOR_SURFACE_TEXT,
      )
    }

    // Teal, the hue of "not saved yet": the Save label on its fill, the ink
    // on the rail and on the shelf's wash, and the dot on a dark chip.
    add(
      `${theme} · unsaved teal`,
      'on-tertiary on tertiary',
      need('on-tertiary'),
      need('tertiary'),
      FLOOR_TEXT,
    )
    for (const [where, ground] of [
      ['sidebar', need('sidebar')],
      [
        'unsaved wash',
        composite(need('tertiary'), need('sidebar'), UNSAVED_WASH),
      ],
    ]) {
      add(
        `${theme} · unsaved teal`,
        `surface-tertiary on ${where}`,
        need('surface-tertiary'),
        ground,
        FLOOR_SURFACE_TEXT,
      )
    }
    add(
      `${theme} · on dark chrome (${chrome})`,
      'dark-surface-tertiary text',
      need('dark-surface-tertiary'),
      chrome,
      FLOOR_TEXT,
    )

    // The foreground family, on the chrome that stays dark in this theme.
    for (const level of LEVELS) {
      const onDark = need(`dark-surface-${level}`)
      add(
        `${theme} · on dark chrome (${chrome})`,
        `dark-surface-${level} text`,
        onDark,
        chrome,
        FLOOR_TEXT,
      )
      add(
        `${theme} · on dark chrome (${chrome})`,
        `dark-surface-${level} rail`,
        onDark,
        composite(onDark, chrome, TINT_ON_DARK_CHROME),
        FLOOR_RAIL,
      )
    }

    // The drive meter's empty track: on the title bar (`toolbar`), the models
    // sidebar's tree (`sidebar`), the folder view's status bar (`toolbar`) and
    // the library menu (`surface`), and against
    // each fill. Three, not four: `driveFullness` (libraryChrome.js) only ever
    // returns success, warning or error, so the meter never draws `info`.
    const { key, alpha } = meterTracks[theme]
    for (const where of ['toolbar', 'sidebar', 'surface']) {
      const track = composite(need(key), need(where), alpha)
      add(
        `${theme} · drive meter`,
        `track on ${where}`,
        track,
        need(where),
        FLOOR_METER_TRACK,
      )
      for (const level of ['success', 'warning', 'error']) {
        add(
          `${theme} · drive meter`,
          `surface-${level} on track (${where})`,
          need(`surface-${level}`),
          track,
          FLOOR_METER_TRACK,
        )
      }
    }
  }
  return rows
}

/** Pretty-print the audit. Returns the process exit code. */
function reportContrast(rows = auditContrast(), log = console.log) {
  let lastGroup = null
  let failures = 0

  for (const row of rows) {
    if (row.group !== lastGroup) {
      log(`\n  ${row.group}`)
      log(`  ${'-'.repeat(64)}`)
      lastGroup = row.group
    }
    if (!row.pass) failures += 1
    const verdict = row.pass ? 'ok  ' : 'FAIL'
    log(
      `  ${verdict}  ${row.name.padEnd(30)} ` +
        `${row.fg} on ${row.bg}  ` +
        `${row.ratio.toFixed(2).padStart(5)} / ${row.floor.toFixed(1)}`,
    )
  }

  log('')
  if (failures === 0) {
    log(`  All ${rows.length} pairs clear their floors.\n`)
    return 0
  }
  log(`  ${failures} of ${rows.length} pairs are below their floor.\n`)
  return 1
}

// CLI entry point: `npm run audit:contrast`.
if (process.argv[1] && import.meta.url === `file://${process.argv[1]}`) {
  process.exitCode = reportContrast()
}
