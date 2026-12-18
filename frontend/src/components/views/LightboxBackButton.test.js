// The back button's Esc keycap is a promise: wherever it shows, Escape takes
// the same way out. The detached Lightbox window (#3331) keeps Escape for
// itself, so there the button makes no Esc claim. Harness as in
// LightboxFavourite.test.js.

import { afterEach, describe, it, expect, beforeEach, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

import Lightbox from "./Lightbox.vue";
import ViewBackButton from "../widgets/ViewBackButton.vue";

enableAutoUnmount(afterEach);

const getMock = vi.fn(async (url) => {
  const path = String(url ?? "");
  if (path.includes("/workflow")) {
    const e = new Error("no workflow");
    e.response = { status: 404 };
    throw e;
  }
  if (path.includes("/metadata")) {
    return {
      data: { id: 7, format: "jpg", width: 1600, height: 1200, tags: [] },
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
    apiClient: {
      get: (...a) => getMock(...a),
      post: vi.fn(async () => ({ data: {} })),
      delete: vi.fn(),
    },
    appendShareToken: (u) => u,
    isReadOnly: ref(false),
    setRequestClientId: vi.fn(),
  };
});

vi.mock("../../api/operations", () => ({
  listOperations: vi.fn().mockResolvedValue([]),
  getUndoState: vi.fn().mockResolvedValue({ can_undo: true, can_redo: true }),
  undoLastOperation: vi.fn().mockResolvedValue({ operations: [] }),
  redoOperation: vi.fn().mockResolvedValue({ operations: [] }),
  undoOperation: vi.fn().mockResolvedValue({ operations: [] }),
  undoBatch: vi.fn().mockResolvedValue({ operations: [] }),
}));

const STUBS = {
  RailTags: true,
  LightboxFilmstrip: true,
  LightboxDescriptionPanel: true,
  AddToEntityControl: true,
  CharacterEditor: true,
  StarRatingOverlay: true,
  PluginParametersUI: true,
  "v-icon": true,
  "v-menu": true,
  "v-tooltip": true,
};

const flush = () => new Promise((r) => setTimeout(r, 0));

async function openLightbox(extraProps = {}) {
  const image = { id: 7, format: "jpg", tags: [], favourite: false };
  const wrapper = mount(Lightbox, {
    props: {
      open: false,
      initialImageId: image.id,
      allImages: [image],
      backendUrl: "http://test",
      tagUpdate: { key: 0, pictureIds: [] },
      descriptionUpdate: { key: 0, pictureIds: [] },
      smartScoreUpdate: { key: 0, pictureIds: [] },
      ...extraProps,
    },
    global: { stubs: STUBS },
    attachTo: document.body,
  });
  await wrapper.setProps({ open: true });
  await flush();
  await flush();
  return wrapper;
}

function pressEscape() {
  window.dispatchEvent(
    new KeyboardEvent("keydown", {
      key: "Escape",
      bubbles: true,
      cancelable: true,
    }),
  );
}

beforeEach(() => {
  setActivePinia(createPinia());
});

describe("the lightbox's back button and Escape agree", () => {
  it("in the main window, offers Esc and Escape closes", async () => {
    const wrapper = await openLightbox();
    const back = wrapper.findComponent(ViewBackButton);
    // The widget opens on a comment, so its button is found, not its root.
    const button = back.find("button");
    expect(back.props("tooltip")).toBe("Back to the grid (Esc)");
    expect(button.attributes("aria-keyshortcuts")).toBe("Escape");
    expect(button.find("kbd").exists()).toBe(true);
    pressEscape();
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("in the detached window, offers no Esc, and the click still closes", async () => {
    const wrapper = await openLightbox({ dismissable: false });
    const back = wrapper.findComponent(ViewBackButton);
    // The widget opens on a comment, so its button is found, not its root.
    const button = back.find("button");
    expect(back.props("tooltip")).toBe("Back to the grid");
    expect(button.attributes("aria-keyshortcuts")).toBeUndefined();
    expect(button.find("kbd").exists()).toBe(false);
    pressEscape();
    expect(wrapper.emitted("close")).toBeUndefined();
    await button.trigger("click");
    expect(wrapper.emitted("close")).toHaveLength(1);
  });
});
