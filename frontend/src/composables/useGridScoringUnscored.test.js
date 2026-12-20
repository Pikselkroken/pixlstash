import { describe, it, expect, vi, beforeEach } from "vitest";
import { ref } from "vue";
import { setActivePinia, createPinia } from "pinia";

import { useFilterStore } from "../stores/useFilterStore.js";
import { useGridScoring } from "./useGridScoring.js";
import { applyScores, submitGuestScores } from "../api/pictures";
import { useNoticeStore } from "../stores/useNoticeStore.js";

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
  const guestConsentState = ref(null);
  const guestScoreMap = ref(new Map());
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
    guestConsentState,
    guestScoreMap,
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
  return {
    scoring,
    allGridImages,
    removeImagesById,
    skipNextWsRefresh,
    guestConsentState,
    guestScoreMap,
  };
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
});

// A server with too many visitors refuses new ones, and a link can be revoked.
describe("a visitor's rating the server refuses", () => {
  it.each([
    ["a click", "accepted", null],
    ["the click that accepted the cookie", null, "handleGuestConsentAccepted"],
    ["the click that refused the cookie", null, "handleGuestConsentRejected"],
  ])("puts the old stars back and says so after %s", async (_, state, answer) => {
    const h = makeHarness();
    h.guestConsentState.value = state;
    h.guestScoreMap.value = new Map([[1, 2]]);
    submitGuestScores.mockRejectedValueOnce(new Error("refused"));

    h.scoring.setGuestScore({ id: 1 }, 4);
    if (answer) h.scoring[answer]();
    expect(h.guestScoreMap.value.get(1)).toBe(4);

    await vi.waitFor(() =>
      expect(useNoticeStore().notices.map((n) => n.key)).toEqual(["score-set"]),
    );
    expect(h.guestScoreMap.value.get(1)).toBe(2);
  });

  it("keeps a newer saved rating when an older click is refused late", async () => {
    const h = makeHarness();
    h.guestConsentState.value = "accepted";
    h.guestScoreMap.value = new Map([[1, 2]]);
    const first = Promise.withResolvers();
    submitGuestScores.mockReturnValueOnce(first.promise);

    for (const stars of [4, 5, 4]) h.scoring.setGuestScore({ id: 1 }, stars);
    first.reject(new Error("refused"));

    await vi.waitFor(() => expect(useNoticeStore().notices).toHaveLength(1));
    expect(h.guestScoreMap.value.get(1)).toBe(4);
  });

  it("puts back the saved stars when two quick clicks are both refused", async () => {
    const h = makeHarness();
    h.guestConsentState.value = "accepted";
    h.guestScoreMap.value = new Map([[1, 2]]);
    submitGuestScores.mockRejectedValueOnce(new Error("refused"));
    submitGuestScores.mockRejectedValueOnce(new Error("refused"));

    for (const stars of [4, 5]) h.scoring.setGuestScore({ id: 1 }, stars);

    await vi.waitFor(() => expect(h.guestScoreMap.value.get(1)).toBe(2));
  });
});
