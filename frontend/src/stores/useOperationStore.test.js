import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";

const { sessionResetHandlers } = vi.hoisted(() => ({
  sessionResetHandlers: new Set(),
}));

// The store reads `isReadOnly` off the apiClient singleton and talks to the
// backend only through `api/operations`. Both are mocked so no HTTP happens and
// every branch (read-only, 409, batch coalescing) can be driven directly.
vi.mock("../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  onSessionReset: (handler) => {
    sessionResetHandlers.add(handler);
    return () => sessionResetHandlers.delete(handler);
  },
  sessionContext: { value: null },
  apiClient: { get: vi.fn(), post: vi.fn() },
  isReadOnly: { value: false },
  // useWsStore mirrors its client id into the client's module scope on setup.
  setRequestClientId: vi.fn(),
}));

vi.mock("../api/operations", () => ({
  getOperationPictures: vi.fn(),
  listOperations: vi.fn(),
  getUndoState: vi.fn(),
  undoLastOperation: vi.fn(),
  redoOperation: vi.fn(),
  undoOperation: vi.fn(),
  undoBatch: vi.fn(),
}));

vi.mock("../api/tagGroups", () => ({
  getTagGroups: vi.fn().mockResolvedValue({ groups: [], tags: {} }),
}));

import { isReadOnly as readOnly } from "../utils/apiClient";
import {
  getOperationPictures,
  getUndoState,
  listOperations,
  redoOperation,
  undoBatch,
  undoLastOperation,
  undoOperation,
} from "../api/operations";
import {
  AMBER_RECEIPT_MS,
  GHOST_ADOPT_TIMEOUT_MS,
  RECEIPT_MS,
  WS_REFRESH_DEBOUNCE_MS,
  formatOperationTime,
  iconForOpType,
  lossOfOpType,
  receiptLevel,
  receiptTitle,
  summarizeOperation,
  useOperationStore,
} from "./useOperationStore";
import { useNoticeStore } from "./useNoticeStore";
import { getTagGroups } from "../api/tagGroups";
import { useWsStore } from "./useWsStore";

const MY_CLIENT = "client-me";
const OTHER_CLIENT = "client-them";

function deferred() {
  let resolve;
  const promise = new Promise((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

function transitionSession() {
  for (const handler of sessionResetHandlers) handler();
}

function op(overrides = {}) {
  return {
    id: 1,
    batch_id: null,
    created_at: "2026-07-29T12:00:00",
    op_type: "pictures.tags.add",
    target_type: "picture",
    target_ids: [1, 2],
    target_count: 2,
    source: "ui",
    origin_client_id: MY_CLIENT,
    undoable: true,
    status: "applied",
    summary: "Added tag 'portrait'",
    ...overrides,
  };
}

/** Seed the mocked API with a history and an undo-state derived from it. */
function serve(rows, state = {}) {
  listOperations.mockResolvedValue(rows);
  getUndoState.mockResolvedValue({
    can_undo: rows.some((r) => r.status === "applied" && r.undoable),
    can_redo: rows.some((r) => r.status === "undone"),
    next_undo: rows.find((r) => r.status === "applied" && r.undoable) ?? null,
    next_redo: rows.find((r) => r.status === "undone") ?? null,
    ...state,
  });
}

/** Bring the store to a settled state so the NEXT refresh can narrate. */
async function primed(rows) {
  const store = useOperationStore();
  serve(rows);
  await store.refresh();
  return store;
}

beforeEach(() => {
  vi.useFakeTimers();
  setActivePinia(createPinia());
  sessionResetHandlers.clear();
  readOnly.value = false;
  for (const fn of [
    getOperationPictures,
    listOperations,
    getUndoState,
    undoLastOperation,
    redoOperation,
    undoOperation,
    undoBatch,
  ]) {
    fn.mockReset();
  }
  // A stable per-tab client id so "mine" vs "external" is decidable.
  useWsStore().clientId = MY_CLIENT;
});

afterEach(() => {
  vi.useRealTimers();
});

describe("iconForOpType", () => {
  it("maps a known op type to its glyph", () => {
    expect(iconForOpType("pictures.tags.add")).toBe("mdi-tag-plus-outline");
    expect(iconForOpType("stacks.dissolve")).toBe("mdi-layers-off-outline");
  });

  it("falls through to a substring rule for a type this build has not seen", () => {
    // The scrapheap lane lands its own op types alongside these.
    expect(iconForOpType("pictures.scrapheap.move")).toBe(
      "mdi-trash-can-outline",
    );
    expect(iconForOpType("pictures.tags.something_new")).toBe(
      "mdi-tag-outline",
    );
  });

  it("falls back to a neutral glyph for anything unrecognised", () => {
    expect(iconForOpType("plugins.frobnicate")).toBe("mdi-history");
    expect(iconForOpType(undefined)).toBe("mdi-history");
  });
});

describe("lossOfOpType", () => {
  it.each([
    ["pictures.scrapheap.move", "pictures"],
    // Their op type says what the user asked for, not where the pictures went.
    ["stack.keep_cover_only", "pictures"],
    ["stack.keep_recipes_only", "pictures"],
    ["pictures.tags.bulk_remove", "detail"],
    ["pictures.tags.clear", "detail"],
    ["stacks.dissolve", "detail"],
    ["characters.unassign", "detail"],
    ["picture_sets.members.remove", "detail"],
    ["pictures.score", "detail"],
    ["pictures.project", "detail"],
    // Names the scrapheap, and takes nothing away.
    ["pictures.scrapheap.restore", "nothing"],
    ["pictures.tags.bulk_add", "nothing"],
    ["pictures.tags.add", "nothing"],
    ["picture_sets.members.add", "nothing"],
    ["characters.assign", "nothing"],
    ["dedup.stack", "nothing"],
    ["", "nothing"],
  ])("%s takes away %s", (opType, loss) => {
    expect(lossOfOpType(opType)).toBe(loss);
  });
});

describe("receiptLevel", () => {
  it.each([
    ["pictures", 99, "plain"],
    ["pictures", 100, "amber"],
    ["pictures", 499, "amber"],
    ["pictures", 500, "red"],
    ["detail", 499, "plain"],
    ["detail", 500, "amber"],
    ["detail", 50000, "amber"],
    ["nothing", 50000, "plain"],
  ])("losing %s of %i is %s", (loss, count, level) => {
    expect(receiptLevel(loss, count)).toBe(level);
  });
});

describe("receiptTitle", () => {
  it.each([
    ["Moved 1284 pictures to the Scrapheap", "Moved to the Scrapheap"],
    ["Moved 1 picture to the Scrapheap", "Moved to the Scrapheap"],
    ["Restored 5 pictures from the Scrapheap", "Restored from the Scrapheap"],
    [
      "Kept the cover of 3 stacks \u00b7 7 pictures to the Scrapheap",
      "Kept the cover of 3 stacks",
    ],
    ["Removed tag 'portrait' from 640 pictures", "Removed tag 'portrait'"],
    ["Added tag 'pier' to 2 pictures", "Added tag 'pier'"],
    // A tag may be named like a count.
    ["Removed tag '3 pictures' from 12 pictures", "Removed tag '3 pictures'"],
    ["Rated 12 picture(s)", "Rated"],
    ["Added 12 picture(s) to a set", "Added to a set"],
    [
      "Changed project membership (add) for 12 picture(s)",
      "Changed project membership (add)",
    ],
    ["Rotated 3 pictures right", "Rotated right"],
    ["Kept 4 pictures separate", "Kept separate"],
    ["Cleared all tags on the picture", "Cleared all tags on the picture"],
  ])("%s", (summary, title) => {
    expect(receiptTitle({ summary })).toBe(title);
  });

  it("names the op type when the server recorded no summary", () => {
    expect(receiptTitle(op({ summary: null }))).toBe("Pictures tags add");
  });
});

describe("summarizeOperation", () => {
  it("appends the target count when more than one picture is touched", () => {
    expect(summarizeOperation(op({ target_count: 12 }))).toBe(
      "Added tag 'portrait' · 12",
    );
  });

  it("groups a bulk count the way the rest of the product does", () => {
    expect(summarizeOperation(op({ target_count: 2700 }))).toBe(
      `Added tag 'portrait' · ${(2700).toLocaleString()}`,
    );
  });

  it("omits the count for a single picture", () => {
    expect(summarizeOperation(op({ target_count: 1 }))).toBe(
      "Added tag 'portrait'",
    );
  });

  it("humanises the op type when the server recorded no summary", () => {
    expect(summarizeOperation(op({ summary: null, target_count: 1 }))).toBe(
      "Pictures tags add",
    );
  });
});

describe("formatOperationTime", () => {
  it("returns an empty string for a missing or unparseable timestamp", () => {
    expect(formatOperationTime(null)).toBe("");
    expect(formatOperationTime("not a date")).toBe("");
  });

  it("parses the API's naive UTC timestamp as UTC, not as local time", () => {
    // Without the Z the browser would read this as local and shift the row.
    const withMarker = formatOperationTime("2026-07-29T12:00:00Z", "iso");
    const naive = formatOperationTime("2026-07-29T12:00:00", "iso");
    expect(naive).toBe(withMarker);
    expect(naive).toMatch(/^\d{2}:\d{2}$/);
  });

  it("follows the date format setting, not the browser's 12-hour clock", () => {
    // Local 14:05, so the clock is the same on every runner.
    const at = new Date(2026, 6, 29, 14, 5).toISOString();
    expect(formatOperationTime(at, "iso")).toBe("14:05");
    expect(formatOperationTime(at, "ymd-jp")).toBe("14:05");
    expect(formatOperationTime(at, "us")).toBe("02:05 PM");
  });
});

describe("useOperationStore - refresh and the history split", () => {
  it("splits applied rows into past and undone rows into future", async () => {
    const store = useOperationStore();
    serve([
      op({ id: 5, status: "undone" }),
      op({ id: 4 }),
      op({ id: 3 }),
      op({ id: 2, status: "superseded" }),
    ]);
    await store.refresh();

    expect(store.past.map((o) => o.id)).toEqual([4, 3]);
    expect(store.future.map((o) => o.id)).toEqual([5]);
    // A superseded row was cleared by a later action; it is in neither list.
    expect(store.historyCount).toBe(2);
    expect(store.hasHistory).toBe(true);
  });

  it("keeps the newest 50 undoable steps when superseded rows fill the log window", async () => {
    const store = useOperationStore();
    // The newest 50 rows of the log: 20 a later action superseded, then 30
    // applied. 30 older applied steps lie past that window.
    const window = [
      ...Array.from({ length: 20 }, (_, i) =>
        op({ id: 100 - i, status: "superseded" }),
      ),
      ...Array.from({ length: 30 }, (_, i) => op({ id: 80 - i })),
    ];
    const applied = Array.from({ length: 50 }, (_, i) => op({ id: 80 - i }));
    listOperations.mockImplementation(async ({ status } = {}) =>
      status === "applied" ? applied : window,
    );
    getUndoState.mockResolvedValue({ can_undo: true, can_redo: false });
    await store.refresh();

    expect(store.historyCount).toBe(50);
    expect(store.past[49].id).toBe(31);
  });

  it("skips the server entirely in a read-only session", async () => {
    readOnly.value = true;
    const store = useOperationStore();
    await store.refresh();
    expect(listOperations).not.toHaveBeenCalled();
    expect(getUndoState).not.toHaveBeenCalled();
  });

  it("keeps the last known state when the read fails", async () => {
    const store = await primed([op({ id: 4 })]);
    listOperations.mockRejectedValue(new Error("boom"));
    await store.refresh();
    expect(store.past.map((o) => o.id)).toEqual([4]);
  });
});

describe("useOperationStore - receipts narrate this client only", () => {
  it("raises no receipt on the first load", async () => {
    const store = useOperationStore();
    serve([op({ id: 9 })]);
    await store.refresh();
    expect(store.receipt).toBeNull();
  });

  it("raises no receipt on the first load of a non-empty log, nor on its re-read", async () => {
    const store = useOperationStore();
    serve([op({ id: 9 })]);
    await store.refresh();
    await store.refresh();
    expect(store.receipt).toBeNull();
  });

  // A fresh library: the first load finds nothing, so the very first thing
  // the user does is new and must narrate like any later action.
  it("raises a receipt for the first operation after an empty first load", async () => {
    const store = await primed([]);
    expect(store.receipt).toBeNull();
    serve([op({ id: 1 })]);
    await store.refresh();
    expect(store.receipt).toMatchObject({ mode: "did", operationId: 1 });
  });

  // The boot refresh does not narrate; an own action that lands while it is
  // still in flight rides on its trailing refetch and must keep its receipt.
  it("keeps the receipt of a narrating refresh queued behind a silent one", async () => {
    const store = await primed([]);
    const rows = deferred();
    listOperations.mockReturnValueOnce(rows.promise);
    const silent = store.refresh({ narrate: false });
    store.refresh();
    serve([op({ id: 1 })]);
    rows.resolve([]);
    await silent;
    await vi.waitFor(() =>
      expect(store.receipt).toMatchObject({ mode: "did", operationId: 1 }),
    );
  });

  it("raises a receipt for a new operation from this client", async () => {
    const store = await primed([op({ id: 9 })]);
    serve([op({ id: 10, summary: "Scored ★★★★" }), op({ id: 9 })]);
    await store.refresh();

    expect(store.receipt).toMatchObject({
      mode: "did",
      operationId: 10,
      summary: "Scored ★★★★",
      targetCount: 2,
      icon: "mdi-tag-plus-outline",
    });
  });

  // A dedup verdict now has TWO narration triggers: the response-driven
  // refresh (useDedupStore.narrateVerdictOperation, added because verdicts
  // once emitted no WS event) and the backend's own-origin pictures_changed
  // echo a moment later. The high-water mark is what keeps that ONE receipt:
  // the echo's refresh finds nothing newer to narrate.
  it("narrates one gesture once even when a WS echo follows the response-driven refresh", async () => {
    const store = await primed([op({ id: 9 })]);
    serve([
      op({ id: 10, op_type: "dedup.stack", summary: "Stacked 3 duplicates" }),
      op({ id: 9 }),
    ]);
    // The verdict response triggers the first refresh, which narrates...
    await store.refresh();
    expect(store.receipt).toMatchObject({ mode: "did", operationId: 10 });
    store.dismissReceipt();
    expect(store.receipt).toBeNull();

    // ...and the WS echo's refresh, same rows, raises nothing new.
    await store.refresh();
    expect(store.receipt).toBeNull();
  });

  it("stays silent for an operation from another client", async () => {
    const store = await primed([op({ id: 9 })]);
    serve([op({ id: 10, origin_client_id: OTHER_CLIENT }), op({ id: 9 })]);
    await store.refresh();

    expect(store.receipt).toBeNull();
    // The stack still moved - silently is not the same as not at all.
    expect(store.past.map((o) => o.id)).toEqual([10, 9]);
  });

  it("marks an operation recorded for audit as not undoable", async () => {
    const store = await primed([op({ id: 9 })]);
    serve([op({ id: 10, undoable: false }), op({ id: 9 })]);
    await store.refresh();
    expect(store.receipt.mode).toBe("blocked");
  });

  it("counts a batch's pictures once, and names its other tags", async () => {
    const store = await primed([op({ id: 9 })]);
    serve([
      op({ id: 12, batch_id: "b1", target_ids: [1, 2] }),
      op({ id: 11, batch_id: "b1", target_ids: [2, 3], summary: "Added tag 'pier'" }),
      op({ id: 10, batch_id: "b1", target_ids: [3, 4], summary: "Added tag 'dusk'" }),
      op({ id: 9 }),
    ]);
    await store.refresh();
    expect(store.receipt.targetCount).toBe(4);
    expect(store.receipt.summary).toBe("Added tag 'portrait' and 2 more");
  });

  // The chip-delete gesture: `tags/remove_all` + the reject that makes it
  // durable, both stamped with one client gesture id. Two operations land at
  // once and the user must see ONE receipt for the one thing they did.
  it("narrates a compound gesture as a single receipt", async () => {
    const store = await primed([op({ id: 9 })]);
    serve([
      op({
        id: 11,
        batch_id: "cli-gesture-1",
        op_type: "pictures.tags.reject",
        summary: "Removed tag 'sunset'",
      }),
      op({
        id: 10,
        batch_id: "cli-gesture-1",
        op_type: "pictures.tags.remove_all",
        summary: "Removed tag 'sunset' from 2 pictures",
      }),
      op({ id: 9 }),
    ]);
    await store.refresh();

    expect(store.receipt).toMatchObject({
      mode: "did",
      operationId: 11,
      batchId: "cli-gesture-1",
      // Both rows say the same, so it is one thing on two pictures.
      summary: "Removed tag 'sunset'",
      targetCount: 2,
    });
  });

  it("never stacks two receipts - the newest replaces the current one", async () => {
    const store = await primed([op({ id: 9 })]);
    serve([op({ id: 10 }), op({ id: 9 })]);
    await store.refresh();
    const first = store.receipt.key;
    serve([op({ id: 11, summary: "Second" }), op({ id: 10 }), op({ id: 9 })]);
    await store.refresh();

    expect(store.receipt.key).toBeGreaterThan(first);
    expect(store.receipt.operationId).toBe(11);
  });
});

describe("useOperationStore - levels, sizes and the batch count (#3858)", () => {
  const PICTURES = {
    picture_count: 1284,
    favourite_count: 46,
    high_score_count: 212,
    picture_ids: [7, 6, 5, 4, 3, 2, 1],
  };
  const MOVE = {
    id: 11,
    op_type: "pictures.scrapheap.move",
    batch_id: "cli-big",
    summary: "Moved 284 pictures to the Scrapheap",
    target_count: 284,
  };

  async function afterMove(count, overrides = {}) {
    const store = await primed([op({ id: 9 })]);
    getOperationPictures.mockResolvedValue({ ...PICTURES, picture_count: count });
    serve([op({ ...MOVE, ...overrides }), op({ id: 9 })]);
    await store.refresh();
    return store;
  }

  it("takes the count from the whole batch, not from its newest row", async () => {
    const store = await afterMove(1284);
    expect(getOperationPictures).toHaveBeenCalledWith(11, expect.anything());
    expect(store.receipt).toMatchObject({
      targetCount: 1284,
      level: "red",
      summary: "Moved to the Scrapheap",
    });
  });

  it("red opens by itself and waits; undo, dismiss or a new change end it", async () => {
    const store = await afterMove(500);
    expect(store.receiptOpen).toBe(true);
    await vi.advanceTimersByTimeAsync(24 * 60 * 60 * 1000);
    expect(store.receipt).not.toBeNull();
    // Made small it still waits.
    store.setReceiptOpen(false);
    store.resumeReceipt();
    await vi.advanceTimersByTimeAsync(24 * 60 * 60 * 1000);
    expect(store.receipt).not.toBeNull();
    store.dismissReceipt();
    expect(store.receipt).toBeNull();
    expect(store.receiptOpen).toBe(false);
  });

  it("amber starts small and stays 15 seconds", async () => {
    const store = await afterMove(499);
    expect(store.receipt.level).toBe("amber");
    expect(store.receiptOpen).toBe(false);
    vi.advanceTimersByTime(AMBER_RECEIPT_MS - 1);
    expect(store.receipt).not.toBeNull();
    vi.advanceTimersByTime(1);
    expect(store.receipt).toBeNull();
  });

  it("stops the countdown while it is pinned large, and goes on when small", async () => {
    const store = await afterMove(12);
    vi.advanceTimersByTime(3000);
    store.setReceiptOpen(true);
    // The pointer leaving must not start a pinned notice's countdown again.
    store.resumeReceipt();
    vi.advanceTimersByTime(60000);
    expect(store.receipt).not.toBeNull();
    store.setReceiptOpen(false);
    store.resumeReceipt();
    vi.advanceTimersByTime(RECEIPT_MS - 3001);
    expect(store.receipt).not.toBeNull();
    vi.advanceTimersByTime(1);
    expect(store.receipt).toBeNull();
  });

  it("is always grey once the step is undone, and counts the same", async () => {
    const store = await afterMove(1284);
    undoLastOperation.mockResolvedValue({ operations: [op(MOVE)] });
    getOperationPictures.mockClear();
    serve([op({ ...MOVE, status: "undone" }), op({ id: 9 })]);
    await store.undo({ operationId: 11 });
    expect(store.receipt).toMatchObject({
      mode: "undone",
      level: "plain",
      targetCount: 1284,
    });
    expect(store.receiptOpen).toBe(false);
    // The pictures are the same ones, so they are not asked for again.
    expect(getOperationPictures).not.toHaveBeenCalled();
  });

  it("keeps what the reader did when the same delete narrates again", async () => {
    const store = await primed([op({ id: 9 })]);
    store.markGhosted([1, 2]);
    getOperationPictures.mockResolvedValue({ ...PICTURES, picture_count: 1000 });
    serve([op(MOVE), op({ id: 9 })]);
    await store.refresh();
    expect(store.receiptOpen).toBe(true);
    store.setReceiptOpen(false);
    getOperationPictures.mockResolvedValue(PICTURES);
    serve([op({ ...MOVE, id: 12 }), op(MOVE), op({ id: 9 })]);
    await store.refresh();
    expect(store.receipt).toMatchObject({ targetCount: 1284, operationId: 12 });
    expect(store.receiptOpen).toBe(false);
    // The hatched tiles stay with it.
    expect(store.ghostState).toBe("pending");
  });

  it("names its own step to undo, never just the newest", async () => {
    const store = await afterMove(1284);
    undoLastOperation.mockRejectedValue({ response: { status: 409, data: {} } });
    await store.undo({ operationId: 11 });
    expect(undoLastOperation).toHaveBeenCalledWith(
      expect.objectContaining({ operationId: 11 }),
    );
    expect(useNoticeStore().notices.at(-1).text).toContain("Open History");
  });

  it("goes when its step is undone somewhere else, and puts the tiles back", async () => {
    const store = await primed([op({ id: 9 })]);
    store.markGhosted([1, 2]);
    getOperationPictures.mockResolvedValue(PICTURES);
    serve([op(MOVE), op({ id: 9 })]);
    await store.refresh();
    expect(store.receipt.level).toBe("red");
    serve([op({ ...MOVE, status: "undone" }), op({ id: 9 })]);
    await store.refresh({ narrate: false });
    expect(store.receipt).toBeNull();
    expect(store.ghostPictureIds).toEqual([]);
    expect(store.collapsingPictureIds).toEqual([]);
  });

  it("only a red one follows the reader to another view, without its tiles", async () => {
    const amber = await afterMove(240);
    amber.leaveView();
    expect(amber.receipt).toBeNull();

    setActivePinia(createPinia());
    useWsStore().clientId = MY_CLIENT;
    const store = await primed([op({ id: 9 })]);
    store.markGhosted([1, 2]);
    getOperationPictures.mockResolvedValue(PICTURES);
    serve([op(MOVE), op({ id: 9 })]);
    await store.refresh();
    store.leaveView();
    expect(store.receipt.level).toBe("red");
    expect(store.collapsingPictureIds).toEqual([1, 2]);
  });

  it("still narrates, small, when the pictures cannot be read", async () => {
    const store = await primed([op({ id: 9 })]);
    getOperationPictures.mockRejectedValue(new Error("offline"));
    serve([op({ ...MOVE, target_count: 600 }), op({ id: 9 })]);
    await store.refresh();
    expect(store.receipt).toMatchObject({ targetCount: 600, level: "red" });
    expect(store.receiptOpen).toBe(false);
  });

  it("does not put a late answer over a newer receipt", async () => {
    const store = await primed([op({ id: 9 })]);
    const late = deferred();
    getOperationPictures.mockReturnValue(late.promise);
    serve([op(MOVE), op({ id: 9 })]);
    const pending = store.refresh();
    await vi.waitFor(() => expect(getOperationPictures).toHaveBeenCalled());
    store.showReceipt(store.buildReceipt(op({ id: 20, summary: "Newer" }), "did"));
    late.resolve(PICTURES);
    await pending;
    expect(store.receipt.summary).toBe("Newer");
  });
});

describe("useOperationStore - the receipt countdown", () => {
  async function withLiveReceipt() {
    const store = await primed([op({ id: 9 })]);
    serve([op({ id: 10 }), op({ id: 9 })]);
    await store.refresh();
    return store;
  }

  it("dismisses itself when the window elapses", async () => {
    const store = await withLiveReceipt();
    vi.advanceTimersByTime(RECEIPT_MS - 1);
    expect(store.receipt).not.toBeNull();
    vi.advanceTimersByTime(1);
    expect(store.receipt).toBeNull();
  });

  it("pauses on hover and resumes from where it stopped (WCAG 2.2.1)", async () => {
    const store = await withLiveReceipt();
    vi.advanceTimersByTime(2000);
    store.pauseReceipt();
    vi.advanceTimersByTime(60000);
    expect(store.receipt).not.toBeNull();

    store.resumeReceipt();
    vi.advanceTimersByTime(RECEIPT_MS - 2001);
    expect(store.receipt).not.toBeNull();
    vi.advanceTimersByTime(1);
    expect(store.receipt).toBeNull();
  });

  it("dismisses on demand", async () => {
    const store = await withLiveReceipt();
    store.dismissReceipt();
    expect(store.receipt).toBeNull();
  });
});

describe("useOperationStore - undo and redo", () => {
  it("re-reads the tag groups when an undo or redo restored a tag move, and only then", async () => {
    getTagGroups.mockClear();
    const store = await primed([op({ id: 10 })]);
    undoLastOperation.mockResolvedValue({ operations: [op({ id: 10 })] });
    serve([op({ id: 10, status: "undone" })]);
    await store.undo();
    expect(getTagGroups).not.toHaveBeenCalled();

    const move = op({ id: 11, op_type: "tag_groups.move", target_type: "tag_group" });
    redoOperation.mockResolvedValue({ operations: [move] });
    serve([op({ id: 10, status: "undone" })]);
    await store.redo();
    expect(getTagGroups).toHaveBeenCalledTimes(1);
  });

  it("undoes, then flips the receipt to the undone state with Redo offered", async () => {
    const store = await primed([op({ id: 10, summary: "Moved to Scrapheap" })]);
    undoLastOperation.mockResolvedValue({ operations: [op({ id: 10 })] });
    serve([op({ id: 10, status: "undone" })]);

    await store.undo();

    expect(undoLastOperation).toHaveBeenCalledTimes(1);
    expect(store.receipt).toMatchObject({ mode: "undone", operationId: 10 });
    expect(store.canRedo).toBe(true);
  });

  it.each([
    ["undo", (store) => store.undo(), undoLastOperation],
    ["undoTo", (store) => store.undoTo(10), undoOperation],
    ["undoBatchById", (store) => store.undoBatchById("b"), undoBatch],
  ])("%s waits for a rating that is still sent in parts", async (_, run, api) => {
    const store = await primed([op({ id: 10, batch_id: "b" })]);
    api.mockResolvedValue({ operations: [] });
    let refuse;
    store.holdUndoFor(new Promise((_, reject) => (refuse = reject)));
    const undoing = run(store);
    await vi.advanceTimersByTimeAsync(0);
    expect(api).not.toHaveBeenCalled();

    // The rating is refused in the end: the undo goes out all the same.
    refuse(new Error("refused"));
    await undoing;
    expect(api).toHaveBeenCalledTimes(1);

    await run(store);
    expect(api).toHaveBeenCalledTimes(2);
  });

  it("names the rating it waited for, not the step before it", async () => {
    const store = await primed([op({ id: 10, summary: "Added a tag" })]);
    const rating = deferred();
    store.holdUndoFor(rating.promise);
    undoLastOperation.mockResolvedValue({ operations: [] });
    const undoing = store.undo();
    serve([op({ id: 11, summary: "Rated 3 pictures" }), op({ id: 10 })]);
    rating.resolve();
    await undoing;
    expect(store.receipt).toMatchObject({ mode: "undone", operationId: 11 });
  });

  it("waits for a rating that started while it waited for another", async () => {
    const store = await primed([op({ id: 10 })]);
    undoLastOperation.mockResolvedValue({ operations: [] });
    const [first, meanwhile, last] = [deferred(), deferred(), deferred()];
    store.holdUndoFor(first.promise);
    const undoing = store.undo();
    store.holdUndoFor(meanwhile.promise);
    first.resolve();
    await vi.advanceTimersByTimeAsync(0);
    expect(undoLastOperation).not.toHaveBeenCalled();

    // This one starts while the history is read again.
    const history = deferred();
    listOperations.mockReturnValueOnce(history.promise);
    meanwhile.resolve();
    await vi.advanceTimersByTimeAsync(0);
    store.holdUndoFor(last.promise);
    history.resolve([op({ id: 10 })]);
    await vi.advanceTimersByTimeAsync(0);
    expect(undoLastOperation).not.toHaveBeenCalled();

    last.resolve();
    await undoing;
    expect(undoLastOperation).toHaveBeenCalledTimes(1);
  });

  it("does not wait for a rating of the session before", async () => {
    const store = await primed([op({ id: 10 })]);
    store.holdUndoFor(new Promise(() => {}));
    transitionSession();
    await store.refresh();
    undoLastOperation.mockResolvedValue({ operations: [] });
    store.undo();
    await vi.advanceTimersByTimeAsync(0);
    expect(undoLastOperation).toHaveBeenCalledTimes(1);
  });

  it("sends no undo when the session ended while it waited", async () => {
    const store = await primed([op({ id: 10 })]);
    const rating = deferred();
    store.holdUndoFor(rating.promise);
    const undoing = store.undo();
    transitionSession();
    rating.resolve();
    expect(await undoing).toBeNull();
    expect(undoLastOperation).not.toHaveBeenCalled();
  });

  it("refuses to undo when there is nothing to undo", async () => {
    const store = useOperationStore();
    serve([]);
    await store.refresh();
    await store.undo();
    expect(undoLastOperation).not.toHaveBeenCalled();
  });

  it("refuses to undo in a read-only session", async () => {
    const store = await primed([op({ id: 10 })]);
    readOnly.value = true;
    await store.undo();
    expect(undoLastOperation).not.toHaveBeenCalled();
  });

  it("surfaces a 409 as a warning and re-reads the stack", async () => {
    const store = await primed([op({ id: 10 })]);
    undoLastOperation.mockRejectedValue({
      response: { status: 409, data: { detail: "Nothing to undo" } },
    });
    serve([op({ id: 10, status: "undone" })]);

    await store.undo();

    expect(store.receipt).toBeNull();
    // The stack was re-read rather than left showing a step that is gone.
    expect(store.past).toHaveLength(0);
  });

  it("redoes and narrates the replayed step", async () => {
    const store = useOperationStore();
    serve([op({ id: 10, status: "undone" })]);
    await store.refresh();
    redoOperation.mockResolvedValue({ operations: [op({ id: 10 })] });
    serve([op({ id: 10 })]);

    await store.redo();

    expect(redoOperation).toHaveBeenCalledTimes(1);
    expect(store.receipt).toMatchObject({ mode: "did", operationId: 10 });
  });

  it("says on the receipt what an undo or redo could not put back", async () => {
    const store = await primed([op({ id: 10 })]);
    undoLastOperation.mockResolvedValue({
      operations: [op({ id: 10 })],
      skipped: [{ kind: "set", count: 1, target_ids: [5] }],
      nothing_applied: true,
    });
    serve([op({ id: 10, status: "undone" })]);
    await store.undo();
    expect(store.receipt).toMatchObject({
      mode: "undone",
      skipped: "Nothing changed: 1 picture was not put back in a deleted set",
    });

    redoOperation.mockResolvedValue({
      operations: [op({ id: 10 })],
      skipped: [
        { kind: "project", count: 1, target_ids: [3] },
        { kind: "person", count: 1, target_ids: [4] },
      ],
      nothing_applied: false,
    });
    serve([op({ id: 10 })]);
    await store.redo();
    expect(store.receipt).toMatchObject({
      mode: "did",
      skipped:
        "1 picture was not put back in a deleted project. " +
        "1 face was not put back on a deleted person",
    });
  });

  it("undoes one whole bulk action by batch id", async () => {
    const store = await primed([
      op({ id: 11, batch_id: "b1" }),
      op({ id: 10, batch_id: "b1" }),
    ]);
    undoBatch.mockResolvedValue({ operations: [] });
    serve([
      op({ id: 11, batch_id: "b1", status: "undone" }),
      op({ id: 10, batch_id: "b1", status: "undone" }),
    ]);

    await store.undoBatchById("b1");

    expect(undoBatch).toHaveBeenCalledWith(
      "b1",
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(store.receipt).toMatchObject({ mode: "undone" });
  });
});

describe("useOperationStore - undoTo walks the stack", () => {
  it("undoes every step from the newest down to the clicked one", async () => {
    const store = await primed([
      op({ id: 13 }),
      op({ id: 12 }),
      op({ id: 11 }),
    ]);
    undoOperation.mockImplementation(async (id) => ({
      operations: [op({ id })],
    }));
    serve([
      op({ id: 13, status: "undone" }),
      op({ id: 12, status: "undone" }),
      op({ id: 11 }),
    ]);

    const reverted = await store.undoTo(12);

    expect(undoOperation.mock.calls.map(([id]) => id)).toEqual([13, 12]);
    expect(reverted).toBe(2);
    expect(store.receipt).toMatchObject({ mode: "undone", steps: 2 });
  });

  it("does not re-request a batch sibling the server already reverted", async () => {
    const store = await primed([
      op({ id: 13, batch_id: "b1" }),
      op({ id: 12, batch_id: "b1" }),
      op({ id: 11 }),
    ]);
    // Undoing 13 takes its whole batch (12) with it.
    undoOperation.mockResolvedValue({
      operations: [op({ id: 13 }), op({ id: 12 })],
    });
    serve([op({ id: 11 })]);

    await store.undoTo(12);

    expect(undoOperation).toHaveBeenCalledTimes(1);
    expect(undoOperation).toHaveBeenCalledWith(
      13,
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  it("says nothing changed only when no step of the walk changed anything", async () => {
    const store = await primed([op({ id: 13 }), op({ id: 12 })]);
    undoOperation.mockImplementation(async (id) =>
      id === 13
        ? {
            operations: [op({ id })],
            skipped: [{ kind: "set", count: 1, target_ids: [5] }],
            nothing_applied: true,
          }
        : { operations: [op({ id })], skipped: [], nothing_applied: false },
    );
    serve([op({ id: 13, status: "undone" }), op({ id: 12, status: "undone" })]);

    await store.undoTo(12);

    expect(store.receipt).toMatchObject({
      steps: 2,
      skipped: "1 picture was not put back in a deleted set",
    });
  });

  // Two steps that each skipped one picture skipped two, so the walk adds the
  // counts per kind and the deleted sets they named, then words the note once.
  it("adds up what each step of the walk skipped", async () => {
    const store = await primed([op({ id: 13 }), op({ id: 12 })]);
    undoOperation.mockImplementation(async (id) => ({
      operations: [op({ id })],
      skipped: [
        { kind: "set", count: 1, target_ids: [id] },
        { kind: "face", count: 1, target_ids: [] },
      ],
      nothing_applied: true,
    }));
    serve([op({ id: 13, status: "undone" }), op({ id: 12, status: "undone" })]);

    await store.undoTo(12);

    expect(store.receipt).toMatchObject({
      steps: 2,
      skipped:
        "Nothing changed: 2 faces no longer exist. " +
        "2 pictures were not put back in 2 deleted sets",
    });
  });

  // The server refuses a step while a newer one is not undone.
  it("starts at the rating that was stored while it waited", async () => {
    const store = await primed([op({ id: 13 }), op({ id: 12 })]);
    undoOperation.mockImplementation(async (id) => ({
      operations: [op({ id })],
    }));
    const rating = deferred();
    store.holdUndoFor(rating.promise);
    const undoing = store.undoTo(12);
    serve([op({ id: 14 }), op({ id: 13 }), op({ id: 12 })]);
    rating.resolve();

    expect(await undoing).toBe(3);
    expect(undoOperation.mock.calls.map(([id]) => id)).toEqual([14, 13, 12]);
    expect(store.receipt).toMatchObject({ mode: "undone", steps: 3 });
  });

  // An answer read before the last part was stored does not name its step.
  it("starts at the newest rating when the history was already being read", async () => {
    const store = await primed([op({ id: 13 }), op({ id: 12 })]);
    undoOperation.mockImplementation(async (id) => ({
      operations: [op({ id })],
    }));
    const [early, late, rating] = [deferred(), deferred(), deferred()];
    listOperations
      .mockReturnValueOnce(early.promise)
      .mockReturnValueOnce(early.promise)
      .mockReturnValueOnce(late.promise)
      .mockReturnValueOnce(late.promise);
    store.holdUndoFor(rating.promise);
    store.refresh();
    const undoing = store.undoTo(12);
    rating.resolve();
    await vi.advanceTimersByTimeAsync(0);
    early.resolve([op({ id: 13 }), op({ id: 12 })]);
    await vi.advanceTimersByTimeAsync(0);
    expect(undoOperation).not.toHaveBeenCalled();

    late.resolve([op({ id: 14 }), op({ id: 13 }), op({ id: 12 })]);
    expect(await undoing).toBe(3);
    expect(undoOperation.mock.calls.map(([id]) => id)).toEqual([14, 13, 12]);
  });

  it("sends nothing when the step left the stack while it waited", async () => {
    const store = await primed([op({ id: 13 }), op({ id: 12 })]);
    const rating = deferred();
    store.holdUndoFor(rating.promise);
    const undoing = store.undoTo(12);
    serve([op({ id: 14 })]);
    rating.resolve();

    expect(await undoing).toBe(0);
    expect(undoOperation).not.toHaveBeenCalled();
    expect(store.busy).toBe(false);
  });

  it("ignores a step that is not on the stack", async () => {
    const store = await primed([op({ id: 13 })]);
    expect(await store.undoTo(999)).toBe(0);
    expect(undoOperation).not.toHaveBeenCalled();
  });
});

describe("useOperationStore - WebSocket reconciliation", () => {
  /** Fire an event and let the trailing-edge debounce elapse. */
  async function fire(store, payload) {
    const settled = store.onPictureEvent(payload);
    await vi.advanceTimersByTimeAsync(WS_REFRESH_DEBOUNCE_MS);
    await settled;
  }

  it("narrates an own-origin picture event", async () => {
    const store = await primed([op({ id: 9 })]);
    serve([op({ id: 10 }), op({ id: 9 })]);
    await fire(store, {
      type: "pictures_changed",
      origin_client_id: MY_CLIENT,
    });
    expect(store.receipt).not.toBeNull();
  });

  it("updates the stack silently for an external picture event", async () => {
    const store = await primed([op({ id: 9 })]);
    serve([op({ id: 10, origin_client_id: OTHER_CLIENT }), op({ id: 9 })]);
    await fire(store, {
      type: "pictures_changed",
      origin_client_id: OTHER_CLIENT,
    });
    expect(store.receipt).toBeNull();
    expect(store.past.map((o) => o.id)).toEqual([10, 9]);
  });

  it("collapses a burst into one re-read", async () => {
    const store = await primed([op({ id: 9 })]);
    listOperations.mockClear();
    serve([op({ id: 10 }), op({ id: 9 })]);

    // A bulk action emits a continuous stream of these; without the debounce
    // the two reads would poll back to back for the whole run.
    for (let i = 0; i < 20; i += 1) {
      store.onPictureEvent({
        type: "pictures_changed",
        origin_client_id: MY_CLIENT,
      });
      await vi.advanceTimersByTimeAsync(50);
    }
    await vi.advanceTimersByTimeAsync(WS_REFRESH_DEBOUNCE_MS);
    // One re-read: the log window and its applied rows, once each.
    expect(listOperations).toHaveBeenCalledTimes(2);
  });

  it("keeps the window narratable when a background event lands last", async () => {
    const store = await primed([op({ id: 9 })]);
    serve([op({ id: 10 }), op({ id: 9 })]);

    // The user's own change, then a background job's echo inside the same
    // window. Dropping the flag would silently swallow the user's receipt.
    store.onPictureEvent({
      type: "tags_changed",
      origin_client_id: MY_CLIENT,
    });
    const settled = store.onPictureEvent({ type: "pictures_changed" });
    await vi.advanceTimersByTimeAsync(WS_REFRESH_DEBOUNCE_MS);
    await settled;

    expect(store.receipt).not.toBeNull();
  });

  it("stays off the wire in a read-only session", async () => {
    readOnly.value = true;
    const store = useOperationStore();
    await store.onPictureEvent({ type: "pictures_changed" });
    await vi.advanceTimersByTimeAsync(WS_REFRESH_DEBOUNCE_MS);
    expect(listOperations).not.toHaveBeenCalled();
  });
});

describe("useOperationStore - a shortcut never does nothing silently", () => {
  it("says so when there is nothing to undo", async () => {
    const store = useOperationStore();
    serve([]);
    await store.refresh();
    await store.undo();

    expect(undoLastOperation).not.toHaveBeenCalled();
    expect(useNoticeStore().notices.map((n) => n.text)).toContain(
      "Nothing to undo.",
    );
  });

  it("says so when there is nothing to redo", async () => {
    const store = useOperationStore();
    serve([]);
    await store.refresh();
    await store.redo();
    expect(useNoticeStore().notices.map((n) => n.text)).toContain(
      "Nothing to redo.",
    );
  });

  it("queues repeated presses instead of dropping them", async () => {
    const store = await primed([op({ id: 12 }), op({ id: 11 })]);
    let resolveFirst;
    undoLastOperation
      .mockImplementationOnce(
        () => new Promise((resolve) => (resolveFirst = resolve)),
      )
      .mockResolvedValue({ operations: [] });

    const first = store.undo();
    // Hammering Ctrl+Z is the canonical idiom; a press landing mid-flight
    // must not be swallowed.
    store.undo();
    resolveFirst({ operations: [op({ id: 12 })] });
    await first;
    await vi.advanceTimersByTimeAsync(0);

    expect(undoLastOperation).toHaveBeenCalledTimes(2);
  });
});

describe("useOperationStore - another window changed the stack", () => {
  const notLatest = {
    response: {
      status: 409,
      data: {
        detail: {
          code: "undo_not_latest",
          message:
            "This can't be undone on its own: 1 later change came after it.",
          operation_ids: [10],
          scrapheap_picture_ids: [],
        },
      },
    },
  };
  const theirs = (overrides) =>
    op({ origin_client_id: OTHER_CLIENT, ...overrides });

  it("never takes back a newer step the window did not show", async () => {
    const store = await primed([op({ id: 10 })]);
    undoLastOperation.mockRejectedValueOnce(notLatest);
    undoLastOperation.mockResolvedValue({ operations: [theirs({ id: 11 })] });
    serve([theirs({ id: 11 }), op({ id: 10 })]);

    await store.undo();

    expect(undoLastOperation.mock.calls.map(([o]) => o.operationId)).toEqual([
      10,
    ]);
    const notice = useNoticeStore().notices.at(-1);
    expect(notice.text).toContain("1 later change came after it");
    expect(notice.action.label).toBe("Show history");
    // The button now shows that step as someone else's, so the next press may.
    expect(store.nextUndo.id).toBe(11);
    expect(store.nextUndoIsExternal).toBe(true);
    await store.undo();
    expect(undoLastOperation).toHaveBeenLastCalledWith(
      expect.objectContaining({ operationId: 11 }),
    );
  });

  it("leaves a step that came while an undo waited for a rating", async () => {
    const store = await primed([op({ id: 10 })]);
    const rating = deferred();
    store.holdUndoFor(rating.promise);
    const undoing = store.undo();
    serve([theirs({ id: 12 }), op({ id: 11 }), op({ id: 10 })]);
    rating.resolve();

    expect(await undoing).toBeNull();
    expect(undoLastOperation).not.toHaveBeenCalled();
    expect(useNoticeStore().notices.at(-1).text).toContain(
      "The Undo button now shows it",
    );
  });

  it("takes back this window's own newer step before its event is read", async () => {
    const store = await primed([op({ id: 10 })]);
    undoLastOperation.mockRejectedValueOnce(notLatest);
    undoLastOperation.mockResolvedValue({ operations: [op({ id: 11 })] });
    serve([op({ id: 11 }), op({ id: 10 })]);

    await store.undo();

    expect(undoLastOperation.mock.calls.map(([o]) => o.operationId)).toEqual([
      10, 11,
    ]);
    expect(store.receipt).toMatchObject({ mode: "undone", operationId: 11 });
  });

  it("drops a queued press when another window's step lands before it", async () => {
    const store = await primed([op({ id: 12 }), op({ id: 11 })]);
    const first = deferred();
    undoLastOperation.mockReturnValueOnce(first.promise);
    undoLastOperation.mockResolvedValue({ operations: [] });

    const undoing = store.undo();
    store.undo();
    serve([
      theirs({ id: 13 }),
      op({ id: 12, status: "undone" }),
      op({ id: 11 }),
    ]);
    first.resolve({ operations: [op({ id: 12 })] });
    await undoing;
    await vi.advanceTimersByTimeAsync(0);

    expect(undoLastOperation).toHaveBeenCalledTimes(1);
    expect(useNoticeStore().notices.at(-1).text).toBe(
      "Something else changed after that. The Undo button now shows it.",
    );
  });

  it("names a queued press's step from a read made after the first undo", async () => {
    const store = await primed([op({ id: 12 }), op({ id: 11 })]);
    const first = deferred();
    const staleRead = deferred();
    undoLastOperation.mockReturnValueOnce(first.promise);
    undoLastOperation.mockResolvedValue({ operations: [op({ id: 11 })] });

    const undoing = store.undo();
    store.undo();
    // A read that started before the undo landed is still on its way.
    getUndoState.mockReturnValueOnce(staleRead.promise);
    void store.refresh();
    serve([op({ id: 12, status: "undone" }), op({ id: 11 })]);
    first.resolve({ operations: [op({ id: 12 })] });
    await vi.advanceTimersByTimeAsync(0);
    staleRead.resolve({ can_undo: true, next_undo: op({ id: 12 }) });
    await undoing;
    await vi.advanceTimersByTimeAsync(0);

    expect(undoLastOperation.mock.calls.map(([o]) => o.operationId)).toEqual([
      12, 11,
    ]);
  });

  it("redoes the step the window names, or the notice's own", async () => {
    const store = await primed([op({ id: 10, status: "undone" })]);
    redoOperation.mockResolvedValue({ operations: [op({ id: 10 })] });
    await store.redo();
    await store.redo({ operationId: 9 });
    expect(redoOperation.mock.calls.map(([o]) => o.operationId)).toEqual([
      10, 9,
    ]);
  });
});

describe("useOperationStore - failure shapes", () => {
  it("reports a locked picture set as a state, not as an error", async () => {
    const store = await primed([op({ id: 10 })]);
    undoLastOperation.mockRejectedValue({
      response: { status: 423, data: { detail: "Set 'Eval slice' is locked" } },
    });
    serve([op({ id: 10 })]);

    await store.undo();

    const notice = useNoticeStore().notices.at(-1);
    expect(notice.level).toBe("warning");
    expect(notice.text).toContain("locked");
  });

  it("reads a structured refusal's sentence, never its object", async () => {
    const store = await primed([op({ id: 10 })]);
    undoLastOperation.mockRejectedValue({
      response: {
        status: 423,
        data: { detail: { code: "locked_set", sets: [{ name: "Keepers" }] } },
      },
    });
    serve([op({ id: 10 })]);

    await store.undo();

    const notice = useNoticeStore().notices.at(-1);
    expect(notice.text).toContain("Keepers");
    expect(notice.text).not.toContain("[object Object]");
  });

  it("retires a receipt that would still offer the action that failed", async () => {
    const store = await primed([op({ id: 10 })]);
    store.showReceipt(store.buildReceipt(op({ id: 10 }), "did"));
    undoLastOperation.mockRejectedValue({
      response: { status: 409, data: { detail: "Nothing to undo" } },
    });
    serve([op({ id: 10 })]);

    await store.undo();
    expect(store.receipt).toBeNull();
  });
});

describe("useOperationStore - nextUndoIsExternal", () => {
  it("is false for this client's own step", async () => {
    const store = await primed([op({ id: 10 })]);
    expect(store.nextUndoIsExternal).toBe(false);
  });

  it("is true for another tab's step and for a background job", async () => {
    const store = await primed([
      op({ id: 10, origin_client_id: OTHER_CLIENT }),
    ]);
    expect(store.nextUndoIsExternal).toBe(true);

    const other = await primed([op({ id: 11, origin_client_id: null })]);
    expect(other.nextUndoIsExternal).toBe(true);
  });

  it("is false when there is nothing to undo at all", async () => {
    const store = useOperationStore();
    serve([]);
    await store.refresh();
    expect(store.nextUndoIsExternal).toBe(false);
  });
});

describe("useOperationStore - reset", () => {
  it("drops the history, the receipt and the enablement flags", async () => {
    const store = await primed([op({ id: 10 })]);
    store.showReceipt(store.buildReceipt(op({ id: 10 }), "did"));
    store.reset();

    expect(store.operations).toEqual([]);
    expect(store.receipt).toBeNull();
    expect(store.canUndo).toBe(false);
    expect(store.canRedo).toBe(false);
    expect(store.loaded).toBe(false);
  });

  it("discards history reads that settle after the session changes", async () => {
    const store = useOperationStore();
    const rows = deferred();
    const state = deferred();
    listOperations.mockReturnValueOnce(rows.promise);
    getUndoState.mockReturnValueOnce(state.promise);

    const refreshing = store.refresh();
    transitionSession();
    rows.resolve([op({ id: 99 })]);
    state.resolve({ can_undo: true, next_undo: op({ id: 99 }) });
    await refreshing;

    expect(store.operations).toEqual([]);
    expect(store.loaded).toBe(false);
    expect(store.canUndo).toBe(false);
  });

  it("does not raise a receipt when an undo settles in a later session", async () => {
    const store = await primed([op({ id: 10 })]);
    const undoResult = deferred();
    undoLastOperation.mockReturnValueOnce(undoResult.promise);

    const undoing = store.undo();
    transitionSession();
    undoResult.resolve({ operations: [op({ id: 10 })] });
    await undoing;

    expect(store.busy).toBe(false);
    expect(store.receipt).toBeNull();
    expect(store.operations).toEqual([]);
  });

  it("does not raise a receipt when the session changes during post-undo refresh", async () => {
    const store = await primed([op({ id: 10 })]);
    undoLastOperation.mockResolvedValue({ operations: [op({ id: 10 })] });
    const rows = deferred();
    const state = deferred();
    listOperations.mockReturnValueOnce(rows.promise);
    getUndoState.mockReturnValueOnce(state.promise);

    const undoing = store.undo();
    await Promise.resolve();
    transitionSession();
    rows.resolve([]);
    state.resolve({ can_undo: false, can_redo: false });
    await undoing;

    expect(store.receipt).toBeNull();
    expect(store.operations).toEqual([]);
  });
});

// ---------------------------------------------------------------------------
// Ghost tiles - the `none → pending → committed` machine
// ---------------------------------------------------------------------------
//
// A move to the Scrapheap leaves its tiles on screen, ghosted, for as long as
// the undo is one click away. The window is the RECEIPT's, never a clock of its
// own, so every test below drives the ghosts by driving the receipt - that is
// the only way the two can be shown not to drift.

const MOVE = "pictures.scrapheap.move";

/** Raise the receipt a scrapheap move would raise, so it adopts the set. */
function raiseMoveReceipt(store, overrides = {}) {
  const row = op({
    id: 99,
    op_type: MOVE,
    summary: "Moved 2 pictures to the Scrapheap",
    ...overrides,
  });
  store.showReceipt(
    store.buildReceipt(row, row.undoable === false ? "blocked" : "did"),
  );
  return row;
}

describe("useOperationStore - ghost tiles", () => {
  it("ghosts a moved set and holds it for the receipt's destructive dwell", () => {
    const store = useOperationStore();
    expect(store.markGhosted([1, 2])).toBe(true);
    expect(store.ghostPictureIds).toEqual([1, 2]);
    expect(store.ghostState).toBe("pending");

    raiseMoveReceipt(store);
    expect(store.receipt.durationMs).toBe(RECEIPT_MS);

    // Still ghosted one tick before the dwell ends…
    vi.advanceTimersByTime(RECEIPT_MS - 1);
    expect(store.ghostState).toBe("pending");
    expect(store.collapsingPictureIds).toEqual([]);

    // …and handed to the grid the moment it does.
    vi.advanceTimersByTime(1);
    expect(store.ghostState).toBe("none");
    expect(store.takeCollapsingGhosts()).toEqual([1, 2]);
    expect(store.collapsingPictureIds).toEqual([]);
  });

  it("freezes the ghost window while the receipt is hovered", () => {
    const store = useOperationStore();
    store.markGhosted([1]);
    raiseMoveReceipt(store);

    vi.advanceTimersByTime(3000);
    store.pauseReceipt();
    // The whole remaining dwell passes with the pointer on the pill.
    vi.advanceTimersByTime(RECEIPT_MS * 3);
    expect(store.ghostState).toBe("pending");
    expect(store.collapsingPictureIds).toEqual([]);

    store.resumeReceipt();
    vi.advanceTimersByTime(RECEIPT_MS - 3000 - 1);
    expect(store.ghostState).toBe("pending");
    vi.advanceTimersByTime(1);
    expect(store.takeCollapsingGhosts()).toEqual([1]);
  });

  it("collapses the first set when a second move replaces the receipt in place", () => {
    const store = useOperationStore();
    store.markGhosted([1, 2]);
    raiseMoveReceipt(store, { id: 99 });

    store.markGhosted([3, 4]);
    expect(store.ghostPictureIds).toEqual([3, 4]);
    // The first set's one-click undo went with its pill, so its tiles go too.
    expect(store.takeCollapsingGhosts()).toEqual([1, 2]);
  });

  it("keeps a picture an undo put back out of a collapse the grid still holds", () => {
    const store = useOperationStore();
    store.markGhosted([1, 2]);
    store.markGhosted([3]);
    expect(store.collapsingPictureIds).toEqual([1, 2]);

    store.unghostPictures(["2"]);
    expect(store.takeCollapsingGhosts()).toEqual([1]);
    expect(store.ghostPictureIds).toEqual([3]);
  });

  it("collapses the set when an unrelated action takes the pill's slot", () => {
    const store = useOperationStore();
    store.markGhosted([5]);
    raiseMoveReceipt(store);

    // A tag edit raises its own receipt; the move's Undo is no longer offered.
    store.showReceipt(store.buildReceipt(op({ id: 100 }), "did"));
    expect(store.ghostState).toBe("none");
    expect(store.takeCollapsingGhosts()).toEqual([5]);
  });

  it("collapses immediately when the operation turns out not to be undoable", () => {
    const store = useOperationStore();
    store.markGhosted([6]);
    raiseMoveReceipt(store, { undoable: false });
    // A ghost promising an undo that does not exist is a lie.
    expect(store.takeCollapsingGhosts()).toEqual([6]);
  });

  it("collapses a set that no receipt ever adopts", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const store = useOperationStore();
    store.markGhosted([7]);

    vi.advanceTimersByTime(GHOST_ADOPT_TIMEOUT_MS);
    expect(store.ghostState).toBe("none");
    expect(store.takeCollapsingGhosts()).toEqual([7]);
    // Never silent: a dropped socket or an unrecorded operation is a real
    // condition and has to be traceable.
    expect(warn).toHaveBeenCalled();
    warn.mockRestore();
  });

  it("un-ghosts in place when an undo puts the pictures back", async () => {
    const store = await primed([op({ id: 10, op_type: MOVE })]);
    store.markGhosted([1, 2]);
    raiseMoveReceipt(store);

    undoLastOperation.mockResolvedValue({
      operations: [op({ id: 10, op_type: MOVE, status: "undone" })],
      restored_picture_ids: [1, 2],
      scrapheaped_picture_ids: [],
    });
    serve([op({ id: 10, op_type: MOVE, status: "undone" })]);
    await store.undo();

    expect(store.ghostState).toBe("none");
    // Un-ghosted, NOT collapsed: the tiles stay exactly where they are, so the
    // undo costs no refetch and no flash.
    expect(store.collapsingPictureIds).toEqual([]);
  });

  it("re-ghosts on redo, so the offer is symmetric", async () => {
    const store = await primed([
      op({ id: 10, op_type: MOVE, status: "undone" }),
    ]);
    redoOperation.mockResolvedValue({
      operations: [op({ id: 10, op_type: MOVE })],
      restored_picture_ids: [],
      scrapheaped_picture_ids: [1, 2],
    });
    serve([op({ id: 10, op_type: MOVE })]);
    await store.redo();

    expect(store.ghostPictureIds).toEqual([1, 2]);
    expect(store.ghostState).toBe("pending");
  });

  it("forgets the set silently when the grid was rebuilt underneath it", () => {
    const store = useOperationStore();
    store.markGhosted([1, 2]);
    raiseMoveReceipt(store);
    store.dropGhosts();

    expect(store.ghostState).toBe("none");
    // No collapse: the pictures are already absent from the refetched grid.
    expect(store.collapsingPictureIds).toEqual([]);
    // …and the receipt is untouched - undo is still on offer.
    expect(store.receipt).not.toBeNull();
  });

  it("declines to ghost in a read-only session", () => {
    readOnly.value = true;
    const store = useOperationStore();
    // No undo endpoints, so no window to hold the tiles open for; the caller
    // drops them outright instead.
    expect(store.markGhosted([1])).toBe(false);
    expect(store.ghostState).toBe("none");
  });

  it("drops every ghost on reset", () => {
    const store = useOperationStore();
    store.markGhosted([1]);
    store.reset();
    expect(store.ghostState).toBe("none");
    expect(store.ghostPictureIds).toEqual([]);
    expect(store.collapsingPictureIds).toEqual([]);
  });
});

// A second sentence on the SAME pill, for what an action deliberately did not
// do. Keep cover only skips a whole stack when a locked set or a character link
// would lose data, and that belongs beside the move it reports: splitting one
// action across a pill and a notice is how the half that needed a decision gets
// dismissed along with the half that did not.
describe("the receipt's second sentence", () => {
  const KEEP_COVER = {
    id: 2,
    op_type: "stack.keep_cover_only",
    summary: "Kept the cover of 3 stacks · 414 pictures to the Scrapheap",
    target_count: 414,
  };

  it("appends the caller's note to the operation the note names", async () => {
    const store = await primed([op()]);
    store.noteNextReceipt(
      "stack.keep_cover_only",
      "2 stacks skipped: held by a locked picture set.",
    );
    serve([op(KEEP_COVER), op()]);
    await store.refresh();

    expect(store.receipt.summary).toMatch(/^Kept the cover of \d+ stacks?$/);
    expect(store.receipt.note).toBe(
      "2 stacks skipped: held by a locked picture set.",
    );
  });

  // A note that outlived its action would eventually describe an unrelated one,
  // and a wrong second sentence is worse than none.
  it("never lands on an operation of a different type", async () => {
    const store = await primed([op()]);
    store.noteNextReceipt("stack.keep_cover_only", "2 stacks skipped.");
    serve([op({ id: 2 }), op()]);
    await store.refresh();
    expect(store.receipt.note).toBe("");

    // …and it is consumed rather than carried forward to the next receipt.
    serve([op(KEEP_COVER), op({ id: 2 }), op()]);
    await store.refresh();
    expect(store.receipt.note).toBe("");
  });

  it("treats a blank note as no note", async () => {
    const store = await primed([op()]);
    store.noteNextReceipt("stack.keep_cover_only", "");
    serve([op(KEEP_COVER), op()]);
    await store.refresh();
    expect(store.receipt.note).toBe("");
  });

  // A rotate of a large selection is several requests under one batch. A
  // picture event from an early request can narrate the batch before the last
  // request has answered, so the note arrives for a pill already up.
  it("reaches a pill its batch already raised", async () => {
    const ROTATE = { op_type: "pictures.rotate", batch_id: "cli-rot" };
    const store = await primed([op()]);
    serve([op({ ...ROTATE, id: 2 }), op()]);
    await store.refresh();
    expect(store.receipt.note).toBe("");

    store.noteNextReceipt("pictures.rotate", "3 left as they are.", "cli-rot");
    await store.refresh();
    expect(store.receipt.note).toBe("3 left as they are.");

    // A later request of the same batch grows the pill and keeps the note.
    serve([op({ ...ROTATE, id: 3 }), op({ ...ROTATE, id: 2 }), op()]);
    await store.refresh();
    expect(store.receipt.note).toBe("3 left as they are.");
  });
});

describe("useOperationStore - an undo that is not the newest step", () => {
  const refusal = (extra = {}) => ({
    response: {
      status: 409,
      data: {
        detail: {
          code: "undo_not_latest",
          message:
            "This can't be undone on its own: 2 later changes came after it.",
          operation_ids: [7, 6],
          batch_id: "b-1",
          later_change_count: 2,
          blocking_operation: op({ id: 9 }),
          scrapheap_picture_ids: [],
          ...extra,
        },
      },
    },
  });

  it("says how to get back and offers History on that step", async () => {
    const store = await primed([op({ id: 9 }), op({ id: 7, batch_id: "b-1" })]);
    undoBatch.mockRejectedValue(refusal());

    expect(await store.undoBatchById("b-1")).toBeNull();

    const notice = useNoticeStore().notices.at(-1);
    expect(notice.level).toBe("warning");
    expect(notice.text).toBe(
      "This can't be undone on its own: 2 later changes came after it.",
    );
    expect(notice.action.label).toBe("Show history");
    useNoticeStore().invokeAction(notice.id);
    expect(store.recoveryRequest).toMatchObject({
      kind: "history",
      operationIds: [7, 6],
    });
  });

  it("offers the Scrapheap when the step's pictures are still in it", async () => {
    const store = await primed([op({ id: 9 }), op({ id: 7, batch_id: "b-1" })]);
    undoBatch.mockRejectedValue(refusal({ scrapheap_picture_ids: [3, 4] }));

    await store.undoBatchById("b-1");

    const notice = useNoticeStore().notices.at(-1);
    expect(notice.action.label).toBe("Open Scrapheap");
    useNoticeStore().invokeAction(notice.id);
    expect(store.recoveryRequest).toMatchObject({ kind: "scrapheap" });
  });

  it("makes a repeated request a new one", async () => {
    const store = await primed([op({ id: 9 }), op({ id: 7, batch_id: "b-1" })]);
    undoBatch.mockRejectedValue(refusal());
    await store.undoBatchById("b-1");
    useNoticeStore().invokeAction(useNoticeStore().notices.at(-1).id);
    const first = store.recoveryRequest;
    await store.undoBatchById("b-1");
    useNoticeStore().invokeAction(useNoticeStore().notices.at(-1).id);
    expect(store.recoveryRequest).not.toBe(first);
    expect(store.recoveryRequest.seq).toBeGreaterThan(first.seq);
  });

  it("offers nothing on a plain 409", async () => {
    await primed([op({ id: 10 })]);
    const store = useOperationStore();
    undoLastOperation.mockRejectedValue({
      response: { status: 409, data: { detail: "Nothing to undo" } },
    });
    await store.undo();
    expect(useNoticeStore().notices.at(-1).action).toBeNull();
  });
});

describe("useOperationStore - history card refresh", () => {
  it("leaves out pictures only a turn touched, and keeps the rest", async () => {
    const store = await primed([op({ id: 10 })]);
    undoLastOperation.mockResolvedValue({
      operations: [
        op({ id: 10, op_type: "pictures.rotate", target_ids: [1, 2], status: "undone" }),
        op({ id: 11, op_type: "pictures.score", target_ids: [2, 3], status: "undone" }),
      ],
      picture_ids: [1, 2, 3],
      restored_picture_ids: [],
      scrapheaped_picture_ids: [],
    });
    serve([op({ id: 10, status: "undone" })]);
    await store.undo();

    // 1 repaints through its own `pixels` event; 2 also had its rating undone.
    expect(store.lastHistoryChange).toEqual({
      ids: [2, 3],
      ratingFields: { 2: ["score"], 3: ["score"] },
    });
  });

  it("publishes nothing for the undo of a turn alone", async () => {
    const store = await primed([op({ id: 10 })]);
    undoLastOperation.mockResolvedValue({
      operations: [
        op({ id: 10, op_type: "pictures.rotate", target_ids: [1], status: "undone" }),
      ],
      picture_ids: [1],
      restored_picture_ids: [],
      scrapheaped_picture_ids: [],
    });
    serve([op({ id: 10, status: "undone" })]);
    await store.undo();

    expect(store.lastHistoryChange).toBeNull();
  });
});
