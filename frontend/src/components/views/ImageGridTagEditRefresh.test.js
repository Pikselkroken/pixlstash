// A tag added or removed in the rail (or pasted with Ctrl+V) no longer reloads
// the whole grid (#3332). The grid hears of it through the backend's
// origin-stamped tags_changed event, and refetches only when a tag filter can
// change what it shows: the filter strip's tags, or the hidden-tag filter.
// A descriptions_changed event re-reads only a few cards, never a bulk batch.
// The group "Remove from …" names is also checked here, on the same mount.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { ref } from "vue";

import { useFilterStore } from "../../stores/useFilterStore.js";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore.js";
import { useWsStore } from "../../stores/useWsStore.js";

const { dedupStoreMock } = vi.hoisted(() => ({
  dedupStoreMock: { scan: { status: "idle" } },
}));
vi.mock("../../stores/useDedupStore.js", () => ({
  useDedupStore: () => dedupStoreMock,
}));

// One seam for every network call: all `src/api/*` modules go through this
// axios instance, so reading its GETs reads the grid's actual queries.
const apiGet = vi.fn();
const apiPost = vi.fn();
const apiPatch = vi.fn();
const apiPut = vi.fn();
const apiDelete = vi.fn();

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

function mountGrid() {
  return mount(ImageGrid, {
    shallow: true,
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
    props: {
      backendUrl: "/api/v1",
      allPicturesId: "ALL",
      unassignedPicturesId: "UNASSIGNED",
      scrapheapPicturesId: "SCRAPHEAP",
      selectedCharacter: "ALL",
      selectedSet: null,
      selectedSetIds: [],
      projectViewMode: "global",
      selectedProjectId: null,
      selectedSort: "DATE",
      selectedDescending: true,
    },
  });
}

const gridQueries = () =>
  apiGet.mock.calls.filter(([url]) => {
    const value = String(url ?? "");
    return (
      value.includes("/pictures/count") || value.includes("/pictures/stream")
    );
  }).length;

// Mount, let the first load finish, then land one tag edit from this tab and
// run out the grid's debounce. Fake timers throughout, so no timer of one
// test fires inside the next.
async function gridQueriesAfterOwnTagEdit() {
  const wrapper = mountGrid();
  await vi.advanceTimersByTimeAsync(3000);
  apiGet.mockClear();
  useWsStore().wsTagUpdate = { key: 1, pictureIds: [7], external: false };
  await vi.advanceTimersByTimeAsync(1500);
  const count = gridQueries();
  wrapper.unmount();
  return count;
}

beforeEach(() => {
  setActivePinia(createPinia());
  for (const mock of [apiGet, apiPost, apiPatch, apiPut, apiDelete]) {
    mock.mockReset();
  }
  apiGet.mockResolvedValue({ data: { pictures: [], count: 0, total: 0 } });
  apiPost.mockResolvedValue({ data: [] });
  apiPatch.mockResolvedValue({ data: {} });
  vi.useFakeTimers();
});

afterEach(() => {
  vi.clearAllTimers();
  vi.useRealTimers();
});

describe("a tag edit from this tab", () => {
  it("does not reload an unfiltered grid", async () => {
    expect(await gridQueriesAfterOwnTagEdit()).toBe(0);
  });

  it("reloads the grid while the hidden-tag filter is on", async () => {
    const prefs = useUserPrefsStore();
    prefs.hiddenTags = ["nsfw"];
    prefs.applyTagFilter = true;
    expect(await gridQueriesAfterOwnTagEdit()).toBeGreaterThan(0);
  });

  it("does not reload when hidden tags are listed but the filter is off", async () => {
    useUserPrefsStore().hiddenTags = ["nsfw"];
    expect(await gridQueriesAfterOwnTagEdit()).toBe(0);
  });

  it("reloads the grid under a filter-strip tag", async () => {
    useFilterStore().tagFilter = ["beach"];
    expect(await gridQueriesAfterOwnTagEdit()).toBeGreaterThan(0);
  });
});

// A re-read of the grid (here the one a tag edit sets off under a tag filter)
// can drop pictures. The selection kept them, so the toolbar went on saying
// "2 selected" over pictures the grid no longer showed, even an empty grid.
// And the New pictures pill went on offering pictures the re-read had shown.
describe("a re-read that changes what the grid shows", () => {
  function serve(ids) {
    apiGet.mockImplementation((url) => {
      const value = String(url ?? "");
      if (value.includes("/pictures/count")) {
        return Promise.resolve({ data: { count: ids.length } });
      }
      if (value.includes("/pictures/stream")) {
        return Promise.resolve({
          data: {
            pictures: ids.map((id) => ({
              id,
              created_at: "2026-01-01T00:00:00Z",
            })),
          },
        });
      }
      return Promise.resolve({ data: { pictures: [], count: 0, total: 0 } });
    });
  }

  async function reReadShowing(wrapper, ids) {
    serve(ids);
    useWsStore().wsTagUpdate = { key: 1, pictureIds: [7], external: false };
    await vi.advanceTimersByTimeAsync(1500);
  }

  it("drops the selected pictures it no longer shows", async () => {
    useFilterStore().tagFilter = ["beach"];
    serve([7, 8, 9]);
    const wrapper = mountGrid();
    await vi.advanceTimersByTimeAsync(3000);
    wrapper.vm.selectedImageIds = [7, 9];

    await reReadShowing(wrapper, [8, 9]);

    expect(wrapper.vm.selectedImageIds).toEqual([9]);
    wrapper.unmount();
  });

  it("drops the whole selection when the grid is left empty", async () => {
    useFilterStore().tagFilter = ["beach"];
    serve([7, 8]);
    const wrapper = mountGrid();
    await vi.advanceTimersByTimeAsync(3000);
    wrapper.vm.selectedImageIds = [7, 8];

    await reReadShowing(wrapper, []);

    expect(wrapper.vm.allGridImages).toEqual([]);
    expect(wrapper.vm.selectedImageIds).toEqual([]);
    wrapper.unmount();
  });

  it("counts a full reload that comes back empty as a finished load", async () => {
    serve([7, 8]);
    const wrapper = mountGrid();
    await vi.advanceTimersByTimeAsync(3000);
    wrapper.vm.selectedImageIds = [7, 8];

    serve([]);
    const result = await wrapper.vm.fetchAllGridImages({ force: true });

    expect(result?.success).toBe(true);
    expect(wrapper.vm.selectedImageIds).toEqual([]);
    wrapper.unmount();
  });

  it("takes the pictures it shows off the New pictures pill", async () => {
    useFilterStore().tagFilter = ["beach"];
    serve([7]);
    const wrapper = mountGrid();
    await vi.advanceTimersByTimeAsync(3000);
    const ws = useWsStore();
    ws.addPendingExternalImportIds([9, 10]);

    await reReadShowing(wrapper, [7, 9]);

    expect(ws.pendingExternalImportIds).toEqual([10]);
    wrapper.unmount();
  });
});

describe("a descriptions_changed event", () => {
  // Cards show no description, so a bulk event (a reset of the whole
  // selection, a folder's sidecar read-in) must not read every card again.
  async function metadataReadsAfter(eventIds) {
    const wrapper = mountGrid();
    await vi.advanceTimersByTimeAsync(3000);
    wrapper.vm.allGridImages = eventIds.map((id) => ({ id }));
    apiGet.mockClear();
    useWsStore().wsDescriptionUpdate = { key: 1, pictureIds: eventIds };
    await vi.advanceTimersByTimeAsync(100);
    const reads = apiGet.mock.calls.filter(([url]) =>
      /^\/pictures\/\d+\/metadata/.test(String(url ?? "")),
    ).length;
    wrapper.unmount();
    return reads;
  }

  const ids = (n) => Array.from({ length: n }, (_, i) => i + 1);

  it("re-reads each card it names when it names a few", async () => {
    expect(await metadataReadsAfter(ids(3))).toBe(3);
  });

  it("re-reads no card when it names more than fifty", async () => {
    expect(await metadataReadsAfter(ids(51))).toBe(0);
  });
});

// "Remove from Ada" over another person's pictures names a group the removal
// does not touch.
describe("the group a removal names", () => {
  it("is the one on screen when an older answer lands late", async () => {
    const answers = {};
    const fallback = { data: { pictures: [], count: 0, total: 0 } };
    apiGet.mockImplementation((url) => {
      const id = /^\/characters\/(\d+)$/.exec(String(url ?? ""))?.[1];
      if (!id) return Promise.resolve(fallback);
      return new Promise((resolve) => {
        answers[id] = (name) => resolve({ data: { id: Number(id), name } });
      });
    });
    const wrapper = mountGrid();
    const selection = useSelectionStore();
    selection.selectedCharacter = "1";
    await vi.advanceTimersByTimeAsync(10);
    selection.selectedCharacter = "2";
    await vi.advanceTimersByTimeAsync(10);

    answers["2"]("Bo");
    await vi.advanceTimersByTimeAsync(10);
    expect(wrapper.vm.selectedGroupName).toBe("Bo");
    answers["1"]("Ada");
    await vi.advanceTimersByTimeAsync(10);

    expect(wrapper.vm.selectedGroupName).toBe("Bo");
    wrapper.unmount();
  });
});
