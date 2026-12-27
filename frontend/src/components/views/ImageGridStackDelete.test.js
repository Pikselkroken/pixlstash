import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { ref } from "vue";
import { useSelectionStore } from "../../stores/useSelectionStore";
import { useSortStore } from "../../stores/useSortStore";
import { useOperationStore } from "../../stores/useOperationStore";

const apiGet = vi.fn();
const apiPost = vi.fn();
const apiDelete = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref, computed } = await import("vue");
  return {
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
      patch: vi.fn(),
      put: vi.fn(),
      delete: (...args) => apiDelete(...args),
    },
    onSessionReset: () => () => {},
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated: ref(true),
    isReadOnly: computed(() => false),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext: ref({ scope: "ALL" }),
    setRequestClientId: vi.fn(),
    newOperationBatchId: vi.fn(() => `cli-${crypto.randomUUID()}`),
    operationBatchHeaders: (batchId) => ({
      headers: { "X-Operation-Batch-Id": batchId },
    }),
    API_BASE_URL: "/api/v1",
  };
});
vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});
vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({
    push: vi.fn(async () => {}),
    replace: vi.fn(async () => {}),
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";

// A small server: one stack, newest first, plus a loose picture each side.
let pictures;
function live() {
  return pictures.filter((p) => !p.deleted);
}
function stackMembers(stackId) {
  return live()
    .filter((p) => p.stack_id === stackId)
    .sort((a, b) => a.stack_position - b.stack_position || a.id - b.id);
}
// A person's view lists a stack by its first member tagged with that person.
function leaders(characterId = null) {
  const inView = (p) =>
    characterId == null || (p.characters ?? []).includes(characterId);
  const rows = [];
  for (const p of live().sort((a, b) => b.id - a.id)) {
    if (!inView(p)) continue;
    if (p.stack_id == null) {
      rows.push({ ...p });
      continue;
    }
    // The badge counts every live member, as `_enrich_stack_counts` does.
    const members = stackMembers(p.stack_id);
    if (members.filter(inView)[0].id !== p.id) continue;
    rows.push({ ...p, stack_count: members.length });
  }
  return rows;
}
function serve(url) {
  const path = String(url);
  const params = new URLSearchParams(path.split("?")[1]);
  const person = params.get("character_id");
  const everyone = person == null || person === "SCRAPHEAP";
  const view = leaders(everyone ? null : Number(person));
  if (path.startsWith("/pictures/count")) return { count: view.length };
  if (path.startsWith("/pictures/stream")) {
    const offset = Number(params.get("offset") || 0);
    const limit = Number(params.get("batch_limit") || 100);
    return { pictures: view.slice(offset, offset + limit) };
  }
  if (path.startsWith("/pictures?") && params.has("id")) {
    const ids = params.getAll("id");
    return view.filter((p) => ids.includes(String(p.id)));
  }
  const members = path.match(/^\/stacks\/(\d+)\/pictures/);
  if (members) return stackMembers(Number(members[1])).map((p) => ({ ...p }));
  const stack = path.match(/^\/stacks\/(\d+)$/);
  if (stack) {
    return {
      id: Number(stack[1]),
      picture_ids: stackMembers(Number(stack[1])).map((p) => p.id),
    };
  }
  return path.includes("/count") ? { count: 0 } : [];
}
// Like `normalize_stack_positions`: live members first, renumbered from 0.
function scrapheap(ids) {
  const gone = new Set(ids.map(Number));
  for (const p of pictures) if (gone.has(p.id)) p.deleted = true;
  const stacks = new Set(
    pictures.filter((p) => gone.has(p.id)).map((p) => p.stack_id),
  );
  for (const stackId of stacks) {
    if (stackId == null) continue;
    const all = pictures
      .filter((p) => p.stack_id === stackId)
      .sort(
        (a, b) =>
          Number(Boolean(a.deleted)) - Number(Boolean(b.deleted)) ||
          a.stack_position - b.stack_position ||
          a.id - b.id,
      );
    all.forEach((p, i) => {
      p.stack_position = i;
    });
  }
  return { deleted_count: gone.size };
}
// An undo gives each member back the position it had before the delete.
function undoTo(positions) {
  for (const p of pictures) {
    if (!positions.has(p.id)) continue;
    p.stack_position = positions.get(p.id);
    p.deleted = false;
  }
}

let wrapper;
// How long a stream read takes to answer. A read that is still out when the
// next delete lands answers with the stack as it was: that is the race.
let streamMs;

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: false });
  setActivePinia(createPinia());
  useSelectionStore().selectedCharacter = "ALL";
  useSortStore().selectedSort = "DATE";
  const stackIds = [1201, 1200, 1199, 1198, 1197, 1196, 1195, 1194, 1190];
  pictures = [
    { id: 1300, stack_id: null, stack_position: null, tags: [] },
    ...stackIds.map((id, i) => ({
      id,
      stack_id: 22,
      stack_position: i,
      tags: [],
    })),
    { id: 1100, stack_id: null, stack_position: null, tags: [] },
  ];
  streamMs = 700;
  apiGet.mockReset().mockImplementation((url) => {
    // The server answers at the moment it reads, then the reply takes time.
    const data = serve(url);
    if (!String(url).includes("/pictures/stream")) {
      return Promise.resolve({ data });
    }
    return new Promise((resolve) =>
      setTimeout(() => resolve({ data }), streamMs),
    );
  });
  apiPost.mockReset().mockResolvedValue({ data: {} });
  apiDelete
    .mockReset()
    .mockImplementation((url, config) =>
      Promise.resolve({ data: scrapheap(config.data.picture_ids) }),
    );
});

afterEach(() => {
  wrapper?.unmount();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

async function mountGrid() {
  wrapper = mount(ImageGrid, {
    shallow: true,
    props: { backendUrl: "/api/v1" },
    global: {
      stubs: { "v-icon": true, "v-snackbar": true },
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
  });
  await vi.advanceTimersByTimeAsync(2000);
  await flushPromises();
  const grid = wrapper.vm.$.setupState;
  grid.visibleStart = 0;
  grid.visibleEnd = 50;
  return grid;
}

async function deleteOne(id) {
  wrapper.vm.selectedImageIds = [id];
  await wrapper.vm.deleteSelected();
  await flushPromises();
}

async function settle(ms) {
  await vi.advanceTimersByTimeAsync(ms);
  await flushPromises();
}

// The tiles a person sees as pictures: a ghost is a removed picture fading out.
function shownIds() {
  const ghosts = new Set(useOperationStore().ghostPictureIds.map(String));
  return wrapper.vm.allGridImages
    .map((img) => String(img?.id))
    .filter((id) => !ghosts.has(id));
}

function liveIds() {
  return live()
    .sort((a, b) => b.id - a.id)
    .map((p) => String(p.id));
}

describe("deleting pictures from a stack", () => {
  it("keeps an open stack's other pictures on screen, one delete at a time", async () => {
    const grid = await mountGrid();
    const header = wrapper.vm.allGridImages.find((img) => img.stack_id === 22);
    await grid.toggleStackExpand(header);
    await flushPromises();

    // About 1.5 s apart, as a person deletes from the context menu.
    for (const id of [1201, 1200, 1199, 1198, 1197, 1196, 1195]) {
      await deleteOne(id);
      await settle(1500);
      expect([...shownIds()].sort()).toEqual([...liveIds()].sort());
    }
    await settle(5000);
    expect(shownIds()).toEqual(["1300", "1194", "1190", "1100"]);
    expect([...grid.expandedStackIds]).toEqual(["22"]);

    // From two pictures to one, the stack folds into a single tile.
    await deleteOne(1194);
    await settle(5000);
    expect(shownIds()).toEqual(["1300", "1190", "1100"]);
    expect([...grid.expandedStackIds]).toEqual([]);
  }, 30000);

  it("puts an undone cover back first in its open stack", async () => {
    const grid = await mountGrid();
    const header = wrapper.vm.allGridImages.find((img) => img.stack_id === 22);
    await grid.toggleStackExpand(header);
    await flushPromises();
    const opened = shownIds();
    const steps = [];
    for (const id of [1201, 1200]) {
      steps.push([id, new Map(live().map((p) => [p.id, p.stack_position]))]);
      await deleteOne(id);
      // Past the undo window: the ghost is gone from the grid.
      await settle(20000);
    }

    for (const [id, positions] of steps.reverse()) {
      undoTo(positions);
      await wrapper.vm.insertGridImagesById([id], { highlight: false });
      await settle(5000);
      expect(shownIds()).toEqual(liveIds());
    }
    expect(shownIds()).toEqual(opened);
    const badges = wrapper.vm.allGridImages
      .filter((img) => img.stack_id === 22 && img.stackCount)
      .map((img) => [String(img.id), img.stackCount]);
    expect(badges).toEqual([["1201", 9]]);
  }, 30000);

  it("still removes a whole folded stack when its tile is deleted", async () => {
    await mountGrid();
    expect(shownIds()).toEqual(["1300", "1201", "1100"]);

    await deleteOne(1201);
    await settle(5000);
    expect(liveIds()).toEqual(["1300", "1100"]);
    expect(shownIds()).toEqual(["1300", "1100"]);
  });

  it("drops a stack from a person's view when its only picture of that person leaves", async () => {
    // Only the cover shows person 5. The open stack still lists every member.
    for (const p of pictures) p.characters = p.stack_id == null ? [5] : [];
    pictures.find((p) => p.id === 1201).characters = [5];
    useSelectionStore().selectedCharacter = 5;
    const grid = await mountGrid();
    expect(shownIds()).toEqual(["1300", "1201", "1100"]);
    const header = wrapper.vm.allGridImages.find((img) => img.stack_id === 22);
    await grid.toggleStackExpand(header);
    await flushPromises();
    expect(shownIds()).toHaveLength(11);

    pictures.find((p) => p.id === 1201).characters = [];
    grid.handleRemoveFromCharacter({ pictureIds: [1201], characterId: 5 });
    await settle(5000);
    expect(leaders(5).map((p) => String(p.id))).toEqual(["1300", "1100"]);
    expect(shownIds()).toEqual(["1300", "1100"]);
  });

  it("drops a stack from a person's view when its only picture of that person is deleted", async () => {
    // Only a picture inside the stack shows person 5, so it is the stack's row
    // in that view although it is not the cover.
    for (const p of pictures) p.characters = p.stack_id == null ? [5] : [];
    pictures.find((p) => p.id === 1199).characters = [5];
    useSelectionStore().selectedCharacter = 5;
    const grid = await mountGrid();
    expect(shownIds()).toEqual(["1300", "1199", "1100"]);
    const header = wrapper.vm.allGridImages.find((img) => img.stack_id === 22);
    await grid.toggleStackExpand(header);
    await flushPromises();
    expect(shownIds()).toHaveLength(11);

    await deleteOne(1199);
    // Past the undo window: the ghost is gone from the grid.
    await settle(20000);
    expect(leaders(5).map((p) => String(p.id))).toEqual(["1300", "1100"]);
    expect(shownIds()).toEqual(["1300", "1100"]);
  }, 30000);
});

// The cursor is a grid index, and the tiles after a removed one move up. Enter
// and the arrow keys then acted on a neighbour of the picture with the ring.
describe("the keyboard cursor when other pictures leave the grid", () => {
  const cursorId = (grid) =>
    String(wrapper.vm.allGridImages[grid.cursorIdx]?.id);
  const indexOf = (id) =>
    wrapper.vm.allGridImages.findIndex((img) => Number(img?.id) === id);
  const cardIds = (selector) =>
    wrapper.findAll(selector).map((card) => card.attributes("data-picture-id"));

  beforeEach(() => {
    pictures.push(
      { id: 1050, stack_id: null, stack_position: null, tags: [] },
      { id: 1000, stack_id: null, stack_position: null, tags: [] },
    );
  });

  it("stays on its picture when a deleted tile before it goes", async () => {
    const grid = await mountGrid();
    await deleteOne(1300);
    grid.cursorIdx = indexOf(1100);
    // Past the undo window: the ghost is gone from the grid.
    await settle(20000);
    expect(wrapper.vm.allGridImages.map((img) => String(img.id))).toEqual([
      "1201",
      "1100",
      "1050",
      "1000",
    ]);
    expect(cursorId(grid)).toBe("1100");
  });

  it("stays on a picture inside an open stack too", async () => {
    const grid = await mountGrid();
    const header = wrapper.vm.allGridImages.find((img) => img.stack_id === 22);
    await grid.toggleStackExpand(header);
    await flushPromises();
    await deleteOne(1300);
    grid.cursorIdx = indexOf(1198);
    await settle(20000);
    expect(indexOf(1300)).toBe(-1);
    expect(cursorId(grid)).toBe("1198");
  });

  it("goes to the next picture when its own leaves an open stack", async () => {
    const grid = await mountGrid();
    const header = wrapper.vm.allGridImages.find((img) => img.stack_id === 22);
    await grid.toggleStackExpand(header);
    await flushPromises();
    grid.cursorIdx = indexOf(1198);
    // Deleted in another window: no undo, so no ghost here.
    scrapheap([1198]);
    grid.removeImagesById([1198], { leftLibrary: true });
    await settle(5000);
    expect(indexOf(1198)).toBe(-1);
    expect(cursorId(grid)).toBe("1197");
  });

  // A deleted cover keeps its tile, and stays its stack's card, while the undo
  // is on offer. Keys do nothing on that tile, and it is no tab stop.
  it.each([
    [
      "from a picture's stack tab",
      (grid) =>
        grid.toggleStackExpand(wrapper.vm.allGridImages[indexOf(1198)]),
    ],
    ["with Collapse all stacks", (grid) => grid.collapseAllStacks()],
  ])(
    "passes a deleted cover when its stack is closed %s",
    async (_, close) => {
      const grid = await mountGrid();
      const header = wrapper.vm.allGridImages.find((i) => i.stack_id === 22);
      await grid.toggleStackExpand(header);
      await flushPromises();
      await deleteOne(1201);
      grid.cursorIdx = indexOf(1198);
      await close(grid);
      await flushPromises();
      expect(useOperationStore().ghostPictureIds.map(String)).toEqual(["1201"]);
      expect(cardIds(".image-card")).toEqual([
        "1300",
        "1201",
        "1100",
        "1050",
        "1000",
      ]);
      expect(cardIds(".image-card-cursor")).toEqual(["1100"]);
      expect(cardIds('.image-card[tabindex="0"]')).toEqual(["1100"]);
      // Past the undo window: the next picture is the stack's card.
      await settle(20000);
      expect(shownIds()).toEqual(["1300", "1200", "1100", "1050", "1000"]);
      expect(cursorId(grid)).toBe("1100");
    },
    30000,
  );

  it("passes a deleted neighbour when its own picture leaves", async () => {
    const grid = await mountGrid();
    await deleteOne(1050);
    grid.cursorIdx = indexOf(1100);
    // Deleted in another window: no undo, so no ghost here.
    scrapheap([1100]);
    grid.removeImagesById([1100], { leftLibrary: true });
    await flushPromises();
    expect(useOperationStore().ghostPictureIds.map(String)).toEqual(["1050"]);
    expect(cardIds(".image-card-cursor")).toEqual(["1000"]);
    expect(cardIds('.image-card[tabindex="0"]')).toEqual(["1000"]);
  });

  it("stays on its picture when a new rating reorders its likeness group", async () => {
    useSortStore().selectedSort = "LIKENESS_GROUPS";
    const group = [1100, 1050, 1000].map((id) => ({ id, stack_index: 0 }));
    apiGet.mockImplementation(async (url) => {
      const path = String(url);
      if (path.startsWith("/pictures/likeness-groups")) return { data: group };
      if (path.startsWith("/pictures/1000/metadata"))
        return { data: { id: 1000, score: 5 } };
      return { data: serve(url) };
    });
    const grid = await mountGrid();
    grid.cursorIdx = indexOf(1100);
    await grid.refreshGridImage(1000, { force: true });
    expect(indexOf(1000)).toBe(0);
    expect(cursorId(grid)).toBe("1100");
  });

  it.each([
    ["removed from a person", { selectedCharacter: 5 }],
    ["removed from a set", { selectedSet: 7, selectedSetIds: [7] }],
    ["restored from the Scrapheap", { selectedCharacter: "SCRAPHEAP" }],
  ])("stays on its picture when another is %s", async (_, view) => {
    Object.assign(useSelectionStore(), view);
    for (const p of pictures) p.characters = [5];
    const leave = async () => {
      pictures = pictures.filter((p) => p.id !== 1300);
      return { data: {} };
    };
    apiDelete.mockImplementation(leave);
    apiPost.mockImplementation(leave);
    const grid = await mountGrid();
    expect(indexOf(1300)).toBe(0);
    wrapper.vm.selectedImageIds = [1300];
    grid.cursorIdx = indexOf(1100);
    // Every read takes a moment, so the grid is drawn before it is read again.
    const answer = apiGet.getMockImplementation();
    apiGet.mockImplementation(async (url) => {
      await new Promise((resolve) => setTimeout(resolve, 300));
      return answer(url);
    });
    const done = grid.removeFromGroup();
    await flushPromises();
    // The ring and the tab stop are on the picture that Enter opens.
    expect(indexOf(1300)).toBe(-1);
    expect(cursorId(grid)).toBe("1100");
    expect(cardIds(".image-card-cursor")).toEqual(["1100"]);
    expect(cardIds('.image-card[tabindex="0"]')).toEqual(["1100"]);
    await settle(5000);
    await done;
    expect(indexOf(1300)).toBe(-1);
    expect(cursorId(grid)).toBe("1100");
  });
});
