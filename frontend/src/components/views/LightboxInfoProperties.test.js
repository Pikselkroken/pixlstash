// Lightbox Info: Properties shows the picture's file size and model.
//
// The grid's cards do not carry `size_bytes` or `comfyui_models` (the grid
// projection leaves them null), so the lightbox reads them from the metadata
// endpoint. The card the lightbox opens on came from the grid, and its nulls
// must not hide what the metadata read returned. The assertion is the rendered
// Properties list, which is what the user sees.

import { afterEach, describe, it, expect, vi, beforeEach } from "vitest";

// `AppInspector`'s tab band renders a `VIcon` imported from the Vuetify barrel,
// and this suite mounts the overlay without the Vuetify plugin. Stub the
// barrel, per `testing/vuetifyStubs.js`.
vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

// Statically imported: `vi.mock` is hoisted above every import, so a lazy
// import buys no mock ordering and only moves this SFC's compile cost inside
// the first test's timeout.
import Lightbox from "./Lightbox.vue";

enableAutoUnmount(afterEach);

const getMock = vi.fn(async (url) => {
  if (typeof url === "string" && url.includes("/metadata")) {
    return {
      data: {
        id: 7,
        format: "png",
        width: 832,
        height: 1216,
        size_bytes: 3984588,
        comfyui_models: '["zImageTurbo_turbo.safetensors"]',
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

beforeEach(() => {
  setActivePinia(createPinia());
  getMock.mockClear();
});

describe("lightbox Info properties", () => {
  it("shows the size and model a grid card does not carry", async () => {
    const wrapper = mount(Lightbox, {
      props: {
        open: false,
        initialImageId: 7,
        // The shape a grid card has: both fields present, both null.
        allImages: [
          {
            id: 7,
            format: "png",
            width: 832,
            height: 1216,
            size_bytes: null,
            comfyui_models: null,
            tags: [],
          },
        ],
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

    const section = wrapper.find('section[aria-label="Properties"]');
    expect(section.exists()).toBe(true);
    // Properties starts collapsed; open it the way the user does.
    await section.find("button").trigger("click");
    await flush();

    const text = wrapper.find('section[aria-label="Properties"]').text();
    expect(text).toContain("832 × 1216");
    expect(text).toMatch(/Size\s*3\.8 MB/);
    expect(text).toMatch(/Model\s*zImageTurbo_turbo\.safetensors/);

    // A heart, a rating or a refresh replaces the grid's list. The lightbox
    // then takes the card again without a new metadata read.
    await wrapper.setProps({ allImages: [{ ...wrapper.props("allImages")[0] }] });
    await flush();
    const after = wrapper.find('section[aria-label="Properties"]').text();
    expect(after).toMatch(/Size\s*3\.8 MB/);
    expect(after).toMatch(/Model\s*zImageTurbo_turbo\.safetensors/);
  });
});
