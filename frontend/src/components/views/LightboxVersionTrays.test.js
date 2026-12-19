// Comparing two versions of one picture (a skin-detail original and its
// results): the trays that take the filmstrip's place, on their own and in the
// Lightbox. What matters most is which pictures go: only the ones in the Going
// tray, and only on the trays' own button.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const getMock = vi.fn();
vi.mock("../../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  onSessionReset: () => () => {},
  sessionContext: { value: null },
  apiClient: { get: (...a) => getMock(...a), post: vi.fn(), delete: vi.fn() },
  appendShareToken: (u) => u,
  isReadOnly: { value: false },
}));

import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { useOperationStore } from "../../stores/useOperationStore";
import Lightbox from "./Lightbox.vue";
import LightboxVersionTrays from "./LightboxVersionTrays.vue";

enableAutoUnmount(afterEach);
beforeEach(() => {
  setActivePinia(createPinia());
  getMock.mockReset();
});

const VERSIONS = [
  { id: "1", name: "Original", thumb: "/1.webp", original: true, locked: false },
  { id: "2", name: "0.40", thumb: "/2.webp", original: false, locked: false },
  { id: "3", name: "0.55", thumb: "/3.webp", original: false, locked: false },
];

/** The trays, with `going` kept as the Lightbox keeps it. */
function mountTrays(props = {}) {
  const wrapper = mount(LightboxVersionTrays, {
    attachTo: document.body,
    props: {
      versions: VERSIONS,
      beforeId: "1",
      afterId: "3",
      going: [],
      "onUpdate:going": (going) => wrapper.setProps({ going }),
      ...props,
    },
  });
  return wrapper;
}
const names = (wrapper, tray) =>
  wrapper.findAll(`.version-tray--${tray} .version-name`).map((n) => n.text());
const button = (wrapper, label) =>
  wrapper.findAll("button").find((b) => b.text() === label || b.attributes("aria-label") === label);

describe("LightboxVersionTrays", () => {
  it("starts with everything kept, and a button that only leaves", () => {
    const wrapper = mountTrays();
    expect(names(wrapper, "keeping")).toEqual(["Original", "0.40", "0.55"]);
    expect(wrapper.get('[data-testid="version-tray-going"]').text()).toContain("Nothing is going");
    expect(wrapper.get('[data-testid="version-tidy"]').text()).toBe("Done");
    expect(wrapper.findAll(".version-side").map((s) => s.text())).toEqual(["Before", "After"]);
  });

  it("Remove and Keep move a version between the trays, with the focus on its button", async () => {
    const wrapper = mountTrays();
    await button(wrapper, "Remove 0.55").trigger("click");
    await button(wrapper, "Remove 0.40").trigger("click");
    await flushPromises();
    expect(names(wrapper, "keeping")).toEqual(["Original"]);
    // Each tray keeps the order the versions were made in.
    expect(names(wrapper, "going")).toEqual(["0.40", "0.55"]);
    expect(wrapper.get('[data-testid="version-tidy"]').text()).toBe("Move 2 to the Scrapheap");
    expect(document.activeElement.getAttribute("aria-label")).toBe("Keep 0.40");
    // The last one kept cannot go.
    expect(button(wrapper, "Remove Original").attributes("disabled")).toBeDefined();

    await button(wrapper, "Keep 0.40").trigger("click");
    await flushPromises();
    expect(names(wrapper, "keeping")).toEqual(["Original", "0.40"]);
    expect(button(wrapper, "Remove Original").attributes("disabled")).toBeUndefined();
    expect(wrapper.emitted("tidy")).toBeUndefined();
  });

  it("measures every tile before the focus, which may scroll the trays", async () => {
    const wrapper = mountTrays();
    const order = [];
    const rect = vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function () {
      if (this.classList.contains("version-tile")) order.push(this.dataset.version);
      return { left: 0 };
    });
    const focus = vi.spyOn(HTMLElement.prototype, "focus").mockImplementation(() => order.push("focus"));
    try {
      await button(wrapper, "Remove Original").trigger("click");
      await flushPromises();
    } finally {
      rect.mockRestore();
      focus.mockRestore();
    }
    // Where they stood, then where they stand, then the focus.
    expect(order).toEqual(["1", "2", "3", "2", "3", "1", "focus"]);
  });

  it("the quick ways keep After alone or the two compared, and say when the original goes", async () => {
    const wrapper = mountTrays();
    await button(wrapper, "Keep only 0.55").trigger("click");
    await flushPromises();
    expect(names(wrapper, "keeping")).toEqual(["0.55"]);
    expect(wrapper.find('[data-testid="version-original-note"]').exists()).toBe(true);
    await button(wrapper, "Keep only these two").trigger("click");
    await flushPromises();
    expect(names(wrapper, "going")).toEqual(["0.40"]);
    expect(wrapper.find('[data-testid="version-original-note"]').exists()).toBe(false);
  });

  it("a version in a locked set has no Remove and is kept by Keep only", async () => {
    const wrapper = mountTrays({
      versions: VERSIONS.map((v) => ({ ...v, locked: v.id === "2" })),
    });
    expect(button(wrapper, "Remove 0.40")).toBeUndefined();
    expect(wrapper.get('[data-version="2"]').text()).toContain("Locked");
    await button(wrapper, "Keep only 0.55").trigger("click");
    await flushPromises();
    expect(names(wrapper, "keeping")).toEqual(["0.40", "0.55"]);
    expect(names(wrapper, "going")).toEqual(["Original"]);
  });

  it("a click puts a version on the right of the picture, Shift-click on the left", async () => {
    const wrapper = mountTrays();
    const tile = button(wrapper, "Show 0.40 as After");
    await tile.trigger("click");
    await tile.trigger("click", { shiftKey: true });
    expect(wrapper.emitted("show")).toEqual([
      ["2", "after"],
      ["2", "before"],
    ]);
  });
});

describe("Lightbox - comparing versions", () => {
  const card = (id) => ({ id, stack_id: 5, stackCount: 4, format: "png", tags: [] });
  const ANSWER = {
    original_id: 1,
    stack_id: 5,
    versions: [
      { picture_id: 1, strengths: {} },
      { picture_id: 2, strengths: { 7: 0.4 } },
      { picture_id: 3, strengths: { 7: 0.55 } },
      { picture_id: 4, strengths: { 7: 0.7 } },
    ],
  };
  let answer;
  beforeEach(() => {
    answer = ANSWER;
    getMock.mockImplementation(async (url) => {
      if (url.includes("/skin-detail/versions")) return { data: answer };
      if (url.includes("/skin-detail/original")) return { data: null };
      if (url.includes("/stacks/5/pictures")) return { data: [1, 2, 3, 4].map(card) };
      if (url.includes("/stacks/5")) return { data: { id: 5, picture_ids: [1, 2, 3, 4] } };
      if (url.includes("/metadata")) return { data: { tags: [] } };
      return { data: [] };
    });
  });

  /** The Lightbox on 4, with 3 laid over it: the old look on the left, the new one on the right. */
  async function compareTwo(props = {}) {
    const wrapper = mount(Lightbox, {
      props: {
        open: false,
        initialImageId: 4,
        // Only the two compared are in its lists: the others are read with the stack.
        allImages: [card(3), card(4)],
        backendUrl: "http://test",
        tagUpdate: { key: 0, pictureIds: [] },
        descriptionUpdate: { key: 0, pictureIds: [] },
        smartScoreUpdate: { key: 0, pictureIds: [] },
        ...props,
      },
      global: {
        stubs: {
          RailTags: true,
          RailPicture: true,
          LightboxFilmstrip: true,
          LightboxDescriptionPanel: true,
          AddToEntityControl: true,
          CharacterEditor: true,
          PluginParametersUI: true,
          ProgressOverlay: true,
        },
      },
    });
    await wrapper.setProps({ open: true });
    await flushPromises();
    await wrapper.setProps({ compareRequest: { beforeId: 3, afterId: 4 } });
    await flushPromises();
    return wrapper;
  }
  const trays = (wrapper) => wrapper.findComponent(LightboxVersionTrays);
  const filmstrip = (wrapper) => wrapper.findComponent({ name: "LightboxFilmstrip" });
  const shown = (wrapper) => String(wrapper.vm.image.id);

  it("lists every version in the filmstrip's place, the older on the left", async () => {
    const wrapper = await compareTwo();
    expect(trays(wrapper).props("versions").map((v) => v.name)).toEqual(["Original", "0.40", "0.55", "0.70"]);
    expect(trays(wrapper).props()).toMatchObject({ beforeId: "3", afterId: "4", going: [] });
    expect(filmstrip(wrapper).exists()).toBe(false);
    expect(wrapper.get(".compare-exit-main").text()).toContain("Exit, keep all 4");
    // The two sides are two files: the old look is not the new one again.
    expect(wrapper.get(".paint-compare-before").attributes("src")).toContain("/3.png");
    expect(shown(wrapper)).toBe("4");
  });

  it("any two pictures that are not versions of one original keep the plain comparison", async () => {
    answer = { ...ANSWER, versions: ANSWER.versions.filter((v) => v.picture_id !== 3) };
    const wrapper = await compareTwo();
    expect(wrapper.vm.compare).not.toBeNull();
    expect(trays(wrapper).exists()).toBe(false);
    expect(filmstrip(wrapper).exists()).toBe(true);
  });

  it("offers no trays in the Scrapheap, where nothing can be moved there", async () => {
    const wrapper = await compareTwo({ inScrapheap: true });
    expect(wrapper.vm.compare).not.toBeNull();
    expect(trays(wrapper).exists()).toBe(false);
  });

  it("puts another version on either side, and swaps the two when it is the other side's", async () => {
    // Opened on rows from before they were stacked: no list here holds version 2.
    const loose = (id) => ({ ...card(id), stack_id: null, stackCount: 0 });
    const wrapper = await compareTwo({ allImages: [loose(3), loose(4)] });
    trays(wrapper).vm.$emit("show", "2", "after");
    await flushPromises();
    expect(shown(wrapper)).toBe("2");
    expect(trays(wrapper).props()).toMatchObject({ beforeId: "3", afterId: "2" });

    trays(wrapper).vm.$emit("show", "3", "after");
    await flushPromises();
    expect(shown(wrapper)).toBe("3");
    expect(trays(wrapper).props()).toMatchObject({ beforeId: "2", afterId: "3" });
    expect(wrapper.get(".paint-compare-before").attributes("src")).toContain("/2.png");
  });

  it("shows the version picked last, whichever loads first", async () => {
    const wrapper = await compareTwo();
    const loads = {};
    const had = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, "decode");
    Object.defineProperty(HTMLImageElement.prototype, "decode", {
      configurable: true,
      value() {
        return new Promise((done) => (loads[/\/(\d+)\.png/.exec(this.src)[1]] = done));
      },
    });
    const pick = (id, side) => trays(wrapper).vm.$emit("show", id, side);
    const sides = () => {
      const { beforeId, afterId } = trays(wrapper).props();
      return [beforeId, afterId];
    };
    try {
      pick("2", "after");
      pick("1", "after");
      loads[2]();
      await flushPromises();
      expect(sides()).toEqual(["3", "4"]);
      // The other side changes while this one loads: both picks count.
      pick("2", "before");
      loads[1]();
      await flushPromises();
      expect(sides()).toEqual(["2", "1"]);
      expect(shown(wrapper)).toBe("1");
      // Back to the one on screen before another has loaded: it stays.
      pick("4", "after");
      pick("1", "after");
      loads[4]();
      await flushPromises();
      expect(sides()).toEqual(["2", "1"]);
      expect(shown(wrapper)).toBe("1");
    } finally {
      if (had) Object.defineProperty(HTMLImageElement.prototype, "decode", had);
      else delete HTMLImageElement.prototype.decode;
    }
  });

  it("Esc keeps them all, whatever tray they are in", async () => {
    const wrapper = await compareTwo();
    trays(wrapper).vm.$emit("update:going", ["1", "2", "3"]);
    await flushPromises();
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    expect(trays(wrapper).exists()).toBe(false);
    expect(filmstrip(wrapper).exists()).toBe(true);
    expect(wrapper.emitted("delete-picture")).toBeUndefined();
    expect(wrapper.emitted("close")).toBeUndefined();
  });

  it("Delete, Backspace and X move nothing past the trays", async () => {
    const wrapper = await compareTwo();
    for (const key of ["Delete", "Backspace", "x"]) {
      window.dispatchEvent(new KeyboardEvent("keydown", { key }));
    }
    await flushPromises();
    expect(wrapper.emitted("delete-picture")).toBeUndefined();
    expect(trays(wrapper).props("versions")).toHaveLength(4);
    // The same keys on the same picture, once the comparison is left.
    wrapper.vm.closeCompare();
    await flushPromises();
    for (const key of ["Delete", "Backspace", "x"]) {
      window.dispatchEvent(new KeyboardEvent("keydown", { key }));
    }
    expect(wrapper.emitted("delete-picture")).toHaveLength(3);
  });

  it("Space on a focused button of the trays presses it, and does not hide the controls", async () => {
    const wrapper = await compareTwo();
    const space = (target) => {
      const event = new KeyboardEvent("keydown", { key: " ", cancelable: true });
      if (target) Object.defineProperty(event, "target", { value: target });
      window.dispatchEvent(event);
      return event;
    };
    const hidden = () => wrapper.find(".lightbox-shell").classes().includes("chrome-hidden");
    expect(space(trays(wrapper).find("button").element).defaultPrevented).toBe(false);
    await flushPromises();
    expect(hidden()).toBe(false);
    space();
    await flushPromises();
    expect(hidden()).toBe(true);
  });

  it("ends when the reader steps away, or a version is deleted elsewhere", async () => {
    // ← and → step between stacks, so there is a picture outside this one.
    const lone = { id: 9, format: "png", tags: [] };
    const wrapper = await compareTwo({ allImages: [lone, card(3), card(4)] });
    trays(wrapper).vm.$emit("update:going", ["1"]);
    await flushPromises();
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft" }));
    await flushPromises();
    expect(shown(wrapper)).toBe("9");
    expect(wrapper.vm.compare).toBeNull();

    const other = await compareTwo();
    other.vm.removePictures(["2"]);
    await flushPromises();
    expect(other.vm.compare).toBeNull();
    expect(shown(other)).toBe("4");
  });

  it("the button moves only the ones going, and leaves on a kept one", async () => {
    const wrapper = await compareTwo();
    const note = vi.spyOn(useOperationStore(), "noteNextReceipt");
    trays(wrapper).vm.$emit("update:going", ["1", "4"]);
    await flushPromises();
    trays(wrapper).vm.$emit("tidy");
    await flushPromises();
    expect(wrapper.emitted("delete-picture")).toEqual([[null, { ids: ["1", "4"], exact: true }]]);
    expect(note).toHaveBeenCalledWith("pictures.scrapheap.move", "Kept 2");
    // After is going, so the first one kept is shown.
    expect(shown(wrapper)).toBe("2");
    expect(wrapper.vm.compare).toBeNull();
  });

  it("Done, with nothing going, moves nothing", async () => {
    const wrapper = await compareTwo();
    trays(wrapper).vm.$emit("tidy");
    await flushPromises();
    expect(wrapper.vm.compare).toBeNull();
    expect(wrapper.emitted("delete-picture")).toBeUndefined();
    expect(shown(wrapper)).toBe("4");
  });
});
