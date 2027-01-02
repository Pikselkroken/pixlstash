import { computed } from "vue";
import { getPictureId } from "../utils/media.js";
import { isReadOnly } from "../utils/apiClient";
import {
  rowAtOffset,
  rowOfIndex,
  verticalNeighborIndex,
  JUSTIFIED_ROW_GAP,
} from "./useJustifiedLayout.js";
import { useGridStore } from "../stores/useGridStore";
import { useSearchStore } from "../stores/useSearchStore";
import { useSidebarStore } from "../stores/useSidebarStore";
import { FAVOURITE_KEY } from "../stores/useFavouritesStore";
import { useTagClipboardStore } from "../stores/useTagClipboardStore";
import { bareDigit } from "../utils/shortcutKeys";
import { focusedControlOwnsKey, hasNativeCopyContext } from "../utils/dom.js";
import { canCopyFiles, copyPicturesAsFiles } from "../utils/copyAsFiles.js";

/** The keys a menu moves between its rows and into and out of a submenu. */
const MENU_ARROWS = ["ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight"];
/** A menu, wherever it is drawn: not every one is in a Vuetify overlay. */
const MENU_SELECTOR = '[role="menu"], [role="menubar"]';
/** A button that opens a menu; `true` is ARIA's older spelling of `menu`. */
const MENU_TRIGGER_SELECTOR = '[aria-haspopup="menu"], [aria-haspopup="true"]';

/**
 * Manages keyboard navigation and keyboard-driven actions for the image grid.
 *
 * Vertical navigation is layout-aware: in the uniform 'square' grid Up/Down is
 * `index ± columns` (unchanged); in 'justified' mode rows hold varying item
 * counts, so Up/Down moves to the item in the adjacent visual row whose
 * horizontal center is nearest the current item's center, and paging moves by
 * visual rows derived from the packed row offsets.
 *
 * @param {Object} deps - Reactive refs from other composables / ImageGrid.
 *   `isJustifiedMode` / `justifiedLayout` (from useVirtualScroll) are optional;
 *   when absent or false/null the uniform square-grid arithmetic is used.
 * @param {Object} props - Component props
 * @param {Function} emit - Component emit function
 * @param {Object} callbacks - Functions provided by ImageGrid
 */
export function useGridKeyboardNav(
  {
    scrollWrapper,
    allGridImages,
    rowHeight,
    visibleStart,
    lightboxOpen,
    reviewOverlayOpen,
    showSelectionBar,
    searchResultsActive,
    // Any filter chip is showing: Esc's last rung clears them.
    filtersActive = { value: false },
    selectedImageIds,
    lastSelectedImageId,
    cursorIdx,
    isMultiCharacterView,
    isSetOverlapView,
    hoveredImageIdx,
    toolbarSelectionMenuOpen,
    // The grid's own right-click menu: it keeps focus off itself and has no
    // scrim, so neither the focus nor the dialog check sees it.
    contextMenuOpen,
    isJustifiedMode,
    justifiedLayout,
    isGhosted = () => false,
    // The Scrapheap shows no heart, so H marks nothing there either.
    isScrapheap = () => false,
  },
  props,
  emit,
  {
    clearFaceSelection,
    clearSearchQuery,
    clearFilters = () => {},
    scrollCursorIntoView,
    focusCursor = () => {},
    openLightbox,
    deleteSelected,
    selectionBarRef,
    applyScoresForSelection,
    setScore,
    toggleFavourite = () => {},
    moveStackMember = () => false,
    getOpenStackPlace = () => null,
  },
) {
  const searchStore = useSearchStore();
  const sidebarStore = useSidebarStore();
  const gridStore = useGridStore();
  const tagClipboard = useTagClipboardStore();

  /**
   * The star rating a bare digit gives: 0-5 with no modifier held, else null.
   * Ctrl+2 is not two stars.
   */
  function starRating(event) {
    const digit = bareDigit(event);
    return digit !== null && digit <= 5 ? digit : null;
  }

  /**
   * What the next Esc clears, one layer per press: the selection, then the
   * multi-selection bar, then the search, then the filters. Null when there is
   * nothing left to clear.
   */
  function escapeTarget() {
    if (showSelectionBar.value) return "selection";
    if (isMultiCharacterView.value || isSetOverlapView.value) return "multi";
    // `searchResultsActive` covers the modes with no query string behind them
    // (reverse image, similar faces, a person face search), which
    // `clearSearchQuery` resets as well (merged-grid-action-pill.md §6.1).
    if (searchResultsActive?.value || searchStore.searchQuery?.trim()) {
      return "search";
    }
    if (filtersActive.value) return "filters";
    return null;
  }

  // The auto-hide sidebar floats over the grid; Esc hides it (useGlobalKeydown).
  function sidebarOwnsEscape() {
    return sidebarStore.sidebarOverlay && sidebarStore.sidebarVisible;
  }

  // Whether Esc reaches the filter strip's Clear all, so it can say so. The
  // sidebar is store state and gates it; an open menu or dialog is DOM state a
  // computed cannot watch, so the hint would cache a stale answer either way.
  const escapeClearsFilters = computed(
    () => !sidebarOwnsEscape() && escapeTarget() === "filters",
  );

  /**
   * Something on top of the grid takes this Esc: the floating sidebar, or a
   * Vuetify menu or dialog. A Vuetify overlay's own Esc listener goes on
   * `window` when it opens, after the grid's, so the grid sees the key first:
   * without this the Esc that closes the Filters menu would also clear the
   * filters.
   */
  function overlayOwnsEscape() {
    if (sidebarOwnsEscape()) return true;
    return (
      typeof document !== "undefined" &&
      document.querySelector(
        ".v-overlay--active:not(.v-tooltip):not(.v-snackbar)",
      ) != null
    );
  }

  /**
   * Ctrl+V on the grid selection: paste the copied tags. The grid refreshes
   * from the backend's tags_changed event, not from here (#3332).
   */
  function pasteOnSelection(ids) {
    Promise.resolve(tagClipboard.pasteClipboard(ids)).catch((error) => {
      // pasteClipboard reports its own failures to the person; this logs
      // anything it threw past that.
      console.error("Pasting tags failed on", ids, error);
    });
  }
  // ── Scrapheap ghosts ────────────────────────────────────────────────────
  // A ghosted tile is on screen but inert: it is already in the Scrapheap and
  // is only being held there while its undo is one click away.
  //
  // The cursor SKIPS them rather than landing on them. A cursor parked on an
  // inert cell makes every following key a dead key - Space, Enter, a digit,
  // all silently doing nothing with no way to tell that from a broken feature,
  // which is the one outcome this codebase treats as unacceptable. One linear
  // scan in the direction of travel serves all four arrow keys and both paging
  // keys, in both the uniform and the justified layout, because it is a pure
  // index predicate over `allGridImages` and touches no geometry.

  /**
   * First non-ghosted index at or after `index`, travelling in `step`, within
   * `first`..`last` (the whole grid by default).
   * @returns {number|null} null when there is none (leave the cursor put).
   */
  function skipGhosts(
    index,
    step,
    first = 0,
    last = allGridImages.value.length - 1,
  ) {
    if (index == null || index < first || index > last) return null;
    const direction = step < 0 ? -1 : 1;
    for (let i = index; i >= first && i <= last; i += direction) {
      if (!isGhosted(i)) return i;
    }
    return null;
  }

  /** Drop ghosted ids from a selection about to be committed. */
  function withoutGhosts(indexedIds) {
    return indexedIds
      .filter(({ index }) => !isGhosted(index))
      .map(({ id }) => id);
  }

  /** `[start, end]` of `allGridImages` as selectable ids, ghosts skipped. */
  function selectableRange(start, end) {
    return withoutGhosts(
      allGridImages.value
        .slice(start, end + 1)
        .map((img, offset) => ({ id: img?.id, index: start + offset }))
        .filter((entry) => Boolean(entry.id)),
    );
  }

  /**
   * Select from the range anchor to `newIdx`, as a Shift+click does. The
   * anchor is `useMultiSelect`'s `lastSelectedImageId`, the ref a click sets,
   * so mouse and keyboard ranges can be mixed in any order. With no anchor in
   * the grid, the picture at `newIdx` becomes the anchor, as on a Shift+click.
   */
  function selectRangeTo(newIdx) {
    const anchorId = lastSelectedImageId.value;
    const anchorIndex =
      anchorId == null
        ? -1
        : allGridImages.value.findIndex(
            (item) => getPictureId(item?.id) === getPictureId(anchorId),
          );
    if (anchorIndex < 0) {
      const id = allGridImages.value[newIdx]?.id;
      if (id) lastSelectedImageId.value = id;
      selectedImageIds.value = selectableRange(newIdx, newIdx);
      return;
    }
    selectedImageIds.value = selectableRange(
      Math.min(anchorIndex, newIdx),
      Math.max(anchorIndex, newIdx),
    );
  }

  // The packed justified layout when active, else null (→ uniform grid math).
  function activeJustifiedLayout() {
    if (!isJustifiedMode?.value) return null;
    const layout = justifiedLayout?.value;
    return layout && layout.rowHeights.length > 0 ? layout : null;
  }

  /**
   * Where Page Up or Page Down takes the cursor: one viewport of rows from it,
   * on the nearest picture that is not a ghost. Plain and Shift paging share
   * it, so a page is the same distance with or without a selection.
   *
   * @param {number} direction - 1 for Page Down, -1 for Page Up.
   * @returns {number|null} null with no cursor, or when every picture that
   *   way is a ghost (leave the cursor put).
   */
  function pageTargetIndex(direction) {
    const total = allGridImages.value.length;
    if (total === 0 || cursorIdx.value === null) return null;
    const cols = Math.max(1, gridStore.columns || 1);
    const packedLayout = activeJustifiedLayout();
    let newIdx;
    if (packedLayout) {
      // Page by VISUAL rows: find the packed row one viewport height away
      // from the cursor's row via the exact row offsets, then land on the
      // nearest-center item of that row (rowsPerPage × cols is meaningless
      // when items-per-row varies).
      const viewportHeight = scrollWrapper.value?.clientHeight || 0;
      const currentRow = rowOfIndex(packedLayout.rowStarts, cursorIdx.value);
      let rowDelta;
      if (viewportHeight > 0) {
        const targetY =
          packedLayout.rowOffsets[currentRow] + direction * viewportHeight;
        const targetRow = rowAtOffset(
          packedLayout.rowOffsets,
          Math.max(0, targetY),
        );
        rowDelta = targetRow - currentRow;
        // A viewport shorter than one row must still move.
        if (rowDelta === 0) rowDelta = direction;
      } else {
        // No measurable viewport: same 5-row fallback as the square path.
        rowDelta = direction * 5;
      }
      newIdx = verticalNeighborIndex(
        packedLayout,
        JUSTIFIED_ROW_GAP,
        cursorIdx.value,
        rowDelta,
      );
    } else {
      const rowsPerPage = scrollWrapper.value
        ? Math.max(
            1,
            Math.floor(scrollWrapper.value.clientHeight / rowHeight.value),
          )
        : 5;
      const delta = rowsPerPage * cols;
      newIdx =
        direction > 0
          ? Math.min(total - 1, cursorIdx.value + delta)
          : Math.max(0, cursorIdx.value - delta);
    }
    return skipGhosts(newIdx, direction);
  }

  /**
   * Whether any of the cursor's row is in the viewport. True with no cursor or
   * no measurable viewport, so paging then counts from the cursor as before.
   */
  function cursorRowInView() {
    const wrapper = scrollWrapper.value;
    if (!wrapper?.clientHeight || cursorIdx.value === null) return true;
    const packedLayout = activeJustifiedLayout();
    let top;
    let bottom;
    if (packedLayout) {
      const row = rowOfIndex(packedLayout.rowStarts, cursorIdx.value);
      top = packedLayout.rowOffsets[row];
      bottom = top + packedLayout.rowHeights[row];
    } else {
      const cols = Math.max(1, gridStore.columns || 1);
      top = Math.floor(cursorIdx.value / cols) * rowHeight.value;
      bottom = top + rowHeight.value;
    }
    return (
      bottom > wrapper.scrollTop &&
      top < wrapper.scrollTop + wrapper.clientHeight
    );
  }

  /**
   * Where Page Up or Page Down takes a cursor that was off screen, as after
   * a mouse-wheel scroll: the top row of the page the scroll shows, in
   * the cursor's column (nearest center when justified). Paging from the old
   * cursor would scroll the view straight back to it.
   *
   * Ghosts are skipped inside the page shown: the way the page moved first,
   * then back. Leaving the page would scroll the view away from it again.
   * Only a page of ghosts sends the scan outside it, the way the page moved
   * and then back.
   *
   * @param {number} direction - 1 for Page Down, -1 for Page Up.
   * @returns {number|null} null with no cursor or no viewport.
   */
  function viewTargetIndex(direction) {
    const wrapper = scrollWrapper.value;
    const total = allGridImages.value.length;
    if (!wrapper || total === 0 || cursorIdx.value === null) return null;
    const viewTop = wrapper.scrollTop;
    const viewBottom = viewTop + wrapper.clientHeight;
    const packedLayout = activeJustifiedLayout();
    let newIdx;
    // The indexes on the rows shown, from the chosen top row down.
    let first;
    let last;
    if (packedLayout) {
      const offsets = packedLayout.rowOffsets;
      const lastRow = packedLayout.rowHeights.length - 1;
      let row = rowAtOffset(offsets, Math.max(0, viewTop));
      // A row cut off at the top gives way to the next, if that one is shown.
      if (
        offsets[row] < viewTop &&
        row < lastRow &&
        offsets[row + 1] < viewBottom
      ) {
        row += 1;
      }
      newIdx = verticalNeighborIndex(
        packedLayout,
        JUSTIFIED_ROW_GAP,
        cursorIdx.value,
        row - rowOfIndex(packedLayout.rowStarts, cursorIdx.value),
      );
      const lastShown = Math.max(row, rowAtOffset(offsets, viewBottom - 1));
      first = packedLayout.rowStarts[row];
      last = packedLayout.rowStarts[lastShown + 1] - 1;
    } else {
      const cols = Math.max(1, gridStore.columns || 1);
      const height = rowHeight.value;
      const lastRow = Math.ceil(total / cols) - 1;
      let row = height > 0 ? Math.floor(viewTop / height) : 0;
      if (
        row * height < viewTop &&
        row < lastRow &&
        (row + 1) * height < viewBottom
      ) {
        row += 1;
      }
      newIdx = Math.min(total - 1, row * cols + (cursorIdx.value % cols));
      const lastShown =
        height > 0
          ? Math.max(row, Math.min(lastRow, Math.ceil(viewBottom / height) - 1))
          : row;
      first = row * cols;
      last = Math.min(total - 1, (lastShown + 1) * cols - 1);
    }
    return (
      skipGhosts(newIdx, direction, first, last) ??
      skipGhosts(newIdx, -direction, first, last) ??
      skipGhosts(newIdx, direction) ??
      skipGhosts(newIdx, -direction)
    );
  }

  /**
   * Whether a jump key is the grid's to move the cursor with: nothing is
   * open over the grid, and focus is on a tile or on no control at all. With
   * focus on a control elsewhere the grid only scrolls, and focus stays put.
   */
  function gridOwnsJumpKey(event) {
    if (lightboxOpen.value || reviewOverlayOpen?.value) return false;
    if (toolbarSelectionMenuOpen?.value || modalDialogOpen()) return false;
    if (contextMenuOpen?.value) return false;
    const target = event?.target;
    if (!(target instanceof Node)) return false;
    if (target === document.body || target === document.documentElement) {
      return true;
    }
    return scrollWrapper.value?.contains(target) === true;
  }

  /**
   * Make cover / Move earlier / Move later on the cursor's picture, when it is
   * in an open stack. The cursor follows the picture to its new place.
   *
   * @returns {boolean} whether the key was used for that. On a picture of an
   *   open stack it always is, even when the step is a no-op (the cover moved
   *   earlier): falling through would scroll or move the cursor instead.
   */
  function moveCursorStackMember(where) {
    if (isReadOnly.value || cursorIdx.value === null) return false;
    if (lightboxOpen.value || reviewOverlayOpen?.value) return false;
    const img = allGridImages.value[cursorIdx.value];
    if (img?.id == null || !getOpenStackPlace(img)) return false;
    if (!moveStackMember(img.id, where)) return true;
    const newIdx = allGridImages.value.findIndex(
      (item) => getPictureId(item?.id) === getPictureId(img.id),
    );
    if (newIdx >= 0) {
      cursorIdx.value = newIdx;
      scrollCursorIntoView(newIdx);
      focusCursor(newIdx);
    }
    return true;
  }

  function onGlobalKeyPress(key, event) {
    // Ctrl+Home on a picture of an open stack makes it the cover; anywhere
    // else Home keeps scrolling to the top.
    if (
      key === "Home" &&
      (event?.ctrlKey || event?.metaKey) &&
      !event?.shiftKey &&
      !event?.altKey &&
      moveCursorStackMember("cover")
    ) {
      return;
    }
    // Read before the scroll: a cursor already off screen pages from the view.
    const paging = key === "PageUp" || key === "PageDown";
    const cursorWasInView = paging && cursorRowInView();
    if (scrollWrapper.value) {
      let newScrollTop = scrollWrapper.value.scrollTop;
      const total = allGridImages.value.length;
      const cols = Math.max(1, gridStore.columns || 1);
      const totalRows = Math.ceil(total / cols);
      // Justified rows don't follow cols × rowHeight; use the packed model's
      // exact pixel height so End/PageDown reach the true bottom.
      const packedLayout = activeJustifiedLayout();
      // The scroller holds more than the rows (its own padding), so the rows
      // alone stop End short and leave the last row cut off at the bottom.
      const totalHeight = Math.max(
        packedLayout ? packedLayout.totalHeight : totalRows * rowHeight.value,
        scrollWrapper.value.scrollHeight || 0,
      );
      const maxScroll = Math.max(
        0,
        totalHeight - scrollWrapper.value.clientHeight,
      );
      if (key === "Home") {
        newScrollTop = 0;
      } else if (key === "End") {
        newScrollTop = maxScroll;
      } else if (key === "PageUp") {
        newScrollTop = Math.max(
          0,
          newScrollTop - scrollWrapper.value.clientHeight,
        );
      } else if (key === "PageDown") {
        newScrollTop = Math.min(
          maxScroll,
          newScrollTop + scrollWrapper.value.clientHeight,
        );
      }
      // Only update if changed
      if (scrollWrapper.value.scrollTop !== newScrollTop) {
        scrollWrapper.value.scrollTop = newScrollTop;
      }
    }
    // PageUp/PageDown take the cursor along by the same page, so it stays on
    // screen. A cursor that was off screen lands on the page now shown
    // instead. The plain keys leave the selection as it is; with Shift they
    // extend it from the anchor to the cursor. This runs after the scroll,
    // so it does not matter which window listener gets the key first.
    // Home/End take it to the first or last picture; with Shift they only
    // scroll.
    if (
      (paging || !event?.shiftKey) &&
      cursorIdx.value !== null &&
      !event?.ctrlKey &&
      !event?.metaKey &&
      !event?.altKey &&
      gridOwnsJumpKey(event)
    ) {
      const direction = key === "PageDown" ? 1 : -1;
      const last = allGridImages.value.length - 1;
      let landed;
      if (key === "Home") landed = skipGhosts(0, 1);
      else if (key === "End") landed = skipGhosts(last, -1);
      else if (cursorWasInView) landed = pageTargetIndex(direction);
      else landed = viewTargetIndex(direction);
      if (landed !== null) {
        cursorIdx.value = landed;
        if (event?.shiftKey) selectRangeTo(landed);
        scrollCursorIntoView(landed);
        focusCursor(landed);
      }
    }
  }

  /**
   * Whether a modal dialog is open over the grid: Vuetify renders a scrim for
   * every dialog, and none for menus and tooltips. The global undo key uses
   * the same test.
   */
  function modalDialogOpen() {
    return (
      typeof document !== "undefined" &&
      document.querySelector(".v-overlay--active .v-overlay__scrim") != null
    );
  }

  /**
   * Whether an arrow key belongs to a menu rather than to the grid cursor.
   *
   * Inside a menu the arrows move between its rows (`onMenuKeydown`, and a
   * submenu's Left and Right). On a menu's trigger, Up and Down open the menu
   * or step into it: `VMenu`'s activator does that, and it marks every
   * activator `aria-haspopup="menu"`. The grid listens on the window, so it
   * would also take the key and pull focus onto a tile while the menu stays
   * open. Testing the attribute covers every trigger, open or closed.
   */
  function menuOwnsArrow(event) {
    const target = event.target;
    if (!(target instanceof Element)) return false;
    if (MENU_ARROWS.includes(event.key) && target.closest(MENU_SELECTOR)) {
      return true;
    }
    return (
      (event.key === "ArrowDown" || event.key === "ArrowUp") &&
      target.closest(MENU_TRIGGER_SELECTOR) != null
    );
  }

  // Clear selection on ESC key
  function handleKeyDown(event) {
    const isEditableElement = (element) => {
      if (!(element instanceof HTMLElement)) return false;
      if (element.isContentEditable) return true;
      const tagName = element.tagName;
      if (
        tagName === "INPUT" ||
        tagName === "TEXTAREA" ||
        tagName === "SELECT"
      ) {
        return true;
      }
      if (element.getAttribute("role") === "textbox") return true;
      return false;
    };

    const target = event.target;
    if (isEditableElement(target)) {
      return;
    }
    if (
      typeof document !== "undefined" &&
      isEditableElement(document.activeElement)
    ) {
      return;
    }
    if (lightboxOpen.value) return; // Ignore if the lightbox is open
    // The Review Sessions overlay is a modal review surface with its own
    // keyboard handler; it stays mounted over the grid and only consumes the
    // keys it handles, so grid shortcuts (Delete/Backspace, scoring digits,
    // Ctrl+A, arrows, Enter, T) must not fire on the grid behind it.
    if (reviewOverlayOpen?.value) return;
    if (toolbarSelectionMenuOpen?.value) return; // Ignore when selection menu is open
    if (menuOwnsArrow(event)) return;
    // A key pressed while a dialog is open, or inside an open menu, is that
    // overlay's: the grid listens on the window, and a menu has no scrim.
    if (modalDialogOpen()) return;
    if (target?.closest?.(".v-overlay__content")) return;
    // Enter and Space press a focused toolbar button or sidebar row. A tile is
    // a `row`, not a control, so they stay the grid's with focus on a tile or
    // on the page. Delete yields only to a widget that already took it.
    if (focusedControlOwnsKey(event)) return;
    if (event.key === "Escape") {
      if (overlayOwnsEscape()) return;
      const target = escapeTarget();
      if (target === "selection") {
        // First ESC clears selection only
        selectedImageIds.value = [];
        lastSelectedImageId.value = null;
        cursorIdx.value = null;
        clearFaceSelection();
      } else if (target === "multi") {
        // No images selected - ESC closes the union/intersect/overlap bar
        emit("clear-multi-selection");
      } else if (target === "search") {
        clearSearchQuery();
      } else if (target === "filters") {
        clearFilters();
      } else {
        selectedImageIds.value = [];
        lastSelectedImageId.value = null;
        cursorIdx.value = null;
        clearFaceSelection();
      }
    } else if (
      (event.key === "ArrowLeft" || event.key === "ArrowRight") &&
      (event.ctrlKey || event.metaKey) &&
      !event.shiftKey &&
      !event.altKey &&
      moveCursorStackMember(event.key === "ArrowLeft" ? "earlier" : "later")
    ) {
      // Ctrl+←/→ on a picture of an open stack moves it within the stack;
      // anywhere else it falls through to moving the cursor alone, below.
      event.preventDefault();
    } else if (
      ["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)
    ) {
      event.preventDefault();
      const total = allGridImages.value.length;
      if (total === 0) return;
      const cols = Math.max(1, gridStore.columns || 1);
      let newIdx = cursorIdx.value;
      // Which way the scan runs when the landing cell turns out to be a ghost.
      const travel =
        event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : 1;
      if (newIdx === null) {
        if (selectedImageIds.value.length > 0) {
          const firstSel = allGridImages.value.findIndex(
            (img) => img && selectedImageIds.value.includes(img.id),
          );
          newIdx = firstSel >= 0 ? firstSel : 0;
        } else {
          newIdx = 0;
        }
      } else {
        const packedLayout = activeJustifiedLayout();
        if (event.key === "ArrowLeft") newIdx = Math.max(0, newIdx - 1);
        else if (event.key === "ArrowRight")
          newIdx = Math.min(total - 1, newIdx + 1);
        else if (packedLayout && event.key === "ArrowUp")
          // Justified rows hold varying item counts: move to the item in the
          // previous visual row whose center is nearest the current center.
          newIdx = verticalNeighborIndex(
            packedLayout,
            JUSTIFIED_ROW_GAP,
            newIdx,
            -1,
          );
        else if (packedLayout && event.key === "ArrowDown")
          newIdx = verticalNeighborIndex(
            packedLayout,
            JUSTIFIED_ROW_GAP,
            newIdx,
            1,
          );
        else if (event.key === "ArrowUp") newIdx = Math.max(0, newIdx - cols);
        else if (event.key === "ArrowDown")
          newIdx = Math.min(total - 1, newIdx + cols);
      }
      // Land on the first cell that is actually operable. When the whole run
      // ahead is ghosted, stay put rather than parking on an inert cell.
      const landed = skipGhosts(newIdx, travel);
      if (landed === null) return;
      newIdx = landed;
      cursorIdx.value = newIdx;
      const cursorImg = allGridImages.value[newIdx];
      if (cursorImg && cursorImg.id) {
        if (event.shiftKey) {
          selectRangeTo(newIdx);
        } else if (!event.ctrlKey && !event.metaKey) {
          // Plain arrow: move cursor and select only this image
          selectedImageIds.value = [cursorImg.id];
          lastSelectedImageId.value = cursorImg.id;
        }
        // Ctrl+Arrow: move cursor without changing selection
      }
      scrollCursorIntoView(newIdx);
      focusCursor(newIdx);
    } else if (event.key === " ") {
      // Space: toggle selection at cursor
      if (cursorIdx.value !== null) {
        event.preventDefault();
        // Defensive: the cursor never moves onto a ghost, but it can be sitting
        // on a tile at the moment that tile becomes one.
        if (isGhosted(cursorIdx.value)) return;
        const cursorImg = allGridImages.value[cursorIdx.value];
        if (cursorImg && cursorImg.id) {
          const newSelection = [...selectedImageIds.value];
          if (newSelection.includes(cursorImg.id)) {
            selectedImageIds.value = newSelection.filter(
              (id) => id !== cursorImg.id,
            );
          } else {
            newSelection.push(cursorImg.id);
            selectedImageIds.value = newSelection;
            lastSelectedImageId.value = cursorImg.id;
          }
        }
      }
    } else if (event.key === "Enter") {
      // Enter: open lightbox for cursor image
      if (cursorIdx.value !== null) {
        event.preventDefault();
        if (isGhosted(cursorIdx.value)) return;
        const cursorImg = allGridImages.value[cursorIdx.value];
        if (cursorImg && cursorImg.id) {
          openLightbox(cursorImg);
        }
      }
    } else if (event.key === "g" || event.key === "G") {
      // Focus the first visible image in the grid
      event.preventDefault();
      const idx = skipGhosts(visibleStart.value, 1);
      if (idx === null) return;
      const img = allGridImages.value[idx];
      if (img && img.id) {
        cursorIdx.value = idx;
        selectedImageIds.value = [img.id];
        lastSelectedImageId.value = img.id;
        scrollCursorIntoView(idx);
        focusCursor(idx);
      }
    } else if (event.key === "Delete" || event.key === "Backspace") {
      if (selectedImageIds.value.length > 0 && !isReadOnly.value) {
        deleteSelected();
      }
    } else if ((event.ctrlKey || event.metaKey) && event.key === "a") {
      event.preventDefault();
      // Select all images with valid IDs from allGridImages (not just visible).
      // Ghosts are excluded: "select all" has to mean "all a bulk action can
      // act on", and these are already in the Scrapheap.
      const allIds = withoutGhosts(
        allGridImages.value
          .map((img, index) => ({ id: img?.id, index }))
          .filter((entry) => Boolean(entry.id)),
      );
      selectedImageIds.value = Array.from(allIds);
      lastSelectedImageId.value = null;
    } else if (
      (event.key === "t" || event.key === "T") &&
      selectedImageIds.value.length > 0 &&
      !isReadOnly.value
    ) {
      event.preventDefault();
      selectionBarRef.value?.openTagInput();
    } else if (
      String(event.key).toLowerCase() === FAVOURITE_KEY &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey &&
      !lightboxOpen.value &&
      !isReadOnly.value &&
      !isScrapheap()
    ) {
      // H favourites the selection, else the hovered picture, else the
      // cursor's, as the digits score them.
      const ids = selectedImageIds.value.length
        ? selectedImageIds.value.slice()
        : [
            allGridImages.value[hoveredImageIdx.value ?? cursorIdx.value]?.id,
          ].filter(Boolean);
      if (!ids.length) return;
      event.preventDefault();
      toggleFavourite(ids);
    } else if (
      (event.ctrlKey || event.metaKey) &&
      String(event.key).toLowerCase() === "c" &&
      !event.shiftKey &&
      !event.altKey &&
      !event.repeat &&
      selectedImageIds.value.length > 0 &&
      canCopyFiles() &&
      !hasNativeCopyContext(event.target)
    ) {
      // Ctrl/Cmd+C copies the selection as files (share copies) for pasting
      // into a file manager, mail or chat. Desktop app only; selected tag chips
      // take the key first (RailTags, capture phase).
      event.preventDefault();
      const ids = selectedImageIds.value
        .map(Number)
        .filter((id) => Number.isFinite(id) && id > 0);
      if (ids.length) copyPicturesAsFiles(ids);
    } else if (
      (event.code === "KeyV" || event.key === "v" || event.key === "V") &&
      event.ctrlKey &&
      !event.metaKey &&
      !event.shiftKey &&
      !event.altKey &&
      selectedImageIds.value.length > 0 &&
      !isReadOnly.value &&
      !event.repeat
    ) {
      // Ctrl+V pastes the copied tags onto the selection.
      event.preventDefault();
      pasteOnSelection(selectedImageIds.value.slice());
    } else if (
      (hoveredImageIdx.value !== null || selectedImageIds.value.length > 0) &&
      !lightboxOpen.value &&
      !isReadOnly.value &&
      !isScrapheap() &&
      starRating(event) !== null
    ) {
      // A bare 0-5 sets the star rating: the selection, else the hovered picture.
      // Not in the Scrapheap, as H: the server rates no deleted picture.
      const score = starRating(event);
      if (selectedImageIds.value.length > 0) {
        const ids = selectedImageIds.value.slice();
        applyScoresForSelection(ids, score);
        event.preventDefault();
        return;
      }
      const idx = hoveredImageIdx.value;
      const img = allGridImages.value[idx];
      if (img && img.id) {
        setScore(img, score);
        event.preventDefault();
      }
    }
  }

  return { onGlobalKeyPress, handleKeyDown, escapeClearsFilters };
}
