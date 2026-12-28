// The sidebar's Scrapheap context menu must actually open the delete-forever
// confirm, not just navigate.
//
// Reported bug: "Empty Scrapheap" in the sidebar context menu did nothing except
// open the Scrapheap. The sidebar switches the view and then App.vue calls
// ImageGrid.confirmEmptyScrapheap() on the next tick - but the view switch runs
// a PRE-FLUSH watcher that resets the grid (`allGridImages = []`) and sets
// `imagesLoading = true` synchronously, and pre-flush watchers run before
// nextTick callbacks. So the request always landed while `scrapheapEmptyDisabled`
// was true and was dropped on the floor.
//
// The fix is that the confirm gates only on a purge already running, and lets the
// AUTHORITATIVE server preview (POST /pictures/scrapheap/delete-preview) decide
// what is in the heap - the grid's loaded rows can undercount it.
//
// This mounts the REAL ImageGrid.vue and reproduces the exact call ordering the
// sidebar produces. Both directions are asserted: the preview is requested from
// the mid-fetch entry point, and the destructive dialog still stays shut when the
// server says there is nothing to delete (fail-safe is its own regression).

import { describe, it, expect, beforeEach, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useProjectStore } from "../../stores/useProjectStore.js";
import { useSortStore } from "../../stores/useSortStore.js";
import { useNoticeStore } from "../../stores/useNoticeStore.js";
import { ref, nextTick } from "vue";

const apiGet = vi.fn();
const apiPost = vi.fn();
const apiPatch = vi.fn();
const apiPut = vi.fn();
const apiDelete = vi.fn();

// Async factory with a local `await import("vue")`: the store imports above
// pull in apiClient, so this factory runs BEFORE the file's own top-level `vue`
// import has initialised. Closing over that binding throws "Cannot access
// __vi_import__ before initialization".
vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef, computed: makeComputed } = await import("vue");
  const isAuthenticated = makeRef(true);
  const sessionContext = makeRef({ scope: "ALL" });
  return {
    onSessionReset: () => () => {},
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
      patch: (...args) => apiPatch(...args),
      put: (...args) => apiPut(...args),
      delete: (...args) => apiDelete(...args),
    },
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated,
    isReadOnly: makeComputed(() => false),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext,
    setRequestClientId: vi.fn(),
    API_BASE_URL: "/api/v1",
  };
});

// The `vuetify/components` barrel pulls component CSS that Vitest cannot load
// from node_modules; hand back a trivial stub for whatever name is imported.
vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});



vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({
    push: vi.fn(() => Promise.resolve()),
    replace: vi.fn(() => Promise.resolve()),
    currentRoute: ref({ query: {} }),
  }),
}));

// A switch that makes the grid's own work after a restore throw: clearing the
// last-selected picture is a step every restore's follow-up takes.
const followUpThrows = { on: false };
vi.mock("../../composables/useMultiSelect.js", async (importOriginal) => {
  const { customRef } = await import("vue");
  const mod = await importOriginal();
  return {
    ...mod,
    useMultiSelect: () => {
      const real = mod.useMultiSelect();
      const lastSelectedImageId = customRef((track, trigger) => ({
        get() {
          track();
          return real.lastSelectedImageId.value;
        },
        set(value) {
          if (followUpThrows.on) throw new Error("follow-up failed");
          real.lastSelectedImageId.value = value;
          trigger();
        },
      }));
      return { ...real, lastSelectedImageId };
    },
  };
});

import ImageGrid from "./ImageGrid.vue";

const ALL_PICTURES_ID = "ALL";
const SCRAPHEAP_PICTURES_ID = "SCRAPHEAP";

/** The authoritative destruction preview the confirm dialog is built from. */
function previewCalls() {
  return apiPost.mock.calls.filter(([url]) =>
    String(url ?? "").includes("/pictures/scrapheap/delete-preview"),
  );
}

// Selection, project and sort state live in the stores now; the old
// `mountGrid({ selectedCharacter: ... })` prop overrides write them instead.
function mountGrid(state = {}) {
  const selectionStore = useSelectionStore();
  const projectStore = useProjectStore();
  const sortStore = useSortStore();
  selectionStore.selectedCharacter = ALL_PICTURES_ID;
  selectionStore.selectedSet = null;
  selectionStore.selectedSetIds = [];
  projectStore.projectViewMode = "global";
  projectStore.selectedProjectId = null;
  sortStore.selectedSort = "DATE";
  sortStore.selectedDescending = true;
  for (const [key, value] of Object.entries(state)) {
    if (key in projectStore) projectStore[key] = value;
    else if (key in sortStore) sortStore[key] = value;
    else selectionStore[key] = value;
  }

  return mount(ImageGrid, {
    shallow: true,
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
    props: { backendUrl: "/api/v1" },
  });
}

/**
 * Reproduce the sidebar gesture: switch the view to the Scrapheap, then ask for
 * the confirm on the next tick, exactly as SideBar.emptyScrapheapFromCtx() plus
 * App.handleEmptyScrapheapFromSidebar() do.
 *
 * The view-switch fetch is held open (the mocked reads never settle) because
 * landing mid-fetch is the whole point of the reproduction: with mocks that
 * resolve immediately the grid finishes loading inside the awaits above and the
 * bug cannot occur.
 */
async function emptyScrapheapFromSidebar(wrapper) {
  apiGet.mockReturnValue(new Promise(() => {}));
  useSelectionStore().selectedCharacter = SCRAPHEAP_PICTURES_ID;
  await nextTick();
  wrapper.vm.confirmEmptyScrapheap();
  await nextTick();
}

beforeEach(() => {
  setActivePinia(createPinia());
  apiGet.mockReset();
  apiPost.mockReset();
  apiPatch.mockReset();
  apiPut.mockReset();
  apiDelete.mockReset();
  apiGet.mockResolvedValue({ data: { pictures: [], count: 0, total: 0 } });
  apiPost.mockResolvedValue({ data: {} });
  followUpThrows.on = false;
});

// A restore the server refuses leaves the pictures in the Scrapheap, so their
// tiles, the selection and the lightbox stay, and the error is shown.
describe("a failed restore from the Scrapheap", () => {
  function restoreCalls() {
    return apiPost.mock.calls.filter(([url]) =>
      String(url ?? "").includes("/pictures/scrapheap/restore"),
    );
  }

  function errorKeys() {
    return useNoticeStore().notices.map((n) => n.key);
  }

  /** Mount the heap with two cards and a restore that fails, run `check`, clean up. */
  async function withFailingRestore(check) {
    const wrapper = mountGrid({ selectedCharacter: SCRAPHEAP_PICTURES_ID });
    const consoleError = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});
    try {
      await vi.waitFor(() => expect(wrapper.vm.imagesLoading).toBe(false));
      wrapper.vm.allGridImages = [
        { id: 1, idx: 0 },
        { id: 2, idx: 1 },
      ];
      apiPost.mockRejectedValue(new Error("Internal Server Error"));
      await check(wrapper);
    } finally {
      consoleError.mockRestore();
      wrapper.unmount();
    }
  }

  it("keeps the tile and the lightbox when Restore in the lightbox fails", () =>
    withFailingRestore(async (wrapper) => {
      wrapper.vm.lightboxOpen = true;
      wrapper.vm.lightboxCtxImage = { id: 2 };

      await wrapper.vm.handleLightboxScrapheapRestore();

      expect(restoreCalls()).toHaveLength(1);
      expect(wrapper.vm.allGridImages.map((card) => card.id)).toEqual([1, 2]);
      expect(wrapper.vm.lightboxOpen).toBe(true);
      expect(errorKeys()).toContain("scrapheap-restore-lightbox");
    }));

  it("keeps the tiles and the selection when restoring a selection fails", () =>
    withFailingRestore(async (wrapper) => {
      wrapper.vm.selectedImageIds = [2];

      await wrapper.vm.removeFromGroup();
      await vi.waitFor(() =>
        expect(errorKeys()).toContain("scrapheap-restore-selection"),
      );

      expect(restoreCalls()).toHaveLength(1);
      expect(wrapper.vm.allGridImages.map((card) => card.id)).toEqual([1, 2]);
      expect(wrapper.vm.selectedImageIds).toEqual([2]);
    }));
});

// The server restored the pictures, then the grid's own update threw. The
// person is told the restore worked, never that it failed.
describe("a restore that works when the grid's update after it fails", () => {
  function noticesByKey() {
    return Object.fromEntries(
      useNoticeStore().notices.map((n) => [n.key, n.level]),
    );
  }

  async function withBrokenFollowUp(check) {
    const wrapper = mountGrid({ selectedCharacter: SCRAPHEAP_PICTURES_ID });
    const consoleError = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});
    try {
      await vi.waitFor(() => expect(wrapper.vm.imagesLoading).toBe(false));
      wrapper.vm.allGridImages = [
        { id: 1, idx: 0 },
        { id: 2, idx: 1 },
      ];
      followUpThrows.on = true;
      await check(wrapper, consoleError);
    } finally {
      followUpThrows.on = false;
      consoleError.mockRestore();
      wrapper.unmount();
    }
  }

  it("says a restored selection was restored", () =>
    withBrokenFollowUp(async (wrapper, consoleError) => {
      wrapper.vm.selectedImageIds = [2];

      await wrapper.vm.removeFromGroup();
      await vi.waitFor(() =>
        expect(noticesByKey()["scrapheap-restore-selection"]).toBe("warning"),
      );

      expect(consoleError).toHaveBeenCalledWith(
        expect.stringContaining("after restoring pictures 2"),
        expect.any(Error),
      );
    }));

  it("says a restored Scrapheap was restored", () =>
    withBrokenFollowUp(async (wrapper, consoleError) => {
      vi.spyOn(window, "confirm").mockReturnValue(true);

      await wrapper.vm.confirmRestoreScrapheap();

      expect(noticesByKey()["scrapheap-restore-all"]).toBe("warning");
      expect(consoleError).toHaveBeenCalledWith(
        expect.stringContaining("after restoring the scrapheap"),
        expect.any(Error),
      );
      expect(wrapper.vm.scrapheapRestoring).toBe(false);
      window.confirm.mockRestore();
    }));
});

// Restoring a full Scrapheap takes a while, and the person can open another
// view before the server answers.
describe("a Restore all that answers", () => {
  it.each([
    ["after another view was opened", ALL_PICTURES_ID, [7, 8], [8]],
    ["with the Scrapheap still open", SCRAPHEAP_PICTURES_ID, [], []],
  ])(
    "%s leaves the grid and the selection right",
    async (_case, openView, tiles, selected) => {
      vi.spyOn(window, "confirm").mockReturnValue(true);
      let answer;
      apiPost.mockImplementation((url) =>
        String(url).includes("/pictures/scrapheap/restore")
          ? new Promise((resolve) => (answer = resolve))
          : Promise.resolve({ data: {} }),
      );
      const wrapper = mountGrid({ selectedCharacter: SCRAPHEAP_PICTURES_ID });
      try {
        await vi.waitFor(() => expect(wrapper.vm.imagesLoading).toBe(false));
        wrapper.vm.allGridImages = [{ id: 1, idx: 0 }];
        const restoring = wrapper.vm.confirmRestoreScrapheap();
        useSelectionStore().selectedCharacter = openView;
        await nextTick();
        await vi.waitFor(() => expect(wrapper.vm.imagesLoading).toBe(false));
        wrapper.vm.allGridImages = [
          { id: 7, idx: 0 },
          { id: 8, idx: 1 },
        ];
        wrapper.vm.selectedImageIds = [8];
        const reads = apiGet.mock.calls.length;
        // The read that follows never answers, so the grid shows what the
        // restore itself did to it.
        apiGet.mockReturnValue(new Promise(() => {}));

        answer({ data: {} });
        await restoring;

        expect(wrapper.vm.allGridImages.map((card) => card.id)).toEqual(tiles);
        expect(wrapper.vm.selectedImageIds).toEqual(selected);
        await vi.waitFor(() =>
          expect(apiGet.mock.calls.length).toBeGreaterThan(reads),
        );
      } finally {
        wrapper.unmount();
        window.confirm.mockRestore();
      }
    },
  );
});

describe('sidebar "Empty Scrapheap" opens the delete-forever confirm', () => {
  it("requests the destruction preview even though the grid is still fetching", async () => {
    apiPost.mockResolvedValue({
      data: {
        confirm_token: "tok-1",
        total_count: 4,
        protected_count: 0,
        unprotected_count: 4,
        locked_count: 0,
        protected: [],
      },
    });
    const wrapper = mountGrid();
    await nextTick();

    await emptyScrapheapFromSidebar(wrapper);

    // The grid really is mid-fetch at this point - the condition that used to
    // swallow the request. If this ever stops holding, the test no longer covers
    // the reported bug.
    expect(wrapper.vm.imagesLoading).toBe(true);
    expect(wrapper.vm.filteredGridCount).toBe(0);
    expect(previewCalls()).toHaveLength(1);
    expect(previewCalls()[0][1]).toEqual({ ids: null });

    // The dialog opens once the preview resolves.
    await vi.waitFor(() => expect(wrapper.vm.deleteForeverOpen).toBe(true));
    expect(wrapper.vm.deleteForeverMode).toBe("all");
    expect(wrapper.vm.deleteForeverTotalCount).toBe(4);

    wrapper.unmount();
  });

  it("keeps the destructive dialog shut when the server reports an empty heap", async () => {
    apiPost.mockResolvedValue({
      data: {
        confirm_token: "tok-2",
        total_count: 0,
        protected_count: 0,
        unprotected_count: 0,
        locked_count: 0,
        protected: [],
      },
    });
    const wrapper = mountGrid();
    await nextTick();

    await emptyScrapheapFromSidebar(wrapper);

    expect(previewCalls()).toHaveLength(1);
    // Authoritative "nothing to delete" - never open a destructive confirm on it.
    await vi.waitFor(() => expect(wrapper.vm.deleteForeverLoading).toBe(false));
    expect(wrapper.vm.deleteForeverOpen).toBe(false);

    wrapper.unmount();
  });

  it("fails safe and does not open the confirm when the preview errors", async () => {
    apiPost.mockRejectedValue(new Error("network down"));
    const consoleError = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});
    const wrapper = mountGrid();
    await nextTick();

    await emptyScrapheapFromSidebar(wrapper);

    await vi.waitFor(() => expect(wrapper.vm.deleteForeverLoading).toBe(false));
    expect(wrapper.vm.deleteForeverOpen).toBe(false);
    expect(apiDelete).not.toHaveBeenCalled();

    consoleError.mockRestore();
    wrapper.unmount();
  });

  it("refreshes the sidebar counts when the purge itself fails", async () => {
    // A 500 from the purge can come after rows were already destroyed, so the
    // sidebar must re-read its counts rather than keep the stale one.
    apiDelete.mockRejectedValue(new Error("Internal Server Error"));
    const consoleError = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});
    const wrapper = mountGrid({ selectedCharacter: SCRAPHEAP_PICTURES_ID });
    await nextTick();
    wrapper.vm.deleteForeverMode = "all";

    await wrapper.vm.confirmDeleteForever({ includeProtected: false });

    expect(apiDelete).toHaveBeenCalledTimes(1);
    expect(wrapper.emitted("refresh-sidebar")).toHaveLength(1);

    consoleError.mockRestore();
    wrapper.unmount();
  });

  it("keeps the heap's cards up until the re-read after an Empty answers", async () => {
    apiDelete.mockResolvedValue({ data: {} });
    const wrapper = mountGrid({ selectedCharacter: SCRAPHEAP_PICTURES_ID });
    await vi.waitFor(() => expect(wrapper.vm.imagesLoading).toBe(false));
    wrapper.vm.allGridImages = [
      { id: 1, idx: 0 },
      { id: 2, idx: 1 },
    ];
    // The re-read keeps the old cards up and reads the list before the swap.
    let answerRead;
    apiGet.mockImplementation((url) =>
      String(url).startsWith("/pictures/stream")
        ? new Promise((resolve) => {
            answerRead = () =>
              resolve({ data: { pictures: [{ id: 2 }], count: 1, total: 1 } });
          })
        : Promise.resolve({
            data: { pictures: [{ id: 2 }], count: 1, total: 1 },
          }),
    );
    wrapper.vm.deleteForeverMode = "all";
    wrapper.vm.deleteForeverConfirmToken = "tok-3";

    await wrapper.vm.confirmDeleteForever({ includeProtected: false });

    await vi.waitFor(() => expect(answerRead).toBeTypeOf("function"));
    expect(wrapper.vm.allGridImages.map((card) => card.id)).toEqual([1, 2]);
    expect(wrapper.vm.preserveScrollOnNextFetch).toBe(false);
    answerRead();
    await vi.waitFor(() =>
      expect(wrapper.vm.allGridImages.map((card) => card.id)).toEqual([2]),
    );

    wrapper.unmount();
  });

  it("ignores a second request while a purge is already running", async () => {
    const wrapper = mountGrid({ selectedCharacter: SCRAPHEAP_PICTURES_ID });
    await nextTick();
    apiPost.mockClear();

    wrapper.vm.scrapheapEmptying = true;
    await nextTick();
    wrapper.vm.confirmEmptyScrapheap();
    await nextTick();

    expect(previewCalls()).toHaveLength(0);

    wrapper.unmount();
  });
});

describe("a grid tile's rating", () => {
  async function tileStrip(selectedCharacter) {
    apiGet.mockImplementation((url) => {
      const u = String(url ?? "");
      if (u.includes("/pictures/count")) {
        return Promise.resolve({ data: { count: 1 } });
      }
      if (u.includes("/pictures?")) {
        return Promise.resolve({ data: [{ id: 41, score: 3 }] });
      }
      return Promise.resolve({ data: [] });
    });
    const wrapper = mountGrid({ selectedCharacter });
    for (let i = 0; i < 4; i += 1) await nextTick();
    await wrapper.vm.insertGridImagesById([41]);
    wrapper.vm.allGridImages[0].thumbnail = "/thumb/41";
    // jsdom lays nothing out, so the grid's window of drawn tiles stays empty.
    wrapper.vm.visibleEnd = 1;
    for (let i = 0; i < 4; i += 1) await nextTick();
    return wrapper.findComponent({ name: "StarRatingOverlay" });
  }

  it("is read-only in the Scrapheap and live in the library", async () => {
    const deleted = await tileStrip(SCRAPHEAP_PICTURES_ID);
    expect(deleted.props()).toMatchObject({
      score: 3,
      readonly: true,
      favouritable: false,
    });
    const live = await tileStrip(ALL_PICTURES_ID);
    expect(live.props()).toMatchObject({ readonly: false, favouritable: true });
  });
});

// The Scrapheap grid shows every member of a stack as its own card, so the
// lightbox must not fold them behind a cover. Folded, the arrow keys skipped
// the other members and the counter read fewer pictures than the heap held.
describe("the lightbox in the Scrapheap", () => {
  function serveOneStack() {
    const pictures = [
      { id: 1, stack_id: 7 },
      { id: 2, stack_id: 7 },
    ];
    apiGet.mockImplementation((url) =>
      Promise.resolve({
        data: String(url).startsWith("/pictures/stream")
          ? { pictures, done: true, next_offset: 2 }
          : { pictures, count: 2, total: 2 },
      }),
    );
  }

  it("steps through every stack member the grid shows", async () => {
    serveOneStack();
    const wrapper = mountGrid({ selectedCharacter: SCRAPHEAP_PICTURES_ID });
    await vi.waitFor(() =>
      expect(wrapper.vm.allGridImages.map((card) => card.id)).toEqual([1, 2]),
    );

    expect(wrapper.findComponent({ name: "Lightbox" }).props("foldsStacks")).toBe(
      false,
    );

    wrapper.unmount();
  });

  it("still folds a stack to its cover in All Pictures", async () => {
    serveOneStack();
    const wrapper = mountGrid();
    await vi.waitFor(() => expect(wrapper.vm.imagesLoading).toBe(false));
    await flushPromises();

    expect(wrapper.findComponent({ name: "Lightbox" }).props("foldsStacks")).toBe(
      true,
    );

    wrapper.unmount();
  });
});
