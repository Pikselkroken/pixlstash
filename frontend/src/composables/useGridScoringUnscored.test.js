import { describe, it, expect, vi, beforeEach } from "vitest";
import { ref } from "vue";
import { setActivePinia, createPinia } from "pinia";

import { useFilterStore } from "../stores/useFilterStore.js";
import { useSortStore } from "../stores/useSortStore.js";
import { useGridScoring } from "./useGridScoring.js";
import { applyScores } from "../api/pictures";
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
});

describe("a rating that changes nothing", () => {
  it("skips no later refresh, as the server sends no event for it", async () => {
    const h = makeHarness();
    applyScores.mockResolvedValueOnce({ updated_ids: [] });
    await h.scoring.applyScore({ id: 2 }, 4);
    expect(h.skipNextWsRefresh.value).toBe(false);
  });
});

// One request for a whole library would hold up every other write on the server.
describe("rating a large selection", () => {
  const ids = Array.from({ length: 2500 }, (_, i) => i + 1);
  const harness = () => {
    const h = makeHarness();
    h.allGridImages.value = ids.map((id, idx) => ({ id, score: 0, idx }));
    return h;
  };

  it("sends requests of at most 1,000 pictures that are one undo", async () => {
    const h = harness();
    const skips = [];
    const answerAndEcho = async () => {
      skips.push(h.skipNextWsRefresh.value);
      h.skipNextWsRefresh.value = false;
    };
    applyScores
      .mockImplementationOnce(answerAndEcho)
      .mockImplementationOnce(answerAndEcho)
      .mockImplementationOnce(answerAndEcho);
    await h.scoring.applyScoresForSelection(ids, 4);
    expect(skips).toEqual([true, true, true]);
    const { calls } = applyScores.mock;
    expect(calls.map(([scores]) => Object.keys(scores).length)).toEqual([
      1000, 1000, 500,
    ]);
    expect(Object.assign({}, ...calls.map(([scores]) => scores))).toEqual(
      Object.fromEntries(ids.map((id) => [id, 4])),
    );
    expect(new Set(calls.map((call) => call[1].batchId)).size).toBe(1);
    expect(h.allGridImages.value.every((img) => img.score === 4)).toBe(true);
  });

  it("keeps the ratings that were stored when a later request fails", async () => {
    const h = harness();
    applyScores.mockResolvedValueOnce().mockRejectedValueOnce({
      response: { data: { detail: "Library is busy" } },
    });
    await h.scoring.applyScoresForSelection(ids, 4);
    expect(applyScores).toHaveBeenCalledTimes(2);
    expect(h.allGridImages.value.filter((img) => img.score === 4)).toHaveLength(
      1000,
    );
    expect(h.skipNextWsRefresh.value).toBe(false);
    expect(
      useNoticeStore().notices.find((n) => n.key === "score-set").text,
    ).toBe("Rated only 1,000 of 2,500 pictures. Library is busy");
  });

  // The server lets no batch go on below a change that was saved meanwhile.
  it("sends the rest as a second undo when another change was saved", async () => {
    const h = harness();
    applyScores
      .mockResolvedValueOnce()
      .mockRejectedValueOnce({ response: { status: 409 } });
    await h.scoring.applyScoresForSelection(ids, 4);
    const { calls } = applyScores.mock;
    expect(calls.map(([scores]) => Object.keys(scores).length)).toEqual([
      1000, 1000, 1000, 500,
    ]);
    const batches = calls.map((call) => call[1].batchId);
    expect(batches[1]).toBe(batches[0]);
    expect(batches[2]).not.toBe(batches[0]);
    expect(batches[3]).toBe(batches[2]);
    expect(h.allGridImages.value.every((img) => img.score === 4)).toBe(true);
  });

  it("stops when a part is refused twice", async () => {
    const h = harness();
    const refusal = {
      response: { status: 409, data: { detail: "Another change was saved" } },
    };
    applyScores
      .mockResolvedValueOnce()
      .mockRejectedValueOnce(refusal)
      .mockRejectedValueOnce(refusal);
    await h.scoring.applyScoresForSelection(ids, 4);
    expect(applyScores).toHaveBeenCalledTimes(3);
    expect(
      useNoticeStore().notices.find((n) => n.key === "score-set").text,
    ).toBe("Rated only 1,000 of 2,500 pictures. Another change was saved");
  });

  it("keeps a newer rating given while later requests ran", async () => {
    const h = harness();
    applyScores
      .mockResolvedValueOnce({ updated_ids: [1] })
      .mockImplementationOnce(async () => {
        await h.scoring.applyScore({ id: 1 }, 2);
        throw new Error("refused");
      });
    await h.scoring.applyScoresForSelection(ids, 4);
    expect(h.allGridImages.value.slice(0, 2).map((img) => img.score)).toEqual([
      2, 4,
    ]);
  });

  // The server sees no change in "no stars" on a picture it holds unrated, as
  // the older gesture has not reached it yet. So the older one leaves it out.
  it.each([
    ["one picture", (h) => h.scoring.applyScore({ id: 2400 }, 0)],
    ["a selection", (h) => h.scoring.applyScoresForSelection([2400], 0)],
  ])("leaves out a picture rated again as %s", async (_, rateAgain) => {
    const h = harness();
    applyScores.mockImplementationOnce(async () => {
      await rateAgain(h);
      return { updated_ids: [1] };
    });
    await h.scoring.applyScoresForSelection(ids, 4);
    const sent = applyScores.mock.calls.map(([scores]) => scores);
    expect(sent.map((scores) => Object.keys(scores).length)).toEqual([
      1000, 1, 1000, 499,
    ]);
    expect(sent[3]).not.toHaveProperty("2400");
    expect(
      h.allGridImages.value.filter((c) => c.score !== 4).map((c) => c.id),
    ).toEqual([2400]);
  });

  it("moves the rated cards when the grid is sorted by score", async () => {
    const h = harness();
    Object.assign(useSortStore(), {
      selectedSort: "SCORE",
      selectedDescending: true,
    });
    await h.scoring.applyScoresForSelection(ids.slice(500), 4);
    expect(h.allGridImages.value.map((img) => img.id)).toEqual([
      ...ids.slice(500),
      ...ids.slice(0, 500),
    ]);
  });

  it("skips no later refresh when the last request changed nothing", async () => {
    const h = harness();
    applyScores.mockImplementationOnce(async () => {
      // Its echo arrives and uses up the skip. The later ones send none.
      h.skipNextWsRefresh.value = false;
      return { updated_ids: [1] };
    });
    await h.scoring.applyScoresForSelection(ids, 4);
    expect(h.skipNextWsRefresh.value).toBe(false);
  });

  it("says so when nothing was stored", async () => {
    const h = harness();
    applyScores.mockRejectedValueOnce(new Error("refused"));
    await h.scoring.applyScoresForSelection([1, 2], 4);
    expect(h.allGridImages.value.some((img) => img.score === 4)).toBe(false);
    expect(
      useNoticeStore().notices.find((n) => n.key === "score-set").text,
    ).toMatch(/^Couldn't set that score\./);
  });
});
