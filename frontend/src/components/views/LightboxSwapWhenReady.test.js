// Stepping to the next picture (#3774): the picture on screen stays until the
// next one is decoded, then the two change in one frame. The keyed <img> used
// to swap at once, so the stage stood empty while the new file loaded.
//
// jsdom loads no images, so `Image` is replaced by a probe the test finishes
// by hand, and the shown <img> is made to report a decoded bitmap.
//
// The same probes show which pictures are loaded ahead, and in what order
// (#3879, the second half of this file).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const shareSuffix = vi.hoisted(() => ({ value: "" }));

vi.mock("../../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  onSessionReset: () => () => {},
  sessionContext: { value: null },
  apiClient: {
    get: vi.fn(async () => ({ data: [] })),
    post: vi.fn(),
    delete: vi.fn(),
  },
  appendShareToken: (u) => (u ? u + shareSuffix.value : u),
  isReadOnly: { value: false },
}));

import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import Lightbox from "./Lightbox.vue";
import { apiClient } from "../../utils/apiClient";

enableAutoUnmount(afterEach);

const STUBS = {
  RailTags: true,
  LightboxFilmstrip: true,
  LightboxDescriptionPanel: {
    name: "LightboxDescriptionPanel",
    methods: { cancelEditDescription() {}, resetCopyState() {} },
    template: "<div class='description-panel'></div>",
  },
  AddToEntityControl: true,
  CharacterEditor: true,
  StarRatingOverlay: true,
  PluginParametersUI: true,
  ProgressOverlay: true,
  VTooltip: true,
};

const flush = () => new Promise((r) => setTimeout(r, 0));

let probes = [];
class ProbeImage {
  set src(url) {
    this._src = url;
    // "" cancels the load.
    if (!url) return;
    this.url = url;
    probes.push(this);
  }
  get src() {
    return this._src;
  }
}

async function finishProbes(url) {
  probes.filter((p) => p.src === url).forEach((p) => p.onload?.());
  await flush();
  await flush();
}

const shownSrc = (wrapper) =>
  wrapper.find("img.lightbox-img").attributes("src") || "";

const URL_7 = "http://test/pictures/7.jpg";
const URL_8 = "http://test/pictures/8.jpg";
const URL_9 = "http://test/pictures/9.jpg";

async function openOn7(extra = () => ({})) {
  const wrapper = mount(Lightbox, {
    props: {
      open: false,
      initialImageId: 7,
      allImages: [
        { id: 7, format: "jpg", tags: [] },
        { id: 8, format: "jpg", tags: [] },
        { id: 9, format: "jpg", tags: [] },
        { id: 10, format: "mp4", tags: [] },
        { id: 11, format: "mp4", tags: [] },
      ].map((row) => ({ ...row, ...extra(row) })),
      backendUrl: "http://test",
    },
    global: { stubs: STUBS },
  });
  await wrapper.setProps({ open: true });
  await flush();
  await flush();
  return wrapper;
}

let restore = [];
function stubOn(proto, key, value) {
  const desc = Object.getOwnPropertyDescriptor(proto, key);
  Object.defineProperty(proto, key, { configurable: true, get: () => value });
  restore.push(() =>
    desc ? Object.defineProperty(proto, key, desc) : delete proto[key],
  );
}

let drawImage;
beforeEach(() => {
  setActivePinia(createPinia());
  probes = [];
  restore = [];
  vi.stubGlobal("Image", ProbeImage);
  // The shown <img> holds a decoded bitmap, and a shown video a frame.
  stubOn(HTMLImageElement.prototype, "complete", true);
  stubOn(HTMLImageElement.prototype, "naturalWidth", 100);
  stubOn(HTMLImageElement.prototype, "naturalHeight", 100);
  stubOn(HTMLMediaElement.prototype, "readyState", 4);
  stubOn(HTMLVideoElement.prototype, "videoWidth", 160);
  stubOn(HTMLVideoElement.prototype, "videoHeight", 90);
  drawImage = vi.fn();
  const getContext = HTMLCanvasElement.prototype.getContext;
  HTMLCanvasElement.prototype.getContext = () => ({ drawImage });
  restore.push(() => {
    HTMLCanvasElement.prototype.getContext = getContext;
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
  restore.forEach((undo) => undo());
});

describe("stepping to the next picture in the lightbox", () => {
  it("keeps the picture up until the next one is decoded", async () => {
    const wrapper = await openOn7();
    expect(shownSrc(wrapper)).toBe(URL_7);

    await wrapper.setProps({ initialImageId: 8 });
    await flush();
    // Still the outgoing picture, never an empty stage.
    expect(shownSrc(wrapper)).toBe(URL_7);

    await finishProbes(URL_8);
    expect(shownSrc(wrapper)).toBe(URL_8);
  });

  it("drops a decode the reader has stepped past", async () => {
    const wrapper = await openOn7();
    await wrapper.setProps({ initialImageId: 8 });
    await flush();
    await wrapper.setProps({ initialImageId: 9 });
    await flush();

    // 8 arrives after the reader moved on to 9: it must not land.
    await finishProbes(URL_8);
    expect(shownSrc(wrapper)).toBe(URL_7);

    await finishProbes(URL_9);
    expect(shownSrc(wrapper)).toBe(URL_9);
  });

  it("keeps the picture up until a video has its first frame", async () => {
    const wrapper = await openOn7();
    await wrapper.setProps({ initialImageId: 10 });
    await flush();

    // The video loads hidden behind the outgoing picture.
    const video = wrapper.find("video.lightbox-video");
    expect(video.exists()).toBe(true);
    expect(video.classes()).toContain("lightbox-incoming--held");
    expect(shownSrc(wrapper)).toBe(URL_7);

    await video.trigger("loadeddata");
    expect(wrapper.find("img.lightbox-img").exists()).toBe(false);
    expect(video.classes()).not.toContain("lightbox-incoming--held");
  });

  async function onVideo10(wrapper) {
    await wrapper.setProps({ initialImageId: 10 });
    await flush();
    await wrapper.find("video.lightbox-video").trigger("loadeddata");
    expect(wrapper.find("canvas").exists()).toBe(false);
  }

  it("keeps a video's last frame up until the next picture loads", async () => {
    const wrapper = await openOn7();
    await onVideo10(wrapper);

    await wrapper.setProps({ initialImageId: 8 });
    await flush();
    // The frame is copied from the video and drawn on the held canvas.
    expect(wrapper.find("canvas").exists()).toBe(true);
    expect(drawImage).toHaveBeenCalled();
    const img = wrapper.find("img.lightbox-img");
    expect(img.attributes("src")).toBe(URL_8);
    expect(img.classes()).toContain("lightbox-incoming--held");

    await img.trigger("load");
    expect(wrapper.find("canvas").exists()).toBe(false);
    expect(img.classes()).not.toContain("lightbox-incoming--held");
  });

  it("keeps a video's last frame up until the next video has a frame", async () => {
    const wrapper = await openOn7();
    await onVideo10(wrapper);

    await wrapper.setProps({ initialImageId: 11 });
    await flush();
    const video = wrapper.find("video.lightbox-video");
    expect(wrapper.find("canvas").exists()).toBe(true);
    expect(video.classes()).toContain("lightbox-incoming--held");

    await video.trigger("loadeddata");
    expect(wrapper.find("canvas").exists()).toBe(false);
    expect(video.classes()).not.toContain("lightbox-incoming--held");
  });
});

// A delete shows the next picture before the server answers (#3836).
describe("deleting the picture on screen", () => {
  const openWithThumbs = () =>
    openOn7(({ id }) => ({ thumbnail: `/thumb-${id}.webp` }));
  const thumb = (id) => `http://test/thumb-${id}.webp`;

  it("shows a next picture that is already loaded, not its thumbnail (#4240)", async () => {
    const wrapper = await openWithThumbs();
    await wrapper.find("img.lightbox-img").trigger("load");
    await finishProbes(URL_8);

    wrapper.vm.previewDelete([7]);
    await wrapper.vm.$nextTick();
    expect(shownSrc(wrapper)).not.toBe(thumb(8));
    await flush();
    expect(shownSrc(wrapper)).toBe(URL_8);
  });

  it("keeps the thumbnail up until the next picture is decoded", async () => {
    const wrapper = await openWithThumbs();
    const clear = wrapper.vm.previewDelete([7]);
    await flush();
    expect(shownSrc(wrapper)).toBe(thumb(8));

    // The server answers first: the deleted picture must not come back.
    wrapper.vm.removePictures([7]);
    clear();
    await flush();
    expect(shownSrc(wrapper)).toBe(thumb(8));

    await finishProbes(URL_8);
    expect(shownSrc(wrapper)).toBe(URL_8);
  });

  it("shows each next thumbnail when pictures are deleted quickly", async () => {
    const wrapper = await openWithThumbs();
    wrapper.vm.previewDelete([7]);
    await flush();
    wrapper.vm.previewDelete([8]);
    await flush();
    expect(shownSrc(wrapper)).toBe(thumb(9));

    await finishProbes(URL_8);
    expect(shownSrc(wrapper)).toBe(thumb(9));
    await finishProbes(URL_9);
    expect(shownSrc(wrapper)).toBe(URL_9);
  });

  it("goes back to the picture still up when the one stepped to is deleted", async () => {
    const wrapper = await openWithThumbs();
    await wrapper.setProps({ initialImageId: 8 });
    await flush();
    expect(shownSrc(wrapper)).toBe(URL_7);

    // Nothing is left after 8, so 7 takes its place.
    wrapper.vm.previewDelete([8, 9, 10, 11]);
    await flush();
    expect(shownSrc(wrapper)).toBe(URL_7);
  });
});

describe("loading the neighbours ahead (#3879)", () => {
  const idOf = (url) => Number(url.match(/pictures\/(\d+)\./)[1]);
  const rows = (from, to, fields = {}) =>
    Array.from({ length: to - from + 1 }, (_, i) => ({
      id: from + i,
      format: "jpg",
      width: 1000,
      height: 1000,
      tags: [],
      ...fields,
    }));
  // 1 2 3, a stack of eight (10 is its cover), 20 21 22 23.
  const STACK = rows(10, 17).map((row, i) => ({
    ...row,
    stack_id: 5,
    stack_position: i,
    stack_count: 8,
  }));
  const WITH_STACK = [...rows(1, 3), ...STACK, ...rows(20, 23)];

  const strip = (wrapper) =>
    wrapper.findComponent({ name: "LightboxFilmstrip" });
  const running = () => probes.filter((p) => p.src && !p.finished);
  const runningIds = () => running().map((p) => idOf(p.src));
  let asked = 0;
  /** Finish everything, as it starts; the ids asked for since last time. */
  async function drain() {
    while (running().length) {
      for (const p of running()) {
        p.finished = true;
        p.onload?.();
      }
      await flush();
    }
    const ids = probes.slice(asked).map((p) => idOf(p.url));
    asked = probes.length;
    return ids;
  }
  const sorted = (ids) => [...ids].sort((a, b) => a - b);

  async function openOn(id, allImages, props = {}) {
    asked = 0;
    const wrapper = mount(Lightbox, {
      props: {
        open: false,
        initialImageId: id,
        allImages,
        backendUrl: "http://test",
        ...props,
      },
      global: { stubs: STUBS },
    });
    await wrapper.setProps({ open: true });
    await flush();
    await flush();
    return wrapper;
  }
  const stageLoads = async (wrapper) => {
    await wrapper.find("img.lightbox-img").trigger("load");
    await flush();
  };
  /** Open, with the strip showing thumbs `first` to `last`. */
  async function openWithStrip(id, allImages, first, last, props) {
    const wrapper = await openOn(id, allImages, props);
    await showStrip(wrapper, first, last);
    await stageLoads(wrapper);
    return wrapper;
  }
  const rest = () => new Promise((r) => setTimeout(r, 230));
  async function showStrip(wrapper, first, last) {
    strip(wrapper).vm.$emit("visible-range", { first, last });
    await rest();
  }
  const key = async (k, mods) => {
    window.dispatchEvent(new KeyboardEvent("keydown", { key: k, ...mods }));
    await flush();
  };
  /** The step's own picture arrives and goes up. */
  async function land(wrapper, id) {
    for (const p of running()) {
      if (idOf(p.src) !== id) continue;
      p.finished = true;
      p.onload?.();
    }
    await flush();
    await flush();
    expect(idOf(shownSrc(wrapper))).toBe(id);
    await stageLoads(wrapper);
  }

  afterEach(() => {
    shareSuffix.value = "";
    apiClient.get.mockImplementation(async () => ({ data: [] }));
  });

  it("holds a folded stack's members and the covers beside it, the likeliest first", async () => {
    const wrapper = await openOn(10, WITH_STACK);
    await stageLoads(wrapper);
    expect(await drain()).toEqual([
      // One step each way: →, Shift+→ (and Ctrl+→), then the same to the left.
      20, 11, 3, 17,
      // Three members and two covers each side, the way right first.
      12, 13, 21, 16, 15, 2,
    ]);
    // Only looked at: the stack is still folded.
    expect(strip(wrapper).props("offsets")).toHaveLength(8);
  });

  it("counts covers from the ends of an open stack, not from the member", async () => {
    const wrapper = await openOn(13, WITH_STACK, {
      initialExpandedStackIds: [5],
    });
    await stageLoads(wrapper);
    expect(await drain()).toEqual([14, 20, 12, 3, 15, 16, 21, 11, 10, 2]);
  });

  it("holds the last member of an open stack before a cover", async () => {
    const wrapper = await openOn(20, WITH_STACK, {
      initialExpandedStackIds: [5],
    });
    await stageLoads(wrapper);
    // →, Ctrl+→ (the same), ← into the stack, Ctrl+← to its cover.
    expect((await drain()).slice(0, 3)).toEqual([21, 17, 10]);
  });

  it("wraps as the steps do", async () => {
    let wrapper = await openOn(23, WITH_STACK);
    await stageLoads(wrapper);
    expect((await drain())[0]).toBe(1);
    wrapper.unmount();

    probes = [];
    wrapper = await openOn(17, WITH_STACK, { initialExpandedStackIds: [5] });
    await stageLoads(wrapper);
    // → leaves the stack, Shift+→ goes round to the cover.
    expect((await drain()).slice(0, 2)).toEqual([20, 10]);
  });

  it("steps out of a stack unfolded only to show one member", async () => {
    const wrapper = await openOn(10, WITH_STACK);
    await key("ArrowRight", { shiftKey: true });
    await land(wrapper, 11);
    const ids = await drain();
    // → is 20, although the next thumb is 12.
    expect(strip(wrapper).props("offsets")).toHaveLength(15);
    expect(ids.indexOf(20)).toBeLessThan(ids.indexOf(12));
    await key("ArrowRight");
    expect(running()).toEqual([]);
    expect(probes.filter((p) => idOf(p.url) === 20)).toHaveLength(1);
  });

  // Thumbs are 96px and 2px apart, so five of them are 488px: the next five
  // start within that, and four end within two thirds of it.
  it.each([
    ["in the middle of the view", 17, 21],
    ["at the right edge of the view", 15, 19],
  ])("holds a strip length ahead and less behind, %s", async (_, first, last) => {
    await openWithStrip(20, rows(1, 40), first, last);
    const ids = await drain();
    expect(sorted(ids)).toEqual([16, 17, 18, 19, 21, 22, 23, 24, 25]);
    // The steps first, then outwards, ahead before behind.
    expect(ids).toEqual([21, 19, 22, 18, 23, 17, 24, 16, 25]);
  });

  it("turns round with the reader", async () => {
    const wrapper = await openWithStrip(20, rows(1, 40), 17, 21);
    await drain();
    await key("ArrowLeft");
    await land(wrapper, 19);
    // Five to the left now. 20 was shown by the stage, not held before.
    expect(await drain()).toEqual([20, 15, 14]);
  });

  it("moves to the thumbs in view once a scrolled strip rests", async () => {
    const wrapper = await openWithStrip(20, rows(1, 40), 17, 21);
    await drain();
    strip(wrapper).vm.$emit("visible-range", { first: 24, last: 28 });
    await flush();
    strip(wrapper).vm.$emit("visible-range", { first: 30, last: 34 });
    await flush();
    expect(await drain()).toEqual([]);
    await rest();
    expect(await drain()).toEqual([33, 32, 34, 31, 35]);
    // The steps' pictures were kept.
    await key("ArrowRight");
    expect(probes.filter((p) => idOf(p.url) === 21)).toHaveLength(1);
  });

  it("does not take a step past the resting view for a scroll", async () => {
    const wrapper = await openWithStrip(20, rows(1, 40), 15, 19);
    await drain();
    await key("ArrowRight");
    await land(wrapper, 21);
    // The strip has not caught up yet: still the pictures round the open one.
    expect(await drain()).toEqual([20, 26]);
  });

  it("ignores the range of a strip that is not drawn", async () => {
    const wrapper = await openWithStrip(20, rows(1, 40), 17, 21);
    await drain();
    await showStrip(wrapper, 0, 0);
    expect(await drain()).toEqual([]);
  });

  it("loads the thumb under the pointer next, and keeps it after", async () => {
    const wrapper = await openWithStrip(20, rows(1, 40), 17, 36);
    expect(runningIds()).toEqual([21, 19]);
    strip(wrapper).vm.$emit("point", { id: 36 });
    await flush();
    const [first] = running();
    first.finished = true;
    first.onload();
    await flush();
    expect(runningIds()).toEqual([19, 36]);
    strip(wrapper).vm.$emit("point", null);
    await flush();
    expect(runningIds()).toEqual([19, 36]);
    await drain();
    expect(probes.filter((p) => idOf(p.url) === 36)).toHaveLength(1);
  });

  it("keeps a pointed thumb the window would not hold, until a step", async () => {
    // In view, but further behind than two thirds of the strip.
    const wrapper = await openWithStrip(20, rows(1, 40), 10, 19);
    expect(await drain()).not.toContain(11);
    strip(wrapper).vm.$emit("point", { id: 11 });
    await flush();
    expect(await drain()).toEqual([11]);
    strip(wrapper).vm.$emit("point", null);
    await flush();
    strip(wrapper).vm.$emit("point", { id: 11 });
    await flush();
    expect(await drain()).toEqual([]);
  });

  it("gathers round a thumb clicked in a scrolled strip at once", async () => {
    const wrapper = await openWithStrip(5, rows(1, 60), 2, 6);
    await drain();
    await showStrip(wrapper, 30, 34);
    await drain();
    strip(wrapper).vm.$emit("select", 32);
    await land(wrapper, 33);
    // 31 to 35 were held while in view; now the strip round 33 as well.
    expect(sorted(await drain())).toEqual([29, 30, 36, 37, 38]);
  });

  it("does not load every thumb a scroll slides under the pointer", async () => {
    const wrapper = await openWithStrip(20, rows(1, 80), 17, 21);
    await drain();
    for (const id of [40, 41, 42]) {
      strip(wrapper).vm.$emit("visible-range", { first: id, last: id + 4 });
      strip(wrapper).vm.$emit("point", null);
      strip(wrapper).vm.$emit("point", { id });
      await flush();
    }
    expect(await drain()).toEqual([]);
    await rest();
    expect((await drain())[0]).toBe(42);
  });

  it("holds less on a phone", async () => {
    const width = window.innerWidth;
    window.innerWidth = 600;
    try {
      const wrapper = await openOn(10, WITH_STACK);
      await stageLoads(wrapper);
      expect(await drain()).toEqual([20, 11, 3, 17, 12, 16]);
      wrapper.unmount();

      probes = [];
      const large = rows(1, 40, { width: 5000, height: 5000 });
      await openWithStrip(20, large, 17, 21);
      // 100 megapixels: four of 25.
      expect(await drain()).toEqual([21, 19, 22, 18]);
    } finally {
      window.innerWidth = width;
    }
  });

  it("holds the steps' pictures only while a clip's frames fill the band", async () => {
    const list = rows(1, 40);
    list[19] = { ...list[19], format: "mp4" };
    const wrapper = await openOn(20, list);
    await showStrip(wrapper, 17, 21);
    // A video streams on its own, so nothing waits for it.
    expect(await drain()).toEqual([21, 19, 22, 18]);
    wrapper.vm.band = "pictures";
    await flush();
    expect(await drain()).toEqual([23, 17, 24, 16, 25]);
  });

  it("holds the same window on a shared link, with its token", async () => {
    shareSuffix.value = "?share=example-token";
    const wrapper = await openOn(10, WITH_STACK);
    await stageLoads(wrapper);
    expect(await drain()).toEqual([20, 11, 3, 17, 12, 13, 21, 16, 15, 2]);
    for (const p of probes) expect(p.src).toMatch(/\?share=example-token$/);
  });

  it("adds the members when their list arrives", async () => {
    let answer;
    apiClient.get.mockImplementation((url) =>
      String(url).includes("/stacks/5/pictures")
        ? new Promise((resolve) => (answer = () => resolve({ data: STACK })))
        : Promise.resolve({ data: [] }),
    );
    const wrapper = await openOn(10, [
      ...rows(1, 3),
      STACK[0],
      ...rows(20, 23),
    ]);
    await stageLoads(wrapper);
    expect(sorted(await drain())).toEqual([2, 3, 20, 21]);
    answer();
    await flush();
    await flush();
    expect(await drain()).toEqual([11, 17, 12, 13, 16, 15]);
  });

  it("waits for the open picture, or for it to fail", async () => {
    let wrapper = await openOn(20, rows(1, 40));
    expect(probes).toEqual([]);
    await stageLoads(wrapper);
    expect(runningIds()).toEqual([21, 19]);
    wrapper.unmount();

    probes = [];
    wrapper = await openOn(20, rows(1, 40));
    await wrapper.find("img.lightbox-img").trigger("error");
    await flush();
    expect(runningIds()).toEqual([21, 19]);
    await drain();

    // A step waits again, for its own picture.
    await key("ArrowRight");
    expect(runningIds()).toEqual([]);
  });

  it("leaves no queue behind when a key is held", async () => {
    const wrapper = await openWithStrip(20, rows(1, 60), 17, 21);
    for (let i = 0; i < 15; i += 1) await key("ArrowRight");
    // Only the one stopped on, with nothing to share the line with.
    expect(runningIds()).toEqual([35]);
    await land(wrapper, 35);
  });

  it("joins the load of a neighbour stepped onto", async () => {
    const wrapper = await openWithStrip(20, rows(1, 40), 17, 21);
    const [neighbour] = running();
    expect(idOf(neighbour.src)).toBe(21);
    await key("ArrowRight");
    expect(neighbour.src).not.toBe("");
    await land(wrapper, 21);
    expect(probes.filter((p) => idOf(p.url) === 21)).toEqual([
      neighbour,
    ]);
  });

  it("never loads a video, and stops at the pixel budget", async () => {
    const large = rows(1, 40, { width: 10000, height: 10000 });
    let wrapper = await openWithStrip(20, large, 17, 21);
    strip(wrapper).vm.$emit("point", { id: 24 });
    await flush();
    // 300 megapixels: three of 100, the steps' and the pointed one first.
    expect(sorted(await drain())).toEqual([19, 21, 24]);
    wrapper.unmount();

    // Larger than the budget each, the steps' pictures are held all the same.
    probes = [];
    const huge = rows(1, 40, { width: 20000, height: 20000 });
    wrapper = await openWithStrip(20, huge, 17, 21);
    expect(await drain()).toEqual([21, 19]);
    wrapper.unmount();

    // With no size to count, only the steps'.
    probes = [];
    const unsized = rows(1, 40, { width: null, height: null });
    wrapper = await openWithStrip(20, unsized, 17, 21);
    expect(await drain()).toEqual([21, 19]);
    wrapper.unmount();

    probes = [];
    const list = rows(1, 40);
    list[20] = { ...list[20], format: "mp4" };
    await openWithStrip(20, list, 17, 21);
    expect(sorted(await drain())).toEqual([16, 17, 18, 19, 22, 23, 24, 25]);
  });

  it("lets go of everything on close", async () => {
    const wrapper = await openWithStrip(20, rows(1, 40), 17, 21);
    expect(running()).toHaveLength(2);
    await wrapper.setProps({ open: false });
    await flush();
    expect(running()).toEqual([]);

    await wrapper.setProps({ open: true });
    await flush();
    // Opened again on the same picture: the stage loads it first again.
    expect(running()).toEqual([]);
    await stageLoads(wrapper);
    expect(running()).toHaveLength(2);
    wrapper.unmount();
    expect(running()).toEqual([]);
  });
});
