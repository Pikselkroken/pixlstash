import { test, expect } from '../fixtures/test.js'

// The lightbox filmstrip is a band under the picture that scrolls natively and
// on its own: the wheel and a mouse drag never change the picture, a click
// never moves the strip, and the strip only follows the picture on screen
// when that would leave view. The last test rates a picture and unrates it.

/** Where the highlighted thumb sits in the strip's viewport, in px. */
function activePlacement(page) {
  return page.evaluate(() => {
    const view = document.querySelector('.filmstrip-viewport').getBoundingClientRect()
    const thumb = document.querySelector('.filmstrip-thumb--active')?.getBoundingClientRect()
    if (!thumb) return null
    return {
      left: thumb.left - view.left,
      right: view.right - thumb.right,
      centreOffset: Math.abs(thumb.left + thumb.width / 2 - (view.left + view.width / 2)),
    }
  })
}

/**
 * The thumb drawn at a point across the strip's viewport, or null where the
 * strip is blank. Thumbs stand 2px apart, and which pictures the suite has
 * imported decides where those gaps fall: a point in one takes the next thumb.
 */
function thumbAt(page, fraction) {
  return page.evaluate((f) => {
    const view = document.querySelector('.filmstrip-viewport').getBoundingClientRect()
    const x = view.left + view.width * f
    const thumbOver = (at) =>
      document.elementFromPoint(at, view.top + view.height / 2)?.closest('.filmstrip-thumb')
    const thumb = thumbOver(x) ?? thumbOver(x + 2)
    if (!thumb) return null
    const r = thumb.getBoundingClientRect()
    return { x: r.left + r.width / 2, y: r.top + r.height / 2 }
  }, fraction)
}

test.describe('lightbox filmstrip', () => {
  test.beforeEach(async ({ grid }) => {
    await grid.goto()
  })

  test('scrolls on its own and keeps the picture on screen in view', async ({ page, lightbox }) => {
    await lightbox.openFromGrid()
    const viewport = page.locator('.filmstrip-viewport')
    await expect(page.locator('.filmstrip-thumb--active')).toBeVisible()
    const scrollLeft = () => viewport.evaluate((el) => el.scrollLeft)
    const shown = await lightbox.mainImage.getAttribute('src')

    // The wheel scrolls the strip sideways, by the pixel, and leaves the
    // picture alone.
    await viewport.hover()
    await page.mouse.wheel(0, 900)
    await expect.poll(scrollLeft).toBeGreaterThan(0)
    expect(await lightbox.mainImage.getAttribute('src')).toBe(shown)
    // Wherever it lands, the strip is drawn: no blank stretch.
    for (const f of [0.05, 0.5, 0.95]) expect(await thumbAt(page, f)).not.toBeNull()

    // A click on a thumb in view goes to it and moves nothing.
    const before = await scrollLeft()
    const target = await thumbAt(page, 0.5)
    expect(target).not.toBeNull()
    await page.mouse.click(target.x, target.y)
    await expect.poll(() => lightbox.mainImage.getAttribute('src')).not.toBe(shown)
    expect(await scrollLeft()).toBe(before)

    // Stepping on keeps the picture on screen whole in view.
    for (let i = 0; i < 12; i += 1) {
      await page.keyboard.press('ArrowRight')
      await expect
        .poll(async () => {
          const at = await activePlacement(page)
          return at && at.left >= -1 && at.right >= -1
        })
        .toBe(true)
    }

    // Scrolled far from it, the next step centres it.
    await viewport.hover()
    await page.mouse.wheel(0, 8000)
    await expect
      .poll(async () => {
        const at = await activePlacement(page)
        return at === null || at.left < 0 || at.right < 0
      })
      .toBe(true)
    await page.keyboard.press('ArrowRight')
    await expect
      .poll(async () => (await activePlacement(page))?.centreOffset ?? Infinity)
      .toBeLessThan(2)
    // And it stays there. The arrow's own native scroll is smooth and lands
    // after the jump, so a poll that reads early passes while the strip ends
    // up 40px off; that drift failed only on CI's slower runners.
    await page.waitForTimeout(750)
    expect((await activePlacement(page))?.centreOffset ?? Infinity).toBeLessThan(2)
  })

  test('pans with a mouse drag, which opens no picture', async ({ page, lightbox }) => {
    await lightbox.openFromGrid()
    const viewport = page.locator('.filmstrip-viewport')
    await expect(page.locator('.filmstrip-thumb--active')).toBeVisible()
    const scrollLeft = () => viewport.evaluate((el) => el.scrollLeft)
    const shown = await lightbox.mainImage.getAttribute('src')
    const before = await scrollLeft()

    // Dragged leftwards across the thumbs, the strip follows the hand.
    const start = await thumbAt(page, 0.7)
    expect(start).not.toBeNull()
    await page.mouse.move(start.x, start.y)
    await page.mouse.down()
    await page.mouse.move(start.x - 100, start.y, { steps: 5 })
    await page.mouse.move(start.x - 200, start.y, { steps: 5 })
    await page.mouse.up()
    await expect.poll(scrollLeft).toBe(before + 200)
    await page.waitForTimeout(300)
    expect(await lightbox.mainImage.getAttribute('src')).toBe(shown)

    // The next plain click is a click again.
    const target = await thumbAt(page, 0.5)
    expect(target).not.toBeNull()
    await page.mouse.click(target.x, target.y)
    await expect.poll(() => lightbox.mainImage.getAttribute('src')).not.toBe(shown)
  })

  test('shows ratings under the pictures and rates a neighbour', async ({ page, lightbox, apiContext }) => {
    await lightbox.openFromGrid()
    const active = page.locator('.filmstrip-thumb--active')
    await expect(active).toBeVisible()
    const neighbour = page.locator('.filmstrip-thumb--active + .filmstrip-thumb')
    const thumbSrc = await neighbour.locator('img').getAttribute('src')
    const neighbourId = thumbSrc.match(/thumbnails\/(\d+)/)[1]
    const setScore = (score) =>
      apiContext.post('/api/v1/pictures/apply-scores', {
        data: { scores: { [neighbourId]: score }, only_unscored: false },
      })
    const savedScore = async () => {
      const res = await apiContext.get(`/api/v1/pictures/${neighbourId}/metadata`)
      return (await res.json()).score || 0
    }
    const rate = neighbour.locator('.filmstrip-rate')
    // Unrated to begin with: the suite shares one backend and a press on the
    // star a picture has clears it.
    expect((await setScore(0)).ok()).toBe(true)
    await page.reload()
    await expect(rate).toHaveAttribute('aria-label', 'Click to rate')

    const band = page.locator('.lightbox-rail')
    const height = async () => (await band.boundingBox()).height
    const open = await lightbox.mainImage.getAttribute('src')
    const bandHeight = await height()

    try {
      await rate.click()
      await page.locator('.filmstrip-rate-row .star-slot').nth(3).locator('.v-icon').click()
      await expect(page.locator('.filmstrip-rate-row')).toHaveCount(0)
      await expect.poll(savedScore).toBe(4)
      await expect(rate).toHaveAttribute('aria-label', /^Rated 4/)
      expect(await lightbox.mainImage.getAttribute('src')).toBe(open)

      // Undo reaches the strip, though the open picture is another one.
      await page.keyboard.press('Control+z')
      await expect(rate).toHaveAttribute('aria-label', 'Click to rate')
      expect(await savedScore()).toBe(0)

      // Switched off, the band is as tall as before, and stays off.
      const toggle = page.getByRole('button', { name: 'Ratings under the pictures' })
      await toggle.click()
      await expect(page.locator('.filmstrip-lane')).toHaveCount(0)
      expect(await height()).toBe(bandHeight)
      await page.reload()
      await expect(active).toBeVisible()
      await expect(page.locator('.filmstrip-lane')).toHaveCount(0)
    } finally {
      await setScore(0)
    }
  })
})
