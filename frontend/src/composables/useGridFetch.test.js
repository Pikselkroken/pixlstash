import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { ref, reactive, nextTick } from "vue";
import { setActivePinia, createPinia } from "pinia";
import { useSortStore } from "../stores/useSortStore.js";
import { useFilterStore } from "../stores/useFilterStore.js";
import { useSelectionStore } from "../stores/useSelectionStore.js";
import { useInboxStore } from "../stores/useInboxStore.js";
import { useDedupStore } from "../stores/useDedupStore.js";
import { useGridFetch } from "./useGridFetch.js";
import { useSearchStore } from "../stores/useSearchStore.js";
import { SCRAPHEAP_PICTURES_ID } from "../stores/useViewStore.js";
import { filterChips } from "../utils/filterChips.js";
import {
  getPictureCount,
  searchPictures,
  streamPictures,
} from "../api/pictures";

// Mock the pictures API module so streaming-path tests can control the count
// and stream responses. The lightbox-defer test below returns before any
// network call, so the mock is inert there.
vi.mock("../api/pictures", () => ({
  getPictureCount: vi.fn(),
  streamPictures: vi.fn(),
  getLikenessGroups: vi.fn(),
  faceSearch: vi.fn(),
  likenessSearch: vi.fn(),
  searchPictures: vi.fn(),
  listPicturesByIds: vi.fn(),
}));

// Build a minimal harness for useGridFetch. Covers the lightbox-defer path
// (returns before any network call) and the streaming path (count + stream
// mocked above). Sort, selection and filter state come from the stores;
// `storeOverrides` writes them.
function makeHarness({
  lightboxOpen = false,
  selectedSort = "DATE_TAKEN",
  storeOverrides = {},
} = {}) {
  // The composable reads the query's filter, sort and selection facets
  // straight from the stores, so every harness needs a live Pinia.
  setActivePinia(createPinia());
  const startSmartScoreProgress = vi.fn();
  const completeSmartScoreProgress = vi.fn();

  const refs = {
    allGridImages: ref([]),
    lastFetchedGridImages: ref([]),
    scrollWrapper: ref(null),
    preserveScrollOnNextFetch: ref(false),
    pendingScrollTop: ref(null),
    lightboxOpen: ref(lightboxOpen),
    pendingGridImages: ref(null),
    pendingLightboxGridRefresh: ref(false),
    visibleStart: ref(0),
    visibleEnd: ref(0),
    divisibleViewWindow: ref(40),
    initialRender: ref(false),
    rowHeight: ref(128),
    sharedPictureIds: ref(new Set()),
    guestConsentState: ref(null),
    guestSessionId: ref(null),
    highlightNextFetch: ref(false),
    hasLoadedOnce: ref(false),
    previousImageIds: new Set(),
    normalizedSelectedCharacterIds: ref([]),
    normalizedSelectedSetIds: ref([]),
    hasSetSelection: ref(false),
    isSetOverlapView: ref(false),
    isMultiCharacterView: ref(false),
    primarySelectedSetId: ref(null),
    smartScoreProgress: reactive({ visible: false, percent: 0, message: "" }),
    exportProgress: reactive({ visible: false, percent: 0, message: "" }),
    reverseImageSearchPictureIds: ref([]),
    faceLikenessSearchFaceId: ref(null),
    textSearchResults: ref(null),
  };

  const sortStore = useSortStore();
  sortStore.selectedSort = selectedSort;
  for (const [key, value] of Object.entries(storeOverrides)) {
    sortStore[key] = value;
  }

  const props = reactive({ backendUrl: "http://test" });

  const callbacks = {
    collapseStackImages: (x) => x,
    mapGridImages: (x) => x,
    syncExpandAllStacksFromFetchedImages: vi.fn(),
    refreshExpandedStacksAfterFetch: vi.fn(),
    resetThumbnailState: vi.fn(),
    triggerNewImageHighlight: vi.fn(),
    updateVisibleThumbnails: vi.fn(),
    fetchThumbnailsBatch: vi.fn(),
    startSmartScoreProgress,
    completeSmartScoreProgress,
    onGridFetchStart: vi.fn(),
    onGridVisibleMetadataReady: vi.fn(),
    onGridFetchDone: vi.fn(),
  };

  const grid = useGridFetch(refs, props, callbacks);
  return {
    grid,
    refs,
    callbacks,
    startSmartScoreProgress,
    completeSmartScoreProgress,
  };
}

describe("useGridFetch sort-progress lifecycle", () => {
  it("dismisses the sort progress bar when a sorted fetch is deferred for an open overlay", async () => {
    const { grid, refs, startSmartScoreProgress, completeSmartScoreProgress } =
      makeHarness({ lightboxOpen: true });

    await grid.fetchAllGridImages({ force: true, showProgress: true });

    // The bar was started…
    expect(startSmartScoreProgress).toHaveBeenCalledTimes(1);
    // …the refresh was deferred to lightbox-close…
    expect(refs.pendingLightboxGridRefresh.value).toBe(true);
    // …and crucially the bar was dismissed instead of being stranded forever.
    expect(completeSmartScoreProgress).toHaveBeenCalledTimes(1);
  });
});

describe("useGridFetch streaming path", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("sends sort, descending and reference_character_id on the count request for CHARACTER_LIKENESS", async () => {
    const pics = [{ id: 11 }, { id: 12 }, { id: 13 }];
    getPictureCount.mockResolvedValue({ count: pics.length });
    streamPictures.mockResolvedValue({ pictures: pics });

    const { grid } = makeHarness({
      selectedSort: "CHARACTER_LIKENESS",
      storeOverrides: {
        selectedSimilarityCharacter: "7",
        selectedDescending: true,
      },
    });

    await grid.fetchAllGridImages({ force: true });

    expect(getPictureCount).toHaveBeenCalledTimes(1);
    const countQuery = getPictureCount.mock.calls[0][0];
    // The count must run over the same row set as the stream: for
    // CHARACTER_LIKENESS the sort changes which rows exist at all.
    expect(countQuery).toContain("sort=CHARACTER_LIKENESS");
    expect(countQuery).toContain("descending=true");
    expect(countQuery).toContain("reference_character_id=7");
  });

  it("tells the stack fold to keep every row of the Scrapheap, and fold a person's", async () => {
    getPictureCount.mockResolvedValue({ count: 2 });
    streamPictures.mockResolvedValue({
      pictures: [
        { id: 1, stack_id: 7 },
        { id: 2, stack_id: 7 },
      ],
      done: true,
      next_offset: 2,
    });
    const { grid } = makeHarness();
    const selection = useSelectionStore();

    selection.selectedCharacter = String(SCRAPHEAP_PICTURES_ID);
    await grid.fetchAllGridImages({ force: true });
    expect(streamPictures.mock.calls[0][0]).toContain("only_deleted=true");
    expect(grid.loadFoldsStacks.value).toBe(false);

    selection.selectedCharacter = "7";
    await grid.fetchAllGridImages({ force: true });
    expect(grid.loadFoldsStacks.value).toBe(true);
  });

  it("issues a singleton character fetch while a duplicate scan is running", async () => {
    getPictureCount.mockResolvedValue({ count: 1 });
    streamPictures.mockResolvedValue({
      pictures: [{ id: 17, character_id: 7 }],
      done: true,
      next_offset: 1,
    });

    const { grid, refs, callbacks } = makeHarness();
    useSelectionStore().selectedCharacter = 7;
    // The duplicate store remains alive after leaving its destination. Its
    // progress must never become a fetch gate for the newly mounted grid.
    useDedupStore().scan = {
      status: "running",
      scanned: 5000,
      total: 12098,
    };

    await grid.fetchAllGridImages({ force: true });

    expect(getPictureCount).toHaveBeenCalledTimes(1);
    expect(getPictureCount.mock.calls[0][0]).toContain("character_id=7");
    expect(streamPictures).toHaveBeenCalledTimes(1);
    expect(streamPictures.mock.calls[0][0]).toContain("character_id=7");
    expect(refs.allGridImages.value.map((picture) => picture.id)).toEqual([17]);
    expect(callbacks.fetchThumbnailsBatch).toHaveBeenCalledWith(0, 1, {
      reason: "initial-visible-prefetch",
    });
  });

  it("narrows a person's count and stream to the Likeness cluster, never the menu's count base", async () => {
    getPictureCount.mockResolvedValue({ count: 1 });
    streamPictures.mockResolvedValue({
      pictures: [{ id: 17 }],
      done: true,
      next_offset: 1,
    });
    const { grid } = makeHarness();
    useSelectionStore().selectedCharacter = 7;
    useFilterStore().faceClusterFilter = {
      cluster: 2,
      strictness: "strict",
      threshold: 0.55,
      label: "cluster 2 · strict",
    };

    await grid.fetchAllGridImages({ force: true });

    const cluster = "face_cluster=2&face_cluster_threshold=0.55";
    expect(getPictureCount.mock.calls[0][0]).toContain(cluster);
    expect(streamPictures.mock.calls[0][0]).toContain(cluster);
    expect(grid.buildPictureIdsQueryParams()).toContain(cluster);
    expect(grid.buildFilterCountBaseQuery()).not.toContain("face_cluster");
  });

  it("trims trailing placeholders when the stream yields fewer rows than the count", async () => {
    const pics = [{ id: 21 }, { id: 22 }, { id: 23 }];
    // Count says 5, stream only ever delivers 3 - the last 2 cells would
    // otherwise remain permanent id-less spinners.
    getPictureCount.mockResolvedValue({ count: 5 });
    streamPictures.mockResolvedValue({ pictures: pics });

    const { grid, refs } = makeHarness({
      selectedSort: "CHARACTER_LIKENESS",
      storeOverrides: {
        selectedSimilarityCharacter: "7",
        selectedDescending: true,
      },
    });

    await grid.fetchAllGridImages({ force: true });

    expect(refs.allGridImages.value).toHaveLength(3);
    expect(refs.allGridImages.value.every((img) => img.id != null)).toBe(true);
    // visibleEnd was sized from the count (5) and must be clamped to the
    // trimmed length.
    expect(refs.visibleEnd.value).toBe(3);
    expect(refs.lastFetchedGridImages.value).toHaveLength(3);
  });

  // The Stacks segments moved the store and the grid refetched, but the default
  // grid path built its own param set and left stack_state out of it, so the
  // same rows came back and the control looked dead. Assert the param on both
  // the stream and the count: they must run over the same row set.
  it("sends stack_state on the stream and count requests when the Stacks filter is set", async () => {
    const pics = [{ id: 31 }, { id: 32 }];
    getPictureCount.mockResolvedValue({ count: pics.length });
    streamPictures.mockResolvedValue({ pictures: pics });

    const { grid } = makeHarness();
    useFilterStore().stackStateFilter = "unresolved";

    await grid.fetchAllGridImages({ force: true });

    expect(streamPictures).toHaveBeenCalled();
    expect(streamPictures.mock.calls[0][0]).toContain("stack_state=unresolved");
    expect(getPictureCount).toHaveBeenCalled();
    expect(getPictureCount.mock.calls[0][0]).toContain(
      "stack_state=unresolved",
    );
  });

  // *Show all N pictures* on a workflow card (F7). The chip is set on one
  // screen and read on another, so the half that could rot in silence is this
  // one: the strip would go on showing "Workflow: X" over the whole library.
  it("sends workflow on the stream and count requests when a workflow chip is on", async () => {
    getPictureCount.mockResolvedValue({ count: 2 });
    streamPictures.mockResolvedValue({ pictures: [{ id: 51 }, { id: 52 }] });

    const { grid } = makeHarness();
    useFilterStore().workflowFilter = [{ id: "auto:abc123", name: "Cinematic" }];

    await grid.fetchAllGridImages({ force: true });

    expect(streamPictures.mock.calls[0][0]).toContain("workflow=auto%3Aabc123");
    expect(getPictureCount.mock.calls[0][0]).toContain("workflow=auto%3Aabc123");
  });

  it("sends one workflow param per ticked workflow, and no LoRA beside two (#1797)", async () => {
    getPictureCount.mockResolvedValue({ count: 2 });
    streamPictures.mockResolvedValue({ pictures: [{ id: 51 }, { id: 52 }] });

    const { grid } = makeHarness();
    useFilterStore().workflowFilter = [
      { id: "auto:a", name: "A", lora: "asset:feed", loraName: "Ada" },
      { id: "manual:b", name: "B" },
    ];

    await grid.fetchAllGridImages({ force: true });

    for (const url of [
      streamPictures.mock.calls[0][0],
      getPictureCount.mock.calls[0][0],
    ]) {
      expect(new URLSearchParams(url).getAll("workflow")).toEqual([
        "auto:a",
        "manual:b",
      ]);
      expect(url).not.toContain("workflow_lora");
    }
  });

  it("sends the workflow and the LoRA for the Workflow tab's *Show N*", async () => {
    getPictureCount.mockResolvedValue({ count: 1 });
    streamPictures.mockResolvedValue({ pictures: [{ id: 51 }] });

    const { grid } = makeHarness();
    useFilterStore().workflowFilter = [
      {
        id: "auto:core",
        lora: "asset:feed",
        name: "Ada in Cinematic",
      },
    ];

    await grid.fetchAllGridImages({ force: true });

    for (const url of [
      streamPictures.mock.calls[0][0],
      getPictureCount.mock.calls[0][0],
    ]) {
      expect(url).toContain("workflow=auto%3Acore");
      expect(url).toContain("workflow_lora=asset%3Afeed");
      expect(url).not.toContain("workflow_key");
      expect(url).not.toContain("workflow_stack");
    }
  });

  it("omits workflow once the chip is removed", async () => {
    getPictureCount.mockResolvedValue({ count: 1 });
    streamPictures.mockResolvedValue({ pictures: [{ id: 61 }] });

    const { grid } = makeHarness();
    const filterStore = useFilterStore();
    filterStore.workflowFilter = [{ id: "auto:abc123", name: "Cinematic" }];
    // What the chip's × does, through the same list the strip draws from.
    filterChips(filterStore)
      .find((chip) => chip.key === "workflow:auto:abc123")
      .remove();

    await grid.fetchAllGridImages({ force: true });

    expect(filterStore.workflowFilter).toEqual([]);
    expect(streamPictures.mock.calls[0][0]).not.toContain("workflow=");
    expect(getPictureCount.mock.calls[0][0]).not.toContain("workflow=");
  });

  // "No character" and "In no set" are independent (#1488): each alone narrows
  // the unassigned view to its own half, both together are the whole of it.
  it.each([
    [true, false, "unassigned_by=character"],
    [false, true, "unassigned_by=set"],
    [true, true, null],
  ])(
    "no character %s, in no set %s sends %s",
    async (noCharacter, noSet, expected) => {
      getPictureCount.mockResolvedValue({ count: 1 });
      streamPictures.mockResolvedValue({ pictures: [{ id: 71 }] });

      const { grid } = makeHarness();
      const filterStore = useFilterStore();
      filterStore.noCharacterFilter = noCharacter;
      filterStore.noSetFilter = noSet;

      await grid.fetchAllGridImages({ force: true });

      for (const url of [
        streamPictures.mock.calls[0][0],
        getPictureCount.mock.calls[0][0],
      ]) {
        expect(url).toContain("character_id=UNASSIGNED");
        if (expected) expect(url).toContain(expected);
        else expect(url).not.toContain("unassigned_by");
      }
    },
  );

  // "all" is the absence of the filter, not a value the backend knows.
  it("omits stack_state when the Stacks filter is on Any", async () => {
    getPictureCount.mockResolvedValue({ count: 1 });
    streamPictures.mockResolvedValue({ pictures: [{ id: 41 }] });

    const { grid } = makeHarness();
    useFilterStore().stackStateFilter = "all";

    await grid.fetchAllGridImages({ force: true });

    expect(streamPictures.mock.calls[0][0]).not.toContain("stack_state");
    expect(getPictureCount.mock.calls[0][0]).not.toContain("stack_state");
  });
});

describe("useGridFetch text search: narrowing to text matches (#1197)", () => {
  const ROWS = [
    { id: 1, text_match: true },
    { id: 2, text_match: false },
    { id: 3, text_match: true },
  ];

  beforeEach(() => {
    searchPictures.mockReset();
    searchPictures.mockResolvedValue(ROWS);
  });

  it("narrows the fetched rows to text matches without searching again", async () => {
    const { grid, refs } = makeHarness();
    const searchStore = useSearchStore();
    searchStore.searchQuery = "coffee";

    await grid.fetchAllGridImages({ force: true });
    expect(refs.allGridImages.value.map((r) => r.id)).toEqual([1, 2, 3]);
    expect(refs.textSearchResults.value.rows).toHaveLength(3);

    searchStore.textMatchesOnly = true;
    await grid.fetchAllGridImages({ textMatchRecut: true });
    expect(refs.allGridImages.value.map((r) => r.id)).toEqual([1, 3]);

    searchStore.textMatchesOnly = false;
    await grid.fetchAllGridImages({ textMatchRecut: true });
    expect(refs.allGridImages.value.map((r) => r.id)).toEqual([1, 2, 3]);
    expect(searchPictures).toHaveBeenCalledTimes(1);
  });

  it("any other fetch searches again", async () => {
    const { grid } = makeHarness();
    useSearchStore().searchQuery = "coffee";
    await grid.fetchAllGridImages({ force: true });
    await grid.fetchAllGridImages({ force: true });
    expect(searchPictures).toHaveBeenCalledTimes(2);
  });
});

describe("useGridFetch: the Inbox and Imported from", () => {
  it("asks for the Inbox's period, and follows it when it changes", () => {
    const { grid } = makeHarness();
    useSelectionStore().selectedFolderFilter = { inbox: true, label: "Inbox" };
    const listing = new URLSearchParams(grid.buildPictureIdsQueryParams());
    expect(listing.get("inbox")).toBe("14d");
    // The filter menu counts from the view, and the Inbox IS the view.
    const base = new URLSearchParams(grid.buildFilterCountBaseQuery());
    expect(base.get("inbox")).toBe("14d");
    useInboxStore().period = "90d";
    expect(
      new URLSearchParams(grid.buildPictureIdsQueryParams()).get("inbox"),
    ).toBe("90d");
  });

  it("asks for no Inbox outside it, whatever the period", () => {
    const { grid } = makeHarness();
    useInboxStore().period = "90d";
    const listing = new URLSearchParams(grid.buildPictureIdsQueryParams());
    expect(listing.has("inbox")).toBe(false);
  });

  it("narrows any view by Imported from, without moving the menu's base", () => {
    const { grid } = makeHarness();
    useFilterStore().importedFromFilter = "/home/me/renders";
    const listing = new URLSearchParams(grid.buildPictureIdsQueryParams());
    expect(listing.get("import_source_folder")).toBe("/home/me/renders");
    expect(listing.has("inbox")).toBe(false);
    // A filter, not the view: its row in the menu adds it to the base itself.
    const base = new URLSearchParams(grid.buildFilterCountBaseQuery());
    expect(base.has("import_source_folder")).toBe(false);
  });
});

describe("useGridFetch: a re-read's scroll place stays with its view", () => {
  // A fetch's request id is its start time in ms, so two fetches started in
  // one millisecond share it; a ticking clock keeps them apart.
  let clock;
  beforeEach(() => {
    searchPictures.mockReset();
    let now = Date.now();
    clock = vi.spyOn(Date, "now").mockImplementation(() => (now += 5));
  });
  afterEach(() => {
    clock.mockRestore();
  });

  function deferred() {
    let resolve;
    const promise = new Promise((res) => {
      resolve = res;
    });
    return { promise, resolve };
  }

  // A scroller whose scrollTop writes are recorded; tall enough that no
  // restore is clamped.
  function scrollView(refs, top) {
    const view = { top, writes: [] };
    refs.scrollWrapper.value = {
      get scrollTop() {
        return view.top;
      },
      set scrollTop(value) {
        view.top = value;
        view.writes.push(value);
      },
      scrollHeight: 1e7,
      clientHeight: 100,
      clientWidth: 400,
    };
    return view;
  }

  // An answer that lands with the view at the top, as a replaced list leaves
  // it: only a restore moves it.
  function answerAtTop(view, rows) {
    return () => {
      view.top = 0;
      return Promise.resolve(rows);
    };
  }

  it("opens a search started during a re-read that keeps the scroll at the top", async () => {
    const held = deferred();
    const { grid, refs } = makeHarness();
    const view = scrollView(refs, 1200);
    searchPictures
      .mockReturnValueOnce(held.promise)
      .mockImplementationOnce(answerAtTop(view, [{ id: 50 }]));
    useSearchStore().searchQuery = "coffee";

    refs.preserveScrollOnNextFetch.value = true;
    const reread = grid.fetchAllGridImages({ force: true });
    await vi.waitFor(() => expect(searchPictures).toHaveBeenCalledTimes(1));
    refs.preserveScrollOnNextFetch.value = false;
    useSearchStore().searchQuery = "tea";
    await grid.fetchAllGridImages({ force: true });
    held.resolve([{ id: 1 }]);
    await reread;
    await nextTick();

    expect(refs.allGridImages.value.map((row) => row.id)).toEqual([50]);
    expect(view.writes).toEqual([]);
  });

  it("puts the view back after a re-read of the same view", async () => {
    const { grid, refs } = makeHarness();
    const view = scrollView(refs, 800);
    searchPictures.mockImplementationOnce(answerAtTop(view, [{ id: 1 }]));
    useSearchStore().searchQuery = "coffee";

    refs.preserveScrollOnNextFetch.value = true;
    await grid.fetchAllGridImages({ force: true });
    await nextTick();

    expect(view.writes).toEqual([800]);
  });
});
