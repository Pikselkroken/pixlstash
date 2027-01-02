import { describe, it, expect, vi, beforeEach } from "vitest";
import { ref } from "vue";
import { setActivePinia, createPinia } from "pinia";

import { useFilterStore } from "../stores/useFilterStore.js";
import { useNoticeStore } from "../stores/useNoticeStore.js";
import { useGridScoring } from "./useGridScoring.js";
import { applyScores } from "../api/pictures";

vi.mock("../api/pictures", () => ({
  applyScores: vi.fn(() => Promise.resolve()),
  getGuestScores: vi.fn(),
  listPicturesByIds: vi.fn(),
  submitGuestScores: vi.fn(),
}));

// With the unscored filter on, a scored picture no longer matches the view. It
// is removed from the loaded list on the optimistic path rather than by a
// refetch, so rating straight through a backlog stays smooth.
function makeHarness() {
  setActivePinia(createPinia());
  const allGridImages = ref([
    { id: 1, score: 0, idx: 0 },
    { id: 2, score: 0, idx: 1 },
    { id: 3, score: null, idx: 2 },
  ]);
  const removeImagesById = vi.fn((ids) => {
    const drop = new Set(ids.map(String));
    allGridImages.value = allGridImages.value.filter(
      (img) => !drop.has(String(img.id)),
    );
  });
  const skipNextWsRefresh = ref(false);
  const scoring = useGridScoring({
    backendUrl: "",
    allGridImages,
    lastFetchedGridImages: ref([]),
    loadedRanges: ref([]),
    visibleStart: ref(0),
    visibleEnd: ref(3),
    renderBuffer: ref(0),
    imagesLoading: ref(false),
    lightboxOpen: ref(false),
    pendingLightboxGridRefresh: ref(false),
    preserveScrollOnNextFetch: ref(false),
    skipNextWsRefresh,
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
    triggerNewImageHighlight: vi.fn(),
    updateVisibleThumbnails: vi.fn(),
    removeImagesById,
  });
  return { scoring, allGridImages, removeImagesById, skipNextWsRefresh };
}

beforeEach(() => {
  applyScores.mockClear();
});

describe("scoring while the unscored filter is on", () => {
  it("drops a picture that just got a 1-5 score", async () => {
    const h = makeHarness();
    useFilterStore().unscoredOnlyFilter = true;
    await h.scoring.applyScoresByEntries([["2", 4]]);
    expect(h.removeImagesById).toHaveBeenCalledWith(["2"]);
    expect(h.allGridImages.value.map((i) => i.id)).toEqual([1, 3]);
  });

  it("keeps a picture scored back to 0, which is still unscored", async () => {
    const h = makeHarness();
    useFilterStore().unscoredOnlyFilter = true;
    await h.scoring.applyScoresByEntries([
      ["1", 0],
      ["3", 5],
    ]);
    expect(h.removeImagesById).toHaveBeenCalledWith(["3"]);
    expect(h.allGridImages.value.map((i) => i.id)).toEqual([1, 2]);
  });

  it("keeps a scored picture when a score range sits beside unscored", async () => {
    const h = makeHarness();
    const store = useFilterStore();
    store.minScoreFilter = 3;
    store.unscoredOnlyFilter = true;
    await h.scoring.applyScoresByEntries([["2", 4]]);
    expect(h.removeImagesById).not.toHaveBeenCalled();
  });

  it("drops a picture scored below the range that sits beside unscored", async () => {
    const h = makeHarness();
    const store = useFilterStore();
    store.minScoreFilter = 3;
    store.unscoredOnlyFilter = true;
    await h.scoring.applyScoresByEntries([["2", 1]]);
    expect(h.removeImagesById).toHaveBeenCalledWith(["2"]);
  });

  it("removes nothing when the filter is off", async () => {
    const h = makeHarness();
    await h.scoring.applyScoresByEntries([["2", 4]]);
    expect(h.removeImagesById).not.toHaveBeenCalled();
    expect(h.allGridImages.value.map((i) => i.score)).toEqual([0, 4, null]);
  });
});

// The lightbox puts its own copy back when applyScore says nothing was stored.
describe("a rating the server refuses", () => {
  it("says so, and leaves the next live refresh alone", async () => {
    const h = makeHarness();
    expect(await h.scoring.applyScore({ id: 1 }, 3)).toBe(true);
    applyScores.mockRejectedValueOnce(new Error("refused"));
    expect(await h.scoring.applyScore({ id: 2 }, 4)).toBe(false);
    expect(h.skipNextWsRefresh.value).toBe(false);
    expect(h.allGridImages.value.find((i) => i.id === 2).score).toBe(0);
  });

  it("keeps the old score on a picture a locked set freezes, and says so", async () => {
    const h = makeHarness();
    const notices = useNoticeStore();
    const warning = vi.spyOn(notices, "warning");
    const scores = () => h.allGridImages.value.map((i) => i.score);

    applyScores.mockResolvedValueOnce({ skipped_locked: [2] });
    await h.scoring.applyScoresForSelection([1, 2], 4);
    expect(scores()).toEqual([4, 0, null]);
    expect(warning.mock.lastCall[0]).toBe(
      "Rated 1 picture; 1 is in a locked set and was skipped.",
    );

    applyScores.mockResolvedValueOnce({ skipped_locked: [2] });
    expect(await h.scoring.applyScore({ id: 2 }, 5)).toBe(false);
    expect(scores()).toEqual([4, 0, null]);
    expect(h.skipNextWsRefresh.value).toBe(false);
    expect(warning.mock.lastCall[0]).toBe(
      "Nothing was rated; the picture is in a locked set.",
    );
  });

  it("leaves the next live refresh alone when the others had that score already", async () => {
    const h = makeHarness();
    applyScores.mockResolvedValueOnce({ updated_ids: [1], skipped_locked: [2] });
    await h.scoring.applyScoresByEntries([["1", 3], ["2", 3]]);
    expect(h.skipNextWsRefresh.value).toBe(true);

    applyScores.mockResolvedValueOnce({ updated_ids: [], skipped_locked: [2] });
    await h.scoring.applyScoresByEntries([["1", 3], ["2", 3]]);
    expect(h.skipNextWsRefresh.value).toBe(false);
  });
});
