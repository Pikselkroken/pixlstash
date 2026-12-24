// A description save or reset must reach the open picture even when the id it
// reports and the id the lightbox holds differ in type. A lightbox reopened
// from the URL holds the id as a string until the grid row (a number) replaces
// it, and that can happen while the save is in flight.

import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import Lightbox from "./Lightbox.vue";

enableAutoUnmount(afterEach);

async function readsOldText(url) {
  if (typeof url === "string" && url.includes("/metadata")) {
    return { data: { id: 7, description: "old text", tags: [] } };
  }
  return { data: [] };
}

const getMock = vi.fn(readsOldText);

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
  AddToEntityControl: true,
  CharacterEditor: true,
  StarRatingOverlay: true,
  PluginParametersUI: true,
  ProgressOverlay: true,
  VTooltip: true,
  // Renders the description slot so the panel stub is mounted inside it.
  RailPicture: {
    name: "RailPicture",
    props: ["image"],
    template: "<div><slot name='description' highlight='' /></div>",
  },
  LightboxDescriptionPanel: {
    name: "LightboxDescriptionPanel",
    props: ["image", "readFailed"],
    emits: ["update-description", "reread-description", "retry-read"],
    template: "<div class='desc'></div>",
  },
};

const flush = () => new Promise((r) => setTimeout(r, 0));

describe("Lightbox description update", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    getMock.mockClear();
    getMock.mockImplementation(readsOldText);
  });

  it.each([
    ["a string id while the lightbox holds a number", 7, "7"],
    ["a number id while the lightbox holds a string", "7", 7],
  ])("applies a reset reported with %s", async (_, heldId, reportedId) => {
    const wrapper = mount(Lightbox, {
      props: {
        open: false,
        initialImageId: heldId,
        allImages: [{ id: heldId, description: "old text", tags: [] }],
        backendUrl: "http://test",
        tagUpdate: { key: 0, pictureIds: [] },
        descriptionUpdate: { key: 0, pictureIds: [] },
        smartScoreUpdate: { key: 0, pictureIds: [] },
      },
      global: { stubs: STUBS },
    });
    await wrapper.setProps({ open: true });
    await flush();
    await flush();
    const panel = wrapper.findComponent({ name: "LightboxDescriptionPanel" });
    expect(panel.props("image").description).toBe("old text");

    panel.vm.$emit("update-description", reportedId, null);
    await flush();

    expect(panel.props("image").description).toBeNull();
    expect(wrapper.props("allImages")[0].description).toBeNull();
  });

  it("keeps a reset when the grid repaints while the lightbox is open", async () => {
    const wrapper = mount(Lightbox, {
      props: {
        open: false,
        initialImageId: 7,
        allImages: [{ id: 7, description: "old text", tags: [] }],
        backendUrl: "http://test",
        tagUpdate: { key: 0, pictureIds: [] },
        descriptionUpdate: { key: 0, pictureIds: [] },
        smartScoreUpdate: { key: 0, pictureIds: [] },
      },
      global: { stubs: STUBS },
    });
    await wrapper.setProps({ open: true });
    await flush();
    await flush();
    const panel = wrapper.findComponent({ name: "LightboxDescriptionPanel" });

    panel.vm.$emit("update-description", 7, null);
    await flush();
    // A repaint re-resolves the open picture from the snapshot frozen on open.
    await wrapper.setProps({ allImages: [{ id: 7, description: null, tags: [] }] });
    await flush();
    await flush();

    expect(panel.props("image").description).toBeNull();
  });

  it("reads the description again when the panel keeps the stored one", async () => {
    const wrapper = mount(Lightbox, {
      props: {
        open: false,
        initialImageId: 7,
        allImages: [{ id: 7, description: "old text", tags: [] }],
        backendUrl: "http://test",
        tagUpdate: { key: 0, pictureIds: [] },
        descriptionUpdate: { key: 0, pictureIds: [] },
        smartScoreUpdate: { key: 0, pictureIds: [] },
      },
      global: { stubs: STUBS },
    });
    await wrapper.setProps({ open: true });
    await flush();
    await flush();
    const panel = wrapper.findComponent({ name: "LightboxDescriptionPanel" });
    getMock.mockImplementationOnce(async () => ({
      data: { id: 7, description: "newest text", tags: [] },
    }));

    panel.vm.$emit("reread-description", 7);
    await flush();
    await flush();

    expect(panel.props("image").description).toBe("newest text");
  });

  it("marks a description it could not read, and reads it again on resync", async () => {
    getMock.mockImplementation(async (url) => {
      if (typeof url === "string" && url.includes("/metadata")) {
        throw Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" });
      }
      return { data: [] };
    });
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    // A grid row: no description field at all.
    const wrapper = mount(Lightbox, {
      props: {
        open: false,
        initialImageId: 7,
        allImages: [{ id: 7, tags: [] }],
        backendUrl: "http://test",
        resync: { key: 0 },
      },
      global: { stubs: STUBS },
    });
    await wrapper.setProps({ open: true });
    await flush();
    await flush();
    const panel = wrapper.findComponent({ name: "LightboxDescriptionPanel" });
    expect(panel.props("readFailed")).toBe(true);

    getMock.mockImplementation(readsOldText);
    // The live stream reopened.
    await wrapper.setProps({ resync: { key: 1 } });
    await flush();
    await flush();

    expect(panel.props("readFailed")).toBe(false);
    expect(panel.props("image").description).toBe("old text");
    errorSpy.mockRestore();
  });

  /** Open picture 7, a grid row with no description, with `/metadata` answered by `answer`. */
  async function openWithMetadata(answer) {
    getMock.mockImplementation(async (url) => {
      if (typeof url === "string" && url.includes("/metadata")) return answer();
      return { data: [] };
    });
    const wrapper = mount(Lightbox, {
      props: {
        open: false,
        initialImageId: 7,
        allImages: [{ id: 7, tags: [] }],
        backendUrl: "http://test",
        resync: { key: 0 },
      },
      global: { stubs: STUBS },
    });
    await wrapper.setProps({ open: true });
    await flush();
    await flush();
    return wrapper;
  }

  it.each([
    ["an empty body", ""],
    ["no body", null],
    ["a body without a description", { id: 7, tags: [] }],
  ])("marks the description unread on %s", async (_, body) => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    const wrapper = await openWithMetadata(async () => ({ data: body }));
    const panel = wrapper.findComponent({ name: "LightboxDescriptionPanel" });
    expect(panel.props("readFailed")).toBe(true);
    expect(panel.props("image").description).toBeUndefined();
    expect(errorSpy).toHaveBeenCalled();
    errorSpy.mockRestore();
  });

  it("reads a picture with no description as empty, not as failed", async () => {
    const wrapper = await openWithMetadata(async () => ({
      data: { id: 7, description: null, tags: [] },
    }));
    const panel = wrapper.findComponent({ name: "LightboxDescriptionPanel" });
    expect(panel.props("readFailed")).toBe(false);
    expect(panel.props("image").description).toBeNull();

    // A grid repaint brings back the row, which carries no description.
    await wrapper.setProps({ allImages: [{ id: 7, tags: [] }] });
    await flush();
    await flush();
    expect(panel.props("image").description).toBeNull();
  });

  it("Try again reads the description again", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    const wrapper = await openWithMetadata(async () => {
      throw Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" });
    });
    const panel = wrapper.findComponent({ name: "LightboxDescriptionPanel" });
    expect(panel.props("readFailed")).toBe(true);

    getMock.mockImplementation(readsOldText);
    panel.vm.$emit("retry-read");
    await flush();
    await flush();

    expect(panel.props("readFailed")).toBe(false);
    expect(panel.props("image").description).toBe("old text");
    errorSpy.mockRestore();
  });

  it("reads as loading while Try again reads, and as failed again if it fails", async () => {
    // The panel holds Try again busy until the read it asked for lands, which
    // it learns from the state moving on: a failure that stayed marked through
    // the retry would never move it.
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    const offline = async () => {
      throw Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" });
    };
    const wrapper = await openWithMetadata(offline);
    const panel = wrapper.findComponent({ name: "LightboxDescriptionPanel" });
    expect(panel.props("readFailed")).toBe(true);

    let fail;
    getMock.mockImplementation((url) =>
      typeof url === "string" && url.includes("/metadata")
        ? new Promise((_, reject) => {
            fail = () =>
              reject(Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" }));
          })
        : Promise.resolve({ data: [] }),
    );
    panel.vm.$emit("retry-read");
    await flush();
    expect(panel.props("readFailed")).toBe(false);

    fail();
    await flush();
    await flush();
    expect(panel.props("readFailed")).toBe(true);
    errorSpy.mockRestore();
  });
});
