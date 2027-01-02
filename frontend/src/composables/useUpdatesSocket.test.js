// The socket's ROUTING, not the decision tables behind it.
//
// `useUpdatesSocket` owns which store each `/ws/updates` message reaches;
// `useGridRealtimeSync` and `useDedupStore` own what each one then does, and
// both have their own tests. What is pinned here is the seam: a scrapheap move
// has to reach the Duplicates queue's store, which is the wiring that was
// missing when a deleted picture kept its tile in an open queue.

import { describe, it, expect, afterEach, beforeEach, vi } from "vitest";
import { ref } from "vue";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";

// Hoisted with the `vi.mock` factories that close over them: the factories run
// before the module body, so a plain `const` here would still be uninitialised.
const {
  applyPictureEvent,
  dedupResync,
  getPendingMoves,
  handleMessage,
  isReadOnly,
  isFullRestoreRequestInFlight,
  markFullRestoreSocketClosed,
  prepareForFullRestoreTransition,
  reloadAfterFullRestore,
} = vi.hoisted(() => ({
  applyPictureEvent: vi.fn(() => ({ action: "ignored", reason: "test" })),
  dedupResync: vi.fn(() => ({ action: "reload", reason: "test" })),
  getPendingMoves: vi.fn(async () => ({})),
  handleMessage: vi.fn(() => ({ action: "ignored", reason: "test" })),
  // Only ever read as `.value`, so a bare box stands in for the real ref
  // without dragging Vue into the hoisted block.
  isReadOnly: { value: false },
  isFullRestoreRequestInFlight: vi.fn(() => false),
  markFullRestoreSocketClosed: vi.fn(),
  prepareForFullRestoreTransition: vi.fn(),
  reloadAfterFullRestore: vi.fn(),
}));

const listTags = vi.hoisted(() => vi.fn(async () => []));
vi.mock("../api/tags", async (importOriginal) => ({
  ...(await importOriginal()),
  listTags,
}));

const patchWorkflowCard = vi.hoisted(() => vi.fn(async () => ({})));
const bootEpoch = vi.hoisted(() => vi.fn(() => null));
vi.mock("../api/workflows", () => ({ patchWorkflowCard }));

vi.mock("../stores/useDedupStore", () => ({
  useDedupStore: () => ({ applyPictureEvent, resync: dedupResync }),
}));

vi.mock("../api/moves", async (importOriginal) => ({
  ...(await importOriginal()),
  getPendingMoves,
}));

/** The deps the socket handed the realtime sync, for its view classifier. */
let realtimeDeps = null;

vi.mock("./useGridRealtimeSync", () => ({
  useGridRealtimeSync: (deps) => {
    realtimeDeps = deps;
    return { handleMessage, flushNow: vi.fn() };
  },
}));

vi.mock("../utils/fullRestoreTransition", () => ({
  isFullRestoreRequestInFlight,
  markFullRestoreSocketClosed,
  prepareForFullRestoreTransition,
  reloadAfterFullRestore,
}));

vi.mock("../utils/apiClient", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, isReadOnly, bootEpoch };
});

import {
  handleUpdatesSocketClose,
  useUpdatesSocket,
  VRAM_OOM_NOTICE_KEY,
  vramOomNotice,
} from "./useUpdatesSocket";
import { useNoticeStore } from "../stores/useNoticeStore";
import { useWsStore } from "../stores/useWsStore";
import { useTasksStore } from "../stores/useTasksStore";
import { useGridStore } from "../stores/useGridStore";
import { useFilterStore } from "../stores/useFilterStore";
import { useProjectStore } from "../stores/useProjectStore";
import { useSelectionStore } from "../stores/useSelectionStore";
import { useSortStore } from "../stores/useSortStore";
import { useWorkflowsStore } from "../stores/useWorkflowsStore";
import { useModelShelfStore } from "../stores/useModelShelfStore";
import { useWorkflowTemplatesStore } from "../stores/useWorkflowTemplatesStore";
import { useModelFoldersStore } from "../stores/useModelFoldersStore";
import { useOperationStore } from "../stores/useOperationStore";
import { useInboxStore } from "../stores/useInboxStore";
import { useReviewSessionsStore } from "../stores/useReviewSessionsStore";
import { useImportFoldersStore } from "../stores/useImportFoldersStore";
import { useMovesStore } from "../stores/useMovesStore";
import { useSnapshotsStore } from "../stores/useSnapshotsStore";
import { useLightboxWindowStore } from "../stores/useLightboxWindowStore";
import { useFilterListsStore } from "../stores/useFilterListsStore";
// The real ones: the apiClient mock below spreads `importOriginal`, so a test
// can drive an actual session transition rather than a stand-in for one.
import {
  API_BASE_URL,
  apiClient,
  isAuthenticated,
  notifySessionReset,
} from "../utils/apiClient";

describe("updates socket close lifecycle", () => {
  it("reloads a non-initiating client after a library switch", () => {
    const reload = vi.fn();
    const reconnect = vi.fn();

    handleUpdatesSocketClose(
      { code: 1012, reason: "Library switched" },
      { reload, reconnect },
    );

    expect(reload).toHaveBeenCalledOnce();
    expect(reconnect).not.toHaveBeenCalled();
  });

  it("reconnects a client the server stopped sending to", () => {
    const reload = vi.fn();
    const reconnect = vi.fn();

    handleUpdatesSocketClose(
      { code: 1012, reason: "Missed updates" },
      { reload, reconnect },
    );

    expect(reload).not.toHaveBeenCalled();
    expect(reconnect).toHaveBeenCalledOnce();
  });

  it("reconnects after an ordinary transport close", () => {
    const reload = vi.fn();
    const reconnect = vi.fn();

    handleUpdatesSocketClose({ code: 1006, reason: "" }, { reload, reconnect });

    expect(reload).not.toHaveBeenCalled();
    expect(reconnect).toHaveBeenCalledOnce();
  });
});

/** How the full-restore barrier closes an established socket. */
const RESTORE_CLOSE = { code: 1012, reason: "Database restore in progress" };

/** The last socket the composable opened, so a test can push a frame at it. */
let socket = null;
/** The component the composable is mounted in, unmounted after each case. */
let host = null;
let socketCount = 0;

class FakeWebSocket {
  static OPEN = 1;
  constructor(url) {
    socketCount += 1;
    this.url = url;
    this.readyState = 1;
    this.onopen = null;
    this.onmessage = null;
    this.onclose = null;
    socket = this;
  }
  send() {}
  close(code = 1000) {
    this.onclose?.({ code });
  }
}

/**
 * Stand in for the reads a reopened socket makes, so a case can see which ran
 * without any of them reaching the network.
 */
function stubResyncReads() {
  const snapshots = useSnapshotsStore();
  return {
    operations: vi.spyOn(useOperationStore(), "refresh").mockResolvedValue(),
    inbox: vi.spyOn(useInboxStore(), "refreshSoon").mockReturnValue(),
    reviews: vi.spyOn(useReviewSessionsStore(), "refreshSoon").mockReturnValue(),
    importFolders: vi
      .spyOn(useImportFoldersStore(), "refreshSoon")
      .mockReturnValue(),
    workflows: vi.spyOn(useWorkflowsStore(), "onWorkflowsChanged"),
    snapshots: vi.spyOn(snapshots, "fetchSnapshots").mockResolvedValue(),
    snapshotStatus: vi.spyOn(snapshots, "fetchStatus").mockResolvedValue(),
    tasks: vi.spyOn(useTasksStore(), "nudge").mockReturnValue(),
    modelShelf: vi.spyOn(useModelShelfStore(), "fetchRows").mockResolvedValue(),
    templates: vi
      .spyOn(useWorkflowTemplatesStore(), "onModelsArrived")
      .mockReturnValue(),
    modelFolders: vi
      .spyOn(useModelFoldersStore(), "refresh")
      .mockResolvedValue(),
  };
}

/** Deliver one server frame, exactly as the browser would. */
function receive(payload) {
  socket.onmessage({ data: JSON.stringify(payload) });
}

beforeEach(() => {
  setActivePinia(createPinia());
  socket = null;
  socketCount = 0;
  isReadOnly.value = false;
  bootEpoch.mockReset().mockReturnValue(null);
  applyPictureEvent.mockClear();
  dedupResync.mockClear();
  getPendingMoves.mockReset();
  getPendingMoves.mockResolvedValue({});
  handleMessage.mockClear();
  reloadAfterFullRestore.mockClear();
  prepareForFullRestoreTransition.mockClear();
  markFullRestoreSocketClosed.mockClear();
  isFullRestoreRequestInFlight.mockReset();
  isFullRestoreRequestInFlight.mockReturnValue(false);
  vi.stubGlobal("WebSocket", FakeWebSocket);
});

afterEach(() => {
  host?.unmount();
  host = null;
});

/**
 * Open the socket from inside a component, as App.vue does.
 *
 * The composable registers an `onUnmounted` cleanup, so calling it bare would
 * both warn and leave the socket open between cases.
 */
function connect({
  openModel,
  gridContainer = ref(null),
  refreshSidebar = vi.fn(),
  refreshSidebarDebounced = vi.fn(),
  onCharactersChanged,
} = {}) {
  host = mount({
    setup() {
      useUpdatesSocket({
        gridContainer,
        refreshSidebar,
        refreshSidebarDebounced,
        refreshSidebarPicturesDebounced: vi.fn(),
        onCharactersChanged,
        openModel,
      }).connectUpdatesSocket();
      return () => null;
    },
  });
}

describe("useUpdatesSocket: routing to the duplicate queue", () => {
  it("hands a scrapheap move to the dedup store", () => {
    connect();
    const payload = {
      type: "pictures_changed",
      change_kind: "removed",
      picture_ids: [7, 8],
      source: "ui",
    };
    receive(payload);
    expect(applyPictureEvent).toHaveBeenCalledWith(payload);
  });

  // The queue never applies a scrapheap move optimistically, so its own tab's
  // echo is as new to it as another tab's: unlike the grid, which suppresses it.
  it("hands over its own tab's echo too", () => {
    connect();
    receive({
      type: "pictures_changed",
      change_kind: "removed",
      picture_ids: [7],
      source: "ui",
      origin_client_id: "whoever",
    });
    expect(applyPictureEvent).toHaveBeenCalledTimes(1);
  });

  it("hands over a restore", () => {
    connect();
    receive({
      type: "pictures_changed",
      change_kind: "restored",
      picture_ids: [7],
      source: "ui",
    });
    expect(applyPictureEvent).toHaveBeenCalledTimes(1);
  });

  it("leaves other message types alone", () => {
    connect();
    receive({ type: "tags_changed", picture_ids: [7] });
    receive({ type: "picture_imported", picture_ids: [7] });
    expect(applyPictureEvent).not.toHaveBeenCalled();
  });

  // A share/read-only session has no duplicate queue to keep current, and its
  // token cannot read the dedup routes a refill would call.
  it("stays out of a read-only session", () => {
    isReadOnly.value = true;
    connect();
    receive({
      type: "pictures_changed",
      change_kind: "removed",
      picture_ids: [7],
      source: "ui",
    });
    expect(applyPictureEvent).not.toHaveBeenCalled();
  });
});

describe("useUpdatesSocket: the Inbox counts follow arrivals and filings", () => {
  it("re-reads them on an import, a set change and a person change", async () => {
    const { useInboxStore } = await import("../stores/useInboxStore");
    const refreshSoon = vi.spyOn(useInboxStore(), "refreshSoon");
    connect();
    receive({ type: "picture_imported", picture_ids: [7] });
    receive({ type: "pictures_changed", change_kind: "updated", picture_ids: [7] });
    receive({ type: "characters_changed" });
    expect(refreshSoon).toHaveBeenCalledTimes(3);
    receive({ type: "tags_changed", picture_ids: [7] });
    expect(refreshSoon).toHaveBeenCalledTimes(3);
  });

  it("stays out of a read-only session", async () => {
    const { useInboxStore } = await import("../stores/useInboxStore");
    const refreshSoon = vi.spyOn(useInboxStore(), "refreshSoon");
    isReadOnly.value = true;
    connect();
    receive({ type: "picture_imported", picture_ids: [7] });
    expect(refreshSoon).not.toHaveBeenCalled();
  });
});

// The search field reads its tag suggestions at most every 30 s. An undo that
// puts a tag back must show it at once, not up to 30 s later.
describe("useUpdatesSocket: a tag change makes the tag suggestions stale", () => {
  it("so the next read asks the server again", async () => {
    const filterLists = useFilterListsStore();
    listTags.mockReset().mockResolvedValueOnce([{ tag: "beach", count: 1 }]);
    await filterLists.load("tags");
    connect();

    listTags.mockResolvedValueOnce([
      { tag: "beach", count: 1 },
      { tag: "sunset", count: 1 },
    ]);
    receive({ type: "tags_changed", picture_ids: [7] });
    await filterLists.load("tags");

    expect(listTags).toHaveBeenCalledTimes(2);
    expect(filterLists.lists.tags.map((row) => row.tag)).toEqual([
      "beach",
      "sunset",
    ]);
  });

  it("and changes during a slow read cost one more read, not one each", async () => {
    const filterLists = useFilterListsStore();
    const answers = [];
    const answerLater = () => new Promise((resolve) => answers.push(resolve));
    listTags.mockReset().mockImplementation(answerLater);
    connect();

    const open = filterLists.load("tags");
    for (const id of [7, 8, 9]) {
      receive({ type: "tags_changed", picture_ids: [id] });
    }
    expect(listTags).toHaveBeenCalledTimes(1);

    // Its rows show at once, and one read follows for the three changes.
    answers[0]([{ tag: "sunset", count: 1 }]);
    await open;
    expect(filterLists.lists.tags).toEqual([{ tag: "sunset", count: 1 }]);
    expect(listTags).toHaveBeenCalledTimes(2);

    // A change during that one does not start a third: the next use does.
    const second = filterLists.load("tags");
    receive({ type: "tags_changed", picture_ids: [10] });
    answers[1]([{ tag: "sunset", count: 4 }]);
    await second;
    expect(filterLists.lists.tags).toEqual([{ tag: "sunset", count: 4 }]);
    expect(listTags).toHaveBeenCalledTimes(2);

    const next = filterLists.load("tags");
    answers[2]([{ tag: "sunset", count: 5 }]);
    await next;
    expect(filterLists.lists.tags).toEqual([{ tag: "sunset", count: 5 }]);
    expect(listTags).toHaveBeenCalledTimes(3);
  });

  it("and a field already open on that read still gets the new list", async () => {
    const filterLists = useFilterListsStore();
    let answerOld;
    listTags
      .mockReset()
      .mockReturnValueOnce(new Promise((resolve) => (answerOld = resolve)))
      .mockResolvedValueOnce([{ tag: "sunset", count: 1 }]);
    connect();

    const open = filterLists.load("tags");
    receive({ type: "tags_changed", picture_ids: [7] });
    answerOld([]);
    await open;
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(listTags).toHaveBeenCalledTimes(2);
    expect(filterLists.lists.tags).toEqual([{ tag: "sunset", count: 1 }]);
  });
});

describe("useUpdatesSocket: an open review's staleness follows imports", () => {
  it("re-reads the open reviews on an import, and not on an edit", () => {
    const refreshSoon = vi
      .spyOn(useReviewSessionsStore(), "refreshSoon")
      .mockReturnValue();
    connect();
    receive({ type: "pictures_changed", change_kind: "updated", picture_ids: [7] });
    receive({ type: "tags_changed", picture_ids: [7] });
    expect(refreshSoon).not.toHaveBeenCalled();
    receive({ type: "picture_imported", picture_ids: [7] });
    expect(refreshSoon).toHaveBeenCalledOnce();
  });

  it("stays out of a read-only session", () => {
    const refreshSoon = vi
      .spyOn(useReviewSessionsStore(), "refreshSoon")
      .mockReturnValue();
    isReadOnly.value = true;
    connect();
    receive({ type: "picture_imported", picture_ids: [7] });
    expect(refreshSoon).not.toHaveBeenCalled();
  });
});

// Each sidebar refresh is a full pass of its counts, and the server sends a
// face auto-assignment as two `characters_changed` frames back to back.
describe("useUpdatesSocket: a person change refreshes the sidebar", () => {
  it("through the debounced refresh, so back-to-back frames cost one pass", () => {
    const refreshSidebar = vi.fn();
    const refreshSidebarDebounced = vi.fn();
    connect({ refreshSidebar, refreshSidebarDebounced });
    receive({ type: "characters_changed" });
    receive({ type: "characters_changed" });
    expect(refreshSidebar).not.toHaveBeenCalled();
    expect(refreshSidebarDebounced).toHaveBeenCalledTimes(2);
  });

  // A sheet's panels join their person after the Studio's own re-read, once
  // face extraction has read them: only this event says so.
  it("and tells the Studio, but not on a picture or tag change", () => {
    const onCharactersChanged = vi.fn();
    connect({ onCharactersChanged });
    receive({ type: "pictures_changed", change_kind: "updated", picture_ids: [7] });
    receive({ type: "tags_changed", picture_ids: [7] });
    expect(onCharactersChanged).not.toHaveBeenCalled();
    receive({ type: "characters_changed" });
    expect(onCharactersChanged).toHaveBeenCalledTimes(1);
  });
});

// A person's page and "Unassigned" list pictures by whose faces they hold.
describe("useUpdatesSocket: faces moved in another window", () => {
  const moved = {
    type: "characters_changed",
    picture_ids: [7, 8],
    origin_client_id: "another-window",
  };

  // Each opens on All pictures, as those routes do.
  it.each([
    ["a person", () => (useSelectionStore().selectedCharacter = 42)],
    ["Unassigned", () => (useSelectionStore().selectedCharacter = "UNASSIGNED")],
    [
      'the "No character" filter',
      () => (useFilterStore().noCharacterFilter = true),
    ],
    [
      "the Inbox",
      () => (useSelectionStore().selectedFolderFilter = { inbox: true }),
    ],
    ["a project", () => (useProjectStore().projectViewMode = "project")],
    // `/set/3?project=none`: a set's page has no person chosen.
    [
      'a set\'s "Not in a project" pictures',
      () => {
        Object.assign(useSelectionStore(), {
          selectedCharacter: null,
          selectedSet: 3,
          selectedSetIds: [3],
        });
        useProjectStore().projectViewMode = "project";
      },
    ],
    [
      "the likeness to a person",
      () => (useSortStore().selectedSort = "CHARACTER_LIKENESS"),
    ],
  ])("offer a refresh to a grid that shows %s", (_label, open) => {
    connect();
    open();
    receive(moved);
    expect(useWsStore().sortChangedExternalIds).toEqual([7, 8]);
  });

  it("offer the refresh at once while a tagging pass runs", () => {
    connect();
    useSelectionStore().selectedCharacter = 42;
    useTasksStore().workerSnapshots = { TagTask: { active: true, total: 800 } };
    receive(moved);
    expect(useWsStore().sortChangedExternalIds).toEqual([7, 8]);
  });

  // The filmstrip stays as it was opened, and closing it reads the grid again.
  it("leave the refresh to the close of an open lightbox", () => {
    const markLightboxDeferredRefresh = vi.fn();
    const isLightboxOpen = vi.fn(() => true);
    connect({
      gridContainer: ref({ isLightboxOpen, markLightboxDeferredRefresh }),
    });
    useSelectionStore().selectedCharacter = 42;
    // A rename moves no picture, so it asks for no read.
    receive({ ...moved, picture_ids: [] });
    expect(markLightboxDeferredRefresh).not.toHaveBeenCalled();
    receive(moved);
    expect(markLightboxDeferredRefresh).toHaveBeenCalledOnce();
    expect(useWsStore().sortChangedExternalIds).toEqual([]);

    isLightboxOpen.mockReturnValue(false);
    receive(moved);
    expect(markLightboxDeferredRefresh).toHaveBeenCalledOnce();
    expect(useWsStore().sortChangedExternalIds).toEqual([7, 8]);
  });

  it("offer none where faces do not decide the view, or nobody moved one", () => {
    connect();
    const selection = useSelectionStore();
    for (const selected of ["ALL", "SCRAPHEAP", null]) {
      selection.selectedCharacter = selected;
      receive(moved);
    }
    // The Scrapheap is listed whole, also with a project still chosen.
    selection.selectedCharacter = "SCRAPHEAP";
    useProjectStore().projectViewMode = "project";
    receive(moved);
    useProjectStore().projectViewMode = "global";
    selection.selectedCharacter = null;
    // A set's page leaves the filter out, and "In no set" asks for no person.
    useFilterStore().noCharacterFilter = true;
    receive(moved);
    useFilterStore().noCharacterFilter = false;
    selection.selectedCharacter = "ALL";
    useFilterStore().noSetFilter = true;
    receive(moved);
    selection.selectedCharacter = 42;
    receive({ ...moved, origin_client_id: useWsStore().clientId });
    // Background work names no window.
    receive({ ...moved, origin_client_id: null });
    // A rename moves no picture.
    receive({ ...moved, picture_ids: [] });
    expect(useWsStore().sortChangedExternalIds).toEqual([]);
  });
});

describe("useUpdatesSocket: connection lifecycle", () => {
  it("opens the socket on the configured backend origin", () => {
    connect();
    const backend = new URL(API_BASE_URL);
    const opened = new URL(socket.url);
    expect(opened.protocol).toBe(
      backend.protocol === "https:" ? "wss:" : "ws:",
    );
    expect(opened.host).toBe(backend.host);
    expect(opened.pathname).toBe("/api/v1/ws/updates");
  });

  it("does not reconnect after an intentional disconnect", async () => {
    vi.useFakeTimers();
    connect();
    expect(socketCount).toBe(1);

    host.unmount();
    host = null;
    await vi.advanceTimersByTimeAsync(2500);

    expect(socketCount).toBe(1);
    vi.useRealTimers();
  });

  it("reconnects after an ordinary unexpected close", async () => {
    vi.useFakeTimers();
    connect();
    socket.onclose({ code: 1006 });
    await vi.advanceTimersByTimeAsync(2000);
    expect(socketCount).toBe(2);
    expect(markFullRestoreSocketClosed).not.toHaveBeenCalled();
    vi.useRealTimers();
  });

  it("closes the detached Lightbox window on a library switch, and reloads the main one", async () => {
    const reload = vi.fn();
    const close = vi.spyOn(window, "close").mockImplementation(() => {});
    const location = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { reload },
    });
    try {
      connect();
      useLightboxWindowStore().isLightboxWindow = true;
      socket.onclose({ code: 1012, reason: "Library switched" });
      expect(close).toHaveBeenCalledOnce();
      expect(reload).not.toHaveBeenCalled();

      useLightboxWindowStore().isLightboxWindow = false;
      socket.onclose({ code: 1012, reason: "Library switched" });
      expect(reload).toHaveBeenCalledOnce();
      expect(close).toHaveBeenCalledOnce();
    } finally {
      Object.defineProperty(window, "location", {
        configurable: true,
        value: location,
      });
      close.mockRestore();
    }
  });

  it("re-reads the grid and sidebar once a socket that missed updates reopens", async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    const location = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { reload },
    });
    try {
      const refreshSidebar = vi.fn();
      // The grid's own re-read: its reload for a live update is skipped while
      // the grid is scrolled.
      const refetchInPlace = vi.fn();
      stubResyncReads();
      connect({ refreshSidebar, gridContainer: ref({ refetchInPlace }) });
      receive({ type: "connected", epoch: "test-epoch-a" });

      socket.onclose({ code: 1012, reason: "Missed updates" });
      await vi.advanceTimersByTimeAsync(2000);
      expect(reload).not.toHaveBeenCalled();
      expect(socketCount).toBe(2);
      expect(refetchInPlace).not.toHaveBeenCalled();
      const wsStore = useWsStore();
      wsStore.addPendingExternalImportIds([5]);
      wsStore.addSortChangedExternalIds([3]);

      receive({ type: "connected", epoch: "test-epoch-a" });
      expect(refetchInPlace).toHaveBeenCalledOnce();
      expect(refreshSidebar).toHaveBeenCalledOnce();
      expect(wsStore.pendingExternalImportIds).toEqual([]);
      expect(wsStore.sortChangedExternalIds).toEqual([]);
    } finally {
      Object.defineProperty(window, "location", {
        configurable: true,
        value: location,
      });
      vi.useRealTimers();
    }
  });

  // The stream feeds more than the grid, and a reconnect replays none of it.
  it("picks up what the other stores missed once the socket reopens", async () => {
    vi.useFakeTimers();
    const reads = stubResyncReads();
    connect();
    receive({ type: "connected", epoch: "test-epoch-a" });
    // The first socket has missed nothing.
    expect(getPendingMoves).not.toHaveBeenCalled();
    expect(dedupResync).not.toHaveBeenCalled();

    // A folder was reorganised while the socket was down, so its
    // external_moves_pending frame went nowhere.
    const move = { review_id: 1, picture_id: 7 };
    getPendingMoves.mockResolvedValue({ unambiguous: [move] });
    // The shelf and the model folders re-read only once they have been read.
    useModelShelfStore().loaded = true;
    useModelFoldersStore().loaded = true;
    socket.onclose({ code: 1006 });
    await vi.advanceTimersByTimeAsync(2000);
    receive({ type: "connected", epoch: "test-epoch-a" });
    await vi.advanceTimersByTimeAsync(0);

    expect(useMovesStore().unambiguous).toEqual([move]);
    expect(dedupResync).toHaveBeenCalledOnce();
    expect(reads.operations).toHaveBeenCalledWith({ narrate: false });
    expect(reads.inbox).toHaveBeenCalledOnce();
    expect(reads.importFolders).toHaveBeenCalledOnce();
    expect(reads.reviews).toHaveBeenCalledOnce();
    expect(reads.workflows).toHaveBeenCalledWith({ reason: "recipes" });
    expect(reads.snapshots).toHaveBeenCalledOnce();
    expect(reads.snapshotStatus).toHaveBeenCalledOnce();
    expect(reads.tasks).toHaveBeenCalledOnce();
    expect(reads.modelShelf).toHaveBeenCalledOnce();
    // As a scan: what arrived while the socket was down wears its New badge.
    expect(reads.modelShelf).toHaveBeenCalledWith({ markNew: true });
    expect(reads.templates).toHaveBeenCalledOnce();
    expect(reads.modelFolders).toHaveBeenCalledWith({ quiet: true });
    expect(useWsStore().wsResync.key).toBe(1);
    vi.useRealTimers();
  });

  it("leaves the model shelf and folders alone on reopening when neither has been read", async () => {
    vi.useFakeTimers();
    const reads = stubResyncReads();
    connect();
    receive({ type: "connected", epoch: "test-epoch-a" });
    socket.onclose({ code: 1006 });
    await vi.advanceTimersByTimeAsync(2000);
    receive({ type: "connected", epoch: "test-epoch-a" });
    await vi.advanceTimersByTimeAsync(0);

    expect(useWsStore().wsResync.key).toBe(1);
    expect(reads.modelShelf).not.toHaveBeenCalled();
    expect(reads.modelFolders).not.toHaveBeenCalled();
    vi.useRealTimers();
  });

  // A share session is sent no events, so it has missed none.
  it("re-reads nothing when a read-only session's socket reopens", async () => {
    vi.useFakeTimers();
    isReadOnly.value = true;
    const reads = stubResyncReads();
    const refreshSidebar = vi.fn();
    const refetchInPlace = vi.fn();
    connect({ refreshSidebar, gridContainer: ref({ refetchInPlace }) });
    receive({ type: "connected", epoch: "test-epoch-a" });
    socket.onclose({ code: 1006 });
    await vi.advanceTimersByTimeAsync(2000);
    receive({ type: "connected", epoch: "test-epoch-a" });
    await vi.advanceTimersByTimeAsync(0);

    expect(refetchInPlace).not.toHaveBeenCalled();
    expect(refreshSidebar).not.toHaveBeenCalled();
    expect(getPendingMoves).not.toHaveBeenCalled();
    expect(dedupResync).not.toHaveBeenCalled();
    for (const read of Object.values(reads)) {
      expect(read).not.toHaveBeenCalled();
    }
    expect(useWsStore().wsResync.key).toBe(0);
    vi.useRealTimers();
  });

  // A switch or a full restore while the socket was down leaves the tab holding
  // ids from a library that is no longer there.
  it("reloads a tab whose socket reopens after a library switch or restore", async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    const location = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { reload },
    });
    try {
      const refetchInPlace = vi.fn();
      connect({ gridContainer: ref({ refetchInPlace }) });
      receive({ type: "connected", epoch: "test-epoch-a" });
      socket.onclose({ code: 1006 });
      await vi.advanceTimersByTimeAsync(2000);

      receive({ type: "connected", epoch: "test-epoch-b" });
      await vi.advanceTimersByTimeAsync(2500);

      expect(reload).toHaveBeenCalledOnce();
      expect(refetchInPlace).not.toHaveBeenCalled();
      expect(socketCount).toBe(2);
    } finally {
      Object.defineProperty(window, "location", {
        configurable: true,
        value: location,
      });
      vi.useRealTimers();
    }
  });

  // A switch after the session check and before the first socket: the tab's
  // first reads may be the old library's, and no reconnect will compare.
  it("reloads a tab whose first socket opens on another epoch than its session check", () => {
    const reload = vi.fn();
    const location = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { reload },
    });
    try {
      bootEpoch.mockReturnValue("test-epoch-a");
      connect({ gridContainer: ref({ refetchInPlace: vi.fn() }) });
      receive({ type: "connected", epoch: "test-epoch-b" });
      expect(reload).toHaveBeenCalledOnce();
    } finally {
      Object.defineProperty(window, "location", {
        configurable: true,
        value: location,
      });
    }
  });

  // With no session check (a share link), the first frame only records.
  it("keeps a tab whose first socket opens on its session check's epoch", () => {
    const reload = vi.fn();
    const location = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { reload },
    });
    try {
      bootEpoch.mockReturnValue("test-epoch-a");
      connect({ gridContainer: ref({ refetchInPlace: vi.fn() }) });
      receive({ type: "connected", epoch: "test-epoch-a" });
      expect(reload).not.toHaveBeenCalled();
      expect(socketCount).toBe(1);
    } finally {
      Object.defineProperty(window, "location", {
        configurable: true,
        value: location,
      });
    }
  });

  it("leaves the initiating tab to its restore request when its socket reopens on the restored library", async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    const location = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { reload },
    });
    try {
      connect();
      receive({ type: "connected", epoch: "test-epoch-a" });
      socket.onclose({ code: 1006 });
      await vi.advanceTimersByTimeAsync(2000);
      isFullRestoreRequestInFlight.mockReturnValue(true);
      const close = vi.spyOn(socket, "close");

      receive({ type: "connected", epoch: "test-epoch-b" });
      await vi.advanceTimersByTimeAsync(2500);

      expect(reload).not.toHaveBeenCalled();
      // The library changed under it, so even a failed request reloads it,
      // and until then it hears nothing about the restored library.
      expect(markFullRestoreSocketClosed).toHaveBeenCalledTimes(1);
      expect(close).toHaveBeenCalledOnce();
      expect(socketCount).toBe(2);
    } finally {
      Object.defineProperty(window, "location", {
        configurable: true,
        value: location,
      });
      vi.useRealTimers();
    }
  });

  it("reconnects without reloading when the server stops", async () => {
    vi.useFakeTimers();
    connect();
    // uvicorn's graceful shutdown closes every socket with a bare 1012.
    socket.onclose({ code: 1012 });
    await vi.advanceTimersByTimeAsync(2000);
    expect(reloadAfterFullRestore).not.toHaveBeenCalled();
    expect(socketCount).toBe(2);
    vi.useRealTimers();
  });

  it.each(["Credential ended", "Token expired"])(
    "signs the tab out once the socket's credential is gone (%s)",
    async (reason) => {
      vi.useFakeTimers();
      const sessionCheck = vi
        .spyOn(apiClient, "get")
        .mockRejectedValue({ response: { status: 401 } });
      isAuthenticated.value = true;
      connect();
      socket.onclose({ code: 1008, reason });
      await vi.advanceTimersByTimeAsync(2500);
      expect(isAuthenticated.value).toBe(false);
      expect(socketCount).toBe(1);
      sessionCheck.mockRestore();
      vi.useRealTimers();
    },
  );

  it("reconnects when another tab has signed in again", async () => {
    vi.useFakeTimers();
    const sessionCheck = vi
      .spyOn(apiClient, "get")
      .mockResolvedValue({ data: { status: "success" } });
    connect();
    socket.onclose({ code: 1008, reason: "Credential ended" });
    await vi.advanceTimersByTimeAsync(2500);
    expect(socketCount).toBe(2);
    sessionCheck.mockRestore();
    vi.useRealTimers();
  });

  it("hard reloads a non-initiating tab from the pre-drain restore event", async () => {
    vi.useFakeTimers();
    connect();
    const drainedSocket = socket;

    receive({ type: "restore_started", resource_type: "full" });
    expect(prepareForFullRestoreTransition).toHaveBeenCalledTimes(1);
    expect(reloadAfterFullRestore).not.toHaveBeenCalled();
    drainedSocket.onclose(RESTORE_CLOSE);
    drainedSocket.onclose(RESTORE_CLOSE);
    drainedSocket.onmessage({
      data: JSON.stringify({
        type: "restore_completed",
        resource_type: "full",
      }),
    });
    await vi.advanceTimersByTimeAsync(2500);

    expect(reloadAfterFullRestore).toHaveBeenCalledTimes(1);
    expect(markFullRestoreSocketClosed).not.toHaveBeenCalled();
    expect(socketCount).toBe(1);
    vi.useRealTimers();
  });

  it("hard reloads a read-only tab when the restore barrier drains it", () => {
    isReadOnly.value = true;
    connect();

    socket.onclose(RESTORE_CLOSE);

    expect(reloadAfterFullRestore).toHaveBeenCalledTimes(1);
  });

  it("uses close code 1012 when the tab missed restore_started", async () => {
    vi.useFakeTimers();
    connect();

    socket.onclose(RESTORE_CLOSE);
    await vi.advanceTimersByTimeAsync(2500);

    expect(reloadAfterFullRestore).toHaveBeenCalledTimes(1);
    expect(socketCount).toBe(1);
    vi.useRealTimers();
  });

  it("leaves the initiating tab to its request-driven reload", async () => {
    vi.useFakeTimers();
    isFullRestoreRequestInFlight.mockReturnValue(true);
    connect();

    receive({ type: "restore_started", resource_type: "full" });
    socket.onclose(RESTORE_CLOSE);
    await vi.advanceTimersByTimeAsync(2500);

    expect(reloadAfterFullRestore).not.toHaveBeenCalled();
    expect(socketCount).toBe(1);
    // The request's failure path reloads on this mark.
    expect(markFullRestoreSocketClosed).toHaveBeenCalledTimes(1);
    vi.useRealTimers();
  });

  it("leaves the initiating tab to its request-driven reload when it misses updates", async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    const location = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { reload },
    });
    try {
      isFullRestoreRequestInFlight.mockReturnValue(true);
      connect();

      receive({ type: "restore_started", resource_type: "full" });
      socket.onclose({ code: 1012, reason: "Missed updates" });
      await vi.advanceTimersByTimeAsync(2500);

      expect(reload).not.toHaveBeenCalled();
      expect(reloadAfterFullRestore).not.toHaveBeenCalled();
      expect(socketCount).toBe(1);
      expect(markFullRestoreSocketClosed).toHaveBeenCalledTimes(1);
    } finally {
      Object.defineProperty(window, "location", {
        configurable: true,
        value: location,
      });
      vi.useRealTimers();
    }
  });

  it("hard reloads a full restore without incremental store reads", () => {
    connect();
    receive({ type: "restore_completed", resource_type: "full" });
    expect(reloadAfterFullRestore).toHaveBeenCalledTimes(1);
  });
});

describe("useUpdatesSocket: the GPU out-of-memory notice", () => {
  it("raises one warning card that counts the attempts used", () => {
    connect();

    receive({
      type: "vram_oom",
      task_type: "DescriptionTask",
      attempt: 1,
      max_attempts: 3,
      gave_up: false,
    });

    const noticeStore = useNoticeStore();
    expect(noticeStore.notices).toHaveLength(1);
    expect(noticeStore.notices[0].level).toBe("warning");
    expect(noticeStore.notices[0].text).toContain("attempt 1 of 3");
    // The one thing the reader can act on: it is very rarely this app's own
    // budgeting that filled the card.
    expect(noticeStore.notices[0].text).toContain("another program");
    // Must outlive the backend's pause between attempts, or the next frame
    // opens a second card instead of updating this one. The level default
    // (6 s) is too close to that pause to rely on.
    expect(noticeStore.notices[0].timeout).toBeGreaterThanOrEqual(15000);
  });

  it("updates the same card as the retries go by, rather than stacking", async () => {
    vi.useFakeTimers();
    connect();

    // Real timing: the backend pauses between attempts, so the card has to
    // still be alive when the next frame lands or the key coalesces nothing.
    receive({ type: "vram_oom", attempt: 1, max_attempts: 3, gave_up: false });
    await vi.advanceTimersByTimeAsync(5000);
    receive({ type: "vram_oom", attempt: 2, max_attempts: 3, gave_up: false });
    await vi.advanceTimersByTimeAsync(5000);
    receive({ type: "vram_oom", attempt: 3, max_attempts: 3, gave_up: true });

    const noticeStore = useNoticeStore();
    expect(noticeStore.notices).toHaveLength(1);
    expect(noticeStore.notices[0].key).toBe(VRAM_OOM_NOTICE_KEY);
    // The last frame is the one the user is left reading: all three attempts
    // are gone and nothing was written.
    expect(noticeStore.notices[0].text).toContain("after 3 attempts");
    expect(noticeStore.notices[0].text).toContain("Nothing was changed");
    vi.useRealTimers();
  });

  it("closes the card when a later attempt succeeds", async () => {
    vi.useFakeTimers();
    connect();

    receive({ type: "vram_oom", attempt: 1, max_attempts: 3, gave_up: false });
    await vi.advanceTimersByTimeAsync(5000);
    receive({
      type: "vram_oom",
      attempt: 2,
      max_attempts: 3,
      gave_up: false,
      recovered: true,
    });

    const noticeStore = useNoticeStore();
    expect(noticeStore.notices).toHaveLength(1);
    // Not left reading "retrying" about work that finished.
    expect(noticeStore.notices[0].level).toBe("success");
    expect(noticeStore.notices[0].text).toContain("freed up");
    // The attempt that did the work, not the one that OOMed before it.
    expect(noticeStore.notices[0].text).toContain("attempt 2 of 3");
    vi.useRealTimers();
  });

  it("promises nothing when the sequence ended before its last attempt", () => {
    connect();

    // The task OOMed once and then died of something else (or the app is
    // shutting down): the retries were not exhausted, so the card must not
    // claim nothing changed or that this will be tried again.
    receive({ type: "vram_oom", attempt: 2, max_attempts: 3, gave_up: true });

    const text = useNoticeStore().notices[0].text;
    expect(text).toContain("stopped on attempt 2 of 3");
    expect(text).not.toContain("Nothing was changed");
    expect(text).not.toContain("tried again later");
  });

  it("says nothing to a read-only session", () => {
    isReadOnly.value = true;
    connect();

    receive({ type: "vram_oom", attempt: 1, max_attempts: 3, gave_up: false });

    // A share viewer cannot act on the machine's GPU, and the backend does not
    // deliver the event to them either - this is the second lock.
    expect(useNoticeStore().notices).toHaveLength(0);
  });
});

describe("vramOomNotice names the process holding the card", () => {
  it("names the largest other process when the backend could see it", () => {
    const notice = vramOomNotice({
      attempt: 1,
      max_attempts: 3,
      gave_up: false,
      recovered: false,
      other_processes: [
        { name: "lms", used_mb: 18432 },
        { name: "Xorg", used_mb: 210 },
      ],
    });
    expect(notice.text).toContain("lms is holding 18.0 GB of the card");
    expect(notice.text).not.toContain("probably");
  });

  it("falls back to the guess when nobody could be named", () => {
    const notice = vramOomNotice({
      attempt: 3,
      max_attempts: 3,
      gave_up: true,
      recovered: false,
      other_processes: [],
    });
    expect(notice.text).toContain(
      "another program is probably holding the card",
    );
  });
});

describe("the view-changed pill while the tagger runs", () => {
  /** Mount the composable and hand back its API plus the stores it drives. */
  function mountApi(gridContainer = ref(null)) {
    let api = null;
    host = mount({
      setup() {
        api = useUpdatesSocket({
          gridContainer,
          refreshSidebar: vi.fn(),
          refreshSidebarPicturesDebounced: vi.fn(),
        });
        return () => null;
      },
    });
    return { api, wsStore: useWsStore(), tasksStore: useTasksStore() };
  }

  it("holds the ids while tagging runs and raises one pill when it ends", async () => {
    const { api, wsStore, tasksStore } = mountApi();
    tasksStore.workerSnapshots = { TagTask: { active: true, total: 800 } };
    await host.vm.$nextTick();
    expect(tasksStore.taggingActive).toBe(true);

    api.onFlagSortChanged([1, 2]);
    api.onFlagSortChanged([2, 3]);
    expect(wsStore.sortChangedExternalIds).toEqual([]);

    tasksStore.workerSnapshots = { TagTask: { active: false, total: 800 } };
    await host.vm.$nextTick();
    expect(tasksStore.taggingActive).toBe(false);
    expect([...wsStore.sortChangedExternalIds].sort()).toEqual([1, 2, 3]);
  });

  it("leaves the held ids to the close of a lightbox open when it ends", async () => {
    const markLightboxDeferredRefresh = vi.fn();
    const { api, wsStore, tasksStore } = mountApi(
      ref({ isLightboxOpen: () => true, markLightboxDeferredRefresh }),
    );
    tasksStore.workerSnapshots = { TagTask: { active: true, total: 800 } };
    await host.vm.$nextTick();
    api.onFlagSortChanged([1, 2]);

    tasksStore.workerSnapshots = { TagTask: { active: false, total: 800 } };
    await host.vm.$nextTick();
    expect(markLightboxDeferredRefresh).toHaveBeenCalledOnce();
    expect(wsStore.sortChangedExternalIds).toEqual([]);
  });

  it("raises the pill at once for a tag edit made in another window", async () => {
    const { api, wsStore, tasksStore } = mountApi();
    api.connectUpdatesSocket();
    tasksStore.workerSnapshots = { TagTask: { active: true, total: 800 } };
    // What the grid does with a tag change from outside, under a tag filter.
    const landTags = (picture_ids, origin_client_id) => {
      receive({ type: "tags_changed", picture_ids, origin_client_id });
      const { pictureIds, background } = wsStore.wsTagUpdate;
      api.onFlagSortChanged(pictureIds, background);
    };

    landTags([4], null);
    expect(wsStore.sortChangedExternalIds).toEqual([]);
    landTags([7], "another-window");
    expect(wsStore.sortChangedExternalIds).toEqual([7]);
  });

  it("raises the pill at once when nothing is tagging", () => {
    const { api, wsStore } = mountApi();
    api.onFlagSortChanged([7]);
    expect(wsStore.sortChangedExternalIds).toEqual([7]);
  });

  it("drops held ids when the grid rebuilds", async () => {
    const { api, wsStore, tasksStore } = mountApi();
    tasksStore.workerSnapshots = { TagTask: { active: true, total: 8 } };
    await host.vm.$nextTick();
    api.onFlagSortChanged([5]);

    useGridStore().gridVersion += 1;
    await host.vm.$nextTick();
    tasksStore.workerSnapshots = {};
    await host.vm.$nextTick();
    expect(wsStore.sortChangedExternalIds).toEqual([]);
  });

  // The hold is a plain Set inside the composable, so it dies with the
  // composable. A pass over a large library runs for minutes; anything that
  // takes App.vue down inside that window - a re-login, a full-restore
  // transition - used to take the whole batch with it, and the view that came
  // back was never told it had changed. The store outlives the composable, so
  // teardown hands them over instead of dropping them.
  //
  // `taggingActive` is deliberately still true at unmount: that is the whole
  // scenario, and a flush that re-tested it would put the ids straight back
  // into a Set nothing will ever read again.
  it("hands held ids to the store when the app unmounts mid-pass", async () => {
    const { api, wsStore, tasksStore } = mountApi();
    tasksStore.workerSnapshots = { TagTask: { active: true, total: 800 } };
    await host.vm.$nextTick();
    expect(tasksStore.taggingActive).toBe(true);

    api.onFlagSortChanged([11, 12]);
    expect(wsStore.sortChangedExternalIds).toEqual([]);

    host.unmount();
    host = null;

    expect(tasksStore.taggingActive).toBe(true);
    expect([...wsStore.sortChangedExternalIds].sort()).toEqual([11, 12]);
  });

  // The hand-over above lands on the way DOWN, and the only production unmount
  // is the session ending: `logout()` notifies its reset and then flips
  // `isAuthenticated`, so the ids arrive in the store *after* the reset has
  // already run. A picture id means nothing outside the session that made it -
  // a different library reuses the same numbers - so what stops the next login
  // in this tab being offered the previous session's pictures is the store
  // clearing on the reset that login itself fires.
  it("does not carry held ids into the next session in this tab", async () => {
    const { api, wsStore, tasksStore } = mountApi();
    tasksStore.workerSnapshots = { TagTask: { active: true, total: 800 } };
    await host.vm.$nextTick();
    api.onFlagSortChanged([31, 32]);

    notifySessionReset("logout"); // logout notifies BEFORE the unmount
    host.unmount();
    host = null;
    expect([...wsStore.sortChangedExternalIds].sort()).toEqual([31, 32]);

    notifySessionReset("login"); // ...and the next login notifies again

    expect(wsStore.sortChangedExternalIds).toEqual([]);
  });

  it("does not carry the import pill into the next session either", () => {
    // The half that predates the hand-over: an ordinary import pill queued
    // before a logout survived it the same way.
    const { wsStore } = mountApi();
    wsStore.addPendingExternalImportIds([41, 42]);

    notifySessionReset("login");

    expect(wsStore.pendingExternalImportIds).toEqual([]);
  });

  it("does not raise a pill on unmount when nothing was held", () => {
    const { wsStore } = mountApi();
    host.unmount();
    host = null;
    expect(wsStore.sortChangedExternalIds).toEqual([]);
  });
});

describe("useWsStore: the view-changed pill", () => {
  // useGridRealtimeSync raises this pill straight on the store, for a smart
  // score that lands on a fresh import under a smart-score sort.
  it("does not offer a picture the new-pictures pill holds", () => {
    const wsStore = useWsStore();
    wsStore.addPendingExternalImportIds([5, 6]);

    wsStore.addSortChangedExternalIds([5, 7]);

    expect(wsStore.sortChangedExternalIds).toEqual([7]);
  });
});

describe("useUpdatesSocket: the grid adapter", () => {
  it("passes insert options on, so a Scrapheap comeback does not flash as new", () => {
    const insertGridImagesById = vi.fn();
    connect({ gridContainer: ref({ insertGridImagesById }) });

    realtimeDeps.grid.insertGridImagesById([7], { highlight: false });

    expect(insertGridImagesById).toHaveBeenCalledWith([7], {
      highlight: false,
    });
  });
});

describe("useUpdatesSocket: text read from a picture (#1197)", () => {
  it("never counts as a change to the view", () => {
    connect();
    expect(realtimeDeps.pictureChangeAffectsView(["ocr_text"])).toBe(false);
    // The control: an unknown field still does.
    expect(realtimeDeps.pictureChangeAffectsView(["tags"])).toBe(true);
  });

  it("signals the lightbox with the pictures whose text changed", () => {
    connect();
    const wsStore = useWsStore();
    receive({
      type: "pictures_changed",
      change_kind: "updated",
      picture_ids: [7],
      fields: ["ocr_text"],
    });
    expect(wsStore.wsTextUpdate).toEqual({ key: 1, pictureIds: [7] });
    receive({
      type: "pictures_changed",
      change_kind: "updated",
      picture_ids: [7],
      fields: ["detections"],
    });
    expect(wsStore.wsTextUpdate.key).toBe(1);
  });
});

// The wire that carries an undo of a rotate from the socket to the open
// lightbox. Without it the lightbox's watcher is never triggered at all, and
// nothing that tests the lightbox by setting its prop would notice (#1419).
describe("useUpdatesSocket: a picture was turned (#1419)", () => {
  it("signals the lightbox with the pictures that were turned", () => {
    connect();
    const wsStore = useWsStore();
    receive({
      type: "pictures_changed",
      change_kind: "updated",
      picture_ids: [7],
      fields: ["orientation", "pixels"],
    });
    expect(wsStore.wsOrientationUpdate).toEqual({ key: 1, pictureIds: [7] });
  });

  // The narrowing that keeps background work out of the lightbox. Three
  // producers rewrite a file's bytes without turning it: the thumbnail
  // regeneration task (`["pixels"]`, up to 64 ids a batch, streaming for the
  // length of an import) and the layout move route and its task
  // (`["file_path", "pixels"]`). The lightbox's <img> URL is built from the
  // picture id, the format and the orientation, so none of them touch it.
  it("stays put for a thumbnail regeneration, which turns nothing", () => {
    connect();
    const wsStore = useWsStore();
    receive({
      type: "pictures_changed",
      change_kind: "updated",
      picture_ids: [7],
      fields: ["pixels"],
    });
    expect(wsStore.wsOrientationUpdate.key).toBe(0);
  });

  it("stays put for a layout move, which turns nothing either", () => {
    connect();
    const wsStore = useWsStore();
    receive({
      type: "pictures_changed",
      change_kind: "updated",
      picture_ids: [7],
      fields: ["file_path", "pixels"],
    });
    expect(wsStore.wsOrientationUpdate.key).toBe(0);
  });

  it("stays put for a change that did not rewrite the file", () => {
    connect();
    const wsStore = useWsStore();
    receive({
      type: "pictures_changed",
      change_kind: "updated",
      picture_ids: [7],
      fields: ["detections"],
    });
    expect(wsStore.wsOrientationUpdate.key).toBe(0);
  });

  it("advances the key per frame, so two turns are two signals", () => {
    connect();
    const wsStore = useWsStore();
    const frame = {
      type: "pictures_changed",
      change_kind: "updated",
      picture_ids: [7],
      fields: ["orientation", "pixels"],
    };
    receive(frame);
    receive(frame);
    expect(wsStore.wsOrientationUpdate.key).toBe(2);
  });

  it("never reloads the grid or raises the view-changed pill for a turn", () => {
    connect();
    expect(
      realtimeDeps.pictureChangeAffectsView(["orientation", "pixels"]),
    ).toBe(false);
    // The control: an unknown field still does.
    expect(realtimeDeps.pictureChangeAffectsView(["tags"])).toBe(true);
  });
});

// The wire that carries a stack made in the other window to an open lightbox,
// whose filmstrip the grid's deferred re-read never reaches (#3773).
describe("useUpdatesSocket: pictures were stacked elsewhere (#3773)", () => {
  const stacked = (extra) => ({
    type: "pictures_changed",
    change_kind: "updated",
    picture_ids: [5, 9],
    fields: ["stack_count", "stack_id"],
    source: "ui",
    ...extra,
  });

  it("signals the lightbox for a stack made in another window", () => {
    connect();
    const wsStore = useWsStore();
    receive(stacked({ origin_client_id: "the-other-window" }));
    expect(wsStore.wsStackUpdate).toEqual({ key: 1, pictureIds: [5, 9] });
  });

  it("signals the lightbox for a reorder in another window (#4015)", () => {
    connect();
    const wsStore = useWsStore();
    receive(
      stacked({
        origin_client_id: "the-other-window",
        fields: ["stack_position"],
      }),
    );
    expect(wsStore.wsStackUpdate).toEqual({ key: 1, pictureIds: [5, 9] });
  });

  it("stays put for this window's own stack, folded where it was made", () => {
    connect();
    const wsStore = useWsStore();
    receive(stacked({ origin_client_id: wsStore.clientId }));
    expect(wsStore.wsStackUpdate.key).toBe(0);
  });

  it("stays put for background work, which moves no card under the reader", () => {
    connect();
    const wsStore = useWsStore();
    receive(stacked({ origin_client_id: null, source: "external" }));
    expect(wsStore.wsStackUpdate.key).toBe(0);
  });

  it("stays put for a badge count that moved no picture", () => {
    connect();
    const wsStore = useWsStore();
    receive(
      stacked({ origin_client_id: "the-other-window", fields: ["stack_count"] }),
    );
    expect(wsStore.wsStackUpdate.key).toBe(0);
  });
});

// The wire that carries a rating, a heart or the undo of one to the open
// lightbox, whose filmstrip shows them from a frozen snapshot (#3826).
describe("useUpdatesSocket: pictures were rated (#3826)", () => {
  const rated = (extra) => ({
    type: "pictures_changed",
    change_kind: "updated",
    picture_ids: [5, 9],
    origin_client_id: "some-tab",
    ...extra,
  });

  it("signals the lightbox, also for this window's own undo", () => {
    connect();
    const wsStore = useWsStore();
    receive(rated());
    expect(wsStore.wsRatingUpdate).toEqual({ key: 1, pictureIds: [5, 9] });
    receive(rated({ origin_client_id: wsStore.clientId, source: "ui" }));
    expect(wsStore.wsRatingUpdate.key).toBe(2);
  });

  it("stays put for background work, a delete and a change that names its field", () => {
    connect();
    const wsStore = useWsStore();
    receive(rated({ origin_client_id: null }));
    receive(rated({ change_kind: "removed" }));
    receive(rated({ fields: ["detections"] }));
    expect(wsStore.wsRatingUpdate.key).toBe(0);
  });
});

// A layout move of a fresh workflow output arrives with no origin. Outside a
// folder view the file's path selects nothing, so it must not count as a
// view change; inside one the move can take the card out of the view.
describe("useUpdatesSocket: a moved file affects only a folder view", () => {
  it("is invisible to a view that does not filter by folder", () => {
    connect();
    useSelectionStore().selectedFolderFilter = null;
    expect(realtimeDeps.pictureChangeAffectsView(["file_path"])).toBe(false);
    expect(
      realtimeDeps.pictureChangeAffectsView(["file_path", "pixels"]),
    ).toBe(false);
  });

  it("affects a folder view, by path or by reference folder", () => {
    connect();
    const selection = useSelectionStore();
    selection.selectedFolderFilter = { pathPrefix: "/people/", label: "people" };
    expect(realtimeDeps.pictureChangeAffectsView(["file_path"])).toBe(true);
    selection.selectedFolderFilter = { referenceFolderId: 3, label: "refs" };
    expect(realtimeDeps.pictureChangeAffectsView(["file_path"])).toBe(true);
  });

  it("does not count the Inbox as a folder view", () => {
    connect();
    useSelectionStore().selectedFolderFilter = { inbox: true };
    expect(realtimeDeps.pictureChangeAffectsView(["file_path"])).toBe(false);
  });
});

describe("useUpdatesSocket: models_arrived", () => {
  it("hands the arrival to the shelf store", () => {
    connect();
    const arrived = vi.spyOn(useModelShelfStore(), "onModelsArrived");
    receive({ type: "models_arrived", model_ids: [4] });
    expect(arrived).toHaveBeenCalledTimes(1);
    // The ids go along: they are what says an arrival completed a template.
    expect(arrived).toHaveBeenCalledWith([4], { fromDownloads: false });
  });

  it("announces a Downloads arrival with a Show that opens the shelf on it", () => {
    const openModel = vi.fn();
    connect({ openModel });
    const arrived = vi.spyOn(useModelShelfStore(), "onModelsArrived");
    receive({ type: "models_arrived", model_ids: [7, 8], from_downloads: true });

    expect(arrived).toHaveBeenCalledWith([7, 8], { fromDownloads: true });
    const notices = useNoticeStore().notices;
    expect(notices).toHaveLength(1);
    expect(notices[0].text).toBe(
      "2 new models arrived from your Downloads folder.",
    );
    notices[0].action.handler();
    expect(openModel).toHaveBeenCalledWith(7);
  });

  it("says nothing for a folder scan's arrival", () => {
    connect({ openModel: vi.fn() });
    receive({ type: "models_arrived", model_ids: [7] });
    expect(useNoticeStore().notices).toHaveLength(0);
  });

  it("has the Templates tab re-read which of its files are on the shelf", () => {
    connect();
    const reread = vi.spyOn(useWorkflowTemplatesStore(), "onModelsArrived");
    receive({ type: "models_arrived", model_ids: [4] });
    expect(reread).toHaveBeenCalledTimes(1);
  });

  it("re-reads the model folders' counts only once they have been read", () => {
    connect();
    const folders = useModelFoldersStore();
    const refresh = vi.spyOn(folders, "refresh").mockResolvedValue();
    receive({ type: "models_arrived", model_ids: [4] });
    expect(refresh).not.toHaveBeenCalled();

    folders.loaded = true;
    receive({ type: "models_arrived", model_ids: [5] });
    expect(refresh).toHaveBeenCalledWith({ quiet: true });
  });
});

describe("useUpdatesSocket: workflows_changed (#1696)", () => {
  afterEach(() => vi.useRealTimers());

  it("delivers a burst once, a second later, with every rename and the recipes bump", async () => {
    vi.useFakeTimers();
    connect();
    const store = useWorkflowsStore();
    const changed = vi.spyOn(store, "onWorkflowsChanged");
    store.selectedKeys = ["auto:a"];
    const epoch = store.recipesEpoch;

    receive({ type: "workflows_changed", reason: "regrouped", keys: [], renamed: { "auto:a": "auto:b" } });
    receive({ type: "workflows_changed", reason: "recipes", keys: [], renamed: {} });
    receive({ type: "workflows_changed", reason: "regrouped", keys: [], renamed: { "auto:b": "auto:c" } });
    await vi.advanceTimersByTimeAsync(999);
    expect(changed).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);

    expect(changed).toHaveBeenCalledTimes(1);
    expect(changed.mock.calls[0][0]).toEqual({
      reason: "recipes",
      renamed: { "auto:a": "auto:b", "auto:b": "auto:c" },
    });
    // Both halves land: the rename is followed even though the reason the
    // burst carries is "recipes", and the Recipes tab is told.
    expect(store.selectedKeys).toEqual(["auto:c"]);
    expect(store.recipesEpoch).toBe(epoch + 1);
  });

  it("skips this tab's own echo", async () => {
    vi.useFakeTimers();
    connect();
    useWsStore().clientId = "this-tab";
    const changed = vi.spyOn(useWorkflowsStore(), "onWorkflowsChanged");

    receive({ type: "workflows_changed", reason: "changed", keys: [], renamed: {}, origin_client_id: "this-tab" });
    await vi.advanceTimersByTimeAsync(2000);
    expect(changed).not.toHaveBeenCalled();

    receive({ type: "workflows_changed", reason: "changed", keys: [], renamed: {}, origin_client_id: "other-tab" });
    await vi.advanceTimersByTimeAsync(2000);
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("delivers nothing once the socket's host is gone", async () => {
    vi.useFakeTimers();
    connect();
    const changed = vi.spyOn(useWorkflowsStore(), "onWorkflowsChanged");

    receive({ type: "workflows_changed", reason: "changed", keys: [], renamed: {} });
    host.unmount();
    host = null;
    await vi.advanceTimersByTimeAsync(2000);
    expect(changed).not.toHaveBeenCalled();
  });
});

describe("useUpdatesSocket: the GPU queue's resource_lease event", () => {
  it("re-reads the Tasks tab's poll on every lease change, and says nothing for a preemption", () => {
    connect();
    const tasks = useTasksStore();
    const nudge = vi.spyOn(tasks, "nudge");

    receive({ type: "resource_lease", lease_id: "lease-1", tenant: "comfyui", label: "x", kind: "heavy", state: "waiting", change: "waiting", worker_type: null, run_id: "run-1", workflow_id: "auto:k", code: null, text: "" });
    expect(nudge).toHaveBeenCalledTimes(1);

    receive({ type: "resource_lease", lease_id: "lease-2", tenant: "pixlstash", label: "Tagging", kind: "light", state: "released", change: "preempted", worker_type: "TagTask", run_id: null, workflow_id: null, code: null, text: "Stopped to make room" });
    expect(nudge).toHaveBeenCalledTimes(2);
    expect(useNoticeStore().notices).toHaveLength(0);
  });

  it("warns once that a workflow now runs alone after it ran out of memory, with Turn off", async () => {
    connect();
    receive({
      type: "resource_lease",
      lease_id: "lease-3",
      tenant: "comfyui",
      label: "ComfyUI 'Portrait upscale ×4'",
      kind: "exclusive",
      state: "granted",
      change: "warning",
      worker_type: null,
      run_id: "run-3",
      workflow_id: "auto:portrait",
      code: "vram_oom_exclusive",
      text: "Portrait upscale ×4 ran out of GPU memory 3 runs in a row and now runs alone.",
    });

    const noticeStore = useNoticeStore();
    const [notice] = noticeStore.notices;
    expect(notice.level).toBe("warning");
    expect(notice.text).toContain("now runs alone.");
    expect(notice.action.label).toBe("Turn off");

    // Turn off turns the switch back off, for that workflow only.
    noticeStore.invokeAction(notice.id);
    await vi.waitFor(() =>
      expect(patchWorkflowCard).toHaveBeenCalledWith("auto:portrait", { exclusive: false }),
    );
  });

  it("does not warn for a run-alone switch that names no workflow", () => {
    connect();
    receive({ type: "resource_lease", change: "warning", code: "vram_oom_exclusive", text: "x" });
    expect(useNoticeStore().notices).toHaveLength(0);
  });

  it("warns when a trainer exited without giving its GPU memory back", () => {
    connect();
    receive({
      type: "resource_lease",
      lease_id: "lease-9",
      tenant: "aitoolkit",
      change: "warning",
      code: "aitoolkit_memory_not_released",
      text: "AI-toolkit exited but 3.0 GB of GPU memory was not released (process 4242).",
    });
    const [notice] = useNoticeStore().notices;
    expect(notice.level).toBe("warning");
    expect(notice.text).toContain("was not released");
  });

  it("does not warn for a warning with another code", () => {
    connect();
    receive({ type: "resource_lease", change: "warning", code: "something_else", workflow_id: "w", text: "x" });
    expect(useNoticeStore().notices).toHaveLength(0);
  });
});


describe("useUpdatesSocket: a face redetect landing", () => {
  it("passes the pictures, the added count and the asking tab on", () => {
    connect();
    receive({
      type: "pictures_changed",
      change_kind: "updated",
      fields: ["faces"],
      picture_ids: [3],
      new_faces: 0,
      origin_client_id: "tab-1",
    });
    const update = useWsStore().wsFacesUpdate;
    expect(update.pictureIds).toEqual([3]);
    expect(update.newFaces).toBe(0);
    expect(update.originClientId).toBe("tab-1");
  });
});
