// Release plan §21 — the Duplicates destination, driven by the keyboard.
//
// REQUIRES THE BACKEND BRANCH. The `/dedup` routes ship on
// `feature/dedup-tiers`; this spec lives on the frontend branch and will fail
// with 404s until the two are merged. That is deliberate: the spec is the
// frontend lane's half of the contract and is committed with it rather than
// held back.
//
// The queue is a keyboard surface before it is a pointer one, so every case
// here sends real keypresses at the queue root (the element that actually owns
// the keydown handler) rather than clicking the buttons that duplicate them.
// Clicking would exercise the emits and prove nothing about the model that
// makes the feature worth having.
//
// The fixture is seeded by `e2e/seed_dedup_fixture.py`, which copies fixture
// images to new files, inserts a `picture` row per copy and then runs the real
// `DedupScanTask`. It exists because the e2e backend boots with
// `disable_background_workers: true`: `POST /pictures/import` refuses without
// the face worker, a reference folder's initial scan is planner-driven, and a
// `DedupGroup` row is only ever written by the scan task the same disabled
// planner never runs. See that script's own docstring for the full reasoning.

import { execFileSync } from 'node:child_process'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { test, expect } from '../fixtures/test.js'

const __dirname = dirname(fileURLToPath(import.meta.url))
const SEED_SCRIPT = resolve(__dirname, '../seed_dedup_fixture.py')
const REPO_ROOT = resolve(__dirname, '../../..')

// Three groups of three: three is the smallest size that can prove both halves
// of the exclusion floor, because it accepts exactly one exclusion and then
// refuses the next.
const SEED_GROUPS = 3
const SEED_COPIES = 2

/** Run the seed script and parse its JSON report. */
function runSeedScript(args) {
  const python = process.env.PIXLSTASH_PYTHON || 'python'
  const stdout = execFileSync(python, [SEED_SCRIPT, ...args], {
    // The backend is launched from `frontend/`, so the repo is not on
    // `sys.path` there. The seed imports the same pixlstash the server runs.
    env: { ...process.env, PYTHONPATH: REPO_ROOT },
    encoding: 'utf8',
  })
  return JSON.parse(stdout)
}

/** Seed the duplicates and detect them, returning the scan's own report. */
function seedDuplicates() {
  return runSeedScript([
    '--groups',
    String(SEED_GROUPS),
    '--copies',
    String(SEED_COPIES),
  ])
}

/** The unresolved-group count the sidebar badge is rendered from. */
async function unresolvedGroups(apiContext) {
  const res = await apiContext.post('/api/v1/dedup/counts', { data: {} })
  expect(res.ok()).toBeTruthy()
  return (await res.json()).unresolved_groups
}

/** The signatures the queue would serve right now, confidence descending. */
async function queuedSignatures(apiContext) {
  const res = await apiContext.get('/api/v1/dedup/groups?limit=50')
  expect(res.ok()).toBeTruthy()
  const body = await res.json()
  return body.groups.map((g) => g.signature)
}

// One shared, mutable backend and verdicts that are remembered for good, so the
// cases run in order and each one starts from the state the last left.
test.describe.serial('duplicates queue (§21)', () => {
  let seeded

  test.beforeAll(() => {
    seeded = seedDuplicates()
    expect(seeded.scan.groups_found).toBe(SEED_GROUPS)
    expect(seeded.signatures).toHaveLength(SEED_GROUPS)
  })

  // The suite shares one mutable backend, and these cases are the only ones
  // that add pictures and create stacks. Handing that on would leave a picture
  // set counting copies that later specs then fail to export or tag-health, so
  // the seed is undone here rather than left for the next file to survive.
  test.afterAll(() => {
    runSeedScript(['--cleanup'])
  })

  test('opens with the first group focused and walks it with the arrows', async ({
    duplicates,
  }) => {
    await duplicates.goto()
    await expect(duplicates.rows).toHaveCount(SEED_GROUPS)

    // Exactly one row is focused, and it is the first: "which row does Enter
    // hit" is the question the whole focused-row treatment exists to answer.
    await expect(duplicates.focusedRow).toHaveCount(1)
    const first = await duplicates.focusedSignature()
    expect(first).toBe(seeded.signatures[0])

    await duplicates.pressKey('ArrowDown')
    await expect(duplicates.row(seeded.signatures[1])).toHaveClass(
      /grow--focus/,
    )
    await duplicates.pressKey('ArrowDown')
    await expect(duplicates.row(seeded.signatures[2])).toHaveClass(
      /grow--focus/,
    )

    // The focus is clamped, not wrapped: an arrow key that jumped from the last
    // row back to the first would move the cursor a screen away from where the
    // user is looking.
    await duplicates.pressKey('ArrowDown')
    await expect(duplicates.row(seeded.signatures[2])).toHaveClass(
      /grow--focus/,
    )

    await duplicates.pressKey('ArrowUp')
    await expect(duplicates.row(seeded.signatures[1])).toHaveClass(
      /grow--focus/,
    )
  })

  // The QA finding this spec was written for: the floor is two INCLUDED
  // members, not one. A group that fell to a single member would still offer a
  // Stack button, and pressing it would be a guaranteed 400 from a server that
  // refuses a one-member stack.
  test('X excludes down to two members and then refuses', async ({
    duplicates,
  }) => {
    await duplicates.goto()
    await expect(duplicates.focusedCandidates()).toHaveCount(SEED_COPIES + 1)
    expect(await duplicates.focusedStackSize()).toBe(SEED_COPIES + 1)

    const separate = duplicates.focusedRow.locator(
      '[data-testid="dedup-lane-out"] .gthumb',
    )

    // The first exclusion is allowed: three members can spare one. It moves
    // the picture under the cursor to the Stays separate lane.
    await duplicates.pressKey('x')
    await expect(separate).toHaveCount(1)
    expect(await duplicates.focusedStackSize()).toBe(SEED_COPIES)

    // X again acts on the same picture: the cursor stayed on it, so it goes
    // back rather than a second picture going out.
    await duplicates.pressKey('x')
    await expect(separate).toHaveCount(0)
    expect(await duplicates.focusedStackSize()).toBe(SEED_COPIES + 1)

    // Out again, then the cursor onto a picture still in the frame: leaving
    // that one out too is refused, and said out loud rather than dropped.
    await duplicates.pressKey('x')
    await expect(separate).toHaveCount(1)
    const stillIn = await duplicates.focusedRow
      .locator('[data-testid="dedup-lane-in"] .gnum')
      .first()
      .innerText()
    await duplicates.pressKey(stillIn.trim())
    await duplicates.pressKey('x')
    await expect(separate).toHaveCount(1)
    expect(await duplicates.focusedStackSize()).toBe(SEED_COPIES)
    await expect(duplicates.announcement).toContainText(
      'A stack needs at least two',
    )
  })

  test('C opens Compare on the focused group and Escape closes it', async ({
    duplicates,
  }) => {
    await duplicates.goto()
    await duplicates.pressKey('c')
    await expect(duplicates.compareDialog).toBeVisible()
    // Compare shows every candidate field by field; the row deliberately shows
    // none of those fields, which is why the second view exists at all.
    await expect(duplicates.compareCards).toHaveCount(SEED_COPIES + 1)

    await duplicates.page.keyboard.press('Escape')
    await expect(duplicates.compareDialog).toBeHidden()
  })

  // Issue #1009. The bar could not shrink (two nowrap flex groups at the
  // default `min-width: auto`), so the surplus left through the right edge and
  // took the last children in DOM order with it: Settings (in the title bar
  // since #2158), then the stats toggle, then undo, gone with no signifier
  // that anything was missing. The
  // ladder that was supposed to prevent it (docs/design/toolbar-responsive-
  // decisions.md) had rungs at 860/720/600 for content measuring ~1570px.
  //
  // This case is a BROWSER one because it has to be: jsdom evaluates neither
  // container queries nor layout, so no unit test can see the bug. Widths stop
  // at 800 deliberately — the shell's sidebar does not respond, so a narrower
  // window is a question about the sidebar rather than about this bar.
  test('the toolbar keeps its chrome at every width it is used at', async ({
    duplicates,
  }) => {
    await duplicates.goto()
    const page = duplicates.page

    for (const width of [1600, 1280, 1100, 960, 860, 800]) {
      await page.setViewportSize({ width, height: 900 })
      const fit = await page.evaluate(() => {
        const bar = document.querySelector('.dq-toolbar')
        const box = bar.getBoundingClientRect()
        const right = bar.querySelector('.dq-tb-right').getBoundingClientRect()
        const inside = (el) =>
          Boolean(el) && el.getBoundingClientRect().right <= box.right + 0.5
        // The left group's box can shrink while its children keep their width
        // and paint over the tail, so zero overflow is not enough on its own.
        const spill = [...bar.querySelectorAll('.dq-tb-left *')]
          .map((el) => el.getBoundingClientRect())
          .filter((b) => b.width > 0)
          .reduce((worst, b) => Math.max(worst, b.right - right.left), -Infinity)
        const size = bar.querySelector('.dq-size')
        // What the container query actually reads: the bar's CONTENT box, not
        // the window and not its border box. The bar's own insets are ~19px,
        // enough to put a rung boundary on the wrong side of a check.
        const pad = getComputedStyle(bar)
        const inline =
          bar.clientWidth -
          parseFloat(pad.paddingLeft) -
          parseFloat(pad.paddingRight)
        return {
          // The ladder's rungs are container widths, and the container is the
          // bar rather than the window — the sidebar takes the difference.
          bar: Math.round(inline),
          overflow: Math.round(bar.scrollWidth - bar.clientWidth),
          spill: Math.round(spill),
          stats: inside(bar.querySelector('.tb-stats-btn')),
          undo: inside(bar.querySelector('.uc-btn--undo')),
          size: Boolean(size) && size.getBoundingClientRect().width > 0,
        }
      })

      expect(fit.overflow, `bar overflows at ${width}px`).toBeLessThanOrEqual(1)
      expect(fit.spill, `left group paints over the tail at ${width}px`).toBeLessThanOrEqual(1)
      expect(fit.stats, `the stats toggle is off the bar at ${width}px`).toBe(true)
      expect(fit.undo, `undo is off the bar at ${width}px`).toBe(true)
      // The size slider is the one control on this bar that HIDES rather than
      // folds, so it is the one the ladder must not spend early: above its
      // rung it is still there. Asserted against the measured bar width, not
      // the window's, because that is what the container query reads.
      if (fit.bar > 1040) {
        expect(
          fit.size,
          `the size slider is gone with ${fit.bar}px of bar (rung is 1040)`,
        ).toBe(true)
      }
    }
  })

  // #4169: at the desktop app's minimum window (1024 px) with the inspector
  // open, a row is about 450 px wide. The button column kept its labels, the
  // middle column fell to about 15 px, and the "Stays separate" lane reached
  // 2 px with its heading drawn past it. Container queries and layout only
  // exist in a real browser, so this is the one place the 600 px step can be
  // proved.
  test('a row keeps both lanes in view at the minimum window with the inspector open', async ({
    duplicates,
  }) => {
    const page = duplicates.page
    await page.setViewportSize({ width: 1024, height: 900 })
    await duplicates.goto()
    const rail = page.locator('.dq-toolbar .tb-stats-btn')
    const wasOpen = (await rail.getAttribute('aria-pressed')) === 'true'
    if (!wasOpen) await rail.click()
    await expect(rail).toHaveAttribute('aria-pressed', 'true')

    try {
      // A real picture in each lane, not the "move here" placeholder. The
      // queue may still reload under the test (the scan it queued on open),
      // which puts the picture back, so the move is retried until it holds.
      const separate = duplicates.focusedRow.locator(
        '[data-testid="dedup-lane-out"] .gthumb',
      )
      await expect(async () => {
        if ((await separate.count()) === 0) await duplicates.pressKey('x')
        await expect(separate).toHaveCount(1, { timeout: 2_000 })
      }).toPass()
      // The case only means something on a row the narrow step applies to, and
      // the inspector may still be sliding in.
      await expect
        .poll(() => duplicates.focusedRow.evaluate((row) => row.clientWidth))
        .toBeLessThan(600)
      const fit = await duplicates.focusedRow.evaluate((row) => {
        const box = (el) => el.getBoundingClientRect()
        const lanes = ['in', 'out'].map((key) => {
          const lane = row.querySelector(`[data-testid="dedup-lane-${key}"]`)
          const l = box(lane)
          const h = box(lane.querySelector('.glh'))
          const strip = box(lane.querySelector('.gstrip'))
          // What a click in the middle of the lane's visible strip lands on.
          const hit = document.elementFromPoint(
            (Math.max(strip.left, l.left) + Math.min(strip.right, l.right)) / 2,
            (strip.top + strip.bottom) / 2,
          )
          return {
            width: Math.round(l.width),
            headInside: h.left >= l.left - 0.5 && h.right <= l.right + 0.5,
            hitsPicture: Boolean(hit?.closest('.gthumb')),
          }
        })
        const r = box(row)
        const buttons = [...row.querySelectorAll('.gact > button')].map((b) => ({
          width: Math.round(box(b).width),
          inside: box(b).right <= r.right + 0.5,
          name: b.getAttribute('aria-label'),
        }))
        const info = box(row.querySelector('.ginfo')).width
        return {
          overflow: Math.round(row.scrollWidth - row.clientWidth),
          info: Math.round(info),
          lanes,
          buttons,
        }
      })

      expect(fit.overflow, 'the row spills sideways').toBeLessThanOrEqual(1)
      expect(fit.info, 'the info column is above its floor').toBeLessThanOrEqual(150)
      for (const [i, lane] of fit.lanes.entries()) {
        expect(lane.width, `lane ${i} is under its floor`).toBeGreaterThanOrEqual(96)
        // Inside its own lane, so the two headings cannot overlap.
        expect(lane.headInside, `lane ${i} heading leaves its lane`).toBe(true)
        expect(lane.hitsPicture, `lane ${i} picture cannot be clicked`).toBe(true)
      }
      expect(fit.buttons.map((b) => b.name)).toEqual([
        'Stack 2',
        'Keep separate',
        'Compare all 3',
      ])
      for (const b of fit.buttons) {
        // Icon-only: one control height square, and still on the row.
        expect(b.width, `${b.name} is not icon-only`).toBe(28)
        expect(b.inside, `${b.name} is off the row`).toBe(true)
      }
    } finally {
      if (!wasOpen) await rail.click()
    }
  })

  test('Enter stacks the focused group, auto-advances and moves the badge', async ({
    duplicates,
    apiContext,
  }) => {
    const target = seeded.signatures[0]
    const before = await unresolvedGroups(apiContext)
    await duplicates.goto()
    // The sidebar shows PRESENCE, not a number: the count moved with the tier
    // gate, so it was retired for a dot. The numbers live in the queue header.
    await expect(duplicates.sidebarDot).toBeVisible()

    const memberIds = await duplicates
      .focusedCandidates()
      .evaluateAll((nodes) =>
        nodes
          .map((n) => n.querySelector('img')?.getAttribute('src') || '')
          .map((src) => Number((src.match(/thumbnails\/(\d+)/) || [])[1]))
          .filter(Boolean),
      )
    expect(memberIds.length).toBe(SEED_COPIES + 1)

    await duplicates.pressKey('Enter')

    // Auto-advance: the row is gone and the cursor has landed on the next open
    // group without a further keystroke.
    await expect(duplicates.row(target)).toHaveCount(0)
    await expect(duplicates.rows).toHaveCount(SEED_GROUPS - 1)
    await expect(duplicates.row(seeded.signatures[1])).toHaveClass(
      /grow--focus/,
    )

    // Server truth, not just a row that vanished: every member now sits in one
    // stack, and the group is out of the queue for good. An unstacked picture
    // answers `{ stack_id: null, picture_ids: [] }` here, so a real stack is
    // the one shape that can satisfy this.
    const stackRes = await apiContext.get(
      `/api/v1/pictures/${memberIds[0]}/stack`,
    )
    expect(stackRes.ok()).toBeTruthy()
    const stack = await stackRes.json()
    expect(stack.id).toBeTruthy()
    expect(stack.picture_ids).toEqual(expect.arrayContaining(memberIds))
    expect(await queuedSignatures(apiContext)).not.toContain(target)

    // The counts are reconciled from POST /dedup/counts after the verdict, not
    // inferred from a WebSocket event; groups remain, so the dot stays.
    expect(await unresolvedGroups(apiContext)).toBe(before - 1)
    await expect(duplicates.sidebarDot).toBeVisible()
  })

  test('S keeps the focused group separate and it stops being offered', async ({
    duplicates,
    apiContext,
  }) => {
    const target = seeded.signatures[1]
    const before = await unresolvedGroups(apiContext)
    await duplicates.goto()
    await expect(duplicates.row(target)).toHaveClass(/grow--focus/)

    await duplicates.pressKey('s')

    await expect(duplicates.row(target)).toHaveCount(0)
    await expect(duplicates.row(seeded.signatures[2])).toHaveClass(
      /grow--focus/,
    )
    expect(await queuedSignatures(apiContext)).not.toContain(target)

    // A keep-separate mutates no picture row, so it raises no WebSocket event.
    // The dot can only be right here because the verdict refetches the counts
    // itself — this is the assertion that pins that fix.
    expect(await unresolvedGroups(apiContext)).toBe(before - 1)
    await expect(duplicates.sidebarDot).toBeVisible()
  })

  test('working the last group through lands on the done state', async ({
    duplicates,
  }) => {
    await duplicates.goto()
    await expect(duplicates.rows).toHaveCount(1)
    await duplicates.pressKey('Enter')
    await expect(duplicates.doneState).toBeVisible()
    await expect(duplicates.doneState).toContainText('Queue clear')
    // The done state has to be true when it is shown: no picture is deleted, so
    // it says so rather than implying the copies went somewhere.
    await expect(duplicates.doneState).toContainText(
      'Every picture is still in your library',
    )
    // Nothing left to review in ANY tier, so the presence dot goes with it.
    await expect(duplicates.sidebarDot).toHaveCount(0)
  })
})
