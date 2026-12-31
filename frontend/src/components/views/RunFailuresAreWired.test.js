// A failed run is shown on its workflow through three lines of wiring that no
// component test can see missing: the socket's event reaching the store, the
// store's entry reaching the card, and a part-queued batch's reason reaching a
// notice (#1839). Asserted against the SOURCE, as LightboxSignalsAreWired does:
// each is a line of template or a call in `App.vue`, and mounting the app to
// check one binding would cost more than the bug does.

import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const read = (relative) =>
  readFileSync(fileURLToPath(new URL(relative, import.meta.url)), "utf8");

const app = read("../../App.vue");
const view = read("./WorkflowsView.vue");
const grid = read("./ImageGrid.vue");

describe("a failed run reaches its workflow", () => {
  it("is read off every plugin_progress event, on every view", () => {
    expect(app).toMatch(
      /watch\(\s*\(\) => wsStore\.wsPluginProgress,[\s\S]{0,400}runDialogStore\.runEvent\(wrapped\?\.payload\)/,
    );
    // And told as a notice whatever view is up: no view owns a run, so there
    // is no mounted runner to ask first.
    expect(app).not.toMatch(/hasRunner/);
    const watcher = app.slice(app.indexOf("runDialogStore.runEvent("));
    expect(watcher).toMatch(/^[^\n]*\n\s*if \(!failure\) return;/);
  });

  // No view owns a run (#1862). The grid only reads the runs a popup started,
  // for its lightbox, and the Workflows view reads none.
  it("leaves the grid to follow a started run for its lightbox only", () => {
    expect(grid).toMatch(
      /watch\(\s*\(\) => runDialogStore\.startedRun,\s*\(run\) => \{\s*if \(run\) followComfyuiRun\(run\);/,
    );
    expect(grid).toMatch(/:comfyuiProgress="comfyuiProgress"/);
    expect(app).toMatch(/function onRunStarted\([^)]*\) \{\s*tasksStore\.nudge\(\);/);
    for (const source of [grid, view]) {
      expect(source).not.toMatch(/ComfyUiRunner|attachRunner|new WebSocket/);
    }
  });

  // A training run's progress is its row in the Tasks tab, not the grid's
  // overlay, and its events return before the overlay's hide timer is touched.
  it("leaves AI Toolkit progress out of the grid's plugin overlay", () => {
    expect(grid).toMatch(
      /if \(String\(payload\.plugin \|\| ""\)\.toLowerCase\(\) === "ai-toolkit"\) return;\s*\n\s*if \(pluginProgressHideTimer\)/,
    );
  });

  it("is handed to the workflow's card", () => {
    expect(view).toMatch(
      /<WorkflowCard[^>]*:run-failure="runDialog\.failures\[entry\.card\.id\] \?\? null"/,
    );
  });

  // The Studio's cards count a scene's shoots and takes, and nothing else tells
  // them that a run ended while the scene itself is closed.
  it("reads the Studio's cards again when a run ends, well or not", () => {
    const watcher = app.slice(app.indexOf("// A shoot that ended was filed"));
    expect(watcher).toMatch(
      /^[^\n]*\n[^\n]*\nwatch\(\s*\(\) => wsStore\.wsPluginProgress,[\s\S]{0,240}if \(!\["completed", "failed"\]\.includes\(payload\.status\)\) return;\s*if \(isStudioView\.value\) studioStore\.refreshSoon\(\);/,
    );
  });

  it("raises a part-queued batch's reason as a notice", () => {
    expect(app).toMatch(/function onRunStarted\(\{[^}]*error = ""[^}]*\}/);
    expect(app).toMatch(/if \(error\) \{\s*noticeStore\.error\(/);
  });

  // The Edit tab tells the runs that were queued and never hears that others
  // were refused, so the notice must not sit behind its early return.
  it("says so for a popup opened from the Edit tab too", () => {
    const body = app.slice(app.indexOf("function onRunStarted("));
    const notice = body.indexOf("if (error) {");
    const editTabReturn = body.indexOf("runDialogStore.source?.fromEditTab");
    expect(notice).toBeGreaterThan(0);
    expect(editTabReturn).toBeGreaterThan(notice);
  });
});
