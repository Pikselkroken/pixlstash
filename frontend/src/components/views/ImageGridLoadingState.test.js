// The grid must not say "No pictures match the current filters" until a
// fetch has actually answered with nothing. A fetch still in flight, or one
// that failed, says so and offers no "Show all pictures".
//
// Mounts the real ImageGrid, following ImageGridLibraryEmptyState.test.js.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useProjectStore } from "../../stores/useProjectStore.js";
import { useSortStore } from "../../stores/useSortStore.js";
import { useFilterStore } from "../../stores/useFilterStore.js";
import { useGridStore } from "../../stores/useGridStore.js";
import { useSearchStore } from "../../stores/useSearchStore.js";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore.js";
import { resetFilterCounts } from "../../composables/useFilterCounts";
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
  const readOnly = makeRef(false);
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
    isReadOnly: makeComputed(() => readOnly.value),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext,
    setRequestClientId: vi.fn(),
    API_BASE_URL: "/api/v1",
    // Reached back through the module so a test can flip the session scope.
    __readOnly: readOnly,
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
    push: vi.fn(),
    replace: vi.fn(),
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";
import LibraryEmptyState from "./LibraryEmptyState.vue";

function mountGrid({ stubs = {}, props = {}, view = {}, project = {} } = {}) {
  const selectionStore = useSelectionStore();
  const projectStore = useProjectStore();
  const sortStore = useSortStore();
  selectionStore.selectedCharacter = "ALL";
  selectionStore.selectedSet = null;
  selectionStore.selectedSetIds = [];
  projectStore.projectViewMode = "global";
  projectStore.selectedProjectId = null;
  sortStore.selectedSort = "DATE";
  sortStore.selectedDescending = true;
  Object.assign(selectionStore, view);
  Object.assign(projectStore, project);
  return mount(ImageGrid, {
    shallow: true,
    global: {
      stubs,
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
    props: { backendUrl: "/api/v1", ...props },
  });
}

const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const never = () => new Promise(() => {});

function answer({ count, stream, library = 5 }) {
  apiGet.mockImplementation((url) => {
    const u = String(url);
    if (u.includes("/summary")) {
      return Promise.resolve({ data: { image_count: library } });
    }
    if (u.includes("/pictures/count")) return count();
    if (u.includes("/pictures/stream")) return stream();
    return Promise.resolve({ data: [] });
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  apiGet.mockReset();
  apiPost.mockReset();
  apiPost.mockResolvedValue({ data: {} });
});

const COUNT_FIVE = () => Promise.resolve({ data: { count: 5 } });
const COUNT_ZERO = () => Promise.resolve({ data: { count: 0 } });
const DOWN = () => Promise.reject(new Error("Request failed with status code 503"));

/** Mount, let the 80 ms first-fetch timer and the 350 ms card delay pass. */
async function settle(view = {}, project = {}) {
  const wrapper = mountGrid({ view, project });
  await wait(800);
  await nextTick();
  return wrapper;
}

const cardText = (wrapper) => wrapper.find(".empty-state").text();
const showAll = (wrapper) => wrapper.find('[data-testid="show-all-pictures"]');
const retry = (wrapper) => wrapper.find('[data-testid="grid-fetch-retry"]');

describe("while the grid's fetch is in flight", () => {
  it("says Loading and offers nothing", async () => {
    answer({ count: never, stream: never });
    const wrapper = await settle();

    expect(cardText(wrapper)).toContain("Loading…");
    expect(cardText(wrapper)).not.toContain("No pictures match");
    expect(showAll(wrapper).exists()).toBe(false);
    expect(retry(wrapper).exists()).toBe(false);
  });

  it("comes back after a reset clears the card mid-fetch", async () => {
    // `_resetGridState` and friends clear the delay flag while the fetch is
    // still out, so neither `imagesLoading` nor the count moves to re-arm it.
    answer({ count: never, stream: never });
    const wrapper = await settle();
    wrapper.vm.emptyStateDelayPassed = false;
    await wait(500);
    await nextTick();

    expect(cardText(wrapper)).toContain("Loading…");
  });

  it("does not call an empty library empty yet", async () => {
    answer({ count: never, stream: never, library: 0 });
    const wrapper = await settle();

    expect(wrapper.findComponent(LibraryEmptyState).exists()).toBe(false);
    expect(cardText(wrapper)).toContain("Loading…");
  });
});

describe("when the grid's fetch failed", () => {
  for (const [what, spec] of [
    ["count", { count: DOWN, stream: never }],
    ["stream", { count: COUNT_FIVE, stream: DOWN }],
  ]) {
    it(`says it could not load, not no-match, when the ${what} fails`, async () => {
      answer(spec);
      const wrapper = await settle();

      expect(cardText(wrapper)).toContain("Couldn't load pictures");
      expect(cardText(wrapper)).toContain("503");
      expect(cardText(wrapper)).not.toContain("No pictures match");
      expect(showAll(wrapper).exists()).toBe(false);
      expect(retry(wrapper).exists()).toBe(true);
    });
  }

  it("Try again fetches and then gives the real answer", async () => {
    answer({ count: DOWN, stream: never });
    const wrapper = await settle();
    answer({ count: COUNT_ZERO, stream: never });

    await retry(wrapper).trigger("click");
    await wait(50);
    await nextTick();

    expect(cardText(wrapper)).toContain("No pictures match the current filters");
    expect(showAll(wrapper).exists()).toBe(true);
  });

  it("still shows an empty library its way in", async () => {
    // The library-empty claim rests on the summary count, which answered.
    answer({ count: DOWN, stream: never, library: 0 });
    const wrapper = await settle();

    expect(wrapper.findComponent(LibraryEmptyState).exists()).toBe(true);
  });
});

describe("the search pill when the search itself failed", () => {
  // A text search that times out or errors leaves the grid empty. The card
  // says it could not load; the pill beside it must not claim "No matches".
  function answerSearch(search) {
    apiGet.mockImplementation((url) => {
      const u = String(url);
      if (u.includes("/summary")) {
        return Promise.resolve({ data: { image_count: 5 } });
      }
      if (u.includes("/pictures/search")) return search();
      return Promise.resolve({ data: [] });
    });
  }

  async function settleSearch() {
    useSearchStore().searchQuery = "lion";
    return settle();
  }

  it("says the search failed, not that nothing matched", async () => {
    answerSearch(() => Promise.reject(new Error("timeout of 60000ms exceeded")));
    const wrapper = await settleSearch();

    expect(wrapper.vm.imagesError).toBeTruthy();
    expect(wrapper.vm.searchStatus).toEqual({
      count: null,
      label: "Couldn't search for \"lion\"",
    });
  });

  it("still says no matches once the search has answered with nothing", async () => {
    answerSearch(() => Promise.resolve({ data: [] }));
    const wrapper = await settleSearch();

    expect(wrapper.vm.imagesError).toBeFalsy();
    expect(wrapper.vm.searchStatus).toEqual({
      count: null,
      label: 'No matches for "lion"',
    });
  });
});

describe("once the fetch has answered with nothing", () => {
  it("says no pictures match and offers Show all pictures", async () => {
    answer({ count: COUNT_ZERO, stream: never });
    const wrapper = await settle();

    expect(cardText(wrapper)).toContain("No pictures match the current filters");
    expect(cardText(wrapper)).not.toContain("Loading");
    expect(showAll(wrapper).exists()).toBe(true);
    expect(retry(wrapper).exists()).toBe(false);
  });
});

describe("an empty set, person or project with nothing narrowing it", () => {
  // Opening a new set, or one whose pictures all went to the scrap heap, said
  // "No pictures match the current filters" with no filter on.
  for (const [what, view, title] of [
    ["set", { selectedSet: 7, selectedSetIds: [7] }, "This set has no pictures yet"],
    ["person", { selectedCharacter: "4" }, "This person has no pictures yet"],
  ]) {
    it(`says the ${what} has no pictures yet`, async () => {
      answer({ count: COUNT_ZERO, stream: never });
      const wrapper = await settle(view);

      expect(cardText(wrapper)).toContain(title);
      expect(cardText(wrapper)).not.toContain("filters");
    });
  }

  it("still says no pictures match while a filter is on", async () => {
    answer({ count: COUNT_ZERO, stream: never });
    useFilterStore().favouriteOnlyFilter = true;
    const wrapper = await settle({ selectedSet: 7, selectedSetIds: [7] });

    expect(cardText(wrapper)).toContain("No pictures match the current filters");
  });

  // The hidden tags take pictures out like a filter, but only while they are on.
  it.each([
    [true, "No pictures match the current filters"],
    [false, "This set has no pictures yet"],
  ])("with a hidden tag and the tag filter %s", async (on, title) => {
    answer({ count: COUNT_ZERO, stream: never });
    Object.assign(useUserPrefsStore(), {
      applyTagFilter: on,
      hiddenTags: ["x"],
    });
    const wrapper = await settle({ selectedSet: 7, selectedSetIds: [7] });

    expect(cardText(wrapper)).toContain(title);
  });

  const PROJECT = { projectViewMode: "project", selectedProjectId: 3 };

  it("says a whole project has no pictures yet", async () => {
    answer({ count: COUNT_ZERO, stream: never });
    const wrapper = await settle({}, PROJECT);

    expect(cardText(wrapper)).toContain("This project has no pictures yet");
    expect(cardText(wrapper)).not.toContain("filters");
  });

  // Each of these is part of something: the project's pictures of one person or
  // in one set, or the library's pictures that are in no project.
  for (const [what, view, project] of [
    ["a person inside a project", { selectedCharacter: "4" }, PROJECT],
    [
      "a set inside a project",
      { selectedCharacter: null, selectedSet: 7, selectedSetIds: [7] },
      PROJECT,
    ],
    ["the pictures in no project", {}, { projectViewMode: "project" }],
  ]) {
    it(`does not call ${what} an empty project`, async () => {
      answer({ count: COUNT_ZERO, stream: never });
      const wrapper = await settle(view, project);

      expect(cardText(wrapper)).toContain(
        "No pictures match the current filters",
      );
    });
  }
});

describe("the match count beside the filters", () => {
  // The filter strip's tail reads "N of M": N is the grid's count of the
  // filtered view, which App.vue copies from update:match-count into the grid
  // store, and M the view without filters. Until the view's read answers the
  // grid holds no pictures, which is not a count of 0.
  async function settleWithStrip() {
    resetFilterCounts();
    useFilterStore().favouriteOnlyFilter = true;
    const wrapper = mountGrid({
      stubs: { FilterStrip: false },
      props: {
        "onUpdate:matchCount": (n) => (useGridStore().matchCount = n),
      },
    });
    await wait(800);
    await nextTick();
    return wrapper;
  }
  const tail = (wrapper) => wrapper.find(".filter-strip-count").text();

  it("shows no figure while the view's read is out, and says it is unknown", async () => {
    answer({ count: never, stream: never });
    const wrapper = await settleWithStrip();

    const count = wrapper.find(".filter-strip-count");
    expect(count.find(".visually-hidden").text()).toBe("unknown");
    expect(count.find("[aria-hidden='true']").text()).toBe("–");
  });

  it("says 0 once the view has answered with nothing", async () => {
    answer({ count: COUNT_ZERO, stream: never });
    const wrapper = await settleWithStrip();

    expect(tail(wrapper)).toBe("0 of 0");
  });
});

describe("stack counts while a view streams in", () => {
  // 12,000 pictures: a 200-row first batch, a 200-row early tail, then
  // background batches from offset 200. Row 300, in the first background
  // batch, is a stack of two; the request at offset 5200 is held.
  const TOTAL = 12_000;
  function streamWithHeldBatch() {
    let rejectLater;
    let laterAsked = false;
    const later = new Promise((_, reject) => {
      rejectLater = reject;
    });
    apiGet.mockImplementation((url) => {
      const u = String(url);
      if (u.includes("/summary")) {
        return Promise.resolve({ data: { image_count: TOTAL } });
      }
      if (u.includes("/pictures/count")) {
        return Promise.resolve({ data: { count: TOTAL } });
      }
      if (u.includes("/pictures/stream")) {
        const params = new URL(u, "http://test").searchParams;
        const offset = Number(params.get("offset"));
        const limit = Number(params.get("batch_limit"));
        if (offset === 5200) {
          laterAsked = true;
          return later;
        }
        const pictures = Array.from({ length: limit }, (_, i) => ({
          id: offset + i + 1,
          name: `test-${offset + i + 1}.png`,
          ...(offset + i === 300 ? { stack_id: 77, stack_count: 2 } : {}),
        }));
        return Promise.resolve({ data: { pictures } });
      }
      return Promise.resolve({ data: [] });
    });
    return { laterAsked: () => laterAsked, rejectLater: (e) => rejectLater(e) };
  }

  const lastStackStats = (wrapper) =>
    wrapper.emitted("update:stack-stats")?.at(-1)?.[0];

  it("counts a stack from a background batch before the load finishes", async () => {
    const reads = streamWithHeldBatch();
    const wrapper = mountGrid();
    try {
      await vi.waitFor(() => expect(reads.laterAsked()).toBe(true));
      await nextTick();

      expect(wrapper.vm.allGridImages[300]?.stack_count).toBe(2);
      expect(lastStackStats(wrapper)).toEqual({ expanded: 0, total: 1 });
    } finally {
      wrapper.unmount();
    }
  });

  it("still counts it when a later batch fails behind the lightbox", async () => {
    const reads = streamWithHeldBatch();
    const wrapper = mountGrid();
    try {
      await vi.waitFor(() => expect(reads.laterAsked()).toBe(true));
      wrapper.vm.$.setupState.lightboxOpen = true;
      reads.rejectLater(new Error("test-later-batch-failed"));
      await vi.waitFor(() => expect(wrapper.vm.imagesError).toBeTruthy());
      await nextTick();

      expect(wrapper.vm.allGridImages[300]?.stack_count).toBe(2);
      expect(lastStackStats(wrapper)).toEqual({ expanded: 0, total: 1 });
    } finally {
      wrapper.unmount();
    }
  });
});
