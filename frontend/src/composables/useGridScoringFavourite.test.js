import { describe, it, expect, vi, beforeEach } from "vitest";
import { ref } from "vue";
import { setActivePinia, createPinia } from "pinia";

import { useFilterStore } from "../stores/useFilterStore.js";
import { useGridScoring } from "./useGridScoring.js";
import { applyScores, setPicturesFavourite } from "../api/pictures";
import { setStackMemberPosition } from "../api/stacks";
import { useNoticeStore } from "../stores/useNoticeStore.js";

vi.mock("../api/pictures", () => ({
  applyScores: vi.fn(() => Promise.resolve()),
  getGuestScores: vi.fn(),
  listPicturesByIds: vi.fn(),
  setPicturesFavourite: vi.fn(() => Promise.resolve({ updated_ids: [] })),
  submitGuestScores: vi.fn(),
}));
vi.mock("../api/stacks", () => ({
  setStackMemberPosition: vi.fn(() => Promise.resolve({})),
}));

// The heart is drawn at once, put back if the server refuses, and a picture
// unfavourited under "Favourites only" leaves the loaded list.
function makeHarness() {
  setActivePinia(createPinia());
  const allGridImages = ref([
    { id: 1, favourite: true, idx: 0 },
    { id: 2, favourite: false, idx: 1 },
    { id: 3, favourite: true, idx: 2 },
  ]);
  const removeImagesById = vi.fn((ids) => {
    const drop = new Set(ids.map(String));
    allGridImages.value = allGridImages.value.filter(
      (img) => !drop.has(String(img.id)),
    );
  });
  const debouncedFetchAllGridImages = vi.fn();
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
    skipNextWsRefresh: ref(false),
    gridContainer: ref(null),
    guestSessionId: ref(null),
    guestConsentState: ref(null),
    guestScoreMap: ref(new Map()),
    guestConsentBannerVisible: ref(false),
    pendingGuestScoreIntent: ref(null),
    emit: vi.fn(),
    debouncedFetchAllGridImages,
    fetchImageInfo: vi.fn(),
    rebuildGridImagesFromLastFetch: vi.fn(),
    triggerNewImageHighlight: vi.fn(),
    updateVisibleThumbnails: vi.fn(),
    removeImagesById,
  });
  const hearts = () => allGridImages.value.map((img) => img.favourite);
  return { scoring, hearts, removeImagesById, debouncedFetchAllGridImages };
}

beforeEach(() => {
  setPicturesFavourite.mockClear();
  setStackMemberPosition.mockClear();
});

describe("favouriting from the grid", () => {
  it("favourites a mixed selection, unfavourites an all-favourite one", async () => {
    const h = makeHarness();
    await h.scoring.toggleFavourite([1, 2]);
    expect(setPicturesFavourite).toHaveBeenLastCalledWith([1, 2], true);
    expect(h.hearts()).toEqual([true, true, true]);

    await h.scoring.toggleFavourite([1, 3]);
    expect(setPicturesFavourite).toHaveBeenLastCalledWith([1, 3], false);
    expect(h.hearts()).toEqual([false, true, false]);
  });

  it("puts each heart back as it was when the server refuses", async () => {
    const h = makeHarness();
    setPicturesFavourite.mockRejectedValueOnce(new Error("refused"));
    await h.scoring.toggleFavourite([1, 2]);
    expect(h.hearts()).toEqual([true, false, true]);
  });

  // The lightbox holds its own copy of the heart and reverts it on false.
  it("says whether the change was stored", async () => {
    const h = makeHarness();
    expect(await h.scoring.setFavourite([2], true)).toBe(true);
    setPicturesFavourite.mockRejectedValueOnce(new Error("refused"));
    expect(await h.scoring.setFavourite([2], false)).toBe(false);
  });

  it("drops an unfavourited picture only while Favourites only is on", async () => {
    const h = makeHarness();
    await h.scoring.setFavourite([1], false);
    expect(h.removeImagesById).not.toHaveBeenCalled();

    useFilterStore().favouriteOnlyFilter = true;
    await h.scoring.setFavourite([3], false);
    expect(h.removeImagesById).toHaveBeenCalledWith(["3"]);
  });
});

// With the server out of reach, the notice says so instead of stopping at
// "Couldn't set that score." with no reason.
describe("a rating or heart the server never got", () => {
  const offline = () =>
    Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" });
  const notice = (key) => useNoticeStore().notices.find((n) => n.key === key);

  it("says the server could not be reached", async () => {
    const h = makeHarness();
    vi.spyOn(console, "error").mockImplementation(() => {});
    applyScores.mockRejectedValueOnce(offline());
    expect(await h.scoring.applyScore({ id: 2 }, 4)).toBe(false);
    expect(notice("score-set").text).toBe(
      "Couldn't set that score. The PixlStash server could not be reached.",
    );

    setPicturesFavourite.mockRejectedValueOnce(offline());
    expect(await h.scoring.setFavourite([2], true)).toBe(false);
    expect(notice("favourite-set").text).toContain(
      "The PixlStash server could not be reached.",
    );
  });
});

// Hearting a stacked picture makes it the cover (#3318): the grid refetches the
// new leaders and the receipt offers the old cover back.
describe("a heart that moves a stack cover", () => {
  it("refetches, says so, and Keep the old cover puts it back", async () => {
    const h = makeHarness();
    setPicturesFavourite.mockResolvedValueOnce({
      updated_ids: [2],
      covers_changed: [{ stack_id: 7, picture_id: 2, previous_cover_id: 5 }],
    });
    await h.scoring.setFavourite([2], true);

    expect(h.debouncedFetchAllGridImages).toHaveBeenCalledWith({ force: true });
    const notices = useNoticeStore();
    const notice = notices.notices.find((n) => n.key === "favourite-cover");
    expect(notice.text).toBe("Favourited. It is now the cover of this stack.");
    expect(notice.action.label).toBe("Keep the old cover");

    await notice.action.handler();
    expect(setStackMemberPosition).toHaveBeenCalledWith(7, 5, 0, {
      batchId: expect.stringMatching(/^cli-/),
    });
  });

  it("counts the stacks when a bulk heart moves several covers", async () => {
    const h = makeHarness();
    setPicturesFavourite.mockResolvedValueOnce({
      updated_ids: [1, 2],
      covers_changed: [
        { stack_id: 7, picture_id: 2, previous_cover_id: 5 },
        { stack_id: 8, picture_id: 1, previous_cover_id: 6 },
      ],
    });
    await h.scoring.setFavourite([1, 2], true);
    const notice = useNoticeStore().notices.find(
      (n) => n.key === "favourite-cover",
    );
    expect(notice.text).toBe("Favourited. It is now the cover of 2 stacks.");
    await notice.action.handler();
    const batch = setStackMemberPosition.mock.calls[0][3];
    expect(setStackMemberPosition.mock.calls).toEqual([
      [7, 5, 0, batch],
      [8, 6, 0, batch],
    ]);
  });

  it("says nothing when no cover moved", async () => {
    const h = makeHarness();
    setPicturesFavourite.mockResolvedValueOnce({ updated_ids: [2], covers_changed: [] });
    await h.scoring.setFavourite([2], true);
    expect(h.debouncedFetchAllGridImages).not.toHaveBeenCalled();
    expect(
      useNoticeStore().notices.some((n) => n.key === "favourite-cover"),
    ).toBe(false);
  });
});
