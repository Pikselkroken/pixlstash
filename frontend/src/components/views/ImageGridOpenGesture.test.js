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

function mountGrid() {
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
    global: {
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

// A grid loads in pieces: a cell without an id is still waiting for its picture.
// A range picked before the load ends can only hold what has arrived, so it is
// completed when the load ends.
describe("a range picked while the grid is still loading", () => {
  const ID = (i) => 101 + i;
  const ALL = Array.from({ length: 12 }, (_, i) => ID(i));
  const cells = (ids) => ids.map((id, idx) => ({ id, idx }));
  const key = (init) => ({ preventDefault: vi.fn(), target: null, ...init });
  const ctrlA = () => key({ key: "a", ctrlKey: true });

  /** A loading grid of 12 cells, with only the cells at `loaded` filled. */
  async function loadingGrid(loaded) {
    const wrapper = mountGrid();
    await nextTick();
    wrapper.vm.allGridImages = cells(
      ALL.map((id, i) => (loaded.includes(i) ? id : null)),
    );
    wrapper.vm.imagesLoading = true;
    await nextTick();
    return wrapper;
  }

  async function endLoad(wrapper, ids = ALL) {
    wrapper.vm.allGridImages = cells(ids);
    wrapper.vm.imagesLoading = false;
    await nextTick();
  }

  const clickCell = (wrapper, i, init) =>
    wrapper.vm.handleImageCardClick(
      wrapper.vm.allGridImages[i],
      i,
      click(init),
    );

  it("Ctrl+A takes the pictures that arrive later too", async () => {
    const wrapper = await loadingGrid([0, 1, 2]);
    wrapper.vm.handleKeyDown(ctrlA());
    expect(wrapper.vm.selectedImageIds).toEqual([101, 102, 103]);
    await endLoad(wrapper);
    expect(wrapper.vm.selectedImageIds).toEqual(ALL);
  });

  // A reload in place keeps the old cells on screen until the new ones arrive.
  it("Ctrl+A on a filled grid takes the pictures its reload adds", async () => {
    const wrapper = await loadingGrid(ALL.map((_, i) => i));
    wrapper.vm.handleKeyDown(ctrlA());
    expect(wrapper.vm.selectedImageIds).toEqual(ALL);
    await endLoad(wrapper, [900, ...ALL]);
    expect(wrapper.vm.selectedImageIds).toEqual([900, ...ALL]);
  });

  it("a Shift+click takes the pictures missing between its ends", async () => {
    const wrapper = await loadingGrid([1, 6]);
    clickCell(wrapper, 1);
    clickCell(wrapper, 6, { shiftKey: true });
    expect(wrapper.vm.selectedImageIds).toEqual([102, 107]);
    // A new picture on top moves every cell: the range follows its pictures.
    await endLoad(wrapper, [900, ...ALL]);
    expect(wrapper.vm.selectedImageIds).toEqual([102, 103, 104, 105, 106, 107]);
  });

  it("a Shift+arrow onto a cell still loading takes its picture", async () => {
    const wrapper = await loadingGrid([0, 1]);
    clickCell(wrapper, 1);
    wrapper.vm.handleKeyDown(key({ key: "ArrowRight", shiftKey: true }));
    expect(wrapper.vm.selectedImageIds).toEqual([102]);
    await endLoad(wrapper);
    expect(wrapper.vm.selectedImageIds).toEqual([102, 103]);
  });

  // The range holds one picture so far, and both of these pick that same one.
  it.each([
    ["a click", (wrapper) => clickCell(wrapper, 1)],
    [
      "an arrow key",
      (wrapper) => wrapper.vm.handleKeyDown(key({ key: "ArrowLeft" })),
    ],
  ])("%s after the range decides the selection", async (_name, pick) => {
    const wrapper = await loadingGrid([0, 1]);
    clickCell(wrapper, 1);
    wrapper.vm.handleKeyDown(key({ key: "ArrowRight", shiftKey: true }));
    pick(wrapper);
    await endLoad(wrapper);
    expect(wrapper.vm.selectedImageIds).toEqual([102]);
  });

  it("Shift+PageDown onto an empty cell after Ctrl+A keeps the selection", async () => {
    const wrapper = await loadingGrid([0, 1, 2]);
    clickCell(wrapper, 2);
    wrapper.vm.handleKeyDown(ctrlA());
    wrapper.vm.handleKeyDown(key({ key: "PageDown", shiftKey: true }));
    expect(wrapper.vm.cursorIdx).toBeGreaterThan(2);
    expect(wrapper.vm.selectedImageIds).toEqual([101, 102, 103]);
  });

  it("a range does not grow in a view opened after it", async () => {
    const wrapper = await loadingGrid([0, 1, 2]);
    wrapper.vm.handleKeyDown(ctrlA());
    // A new sort keeps the selection and loads the grid again.
    useSortStore().selectedDescending = false;
    await nextTick();
    await endLoad(wrapper);
    expect(wrapper.vm.selectedImageIds).toEqual([101, 102, 103]);
  });
});
