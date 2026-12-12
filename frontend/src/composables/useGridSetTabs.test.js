// The grid's side of set tabs (#3320): which tabs a card draws, and a set
// dropped on a card.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { effectScope, ref } from "vue";

vi.mock("../api/pictureSets.js", () => ({
  bulkAddPicturesToSet: vi.fn(async () => ({ added: 1 })),
  getPictureSetMembership: vi.fn(async () => ({})),
}));

import {
  bulkAddPicturesToSet,
  getPictureSetMembership,
} from "../api/pictureSets.js";
import { useEntityListsStore } from "../stores/useEntityListsStore";
import {
  endSetDrag,
  notifySetMembershipChange,
  startSetDrag,
} from "../utils/setDrag.js";
import { useGridSetTabs } from "./useGridSetTabs.js";

function dataTransfer() {
  const data = new Map();
  return {
    effectAllowed: "all",
    dropEffect: "none",
    setData: (k, v) => data.set(k, v),
    getData: (k) => data.get(k) ?? "",
    get types() {
      return [...data.keys()];
    },
  };
}

function setup({ selected = [], pending = ref(null) } = {}) {
  setActivePinia(createPinia());
  const entityLists = useEntityListsStore();
  entityLists.$patch((state) => {
    state.lists.sets = [
      { id: 1, name: "Favourites", set_color: "#e53935" },
      { id: 2, name: "Portfolio", set_color: "#039be5" },
    ];
  });
  const images = ref([
    { id: 10, set_ids: [1] },
    { id: 11, set_ids: [] },
    { id: 12, set_ids: [] },
  ]);
  const scope = effectScope();
  const api = scope.run(() =>
    useGridSetTabs({
      allGridImages: images,
      lastFetchedGridImages: images,
      pendingGridImages: pending,
      selectedImageIds: ref(selected),
      viewedSetIds: ref([]),
      isReadOnly: ref(false),
      openSet: vi.fn(),
    }),
  );
  return { api, images, scope };
}

function event(dt) {
  return {
    dataTransfer: dt,
    preventDefault: vi.fn(),
    stopPropagation: vi.fn(),
  };
}

beforeEach(() => {
  endSetDrag();
  bulkAddPicturesToSet.mockClear();
});

describe("useGridSetTabs", () => {
  it("hands a drop that is not a set on to the stack reorder", () => {
    const { api } = setup();
    // `false`, not a Promise: the template chains this with `||`.
    expect(api.handleSetDrop({ id: 11 }, event(dataTransfer()))).toBe(false);
    expect(api.handleSetDragOver({ id: 11 }, event(dataTransfer()))).toBe(false);
  });

  it("adds the dropped-on picture to the dragged set", async () => {
    const { api, images } = setup();
    const dt = dataTransfer();
    startSetDrag({ dataTransfer: dt }, { id: 1, name: "Favourites" });
    const over = event(dt);
    api.handleSetDragOver(images.value[1], over);
    expect(over.preventDefault).toHaveBeenCalled();
    expect(api.setDropFor(images.value[1]).label).toBe("Add to Favourites");
    expect(api.handleSetDrop(images.value[1], event(dt))).toBe(true);
    expect(bulkAddPicturesToSet).toHaveBeenCalledWith(1, [11]);
  });

  it("refuses a picture already in the set and sends nothing", () => {
    const { api, images } = setup();
    const dt = dataTransfer();
    startSetDrag({ dataTransfer: dt }, { id: 1, name: "Favourites" });
    const over = event(dt);
    api.handleSetDragOver(images.value[0], over);
    expect(over.preventDefault).not.toHaveBeenCalled();
    expect(api.setDropFor(images.value[0]).label).toBe("Already in Favourites");
    api.handleSetDrop(images.value[0], event(dt));
    expect(bulkAddPicturesToSet).not.toHaveBeenCalled();
  });

  it("a drop on a selected card adds the selection, minus members", () => {
    const { api, images } = setup({ selected: [10, 11, 12] });
    const dt = dataTransfer();
    startSetDrag({ dataTransfer: dt }, { id: 1, name: "Favourites" });
    api.handleSetDragOver(images.value[2], event(dt));
    expect(api.setDropFor(images.value[2]).label).toBe(
      "Add 2 selected to Favourites",
    );
    api.handleSetDrop(images.value[2], event(dt));
    expect(bulkAddPicturesToSet).toHaveBeenCalledWith(1, [11, 12]);
  });

  it("patches the cards' set_ids from a membership change", () => {
    const { api, images, scope } = setup();
    notifySetMembershipChange(2, [10, 11], true);
    expect(images.value[0].set_ids).toEqual([1, 2]);
    expect(api.cardSetTabs(images.value[1]).map((s) => s.id)).toEqual([2]);
    notifySetMembershipChange(1, [10], false);
    expect(images.value[0].set_ids).toEqual([2]);
    scope.stop();
  });

  it("re-reads the set_ids of the cards an event names", async () => {
    // 10 left set 1 (an undo); 11 joined 2 and 3; 99 is a stack mate off
    // screen; 12 is not named, so it keeps its tabs.
    getPictureSetMembership.mockResolvedValueOnce({ 2: [11, 99], 3: [11] });
    const { api, images, scope } = setup();
    images.value[2].set_ids = [1];
    await api.refreshSetIds([10, 11]);
    expect(getPictureSetMembership).toHaveBeenCalledWith([10, 11], {
      includeDeleted: true,
    });
    expect(images.value.map((img) => img.set_ids)).toEqual([[], [2, 3], [1]]);
    scope.stop();
  });

  it("keeps the newer read when an older one answers after it", async () => {
    // An undo's read (10 back in set 1) is still out when the redo's read
    // (10 out of every set) answers.
    let answerUndo;
    getPictureSetMembership
      .mockReturnValueOnce(new Promise((resolve) => (answerUndo = resolve)))
      .mockResolvedValueOnce({});
    const { api, images, scope } = setup();
    const undo = api.refreshSetIds([10]);
    await api.refreshSetIds([10]);
    answerUndo({ 1: [10] });
    await undo;
    expect(images.value[0].set_ids).toEqual([]);
    scope.stop();
  });

  it("writes the card that replaced the one it read", async () => {
    let answer;
    getPictureSetMembership.mockReturnValueOnce(
      new Promise((resolve) => (answer = resolve)),
    );
    const { api, images, scope } = setup();
    const read = api.refreshSetIds([11]);
    // A card refresh swaps in new row objects while the read is out.
    images.value = images.value.map((img) => ({ ...img }));
    answer({ 2: [11] });
    await read;
    expect(images.value[1].set_ids).toEqual([2]);
    scope.stop();
  });

  it("writes the list parked for the lightbox's close", async () => {
    getPictureSetMembership.mockResolvedValueOnce({ 2: [11] });
    const pending = ref([{ id: 11, set_ids: [] }]);
    const { api, scope } = setup({ pending });
    await api.refreshSetIds([11]);
    expect(pending.value[0].set_ids).toEqual([2]);
    scope.stop();
  });
});
