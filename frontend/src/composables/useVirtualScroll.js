import { ref, computed, watch, nextTick, onScopeDispose } from "vue";
import {
  packJustifiedRows,
  rowAtOffset,
  rowOfIndex,
  JUSTIFIED_ROW_GAP,
} from "./useJustifiedLayout";
import { rowHeightForSizeLevel } from "../utils/thumbnailSizes";
import { useGridStore } from "../stores/useGridStore";

// Constants shared with ImageGrid.vue. Cut 25% alongside the ladder in
// thumbnailSizes.js (owner call, 2026-09-03).
const MIN_THUMBNAIL_SIZE = 96;
const MAX_THUMBNAIL_SIZE = 288;
const THUMBNAIL_INFO_ROW_HEIGHT = 24;
const VIEW_WINDOW = 100;
// How long the square grid's range follows the top picture after a geometry
// change, so the browser's scroll anchoring has moved scrollTop first. Restarts
// with each resize of a drag.
const ANCHOR_HOLD_MS = 150;

/** Whether an animation draws the card away from where it is laid out. */
function isTravelling(card) {
  const animations = card.getAnimations?.() ?? [];
  return animations.some((animation) =>
    animation.effect?.getKeyframes().some((frame) => "transform" in frame),
  );
}

/**
 * Manages viewport geometry, row height, and scroll position for the virtual
 * scrolling image grid.
 *
 * Two layout modes, selected by `gridStore.thumbnailMode`:
 * - `'square'` (default): the original uniform grid - `cols` items per row,
 *   every row `rowHeight` px tall, `index → row` is `floor(index / cols)`.
 * - `'justified'`: Google-Photos-style rows packed by `useJustifiedLayout`.
 *   Row heights are near-uniform but items-per-row varies, so all
 *   index↔row↔pixel arithmetic goes through the packed layout
 *   (`rowStarts` / `rowOffsets`) instead of column arithmetic. In both modes
 *   `visibleStart`/`visibleEnd` are ITEM indices - the contract the parent's
 *   thumbnail fetching relies on.
 *
 * @param {import('vue').Ref} scrollWrapper - Ref to the scrollable container element.
 * @param {import('vue').Ref} gridContainer - Ref to the inner grid element.
 * @param {object} props - Reactive props: columns, thumbnailSize, compactMode,
 *   thumbnailMode.
 * @param {import('vue').ComputedRef<number>} allGridImagesLength - Total count of grid images.
 * @param {object} [callbacks]
 * @param {Function} [callbacks.onVisibleRangeChange] - Called when the visible
 *   row range changes (triggers thumbnail fetch in the parent).
 * @param {Function} [callbacks.afterRowHeightUpdate] - Called after rowHeight is
 *   recalculated (refreshes thumbnail info text in the parent).
 * @param {Function} [callbacks.getAspectRatios] - Returns the aspect-ratio
 *   array (one entry per grid image, in grid order) used to pack justified
 *   rows. Required for `thumbnailMode === 'justified'`; unused otherwise.
 */
export function useVirtualScroll(
  scrollWrapper,
  gridContainer,
  props,
  allGridImagesLength,
  { onVisibleRangeChange, afterRowHeightUpdate, getAspectRatios } = {},
) {
  const gridStore = useGridStore();
  // ── Render buffer ──────────────────────────────────────────────────────────
  // During the initial render the buffer is 0 so the first paint is fast;
  // once the grid has rendered once the buffer expands to a full view-window
  // worth of items on each side.
  const divisibleViewWindow = computed(() => {
    const cols = gridStore.columns;
    return Math.ceil(VIEW_WINDOW / cols) * cols;
  });

  const initialRender = ref(true);

  const renderBuffer = computed(() =>
    initialRender.value ? 0 : divisibleViewWindow.value,
  );

  // ── Visible row tracking ───────────────────────────────────────────────────
  const visibleStart = ref(0);
  const visibleEnd = ref(0);

  // ── Justified layout ──────────────────────────────────────────────────────
  const isJustifiedMode = computed(
    () =>
      gridStore.thumbnailMode === "justified" &&
      typeof getAspectRatios === "function",
  );

  // Measured width of the grid container, updated by updateRowHeightFromGrid
  // (mount + ResizeObserver). Floored to a whole px so packed rows can never
  // exceed the real (possibly fractional) box and wrap unexpectedly.
  const justifiedContainerWidth = ref(0);

  // The packed row model. Pure arithmetic over the aspect-ratio list - no DOM
  // reads - and deterministic, so recomputing on resize/fetch cannot thrash
  // thumbnails. Null while unmeasured/empty (the parent falls back to the
  // uniform path until the first measure lands).
  const justifiedLayout = computed(() => {
    if (!isJustifiedMode.value) return null;
    const containerWidth = justifiedContainerWidth.value;
    if (!(containerWidth > 0)) return null;
    const aspectRatios = getAspectRatios();
    if (!Array.isArray(aspectRatios) || aspectRatios.length === 0) return null;
    // Target row height comes from the shared size level so the size slider
    // resizes justified rows exactly as it resizes square columns. The min/max
    // bounds flex around the target so leftover rows can still stretch/shrink
    // to fill the container width without jumping to a fixed global size.
    const targetRowHeight = rowHeightForSizeLevel(gridStore.sizeLevel);
    return packJustifiedRows({
      aspectRatios,
      containerWidth,
      targetRowHeight,
      gap: JUSTIFIED_ROW_GAP,
      rowExtraHeight: gridStore.compactMode ? 0 : THUMBNAIL_INFO_ROW_HEIGHT,
      minRowHeight: Math.round(targetRowHeight * 0.7),
      maxRowHeight: Math.round(targetRowHeight * 1.4),
    });
  });

  function hasJustifiedLayout() {
    return (
      isJustifiedMode.value &&
      justifiedLayout.value !== null &&
      justifiedLayout.value.rowHeights.length > 0
    );
  }

  // ── Row height ────────────────────────────────────────────────────────────
  const rowHeight = ref(
    Math.round(
      Math.min(
        MAX_THUMBNAIL_SIZE,
        Math.max(
          MIN_THUMBNAIL_SIZE,
          gridStore.thumbnailSize || MIN_THUMBNAIL_SIZE,
        ),
      ) + (gridStore.compactMode ? 0 : THUMBNAIL_INFO_ROW_HEIGHT),
    ),
  );

  function getGridColumnWidth() {
    const cols = Math.max(1, gridStore.columns || 1);
    const gridWidth =
      gridContainer.value?.clientWidth ?? scrollWrapper.value?.clientWidth ?? 0;
    if (!gridWidth) {
      return Math.min(
        MAX_THUMBNAIL_SIZE,
        Math.max(
          MIN_THUMBNAIL_SIZE,
          gridStore.thumbnailSize || MIN_THUMBNAIL_SIZE,
        ),
      );
    }
    const availableWidth = Math.max(0, gridWidth - 4);
    const rawWidth = availableWidth / cols;
    return Math.min(
      MAX_THUMBNAIL_SIZE,
      Math.max(1, rawWidth || MIN_THUMBNAIL_SIZE),
    );
  }

  // Square mode: the row pitch (card height plus the grid's row gap) as the
  // browser actually lays it out, read off the first two rendered rows. 0 when
  // fewer than two rows are rendered.
  //
  // ANTI-JITTER: rowHeight sizes the top spacer, so when the render window
  // moves down by one row the spacer grows by rowHeight while the browser drops
  // a row that was `pitch` tall. Any difference moves every card on screen, and
  // the browser's scroll anchoring answers by moving scrollTop the same amount.
  // With scrollTop just past a row boundary that moves the window back again,
  // and the grid shakes up and down for as long as it is left there (#3333).
  // An estimate from the column width cannot match: the pitch also holds the
  // card padding, the info row's margin and the gap, all of them CSS.
  function measureSquareRowPitch() {
    const cards = gridContainer.value?.querySelectorAll?.(".image-card");
    const cols = Math.max(1, gridStore.columns || 1);
    if (!cards || cards.length <= cols) return 0;
    // A card on its way to its place in a new sort order is not where its row
    // is, nor is the drawn copy of one that left (useSortMotion.js).
    if (isTravelling(cards[0]) || isTravelling(cards[cols])) return 0;
    const pitch =
      cards[cols].getBoundingClientRect().top -
      cards[0].getBoundingClientRect().top;
    return pitch > 0 ? pitch : 0;
  }

  // Replaces rowHeight with the measured pitch. Returns true when it changed.
  function syncRowHeightFromDom() {
    if (isJustifiedMode.value) return false;
    const pitch = measureSquareRowPitch();
    if (!(pitch > 0) || pitch === rowHeight.value) return false;
    rowHeight.value = pitch;
    return true;
  }

  // ── Square-mode anchor across a geometry change (#3688) ───────────────────
  // A new column count or row height means scrollTop no longer describes the
  // pictures on screen until the grid re-renders and the browser's scroll
  // anchoring moves it to keep the top card where it was. A range computed from
  // scrollTop in between points hundreds of rows away on a large library:
  // the top card leaves the render window, anchoring loses it, and the reader
  // lands on unloaded tiles somewhere else. Moving the window to a monitor with
  // another scale did it, as does an ordinary resize: the row height estimate
  // alone moves the top spacer by its error times every row above. So for a
  // moment the range follows the picture that was at the top, and scrollTop is
  // left to the browser. A scroll inside the hold catches up when it ends.
  //
  // The browser can clamp scrollTop before a resize reaches the grid. A
  // narrower window is laid out with the old column count first, and in a short
  // view that layout ends above the viewport's bottom, so scrollTop drops (to 0
  // at worst). Then the anchor is the top picture of the last range read from
  // scrollTop, and after the re-render the grid puts that picture's row back at
  // the top itself: the browser has no card left to keep there.
  let layoutCols = Math.max(1, gridStore.columns || 1);
  let anchorIndex = null;
  let anchorReleaseTimer = null;
  // The hold began at the browser's clamp, not at a jump the grid made.
  let anchorClamped = false;
  // { index, cols, length } of the last range computed from scrollTop.
  let topPicture = null;

  // scrollTop sits at the end of the content, above the row of the picture at
  // `index`. A view reset leaves it at 0 above content still to come.
  function clampedAbove(el, index) {
    const atEnd = el.scrollTop + el.clientHeight >= el.scrollHeight - 1;
    const rowTop = Math.floor(index / layoutCols) * rowHeight.value;
    return atEnd && el.scrollTop < rowTop;
  }

  function holdSquareAnchor() {
    const el = scrollWrapper.value;
    if (isJustifiedMode.value || !el) return;
    if (!(rowHeight.value > 0)) return;
    // A drag across monitors resizes many times: keep the first anchor, taken
    // while scrollTop still matched the geometry.
    if (anchorIndex === null) {
      // Only under the same columns and list: a new view is no clamp.
      const top =
        topPicture?.cols === layoutCols &&
        topPicture.length === allGridImagesLength.value
          ? topPicture.index
          : null;
      anchorClamped = top !== null && clampedAbove(el, top);
      const index = anchorClamped
        ? top
        : Math.floor(el.scrollTop / rowHeight.value) * layoutCols;
      // The top row: nothing to hold.
      if (!(index > 0)) return;
      anchorIndex = index;
    } else if (clampedAbove(el, anchorIndex)) {
      anchorClamped = true;
    }
    clearTimeout(anchorReleaseTimer);
    anchorReleaseTimer = setTimeout(() => {
      anchorReleaseTimer = null;
      anchorIndex = null;
      anchorClamped = false;
      recalculateVisibleRange();
    }, ANCHOR_HOLD_MS);
  }

  // A jump the grid makes itself (to the cursor, or to the top of a new view)
  // says where the reader is: scrollTop is right again, and the hold ends.
  function releaseSquareAnchor() {
    clearTimeout(anchorReleaseTimer);
    anchorReleaseTimer = null;
    anchorIndex = null;
    anchorClamped = false;
  }
  // Silent outside a component, where the unit tests build it.
  onScopeDispose(releaseSquareAnchor, true);

  // After the re-render, for a hold that began at a clamp. Any other hold
  // leaves scrollTop to the browser's anchoring.
  function restoreSquareAnchor() {
    const el = scrollWrapper.value;
    if (!anchorClamped || isJustifiedMode.value) return;
    anchorClamped = false;
    if (anchorIndex === null || !el || !(rowHeight.value > 0)) return;
    const last = Math.max(0, allGridImagesLength.value - 1);
    el.scrollTop =
      Math.floor(Math.min(anchorIndex, last) / layoutCols) * rowHeight.value;
  }

  function updateRowHeightFromGrid() {
    holdSquareAnchor();
    layoutCols = Math.max(1, gridStore.columns || 1);
    const columnWidth = getGridColumnWidth();
    const infoHeight = gridStore.compactMode ? 0 : THUMBNAIL_INFO_ROW_HEIGHT;
    // An estimate until the grid has re-rendered and can be measured below.
    rowHeight.value = Math.round(columnWidth + infoHeight);
    if (isJustifiedMode.value) {
      remeasureJustifiedWidth();
    }
    afterRowHeightUpdate?.();
    // Not measured at once: the column-count, compact-mode and layout-mode
    // watchers call this before the grid re-renders, and the cards still have
    // their old size.
    nextTick(() => {
      if (syncRowHeightFromDom()) recalculateVisibleRange();
      restoreSquareAnchor();
    });
  }

  // Re-measures the container and, when the width actually changed, re-packs
  // the row model.
  //
  // ANTI-JUMP: a repack moves every row boundary, so a naive repack would
  // leave scrollTop pointing at arbitrary different images and the viewport
  // would visibly jump on every window/sidebar resize. We therefore capture
  // the first item of the current top-visible row under the OLD layout before
  // changing the width, then restore scrollTop to that item's row offset in
  // the NEW layout - the user keeps looking at the same picture.
  function remeasureJustifiedWidth() {
    const rect = gridContainer.value?.getBoundingClientRect?.();
    // The container carries a JUSTIFIED_ROW_GAP edge gutter on each side
    // (ImageGrid's gridContainerStyle); rows pack inside it.
    const measured = Math.floor(
      (rect?.width ?? scrollWrapper.value?.clientWidth ?? 0) -
        2 * JUSTIFIED_ROW_GAP,
    );
    if (!(measured > 0) || measured === justifiedContainerWidth.value) return;

    const el = scrollWrapper.value;
    const prevLayout = hasJustifiedLayout() ? justifiedLayout.value : null;
    let anchorIdx = null;
    if (el && prevLayout && el.scrollTop > 0) {
      const topRow = rowAtOffset(prevLayout.rowOffsets, el.scrollTop);
      anchorIdx = prevLayout.rowStarts[topRow];
    }

    justifiedContainerWidth.value = measured;

    // Computeds are synchronous: reading justifiedLayout here already yields
    // the re-packed model for the new width.
    const newLayout = hasJustifiedLayout() ? justifiedLayout.value : null;
    if (el && anchorIdx !== null && newLayout) {
      const clampedIdx = Math.min(
        anchorIdx,
        newLayout.itemScaledWidths.length - 1,
      );
      const newRow = rowOfIndex(newLayout.rowStarts, Math.max(0, clampedIdx));
      el.scrollTop = newLayout.rowOffsets[newRow];
    }
    recalculateVisibleRange();
  }

  // ── Visible-range calculation (shared by scroll + immediate recalc) ───────
  // Returns ITEM indices in both modes: [start, end) is exactly the set of
  // items whose row intersects the viewport. This is the contract the parent's
  // updateVisibleThumbnails depends on - if these drifted from what is painted
  // the grid would show blank tiles.
  function computeVisibleRange() {
    const el = scrollWrapper.value;
    if (!el) return null;
    if (isJustifiedMode.value) {
      if (!hasJustifiedLayout()) return { start: 0, end: 0 };
      const layout = justifiedLayout.value;
      const firstRow = rowAtOffset(layout.rowOffsets, el.scrollTop);
      const lastRow = rowAtOffset(
        layout.rowOffsets,
        el.scrollTop + el.clientHeight - 1,
      );
      return {
        start: layout.rowStarts[firstRow],
        end: layout.rowStarts[lastRow + 1],
      };
    }
    const cardHeight = rowHeight.value;
    const scrollTop = el.scrollTop;
    const cols = gridStore.columns;
    // scrollTop 0 is a reset to the top of a view, unless the hold began at
    // the browser's clamp.
    if (anchorIndex !== null && scrollTop === 0 && !anchorClamped) {
      releaseSquareAnchor();
    }
    if (anchorIndex !== null) {
      // The list can shrink during the hold.
      const last = Math.max(0, allGridImagesLength.value - 1);
      const start = Math.floor(Math.min(anchorIndex, last) / cols) * cols;
      const rows = Math.ceil(el.clientHeight / cardHeight) + 1;
      return { start, end: start + rows * cols };
    }
    const firstVisibleRow = scrollTop / cardHeight;
    const lastVisibleRow = (scrollTop + el.clientHeight - 1) / cardHeight;
    topPicture = {
      index: Math.floor(firstVisibleRow) * cols,
      cols,
      length: allGridImagesLength.value,
    };
    return {
      start: Math.floor(firstVisibleRow) * cols,
      end: Math.ceil(lastVisibleRow) * cols,
    };
  }

  // ── Render window ─────────────────────────────────────────────────────────
  // In justified mode the buffered endpoints are snapped OUTWARD to row
  // boundaries: renderStart down to the start of its row, renderEnd up to the
  // end of its row. Two invariants follow:
  //   1. every rendered row is complete - flex-wrap line breaks can only match
  //      the packed model when no row is partially rendered, and
  //   2. [visibleStart, visibleEnd) ⊆ [renderStart, renderEnd) even when the
  //      visible range is a uniform-math estimate (as right after a fetch).
  // The parent's updateVisibleThumbnails fetches exactly [renderStart,
  // renderEnd), so the fetch window always equals what is painted
  // (anti-blank-tile).
  const renderStart = computed(() => {
    const raw = Math.max(0, visibleStart.value - renderBuffer.value);
    if (hasJustifiedLayout()) {
      const layout = justifiedLayout.value;
      const n = layout.itemScaledWidths.length;
      if (raw >= n) return raw;
      // Snap down to the start of the row containing raw.
      return layout.rowStarts[rowOfIndex(layout.rowStarts, raw)];
    }
    return raw;
  });

  const renderEnd = computed(() => {
    const raw = Math.min(
      allGridImagesLength.value,
      visibleEnd.value + renderBuffer.value,
    );
    if (hasJustifiedLayout() && raw > 0) {
      const layout = justifiedLayout.value;
      const n = layout.itemScaledWidths.length;
      if (raw >= n) return raw;
      // Snap up to the end of the row containing item raw - 1 (an exclusive
      // endpoint already on a boundary is left unchanged).
      return Math.min(
        n,
        layout.rowStarts[rowOfIndex(layout.rowStarts, raw - 1) + 1],
      );
    }
    return raw;
  });

  // ── Spacers ───────────────────────────────────────────────────────────────
  // Justified mode: exact pixel sums from rowOffsets (never rows * rowHeight).
  // The grid renders as a flex-wrap container with `gap` between lines, so a
  // rendered spacer line contributes one extra inter-line gap that the spacer
  // height must not double-count.
  const topSpacerHeight = computed(() => {
    if (isJustifiedMode.value) {
      if (!hasJustifiedLayout()) return 0;
      const layout = justifiedLayout.value;
      const start = renderStart.value;
      if (start <= 0) return 0;
      const row = rowOfIndex(
        layout.rowStarts,
        Math.min(start, layout.itemScaledWidths.length - 1),
      );
      // The flex row-gap between the spacer line and the first rendered row
      // supplies JUSTIFIED_ROW_GAP px of the offset.
      return Math.max(0, layout.rowOffsets[row] - JUSTIFIED_ROW_GAP);
    }
    const cols = gridStore.columns;
    const rowsAbove = Math.floor(renderStart.value / cols);
    // The 1px spacer stays when no row is above, so every window keeps it: a
    // row then sits at the same y whichever window renders it.
    return rowsAbove * rowHeight.value + 1;
  });

  const bottomSpacerHeight = computed(() => {
    if (isJustifiedMode.value) {
      if (!hasJustifiedLayout()) return 0;
      const layout = justifiedLayout.value;
      const n = layout.itemScaledWidths.length;
      const end = renderEnd.value;
      if (end >= n) return 0;
      if (end <= 0) return layout.totalHeight;
      const lastRow = rowOfIndex(layout.rowStarts, end - 1);
      // rowOffsets[lastRow + 1] already includes the inter-row gap that the
      // flex layout inserts between the last rendered row and the spacer.
      const nextOffset = layout.rowOffsets[lastRow + 1] ?? layout.totalHeight;
      return Math.max(0, layout.totalHeight - nextOffset);
    }
    const cols = gridStore.columns;
    const lastRenderedRow = Math.floor((renderEnd.value - 1) / cols) + 1;
    const totalRows = Math.ceil(allGridImagesLength.value / cols);
    const rowsBelow = totalRows - lastRenderedRow;
    return rowsBelow > 0 ? rowsBelow * rowHeight.value : 0;
  });

  // ── Scroll handler ────────────────────────────────────────────────────────
  function onGridScroll() {
    // A pending timer is kept, not restarted: scroll events keep coming for as
    // long as the scroll lasts, so a restarted one would not fire until it
    // stopped. The range is read when the timer fires.
    if (window._scrollDebounceTimeout) return;
    window._scrollDebounceTimeout = setTimeout(() => {
      window._scrollDebounceTimeout = null;
      // Cards appear after a fetch without a resize, so the pitch is first
      // measurable here.
      syncRowHeightFromDom();
      const range = computeVisibleRange();
      if (!range) return;
      if (
        visibleStart.value !== range.start ||
        visibleEnd.value !== range.end
      ) {
        visibleStart.value = range.start;
        visibleEnd.value = range.end;
        onVisibleRangeChange?.();
      }
    }, 50);
  }

  // ── Immediate visible-range recalculation ──────────────────────────────────
  // Used when the layout changes (column count, compact mode, justified
  // repack) without a scroll event, so onGridScroll never runs to fill the
  // newly visible slots.
  function recalculateVisibleRange() {
    const range = computeVisibleRange();
    if (!range) return;
    visibleStart.value = range.start;
    visibleEnd.value = range.end;
    onVisibleRangeChange?.();
  }

  // ── Keep the range in step with the packed model ──────────────────────────
  // justifiedLayout packs from the aspect ratios of the images that have
  // ARRIVED, so it is null until the first batch lands and then repacks on every
  // change to that list (placeholder 1:1 ratios first, real ratios as batches
  // splice in). Each repack moves every row boundary, while visibleStart/End are
  // plain refs seeded by the fetch from a UNIFORM square-grid estimate
  // (ceil(viewH / cellH) * columns) that does not describe justified geometry.
  // Nothing else recalculates them against the real model: computeVisibleRange
  // returns an empty window while the layout is null, and the only other hook,
  // remeasureJustifiedWidth, early-returns once the width stops changing and so
  // never reaches its own recalculateVisibleRange(). Without this watcher the
  // render window keeps describing a geometry that never existed, so the grid
  // paints its cards outside the viewport (commonly a zero-item window, i.e. a
  // blank grid) until the user scrolls and computeVisibleRange finally reads the
  // packed model.
  watch(justifiedLayout, (layout) => {
    if (!layout || !layout.rowHeights.length) return;
    recalculateVisibleRange();
  });

  // ── Cursor scroll-into-view ───────────────────────────────────────────────
  // Minimal by default, which is what arrow keys want. `center` is for a jump
  // (back from the lightbox, #3321): flush against an edge reads as "lost".
  // Either way a row already fully on screen is left where it is.
  function scrollCursorIntoView(idx, { center = false } = {}) {
    if (!scrollWrapper.value) return;
    releaseSquareAnchor();
    let itemTop;
    let itemBottom;
    if (hasJustifiedLayout()) {
      const layout = justifiedLayout.value;
      const clampedIdx = Math.max(
        0,
        Math.min(idx, layout.itemScaledWidths.length - 1),
      );
      const row = rowOfIndex(layout.rowStarts, clampedIdx);
      // Rows paint one edge gutter below their offset, and a selected card's
      // ring takes one gutter each side: the offset is the ring's top, and its
      // bottom is two gutters past the card's height.
      itemTop = layout.rowOffsets[row];
      itemBottom = itemTop + layout.rowHeights[row] + 2 * JUSTIFIED_ROW_GAP;
    } else {
      const cols = Math.max(1, gridStore.columns || 1);
      const row = Math.floor(idx / cols);
      itemTop = row * rowHeight.value;
      itemBottom = itemTop + rowHeight.value;
    }
    const scrollTop = scrollWrapper.value.scrollTop;
    const clientHeight = scrollWrapper.value.clientHeight;
    const offScreen =
      itemTop < scrollTop || itemBottom > scrollTop + clientHeight;
    if (center && offScreen) {
      scrollWrapper.value.scrollTop = Math.max(
        0,
        // A row taller than the viewport is shown from its top, not cut off.
        itemTop - Math.max(0, clientHeight - (itemBottom - itemTop)) / 2,
      );
    } else if (itemTop < scrollTop) {
      scrollWrapper.value.scrollTop = itemTop;
    } else if (itemBottom > scrollTop + clientHeight) {
      scrollWrapper.value.scrollTop = itemBottom - clientHeight;
    }
  }

  return {
    initialRender,
    divisibleViewWindow,
    renderBuffer,
    visibleStart,
    visibleEnd,
    rowHeight,
    renderStart,
    renderEnd,
    topSpacerHeight,
    bottomSpacerHeight,
    getGridColumnWidth,
    updateRowHeightFromGrid,
    recalculateVisibleRange,
    releaseSquareAnchor,
    onGridScroll,
    scrollCursorIntoView,
    // Justified-mode additions (null / false when thumbnailMode is 'square').
    isJustifiedMode,
    justifiedLayout,
  };
}
