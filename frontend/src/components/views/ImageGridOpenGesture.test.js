// #2138: in the grid a click selects and a double-click opens, unless the
// user picked "Single click" in Settings > Appearance > Mouse. The first plain
// click in double-click mode explains the change once. Mounts the real grid the
// way ImageGridLightboxCloseReturn.test.js does and drives its handlers.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { nextTick, ref } from "vue";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore.js";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useProjectStore } from "../../stores/useProjectStore.js";
import { useSortStore } from "../../stores/useSortStore.js";
import { useReviewSessionsStore } from "../../stores/useReviewSessionsStore.js";
import { useGridStore } from "../../stores/useGridStore.js";

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef, computed: makeComputed } = await import("vue");
  return {
    onSessionReset: () => () => {},
    apiClient: {
      get: vi.fn().mockResolvedValue({ data: [] }),
      post: vi.fn().mockResolvedValue({ data: {} }),
      patch: vi.fn(),
      put: vi.fn(),
      delete: vi.fn(),
    },
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated: makeRef(true),
    isReadOnly: makeComputed(() => false),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext: makeRef({ scope: "ALL" }),
    setRequestClientId: vi.fn(),
    API_BASE_URL: "/api/v1",
  };
});

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

// The query the grid reads on close. Written per test, which is the whole point:
// the lightbox was opened from somewhere, and that somewhere is in the URL.
const routeQuery = {};
const replace = vi.fn().mockResolvedValue(undefined);

// The real router's shape for the two answers that matter: a named record for a
// destination it has, an unnamed catch-all match for anything else (verified
// against `createRouter` with this app's table - `matched.length` is 1 either
// way, which is why the name is what decides).
const resolve = (path) =>
  ["/", "/workflows", "/workflows-next", "/models"].includes(path)
    ? { name: path === "/" ? "all-pictures" : path.slice(1), matched: [{}] }
    : { name: undefined, matched: [{}] };

vi.mock("vue-router", () => ({
  useRoute: () => ({ query: routeQuery, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({
    push: vi.fn(),
    replace: (...args) => replace(...args),
    resolve,
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";
import ImageGridContextMenu from "../widgets/ImageGridContextMenu.vue";

// `stubs` un-stubs a child the shallow mount would replace; `attachTo` puts
// the grid in the document, so focus can move.
function mountGrid({ attachTo, stubs } = {}) {
  const selectionStore = useSelectionStore();
  const projectStore = useProjectStore();
  const sortStore = useSortStore();
  selectionStore.selectedCharacter = "ALL";
  selectionStore.selectedSet = null;
  selectionStore.selectedSetIds = [];
  projectStore.projectViewMode = "global";
  projectStore.selectedProjectId = null;
  sortStore.selectedSort = "DATE";
  sortStore.selectedDescending = true;

  return mount(ImageGrid, {
    shallow: true,
    attachTo,
    global: {
      stubs,
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
        // `isCustomElement` above is a COMPILER option, and this component's
        // template was compiled by Vite long before the test ran, so it cannot
        // take effect: every Vuetify tag in the tree warns "Failed to resolve
        // component" instead, once per mount. That is a statement about the
        // mount being deliberately shallow, not about the code, so it is
        // dropped here - and only it. Every other Vue warning still prints,
        // because those are ones this file would want to see.
        //
        // Dropping it is also what keeps this file off the rpc that carries
        // console output to the main process: a write still in flight when a
        // fast file's worker tears down reds the whole run (see
        // `testing/setup.js`), and this file is fast.
        warnHandler(message, _instance, trace) {
          if (message.startsWith("Failed to resolve component")) return;
          console.warn(`[Vue warn]: ${message}${trace}`);
        },
      },
    },
    props: { backendUrl: "/api/v1" },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  window.localStorage.clear();
  vi.spyOn(console, "debug").mockImplementation(() => {});
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

const IMG = { id: 41 };
const click = (init = {}) => ({
  ctrlKey: false,
  metaKey: false,
  shiftKey: false,
  stopPropagation: vi.fn(),
  ...init,
});

describe("grid open gesture", () => {
  it("double-click mode: a click selects without opening, a double-click opens", () => {
    const wrapper = mountGrid();
    wrapper.vm.handleThumbnailClick(IMG, 0, click());
    expect(wrapper.vm.lightboxOpen).toBe(false);
    expect(wrapper.vm.selectedImageIds).toEqual([41]);
    wrapper.vm.handleThumbnailDblClick(IMG, click());
    expect(wrapper.vm.lightboxOpen).toBe(true);
  });

  it("single-click mode: a click opens, and the double-click stays inert", () => {
    useUserPrefsStore().gridOpenGesture = "single";
    const wrapper = mountGrid();
    wrapper.vm.handleThumbnailClick(IMG, 0, click());
    expect(wrapper.vm.lightboxOpen).toBe(true);
    wrapper.vm.closeLightbox();
    wrapper.vm.handleThumbnailDblClick(IMG, click());
    expect(wrapper.vm.lightboxOpen).toBe(false);
  });

  it("a modified or touch-select double-click does not open", () => {
    const wrapper = mountGrid();
    wrapper.vm.handleThumbnailDblClick(IMG, click({ ctrlKey: true }));
    wrapper.vm.handleThumbnailDblClick(IMG, click({ shiftKey: true }));
    wrapper.vm.touchSelectMode = true;
    wrapper.vm.handleThumbnailDblClick(IMG, click());
    expect(wrapper.vm.lightboxOpen).toBe(false);
  });

  it("a click on the only selected picture keeps the selection as it is", () => {
    const wrapper = mountGrid();
    wrapper.vm.handleThumbnailClick(IMG, 0, click());
    const selection = wrapper.vm.selectedImageIds;
    wrapper.vm.handleThumbnailClick(IMG, 0, click());
    expect(wrapper.vm.selectedImageIds).toBe(selection);
  });

  it("a double-click while the lightbox is already up does not reopen it", () => {
    const wrapper = mountGrid();
    wrapper.vm.handleThumbnailClick(IMG, 0, click());
    wrapper.vm.openLightbox(IMG);
    wrapper.vm.lightboxInitialExpandedStackIds = ["sentinel"];
    wrapper.vm.handleThumbnailDblClick(IMG, click());
    vi.advanceTimersByTime(600);
    // openLightbox re-captures this; untouched means it did not run again.
    expect(wrapper.vm.lightboxInitialExpandedStackIds).toEqual(["sentinel"]);
  });
});

// The review board is a separate overlay from the lightbox, and the grid's keys
// and drag go inert under it through the REVIEW store's own flag. The keyboard
// and drag-drop tests inject that flag as a mock ref, so only a real store can
// show the grid still reads it.
describe("grid under the review board", () => {
  it("follows the review store's overlayOpen", () => {
    const wrapper = mountGrid();
    const reviews = useReviewSessionsStore();
    expect(wrapper.vm.reviewOverlayOpen).toBe(false);
    reviews.overlayOpen = true;
    expect(wrapper.vm.reviewOverlayOpen).toBe(true);
  });
});

// A tile's menu from the keyboard. The native contextmenu the Menu key fires
// opened it with focus left on the tile, so ArrowDown closed it and moved the
// grid cursor instead of walking its rows. The tile takes the key itself.
describe("grid tile menu from the keyboard", () => {
  const gridMenu = (wrapper) =>
    wrapper
      .findAllComponents(ImageGridContextMenu)
      .find((menu) => !menu.props("lightboxMode"));
  const tileKey = (init) => {
    const tile = document.createElement("div");
    tile.getBoundingClientRect = () => ({
      left: 100,
      top: 40,
      width: 200,
      height: 160,
    });
    return { currentTarget: tile, preventDefault: vi.fn(), ...init };
  };

  it.each([
    ["Shift+F10", { key: "F10", shiftKey: true }],
    ["the Menu key", { key: "ContextMenu", shiftKey: false }],
  ])("%s opens it over the tile", async (_label, init) => {
    const wrapper = mountGrid();
    const event = tileKey(init);
    await wrapper.vm.handleImageCardKeydown(IMG, event);
    await wrapper.vm.$nextTick();

    expect(event.preventDefault).toHaveBeenCalled();
    expect(wrapper.vm.selectedImageIds).toEqual([41]);
    const menu = gridMenu(wrapper);
    expect(menu.props("visible")).toBe(true);
    expect([menu.props("x"), menu.props("y")]).toEqual([200, 120]);
  });

  it("leaves other keys to the grid", async () => {
    const wrapper = mountGrid();
    const event = tileKey({ key: "F10", shiftKey: false });
    await wrapper.vm.handleImageCardKeydown(IMG, event);
    expect(event.preventDefault).not.toHaveBeenCalled();
    expect(wrapper.vm.contextMenuVisible).toBe(false);
  });
});

// A tile's menu from a right-click owns the keys the way the keyboard-opened
// one does. It left focus on the tile, so the first ArrowDown closed it and
// moved the grid cursor and the selection to the next tile, and Space toggled
// the right-clicked picture's selection. Mounts the real menu so a key goes
// through its handlers and on to the grid's window listener, as in the app.
describe("grid tile menu from a right-click", () => {
  const PICTURES = [{ id: 40 }, IMG, { id: 42 }, { id: 43 }];
  let wrapper;
  let tile;

  async function rightClick() {
    wrapper = mountGrid({
      attachTo: document.body,
      // The menu teleports to the body; a shallow mount stubs Teleport too.
      stubs: { ImageGridContextMenu: false, teleport: false },
    });
    wrapper.vm.allGridImages = PICTURES;
    wrapper.vm.cursorIdx = 1;
    tile = document.createElement("div");
    tile.tabIndex = 0;
    document.body.appendChild(tile);
    tile.focus();
    wrapper.vm.handleImageContextMenu(IMG, { clientX: 5, clientY: 6 });
    await nextTick();
    await nextTick();
    return document.querySelector(".image-ctx-menu");
  }
  const press = (key) =>
    document.activeElement.dispatchEvent(
      new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }),
    );
  const items = (menu) =>
    Array.from(menu.querySelectorAll(".ctx-item:not([disabled])")).filter(
      (el) => !el.closest("[data-group] .ctx-submenu"),
    );

  afterEach(() => {
    wrapper?.unmount();
    tile?.remove();
  });

  it("moves focus into the menu", async () => {
    const menu = await rightClick();
    expect(menu).not.toBeNull();
    expect(document.activeElement).toBe(items(menu)[0]);
  });

  it("ArrowDown walks the menu, not the grid cursor or the selection", async () => {
    const menu = await rightClick();
    press("ArrowDown");
    await nextTick();
    expect(document.activeElement).toBe(items(menu)[1]);
    expect(wrapper.vm.cursorIdx).toBe(1);
    expect(wrapper.vm.selectedImageIds).toEqual([41]);
    expect(wrapper.vm.contextMenuVisible).toBe(true);
  });

  it("Space does not toggle the grid selection", async () => {
    await rightClick();
    press(" ");
    await nextTick();
    expect(wrapper.vm.selectedImageIds).toEqual([41]);
  });

  it("Escape closes the menu and gives focus back to the tile", async () => {
    const menu = await rightClick();
    expect(menu.contains(document.activeElement)).toBe(true);
    press("Escape");
    await nextTick();
    await nextTick();
    expect(wrapper.vm.contextMenuVisible).toBe(false);
    expect(document.activeElement).toBe(tile);
    expect(wrapper.vm.selectedImageIds).toEqual([41]);
  });
});

describe("grid menu keys on a face box", () => {
  const FACES = [
    { id: 7, frame_index: 0, bbox: [0, 0, 10, 10], character_name: "Ada" },
    { id: 8, frame_index: 0, bbox: [20, 20, 40, 40], character_name: "Bo" },
  ];
  let wrapper;

  // A real tile with its face boxes: a picture with a thumbnail, face boxes
  // switched on and a render window that covers it.
  async function mountTile() {
    wrapper = mountGrid({ attachTo: document.body });
    useGridStore().showFaceBboxes = true;
    wrapper.vm.allGridImages = [
      {
        id: 41,
        idx: 0,
        thumbnail: "/t/41.png",
        width: 100,
        height: 100,
        faces: FACES,
      },
    ];
    wrapper.vm.visibleEnd = 1;
    await nextTick();
    await nextTick();
    return Array.from(
      document.querySelectorAll(".face-bbox-overlay--interactive"),
    );
  }

  afterEach(() => wrapper?.unmount());

  it.each([
    ["the Menu key", { key: "ContextMenu" }],
    ["Shift+F10", { key: "F10", shiftKey: true }],
  ])("%s on a focused face opens that face's menu", async (_label, init) => {
    const faces = await mountTile();
    expect(faces).toHaveLength(2);
    faces[1].focus();
    const event = new KeyboardEvent("keydown", {
      ...init,
      bubbles: true,
      cancelable: true,
    });
    faces[1].dispatchEvent(event);
    await nextTick();
    await nextTick();
    expect(event.defaultPrevented).toBe(true);
    expect(wrapper.vm.contextMenuVisible).toBe(true);
    // A right-click on the same box opens the menu for this face; the key
    // must too, or the face actions (Find similar faces) are lost.
    expect(wrapper.vm.contextMenuClickedFace?.id).toBe(8);
    expect(wrapper.vm.selectedImageIds).toEqual([41]);
  });

  it("the Menu key on the tile itself opens the tile menu", async () => {
    await mountTile();
    const tile = document.querySelector(".image-card");
    tile.focus();
    tile.dispatchEvent(
      new KeyboardEvent("keydown", {
        key: "ContextMenu",
        bubbles: true,
        cancelable: true,
      }),
    );
    await nextTick();
    await nextTick();
    expect(wrapper.vm.contextMenuVisible).toBe(true);
    expect(wrapper.vm.contextMenuClickedFace).toBeNull();
  });
});

// A Shift range runs from one anchor, the picture last clicked or moved to,
// whether a click or a key set it and whether a click or a key extends it.
// These drive the real grid's click handler and its keyboard handler together,
// so the keyboard gets useMultiSelect's ref exactly as ImageGrid passes it.
describe("grid selection anchor, mouse and keyboard together", () => {
  const PICTURES = Array.from({ length: 12 }, (_, i) => ({ id: 101 + i }));
  const key = (init) => ({ preventDefault: vi.fn(), target: null, ...init });

  function gridWithPictures() {
    const wrapper = mountGrid();
    wrapper.vm.allGridImages = PICTURES.map((img, idx) => ({ ...img, idx }));
    return wrapper;
  }

  it("a click, then Shift+Right twice, selects that picture and the next two", () => {
    const wrapper = gridWithPictures();
    const pictures = wrapper.vm.allGridImages;
    wrapper.vm.handleImageCardClick(pictures[1], 1, click());
    wrapper.vm.handleKeyDown(key({ key: "ArrowRight", shiftKey: true }));
    expect(wrapper.vm.selectedImageIds).toEqual([102, 103]);
    wrapper.vm.handleKeyDown(key({ key: "ArrowRight", shiftKey: true }));
    expect(wrapper.vm.selectedImageIds).toEqual([102, 103, 104]);
  });

  it("an arrow key moves the anchor, so a later Shift+click ranges from there", () => {
    const wrapper = gridWithPictures();
    const pictures = wrapper.vm.allGridImages;
    wrapper.vm.handleImageCardClick(pictures[0], 0, click());
    wrapper.vm.handleKeyDown(key({ key: "ArrowRight" }));
    wrapper.vm.handleKeyDown(key({ key: "ArrowRight", shiftKey: true }));
    expect(wrapper.vm.selectedImageIds).toEqual([102, 103]);
    wrapper.vm.handleImageCardClick(pictures[4], 4, click({ shiftKey: true }));
    expect(wrapper.vm.selectedImageIds).toEqual([102, 103, 104, 105]);
  });

  it("Shift+PageDown after a click selects from the clicked picture", () => {
    const wrapper = gridWithPictures();
    const pictures = wrapper.vm.allGridImages;
    wrapper.vm.handleImageCardClick(pictures[1], 1, click());
    wrapper.vm.handleKeyDown(key({ key: "PageDown", shiftKey: true }));
    const landed = wrapper.vm.cursorIdx;
    expect(landed).toBeGreaterThan(1);
    expect(wrapper.vm.selectedImageIds).toEqual(
      PICTURES.slice(1, landed + 1).map((img) => img.id),
    );
  });
});
