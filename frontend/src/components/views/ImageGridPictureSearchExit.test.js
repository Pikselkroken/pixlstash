// A search by picture must end by every way out of it (#4271).
//
// Reported bug: after a reverse image search, nothing reset the grid, not
// even Clear all. Two causes. The search lived inside the grid, so controls
// outside it (Clear all, the sidebar) could not end it.
// And ending it did not load the grid by itself: it asked for a reload that
// waits while an import runs, so the old matches stayed on screen.
//
// These assert on the wire: the likeness search is posted, and after the way
// out the grid issues its ordinary list query instead.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useFilterStore } from "../../stores/useFilterStore.js";
import { useSearchStore } from "../../stores/useSearchStore.js";
import { ref } from "vue";

const { dedupStoreMock } = vi.hoisted(() => ({
  dedupStoreMock: { scan: { status: "idle" } },
}));

vi.mock("../../stores/useDedupStore.js", () => ({
  useDedupStore: () => dedupStoreMock,
}));

// One seam for every network call: all `src/api/*` modules go through this
// axios instance, so counting its GETs counts the grid's actual queries.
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
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
      patch: (...args) => apiPatch(...args),
      put: (...args) => apiPut(...args),
      delete: (...args) => apiDelete(...args),
    },
    activateShareToken: vi.fn(),
    // Added upstream (#661): components subscribe to session resets, and a
    // mock without it throws on import rather than at the call site.
    onSessionReset: () => () => {},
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
// from node_modules. ImageGrid only needs these to exist as components; a proxy
// hands back a trivial stub for whatever name is imported anywhere in its tree.
vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({
    push: vi.fn(),
    replace: vi.fn(),
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";

const ALL_PICTURES_ID = "ALL";

/** The grid's ordinary list queries: the signature of a normal view load. */
function gridQueryCount() {
  return apiGet.mock.calls.filter(([url]) => {
    const u = String(url ?? "");
    return u.includes("/pictures/stream") || u.includes("/pictures/count");
  }).length;
}

function mountGrid(props = {}) {
  return mount(ImageGrid, {
    shallow: true,
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
    props: {
      backendUrl: "/api/v1",
      allPicturesId: ALL_PICTURES_ID,
      unassignedPicturesId: "UNASSIGNED",
      scrapheapPicturesId: "SCRAPHEAP",
      selectedCharacter: ALL_PICTURES_ID,
      selectedSet: null,
      selectedSetIds: [],
      projectViewMode: "global",
      selectedProjectId: null,
      selectedSort: "DATE",
      selectedDescending: true,
      ...props,
    },
  });
}

/** Likeness-search POSTs, i.e. the reverse image search actually running. */
function likenessSearchCount() {
  return apiPost.mock.calls.filter(([url]) =>
    String(url ?? "").includes("/pictures/likeness-search"),
  ).length;
}

async function settle(wrapper) {
  await wrapper.vm.$nextTick();
  await new Promise((resolve) => setTimeout(resolve, 0));
  await wrapper.vm.$nextTick();
}

/** Start a reverse image search for picture 7, as the context menu does. */
async function startReverseSearch(wrapper) {
  wrapper.vm.selectedImageIds = [7];
  wrapper.vm.handleReverseImageSearch();
  await settle(wrapper);
}

beforeEach(() => {
  setActivePinia(createPinia());
  apiGet.mockReset();
  apiPost.mockReset();
  apiPatch.mockReset();
  apiPut.mockReset();
  apiDelete.mockReset();
  apiGet.mockImplementation((url) => {
    if (String(url ?? "").includes("/pictures?id=")) {
      return Promise.resolve({
        data: [{ id: 101, format: "JPG", width: 100, height: 100 }],
      });
    }
    return Promise.resolve({ data: { pictures: [], count: 0, total: 0 } });
  });
  apiPost.mockImplementation((url) => {
    if (String(url ?? "").includes("/pictures/likeness-search")) {
      return Promise.resolve({ data: [{ picture_id: 101, likeness: 0.9 }] });
    }
    return Promise.resolve({ data: {} });
  });
  apiPatch.mockResolvedValue({ data: {} });
});

describe("a reverse image search", () => {
  it("runs once when it starts", async () => {
    // Baseline: without this the other assertions could pass vacuously.
    const wrapper = mountGrid();
    await settle(wrapper);
    apiPost.mockClear();

    await startReverseSearch(wrapper);

    expect(likenessSearchCount()).toBe(1);
    expect(wrapper.vm.searchResultsActive).toBe(true);
    wrapper.unmount();
  });

  it("starts at once while an import holds back reloads", async () => {
    const wrapper = mountGrid();
    await settle(wrapper);
    wrapper.vm.pauseGridAutoUpdates = true;
    apiPost.mockClear();

    await startReverseSearch(wrapper);

    expect(likenessSearchCount(), "the search waited for the import").toBe(1);
    wrapper.unmount();
  });

  it("ends at once on Clear search while an import holds back reloads", async () => {
    const wrapper = mountGrid();
    await settle(wrapper);
    await startReverseSearch(wrapper);
    wrapper.vm.pauseGridAutoUpdates = true;
    apiGet.mockClear();
    apiPost.mockClear();

    wrapper.vm.clearSearchQuery();
    await settle(wrapper);

    expect(wrapper.vm.searchResultsActive).toBe(false);
    expect(likenessSearchCount()).toBe(0);
    expect(
      gridQueryCount(),
      "the old matches stayed until the import ended",
    ).toBeGreaterThan(0);
    wrapper.unmount();
  });

  it("ends when a filter changes, as Clear all does", async () => {
    const wrapper = mountGrid();
    useFilterStore().favouriteOnlyFilter = true;
    await settle(wrapper);
    await startReverseSearch(wrapper);
    apiGet.mockClear();
    apiPost.mockClear();

    // The filter strip's Clear all removes the chips; this is one of them.
    useFilterStore().favouriteOnlyFilter = false;
    await settle(wrapper);

    expect(
      wrapper.vm.searchResultsActive,
      "a filter change left the search on screen",
    ).toBe(false);
    expect(likenessSearchCount(), "the filter change re-ran the search").toBe(
      0,
    );
    expect(gridQueryCount()).toBeGreaterThan(0);
    wrapper.unmount();
  });

  it("ends when a control outside the grid clears it", async () => {
    // A sidebar click on the place already open goes through the search
    // store (useAppNavigationPictureSearch.test.js).
    const wrapper = mountGrid();
    await settle(wrapper);
    await startReverseSearch(wrapper);
    apiGet.mockClear();
    apiPost.mockClear();

    useSearchStore().clearPictureSearches();
    await settle(wrapper);

    expect(wrapper.vm.searchResultsActive).toBe(false);
    expect(likenessSearchCount()).toBe(0);
    expect(gridQueryCount()).toBeGreaterThan(0);
    wrapper.unmount();
  });

  it("ends when the folder changes", async () => {
    const wrapper = mountGrid();
    await settle(wrapper);
    await startReverseSearch(wrapper);
    apiGet.mockClear();
    apiPost.mockClear();

    useSelectionStore().selectedFolderFilter = {
      referenceFolderId: 3,
      pathPrefix: "",
    };
    await settle(wrapper);

    expect(wrapper.vm.searchResultsActive).toBe(false);
    expect(likenessSearchCount()).toBe(0);
    expect(gridQueryCount(), "the folder did not load").toBeGreaterThan(0);
    wrapper.unmount();
  });

  it("runs again when it is started again, as a retry after a failure", async () => {
    const wrapper = mountGrid();
    await settle(wrapper);
    await startReverseSearch(wrapper);
    apiPost.mockClear();

    await startReverseSearch(wrapper);

    expect(likenessSearchCount(), "the same search did not run again").toBe(1);
    wrapper.unmount();
  });

  it("ends when the grid unmounts, so another screen does not bring it back", async () => {
    // App unmounts the grid for Workflows and Insights. The search lives in
    // the store, which outlives it.
    const wrapper = mountGrid();
    await settle(wrapper);
    await startReverseSearch(wrapper);

    wrapper.unmount();

    expect(useSearchStore().imageSearchPictureIds).toEqual([]);
  });
});
