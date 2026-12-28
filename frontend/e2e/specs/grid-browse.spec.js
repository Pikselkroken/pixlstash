import { test, expect } from '../fixtures/test.js'

// Release plan §3 — Image Grid & Browsing: render, sort, column reflow, and
// search (with history + reset). Changing sort/columns is user-preference
// state, not data, so these stay effectively read-only for the fixture.

test.describe('grid browsing', () => {
  test.beforeEach(async ({ grid }) => {
    await grid.goto()
  })

  test('renders seeded thumbnails', async ({ grid }) => {
    await expect.poll(() => grid.thumbnails.count()).toBeGreaterThan(0)
  })

  test('lists sort options and reorders when direction flips (§3.2)', async ({ page, grid }) => {
    await grid.waitForThumbnailLoaded()
    const before = await grid.firstThumbnailKey()

    await grid.openSortMenu()
    const labels = await grid.sortOptions().allInnerTexts()
    expect(labels.length).toBeGreaterThanOrEqual(3)
    expect(labels.some((l) => /date/i.test(l))).toBe(true)

    // Flipping the direction reverses the order, so the top-left picture changes.
    await grid.sortDirectionButton.click()
    await page.keyboard.press('Escape')
    await expect.poll(() => grid.firstThumbnailKey()).not.toBe(before)
  })

  test('keeps the selection and follows it when the sort order flips (#3823)', async ({ page, grid }) => {
    await grid.waitForThumbnailLoaded()
    const picked = await grid.firstThumbnailKey()
    await grid.selectCards(1)

    await grid.openSortMenu()
    await grid.sortDirectionButton.click()
    await page.keyboard.press('Escape')
    await expect.poll(() => grid.firstThumbnailKey()).not.toBe(picked)

    // Still selected after the re-sort, in view at its new place, with the
    // keyboard cursor on it.
    await expect(grid.selectionCountLabel).toHaveText('1 selected')
    const card = page.locator(`.image-card:has(img[src^="${picked}"])`).first()
    await expect(card.locator('.selection-overlay')).toHaveCount(1)
    await expect(card).toHaveClass(/image-card-cursor/)
    await expect(card).toBeInViewport()
  })

  test('reflows the grid when the column count changes (§3.1)', async ({ page, grid }) => {
    const trackCount = () =>
      grid.grid.evaluate(
        (el) => getComputedStyle(el).gridTemplateColumns.split(' ').length,
      )
    const before = await trackCount()

    await grid.openViewMenu()
    // Clicking near an end of the slider commits that extreme (fires @end),
    // guaranteeing a column count different from the default.
    await grid.columnsSlider.click({ position: { x: 4, y: 8 } })
    if ((await trackCount()) === before) {
      const box = await grid.columnsSlider.boundingBox()
      await grid.columnsSlider.click({ position: { x: (box?.width ?? 200) - 4, y: 8 } })
    }
    await page.keyboard.press('Escape')
    await expect.poll(trackCount).not.toBe(before)
  })

  test('search filters, records history, then resets (§3.3)', async ({ page, grid }) => {
    const nonsense = 'zzqxnomatch9173'

    await grid.searchButton.click()
    await expect(grid.searchOverlay).toBeVisible()
    await grid.searchInput.fill(nonsense)
    await page.keyboard.press('Enter')
    await expect(grid.searchOverlay).toBeHidden()
    await expect(grid.thumbnails).toHaveCount(0)

    // Reopen and empty the field: the term is now in the history; Enter on
    // the empty field clears the search and restores all.
    await grid.searchButton.click()
    await expect(grid.searchOverlay).toBeVisible()
    await grid.searchInput.fill('')
    await expect(
      grid.searchHistoryChips.filter({ hasText: nonsense }).first(),
    ).toBeVisible()

    await page.keyboard.press('Enter')
    await expect(grid.thumbnails.first()).toBeVisible()
    await expect.poll(() => grid.thumbnails.count()).toBeGreaterThan(0)
  })
})
