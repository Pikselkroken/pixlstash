import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, it, expect } from 'vitest'
import {
  auditContrast,
  composite,
  contrastRatio,
  parseHex,
  readThemeColors,
  toHex,
} from './contrastAudit.js'

const HERE = dirname(fileURLToPath(import.meta.url))

// Regression gate for the 2026-07-26 palette incident: deepening the status
// hues in one pass broke `dark-surface-<status>`, which is a FOREGROUND family
// (11px semibold labels in ReviewRail.vue on chrome that stays dark in both
// themes). Three of four fell to 2.48:1 – 2.97:1 and shipped to develop,
// because the only contrast coverage in the repo was the Playwright notice-card
// spec - it renders the rail and nothing else.
//
// These assert the arithmetic on every pair, so a token edit that breaks a pair
// no test happens to render still fails here.

describe('contrast audit helpers', () => {
  it('parses hex with and without a leading # and stray whitespace', () => {
    expect(parseHex('#b54538')).toEqual({ r: 181, g: 69, b: 56 })
    expect(parseHex('b54538')).toEqual({ r: 181, g: 69, b: 56 })
    // A trailing-space typo shipped in main.js once ("#b0392b  "); Vuetify's
    // parseHex silently rewrote the spaces to an FF alpha rather than erroring.
    expect(parseHex('#b0392b  ')).toEqual({ r: 176, g: 57, b: 43 })
  })

  it('rejects anything that is not a 6-digit hex', () => {
    expect(() => parseHex('#fff')).toThrow(/6-digit hex/)
    expect(() => parseHex('rebeccapurple')).toThrow(/6-digit hex/)
  })

  it('computes the WCAG reference ratios', () => {
    // The two anchors of the scale: identical colours are 1:1, black on white
    // is 21:1.
    expect(contrastRatio('#ffffff', '#ffffff')).toBeCloseTo(1, 5)
    expect(contrastRatio('#000000', '#ffffff')).toBeCloseTo(21, 5)
    // Order must not matter.
    expect(contrastRatio('#b54538', '#ffffff')).toBeCloseTo(
      contrastRatio('#ffffff', '#b54538'),
      10,
    )
  })

  it('matches the ratio Playwright measured for the failing rail', () => {
    // frontend/e2e/specs/notice-surface.spec.js reported exactly this for
    // dark/info before the fix. Same formula, so the audit and the e2e suite
    // can never disagree about a value.
    const bg = composite('#2f6690', '#23282f', 0.08)
    expect(contrastRatio('#2f6690', bg)).toBeCloseTo(2.2762013, 5)
  })

  it('composites a translucent hue over its background', () => {
    expect(toHex(composite('#ffffff', '#000000', 0))).toBe('#000000')
    expect(toHex(composite('#ffffff', '#000000', 1))).toBe('#ffffff')
    expect(toHex(composite('#ffffff', '#000000', 0.5))).toBe('#808080')
  })

  it('keeps composited channels fractional', () => {
    // Rounding here would desync the audit from the Playwright assertion by
    // ~0.002, which is enough to matter for a pair sitting on its floor.
    expect(composite('#ffffff', '#000000', 0.5)).toEqual({
      r: 127.5,
      g: 127.5,
      b: 127.5,
    })
  })
})

describe('main.js status tokens', () => {
  const themes = readThemeColors()

  it('defines both themes with all four status families', () => {
    for (const theme of ['light', 'dark']) {
      for (const level of ['error', 'warning', 'success', 'info']) {
        expect(themes[theme][level], `${theme}.${level}`).toMatch(/^#[0-9a-f]{6}$/i)
        expect(themes[theme][`on-${level}`], `${theme}.on-${level}`).toMatch(
          /^#[0-9a-f]{6}$/i,
        )
        expect(
          themes[theme][`dark-surface-${level}`],
          `${theme}.dark-surface-${level}`,
        ).toMatch(/^#[0-9a-f]{6}$/i)
        expect(
          themes[theme][`surface-${level}`],
          `${theme}.surface-${level}`,
        ).toMatch(/^#[0-9a-f]{6}$/i)
      }
      expect(themes[theme]['selected-ink'], `${theme}.selected-ink`).toMatch(
        /^#[0-9a-f]{6}$/i,
      )
      for (const key of ['surface-tertiary', 'dark-surface-tertiary']) {
        expect(themes[theme][key], `${theme}.${key}`).toMatch(/^#[0-9a-f]{6}$/i)
      }
    }
  })

  it('keeps every status fill and its label identical across the two themes', () => {
    // The design system's status fills are unified (tokens/colors.css): one
    // value per hue whatever the canvas. The per-theme job belongs to
    // `surface-<status>`, so a fill that differs means one theme drifted.
    for (const level of ['error', 'warning', 'success', 'info']) {
      for (const key of [level, `on-${level}`]) {
        expect(themes.dark[key], `${key} differs between themes`).toBe(
          themes.light[key],
        )
      }
    }
  })

  it('keeps dark-surface-<status> identical across the two themes', () => {
    // A dark-surface stays dark in both themes, so its status hues have no
    // reason to differ. Divergence here means someone edited one theme only.
    for (const level of ['error', 'warning', 'success', 'info', 'tertiary']) {
      expect(
        themes.dark[`dark-surface-${level}`],
        `dark-surface-${level} differs between themes`,
      ).toBe(themes.light[`dark-surface-${level}`])
    }
  })

  it('clears every contrast floor', () => {
    const failures = auditContrast(themes)
      .filter((row) => !row.pass)
      .map(
        (row) =>
          `${row.group} - ${row.name}: ${row.fg} on ${row.bg} is ` +
          `${row.ratio.toFixed(2)}:1, floor ${row.floor}:1`,
      )
    expect(failures).toEqual([])
  })

  it('measures every pair it claims to', () => {
    // 2 themes x (4 levels x (fill label + notice rail + 3 status-text grounds
    // + dark-chrome text + dark-chrome rail) + 2 selected-ink grounds
    // + 4 teal pairs: the Save label, the ink on the rail and on the unsaved
    // wash, the dot on dark chrome + 3 drive-meter grounds x (track + 3 fills)
    // + 2 not-finite loss marker grounds) = 96. Guards against a loop silently
    // skipping a family.
    expect(auditContrast(themes)).toHaveLength(96)
  })

  it('draws every drive meter on the audited track', () => {
    // The audit measures `--drive-meter-track`; a bar that drifts back to
    // another track would leave it green while the free space vanishes again.
    for (const [file, rule] of [
      ['../components/TitleBarLibraryPicker.vue', '.tlp-bar'],
      ['../components/panels/ModelFolderTree.vue', '.mft-bar'],
      ['../components/views/ModelShelf.vue', '.shelf-status-bar'],
    ]) {
      const source = readFileSync(resolve(HERE, file), 'utf8')
      const body = source.slice(source.indexOf(`${rule} {`)).split('}')[0]
      expect(body, `${rule} in ${file}`).toContain(
        'background: var(--drive-meter-track);',
      )
    }
  })

  it('draws the not-finite loss marker in the audited hue', () => {
    // The audit measures `surface-error` on the chart's grounds; a marker
    // drawn in another colour would leave it green.
    const source = readFileSync(
      resolve(HERE, '../components/widgets/LoraLossChart.vue'),
      'utf8',
    )
    const body = source
      .slice(source.indexOf('.lora-loss-nonfinite {'))
      .split('}')[0]
    expect(body, '.lora-loss-nonfinite in LoraLossChart.vue').toContain(
      'background: rgb(var(--v-theme-surface-error));',
    )
  })

  it.each([
    ['widgets/cardCover.css', '.msc__badge', 'widgets/ModelSetCard.vue', '.msc__badge--warn'],
    ['views/TrainingRunLive.vue', '.trl-chip', 'views/TrainingRunLive.vue', '.trl-chip'],
    ['views/TrainingRunLive.vue', '.trl-chip', 'views/TrainingRunLive.vue', '.trl-chip--warn'],
  ])('on the photo chip of %s %s, draws %s %s in ink it carries', (chipFile, chipRule, file, markRule) => {
    // The chip is dark in both themes and lies on any photo. A white one is
    // the worst case for light ink.
    const read = (path) => readFileSync(resolve(HERE, path), 'utf8')
    const rule = (source, selector) =>
      source.slice(source.indexOf(`\n${selector} {`)).split('}')[0]
    const chip = rule(read(`../components/${chipFile}`), chipRule)
    const warn = rule(read(`../components/${file}`), markRule)
    const ink = warn.match(/ color: rgb\(var\(--v-theme-([\w-]+)\)\)/)[1]
    const scrim = /background: var\((--scrim-[\w-]+)\)/
    const [, token] = warn.match(scrim) ?? chip.match(scrim)
    const [, alpha] = read('../styles/design-tokens.css').match(
      new RegExp(`${token}: rgba\\(var\\(--v-theme-scrim\\), ([\\d.]+)\\)`),
    )
    for (const theme of ['light', 'dark']) {
      const ground = composite(themes[theme].scrim, '#ffffff', Number(alpha))
      expect(
        contrastRatio(themes[theme][ink], ground),
        `${ink} on ${token} (${theme})`,
      ).toBeGreaterThanOrEqual(4.5)
    }
  })

  it('measures the not-finite loss marker on the chart grounds at the text floor', () => {
    const rows = auditContrast(themes)
    for (const theme of ['light', 'dark']) {
      const c = themes[theme]
      expect(
        rows
          .filter((row) => row.group === `${theme} · not-finite loss marker`)
          .map(({ fg, bg, floor }) => ({ fg, bg, floor })),
        theme,
      ).toEqual([
        { fg: c['surface-error'], bg: c.background, floor: 4 },
        { fg: c['surface-error'], bg: c.sidebar, floor: 4 },
      ])
    }
  })
})
