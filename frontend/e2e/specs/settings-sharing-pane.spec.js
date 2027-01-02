import { test, expect } from '../fixtures/test.js'

// Shared copies (#2417) sits under Privacy & sharing, and reads Strips until
// told to keep the workflow.
test('Sharing reads Strips by default', async ({
  page,
  settings,
}) => {
  await page.goto('/')
  await settings.open()
  await settings.openTab('Privacy & sharing')

  // Vuetify's switch is a checkbox to assistive tech.
  const toggle = page.getByRole('checkbox', {
    name: 'Keep the workflow when exporting',
  })
  await expect(toggle).toBeVisible()
  await expect(toggle).not.toBeChecked()
  await expect(page.getByText('Strips', { exact: true })).toBeVisible()
})

// Vuetify's compact switch draws its thumb 6px outside its own box, so the
// gap set between the state word and the switch was covered: at 150% the word
// ended where the thumb began. Off is the thumb's leftmost place.
test.describe('at 150% scaling', () => {
  test.use({ deviceScaleFactor: 1.5 })

  test('the Strips word keeps clear of its switch', async ({
    page,
    settings,
  }) => {
    await page.goto('/')
    await settings.open()
    await settings.openTab('Privacy & sharing')
    const word = page.getByText('Strips', { exact: true })
    await expect(word).toBeVisible()

    const gap = await word.evaluate((el) => {
      const thumb = el.parentElement.querySelector('.v-switch__thumb')
      const track = el.parentElement.querySelector('.v-switch__track')
      const end = el.getBoundingClientRect().right
      return Math.min(
        thumb.getBoundingClientRect().left,
        track.getBoundingClientRect().left,
      ) - end
    })
    // --space-2, the tightest real gap in the design tokens.
    expect(gap).toBeGreaterThanOrEqual(4)
  })
})
