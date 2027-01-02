// The lightbox's focused layout (design "Lightbox tools live in the inspector
// tab"): the toolbar keeps navigation, filing and view; boxes are drawn only
// while asked about; full screen is the real one, left by Esc first; the
// brush's size steps with − and +.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { useSidebarStore } from "../../stores/useSidebarStore";

import { isReadOnly } from "../../utils/apiClient";
import Lightbox from "./Lightbox.vue";
import SkinDetailSection from "../skinDetail/SkinDetailSection.vue";

enableAutoUnmount(afterEach);

const getMock = vi.fn(async (url) => {
  if (typeof url === "string" && url.includes("/workflow")) {
    const e = new Error("no workflow");
    e.response = { status: 404 };
    throw e;
  }
  if (typeof url === "string" && url.includes("/faces")) {
    return { data: [{ id: 41, bbox: [100, 100, 300, 200], frame_index: 0 }] };
  }
  if (typeof url === "string" && url.includes("/detections")) {
    return {
      data: [{ label: "dragon", bbox: [400, 400, 800, 800], frame_index: 0 }],
    };
  }
  return { data: [] };
});

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
    onSessionReset: () => () => {},
    sessionContext: { value: null },
    apiClient: { get: (...a) => getMock(...a), post: vi.fn(), delete: vi.fn() },
    appendShareToken: (u) => u,
    isReadOnly: ref(false),
    setRequestClientId: vi.fn(),
  };
});

const STUBS = {
  RailTags: {
    name: "RailTags",
    props: ["boxedTags"],
    template:
      '<div><slot name="lead" /><div class="tags-stub" /><slot name="sections" /></div>',
  },
  LightboxFilmstrip: true,
  // Closing the lightbox ends an edit and resets the copy state through it.
  LightboxDescriptionPanel: {
    setup(_props, { expose }) {
      expose({ cancelEditDescription: vi.fn(), resetCopyState: vi.fn() });
      return {};
    },
    template: "<div />",
  },
  LightboxEditPanel: true,
  AddToEntityControl: true,
  CharacterEditor: true,
  StarRatingOverlay: true,
  PluginParametersUI: true,
  LightboxActionReceipt: true,
  "v-icon": true,
  // Drawn open, so a menu's rows can be found and pressed.
  "v-menu": {
    template: "<div><slot name='activator' :props='{}' /><slot /></div>",
  },
  "v-tooltip": true,
};

const flush = () => new Promise((r) => setTimeout(r, 0));

async function openMeasured(stubs = {}) {
  const wrapper = mount(Lightbox, {
    props: {
      open: false,
      initialImageId: 7,
      allImages: [
        { id: 7, format: "jpg", tags: [] },
        { id: 8, format: "jpg", tags: [] },
      ],
      backendUrl: "http://test",
      tagUpdate: { key: 0, pictureIds: [] },
      descriptionUpdate: { key: 0, pictureIds: [] },
      smartScoreUpdate: { key: 0, pictureIds: [] },
    },
    global: { stubs: { ...STUBS, ...stubs } },
    attachTo: document.body,
  });
  await wrapper.setProps({ open: true });
  await flush();
  await flush();
  // An 800×600 stage over a 1600×1200 original: fit 0.5, no letterbox.
  const canvasEl = wrapper.find(".lightbox-canvas").element;
  for (const [prop, value] of [
    ["clientWidth", 800],
    ["clientHeight", 600],
  ]) {
    Object.defineProperty(canvasEl, prop, { configurable: true, value });
  }
  const rect = () => ({
    left: 0,
    top: 0,
    right: 800,
    bottom: 600,
    width: 800,
    height: 600,
  });
  canvasEl.getBoundingClientRect = rect;
  wrapper.find(".lightbox-media-inner").element.getBoundingClientRect = rect;
  const img = wrapper.find(".lightbox-img");
  img.element.getBoundingClientRect = rect;
  for (const [prop, value] of [
    ["naturalWidth", 1600],
    ["naturalHeight", 1200],
    ["clientWidth", 800],
    ["clientHeight", 600],
  ]) {
    Object.defineProperty(img.element, prop, { configurable: true, value });
  }
  await img.trigger("load");
  await flush();
  return wrapper;
}

function press(key, init = {}, type = "keydown") {
  const event = new KeyboardEvent(type, {
    key,
    bubbles: true,
    cancelable: true,
    ...init,
  });
  (init.target ?? window).dispatchEvent(event);
  return event;
}

/** The boxes actually drawn: the rest are in the DOM but `display: none`. */
const shownBoxes = (wrapper) =>
  wrapper
    .findAll(".face-bbox-overlay")
    .filter((box) => !(box.attributes("style") || "").includes("display: none"))
    .map((box) => box.find(".face-bbox-label").text());

let fullscreenElement = null;

beforeEach(() => {
  setActivePinia(createPinia());
  useSidebarStore().lightboxRailOpen = true;
  // jsdom has no Fullscreen API: a stand-in that answers as a browser does.
  fullscreenElement = null;
  Object.defineProperty(document, "fullscreenElement", {
    configurable: true,
    get: () => fullscreenElement,
  });
  document.documentElement.requestFullscreen = vi.fn(async () => {
    fullscreenElement = document.documentElement;
    document.dispatchEvent(new Event("fullscreenchange"));
  });
  document.exitFullscreen = vi.fn(async () => {
    fullscreenElement = null;
    document.dispatchEvent(new Event("fullscreenchange"));
  });
});

afterEach(() => {
  vi.useRealTimers();
});

describe("X, Q and R under a comparison on the Edit tab (#3898)", () => {
  it("do nothing: the tools are out of reach, so X must not delete", async () => {
    const wrapper = await openMeasured();
    press("e");
    await flush();
    wrapper.vm.compare = { resultId: "7", beforeSrc: "b.jpg", beforeId: "8" };
    await flush();
    expect(wrapper.vm.paintActive).toBe(true);
    expect(wrapper.vm.compareShown).toBe(true);
    for (const key of ["x", "q", "r"]) press(key);
    expect(wrapper.emitted("delete-picture")).toBeUndefined();
  });
});

describe("the Skin pane's Apply", () => {
  it("has a foot outside the Edit tab's scroll area, only while Skin is chosen", async () => {
    const wrapper = await openMeasured({
      LightboxEditPanel: { template: "<div class='edit-pane'><slot name='skin' /></div>" },
      SkinDetailSection: true,
    });
    wrapper.vm.sidebarTab = "edit";
    await flush();
    expect(wrapper.find(".lightbox-skin-foot").exists()).toBe(false);
    wrapper.vm.editWhat = "skin";
    await flush();
    const foot = wrapper.get(".lightbox-skin-foot").element;
    expect(foot.closest(".edit-pane")).toBe(null);
    expect(wrapper.findComponent(SkinDetailSection).props("foot")).toBe(foot);

    // Apply opens the comparison on Info, so the keyboard goes to the picture and not to nowhere.
    const apply = foot.appendChild(document.createElement("button"));
    apply.focus();
    expect(document.activeElement).toBe(apply);
    wrapper.vm.openCompare({ before: 1, after: 2 });
    expect(document.activeElement).toBe(wrapper.vm.lightboxCanvasRef);
  });
});

describe("the lightbox toolbar is navigation, filing and view", () => {
  it("leaves the picture's tools to the inspector", async () => {
    const wrapper = await openMeasured();
    const bar = wrapper.find(".lightbox-topbar");
    for (const gone of [
      '[aria-label="Face boxes"]',
      '[aria-label="Draw a face box"]',
      '[aria-keyshortcuts="["]',
      '[data-testid="lightbox-upscale"]',
      ".lightbox-comfy-activator",
    ]) {
      expect(bar.find(gone).exists(), gone).toBe(false);
    }
    expect(bar.find(".lightbox-segmentation-btn").exists()).toBe(true);
    expect(bar.find(".zoom-btn").exists()).toBe(true);
    expect(bar.find(".lightbox-fullscreen-btn").exists()).toBe(true);
  });

  // The bar shows a tool only while it can act on the picture; the ⋯ has them
  // all, so nothing is lost with a button.
  it("shows Compare only while the filmstrip holds a pair", async () => {
    const wrapper = await openMeasured();
    const compare = () => wrapper.find(".lightbox-topbar .lightbox-compare-btn");
    expect(compare().exists()).toBe(false);
    wrapper.vm.filmstripPicks = ["7", "8"];
    await flush();
    expect(compare().exists()).toBe(true);
    compare().element.focus();
    await compare().trigger("click");
    await flush();
    await flush();
    expect(compare().exists()).toBe(false);
    expect(document.activeElement).toBe(
      wrapper.find(".lightbox-canvas").element,
    );
  });

  it("offers Set and Project on every picture, greyed with why on a stacked one", async () => {
    const wrapper = await openMeasured({
      // Both sit inside their tooltip's activator slot.
      "v-tooltip": { template: "<div><slot name='activator' :props='{}' /></div>" },
    });
    const groupings = () =>
      wrapper.findAll(
        ".lightbox-topbar add-to-entity-control-stub[type='set'], .lightbox-topbar add-to-entity-control-stub[type='project']",
      );
    expect(groupings()).toHaveLength(2);
    for (const control of groupings()) {
      expect(control.attributes("disabled")).toBe("false");
    }
    wrapper.vm.image.stackCount = 3;
    await flush();
    expect(groupings()).toHaveLength(2);
    for (const control of groupings()) {
      expect(control.attributes("disabled")).toBe("true");
    }
  });
});

// The open rail takes 288px from the bar. The bar used to scroll sideways as a
// whole, with no scrollbar, so the rail toggle and undo scrolled off its end
// at the default window. jsdom evaluates no container query, so the mounted
// tests hold the DOM contract and the last one holds the CSS halves together.
describe("the lightbox toolbar on a narrow column", () => {
  const openMenu = async (wrapper) => {
    await wrapper.find(".lightbox-overflow .tbo-trigger").trigger("click");
    await flush();
  };

  it("keeps the ⋯, undo and the rail toggle outside the scrolling tools", async () => {
    const wrapper = await openMeasured();
    const bar = wrapper.find(".lightbox-topbar");
    const tools = bar.find(".lightbox-topbar-tools");
    expect(tools.exists()).toBe(true);
    expect(tools.find(".lightbox-back").exists()).toBe(true);
    expect(tools.find(".lightbox-segmentation-btn").exists()).toBe(true);
    for (const kept of [".tb-stats-btn", ".uc-btn--undo", ".tbo-trigger"]) {
      expect(bar.find(kept).exists(), kept).toBe(true);
      expect(tools.find(kept).exists(), kept).toBe(false);
    }
  });

  it("gives each view tool a row in the ⋯ that does what its button does", async () => {
    const wrapper = await openMeasured();
    await openMenu(wrapper);
    const panel = wrapper.find(".lightbox-overflow .tbo-panel");
    const labels = panel
      .findAll(".ctx-item .ctx-label-text")
      .map((label) => label.text());
    expect(labels).toEqual([
      "Segmentation boxes",
      "Compare the two pictures picked",
    ]);
    const button = wrapper.find(".lightbox-segmentation-btn");
    const row = panel.find(".lightbox-overflow-segmentation");
    expect(row.attributes("aria-checked")).toBe(
      button.attributes("aria-pressed"),
    );
    await row.trigger("click");
    await flush();
    expect(button.attributes("aria-pressed")).toBe("true");
    expect(wrapper.find(".lightbox-overflow .tbo-panel").exists()).toBe(false);

    await openMenu(wrapper);
    const compare = wrapper.find(".lightbox-overflow-compare");
    expect(compare.attributes("aria-disabled")).toBe("true");
    await compare.trigger("click");
    await flush();
    // Nothing picked: the row stays put, greyed.
    expect(wrapper.find(".lightbox-overflow .tbo-panel").exists()).toBe(true);
    // Full screen is always on the bar, so the ⋯ does not repeat it.
    expect(wrapper.find(".lightbox-overflow .tbo-panel").text()).not.toContain(
      "Full screen",
    );
  });

  it("leaves focus on the ⋯ after its Compare row, since the ⋯ stays", async () => {
    const wrapper = await openMeasured();
    wrapper.vm.filmstripPicks = ["7", "8"];
    await flush();
    await openMenu(wrapper);
    await wrapper.find(".lightbox-overflow-compare").trigger("click");
    await flush();
    await flush();
    expect(wrapper.vm.filmstripPicks).toEqual([]);
    expect(document.activeElement).toBe(
      wrapper.find(".lightbox-overflow .tbo-trigger").element,
    );
  });

  it("moves between the ⋯ rows with the arrows, not between pictures", async () => {
    const wrapper = await openMeasured();
    const before = wrapper.find(".lightbox-position").text();
    await openMenu(wrapper);
    const rows = wrapper.findAll(".lightbox-overflow .ctx-item");
    expect(document.activeElement).toBe(rows[0].element);
    // With a pair picked both rows are live, so the arrow moves to Compare.
    wrapper.vm.filmstripPicks = ["7", "8"];
    await flush();
    press("ArrowDown", { target: rows[0].element });
    await flush();
    expect(document.activeElement).toBe(rows[1].element);
    expect(wrapper.find(".lightbox-position").text()).toBe(before);
  });

  it("gives Escape back to the lightbox once the ⋯ menu is closed", async () => {
    const wrapper = await openMeasured();
    await openMenu(wrapper);
    const row = wrapper.find(".lightbox-overflow .ctx-item").element;
    press("Escape", { target: row });
    await flush();
    expect(wrapper.find(".lightbox-overflow .tbo-panel").exists()).toBe(false);
    expect(wrapper.emitted("close")).toBeUndefined();

    const trigger = wrapper.find(".lightbox-overflow .tbo-trigger").element;
    expect(document.activeElement).toBe(trigger);
    press("Escape", { target: trigger });
    await flush();
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("hides each folded button in the rung that shows the ⋯", async () => {
    const { readFileSync } = await import("node:fs");
    const css = readFileSync(
      `${process.cwd()}/src/components/views/Lightbox.css`,
      "utf8",
    );
    const block = (selector) => {
      const start = css.indexOf(`${selector} {`);
      expect(start, selector).toBeGreaterThanOrEqual(0);
      return css.slice(start, css.indexOf("\n}", start));
    };
    // The shrink chain: the bar never scrolls, its tools do.
    expect(block("\n.lightbox-topbar")).not.toMatch(/overflow/);
    expect(block(".lightbox-topbar-tools")).toMatch(/min-width: 0;/);
    expect(block(".lightbox-topbar-tools")).toMatch(/overflow-x: auto;/);
    const rung = block("@container lbbar (max-width: 820px)");
    for (const folded of [
      // With the bar's class: the button's own loses to App.css's `.bar-btn`.
      ".lightbox-topbar .lightbox-segmentation-btn",
      ".lightbox-topbar .lightbox-compare-btn",
    ]) {
      expect(rung, folded).toContain(folded);
    }
    expect(block("\n.lightbox-overflow")).toMatch(/display: none;/);
    expect(rung).toContain(".lightbox-topbar .lightbox-overflow {");
  });

  it("keeps Full screen in sight: outside the scroller, and never folded", async () => {
    const wrapper = await openMeasured();
    const button = wrapper.find(".lightbox-topbar .lightbox-fullscreen-btn");
    expect(button.element.closest(".lightbox-topbar-tools")).toBeNull();
    await button.trigger("click");
    expect(document.documentElement.requestFullscreen).toHaveBeenCalledTimes(1);
  });
});

describe("hidden chrome", () => {
  const hidden = (wrapper) =>
    wrapper.find(".lightbox-shell").classes().includes("chrome-hidden");

  it("brings the chrome back for a hotkey, then does the hotkey (#3776)", async () => {
    const wrapper = await openMeasured();
    press(" ");
    await flush();
    expect(hidden(wrapper)).toBe(true);
    // The arrows step without the chrome; a modified key is the browser's.
    press("ArrowRight");
    press("s", { altKey: true });
    await flush();
    expect(hidden(wrapper)).toBe(true);
    expect(useSidebarStore().lightboxRailOpen).toBe(true);
    press("s");
    await flush();
    expect(hidden(wrapper)).toBe(false);
    expect(useSidebarStore().lightboxRailOpen).toBe(false);
  });

  it("puts the hint in the filmstrip's place, not on the stage", async () => {
    const wrapper = await openMeasured();
    press(" ");
    await flush();
    const hint = wrapper.find(".lightbox-chrome-hint");
    expect(hint.exists()).toBe(true);
    expect(hint.element.closest(".lightbox-main")).toBeNull();
    expect(hint.element.parentElement.classList).toContain("lightbox-column");
  });
});

describe("boxes are drawn while asked about or switched on", () => {
  it("draws none until asked", async () => {
    const wrapper = await openMeasured();
    expect(wrapper.findAll(".face-bbox-overlay").length).toBe(2);
    expect(shownBoxes(wrapper)).toEqual([]);
  });

  it("draws a face's box while its crop in Info is pointed at", async () => {
    const wrapper = await openMeasured();
    const chip = wrapper.find(".rail-face");
    expect(chip.attributes("aria-label")).toBe("Face 1: Unknown");
    await chip.trigger("mouseenter");
    expect(shownBoxes(wrapper)).toEqual(["Face 1"]);
    await chip.trigger("mouseleave");
    expect(shownBoxes(wrapper)).toEqual([]);
  });

  it("keeps a face's box on once its crop is clicked, until clicked again", async () => {
    const wrapper = await openMeasured();
    const chip = wrapper.find(".rail-face");
    await chip.trigger("mouseenter");
    await chip.trigger("click");
    await chip.trigger("mouseleave");
    expect(shownBoxes(wrapper)).toEqual(["Face 1"]);
    expect(chip.attributes("aria-pressed")).toBe("true");
    expect(chip.classes()).toContain("rail-face--ringed");
    // Unpinning drops the hover too: a tap brings no mouseleave.
    await chip.trigger("mouseenter");
    await chip.trigger("click");
    expect(shownBoxes(wrapper)).toEqual([]);
    expect(chip.attributes("aria-pressed")).toBe("false");

    // Letting one go by keyboard keeps another face's hover box up.
    await chip.trigger("click");
    await wrapper.vm.$nextTick();
    const vm = wrapper.vm.$.setupState;
    vm.hoveredFaceIdx = 1;
    await chip.trigger("click");
    expect(vm.hoveredFaceIdx).toBe(1);
  });

  it("lets a kept face box go on the next picture", async () => {
    const wrapper = await openMeasured();
    await wrapper.find(".rail-face").trigger("click");
    expect(shownBoxes(wrapper)).toEqual(["Face 1"]);
    press("ArrowRight");
    await flush();
    expect(wrapper.find(".rail-face").attributes("aria-pressed")).toBe(
      "false",
    );
    expect(shownBoxes(wrapper)).toEqual([]);
  });

  // Space is the chrome toggle's everywhere but on a focused pane button.
  it("leaves Space on a keyboard-focused face chip to the chip", async () => {
    const wrapper = await openMeasured();
    const chip = wrapper.find(".rail-face").element;
    chip.focus({ focusVisible: true });
    const event = press(" ", { target: chip });
    await flush();
    expect(event.defaultPrevented).toBe(false);
    expect(wrapper.find(".lightbox-shell").classes()).not.toContain(
      "chrome-hidden",
    );
  });

  // The top bar's buttons too: Space on the focused zoom or full-screen button
  // presses it, and only Space with focus on the picture hides the chrome.
  it("leaves Space on a focused top-bar button to the button", async () => {
    const wrapper = await openMeasured();
    for (const selector of [".zoom-btn", ".lightbox-fullscreen-btn"]) {
      const button = wrapper.find(`.lightbox-topbar ${selector}`).element;
      button.focus({ focusVisible: true });
      const event = press(" ", { target: button });
      await flush();
      expect(event.defaultPrevented, selector).toBe(false);
      expect(wrapper.find(".lightbox-shell").classes()).not.toContain(
        "chrome-hidden",
      );
    }
    // With focus back on the page, Space still hides the chrome.
    document.activeElement?.blur();
    press(" ");
    await flush();
    expect(wrapper.find(".lightbox-shell").classes()).toContain("chrome-hidden");
  });

  // The lightbox stops every key from reaching the page's other listeners,
  // but `?` is the app's: the shortcuts help opens over the lightbox too.
  it("lets ? through to the app's help shortcut, and nothing else", async () => {
    await openMeasured();
    const later = vi.fn();
    window.addEventListener("keydown", later);
    try {
      press("?", { shiftKey: true });
      expect(later).toHaveBeenCalledTimes(1);
      press("ArrowRight");
      press("?", { ctrlKey: true });
      expect(later).toHaveBeenCalledTimes(1);
    } finally {
      window.removeEventListener("keydown", later);
    }
  });

  it("lets a face's box go when the inspector shuts under the pointer", async () => {
    const wrapper = await openMeasured();
    await wrapper.find(".rail-face").trigger("mouseenter");
    expect(shownBoxes(wrapper)).toEqual(["Face 1"]);
    press("s");
    await flush();
    expect(shownBoxes(wrapper)).toEqual([]);
  });

  it("draws a detected tag's box while the tag is pointed at", async () => {
    const wrapper = await openMeasured();
    const tags = wrapper.findComponent({ name: "RailTags" });
    expect([...tags.props("boxedTags")]).toEqual(["dragon"]);
    tags.vm.$emit("hover-tag", "Dragon");
    await flush();
    expect(shownBoxes(wrapper)).toEqual(["dragon"]);
    tags.vm.$emit("hover-tag", null);
    await flush();
    expect(shownBoxes(wrapper)).toEqual([]);
  });

  // Each way the key can come up. Caps Lock or Shift changed while B is held
  // makes the keyup a "B"; macOS sends none for a letter let go under ⌘, so
  // the ⌘ itself has to do; a window that loses focus sends none at all.
  it.each([
    ["b let go", () => press("b", {}, "keyup")],
    ["B let go", () => press("B", {}, "keyup")],
    ["⌘ let go", () => press("Meta", {}, "keyup")],
    ["the window losing focus", () => window.dispatchEvent(new Event("blur"))],
  ])("draws every box while B is held, until %s", async (_name, release) => {
    const wrapper = await openMeasured();
    press("b");
    await flush();
    expect(shownBoxes(wrapper)).toEqual(["Face 1", "dragon"]);
    // Another key coming up is not B coming up.
    press("ArrowRight", {}, "keyup");
    await flush();
    expect(shownBoxes(wrapper)).toEqual(["Face 1", "dragon"]);
    release();
    await flush();
    expect(shownBoxes(wrapper)).toEqual([]);
  });

  it("draws the boxes for B with Caps Lock on", async () => {
    const wrapper = await openMeasured();
    press("B");
    await flush();
    expect(shownBoxes(wrapper)).toEqual(["Face 1", "dragon"]);
  });

  it.each([
    ["Shift alone (#3811)", "Shift", { shiftKey: true }],
    ["Ctrl+B", "b", { ctrlKey: true }],
    ["⌘B", "b", { metaKey: true }],
    ["Alt+B", "b", { altKey: true }],
    ["Shift+B", "B", { shiftKey: true }],
  ])("draws no box for %s", async (_name, key, init) => {
    const wrapper = await openMeasured();
    press(key, init);
    await flush();
    expect(shownBoxes(wrapper)).toEqual([]);
  });

  it("draws no box for a b typed into a field", async () => {
    const wrapper = await openMeasured();
    const input = document.createElement("input");
    document.body.appendChild(input);
    press("b", { target: input });
    await flush();
    expect(shownBoxes(wrapper)).toEqual([]);
    input.remove();
  });

  it("draws no box for B under an open menu, whose keys are its own", async () => {
    const wrapper = await openMeasured();
    const menu = document.createElement("div");
    menu.className = "v-overlay--active v-menu";
    document.body.appendChild(menu);
    press("b");
    await flush();
    expect(shownBoxes(wrapper)).toEqual([]);
    menu.remove();
    press("b");
    await flush();
    expect(shownBoxes(wrapper)).toEqual(["Face 1", "dragon"]);
  });

  it("leaves the chrome hidden for Shift alone", async () => {
    const wrapper = await openMeasured();
    press(" ");
    await flush();
    press("Shift", { shiftKey: true });
    await flush();
    expect(wrapper.find(".lightbox-shell").classes()).toContain("chrome-hidden");
  });

  it("draws the boxes on a bare picture and leaves the chrome hidden", async () => {
    const wrapper = await openMeasured();
    const shell = () => wrapper.find(".lightbox-shell").classes();
    press(" ");
    await flush();
    expect(shell()).toContain("chrome-hidden");
    press("b");
    await flush();
    expect(shownBoxes(wrapper)).toEqual(["Face 1", "dragon"]);
    expect(shell()).toContain("chrome-hidden");
  });

  it("keeps the detection boxes on while Segmentation boxes is pressed", async () => {
    const wrapper = await openMeasured();
    const toggle = wrapper.find(".lightbox-segmentation-btn");
    expect(toggle.attributes("aria-pressed")).toBe("false");
    await toggle.trigger("click");
    await flush();
    expect(toggle.attributes("aria-pressed")).toBe("true");
    expect(shownBoxes(wrapper)).toEqual(["dragon"]);
    await toggle.trigger("click");
    await flush();
    expect(shownBoxes(wrapper)).toEqual([]);
  });

  it("presses Segmentation boxes when a Segment run starts", async () => {
    const wrapper = await openMeasured();
    wrapper.vm.showSegmentation();
    await flush();
    expect(
      wrapper.find(".lightbox-segmentation-btn").attributes("aria-pressed"),
    ).toBe("true");
    expect(shownBoxes(wrapper)).toEqual(["dragon"]);
  });

  describe("with no detection boxes", () => {
    const note = (wrapper) => wrapper.find(".face-bbox-empty");
    const button = (wrapper) => wrapper.find(".lightbox-segment-btn");
    let answer;
    let rows;

    beforeEach(() => {
      rows = [];
      answer = getMock.getMockImplementation();
      getMock.mockImplementation(async (url) =>
        String(url).includes("/detections") ? { data: rows } : answer(url),
      );
    });
    afterEach(() => {
      getMock.mockImplementation(answer);
      isReadOnly.value = false;
    });

    // As the grid does it: it reports every run, and the prop re-reads.
    let key = 0;
    async function signal(wrapper, pictureIds) {
      wrapper.vm.segmentationFinished(pictureIds);
      await wrapper.setProps({ detectionUpdate: { key: ++key, pictureIds } });
      await flush();
    }

    async function openNote(props = {}) {
      const wrapper = await openMeasured();
      await wrapper.setProps(props);
      await wrapper.find(".lightbox-segmentation-btn").trigger("click");
      return wrapper;
    }

    it("offers Segment for the picture on screen", async () => {
      const wrapper = await openNote();
      expect(note(wrapper).text()).toContain("No objects found");
      await button(wrapper).trigger("click");
      expect(wrapper.emitted("segment")[0][0].id).toBe(7);
      expect(wrapper.emitted("close")).toBeUndefined();
    });

    it("says the run started, and offers again when its signal finds nothing", async () => {
      const wrapper = await openNote();
      wrapper.vm.showSegmentation([7]);
      await flush();
      expect(note(wrapper).text()).toBe("Object detection started");
      // Another picture's run is not this one's answer.
      await signal(wrapper, [8]);
      expect(note(wrapper).text()).toBe("Object detection started");
      await signal(wrapper, [7]);
      expect(note(wrapper).text()).toContain("No objects found");
      expect(button(wrapper).exists()).toBe(true);
    });

    it("gives way to the boxes a run found", async () => {
      const wrapper = await openNote();
      wrapper.vm.showSegmentation([7]);
      rows = [{ label: "dragon", bbox: [1, 1, 9, 9], frame_index: 0 }];
      await signal(wrapper, [7]);
      expect(note(wrapper).exists()).toBe(false);
      expect(shownBoxes(wrapper)).toEqual(["dragon"]);
    });

    it("keeps the note without the button for a guest and in the Scrapheap", async () => {
      const wrapper = await openNote({ inScrapheap: true });
      expect(note(wrapper).text()).toContain("No objects found");
      expect(button(wrapper).exists()).toBe(false);
      await wrapper.setProps({ inScrapheap: false });
      expect(button(wrapper).exists()).toBe(true);
      isReadOnly.value = true;
      await flush();
      expect(button(wrapper).exists()).toBe(false);
    });
  });

  it("rings a face's crop while the face on the picture is pointed at", async () => {
    const wrapper = await openMeasured();
    const canvas = wrapper.find(".lightbox-canvas").element;
    // The face is [100,100,300,200] of 1600×1200, at fit 0.5: 50..150, 50..100.
    canvas.dispatchEvent(
      new MouseEvent("mousemove", { bubbles: true, clientX: 100, clientY: 75 }),
    );
    await flush();
    expect(wrapper.find(".rail-face").classes()).toContain("rail-face--ringed");
    canvas.dispatchEvent(
      new MouseEvent("mousemove", { bubbles: true, clientX: 600, clientY: 75 }),
    );
    await flush();
    expect(wrapper.find(".rail-face").classes()).not.toContain(
      "rail-face--ringed",
    );
  });

  it("edits faces in a panel over the sidebar, not an inline grid", async () => {
    const wrapper = await openMeasured();
    const section = wrapper.find(".lightbox .rail-id");
    expect(section.find('[aria-label="More face actions"]').exists()).toBe(false);
    await section.find('[aria-label="Unknown: edit faces"]').trigger("click");
    const panel = section.find(".faces-panel");
    expect(panel.exists()).toBe(true);
    expect(panel.classes()).toContain("faces-panel--on-dark");
    expect(panel.findAll(".faces-panel__row")).toHaveLength(1);
    // Pointing at a row draws its face's box, as its crop does.
    await panel.find(".faces-panel__row").trigger("mouseenter");
    expect(shownBoxes(wrapper)).toEqual(["Face 1"]);
    await panel.find(".faces-panel__row").trigger("mouseleave");
    expect(shownBoxes(wrapper)).toEqual([]);
  });

  it("keeps the panel while a face row's new-person dialog is up", async () => {
    const wrapper = await openMeasured();
    await wrapper.find('[aria-label="Unknown: edit faces"]').trigger("click");
    wrapper
      .find(".faces-panel")
      .findComponent({ name: "AddToEntityControl" })
      .vm.$emit("create", "Ranger");
    await flush();
    // A press in the dialog is outside the panel; the row it came from must
    // still be there for focus to return to.
    document.body.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    await flush();
    expect(wrapper.find(".faces-panel").exists()).toBe(true);
  });

  it("Escape shuts the faces panel, not the lightbox, wherever focus is", async () => {
    const wrapper = await openMeasured();
    await wrapper.find('[aria-label="Unknown: edit faces"]').trigger("click");
    document.activeElement?.blur();
    press("Escape");
    await flush();
    expect(wrapper.find(".faces-panel").exists()).toBe(false);
    expect(wrapper.emitted("close")).toBeUndefined();
  });

  it("shuts the faces panel on a step to the next picture", async () => {
    const wrapper = await openMeasured();
    await wrapper.find('[aria-label="Unknown: edit faces"]').trigger("click");
    press("ArrowRight");
    await flush();
    await flush();
    expect(wrapper.find(".faces-panel").exists()).toBe(false);
  });

  it("draws a face box from the faces panel's footer", async () => {
    const wrapper = await openMeasured();
    await wrapper.find('[aria-label="Unknown: edit faces"]').trigger("click");
    const draw = wrapper
      .findAll(".faces-panel .tbm-footer button")
      .find((item) => item.text().includes("Draw a face box"));
    await draw.trigger("click");
    expect(wrapper.find(".lightbox-draw-layer").exists()).toBe(true);
    expect(wrapper.find(".faces-panel").exists()).toBe(false);
  });
});

describe("keys inside a menu over the lightbox", () => {
  // The History popover teleports to the body, outside the lightbox, as every
  // Vuetify menu does. A stand-in with the same overlay content class.
  function openPopover() {
    const content = document.createElement("div");
    content.className = "v-overlay__content";
    const row = document.createElement("button");
    content.appendChild(row);
    document.body.appendChild(content);
    row.focus();
    return { row, remove: () => content.remove() };
  }

  it("are the menu's, not the picture's", async () => {
    const wrapper = await openMeasured();
    const src = wrapper.find(".lightbox-img").attributes("src");
    const { row, remove } = openPopover();
    try {
      const arrow = press("ArrowRight", { target: row });
      press("Delete", { target: row });
      press(" ", { target: row });
      await flush();
      await flush();
      expect(arrow.defaultPrevented).toBe(false);
      expect(wrapper.find(".lightbox-img").attributes("src")).toBe(src);
      expect(wrapper.emitted("delete-picture")).toBeUndefined();
      expect(wrapper.find(".lightbox-shell").classes()).not.toContain(
        "chrome-hidden",
      );
    } finally {
      remove();
    }
    // Outside the menu the arrow still steps the picture.
    press("ArrowRight");
    await flush();
    await flush();
    expect(wrapper.find(".lightbox-img").attributes("src")).not.toBe(src);
  });
});

describe("full screen", () => {
  it("F enters the real full screen, which hides the frame and says how out", async () => {
    const wrapper = await openMeasured();
    press("f");
    await flush();
    expect(document.documentElement.requestFullscreen).toHaveBeenCalledTimes(1);
    expect(document.documentElement.classList).toContain("lightbox-fullscreen");
    expect(wrapper.find(".lightbox-shell").classes()).toContain(
      "lightbox-shell--fullscreen",
    );
    expect(wrapper.find(".lightbox-fullscreen-notice").exists()).toBe(true);
    // The inspector goes too, without touching the rail's remembered flag.
    expect(wrapper.vm.inspectorShown).toBe(false);
    expect(useSidebarStore().lightboxRailOpen).toBe(true);
  });

  it("Esc leaves full screen first and the lightbox second", async () => {
    const wrapper = await openMeasured();
    press("f");
    await flush();
    press("Escape");
    await flush();
    expect(document.exitFullscreen).toHaveBeenCalledTimes(1);
    expect(wrapper.emitted("close")).toBeUndefined();
    expect(document.documentElement.classList).not.toContain(
      "lightbox-fullscreen",
    );
    press("Escape");
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("brings the toolbar down at the top edge, with a labelled way out", async () => {
    const wrapper = await openMeasured();
    press("f");
    await flush();
    const shell = wrapper.find(".lightbox-shell");
    expect(shell.classes()).not.toContain("lightbox-shell--bar-down");
    shell.element.dispatchEvent(
      new MouseEvent("mousemove", { bubbles: true, clientX: 300, clientY: 10 }),
    );
    await flush();
    expect(shell.classes()).toContain("lightbox-shell--bar-down");
    const exit = wrapper.find(".lightbox-fullscreen-exit");
    expect(exit.text()).toContain("Exit full screen");
    expect(exit.text()).toContain("Esc");
  });

  it("brings the edge tab out at the right edge", async () => {
    const wrapper = await openMeasured();
    press("f");
    await flush();
    const tab = wrapper.find('[data-testid="inspector-edge-tab"]');
    const shell = wrapper.find(".lightbox-shell");
    const moveTo = async (clientX) => {
      shell.element.dispatchEvent(
        new MouseEvent("mousemove", { bubbles: true, clientX, clientY: 300 }),
      );
      await flush();
    };
    await moveTo(window.innerWidth / 2);
    expect(tab.isVisible()).toBe(false);
    await moveTo(window.innerWidth - 10);
    expect(tab.isVisible()).toBe(true);
    // One arrival, one nudge: moving about inside the zone is not another.
    const nudges = wrapper.vm.edgeTabNudge;
    await moveTo(window.innerWidth - 20);
    expect(wrapper.vm.edgeTabNudge).toBe(nudges);
    await tab.trigger("click");
    expect(wrapper.vm.inspectorShown).toBe(true);
  });

  it("I calls the inspector back over the full-screen picture", async () => {
    const wrapper = await openMeasured();
    press("f");
    await flush();
    press("i");
    await flush();
    expect(wrapper.vm.inspectorShown).toBe(true);
    press("i");
    await flush();
    expect(wrapper.vm.inspectorShown).toBe(false);
  });

  it("keeps keyboard focus on the canvas when its button swaps", async () => {
    const wrapper = await openMeasured();
    const canvas = wrapper.find(".lightbox-canvas").element;
    const enter = wrapper.find(".lightbox-fullscreen-btn").element;
    enter.focus();
    enter.click();
    await flush();
    expect(wrapper.find(".lightbox-fullscreen-btn").exists()).toBe(false);
    expect(document.activeElement).toBe(canvas);
    const exit = wrapper.find(".lightbox-fullscreen-exit").element;
    exit.focus();
    exit.click();
    await flush();
    expect(wrapper.find(".lightbox-fullscreen-exit").exists()).toBe(false);
    expect(document.activeElement).toBe(canvas);
  });

  it("Esc out of the tag field puts keyboard focus on the canvas", async () => {
    const wrapper = await openMeasured();
    document.body.focus();
    wrapper.findComponent({ name: "RailTags" }).vm.$emit("leave");
    await flush();
    expect(document.activeElement).toBe(wrapper.find(".lightbox-canvas").element);
  });

  it("is left when the lightbox closes", async () => {
    const wrapper = await openMeasured();
    press("f");
    await flush();
    await wrapper.setProps({ open: false });
    await flush();
    expect(document.exitFullscreen).toHaveBeenCalledTimes(1);
    expect(document.documentElement.classList).not.toContain(
      "lightbox-fullscreen",
    );
  });
});

describe("the brush's size", () => {
  it("steps with − and + (= too) only while a brush or eraser is in hand", async () => {
    const wrapper = await openMeasured();
    wrapper.vm.sidebarTab = "edit";
    await flush();
    const paint = wrapper.vm.paint;
    paint.setTool("rect");
    press("=");
    expect(paint.brushSize.value).toBe(24);
    paint.setTool("brush");
    press("=");
    expect(paint.brushSize.value).toBe(29);
    press("+");
    expect(paint.brushSize.value).toBe(34);
    press("-");
    expect(paint.brushSize.value).toBe(29);
  });
});

describe("Extend's view", () => {
  it("refits the extended canvas when only the stage resizes", async () => {
    // The 800×600 picture is held by both axes; narrowing the stage leaves
    // its layout size alone, so only the stage's own size can say the wider
    // canvas no longer fits.
    const observed = [];
    const Original = globalThis.ResizeObserver;
    globalThis.ResizeObserver = class {
      constructor(callback) {
        this.callback = callback;
      }
      observe(el) {
        observed.push([this.callback, el]);
      }
      unobserve() {}
      disconnect() {}
    };
    try {
      const wrapper = await openMeasured();
      wrapper.vm.sidebarTab = "edit";
      await flush();
      const paint = wrapper.vm.paint;
      paint.setTool("extend");
      paint.setExtension("right", 1600);
      await flush();
      // Twice the picture's width: 0.6 × 800 / 1600.
      expect(wrapper.vm.extendFitted.scale).toBeCloseTo(0.3);
      const canvasEl = wrapper.find(".lightbox-canvas").element;
      Object.defineProperty(canvasEl, "clientWidth", {
        configurable: true,
        value: 400,
      });
      for (const [callback, el] of observed) if (el === canvasEl) callback([]);
      expect(wrapper.vm.extendFitted.scale).toBeCloseTo(0.15);
      wrapper.unmount();
    } finally {
      globalThis.ResizeObserver = Original;
    }
  });
});

describe("Extend's handles", () => {
  it("lets go of the hot handle when the pointer leaves the stage", async () => {
    const wrapper = await openMeasured();
    wrapper.vm.sidebarTab = "edit";
    await flush();
    wrapper.vm.paint.setTool("extend");
    await flush();
    const layer = wrapper.find(".paint-input-layer");
    // The picture's right edge, which is where the frame starts, drawn at
    // Extend's fit (the stubbed rect does not move with it).
    const { scale } = wrapper.vm.extendFitted;
    // Vue drops an event stamped no later than the listener was attached, and
    // the lightbox's own capture listener stamps this one on its way down. So
    // the layer, attached just now, needs the clock to have moved on.
    const attachedBy = Date.now();
    while (Date.now() <= attachedBy) await flush();
    layer.element.dispatchEvent(
      new MouseEvent("pointermove", {
        clientX: 800 * scale,
        clientY: 300 * scale,
        bubbles: true,
      }),
    );
    await flush();
    expect(wrapper.vm.extendHot).toBe("right");
    await layer.trigger("pointerleave");
    expect(wrapper.vm.extendHot).toBe("");
    wrapper.unmount();
  });
});
