import { test, expect } from '../fixtures/test.js'

async function expectNoScroll(page, label) {
  const { scroll, client } = await page
    .locator('.settings-content')
    .evaluate((el) => ({ scroll: el.scrollHeight, client: el.clientHeight }))
  expect(scroll, `Settings pane "${label}" scrolls`).toBeLessThanOrEqual(client)
}

// The redesign's promise: no pane scrolls. A list that can grow scrolls in its
// own box instead. Every rail item this session shows is checked, so a pane
// added later is held to it too.
test('no Settings pane scrolls', async ({ page, settings }) => {
  await page.goto('/')
  await settings.open()
  const labels = await settings.card
    .locator('.settings-nav-item')
    .allTextContents()
  expect(labels.length).toBeGreaterThan(5)
  for (const label of labels.map((l) => l.trim())) {
    await settings.openTab(label)
    // Let the pane's own fetches land before measuring it.
    await page.waitForLoadState('networkidle')
    await expectNoScroll(page, label)
  }
})

// With the PixlStash Tagger active its settings section is inline in
// Tagging, above a long Undesired Tags list, and the pane must still fit.
test('Tagging pane fits while the PixlStash Tagger is active', async ({
  apiContext,
  page,
  settings,
}) => {
  const undesired = ['test-a', 'test-b', 'test-c', 'test-d', 'test-e', 'test-f']
  const res = await apiContext.patch('/api/v1/users/me/config', {
    data: {
      tagger_settings: { active_tag_plugin: 'pixlstash_tagger' },
      undesired_tags: undesired,
    },
  })
  expect(res.ok()).toBe(true)

  try {
    await page.goto('/')
    await settings.open()
    await settings.openTab('Tagging')
    await expect(page.getByText('PixlStash Tagger Settings')).toBeVisible()
    await expect(page.getByText('test-f', { exact: true })).toBeAttached()
    await expectNoScroll(page, 'Tagging')
  } finally {
    // The backend is shared by every spec.
    await apiContext.patch('/api/v1/users/me/config', {
      data: { undesired_tags: [] },
    })
  }
})

// Recovery holds the scrapheap, snapshots and ghosts. With both ghost rows
// showing it must fit at every "Keep picture ghosts" position: each swaps in
// its own sub-text, and they do not wrap to the same number of lines.
test('Recovery fits at every ghost retention position', async ({
  page,
  settings,
}) => {
  await page.goto('/')
  await settings.open()
  await settings.openTab('Recovery')
  // The rows that make the pane tall: without them the check proves nothing.
  await expect(page.getByText('Model ghosts', { exact: true })).toBeVisible()
  await expect(page.getByText('Picture ghosts', { exact: true })).toBeVisible()
  await expect(page.locator('.snapshots-section')).toBeVisible()

  const keep = page.getByRole('radiogroup', { name: 'Keep picture ghosts' })
  // Each click saves to the shared backend, so end on the default.
  for (const position of ['Never', 'Always', 'Partially']) {
    const radio = keep.getByRole('radio', { name: position, exact: true })
    await radio.click()
    await expect(radio).toHaveAttribute('aria-checked', 'true')
    await expectNoScroll(page, `Recovery at ${position}`)
  }
})

// In a window too small for Recovery the pane scrolls. Its sections must not
// be squeezed until one is drawn over the next.
test('Recovery sections do not overlap in a small window', async ({
  page,
  settings,
}) => {
  await page.setViewportSize({ width: 760, height: 800 })
  await page.goto('/')
  await settings.open()
  await settings.openTab('Recovery')
  await page.waitForLoadState('networkidle')
  const ghosts = page.locator('[data-guide="undo-recovery.ghosts"]')
  await expect(ghosts).toBeVisible()

  const snapshots = await page
    .locator('.snapshots-section > :last-child')
    .boundingBox()
  const next = await ghosts.boundingBox()
  expect(snapshots.y + snapshots.height).toBeLessThanOrEqual(next.y)
})

// Snapshots pile up over the months. The list scrolls in its own box, so the
// pane around it still fits.
test('Recovery fits with a long list of snapshots', async ({
  page,
  settings,
}) => {
  const rows = Array.from({ length: 40 }, (_, i) => ({
    id: 1000 + i,
    kind: 'manual',
    label: `Snapshot ${i}`,
    created_at: '2026-01-01T12:00:00Z',
    byte_size: 1024,
    is_compatible: true,
    picture_count: 1,
    picture_set_count: 0,
    character_count: 0,
    project_count: 0,
  }))
  await page.route(/\/api\/v1\/snapshots(\?|$)/, (route) =>
    route.fulfill({ json: rows }),
  )
  await page.goto('/')
  await settings.open()
  await settings.openTab('Recovery')
  await expect(page.locator('.snapshot-row')).toHaveCount(40)
  await expectNoScroll(page, 'Recovery with 40 snapshots')
})
