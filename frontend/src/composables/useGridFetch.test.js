import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { ref, reactive, nextTick, customRef, toRaw } from "vue";
import { setActivePinia, createPinia } from "pinia";
import { useSortStore } from "../stores/useSortStore.js";
import { useFilterStore } from "../stores/useFilterStore.js";
import { useSelectionStore } from "../stores/useSelectionStore.js";
import { useInboxStore } from "../stores/useInboxStore.js";
import { useDedupStore } from "../stores/useDedupStore.js";
import { useGridFetch } from "./useGridFetch.js";
import { useSearchStore } from "../stores/useSearchStore.js";
import { useNoticeStore } from "../stores/useNoticeStore.js";
import { useOperationStore } from "../stores/useOperationStore.js";
import { useWsStore } from "../stores/useWsStore.js";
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
// `storeOverrides` writes them, and `extraRefs` replaces any of the refs.
function makeHarness({
  lightboxOpen = false,
  selectedSort = "DATE_TAKEN",
  storeOverrides = {},
  extraRefs = {},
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
  Object.assign(refs, extraRefs);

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
    reloadStackMembers: vi.fn(),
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
      makeHarness({
        lightboxOpen: true,
        extraRefs: { hasLoadedOnce: ref(true) },
      });

    await grid.fetchAllGridImages({ force: true, showProgress: true });

    // The bar was started…
    expect(startSmartScoreProgress).toHaveBeenCalledTimes(1);
    // …the refresh was deferred to lightbox-close…
    expect(refs.pendingLightboxGridRefresh.value).toBe(true);
    // …and crucially the bar was dismissed instead of being stranded forever.
    expect(completeSmartScoreProgress).toHaveBeenCalledTimes(1);
  });
});

// A lightbox opened from the URL (a reload with ?overlay=, and always the
// detached Lightbox window) is up before the grid's first load. That load must
// land: the filmstrip is built from it, and the detached window's lightbox
// never closes to apply a deferred one (#3713). Reloads stay deferred.
describe("useGridFetch: the first load lands under an open lightbox", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("streams the grid in, and defers nothing", async () => {
    const pics = [{ id: 11 }, { id: 12 }, { id: 13 }];
    getPictureCount.mockResolvedValue({ count: pics.length });
    streamPictures.mockResolvedValue({ pictures: pics });
    const { grid, refs } = makeHarness({ lightboxOpen: true });

    await grid.fetchAllGridImages({ force: true });

    expect(refs.allGridImages.value.map((r) => r.id)).toEqual([11, 12, 13]);
    expect(refs.pendingLightboxGridRefresh.value).toBe(false);
  });

  it("answers success once the streamed grid is complete", async () => {
    const pics = [{ id: 11 }, { id: 12 }, { id: 13 }];
    getPictureCount.mockResolvedValue({ count: pics.length });
    streamPictures.mockResolvedValue({ pictures: pics });
    const { grid, refs } = makeHarness();

    const outcome = await grid.fetchAllGridImages({ force: true });

    expect(outcome).toEqual({ success: true, fetchMode: "stream", error: null });
    expect(refs.allGridImages.value.map((r) => r.id)).toEqual([11, 12, 13]);
  });

  it("writes a search's rows to the grid, not to the parked list", async () => {
    searchPictures.mockResolvedValue([{ id: 1 }, { id: 2 }]);
    const { grid, refs } = makeHarness({ lightboxOpen: true });
    useSearchStore().searchQuery = "coffee";

    await grid.fetchAllGridImages({ force: true });

    expect(refs.allGridImages.value.map((r) => r.id)).toEqual([1, 2]);
    expect(refs.pendingGridImages.value).toBe(null);
  });

  it("still parks a search's reload until the lightbox closes", async () => {
    searchPictures.mockResolvedValue([{ id: 1 }, { id: 2 }]);
    const { grid, refs } = makeHarness({
      lightboxOpen: true,
      extraRefs: { hasLoadedOnce: ref(true) },
    });
    useSearchStore().searchQuery = "coffee";

    await grid.fetchAllGridImages({ force: true });

    expect(refs.allGridImages.value).toEqual([]);
    expect(refs.pendingGridImages.value.map((r) => r.id)).toEqual([1, 2]);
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

  it("keeps every stack member under the Random sort, with its seed on every request (#3822)", async () => {
    getPictureCount.mockResolvedValue({ count: 2 });
    streamPictures.mockResolvedValue({
      pictures: [
        { id: 1, stack_id: 7 },
        { id: 2, stack_id: 7 },
      ],
      done: true,
      next_offset: 2,
    });
    const { grid } = makeHarness({
      selectedSort: "RANDOM",
      storeOverrides: { randomSeed: 4242 },
    });

    await grid.fetchAllGridImages({ force: true });
    const streamQuery = streamPictures.mock.calls[0][0];
    expect(streamQuery).toContain("sort=RANDOM");
    expect(streamQuery).toContain("sort_seed=4242");
    expect(getPictureCount.mock.calls[0][0]).toContain("sort_seed=4242");
    expect(grid.loadFoldsStacks.value).toBe(false);
    expect(grid.buildPictureIdsQueryParams()).toContain("sort_seed=4242");

    useSortStore().selectedSort = "DATE";
    await grid.fetchAllGridImages({ force: true });
    expect(streamPictures.mock.calls.at(-1)[0]).not.toContain("sort_seed");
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
    // The shorter grid may be missing pictures: the refresh pill says so.
    expect(useWsStore().sortChangedExternalIds).toEqual([21, 22, 23]);
  });

  it("raises the refresh pill when the batch that comes back short brings no row", async () => {
    // One picture goes on the server after the first batch: the batch at 200
    // then finds nothing, and the grid keeps 200 cells that may be stale.
    getPictureCount.mockResolvedValue({ count: 201 });
    streamPictures.mockImplementation((_query, { offset, batchLimit }) => {
      const pictures = Array.from({ length: 200 }, (_, i) => ({ id: i + 1 }))
        .slice(offset, offset + batchLimit);
      return Promise.resolve({ pictures });
    });
    const { grid, refs } = makeHarness();

    await grid.fetchAllGridImages({ force: true });

    expect(refs.allGridImages.value).toHaveLength(200);
    expect(useWsStore().sortChangedExternalIds).toEqual([200]);
  });

  it("leaves a short stream's reload to the lightbox's close, with no pill", async () => {
    // The lightbox opened over the first load (from the URL, or mid-stream).
    getPictureCount.mockResolvedValue({ count: 5 });
    streamPictures.mockResolvedValue({
      pictures: [{ id: 21 }, { id: 22 }, { id: 23 }],
    });
    const { grid, refs } = makeHarness({ lightboxOpen: true });

    await grid.fetchAllGridImages({ force: true });

    expect(useWsStore().sortChangedExternalIds).toEqual([]);
    expect(refs.pendingLightboxGridRefresh.value).toBe(true);
  });

  it("raises no refresh pill when the stream fills every cell once", async () => {
    // The first batch asks for more rows than a small view has.
    getPictureCount.mockResolvedValue({ count: 3 });
    streamPictures.mockResolvedValue({
      pictures: [{ id: 21 }, { id: 22 }, { id: 23 }],
    });
    const { grid } = makeHarness();

    await grid.fetchAllGridImages({ force: true });

    expect(useWsStore().sortChangedExternalIds).toEqual([]);
  });

  it("fails the load when the early tail batch fails, rather than showing a shorter grid", async () => {
    // 2,000 pictures: a 200-row first batch, a 200-row early tail from 1,800,
    // and the background batch between them.
    getPictureCount.mockResolvedValue({ count: 2000 });
    streamPictures.mockImplementation((_query, { offset, batchLimit }) =>
      offset === 1800
        ? Promise.reject(new Error("Network Error"))
        : Promise.resolve({
            pictures: Array.from({ length: batchLimit }, (_, i) => ({
              id: offset + i + 1,
            })),
          }),
    );
    const { grid } = makeHarness();

    const outcome = await grid.fetchAllGridImages({ force: true });

    expect(grid.imagesError.value).toBe("Network Error");
    expect(outcome.success).toBe(false);
  });

  it("keeps the pictures already shown when a later batch fails, and offers the rest", async () => {
    getPictureCount.mockResolvedValue({ count: 2000 });
    streamPictures.mockImplementation((_query, { offset, batchLimit }) =>
      offset === 1800
        ? Promise.reject(new Error("Network Error"))
        : Promise.resolve({
            pictures: Array.from({ length: batchLimit }, (_, i) => ({
              id: offset + i + 1,
            })),
          }),
    );
    const { grid, refs } = makeHarness();

    await grid.fetchAllGridImages({ force: true });

    const firstBatch = Array.from({ length: 200 }, (_, i) => i + 1);
    expect(refs.allGridImages.value).toHaveLength(2000);
    expect(refs.allGridImages.value.slice(0, 200).map((img) => img.id)).toEqual(
      firstBatch,
    );
    // A delete rebuilds the grid from these rows.
    expect(refs.lastFetchedGridImages.value.map((img) => img.id)).toEqual(
      firstBatch,
    );
    const notice = useNoticeStore().notices.find(
      (n) => n.level === "error" && n.action?.label === "Try again",
    );
    expect(notice?.text).toMatch(/^Couldn't load all pictures\./);
    streamPictures.mockResolvedValue({ pictures: [] });
    getPictureCount.mockClear();
    await notice.action.handler();
    expect(getPictureCount).toHaveBeenCalledTimes(1);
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

describe("useGridFetch: a load the next one overtook", () => {
  beforeEach(() => {
    getPictureCount.mockReset();
    streamPictures.mockReset();
    getPictureCount.mockResolvedValue({ count: 2 });
  });

  it("never writes its rows over the next view's, even when both start in one millisecond", async () => {
    const clock = vi.spyOn(Date, "now").mockReturnValue(1_000);
    try {
      let answerFirst;
      streamPictures
        .mockImplementationOnce(
          () => new Promise((resolve) => (answerFirst = resolve)),
        )
        .mockResolvedValueOnce({ pictures: [{ id: 101 }, { id: 102 }] });
      const { grid, refs } = makeHarness();

      const first = grid.fetchAllGridImages({ force: true });
      await vi.waitFor(() => expect(streamPictures).toHaveBeenCalledTimes(1));
      useFilterStore().favouriteOnlyFilter = true;
      await grid.fetchAllGridImages({ force: true });
      answerFirst({ pictures: [{ id: 1 }, { id: 2 }] });
      await first;

      expect(refs.allGridImages.value.map((row) => row.id)).toEqual([
        101, 102,
      ]);
    } finally {
      clock.mockRestore();
    }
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

// The rows a stream request answers with: ids count up from 1 in server order,
// so a row's id says which slot it belongs in.
function streamedRows(offset, batchLimit) {
  return Array.from({ length: batchLimit }, (_, i) => ({ id: offset + i + 1 }));
}

// A grid list that counts the rows it costs: each row read or written in an
// array it holds, and each row of an array handed to it whole.
function countingListRef(ops) {
  const isRow = (key) => typeof key === "string" && /^\d+$/.test(key);
  const counted = (rows) =>
    reactive(
      new Proxy(rows, {
        get(target, key, receiver) {
          if (isRow(key)) ops.rows += 1;
          return Reflect.get(target, key, receiver);
        },
        set(target, key, value, receiver) {
          if (isRow(key)) ops.rows += 1;
          return Reflect.set(target, key, value, receiver);
        },
      }),
    );
  let held = counted([]);
  return customRef((track, trigger) => ({
    get() {
      track();
      return held;
    },
    set(next) {
      const rows = toRaw(next);
      ops.rows += rows.length;
      held = counted(rows);
      trigger();
    },
  }));
}

describe("useGridFetch: a streamed batch costs what it brings", () => {
  // 50,000 pictures stream as a 200-row first batch, a 200-row early tail and
  // ten background batches between them, the first nine of 5,000 rows.
  const TOTAL = 50_000;

  beforeEach(() => {
    getPictureCount.mockReset();
    streamPictures.mockReset();
    getPictureCount.mockResolvedValue({ count: TOTAL });
  });

  it("works on each background batch's own rows, not on everything already loaded", async () => {
    const ops = { rows: 0 };
    const background = [];
    streamPictures.mockImplementation((_query, { offset, batchLimit }) => {
      if (offset > 0 && offset + batchLimit < TOTAL) {
        background.push({ batchLimit, rowsBefore: ops.rows });
      }
      return Promise.resolve({ pictures: streamedRows(offset, batchLimit) });
    });
    const { grid, refs } = makeHarness({
      extraRefs: {
        allGridImages: countingListRef(ops),
        lastFetchedGridImages: countingListRef(ops),
      },
    });

    await grid.fetchAllGridImages({ force: true });

    // A batch's cost runs from its own request to the next one's.
    const costs = background
      .slice(1)
      .map((next, i) => next.rowsBefore - background[i].rowsBefore);
    expect(costs).toHaveLength(9);
    costs.forEach((cost, i) => {
      expect(cost, `rows per batch: ${costs.join(", ")}`).toBeLessThanOrEqual(
        8 * background[i].batchLimit,
      );
    });
    const ids = refs.allGridImages.value.map((row) => row.id);
    expect(ids).toEqual(Array.from({ length: TOTAL }, (_, i) => i + 1));
    expect(refs.lastFetchedGridImages.value).toHaveLength(TOTAL);
  });
});

describe("useGridFetch: the fetched rows stay in step with a streaming grid", () => {
  // 12,000 pictures stream as a 200-row first batch, a 200-row early tail and
  // background batches of 5,000, 5,000 and 1,600 rows between them.
  const TOTAL = 12_000;
  const TAIL_START = TOTAL - 200;

  beforeEach(() => {
    getPictureCount.mockReset();
    streamPictures.mockReset();
    getPictureCount.mockResolvedValue({ count: TOTAL });
  });

  // Both lists as plain rows, so a comparison sees each row's fields.
  function readLists(refs) {
    const gridRows = toRaw(refs.allGridImages.value).map((row) => toRaw(row));
    const fetchedRows = toRaw(refs.lastFetchedGridImages.value).map((row) =>
      toRaw(row),
    );
    return { gridRows, fetchedRows };
  }

  // Streams the view, reading both lists as each later background batch is
  // asked for (the batch before it fully landed) and once at the end.
  async function streamReading(refsWrite = () => {}) {
    const reads = [];
    let refs = null;
    streamPictures.mockImplementation((_query, { offset, batchLimit }) => {
      if (offset > 200 && offset < TAIL_START) {
        reads.push({ offset, ...readLists(refs) });
        if (offset === 5200) refsWrite(refs);
      }
      return Promise.resolve({ pictures: streamedRows(offset, batchLimit) });
    });
    const harness = makeHarness();
    refs = harness.refs;
    await harness.grid.fetchAllGridImages({ force: true });
    reads.push({ offset: null, ...readLists(refs) });
    return reads;
  }

  const loaded = (rows) => rows.filter((row) => row && row.id != null);

  it("fills the grid in place in server order, a placeholder in every slot still to come", async () => {
    const reads = await streamReading();

    const expectedIds = (loadedEnd) =>
      Array.from({ length: TOTAL }, (_, i) =>
        i < loadedEnd || i >= TAIL_START ? i + 1 : null,
      );
    expect(reads.map((read) => read.offset)).toEqual([5200, 10200, null]);
    for (const { offset, gridRows, fetchedRows } of reads) {
      const ids = gridRows.map((row) => row.id);
      expect(ids).toEqual(expectedIds(offset ?? TOTAL));
      expect(gridRows.every((row, i) => row.idx === i)).toBe(true);
      expect(fetchedRows).toEqual(loaded(gridRows));
    }
  });

  it.each([
    [
      "a delete takes a picture out of both lists",
      (refs) => {
        const kept = (row) => row.id !== 3;
        refs.allGridImages.value = refs.allGridImages.value.filter(kept);
        refs.lastFetchedGridImages.value =
          refs.lastFetchedGridImages.value.filter(kept);
      },
      // The batch on its way during the delete is read again one row back:
      // the server's offsets past the deleted picture drop by one.
      [5200, 5199, 10199, null],
    ],
    [
      "a re-score rewrites a card in the grid alone",
      (refs) => {
        const next = refs.allGridImages.value.slice();
        next[1] = { ...next[1], score: 5 };
        refs.allGridImages.value = next;
      },
      [5200, 10200, null],
    ],
  ])(
    "keeps the fetched rows the grid's loaded rows after %s mid-stream",
    async (_case, write, offsets) => {
      const reads = await streamReading(write);

      expect(reads.map((read) => read.offset)).toEqual(offsets);
      for (const { gridRows, fetchedRows } of reads) {
        expect(fetchedRows).toEqual(loaded(gridRows));
      }
    },
  );

  // The server deletes picture 3 and the grid takes it out of both lists, as
  // `removeImagesById` does after a delete; later requests read the shorter
  // server list.
  it.each([
    ["while a batch the server read before it is in flight", TOTAL, "read-before"],
    ["while a batch the server read after it is in flight", TOTAL, "read-after"],
    ["before the background stream starts", 1_400, "before-stream"],
    ["while the early tail is in flight", TOTAL, "before-stream"],
  ])(
    "keeps every later picture in its own cell after a delete %s",
    async (_case, total, moment) => {
      let server = Array.from({ length: total }, (_, i) => i + 1);
      let refs = null;
      const deletePicture3 = () => {
        server = server.filter((id) => id !== 3);
        const kept = (row) => row.id !== 3;
        refs.allGridImages.value = refs.allGridImages.value.filter(kept);
        refs.lastFetchedGridImages.value =
          refs.lastFetchedGridImages.value.filter(kept);
      };
      getPictureCount.mockResolvedValue({ count: total });
      streamPictures.mockImplementation((_query, { offset, batchLimit }) => {
        if (moment === "read-after" && offset === 5200) deletePicture3();
        const pictures = server
          .slice(offset, offset + batchLimit)
          .map((id) => ({ id }));
        if (moment === "read-before" && offset === 5200) deletePicture3();
        return Promise.resolve({ pictures });
      });
      const harness = makeHarness();
      refs = harness.refs;
      if (moment === "before-stream") {
        harness.callbacks.onGridVisibleMetadataReady.mockImplementation(
          deletePicture3,
        );
      }

      await harness.grid.fetchAllGridImages({ force: true });

      expect(refs.allGridImages.value.map((row) => row.id)).toEqual(server);
    },
  );

  it("raises the refresh pill for a picture a delete the grid has not applied yet shows twice", async () => {
    // The server deletes picture 3 as the batch at 5,200 is read, before the
    // grid hears of it: every later row lands one cell early, and the last
    // background row, 11,801, is also the early tail's first.
    const all = Array.from({ length: TOTAL }, (_, i) => i + 1);
    let server = all;
    streamPictures.mockImplementation((_query, { offset, batchLimit }) => {
      if (offset === 5200) server = all.filter((id) => id !== 3);
      const pictures = server
        .slice(offset, offset + batchLimit)
        .map((id) => ({ id }));
      return Promise.resolve({ pictures });
    });
    const { grid, refs } = makeHarness();

    await grid.fetchAllGridImages({ force: true });

    const ids = refs.allGridImages.value.map((row) => row.id);
    expect(ids.filter((id) => id === 11_801)).toHaveLength(2);
    expect(useWsStore().sortChangedExternalIds).toEqual([11_801]);
  });

  // A move to the Scrapheap takes picture 3 out of the server's list at once,
  // while the grid keeps its tile, ghosted, until the undo window closes.
  it.each([
    ["a background batch", 5200],
    ["the early tail", TAIL_START],
  ])(
    "keeps every later picture in its own cell when a Scrapheap move lands while %s is read",
    async (_case, movedAt) => {
      const all = Array.from({ length: TOTAL }, (_, i) => i + 1);
      let server = all;
      streamPictures.mockImplementation((_query, { offset, batchLimit }) => {
        if (offset === movedAt && server === all) {
          server = all.filter((id) => id !== 3);
          useOperationStore().markGhosted([3]);
        }
        const pictures = server
          .slice(offset, offset + batchLimit)
          .map((id) => ({ id }));
        return Promise.resolve({ pictures });
      });
      const { grid, refs } = makeHarness();

      await grid.fetchAllGridImages({ force: true });

      expect(refs.allGridImages.value.map((row) => row.id)).toEqual(all);
    },
  );

  it("keeps every picture in its own cell when a redo ghosts one in the Scrapheap's own list", async () => {
    // A redone move ghosts picture 3, which stays in the Scrapheap's list.
    const all = Array.from({ length: TOTAL }, (_, i) => i + 1);
    let ghosted = false;
    streamPictures.mockImplementation((_query, { offset, batchLimit }) => {
      if (offset === 5200 && !ghosted) {
        ghosted = true;
        useOperationStore().markGhosted([3]);
      }
      const pictures = all
        .slice(offset, offset + batchLimit)
        .map((id) => ({ id }));
      return Promise.resolve({ pictures });
    });
    const { grid, refs } = makeHarness();
    useSelectionStore().selectedCharacter = String(SCRAPHEAP_PICTURES_ID);

    await grid.fetchAllGridImages({ force: true });

    expect(refs.allGridImages.value.map((row) => row.id)).toEqual(all);
  });
});

describe("useGridFetch debounced refetch (#3417)", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("keeps a force when a later unforced call lands in the same window", async () => {
    vi.useFakeTimers();
    const { grid, callbacks } = makeHarness({
      lightboxOpen: true,
      extraRefs: { hasLoadedOnce: ref(true) },
    });
    grid.debouncedFetchAllGridImages({ force: true });
    grid.debouncedFetchAllGridImages();
    await vi.advanceTimersByTimeAsync(1000);
    expect(callbacks.onGridFetchStart).toHaveBeenCalledTimes(1);
    expect(callbacks.onGridFetchStart.mock.calls[0][0].force).toBe(true);
  });

  it("does not carry a force into the next window", async () => {
    vi.useFakeTimers();
    const { grid, callbacks } = makeHarness({
      lightboxOpen: true,
      extraRefs: { hasLoadedOnce: ref(true) },
    });
    grid.debouncedFetchAllGridImages({ force: true });
    await vi.advanceTimersByTimeAsync(1000);
    grid.debouncedFetchAllGridImages();
    await vi.advanceTimersByTimeAsync(3000);
    const forces = callbacks.onGridFetchStart.mock.calls.map((c) => c[0].force);
    expect(forces[0]).toBe(true);
    // The second, unforced call may be deduped; it must never run forced.
    expect(forces.slice(1)).not.toContain(true);
  });
});

describe("useGridFetch: a refetch that keeps the place on a large library (#3417)", () => {
  // Above the old 20,000-card limit, where a stack's refetch blanked the grid.
  const TOTAL = 30_000;

  beforeEach(() => {
    getPictureCount.mockReset();
    streamPictures.mockReset();
    getPictureCount.mockResolvedValue({ count: TOTAL });
    streamPictures.mockImplementation((_query, { offset, batchLimit }) =>
      Promise.resolve({
        pictures: streamedRows(offset, Math.min(batchLimit, TOTAL - offset)),
      }),
    );
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  function loadedHarness() {
    const harness = makeHarness();
    harness.refs.allGridImages.value = Array.from(
      { length: TOTAL },
      (_, i) => ({ id: i + 1, idx: i }),
    );
    return harness;
  }

  it("reads the whole list while the cards stay up, never a placeholder grid", async () => {
    const { grid, refs, callbacks } = loadedHarness();
    refs.preserveScrollOnNextFetch.value = true;
    const grids = [];
    streamPictures.mockImplementation((_query, { offset, batchLimit }) => {
      grids.push(refs.allGridImages.value);
      return Promise.resolve({
        pictures: streamedRows(offset, Math.min(batchLimit, TOTAL - offset)),
      });
    });

    await grid.fetchAllGridImages({ force: true });

    expect(callbacks.onGridFetchDone.mock.calls[0][0].fetchMode).toBe(
      "stream-in-place",
    );
    expect(getPictureCount).not.toHaveBeenCalled();
    expect(grids.every((rows) => rows.every((row) => row.id != null))).toBe(
      true,
    );
    expect(refs.allGridImages.value).toHaveLength(TOTAL);
  });

  it("keeps a place-keeping call's place when a live update clears the flag before the debounce fires", async () => {
    vi.useFakeTimers();
    const { grid, refs, callbacks } = loadedHarness();
    refs.preserveScrollOnNextFetch.value = true;
    grid.debouncedFetchAllGridImages({ force: true, preserveScroll: true });
    // ImageGrid's wsUpdateKey watcher, with the person scrolled down.
    refs.preserveScrollOnNextFetch.value = false;

    await vi.advanceTimersByTimeAsync(1000);

    expect(callbacks.onGridFetchDone).toHaveBeenCalledTimes(1);
    expect(callbacks.onGridFetchDone.mock.calls[0][0].fetchMode).toBe(
      "stream-in-place",
    );
  });

  it("keeps the place when a later call without it lands in the same window", async () => {
    vi.useFakeTimers();
    const { grid, callbacks } = loadedHarness();
    grid.debouncedFetchAllGridImages({ force: true, preserveScroll: true });
    grid.debouncedFetchAllGridImages({ force: true });

    await vi.advanceTimersByTimeAsync(1000);

    expect(callbacks.onGridFetchDone).toHaveBeenCalledTimes(1);
    expect(callbacks.onGridFetchDone.mock.calls[0][0].fetchMode).toBe(
      "stream-in-place",
    );
  });

  it("still reads the bare flag when the window closes, so a caller that clears it gets a fresh stream", async () => {
    vi.useFakeTimers();
    const { grid, refs, callbacks } = loadedHarness();
    // ImageGrid's gridVersion watcher: call, then clear the flag.
    refs.preserveScrollOnNextFetch.value = true;
    grid.debouncedFetchAllGridImages({ force: true });
    refs.preserveScrollOnNextFetch.value = false;

    await vi.advanceTimersByTimeAsync(1000);

    expect(callbacks.onGridFetchDone.mock.calls[0][0].fetchMode).toBe("stream");
  });

  it("does not carry the place into the next window", async () => {
    vi.useFakeTimers();
    const { grid, callbacks } = loadedHarness();
    grid.debouncedFetchAllGridImages({ force: true, preserveScroll: true });
    await vi.advanceTimersByTimeAsync(1000);
    grid.debouncedFetchAllGridImages({ force: true });
    await vi.advanceTimersByTimeAsync(1000);

    const modes = callbacks.onGridFetchDone.mock.calls.map((c) => c[0].fetchMode);
    expect(modes).toEqual(["stream-in-place", "stream"]);
  });

  it("hands a new sort's swap over whole, and leaves the scroll to it", async () => {
    const { grid, refs, callbacks } = loadedHarness();
    const old = refs.allGridImages.value;
    refs.preserveScrollOnNextFetch.value = true;
    const swapImages = vi.fn((apply) => {
      expect(refs.allGridImages.value).toBe(old);
      apply();
      expect(refs.allGridImages.value).toHaveLength(TOTAL);
    });

    await grid.fetchAllGridImages({ force: true, swapImages });

    expect(swapImages).toHaveBeenCalledTimes(1);
    expect(callbacks.onGridFetchDone.mock.calls[0][0].fetchMode).toBe(
      "stream-in-place",
    );
    expect(refs.pendingScrollTop.value).toBe(null);
  });

  it("empties the grid when a new sort fails, so no old order stays under it", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    const { grid, refs } = loadedHarness();
    streamPictures.mockRejectedValue(new Error("down"));
    const swapImages = vi.fn();

    const result = await grid.fetchAllGridImages({ force: true, swapImages });

    expect(result.success).toBe(false);
    expect(swapImages).not.toHaveBeenCalled();
    expect(refs.allGridImages.value).toEqual([]);
  });
});
