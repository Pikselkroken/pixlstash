// Stepping to the next picture (#3774): the picture on screen stays until the
// next one is decoded, then the two change in one frame. The keyed <img> used
// to swap at once, so the stage stood empty while the new file loaded.
//
// jsdom loads no images, so `Image` is replaced by a probe the test finishes
// by hand, and the shown <img> is made to report a decoded bitmap.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

vi.mock("../../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  onSessionReset: () => () => {},
  sessionContext: { value: null },
  apiClient: {
    get: vi.fn(async () => ({ data: [] })),
    post: vi.fn(),
    delete: vi.fn(),
  },
  appendShareToken: (u) => u,
  isReadOnly: { value: false },
}));

import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import Lightbox from "./Lightbox.vue";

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

async function openOn7() {
  const wrapper = mount(Lightbox, {
    props: {
      open: false,
      initialImageId: 7,
      allImages: [
        { id: 7, format: "jpg", tags: [] },
        { id: 8, format: "jpg", tags: [] },
        { id: 9, format: "jpg", tags: [] },
        { id: 10, format: "mp4", tags: [] },
      ],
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
beforeEach(() => {
  setActivePinia(createPinia());
  probes = [];
  vi.stubGlobal("Image", ProbeImage);
  // The shown <img> holds a decoded bitmap.
  const proto = HTMLImageElement.prototype;
  restore = ["complete", "naturalWidth", "naturalHeight"].map((key) => {
    const desc = Object.getOwnPropertyDescriptor(proto, key);
    Object.defineProperty(proto, key, {
      configurable: true,
      get: () => (key === "complete" ? true : 100),
    });
    return () => Object.defineProperty(proto, key, desc);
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
    expect(video.classes()).toContain("lightbox-video--held");
    expect(shownSrc(wrapper)).toBe(URL_7);

    await video.trigger("loadeddata");
    expect(wrapper.find("img.lightbox-img").exists()).toBe(false);
    expect(video.classes()).not.toContain("lightbox-video--held");
  });
});
