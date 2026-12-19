import { test, expect } from '../fixtures/test.js'
import { GridPage } from '../pages/GridPage.js'

// Release plan §3.4 / §11 — Stacks. The fixture has 10 stacks. Driving the
// per-thumbnail badge is occluded by the stats sidebar at the right edge, so
// the expand/collapse test goes through the View menu's "Expand all" /
// "Collapse all" controls, asserting on the .image-card-stack-expanded class
// the grid applies to expanded leaders. Read-only.
//
// The editing test changes a stack's order and membership, so it works on a
// stack of its own and takes it apart afterwards. Its pictures are loose ones
// in no set and no project: stacks are atomic for set and project membership,
// so stacking a picture that has either would hand it to its new siblings,
// and taking the stack apart again would not give it back.

test.describe('stacks', () => {
  test('expands and collapses stacks from the View menu', async ({ page, grid }) => {
    await grid.goto()
    const expandedCards = page.locator('.image-card-stack-expanded')

    await grid.openViewMenu()
    await grid.expandAllStacksButton.click()
    await expect(expandedCards.first()).toBeVisible()

    await grid.collapseAllStacksButton.click()
    await expect(expandedCards).toHaveCount(0)
  })

  // The score strip shows while the pointer is on the tile, so it is there
  // when the pointer reaches the stack tab. On a narrow tile it must sit clear
  // of the tab: under it, a click meant to open the stack rated the cover.
  // Checked on closed stacks ("3") and on open ones, whose tab is wider
  // ("1 / 3").
  test('the score strip never covers the stack tab on a narrow tile', async ({
    page,
    grid,
  }) => {
    test.setTimeout(120_000)
    const tabs = page.locator('.image-card [data-testid="stack-badge"]')

    /** Hover each of the first few tabbed tiles and say where the strip hits. */
    async function overlaps() {
      const found = []
      const count = Math.min(await tabs.count(), 4)
      for (let i = 0; i < count; i += 1) {
        const tab = tabs.nth(i)
        await tab.scrollIntoViewIfNeeded()
        const box = await tab.evaluate((el) => {
          const r = el.closest('.image-card').getBoundingClientRect()
          return { x: r.x + r.width / 2, y: r.y + r.height / 2 }
        })
        await page.mouse.move(box.x, box.y)
        await expect
          .poll(() =>
            tab.evaluate(
              (el) =>
                getComputedStyle(
                  el
                    .closest('.image-card')
                    .querySelector('.thumbnail-top-right-badges > .star-overlay'),
                ).opacity,
            ),
          )
          .toBe('1')
        const hit = await tab.evaluate((el) => {
          const a = el.getBoundingClientRect()
          const s = el
            .closest('.image-card')
            .querySelector('.thumbnail-top-right-badges > .star-overlay')
            .getBoundingClientRect()
          const apart =
            a.right <= s.left || s.right <= a.left ||
            a.bottom <= s.top || s.bottom <= a.top
          const under = document.elementFromPoint(
            a.left + a.width / 2,
            a.top + a.height / 2,
          )
          return {
            apart,
            pressable: el.contains(under),
            label: el.textContent.trim(),
            tile: Math.round(el.closest('.image-card').getBoundingClientRect().width),
          }
        })
        if (!hit.apart || !hit.pressable) found.push(hit)
      }
      return found
    }

    for (const width of [1280, 1024, 800]) {
      await page.setViewportSize({ width, height: 720 })
      await grid.goto()
      await expect(tabs.first()).toBeVisible()
      expect(await overlaps(), `closed stacks at ${width}px`).toEqual([])

      await grid.openViewMenu()
      await grid.expandAllStacksButton.click()
      await expect(page.locator('.image-card-stack-expanded').first()).toBeVisible()
      await page.keyboard.press('Escape')
      expect(await overlaps(), `open stacks at ${width}px`).toEqual([])
      await grid.openViewMenu()
      await grid.collapseAllStacksButton.click()
    }
  })

  test.describe('editing a stack', () => {
    let stackId = null
    let members = []

    test.afterEach(async ({ apiContext }) => {
      if (!stackId) return
      // Whatever the test got to: take apart what is left of its stack, which
      // deletes the stack and leaves every picture loose again.
      const id = stackId
      stackId = null
      const left = await apiContext.get(`/api/v1/stacks/${id}/pictures`)
      if (left.status() === 404) return
      expect(left.ok(), await left.text()).toBe(true)
      const res = await apiContext.delete(`/api/v1/stacks/${id}/members`, {
        data: { picture_ids: (await left.json()).map((p) => p.id) },
      })
      expect(res.ok(), await res.text()).toBe(true)
    })

    /** Find four loose pictures at the top of the grid: no scrolling needed. */
    async function pickLoose(page, grid, apiContext) {
      await grid.goto()
      await expect(page.locator('.thumbnail-img').nth(20)).toBeVisible({ timeout: 15_000 })
      const onScreen = (
        await page
          .locator('.thumbnail-img')
          .evaluateAll((imgs) => imgs.map((img) => img.getAttribute('src') || ''))
      )
        .map((src) => Number(src.match(/\/thumbnails\/(\d+)\./)?.[1]))
        .filter(Number.isFinite)

      const listed = await apiContext.get('/api/v1/pictures', {
        params: { fields: 'grid', project_id: 'UNASSIGNED', limit: 1000 },
      })
      expect(listed.ok(), await listed.text()).toBe(true)
      const loose = new Set(
        (await listed.json()).filter((p) => p.stack_id == null).map((p) => p.id),
      )
      const inSets = await apiContext.post('/api/v1/picture_sets/membership', {
        data: { picture_ids: onScreen },
      })
      expect(inSets.ok(), await inSets.text()).toBe(true)
      const setMembers = new Set(Object.values(await inSets.json()).flat())
      members = onScreen.filter((id) => loose.has(id) && !setMembers.has(id)).slice(0, 4)
      expect(members, 'four loose pictures at the top of the grid').toHaveLength(4)
    }

    /** Stack those four, through the API. */
    async function makeStack(page, grid, apiContext) {
      await pickLoose(page, grid, apiContext)
      const created = await apiContext.post('/api/v1/stacks', {
        data: { picture_ids: members },
      })
      expect(created.ok(), await created.text()).toBe(true)
      stackId = (await created.json()).id
      expect(stackId).toBeTruthy()
    }

    /** The stack's order as the server holds it. */
    async function serverOrder(apiContext) {
      const res = await apiContext.get(`/api/v1/stacks/${stackId}/pictures`)
      expect(res.ok(), await res.text()).toBe(true)
      return (await res.json()).map((p) => p.id)
    }

    /** Open the stack whose cover is `coverId` from its context menu. */
    async function openStack(grid, coverId) {
      await grid.openContextMenu(grid.card(coverId))
      await grid.contextMenuItem('Edit stack').hover()
      await grid.contextMenu.getByRole('menuitem', { name: 'Open stack' }).click()
      await expect(grid.card(coverId).locator('.stack-order-place')).toBeAttached()
    }

    /** Run one Edit stack ▸ action on an open stack's member. */
    async function editStack(grid, pictureId, action) {
      await grid.openContextMenu(grid.card(pictureId))
      await grid.contextMenuItem('Edit stack').hover()
      await grid.contextMenu.getByRole('menuitem', { name: action }).click()
    }

    /** Each picture's place, as the grid's move bar names it. */
    async function expectChips(grid, order) {
      for (const [i, id] of order.entries()) {
        await expect(grid.card(id).locator('.stack-order-place')).toHaveText(
          `${i + 1} of ${order.length}`,
        )
      }
    }

    test('make a cover, take a member out and reorder in the filmstrip; each survives a reload', async ({
      page,
      grid,
      lightbox,
      apiContext,
    }) => {
      await makeStack(page, grid, apiContext)
      // The server picks the starting order; every step below moves from it.
      const [m0, m1, m2, m3] = await serverOrder(apiContext)
      expect([m0, m1, m2, m3].sort()).toEqual([...members].sort())

      await grid.goto()
      await openStack(grid, m0)
      await expectChips(grid, [m0, m1, m2, m3])

      // Make the third picture the cover.
      await editStack(grid, m2, /^Make cover/)
      await expectChips(grid, [m2, m0, m1, m3])
      await expect.poll(() => serverOrder(apiContext)).toEqual([m2, m0, m1, m3])
      await page.reload()
      await grid.waitForLoaded()
      await openStack(grid, m2)
      await expectChips(grid, [m2, m0, m1, m3])

      // Take the last one out: it becomes a loose picture.
      await editStack(grid, m3, /^Take out of stack/)
      await expect.poll(() => serverOrder(apiContext)).toEqual([m2, m0, m1])
      await expect(grid.card(m3).locator('.stack-order-place')).toHaveCount(0)
      await page.reload()
      await grid.waitForLoaded()
      await expect(grid.card(m3)).toBeVisible()
      await openStack(grid, m2)
      await expectChips(grid, [m2, m0, m1])
      await expect(grid.card(m3).locator('.stack-order-place')).toHaveCount(0)

      // Reorder from the lightbox filmstrip: move the cover one place later.
      await lightbox.openFromGrid(grid.card(m2).locator('.thumbnail-card'))
      const coverThumb = page.locator('.filmstrip-thumb', {
        has: page.locator(`img[src*="/thumbnails/${m2}."]`),
      })
      await coverThumb.hover()
      await coverThumb.getByRole('button', { name: 'Move later' }).click()
      await expect.poll(() => serverOrder(apiContext)).toEqual([m0, m2, m1])
      // A fresh load of the grid rather than reload(): the URL names the
      // picture the lightbox is on, and reloading it reopens the lightbox.
      await grid.goto()
      await openStack(grid, m0)
      await expectChips(grid, [m0, m2, m1])
    })

    // #4015: the open stack kept the order from before the heart, and the next
    // move wrote that old order back.
    test('a heart shows the new cover at once, and a later move keeps it', async ({
      page,
      grid,
      apiContext,
    }) => {
      await makeStack(page, grid, apiContext)
      const [m0, m1, m2, m3] = await serverOrder(apiContext)
      await grid.goto()
      await openStack(grid, m0)

      await grid.card(m2).hover()
      await grid.card(m2).locator('.star-overlay__heart').click()
      try {
        await expectChips(grid, [m2, m0, m1, m3])
        await editStack(grid, m0, /^Move later/)
        await expectChips(grid, [m2, m1, m0, m3])
        await expect.poll(() => serverOrder(apiContext)).toEqual([m2, m1, m0, m3])
      } finally {
        await apiContext.post('/api/v1/pictures/favourite', {
          data: { picture_ids: [m2], favourite: false },
        })
      }
    })

    // #4015: the tab that pressed Undo took the change for its own echo.
    test('undo and redo of Stack show in the grid without a reload', async ({
      page,
      grid,
      apiContext,
    }) => {
      await pickLoose(page, grid, apiContext)
      for (const id of members) {
        await grid.card(id).locator('.thumbnail-card').click({ modifiers: ['ControlOrMeta'] })
      }
      await grid.openContextMenu(grid.card(members[0]))
      await grid.contextMenuItem(/^\s*Stack\b/).click()
      const shown = () =>
        Promise.all(members.map((id) => grid.card(id).count())).then((counts) =>
          counts.reduce((sum, n) => sum + n, 0),
        )
      await expect.poll(shown).toBe(1)
      const row = await apiContext.get('/api/v1/pictures', {
        params: { fields: 'grid', id: members[0] },
      })
      expect(row.ok(), await row.text()).toBe(true)
      stackId = (await row.json())[0].stack_id
      expect(stackId).toBeTruthy()

      await page.keyboard.press('Control+z')
      await expect.poll(shown).toBe(4)
      await page.keyboard.press('Control+Shift+z')
      await expect.poll(shown).toBe(1)
    })

    // #4015: the reorder routes told no other tab, and the next move in that
    // tab wrote its old order back.
    test('a reorder shows in a second tab, and a move there keeps it', async ({
      page,
      grid,
      context,
      apiContext,
    }) => {
      await makeStack(page, grid, apiContext)
      const [m0, m1, m2, m3] = await serverOrder(apiContext)
      const second = new GridPage(await context.newPage())
      await second.goto()
      await openStack(second, m0)
      await grid.goto()
      await openStack(grid, m0)

      await editStack(grid, m2, /^Make cover/)
      await expectChips(grid, [m2, m0, m1, m3])
      await expectChips(second, [m2, m0, m1, m3])

      await editStack(second, m1, /^Move later/)
      await expect.poll(() => serverOrder(apiContext)).toEqual([m2, m0, m3, m1])
      await expectChips(grid, [m2, m0, m3, m1])
      await second.page.close()
    })
  })
})
