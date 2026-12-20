import { test, expect } from '../fixtures/test.js'

// Release plan §4 — Picture Detail (Lightbox): open, keyboard next/prev,
// Escape close. Read-only: opening/closing the lightbox mutates no data.

test.describe('image lightbox', () => {
  test.beforeEach(async ({ grid }) => {
    await grid.goto()
  })

  test('opens from a thumbnail and closes with the button', async ({ lightbox }) => {
    await lightbox.openFromGrid()
    await expect(lightbox.root).toBeVisible()
    await lightbox.close()
    await expect(lightbox.root).toBeHidden()
  })

  test('navigates next/previous with arrow keys', async ({ lightbox }) => {
    await lightbox.openFromGrid()
    // Arrow nav swaps the displayed image but does not rewrite the URL, so we
    // track the full-image <img> src (unique per picture) instead.
    const first = await lightbox.mainImage.getAttribute('src')
    expect(first).toBeTruthy()

    await lightbox.showNext()
    await expect.poll(() => lightbox.mainImage.getAttribute('src')).not.toBe(first)
    const second = await lightbox.mainImage.getAttribute('src')

    await lightbox.showPrev()
    await expect.poll(() => lightbox.mainImage.getAttribute('src')).not.toBe(second)
  })

  test('closes with Escape', async ({ page, lightbox }) => {
    await lightbox.openFromGrid()
    await page.keyboard.press('Escape')
    await expect(lightbox.root).toBeHidden()
  })

  // Pictures loaded ahead (#3879) are only worth it if the browser shows a
  // held one again without asking the server, which the picture route's
  // "always revalidate" rule would otherwise make it do. Only a real browser
  // can say so.
  test('a step or click onto a picture loaded ahead asks for nothing again', async ({
    page,
    lightbox,
    apiContext,
  }) => {
    const idIn = (url) => Number(url?.match(/\/pictures\/(\d+)\.\w+/)?.[1])
    const asked = []
    const loaded = new Set()
    page.on('request', (r) => asked.push(idIn(r.url())))
    page.on('requestfinished', (r) => loaded.add(idIn(r.url())))

    // A folded stack of still pictures whose cover is on screen.
    const listed = await apiContext.get('/api/v1/pictures', {
      params: { fields: 'grid', limit: 1000 },
    })
    expect(listed.ok(), await listed.text()).toBe(true)
    const stackIds = [
      ...new Set((await listed.json()).map((p) => p.stack_id).filter(Boolean)),
    ]
    let cover = null
    let members = []
    for (const stackId of stackIds) {
      const res = await apiContext.get(`/api/v1/stacks/${stackId}/pictures`)
      expect(res.ok(), await res.text()).toBe(true)
      members = (await res.json()).map((p) => p.id)
      cover = page.locator(`.thumbnail-card:has([src*="/thumbnails/${members[0]}."])`)
      if (members.length > 1 && (await cover.isVisible())) break
      cover = null
    }
    expect(cover, 'a stack with its cover on screen').not.toBeNull()

    /** Do `act`, which shows picture `id`, once that was loaded ahead. */
    const showsWithoutAsking = async (id, act) => {
      await expect.poll(() => loaded.has(id)).toBe(true)
      asked.length = 0
      await act()
      await expect
        .poll(async () => idIn(await lightbox.mainImage.getAttribute('src')))
        .toBe(id)
      await expect
        .poll(() => lightbox.mainImage.evaluate((img) => img.complete && img.naturalWidth > 0))
        .toBe(true)
      expect(asked).not.toContain(id)
    }

    await lightbox.openFromGrid(cover)
    await showsWithoutAsking(members[1], () => page.keyboard.press('Shift+ArrowRight'))

    // Reloaded, so nothing is left in the browser from the first open.
    await lightbox.close()
    await page.reload()
    loaded.clear()
    await lightbox.openFromGrid(cover)
    /** The ids of the thumbs wholly in view, left to right. */
    const thumbsInView = () =>
      page.evaluate(() => {
        const view = document.querySelector('.filmstrip-viewport').getBoundingClientRect()
        return [...document.querySelectorAll('.filmstrip-thumb')]
          .map((el) => ({ el, box: el.getBoundingClientRect() }))
          .filter(({ box }) => box.left >= view.left && box.right <= view.right)
          .sort((a, b) => a.box.left - b.box.left)
          .map(({ el }) =>
            Number(el.querySelector('img')?.src.match(/\/thumbnails\/(\d+)\./)?.[1]),
          )
      })
    const inView = await thumbsInView()
    // The stack is folded, so the thumb after its cover is the next cover.
    const nextCover = inView[inView.indexOf(members[0]) + 1]
    await showsWithoutAsking(nextCover, () => page.keyboard.press('Control+ArrowRight'))

    const edge = (await thumbsInView()).at(-1)
    await showsWithoutAsking(edge, () =>
      page.locator(`.filmstrip-thumb:has([src*="/thumbnails/${edge}."])`).click(),
    )
  })

  // The lightbox opens inside the frame (#2163): over the centre column and in
  // the rail's place, never over the title bar or the sidebar.
  test('moves nothing outside the centre column', async ({ page, grid, lightbox }) => {
    const box = (selector) =>
      page.locator(selector).first().evaluate((el) => {
        const r = el.getBoundingClientRect()
        return { x: r.x, y: r.y, w: r.width, h: r.height }
      })
    await lightbox.openFromGrid()
    // The pane is open (the page object opens it); close the lightbox and open
    // the grid's rail, which has its own flag, to measure the frame as the
    // grid draws it.
    await lightbox.close()
    if ((await grid.statsToggle.getAttribute('aria-pressed')) !== 'true') {
      await grid.statsToggle.click()
    }
    await expect(grid.statsToggle).toHaveAttribute('aria-pressed', 'true')
    await page.evaluate(() =>
      Promise.all(
        document
          .getAnimations()
          .filter((a) => a instanceof CSSTransition)
          .map((a) => a.finished.catch(() => null)),
      ),
    )
    const titleBar = await box('.titlebar')
    const sidebar = await box('.sidebar-shell')
    const rail = await box('.stats-sidebar')
    const toolbar = await box('.selection-bar-overlay')

    await lightbox.openFromGrid()
    expect(await box('.titlebar')).toEqual(titleBar)
    expect(await box('.sidebar-shell')).toEqual(sidebar)
    // The lightbox's pane stands exactly where the rail stood, and its
    // toolbar on the grid toolbar's line.
    expect(await box('.lightbox .lightbox-sidebar')).toEqual(rail)
    const bar = await box('.lightbox .lightbox-topbar')
    expect(bar.y).toBe(toolbar.y)
    expect(bar.h).toBe(toolbar.h)

    await lightbox.close()
    expect(await box('.stats-sidebar')).toEqual(rail)
    expect(await box('.sidebar-shell')).toEqual(sidebar)
  })

  // The topbar scrolls sideways, so it clips everything to its own band: the
  // Set and Project menus drew in place and showed only a sliver of search box
  // inside the toolbar, and a focus ring outside a control lost its top and
  // bottom edges.
  for (const [name, ariaLabel] of [['Set', 'Set'], ['Project', 'Set project']]) {
    test(`the ${name} menu opens over the picture, not inside the toolbar`, async ({
      page,
      lightbox,
    }) => {
      await lightbox.openFromGrid()
      const bar = page.locator('.lightbox .lightbox-topbar')
      const trigger = bar.locator(`.ate-btn[aria-label="${ariaLabel}"]`)
      // Arrive by keyboard: a programmatic focus after the opening click is
      // not :focus-visible, and would show no ring at all.
      await trigger.focus()
      await page.keyboard.press('Tab')
      await page.keyboard.press('Shift+Tab')
      await expect(trigger).toBeFocused()
      // The ring is drawn inside the control, where the band cannot clip it.
      await expect(trigger).toHaveCSS('outline-style', 'none')
      expect(await trigger.evaluate((el) => getComputedStyle(el).boxShadow)).toContain('inset')

      await trigger.click()
      const search = page.locator('.ate-menu.open .ate-search input')
      await expect(search).toBeFocused()
      const barBox = await bar.boundingBox()
      const menuBox = await page.locator('.ate-menu.open').boundingBox()
      expect(menuBox.y + menuBox.height).toBeGreaterThan(barBox.y + barBox.height + 40)
      // Nothing of the lightbox is painted over the menu's middle.
      const onTop = await page.evaluate(({ x, y }) => {
        return !!document.elementFromPoint(x, y)?.closest('.ate-menu.open')
      }, { x: menuBox.x + menuBox.width / 2, y: menuBox.y + menuBox.height / 2 })
      expect(onTop).toBe(true)
    })
  }
})
