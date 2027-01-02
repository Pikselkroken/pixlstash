// The sidebar while it is closed: a narrow window (under 790px) and the
// auto-hide setting both slide it off screen but keep it mounted.
import { test, expect } from "../fixtures/test.js";

const NARROW = { width: 760, height: 800 };
const shell = (page) => page.locator(".sidebar-shell");
const handle = (page) => page.getByRole("button", { name: "Show sidebar" });
const focusInSidebar = (page) =>
  page.evaluate(() => !!document.activeElement?.closest(".sidebar-shell"));

/** Tab until `done` says so; true when it did within `limit` presses. */
async function tabUntil(page, done, limit = 60) {
  for (let i = 0; i < limit; i += 1) {
    await page.keyboard.press("Tab");
    if (await done()) return true;
  }
  return false;
}

for (const path of ["/models", "/workflows", "/studio", "/guide", "/moves"]) {
  test(`a narrow window can open the sidebar on ${path}`, async ({ page }) => {
    await page.setViewportSize(NARROW);
    await page.goto(path);
    await expect(shell(page)).not.toBeInViewport();
    // Not hover(): the handle goes away under the pointer, and it would retry.
    const box = await handle(page).boundingBox();
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await expect(shell(page)).toBeInViewport({ ratio: 1 });
  });
}

test.describe("on a touch screen", () => {
  test.use({ hasTouch: true });

  test("a tap on the handle opens the sidebar and leaves it open", async ({
    page,
  }) => {
    await page.setViewportSize(NARROW);
    await page.goto("/models");
    await handle(page).tap();
    await expect(shell(page)).toBeInViewport({ ratio: 1 });
    await page.waitForTimeout(500);
    await expect(shell(page)).toBeInViewport({ ratio: 1 });
  });
});

test("a narrow grid opens the sidebar from its toolbar, with no second handle", async ({
  page,
  grid,
}) => {
  await page.setViewportSize(NARROW);
  await grid.goto();
  await expect(handle(page)).toHaveCount(0);
  await page.locator(".tb-mobile-nav").click();
  await expect(shell(page)).toBeInViewport({ ratio: 1 });
});

test("Tab skips the closed sidebar, and the keyboard can open and close it", async ({
  page,
}) => {
  await page.setViewportSize(NARROW);
  await page.goto("/models");
  await expect(page.locator(".shelf-body")).toBeVisible();

  let strayed = false;
  const onHandle = () =>
    handle(page).evaluate((el) => el === document.activeElement);
  expect(
    await tabUntil(page, async () => {
      strayed ||= await focusInSidebar(page);
      return onHandle();
    }),
    "Tab reaches the handle",
  ).toBe(true);
  for (let i = 0; i < 5; i += 1) {
    await page.keyboard.press("Tab");
    strayed ||= await focusInSidebar(page);
  }
  expect(strayed, "focus went into the closed sidebar").toBe(false);

  await handle(page).focus();
  await page.keyboard.press("Enter");
  await expect(shell(page)).toBeInViewport({ ratio: 1 });
  await page.keyboard.press("Tab");
  expect(await focusInSidebar(page)).toBe(true);

  await page.keyboard.press("Escape");
  await expect(handle(page)).toBeFocused();
  await expect(shell(page)).not.toBeInViewport();
});

test("the auto-hide sidebar stays while a search is typed in it", async ({
  page,
  grid,
  sidebar,
}) => {
  await page.setViewportSize(NARROW);
  await grid.goto();
  await page.locator(".tb-mobile-nav").click();
  const field = sidebar.find;
  await field.click();
  await page.mouse.move(NARROW.width - 20, 400);
  await page.keyboard.type("wal");
  await expect(field).toHaveValue("wal");
  await expect(shell(page)).toBeInViewport({ ratio: 1 });
});
