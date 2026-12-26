// A narrow window's title bar: the window controls stay on screen and the
// library picker never runs under the workspace switch. Measured with a
// Lightbox open, which adds Detach Lightbox, the widest end group. 1024 is
// Electron's minimum (MAIN_WINDOW_MIN in electron/src/main.ts); 1280/1281 and
// 1100/1101 sit either side of the fold and the wordmark breakpoints.
import { test, expect } from '../fixtures/test.js'

const WIDTHS = [1024, 1100, 1101, 1280, 1281, 1501, 1600]

for (const platform of ['Win32', 'MacIntel']) test(`the title bar fits from the minimum window width up (${platform})`, async ({
  page,
  lightbox,
}) => {
  // Electron's bridge: with it the bar draws the window controls.
  // macOS keeps its own controls, at the left, and the bar leaves room there.
  await page.addInitScript((name) => {
    window.pixlstashDesktop = {}
    Object.defineProperty(navigator, 'platform', { get: () => name })
  }, platform)
  // Comfy Cloud's credits stand between the picker and the switch.
  await page.route('**/api/v1/comfyui/connections/cloud/credits', (route) =>
    route.fulfill({ json: { connected: true, credits: 1234567 } }),
  )
  await page.goto('/')
  await expect(page.locator('.thumbnail-card').first()).toBeVisible({
    timeout: 15_000,
  })
  await lightbox.openFromGrid()
  const guide = page.getByTestId('titlebar-guide')
  const detach = page.getByTestId('titlebar-detach')

  for (const width of WIDTHS) {
    await page.setViewportSize({ width, height: 800 })
    const folded = width <= 1280
    await expect(guide).toHaveText(folded ? '' : 'Guide')
    await expect(detach).toHaveText(folded ? '' : 'Detach Lightbox')
    // Folded, they are the square icon-only button, as the Settings cog is.
    for (const button of [guide, detach]) {
      if (folded) await expect(button).toHaveClass(/bar-btn--icon/)
      else await expect(button).not.toHaveClass(/bar-btn--icon/)
    }
    // "Tasks" or "N tasks" labelled; folded, a glyph and at most the count.
    const tasks = page.getByTestId('titlebar-tasks')
    if (folded) await expect(tasks).not.toContainText(/task/i)
    else await expect(tasks).toContainText(/task/i)
    const m = await page.evaluate(() => {
      const rect = (sel) => document.querySelector(sel).getBoundingClientRect()
      const bar = document.querySelector('.titlebar')
      return {
        scroll: bar.scrollWidth,
        client: bar.clientWidth,
        close: document.querySelector('.tb-close')?.getBoundingClientRect().right ?? 0,
        picker: rect('[data-testid="titlebar-library"]').right,
        pickerContent: Math.max(
          ...[
            ...document.querySelectorAll(
              '[data-testid="titlebar-library"] > *',
            ),
          ].map((el) => el.getBoundingClientRect().right),
        ),
        credits: rect('[data-testid="titlebar-credits"]').right,
        nav: rect('.titlebar-workspaces').left,
      }
    })
    expect(m.scroll, `bar overflows at ${width}px`).toBe(m.client)
    expect(m.close > 0).toBe(platform === 'Win32')
    expect(m.close, `close button off screen at ${width}px`).toBeLessThanOrEqual(width)
    expect(m.credits, `credits under the switch at ${width}px`).toBeLessThanOrEqual(m.nav)
    // The picker's box and what it holds both end before the switch begins.
    expect(m.picker, `picker under the switch at ${width}px`).toBeLessThanOrEqual(m.nav)
    expect(m.pickerContent, `picker spills at ${width}px`).toBeLessThanOrEqual(
      m.picker,
    )
  }
})
