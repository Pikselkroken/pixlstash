import { test, expect } from '../fixtures/test.js'

// Release plan §5 — Tags. Add a tag through the Lightbox's inline input and
// confirm the chip appears immediately, then remove it via its ✕ button and
// confirm it disappears from the applied-tag list. The tag is unique to this
// test; removing it rejects the (synthetic) prediction, so the label lingers
// only in the separate "Rejected Tags" section, which the lightbox.tag() locator
// deliberately excludes — the applied-tag list is restored to how it was found.

const TEMP_TAG = 'zz-e2e-temp-tag'

test.describe('tags', () => {
  test('adds and removes a tag in the lightbox (§5)', async ({ grid, lightbox }) => {
    await grid.goto()
    await lightbox.openFromGrid()

    await lightbox.addTag(TEMP_TAG)
    await expect(lightbox.tag(TEMP_TAG)).toBeVisible()

    await lightbox.removeTag(TEMP_TAG)
    await expect(lightbox.tag(TEMP_TAG)).toBeHidden()
  })
})

// #3366 follow-up: with the caret in the field and nothing typed, the field
// offers the recent tags. A press on a tag below ends the focus and closes that
// list; the list must lie over the tags, or closing it pulls the tag up from
// under the pointer and the first click is lost.
const RECENT_A = 'zz-e2e-recent-a'
const RECENT_B = 'zz-e2e-recent-b'
const BELOW = 'zz-e2e-below-recent'

test.describe('recent tags', () => {
  test('the first click on a tag under the open recent list lands', async ({ grid, lightbox, page }) => {
    await grid.goto()
    await lightbox.openFromGrid()
    await lightbox.addTag(RECENT_A)
    await lightbox.addTag(RECENT_B)
    await expect(lightbox.tag(RECENT_B)).toBeVisible()

    // The arrows move the caret while it is in the field.
    await lightbox.tagInput.blur()
    await lightbox.showNext()
    await expect(lightbox.tag(RECENT_B)).toBeHidden()
    await lightbox.addTag(BELOW)
    await expect(lightbox.tag(BELOW)).toBeVisible()
    const recent = page.locator('.lightbox').getByRole('listbox', { name: 'Recent tags' })
    await expect(recent).toBeVisible()

    await lightbox.removeTag(BELOW)
    await expect(lightbox.tag(BELOW)).toBeHidden()

    await page.evaluate(() => document.activeElement?.blur())
    await lightbox.showPrev()
    await expect(lightbox.tag(RECENT_A)).toBeVisible()
    await lightbox.removeTag(RECENT_A)
    await expect(lightbox.tag(RECENT_A)).toBeHidden()
    await lightbox.removeTag(RECENT_B)
    await expect(lightbox.tag(RECENT_B)).toBeHidden()
  })
})
