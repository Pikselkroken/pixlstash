import { test, expect } from '../fixtures/test.js'

// A new sort order keeps the last-clicked picture at its height and moves the
// other pictures round it (useSortMotion.js). jsdom has neither layout nor
// animations, so the places are measured here. Large tiles, so that the
// fixture library is several screens tall.

const SETTINGS = {
  thumbnail_size_level: 5,
  thumbnail_mode: 'square',
  compact_mode: false,
  reduced_motion: false,
}
// What the shared backend had before each test, to put back after it.
let previous

async function patchConfig(apiContext, data) {
  const res = await apiContext.patch('/api/v1/users/me/config', { data })
  expect(res.ok()).toBe(true)
}

test.beforeEach(async ({ apiContext, page, grid }) => {
  previous = undefined
  const res = await apiContext.get('/api/v1/users/me/config')
  expect(res.ok()).toBe(true)
  const config = await res.json()
  previous = Object.fromEntries(
    Object.keys(SETTINGS).map((key) => [key, config[key]]),
  )
  await patchConfig(apiContext, SETTINGS)
  // Every move the grid's cards make, in order.
  await page.addInitScript(() => {
    window.cardMoves = []
    const animate = Element.prototype.animate
    Element.prototype.animate = function (frames, timing) {
      if (this.classList.contains('image-card')) {
        window.cardMoves.push(frames.some((f) => /translate/.test(f.transform)))
      }
      return animate.call(this, frames, timing)
    }
  })
  await grid.goto()
})

test.afterEach(async ({ apiContext }) => {
  // Unknown only when the read failed, before anything was changed.
  if (previous) await patchConfig(apiContext, previous)
})

/** Scroll to `share` of the grid's height and wait for the cards there. */
async function scrollTo(page, share) {
  await page.evaluate((part) => {
    const view = document.querySelector('.grid-scroll-wrapper')
    view.scrollTop = (view.scrollHeight - view.clientHeight) * part
  }, share)
  await expect
    .poll(() =>
      page.evaluate(() => {
        const view = document.querySelector('.grid-scroll-wrapper')
        const box = view.getBoundingClientRect()
        const card = document
          .elementFromPoint(box.left + 80, box.top + box.height / 2)
          ?.closest('.image-card')
        return Boolean(card?.querySelector('.thumbnail-img'))
      }),
    )
    .toBe(true)
}

/** Click the picture `share` of the way down the left column; answers its id. */
async function pickAt(page, share) {
  const box = await page.locator('.grid-scroll-wrapper').boundingBox()
  await page.mouse.click(box.x + 80, box.y + box.height * share)
  const picked = page.locator('.image-card[aria-selected="true"]')
  await expect(picked).toHaveCount(1)
  return picked.getAttribute('data-picture-id')
}

const placeOf = (page, id) =>
  page.evaluate((pictureId) => {
    const view = document
      .querySelector('.grid-scroll-wrapper')
      .getBoundingClientRect()
    const card = document.querySelector(
      `.image-grid > .image-card[data-picture-id="${pictureId}"]`,
    )
    const box = card?.getBoundingClientRect()
    return box
      ? { y: box.top - view.top, middle: box.top - view.top + box.height / 2 - view.height / 2 }
      : null
  }, id)

const scrollTop = (page) =>
  page.evaluate(() => document.querySelector('.grid-scroll-wrapper').scrollTop)

async function flipSort(page, grid) {
  await grid.openSortMenu()
  await grid.sortDirectionButton.click()
  await page.keyboard.press('Escape')
  // The pulse says that every picture is in its place.
  await expect(page.locator('.image-grid--sort-settled')).toHaveCount(1)
}

test('the clicked picture keeps its height while the others move', async ({ page, grid }) => {
  // Off the middle of both the list and the view, so neither a picture that
  // was simply centred nor one that did not move in the list can pass.
  await scrollTo(page, 0.3)
  const id = await pickAt(page, 0.25)
  const before = await placeOf(page, id)
  const scrolled = await scrollTop(page)
  const leader = await grid.firstThumbnailKey()

  await flipSort(page, grid)

  expect(await grid.firstThumbnailKey()).not.toBe(leader)
  const after = await placeOf(page, id)
  expect(Math.abs((await scrollTop(page)) - scrolled)).toBeGreaterThan(300)
  expect(Math.abs(after.y - before.y)).toBeLessThanOrEqual(1)
  expect(await page.evaluate(() => window.cardMoves.includes(true))).toBe(true)

  // Nothing is left behind: no drawn copies, no dimmed or held cards.
  await expect(page.locator('.image-grid--sort-settled')).toHaveCount(0)
  await expect(page.locator('.image-grid > [inert] .image-card')).toHaveCount(0)
  await expect(
    page.locator('.image-grid--sort-pending, .image-card--sort-held'),
  ).toHaveCount(0)
  expect(Math.abs((await placeOf(page, id)).y - before.y)).toBeLessThanOrEqual(1)
})

test('a clicked picture that is out of sight comes to the middle', async ({ page, grid }) => {
  await scrollTo(page, 0.5)
  const id = await pickAt(page, 0.5)
  await scrollTo(page, 1)

  await flipSort(page, grid)

  const { middle } = await placeOf(page, id)
  expect(Math.abs(middle)).toBeLessThan(40)
  expect(await page.evaluate(() => window.cardMoves.includes(true))).toBe(false)
})

test('the old order stays, dimmed, until the new one has loaded', async ({ page, grid }) => {
  await scrollTo(page, 0.5)
  const id = await pickAt(page, 0.5)
  const before = await placeOf(page, id)
  let answer
  const held = new Promise((resolve) => (answer = resolve))
  await page.route('**/pictures/stream**', async (route) => {
    await held
    await route.continue()
  })

  await grid.openSortMenu()
  await grid.sortDirectionButton.click()
  await page.keyboard.press('Escape')

  const other = page
    .locator('.image-grid--sort-pending > .image-card[aria-selected="false"]')
    .first()
  await expect(other).toHaveCSS('opacity', '0.35')
  await expect(page.locator('.image-card--sort-held')).toHaveCSS('opacity', '1')
  expect((await placeOf(page, id)).y).toBe(before.y)

  answer()
  await expect(page.locator('.image-grid--sort-settled')).toHaveCount(1)
})

test('the Reduced motion setting stops the travel and is kept', async ({ page, grid }) => {
  await page.getByRole('button', { name: 'Settings' }).first().click()
  await page.getByText('Appearance', { exact: true }).first().click()
  const saved = page.waitForResponse(
    (res) =>
      res.request().method() === 'PATCH' &&
      'reduced_motion' in (res.request().postDataJSON() ?? {}),
  )
  await page.getByLabel('Reduced motion').click()
  expect((await saved).ok()).toBe(true)

  await page.reload()
  await grid.waitForLoaded()
  await expect(page.locator('html')).toHaveAttribute('data-reduced-motion', '')

  await scrollTo(page, 0.5)
  const id = await pickAt(page, 0.5)
  const before = await placeOf(page, id)
  await flipSort(page, grid)

  // The ring holds still for its second instead of beating.
  await expect(page.locator('.image-grid .selection-overlay')).toHaveCSS(
    'animation-name',
    'none',
  )
  expect(Math.abs((await placeOf(page, id)).y - before.y)).toBeLessThanOrEqual(1)
  expect(await page.evaluate(() => window.cardMoves)).not.toContain(true)
  expect(await page.evaluate(() => window.cardMoves.length)).toBeGreaterThan(0)
})
