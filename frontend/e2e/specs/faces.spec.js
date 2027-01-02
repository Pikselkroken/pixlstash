import { test, expect } from '../fixtures/test.js'

// Release plan §10 — Faces. The fixture has 115 faces, but not every picture
// has one, so we step through the lightbox until we land on a picture with
// detected faces, then assert the side-panel crops and the bounding-box
// lightbox render. Read-only.
//
// Showing faces is all this spec checks. Assigning a face and creating a
// person from one are lightbox edits, covered by #2326.

test.describe('faces', () => {
  test('shows face crops and bounding-box overlays', async ({ page, grid, lightbox }) => {
    await grid.goto()
    await lightbox.openFromGrid()

    // Walk forward until the current picture has at least one face crop.
    let found = false
    for (let i = 0; i < 25; i++) {
      if ((await lightbox.faceCrops.count()) > 0) {
        found = true
        break
      }
      await lightbox.showNext()
      await page.waitForTimeout(150)
    }
    expect(found, 'expected to find a picture with faces within 25 images').toBe(true)
    await expect(lightbox.faceCrops.first()).toBeVisible()

    // No box until asked: pointing at the first face's chip draws its box.
    await expect(lightbox.faceBboxes.first()).toBeHidden()
    await lightbox.faceChips.first().hover()
    await expect(lightbox.faceBboxes.first()).toBeVisible()

    // The pointed-at crop's ring is whole: the Info column scrolls, so it
    // clips at its padding box, and the crop sits in its top right corner.
    const ring = 3 // px, `.rail-face--ringed` / hover in RailPicture.vue
    const [crop, clip] = await Promise.all([
      lightbox.faceCrops.first().evaluate((el) => el.getBoundingClientRect().toJSON()),
      page.locator('.lightbox-sidebar-group').evaluate((el) => {
        const r = el.getBoundingClientRect()
        return {
          left: r.left + el.clientLeft,
          top: r.top + el.clientTop,
          right: r.left + el.clientLeft + el.clientWidth,
        }
      }),
    ])
    expect(crop.top - ring, 'ring cut at the top').toBeGreaterThanOrEqual(clip.top)
    expect(crop.left - ring, 'ring cut at the left').toBeGreaterThanOrEqual(clip.left)
    expect(crop.right + ring, 'ring cut at the right').toBeLessThanOrEqual(clip.right)
  })

  test('the stars keep their place when the title and the faces arrive', async ({
    page,
    grid,
    lightbox,
    apiContext,
  }) => {
    await grid.goto()
    await grid.waitForThumbnailLoaded()
    // Only a picture with both a description and a face fills the whole head.
    let card = null
    for (const candidate of (await page.locator('.thumbnail-card').all()).slice(0, 25)) {
      const src = await candidate.locator('img.thumbnail-img').getAttribute('src')
      const id = /\/thumbnails\/(\d+)\./.exec(src || '')?.[1]
      if (!id) continue
      const [meta, faces] = await Promise.all(
        ['metadata', 'faces'].map(async (part) =>
          (await apiContext.get(`/api/v1/pictures/${id}/${part}`)).json(),
        ),
      )
      if (meta.description && (faces.faces ?? faces).length) {
        card = candidate
        break
      }
    }
    expect(card, 'expected a described picture with a face on screen').toBeTruthy()

    // Hold back what fills the head, so the stars are measured before it.
    let release
    const held = new Promise((resolve) => {
      release = resolve
    })
    await page.route(/\/pictures\/\d+\/(faces|metadata)/, async (route) => {
      await held
      await route.continue()
    })
    await lightbox.openFromGrid(card)
    const title = page.locator('.lightbox .rail-picture__title')
    await expect(title).toHaveCount(0)
    await expect(lightbox.faceCrops).toHaveCount(0)
    const [starsBefore, tagsBefore] = await Promise.all([
      lightbox.starWidget.boundingBox(),
      lightbox.tagInput.boundingBox(),
    ])

    release()
    await expect(title).toBeVisible()
    await expect(lightbox.faceCrops.first()).toBeVisible()
    expect(await lightbox.starWidget.boundingBox()).toEqual(starsBefore)
    expect(await lightbox.tagInput.boundingBox()).toEqual(tagsBefore)
  })
})
