// The order a stack offers to Make cover / Move earlier / Move later. The order
// route refuses a list that misses any member, so a stack whose members are not
// all known to be on screen must offer no order at all.

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { isReactive, ref } from "vue";
import { setActivePinia, createPinia } from "pinia";

vi.mock("../api/stacks", () => ({
  getStack: vi.fn(),
  listStackPictures: vi.fn(),
  createStack: vi.fn(),
  setStackMemberPosition: vi.fn(() => Promise.resolve({})),
  removeStackMembers: vi.fn(),
}));

import { useStackOrdering } from "./useStackOrdering.js";
import {
  createStack,
  getStack,
  listStackPictures,
  removeStackMembers,
  setStackMemberPosition,
} from "../api/stacks";
import { useSortStore } from "../stores/useSortStore";
import {
  resetShareDragForTests,
  runShareDrag,
} from "../utils/shareDrag.js";

function makeStack(
  images,
  fetched = images,
  { loadFoldsStacks = ref(true), ...extraDeps } = {},
) {
  const deps = {
    allGridImages: ref(images),
    lastFetchedGridImages: ref(fetched),
    loadedRanges: ref([]),
    visibleStart: ref(0),
    visibleEnd: ref(images.length),
    renderBuffer: ref(0),
    divisibleViewWindow: ref(4),
    stackReorderDrag: ref(null),
    stackReorderHoverId: ref(null),
    stackReorderHoverSide: ref(null),
    setStackReorderHoverId: vi.fn(),
    setStackReorderHoverSide: vi.fn(),
    selectedImageIds: ref([]),
    preserveScrollOnNextFetch: ref(false),
    loadFoldsStacks,
    ...extraDeps,
  };
  const refetch = vi.fn();
  const callbacks = new Proxy(
    {},
    {
      get: (_, name) => {
        if (name === "debouncedFetchAllGridImages") return refetch;
        if (name === "keepViewAnchored") return async (change) => change();
        return vi.fn(() => []);
      },
    },
  );
  const stack = useStackOrdering(deps, {}, vi.fn(), callbacks);
  stack.expandedStackIds.value = new Set(["7"]);
  return Object.assign(stack, {
    refetch,
    grid: deps.allGridImages,
    lastFetchedGridImages: deps.lastFetchedGridImages,
    selection: deps.selectedImageIds,
  });
}

const member = (id, position, extra = {}) => ({
  id,
  stack_id: 7,
  stack_position: position,
  ...extra,
});

beforeEach(() => {
  setActivePinia(createPinia());
});

describe("useStackOrdering: the order an open stack offers", () => {
  it("offers the order when every member is on screen", () => {
    const stack = makeStack([
      member(1, 0, { stackCount: 3 }),
      member(2, 1),
      member(3, 2),
    ]);
    expect(stack.getOpenStackPlace({ id: 2, stack_id: 7 })).toEqual({
      stackId: "7",
      position: 1,
      count: 3,
    });
  });

  it("offers none when the badge says more members exist", () => {
    const stack = makeStack([member(1, 0, { stackCount: 4 }), member(2, 1)]);
    expect(stack.getOpenStackPlace({ id: 2, stack_id: 7 })).toBeNull();
    expect(stack.moveStackMember(2, "cover")).toBe(false);
  });

  it("offers none when no row says how big the stack is", () => {
    const stack = makeStack([member(1, 0), member(2, 1)]);
    expect(stack.getOpenStackPlace({ id: 2, stack_id: 7 })).toBeNull();
  });

  it("trusts the members list fetched on expand over a stale badge", () => {
    const stack = makeStack([member(1, 0, { stackCount: 2 }), member(2, 1)]);
    stack.expandedStackMembers.value = new Map([
      ["7", { ids: ["1", "2", "3"], images: [] }],
    ]);
    expect(stack.getOpenStackPlace({ id: 2, stack_id: 7 })).toBeNull();
  });
});

// The screen can be behind the server: another tab, a heart or an undo moved
// something (#4015). A move must not write the old order back, and the next
// grid read must bring the new one.
describe("useStackOrdering: an open stack that is out of date (#4015)", () => {
  const rows = () => [member(1, 0, { stackCount: 3 }), member(2, 1), member(3, 2)];
  const flush = () => new Promise((resolve) => setTimeout(resolve));

  beforeEach(() => {
    setStackMemberPosition.mockReset();
    setStackMemberPosition.mockResolvedValue({});
    listStackPictures.mockReset();
  });

  it("saves only the moved picture, and re-reads when the server differs", async () => {
    const stack = makeStack(rows());
    setStackMemberPosition.mockResolvedValueOnce({ picture_ids: [3, 2, 1] });
    stack.moveStackMember(1, "later");
    await flush();
    expect(setStackMemberPosition.mock.calls).toEqual([["7", 1, 1]]);
    expect(stack.refetch).toHaveBeenCalledTimes(1);
  });

  it("does not re-read when only Scrapheap members follow", async () => {
    const stack = makeStack(rows());
    setStackMemberPosition.mockResolvedValueOnce({ picture_ids: [2, 1, 3, 9] });
    stack.moveStackMember(1, "later");
    await flush();
    expect(stack.refetch).not.toHaveBeenCalled();
  });

  it("reads the open stack's members again with the grid", async () => {
    const stack = makeStack(rows());
    stack.expandedStackMembers.value = new Map([
      ["7", { ids: ["1", "2", "3"], images: rows() }],
      ["8", { ids: ["4"], images: [{ id: 4, stack_id: 8 }] }],
    ]);
    listStackPictures.mockResolvedValue([member(3, 0), member(1, 1), member(2, 2)]);
    await stack.reloadStackMembers([member(3, 0, { stack_count: 3 })]);
    const held = stack.expandedStackMembers.value;
    expect(held.get("7").ids).toEqual(["3", "1", "2"]);
    // A closed stack's list is as old: opening the stack reads it again.
    expect(held.has("8")).toBe(false);
  });

  it("waits for a move being saved before it reads the members", async () => {
    const stack = makeStack(rows());
    let saved;
    setStackMemberPosition.mockReturnValueOnce(
      new Promise((resolve) => (saved = resolve)),
    );
    listStackPictures.mockResolvedValue([member(2, 0), member(1, 1), member(3, 2)]);
    stack.moveStackMember(1, "later");
    const reload = stack.reloadStackMembers([member(2, 0, { stack_count: 3 })]);
    await flush();
    expect(listStackPictures).not.toHaveBeenCalled();
    saved({});
    await reload;
    expect(listStackPictures).toHaveBeenCalledTimes(1);
  });
});

// The lightbox's filmstrip draws an open stack in stack order, cover first,
// whatever the grid is sorted by; the grid has to lay it out the same way.
describe("useStackOrdering: the mat round an open stack", () => {
  const run = [member(1, 0, { stackIndex: 4 }), member(2, 1), member(3, 2)];
  const loose = { id: 9 };
  const closed = { id: 10, stack_id: 8 };

  it("closes the mat only where the run starts and ends", () => {
    const stack = makeStack(run);
    const ends = (img, prev, next) => {
      const cls = stack.getStackRunMark(img, prev, next).class;
      return [cls["stack-run-mark--start"], cls["stack-run-mark--end"]];
    };
    expect(ends(run[0], loose, run[1])).toEqual([true, false]);
    expect(ends(run[1], run[0], run[2])).toEqual([false, false]);
    expect(ends(run[2], run[1], undefined)).toEqual([false, true]);
  });

  it("shares a seam only with a member of another open stack", () => {
    // Beside a loose picture, a closed stack or its own stack the member takes
    // the whole seam; beside another open stack, half, so neither covers the
    // other.
    const stack = makeStack(run);
    const shares = (img, prev, next) => {
      const cls = stack.getStackRunMark(img, prev, next).class;
      return [
        cls["stack-run-mark--share-start"],
        cls["stack-run-mark--share-end"],
      ];
    };
    expect(shares(run[0], loose, run[1])).toEqual([false, false]);
    expect(shares(run[1], run[0], run[2])).toEqual([false, false]);
    expect(shares(run[2], run[1], closed)).toEqual([false, false]);
    stack.expandedStackIds.value = new Set(["7", "8"]);
    expect(shares(run[2], run[1], closed)).toEqual([false, true]);
    expect(shares(run[0], closed, run[1])).toEqual([true, false]);
  });

  it("passes the stack's hue only, so no row can change its lightness", () => {
    const stack = makeStack(run);
    expect(stack.getStackRunMark(run[0], loose, run[1]).style).toEqual({
      "--stack-hue": 183,
    });
    expect(stack.getStackMatHue(run[0])).toBe(183);
  });

  it("draws nothing for a closed stack or a colour it cannot read", () => {
    const stack = makeStack(run);
    expect(stack.getStackRunMark(closed, null, null)).toBeNull();
    const odd = member(4, 3, { stackColor: "#3b82f6" });
    expect(stack.getStackRunMark(odd, run[2], null)).toBeNull();
  });
});

describe("useStackOrdering: an open stack's layout under a sort", () => {
  const ids = (stack) => stack.grid.value.map((img) => img.id);
  const badges = (stack) =>
    stack.grid.value
      .filter((img) => img.stackCount !== undefined)
      .map((img) => img.id);

  function openOnDateSort(tile, fetched) {
    useSortStore().selectedSort = "DATE";
    const loose = (id) => ({ id, stack_id: null });
    const stack = makeStack([loose(100), tile, loose(101)], fetched);
    stack.expandedStackIds.value = new Set();
    return stack;
  }

  it("lays the members out in stack order, cover first, from a non-cover tile", async () => {
    // Newest first, as a date sort lists them: the tile standing for the
    // stack is not its cover.
    const fetched = [member(2, 1), member(3, 2), member(1, 0)];
    const stack = openOnDateSort(member(2, 1, { stackCount: 3 }), fetched);
    await stack.toggleStackExpand(member(2, 1, { stackCount: 3 }));
    expect(ids(stack)).toEqual([100, 1, 2, 3, 101]);
    expect(badges(stack)).toEqual([1]);
  });

  it("does the same with members fetched from the server", async () => {
    listStackPictures.mockResolvedValueOnce([
      member(3, 2),
      member(1, 0),
      member(2, 1),
    ]);
    const stack = openOnDateSort(member(2, 1, { stackCount: 3 }), []);
    await stack.toggleStackExpand(member(2, 1, { stackCount: 3 }));
    expect(listStackPictures).toHaveBeenLastCalledWith("7");
    expect(ids(stack)).toEqual([100, 1, 2, 3, 101]);
    expect(badges(stack)).toEqual([1]);
  });

  it("collapses back to the cover, still badged", async () => {
    const fetched = [member(2, 1), member(3, 2), member(1, 0)];
    const stack = openOnDateSort(member(2, 1, { stackCount: 3 }), fetched);
    await stack.toggleStackExpand(member(2, 1, { stackCount: 3 }));
    await stack.toggleStackExpand(member(1, 0));
    expect(ids(stack)).toEqual([100, 1, 101]);
    expect(badges(stack)).toEqual([1]);
  });

  it.each([
    ["the stack", (stack) => stack.toggleStackExpand(member(1, 0))],
    ["every stack", (stack) => stack.collapseAllStacks()],
  ])("closing %s takes the pictures it hides out of the selection", async (_name, close) => {
    const loose = (id) => ({ id, stack_id: null });
    const run = [member(2, 1), member(3, 2), member(1, 0)];
    const stack = openOnDateSort(member(2, 1, { stackCount: 3 }), [
      loose(100),
      ...run,
      loose(101),
    ]);
    await stack.toggleStackExpand(member(2, 1, { stackCount: 3 }));
    const drawn = ids(stack);
    // 555 was never in this grid, so closing a stack says nothing about it.
    stack.selection.value = [...drawn, 555];
    await close(stack);
    const hidden = drawn.filter((id) => !ids(stack).includes(id));
    expect(hidden).toHaveLength(2);
    expect(stack.selection.value).toEqual(
      [...drawn, 555].filter((id) => !hidden.includes(id)),
    );
  });

  it("keeps a tile the members list does not know, at the end of the run", async () => {
    // The lightbox's filmstrip puts such a tile last too.
    listStackPictures.mockResolvedValueOnce([member(3, 1), member(1, 0)]);
    const stack = openOnDateSort(member(2, 1, { stackCount: 3 }), []);
    await stack.toggleStackExpand(member(2, 1, { stackCount: 3 }));
    expect(ids(stack)).toEqual([100, 1, 3, 2, 101]);
    expect(badges(stack)).toEqual([1]);
  });

  it("takes the tile's place in the stack from the members list", async () => {
    // The tile still says it is the cover; the members list knows a newer
    // picture took that place.
    const fetched = [member(2, 1), member(1, 0), member(3, 2)];
    const stack = openOnDateSort(member(2, 0, { stackCount: 3 }), fetched);
    await stack.toggleStackExpand(member(2, 0, { stackCount: 3 }));
    expect(ids(stack)).toEqual([100, 1, 2, 3, 101]);
    const tile = stack.grid.value.find((img) => img.id === 2);
    expect(tile.stack_position).toBe(1);
  });
});

// A dropEffect the drag does not allow makes Chromium drop nothing, with no
// drop event; a desktop drag-out (utils/shareDrag.js) allows copy and link only.
describe("useStackOrdering: reorder dragover asks for an allowed effect", () => {
  const COPY = "/home/me/share-copies/0123abcd/1.png";
  const openStack = () =>
    makeStack([member(1, 0, { stackCount: 3 }), member(2, 1), member(3, 2)]);
  const dragover = (dataTransfer) => ({
    dataTransfer,
    preventDefault: vi.fn(),
    stopPropagation: vi.fn(),
  });

  afterEach(() => {
    resetShareDragForTests();
    delete window.pixlstashDesktop;
  });

  it("takes a desktop drag-out with copy", () => {
    window.pixlstashDesktop = { startShareDrag: () => new Promise(() => {}) };
    void runShareDrag([1], [COPY]);
    const stack = openStack();
    const dataTransfer = {
      types: ["Files"],
      files: [],
      effectAllowed: "copyLink",
      dropEffect: "",
      getData: () => "",
    };
    const event = dragover(dataTransfer);

    stack.handleStackReorderDragOver(member(2, 1), event);

    expect(event.preventDefault).toHaveBeenCalled();
    expect(dataTransfer.dropEffect).toBe("copy");
  });

  it("keeps move for an in-page drag that allows only move", () => {
    const stack = openStack();
    const json = JSON.stringify({ type: "image-ids", imageIds: [1] });
    const dataTransfer = {
      types: ["application/json"],
      files: [],
      effectAllowed: "move",
      dropEffect: "",
      getData: (type) => (type === "application/json" ? json : ""),
    };
    const event = dragover(dataTransfer);

    stack.handleStackReorderDragOver(member(2, 1), event);

    expect(event.preventDefault).toHaveBeenCalled();
    expect(dataTransfer.dropEffect).toBe("move");
  });
});

// The server lists every scrapped picture on its own row, and the Scrapheap
// load keeps them all, so a rebuild from lastFetchedGridImages must fold only
// when the load did.
describe("useStackOrdering: folds a rebuild as the load did", () => {
  const heapRows = () => [
    { id: 1, stack_id: 7, stack_position: 0, stack_count: 2 },
    { id: 2, stack_id: 7, stack_position: 1, stack_count: 2 },
    { id: 3, stack_id: 8, stack_position: 0, stack_count: 2 },
    { id: 4, stack_id: 8, stack_position: 1, stack_count: 2 },
    { id: 5, stack_id: null },
  ];
  const ids = (stack) => stack.grid.value.map((img) => img.id);

  function heap({ folds }) {
    const rows = heapRows();
    const stack = makeStack(rows.slice(), rows, {
      loadFoldsStacks: ref(folds),
    });
    stack.expandedStackIds.value = new Set();
    return stack;
  }

  it("keeps every other row after a removal (removeImagesById)", () => {
    const stack = heap({ folds: false });
    stack.lastFetchedGridImages.value =
      stack.lastFetchedGridImages.value.filter((row) => row.id !== 2);
    stack.rebuildGridImagesFromLastFetch();
    expect(ids(stack)).toEqual([1, 3, 4, 5]);
  });

  it("still folds each stack to one card in a view the load folded", () => {
    const stack = heap({ folds: true });
    stack.lastFetchedGridImages.value =
      stack.lastFetchedGridImages.value.filter((row) => row.id !== 5);
    stack.rebuildGridImagesFromLastFetch();
    expect(ids(stack)).toEqual([1, 3]);
  });
});

// Switching the selection in a large library took seconds (#3336): every
// computed reading the selection walked the whole grid to find a few cards.
// The selection computeds now look cards up in an index that only rebuilds
// with the grid, so a click reads no other card.
describe("useStackOrdering: a selection change does not walk the grid", () => {
  function countingGrid(n) {
    const reads = { id: 0 };
    const cards = Array.from({ length: n }, (_, i) => {
      const id = i + 1;
      return {
        get id() {
          reads.id += 1;
          return id;
        },
        stack_id: id <= 2 ? 7 : null,
      };
    });
    return { cards, reads };
  }

  it("reads no card ids when the selection moves", () => {
    const { cards, reads } = countingGrid(500);
    const stack = makeStack(cards);
    stack.selection.value = [1];
    expect(stack.selectedStackId.value).toBe("7");
    expect(stack.selectedMultipleStackIds.value).toEqual(["7"]);

    reads.id = 0;
    stack.selection.value = [2];
    expect(stack.selectedStackId.value).toBe("7");
    stack.selection.value = [1, 300];
    expect(stack.selectedStackId.value).toBeNull();
    expect(stack.selectedMultipleStackIds.value).toEqual(["7"]);
    expect(reads.id).toBe(0);
  });

  it("still sees a card the grid gains", () => {
    const { cards } = countingGrid(3);
    const stack = makeStack(cards);
    stack.selection.value = [9];
    expect(stack.selectedStackId.value).toBeNull();
    stack.grid.value = [...stack.grid.value, { id: 9, stack_id: 8 }];
    expect(stack.selectedStackId.value).toBe("8");
  });
});

describe("useStackOrdering: making a stack while the grid streams in (#3417)", () => {
  async function stackOf(grid, pictureIds = [1, 2], { loading = false } = {}) {
    const { createStack } = await import("../api/stacks");
    createStack.mockResolvedValue({ id: 9, picture_ids: pictureIds });
    const fetched = grid.filter((img) => img.id != null);
    const deps = {
      allGridImages: ref(grid),
      lastFetchedGridImages: ref(fetched),
      loadedRanges: ref([]),
      visibleStart: ref(0),
      visibleEnd: ref(grid.length),
      renderBuffer: ref(0),
      divisibleViewWindow: ref(4),
      stackReorderDrag: ref(null),
      stackReorderHoverId: ref(null),
      stackReorderHoverSide: ref(null),
      setStackReorderHoverId: vi.fn(),
      setStackReorderHoverSide: vi.fn(),
      selectedImageIds: ref([1, 2]),
      preserveScrollOnNextFetch: ref(false),
      loadFoldsStacks: ref(true),
      imagesLoading: ref(loading),
    };
    const refetch = vi.fn();
    const stack = useStackOrdering(deps, {}, vi.fn(), {
      invalidateVisibleThumbnailRanges: vi.fn(),
      updateVisibleThumbnails: vi.fn(),
      debouncedFetchAllGridImages: refetch,
      clearSelection: vi.fn(),
    });
    await stack.createStackFromSelection();
    return { grid: deps.allGridImages, refetch, deps, stack };
  }

  it("folds the stack and keeps the unloaded placeholders in place", async () => {
    // A stream that has loaded the first rows and the tail: the fetched list
    // holds only those, the tail pulled up behind the first batch.
    const { grid, refetch, deps } = await stackOf([
      { id: 1 },
      { id: 2 },
      { id: null },
      { id: null },
      { id: 5 },
      { id: 6 },
    ]);
    expect(grid.value.map((img) => img.id)).toEqual([1, null, null, 5, 6]);
    expect(grid.value[0].stack_id).toBe(9);
    expect(grid.value.map((img) => img.idx)).toEqual([0, 1, 2, 3, 4]);
    expect(deps.preserveScrollOnNextFetch.value).toBe(true);
    expect(refetch).toHaveBeenCalledWith({ force: true, preserveScroll: true });
  });

  it("keeps the placeholders when a picture is removed mid-stream", async () => {
    const { grid, deps, stack } = await stackOf([
      { id: 1 },
      { id: 2 },
      { id: 3 },
      { id: null },
      { id: 5 },
    ]);
    deps.lastFetchedGridImages.value = deps.lastFetchedGridImages.value.filter(
      (img) => img.id !== 3,
    );
    stack.rebuildGridImagesFromLastFetch();
    expect(grid.value.map((img) => img.id)).toEqual([1, null, 5]);
  });

  it("folds the stack at once on a fully loaded grid, with no refetch (#3709)", async () => {
    const { grid, refetch } = await stackOf([{ id: 1 }, { id: 2 }, { id: 3 }]);
    expect(grid.value.map((img) => img.id)).toEqual([1, 3]);
    expect(grid.value[0].stack_id).toBe(9);
    expect(refetch).not.toHaveBeenCalled();
  });

  it("shows the server's cover when the grid sort puts it second (#3709)", async () => {
    // The server ranked picture 2 the cover; the grid shows 1 before it.
    const { grid, refetch } = await stackOf(
      [{ id: 1 }, { id: 2 }, { id: 3 }],
      [2, 1],
    );
    expect(grid.value.map((img) => img.id)).toEqual([2, 3]);
    expect(grid.value[0].stackCount).toBe(2);
    expect(refetch).not.toHaveBeenCalled();
  });

  it("still refetches when a member is not in the grid", async () => {
    // A merge brought in picture 8, hidden inside its old stack.
    const { grid, refetch } = await stackOf(
      [{ id: 1 }, { id: 2 }, { id: 3 }],
      [8, 1, 2],
    );
    expect(grid.value[0].stack_id).toBe(9);
    expect(refetch).toHaveBeenCalledWith({ force: true, preserveScroll: true });
  });

  it("still refetches under the stack-time sort, which moves the stack", async () => {
    useSortStore().selectedSort = "STACK_UPDATED_AT";
    const { refetch } = await stackOf([{ id: 1 }, { id: 2 }, { id: 3 }]);
    expect(refetch).toHaveBeenCalledWith({ force: true, preserveScroll: true });
  });

  it("still refetches under the likeness sort, which the write re-ranks", async () => {
    useSortStore().selectedSort = "LIKENESS_GROUPS";
    const { refetch } = await stackOf([{ id: 1 }, { id: 2 }, { id: 3 }]);
    expect(refetch).toHaveBeenCalledWith({ force: true, preserveScroll: true });
  });

  it("still refetches while a read from before the write is under way", async () => {
    const { refetch } = await stackOf([{ id: 1 }, { id: 2 }, { id: 3 }], [1, 2], {
      loading: true,
    });
    expect(refetch).toHaveBeenCalledWith({ force: true, preserveScroll: true });
  });

  it("still refetches when a member was already in a stack", async () => {
    // Picture 2 is the visible cover of an open or merged stack 4.
    const { refetch } = await stackOf([
      { id: 1 },
      { id: 2, stack_id: 4, stack_position: 0 },
      { id: 3 },
    ]);
    expect(refetch).toHaveBeenCalledWith({ force: true, preserveScroll: true });
  });
});

// Opening or closing one stack read every row of the grid through its reactive
// proxy about ten times, which took over a second on a large library.
describe("useStackOrdering: a stack action does not walk the grid's proxies", () => {
  const TILE = member(1, 0, { stackCount: 3 });

  /** A grid of `n` loose cards with stack 7's tile in the middle, on screen. */
  function countingStack(n) {
    const reads = { proxied: 0 };
    const loose = (i) => ({
      get id() {
        if (isReactive(this)) reads.proxied += 1;
        return 100 + i;
      },
      get stack_id() {
        if (isReactive(this)) reads.proxied += 1;
        return null;
      },
      // The first two are one likeness group.
      stack_index: i < 2 ? 5 : null,
      idx: null,
    });
    const cards = Array.from({ length: n }, (_, i) => loose(i));
    const fetched = [...cards];
    cards.splice(n / 2, 0, { ...TILE });
    fetched.splice(n / 2, 0, member(1, 0), member(2, 1), member(3, 2));
    const stack = makeStack(cards, fetched, {
      visibleStart: ref(n / 2 - 2),
      visibleEnd: ref(n / 2 + 2),
    });
    stack.expandedStackIds.value = new Set();
    return { stack, reads };
  }

  async function readsWhile(n, { setUp, run }) {
    const { stack, reads } = countingStack(n);
    await setUp?.(stack);
    reads.proxied = 0;
    await run(stack);
    return reads.proxied;
  }

  // Where an open stack's cards say they are: every one reads it on a render.
  const place = (stack, id) => stack.getOpenStackPlace(member(id))?.position;

  const open = async (stack) => {
    await stack.toggleStackExpand(TILE);
    expect(place(stack, 3)).toBe(2);
  };
  const close = async (stack) => {
    await stack.toggleStackExpand(TILE);
    expect(place(stack, 3)).toBeUndefined();
  };
  const select = (ids) => async (stack) => {
    await open(stack);
    stack.selection.value = ids;
  };
  const carrying = (id) => ({
    dataTransfer: {
      types: ["application/json"],
      files: [],
      effectAllowed: "move",
      getData: () => JSON.stringify({ type: "image-ids", imageIds: [id] }),
    },
    preventDefault: vi.fn(),
    stopPropagation: vi.fn(),
  });

  const actions = {
    opening: { run: open },
    closing: { setUp: open, run: close },
    "opening every stack": {
      run: async (stack) => {
        await stack.expandAllStacks();
        expect(place(stack, 3)).toBe(2);
      },
    },
    "loading an open stack scrolled into view": {
      setUp: (stack) => {
        stack.expandedStackIds.value = new Set(["7"]);
      },
      run: async (stack) => {
        await stack.loadExpandedStacksInView();
        expect(place(stack, 3)).toBe(2);
      },
    },
    "refreshing the open stacks after a grid read": {
      setUp: open,
      run: async (stack) => {
        await stack.refreshExpandedStacksAfterFetch();
        expect(place(stack, 3)).toBe(2);
      },
    },
    "moving a member": {
      setUp: open,
      run: (stack) => {
        stack.moveStackMember(3, "cover");
        expect(place(stack, 3)).toBe(0);
      },
    },
    "dropping a member in its stack": {
      setUp: open,
      run: (stack) => {
        stack.handleStackReorderDrop(member(1, 0), carrying(3));
        expect(place(stack, 3)).toBe(0);
      },
    },
    "dragging a picture over a stack": {
      run: (stack) => {
        stack.handleStackReorderDragOver(TILE, carrying(100));
        expect(stack.stackAddHoverId.value).toBe("1");
      },
    },
    "stacking a selection": {
      setUp: select([100, 101]),
      run: async (stack) => {
        createStack.mockResolvedValueOnce({ id: 9, picture_ids: [100, 101] });
        await stack.createStackFromSelection();
        expect(stack.grid.value[0].stack_id).toBe(9);
      },
    },
    "stacking a likeness group": {
      setUp: (stack) => {
        useSortStore().selectedSort = "LIKENESS_GROUPS";
        stack.selection.value = [100];
      },
      run: async (stack) => {
        createStack.mockResolvedValueOnce({ id: 9, picture_ids: [100, 101] });
        await stack.createStacksFromSelectedGroups();
        expect(createStack).toHaveBeenLastCalledWith([100, 101]);
        expect(stack.grid.value[0].stack_id).toBe(9);
      },
    },
    "taking a member out": {
      setUp: select([3]),
      run: async (stack) => {
        await stack.removeSelectedFromStack();
        expect(removeStackMembers).toHaveBeenLastCalledWith("7", [3]);
        expect(stack.refetch).toHaveBeenCalled();
      },
    },
    "taking a stack apart": {
      setUp: select([1]),
      run: async (stack) => {
        getStack.mockResolvedValueOnce({ picture_ids: [1, 2, 3] });
        await stack.dissolveSelectedStacks();
        expect(removeStackMembers).toHaveBeenLastCalledWith("7", [1, 2, 3]);
        expect(place(stack, 3)).toBeUndefined();
      },
    },
  };

  it.each(Object.entries(actions))(
    "%s reads as few row proxies in 200 rows as in 20",
    async (_name, action) => {
      expect(await readsWhile(200, action)).toBe(await readsWhile(20, action));
    },
  );

  it("numbers every card's place again on opening and on closing", async () => {
    const { stack } = countingStack(20);
    const places = () => stack.grid.value.map((img) => img.idx);
    await open(stack);
    expect(places()).toEqual(Array.from({ length: 23 }, (_, i) => i));
    await close(stack);
    expect(places()).toEqual(Array.from({ length: 21 }, (_, i) => i));
  });
});

// Changing the thumbnail size on a large stacked library stalled for tens of
// seconds (#3662). Every stacked card reads the stack colours while it renders,
// and the colour map depended on each row of the grid, so every thumbnail that
// landed made the next render re-check, and often re-walk, the whole grid.
describe("useStackOrdering: stack colours depend on the grid, not each row", () => {
  function countingGrid(n) {
    const reads = { stack: 0 };
    const cards = Array.from({ length: n }, (_, i) => {
      let stackId = Math.floor(i / 2) + 1;
      return {
        id: i + 1,
        get stack_id() {
          reads.stack += 1;
          return stackId;
        },
        set stack_id(value) {
          stackId = value;
        },
      };
    });
    return { cards, reads };
  }

  it("does not walk the grid again when a row changes in place", () => {
    const { cards, reads } = countingGrid(500);
    const stack = makeStack(cards);
    const first = stack.grid.value[0];
    stack.getStackCardColor(first);
    expect(reads.stack).toBeGreaterThan(0);

    reads.stack = 0;
    stack.grid.value[250].stack_id = 999;
    stack.getStackCardColor(first);
    expect(reads.stack).toBeLessThan(5);
  });

  it("makes no reactive proxy per row", () => {
    const { cards } = countingGrid(500);
    const stack = makeStack(cards);
    const first = stack.grid.value[0];
    const NativeProxy = Proxy;
    let made = 0;
    vi.stubGlobal("Proxy", function (target, handler) {
      made += 1;
      return new NativeProxy(target, handler);
    });
    try {
      stack.getStackCardColor(first);
      expect(made).toBeLessThan(5);
      // The count above sees a proxy when one is made.
      void stack.grid.value[250];
      expect(made).toBeGreaterThan(0);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("still recolours when a row is replaced", () => {
    const stack = makeStack([
      { id: 1, stack_id: 1 },
      { id: 2, stack_id: 2 },
    ]);
    const second = stack.grid.value[1];
    const before = stack.getStackCardColor(second);
    // Stack 2 now appears first, so it takes the first stack's colour.
    stack.grid.value[0] = { id: 1, stack_id: 2 };
    expect(stack.getStackCardColor(second)).not.toBe(before);
    expect(stack.getStackCardColor(second)).toBe(
      stack.getStackCardColor(stack.grid.value[0]),
    );
  });
});

describe("useStackOrdering: dropping pictures onto a stack (#3324)", () => {
  // Stack 7 is open (makeStack); stack 9 is collapsed behind its tile 20.
  const grid = () => [
    member(1, 0, { stackCount: 2 }),
    member(2, 1),
    { id: 20, stack_id: 9, stack_position: 0, stackCount: 3 },
    { id: 30 },
    { id: 31 },
  ];
  const drag = (ids, { protectedBody = false } = {}) => {
    const json = JSON.stringify({ type: "image-ids", imageIds: ids });
    const dataTransfer = {
      types: ["application/json"],
      files: [],
      effectAllowed: "move",
      dropEffect: "",
      getData: (type) =>
        type === "application/json" && !protectedBody ? json : "",
    };
    return {
      dataTransfer,
      preventDefault: vi.fn(),
      stopPropagation: vi.fn(),
    };
  };

  beforeEach(() => {
    createStack.mockReset();
    createStack.mockResolvedValue({});
  });

  it("adds a loose picture to the open stack it is dropped on", () => {
    const stack = makeStack(grid());
    const event = drag([30]);
    stack.handleStackReorderDrop(member(2, 1), event);
    expect(event.preventDefault).toHaveBeenCalled();
    // The target leads, so the server keeps the target's stack.
    expect(createStack).toHaveBeenCalledWith([2, 30]);
  });

  it("adds a dragged selection to a collapsed stack's tile", () => {
    const stack = makeStack(grid());
    stack.handleStackReorderDrop(grid()[2], drag([30, 31]));
    expect(createStack).toHaveBeenCalledWith([20, 30, 31]);
  });

  it("leaves out the dragged pictures that are already in the stack", () => {
    const stack = makeStack(grid());
    stack.handleStackReorderDrop(member(1, 0), drag([2, 30]));
    expect(createStack).toHaveBeenCalledWith([1, 30]);
  });

  it("refuses one member of another open stack, which would pull its siblings along", () => {
    const stack = makeStack(grid());
    const event = drag([2]);
    stack.handleStackReorderDrop(grid()[2], event);
    expect(createStack).not.toHaveBeenCalled();
    expect(event.preventDefault).not.toHaveBeenCalled();
  });

  it("does nothing when dropped on a loose picture", () => {
    const stack = makeStack(grid());
    stack.handleStackReorderDrop({ id: 31 }, drag([30]));
    expect(createStack).not.toHaveBeenCalled();
  });

  it("still reorders a member dropped within its own open stack", () => {
    setStackMemberPosition.mockClear();
    const stack = makeStack([member(1, 0), member(2, 1, { stackCount: 2 })]);
    stack.handleStackReorderDrop(member(1, 0), drag([2]));
    expect(createStack).not.toHaveBeenCalled();
    expect(setStackMemberPosition).toHaveBeenCalledWith("7", 2, 0);
  });

  it("refuses a picture it cannot see, whose stack is unknown", () => {
    const stack = makeStack(grid());
    stack.handleStackReorderDrop(member(1, 0), drag([30, 999]));
    expect(createStack).not.toHaveBeenCalled();
  });

  it("rings the target during dragover from the grid's own drag", () => {
    const dragSourceImageIds = ref(new Set(["30"]));
    const stack = makeStack(grid(), grid(), { dragSourceImageIds });
    const event = drag([30], { protectedBody: true });
    stack.handleStackReorderDragOver(grid()[2], event);
    expect(event.preventDefault).toHaveBeenCalled();
    expect(stack.stackAddHoverId.value).toBe("20");

    stack.handleStackReorderDragOver({ id: 31 }, drag([30], { protectedBody: true }));
    expect(stack.stackAddHoverId.value).toBe(null);
  });
});
