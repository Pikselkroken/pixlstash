import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { flushPromises } from "@vue/test-utils";
import { ref } from "vue";
import { setActivePinia, createPinia } from "pinia";

import { useFilterStore } from "../stores/useFilterStore.js";
import { useGridScoring } from "./useGridScoring.js";
import { applyScores, setPicturesFavourite } from "../api/pictures";
import { setStackMemberPosition } from "../api/stacks";
import { useNoticeStore } from "../stores/useNoticeStore.js";
import { useOperationStore } from "../stores/useOperationStore.js";
import { notifySessionReset } from "../utils/apiClient";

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
  const lastFetchedGridImages = ref([]);
  const removeImagesById = vi.fn((ids) => {
    const drop = new Set(ids.map(String));
    allGridImages.value = allGridImages.value.filter(
      (img) => !drop.has(String(img.id)),
    );
  });
  const debouncedFetchAllGridImages = vi.fn();
  const skipNextWsRefresh = ref(false);
  const scoring = useGridScoring({
    backendUrl: "",
    allGridImages,
    lastFetchedGridImages,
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
    debouncedFetchAllGridImages,
    fetchImageInfo: vi.fn(),
    rebuildGridImagesFromLastFetch: vi.fn(),
    triggerNewImageHighlight: vi.fn(),
    updateVisibleThumbnails: vi.fn(),
    removeImagesById,
  });
  const hearts = () => allGridImages.value.map((img) => img.favourite);
  return {
    scoring,
    allGridImages,
    lastFetchedGridImages,
    hearts,
    removeImagesById,
    debouncedFetchAllGridImages,
    skipNextWsRefresh,
  };
}

beforeEach(() => {
  applyScores.mockClear();
  setPicturesFavourite.mockClear();
  setStackMemberPosition.mockClear();
});
afterEach(async () => {
  // All grids share what is under way, so no test may leave a request open.
  while (unanswered.size) {
    for (const request of unanswered) request.resolve({ updated_ids: [] });
    unanswered.clear();
    await flushPromises();
  }
  applyScores.mockImplementation(() => Promise.resolve());
  setPicturesFavourite.mockImplementation(() =>
    Promise.resolve({ updated_ids: [] }),
  );
});

describe("favouriting from the grid", () => {
  it("favourites a mixed selection, unfavourites an all-favourite one", async () => {
    const h = makeHarness();
    await h.scoring.toggleFavourite([1, 2]);
    expect(setPicturesFavourite).toHaveBeenLastCalledWith([1, 2], true, {
      batchId: expect.stringMatching(/^cli-/),
    });
    expect(h.hearts()).toEqual([true, true, true]);

    await h.scoring.toggleFavourite([1, 3]);
    expect(setPicturesFavourite).toHaveBeenLastCalledWith([1, 3], false, {
      batchId: expect.stringMatching(/^cli-/),
    });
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

// One request for a whole library would hold up every other write on the server.
describe("hearting a large selection", () => {
  const ids = Array.from({ length: 2500 }, (_, i) => i + 1);

  it("sends requests of at most 1,000 pictures that are one undo", async () => {
    const h = makeHarness();
    expect(await h.scoring.setFavourite(ids, true)).toBe(true);
    const { calls } = setPicturesFavourite.mock;
    expect(calls.map(([chunk]) => chunk.length)).toEqual([1000, 1000, 500]);
    expect(calls.flatMap(([chunk]) => chunk)).toEqual(ids);
    expect(new Set(calls.map((call) => call[2].batchId)).size).toBe(1);
  });

  it("keeps the hearts that were stored when a later request fails", async () => {
    const h = makeHarness();
    h.allGridImages.value = [1, 1500].map((id) => ({ id, favourite: true }));
    useFilterStore().favouriteOnlyFilter = true;
    setPicturesFavourite
      .mockResolvedValueOnce({ updated_ids: ids.slice(0, 1000) })
      .mockRejectedValueOnce({
        response: { data: { detail: "Library is busy" } },
      });
    expect(await h.scoring.setFavourite(ids, false)).toBe(true);
    expect(setPicturesFavourite).toHaveBeenCalledTimes(2);
    expect(h.allGridImages.value).toEqual([{ id: 1500, favourite: true }]);
    expect(
      useNoticeStore().notices.find((n) => n.key === "favourite-set").text,
    ).toBe("Unfavourited only 1,000 of 2,500 pictures. Library is busy");
  });

  it("keeps a heart the user changed while later requests ran", async () => {
    const h = makeHarness();
    h.allGridImages.value = [
      { id: 1, favourite: false },
      { id: 1500, favourite: false },
      { id: 2400, favourite: true },
    ];
    setPicturesFavourite
      .mockResolvedValueOnce({ updated_ids: [1] })
      .mockImplementationOnce(async () => {
        await h.scoring.setFavourite([1, 2400], false);
        throw new Error("refused");
      });
    await h.scoring.setFavourite(ids, true);
    expect(h.hearts()).toEqual([false, false, false]);
  });

  it("empties Favourites only as each request is stored", async () => {
    const h = makeHarness();
    h.allGridImages.value = [1, 1500].map((id) => ({ id, favourite: true }));
    useFilterStore().favouriteOnlyFilter = true;
    const shown = [];
    const look = async () => {
      shown.push(h.allGridImages.value.map((img) => img.id));
      return { updated_ids: [1] };
    };
    setPicturesFavourite
      .mockImplementationOnce(look)
      .mockImplementationOnce(look)
      .mockImplementationOnce(look);
    await h.scoring.setFavourite(ids, false);
    expect(shown).toEqual([[1, 1500], [1500], []]);
  });

  it("skips no later refresh when the last request changed nothing", async () => {
    const h = makeHarness();
    setPicturesFavourite.mockImplementationOnce(async () => {
      // Its echo arrives and uses up the skip. The later ones send none.
      h.skipNextWsRefresh.value = false;
      return { updated_ids: [1] };
    });
    await h.scoring.setFavourite(ids, true);
    expect(h.skipNextWsRefresh.value).toBe(false);
  });

  // The server picks a stack's new cover from the pictures of one request, so
  // a stack cut in two ended with another cover than one request gives.
  it("keeps the members of one stack in one request", async () => {
    const h = makeHarness();
    h.allGridImages.value = ids.map((id) => ({
      id,
      favourite: false,
      stack_id: id === 1 || id === 1001 ? 7 : null,
    }));
    await h.scoring.setFavourite(ids, true);
    const parts = setPicturesFavourite.mock.calls.map(([part]) => part);
    expect(parts.map((part) => part.length)).toEqual([1000, 1000, 500]);
    expect(parts[0]).toEqual(expect.arrayContaining([1, 1001]));
    expect(parts.flat().sort((x, y) => x - y)).toEqual(ids);
  });

  it("sends a stack of more than 1,000 pictures whole", async () => {
    const h = makeHarness();
    h.allGridImages.value = ids.map((id) => ({
      id,
      favourite: false,
      stack_id: id > 500 && id <= 1700 ? 7 : null,
    }));
    await h.scoring.setFavourite(ids, true);
    expect(
      setPicturesFavourite.mock.calls.map(([part]) => part.length),
    ).toEqual([500, 1200, 800]);
  });

  // The server sees no change in the newer request, as the older one has not
  // reached that picture yet. So the older one has to leave it out.
  it.each([true, false])(
    "leaves out a picture the user changed again (hearting: %s)",
    async (on) => {
      const h = makeHarness();
      h.allGridImages.value = ids.map((id) => ({ id, favourite: !on }));
      setPicturesFavourite.mockImplementationOnce(async () => {
        await h.scoring.setFavourite([2400], !on);
        return { updated_ids: [1] };
      });
      await h.scoring.setFavourite(ids, on);
      const { calls } = setPicturesFavourite.mock;
      expect(calls.map(([part]) => part.length)).toEqual([1000, 1, 1000, 499]);
      expect(calls[3][0]).not.toContain(2400);
      expect(h.allGridImages.value.filter((c) => c.favourite !== on)).toEqual([
        { id: 2400, favourite: !on },
      ]);
    },
  );

  it("still sends a picture when the newer change to it is refused", async () => {
    const h = makeHarness();
    h.allGridImages.value = [{ id: 2400, favourite: false }];
    setPicturesFavourite
      .mockImplementationOnce(async () => {
        await h.scoring.setFavourite([2400], false);
        return { updated_ids: [1] };
      })
      .mockRejectedValueOnce(new Error("refused"));
    await h.scoring.setFavourite(ids, true);
    expect(setPicturesFavourite.mock.calls[3][0]).toContain(2400);
    expect(h.hearts()).toEqual([true]);
  });

  it("puts a heart back when it was left out and the newer change is refused", async () => {
    const h = makeHarness();
    h.allGridImages.value = [{ id: 1500, favourite: false }];
    let newer;
    let refuse;
    setPicturesFavourite
      .mockImplementationOnce(async () => {
        newer = h.scoring.setFavourite([1500], false);
        return { updated_ids: [1] };
      })
      .mockImplementationOnce(
        () => new Promise((_, reject) => (refuse = reject)),
      )
      .mockResolvedValueOnce({ updated_ids: [1001] })
      .mockImplementationOnce(async () => {
        refuse(new Error("refused"));
        await newer;
        return { updated_ids: [2001] };
      });
    await h.scoring.setFavourite(ids, true);
    expect(setPicturesFavourite.mock.calls[2][0]).not.toContain(1500);
    expect(h.hearts()).toEqual([false]);
  });

  it("keeps a picture in Favourites only that was hearted again at once", async () => {
    const h = makeHarness();
    h.allGridImages.value = [1, 2].map((id) => ({ id, favourite: true }));
    useFilterStore().favouriteOnlyFilter = true;
    let again;
    setPicturesFavourite.mockImplementationOnce(async () => {
      again = h.scoring.setFavourite([2], true);
      return { updated_ids: [1, 2] };
    });
    await h.scoring.setFavourite([1, 2], false);
    await again;
    expect(h.allGridImages.value).toEqual([{ id: 2, favourite: true }]);
  });
});

/** Requests that wait until the test ends them, in the order they were sent. */
const unanswered = new Set();
function holdRequests(api) {
  const requests = [];
  api.mockImplementation(
    (...args) =>
      new Promise((resolve, reject) => {
        const request = { args, resolve, reject };
        requests.push(request);
        unanswered.add(request);
      }),
  );
  return {
    requests,
    async end(request, ok) {
      request.ok = ok;
      unanswered.delete(request);
      if (ok) request.resolve({ updated_ids: [1] });
      else request.reject(new Error("refused"));
      await flushPromises();
    },
  };
}

/** Run `play` once for every way its calls of `choose(n)` can be answered. */
async function everyWay(play) {
  const taken = [];
  do {
    let at = 0;
    await play((options) => {
      if (at === taken.length) taken.push({ pick: 0, options });
      return taken[at++].pick;
    });
    while (taken.length && taken.at(-1).pick + 1 === taken.at(-1).options) {
      taken.pop();
    }
    if (taken.length) taken.at(-1).pick += 1;
  } while (taken.length);
}

const HEART = {
  field: "favourite",
  values: [false, true, false, true],
  api: setPicturesFavourite,
  sentFor: (id, [part, on]) => (part.includes(id) ? on : undefined),
  selection: (h, ids, on) => h.scoring.setFavourite(ids, on),
  picture: (h, id, on, options) => h.scoring.setFavourite([id], on, options),
};
const RATING = {
  field: "score",
  values: [1, 2, 3, 4],
  api: applyScores,
  sentFor: (id, [scores]) => scores[id],
  selection: (h, ids, n) => h.scoring.applyScoresForSelection(ids, n),
  picture: (h, id, n, options) => h.scoring.applyScore({ id }, n, options),
};

/**
 * Make the `changes` of `play(harness)` one after another, each at any moment,
 * while every request is stored or refused at any moment. The server stores
 * two requests that wait in either order. Answers the orders that end with
 * something else `shown` than the server holds.
 */
async function wrongOrders(id, { field, values, api, sentFor }, play) {
  vi.spyOn(console, "error").mockImplementation(() => {});
  const wrong = [];
  await everyWay(async (choose) => {
    const h = makeHarness();
    h.allGridImages.value = [{ id, [field]: values[0] }];
    const { requests, end } = holdRequests(api);
    const { changes, shown } = play(h);
    const steps = [];
    let holds = values[0];
    changes.shift()();
    for (;;) {
      const waiting = requests.filter((r) => !("ok" in r));
      const options = 2 * waiting.length + (changes.length ? 1 : 0);
      if (!options) break;
      const pick = choose(options);
      if (pick === 2 * waiting.length) {
        steps.push("change");
        changes.shift()();
        continue;
      }
      const request = waiting[pick >> 1];
      const ok = pick % 2 === 0;
      steps.push(`${requests.indexOf(request)} ${ok ? "stored" : "refused"}`);
      if (ok) holds = sentFor(id, request.args) ?? holds;
      await end(request, ok);
    }
    if (shown() !== holds) wrong.push(`${steps.join(", ")}: ${shown()}`);
  });
  return wrong;
}

describe("changing a picture again while a selection is sent", () => {
  // The second part is the last two, so it is sent without 1001 as well.
  const ids = Array.from({ length: 1002 }, (_, i) => i + 1);

  // Request 0 is the first part, 1 the newer change, 2 the second part.
  it.each([
    ["refused after the selection is sent", 1001, [0, 2, "1 refused"], false],
    ["refused before its part is sent", 1001, ["1 refused", 0, 2], true],
    ["stored after the selection is sent", 1001, [0, 2, 1], false],
    ["stored before its part is sent", 1001, [1, 0, 2], false],
    ["refused after the selection is", 1, ["0 refused", "1 refused"], false],
  ])("shows the stored heart when it is %s", async (_, id, order, heart) => {
    const h = makeHarness();
    h.allGridImages.value = [{ id, favourite: false }];
    const { requests, end } = holdRequests(setPicturesFavourite);
    h.scoring.setFavourite(ids, true);
    h.scoring.setFavourite([id], false);
    for (const step of order) {
      await end(requests[parseInt(step)], !String(step).includes("refused"));
    }
    expect(requests.every((r) => "ok" in r)).toBe(true);
    expect(h.hearts()).toEqual([heart]);
  });

  // The picture is in the first part, or alone in the second.
  it.each([
    ["heart", 1, HEART],
    ["heart", 1001, HEART],
    ["rating", 1, RATING],
    ["rating", 1001, RATING],
  ])("ends on the stored %s of picture %i in every order", async (_, id, f) => {
    const wrong = await wrongOrders(id, f, (h) => ({
      changes: [
        () => f.selection(h, ids, f.values[1]),
        () => f.picture(h, id, f.values[2]),
        () => f.picture(h, id, f.values[3]),
      ],
      shown: () => h.allGridImages.value[0][f.field],
    }));
    expect(wrong).toEqual([]);
  });

  // A request goes out under the login of that moment, which can be another one
  // by then. The change to picture 1 waits for the first part.
  it.each([
    ["heart", "stored", HEART],
    ["heart", "refused", HEART],
    ["rating", "stored", RATING],
    ["rating", "refused", RATING],
  ])("sends no other %s once the session ended (%s)", async (_, end, f) => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    vi.spyOn(console, "warn").mockImplementation(() => {});
    const h = makeHarness();
    h.allGridImages.value = ids.map((id) => ({ id, [f.field]: f.values[0] }));
    const held = holdRequests(f.api);
    f.selection(h, ids, f.values[1]);
    const waiting = f.picture(h, 1, f.values[2]);
    const shown = h.allGridImages.value;
    notifySessionReset("login");
    await held.end(held.requests[0], end === "stored");
    expect(held.requests).toHaveLength(1);
    expect(await waiting).toBe(false);
    expect(h.allGridImages.value).toBe(shown);
    expect(useNoticeStore().notices).toEqual([]);
  });

  // The old login's request can stay unanswered for a minute.
  it.each([
    ["heart", HEART],
    ["rating", RATING],
  ])("keeps a %s apart from one of the session before", async (_, f) => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const open = (value) => {
      const h = makeHarness();
      h.allGridImages.value = [{ id: 1, [f.field]: value }];
      return h;
    };
    const { requests, end } = holdRequests(f.api);
    f.picture(open(f.values[0]), 1, f.values[1]);
    notifySessionReset("login");

    // Another login changed the picture meanwhile.
    const h = open(f.values[3]);
    f.picture(h, 1, f.values[2]);
    expect(requests).toHaveLength(2);
    await end(requests[0], true);
    await end(requests[1], false);
    expect(h.allGridImages.value[0][f.field]).toBe(f.values[3]);
  });

  // The Lightbox draws a rating at once too, on a copy of its own, and puts it
  // back where the refused value still shows (`restoreRating`).
  it.each([
    ["heart", HEART],
    ["rating", RATING],
  ])("ends on the stored %s in the lightbox in every order", async (_, f) => {
    const wrong = await wrongOrders(1, f, (h) => {
      let copy = f.values[0];
      const change = (value) => () => {
        const previous = copy;
        copy = value;
        f.picture(h, 1, value, {
          previous,
          onRefused: (now) => {
            if (copy === value) copy = now.get("1");
          },
        });
      };
      return { changes: f.values.slice(1).map(change), shown: () => copy };
    });
    expect(wrong).toEqual([]);
  });

  it.each([
    ["heart", HEART],
    ["rating", RATING],
  ])(
    "gives the lightbox the stored %s when the selection went past it",
    async (_, f) => {
      const h = makeHarness();
      const [stored, bulk, newer] = f.values;
      const selection = Array.from({ length: 2500 }, (_, i) => i + 1);
      h.allGridImages.value = selection.map((id) => ({
        id,
        [f.field]: stored,
      }));
      const { requests, end } = holdRequests(f.api);
      f.selection(h, selection, bulk);
      let shown = newer;
      f.picture(h, 1500, newer, {
        previous: bulk,
        onRefused: (now) => (shown = now.get("1500")),
      });
      await end(requests[0], true);
      // The second part left the picture out, and the third is on its way.
      await end(requests[2], true);
      expect(requests).toHaveLength(4);
      await end(requests[1], false);
      expect(shown).toBe(stored);
      await end(requests[3], true);
      const card = h.allGridImages.value.find((img) => img.id === 1500);
      expect(card[f.field]).toBe(stored);
    },
  );

  // An undo under the open lightbox leaves the card as it was until it closes.
  it.each([
    ["heart", HEART, true, true, false],
    ["rating", RATING, 4, 5, 2],
  ])(
    "puts a refused %s back to the one the lightbox read",
    async (_, f, onCard, refused, previous) => {
      const h = makeHarness();
      h.allGridImages.value = [{ id: 1, [f.field]: onCard }];
      const onRefused = vi.fn();
      f.api.mockRejectedValueOnce(new Error("refused"));
      await f.picture(h, 1, refused, { previous, onRefused });
      expect(onRefused.mock.calls).toEqual([[new Map([["1", previous]])]]);
    },
  );

  it("sends the next rating of a picture when the first has its answer", async () => {
    const h = makeHarness();
    const { requests, end } = holdRequests(applyScores);
    h.scoring.applyScore({ id: 1 }, 2);
    h.scoring.applyScore({ id: 1 }, 3);
    h.scoring.applyScore({ id: 2 }, 4);
    const sent = () => requests.map((r) => r.args[0]);
    expect(sent()).toEqual([{ 1: 2 }, { 2: 4 }]);
    // The first one's echo.
    h.skipNextWsRefresh.value = false;
    await end(requests[0], true);
    expect(sent()).toEqual([{ 1: 2 }, { 2: 4 }, { 1: 3 }]);
    expect(h.skipNextWsRefresh.value).toBe(true);
  });

  it("keeps the order of two ratings when the grid was opened again", async () => {
    const { requests, end } = holdRequests(applyScores);
    makeHarness().scoring.applyScore({ id: 1 }, 2);
    makeHarness().scoring.applyScore({ id: 1 }, 3);
    expect(requests.map((r) => r.args[0])).toEqual([{ 1: 2 }]);
    await end(requests[0], true);
    expect(requests.map((r) => r.args[0])).toEqual([{ 1: 2 }, { 1: 3 }]);
    await end(requests[1], true);
  });

  it("holds an undo until a rating or a heart has its answer", async () => {
    const h = makeHarness();
    const holdUndoFor = vi.spyOn(useOperationStore(), "holdUndoFor");
    for (const [api, play] of [
      [applyScores, () => h.scoring.applyScore({ id: 1 }, 2)],
      [setPicturesFavourite, () => h.scoring.toggleFavourite([1])],
    ]) {
      const { requests, end } = holdRequests(api);
      holdUndoFor.mockClear();
      play();
      expect(holdUndoFor).toHaveBeenCalledTimes(1);
      const ended = vi.fn();
      holdUndoFor.mock.calls[0][0].then(ended);
      await flushPromises();
      expect(ended).not.toHaveBeenCalled();
      await end(requests[0], true);
      expect(ended).toHaveBeenCalledTimes(1);
    }
  });

  it("skips no refresh for a rating that a newer one replaced", async () => {
    const h = makeHarness();
    const { requests, end } = holdRequests(applyScores);
    for (const n of [2, 3, 4]) h.scoring.applyScore({ id: 1 }, n);
    h.skipNextWsRefresh.value = false;
    await end(requests[0], true);
    h.skipNextWsRefresh.value = false;
    await end(requests[1], true);
    expect(requests.map((r) => r.args[0])).toEqual([{ 1: 2 }, { 1: 4 }]);
    expect(h.skipNextWsRefresh.value).toBe(false);
  });

  it.each([
    ["keeps", "stored", [1, 2]],
    ["empties", "refused", [2]],
  ])(
    "%s Favourites only when the new heart is %s",
    async (_, answer, shown) => {
      const h = makeHarness();
      useFilterStore().favouriteOnlyFilter = true;
      const { requests, end } = holdRequests(setPicturesFavourite);
      h.scoring.setFavourite([1, 3], false);
      h.scoring.setFavourite([1], true);
      await end(requests[0], true);
      expect(h.allGridImages.value.map((img) => img.id)).toEqual([1, 2]);
      await end(requests[1], answer === "stored");
      expect(h.allGridImages.value.map((img) => img.id)).toEqual(shown);
    },
  );

  // The picture is in the first part, or alone in the second.
  it.each([1, 1001])(
    "shows picture %i in Favourites only when its stored heart says so",
    async (id) => {
      const hearts = { ...HEART, values: [true] };
      const wrong = await wrongOrders(id, hearts, (h) => {
        useFilterStore().favouriteOnlyFilter = true;
        const isShown = () => h.allGridImages.value.length === 1;
        const click = (on) => () =>
          isShown() && h.scoring.setFavourite([id], on);
        return {
          changes: [
            () => h.scoring.setFavourite(ids, false),
            click(true),
            click(false),
          ],
          shown: isShown,
        };
      });
      expect(wrong).toEqual([]);
    },
  );

  // An open stack shows members there that are no favourites.
  it("keeps a picture in Favourites only when its first heart is refused", async () => {
    const h = makeHarness();
    useFilterStore().favouriteOnlyFilter = true;
    setPicturesFavourite.mockRejectedValueOnce(new Error("refused"));
    await h.scoring.setFavourite([2], true);
    expect(h.hearts()).toEqual([true, false, true]);
  });

  it("keeps a picture in Favourites only when just its first heart is stored", async () => {
    const h = makeHarness();
    h.allGridImages.value = [{ id: 1001, favourite: false }];
    useFilterStore().favouriteOnlyFilter = true;
    const { requests, end } = holdRequests(setPicturesFavourite);
    h.scoring.setFavourite([1001], true);
    h.scoring.setFavourite(ids, false);
    h.scoring.setFavourite([1001], true);
    await end(requests[0], true);
    // The second heart, then the first part of the selection.
    await end(requests[2], false);
    await end(requests[1], false);
    expect(h.allGridImages.value).toEqual([{ id: 1001, favourite: true }]);
  });

  it("puts a refused heart back on the hidden members of a stack", async () => {
    const h = makeHarness();
    h.lastFetchedGridImages.value = [
      { id: 1, favourite: true },
      { id: 8, favourite: true },
    ];
    setPicturesFavourite.mockRejectedValueOnce(new Error("refused"));
    await h.scoring.setFavourite([1, 8], true);
    expect(h.lastFetchedGridImages.value.map((img) => img.favourite)).toEqual([
      true,
      true,
    ]);
  });

  it("draws the heart again when the grid was fetched before it was stored", async () => {
    const h = makeHarness();
    const { requests, end } = holdRequests(setPicturesFavourite);
    h.scoring.setFavourite([2], true);
    h.allGridImages.value = [{ id: 2, favourite: false }];
    await end(requests[0], true);
    expect(h.hearts()).toEqual([true]);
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
