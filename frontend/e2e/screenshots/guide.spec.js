// Guide illustrations (issue #2825): one 800x500 JPEG per concept, written to
// frontend/src/assets/guide/<concept-id>.jpg, and one per task for the
// Documentation view, written to src/assets/guide/tasks/<concept>/<task>.jpg. Real screenshots of the desktop
// app over the demo-data library, through the same fixture and scene helpers as
// capture.spec.js. Concept `new` has no shot of its own: it is a mosaic of the
// headlines' shots.
//
// Run (from frontend/; needs demo-data at the repo root, see the report):
//   npm run screenshots:guide
//   npm run screenshots:guide -- -g "guide task"     (the task figures only)
// It needs no website checkout (capture.spec.js does). Each concept is one
// test: it drives the app to the state its catalogue brief describes, frames
// the region the brief names, and encodes the PNG with Pillow in the same
// interpreter the rig uses (PIXLSTASH_PYTHON, else the repo's .venv).
import { execFileSync } from 'node:child_process'
import { mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { expect, freshUiState, test } from './electronApp.js'
import { WORK_INFO } from './electron-setup.js'
import { GridPage } from '../pages/GridPage.js'
import { Lightbox } from '../pages/Lightbox.js'
import { SettingsDialog } from '../pages/SettingsDialog.js'
import { SideBar } from '../pages/SideBar.js'
import { scenes } from './scenes.js'
import { CONCEPTS as CATALOGUE, WELCOME_EDITION } from '../../src/guide/catalogue.js'

const here = dirname(fileURLToPath(import.meta.url))
const OUT_DIR = join(here, '..', '..', 'src', 'assets', 'guide')
const TMP_DIR = join(here, '..', '.auth', 'guide')

// The window the rig fixes (electronApp.js). Frames are CSS px inside it.
const WIDTH = 1600
const HEIGHT = 1000
const RATIO = 1.6 // 800x500
// The fake ComfyUI the config starts (playwright.guide.config.js).
const COMFYUI_URL = 'http://127.0.0.1:9800'

// Pillow resize + JPEG encode.
const ENCODE = `
import sys
from PIL import Image
src, dst = sys.argv[1], sys.argv[2]
im = Image.open(src).convert('RGB').resize((800, 500), Image.LANCZOS)
im.save(dst, 'JPEG', quality=72, optimize=True, progressive=True)
`

/** A 16:10 frame that holds `boxes` (viewport CSS px), padded, kept in the window. */
function frameFromBoxes(boxes, pad = 24) {
  const left = Math.min(...boxes.map((b) => b.x)) - pad
  const top = Math.min(...boxes.map((b) => b.y)) - pad
  const right = Math.max(...boxes.map((b) => b.x + b.width)) + pad
  const bottom = Math.max(...boxes.map((b) => b.y + b.height)) + pad
  let w = right - left
  let h = bottom - top
  if (w / h < RATIO) w = h * RATIO
  else h = w / RATIO
  if (w > WIDTH) {
    w = WIDTH
    h = WIDTH / RATIO
  }
  if (h > HEIGHT) {
    h = HEIGHT
    w = HEIGHT * RATIO
  }
  const cx = (left + right) / 2
  const cy = (top + bottom) / 2
  const x = Math.min(Math.max(cx - w / 2, 0), WIDTH - w)
  const y = Math.min(Math.max(cy - h / 2, 0), HEIGHT - h)
  return { x, y, width: w, height: h }
}

/** A 16:10 frame around the boxes of `locators`. */
async function frameAround(locators, pad = 24) {
  const boxes = []
  for (const locator of locators) {
    const box = await locator.first().boundingBox()
    if (box) boxes.push(box)
  }
  expect(boxes.length, 'nothing to frame').toBeGreaterThan(0)
  return frameFromBoxes(boxes, pad)
}

/** Shoot `page` (the whole window, or `clip`) and encode it to <name>.jpg under OUT_DIR. */
async function shoot(page, python, name, clip = { x: 0, y: 0, width: WIDTH, height: HEIGHT }) {
  const jpg = join(OUT_DIR, `${name}.jpg`)
  mkdirSync(dirname(jpg), { recursive: true })
  mkdirSync(TMP_DIR, { recursive: true })
  const png = join(TMP_DIR, `${name.replaceAll('/', '--')}.png`)
  writeFileSync(png, await page.screenshot({ type: 'png', clip }))
  execFileSync(python, ['-I', '-c', ENCODE, png, jpg], { stdio: 'inherit' })
  rmSync(png, { force: true })
  expect(readFileSync(jpg).length).toBeGreaterThan(0)
}

/**
 * The config a fresh library lacks, so no first-run prompt (privacy, the Guide
 * welcome) covers a shot. The same values the fixture sets on the demo library.
 */
async function primeBody(api) {
  const { version } = await (await api.get('/version')).json()
  return {
      last_seen_version: version,
      check_for_updates: false,
      telemetry_send_install_id: false,
      telemetry_send_feature_usage: false,
      telemetry_send_error_reports: false,
      telemetry_send_hardware_profile: false,
      telemetry_consent_prompted: true,
      theme_mode: 'dark',
      columns: 6,
      sidebar_docked: false,
      // The fake ComfyUI of playwright.guide.config.js: it turns the Generate
      // actions on, which need a configured ComfyUI.
      comfyui_url: COMFYUI_URL,
      ...(WELCOME_EDITION ? { guide_welcome_seen: WELCOME_EDITION } : {}),
  }
}

async function primeLibrary(api) {
  const res = await api.patch('/api/v1/users/me/config', { data: await primeBody(api) })
  expect(res.ok(), `could not prime the library config: ${res.status()}`).toBe(true)
}

/** The same, sent by the window itself (its session), for a library the token is not on. */
async function primeLibraryInPage(page, api) {
  const body = await primeBody(api)
  const status = await page.evaluate(
    (data) =>
      fetch('/api/v1/users/me/config', {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify(data),
      }).then((res) => res.status),
    body,
  )
  expect(status, 'the window could not prime the library config').toBe(200)
}

async function activeLibrary(api) {
  const listed = await (await api.get('/api/v1/libraries')).json()
  return listed.libraries.find((library) => library.is_active)
}

async function switchLibrary(api, uuid) {
  const res = await api.post('/api/v1/libraries/active', { data: { uuid } })
  expect(res.ok(), `could not switch library: ${res.status()}`).toBe(true)
}

/** Scroll the grid until picture `id` is drawn; its thumbnail image. */
async function thumbFor({ grid, page }, id) {
  const thumb = page.locator(`.thumbnail-img[src*="/thumbnails/${id}."]`).first()
  for (let i = 0; i < 200 && !(await thumb.count()); i++) {
    await grid.scrollWrapper.evaluate((el) => el.scrollBy(0, el.clientHeight * 0.8))
    await page.waitForTimeout(120)
  }
  await thumb.scrollIntoViewIfNeeded()
  return thumb
}

/** Scroll the grid until picture `id` is drawn, then open it in the lightbox. */
async function openPicture(ctx, id) {
  const { lightbox, page } = ctx
  const thumb = await thumbFor(ctx, id)
  await thumb.dblclick()
  if (!(await lightbox.root.isVisible().catch(() => false))) {
    await thumb.dblclick({ force: true })
  }
  await expect(lightbox.root).toBeVisible()
  await page.waitForTimeout(300)
}

/** The first `count` still-picture ids (of the first 400) whose ComfyUI recipe the library holds. */
async function picturesWithRecipe(api, count) {
  const pictures = await (await api.get('/api/v1/pictures', { params: { fields: 'grid', limit: 400 } })).json()
  const found = []
  for (const picture of pictures) {
    if (found.length === count) break
    // The lightbox's Recipe tab depends on what the recipe read returns, so the
    // candidates are checked in the lightbox itself (see the recipes shot).
    const res = await api.get(`/api/v1/comfyui/pictures/${picture.id}/recipe`)
    if (res.ok() && (await res.json()).reason !== 'no_prompt_chunk') found.push(picture.id)
  }
  expect(found.length, `still pictures with a recipe among the first 400`).toBe(count)
  return found
}

async function readyGrid(grid) {
  await grid.goto()
  await grid.waitForThumbnailLoaded()
  await grid.page.waitForTimeout(900) // let lazy thumbnails paint
}

/** Ctrl-click the first `count` thumbnails. */
async function selectFirst(grid, count) {
  const n = Math.min(count, await grid.thumbnails.count())
  for (let i = 0; i < n; i++) {
    await grid.thumbnails.nth(i).click({ modifiers: ['ControlOrMeta'] })
  }
  await grid.page.waitForTimeout(300)
  return n
}

/**
 * Replace, in the text of `scope`, every match of `pattern` with `replacement`:
 * a share link's token or a path must not reach a published shot.
 */
async function maskText(page, scope, pattern, replacement) {
  await scope.evaluate(
    (root, [source, flags, text]) => {
      const re = new RegExp(source, flags)
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
      const nodes = []
      while (walker.nextNode()) nodes.push(walker.currentNode)
      for (const node of nodes) {
        if (re.test(node.textContent)) node.textContent = node.textContent.replace(new RegExp(source, flags), text)
      }
    },
    [pattern.source, pattern.flags, replacement],
  )
}

/** Pick one option of each [kind, option] in the toolbar's Filters menu, then close it. */
async function pickFilters(page, picks) {
  const menu = page.locator('.fm-root')
  for (const [kind, option] of picks) {
    if (!(await menu.isVisible())) await page.getByRole('button', { name: 'Filters', exact: true }).click()
    const row = menu.locator('.fm-row', { hasText: kind }).first()
    if ((await row.getAttribute('aria-expanded')) !== 'true') await row.click()
    await page.locator('.fm-sub-slot').getByRole('radio', { name: new RegExp(`^${option}\\b`) }).click()
  }
  await page.keyboard.press('Escape')
  await expect(menu).toBeHidden()
}

// One of William's character sheets in Demo Data's Scrapheap (5280x3168).
const WILLIAM_SHEET = 3040

/** Open a scene from scenes.js and return what it framed. */
async function reuse(id, ctx) {
  const scene = scenes.find((s) => s.id === id)
  expect(scene, `scene ${id} exists in scenes.js`).toBeTruthy()
  return scene.setup(ctx)
}

// One entry per concept with a shot. Each returns null (the whole window), a
// frame {x, y, width, height}, or a locator / scene clip to frame.
const CONCEPTS = {
  // Get pictures in: the drop overlay over an empty library.
  'import-pictures': async (ctx) => {
    const { api, page } = ctx
    const root = join(TMP_DIR, 'empty-library')
    rmSync(root, { recursive: true, force: true })
    mkdirSync(root, { recursive: true })
    const added = await api.post('/api/v1/libraries', { data: { path: root, name: 'New library' } })
    expect(added.ok(), `could not add the empty library: ${added.status()}`).toBe(true)
    await switchLibrary(api, (await added.json()).uuid)
    await page.waitForTimeout(1500) // the switch reloads the window; let it settle
    await page.goto('/')
    await primeLibraryInPage(page, api)
    await page.reload()
    await expect(page.locator('.library-empty')).toBeVisible({ timeout: 30_000 })
    // A file mid-drag over the grid: the overlay lights on dragenter.
    await page.evaluate(() => {
      const dt = new DataTransfer()
      dt.items.add(new File([new Uint8Array([0xff, 0xd8, 0xff])], 'holiday.jpg', { type: 'image/jpeg' }))
      const target = document.querySelector('.grid-scroll-wrapper') ?? document.body
      target.dispatchEvent(new DragEvent('dragenter', { dataTransfer: dt, bubbles: true, cancelable: true }))
      target.dispatchEvent(new DragEvent('dragover', { dataTransfer: dt, bubbles: true, cancelable: true }))
    })
    await expect(page.locator('.drag-overlay')).toBeVisible()
    // The empty-library card sits over the overlay's message: hide the card so
    // the message reads. The overlay itself is the shot.
    await page.addStyleTag({ content: '.library-empty { visibility: hidden !important; }' })
    await page.waitForTimeout(300)
    return null
  },

  // Get pictures in: the title-bar picker with three libraries and their space.
  libraries: async (ctx) => {
    const { api, grid, page } = ctx
    for (const name of ['Client work', 'Archive 2019']) {
      const listed = await (await api.get('/api/v1/libraries')).json()
      if (listed.libraries.some((library) => library.name === name)) continue
      const root = join(TMP_DIR, name.replace(/\W+/g, '-').toLowerCase())
      rmSync(root, { recursive: true, force: true })
      mkdirSync(root, { recursive: true })
      const res = await api.post('/api/v1/libraries', { data: { path: root, name } })
      expect(res.ok(), `could not add ${name}: ${res.status()}`).toBe(true)
    }
    await readyGrid(grid)
    await page.getByTestId('titlebar-library').click()
    const menu = page.getByTestId('titlebar-library-menu')
    await expect(menu.locator('.ctx-item').nth(2)).toBeVisible()
    await page.waitForTimeout(400)
    return frameAround([page.getByTestId('titlebar-library'), menu], 40)
  },

  // Find: the lightbox over the grid, with the filmstrip and the stars.
  'browse-inspect': async (ctx) => {
    await reuse('lightbox', ctx)
    return null
  },

  // Find: the filter strip (images with a face) with Save as smart set… under the pointer.
  'filters-smart-sets': async ({ grid, page }) => {
    await readyGrid(grid)
    await pickFilters(page, [['Media', 'Images'], ['Faces', 'Has face']])
    await page.getByTestId('save-smart-set').hover()
    await grid.waitForThumbnailLoaded()
    await page.waitForTimeout(900)
    return frameFeature([page.getByTestId('save-smart-set'), page.locator('.filter-strip-count')])
  },

  // Organise: two sets picked in the sidebar, combined on the grid.
  'sets-projects': async (ctx) => {
    const { grid, sidebar } = ctx
    await reuse('set-operations', ctx)
    // The two sets picked in the sidebar, and the bar that combines them.
    return frameFeature([sidebar.setItems.filter({ hasText: 'Website' }), grid.multiSelectMode], 900)
  },

  // Organise: the grid filtered to stacked pictures, each card with its stack badge.
  // (The Duplicates queue is empty until a scan of the copied library ends.)
  'stacks-duplicates': async ({ grid, page }) => {
    await readyGrid(grid)
    await pickFilters(page, [['Stacks', 'Stacked']])
    await grid.waitForThumbnailLoaded()
    await page.waitForTimeout(900)
    return frameFeature([page.locator('.filter-chip'), grid.thumbnails.nth(4)])
  },

  // Find: Suggest more pictures of a person, the grid of look-alikes.
  'similar-faces': async (ctx) => {
    const { grid, sidebar, page } = ctx
    await readyGrid(grid)
    // Beth has few pictures of her own, so many look-alikes to suggest.
    await sidebar.characterItems.filter({ hasText: 'Beth' }).first().click({ button: 'right' })
    await page.locator('[data-guide="similar-faces.suggest-pictures"]').click()
    await page.waitForTimeout(1500)
    await grid.waitForThumbnailLoaded()
    await page.waitForTimeout(900)
    // The bar under the grid: how many look alike, and Assign to Beth.
    // (.search-result-bar is display: contents, so the pill holding it is framed.)
    const bar = page.locator('.grid-action-pill').filter({ hasText: 'Assign' }).first()
    await expect(bar).toBeVisible()
    return frameFeature([bar], 960)
  },

  // Generate: the Generate menu over three selected pictures, Make more like these… in it.
  // (The dialog itself says "cannot run" here: the fake ComfyUI has none of their models.)
  'generate-comfyui': async ({ grid, page }) => {
    await readyGrid(grid)
    await selectFirst(grid, 3)
    await grid.thumbnails.first().click({ button: 'right' })
    await page.locator('[data-group="generate"] > button').first().click()
    const item = page.locator('[data-guide="generate-comfyui.make-more"]')
    await expect(item).toBeVisible()
    await item.hover()
    await page.waitForTimeout(600)
    return frameAround([grid.thumbnails.first(), page.locator('[role="menu"]:visible').first(), item], 32)
  },

  // Generate: a workflow's menu with Convert to Inpainting and Outpainting workflow.
  'build-workflows': async ({ page }) => {
    await page.goto('/workflows')
    const card = page.locator('.wf-card').first()
    await expect(card).toBeVisible()
    await card.click({ button: 'right' })
    const menu = page.getByTestId('wf-verbs')
    await expect(menu).toBeVisible()
    await page.waitForTimeout(600)
    return frameAround([card, menu], 24)
  },

  // Generate: one of William's character sheets, open from the Scrapheap where
  // drawn sheets are kept: his face from four angles, full length front and side.
  'consistent-characters': async (ctx) => {
    const { grid, page } = ctx
    await page.goto('/scrapheap')
    await grid.waitForThumbnailLoaded()
    await openPicture(ctx, WILLIAM_SHEET)
    await page.waitForTimeout(1200)
    await settleImages(page)
    return frameFeature([ctx.lightbox.mainImage], 900)
  },

  // Generate: a scene open in the Studio, its cast on the location.
  studio: async ({ page }) => {
    await page.goto('/studio')
    await page.locator('[data-testid^="studio-card-scene-"]').filter({ hasText: 'Winchester' }).first().dblclick()
    await expect(page.getByTestId('scene-stage')).toBeVisible()
    await page.waitForTimeout(1200)
    await settleImages(page)
    return frameFeature([page.getByTestId('scene-stage')], 900)
  },

  // Find: the search field with a blue swatch picked.
  search: async (ctx) => {
    const { grid, page } = ctx
    await readyGrid(grid)
    await grid.searchButton.click()
    const blue = page.locator('.stf-colour button[aria-label*="lue" i], .stf-colour button[title*="lue" i]').first()
    expect(await blue.count(), 'the colour row names a blue swatch').toBeGreaterThan(0)
    await blue.click()
    await page.waitForTimeout(900)
    await grid.waitForThumbnailLoaded()
    await page.waitForTimeout(600)
    return null
  },

  // Organise: the People list with four people and the + lit.
  people: async (ctx) => {
    const { grid, page, sidebar } = ctx
    await readyGrid(grid)
    await sidebar.characterItems.first().scrollIntoViewIfNeeded()
    const add = page.locator('.sidebar [aria-label*="erson" i][aria-label^="Add" i], .sidebar [aria-label^="Add" i]').first()
    await add.hover()
    await page.waitForTimeout(300)
    const bar = await page.locator('.sidebar').first().boundingBox()
    const last = await sidebar.characterItems.nth(3).boundingBox()
    return frameFromBoxes([{ x: bar.x, y: bar.y, width: bar.width, height: last.y + last.height - bar.y }], 8)
  },

  // Organise: the side panel's Tags section and the Description under it.
  'tags-descriptions': async (ctx) => {
    const { grid, lightbox, page } = ctx
    await readyGrid(grid)
    await grid.thumbnails.first().dblclick()
    await expect(lightbox.mainImage).toBeVisible()
    await page.waitForTimeout(600)
    await lightbox.openSection('Description')
    return frameAround([page.locator('.lightbox .rail-tags').first(), lightbox.descriptionField], 16)
  },

  // Review: the Inbox, with a picture open to its Keep / Skip / Scrap keys.
  'review-clean-up': async ({ page, grid }) => {
    await page.goto('/inbox')
    await page.getByTestId('inbox-period').click()
    await page.getByTestId('inbox-period-all').click()
    await grid.waitForThumbnailLoaded()
    await page.waitForTimeout(1200)
    return null
  },

  // Generate: the model shelf with checkpoints and LoRAs, sizes and base models.
  models: async (ctx) => {
    await reuse('model-shelf', ctx)
    return null
  },

  // Generate: the lightbox Recipe tab, with the sampler and size and Run.
  recipes: async (ctx) => {
    const { grid, lightbox, page, api } = ctx
    await readyGrid(grid)
    // The first of a few recipe pictures whose lightbox shows a Recipe tab.
    const tab = page.locator('.lightbox .inspector-tab', { hasText: 'Recipe' })
    for (const id of await picturesWithRecipe(api, 4)) {
      await openPicture({ grid, lightbox, page, api }, id)
      // The Recipe tab lands once the recipe read answers, a moment after the lightbox opens.
      if (await tab.waitFor({ state: 'visible', timeout: 10_000 }).then(() => true, () => false)) {
        await page.waitForFunction(
          () => {
            const img = document.querySelector('.lightbox-media-inner img')
            return !img || (img.complete && img.naturalWidth > 0)
          },
          null,
          { timeout: 8000 },
        ).catch(() => console.warn(`[guide] picture ${id}'s image did not finish loading`))
        break
      }
      await lightbox.close()
    }
    await tab.click()
    await page.waitForTimeout(800)
    return null
  },

  // Generate: the Workflows grid with a card selected and its inspector.
  workflows: async (ctx) => {
    await reuse('workflows', ctx)
    return null
  },

  // Edit: the lightbox Edit tab with the Mark where tools and a selection.
  'edit-picture': async (ctx) => {
    const { grid, lightbox, page } = ctx
    await readyGrid(grid)
    await grid.thumbnails.first().dblclick()
    await expect(lightbox.mainImage).toBeVisible()
    await lightbox.openEditTab()
    // A rectangle selection on the picture, so the Refine section shows.
    await page.locator('[role="toolbar"][aria-label="Mark tools"] button[aria-label*="ectang" i]').first().click()
    const box = await lightbox.mainImage.boundingBox()
    await page.mouse.move(box.x + box.width * 0.3, box.y + box.height * 0.3)
    await page.mouse.down()
    await page.mouse.move(box.x + box.width * 0.62, box.y + box.height * 0.6, { steps: 12 })
    await page.mouse.up()
    await page.waitForTimeout(600)
    return null
  },

  // Share & connect: the Export panel over 24 selected, Bounding boxes on COCO.
  export: async (ctx) => {
    const { grid, page } = ctx
    await readyGrid(grid)
    await selectFirst(grid, 24)
    await page.locator('.tb-export-btn').first().click()
    const select = page.locator('[data-guide="export.bounding-boxes"] + .tbm-select-wrap select')
    const coco = await select.locator('option').filter({ hasText: /COCO/ }).first().getAttribute('value')
    expect(coco, 'the Bounding boxes list offers COCO').not.toBeNull()
    await select.selectOption(coco)
    await page.waitForTimeout(400)
    return null
  },

  // Share & connect: the Share dialog for a set, watermark ticked.
  'share-links': async (ctx) => {
    const { grid, sidebar, page } = ctx
    await readyGrid(grid)
    await sidebar.openSetContextMenu(sidebar.setItems.first())
    await sidebar.ctxMenu.getByRole('button', { name: /^Share "/ }).first().click()
    const card = page.locator('.app-dialog').filter({ hasText: /^Share/ }).first()
    await expect(card).toBeVisible()
    await card.getByRole('checkbox', { name: 'Embed watermark' }).check()
    await card.getByRole('button', { name: 'Create link' }).click()
    await expect(card.getByText(/token=/)).toBeVisible()
    await maskText(page, card, /http:\/\/127\.0\.0\.1:\d+\/\?token=\S+/, 'https://example.com/share/example-link')
    await page.waitForTimeout(400)
    return frameAround([card], 12)
  },

  // Share & connect: the API reference page.
  api: async ({ page }) => {
    await page.goto('/scalar')
    await page.waitForTimeout(1500)
    return null
  },

  // Share & connect: the Connect an AI agent dialog (the agent chat itself is
  // outside the app and is not shot).
  'connect-agent': async (ctx) => {
    const { settings, page } = ctx
    await page.locator('.titlebar-settings').click()
    await expect(settings.card).toBeVisible()
    await settings.openTab('Account & tokens')
    await page.getByRole('button', { name: 'Connect AI agent' }).click()
    const card = page.locator('.app-dialog').filter({ hasText: 'Connect an AI agent' })
    await expect(card).toBeVisible()
    await page.waitForTimeout(400)
    return frameAround([card], 12)
  },

  // Keep it safe: the title-bar History panel listing the recent operations.
  'undo-recovery': async (ctx) => {
    const { grid, lightbox, page } = ctx
    await readyGrid(grid)
    // Operations for the History panel to list: four ratings.
    for (let i = 0; i < 4; i++) {
      await grid.thumbnails.nth(i).dblclick()
      await expect(lightbox.mainImage).toBeVisible()
      await lightbox.setRating(((i + 2) % 5) + 1)
      await lightbox.close()
      await grid.waitForThumbnailLoaded()
    }
    await page.locator('.uc-btn--chevron').first().click()
    await page.waitForTimeout(600)
    return null
  },
}

/**
 * Turn what a concept returns into a clip. null: the whole window. A frame
 * {x,y,width,height} is used as it is. A locator is framed; a scene's {clip}
 * is framed at 16:10 around its own box.
 */
async function clipFor(result) {
  if (!result) return undefined
  if (typeof result.boundingBox === 'function') return frameFromBoxes([await result.boundingBox()], 16)
  if (result.clip) return frameFromBoxes([result.clip], 0)
  return result
}

test.describe('guide illustrations', () => {
  const python = JSON.parse(readFileSync(WORK_INFO, 'utf8')).python

  for (const [concept, run] of Object.entries(CONCEPTS)) {
    test(`guide: ${concept}`, async ({ page, apiContext }) => {
      // The library this shot starts on. A shot that switches library must not
      // leave the next one (or the next worker) on an empty library.
      const home = await activeLibrary(apiContext)
      await primeLibrary(apiContext)
      await freshUiState(page)
      // A shot may leave the window on another route (the API page): start on the grid.
      await page.goto('/')
      const ctx = {
        page,
        api: apiContext,
        grid: new GridPage(page),
        lightbox: new Lightbox(page),
        settings: new SettingsDialog(page),
        sidebar: new SideBar(page),
      }
      try {
        const result = await run(ctx)
        await shoot(page, python, concept, await clipFor(result))
      } finally {
        const now = await activeLibrary(apiContext)
        if (now.uuid !== home.uuid) {
          await switchLibrary(apiContext, home.uuid)
          await page.goto('/')
          await expect(page.locator('.thumbnail-img').first()).toBeVisible({ timeout: 60_000 })
        }
        // `import-pictures` registers a throwaway library: detach it (never the
        // active one, which the API refuses) so later shots list only theirs.
        const listed = await (await apiContext.get('/api/v1/libraries')).json()
        for (const library of listed.libraries) {
          if (library.name !== 'New library' || library.uuid === home.uuid) continue
          const removed = await apiContext.delete(`/api/v1/libraries/${library.uuid}`)
          expect(removed.ok(), `could not detach the throwaway library: ${removed.status()}`).toBe(true)
        }
      }
    })
  }
})

// ── Task figures (the Documentation view) ──────────────────────────────────
// Each task is shot by running its own wizard on the real screen. Every ringed
// step before the last is done the way its words say (right-click, double-
// click, else click; "Select pictures…" first Ctrl-clicks two), then the last
// ringed control is shot with its ring, the wizard's card hidden. A ring round
// every picture or row says nothing in a shot, so a double- or right-click
// there is done too and the shot is what it opens: the lightbox, the menu.
// Otherwise the last ringed control is never clicked: a shot opens things,
// never commits them. A task that rings nothing is shot only when it lands on
// a Settings pane (framed on the dialog); a task the walk cannot reach (a step
// that needs state it does not make, a greyed task) gets no figure, and its
// Documentation section is text alone.

// Tasks whose screen shows the capture machine rather than the library.
const NO_FIGURE = {
  'models/downloads-folder': "the Model folders pane lists the capture machine's own model caches and their sizes",
}

// What a task's shot needs the library to hold first. The work dir is a copy
// made for this run (serve_e2e_backend.py), so nothing here reaches demo-data.
const PREPARE = {
  // A set with layers, so the figure shows them: the first person in the
  // sidebar is the one the walk opens.
  'edit-picture/skin-detail': async (page, api) => {
    const row = page.locator('[data-tour-row^="character:"]').first()
    await expect(row).toBeVisible()
    const id = (await row.getAttribute('data-tour-row')).split(':')[1]
    const url = `/api/v1/characters/${id}/skin-detail`
    const skin = await (await api.get(url)).json()
    if (skin.sets.length) return
    const made = await api.post(`${url}/sets`, { data: { name: 'Everyday' } })
    expect(made.ok(), `could not make a skin detail set: ${made.status()}`).toBe(true)
    const set = await made.json()
    for (const kind of ['freckles', 'blemishes']) {
      const layer = await api.post(`${url}/layers`, { data: { kind, set_id: set.id, seed: 7 } })
      expect(layer.ok(), `could not make a ${kind} layer: ${layer.status()}`).toBe(true)
    }
  },
}

/** The gesture a step's words ask for. */
function gestureOf(say) {
  if (/right-click/i.test(say)) return 'right'
  if (/double-click/i.test(say)) return 'double'
  return 'click'
}

/** Which step the wizard is on, from its card's label ("…: step 2 of 3"). */
async function wizardStep(page) {
  const label = await page.locator('.gwz-card').getAttribute('aria-label', { timeout: 2000 }).catch(() => null)
  const m = label?.match(/step (\d+) of/)
  return m ? Number(m[1]) - 1 : -1
}

/** The first on-screen match of `selector` outside the wizard. */
async function firstTarget(page, selector) {
  const all = page.locator(selector)
  const n = Math.min(await all.count(), 40)
  for (let i = 0; i < n; i++) {
    const el = all.nth(i)
    if (!(await el.isVisible().catch(() => false))) continue
    if (await el.evaluate((node) => !!node.closest('.gwz'))) continue
    return el
  }
  return null
}

/** "Select pictures, then…": Ctrl-click two on the grid first. */
async function selectIfAsked(page, step) {
  if (!/^select (two )?pictures|^select a picture/i.test(step.say)) return
  const grid = new GridPage(page)
  await grid.waitForThumbnailLoaded()
  // One when the step rings nothing: the selection bar appearing moves the
  // wizard on, and its scrim would then take a second click.
  await selectFirst(grid, step.target ? 2 : 1)
}

/** Do what `step` says to its first target; whether the wizard then moved on. */
async function act(page, step, at) {
  await selectIfAsked(page, step)
  const target = await firstTarget(page, step.target)
  if (!target) return false
  const gesture = gestureOf(step.say)
  if (gesture === 'right') await target.click({ button: 'right' })
  else if (gesture === 'double') await target.dblclick()
  else await target.click()
  // The wizard moves on once the app has had the event.
  return expect
    .poll(() => wizardStep(page), { timeout: 4000 })
    .toBe(at + 1)
    .then(() => true, () => false)
}

/** Wait (a while, not forever) for every picture on screen to finish loading. */
async function settleImages(page) {
  await page
    .waitForFunction(
      () =>
        [...document.images].every((img) => {
          const r = img.getBoundingClientRect()
          const onScreen = r.width > 0 && r.bottom > 0 && r.top < window.innerHeight
          return !onScreen || (img.complete && img.naturalWidth > 0)
        }),
      null,
      { timeout: 8000 },
    )
    .catch(() => console.warn('[guide] some pictures on screen did not finish loading'))
}

/**
 * What a shot must not publish, as the website scenes mask it (scenes.js): a
 * home directory, the work dir's library paths, a model folder's location on
 * the capture machine, and the install ID.
 */
async function maskPrivate(page) {
  await page.evaluate(() => {
    const home = /\/(home|Users)\/[^/\s]+/g
    const uuid = /\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi
    const clean = (text) => text.replace(home, '/home/me').replace(uuid, 'example-install-id')
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
    while (walker.nextNode()) {
      const node = walker.currentNode
      const masked = clean(node.textContent)
      if (masked !== node.textContent) node.textContent = masked
    }
    for (const input of document.querySelectorAll('input, textarea')) input.value = clean(input.value)
    // A placeholder renders in the shot; a title or label can, as a tooltip.
    for (const attr of ['placeholder', 'title', 'aria-label', 'alt']) {
      for (const el of document.querySelectorAll(`[${attr}]`)) {
        const value = el.getAttribute(attr)
        const masked = clean(value)
        if (masked !== value) el.setAttribute(attr, masked)
      }
    }
    for (const node of document.querySelectorAll('.library-row__path')) node.textContent = '/home/me/Pictures/PixlStash'
    for (const node of document.querySelectorAll('.mft-origin')) node.textContent = ''
  })
}

/**
 * A 16:10 frame around `box`, at least `minWidth` CSS px wide, with room for its
 * surroundings. Small enough that two controls in the same corner of the window
 * (a sidebar row, a title-bar menu) make two different pictures.
 */
function frameAroundRing(box, minWidth = 480) {
  const cx = box.x + box.width / 2
  const cy = box.y + box.height / 2
  const w = Math.max(box.width + 160, minWidth)
  const h = Math.max(box.height + 100, minWidth / RATIO)
  return frameFromBoxes([{ x: cx - w / 2, y: cy - h / 2, width: w, height: h }], 0)
}

/** The same frame around every visible `locators`' boxes together: a card's feature. */
async function frameFeature(locators, minWidth = 800) {
  const boxes = []
  for (const locator of locators) {
    const box = await locator.first().boundingBox()
    if (box) boxes.push(box)
  }
  expect(boxes.length, 'nothing to frame').toBeGreaterThan(0)
  const x1 = Math.min(...boxes.map((b) => b.x))
  const y1 = Math.min(...boxes.map((b) => b.y))
  const x2 = Math.max(...boxes.map((b) => b.x + b.width))
  const y2 = Math.max(...boxes.map((b) => b.y + b.height))
  return frameAroundRing({ x: x1, y: y1, width: x2 - x1, height: y2 - y1 }, minWidth)
}

/** Hide the wizard, let the screen settle, and frame what is open: a menu, Settings, or all of it. */
async function frameScreen(page) {
  await page.addStyleTag({ content: '.gwz { visibility: hidden !important; }' })
  await page.waitForTimeout(500)
  await settleImages(page)
  const menu = page.locator('[role="menu"]:visible').last()
  if (await menu.count()) return frameAroundRing(await menu.boundingBox())
  // A Settings pane is framed on its dialog: the whole window shrinks its text past reading.
  const settings = page.locator('.app-dialog:has(.settings-nav)')
  if (await settings.isVisible()) return frameAround([settings], 16)
  return null
}

/** Walk `task`'s wizard to its shot: a clip, null (the whole window) or why there is no figure. */
async function walkTask(page, concept, task) {
  const ringed = task.steps.map((s, i) => (s.target ? i : -1)).filter((i) => i >= 0)
  const last = ringed.length ? ringed[ringed.length - 1] : -1
  const lands = task.steps.findLastIndex((s) => typeof s.go === 'string' && s.go.startsWith('settings:'))
  if (last < 0 && lands < 0) return 'it rings nothing and opens no Settings pane'

  await page.goto(`/guide/${concept.id}`)
  const show = page.getByTestId(`guide-show-${task.id}`)
  // A greyed task offers "First: …" instead: this library cannot show it.
  const shown = (locator) => locator.waitFor({ state: 'visible', timeout: 10_000 }).then(() => true, () => false)
  if (!(await shown(show))) return 'greyed: no Show me'
  await show.click()
  await expect(page.getByTestId('guide-wizard')).toBeVisible()

  const until = last < 0 ? lands : last
  for (let i = 0; i < until; i++) {
    if ((await wizardStep(page)) !== i) return `not on step ${i + 1}`
    const step = task.steps[i]
    if (!step.target) {
      await selectIfAsked(page, step)
      // What the step asked for may already have moved the wizard on.
      await page.waitForTimeout(300)
      if ((await wizardStep(page)) === i) await page.getByTestId('guide-wizard-skip').click()
      continue
    }
    await shown(page.locator('.gwz-ring').first())
    if (!(await act(page, step, i))) {
      if (process.env.GUIDE_DEBUG) await page.screenshot({ path: join(TMP_DIR, `${task.id}-stuck.png`) })
      return `step ${i + 1}: ${step.target} did not move the wizard on`
    }
  }
  if ((await wizardStep(page)) !== until) return `not on step ${until + 1}`

  await page.waitForTimeout(700) // the step's route, pane or menu settles
  if (last < 0) {
    const clip = await frameScreen(page)
    return clip ?? 'it lands on no Settings pane'
  }
  // .first(): while what it rings animates, the outgoing ring can still be in the DOM.
  const ring = page.locator('.gwz-ring').first()
  if (!(await shown(ring))) return `step ${until + 1}: no ring`
  await page.waitForTimeout(400) // a menu or dialog the ring sits in animates in
  // Frame what the ring rings, measured as the wizard measures it (every
  // visible match outside the wizard, clipped to the window): the ring itself
  // is re-rendered every frame while a submenu animates and will not be read.
  const box = await page.evaluate((selector) => {
    let r = null
    for (const el of document.querySelectorAll(selector)) {
      const b = el.getBoundingClientRect()
      if (!b.width || !b.height || el.closest('.gwz')) continue
      const x1 = Math.max(b.left, 0)
      const y1 = Math.max(b.top, 0)
      const x2 = Math.min(b.right, window.innerWidth)
      const y2 = Math.min(b.bottom, window.innerHeight)
      if (x2 <= x1 || y2 <= y1) continue
      r = r
        ? { x1: Math.min(r.x1, x1), y1: Math.min(r.y1, y1), x2: Math.max(r.x2, x2), y2: Math.max(r.y2, y2) }
        : { x1, y1, x2, y2 }
    }
    return r && { x: r.x1, y: r.y1, width: r.x2 - r.x1, height: r.y2 - r.y1 }
  }, task.steps[until].target)
  if (!box) {
    if (process.env.GUIDE_DEBUG) await page.screenshot({ path: join(TMP_DIR, `${task.id}-ring.png`) })
    return `step ${until + 1}: its target left the screen`
  }
  if (box.width * box.height > (WIDTH * HEIGHT) / 3) {
    const step = task.steps[until]
    if (gestureOf(step.say) === 'click') return `step ${until + 1}: its ring spans the screen`
    await act(page, step, until)
    return frameScreen(page)
  }
  await settleImages(page)
  await page.addStyleTag({ content: '.gwz-card { visibility: hidden !important; }' })
  return frameAroundRing(box)
}

test.describe('guide task illustrations', () => {
  const python = JSON.parse(readFileSync(WORK_INFO, 'utf8')).python

  for (const concept of CATALOGUE) {
    for (const task of concept.tasks) {
      test(`guide task: ${concept.id}/${task.id}`, async ({ page, apiContext }) => {
        await primeLibrary(apiContext)
        await freshUiState(page)
        await page.goto('/')
        const name = `tasks/${concept.id}/${task.id}`
        const why = NO_FIGURE[`${concept.id}/${task.id}`]
        await PREPARE[`${concept.id}/${task.id}`]?.(page, apiContext)
        const clip = why ?? (await walkTask(page, concept, task))
        if (typeof clip === 'string') {
          // A stale figure would show a screen the task no longer reaches.
          rmSync(join(OUT_DIR, `${name}.jpg`), { force: true })
          console.log(`[guide] no figure for ${concept.id}/${task.id}: ${clip}`)
          return
        }
        await maskPrivate(page)
        await shoot(page, python, name, clip ?? undefined)
      })
    }
  }
})
