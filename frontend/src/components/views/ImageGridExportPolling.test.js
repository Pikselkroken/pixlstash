// An export is followed until the server says it ended. No count of polls
// ends it, so a large export that is still running is never reported as
// failed. Mounts the real grid the way ImageGridLibraryMoveChunks.test.js does
// and drives the two export entry points the selection pill calls.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { ref } from "vue";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useOperationStore } from "../../stores/useOperationStore";
import { useSearchStore } from "../../stores/useSearchStore";
import { useSelectionStore } from "../../stores/useSelectionStore";
import { useSortStore } from "../../stores/useSortStore";

const apiGet = vi.fn();
const apiPost = vi.fn();
// What `GET /pictures/export/status` answers, per test.
const exportStatus = vi.fn();
// What `GET /pictures/search` answers, per test.
const searchRows = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref, computed } = await import("vue");
  return {
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
      patch: vi.fn(), put: vi.fn(), delete: vi.fn(),
    },
    onSessionReset: () => () => {},
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(), checkSession: vi.fn(),
    isAuthenticated: ref(true), isReadOnly: computed(() => false),
    login: vi.fn(), logout: vi.fn(),
    sessionContext: ref({ scope: "ALL" }),
    setRequestClientId: vi.fn(),
    newOperationBatchId: vi.fn(() => `cli-${crypto.randomUUID()}`),
    operationBatchHeaders: (batchId) => ({ headers: { "X-Operation-Batch-Id": batchId } }),
    API_BASE_URL: "/api/v1",
  };
});
vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});
vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), currentRoute: ref({ query: {} }) }),
}));

import ImageGrid from "./ImageGrid.vue";

const TASK_ID = "test-task";
const ZIP_URL = `/pictures/export/download/${TASK_ID}`;
const DESTINATION = "/home/me/exports";
const TOTAL = 5000;

function running(processed) {
  return { status: "in_progress", processed, total: TOTAL, progress: processed / TOTAL };
}

const kinds = [
  {
    name: "ZIP export",
    start: (vm) => vm.exportCurrentViewToZip({}),
    completed: (processed) => ({
      status: "completed",
      processed,
      total: processed,
      progress: 1,
      download_url: ZIP_URL,
    }),
    requests: () =>
      [...apiGet.mock.calls, ...apiPost.mock.calls]
        .map(([url]) => String(url))
        .filter((url) => url.startsWith("/pictures/export?")),
    expectFinished: () => {
      expect(apiGet).toHaveBeenCalledWith(ZIP_URL, {
        responseType: "blob",
        timeout: 0,
      });
      expect(HTMLAnchorElement.prototype.click).toHaveBeenCalledTimes(1);
    },
    cancelledNotices: [],
    // An unstopped ZIP is only a file nobody downloads; a share token may
    // never cancel, so it must not warn on every Abort.
    failedCancelNotices: [],
  },
  {
    name: "folder export",
    start: (vm) => vm.exportCurrentViewToFolder({ destination: DESTINATION }),
    completed: (processed) => ({
      status: "completed",
      processed,
      total: processed,
      progress: 1,
      opened: true,
    }),
    requests: () =>
      apiPost.mock.calls
        .map(([url]) => String(url))
        .filter((url) => url.startsWith("/pictures/export/folder")),
    expectFinished: (processed) => {
      expect(posted).toEqual([
        {
          level: "success",
          key: "export-folder",
          text: `Exported ${processed} pictures to ${DESTINATION}.`,
        },
      ]);
    },
    // What was written before Abort stays on disk, so the person is told.
    cancelledNotices: [
      {
        level: "info",
        key: "export-folder",
        text: "Export stopped. The pictures written so far stay in the folder.",
      },
    ],
    failedCancelNotices: [
      {
        level: "warning",
        key: "export-folder",
        text: "Could not stop the export on the server. It may keep writing pictures into the folder.",
      },
    ],
  },
];

let wrapper;
let noticeStore;
// Every notice an export posted, including ones whose countdown has run out.
let posted;

beforeEach(() => {
  setActivePinia(createPinia());
  useSelectionStore().selectedCharacter = "ALL";
  useSortStore().selectedSort = "DATE";
  noticeStore = useNoticeStore();
  posted = [];
  noticeStore.$onAction(({ name, args: [text, options] }) => {
    if (["info", "success", "warning", "error"].includes(name)) {
      posted.push({ level: name, key: options?.key ?? null, text });
    }
  });
  exportStatus.mockReset();
  searchRows.mockReset().mockResolvedValue([]);
  apiGet.mockReset().mockImplementation(async (url, config) => {
    const path = String(url);
    if (path === "/pictures/export/status") {
      return { data: await exportStatus(config?.params?.task_id) };
    }
    if (path === "/pictures/export" || path.startsWith("/pictures/export?")) {
      return { data: { task_id: TASK_ID } };
    }
    if (path.startsWith("/pictures/search?")) {
      return { data: await searchRows() };
    }
    if (path === ZIP_URL) {
      return {
        data: new Blob(["test-zip"]),
        headers: { "content-disposition": 'attachment; filename="test-export.zip"' },
      };
    }
    return { data: path.includes("/count") ? { count: 0 } : [] };
  });
  apiPost.mockReset().mockImplementation(async (url) => ({
    data: String(url).startsWith("/pictures/export")
      ? { task_id: TASK_ID }
      : {},
  }));
  // jsdom has no object URLs and would try to navigate on an anchor click.
  URL.createObjectURL = vi.fn(() => "blob:test-export");
  URL.revokeObjectURL = vi.fn();
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
});

afterEach(() => {
  wrapper?.unmount();
  wrapper = null;
  noticeStore.clear();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

// The grid settles on real timers; only what the export does after this runs
// on fake ones.
async function mountGrid() {
  wrapper = mount(ImageGrid, {
    shallow: true,
    props: { backendUrl: "/api/v1" },
    global: {
      stubs: { "v-icon": true, "v-snackbar": true },
      config: { compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") } },
    },
  });
  await flushPromises();
  vi.useFakeTimers();
}

function card() {
  return wrapper.vm.$.setupState.exportProgress;
}

function statusCalls() {
  return exportStatus.mock.calls.length;
}

async function advanceSeconds(seconds) {
  for (let i = 0; i < seconds; i++) await vi.advanceTimersByTimeAsync(1000);
}

describe.each(kinds)("$name", (kind) => {
  // An export that names no picture is read by the server as the whole
  // library.
  it("starts nothing when a view narrowed to In text has no picture left", async () => {
    searchRows.mockResolvedValue([
      { id: 1, text_match: true },
      { id: 2, text_match: false },
    ]);
    await mountGrid();
    useSearchStore().searchQuery = "cat";
    await vi.advanceTimersByTimeAsync(1000);
    // A non-match selected before the switch stays selected.
    wrapper.vm.selectedImageIds = [2];
    wrapper.vm.$.setupState.handleTextMatchesOnly(true);
    await vi.advanceTimersByTimeAsync(1000);
    // The only match is deleted and waits out its undo window as a ghost.
    useOperationStore().ghostPictureIds = [1];
    exportStatus.mockResolvedValue(kind.completed(0));

    await kind.start(wrapper.vm);

    expect(kind.requests()).toEqual([]);
    expect(posted).toEqual([
      {
        level: "warning",
        key: "export-empty",
        text: "Nothing to export: no pictures in view.",
      },
    ]);
  });

  it("follows an export that runs past ten minutes, then finishes it", async () => {
    await mountGrid();
    const answers = 620;
    exportStatus.mockImplementation(async () =>
      statusCalls() <= answers ? running(statusCalls()) : kind.completed(answers),
    );

    const done = kind.start(wrapper.vm);
    await advanceSeconds(610);

    // Ten minutes in and still running on the server: nothing says it failed,
    // and it is still asked about once a second.
    expect(posted).toEqual([]);
    expect(card().visible).toBe(true);
    expect(card().status).toBe("in_progress");
    expect(card().processed).toBe(611);
    expect(statusCalls()).toBe(611);

    await advanceSeconds(15);
    await done;

    expect(statusCalls()).toBe(answers + 1);
    kind.expectFinished(answers);
    expect(posted.filter((n) => n.level === "error")).toEqual([]);
  });

  it("keeps following an export through a dropped connection", async () => {
    await mountGrid();
    const lost = Object.assign(new Error("Network Error"), {
      code: "ERR_NETWORK",
    });
    exportStatus
      .mockResolvedValueOnce(running(1))
      .mockRejectedValueOnce(lost)
      .mockResolvedValue(kind.completed(2));

    const done = kind.start(wrapper.vm);
    // The first poll answers at once, the second, a second later, does not.
    await advanceSeconds(1);
    expect(card().message).toBe("Reconnecting to the server…");

    await advanceSeconds(2);
    await done;
    kind.expectFinished(2);
    expect(posted.filter((n) => n.level === "error")).toEqual([]);
  });

  it("stops asking a server that does not answer once the grid has closed", async () => {
    await mountGrid();
    exportStatus.mockRejectedValue(
      Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" }),
    );

    const done = kind.start(wrapper.vm);
    await advanceSeconds(2);
    // Leaving for another view unmounts the grid, and Abort with it.
    wrapper.unmount();
    wrapper = null;
    await advanceSeconds(2);
    const calls = statusCalls();
    await advanceSeconds(5);

    expect(statusCalls()).toBe(calls);
    await done;
  });

  // Abort used to stop only the progress card. The server built the whole
  // ZIP, or wrote every picture into the folder and opened it, anyway.
  it("tells the server to stop the export on Abort", async () => {
    await mountGrid();
    exportStatus.mockImplementation(async () => running(statusCalls()));

    const done = kind.start(wrapper.vm);
    await advanceSeconds(1);
    wrapper.vm.$.setupState.abortExport();
    await advanceSeconds(2);
    await done;

    expect(apiPost).toHaveBeenCalledWith(`/pictures/export/cancel/${TASK_ID}`);
    expect(card().visible).toBe(false);
    expect(card().status).toBe("cancelled");
    const calls = statusCalls();
    await advanceSeconds(3);
    expect(statusCalls()).toBe(calls);
    expect(posted).toEqual(kind.cancelledNotices);
  });

  // An ended export hides the card a few seconds later. The next one has
  // the card by then, and Abort is on it.
  it.each(["completed", "failed"])(
    "keeps the card of an export started right after one that %s",
    async (end) => {
      await mountGrid();
      exportStatus.mockResolvedValueOnce(
        end === "completed" ? kind.completed(3) : { status: "failed" },
      );
      await kind.start(wrapper.vm);
      expect(card().status).toBe(end);

      exportStatus.mockImplementation(async () => running(statusCalls()));
      const next = kind.start(wrapper.vm);
      await advanceSeconds(5);

      expect(card().visible).toBe(true);
      expect(card().status).toBe("in_progress");
      wrapper.vm.$.setupState.abortExport();
      await advanceSeconds(1);
      await next;
    },
  );

  // A cancel sent from elsewhere by the export's starter ends it as
  // "cancelled". The loop stopped only on "completed" or "failed".
  it("stops following an export the server reports as cancelled", async () => {
    await mountGrid();
    exportStatus.mockImplementation(async () =>
      statusCalls() < 2
        ? running(statusCalls())
        : { status: "cancelled", processed: 1, total: TOTAL, progress: 0 },
    );

    const done = kind.start(wrapper.vm);
    await advanceSeconds(3);
    const calls = statusCalls();
    await advanceSeconds(3);

    expect(statusCalls()).toBe(calls);
    await done;
    expect(card().visible).toBe(false);
    expect(card().status).toBe("cancelled");
    expect(posted).toEqual(kind.cancelledNotices);
  });

  // A cancel the server never took is not reported as a stop: a folder export
  // would go on writing into the person's folder and then open it.
  it("does not report a stop the server did not take", async () => {
    await mountGrid();
    exportStatus.mockImplementation(async () => running(statusCalls()));
    apiPost.mockImplementation(async (url) => {
      if (String(url).startsWith("/pictures/export/cancel/")) {
        throw Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" });
      }
      return { data: { task_id: TASK_ID } };
    });

    const done = kind.start(wrapper.vm);
    await advanceSeconds(1);
    wrapper.vm.$.setupState.abortExport();
    await advanceSeconds(2);
    await done;

    expect(apiPost).toHaveBeenCalledWith(`/pictures/export/cancel/${TASK_ID}`);
    expect(card().status).toBe("cancelled");
    expect(posted).toEqual(kind.failedCancelNotices);
  });
});

// The server has already written every picture and opened the folder, so an
// Abort that arrives with the "completed" answer must not say it stopped.
it("reports a folder export as done when the server says Abort came too late", async () => {
  await mountGrid();
  const folder = kinds.find((k) => k.name === "folder export");
  exportStatus.mockImplementation(async () => running(statusCalls()));
  apiPost.mockImplementation(async (url) =>
    String(url).startsWith("/pictures/export/cancel/")
      ? { data: { status: "completed" } }
      : { data: { task_id: TASK_ID } },
  );

  const done = folder.start(wrapper.vm);
  await advanceSeconds(1);
  wrapper.vm.$.setupState.abortExport();
  await advanceSeconds(2);
  await done;

  expect(apiPost).toHaveBeenCalledWith(`/pictures/export/cancel/${TASK_ID}`);
  expect(posted).toEqual([
    {
      level: "info",
      key: "export-folder",
      text: `The export finished before it could be stopped. The pictures are in ${DESTINATION}.`,
    },
  ]);
});

// An Abort that arrives with the poll's "completed" answer is not sent at all.
it("reports a folder export as done when Abort comes too late", async () => {
  await mountGrid();
  const folder = kinds.find((k) => k.name === "folder export");
  exportStatus.mockImplementation(async () => {
    wrapper.vm.$.setupState.abortExport();
    return folder.completed(3);
  });

  await folder.start(wrapper.vm);

  expect(apiPost).not.toHaveBeenCalledWith(`/pictures/export/cancel/${TASK_ID}`);
  folder.expectFinished(3);
});

// The server keeps a finished ZIP until all of it was sent.
it("offers a ZIP whose download broke off again, without a new export", async () => {
  await mountGrid();
  exportStatus.mockResolvedValue(kinds[0].completed(3));
  const answer = apiGet.getMockImplementation();
  let downloads = 0;
  apiGet.mockImplementation(async (url, config) => {
    if (String(url) === ZIP_URL && ++downloads === 1) {
      throw Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" });
    }
    return answer(url, config);
  });

  await wrapper.vm.exportCurrentViewToZip({});

  expect(card().status).toBe("failed");
  const [notice] = noticeStore.notices;
  expect(notice.level).toBe("error");
  expect(notice.text).toBe("The export is ready, but its download broke off.");
  expect(notice.action.label).toBe("Download again");
  expect(HTMLAnchorElement.prototype.click).not.toHaveBeenCalled();

  noticeStore.invokeAction(notice.id);
  await flushPromises();

  kinds[0].expectFinished();
  expect(downloads).toBe(2);
  expect(kinds[0].requests()).toHaveLength(1);
  expect(noticeStore.notices.map(({ level, text }) => [level, text])).toEqual([
    ["info", "Downloading the export again."],
  ]);
});

// The card belongs to the export that is running, with its Abort.
it("downloads a ZIP again without touching a running export's card", async () => {
  await mountGrid();
  exportStatus.mockResolvedValueOnce(kinds[0].completed(3));
  const answer = apiGet.getMockImplementation();
  let downloads = 0;
  apiGet.mockImplementation(async (url, config) => {
    if (String(url) === ZIP_URL && ++downloads <= 2) {
      throw Object.assign(new Error("Network Error"), { code: "ERR_NETWORK" });
    }
    return answer(url, config);
  });
  await wrapper.vm.exportCurrentViewToZip({});
  exportStatus.mockImplementation(async () => running(7));
  const next = kinds[1].start(wrapper.vm);
  await advanceSeconds(1);
  const shown = { ...card() };
  expect(shown).toMatchObject({ visible: true, status: "in_progress" });

  // The first retry breaks off as well and is offered once more.
  for (const saved of [0, 1]) {
    noticeStore.invokeAction(noticeStore.notices.find((n) => n.action).id);
    await flushPromises();
    expect(card()).toEqual(shown);
    expect(HTMLAnchorElement.prototype.click).toHaveBeenCalledTimes(saved);
  }
  await advanceSeconds(5);
  expect(card()).toEqual(shown);

  wrapper.vm.$.setupState.abortExport();
  await advanceSeconds(1);
  await next;
});

// The server has lost the export, so there is nothing to download again.
it("offers no second download of a ZIP the server no longer has", async () => {
  await mountGrid();
  exportStatus.mockResolvedValue(kinds[0].completed(3));
  const answer = apiGet.getMockImplementation();
  apiGet.mockImplementation(async (url, config) => {
    if (String(url) === ZIP_URL) {
      throw Object.assign(new Error("Request failed with status code 404"), {
        response: { status: 404, data: { detail: "File not ready" } },
      });
    }
    return answer(url, config);
  });

  await wrapper.vm.exportCurrentViewToZip({});

  const [notice] = noticeStore.notices;
  expect(notice.text).toBe("Export failed. File not ready");
  expect(notice.action).toBeNull();
});

// The result pill's "In text" switch narrows a text search in the grid only.
// The ids go in the request body: one `id=` per picture in the URL can make
// it longer than a proxy accepts (#3496).
it("exports only the matches of a search narrowed to In text", async () => {
  searchRows.mockResolvedValue([
    { id: 1, text_match: true },
    { id: 2, text_match: false },
    { id: 3, text_match: true },
  ]);
  await mountGrid();
  const searchStore = useSearchStore();
  searchStore.searchQuery = "cat";
  await vi.advanceTimersByTimeAsync(1000);
  wrapper.vm.$.setupState.handleTextMatchesOnly(true);
  await vi.advanceTimersByTimeAsync(1000);
  // Deleting a match takes it out of the grid, not out of the cached rows.
  wrapper.vm.removeImagesById(["1"]);
  exportStatus.mockResolvedValue(kinds[0].completed(1));

  await wrapper.vm.exportCurrentViewToZip({});

  const started = apiPost.mock.calls.filter(([url]) =>
    String(url).startsWith("/pictures/export?"),
  );
  expect(started.map(([, body]) => body)).toEqual([{ picture_ids: ["3"] }]);
  const params = new URLSearchParams(started[0][0].split("?")[1]);
  expect(params.has("id")).toBe(false);
  expect(params.get("query")).toBeNull();
});

// Members picked from an expanded stack are sent by id and each is exported, in
// a selection of the whole view too. The view's own query takes a stack's cover
// alone, so it goes out only while no stack shows more than that.
describe("pictures picked from an expanded stack", () => {
  const open = [
    { id: 1, stack_id: 7, stack_count: 3 },
    { id: 2, stack_id: 7, stack_count: 3 },
    { id: 3, stack_id: 7, stack_count: 3 },
    { id: 4, stack_id: null },
  ];
  const closed = [open[0], open[3]];

  it.each([
    ["some members", open, [2, 3], { covers: 2, all: 3 }, ["2", "3"]],
    ["the whole view", open, [1, 2, 3, 4], { covers: 4, all: 4 }, ["1", "2", "3", "4"]],
    ["a whole view with the stack closed", closed, [1, 4], { covers: 2, all: 4 }, null],
    // The rows still to come are in the view's query and not in the selection.
    ["a whole view still loading", [...open, { id: null }], [1, 2, 3, 4], { covers: 2, all: 4 }, null],
  ])("exports what the panel counts: %s", async (_name, rows, picked, count, ids) => {
    await mountGrid();
    wrapper.vm.allGridImages = rows;
    wrapper.vm.selectedImageIds = picked;
    exportStatus.mockResolvedValue(kinds[0].completed(1));

    expect(wrapper.vm.getExportCount().selectedCount).toEqual(count);
    await wrapper.vm.exportCurrentViewToZip({});

    const isExport = ([url]) => /^\/pictures\/export(\?|$)/.test(String(url));
    expect(apiPost.mock.calls.filter(isExport).map(([, body]) => body)).toEqual(
      ids ? [{ picture_ids: ids }] : [],
    );
    expect(apiGet.mock.calls.filter(isExport)).toHaveLength(ids ? 0 : 1);
  });
});

it("exports a selection to a folder naming its ids in the body", async () => {
  await mountGrid();
  wrapper.vm.selectedImageIds = [2];
  exportStatus.mockResolvedValue(kinds[1].completed(1));

  await wrapper.vm.exportCurrentViewToFolder({ destination: DESTINATION });

  const started = apiPost.mock.calls.filter(([url]) =>
    String(url).startsWith("/pictures/export/folder"),
  );
  expect(started.map(([url, body]) => [url.split("?")[0], body])).toEqual([
    ["/pictures/export/folder/selection", { picture_ids: ["2"] }],
  ]);
  const params = new URLSearchParams(started[0][0].split("?")[1]);
  expect(params.get("destination")).toBe(DESTINATION);
  expect(params.has("id")).toBe(false);
});
