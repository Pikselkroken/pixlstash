import { describe, it, expect, vi, beforeEach } from "vitest";
import { ref } from "vue";
import { setActivePinia, createPinia } from "pinia";

import { useGridScoring } from "./useGridScoring.js";
import { applyScores } from "../api/pictures";
import { useSortStore } from "../stores/useSortStore.js";

vi.mock("../api/pictures", () => ({
  applyScores: vi.fn(() => Promise.resolve()),
  getGuestScores: vi.fn(),
  listPicturesByIds: vi.fn(),
  setPicturesFavourite: vi.fn(),
  submitGuestScores: vi.fn(),
}));

// Stars are drawn at once, as the heart is. A second press on a slow link then
// toggles from what the person sees, not from the score before the first press.
function makeHarness() {
  setActivePinia(createPinia());
  const rows = [
    { id: 1, score: 0, idx: 0 },
    { id: 2, score: 0, idx: 1 },
  ];
  const allGridImages = ref(rows.map((img) => ({ ...img })));
  const lastFetchedGridImages = ref(rows.map((img) => ({ ...img })));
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
    rebuildGridImagesFromLastFetch: vi.fn(),
    triggerNewImageHighlight: vi.fn(),
    updateVisibleThumbnails: vi.fn(),
    removeImagesById: vi.fn(),
  });
  const card = (id) => allGridImages.value.find((img) => img.id === id);
  const fetched = (id) =>
    lastFetchedGridImages.value.find((img) => img.id === id);
  return { scoring, card, fetched, allGridImages };
}

/** An applyScores call that answers only when told to. */
function holdNextApply() {
  const held = {};
  applyScores.mockImplementationOnce(
    () =>
      new Promise((resolve, reject) => {
        held.resolve = resolve;
        held.reject = reject;
      }),
  );
  return held;
}

const payloads = () => applyScores.mock.calls.map(([payload]) => payload);

beforeEach(() => {
  applyScores.mockReset();
  applyScores.mockImplementation(() => Promise.resolve());
});

describe("rating from the grid", () => {
  it("draws the stars before the server answers", () => {
    const h = makeHarness();
    holdNextApply();
    h.scoring.setScore(h.card(2), 3);
    expect(h.card(2).score).toBe(3);
    expect(h.fetched(2).score).toBe(3);
  });

  it("toggles a second press from the stars on screen", async () => {
    const h = makeHarness();
    const first = holdNextApply();
    const second = holdNextApply();
    // Two clicks on the second star: 2, then off.
    const a = h.scoring.setScore(h.card(1), 2);
    const b = h.scoring.setScore(h.card(1), 2);
    expect(payloads()).toEqual([{ 1: 2 }, { 1: 0 }]);
    first.resolve();
    second.resolve();
    await Promise.all([a, b]);
    expect(h.card(1).score).toBe(0);
  });

  it("keeps the later rating when an earlier answer comes back last", async () => {
    const h = makeHarness();
    const first = holdNextApply();
    const second = holdNextApply();
    const a = h.scoring.setScore(h.card(1), 2);
    const b = h.scoring.setScore(h.card(1), 4);
    second.resolve();
    await b;
    first.resolve();
    await a;
    expect(h.card(1).score).toBe(4);
  });

  it("keeps the new stars over a refetch that lands before the answer", async () => {
    const h = makeHarness();
    const held = holdNextApply();
    const a = h.scoring.setScore(h.card(2), 3);
    // The rows a fetch started before the press brings back.
    h.allGridImages.value = h.allGridImages.value.map((img) => ({
      ...img,
      score: 0,
    }));
    held.resolve();
    await a;
    expect(h.card(2).score).toBe(3);
  });

  it("puts the old stars back when the server refuses", async () => {
    const h = makeHarness();
    applyScores.mockRejectedValueOnce(new Error("refused"));
    expect(await h.scoring.applyScore(h.card(2), 5)).toBe(false);
    expect(h.card(2).score).toBe(0);
    expect(h.fetched(2).score).toBe(0);
  });

  it("does not put back stars over a later rating", async () => {
    const h = makeHarness();
    const first = holdNextApply();
    holdNextApply();
    const a = h.scoring.applyScore(h.card(1), 2);
    h.scoring.applyScore(h.card(1), 4);
    first.reject(new Error("refused"));
    expect(await a).toBe(false);
    expect(h.card(1).score).toBe(4);
  });

  it("puts back the stored score when two waiting presses are both refused", async () => {
    const h = makeHarness();
    const first = holdNextApply();
    const second = holdNextApply();
    const a = h.scoring.applyScore(h.card(1), 2);
    const b = h.scoring.applyScore(h.card(1), 4);
    first.reject(new Error("refused"));
    second.reject(new Error("refused"));
    await Promise.all([a, b]);
    expect(h.card(1).score).toBe(0);
    expect(h.fetched(1).score).toBe(0);
  });

  it("puts back an earlier press once it was stored", async () => {
    const h = makeHarness();
    const first = holdNextApply();
    const second = holdNextApply();
    const a = h.scoring.applyScore(h.card(1), 2);
    const b = h.scoring.applyScore(h.card(1), 4);
    first.resolve();
    await a;
    second.reject(new Error("refused"));
    await b;
    expect(h.card(1).score).toBe(2);
  });

  it("does not move a card by an earlier answer under the score sort", async () => {
    const h = makeHarness();
    useSortStore().selectedSort = "SCORE";
    const first = holdNextApply();
    const second = holdNextApply();
    const a = h.scoring.applyScore(h.card(1), 2);
    const b = h.scoring.applyScore(h.card(1), 4);
    first.resolve();
    await a;
    expect(h.card(1).score).toBe(4);
    second.resolve();
    await b;
    expect(h.card(1).score).toBe(4);
  });

  // Whether the refusal is also reported is #4049's part; here only the stars.
  it("puts a selection's stars back when the server refuses", async () => {
    const h = makeHarness();
    applyScores.mockRejectedValueOnce(new Error("refused"));
    await h.scoring.applyScoresForSelection([1, 2], 4).catch(() => {});
    expect([h.card(1).score, h.card(2).score]).toEqual([0, 0]);
  });
});
