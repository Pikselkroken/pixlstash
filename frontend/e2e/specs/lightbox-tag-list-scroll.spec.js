import { test, expect } from '../fixtures/test.js'

// Info's sections share one fixed-height pane, which does not scroll: opening
// a section folds the one used longest ago, and a section taller than the
// room scrolls inside itself. Without that, a heavily tagged picture would
// push the other sections' heads off the bottom, out of reach.

/** Extract the picture id from a thumbnail src (.../thumbnails/<id>.webp). */
function idFromThumbSrc(src) {
  const m = /\/thumbnails\/(\d+)\./.exec(src || '')
  return m ? Number(m[1]) : null
}

/** Box + scroll geometry of a single element, read in one page evaluation. */
function geometry(locator) {
  return locator.evaluate((el) => {
    const style = getComputedStyle(el)
    const rect = el.getBoundingClientRect()
    return {
      scrollHeight: el.scrollHeight,
      clientHeight: el.clientHeight,
      bottom: rect.bottom,
      overflowY: style.overflowY,
      maxHeight: style.maxHeight,
      display: style.display,
      flexDirection: style.flexDirection,
    }
  })
}

test.describe('lightbox Info fits its pane', () => {
  test('a long tag list scrolls inside its own section, under heads that stay put', async ({
    page,
    grid,
    lightbox,
    apiContext,
  }) => {
    // A short viewport is the "space is limited" case.
    await page.setViewportSize({ width: 1280, height: 600 })
    await grid.goto()
    await grid.waitForThumbnailLoaded()

    const src = await grid.thumbnailImages.first().getAttribute('src')
    const pictureId = idFromThumbSrc(src)
    expect(pictureId, 'a grid thumbnail must expose its picture id').toBeTruthy()

    // Enough chips to overflow any sane sidebar height. Added through the API
    // rather than the UI so the setup is fast and does not depend on the
    // completions; removed again in `finally` so the shared fixture is
    // restored even if an assertion fails.
    const added = []
    try {
      for (let i = 0; i < 40; i++) {
        const res = await apiContext.post(`/api/v1/pictures/${pictureId}/tags`, {
          data: { tag: `e2e-scroll-probe-${i}` },
        })
        expect(res.ok(), `adding probe tag ${i} must succeed`).toBeTruthy()
      }
      const tagsRes = await apiContext.get(`/api/v1/pictures/${pictureId}/tags`)
      const tagsPayload = await tagsRes.json()
      for (const row of tagsPayload?.tags ?? tagsPayload ?? []) {
        if (String(row.tag ?? '').startsWith('e2e-scroll-probe-')) added.push(row.id)
      }
      expect(added.length, 'probe tags must come back with ids').toBe(40)

      await page.goto(`/?overlay=${pictureId}`)
      await expect(lightbox.root).toBeVisible({ timeout: 15_000 })
      // The pane is the right rail, shut unless the reader opened it.
      await lightbox.openRail()
      await expect(lightbox.tags.first()).toBeVisible()

      const sidebar = page.locator('.lightbox-sidebar')
      const section = (name) => sidebar.locator(`section[aria-label="${name}"]`)
      const list = section('Tags').locator('.fold-section__clip')
      const inside = async (name) => {
        const { bottom } = await geometry(section(name).locator('.section-head'))
        expect(bottom).toBeLessThanOrEqual((await geometry(sidebar)).bottom + 1)
      }

      // 40 chips cannot fit in a 600px-tall sidebar, so the list scrolls...
      await expect
        .poll(async () => {
          const box = await geometry(list)
          return box.overflowY === 'auto' && box.scrollHeight > box.clientHeight
        })
        .toBe(true)
      await list.evaluate((el) => {
        el.scrollTop = el.scrollHeight
      })
      expect(await list.evaluate((el) => el.scrollTop)).toBeGreaterThan(0)

      // ...and the heads under it stay in the pane, which itself does not.
      await inside('Description')
      await inside('File')
      const pane = await geometry(sidebar.locator('.rail-picture'))
      expect(pane.scrollHeight).toBeLessThanOrEqual(pane.clientHeight + 1)

      // Opening File folds the tags, and T brings them back under the caret.
      await sidebar.getByRole('button', { name: 'Expand File' }).click()
      await expect(sidebar.locator('.rail-picture__props')).toBeVisible()
      await expect(sidebar.getByRole('button', { name: 'Expand Tags' })).toBeVisible()
      await page.keyboard.press('t')
      await expect(lightbox.tagInput).toBeFocused()
      await expect(sidebar.getByRole('button', { name: 'Collapse Tags' })).toBeVisible()
    } finally {
      for (const tagId of added) {
        await apiContext.delete(`/api/v1/pictures/${pictureId}/tags/${tagId}`)
      }
    }
  })
})
