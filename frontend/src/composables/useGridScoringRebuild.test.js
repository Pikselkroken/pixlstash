import { describe, it, expect, vi } from "vitest";
import { ref } from "vue";
import { setActivePinia, createPinia } from "pinia";

import { useGridScoring } from "./useGridScoring.js";
import { listPicturesByIds } from "../api/pictures";
import { useSortStore } from "../stores/useSortStore";

vi.mock("../api/pictures", () => ({
  applyScores: vi.fn(() => Promise.resolve()),
  getGuestScores: vi.fn(),
  listPicturesByIds: vi.fn(),
  submitGuestScores: vi.fn(),
}));

// The grid keeps two lists: the cards on screen and the rows it last fetched.
// Several things rebuild the first from the second (expand or collapse stacks,
// a stack-count refresh after a WS event). A score applied only to the cards
// came back as the fetched value on the next rebuild, while the backend kept
// the new one: rate a card during a fresh grid load and the stars emptied.
describe("a score survives a rebuild from the last fetch", () => {
  it("writes the score into the fetched rows too", async () => {
    setActivePinia(createPinia());
    const fetched = [
      { id: 1, score: 0, idx: 0 },
      { id: 2, score: 0, idx: 1 },
    ];
    const lastFetchedGridImages = ref(fetched.map((img) => ({ ...img })));
    const allGridImages = ref(fetched.map((img) => ({ ...img })));
    // What the real rebuild does to the scores: cards from the fetched rows.
    const rebuildGridImagesFromLastFetch = () => {
      allGridImages.value = lastFetchedGridImages.value.map((img) => ({
        ...img,
      }));
    };
    const scoring = useGridScoring({
      backendUrl: "",
      allGridImages,
      lastFetchedGridImages,
      loadedRanges: ref([]),
      visibleStart: ref(0),
      visibleEnd: ref(2),
      renderBuffer: ref(0),
      imagesLoading: ref(false),
      lightboxOpen: ref(false),
      pendingLightboxGridRefresh: ref(false),
      preserveScrollOnNextFetch: ref(false),
      skipNextWsRefresh: ref(false),
      gridContainer: ref(null),
      guestSessionId: ref(null),
      guestConsentState: ref(null),
      guestScoreMap: ref(new Map()),
      guestConsentBannerVisible: ref(false),
      pendingGuestScoreIntent: ref(null),
      emit: vi.fn(),
      debouncedFetchAllGridImages: vi.fn(),
      fetchImageInfo: vi.fn(),
      rebuildGridImagesFromLastFetch,
      triggerNewImageHighlight: vi.fn(),
      updateVisibleThumbnails: vi.fn(),
      removeImagesById: vi.fn(),
    });

    await scoring.setScore(allGridImages.value[1], 4);
    expect(allGridImages.value.map((i) => i.score)).toEqual([0, 4]);

    rebuildGridImagesFromLastFetch();
    expect(allGridImages.value.map((i) => i.score)).toEqual([0, 4]);
  });
});

// An import announces its pictures to every open tab, which slots them into the
// rows it already holds instead of refetching the view.
describe("inserting new pictures into the fetched rows", () => {
  function mountScoring(rows, sort, descending) {
    setActivePinia(createPinia());
    const sortStore = useSortStore();
    sortStore.selectedSort = sort;
    sortStore.selectedDescending = descending;
    const lastFetchedGridImages = ref(rows);
    const triggerNewImageHighlight = vi.fn();
    const deps = {
      backendUrl: "",
      allGridImages: ref([]),
      lastFetchedGridImages,
      loadedRanges: ref([]),
      visibleStart: ref(0),
      visibleEnd: ref(0),
      renderBuffer: ref(0),
      imagesLoading: ref(false),
      lightboxOpen: ref(false),
      pendingLightboxGridRefresh: ref(false),
      preserveScrollOnNextFetch: ref(false),
      skipNextWsRefresh: ref(false),
      gridContainer: ref(null),
      guestSessionId: ref(null),
      guestConsentState: ref(null),
      guestScoreMap: ref(new Map()),
      guestConsentBannerVisible: ref(false),
      pendingGuestScoreIntent: ref(null),
      emit: vi.fn(),
      debouncedFetchAllGridImages: vi.fn(),
      fetchImageInfo: vi.fn(),
      rebuildGridImagesFromLastFetch: vi.fn(),
      rereadHeldStacks: vi.fn(),
      triggerNewImageHighlight,
      updateVisibleThumbnails: vi.fn(),
      removeImagesById: vi.fn(),
      searchResultsActive: ref(false),
      gridLoadEpoch: ref(0),
      buildPictureIdsQueryParams: () => "",
    };
    return { scoring: useGridScoring(deps), ...deps };
  }
  const day = (d) => new Date(Date.UTC(2026, 0, d)).toISOString();

  it("puts each picture where inserting them one at a time would", async () => {
    // Newest first. Row 4 is out of place, as after a date edit since the fetch.
    const rows = [
      { id: 1, created_at: day(20) },
      { id: 2, created_at: day(15) },
      { id: 3, created_at: day(15) },
      { id: 4, created_at: day(25) },
      { id: 5, created_at: day(10) },
    ];
    const { scoring, lastFetchedGridImages, triggerNewImageHighlight } =
      mountScoring(rows, "DATE", true);
    listPicturesByIds.mockResolvedValueOnce([
      { id: 10, created_at: day(15) },
      { id: 11, created_at: day(22) },
      { id: 2, created_at: day(15) },
      { id: 12, created_at: day(15) },
      { created_at: day(12) },
      { id: 13, created_at: day(5) },
      { id: 11, created_at: day(22) },
      { id: 14, created_at: day(30) },
      { id: 15, created_at: day(18) },
    ]);

    await scoring.insertGridImagesById([10, 11, 12, 13, 14, 15]);

    // A tie goes where the server puts it, by id in the sort's direction, so
    // the newer pictures come first; nothing passes the out-of-place row 4.
    expect(lastFetchedGridImages.value.map((img) => img.id)).toEqual([
      14, 11, 1, 15, 12, 10, 2, 3, 4, 5, 13,
    ]);
    expect(triggerNewImageHighlight).toHaveBeenCalledWith([
      "10",
      "11",
      "12",
      "13",
      "14",
      "15",
    ]);
  });

  // The server sorts by the sort's own column, puts a missing value (NULL)
  // first ascending and last descending, and breaks ties by id in the same
  // direction. A new import has no score yet.
  it("puts an unrated picture where the server does under a score sort", async () => {
    for (const [descending, rows, expected] of [
      [
        true,
        [
          { id: 5, score: 3 },
          { id: 4, score: null },
          { id: 3, score: null },
        ],
        [5, 9, 4, 3],
      ],
      [
        false,
        [
          { id: 3, score: null },
          { id: 4, score: null },
          { id: 5, score: 3 },
        ],
        [3, 4, 9, 5],
      ],
    ]) {
      const { scoring, lastFetchedGridImages } = mountScoring(
        rows,
        "SCORE",
        descending,
      );
      listPicturesByIds.mockResolvedValueOnce([{ id: 9, score: null }]);

      await scoring.insertGridImagesById([9]);

      expect(lastFetchedGridImages.value.map((img) => img.id)).toEqual(
        expected,
      );
    }
  });

  it("puts a picture by its pixel count under an image size sort", async () => {
    const rows = [
      { id: 1, width: 2000, height: 2000, score: null },
      { id: 2, width: 1000, height: 1000, score: null },
    ];
    const { scoring, lastFetchedGridImages } = mountScoring(
      rows,
      "IMAGE_SIZE",
      true,
    );
    listPicturesByIds.mockResolvedValueOnce([
      { id: 9, width: 480, height: 360, score: null },
    ]);

    await scoring.insertGridImagesById([9]);

    expect(lastFetchedGridImages.value.map((img) => img.id)).toEqual([1, 2, 9]);
  });

  it("puts a picture without a text score last under a text content sort", async () => {
    const { scoring, lastFetchedGridImages } = mountScoring(
      [
        { id: 1, text_score: 0.8, score: null },
        { id: 2, text_score: 0.2, score: null },
      ],
      "TEXT_CONTENT",
      true,
    );
    listPicturesByIds.mockResolvedValueOnce([
      { id: 9, text_score: null, score: null },
    ]);

    await scoring.insertGridImagesById([9]);

    expect(lastFetchedGridImages.value.map((img) => img.id)).toEqual([1, 2, 9]);
  });

  it.each([
    ["card", (scoring, card) => scoring.applyScore(card, 3)],
    [
      "selection",
      (scoring, card) => scoring.applyScoresForSelection([card.id], 3),
    ],
  ])(
    "moves a rated %s among its equals by id, as the server does",
    async (_, rate) => {
      const rows = [
        { id: 7, score: 3 },
        { id: 2, score: 3 },
        { id: 5, score: 1 },
      ];
      const { scoring, allGridImages } = mountScoring(rows, "SCORE", true);
      allGridImages.value = rows.map((img, idx) => ({ ...img, idx }));

      await rate(scoring, allGridImages.value[2]);

      expect(allGridImages.value.map((img) => img.id)).toEqual([7, 5, 2]);
    },
  );

  it("reads each row on screen a bounded number of times, however many arrive", async () => {
    const reads = new Map();
    const counted = (row) =>
      new Proxy(row, {
        get(target, key, receiver) {
          if (key === "id" || key === "created_at") {
            reads.set(target.id, (reads.get(target.id) || 0) + 1);
          }
          return Reflect.get(target, key, receiver);
        },
      });
    // Oldest first, and every arrival is newer: each one belongs at the end.
    const rows = Array.from({ length: 200 }, (_, i) =>
      counted({
        id: i + 1,
        created_at: new Date(Date.UTC(2020, 0, 1 + i)).toISOString(),
      }),
    );
    const { scoring, lastFetchedGridImages } = mountScoring(
      rows,
      "DATE",
      false,
    );
    const arrivals = Array.from({ length: 64 }, (_, i) => ({
      id: 1000 + i,
      created_at: day(1 + (i % 28)),
    }));
    listPicturesByIds.mockResolvedValueOnce(arrivals);

    await scoring.insertGridImagesById(arrivals.map((pic) => pic.id));

    expect(lastFetchedGridImages.value).toHaveLength(264);
    expect(Math.max(...reads.values())).toBeLessThan(10);
  });

  it("reloads the view for more new pictures than one id request can carry", async () => {
    listPicturesByIds.mockClear();
    const { scoring, debouncedFetchAllGridImages, preserveScrollOnNextFetch } =
      mountScoring([{ id: 1, created_at: day(1) }], "DATE", true);
    const ids = Array.from({ length: 1001 }, (_, i) => 100000 + i);

    await scoring.insertGridImagesById(ids);

    expect(listPicturesByIds).not.toHaveBeenCalled();
    expect(debouncedFetchAllGridImages).toHaveBeenCalledTimes(1);
    // The view's key is unchanged, so only a forced fetch gets past the
    // duplicate-fetch skip.
    expect(debouncedFetchAllGridImages).toHaveBeenCalledWith({ force: true });
    expect(preserveScrollOnNextFetch.value).toBe(true);
  });

  it("counts only the pictures not on screen toward that limit", async () => {
    listPicturesByIds.mockClear();
    const rows = Array.from({ length: 5 }, (_, i) => ({
      id: i + 1,
      created_at: day(1),
    }));
    const { scoring, debouncedFetchAllGridImages } = mountScoring(
      rows,
      "DATE",
      true,
    );
    const fresh = Array.from({ length: 1000 }, (_, i) => 100000 + i);
    listPicturesByIds.mockResolvedValueOnce([]);

    await scoring.insertGridImagesById([1, 2, 3, 4, 5, ...fresh]);

    expect(listPicturesByIds).toHaveBeenCalledTimes(1);
    expect(listPicturesByIds.mock.calls[0][0]).toHaveLength(1000);
    expect(debouncedFetchAllGridImages).not.toHaveBeenCalled();
  });

  it("leaves search results as they are for a picture already among them", async () => {
    listPicturesByIds.mockClear();
    // A scrapheap Undo while the removed tile is still mounted as a ghost.
    const { scoring, debouncedFetchAllGridImages, searchResultsActive } =
      mountScoring([{ id: 1, created_at: day(1) }], "DATE", true);
    searchResultsActive.value = true;

    await scoring.insertGridImagesById([1], { highlight: false });

    expect(debouncedFetchAllGridImages).not.toHaveBeenCalled();
    expect(listPicturesByIds).not.toHaveBeenCalled();
  });
});
