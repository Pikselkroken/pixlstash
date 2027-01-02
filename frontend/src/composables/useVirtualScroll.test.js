import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { ref, reactive, computed, nextTick, watch } from "vue";
import { setActivePinia, createPinia } from "pinia";
import { useGridStore } from "../stores/useGridStore.js";
import { useVirtualScroll } from "./useVirtualScroll.js";
import { JUSTIFIED_ROW_GAP } from "./useJustifiedLayout.js";

// The composable reads the grid geometry (columns, size level, thumbnail mode
// and size, compact mode) from the grid store.
beforeEach(() => {
  setActivePinia(createPinia());
});

// Justified mode packs its rows from the aspect ratios of the images that have
// actually arrived, so `justifiedLayout` is null before the first batch and
// repacks every time the ratio list changes. `visibleStart`/`visibleEnd` are
// plain refs seeded by the fetch from a UNIFORM square-grid estimate, so once
// the real packed model exists the range has to be recomputed against it;
// otherwise the render window describes a geometry that never existed and the
// grid paints its cards outside the viewport until a scroll recomputes it.

const VIEWPORT_H = 600;
const CONTAINER_W = 1000;

function makeHarness() {
  const scrollWrapper = ref({
    scrollTop: 0,
    clientHeight: VIEWPORT_H,
    clientWidth: CONTAINER_W,
  });
  const gridContainer = ref({
    clientWidth: CONTAINER_W,
    getBoundingClientRect: () => ({ width: CONTAINER_W }),
  });
  // Grid geometry lives in the store. Size level 3 is the 6-column step, which
  // is the geometry these layout cases are written against.
  const gridStore = useGridStore();
  gridStore.sizeLevel = 3;
  gridStore.thumbnailSize = 256;
  gridStore.compactMode = false;
  gridStore.thumbnailMode = "justified";
  const props = reactive({});
  // The image list starts empty, exactly as it is when ImageGrid mounts.
  const aspectRatios = ref([]);
  const allGridImagesLength = computed(() => aspectRatios.value.length);
  const onVisibleRangeChange = vi.fn();

  const vs = useVirtualScroll(
    scrollWrapper,
    gridContainer,
    props,
    allGridImagesLength,
    {
      onVisibleRangeChange,
      getAspectRatios: () => aspectRatios.value,
    },
  );
  return { vs, aspectRatios, onVisibleRangeChange, scrollWrapper };
}

describe("useVirtualScroll justified layout", () => {
  it("recalculates the visible range when the layout packs for the first time", async () => {
    const { vs, aspectRatios, onVisibleRangeChange } = makeHarness();

    // Mount-time measure: width is known, but no images have arrived, so the
    // layout cannot pack and the range collapses to an empty window.
    vs.updateRowHeightFromGrid();
    expect(vs.visibleEnd.value).toBe(0);

    // The first batch lands: real aspect ratios, so the model packs. No scroll
    // happens, because the user has not touched the grid.
    aspectRatios.value = Array.from({ length: 120 }, () => 1.5);
    await nextTick();

    const autoEnd = vs.visibleEnd.value;

    // Ground truth: what the range is when computed against the packed model.
    onVisibleRangeChange.mockClear();
    vs.recalculateVisibleRange();
    const trueEnd = vs.visibleEnd.value;

    expect(trueEnd).toBeGreaterThan(0);
    expect(
      autoEnd,
      "visible range is stale after the justified layout packed: the grid " +
        "renders a window computed for a geometry that never existed, and only " +
        "a scroll repairs it",
    ).toBe(trueEnd);
  });

  it("recalculates the visible range when a repack moves every row boundary", async () => {
    const { vs, aspectRatios } = makeHarness();

    vs.updateRowHeightFromGrid();
    // Placeholder rows: ImageGrid seeds allGridImages with id-less entries whose
    // aspect ratio defaults to 1, so the first pack is all squares.
    aspectRatios.value = Array.from({ length: 120 }, () => 1);
    await nextTick();
    const squareEnd = vs.visibleEnd.value;
    expect(squareEnd).toBeGreaterThan(0);

    // Real ratios splice in: much wider images pack fewer rows into the same
    // viewport, so the visible item count must change with them.
    aspectRatios.value = Array.from({ length: 120 }, () => 3.2);
    await nextTick();
    const autoEnd = vs.visibleEnd.value;

    vs.recalculateVisibleRange();
    expect(autoEnd, "visible range is stale after a repack").toBe(
      vs.visibleEnd.value,
    );
    expect(autoEnd).not.toBe(squareEnd);
  });

  it("moves the visible range while a scroll is still going", async () => {
    // A wheel or trackpad scroll fires an event every frame for as long as it
    // lasts, with no quiet gap until it stops.
    const { vs, aspectRatios, onVisibleRangeChange, scrollWrapper } =
      makeHarness();
    vs.updateRowHeightFromGrid();
    aspectRatios.value = Array.from({ length: 2000 }, () => 1.5);
    await nextTick();
    const startBefore = vs.visibleStart.value;
    onVisibleRangeChange.mockClear();

    vi.useFakeTimers();
    try {
      for (let frame = 1; frame <= 20; frame++) {
        scrollWrapper.value.scrollTop = frame * 100;
        vs.onGridScroll();
        vi.advanceTimersByTime(16);
      }
      expect(onVisibleRangeChange).toHaveBeenCalled();
      expect(vs.visibleStart.value).toBeGreaterThan(startBefore);

      // Once it stops, the range is the one for where it stopped.
      vi.advanceTimersByTime(100);
      const settled = [vs.visibleStart.value, vs.visibleEnd.value];
      vs.recalculateVisibleRange();
      expect(settled).toEqual([vs.visibleStart.value, vs.visibleEnd.value]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("packs full rows inside the edge gutter on both sides", async () => {
    const { vs, aspectRatios } = makeHarness();
    vs.updateRowHeightFromGrid();
    aspectRatios.value = Array.from({ length: 40 }, () => 1.5);
    await nextTick();

    const layout = vs.justifiedLayout.value;
    let width = JUSTIFIED_ROW_GAP * (layout.rowStarts[1] - 1);
    for (let i = 0; i < layout.rowStarts[1]; i++) {
      width += layout.itemScaledWidths[i];
    }
    // The container's padding is one gap each side, which is where the
    // outermost tiles' selection ring is drawn; a row packed to the full box
    // would wrap its last card.
    expect(width).toBe(CONTAINER_W - 2 * JUSTIFIED_ROW_GAP);
  });

  it("scrolls a cursor row below the fold fully into view, ring included", async () => {
    const { vs, aspectRatios, scrollWrapper } = makeHarness();
    vs.updateRowHeightFromGrid();
    aspectRatios.value = Array.from({ length: 120 }, () => 1.5);
    await nextTick();

    const layout = vs.justifiedLayout.value;
    const row = 5;
    vs.scrollCursorIntoView(layout.rowStarts[row]);
    // The row paints one edge gutter below its offset and its ring reaches one
    // more past the card, so both must end inside the viewport.
    const ringBottom =
      layout.rowOffsets[row] + layout.rowHeights[row] + 2 * JUSTIFIED_ROW_GAP;
    expect(scrollWrapper.value.scrollTop + VIEWPORT_H).toBe(ringBottom);
  });

  // #3321: back from the lightbox the picture is centred, not left flush
  // against an edge where it reads as "somewhere off screen".
  it("centres the cursor row when asked to", async () => {
    const { vs, aspectRatios, scrollWrapper } = makeHarness();
    vs.updateRowHeightFromGrid();
    aspectRatios.value = Array.from({ length: 120 }, () => 1.5);
    await nextTick();

    const layout = vs.justifiedLayout.value;
    const row = 8;
    vs.scrollCursorIntoView(layout.rowStarts[row], { center: true });
    const top = layout.rowOffsets[row];
    const bottom = top + layout.rowHeights[row] + 2 * JUSTIFIED_ROW_GAP;
    const above = top - scrollWrapper.value.scrollTop;
    const below = scrollWrapper.value.scrollTop + VIEWPORT_H - bottom;
    expect(above).toBeGreaterThan(0);
    expect(above).toBeCloseTo(below, 6);
  });

  it("does not scroll above the top to centre the first row", async () => {
    const { vs, aspectRatios, scrollWrapper } = makeHarness();
    vs.updateRowHeightFromGrid();
    aspectRatios.value = Array.from({ length: 120 }, () => 1.5);
    await nextTick();

    vs.scrollCursorIntoView(0, { center: true });
    expect(scrollWrapper.value.scrollTop).toBe(0);
  });
});

// The grid geometry now comes from the store rather than from props, and the
// arithmetic that turns it into a render window is silent when it goes wrong:
// an undefined column count makes every bound NaN, `renderEnd` collapses, and
// the grid paints nothing at all. That is not a hypothetical - it is what the
// Phase 3 store-direct migration did to ImageGrid, with the whole unit suite
// still green, because nothing here asserted that a non-empty list produces a
// non-empty window.
describe("useVirtualScroll render window (square mode)", () => {
  function squareHarness(itemCount) {
    const gridStore = useGridStore();
    gridStore.sizeLevel = 3; // the 6-column step
    gridStore.thumbnailMode = "square";
    gridStore.thumbnailSize = 256;
    gridStore.compactMode = false;

    const scrollWrapper = ref({
      scrollTop: 0,
      clientHeight: VIEWPORT_H,
      clientWidth: CONTAINER_W,
    });
    const gridContainer = ref({
      clientWidth: CONTAINER_W,
      getBoundingClientRect: () => ({ width: CONTAINER_W }),
    });
    const length = computed(() => itemCount);
    const vs = useVirtualScroll(
      scrollWrapper,
      gridContainer,
      reactive({}),
      length,
      {
        onVisibleRangeChange: vi.fn(),
        afterRowHeightUpdate: vi.fn(),
        getAspectRatios: () => [],
      },
    );
    return Object.assign(vs, { scrollWrapper });
  }

  it("renders a non-empty window for a non-empty grid", () => {
    const vs = squareHarness(120);
    vs.visibleStart.value = 0;
    vs.visibleEnd.value = 24;

    expect(Number.isFinite(vs.renderStart.value)).toBe(true);
    expect(Number.isFinite(vs.renderEnd.value)).toBe(true);
    expect(vs.renderEnd.value).toBeGreaterThan(0);
    expect(vs.renderEnd.value).toBeGreaterThan(vs.renderStart.value);
  });

  it("keeps the spacers finite, so the scroll height is never NaN", () => {
    const vs = squareHarness(120);
    vs.visibleStart.value = 24;
    vs.visibleEnd.value = 48;

    expect(Number.isFinite(vs.topSpacerHeight.value)).toBe(true);
    expect(Number.isFinite(vs.bottomSpacerHeight.value)).toBe(true);
  });

  it("centres an off-screen cursor row on request, and scrolls minimally by default", () => {
    // #3321. Arrow keys keep the minimal scroll: centring on every step
    // would move the whole grid under the reader.
    const vs = squareHarness(600);
    vs.updateRowHeightFromGrid();
    const rowH = vs.rowHeight.value;
    expect(rowH).toBeGreaterThan(0);
    const cols = useGridStore().columns;
    const idx = 30 * cols;
    const top = 30 * rowH;

    vs.scrollCursorIntoView(idx);
    expect(vs.scrollWrapper.value.scrollTop).toBe(top + rowH - VIEWPORT_H);

    // Already fully on screen after the minimal scroll: left alone.
    vs.scrollCursorIntoView(idx, { center: true });
    expect(vs.scrollWrapper.value.scrollTop).toBe(top + rowH - VIEWPORT_H);

    vs.scrollWrapper.value.scrollTop = 0;
    vs.scrollCursorIntoView(idx, { center: true });
    expect(vs.scrollWrapper.value.scrollTop).toBe(
      top - (VIEWPORT_H - rowH) / 2,
    );
  });

  it("shows a row taller than the viewport from its top when centring", () => {
    const vs = squareHarness(600);
    vs.updateRowHeightFromGrid();
    const rowH = vs.rowHeight.value;
    vs.scrollWrapper.value.clientHeight = Math.floor(rowH / 2);
    const idx = 30 * useGridStore().columns;

    vs.scrollCursorIntoView(idx, { center: true });
    expect(vs.scrollWrapper.value.scrollTop).toBe(30 * rowH);
  });

  it("still yields an empty window for an empty grid", () => {
    const vs = squareHarness(0);
    vs.visibleStart.value = 0;
    vs.visibleEnd.value = 0;

    expect(vs.renderEnd.value).toBe(0);
  });
});

// #3333: with a row only just showing at the top, the square grid shook up and
// down for as long as it was left there. The top spacer must change by exactly
// the height of the rows a window shift removes, or every card on screen moves
// when the window moves, and the browser's scroll anchoring answers by moving
// scrollTop back across the row boundary, which moves the window back.
describe("useVirtualScroll square row pitch", () => {
  // A row of 1000px / 6 columns: card, padding, info row and gap together.
  // Fractional on purpose, as the real pitch usually is.
  const REAL_PITCH = 197.328125;

  function measuredHarness() {
    const gridStore = useGridStore();
    gridStore.sizeLevel = 3; // the 6-column step
    gridStore.thumbnailMode = "square";
    gridStore.thumbnailSize = 256;
    gridStore.compactMode = false;
    const cols = gridStore.columns;
    // Rendered cards, laid out REAL_PITCH px apart row to row.
    const cards = Array.from({ length: cols * 4 }, (_, i) => ({
      getBoundingClientRect: () => ({ top: Math.floor(i / cols) * REAL_PITCH }),
    }));
    const scrollWrapper = ref({
      scrollTop: 0,
      clientHeight: VIEWPORT_H,
      clientWidth: CONTAINER_W,
    });
    const gridContainer = ref({
      clientWidth: CONTAINER_W,
      getBoundingClientRect: () => ({ width: CONTAINER_W }),
      querySelectorAll: (selector) => (selector === ".image-card" ? cards : []),
    });
    const vs = useVirtualScroll(
      scrollWrapper,
      gridContainer,
      reactive({}),
      computed(() => 600),
      { onVisibleRangeChange: vi.fn(), afterRowHeightUpdate: vi.fn() },
    );
    return { vs, cols, cards };
  }

  it("does not take the row height from a card on its way to a new place", async () => {
    const { vs, cols, cards } = measuredHarness();
    vs.updateRowHeightFromGrid();
    const estimate = vs.rowHeight.value;
    cards[cols].getAnimations = () => [
      { effect: { getKeyframes: () => [{ transform: "none" }] } },
    ];
    await nextTick();

    expect(estimate).not.toBe(REAL_PITCH);
    expect(vs.rowHeight.value).toBe(estimate);
  });

  it("takes the row height from the rendered grid, not from an estimate", async () => {
    const { vs } = measuredHarness();
    vs.updateRowHeightFromGrid();
    await nextTick();

    expect(vs.rowHeight.value).toBe(REAL_PITCH);
  });

  it("moves the top spacer by exactly the rows a window shift removes", async () => {
    const { vs, cols } = measuredHarness();
    vs.updateRowHeightFromGrid();
    await nextTick();

    // initialRender keeps the buffer at 0, so renderStart is visibleStart.
    vs.visibleStart.value = 0;
    vs.visibleEnd.value = cols * 4;
    const spacerAtTop = vs.topSpacerHeight.value;
    // The spacer is a grid item with a gap after it. Dropped at the top, it
    // takes that gap with it, and every row moves on the first window shift.
    expect(spacerAtTop).toBeGreaterThan(0);

    for (const rowsAbove of [1, 2, 37]) {
      vs.visibleStart.value = rowsAbove * cols;
      vs.visibleEnd.value = (rowsAbove + 4) * cols;
      expect(
        vs.topSpacerHeight.value - spacerAtTop,
        `spacer for ${rowsAbove} rows above`,
      ).toBe(rowsAbove * REAL_PITCH);
    }
  });
});

// #3688: on a large library, moving the window to a monitor with another scale
// (or any resize) put the reader thousands of pictures away. The range was
// recomputed from a scrollTop that still described the old geometry, so the top
// card left the render window and the browser's scroll anchoring lost it.
describe("useVirtualScroll square resize keeps the top picture", () => {
  const ITEMS = 50000;

  function resizableHarness() {
    const gridStore = useGridStore();
    gridStore.sizeLevel = 3; // the 6-column step
    gridStore.thumbnailMode = "square";
    gridStore.thumbnailSize = 256;
    gridStore.compactMode = false;
    // What the rendered grid measures: changed by a test to model a resize.
    const geometry = { pitch: 197.328125 };
    const scrollWrapper = ref({
      scrollTop: 0,
      clientHeight: VIEWPORT_H,
      clientWidth: CONTAINER_W,
    });
    const gridContainer = ref({
      clientWidth: CONTAINER_W,
      getBoundingClientRect: () => ({ width: CONTAINER_W }),
      querySelectorAll: (selector) => {
        if (selector !== ".image-card") return [];
        const cols = gridStore.columns;
        return Array.from({ length: cols * 4 }, (_, i) => ({
          getBoundingClientRect: () => ({
            top: Math.floor(i / cols) * geometry.pitch,
          }),
        }));
      },
    });
    const vs = useVirtualScroll(
      scrollWrapper,
      gridContainer,
      reactive({}),
      computed(() => ITEMS),
      { onVisibleRangeChange: vi.fn(), afterRowHeightUpdate: vi.fn() },
    );
    return { vs, gridStore, geometry, scrollWrapper };
  }

  // Scrolled to `row` with the measured pitch, and the hold of the first
  // measure already over.
  async function settleAt(vs, scrollWrapper, row) {
    vs.updateRowHeightFromGrid();
    await nextTick();
    scrollWrapper.value.scrollTop = (row + 0.25) * vs.rowHeight.value;
    vs.recalculateVisibleRange();
  }

  function expectRendered(vs, index, message) {
    expect(vs.renderStart.value, message).toBeLessThanOrEqual(index);
    expect(vs.renderEnd.value, message).toBeGreaterThan(index);
  }

  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("keeps the top picture rendered when the column count changes", async () => {
    const { vs, gridStore, geometry, scrollWrapper } = resizableHarness();
    const colsBefore = gridStore.columns;
    await settleAt(vs, scrollWrapper, 5000);
    const topPicture = vs.visibleStart.value;
    expect(topPicture).toBe(5000 * colsBefore);

    // The window narrows: fewer columns, taller rows. The columns watcher
    // re-measures and recomputes the range before the grid re-renders, while
    // scrollTop still describes the old geometry.
    gridStore.maxColumns = colsBefore - 2;
    geometry.pitch = 241.5;
    vs.updateRowHeightFromGrid();
    vs.recalculateVisibleRange();
    expectRendered(vs, topPicture, "right after the column change");
    await nextTick();
    expect(vs.rowHeight.value).toBe(241.5);
    expectRendered(vs, topPicture, "after the re-measure");
    const cols = gridStore.columns;
    expect(vs.visibleStart.value).toBe(Math.floor(topPicture / cols) * cols);

    // The browser's anchoring then moves scrollTop to keep that card in place,
    // and once the hold ends the range follows scrollTop again.
    const row = Math.floor(topPicture / cols);
    scrollWrapper.value.scrollTop = (row + 0.25) * 241.5;
    vs.onGridScroll();
    vi.advanceTimersByTime(200);
    expect(vs.visibleStart.value).toBe(row * cols);
  });

  it("keeps the top picture rendered when only the row height changes", async () => {
    const { vs, geometry, scrollWrapper } = resizableHarness();
    await settleAt(vs, scrollWrapper, 5000);
    const topPicture = vs.visibleStart.value;

    // The ResizeObserver path: an estimate first, then the measured pitch.
    // Measured from the old scrollTop, either one points far from the top
    // picture this deep into the grid.
    geometry.pitch = 205.5;
    vs.updateRowHeightFromGrid();
    await nextTick();
    expectRendered(vs, topPicture, "after the re-measure");
  });

  it("keeps the first anchor through a drag of many resizes", async () => {
    const { vs, gridStore, geometry, scrollWrapper } = resizableHarness();
    await settleAt(vs, scrollWrapper, 5000);
    const topPicture = vs.visibleStart.value;

    for (const [maxColumns, pitch] of [
      [5, 210],
      [4, 241.5],
      [5, 220],
    ]) {
      gridStore.maxColumns = maxColumns;
      geometry.pitch = pitch;
      vs.updateRowHeightFromGrid();
      await nextTick();
      // scrollTop moves mid-drag as the grid re-renders; the anchor does not.
      scrollWrapper.value.scrollTop += 3000;
      vi.advanceTimersByTime(50);
      expectRendered(vs, topPicture, `during the drag at ${maxColumns} columns`);
    }
  });

  // A jump the grid makes itself is where the reader is, hold or not.
  async function holding() {
    const h = resizableHarness();
    await settleAt(h.vs, h.scrollWrapper, 5000);
    h.topPicture = h.vs.visibleStart.value;
    h.gridStore.maxColumns = h.gridStore.columns - 2;
    h.geometry.pitch = 241.5;
    h.vs.updateRowHeightFromGrid();
    await nextTick();
    expectRendered(h.vs, h.topPicture, "the hold is on");
    return h;
  }

  it("ends the hold when the grid scrolls to the cursor", async () => {
    const { vs, gridStore } = await holding();
    const cursor = 100 * gridStore.columns;
    vs.scrollCursorIntoView(cursor, { center: true });
    vs.recalculateVisibleRange();
    expectRendered(vs, cursor, "the cursor the lightbox returned to");
  });

  it("ends the hold when a new view resets the grid to the top", async () => {
    const { vs, scrollWrapper } = await holding();
    scrollWrapper.value.scrollTop = 0;
    vs.recalculateVisibleRange();
    expect(vs.visibleStart.value).toBe(0);
  });

  it("keeps the held window inside a list that shrank", async () => {
    const h = resizableHarness();
    const length = ref(50000);
    const vs = useVirtualScroll(
      h.scrollWrapper,
      ref({
        clientWidth: CONTAINER_W,
        getBoundingClientRect: () => ({ width: CONTAINER_W }),
      }),
      reactive({}),
      computed(() => length.value),
      { onVisibleRangeChange: vi.fn(), afterRowHeightUpdate: vi.fn() },
    );
    await settleAt(vs, h.scrollWrapper, 5000);
    h.gridStore.maxColumns = h.gridStore.columns - 2;
    vs.updateRowHeightFromGrid();
    length.value = 1000;
    vs.recalculateVisibleRange();
    expect(vs.visibleStart.value).toBeLessThan(1000);
    expect(vs.renderEnd.value).toBeGreaterThan(vs.renderStart.value);
  });

  it("follows scrollTop at the very top, where there is nothing to hold", async () => {
    const { vs, gridStore, geometry, scrollWrapper } = resizableHarness();
    await settleAt(vs, scrollWrapper, 0);
    scrollWrapper.value.scrollTop = 0;
    gridStore.maxColumns = gridStore.columns - 1;
    geometry.pitch = 230;
    vs.updateRowHeightFromGrid();
    await nextTick();

    scrollWrapper.value.scrollTop = 10 * 230;
    vs.recalculateVisibleRange();
    expect(vs.visibleStart.value).toBe(10 * gridStore.columns);
  });
});

// The cards of the first fetch arrive without a resize, so a jump can come
// before anything has measured them. In a list of thousands of rows, a guess
// that is a few pixels off per row lands thousands of pixels away.
describe("useVirtualScroll measures the rows before the first jump", () => {
  const ITEMS = 50000;
  const PITCH = 197.328125;

  // A scroller as tall as the spacers of the last render make it.
  function firstJumpHarness({ pitch = PITCH } = {}) {
    const gridStore = useGridStore();
    gridStore.sizeLevel = 3; // the 6-column step
    gridStore.thumbnailMode = "square";
    gridStore.thumbnailSize = 256;
    gridStore.compactMode = false;
    const cols = gridStore.columns;
    const rows = Math.ceil(ITEMS / cols);
    const measure = vi.fn((i) => ({ top: Math.floor(i / cols) * pitch }));
    const cards = [];
    let drawnHeight = 0;
    let scrollTop = 0;
    const scrollWrapper = ref({
      clientHeight: VIEWPORT_H,
      clientWidth: CONTAINER_W,
      get scrollTop() {
        return scrollTop;
      },
      set scrollTop(top) {
        scrollTop = Math.min(Math.max(0, top), drawnHeight - VIEWPORT_H);
      },
    });
    const vs = useVirtualScroll(
      scrollWrapper,
      ref({
        clientWidth: CONTAINER_W,
        getBoundingClientRect: () => ({ width: CONTAINER_W }),
        querySelectorAll: () => cards,
      }),
      reactive({}),
      computed(() => ITEMS),
      { onVisibleRangeChange: vi.fn(), afterRowHeightUpdate: vi.fn() },
    );
    watch(vs.rowHeight, (height) => (drawnHeight = rows * height), {
      flush: "post",
      immediate: true,
    });
    const showCards = () => {
      for (let i = 0; i < cols * 4; i += 1) {
        cards.push({ getBoundingClientRect: () => measure(i) });
      }
    };
    return { vs, cols, rows, scrollWrapper, cards, showCards, measure };
  }

  async function openedGrid(options) {
    const h = firstJumpHarness(options);
    h.vs.updateRowHeightFromGrid();
    await nextTick();
    h.guess = h.vs.rowHeight.value;
    h.showCards();
    return h;
  }

  it("puts a far picture in the middle, by the height its row really has", async () => {
    const { vs, cols, scrollWrapper, guess } = await openedGrid();
    expect(guess).not.toBe(PITCH);

    vs.scrollCursorIntoView(5000 * cols, { center: true });
    vs.recalculateVisibleRange();
    await nextTick();

    expect(scrollWrapper.value.scrollTop).toBe(
      5000 * PITCH - (VIEWPORT_H - PITCH) / 2,
    );
    expect(vs.renderStart.value).toBeLessThanOrEqual(5000 * cols);
    expect(vs.renderEnd.value).toBeGreaterThan(5000 * cols);
  });

  // Until the next render the list is as tall as the guess made it.
  it("reaches the last row, which the drawn list is still too short for", async () => {
    const { vs, rows, scrollWrapper, guess } = await openedGrid();
    expect(guess).toBeLessThan(PITCH);

    vs.scrollCursorIntoView(ITEMS - 1, { center: true });
    vs.recalculateVisibleRange();
    await nextTick();
    await nextTick();

    expect(scrollWrapper.value.scrollTop).toBe(rows * PITCH - VIEWPORT_H);
    expect(vs.renderEnd.value).toBe(ITEMS);
  });

  it("measures once, and again when the rows are laid out anew", async () => {
    const { vs, cols, cards, showCards, measure } = await openedGrid();
    vs.scrollCursorIntoView(5000 * cols);
    await nextTick();
    measure.mockClear();

    vs.scrollCursorIntoView(40 * cols);
    expect(vs.measureRowsBeforeJump()).toBe(false);
    expect(measure).not.toHaveBeenCalled();

    // Another view opens: the rows are a guess again until its cards arrive.
    cards.length = 0;
    vs.updateRowHeightFromGrid();
    await nextTick();
    expect(vs.rowHeight.value).not.toBe(PITCH);
    showCards();
    expect(vs.measureRowsBeforeJump()).toBe(true);
    expect(vs.rowHeight.value).toBe(PITCH);
  });

  it("does not measure again when the guess was right", async () => {
    const guess = (await openedGrid()).guess;
    const { vs, measure } = await openedGrid({ pitch: guess });

    expect(vs.measureRowsBeforeJump()).toBe(false);
    expect(measure).toHaveBeenCalled();
    measure.mockClear();
    vs.measureRowsBeforeJump();
    expect(measure).not.toHaveBeenCalled();
  });
});
