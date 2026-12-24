// Opening the lightbox moves focus into it, and while it is open Tab and
// Shift+Tab stay inside it: the grid's toolbar and tiles are hidden under it,
// and a tab stop is never invisible. Harness as in LightboxFavourite.test.js.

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
  // Closing the lightbox calls these on the panel.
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
  "v-icon": true,
  "v-menu": true,
  "v-tooltip": true,
};

const flush = () => new Promise((r) => setTimeout(r, 0));

// What the browser's own Tab would reach: jsdom moves no focus on Tab, so the
// test does it, in document order, whenever the page leaves the key alone.
const TABBABLE =
  'button, [href], input, select, textarea, summary, [tabindex]:not([tabindex="-1"])';

function nativeTabOrder() {
  return [...document.querySelectorAll(TABBABLE)].filter(
    (el) => !el.disabled && el.tabIndex >= 0 && !el.closest("[inert]"),
  );
}

function pressTab({ shift = false } = {}) {
  const from = document.activeElement;
  const event = new KeyboardEvent("keydown", {
    key: "Tab",
    shiftKey: shift,
    bubbles: true,
    cancelable: true,
  });
  (from ?? document.body).dispatchEvent(event);
  if (event.defaultPrevented) return;
  const order = nativeTabOrder();
  const at = order.indexOf(from);
  const step = shift ? -1 : 1;
  const next = order[(at + step + order.length) % order.length];
  next?.focus();
}

// The grid behind the lightbox: a toolbar button before it and a tile after
// it in the page, the two the keyboard must not reach while it is open.
let toolbarButton;
let gridTile;

beforeEach(() => {
  setActivePinia(createPinia());
  toolbarButton = document.createElement("button");
  toolbarButton.textContent = "Grid toolbar";
  gridTile = document.createElement("div");
  gridTile.tabIndex = 0;
  gridTile.className = "image-card";
  document.body.append(toolbarButton);
});

afterEach(() => {
  toolbarButton.remove();
  gridTile.remove();
});

async function mountClosed() {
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
    },
    global: { stubs: STUBS },
    attachTo: document.body,
  });
  document.body.append(gridTile);
  return wrapper;
}

async function open(wrapper) {
  await wrapper.setProps({ open: true });
  await flush();
  await flush();
}

describe("Lightbox focus", () => {
  it("moves focus from the grid into the lightbox when it opens", async () => {
    const wrapper = await mountClosed();
    gridTile.focus();
    await open(wrapper);
    const root = document.querySelector(".lightbox");
    expect(root).not.toBeNull();
    expect(root.contains(document.activeElement)).toBe(true);
    expect(document.activeElement.classList).toContain("lightbox-canvas");
  });

  it("keeps Tab inside the lightbox and comes back round", async () => {
    const wrapper = await mountClosed();
    await open(wrapper);
    const root = document.querySelector(".lightbox");
    const start = document.activeElement;
    const inside = nativeTabOrder().filter((el) => root.contains(el));
    expect(inside.length).toBeGreaterThan(1);
    const seen = [];
    for (let i = 0; i < inside.length; i += 1) {
      pressTab();
      seen.push(document.activeElement);
    }
    expect(seen.filter((el) => !root.contains(el))).toEqual([]);
    expect(document.activeElement).toBe(start);
  });

  it("keeps Shift+Tab inside the lightbox and comes back round", async () => {
    const wrapper = await mountClosed();
    await open(wrapper);
    const root = document.querySelector(".lightbox");
    const start = document.activeElement;
    const inside = nativeTabOrder().filter((el) => root.contains(el));
    const seen = [];
    for (let i = 0; i < inside.length; i += 1) {
      pressTab({ shift: true });
      seen.push(document.activeElement);
    }
    expect(seen.filter((el) => !root.contains(el))).toEqual([]);
    expect(document.activeElement).toBe(start);
  });

  // In the app the lightbox fills the frame's body, over the grid and its
  // toolbar, and the sidebar stays in view. Tab from the sidebar walks on in
  // page order: it must land in the lightbox, not on the grid under it.
  it("sends Tab from the sidebar past the covered grid into the lightbox", async () => {
    const sidebarButton = document.createElement("button");
    sidebarButton.textContent = "Sidebar";
    const frameBody = document.createElement("div");
    frameBody.className = "workspace-body";
    const coveredButton = document.createElement("button");
    coveredButton.textContent = "Covered grid toolbar";
    const host = document.createElement("div");
    host.id = "lightbox-host";
    frameBody.append(coveredButton, host);
    document.body.append(sidebarButton, frameBody);
    try {
      const wrapper = await mountClosed();
      await open(wrapper);
      const root = host.querySelector(".lightbox");
      expect(root).not.toBeNull();
      sidebarButton.focus();
      pressTab();
      expect(document.activeElement).not.toBe(coveredButton);
      expect(root.contains(document.activeElement)).toBe(true);
    } finally {
      sidebarButton.remove();
      frameBody.remove();
    }
  });

  // What a reader met: double-click a card, then Tab. Focus walked on from
  // that card over every tile's Favourite button under the lightbox, and
  // Enter there would favourite a picture they cannot see.
  it("never lets Tab reach a covered tile's Favourite button", async () => {
    const frameBody = document.createElement("div");
    frameBody.className = "workspace-body";
    const grid = document.createElement("div");
    const covered = [];
    for (let i = 0; i < 3; i += 1) {
      const tile = document.createElement("div");
      tile.className = "image-card";
      tile.tabIndex = i === 0 ? 0 : -1;
      const heart = document.createElement("button");
      heart.setAttribute("aria-label", "Favourite");
      tile.append(heart);
      grid.append(tile);
      covered.push(tile, heart);
    }
    const host = document.createElement("div");
    host.id = "lightbox-host";
    frameBody.append(grid, host);
    document.body.append(frameBody);
    try {
      const wrapper = await mountClosed();
      const openingCard = covered[0];
      openingCard.focus();
      await open(wrapper);
      const root = host.querySelector(".lightbox");
      expect(root).not.toBeNull();
      const seen = [document.activeElement];
      const presses = nativeTabOrder().length + 2;
      for (let i = 0; i < presses; i += 1) {
        pressTab();
        seen.push(document.activeElement);
      }
      expect(seen.filter((el) => covered.includes(el))).toEqual([]);
      expect(seen.filter((el) => !root.contains(el))).toEqual([]);
    } finally {
      frameBody.remove();
    }
  });

  // The Recipe tab's Workflow JSON is a <details>: its summary is a tab stop
  // the browser walks through, and Tab from it goes on to the next control,
  // not back round to the first.
  it("walks on from a disclosure summary inside the lightbox", async () => {
    const wrapper = await mountClosed();
    await open(wrapper);
    const root = document.querySelector(".lightbox");
    const first = nativeTabOrder().find((el) => root.contains(el));
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = "Workflow JSON";
    details.append(summary);
    first.after(details);
    try {
      const order = nativeTabOrder();
      const after = order[order.indexOf(summary) + 1];
      expect(root.contains(after)).toBe(true);
      summary.focus();
      pressTab();
      expect(document.activeElement).toBe(after);
      pressTab({ shift: true });
      expect(document.activeElement).toBe(summary);
    } finally {
      details.remove();
    }
  });

  // A native player's controls live in the browser's own shadow tree, and
  // focus on any of them reports as the <video>. Tab must walk on through
  // play, the timeline and volume, not be pulled back to the first button.
  // jsdom has no such controls, so the test reports focus as Chromium does.
  it("leaves Tab alone inside a video's own controls", async () => {
    const clip = { id: 7, format: "mp4", tags: [], favourite: false };
    const wrapper = mount(Lightbox, {
      props: {
        open: false,
        initialImageId: clip.id,
        allImages: [clip],
        backendUrl: "http://test",
        tagUpdate: { key: 0, pictureIds: [] },
        descriptionUpdate: { key: 0, pictureIds: [] },
        smartScoreUpdate: { key: 0, pictureIds: [] },
      },
      global: { stubs: STUBS },
      attachTo: document.body,
    });
    await open(wrapper);
    const video = document.querySelector(".lightbox video[controls]");
    expect(video).not.toBeNull();
    const reported = vi
      .spyOn(document, "activeElement", "get")
      .mockReturnValue(video);
    try {
      for (const shiftKey of [false, true]) {
        const event = new KeyboardEvent("keydown", {
          key: "Tab",
          shiftKey,
          bubbles: true,
          cancelable: true,
        });
        video.dispatchEvent(event);
        expect(event.defaultPrevented).toBe(false);
      }
    } finally {
      reported.mockRestore();
    }
  });

  it("lets Tab leave once the lightbox is closed", async () => {
    const wrapper = await mountClosed();
    await open(wrapper);
    await wrapper.setProps({ open: false });
    await flush();
    gridTile.focus();
    pressTab({ shift: true });
    expect(document.activeElement).not.toBe(gridTile);
  });
});
