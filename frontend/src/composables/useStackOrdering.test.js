// The order a stack offers to Make cover / Move earlier / Move later. The order
// route refuses a list that misses any member, so a stack whose members are not
// all known to be on screen must offer no order at all.

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { ref } from "vue";
import { setActivePinia, createPinia } from "pinia";

vi.mock("../api/stacks", () => ({
  getStack: vi.fn(),
  listStackPictures: vi.fn(),
  createStack: vi.fn(),
  setStackOrder: vi.fn(() => Promise.resolve({})),
  removeStackMembers: vi.fn(),
}));

import { useStackOrdering } from "./useStackOrdering.js";
import { createStack, listStackPictures, setStackOrder } from "../api/stacks";
import { useSortStore } from "../stores/useSortStore";
import {
  resetShareDragForTests,
  runShareDrag,
} from "../utils/shareDrag.js";

function makeStack(images, fetched = images, extraDeps = {}) {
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
    ...extraDeps,
  };
  const callbacks = new Proxy({}, { get: () => vi.fn(() => []) });
  const stack = useStackOrdering(deps, {}, vi.fn(), callbacks);
  stack.expandedStackIds.value = new Set(["7"]);
  return Object.assign(stack, { grid: deps.allGridImages });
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

// The lightbox's filmstrip draws an open stack in stack order, cover first,
// whatever the grid is sorted by; the grid has to lay it out the same way.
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
    setStackOrder.mockClear();
    const stack = makeStack([member(1, 0), member(2, 1, { stackCount: 2 })]);
    stack.handleStackReorderDrop(member(1, 0), drag([2]));
    expect(createStack).not.toHaveBeenCalled();
    expect(setStackOrder).toHaveBeenCalledWith("7", [2, 1]);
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
