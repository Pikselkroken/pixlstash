// The import receipt's countdown: a landed receipt leaves by itself, pauses
// while it is being read, and stays once it was used or reports files the
// server could not read.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { nextTick } from "vue";

import ArrivingTiles from "./ArrivingTiles.vue";
import { useImportArrivalsStore } from "../../stores/useImportArrivalsStore";
import { useTasksStore } from "../../stores/useTasksStore";

const DWELL = 8000;
const BUTTON = { template: "<button type=\"button\"><slot /></button>" };

let wrapper = null;

beforeEach(() => {
  vi.useFakeTimers();
  setActivePinia(createPinia());
  URL.createObjectURL = vi.fn(() => null);
  URL.revokeObjectURL = vi.fn();
});

afterEach(() => {
  wrapper?.unmount();
  wrapper = null;
  vi.useRealTimers();
});

function landed(store, id, outcome = "duplicate") {
  const keys = store.begin(id, [new File(["x"], `${id}.png`)]);
  store.markChecking(id);
  store.applyOutcomes(id, [{ key: keys[0], outcome, picture_id: 7 }]);
  store.land(id);
}

async function mountTiles() {
  wrapper = mount(ArrivingTiles, {
    global: { stubs: { VIcon: true, AppBarButton: BUTTON } },
  });
  await nextTick();
  return wrapper;
}

const ids = (store) => store.runs.map((run) => run.id);

describe("ArrivingTiles receipt countdown", () => {
  it("drains and dismisses a landed receipt", async () => {
    const store = useImportArrivalsStore();
    landed(store, "r1", "new");
    await mountTiles();

    expect(wrapper.find('[data-testid="arriving-countdown"]').exists()).toBe(
      true,
    );
    vi.advanceTimersByTime(DWELL - 1);
    expect(ids(store)).toEqual(["r1"]);
    vi.advanceTimersByTime(1);
    expect(ids(store)).toEqual([]);
  });

  it("never counts down while the import is still running", async () => {
    const store = useImportArrivalsStore();
    store.begin("r1", [new File(["x"], "a.png")]);
    await mountTiles();

    expect(wrapper.find('[data-testid="arriving-countdown"]').exists()).toBe(
      false,
    );
    vi.advanceTimersByTime(DWELL * 3);
    expect(ids(store)).toEqual(["r1"]);
  });

  it("pauses while hovered and resumes from where it stopped", async () => {
    const store = useImportArrivalsStore();
    landed(store, "r1", "new");
    await mountTiles();
    const section = wrapper.find('[data-arriving-run="r1"]');

    vi.advanceTimersByTime(DWELL - 1000);
    await section.trigger("mouseenter");
    expect(
      wrapper.find(".arr-countdown").classes("arr-countdown--paused"),
    ).toBe(true);
    vi.advanceTimersByTime(DWELL * 3);
    expect(ids(store)).toEqual(["r1"]);

    await section.trigger("mouseleave");
    vi.advanceTimersByTime(999);
    expect(ids(store)).toEqual(["r1"]);
    vi.advanceTimersByTime(1);
    expect(ids(store)).toEqual([]);
  });

  it("restarts the bar where the timer stopped", async () => {
    const store = useImportArrivalsStore();
    landed(store, "r1", "new");
    await mountTiles();
    const bar = () => wrapper.find(".arr-countdown i").attributes("style");
    expect(bar()).toContain("animation-delay: 0ms");

    vi.advanceTimersByTime(3000);
    await wrapper.find('[data-arriving-run="r1"]').trigger("mouseenter");
    expect(bar()).toContain("animation-delay: -3000ms");
  });

  it("pauses while focus is inside, not while it moves within", async () => {
    const store = useImportArrivalsStore();
    landed(store, "r1", "new");
    await mountTiles();
    const section = wrapper.find('[data-arriving-run="r1"]');
    const inner = section.find(".arr-band").element;

    await section.trigger("focusin");
    await section.trigger("focusout", { relatedTarget: inner });
    vi.advanceTimersByTime(DWELL * 3);
    expect(ids(store)).toEqual(["r1"]);

    await section.trigger("focusout", { relatedTarget: null });
    vi.advanceTimersByTime(DWELL);
    expect(ids(store)).toEqual([]);
  });

  it("pauses while the tab is hidden", async () => {
    const store = useImportArrivalsStore();
    landed(store, "r1", "new");
    await mountTiles();
    const hidden = vi.spyOn(document, "hidden", "get");

    hidden.mockReturnValue(true);
    document.dispatchEvent(new Event("visibilitychange"));
    vi.advanceTimersByTime(DWELL * 3);
    expect(ids(store)).toEqual(["r1"]);

    hidden.mockReturnValue(false);
    document.dispatchEvent(new Event("visibilitychange"));
    vi.advanceTimersByTime(DWELL);
    expect(ids(store)).toEqual([]);
    hidden.mockRestore();
  });

  it("stays once its hidden tiles were shown", async () => {
    const store = useImportArrivalsStore();
    const files = Array.from(
      { length: 4 },
      (_, i) => new File(["x"], `p${i}.png`),
    );
    store.begin("r1", files);
    store.land("r1");
    wrapper = mount(ArrivingTiles, {
      props: { columns: 1 },
      global: { stubs: { VIcon: true, AppBarButton: BUTTON } },
    });
    await nextTick();

    await wrapper.find("button.arr-more").trigger("click");
    vi.advanceTimersByTime(DWELL * 3);
    expect(ids(store)).toEqual(["r1"]);
  });

  it("stays once a chip was used, even toggled back off", async () => {
    const store = useImportArrivalsStore();
    landed(store, "r1", "duplicate");
    await mountTiles();

    const chip = wrapper.find("button.arr-chip");
    await chip.trigger("click");
    await chip.trigger("click");
    expect(wrapper.find('[data-testid="arriving-countdown"]').exists()).toBe(
      false,
    );
    vi.advanceTimersByTime(DWELL * 3);
    expect(ids(store)).toEqual(["r1"]);
  });

  it("stays when the server could not read a file", async () => {
    const store = useImportArrivalsStore();
    landed(store, "r1", "failed");
    await mountTiles();

    vi.advanceTimersByTime(DWELL * 3);
    expect(ids(store)).toEqual(["r1"]);
  });
});

describe("ArrivingTiles fold caret", () => {
  it("folds a run to its band and back", async () => {
    const store = useImportArrivalsStore();
    store.begin("r1", [new File(["x"], "a.png")], { bytesTotal: 10 });
    await mountTiles();

    const caret = wrapper.find('[data-testid="arriving-fold"]');
    const shown = () =>
      wrapper.find('[data-testid="arriving-body"]').element.style.display !==
      "none";
    expect(caret.attributes("aria-expanded")).toBe("true");
    expect(shown()).toBe(true);

    await caret.trigger("click");
    expect(caret.attributes("aria-expanded")).toBe("false");
    expect(shown()).toBe(false);
    // The band keeps the stage, the progress bar and Cancel.
    expect(wrapper.find(".arr-what").text()).toBe("Importing");
    expect(wrapper.find(".arr-track").exists()).toBe(true);
    expect(wrapper.text()).toContain("Cancel");

    await caret.trigger("click");
    expect(shown()).toBe(true);
  });
});

describe("ArrivingTiles cancel while checking", () => {
  it("offers Cancel, then says it is stopping", async () => {
    const store = useImportArrivalsStore();
    const tasks = useTasksStore();
    const abort = vi.fn(() => store.markStopping("r1"));
    tasks.registerImportAbort("r1", abort);
    store.begin("r1", [new File(["x"], "a.png")]);
    store.markChecking("r1");
    await mountTiles();

    const cancel = () =>
      wrapper.findAll("button").find((b) => /Cancel|Stopping/.test(b.text()));
    expect(cancel().text()).toBe("Cancel");
    await cancel().trigger("click");
    expect(abort).toHaveBeenCalledTimes(1);
    expect(cancel().text()).toBe("Stopping…");
    expect(cancel().attributes("disabled")).toBeDefined();
  });

  it("lands with only what arrived, and says the rest was not imported", async () => {
    const store = useImportArrivalsStore();
    const keys = store.begin("r1", [
      new File(["x"], "a.png"),
      new File(["y"], "b.png"),
    ]);
    store.markChecking("r1");
    store.applyOutcomes("r1", [{ key: keys[0], outcome: "new" }]);
    store.land("r1", { cancelled: 1 });
    await mountTiles();

    const states = wrapper
      .findAll("[data-arriving-state]")
      .map((t) => t.attributes("data-arriving-state"));
    expect(states).toEqual(["landed"]);
    expect(wrapper.text()).toContain("1 file not imported, stopped");
    expect(wrapper.text()).not.toContain("Cancel");
  });
});

describe("ArrivingTiles upload note", () => {
  it("asks a browser to keep its tab open", async () => {
    const store = useImportArrivalsStore();
    store.begin("r1", [new File(["x"], "a.png")]);
    await mountTiles();
    expect(wrapper.find(".arr-note").text()).toBe(
      "Keep this tab open until the files are copied in",
    );
  });

  it("says nothing about tabs in the desktop app", async () => {
    window.pixlstashDesktop = {};
    try {
      const store = useImportArrivalsStore();
      store.begin("r1", [new File(["x"], "a.png")]);
      await mountTiles();
      expect(wrapper.find(".arr-what").text()).toBe("Importing");
      expect(wrapper.find(".arr-note").exists()).toBe(false);
    } finally {
      delete window.pixlstashDesktop;
    }
  });
});

describe("ArrivingTiles failed tiles", () => {
  // A file the server could not read, whose preview the browser can still
  // draw: a truncated JPEG.
  async function failedWithPreview(name = "truncated.jpg") {
    URL.createObjectURL = vi.fn(() => `blob:${name}`);
    const store = useImportArrivalsStore();
    const keys = store.begin("r1", [new File(["x"], name)]);
    store.markChecking("r1");
    store.applyOutcomes("r1", [{ key: keys[0], outcome: "failed" }]);
    await mountTiles();
    return wrapper.find('[data-arriving-state="failed"]');
  }

  it("names the file over a preview", async () => {
    const tile = await failedWithPreview();

    expect(tile.find("img").exists()).toBe(true);
    expect(tile.find(".arr-strip").text()).toContain("truncated.jpg");
    expect(tile.find(".arr-strip").text()).toContain("Could not be read");
  });

  it("says it once when the preview cannot be drawn either", async () => {
    const tile = await failedWithPreview("text.png");
    await tile.find("img").trigger("error");

    expect(tile.find("img").exists()).toBe(false);
    expect(tile.text().match(/Could not be read/g)).toHaveLength(1);
    expect(tile.find(".arr-named").text()).toContain("text.png");
    // A long name is cut off on the tile, so its title holds all of it.
    expect(tile.find(".arr-fn").attributes("title")).toBe("text.png");
  });

  it("keeps each strip line whole in its title for a narrow tile", async () => {
    const tile = await failedWithPreview("a-long-name-that-is-cut.jpg");

    const lines = tile.findAll(".arr-strip [title]");
    expect(lines.map((line) => line.attributes("title"))).toEqual([
      "a-long-name-that-is-cut.jpg",
      "Could not be read",
    ]);
  });
});
