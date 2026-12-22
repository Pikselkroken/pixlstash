// H in the lightbox toggles the owner's heart, except on a picture opened from
// the Scrapheap, which shows no heart anywhere. A digit rates the picture, also
// except in the Scrapheap: the server rates no deleted picture, nor adds one to
// a set or a project, so the Set and Project menus are not offered there
// either. Harness as in LightboxRotate.test.js.

import { afterEach, describe, it, expect, beforeEach, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

import Lightbox from "./Lightbox.vue";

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

async function openLightbox(extraProps = {}, extraStubs = {}) {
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
    global: { stubs: { ...STUBS, ...extraStubs } },
    attachTo: document.body,
  });
  await wrapper.setProps({ open: true });
  await flush();
  await flush();
  return wrapper;
}

function pressH() {
  window.dispatchEvent(
    new KeyboardEvent("keydown", { key: "h", bubbles: true, cancelable: true }),
  );
}

beforeEach(() => {
  setActivePinia(createPinia());
});

describe("H in the lightbox", () => {
  it("favourites the open picture", async () => {
    const wrapper = await openLightbox();
    pressH();
    expect(wrapper.emitted("apply-favourite")?.[0]?.[1]).toBe(true);
  });

  it("does nothing on a picture opened from the Scrapheap", async () => {
    const wrapper = await openLightbox({ favouritable: false });
    pressH();
    expect(wrapper.emitted("apply-favourite")).toBeUndefined();
  });
});

describe("A digit in the lightbox", () => {
  const press3 = () =>
    window.dispatchEvent(
      new KeyboardEvent("keydown", {
        key: "3",
        code: "Digit3",
        bubbles: true,
        cancelable: true,
      }),
    );

  it("rates the open picture", async () => {
    const wrapper = await openLightbox();
    press3();
    expect(wrapper.emitted("apply-score")?.[0]?.[1]).toBe(3);
  });

  it("rates nothing on a picture opened from the Scrapheap", async () => {
    const wrapper = await openLightbox({ inScrapheap: true });
    press3();
    expect(wrapper.emitted("apply-score")).toBeUndefined();
  });
});

describe("Set and Project in the lightbox", () => {
  // Both pickers sit in a tip's activator slot, which the plain stub drops.
  const DRAWN_TIPS = {
    "v-tooltip": {
      template: '<div><slot name="activator" :props="{}" /></div>',
    },
  };
  // The lightbox teleports out of its wrapper, so read the page.
  const pickers = () =>
    [...document.querySelectorAll("add-to-entity-control-stub")].map((el) =>
      el.getAttribute("type"),
    );

  it("are offered on a picture in the library", async () => {
    await openLightbox({}, DRAWN_TIPS);
    expect(pickers()).toEqual(["set", "project"]);
  });

  it("are not offered on a picture opened from the Scrapheap", async () => {
    await openLightbox({ inScrapheap: true }, DRAWN_TIPS);
    expect(pickers()).toEqual([]);
  });

  describe("and the G key", () => {
    const toggleMenu = vi.fn();
    const SetControl = {
      props: ["type"],
      setup: (_, { expose }) => {
        expose({ toggleMenu, lastUsedSet: null });
        return () => null;
      },
    };
    const press = (key) =>
      window.dispatchEvent(
        new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }),
      );
    const barDown = () =>
      document.querySelector(".lightbox-shell--bar-down") !== null;

    // jsdom has no Fullscreen API: a stand-in that answers as a browser does.
    let fullscreenElement = null;
    const enterFullscreen = () => {
      fullscreenElement = document.documentElement;
      document.dispatchEvent(new Event("fullscreenchange"));
    };
    beforeEach(() => {
      toggleMenu.mockClear();
      fullscreenElement = null;
      Object.defineProperty(document, "fullscreenElement", {
        configurable: true,
        get: () => fullscreenElement,
      });
      document.exitFullscreen = async () => {};
    });
    afterEach(() => {
      delete document.fullscreenElement;
      delete document.exitFullscreen;
    });

    it("opens the Set menu in the library", async () => {
      await openLightbox({}, { ...DRAWN_TIPS, AddToEntityControl: SetControl });
      press("g");
      expect(toggleMenu).toHaveBeenCalledTimes(1);
      enterFullscreen();
      press("g");
      await flush();
      expect(barDown()).toBe(true);
    });

    it("does nothing in the Scrapheap, in full screen too", async () => {
      await openLightbox(
        { inScrapheap: true },
        { ...DRAWN_TIPS, AddToEntityControl: SetControl },
      );
      press("g");
      enterFullscreen();
      press("g");
      await flush();
      expect(toggleMenu).not.toHaveBeenCalled();
      expect(document.querySelector(".lightbox-shell")).not.toBeNull();
      expect(barDown()).toBe(false);
    });
  });
});

describe("The rating menu of a narrow window", () => {
  const starButton = () => document.querySelector(".lightbox-star-mobile-btn");
  const MENU = {
    "v-menu": {
      template: '<div><slot name="activator" :props="{}" /><slot /></div>',
    },
  };
  const wide = window.innerWidth;
  afterEach(() => {
    window.innerWidth = wide;
  });

  it("is there for a picture in the library", async () => {
    window.innerWidth = 700;
    await openLightbox({}, MENU);
    expect(starButton()).not.toBeNull();
  });

  it("is not there for a picture opened from the Scrapheap", async () => {
    window.innerWidth = 700;
    await openLightbox({ inScrapheap: true }, MENU);
    expect(starButton()).toBeNull();
  });
});
