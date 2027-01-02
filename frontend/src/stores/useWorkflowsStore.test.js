// The Workflows grid's sort keys, the selection, its filters and the deletes.
//
// Every card here is deliberately inconsistent across the numeric axes — the
// best-rated card has the fewest pictures and the oldest use — so a sort that
// reads the wrong field cannot come out in the right order by accident.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";

const listWorkflowCards = vi.fn();
const deleteWorkflow = vi.fn();
const restoreWorkflow = vi.fn();
vi.mock("../api/workflows", () => ({
  listWorkflowCards: (...args) => listWorkflowCards(...args),
  deleteWorkflow: (...args) => deleteWorkflow(...args),
  restoreWorkflow: (...args) => restoreWorkflow(...args),
}));

import { useWorkflowsStore } from "./useWorkflowsStore";
import { useOperationStore } from "./useOperationStore";
import { useFavouritesStore } from "./useFavouritesStore";

// Input order is none of the sorted orders, and the undated card leads:
// a comparator that reads NaN (`Date.parse(null)`) leaves it where it started,
// so "last" has to be earned. `rank` and `rating` disagree on purpose too —
// "the-stack" ranks above the workhorse but is rated below it.
const CARDS = [
  {
    id: "never-kept-a-picture",
    name: "Alpha v10",
    rank: 3.0,
    rating: null,
    picture_count: 0,
    last_used: null,
    created_at: "2026-09-10T00:00:00+00:00",
    changed_at: "2026-09-10T00:00:00+00:00",
  },
  {
    id: "few-but-loved",
    name: "zebra",
    rank: 4.6,
    rating: 5,
    picture_count: 2,
    last_used: "2026-01-04T00:00:00Z",
    created_at: "2026-02-01T00:00:00+00:00",
    changed_at: "2026-08-01T00:00:00+00:00",
    topologies: ["t1", "t2"],
  },
  {
    id: "workhorse",
    name: "alpha v2",
    rank: 4.1,
    rating: 4.2,
    picture_count: 90,
    last_used: "2026-06-30T00:00:00Z",
    created_at: null,
    changed_at: null,
  },
  {
    id: "the-stack",
    name: "Écru",
    rank: 4.3,
    rating: 3.5,
    picture_count: 40,
    last_used: "2026-09-01T00:00:00Z",
    created_at: "2026-05-01T00:00:00+00:00",
    changed_at: "2026-05-02T00:00:00+00:00",
  },
];

const order = (store) => store.sortedCards.map((card) => card.id);

beforeEach(async () => {
  setActivePinia(createPinia());
  listWorkflowCards.mockReset();
  listWorkflowCards.mockResolvedValue({ cards: CARDS, one_offs: 3, hidden: 1 });
});

describe("the sort keys", () => {
  it("each reads its own field, and the order differs for each", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();

    // Your ratings reads `rank`, the mean smoothed towards the library's own —
    // which is why "the-stack" leads the workhorse here and trails it under the
    // plain `rating` the cards display.
    expect(order(store)).toEqual([
      "few-but-loved",
      "the-stack",
      "workhorse",
      "never-kept-a-picture",
    ]);

    store.setSortKey("pictures");
    expect(order(store)).toEqual([
      "workhorse",
      "the-stack",
      "few-but-loved",
      "never-kept-a-picture",
    ]);

    store.setSortKey("used");
    expect(order(store)).toEqual([
      "the-stack",
      "workhorse",
      "few-but-loved",
      // No last use at all sorts BELOW every dated card. `-Infinity`, not 0:
      // "never" is not a date, and reading it as one is how a workflow with
      // no kept pictures would outrank every workflow made before 1970.
      "never-kept-a-picture",
    ]);

    // The workflow's own dates, newest first and undated last, the same rule
    // as last use. Changed and created disagree on the middle two on purpose.
    store.setSortKey("changed");
    expect(order(store)).toEqual([
      "never-kept-a-picture",
      "few-but-loved",
      "the-stack",
      "workhorse",
    ]);
    store.setSortKey("created");
    expect(order(store)).toEqual([
      "never-kept-a-picture",
      "the-stack",
      "few-but-loved",
      "workhorse",
    ]);

    // Name reads A to Z, the one ascending key: numbers compare as numbers
    // ("v2" before "v10") and case and accents do not split the alphabet.
    store.setSortKey("name");
    expect(order(store)).toEqual([
      "workhorse",
      "never-kept-a-picture",
      "the-stack",
      "few-but-loved",
    ]);
  });

  it("flips the order with the direction, and a new key starts at its own end", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.setSortKey("pictures");
    expect(store.sortDirection).toBe("desc");
    store.toggleSortDirection();
    expect(order(store)).toEqual([
      "never-kept-a-picture",
      "few-but-loved",
      "the-stack",
      "workhorse",
    ]);

    // Oldest first still puts the card never used last, not first.
    store.setSortKey("used");
    store.toggleSortDirection();
    expect(order(store)).toEqual([
      "few-but-loved",
      "workhorse",
      "the-stack",
      "never-kept-a-picture",
    ]);

    // Name after "Oldest first" is A to Z, not the direction carried over.
    store.setSortKey("name");
    expect(store.sortDirection).toBe("asc");
    store.toggleSortDirection();
    expect(order(store)).toEqual([
      "few-but-loved",
      "the-stack",
      "never-kept-a-picture",
      "workhorse",
    ]);
  });

  it("refuses a key it does not know rather than emptying the grid", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.setSortKey("whatever");
    expect(store.sortKey).toBe("rating");
    expect(order(store)).toHaveLength(4);
  });
});

describe("the selection", () => {
  it("replaces on a click and toggles one id on Ctrl", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.select("workhorse");
    expect(store.selectedKeys).toEqual(["workhorse"]);
    store.select("the-stack", { additive: true });
    expect(store.selectedKeys).toEqual(["workhorse", "the-stack"]);
    store.select("workhorse", { additive: true });
    expect(store.selectedKeys).toEqual(["the-stack"]);
  });

  it("runs the one selected card and nothing for several", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.select("workhorse");
    expect(store.runnableCard?.id).toBe("workhorse");
    store.select("the-stack", { additive: true });
    expect(store.runnableCard).toBe(null);
  });
});

describe("a session reset stops the old session's answers landing", () => {
  it("drops a fetch that resolves after the reset", async () => {
    // Without an epoch stamp this writes the previous credential's rows —
    // and their cover thumbnail URLs — into the new session's store.
    let releaseCards;
    listWorkflowCards.mockReturnValue(
      new Promise((resolve) => {
        releaseCards = () => resolve({ cards: CARDS, one_offs: 3, hidden: 1 });
      }),
    );
    const store = useWorkflowsStore();
    const pending = store.fetchCards();

    store.reset();
    releaseCards();
    await pending;
    expect(store.cards).toEqual([]);
    expect(store.loaded).toBe(false);
    // And the refusal is not permanent: `fetchCards` returns early while
    // `loading` is set, so the reset has to clear it as well.
    expect(store.loading).toBe(false);

    listWorkflowCards.mockResolvedValue({
      cards: CARDS,
      one_offs: 3,
      hidden: 1,
    });
    await store.fetchCards();
    expect(store.cards).toHaveLength(4);
  });
});

describe("refetch", () => {
  it("drops a read on the wire and leaves a grid read able to start", async () => {
    const store = useWorkflowsStore();
    let releaseCards;
    listWorkflowCards.mockReturnValue(
      new Promise((resolve) => {
        releaseCards = () =>
          resolve({ cards: [{ id: "stale" }], one_offs: 0, hidden: 0 });
      }),
    );
    const pending = store.fetchCards();
    listWorkflowCards.mockResolvedValue({
      cards: CARDS,
      one_offs: 3,
      hidden: 1,
    });

    await store.refetch();
    releaseCards();
    await pending;

    // The fresh read landed and the stale one, answering after it, did not.
    expect(store.cards).toHaveLength(4);
    expect(store.loading).toBe(false);
  });
});

// ── invalidate(): the one door in from outside the view ───────────────────
//
// A ghost purge in Settings › Recovery forgets a model name or a picture ghost,
// which changes what a card names and how many pictures it counts.
describe("invalidate", () => {
  it("reads the grid again once it has been read", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    listWorkflowCards.mockClear();

    store.invalidate();
    await Promise.resolve();

    expect(listWorkflowCards).toHaveBeenCalledTimes(1);
  });

  it("asks for nothing when the grid has never been read", async () => {
    // Settings is reachable without ever opening Workflows, and a purge made
    // there must not fire a request for a screen nobody is looking at.
    const store = useWorkflowsStore();
    expect(store.loaded).toBe(false);
    listWorkflowCards.mockClear();

    store.invalidate();
    await Promise.resolve();

    expect(listWorkflowCards).not.toHaveBeenCalled();
  });

  it("leaves a first read still on the wire to land", async () => {
    // Bumping the epoch under it would discard its answer, and an unread
    // store issues no replacement, so the grid would stay empty.
    let release;
    listWorkflowCards.mockImplementationOnce(
      () => new Promise((resolve) => (release = resolve)),
    );
    const store = useWorkflowsStore();
    const first = store.fetchCards();

    store.invalidate();
    release({ cards: [{ id: "auto:" + "a".repeat(64) }], one_offs: 0, hidden: 0 });
    await first;

    expect(store.cards).toHaveLength(1);
  });
});

describe("deleteSelected", () => {
  it("deletes each selected workflow, clears the selection and says recipes moved", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.selectRange(["workhorse", "the-stack"]);
    deleteWorkflow.mockReset();
    deleteWorkflow.mockResolvedValue({ deleted: "x" });
    const epoch = store.recipesEpoch;

    const result = await store.deleteSelected();

    expect(result).toMatchObject({ done: 2, refused: 0 });
    expect(deleteWorkflow.mock.calls.map(([id]) => id)).toEqual([
      "workhorse",
      "the-stack",
    ]);
    // Gone from the grid, so gone from the selection.
    expect(store.selectedKeys).toEqual([]);
    // Their saved recipes are unfiled now: the Unfiled list re-reads.
    expect(store.recipesEpoch).toBe(epoch + 1);
  });

  it("offers Undo, which restores each workflow, and Redo deletes them again", async () => {
    const store = useWorkflowsStore();
    const operations = useOperationStore();
    operations.setLocalReceiptHost(true);
    await store.fetchCards();
    store.selectRange(["workhorse"]);
    deleteWorkflow.mockReset();
    deleteWorkflow.mockResolvedValue({ deleted: "Workhorse", undo_token: "tok-1" });
    restoreWorkflow.mockReset();
    restoreWorkflow.mockResolvedValue({ deleted: "Workhorse" });

    await store.deleteSelected();
    expect(operations.receipt.summary).toBe("Deleted “Workhorse”");
    await operations.takeLocalReceiptAction();
    expect(restoreWorkflow).toHaveBeenCalledWith("workhorse", "tok-1");
    expect(operations.receipt.mode).toBe("undone");

    deleteWorkflow.mockClear();
    await operations.takeLocalReceiptAction();
    expect(deleteWorkflow.mock.calls.map(([id]) => id)).toEqual(["workhorse"]);
    operations.setLocalReceiptHost(false);
  });

  it("keeps the selection, and moves no recipe, when every delete is refused", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.selectRange(["workhorse"]);
    deleteWorkflow.mockReset();
    deleteWorkflow.mockRejectedValue(new Error("409"));
    const epoch = store.recipesEpoch;

    expect(await store.deleteSelected()).toMatchObject({ done: 0, refused: 1 });
    expect(store.selectedKeys).toEqual(["workhorse"]);
    expect(store.recipesEpoch).toBe(epoch);
  });

  it("drops only the deleted workflows from the selection when some are refused", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.selectRange(["workhorse", "the-stack"]);
    deleteWorkflow.mockReset();
    deleteWorkflow.mockImplementation((id) =>
      id === "workhorse" ? Promise.resolve({ deleted: "x" }) : Promise.reject(new Error("409")),
    );

    expect(await store.deleteSelected()).toMatchObject({ done: 1, refused: 1 });
    // The pill counts what is still there, not the deleted card.
    expect(store.selectedKeys).toEqual(["the-stack"]);
  });

  it("offers what the trash did not take for a permanent delete, once", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    const ask = vi.spyOn(window, "confirm");
    deleteWorkflow.mockReset();
    deleteWorkflow.mockImplementation(async (id, { permanent = false } = {}) => {
      if (permanent || id === "few-but-loved") return { deleted: id };
      throw {
        response: {
          status: 409,
          data: { detail: { code: "trash_unavailable", message: "No trash." } },
        },
      };
    });
    const permanentDeletes = () =>
      deleteWorkflow.mock.calls.filter(([, o]) => o?.permanent).map(([id]) => id);

    store.selectRange(["few-but-loved", "workhorse", "the-stack"]);
    ask.mockReturnValueOnce(false);
    expect(await store.deleteSelected()).toMatchObject({
      done: 1,
      refused: 0,
      kept: 2,
    });
    expect(ask).toHaveBeenCalledTimes(1);
    expect(ask.mock.calls[0][0]).toContain("2 workflows");
    expect(permanentDeletes()).toEqual([]);
    // What was kept stays selected: the reader may want something else done.
    expect(store.selectedKeys).toEqual(["workhorse", "the-stack"]);

    ask.mockReturnValueOnce(true);
    expect(await store.deleteSelected()).toMatchObject({
      done: 2,
      refused: 0,
      kept: 0,
    });
    expect(permanentDeletes()).toEqual(["workhorse", "the-stack"]);
    expect(store.selectedKeys).toEqual([]);
    ask.mockRestore();
  });
});

describe("the Checkpoint filter", () => {
  it("lists and finds a two-loader workflow under each of its base models", async () => {
    const wan = (id, ...names) => ({
      id,
      name: id,
      models: names.map((name) => ({ name, kind: "unet" })),
    });
    listWorkflowCards.mockResolvedValue({
      cards: [wan("pair", "wan_high", "wan_low"), wan("low-only", "wan_low")],
    });
    const store = useWorkflowsStore();
    await store.fetchCards();
    const counts = store.filterOptions.checkpoints.map((c) => [c.id, c.count]);
    expect(Object.fromEntries(counts)).toEqual({ wan_low: 2, wan_high: 1 });
    store.setFilters({ checkpoint: "wan_low" });
    expect(store.filteredCards.map((card) => card.id)).toEqual(["pair", "low-only"]);
  });
});

describe("the Name filter", () => {
  it("keeps the cards whose name contains the text, and says so on a chip", async () => {
    listWorkflowCards.mockResolvedValue({
      cards: [
        { id: "a", name: "Flux Portrait" },
        { id: "b", name: "SDXL Upscale" },
      ],
    });
    const store = useWorkflowsStore();
    await store.fetchCards();
    // Blank is no filter: no chip, nothing hidden.
    store.setFilters({ name: "   " });
    expect(store.filterChips).toEqual([]);
    expect(store.filteredCards.length).toBe(2);
    store.setFilters({ name: " flux PORT" });
    expect(store.filteredCards.map((card) => card.id)).toEqual(["a"]);
    const chip = store.filterChips.find((c) => c.key === "name");
    expect(chip).toMatchObject({ kind: "Name", value: "flux PORT" });
    chip.remove();
    expect(store.filters.name).toBe("");
    expect(store.filteredCards.length).toBe(2);
  });
});

describe("the Checkpoint filter's labels", () => {
  it("filters by file and names the option as the shelf does", async () => {
    listWorkflowCards.mockResolvedValue({
      cards: [
        {
          id: "titled",
          name: "titled",
          models: [{ name: "juggernautXL_v9", title: "Juggernaut XL", kind: "checkpoint" }],
        },
      ],
    });
    const store = useWorkflowsStore();
    await store.fetchCards();
    expect(store.filterOptions.checkpoints).toEqual([
      {
        id: "juggernautXL_v9",
        label: "Juggernaut XL",
        count: 1,
        mark: expect.objectContaining({ filename: "juggernautXL_v9", display_name: "Juggernaut XL" }),
      },
    ]);
  });
});

// ── workflows_changed from the socket ──────────────────────────────────
describe("onWorkflowsChanged", () => {
  it("follows a retired id to its heir and re-reads the grid", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.selectRange(["workhorse", "the-stack"]);
    listWorkflowCards.mockClear();

    store.onWorkflowsChanged({
      reason: "regrouped",
      renamed: { workhorse: "auto:heir", "the-stack": "auto:heir" },
    });
    await Promise.resolve();

    // Both retired into one heir: selected once, not twice.
    expect(store.selectedKeys).toEqual(["auto:heir"]);
    expect(listWorkflowCards).toHaveBeenCalledTimes(1);
  });

  it("leaves the selection alone without a rename, and says recipes moved", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.selectRange(["workhorse"]);
    const epoch = store.recipesEpoch;

    store.onWorkflowsChanged({ reason: "recipes", renamed: {} });

    expect(store.selectedKeys).toEqual(["workhorse"]);
    expect(store.recipesEpoch).toBe(epoch + 1);
  });
});

describe("a re-read keeps the cards that did not change", () => {
  it("swaps in only the card that changed, and every changed rank", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    const before = new Map(store.cards.map((card) => [card.id, card]));
    // A ComfyUI run filed a rated picture on the workhorse: its cover and
    // count moved, and the library mean moved the-stack's rank with it.
    const fresh = CARDS.map((card) => ({ ...card }));
    fresh[2] = { ...fresh[2], picture_count: 91, covers: [{ url: "/new" }] };
    fresh[3] = { ...fresh[3], rank: 4.2 };
    listWorkflowCards.mockResolvedValue({ cards: fresh, one_offs: 3, hidden: 1 });

    store.onWorkflowsChanged({ reason: "pictures", keys: ["workhorse"] });
    await new Promise((resolve) => setTimeout(resolve));

    const after = new Map(store.cards.map((card) => [card.id, card]));
    expect(after.get("workhorse")).not.toBe(before.get("workhorse"));
    expect(after.get("workhorse").picture_count).toBe(91);
    expect(after.get("the-stack")).not.toBe(before.get("the-stack"));
    expect(after.get("the-stack").rank).toBe(4.2);
    expect(after.get("few-but-loved")).toBe(before.get("few-but-loved"));
    expect(after.get("never-kept-a-picture")).toBe(
      before.get("never-kept-a-picture"),
    );
  });
});

describe("a re-read after the socket missed a regroup", () => {
  it("follows the selection to the heir the grid's successors name", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.selectRange(["workhorse", "few-but-loved"]);
    // The `renamed` frame went out while the socket was down; the resync
    // re-reads the grid, which carries the retired ids.
    listWorkflowCards.mockResolvedValue({
      cards: CARDS,
      one_offs: 3,
      hidden: 1,
      successors: { workhorse: "auto:b", "auto:b": "auto:c" },
    });

    store.onWorkflowsChanged({ reason: "recipes" });
    await new Promise((resolve) => setTimeout(resolve));

    expect(store.selectedKeys).toEqual(["auto:c", "few-but-loved"]);
  });
});

describe("onWorkflowsChanged across a burst", () => {
  it("follows a chain of renames to its end", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.selectRange(["workhorse"]);
    store.onWorkflowsChanged({
      reason: "regrouped",
      renamed: { workhorse: "auto:b", "auto:b": "auto:c" },
    });
    expect(store.selectedKeys).toEqual(["auto:c"]);
  });
});

describe("requestUseSet", () => {
  it("names the workflow the Workflow tab's Change model set… is asked for, and takes it back", () => {
    const store = useWorkflowsStore();
    expect(store.useSetKey).toBe("");
    store.requestUseSet("workhorse");
    expect(store.useSetKey).toBe("workhorse");
    // What the tab does once its menu is open, so the same card can be asked
    // for again.
    store.requestUseSet("");
    expect(store.useSetKey).toBe("");
    store.requestUseSet(null);
    expect(store.useSetKey).toBe("");
  });
});

// #1578: favourites lead inside the grid's one group, Favourites only narrows
// without re-sorting, and neither reads the server again.
describe("favourites", () => {
  const favourite = (ids) => {
    useFavouritesStore().keys = { model: [], workflow: ids, set: [] };
  };

  it("lead the sorted grid while Favourites first is on, and not once it is off", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    const plain = order(store);
    const last = plain.at(-1);
    favourite([plain[2], last]);
    // The sort still orders the favourites among themselves and the rest.
    expect(order(store)).toEqual([
      plain[2],
      last,
      plain[0],
      plain[1],
    ]);
    store.setFavouritesLead(false);
    expect(order(store)).toEqual(plain);
  });

  it("Favourites only narrows in the sort's own order and does not read the server", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.setFavouritesLead(false);
    const plain = order(store);
    favourite([plain[3], plain[1]]);
    listWorkflowCards.mockClear();
    store.setFilters({ favouritesOnly: true });
    expect(order(store)).toEqual([plain[1], plain[3]]);
    expect(listWorkflowCards).not.toHaveBeenCalled();
  });

  it("takes a selected card the filter removes out of the selection", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    const plain = order(store);
    favourite([plain[1]]);
    store.selectRange([plain[0], plain[1]]);
    store.setFilters({ favouritesOnly: true });
    expect(store.selectedKeys).toEqual([plain[1]]);
  });

  it("is not a chip: Favourites is a sidebar place now", async () => {
    const store = useWorkflowsStore();
    await store.fetchCards();
    store.setFilters({ favouritesOnly: true });
    expect(store.filterChips.some((entry) => entry.key === "favourites")).toBe(
      false,
    );
    expect(store.place).toBe("favourites");
  });
});
