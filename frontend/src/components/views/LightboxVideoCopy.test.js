// A clip the browser refuses gets a playable copy, and a clip with sound its
// waveform under the frames (#2807).

import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

import Lightbox from "./Lightbox.vue";
import { useSidebarStore } from "../../stores/useSidebarStore";
import {
  fetchVideoCopyStatus,
  fetchWaveform,
  requestVideoCopy,
} from "../../api/pictures";

enableAutoUnmount(afterEach);

vi.mock("../../utils/apiClient", async () => ({
  API_BASE_URL: "/api/v1",
  onSessionReset: () => () => {},
  sessionContext: { value: null },
  apiClient: {
    get: vi.fn(async (url) => {
      if (String(url).includes("/recipe")) {
        return { data: { available: false, reason: "no_prompt_chunk" } };
      }
      if (String(url).includes("/workflow")) {
        const e = new Error("no workflow");
        e.response = { status: 404 };
        throw e;
      }
      return { data: [] };
    }),
    post: vi.fn(),
    delete: vi.fn(),
  },
  appendShareToken: (u) => u,
  isReadOnly: (await import("vue")).ref(false),
}));

vi.mock("../../api/pictures", async (importOriginal) => ({
  ...(await importOriginal()),
  fetchWaveform: vi.fn(),
  fetchVideoCopyStatus: vi.fn(),
  requestVideoCopy: vi.fn(),
}));

const STUBS = {
  RailTags: true,
  LightboxFilmstrip: {
    name: "LightboxFilmstrip",
    template:
      "<div class='film-stub'><slot name='lead' /><slot name='clip' /></div>",
    methods: { reveal() {} },
  },
  LightboxDescriptionPanel: {
    name: "LightboxDescriptionPanel",
    template: "<div />",
    methods: { cancelEditDescription() {}, resetCopyState() {} },
  },
  LightboxRecipePanel: true,
  LightboxEditPanel: true,
  AddToEntityControl: true,
  CharacterEditor: true,
  PluginParametersUI: true,
  VTooltip: true,
};

const PICTURES = [
  { id: 7, tags: [], format: "png" },
  {
    id: 9,
    tags: [],
    format: "mov",
    width: 1280,
    height: 720,
    thumbnail: "/pictures/thumbnails/9.webp?v=a1",
  },
  // A clip whose size the library does not know.
  { id: 11, tags: [], format: "mp4" },
];

const PREPARING = {
  state: "preparing",
  format: "ProRes",
  estimate_seconds: 3,
  remaining_seconds: 2,
  duration_seconds: 6,
};

const settle = async () => {
  await flushPromises();
  await flushPromises();
};

async function openOn(id, { attachTo, pictures = PICTURES } = {}) {
  const wrapper = mount(Lightbox, {
    attachTo,
    props: {
      open: false,
      initialImageId: id,
      allImages: pictures,
      backendUrl: "http://test",
      tagUpdate: { key: 0, pictureIds: [] },
      descriptionUpdate: { key: 0, pictureIds: [] },
      smartScoreUpdate: { key: 0, pictureIds: [] },
    },
    global: { stubs: STUBS },
  });
  await wrapper.setProps({ open: true });
  await settle();
  return wrapper;
}

/** The browser says it cannot play what the <video> holds. */
async function refuse(wrapper, code = 4) {
  const video = wrapper.find("video").element;
  Object.defineProperty(video, "error", { value: { code, message: "nope" } });
  video.dispatchEvent(new Event("error"));
  await settle();
}

/** The browser loads the clip with sound but without its picture (a codec it
 * has no decoder for, such as ProRes): no error, a picture of 0 x 0. */
async function loadWithoutPicture(wrapper) {
  wrapper.find("video").element.dispatchEvent(new Event("loadedmetadata"));
  await settle();
}

const box = (w) => w.find(".lightbox-video-error");
const hint = (w) => w.find(".lightbox-copy-hint");
const board = (w) => w.findComponent({ name: "VideoStoryboard" });

beforeEach(() => {
  localStorage.clear();
  setActivePinia(createPinia());
  useSidebarStore().lightboxRailOpen = true;
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  fetchWaveform.mockReset().mockResolvedValue({ duration: null, peaks: null });
  fetchVideoCopyStatus.mockReset();
  requestVideoCopy.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("a clip's sound and place", () => {
  const CLIPS = [
    { id: 9, tags: [], format: "mov" },
    { id: 7, tags: [], format: "png" },
    { id: 11, tags: [], format: "mp4" },
  ];
  const step = async (key) => {
    window.dispatchEvent(new KeyboardEvent("keydown", { key }));
    await settle();
    vi.runOnlyPendingTimers();
    await settle();
  };
  const next = () => step("ArrowRight");
  /** A <video> whose metadata has not loaded yet, recording the seek and play. */
  function loading(el) {
    let ready = 0;
    const seen = {
      time: null,
      play: vi.fn(() => Promise.resolve()),
      pause: vi.fn(),
    };
    Object.defineProperty(el, "readyState", { get: () => ready });
    Object.defineProperty(el, "currentTime", {
      get: () => seen.time ?? 0,
      set: (t) => {
        seen.time = t;
      },
    });
    el.play = seen.play;
    el.pause = seen.pause;
    seen.loaded = async () => {
      ready = 1;
      el.dispatchEvent(new Event("loadedmetadata"));
      await settle();
    };
    return seen;
  }

  it("keeps the sound chosen on one clip for the next, past a still picture", async () => {
    const w = await openOn(9, { pictures: CLIPS });
    const first = w.find("video").element;
    first.muted = true;
    first.volume = 0.4;
    first.dispatchEvent(new Event("volumechange"));
    await next();
    expect(w.find("video").exists()).toBe(false);
    await next();
    const third = w.find("video").element;
    expect(third).not.toBe(first);
    expect(third.muted).toBe(true);
    expect(third.volume).toBeCloseTo(0.4);
  });

  it("starts the next lightbox with the sound saved last", async () => {
    const first = await openOn(9);
    const el = first.find("video").element;
    el.muted = true;
    el.volume = 0.3;
    el.dispatchEvent(new Event("volumechange"));
    first.unmount();

    const again = await openOn(9);
    const video = again.find("video").element;
    expect(video.muted).toBe(true);
    expect(video.volume).toBeCloseTo(0.3);
  });

  it("ignores a bad saved sound, clamps the volume and says so", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const KEY = "pixlstash.lightboxVideoSound";
    localStorage.setItem(KEY, JSON.stringify({ muted: "yes", volume: -2 }));
    const clamped = await openOn(9);
    expect(clamped.find("video").element.muted).toBe(false);
    expect(clamped.find("video").element.volume).toBe(0);
    expect(warn).toHaveBeenCalledWith(
      expect.stringContaining("has a bad muted and volume"),
    );
    clamped.unmount();

    warn.mockClear();
    localStorage.setItem(KEY, "{not json");
    const broken = await openOn(9);
    expect(broken.find("video").element.muted).toBe(false);
    expect(broken.find("video").element.volume).toBe(1);
    expect(warn).toHaveBeenCalledWith(
      expect.stringContaining("Ignoring the saved clip sound {not json"),
      expect.any(SyntaxError),
    );
    warn.mockRestore();
  });

  it("hands a playing clip's place and sound to the other window", async () => {
    const from = await openOn(9);
    const el = from.find("video").element;
    Object.defineProperty(el, "paused", { get: () => false });
    Object.defineProperty(el, "currentTime", { get: () => 12.5 });
    el.muted = true;
    el.dispatchEvent(new Event("volumechange"));
    const state = from.vm.handoffState();
    expect(state.video).toEqual({
      id: 9,
      time: 12.5,
      playing: true,
      origin: null,
    });
    expect(state.sound).toEqual({ muted: true, volume: 1 });
    from.unmount();

    const to = await openOn(9);
    const video = to.find("video").element;
    const seen = loading(video);
    to.vm.restoreHandoff(state);
    expect(video.muted).toBe(true);
    expect(seen.play).not.toHaveBeenCalled();
    await seen.loaded();
    expect(seen.time).toBe(12.5);
    expect(seen.play).toHaveBeenCalledTimes(1);
  });

  it("seeks a paused clip and pauses it, and leaves a refused play there", async () => {
    const to = await openOn(9);
    const seen = loading(to.find("video").element);
    to.vm.restoreHandoff({ video: { id: 9, time: 0, playing: false } });
    await seen.loaded();
    expect(seen.time).toBe(0);
    expect(seen.pause).toHaveBeenCalledTimes(1);
    expect(seen.play).not.toHaveBeenCalled();

    const again = await openOn(9);
    const blocked = loading(again.find("video").element);
    blocked.play.mockRejectedValue(new DOMException("no gesture", "NotAllowedError"));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    again.vm.restoreHandoff({ video: { id: 9, time: 3, playing: true } });
    await blocked.loaded();
    expect(blocked.time).toBe(3);
    expect(warn).toHaveBeenCalledWith(
      expect.stringContaining("Could not resume picture 9"),
      expect.any(DOMException),
    );
    warn.mockRestore();
  });

  it("drops a handed clip when the lightbox closes before it loads", async () => {
    const to = await openOn(9);
    to.vm.restoreHandoff({ video: { id: 9, time: 3, playing: true } });
    await to.setProps({ open: false });
    await settle();
    await to.setProps({ open: true });
    await settle();
    const seen = loading(to.find("video").element);
    await seen.loaded();
    expect(seen.time).toBe(null);
    expect(seen.play).not.toHaveBeenCalled();
  });

  it("drops a handed clip when another picture is shown before it loads", async () => {
    const to = await openOn(9, { pictures: CLIPS });
    to.vm.restoreHandoff({ video: { id: 9, time: 3, playing: true } });
    await next();
    await step("ArrowLeft");
    const seen = loading(to.find("video").element);
    await seen.loaded();
    expect(seen.time).toBe(null);
    expect(seen.play).not.toHaveBeenCalled();
  });
});

describe("a playable copy of a clip the browser refuses", () => {
  it("asks for one, unconfirmed, the moment the browser refuses the file", async () => {
    requestVideoCopy.mockResolvedValue(PREPARING);
    const w = await openOn(9);
    expect(w.find("video").attributes("src")).toBe("http://test/pictures/9.mov");
    await refuse(w);
    expect(requestVideoCopy).toHaveBeenCalledWith(9, { confirm: false });
  });

  it("asks for nothing when the failure is not 'format not supported'", async () => {
    const w = await openOn(9);
    await refuse(w, 2);
    expect(requestVideoCopy).not.toHaveBeenCalled();
    expect(box(w).text()).toContain("Your browser cannot play this video format (MOV).");
  });

  it("plays a ready copy in place of the original", async () => {
    requestVideoCopy.mockResolvedValue({ state: "ready" });
    const w = await openOn(9);
    await refuse(w);
    expect(box(w).exists()).toBe(false);
    expect(w.find("video").attributes("src")).toBe("/api/v1/pictures/video-copies/9.mp4");
  });

  it("plays an existing copy for a share token that may not start one", async () => {
    requestVideoCopy.mockRejectedValue({ response: { status: 403 } });
    fetchVideoCopyStatus.mockResolvedValue({ state: "ready" });
    const w = await openOn(9);
    await refuse(w);
    expect(fetchVideoCopyStatus).toHaveBeenCalledWith(9);
    expect(w.find("video").attributes("src")).toBe("/api/v1/pictures/video-copies/9.mp4");
  });

  it("does not ask again when the copy will not play either", async () => {
    requestVideoCopy.mockResolvedValue({ state: "ready" });
    const w = await openOn(9);
    await refuse(w);
    await refuse(w);
    expect(requestVideoCopy).toHaveBeenCalledTimes(1);
    expect(box(w).text()).toContain("Your browser cannot play this video format");
  });

  it("asks for one when the clip loads with its sound but without its picture", async () => {
    requestVideoCopy.mockResolvedValue(PREPARING);
    const w = await openOn(9);
    await loadWithoutPicture(w);
    expect(requestVideoCopy).toHaveBeenCalledWith(9, { confirm: false });
    expect(box(w).text()).toContain("Preparing a playable copy");
  });

  it("asks for nothing when the clip loads with its picture", async () => {
    const w = await openOn(9);
    const video = w.find("video").element;
    Object.defineProperty(video, "videoWidth", { value: 1280 });
    Object.defineProperty(video, "videoHeight", { value: 720 });
    await loadWithoutPicture(w);
    expect(requestVideoCopy).not.toHaveBeenCalled();
    expect(box(w).exists()).toBe(false);
  });

  it("asks for nothing when the library does not know the clip has a picture", async () => {
    const w = await openOn(11);
    await loadWithoutPicture(w);
    expect(requestVideoCopy).not.toHaveBeenCalled();
    expect(box(w).exists()).toBe(false);
  });

  it("does not ask again when the copy loads without its picture too", async () => {
    requestVideoCopy.mockResolvedValue({ state: "ready" });
    const w = await openOn(9);
    await loadWithoutPicture(w);
    expect(w.find("video").attributes("src")).toBe("/api/v1/pictures/video-copies/9.mp4");
    await loadWithoutPicture(w);
    expect(requestVideoCopy).toHaveBeenCalledTimes(1);
    expect(box(w).text()).toContain("Your browser cannot play this video format");
  });

  it("says a short copy is being prepared, and polls until it is ready", async () => {
    requestVideoCopy.mockResolvedValue(PREPARING);
    fetchVideoCopyStatus.mockResolvedValueOnce(PREPARING).mockResolvedValueOnce({ state: "ready" });
    const w = await openOn(9);
    await refuse(w);
    expect(box(w).text()).toContain("Preparing a playable copy");
    expect(box(w).text()).toContain(
      "About 2 seconds. This browser can't play ProRes, so PixlStash makes an MP4 copy once and keeps it.",
    );
    expect(hint(w).text()).toBe("Frames seek once the copy plays");
    // The strip still shows the original's frames meanwhile.
    expect(board(w).exists()).toBe(true);

    await vi.advanceTimersByTimeAsync(1999);
    expect(fetchVideoCopyStatus).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    await settle();
    expect(fetchVideoCopyStatus).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(2000);
    await settle();
    expect(fetchVideoCopyStatus).toHaveBeenCalledTimes(2);
    expect(w.find("video").attributes("src")).toBe("/api/v1/pictures/video-copies/9.mp4");
    expect(hint(w).exists()).toBe(false);
  });

  it("offers a long copy, and makes it only when asked", async () => {
    requestVideoCopy
      .mockResolvedValueOnce({
        state: "offered",
        format: "ProRes",
        estimate_seconds: 118,
        duration_seconds: 252,
      })
      .mockResolvedValueOnce({
        ...PREPARING,
        estimate_seconds: 118,
        remaining_seconds: 100,
      });
    const w = await openOn(9);
    await refuse(w);
    expect(box(w).text()).toContain("This browser can't play ProRes");
    expect(box(w).text()).toContain(
      "A playable copy of this 4 min 12 s clip takes about 2 minutes to make. It is made once and kept.",
    );
    await vi.advanceTimersByTimeAsync(10000);
    expect(fetchVideoCopyStatus).not.toHaveBeenCalled();

    const make = box(w).findAll("button").find((b) => b.text().includes("Make a playable copy"));
    await make.trigger("click");
    await settle();
    expect(requestVideoCopy).toHaveBeenLastCalledWith(9, { confirm: true });
    expect(box(w).text()).toContain("Making a playable copy");
    expect(box(w).text()).toContain("About 1 min 40 s left.");
    fetchVideoCopyStatus.mockResolvedValue({ state: "ready" });
    await vi.advanceTimersByTimeAsync(2000);
    expect(fetchVideoCopyStatus).toHaveBeenCalledTimes(1);
  });

  it("keeps the keyboard in the box, then on the stage once the clip plays", async () => {
    requestVideoCopy
      .mockResolvedValueOnce({ state: "offered", format: "ProRes", estimate_seconds: 60 })
      .mockResolvedValueOnce({ ...PREPARING, estimate_seconds: 60 });
    fetchVideoCopyStatus.mockResolvedValue({ state: "ready" });
    const w = await openOn(9, { attachTo: document.body });
    await refuse(w);
    const make = box(w).findAll("button").find((b) => b.text().includes("Make a playable copy"));
    make.element.focus();
    await make.trigger("click");
    await settle();
    expect(document.activeElement).toBe(w.find(".lightbox-video-download-btn").element);
    await vi.advanceTimersByTimeAsync(2000);
    await settle();
    expect(w.find("video").exists()).toBe(true);
    expect(document.activeElement).toBe(w.find(".lightbox-canvas").element);
  });

  it("names 'this format' when the server cannot", async () => {
    requestVideoCopy.mockResolvedValue({ ...PREPARING, format: null });
    const w = await openOn(9);
    await refuse(w);
    expect(box(w).text()).toContain("This browser can't play this format, so");
  });

  it("stops polling when the lightbox steps to another picture", async () => {
    requestVideoCopy.mockResolvedValue(PREPARING);
    fetchVideoCopyStatus.mockResolvedValue(PREPARING);
    const w = await openOn(9);
    await refuse(w);
    await w.setProps({ initialImageId: 7 });
    await settle();
    await vi.advanceTimersByTimeAsync(10000);
    expect(fetchVideoCopyStatus).not.toHaveBeenCalled();
  });

  it("stops polling when the lightbox goes away", async () => {
    requestVideoCopy.mockResolvedValue(PREPARING);
    const w = await openOn(9);
    await refuse(w);
    w.unmount();
    await vi.advanceTimersByTimeAsync(10000);
    expect(fetchVideoCopyStatus).not.toHaveBeenCalled();
  });

  it("ends at the plain box when the copy fails, and asks no more", async () => {
    requestVideoCopy.mockResolvedValue(PREPARING);
    fetchVideoCopyStatus.mockResolvedValue({
      state: "failed",
      detail: "The copy could not be made.",
    });
    const w = await openOn(9);
    await refuse(w);
    await vi.advanceTimersByTimeAsync(2000);
    await settle();
    expect(box(w).text()).toContain("Your browser cannot play this video format (MOV).");
    expect(box(w).text()).toContain("The copy could not be made.");
    expect(hint(w).exists()).toBe(false);
    await vi.advanceTimersByTimeAsync(10000);
    expect(fetchVideoCopyStatus).toHaveBeenCalledTimes(1);
    expect(requestVideoCopy).toHaveBeenCalledTimes(1);
  });
});

// A mouse click on the clip's own controls leaves focus on that control, where
// the browser keeps every key from the page. The press itself never reaches the
// page, only the pointer's movement over the clip and the media event the press
// fires. The lightbox moves focus back to the <video> on that pair, and never on
// focus alone: a screen reader moves focus with no key the page sees.
describe("keys after a click on the clip's controls", () => {
  async function focusedClip() {
    const w = await openOn(9, { attachTo: document.body });
    const video = w.find("video").element;
    // jsdom has no controls to click: focus the <video> as the browser does,
    // then watch for the lightbox focusing it again.
    video.tabIndex = 0;
    video.focus();
    const refocus = vi.spyOn(video, "focus");
    return { w, video, refocus };
  }

  const pointerOn = (video, buttons = 0) =>
    video.dispatchEvent(new MouseEvent("pointermove", { bubbles: true, buttons }));
  const dragStart = (video) => {
    const drag = new Event("dragstart", { bubbles: true, cancelable: true });
    video.dispatchEvent(drag);
    return drag;
  };

  it("takes focus back after a press on a control under the pointer", async () => {
    const { video, refocus } = await focusedClip();
    pointerOn(video);
    for (const type of ["play", "pause", "seeking", "volumechange", "ratechange"]) {
      refocus.mockClear();
      video.dispatchEvent(new Event(type));
      expect(refocus, type).toHaveBeenCalledWith({ preventScroll: true });
    }
  });

  it("never moves focus that arrived on its own, as a screen reader moves it", async () => {
    const { video, refocus } = await focusedClip();
    video.dispatchEvent(new Event("focusin", { bubbles: true }));
    video.dispatchEvent(new Event("seeking"));
    pointerOn(video);
    video.dispatchEvent(new Event("focusin", { bubbles: true }));
    expect(refocus).not.toHaveBeenCalled();
  });

  it("leaves a control reached by Tab alone until the pointer is back on the clip", async () => {
    const { video, refocus } = await focusedClip();
    pointerOn(video);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Tab" }));
    video.dispatchEvent(new Event("seeking"));
    expect(refocus).not.toHaveBeenCalled();

    pointerOn(video);
    video.dispatchEvent(new Event("seeking"));
    expect(refocus).toHaveBeenCalledWith({ preventScroll: true });
  });

  it("does not act once the pointer has left the clip", async () => {
    const { video, refocus } = await focusedClip();
    pointerOn(video);
    video.dispatchEvent(new Event("pointerleave"));
    video.dispatchEvent(new Event("pause"));
    expect(refocus).not.toHaveBeenCalled();
  });

  it("leaves Space on the clip to the clip, so a press after Play pauses it", async () => {
    const { w, video } = await focusedClip();
    pointerOn(video);
    video.dispatchEvent(new Event("play"));
    const press = new KeyboardEvent("keydown", { key: " ", bubbles: true, cancelable: true });
    video.dispatchEvent(press);
    await settle();
    expect(press.defaultPrevented).toBe(false);
    expect(w.find(".lightbox-shell").classes()).not.toContain("chrome-hidden");
  });

  it("lets a drag that starts on a control move the control, not the clip", async () => {
    const { video } = await focusedClip();
    pointerOn(video);
    video.dispatchEvent(new Event("seeking"));
    pointerOn(video, 1);
    expect(dragStart(video).defaultPrevented).toBe(true);
  });

  it("still lets a drag on the picture carry the clip out", async () => {
    const { video } = await focusedClip();
    pointerOn(video);
    pointerOn(video, 1);
    expect(dragStart(video).defaultPrevented).toBe(false);

    video.dispatchEvent(new Event("seeking"));
    pointerOn(video);
    pointerOn(video, 1);
    expect(dragStart(video).defaultPrevented).toBe(false);
  });

  it("does not pull focus to a clip that does not have it", async () => {
    const { video, refocus } = await focusedClip();
    pointerOn(video);
    video.blur();
    video.dispatchEvent(new Event("play"));
    expect(refocus).not.toHaveBeenCalled();
  });
});

describe("the waveform under the frames", () => {
  it("hands the strip the clip's peaks", async () => {
    const wave = { duration: 5, peaks: [0.1, 0.9] };
    fetchWaveform.mockResolvedValue(wave);
    const w = await openOn(9);
    expect(fetchWaveform).toHaveBeenCalledWith(9);
    expect(board(w).props("waveform")).toEqual(wave);
  });

  it("hands it nothing when the server has no waveform to give", async () => {
    const err = new Error("no ffmpeg");
    err.response = { status: 503 };
    fetchWaveform.mockRejectedValue(err);
    const w = await openOn(9);
    expect(board(w).props("waveform")).toBe(null);
  });

  it("does not ask on a picture", async () => {
    await openOn(7);
    expect(fetchWaveform).not.toHaveBeenCalled();
  });
});
