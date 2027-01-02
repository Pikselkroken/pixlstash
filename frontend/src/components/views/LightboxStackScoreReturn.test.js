// A rating or heart given in the lightbox is still there after stepping to
// another picture and back (#3339). The stack case is the one reported: the
// members of a folded stack come from their own read, not the grid list.
// Harness as in LightboxFilmstripScroll.test.js.

import { afterEach, describe, it, expect, vi } from "vitest";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

import Lightbox from "./Lightbox.vue";
import { useOperationStore } from "../../stores/useOperationStore";

vi.mock("../../utils/apiClient", async () => ({
  API_BASE_URL: "/api/v1",
  onSessionReset: () => () => {},
  sessionContext: { value: null },
  apiClient: {
    get: vi.fn(async (url) => {
      if (typeof url === "string" && url.includes("/workflow")) {
        const notFound = new Error("no workflow");
        notFound.response = { status: 404 };
        throw notFound;
      }
      return { data: url.includes("/metadata") ? { tags: [] } : [] };
    }),
    post: vi.fn(async () => ({ data: {} })),
    delete: vi.fn(),
  },
  appendShareToken: (u) => u,
  isReadOnly: (await import("vue")).ref(false),
}));

// The folded stack's members, as the server reads them: none rated yet.
const MEMBERS = [
  { id: 2, tags: [], stack_id: 5, stack_position: 0, stack_count: 3 },
  { id: 3, tags: [], stack_id: 5, stack_position: 1, stack_count: 3 },
  { id: 4, tags: [], stack_id: 5, stack_position: 2, stack_count: 3 },
];

vi.mock("../../api/stacks", () => ({
  listStackPictures: vi.fn(async () => MEMBERS.map((m) => ({ ...m }))),
  setStackMemberPosition: vi.fn(async () => ({ picture_ids: [3, 2, 4] })),
}));

enableAutoUnmount(afterEach);

const STUBS = {
  RailTags: true,
  LightboxDescriptionPanel: {
    template: "<div></div>",
    methods: { cancelEditDescription() {}, resetCopyState() {} },
  },
  AddToEntityControl: true,
  CharacterEditor: true,
  StarRatingOverlay: true,
  PluginParametersUI: true,
  ProgressOverlay: true,
  RailPicture: {
    name: "RailPicture",
    props: ["score", "card"],
    template: "<div></div>",
  },
  LightboxFilmstrip: {
    name: "LightboxFilmstrip",
    props: ["items"],
    emits: ["select"],
    methods: { reveal() {} },
    template: "<div></div>",
  },
};

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

async function openOn(id, allImages, extra = {}) {
  setActivePinia(createPinia());
  const wrapper = mount(Lightbox, {
    props: {
      open: false,
      initialImageId: id,
      allImages,
      backendUrl: "http://test",
      tagUpdate: { key: 0, pictureIds: [] },
      descriptionUpdate: { key: 0, pictureIds: [] },
      smartScoreUpdate: { key: 0, pictureIds: [] },
      ...extra,
    },
    global: { stubs: STUBS },
    attachTo: document.body,
  });
  await wrapper.setProps({ open: true });
  await flush();
  await flush();
  await flush();
  return wrapper;
}

const press = async (key) => {
  window.dispatchEvent(
    new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }),
  );
  await flush();
};

const rail = (wrapper) => wrapper.findComponent({ name: "RailPicture" });
const strip = (wrapper) => wrapper.findComponent({ name: "LightboxFilmstrip" });

/** Click the filmstrip thumb of picture `id`, as the reader would. */
async function selectInStrip(wrapper, id) {
  const index = strip(wrapper)
    .props("items")
    .findIndex((item) => item.id === id);
  expect(index).toBeGreaterThanOrEqual(0);
  strip(wrapper).vm.$emit("select", index);
  await flush();
  await flush();
}

describe("Lightbox rating and heart survive stepping away and back", () => {
  it("in a folded stack opened from its tile", async () => {
    // The grid holds only the cover; the other two members are read for the
    // filmstrip when the stack opens.
    const wrapper = await openOn(
      2,
      [{ id: 1, tags: [] }, { ...MEMBERS[0] }, { id: 9, tags: [] }],
      { initialExpandedStackIds: [5] },
    );
    await selectInStrip(wrapper, 3);
    expect(rail(wrapper).props("card").id).toBe(3);

    await press("4");
    await press("h");
    expect(rail(wrapper).props("score")).toBe(4);
    expect(rail(wrapper).props("card").favourite).toBe(true);

    await selectInStrip(wrapper, 4);
    expect(rail(wrapper).props("card").id).toBe(4);
    await selectInStrip(wrapper, 3);

    expect(rail(wrapper).props("card").id).toBe(3);
    expect(rail(wrapper).props("score")).toBe(4);
    expect(rail(wrapper).props("card").favourite).toBe(true);
  });

  it("for a picture outside any stack", async () => {
    const wrapper = await openOn(1, [
      { id: 1, tags: [] },
      { id: 2, tags: [] },
    ]);
    await press("3");
    await press("h");
    await selectInStrip(wrapper, 2);
    await selectInStrip(wrapper, 1);
    expect(rail(wrapper).props("score")).toBe(3);
    expect(rail(wrapper).props("card").favourite).toBe(true);
  });
});

// A save the server refused is put back by the grid through `restoreRating`,
// usually after the reader has moved on (#3353).
describe("Lightbox rating and heart the server refused", () => {
  it("are put back on a stack member the reader has left", async () => {
    const wrapper = await openOn(
      2,
      [{ id: 1, tags: [] }, { ...MEMBERS[0] }, { id: 9, tags: [] }],
      { initialExpandedStackIds: [5] },
    );
    await selectInStrip(wrapper, 3);
    await press("4");
    await press("h");
    const [, score, previous] = wrapper.emitted("apply-score").at(-1);
    expect([score, previous]).toEqual([4, undefined]);

    await selectInStrip(wrapper, 4);
    wrapper.vm.restoreRating(3, "score", 4, previous);
    wrapper.vm.restoreRating(3, "favourite", true, false);
    await selectInStrip(wrapper, 3);

    expect(rail(wrapper).props("card").id).toBe(3);
    expect(rail(wrapper).props("score")).toBeFalsy();
    expect(rail(wrapper).props("card").favourite).toBe(false);
  });

  it("are put back on the picture on screen, but not over a newer change", async () => {
    const wrapper = await openOn(1, [
      { id: 1, tags: [] },
      { id: 2, tags: [] },
    ]);
    await press("3");
    await press("5");
    // The 3 failed after the 5 was given: the 5 stays.
    wrapper.vm.restoreRating(1, "score", 3, undefined);
    await flush();
    expect(rail(wrapper).props("score")).toBe(5);
    // The 5 failed: it goes back to the 3 it replaced.
    wrapper.vm.restoreRating(1, "score", 5, 3);
    await flush();
    expect(rail(wrapper).props("score")).toBe(3);
    await selectInStrip(wrapper, 2);
    await selectInStrip(wrapper, 1);
    expect(rail(wrapper).props("score")).toBe(3);
  });
});

// An undo of a delete made here puts the sequence back as it was before the
// delete, with the ratings given since then still on the pictures that stayed.
describe("Lightbox rating and heart survive an undo of a delete", () => {
  it("on a picture outside any stack", async () => {
    const wrapper = await openOn(1, [
      { id: 1, tags: [] },
      { id: 2, tags: [] },
      { id: 3, tags: [] },
    ]);
    wrapper.vm.removePictures([1]);
    await flush();
    expect(rail(wrapper).props("card").id).toBe(2);
    await press("4");
    await press("h");

    useOperationStore().lastRestore = { ids: [1] };
    await flush();
    expect(rail(wrapper).props("card").id).toBe(1);
    await selectInStrip(wrapper, 2);

    expect(rail(wrapper).props("card").id).toBe(2);
    expect(rail(wrapper).props("score")).toBe(4);
    expect(rail(wrapper).props("card").favourite).toBe(true);
  });

  it("on a member of a stack opened here", async () => {
    const wrapper = await openOn(
      2,
      [{ id: 1, tags: [] }, { ...MEMBERS[0] }, { id: 9, tags: [] }],
      { initialExpandedStackIds: [5] },
    );
    await selectInStrip(wrapper, 4);
    wrapper.vm.removePictures([4]);
    await flush();
    expect(rail(wrapper).props("card").id).toBe(3);
    await press("4");
    await press("h");

    useOperationStore().lastRestore = { ids: [4] };
    await flush();
    expect(rail(wrapper).props("card").id).toBe(4);
    await selectInStrip(wrapper, 3);

    expect(rail(wrapper).props("card").id).toBe(3);
    expect(rail(wrapper).props("score")).toBe(4);
    expect(rail(wrapper).props("card").favourite).toBe(true);
  });
});

// A removal made elsewhere reaches the lightbox with every id it removed,
// including pictures this sequence never held.
describe("Lightbox removal of pictures it does not hold", () => {
  it("changes nothing, and an undo of a delete made here still lands", async () => {
    const wrapper = await openOn(1, [1, 2, 3].map((id) => ({ id, tags: [] })));
    const order = () => strip(wrapper).props("items").map((item) => item.id);
    wrapper.vm.removePictures([2]);
    expect(wrapper.vm.removePictures([42])).toBe(true);
    await flush();
    expect(order()).toEqual([1, 3]);
    expect(wrapper.vm.currentPicture().id).toBe(1);

    useOperationStore().lastRestore = { ids: [2] };
    await flush();
    expect(order()).toEqual([1, 2, 3]);
    expect(wrapper.vm.currentPicture().id).toBe(2);
  });

  // Two deletes made elsewhere can arrive as one removal; undoing one of them
  // must not bring back the other, which is still in the Scrapheap.
  it("an undo of one of two removals arriving together brings back only its own", async () => {
    const wrapper = await openOn(1, [1, 2, 3, 4].map((id) => ({ id, tags: [] })));
    const order = () => strip(wrapper).props("items").map((item) => item.id);
    wrapper.vm.removePictures([2, 3]);
    await flush();
    expect(order()).toEqual([1, 4]);

    useOperationStore().lastRestore = { ids: [3] };
    await flush();
    expect(order()).toEqual([1, 3, 4]);
    expect(wrapper.vm.currentPicture().id).toBe(3);

    useOperationStore().lastRestore = { ids: [2] };
    await flush();
    expect(order()).toEqual([1, 2, 3, 4]);
    expect(wrapper.vm.currentPicture().id).toBe(2);
  });
});

describe("rapid filmstrip deletes", () => {
  it("steps twice before confirmation and restores a refused picture in place", async () => {
    const wrapper = await openOn(1, [1, 2, 3].map((id) => ({ id, tags: [] })));
    const order = () => strip(wrapper).props("items").map((item) => item.id);
    const clearFirst = wrapper.vm.previewDelete([1]);
    expect(wrapper.vm.currentPicture().id).toBe(2);
    const clearSecond = wrapper.vm.previewDelete(["2"]);
    await flush();
    expect(wrapper.vm.currentPicture().id).toBe(3);
    expect(order()).toEqual([3]);
    expect(wrapper.vm.previewDelete([3])).toBeUndefined();

    clearFirst();
    wrapper.vm.removePictures(["2"]);
    clearSecond();
    await flush();
    expect(order()).toEqual([1, 3]);
    expect(wrapper.vm.currentPicture().id).toBe(3);
    useOperationStore().lastRestore = { ids: [2] };
    await flush();
    expect(order()).toEqual([1, 2, 3]);
    expect(wrapper.vm.currentPicture().id).toBe(2);
  });

  it("returns to the displayed pick on Undo even when it was picked second", async () => {
    const wrapper = await openOn(2, [1, 2, 3].map((id) => ({ id, tags: [] })));
    const clear = wrapper.vm.previewDelete([1, 2]);
    expect(wrapper.vm.currentPicture().id).toBe(3);
    wrapper.vm.removePictures([1, 2]);
    clear();
    useOperationStore().lastRestore = { ids: [1, 2] };
    await flush();
    expect(wrapper.vm.currentPicture().id).toBe(2);
  });

  it("skips a pending leader when stepping or folding its stack", async () => {
    const wrapper = await openOn(
      2,
      [{ ...MEMBERS[0] }, { id: 9, tags: [] }],
      { initialExpandedStackIds: [5] },
    );
    const clear = wrapper.vm.previewDelete([2]);
    expect(wrapper.vm.currentPicture().id).toBe(3);
    const state = wrapper.vm.$.setupState;
    state.stepStack(-1);
    expect(wrapper.vm.currentPicture().id).toBe(4);
    await state.toggleFilmstripStackExpand(MEMBERS[2]);
    expect(wrapper.vm.currentPicture().id).toBe(4);
    expect(wrapper.vm.removePictures([2])).toBe(true);
    clear();
    await flush();
    expect(strip(wrapper).props("items").map((item) => item.id)).toEqual([3, 4, 9]);
  });
});

// Under the Random sort the grid lists every stack member on its own, so the
// filmstrip must too (#3822). The default folds them to the cover.
describe("Lightbox filmstrip and stack folding", () => {
  const members = [
    { id: 1, tags: [] },
    { ...MEMBERS[1] },
    { id: 9, tags: [] },
    { ...MEMBERS[0] },
    { ...MEMBERS[2] },
  ];
  const order = (wrapper) =>
    strip(wrapper)
      .props("items")
      .map((item) => item.id);

  it("shows every member, in the grid's order, when the grid does not fold", async () => {
    const wrapper = await openOn(3, members, { foldsStacks: false });
    expect(order(wrapper)).toEqual([1, 3, 9, 2, 4]);
  });

  it("folds a stack to one thumb by default", async () => {
    const wrapper = await openOn(1, members);
    expect(order(wrapper)).toHaveLength(3);
    expect(order(wrapper)).toEqual(expect.arrayContaining([1, 9]));
  });
});

describe("Lightbox after a move inside the stack", () => {
  it("stays on the moved picture when the grid repaints", async () => {
    const grid = [{ id: 1, tags: [] }, ...MEMBERS.map((m) => ({ ...m }))];
    const wrapper = await openOn(2, grid);
    const repaint = async () => {
      await wrapper.setProps({ allImages: grid.map((row) => ({ ...row })) });
      await flush();
      await flush();
    };
    // A heart replaces the grid's array, and the first one records the stack.
    await repaint();

    await wrapper.vm.moveStackMember(2, "later");
    await flush();
    await repaint();

    expect(rail(wrapper).props("card").id).toBe(2);
  });
});
