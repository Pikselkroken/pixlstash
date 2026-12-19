// Lightbox turn refresh (#1419) - when a picture's BYTES are rewritten
// somewhere other than this lightbox (an undo or redo of a rotate, a rotate made
// in another tab), the open lightbox must turn the picture without being closed
// and reopened.
//
// Two defects, one visible symptom:
//
//   1. Nothing told the lightbox. The grid's card refresh is deferred under an
//      open lightbox, and the lightbox re-reads `orientation` (which is what its
//      `<img>` URL's `?v=o<n>` is built from) only when the displayed card
//      changes. Fixed by `wsOrientationUpdate`.
//   2. Telling it was not enough. The lightbox re-seeds the open card from the
//      sequence FROZEN when the lightbox opened, and that snapshot kept the
//      pre-rotate `orientation` - so the very next replacement of the
//      `allImages` array (which `applyRotatedCards` performs right after a
//      rotate) turned the picture back to how it was. Fixed on `develop` in
//      parallel with this branch, from the local-rotate side: the frozen
//      snapshot is patched, and the re-seed preserves the byte fields for rows
//      the patch cannot reach. LightboxRotate.test.js owns both.
//
// Everything here is a mounted regression and the assertion is the `<img>`'s
// src, which is what the user actually sees. Assertions about copies of the
// source declared inside the test file prove nothing about the source, so there
// are none.

import { afterEach, describe, it, expect, vi, beforeEach } from "vitest";

// `AppInspector`'s tab band renders a `VIcon` imported from the Vuetify barrel
// (#1313 gave the lightbox pane Info | Recipe tabs), and this suite mounts the
// overlay without the Vuetify plugin. Stub the barrel, per
// `testing/vuetifyStubs.js`: nothing here needs Vuetify's real behaviour.
vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

// Statically imported for the same reason LightboxDetectionRefresh.test.js
// does it: `vi.mock` is hoisted above every import, so a lazy import buys no
// mock ordering and only moves this 5.7k-line SFC's compile cost inside the
// first test's timeout.
import Lightbox from "./Lightbox.vue";

enableAutoUnmount(afterEach);

// The orientation the metadata endpoint currently reports for picture 7. The
// tests move it the way a rotate and its undo do.
let metadataOrientation = 6;
// Skin-detail results by picture id, as the original endpoint answers them.
let skinOriginals = {};
const getMock = vi.fn(async (url) => {
  if (typeof url === "string" && url.includes("/skin-detail/original")) {
    return { data: skinOriginals[url.match(/pictures\/(\d+)/)?.[1]] ?? null };
  }
  if (typeof url === "string" && url.includes("/metadata")) {
    return {
      data: {
        id: Number(url.match(/pictures\/(\d+)/)?.[1] ?? 7),
        format: "jpg",
        orientation: metadataOrientation,
        tags: [],
      },
    };
  }
  if (typeof url === "string" && url.includes("/workflow")) {
    const e = new Error("no workflow");
    e.response = { status: 404 };
    throw e;
  }
  return { data: [] };
});

vi.mock("../../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  onSessionReset: () => () => {},
  sessionContext: { value: null },
  apiClient: { get: (...a) => getMock(...a), post: vi.fn(), delete: vi.fn() },
  appendShareToken: (u) => u,
  isReadOnly: { value: false },
}));

const STUBS = {
  RailTags: true,
  LightboxFilmstrip: true,
  // Thin real component: the lightbox's close watcher calls back into this
  // panel's exposed methods, so a bare `true` stub throws on close.
  LightboxDescriptionPanel: {
    name: "LightboxDescriptionPanel",
    methods: {
      cancelEditDescription() {},
      resetCopyState() {},
    },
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

const fullImageSrc = (wrapper) =>
  wrapper.find("img.lightbox-img").attributes("src") || "";

const callsMatching = (fragment) =>
  getMock.mock.calls.filter(
    ([url]) => typeof url === "string" && url.includes(fragment),
  ).length;

async function openLightboxOnCard7() {
  const wrapper = mount(Lightbox, {
    props: {
      open: false,
      initialImageId: 7,
      allImages: [{ id: 7, format: "jpg", orientation: 6, tags: [] }],
      backendUrl: "http://test",
      tagUpdate: { key: 0, pictureIds: [] },
      descriptionUpdate: { key: 0, pictureIds: [] },
      smartScoreUpdate: { key: 0, pictureIds: [] },
      detectionUpdate: { key: 0, pictureIds: [] },
      textUpdate: { key: 0, pictureIds: [] },
      orientationUpdate: { key: 0, pictureIds: [] },
    },
    global: { stubs: STUBS },
  });
  await wrapper.setProps({ open: true });
  await flush();
  await flush();
  return wrapper;
}

beforeEach(() => {
  setActivePinia(createPinia());
  metadataOrientation = 6;
  skinOriginals = {};
  getMock.mockClear();
});

describe("the open lightbox follows a turn made elsewhere", () => {
  it("turns the picture back when an undo of a rotate lands on the open card", async () => {
    const wrapper = await openLightboxOnCard7();
    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/7.jpg?v=o6");

    metadataOrientation = 1; // the undo restored the pre-rotate orientation
    await wrapper.setProps({ orientationUpdate: { key: 1, pictureIds: [7] } });
    await flush();
    await flush();

    // Orientation 1 is upright, so the cache-buster drops entirely. Asserted as
    // the whole URL rather than as "no longer says o6": a record that had lost
    // its orientation altogether would also stop saying o6, and would be a bug.
    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/7.jpg");
  });

  it("turns it again on the redo", async () => {
    const wrapper = await openLightboxOnCard7();

    metadataOrientation = 1;
    await wrapper.setProps({ orientationUpdate: { key: 1, pictureIds: [7] } });
    await flush();
    await flush();
    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/7.jpg");

    metadataOrientation = 6;
    await wrapper.setProps({ orientationUpdate: { key: 2, pictureIds: [7] } });
    await flush();
    await flush();
    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/7.jpg?v=o6");
  });

  // Defect 2, end to end. `applyRotatedCards` hands the grid a NEW
  // allGridImages array, and the lightbox re-seeds the open card whenever that
  // prop moves - from the snapshot frozen at open, not from the array it is
  // handed, so a correctly-rotated record does not save it either.
  //
  // TWO mechanisms keep the turn now, and they are redundant for the case here,
  // so this test fails only when BOTH are gone (verified): `fetchLightboxMetadata`
  // patches the frozen snapshot's orientation, and `setLightboxImageById`
  // preserves the byte fields for a row that patch never reaches. Each is
  // pinned individually by LightboxRotate.test.js, which owns them. What
  // this one holds is the whole #1419 chain - socket signal through to the
  // `<img>` - which neither of those exercises.
  it("keeps the new orientation when the grid replaces its image array", async () => {
    const wrapper = await openLightboxOnCard7();

    metadataOrientation = 1;
    await wrapper.setProps({ orientationUpdate: { key: 1, pictureIds: [7] } });
    await flush();
    await flush();
    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/7.jpg");

    // What ImageGrid.applyRotatedCards does when it lands the rotate.
    await wrapper.setProps({
      allImages: [{ id: 7, format: "jpg", orientation: 1, tags: [] }],
    });
    await flush();
    await flush();

    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/7.jpg");
  });

  // The signal names the pictures it turned and the watcher is gated on them, so
  // a frame about other pictures costs nothing at all - not even a metadata
  // read. `pictureText.refresh()` clears the viewer's word selection, so firing
  // on somebody else's turn is a visible loss, and a 200-id rotate or a 64-id
  // background batch names other pictures most of the time.
  it("does nothing at all for a turn that names other pictures", async () => {
    const wrapper = await openLightboxOnCard7();
    const before = getMock.mock.calls.length;

    metadataOrientation = 1; // would be picked up by a wrongly-ungated refresh
    await wrapper.setProps({
      orientationUpdate: { key: 1, pictureIds: [4, 9] },
    });
    await flush();
    await flush();

    expect(getMock.mock.calls.length).toBe(before);
    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/7.jpg?v=o6");
  });

  it("re-reads the boxes and the text when the open picture is turned", async () => {
    const wrapper = await openLightboxOnCard7();
    const detectionsBefore = callsMatching("/detections");
    const facesBefore = callsMatching("/faces");

    metadataOrientation = 1;
    await wrapper.setProps({ orientationUpdate: { key: 1, pictureIds: [7] } });
    await flush();
    await flush();

    expect(callsMatching("/detections")).toBeGreaterThan(detectionsBefore);
    expect(callsMatching("/faces")).toBeGreaterThan(facesBefore);
  });

  it("ignores a repeated signal key", async () => {
    const wrapper = await openLightboxOnCard7();
    const before = getMock.mock.calls.length;

    metadataOrientation = 1;
    await wrapper.setProps({ orientationUpdate: { key: 1, pictureIds: [7] } });
    await flush();
    await flush();
    const afterFirst = getMock.mock.calls.length;
    expect(afterFirst).toBeGreaterThan(before);

    // Same key again: already processed.
    await wrapper.setProps({
      orientationUpdate: { key: 1, pictureIds: [7, 8] },
    });
    await flush();
    await flush();
    expect(getMock.mock.calls.length).toBe(afterFirst);
  });

  it("ignores the signal while the lightbox is closed", async () => {
    const wrapper = await openLightboxOnCard7();
    await wrapper.setProps({ open: false });
    await flush();
    const before = getMock.mock.calls.length;

    metadataOrientation = 1;
    await wrapper.setProps({ orientationUpdate: { key: 1, pictureIds: [7] } });
    await flush();
    await flush();

    expect(getMock.mock.calls.length).toBe(before);
  });

  // A reopened socket replays none of the frames above, and its signal names no
  // picture.
  it("re-reads the open picture when the live stream reopens", async () => {
    const wrapper = await openLightboxOnCard7();
    const detectionsBefore = callsMatching("/detections");
    const facesBefore = callsMatching("/faces");

    metadataOrientation = 1;
    await wrapper.setProps({ resync: { key: 1 } });
    await flush();
    await flush();

    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/7.jpg");
    expect(callsMatching("/detections")).toBeGreaterThan(detectionsBefore);
    expect(callsMatching("/faces")).toBeGreaterThan(facesBefore);
  });
});

describe("a picture's new pixels", () => {
  // A redraw rewrites a picture under the same id: the pixels signal gives the full picture a `p=` stamp, so the
  // browser reads it again. Stepping between pictures must stamp none of them, or every step refetches.
  it("are fetched again for that picture only, never for a step to another", async () => {
    const card = (id, thumb) => ({
      id,
      format: "jpg",
      orientation: 1,
      tags: [],
      thumbnail: `http://test/thumbnails/${id}.webp?v=${thumb}`,
    });
    metadataOrientation = 1;
    const wrapper = mount(Lightbox, {
      props: {
        open: false,
        initialImageId: 7,
        allImages: [card(7, "a"), card(8, "a")],
        backendUrl: "http://test",
      },
      global: { stubs: STUBS },
    });
    await wrapper.setProps({ open: true });
    await flush();
    await flush();
    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/7.jpg");

    await wrapper.setProps({ initialImageId: 8 });
    await flush();
    await flush();
    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/8.jpg");
    await wrapper.setProps({ initialImageId: 7 });
    await flush();
    await flush();
    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/7.jpg");

    // Picture 7 redrawn: the pixels signal re-reads it under the same id.
    await wrapper.setProps({ pixelsUpdate: { key: 1, pictureIds: [7] } });
    await flush();
    await flush();
    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/7.jpg?p=1");
    await wrapper.setProps({ initialImageId: 8 });
    await flush();
    await flush();
    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/8.jpg");
  });

  // The grid draws a card under an address made from its import date until the server's own arrives. The new
  // address is not new pixels, so the full picture must not be downloaded a second time.
  it("are not read into a thumbnail address the server has only now answered", async () => {
    const card = (version) => ({
      id: 7,
      format: "jpg",
      orientation: 1,
      tags: [],
      thumbnail: `http://test/pictures/thumbnails/7.webp?v=${version}`,
    });
    metadataOrientation = 1;
    const wrapper = mount(Lightbox, {
      props: {
        open: true,
        initialImageId: 7,
        allImages: [card("1700000000")],
        backendUrl: "http://test",
      },
      global: { stubs: STUBS },
    });
    await flush();
    await wrapper.setProps({ allImages: [card("64x48-c5f5bd41")] });
    await flush();
    await flush();
    expect(wrapper.vm.image.thumbnail).toContain("v=64x48-c5f5bd41");
    expect(fullImageSrc(wrapper)).toBe("http://test/pictures/7.jpg");
  });
});

describe("a skin-detail redraw that lands", () => {
  // A redraw takes seconds: the result it was for may no longer be on screen, and another result may be.
  it("updates the result it was for, never the one stepped to", async () => {
    skinOriginals = {
      7: { original_id: 1, format: "jpg", people: { 3: { set_id: 1 } } },
      8: { original_id: 2, format: "jpg", people: { 4: { set_id: 2 } } },
    };
    const card = (id) => ({ id, format: "jpg", orientation: 1, tags: [] });
    const wrapper = mount(Lightbox, {
      props: { open: false, initialImageId: 7, allImages: [card(7), card(8)], backendUrl: "http://test" },
      global: { stubs: STUBS },
    });
    await wrapper.setProps({ open: true });
    await flush();
    await wrapper.setProps({ initialImageId: 8 });
    await flush();
    await flush();
    const state = wrapper.vm.$.setupState;
    expect(state.resultSkin).toEqual({ originalId: 2, people: { 4: { set_id: 2 } } });

    const reads = getMock.mock.calls.length;
    state.onSkinRedrawn({ pictureId: 7, people: { 3: { set_id: 9 } } });
    await flush();
    expect(state.resultSkin.people).toEqual({ 4: { set_id: 2 } });
    expect(getMock.mock.calls.length).toBe(reads);

    state.onSkinRedrawn({ pictureId: 8, people: { 4: { set_id: 9 } } });
    await flush();
    expect(state.resultSkin.people).toEqual({ 4: { set_id: 9 } });
  });
});
