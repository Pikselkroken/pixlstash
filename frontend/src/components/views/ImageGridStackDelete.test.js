import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { isReactive, ref, toRaw } from "vue";
import { useSelectionStore } from "../../stores/useSelectionStore";
import { useSortStore } from "../../stores/useSortStore";
import { useGridStore } from "../../stores/useGridStore";
import { useOperationStore } from "../../stores/useOperationStore";
import { restPointerOn } from "../../testing/restingPointer.js";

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
  const view = leaders(person == null ? null : Number(person));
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

async function mountGrid(props = {}) {
  wrapper = mount(ImageGrid, {
    shallow: true,
    props: { backendUrl: "/api/v1", ...props },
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

describe("opening the selected stack", () => {
  it("opens it without reading the rows through their proxies", async () => {
    const grid = await mountGrid();
    let proxyReads = 0;
    for (const row of toRaw(wrapper.vm.allGridImages)) {
      const id = toRaw(row).id;
      Object.defineProperty(toRaw(row), "id", {
        enumerable: true,
        get() {
          if (isReactive(this)) proxyReads += 1;
          return id;
        },
      });
    }
    wrapper.vm.selectedImageIds = [1201];
    proxyReads = 0;

    grid.openSelectedStack();
    expect(proxyReads).toBe(0);

    await flushPromises();
    expect([...grid.expandedStackIds]).toEqual(["22"]);
    expect(shownIds()).toEqual(liveIds());
  });
});

describe("the cards when their place in the list shifts", () => {
  const card = (id) =>
    wrapper.element.querySelector(`.image-card[data-picture-id="${id}"]`);
  const drawnIds = () =>
    [...wrapper.element.querySelectorAll(".image-card")].map((el) =>
      Number(el.dataset.pictureId),
    );
  const toggle = async (grid) => {
    await grid.toggleStackExpand(
      wrapper.vm.allGridImages.find((img) => img.stack_id === 22),
    );
    await flushPromises();
  };
  const open = live;

  it("are kept when a stack opens and closes in front of them", async () => {
    const grid = await mountGrid();
    const before = [1300, 1201, 1100].map(card);

    await toggle(grid);
    expect(drawnIds()).toEqual(open().map((p) => p.id));
    expect([1300, 1201, 1100].map(card)).toEqual(before);
    expect(card(1100)).toBe(before[2]);

    await toggle(grid);
    expect(drawnIds()).toEqual([1300, 1201, 1100]);
    expect(card(1100)).toBe(before[2]);
  });

  it("keep the focus, with the keyboard cursor on the same picture", async () => {
    const grid = await mountGrid();
    document.body.append(wrapper.element);
    card(1100).focus();
    expect(grid.cursorIdx).toBe(2);

    await toggle(grid);
    expect(document.activeElement).toBe(card(1100));
    expect(grid.cursorIdx).toBe(open().length - 1);
    expect(card(1100).classList).toContain("image-card-cursor");

    // The cursor finds the card of any place after the shift.
    await toggle(grid);
    expect(grid.cursorIdx).toBe(2);
    await grid.focusGridCursor(1);
    expect(document.activeElement).toBe(card(1201));
    await grid.focusGridCursor(2);
    expect(document.activeElement).toBe(card(1100));
  });

  it("leave the cursor where it is when the focus is somewhere else", async () => {
    const grid = await mountGrid();
    document.body.append(wrapper.element);
    card(1100).focus();
    card(1100).blur();

    await toggle(grid);
    expect(grid.cursorIdx).toBe(2);
  });

  it("rate the picture under a pointer that stands still", async () => {
    const grid = await mountGrid();
    card(1100).dispatchEvent(new MouseEvent("mouseenter"));

    await toggle(grid);
    expect(wrapper.vm.allGridImages[grid.hoveredImageIdx].id).toBe(1100);

    card(1100).dispatchEvent(new MouseEvent("mouseleave"));
    expect(grid.hoveredImageIdx).toBe(null);
  });

  it("lose the pointer when a new order moves them from under it", async () => {
    const grid = await mountGrid();
    document.body.append(wrapper.element);
    const rows = (ids) => ids.map((id, idx) => ({ id, idx }));
    restPointerOn(card(1100));
    expect(grid.hoveredImageId).toBe(1100);

    wrapper.vm.allGridImages = rows([1100, 1300, 1201]);
    await flushPromises();
    expect(drawnIds()).toEqual([1100, 1300, 1201]);
    expect(grid.hoveredImageId).toBe(null);
  });

  it("are one each for a picture the list holds twice", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    await mountGrid();
    const rows = (ids) => ids.map((id, idx) => ({ id, idx }));

    wrapper.vm.allGridImages = rows([1300, 1100, 1300]);
    await flushPromises();
    expect(drawnIds()).toEqual([1300, 1100, 1300]);

    wrapper.vm.allGridImages = rows([1201, 1300, 1100, 1300, 1200]);
    await flushPromises();
    expect(drawnIds()).toEqual([1201, 1300, 1100, 1300, 1200]);
    expect(
      warn.mock.calls.some(([text]) => String(text).includes("Duplicate keys")),
    ).toBe(false);
  });

  const px = (value) => parseFloat(value) || 0;
  const packedIds = [1300, 1190, 1140, 1201, 1130, 1160, 1110, 1150];
  // Pictures of different widths, each with a face that fills it.
  const packedRows = (ids) =>
    ids.map((id, idx) => ({
      id,
      idx,
      width: 100 + (id % 100),
      height: 100,
      thumbnail: `/${id}`,
      faces: [{ id, frame_index: 0, bbox: [0, 0, 100 + (id % 100), 100] }],
    }));
  const mountPackedGrid = async (props) => {
    // jsdom lays nothing out: a box has the size its card was given.
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(
      function () {
        return px(this.closest(".image-card")?.style.width);
      },
    );
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockImplementation(
      function () {
        return px(this.style.height);
      },
    );
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
      width: 804,
    });
    useGridStore().thumbnailMode = "justified";
    await mountGrid(props);
  };

  it("draw their face boxes at the size the row gives them", async () => {
    useGridStore().showFaceBboxes = true;
    await mountPackedGrid();
    const widths = () =>
      drawnIds().map((id) => [
        px(card(id).style.width),
        px(card(id).querySelector(".face-bbox-overlay").style.width),
      ]);

    wrapper.vm.allGridImages = packedRows(packedIds);
    await flushPromises();
    const before = card(1140).style.width;
    // No card is added, so only the new sizes ask for new boxes.
    wrapper.vm.allGridImages = packedRows(packedIds.toSpliced(1, 1));
    await flushPromises();
    expect(card(1140).style.width).not.toBe(before);
    // The box covers the picture, which fills its card but for whole pixels.
    for (const [cardWidth, box] of widths()) {
      expect(Math.abs(box - cardWidth)).toBeLessThan(1);
    }
  });

  it("are drawn no more often with their face boxes on", async () => {
    const drawn = vi.fn();
    await mountPackedGrid({ onVnodeUpdated: drawn });
    const drawsFor = async (change) => {
      drawn.mockClear();
      change();
      await flushPromises();
      return drawn.mock.calls.length;
    };
    const draws = async (boxes) => {
      useGridStore().showFaceBboxes = boxes;
      wrapper.vm.allGridImages = packedRows(packedIds);
      await settle(1000);
      const cards = wrapper.vm.allGridImages;
      return {
        // The rows are packed again and every size stays.
        sameSizes: await drawsFor(() => {
          cards[2] = { ...cards[2], score: 4 };
        }),
        newSizes: await drawsFor(() => {
          wrapper.vm.allGridImages = packedRows(packedIds.toSpliced(1, 1));
        }),
      };
    };

    const boxesOff = await draws(false);
    expect(boxesOff.sameSizes).toBeGreaterThan(0);
    expect(await draws(true)).toEqual(boxesOff);
  });
});
