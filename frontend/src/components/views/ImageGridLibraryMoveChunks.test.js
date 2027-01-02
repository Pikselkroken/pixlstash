import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { ref } from "vue";
import { useSelectionStore } from "../../stores/useSelectionStore";
import { useSortStore } from "../../stores/useSortStore";
import { useOperationStore } from "../../stores/useOperationStore";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useWsStore } from "../../stores/useWsStore";

const apiGet = vi.fn();
const apiPost = vi.fn();
const apiDelete = vi.fn();
const resetHandlers = vi.hoisted(() => new Set());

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
    onSessionReset: (handler) => {
      resetHandlers.add(handler);
      return () => resetHandlers.delete(handler);
    },
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(), checkSession: vi.fn(),
    isAuthenticated: ref(true), isReadOnly: computed(() => false),
    login: vi.fn(), logout: vi.fn(),
    sessionContext: ref({ scope: "ALL" }),
    setRequestClientId: vi.fn(),
    newOperationBatchId: vi.fn(() => `cli-${crypto.randomUUID()}`),
    operationBatchHeaders: (batchId) => ({ headers: { "X-Operation-Batch-Id": batchId } }),
    API_BASE_URL: "/api/v1",
  };
});
vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});
vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({ push: vi.fn(async () => {}), replace: vi.fn(async () => {}), currentRoute: ref({ query: {} }) }),
}));

import ImageGrid from "./ImageGrid.vue";

const library = { uuid: "archive", name: "Archive" };
const ids = Array.from({ length: 1001 }, (_, i) => i + 1);
let wrapper;

beforeEach(() => {
  resetHandlers.clear();
  setActivePinia(createPinia());
  useSelectionStore().selectedCharacter = "ALL";
  useSortStore().selectedSort = "DATE";
  apiGet.mockReset().mockImplementation((url) => Promise.resolve({
    data: String(url).includes("/count") ? { count: 0 } : [],
  }));
  apiPost.mockReset().mockImplementation((url, body) => Promise.resolve({
    data: url === "/pictures/move-to-library"
      ? { moved: body.picture_ids, moved_count: body.picture_ids.length }
      : {},
  }));
  apiDelete.mockReset().mockResolvedValue({ data: {} });
});

afterEach(() => {
  wrapper?.unmount();
  vi.restoreAllMocks();
});

async function prepareGrid(stubs = {}) {
  wrapper = mount(ImageGrid, {
    shallow: true,
    props: { backendUrl: "/api/v1" },
    global: {
      stubs: { "v-icon": true, "v-snackbar": true, ...stubs },
      config: { compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") } },
    },
  });
  await flushPromises();
  const pictures = ids.map((id) => ({ id, stack_id: null, tags: [] }));
  wrapper.vm.allGridImages = pictures;
  wrapper.vm.$.setupState.lastFetchedGridImages = pictures;
  wrapper.vm.selectedImageIds = [...ids];
  apiGet.mockClear();
}

describe("a move spanning multiple requests", () => {
  it("refreshes unverifiable source outcomes without treating them as confirmed moves", async () => {
    await prepareGrid();
    wrapper.vm.selectedImageIds = [1, 2];
    apiPost.mockResolvedValue({ data: {
      moved: [1], moved_count: 1, copied_source_unknown: [2],
    } });

    await wrapper.vm.$.setupState.moveSelectedToLibrary(library);

    expect(wrapper.vm.selectedImageIds).toEqual([2]);
    expect(useOperationStore().ghostPictureIds).toEqual([1]);
    expect(wrapper.vm.allGridImages.some((picture) => picture.id === 2)).toBe(true);
    expect(wrapper.emitted("refresh-sidebar")).toBeTruthy();
    await vi.waitFor(() => expect(
      apiGet.mock.calls.some(([url]) => String(url).includes("/pictures/stream")),
    ).toBe(true), { timeout: 2500 });
  });

  it("retains tiles and selection for copies whose sources stayed live", async () => {
    await prepareGrid();
    wrapper.vm.selectedImageIds = [1, 2, 3];
    apiPost.mockResolvedValue({ data: {
      moved: [1], moved_count: 1,
      copied_but_locked: [2], copied_but_not_moved: [3],
    } });

    await wrapper.vm.$.setupState.moveSelectedToLibrary(library);

    expect(wrapper.vm.selectedImageIds).toEqual([2, 3]);
    // The moved tile is held as an undo ghost; the retained copies stay live.
    const ghosts = useOperationStore().ghostPictureIds;
    expect(ghosts).toEqual([1]);
    expect(wrapper.vm.allGridImages.filter((picture) => !ghosts.includes(picture.id))
      .map((picture) => picture.id)).toEqual(ids.slice(1));
  });

  it("uses one gesture id for every chunk, and a new id for the next gesture", async () => {
    await prepareGrid();
    await wrapper.vm.$.setupState.moveSelectedToLibrary(library);
    const requests = apiPost.mock.calls.filter(([url]) => url === "/pictures/move-to-library");
    expect(requests.map(([, body]) => body.picture_ids.length)).toEqual([1000, 1]);
    const batchIds = requests.map(([, , config]) => config.headers["X-Operation-Batch-Id"]);
    expect(batchIds[0]).toMatch(/^cli-/);
    expect(batchIds[1]).toBe(batchIds[0]);

    wrapper.vm.selectedImageIds = [1002];
    await wrapper.vm.$.setupState.moveSelectedToLibrary(library);
    expect(apiPost.mock.calls.at(-1)[2].headers["X-Operation-Batch-Id"]).not.toBe(batchIds[0]);
  });

  it("removes confirmed successes and refreshes after a later chunk fails", async () => {
    await prepareGrid();
    vi.spyOn(console, "error").mockImplementation(() => {});
    apiPost.mockReset()
      .mockResolvedValueOnce({ data: { moved: ids.slice(0, 1000), moved_count: 1000 } })
      .mockRejectedValueOnce(new Error("Library is busy"));
    await wrapper.vm.$.setupState.moveSelectedToLibrary(library);

    expect(wrapper.vm.selectedImageIds).toEqual([1001]);
    expect(wrapper.vm.allGridImages.map((picture) => picture.id)).toEqual([1001]);
    expect(wrapper.emitted("refresh-sidebar")).toBeTruthy();
    // Let the debounced grid reload run and confirm that it reads server state.
    await vi.waitFor(() => expect(
      apiGet.mock.calls.some(([url]) => String(url).includes("/pictures/stream")),
      JSON.stringify(apiGet.mock.calls.map(([url]) => url)),
    ).toBe(true), { timeout: 2500 });
  });
});

describe("a delete spanning multiple requests", () => {
  // Undo reverts one batch, so every chunk of one selection must share it.
  it("uses one gesture id for every chunk", async () => {
    await prepareGrid();
    await wrapper.vm.deleteSelected();
    const batchIds = apiDelete.mock.calls.map(
      ([, config]) => config.headers?.["X-Operation-Batch-Id"],
    );
    expect(batchIds).toHaveLength(2);
    expect(batchIds[0]).toMatch(/^cli-/);
    expect(batchIds[1]).toBe(batchIds[0]);
  });

  // This tab ignores its own `removed` echo, so only a re-read on failure
  // drops the chunks that already committed.
  it("re-reads the grid and the sidebar after a later chunk fails", async () => {
    await prepareGrid();
    vi.spyOn(console, "error").mockImplementation(() => {});
    apiDelete
      .mockReset()
      .mockResolvedValueOnce({ data: { deleted_count: 999, skipped_locked: [5] } })
      .mockRejectedValueOnce(new Error("Library is busy"));

    await wrapper.vm.deleteSelected();

    expect(
      apiDelete.mock.calls.map(([, config]) => config.data.picture_ids.length),
    ).toEqual([1000, 1]);
    // The first chunk's deleted pictures leave the grid and the selection;
    // the locked one it skipped stays, as does the failed chunk's.
    expect(wrapper.vm.selectedImageIds).toEqual([5, 1001]);
    expect(wrapper.vm.allGridImages.map((picture) => picture.id)).toEqual([5, 1001]);
    expect(
      useNoticeStore().notices.find((n) => n.key === "pictures-delete"),
    ).toMatchObject({ level: "error" });
    expect(wrapper.emitted("refresh-sidebar")).toBeTruthy();
    await vi.waitFor(
      () =>
        expect(
          apiGet.mock.calls.some(([url]) =>
            String(url).includes("/pictures/stream"),
          ),
        ).toBe(true),
      { timeout: 2500 },
    );
  });
});

describe("a rotate spanning multiple requests", () => {
  // `applyRotatedCards` waits for the new bitmap, and jsdom never loads one.
  const RealImage = globalThis.Image;
  beforeEach(() => {
    globalThis.Image = class {
      set src(_url) {
        queueMicrotask(() => this.onload?.());
      }
      decode() {
        return Promise.resolve();
      }
    };
  });
  afterEach(() => {
    globalThis.Image = RealImage;
  });

  function answerRotates(answer) {
    apiPost.mockImplementation(async (url, body) => ({
      data:
        url === "/pictures/rotate"
          ? answer(body.picture_ids)
          : url === "/pictures/thumbnails"
            ? Object.fromEntries(
                body.ids.map((id) => [id, { thumbnail: `/t/${id}.webp?v=o6` }]),
              )
            : {},
    }));
  }
  const rotateCalls = () =>
    apiPost.mock.calls.filter(([url]) => url === "/pictures/rotate");
  const turnedCards = () =>
    wrapper.vm.allGridImages.filter((p) => p.thumbnail?.endsWith("?v=o6"))
      .length;

  it("fits the server's limit, under one gesture id, and turns every card", async () => {
    await prepareGrid();
    wrapper.vm.selectedImageIds = ids.slice(0, 450);
    const note = vi.spyOn(useOperationStore(), "noteNextReceipt");
    answerRotates(([first, ...rest]) => ({
      rotated_picture_ids: rest,
      unsupported_picture_ids: [first],
      skipped_picture_ids: [],
    }));

    await wrapper.vm.rotateSelectedPictures("cw");

    expect(rotateCalls().map(([, body]) => body.picture_ids.length)).toEqual([
      200, 200, 50,
    ]);
    const batchIds = rotateCalls().map(
      ([, , config]) => config.headers["X-Operation-Batch-Id"],
    );
    expect(batchIds[0]).toMatch(/^cli-/);
    expect(new Set(batchIds).size).toBe(1);
    // One receipt counts what all three requests left alone.
    expect(note).toHaveBeenCalledTimes(1);
    expect(note.mock.calls[0][1]).toContain("3 left as they are");
    // The batch lets the note reach a pill an early request already raised.
    expect(note.mock.calls[0][2]).toBe(batchIds[0]);
    expect(turnedCards()).toBe(447);
    expect(wrapper.vm.rotatingIconFor({ id: 450 })).toBeNull();
  });

  it("says how many were turned when a later request fails", async () => {
    await prepareGrid();
    vi.spyOn(console, "error").mockImplementation(() => {});
    wrapper.vm.selectedImageIds = ids.slice(0, 450);
    answerRotates((chunk) => {
      if (chunk.includes(201)) throw new Error("Library is busy");
      return { rotated_picture_ids: chunk };
    });

    await wrapper.vm.rotateSelectedPictures("cw");

    expect(rotateCalls()).toHaveLength(2);
    expect(turnedCards()).toBe(200);
    expect(
      useNoticeStore().notices.find((n) => n.key === "rotate-pictures"),
    ).toMatchObject({
      level: "error",
      text: "Rotated only 200 of 450 pictures. Library is busy",
    });
    expect(wrapper.vm.rotatingIconFor({ id: 450 })).toBeNull();
  });
});

describe("object detection spanning multiple requests", () => {
  const lightbox = {
    template: "<div />",
    methods: {
      showSegmentation() {},
      segmentationFinished: (ids) => finished.push(ids),
    },
  };
  const finished = [];
  const detectCalls = () =>
    apiPost.mock.calls.filter(([url]) => url === "/pictures/detect");

  it("fits the server's limit and covers the whole selection", async () => {
    await prepareGrid({ Lightbox: lightbox });
    await wrapper.vm.$.setupState.confirmSegment();
    expect(detectCalls().map(([, body]) => body.picture_ids.length)).toEqual([
      1000, 1,
    ]);
    expect(useNoticeStore().notices).toEqual([]);
  });

  it("tells the lightbox of every run when two finish at once", async () => {
    await prepareGrid({ Lightbox: lightbox });
    const wsStore = useWsStore();
    wsStore.wsDetectionUpdate = { key: 1, pictureIds: [7] };
    wsStore.wsDetectionUpdate = { key: 2, pictureIds: [8] };
    expect(finished).toEqual([[7], [8]]);
  });

  it("says so when a request fails", async () => {
    await prepareGrid({ Lightbox: lightbox });
    vi.spyOn(console, "error").mockImplementation(() => {});
    apiPost
      .mockReset()
      .mockResolvedValueOnce({ data: {} })
      .mockRejectedValueOnce(new Error("Library is busy"));
    await wrapper.vm.$.setupState.confirmSegment();
    expect(
      useNoticeStore().notices.find((n) => n.key === "detect-objects"),
    ).toMatchObject({
      level: "error",
      text: "Object detection started for only 1,000 of 1,001 pictures. Library is busy",
    });
  });
});

describe("the Random sort (#3822)", () => {
  // Picking Random again changes only the seed, and the grid must reload.
  it("reloads the grid with the new seed when Random shuffles again", async () => {
    await prepareGrid();
    const sortStore = useSortStore();
    sortStore.selectedSort = "RANDOM";
    await flushPromises();
    apiGet.mockClear();
    vi.spyOn(Math, "random").mockReturnValue(0.5);

    sortStore.reshuffleRandom();

    await vi.waitFor(() =>
      expect(
        apiGet.mock.calls.some(([url]) =>
          String(url).includes(`sort_seed=${2 ** 30}`),
        ),
      ).toBe(true),
    );
  });

  // The grid lists every stack member as its own tile, so deleting one tile
  // deletes that picture, not its whole stack.
  it("deletes only the selected stack member", async () => {
    await prepareGrid();
    const grid = wrapper.vm.$.setupState;
    const pictures = [
      { id: 1, stack_id: 7, stack_position: 0, tags: [] },
      { id: 2, stack_id: 7, stack_position: 1, tags: [] },
      { id: 3, stack_id: null, tags: [] },
    ];
    wrapper.vm.allGridImages = pictures;
    grid.lastFetchedGridImages = pictures;
    grid.loadFoldsStacks = false;
    wrapper.vm.selectedImageIds = [2];
    apiGet.mockImplementation((url) =>
      Promise.resolve({
        data: String(url).endsWith("/stacks/7") ? { id: 7, picture_ids: [1, 2] } : [],
      }),
    );

    await wrapper.vm.deleteSelected();

    expect(apiDelete.mock.calls.map(([, config]) => config.data.picture_ids)).toEqual([[2]]);
  });
});

describe("a ghost window seen from the Scrapheap view", () => {
  // A redo of a move to the Scrapheap ghosts the pictures it moved, wherever
  // the user is. In the Scrapheap view those pictures have just arrived, so
  // closing the window must not take their tiles away. Reported bug: after
  // Ctrl+Y there, the two pictures vanished from the Scrapheap a few seconds
  // later although they were in it.
  it("keeps the tiles when the window closes", async () => {
    useSelectionStore().selectedCharacter = "SCRAPHEAP";
    await prepareGrid();
    const operationStore = useOperationStore();
    expect(operationStore.markGhosted([1, 2])).toBe(true);
    // A newer ghost set closes the older window, which hands [1, 2] over.
    expect(operationStore.markGhosted([3])).toBe(true);
    await flushPromises();

    expect(operationStore.collapsingPictureIds).toEqual([]);
    const shown = wrapper.vm.allGridImages.map((picture) => picture.id);
    expect(shown.slice(0, 3)).toEqual([1, 2, 3]);
  });
});

describe("removing a selection from the open set", () => {
  async function openSet() {
    await prepareGrid();
    const selection = useSelectionStore();
    selection.selectedCharacter = null;
    selection.selectedSet = 5;
    await flushPromises();
    wrapper.vm.allGridImages = [
      { id: 1, stack_id: 7, stack_position: 0, stack_count: 2, tags: [] },
    ];
    wrapper.vm.selectedImageIds = [1];
    return wrapper.vm.$.setupState;
  }

  it("takes a stack out of that set when another set is opened meanwhile", async () => {
    const grid = await openSet();
    const stack = Promise.withResolvers();
    apiGet.mockImplementation((url) =>
      String(url).endsWith("/stacks/7")
        ? stack.promise
        : Promise.resolve({ data: [] }),
    );

    const removing = grid.removeFromGroup();
    useSelectionStore().selectedSet = 6;
    stack.resolve({ data: { id: 7, picture_ids: [1, 2] } });
    await removing;

    expect(apiDelete.mock.calls.map(([url]) => url)).toEqual([
      "/picture_sets/5/members/1",
      "/picture_sets/5/members/2",
    ]);
  });

  it("reports a refused removal, but not a picture that had already left", async () => {
    const grid = await openSet();
    vi.spyOn(console, "error").mockImplementation(() => {});
    wrapper.vm.allGridImages = [{ id: 1, stack_id: null, tags: [] }];
    const notice = () =>
      useNoticeStore().notices.find((n) => n.key === "set-remove-pictures");

    apiDelete.mockRejectedValue({ response: { status: 404 } });
    await grid.removeFromGroup();
    expect(apiDelete).toHaveBeenCalledTimes(1);
    expect(notice()).toBeUndefined();

    // The grid is read again only once the other removals have ended too.
    wrapper.vm.allGridImages = [1, 2].map((id) => ({ id, stack_id: null, tags: [] }));
    wrapper.vm.selectedImageIds = [1, 2];
    const second = Promise.withResolvers();
    apiDelete
      .mockRejectedValueOnce({ response: { status: 503 } })
      .mockReturnValueOnce(second.promise);
    const removing = grid.removeFromGroup();
    await flushPromises();
    expect(wrapper.vm.selectedImageIds).toEqual([1, 2]);

    second.resolve({ data: {} });
    await removing;
    expect(notice()).toMatchObject({ level: "error" });
    expect(wrapper.vm.selectedImageIds).toEqual([]);
  });

  it("still takes a picture that left the set out of its open stack when another is refused", async () => {
    const grid = await openSet();
    vi.spyOn(console, "error").mockImplementation(() => {});
    wrapper.vm.allGridImages = [
      { id: 1, stack_id: 7, stack_position: 0, stack_count: 2, tags: [] },
      { id: 3, stack_id: null, tags: [] },
    ];
    grid.expandedStackIds = new Set(["7"]);
    wrapper.vm.selectedImageIds = [1, 3];
    apiDelete.mockImplementation((url) =>
      url === "/picture_sets/5/members/3"
        ? Promise.reject({ response: { status: 503 } })
        : Promise.resolve({ data: {} }),
    );

    await grid.removeFromGroup();

    const stackCalls = apiDelete.mock.calls.filter(([url]) => url === "/stacks/7/members");
    expect(stackCalls).toEqual([
      ["/stacks/7/members", expect.objectContaining({ data: { picture_ids: [1] } })],
    ]);
    expect(
      useNoticeStore().notices.find((n) => n.key === "set-remove-pictures"),
    ).toMatchObject({ level: "error" });
  });

  // The answer can come after another view was opened.
  describe.each([
    ["a set", { selectedSet: 5 }, apiDelete],
    ["a person", { selectedCharacter: 4 }, apiDelete],
    ["the Scrapheap", { selectedCharacter: "SCRAPHEAP" }, apiPost],
  ])("while %s has not answered", (_name, view, request) => {
    const tiles = (...shown) => shown.map((id) => ({ id, stack_id: null, tags: [] }));
    const state = () => ({
      shown: wrapper.vm.allGridImages.map((picture) => picture.id),
      selected: wrapper.vm.selectedImageIds,
      anchor: wrapper.vm.$.setupState.lastSelectedImageId,
    });
    const sidebarReads = () => (wrapper.emitted("refresh-sidebar") ?? []).length;

    async function open(place, pictures, selected) {
      Object.assign(
        useSelectionStore(),
        { selectedSet: null, selectedCharacter: null },
        place,
      );
      await flushPromises();
      wrapper.vm.allGridImages = tiles(...pictures);
      wrapper.vm.selectedImageIds = [selected];
      wrapper.vm.$.setupState.lastSelectedImageId = selected;
    }

    async function removeHeld() {
      const grid = await openSet();
      await open(view, [1, 2], 1);
      const held = Promise.withResolvers();
      request.mockClear().mockReturnValueOnce(held.promise);
      void grid.removeFromGroup();
      await flushPromises();
      expect(request).toHaveBeenCalledTimes(1);
      return held;
    }

    it("leaves the pictures and the selection of a view opened meanwhile", async () => {
      const held = await removeHeld();
      await open({ selectedSet: 6 }, [1, 3], 3);
      const reads = sidebarReads();

      held.resolve({ data: {} });
      await flushPromises();

      expect(state()).toEqual({ shown: [1, 3], selected: [3], anchor: 3 });
      expect(sidebarReads()).toBe(reads + 1);
    });

    it("takes the picture off the grid when that view is still open", async () => {
      const held = await removeHeld();
      const reads = sidebarReads();

      held.resolve({ data: {} });
      await flushPromises();

      expect(state()).toEqual({ shown: [2], selected: [], anchor: null });
      expect(sidebarReads()).toBe(reads + 1);
    });
  });

  // The server undoes a whole batch, and only the newest one. Without a shared
  // id each picture was its own undo step.
  const batchIds = () =>
    apiDelete.mock.calls.map(([, config]) => config.headers["X-Operation-Batch-Id"]);

  it("sends every request of one removal under one undo id", async () => {
    const grid = await openSet();
    wrapper.vm.allGridImages = [
      { id: 1, stack_id: 7, stack_position: 0, stack_count: 2, tags: [] },
      { id: 3, stack_id: null, tags: [] },
    ];
    grid.expandedStackIds = new Set(["7"]);
    wrapper.vm.selectedImageIds = [1, 3];

    await grid.removeFromGroup();

    expect(apiDelete.mock.calls.map(([url]) => url)).toEqual([
      "/picture_sets/5/members/1",
      "/picture_sets/5/members/3",
      "/stacks/7/members",
    ]);
    expect(batchIds()[0]).toMatch(/^cli-/);
    expect(new Set(batchIds()).size).toBe(1);
  });

  it("removes pictures and faces from a person under one undo id", async () => {
    const grid = await openSet();
    const selection = useSelectionStore();
    selection.selectedSet = null;
    selection.selectedCharacter = 4;
    await flushPromises();
    wrapper.vm.selectedImageIds = [1];
    grid.selectedFaceIds = [{ imageId: 2, faceIdx: 0, faceId: 90 }];

    await grid.removeFromGroup();
    await flushPromises();

    expect(apiDelete.mock.calls.map(([url, config]) => [url, config.data])).toEqual([
      ["/characters/4/faces", { picture_ids: [1] }],
      ["/characters/4/faces", { face_ids: [90] }],
    ]);
    expect(batchIds()[0]).toMatch(/^cli-/);
    expect(new Set(batchIds()).size).toBe(1);
  });
});

describe("the Scrapheap button's count", () => {
  // The pill names how many pictures Scrapheap takes. A collapsed stack's
  // cover stands for the whole stack, an opened one's tiles for themselves.
  it("names as many pictures as the delete sends", async () => {
    await prepareGrid();
    const grid = wrapper.vm.$.setupState;
    const pictures = [
      { id: 1, stack_id: 7, stack_position: 0, stack_count: 2, tags: [] },
      { id: 3, stack_id: null, tags: [] },
    ];
    wrapper.vm.allGridImages = pictures;
    grid.lastFetchedGridImages = pictures;
    wrapper.vm.selectedImageIds = [1];
    apiGet.mockImplementation((url) =>
      Promise.resolve({
        data: String(url).endsWith("/stacks/7") ? { id: 7, picture_ids: [1, 2] } : [],
      }),
    );

    expect(grid.selectedDeleteCount).toBe(2);
    await wrapper.vm.deleteSelected();
    expect(apiDelete.mock.calls.at(-1)[1].data.picture_ids).toHaveLength(2);

    // The same stack opened in the grid: its cover tile is one picture.
    const opened = [
      { id: 1, stack_id: 7, stack_position: 0, stack_count: 2, tags: [] },
      { id: 2, stack_id: 7, stack_position: 1, stack_count: 2, tags: [] },
    ];
    wrapper.vm.allGridImages = opened;
    grid.lastFetchedGridImages = opened;
    grid.expandedStackIds = new Set(["7"]);
    wrapper.vm.selectedImageIds = [1];

    expect(grid.selectedDeleteCount).toBe(1);
    await wrapper.vm.deleteSelected();
    expect(apiDelete.mock.calls.at(-1)[1].data.picture_ids).toEqual([1]);
  });

  // Export folds a live stack to its cover, but the server exports every
  // binned picture on its own, so two from one stack in the Scrapheap are two.
  it("counts Export by the stack in the library and by the picture in the Scrapheap", async () => {
    await prepareGrid();
    const grid = wrapper.vm.$.setupState;
    const cover = [{ id: 1, stack_id: 7, stack_position: 0, stack_count: 3 }];
    wrapper.vm.allGridImages = cover;
    grid.lastFetchedGridImages = cover;
    wrapper.vm.selectedImageIds = [1];
    expect(grid.selectedExportCount).toEqual({ covers: 1, all: 3 });

    useSelectionStore().selectedCharacter = "SCRAPHEAP";
    expect(grid.selectedExportCount).toEqual({ covers: 1, all: 1 });
  });
});

describe("rapid lightbox deletes", () => {
  it("previews distinct gestures immediately and commits them in order", async () => {
    await prepareGrid();
    const grid = wrapper.vm.$.setupState;
    const clear = vi.fn();
    const previewDelete = vi.fn(() => clear);
    grid.lightboxRef = { previewDelete };
    const first = Promise.withResolvers();
    apiDelete.mockReturnValueOnce(first.promise);

    const one = grid.handleLightboxDelete({ id: 1 });
    await flushPromises();
    await grid.handleLightboxDelete({ id: 2 }, { repeat: true });
    const two = grid.handleLightboxDelete(null, { ids: ["1", "2"] });
    await grid.handleLightboxDelete({ id: 2 });
    await flushPromises();
    expect(previewDelete.mock.calls).toEqual([[[1]], [["2"]]]);
    expect(apiDelete).toHaveBeenCalledTimes(1);
    expect(clear).not.toHaveBeenCalled();

    first.resolve({ data: { skipped_locked: [1] } });
    await Promise.all([one, two]);
    expect(apiDelete.mock.calls.map(([, config]) => config.data.picture_ids))
      .toEqual([[1], ["2"]]);
    expect(clear).toHaveBeenCalledTimes(2);
    expect(useOperationStore().ghostPictureIds.map(String)).toEqual(["2"]);
    await grid.handleLightboxDelete({ id: 1 });
    expect(apiDelete).toHaveBeenCalledTimes(3);
  });

  // #4156: the covered grid was rebuilt and the sidebar read on every delete.
  describe("behind the open lightbox", () => {
    const shownIds = () => wrapper.vm.allGridImages.map((picture) => picture.id);

    // It always has a next picture to show.
    const Lightbox = {
      render: () => null,
      methods: {
        previewDelete: () => () => {},
        removePictures: () => true,
        expandedStackIds: () => new Set(),
      },
    };

    async function prepareLightbox() {
      await prepareGrid({ Lightbox });
      const grid = wrapper.vm.$.setupState;
      grid.lightboxOpen = true;
      await flushPromises();
      return grid;
    }

    it("drops the tiles together once the deletes pause", async () => {
      const grid = await prepareLightbox();
      vi.useFakeTimers();
      try {
        for (const id of [1, 2, 3]) await grid.handleLightboxDelete({ id });
        await flushPromises();
        expect(shownIds().slice(0, 4)).toEqual([1, 2, 3, 4]);
        await vi.advanceTimersByTimeAsync(1000);
        // The newest delete is still one Undo away, so its tile stays.
        expect(shownIds().slice(0, 2)).toEqual([3, 4]);
      } finally {
        vi.useRealTimers();
      }
    });

    it("drops them at once when the lightbox closes", async () => {
      const grid = await prepareLightbox();
      for (const id of [1, 2]) await grid.handleLightboxDelete({ id });
      expect(shownIds()[0]).toBe(1);
      grid.closeLightbox();
      expect(shownIds()[0]).toBe(2);
    });

    it("asks for the sidebar counts once for a run of deletes", async () => {
      const grid = await prepareLightbox();
      const deleted = [1, 2, 3].map((id) => grid.handleLightboxDelete({ id }));
      await Promise.all(deleted);
      expect(apiDelete).toHaveBeenCalledTimes(3);
      expect(wrapper.emitted("refresh-sidebar")).toHaveLength(1);
      await grid.handleLightboxDelete({ id: 4 });
      expect(wrapper.emitted("refresh-sidebar")).toHaveLength(2);
    });
  });

  it("does not send queued ids or apply late results across a session reset", async () => {
    await prepareGrid();
    const grid = wrapper.vm.$.setupState;
    const first = Promise.withResolvers();
    apiDelete.mockReturnValueOnce(first.promise);
    const one = grid.handleLightboxDelete({ id: 1 });
    const two = grid.handleLightboxDelete({ id: 2 });
    await flushPromises();
    expect(apiDelete).toHaveBeenCalledTimes(1);
    for (const reset of resetHandlers) reset();
    first.resolve({ data: {} });
    await Promise.all([one, two]);
    expect(apiDelete).toHaveBeenCalledTimes(1);
    expect(useOperationStore().ghostPictureIds).toEqual([]);
  });

  it("logs a failed chunk after reset without updating the new session", async () => {
    await prepareGrid();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const second = Promise.withResolvers();
    apiDelete.mockResolvedValueOnce({ data: {} }).mockReturnValueOnce(second.promise);
    const deleting = wrapper.vm.$.setupState.handleLightboxDelete(null, { ids });
    await flushPromises();
    expect(apiDelete).toHaveBeenCalledTimes(2);
    for (const reset of resetHandlers) reset();
    second.reject({ code: "ERR_BAD_RESPONSE", response: { status: 503 } });
    await deleting;
    expect(warn).toHaveBeenCalledWith("Lightbox delete failed after session reset", {
      ids: [1001], error: "ERR_BAD_RESPONSE", status: 503,
    });
    expect(useOperationStore().ghostPictureIds).toEqual([]);
    expect(useNoticeStore().notices.some((n) => n.key === "pictures-delete")).toBe(false);
  });

  it("ignores repeats and keeps the first Scrapheap target while loading", async () => {
    await prepareGrid();
    useSelectionStore().selectedCharacter = "SCRAPHEAP";
    const grid = wrapper.vm.$.setupState;
    const previewDelete = vi.fn();
    grid.lightboxRef = { previewDelete };
    apiPost.mockClear();
    await grid.handleLightboxDelete({ id: 1 }, { repeat: true });
    expect(apiPost).not.toHaveBeenCalled();
    const preview = Promise.withResolvers();
    apiPost.mockReturnValueOnce(preview.promise);
    const first = grid.handleLightboxDelete({ id: 2 });
    const second = grid.handleLightboxDelete({ id: 3 });
    await Promise.all([first, second]);
    expect(grid.deleteForeverIds).toEqual([2]);
    expect(apiPost).toHaveBeenCalledTimes(1);
    preview.resolve({ data: {} });
    await flushPromises();
    expect(apiPost).toHaveBeenCalledWith("/pictures/scrapheap/delete-preview", { ids: [2] });
    expect(previewDelete).not.toHaveBeenCalled();
    expect(apiDelete).not.toHaveBeenCalled();
  });
});
