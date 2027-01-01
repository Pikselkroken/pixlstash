import { describe, it, expect, vi, beforeEach } from "vitest";
import { ref } from "vue";
import { setActivePinia, createPinia } from "pinia";
import { useGridStore } from "../stores/useGridStore.js";
import { useSearchStore } from "../stores/useSearchStore.js";
import { useSidebarStore } from "../stores/useSidebarStore.js";
import { useTagClipboardStore } from "../stores/useTagClipboardStore.js";

// The composable imports the singleton apiClient for isReadOnly; mock it so no
// real axios instance is constructed and read-only is deterministic.
vi.mock("../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  isReadOnly: { value: false },
  newOperationBatchId: () => "cli-test",
  onSessionReset: () => () => {},
}));

vi.mock("../utils/copyAsFiles.js", () => ({
  canCopyFiles: vi.fn(() => true),
  copyPicturesAsFiles: vi.fn(),
}));

import { isReadOnly } from "../utils/apiClient";
import { canCopyFiles, copyPicturesAsFiles } from "../utils/copyAsFiles.js";
import { useGridKeyboardNav } from "./useGridKeyboardNav.js";

// Build a harness around handleKeyDown with the deps/callbacks it destructures.
// `reviewOverlayOpen` is the F1 wiring: when the Review Sessions overlay is up,
// grid shortcuts (Delete, scoring digits, Ctrl+A, …) must go inert.
// `images` / `cursorIdx` / `justified` / `scrollWrapper` / `lastSelectedImageId`
// exercise the layout-aware navigation paths.
function makeNav({
  reviewOverlayOpen = false,
  images = [{ id: "a" }, { id: "b" }, { id: "c" }],
  cursorIdx = null,
  justified = null,
  scrollWrapper = null,
  lastSelectedImageId = null,
  ghostedIndexes = [],
  showSelectionBar = true,
  searchResultsActive = false,
  searchQuery = "",
  filtersActive = false,
  moveStackMember = undefined,
  getOpenStackPlace = () => ({ position: 1, count: 3 }),
  scrapheap = false,
  contextMenuOpen = false,
} = {}) {
  const selectedImageIds = ref(["a", "b"]);
  const deleteSelected = vi.fn();
  const applyScoresForSelection = vi.fn();
  const setScore = vi.fn();

  const deps = {
    scrollWrapper: ref(scrollWrapper),
    allGridImages: ref(images),
    rowHeight: ref(128),
    visibleStart: ref(0),
    lightboxOpen: ref(false),
    reviewOverlayOpen: ref(reviewOverlayOpen),
    showSelectionBar: ref(showSelectionBar),
    searchResultsActive: ref(searchResultsActive),
    filtersActive: ref(filtersActive),
    selectedImageIds,
    // A ref, as ImageGrid passes useMultiSelect's: the anchor clicks set too.
    lastSelectedImageId: ref(lastSelectedImageId),
    cursorIdx: ref(cursorIdx),
    isMultiCharacterView: ref(false),
    isSetOverlapView: ref(false),
    hoveredImageIdx: ref(null),
    toolbarSelectionMenuOpen: ref(false),
    contextMenuOpen: ref(contextMenuOpen),
    isJustifiedMode: ref(justified !== null),
    justifiedLayout: ref(justified),
    isGhosted: (index) => ghostedIndexes.includes(index),
    isScrapheap: () => scrapheap,
  };

  const openLightbox = vi.fn();
  const clearSearchQuery = vi.fn();
  const clearFilters = vi.fn();
  const focusCursor = vi.fn();
  const toggleFavourite = vi.fn();
  const callbacks = {
    clearFaceSelection: vi.fn(),
    clearSearchQuery,
    clearFilters,
    scrollCursorIntoView: vi.fn(),
    focusCursor,
    openLightbox,
    deleteSelected,
    selectionBarRef: ref({ openTagInput: vi.fn() }),
    applyScoresForSelection,
    setScore,
    toggleFavourite,
    ...(moveStackMember ? { moveStackMember, getOpenStackPlace } : {}),
  };

  // The composable takes the column count from the grid store; size level 6
  // ("huge") is the 4-column step these navigation cases are written against.
  useGridStore().sizeLevel = 6;
  // It also reads the text query from the search STORE now (App.vue slim-down,
  // #661), not from a prop, so the helper's `searchQuery` has to be seeded
  // there or the Esc-clears-search cases would exercise an empty query.
  useSearchStore().searchQuery = searchQuery;
  const props = {};
  const emit = vi.fn();
  const { handleKeyDown, onGlobalKeyPress, escapeClearsFilters } =
    useGridKeyboardNav(deps, props, emit, callbacks);
  return {
    handleKeyDown,
    onGlobalKeyPress,
    escapeClearsFilters,
    clearFilters,
    deps,
    deleteSelected,
    applyScoresForSelection,
    openLightbox,
    clearSearchQuery,
    focusCursor,
    toggleFavourite,
    setScore,
  };
}

function keyEvent(overrides) {
  return { preventDefault: vi.fn(), target: null, ...overrides };
}

beforeEach(() => {
  vi.clearAllMocks();
  // The composable reads the grid's column count from the store.
  setActivePinia(createPinia());
});

describe("useGridKeyboardNav - review-overlay guard (F1)", () => {
  it("no-ops Delete, scoring digits, and Ctrl+A while the review overlay is open", () => {
    const { handleKeyDown, deps, deleteSelected, applyScoresForSelection } =
      makeNav({ reviewOverlayOpen: true });

    handleKeyDown(keyEvent({ key: "Delete" }));
    handleKeyDown(keyEvent({ key: "Backspace" }));
    handleKeyDown(keyEvent({ key: "3" }));
    handleKeyDown(keyEvent({ key: "a", ctrlKey: true }));

    expect(deleteSelected).not.toHaveBeenCalled();
    expect(applyScoresForSelection).not.toHaveBeenCalled();
    // Ctrl+A must not have rewritten the selection.
    expect(deps.selectedImageIds.value).toEqual(["a", "b"]);
  });

  it("still handles the same keys when the review overlay is closed", () => {
    const { handleKeyDown, deps, deleteSelected, applyScoresForSelection } =
      makeNav({ reviewOverlayOpen: false });

    handleKeyDown(keyEvent({ key: "Delete" }));
    expect(deleteSelected).toHaveBeenCalledTimes(1);

    handleKeyDown(keyEvent({ key: "3" }));
    expect(applyScoresForSelection).toHaveBeenCalledWith(["a", "b"], 3);

    handleKeyDown(keyEvent({ key: "a", ctrlKey: true }));
    expect(deps.selectedImageIds.value).toEqual(["a", "b", "c"]);
  });
});

// A key pressed in a dialog or a menu is that overlay's. The grid listens on
// the window, so with focus on a dialog or menu button (not a typing surface)
// Delete must not reach the grid and delete the selection behind the overlay.
describe("useGridKeyboardNav - keys pressed in a dialog or menu", () => {
  /** An open Vuetify overlay holding one button; a menu has no scrim. */
  function openOverlay(className, { scrim = false } = {}) {
    const overlay = document.createElement("div");
    overlay.className = `v-overlay v-overlay--active ${className}`;
    overlay.innerHTML =
      (scrim ? '<div class="v-overlay__scrim"></div>' : "") +
      '<div class="v-overlay__content"><button type="button">Item</button></div>';
    document.body.appendChild(overlay);
    return overlay;
  }

  it("does not move the cursor while a dialog is open", () => {
    const { handleKeyDown, deps, deleteSelected } = makeNav({ cursorIdx: 0 });
    const overlay = openOverlay("v-dialog", { scrim: true });
    try {
      // Focus may sit outside the dialog's content, on the page behind it.
      handleKeyDown(keyEvent({ key: "ArrowRight", target: document.body }));
      handleKeyDown(keyEvent({ key: "Delete", target: document.body }));
    } finally {
      overlay.remove();
    }

    expect(deps.cursorIdx.value).toBe(0);
    expect(deleteSelected).not.toHaveBeenCalled();
  });

  it("Delete in an open menu does not delete the grid selection", () => {
    const { handleKeyDown, deleteSelected } = makeNav();
    const overlay = openOverlay("v-menu");
    const item = overlay.querySelector("button");
    try {
      handleKeyDown(keyEvent({ key: "Delete", target: item }));
      expect(deleteSelected).not.toHaveBeenCalled();
      // The same key pressed on the grid with the menu still open acts.
      handleKeyDown(keyEvent({ key: "Delete", target: document.body }));
    } finally {
      overlay.remove();
    }

    expect(deleteSelected).toHaveBeenCalledTimes(1);
  });

  // Up and Down on a menu's trigger open the menu or step into it, and the
  // arrows inside a menu move between its rows. A menu has no scrim, and its
  // trigger sits outside the overlay, so neither guard above catches them.
  it("leaves the arrows to a menu trigger and to a menu outside an overlay", () => {
    const { handleKeyDown, deps, focusCursor } = makeNav({ cursorIdx: 1 });
    const page = document.createElement("div");
    page.innerHTML =
      '<button type="button" class="sort" aria-haspopup="menu" aria-expanded="true">Sort</button>' +
      '<button type="button" class="more" aria-haspopup="true" aria-expanded="false">More</button>' +
      '<div class="ctx-menu" role="menu"><button type="button" class="row">Item</button></div>';
    document.body.appendChild(page);
    try {
      for (const [selector, keys] of [
        [".sort", ["ArrowDown", "ArrowUp"]],
        [".more", ["ArrowDown", "ArrowUp"]],
        [".row", ["ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight"]],
      ]) {
        for (const key of keys) {
          const e = keyEvent({ key, target: page.querySelector(selector) });
          handleKeyDown(e);
          expect(e.preventDefault, `${key} on ${selector}`).not.toHaveBeenCalled();
        }
      }
    } finally {
      page.remove();
    }

    expect(deps.cursorIdx.value).toBe(1);
    expect(focusCursor).not.toHaveBeenCalled();
  });

  it("still moves the cursor from a plain button or from the page", () => {
    const { handleKeyDown, deps } = makeNav({ cursorIdx: 0 });
    const page = document.createElement("div");
    page.innerHTML =
      '<button type="button" class="plain">Filter</button>' +
      '<button type="button" class="sort" aria-haspopup="menu">Sort</button>';
    document.body.appendChild(page);
    try {
      handleKeyDown(
        keyEvent({ key: "ArrowRight", target: page.querySelector(".plain") }),
      );
      expect(deps.cursorIdx.value).toBe(1);
      // Left and Right are not a menu trigger's keys, so they stay the grid's.
      handleKeyDown(
        keyEvent({ key: "ArrowRight", target: page.querySelector(".sort") }),
      );
      expect(deps.cursorIdx.value).toBe(2);
      handleKeyDown(keyEvent({ key: "ArrowLeft", target: document.body }));
    } finally {
      page.remove();
    }

    expect(deps.cursorIdx.value).toBe(1);
  });
});

// Enter and Space on a focused control outside the grid are that control's:
// they press a toolbar button or a sidebar row, and the grid listens on the
// window. With focus on a tile or on the page they stay the grid's. Delete and
// Backspace do nothing on a button, so they stay the grid's there too.
describe("useGridKeyboardNav - activation keys on a focused control", () => {
  const KEYS = ["Enter", " "];

  /** One page: a toolbar button, a sidebar row and a checkbox, then the grid. */
  function mountPage() {
    const page = document.createElement("div");
    page.innerHTML =
      '<button type="button" class="toolbar-btn">Filter</button>' +
      '<div role="button" tabindex="0" class="tree-row">Folder</div>' +
      '<input type="checkbox" class="check" />' +
      '<div role="grid"><div role="row" tabindex="0" class="tile">' +
      '<button type="button" tabindex="-1" class="in-tile">Move</button>' +
      "</div></div>";
    document.body.appendChild(page);
    return page;
  }

  it("leaves the keys to a focused button, button row or checkbox", () => {
    const { handleKeyDown, deps, deleteSelected, openLightbox } = makeNav({
      cursorIdx: 2,
    });
    const page = mountPage();
    try {
      for (const selector of [".toolbar-btn", ".tree-row", ".check"]) {
        const target = page.querySelector(selector);
        for (const key of KEYS) {
          const e = keyEvent({ key, target });
          handleKeyDown(e);
          expect(
            e.preventDefault,
            `${key} on ${selector}`,
          ).not.toHaveBeenCalled();
        }
      }
    } finally {
      page.remove();
    }

    expect(openLightbox).not.toHaveBeenCalled();
    expect(deleteSelected).not.toHaveBeenCalled();
    expect(deps.selectedImageIds.value).toEqual(["a", "b"]);
  });

  // A toolbar button keeps focus after a mouse click; Delete then still
  // deletes the selection, as it did before.
  it("still deletes with focus on a button or a button row", () => {
    const { handleKeyDown, deleteSelected } = makeNav({ cursorIdx: 2 });
    const page = mountPage();
    const button = page.querySelector(".toolbar-btn");
    const row = page.querySelector(".tree-row");
    try {
      handleKeyDown(keyEvent({ key: "Delete", target: button }));
      handleKeyDown(keyEvent({ key: "Backspace", target: row }));
      // A widget that took the key itself (a folder row's own Delete) keeps it.
      handleKeyDown(
        keyEvent({ key: "Delete", target: row, defaultPrevented: true }),
      );
    } finally {
      page.remove();
    }

    expect(deleteSelected).toHaveBeenCalledTimes(2);
  });

  it("still acts with focus on a tile or on the page", () => {
    const { handleKeyDown, deps, deleteSelected, openLightbox } = makeNav({
      cursorIdx: 2,
    });
    const page = mountPage();
    try {
      const tile = page.querySelector(".tile");
      handleKeyDown(keyEvent({ key: " ", target: tile }));
      expect(deps.selectedImageIds.value).toContain("c");
      handleKeyDown(keyEvent({ key: "Enter", target: document.body }));
      expect(openLightbox).toHaveBeenCalledTimes(1);
      handleKeyDown(keyEvent({ key: "Delete", target: tile }));
      handleKeyDown(keyEvent({ key: "Backspace", target: null }));
    } finally {
      page.remove();
    }

    expect(deleteSelected).toHaveBeenCalledTimes(2);
  });
});

// ---- Justified-mode vertical navigation ------------------------------------
// Same hand-built layout as useJustifiedLayout.test.js (gap 4):
//   row 0: widths [100, 300, 100] → centers 50, 254, 458
//   row 1: widths [400, 104]      → centers 200, 456
//   row 2: widths [100, 100, 100, 100] → centers 50, 154, 258, 362
const JUSTIFIED_FIXTURE = {
  rowStarts: [0, 3, 5, 9],
  rowHeights: [240, 240, 240],
  rowOffsets: [0, 244, 488],
  itemScaledWidths: [100, 300, 100, 400, 104, 100, 100, 100, 100],
  totalHeight: 728,
};
const NINE_IMAGES = ["a", "b", "c", "d", "e", "f", "g", "h", "i"].map((id) => ({
  id,
}));

describe("useGridKeyboardNav - justified vertical navigation", () => {
  it("moves DOM focus with the keyboard cursor", () => {
    const { handleKeyDown, focusCursor } = makeNav({ cursorIdx: 0 });

    handleKeyDown(keyEvent({ key: "ArrowRight" }));

    expect(focusCursor).toHaveBeenCalledWith(1);
  });

  it("ArrowDown moves to the nearest-center item of the next visual row", () => {
    const { handleKeyDown, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 1, // center 254 → row 1 nearest is idx 3 (center 200)
      justified: JUSTIFIED_FIXTURE,
    });
    handleKeyDown(keyEvent({ key: "ArrowDown" }));
    expect(deps.cursorIdx.value).toBe(3);
    expect(deps.selectedImageIds.value).toEqual(["d"]);
  });

  it("ArrowUp moves to the nearest-center item of the previous visual row", () => {
    const { handleKeyDown, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 4, // center 456 → row 0 nearest is idx 2 (center 458)
      justified: JUSTIFIED_FIXTURE,
    });
    handleKeyDown(keyEvent({ key: "ArrowUp" }));
    expect(deps.cursorIdx.value).toBe(2);
  });

  it("clamps ArrowUp in the first row to item 0 and ArrowDown in the last row to the last item", () => {
    const up = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 2,
      justified: JUSTIFIED_FIXTURE,
    });
    up.handleKeyDown(keyEvent({ key: "ArrowUp" }));
    expect(up.deps.cursorIdx.value).toBe(0);

    const down = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 6,
      justified: JUSTIFIED_FIXTURE,
    });
    down.handleKeyDown(keyEvent({ key: "ArrowDown" }));
    expect(down.deps.cursorIdx.value).toBe(8);
  });

  it("Ctrl+ArrowDown moves the cursor without changing the selection", () => {
    const { handleKeyDown, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 1,
      justified: JUSTIFIED_FIXTURE,
    });
    handleKeyDown(keyEvent({ key: "ArrowDown", ctrlKey: true }));
    expect(deps.cursorIdx.value).toBe(3);
    expect(deps.selectedImageIds.value).toEqual(["a", "b"]); // untouched
  });

  it("Shift+PageDown pages by VISUAL rows and extends the selection", () => {
    const { onGlobalKeyPress, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 0,
      justified: JUSTIFIED_FIXTURE,
      // One viewport of 490px spans rows 0→2 (rowOffsets 0/244/488).
      scrollWrapper: { clientHeight: 490, scrollTop: 0 },
      lastSelectedImageId: "a",
    });
    onGlobalKeyPress(
      "PageDown",
      keyEvent({ key: "PageDown", shiftKey: true, target: document.body }),
    );
    // Row 2's nearest-center item from center 50 is idx 5 (center 50).
    expect(deps.cursorIdx.value).toBe(5);
    expect(deps.selectedImageIds.value).toEqual(["a", "b", "c", "d", "e", "f"]);
  });

  // The window hands a Page key to the grid's own listener and to the app's,
  // which scrolls a page. Their order is not fixed, so both are tried.
  it.each([
    ["first", true],
    ["second", false],
  ])(
    "Shift+PageDown after a wheel scroll extends the selection to the page shown (grid listener %s)",
    (_order, gridFirst) => {
      const forty = Array.from({ length: 40 }, (_, i) => ({ id: `p${i}` }));
      const wrapper = { clientHeight: 256, scrollTop: 640, scrollHeight: 1280 };
      const { handleKeyDown, onGlobalKeyPress, deps } = makeNav({
        images: forty,
        cursorIdx: 1,
        scrollWrapper: wrapper,
        lastSelectedImageId: "p1",
      });
      const event = keyEvent({
        key: "PageDown",
        shiftKey: true,
        target: document.body,
      });
      if (gridFirst) handleKeyDown(event);
      onGlobalKeyPress(event.key, event);
      if (!gridFirst) handleKeyDown(event);
      expect(wrapper.scrollTop).toBe(896);
      // Row 7 is the top of the page shown; column 1 is the cursor's.
      expect(deps.cursorIdx.value).toBe(29);
      expect(deps.selectedImageIds.value).toEqual(
        forty.slice(1, 30).map((item) => item.id),
      );
    },
  );

  // Ghosts are skipped in the direction of travel: forward from the top row
  // of the page would land below it and scroll the view back down.
  it("Shift+PageUp from an off-screen cursor skips ghosts upward, onto the page shown", () => {
    const forty = Array.from({ length: 40 }, (_, i) => ({ id: `p${i}` }));
    const wrapper = { clientHeight: 256, scrollTop: 1024, scrollHeight: 1280 };
    const { onGlobalKeyPress, deps } = makeNav({
      images: forty,
      cursorIdx: 1,
      scrollWrapper: wrapper,
      lastSelectedImageId: "p1",
      // Everything on rows 6 and 7 after p24 is a ghost.
      ghostedIndexes: [25, 26, 27, 28, 29, 30, 31],
    });
    onGlobalKeyPress(
      "PageUp",
      keyEvent({ key: "PageUp", shiftKey: true, target: document.body }),
    );
    expect(wrapper.scrollTop).toBe(768);
    expect(deps.cursorIdx.value).toBe(24);
    expect(deps.selectedImageIds.value).toEqual(
      forty.slice(1, 25).map((item) => item.id),
    );
  });

  // Codex's case: the page shown starts with a ghosted row, but the row under
  // it is live. Scanning above the page would scroll the view up past it.
  it("PageUp from an off-screen cursor stays on the page shown when its top row is ghosted", () => {
    const forty = Array.from({ length: 40 }, (_, i) => ({ id: `p${i}` }));
    const wrapper = { clientHeight: 256, scrollTop: 1024, scrollHeight: 1280 };
    const { onGlobalKeyPress, deps } = makeNav({
      images: forty,
      cursorIdx: 1,
      scrollWrapper: wrapper,
      ghostedIndexes: [24, 25, 26, 27],
    });
    onGlobalKeyPress(
      "PageUp",
      keyEvent({ key: "PageUp", target: document.body }),
    );
    expect(wrapper.scrollTop).toBe(768);
    // Rows 6 and 7 are shown; row 6 is all ghosts, so the first live picture
    // of row 7, not p23 above the page.
    expect(deps.cursorIdx.value).toBe(28);
  });

  it("PageUp from an off-screen cursor leaves a page of ghosts the way it moved", () => {
    const forty = Array.from({ length: 40 }, (_, i) => ({ id: `p${i}` }));
    const wrapper = { clientHeight: 256, scrollTop: 768, scrollHeight: 1280 };
    const { onGlobalKeyPress, deps } = makeNav({
      images: forty,
      cursorIdx: 39,
      scrollWrapper: wrapper,
      // Rows 4 and 5, the page PageUp shows, are all ghosts.
      ghostedIndexes: [16, 17, 18, 19, 20, 21, 22, 23],
    });
    onGlobalKeyPress(
      "PageUp",
      keyEvent({ key: "PageUp", target: document.body }),
    );
    expect(wrapper.scrollTop).toBe(512);
    expect(deps.cursorIdx.value).toBe(15);
  });

  it("PageUp from an off-screen cursor skips ghosts forward when none lie above", () => {
    const forty = Array.from({ length: 40 }, (_, i) => ({ id: `p${i}` }));
    const wrapper = { clientHeight: 256, scrollTop: 768, scrollHeight: 1280 };
    const { onGlobalKeyPress, deps } = makeNav({
      images: forty,
      cursorIdx: 39,
      scrollWrapper: wrapper,
      ghostedIndexes: Array.from({ length: 20 }, (_, i) => i),
    });
    onGlobalKeyPress(
      "PageUp",
      keyEvent({ key: "PageUp", target: document.body }),
    );
    expect(wrapper.scrollTop).toBe(512);
    // Row 4, column 3 is p19, a ghost like everything above it: take p20.
    expect(deps.cursorIdx.value).toBe(20);
  });

  // Plain paging used to scroll the grid and leave the cursor off screen, so
  // the next arrow key jumped the view back to it.
  it("plain PageDown/PageUp take the cursor a page along, selection untouched", () => {
    const { onGlobalKeyPress, deps, focusCursor } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 0,
      // Two 128px rows of four columns fit the 256px viewport.
      scrollWrapper: { clientHeight: 256, scrollTop: 0, scrollHeight: 384 },
    });
    onGlobalKeyPress("PageDown", { target: document.body });
    expect(deps.cursorIdx.value).toBe(8);
    expect(focusCursor).toHaveBeenLastCalledWith(8);
    onGlobalKeyPress("PageUp", { target: document.body });
    expect(deps.cursorIdx.value).toBe(0);
    expect(deps.selectedImageIds.value).toEqual(["a", "b"]);
  });

  it("plain PageDown pages the cursor by VISUAL rows when justified", () => {
    const { onGlobalKeyPress, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 0,
      justified: JUSTIFIED_FIXTURE,
      scrollWrapper: { clientHeight: 490, scrollTop: 0 },
    });
    onGlobalKeyPress("PageDown", { target: document.body });
    expect(deps.cursorIdx.value).toBe(5);
    expect(deps.selectedImageIds.value).toEqual(["a", "b"]);
  });

  // Home and End left the cursor behind as well, and the next arrow key took
  // the view back to it.
  it("Home and End take the cursor to the first and last picture, selection untouched", () => {
    const wrapper = { clientHeight: 128, scrollTop: 0, scrollHeight: 384 };
    const { onGlobalKeyPress, deps, focusCursor } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 4,
      scrollWrapper: wrapper,
      ghostedIndexes: [0, 8],
    });
    onGlobalKeyPress("End", { target: document.body });
    expect(wrapper.scrollTop).toBe(256);
    expect(deps.cursorIdx.value).toBe(7);
    expect(focusCursor).toHaveBeenLastCalledWith(7);
    onGlobalKeyPress("Home", { target: document.body });
    expect(wrapper.scrollTop).toBe(0);
    expect(deps.cursorIdx.value).toBe(1);
    expect(deps.selectedImageIds.value).toEqual(["a", "b"]);

    // With Shift they only scroll, and with no cursor there is none to move.
    onGlobalKeyPress("End", { target: document.body, shiftKey: true });
    expect(wrapper.scrollTop).toBe(256);
    expect(deps.cursorIdx.value).toBe(1);
    deps.cursorIdx.value = null;
    onGlobalKeyPress("End", { target: document.body });
    expect(deps.cursorIdx.value).toBe(null);
  });

  // A cursor left behind by the mouse wheel is off screen: paging from it
  // would scroll the view straight back to it. The cursor lands on the page
  // the scroll shows instead, in its own column.
  it("plain PageUp after a wheel scroll to the bottom lands the cursor on the page shown, not back at the top", () => {
    const forty = Array.from({ length: 40 }, (_, i) => ({ id: `p${i}` }));
    // Ten 128px rows of four columns; two rows fit the 256px viewport.
    const wrapper = { clientHeight: 256, scrollTop: 1024, scrollHeight: 1280 };
    const { onGlobalKeyPress, deps } = makeNav({
      images: forty,
      cursorIdx: 1,
      scrollWrapper: wrapper,
    });
    onGlobalKeyPress("PageUp", { target: document.body });
    expect(wrapper.scrollTop).toBe(768);
    // Row 6 is the top of the page shown; column 1 is the cursor's.
    expect(deps.cursorIdx.value).toBe(25);
  });

  it("plain PageDown after a wheel scroll lands the cursor on the page shown", () => {
    const forty = Array.from({ length: 40 }, (_, i) => ({ id: `p${i}` }));
    const wrapper = { clientHeight: 256, scrollTop: 640, scrollHeight: 1280 };
    const { onGlobalKeyPress, deps } = makeNav({
      images: forty,
      cursorIdx: 0,
      scrollWrapper: wrapper,
    });
    onGlobalKeyPress("PageDown", { target: document.body });
    expect(wrapper.scrollTop).toBe(896);
    expect(deps.cursorIdx.value).toBe(28);
  });

  it("plain PageUp lands an off-screen cursor on the justified row shown", () => {
    // Viewport on row 2 only; PageUp scrolls to 248, which shows row 1
    // (244-484) bar its top 4px, and row 2 not at all.
    const wrapper = { clientHeight: 240, scrollTop: 488, scrollHeight: 728 };
    const { onGlobalKeyPress, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 0,
      justified: JUSTIFIED_FIXTURE,
      scrollWrapper: wrapper,
    });
    onGlobalKeyPress("PageUp", { target: document.body });
    expect(wrapper.scrollTop).toBe(248);
    // Row 1's nearest-center item from center 50 is idx 3 (center 200).
    expect(deps.cursorIdx.value).toBe(3);
  });

  // The grid's context menu leaves focus on the page or the tile and has no
  // scrim, so the dialog check does not see it.
  it("Shift+PageDown only scrolls while the grid's context menu is open", () => {
    const wrapper = { clientHeight: 256, scrollTop: 0, scrollHeight: 384 };
    const { onGlobalKeyPress, deps, focusCursor } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 0,
      scrollWrapper: wrapper,
      lastSelectedImageId: "a",
      contextMenuOpen: true,
    });
    onGlobalKeyPress(
      "PageDown",
      keyEvent({ key: "PageDown", shiftKey: true, target: document.body }),
    );
    expect(wrapper.scrollTop).toBe(128);
    expect(deps.cursorIdx.value).toBe(0);
    expect(deps.selectedImageIds.value).toEqual(["a", "b"]);
    expect(focusCursor).not.toHaveBeenCalled();
  });

  it("plain PageDown only scrolls with focus on a control outside the grid", () => {
    const button = document.createElement("button");
    document.body.appendChild(button);
    const wrapper = {
      clientHeight: 256,
      scrollTop: 0,
      scrollHeight: 384,
      contains: () => false,
    };
    try {
      const { onGlobalKeyPress, deps, focusCursor } = makeNav({
        images: NINE_IMAGES,
        cursorIdx: 0,
        scrollWrapper: wrapper,
      });
      onGlobalKeyPress("PageDown", { target: button });
      expect(wrapper.scrollTop).toBe(128);
      expect(deps.cursorIdx.value).toBe(0);
      expect(focusCursor).not.toHaveBeenCalled();
    } finally {
      button.remove();
    }
  });

  it("square mode keeps the uniform index ± columns arithmetic", () => {
    const { handleKeyDown, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 1,
      justified: null, // square
    });
    handleKeyDown(keyEvent({ key: "ArrowDown" }));
    expect(deps.cursorIdx.value).toBe(5); // 1 + columns(4)
    handleKeyDown(keyEvent({ key: "ArrowUp" }));
    expect(deps.cursorIdx.value).toBe(1);
  });
});

// ---------------------------------------------------------------------------
// Scrapheap ghosts
// ---------------------------------------------------------------------------
//
// A ghosted tile is on screen but inert - already in the Scrapheap, held there
// only while its undo is one click away. The cursor SKIPS them: parking on one
// would make every following key (Space, Enter, a digit) silently do nothing,
// which is indistinguishable from a broken feature.

describe("useGridKeyboardNav - ghosted tiles", () => {
  it("skips a ghosted tile in the direction of travel", () => {
    const { handleKeyDown, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 0,
      ghostedIndexes: [1, 2],
    });
    handleKeyDown(keyEvent({ key: "ArrowRight" }));
    expect(deps.cursorIdx.value).toBe(3);
    handleKeyDown(keyEvent({ key: "ArrowLeft" }));
    expect(deps.cursorIdx.value).toBe(0);
  });

  it("stays put when every cell ahead is ghosted", () => {
    const { handleKeyDown, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 6,
      ghostedIndexes: [7, 8],
    });
    handleKeyDown(keyEvent({ key: "ArrowRight" }));
    expect(deps.cursorIdx.value).toBe(6);
  });

  it("skips ghosts on the vertical move too", () => {
    const { handleKeyDown, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 0,
      ghostedIndexes: [3],
    });
    // Down lands on 3 (0 + columns), which is ghosted → scan forward to 4.
    handleKeyDown(keyEvent({ key: "ArrowDown" }));
    expect(deps.cursorIdx.value).toBe(4);
  });

  it("leaves ghosts out of a Shift+arrow range", () => {
    const { handleKeyDown, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 0,
      lastSelectedImageId: "a",
      ghostedIndexes: [1],
    });
    handleKeyDown(keyEvent({ key: "ArrowRight", shiftKey: true }));
    // The cursor skips the ghost at 1 and lands on 2; the span 0..2 then drops
    // the ghost silently - a count that included it would be the surprise.
    expect(deps.selectedImageIds.value).toEqual(["a", "c"]);
  });

  it("leaves ghosts out of Ctrl+A", () => {
    const { handleKeyDown, deps } = makeNav({
      images: NINE_IMAGES,
      ghostedIndexes: [0, 5],
    });
    handleKeyDown(keyEvent({ key: "a", ctrlKey: true }));
    // "Select all" has to mean "all a bulk action can act on".
    expect(deps.selectedImageIds.value).not.toContain("a");
    expect(deps.selectedImageIds.value).not.toContain("f");
    expect(deps.selectedImageIds.value).toHaveLength(7);
  });

  it("does not open the lightbox on a ghost the cursor was already sitting on", () => {
    const { handleKeyDown, openLightbox } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 2,
      ghostedIndexes: [2],
    });
    handleKeyDown(keyEvent({ key: "Enter" }));
    expect(openLightbox).not.toHaveBeenCalled();
  });

  it("does not toggle selection with Space on a ghost under the cursor", () => {
    const { handleKeyDown, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 2,
      ghostedIndexes: [2],
    });
    const before = [...deps.selectedImageIds.value];
    handleKeyDown(keyEvent({ key: " " }));
    expect(deps.selectedImageIds.value).toEqual(before);
  });
});

// The Shift range anchor is useMultiSelect's ref, the one a click sets. Every
// key that sets the selection writes it there, so a click can extend from it.
describe("useGridKeyboardNav - selection anchor", () => {
  it("keys that set the selection move the shared anchor", () => {
    const { handleKeyDown, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 0,
      lastSelectedImageId: "a",
    });
    handleKeyDown(keyEvent({ key: "ArrowRight" }));
    expect(deps.lastSelectedImageId.value).toBe("b");
    handleKeyDown(keyEvent({ key: "ArrowRight", ctrlKey: true }));
    handleKeyDown(keyEvent({ key: " " }));
    expect(deps.lastSelectedImageId.value).toBe("c");
    handleKeyDown(keyEvent({ key: "a", ctrlKey: true }));
    expect(deps.lastSelectedImageId.value).toBeNull();
    handleKeyDown(keyEvent({ key: "g" }));
    expect(deps.lastSelectedImageId.value).toBe("a");
    handleKeyDown(keyEvent({ key: "Escape" }));
    expect(deps.lastSelectedImageId.value).toBeNull();
  });

  it("with no anchor, Shift+arrow anchors where it lands and then extends", () => {
    const { handleKeyDown, deps } = makeNav({
      images: NINE_IMAGES,
      cursorIdx: 2,
    });
    handleKeyDown(keyEvent({ key: "ArrowRight", shiftKey: true }));
    expect(deps.selectedImageIds.value).toEqual(["d"]);
    handleKeyDown(keyEvent({ key: "ArrowRight", shiftKey: true }));
    expect(deps.selectedImageIds.value).toEqual(["d", "e"]);
  });
});

// Esc peels one layer per press: an open menu, then the selection, then the
// search, then the filters. The grid action pill puts an Esc keycap on
// whichever button the key will actually reach, so the ladder has to match
// what the keycap promises (merged-grid-action-pill.md §6.1).
describe("Escape ladder", () => {
  it("clears the selection first and leaves the search alone", () => {
    const { handleKeyDown, deps, clearSearchQuery } = makeNav({
      showSelectionBar: true,
      searchQuery: "sunset",
    });
    handleKeyDown(keyEvent({ key: "Escape" }));
    expect(deps.selectedImageIds.value).toEqual([]);
    expect(clearSearchQuery).not.toHaveBeenCalled();
  });

  it("clears a text search once nothing is selected", () => {
    const { handleKeyDown, clearSearchQuery } = makeNav({
      showSelectionBar: false,
      searchQuery: "sunset",
    });
    handleKeyDown(keyEvent({ key: "Escape" }));
    expect(clearSearchQuery).toHaveBeenCalledTimes(1);
  });

  it("clears a search that has no query string behind it", () => {
    // Reverse image, similar faces and a person face search all produce results
    // with an empty `searchQuery`. The gate only ever asked about the text
    // query, so Esc silently did nothing in those modes even though
    // `clearSearchQuery` has always reset them.
    const { handleKeyDown, clearSearchQuery } = makeNav({
      showSelectionBar: false,
      searchResultsActive: true,
      searchQuery: "",
    });
    handleKeyDown(keyEvent({ key: "Escape" }));
    expect(clearSearchQuery).toHaveBeenCalledTimes(1);
  });

  it("does not clear a search that is not running", () => {
    const { handleKeyDown, clearSearchQuery } = makeNav({
      showSelectionBar: false,
      searchResultsActive: false,
      searchQuery: "",
    });
    handleKeyDown(keyEvent({ key: "Escape" }));
    expect(clearSearchQuery).not.toHaveBeenCalled();
  });

  it("clears the filters once nothing is selected and no search runs", () => {
    const {
      handleKeyDown,
      clearFilters,
      clearSearchQuery,
      escapeClearsFilters,
    } = makeNav({ showSelectionBar: false, filtersActive: true });
    expect(escapeClearsFilters.value).toBe(true);
    handleKeyDown(keyEvent({ key: "Escape" }));
    expect(clearFilters).toHaveBeenCalledTimes(1);
    expect(clearSearchQuery).not.toHaveBeenCalled();
  });

  it("clears the search before the filters", () => {
    const {
      handleKeyDown,
      clearFilters,
      clearSearchQuery,
      escapeClearsFilters,
    } = makeNav({
      showSelectionBar: false,
      searchQuery: "sunset",
      filtersActive: true,
    });
    expect(escapeClearsFilters.value).toBe(false);
    handleKeyDown(keyEvent({ key: "Escape" }));
    expect(clearSearchQuery).toHaveBeenCalledTimes(1);
    expect(clearFilters).not.toHaveBeenCalled();
  });

  it("clears the selection before the filters", () => {
    const { handleKeyDown, deps, clearFilters, escapeClearsFilters } = makeNav({
      showSelectionBar: true,
      filtersActive: true,
    });
    expect(escapeClearsFilters.value).toBe(false);
    handleKeyDown(keyEvent({ key: "Escape" }));
    expect(deps.selectedImageIds.value).toEqual([]);
    expect(clearFilters).not.toHaveBeenCalled();
  });

  it("does not clear filters that are not on", () => {
    const { handleKeyDown, clearFilters, escapeClearsFilters } = makeNav({
      showSelectionBar: false,
      filtersActive: false,
    });
    expect(escapeClearsFilters.value).toBe(false);
    handleKeyDown(keyEvent({ key: "Escape" }));
    expect(clearFilters).not.toHaveBeenCalled();
  });

  it("stands aside while a menu is open, so its Esc only closes it", () => {
    // Vuetify adds a menu's own Esc listener on window when it opens, after
    // the grid's: the Esc that closes the Filters menu reaches the grid first.
    const menu = document.createElement("div");
    menu.className = "v-overlay v-menu v-overlay--active";
    document.body.appendChild(menu);
    try {
      const { handleKeyDown, clearFilters, clearSearchQuery } = makeNav({
        showSelectionBar: false,
        filtersActive: true,
      });
      handleKeyDown(keyEvent({ key: "Escape" }));
      expect(clearFilters).not.toHaveBeenCalled();
      expect(clearSearchQuery).not.toHaveBeenCalled();
    } finally {
      menu.remove();
    }
  });

  it("stands aside while the auto-hide sidebar floats over the grid", () => {
    // useGlobalKeydown hides the revealed sidebar on the same Esc, so Clear
    // all must not advertise it either.
    const { handleKeyDown, clearFilters, escapeClearsFilters } = makeNav({
      showSelectionBar: false,
      filtersActive: true,
    });
    const sidebar = useSidebarStore();
    sidebar.setSidebarPinned(false); // unpinned: revealed, floating
    try {
      expect(sidebar.sidebarOverlay && sidebar.sidebarVisible).toBe(true);
      expect(escapeClearsFilters.value).toBe(false);
      handleKeyDown(keyEvent({ key: "Escape" }));
      expect(clearFilters).not.toHaveBeenCalled();
      sidebar.hideAutoSidebar();
      expect(escapeClearsFilters.value).toBe(true);
      handleKeyDown(keyEvent({ key: "Escape" }));
      expect(clearFilters).toHaveBeenCalledTimes(1);
    } finally {
      // The preference is saved to localStorage, which outlives this pinia.
      sidebar.setSidebarPinned(true);
    }
  });

  it("is not held back by a tooltip", () => {
    const tip = document.createElement("div");
    tip.className = "v-overlay v-tooltip v-overlay--active";
    document.body.appendChild(tip);
    try {
      const { handleKeyDown, clearFilters } = makeNav({
        showSelectionBar: false,
        filtersActive: true,
      });
      handleKeyDown(keyEvent({ key: "Escape" }));
      expect(clearFilters).toHaveBeenCalledTimes(1);
    } finally {
      tip.remove();
    }
  });
});

describe("useGridKeyboardNav - reordering an open stack", () => {
  // A stand-in for the grid's move: "b" belongs to an open stack, and moving it
  // later swaps it with "c" the way the real reorder lays the stack out again.
  function stackMove(deps) {
    return vi.fn((id, where) => {
      if (id !== "b") return false;
      if (where === "later") {
        deps.allGridImages.value = [{ id: "a" }, { id: "c" }, { id: "b" }];
      }
      return true;
    });
  }

  it("Ctrl+→ moves the cursor's picture and the cursor follows it", () => {
    const move = vi.fn();
    const { handleKeyDown, deps, focusCursor } = makeNav({
      cursorIdx: 1,
      moveStackMember: move,
    });
    move.mockImplementation(stackMove(deps));
    handleKeyDown(keyEvent({ key: "ArrowRight", ctrlKey: true }));
    expect(move).toHaveBeenCalledWith("b", "later");
    expect(deps.cursorIdx.value).toBe(2);
    expect(focusCursor).toHaveBeenCalledWith(2);
    // Moving a picture is not a selection change.
    expect(deps.selectedImageIds.value).toEqual(["a", "b"]);
  });

  it("Ctrl+← asks for the earlier move", () => {
    const move = vi.fn(() => true);
    const { handleKeyDown } = makeNav({ cursorIdx: 1, moveStackMember: move });
    handleKeyDown(keyEvent({ key: "ArrowLeft", metaKey: true }));
    expect(move).toHaveBeenCalledWith("b", "earlier");
  });

  it("falls back to moving the cursor alone outside an open stack", () => {
    const move = vi.fn(() => true);
    const { handleKeyDown, deps } = makeNav({
      cursorIdx: 0,
      moveStackMember: move,
      getOpenStackPlace: () => null,
    });
    handleKeyDown(keyEvent({ key: "ArrowRight", ctrlKey: true }));
    expect(move).not.toHaveBeenCalled();
    expect(deps.cursorIdx.value).toBe(1);
    expect(deps.selectedImageIds.value).toEqual(["a", "b"]);
  });

  it("leaves plain and Shift arrows to navigation", () => {
    const move = vi.fn(() => true);
    const { handleKeyDown } = makeNav({ cursorIdx: 1, moveStackMember: move });
    handleKeyDown(keyEvent({ key: "ArrowRight" }));
    handleKeyDown(
      keyEvent({ key: "ArrowRight", ctrlKey: true, shiftKey: true }),
    );
    expect(move).not.toHaveBeenCalled();
  });

  it("Ctrl+Home makes the cursor's picture the cover instead of scrolling", () => {
    const move = vi.fn(() => true);
    const wrapper = { scrollTop: 500, clientHeight: 200 };
    const { onGlobalKeyPress } = makeNav({
      cursorIdx: 1,
      moveStackMember: move,
      scrollWrapper: wrapper,
    });
    onGlobalKeyPress("Home", { ctrlKey: true });
    expect(move).toHaveBeenCalledWith("b", "cover");
    expect(wrapper.scrollTop).toBe(500);
  });

  // On the cover, Ctrl+Home changes nothing, but it is still the stack's key:
  // falling through would jump the grid to the top under the user.
  it("keeps a no-op stack key off the scroll and the cursor", () => {
    const move = vi.fn(() => false);
    const wrapper = { scrollTop: 500, clientHeight: 200 };
    const { onGlobalKeyPress, handleKeyDown, deps } = makeNav({
      cursorIdx: 1,
      moveStackMember: move,
      scrollWrapper: wrapper,
    });
    onGlobalKeyPress("Home", { ctrlKey: true });
    expect(wrapper.scrollTop).toBe(500);
    handleKeyDown(keyEvent({ key: "ArrowLeft", ctrlKey: true }));
    expect(deps.cursorIdx.value).toBe(1);
  });

  it("plain Home still scrolls to the top", () => {
    const move = vi.fn(() => true);
    const wrapper = { scrollTop: 500, clientHeight: 200 };
    const { onGlobalKeyPress } = makeNav({
      cursorIdx: 1,
      moveStackMember: move,
      scrollWrapper: wrapper,
    });
    onGlobalKeyPress("Home", {});
    expect(move).not.toHaveBeenCalled();
    expect(wrapper.scrollTop).toBe(0);
  });

  // One 128px row, plus the scroller's own padding below it: End is the
  // scroller's bottom, not the row model's, or the last row is cut off.
  it("End reaches the bottom of the scroller, padding included", () => {
    const wrapper = { scrollTop: 0, clientHeight: 100, scrollHeight: 141 };
    const { onGlobalKeyPress } = makeNav({ scrollWrapper: wrapper });
    onGlobalKeyPress("End", {});
    expect(wrapper.scrollTop).toBe(41);
  });
});

describe("H favourites", () => {
  it("toggles the selection, but marks nothing in the Scrapheap", () => {
    const nav = makeNav();
    nav.handleKeyDown(keyEvent({ key: "h" }));
    expect(nav.toggleFavourite).toHaveBeenCalledWith(["a", "b"]);

    const heap = makeNav({ scrapheap: true });
    heap.handleKeyDown(keyEvent({ key: "h" }));
    expect(heap.toggleFavourite).not.toHaveBeenCalled();
  });
});

describe("useGridKeyboardNav - star keys and Ctrl+V (#2139)", () => {
  // Digits are read by position (e.code); a modifier held is never a rating.
  it("rates on a bare digit and not when Ctrl, Shift or Alt is held", () => {
    const { handleKeyDown, applyScoresForSelection } = makeNav();

    handleKeyDown(keyEvent({ key: "2", code: "Digit2", ctrlKey: true }));
    handleKeyDown(keyEvent({ key: "@", code: "Digit2", shiftKey: true }));
    handleKeyDown(keyEvent({ key: "2", code: "Digit2", altKey: true }));
    expect(applyScoresForSelection).not.toHaveBeenCalled();

    handleKeyDown(keyEvent({ key: "2", code: "Digit2" }));
    expect(applyScoresForSelection).toHaveBeenCalledWith(["a", "b"], 2);
  });

  it("a modified digit does not rate the hovered picture when nothing is selected", () => {
    const { handleKeyDown, deps, setScore } = makeNav();
    deps.selectedImageIds.value = [];
    deps.hoveredImageIdx.value = 0;

    handleKeyDown(keyEvent({ key: "2", code: "Digit2", ctrlKey: true }));
    expect(setScore).not.toHaveBeenCalled();

    handleKeyDown(keyEvent({ key: "2", code: "Digit2" }));
    expect(setScore).toHaveBeenCalledWith({ id: "a" }, 2);
  });

  it("still rates from the numpad", () => {
    const { handleKeyDown, applyScoresForSelection } = makeNav();

    handleKeyDown(keyEvent({ key: "3", code: "Numpad3" }));
    expect(applyScoresForSelection).toHaveBeenCalledWith(["a", "b"], 3);
  });

  // The server rates no deleted picture; a digit there would draw stars it
  // never stored.
  it("rates nothing in the Scrapheap", () => {
    const heap = makeNav({ scrapheap: true });
    heap.handleKeyDown(keyEvent({ key: "3", code: "Digit3" }));
    expect(heap.applyScoresForSelection).not.toHaveBeenCalled();

    heap.deps.selectedImageIds.value = [];
    heap.deps.hoveredImageIdx.value = 0;
    heap.handleKeyDown(keyEvent({ key: "3", code: "Digit3" }));
    expect(heap.setScore).not.toHaveBeenCalled();
  });

  it("Ctrl+V pastes the copied tags on the selection", async () => {
    const { handleKeyDown } = makeNav();
    const result = { pictureIds: ["a"], failed: 0 };
    const paste = vi
      .spyOn(useTagClipboardStore(), "pasteClipboard")
      .mockResolvedValue(result);
    const event = keyEvent({ key: "v", code: "KeyV", ctrlKey: true });

    handleKeyDown(event);
    await Promise.resolve();
    await Promise.resolve();

    expect(event.preventDefault).toHaveBeenCalled();
    expect(paste).toHaveBeenCalledWith(["a", "b"]);
  });

  it("Ctrl+Shift+V and Ctrl+V with nothing selected are left to the browser", () => {
    const { handleKeyDown, deps } = makeNav();
    const paste = vi
      .spyOn(useTagClipboardStore(), "pasteClipboard")
      .mockResolvedValue(null);

    handleKeyDown(keyEvent({ key: "V", ctrlKey: true, shiftKey: true }));
    expect(paste).not.toHaveBeenCalled();

    deps.selectedImageIds.value = [];
    handleKeyDown(keyEvent({ key: "v", ctrlKey: true }));
    expect(paste).not.toHaveBeenCalled();
  });

  it("Ctrl+V does nothing on auto-repeat or behind a modal dialog", () => {
    const { handleKeyDown } = makeNav();
    const paste = vi
      .spyOn(useTagClipboardStore(), "pasteClipboard")
      .mockResolvedValue(null);
    handleKeyDown(
      keyEvent({ key: "v", code: "KeyV", ctrlKey: true, repeat: true }),
    );
    const overlay = document.createElement("div");
    overlay.className = "v-overlay--active";
    overlay.innerHTML = '<div class="v-overlay__scrim"></div>';
    document.body.appendChild(overlay);
    try {
      handleKeyDown(keyEvent({ key: "v", code: "KeyV", ctrlKey: true }));
    } finally {
      overlay.remove();
    }

    expect(paste).not.toHaveBeenCalled();
  });

  it("does not paste on a read-only library", () => {
    const { handleKeyDown } = makeNav();
    const paste = vi
      .spyOn(useTagClipboardStore(), "pasteClipboard")
      .mockResolvedValue(null);
    isReadOnly.value = true;
    try {
      handleKeyDown(keyEvent({ key: "v", ctrlKey: true }));
    } finally {
      isReadOnly.value = false;
    }
    expect(paste).not.toHaveBeenCalled();
  });
});

describe("useGridKeyboardNav - Ctrl/Cmd+C copies the selection as files (#2419)", () => {
  it("copies the selected picture ids with Ctrl+C and with Cmd+C", () => {
    const { handleKeyDown, deps } = makeNav();
    deps.selectedImageIds.value = ["3", "7"];
    const event = keyEvent({ key: "c", ctrlKey: true });
    handleKeyDown(event);
    expect(event.preventDefault).toHaveBeenCalled();
    expect(copyPicturesAsFiles).toHaveBeenCalledWith([3, 7]);
    handleKeyDown(keyEvent({ key: "C", metaKey: true }));
    expect(copyPicturesAsFiles).toHaveBeenCalledTimes(2);
  });

  it("leaves the key alone off the desktop, with no selection, on repeat or with Shift", () => {
    const { handleKeyDown, deps } = makeNav();
    deps.selectedImageIds.value = ["3"];
    handleKeyDown(keyEvent({ key: "c", ctrlKey: true, repeat: true }));
    handleKeyDown(keyEvent({ key: "c", ctrlKey: true, shiftKey: true }));
    handleKeyDown(keyEvent({ key: "c" }));
    canCopyFiles.mockReturnValueOnce(false);
    const browser = keyEvent({ key: "c", ctrlKey: true });
    handleKeyDown(browser);
    expect(browser.preventDefault).not.toHaveBeenCalled();
    deps.selectedImageIds.value = [];
    handleKeyDown(keyEvent({ key: "c", ctrlKey: true }));
    expect(copyPicturesAsFiles).not.toHaveBeenCalled();
  });

  it("lets the browser copy text the reader selected", () => {
    const { handleKeyDown, deps } = makeNav();
    deps.selectedImageIds.value = ["3"];
    const p = document.createElement("p");
    p.textContent = "some caption";
    document.body.appendChild(p);
    try {
      window.getSelection().selectAllChildren(p);
      handleKeyDown(keyEvent({ key: "c", ctrlKey: true }));
    } finally {
      window.getSelection().removeAllRanges();
      p.remove();
    }
    expect(copyPicturesAsFiles).not.toHaveBeenCalled();
  });
});
