// A batch whose last byte has gone out is the server's to finish. Unpacking a
// 12 GB zip takes minutes with no upload progress, and re-sending it staged
// every file in it once per attempt.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("../../api/pictureImport", () => ({
  openStagingSession: vi.fn(),
  stageFiles: vi.fn(),
  commitStaging: vi.fn(),
  cancelStaging: vi.fn(),
  fetchStagingStatus: vi.fn(),
}));

import ImageImporter from "./ImageImporter.vue";
import * as api from "../../api/pictureImport";
import { useImportArrivalsStore } from "../../stores/useImportArrivalsStore";
import { useTasksStore } from "../../stores/useTasksStore";
import { extractSupportedImportFilesFromDataTransfer } from "../../utils/media";

let wrapper = null;

beforeEach(() => {
  vi.useFakeTimers();
  setActivePinia(createPinia());
  URL.createObjectURL = vi.fn(() => null);
  URL.revokeObjectURL = vi.fn();
  vi.spyOn(console, "info").mockImplementation(() => {});
  vi.spyOn(console, "warn").mockImplementation(() => {});
  api.openStagingSession.mockResolvedValue({ stagingId: "s1" });
  // Never reached: the tests stop at the staging request.
  api.commitStaging.mockReturnValue(new Promise(() => {}));
  api.cancelStaging.mockResolvedValue({});
});

afterEach(() => {
  wrapper?.unmount();
  wrapper = null;
  vi.clearAllMocks();
  vi.useRealTimers();
});

/** A request that never answers, rejecting as axios does when aborted. */
function hanging(signal) {
  return new Promise((_, reject) => {
    signal.addEventListener("abort", () => {
      const err = new Error("canceled");
      err.code = "ERR_CANCELED";
      reject(err);
    });
  });
}

/** A staging request that reports progress up to `sent` bytes, then hangs. */
function hangAfter(sent, total = 100) {
  api.stageFiles.mockImplementation(({ onUploadProgress, signal }) => {
    onUploadProgress({ loaded: sent, total });
    return hanging(signal);
  });
}

/** A refusal the server answered, as axios rejects with it. */
function answered(status, data) {
  const err = new Error(`Request failed with status code ${status}`);
  err.response = { status, data };
  return err;
}

/** Every batch goes out whole and the server keeps it. */
function stagedWhole() {
  api.stageFiles.mockImplementation(({ onUploadProgress }) => {
    onUploadProgress({ loaded: 100, total: 100 });
    return Promise.resolve({ staged: 1, received: [], skipped: [] });
  });
}

/** A request that got no answer: the connection dropped. */
function unanswered() {
  const err = new Error("Network Error");
  err.code = "ERR_NETWORK";
  return err;
}

/**
 * A dropped file the browser can no longer read, as Chromium refuses one that
 * another program holds open. A zero-size one is a Windows path past 260
 * characters: Chromium reports it as empty, so only a whole read reaches the
 * disk and fails, and a slice of it reads as nothing.
 */
function unreadable(name, size = 1) {
  const file = new File([new Uint8Array(size)], name);
  const refuse = () =>
    Promise.reject(
      new DOMException(
        "The requested file could not be read",
        size ? "NotReadableError" : "NotFoundError",
      ),
    );
  file.arrayBuffer = refuse;
  file.slice = () =>
    size
      ? { arrayBuffer: refuse }
      : { arrayBuffer: () => Promise.resolve(new ArrayBuffer(0)) };
  return file;
}

/**
 * A dropped file whose read never answers, as on a network drive that went
 * away. A browser read cannot be aborted.
 */
function stalled(name) {
  const file = new File(["x"], name);
  const hang = () => new Promise(() => {});
  file.arrayBuffer = hang;
  file.slice = () => ({ arrayBuffer: hang });
  return file;
}

function status(stage, extra = {}) {
  return {
    stage,
    total: 1,
    processed: 0,
    outcomes: [],
    raw: { stage },
    ...extra,
  };
}

/**
 * A 200 with no stage, such as a proxy's portal page, as fetchStagingStatus
 * reads it: "staging", with the page as `raw`.
 */
function noStage() {
  return status("staging", { raw: "<html>Sign in</html>" });
}

/**
 * Each status poll gets the next answer, and the last one from then on. An
 * Error is thrown; a function is called for the answer.
 */
function pollAnswers(...answers) {
  api.fetchStagingStatus.mockImplementation(async () => {
    const next = answers.length > 1 ? answers.shift() : answers[0];
    if (next instanceof Error) throw next;
    return typeof next === "function" ? next() : next;
  });
}

function importRow() {
  return Object.values(useTasksStore().importRuns)[0];
}

async function startImport() {
  wrapper = mount(ImageImporter);
  const file = new File([new Uint8Array(100)], "big.zip");
  wrapper.vm.startImport([file]);
  await vi.advanceTimersByTimeAsync(0);
}

/**
 * A drop of folders as the browser's entries API hands it over, for example
 * `{ "/a": ["x.png"] }`: each folder lists its files once, then nothing more.
 */
function folderDrop(tree) {
  const folders = Object.entries(tree).map(([folder, names]) => {
    const children = names.map((name) => {
      const file = new File(["x"], name, { lastModified: 1700000000000 });
      return {
        isFile: true,
        isDirectory: false,
        name,
        fullPath: `${folder}/${name}`,
        file: (ok) => ok(file),
      };
    });
    return {
      isFile: false,
      isDirectory: true,
      name: folder.slice(1),
      fullPath: folder,
      createReader: () => {
        let listed = false;
        return {
          readEntries: (ok) => {
            const batch = listed ? [] : children;
            listed = true;
            ok(batch);
          },
        };
      },
    };
  });
  return {
    types: ["Files"],
    files: [],
    items: folders.map((entry) => ({
      kind: "file",
      webkitGetAsEntry: () => entry,
    })),
  };
}

describe("ImageImporter staging", () => {
  it("waits for the server once the body is sent, with no re-send", async () => {
    hangAfter(100);
    await startImport();

    // Far past the 15 s stall window and every retry's sleep.
    await vi.advanceTimersByTimeAsync(50_000);
    expect(api.stageFiles).toHaveBeenCalledTimes(1);
    expect(api.stageFiles.mock.calls[0][0].signal.aborted).toBe(false);
  });

  it("does not re-send a batch the server failed after receiving", async () => {
    api.stageFiles.mockImplementation(({ onUploadProgress }) => {
      onUploadProgress({ loaded: 100, total: 100 });
      return Promise.reject(new Error("Network Error"));
    });
    await startImport();

    await vi.advanceTimersByTimeAsync(10_000);
    expect(api.stageFiles).toHaveBeenCalledTimes(1);
    expect(wrapper.emitted("import-error")?.[0]?.[0].message).toBe(
      "Network Error",
    );
    expect(api.cancelStaging).toHaveBeenCalledWith(
      expect.objectContaining({ stagingId: "s1" }),
    );
  });

  it("ends on a refused batch with the server's reason", async () => {
    api.stageFiles.mockImplementation(({ onUploadProgress }) => {
      onUploadProgress({ loaded: 100, total: 100 });
      return Promise.reject(
        answered(413, {
          detail: "Zip 'big.zip' contains too many files (max 50,000).",
        }),
      );
    });
    await startImport();

    await vi.advanceTimersByTimeAsync(10_000);
    expect(wrapper.emitted("import-error")?.[0]?.[0].message).toBe(
      "Zip 'big.zip' contains too many files (max 50,000).",
    );
  });

  it("does not send a refused batch again, even before its last byte", async () => {
    // A proxy in front refuses the body before it has all been sent.
    api.stageFiles.mockRejectedValue(
      answered(413, "<html>413 Request Entity Too Large</html>"),
    );
    await startImport();

    await vi.advanceTimersByTimeAsync(10_000);
    expect(api.stageFiles).toHaveBeenCalledTimes(1);
    expect(wrapper.emitted("import-error")?.[0]?.[0].message).toContain(
      "too large",
    );
  });

  it("sends at most 90 MB at once and a larger file alone, all in one import", async () => {
    stagedWhole();
    const sized = (name, megabytes) => {
      const file = new File(["x"], name);
      Object.defineProperty(file, "size", { value: megabytes * 1_000_000 });
      return file;
    };
    wrapper = mount(ImageImporter);
    wrapper.vm.startImport([
      sized("a.png", 40),
      sized("b.png", 50),
      sized("c.png", 1),
      sized("d.mp4", 300),
      sized("e.png", 2),
    ]);
    await vi.advanceTimersByTimeAsync(1_000);

    const sent = api.stageFiles.mock.calls.map(([request]) => request);
    expect(sent.map(({ files }) => files.map((file) => file.name))).toEqual([
      ["a.png", "b.png"],
      ["c.png"],
      ["d.mp4"],
      ["e.png"],
    ]);
    expect(sent.map(({ keys }) => keys.length)).toEqual([2, 1, 1, 1]);
    expect(new Set(sent.flatMap(({ keys }) => keys)).size).toBe(5);
    expect(api.openStagingSession).toHaveBeenCalledTimes(1);
    expect(api.commitStaging).toHaveBeenCalledTimes(1);
  });

  it.each([408, 429])(
    "sends a batch again after a %i, which asks for a later try",
    async (code) => {
      stagedWhole();
      api.stageFiles.mockRejectedValueOnce(
        answered(code, { detail: "Later." }),
      );
      await startImport();

      await vi.advanceTimersByTimeAsync(10_000);
      expect(api.stageFiles).toHaveBeenCalledTimes(2);
      expect(wrapper.emitted("import-error")).toBeUndefined();
    },
  );

  it("restarts the deadline for the server once the body is sent", async () => {
    // A slow upload: the last byte goes out at 55 s of a 60 s deadline.
    api.stageFiles.mockImplementation(({ onUploadProgress, signal }) => {
      for (let t = 0; t <= 50; t += 10) {
        setTimeout(() => onUploadProgress({ loaded: t, total: 100 }), t * 1000);
      }
      setTimeout(() => onUploadProgress({ loaded: 100, total: 100 }), 55_000);
      return hanging(signal);
    });
    await startImport();

    await vi.advanceTimersByTimeAsync(100_000);
    expect(api.stageFiles).toHaveBeenCalledTimes(1);
    expect(api.stageFiles.mock.calls[0][0].signal.aborted).toBe(false);
  });

  it("knows the body is sent when the browser reports no total", async () => {
    hangAfter(100, null);
    await startImport();

    await vi.advanceTimersByTimeAsync(50_000);
    expect(api.stageFiles).toHaveBeenCalledTimes(1);
    expect(api.stageFiles.mock.calls[0][0].signal.aborted).toBe(false);
  });

  it("counts its pictures and archives toward the file cap, not their captions", async () => {
    api.stageFiles.mockImplementation(({ signal }) => hanging(signal));
    wrapper = mount(ImageImporter);
    wrapper.vm.startImport([
      new File(["a"], "a.png"),
      new File(["b"], "b.png"),
      new File(["x"], "album.zip"),
      new File(["a beach"], "a.txt"),
      new File(["a dog"], "b.txt"),
    ]);
    await vi.advanceTimersByTimeAsync(0);

    expect(api.openStagingSession).toHaveBeenCalledWith(
      expect.objectContaining({ totalFiles: 3 }),
    );
  });

  it.each([
    ["held open by another program", 1],
    ["at a Windows path past 260 characters", 0],
  ])(
    "sends the rest of a batch without a file %s, and names it",
    async (_why, size) => {
      stagedWhole();
      wrapper = mount(ImageImporter);
      wrapper.vm.startImport([
        new File(["a"], "a.png"),
        unreadable("locked.png", size),
        new File(["b"], "b.png"),
      ]);
      await vi.advanceTimersByTimeAsync(0);

      expect(api.stageFiles).toHaveBeenCalledTimes(1);
      const sent = api.stageFiles.mock.calls[0][0];
      expect(sent.files.map((f) => f.name)).toEqual(["a.png", "b.png"]);
      const run = useImportArrivalsStore().runs[0];
      const byKey = Object.fromEntries(run.tiles.map((t) => [t.key, t.name]));
      expect(sent.keys.map((key) => byKey[key])).toEqual(["a.png", "b.png"]);
      expect(run.tiles.find((t) => t.name === "locked.png").state).toBe(
        "failed",
      );
      expect(run.counts.failed).toBe(1);
      expect(wrapper.emitted("import-error")).toBeUndefined();
    },
  );

  it("names a caption it could not read, so its picture's missing tags show", async () => {
    stagedWhole();
    wrapper = mount(ImageImporter);
    wrapper.vm.startImport([new File(["a"], "a.png"), unreadable("a.txt")]);
    await vi.advanceTimersByTimeAsync(0);

    const sent = api.stageFiles.mock.calls[0][0];
    expect(sent.files.map((f) => f.name)).toEqual(["a.png"]);
    const run = useImportArrivalsStore().runs[0];
    expect(run.tiles.find((t) => t.name === "a.txt")?.state).toBe("failed");
    expect(run.counts.failed).toBe(1);
  });

  it("sends nothing for a batch of files it could not read", async () => {
    stagedWhole();
    wrapper = mount(ImageImporter);
    wrapper.vm.startImport([unreadable("locked.png")]);
    await vi.advanceTimersByTimeAsync(0);

    expect(api.stageFiles).not.toHaveBeenCalled();
    expect(api.commitStaging).toHaveBeenCalledTimes(1);
  });

  it("ends as cancelled when Cancel came while a file's read hung", async () => {
    stagedWhole();
    wrapper = mount(ImageImporter);
    wrapper.vm.startImport([new File(["a"], "a.png"), stalled("away.png")]);
    await vi.advanceTimersByTimeAsync(0);

    const tasks = useTasksStore();
    tasks.abortImportRun(Object.keys(tasks.importRuns)[0]);
    await vi.advanceTimersByTimeAsync(0);

    expect(api.stageFiles).not.toHaveBeenCalled();
    expect(api.cancelStaging).toHaveBeenCalledWith(
      expect.objectContaining({ stagingId: "s1" }),
    );
    expect(wrapper.emitted("import-cancelled")).toHaveLength(1);
  });

  it("sends the rest of a batch without a file whose read never answers, and names it", async () => {
    stagedWhole();
    wrapper = mount(ImageImporter);
    wrapper.vm.startImport([new File(["a"], "a.png"), stalled("away.png")]);
    await vi.advanceTimersByTimeAsync(59_000);
    expect(api.stageFiles).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(1_000);

    expect(api.stageFiles).toHaveBeenCalledTimes(1);
    const sent = api.stageFiles.mock.calls[0][0];
    expect(sent.files.map((f) => f.name)).toEqual(["a.png"]);
    const run = useImportArrivalsStore().runs[0];
    expect(run.tiles.find((t) => t.name === "away.png").state).toBe("failed");
    expect(run.counts.failed).toBe(1);
  });

  it("waits out a server import that runs past ten minutes", async () => {
    api.stageFiles.mockImplementation(({ onUploadProgress }) => {
      onUploadProgress({ loaded: 100, total: 100 });
      return Promise.resolve({ staged: 1, received: [], skipped: [] });
    });
    api.commitStaging.mockResolvedValue({ taskId: "t1", stagedCount: 1 });
    let polls = 0;
    api.fetchStagingStatus.mockImplementation(async () => ({
      stage: ++polls > 900 ? "completed" : "importing",
      total: 1,
      processed: 0,
      importedCount: 1,
      outcomes: [],
    }));
    await startImport();

    await vi.advanceTimersByTimeAsync(950_000);
    expect(wrapper.emitted("import-error")).toBeUndefined();
    expect(wrapper.emitted("import-finished")?.[0]?.[0].importedCount).toBe(1);
  });

  it.each([
    ["no answer", unanswered],
    ["a gateway timeout", () => answered(504, "<html>504</html>")],
  ])(
    "follows an import whose commit got %s instead of cancelling it",
    async (_, lost) => {
      stagedWhole();
      api.commitStaging.mockRejectedValue(lost());
      pollAnswers(
        status("importing"),
        status("completed", { importedCount: 1 }),
      );
      await startImport();

      await vi.advanceTimersByTimeAsync(5_000);
      expect(api.cancelStaging).not.toHaveBeenCalled();
      expect(wrapper.emitted("import-error")).toBeUndefined();
      expect(wrapper.emitted("import-finished")?.[0]?.[0].importedCount).toBe(
        1,
      );
    },
  );

  it("discards the session when a commit with no answer never started", async () => {
    stagedWhole();
    api.commitStaging.mockRejectedValue(unanswered());
    pollAnswers(status("staging"));
    await startImport();

    await vi.advanceTimersByTimeAsync(5_000);
    expect(api.cancelStaging).toHaveBeenCalledWith(
      expect.objectContaining({ stagingId: "s1" }),
    );
    expect(wrapper.emitted("import-error")?.[0]?.[0].message).toBe(
      "Network Error",
    );
  });

  it("ends with the server's reason when a commit with no answer was refused", async () => {
    stagedWhole();
    api.commitStaging.mockRejectedValue(answered(504, "<html>504</html>"));
    pollAnswers(
      status("committing"),
      status("staging", {
        error: "Not enough disk space to finish the import.",
      }),
    );
    await startImport();

    await vi.advanceTimersByTimeAsync(5_000);
    expect(wrapper.emitted("import-error")?.[0]?.[0].message).toBe(
      "Not enough disk space to finish the import.",
    );
  });

  it("ends as cancelled when Cancel came during a commit with no answer that never started", async () => {
    stagedWhole();
    let loseCommit;
    api.commitStaging.mockImplementation(
      () =>
        new Promise((_, reject) => {
          loseCommit = () => reject(unanswered());
        }),
    );
    pollAnswers(status("staging"));
    await startImport();

    const tasks = useTasksStore();
    tasks.abortImportRun(Object.keys(tasks.importRuns)[0]);
    loseCommit();
    await vi.advanceTimersByTimeAsync(5_000);

    expect(api.cancelStaging).toHaveBeenCalledWith(
      expect.objectContaining({ stagingId: "s1" }),
    );
    expect(wrapper.emitted("import-error")).toBeUndefined();
    expect(wrapper.emitted("import-cancelled")).toHaveLength(1);
  });

  it("ends as cancelled when Cancel discarded the session of a lost commit that never started", async () => {
    stagedWhole();
    api.commitStaging.mockRejectedValue(unanswered());
    // The stop discards the session, and the server then no longer knows it.
    pollAnswers(
      unanswered(),
      answered(404, { detail: "Staging session not found" }),
    );
    await startImport();
    await vi.advanceTimersByTimeAsync(500);

    const tasks = useTasksStore();
    tasks.abortImportRun(Object.keys(tasks.importRuns)[0]);
    await vi.advanceTimersByTimeAsync(3_000);

    expect(api.cancelStaging).toHaveBeenCalledTimes(1);
    expect(wrapper.emitted("import-error")).toBeUndefined();
    expect(wrapper.emitted("import-cancelled")).toHaveLength(1);
  });

  it("does not discard an answered commit's session on a reply with no stage", async () => {
    stagedWhole();
    api.commitStaging.mockResolvedValue({ taskId: "t1", stagedCount: 1 });
    pollAnswers(
      status("importing"),
      noStage(),
      status("completed", { importedCount: 1 }),
    );
    await startImport();

    await vi.advanceTimersByTimeAsync(5_000);
    expect(api.cancelStaging).not.toHaveBeenCalled();
    expect(wrapper.emitted("import-error")).toBeUndefined();
    expect(wrapper.emitted("import-finished")?.[0]?.[0].importedCount).toBe(1);
  });

  it.each([
    ["after", [status("importing"), noStage()]],
    ["before", [noStage(), status("importing")]],
  ])(
    "does not discard a lost commit's session on a reply with no stage %s one that reads importing",
    async (_, polls) => {
      stagedWhole();
      api.commitStaging.mockRejectedValue(answered(504, "<html>504</html>"));
      pollAnswers(...polls, status("completed", { importedCount: 1 }));
      await startImport();

      await vi.advanceTimersByTimeAsync(5_000);
      expect(api.cancelStaging).not.toHaveBeenCalled();
      expect(wrapper.emitted("import-finished")?.[0]?.[0].importedCount).toBe(
        1,
      );
    },
  );

  it("keeps following an import through a dropped connection", async () => {
    stagedWhole();
    api.commitStaging.mockResolvedValue({ taskId: "t1", stagedCount: 1 });
    pollAnswers(
      status("importing"),
      unanswered(),
      status("completed", { importedCount: 1 }),
    );
    await startImport();

    // The first poll answers at once, the second, a second later, does not.
    await vi.advanceTimersByTimeAsync(1_500);
    expect(importRow().message).toBe("Reconnecting to the server…");

    await vi.advanceTimersByTimeAsync(5_000);
    expect(wrapper.emitted("import-error")).toBeUndefined();
    expect(wrapper.emitted("import-finished")?.[0]?.[0].importedCount).toBe(1);
  });

  it("ends the import when the server answers the status poll with an error", async () => {
    stagedWhole();
    api.commitStaging.mockResolvedValue({ taskId: "t1", stagedCount: 1 });
    pollAnswers(answered(500, "Internal Server Error"));
    await startImport();

    await vi.advanceTimersByTimeAsync(5_000);
    expect(api.fetchStagingStatus).toHaveBeenCalledTimes(1);
    expect(wrapper.emitted("import-error")?.[0]?.[0].message).toBe(
      "Request failed with status code 500",
    );
  });

  it("sends a stop the server missed once it answers again", async () => {
    stagedWhole();
    api.commitStaging.mockResolvedValue({ taskId: "t1", stagedCount: 1 });
    // The first stop is sent while the connection is down.
    let stops = 0;
    api.cancelStaging.mockImplementation(async () => {
      if (++stops === 1) throw unanswered();
      return {};
    });
    const stopped = () => stops > 1;
    pollAnswers(status("importing"), unanswered(), () =>
      status(stopped() ? "completed" : "importing", {
        importedCount: 1,
        cancelledCount: stopped() ? 1 : null,
      }),
    );
    await startImport();
    await vi.advanceTimersByTimeAsync(1_500);

    // Cancel while the server cannot be reached: the stop is lost.
    const tasks = useTasksStore();
    tasks.abortImportRun(Object.keys(tasks.importRuns)[0]);
    await vi.advanceTimersByTimeAsync(3_000);

    expect(api.cancelStaging).toHaveBeenCalledTimes(2);
    expect(wrapper.emitted("import-finished")?.[0]?.[0].importedCount).toBe(1);
    expect(importRow().message).toMatch(/^Stopped\. /);
  });

  it("sends a stop refused while a lost commit was still checking once it hands off", async () => {
    stagedWhole();
    api.commitStaging.mockRejectedValue(unanswered());
    let stops = 0;
    api.cancelStaging.mockImplementation(async () => {
      if (++stops === 1) throw answered(409, { detail: "stage=committing" });
      return {};
    });
    const stopped = () => stops > 1;
    pollAnswers(status("committing"), () =>
      status(stopped() ? "completed" : "importing", {
        importedCount: 1,
        cancelledCount: stopped() ? 1 : null,
      }),
    );
    await startImport();
    await vi.advanceTimersByTimeAsync(500);

    const tasks = useTasksStore();
    tasks.abortImportRun(Object.keys(tasks.importRuns)[0]);
    await vi.advanceTimersByTimeAsync(3_000);

    expect(api.cancelStaging).toHaveBeenCalledTimes(2);
    expect(importRow().message).toMatch(/^Stopped\. /);
  });

  it("does not let a late lost stop from one import stop the next", async () => {
    stagedWhole();
    api.commitStaging.mockResolvedValue({ taskId: "t1", stagedCount: 1 });
    // The first import's stop gets no answer until the next import is running.
    let loseFirstStop;
    api.cancelStaging.mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          loseFirstStop = () => reject(unanswered());
        }),
    );
    pollAnswers(
      status("importing"),
      status("completed", { importedCount: 1 }),
      status("importing"),
    );
    await startImport();
    const tasks = useTasksStore();
    tasks.abortImportRun(Object.keys(tasks.importRuns)[0]);
    await vi.advanceTimersByTimeAsync(1_500);
    expect(wrapper.emitted("import-finished")).toHaveLength(1);

    api.openStagingSession.mockResolvedValue({ stagingId: "s2" });
    wrapper.vm.startImport([new File([new Uint8Array(100)], "next.zip")]);
    await vi.advanceTimersByTimeAsync(0);
    loseFirstStop();
    await vi.advanceTimersByTimeAsync(3_000);

    expect(api.cancelStaging).not.toHaveBeenCalledWith(
      expect.objectContaining({ stagingId: "s2" }),
    );
  });

  it("ends a cancelled import whose server never answers again", async () => {
    stagedWhole();
    api.commitStaging.mockResolvedValue({ taskId: "t1", stagedCount: 1 });
    api.cancelStaging.mockRejectedValue(unanswered());
    pollAnswers(unanswered());
    await startImport();
    await vi.advanceTimersByTimeAsync(1_500);

    const tasks = useTasksStore();
    tasks.abortImportRun(Object.keys(tasks.importRuns)[0]);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(wrapper.emitted("import-error")).toHaveLength(1);

    // The importer takes the next drop.
    wrapper.vm.startImport([new File([new Uint8Array(100)], "next.zip")]);
    await vi.advanceTimersByTimeAsync(0);
    expect(api.openStagingSession).toHaveBeenCalledTimes(2);
  });

  it("keeps the Tasks row's Cancel once the grid has closed", async () => {
    stagedWhole();
    api.commitStaging.mockResolvedValue({ taskId: "t1", stagedCount: 1 });
    api.cancelStaging.mockRejectedValue(unanswered());
    pollAnswers(unanswered());
    await startImport();
    await vi.advanceTimersByTimeAsync(1_500);

    // Leaving for another view unmounts the grid and its importer.
    wrapper.unmount();
    wrapper = null;
    const tasks = useTasksStore();
    tasks.abortImportRun(Object.keys(tasks.importRuns)[0]);
    await vi.advanceTimersByTimeAsync(5_000);

    expect(api.cancelStaging).toHaveBeenCalled();
    expect(importRow().status).toBe("failed");
  });

  it("asks before the tab closes until the upload ends, the grid open or not", async () => {
    // How many uploads ask to stay. Earlier tests leave uploads hanging, so
    // only the difference this one makes counts.
    const asking = () => {
      const leave = new Event("beforeunload", { cancelable: true });
      const stay = vi.spyOn(leave, "preventDefault");
      window.dispatchEvent(leave);
      return stay.mock.calls.length;
    };
    const before = asking();
    hangAfter(40);
    await startImport();
    wrapper.unmount();
    wrapper = null;
    expect(asking()).toBe(before + 1);

    const tasks = useTasksStore();
    tasks.abortImportRun(Object.keys(tasks.importRuns)[0]);
    await vi.advanceTimersByTimeAsync(5_000);
    expect(asking()).toBe(before);
  });

  it("does not count a batch waiting for a connection as stalled", async () => {
    // Queued 20 s for one of the browser's connections to the host, sending
    // nothing, then sent whole.
    api.stageFiles.mockImplementation(({ onUploadProgress, signal }) => {
      setTimeout(() => onUploadProgress({ loaded: 100, total: 100 }), 20_000);
      return hanging(signal);
    });
    await startImport();

    await vi.advanceTimersByTimeAsync(25_000);
    expect(api.stageFiles).toHaveBeenCalledTimes(1);
    expect(api.stageFiles.mock.calls[0][0].signal.aborted).toBe(false);
  });

  it("does not cut off a batch still moving at 0.5 MB/s", async () => {
    const total = 1000 * 1024 * 1024;
    // Half a MB a second, so the last byte is out after 2,000 s.
    api.stageFiles.mockImplementation(({ onUploadProgress, signal }) => {
      let loaded = 0;
      const timer = setInterval(() => {
        loaded = Math.min(total, loaded + 0.5 * 1024 * 1024);
        onUploadProgress({ loaded, total });
        if (loaded >= total) clearInterval(timer);
      }, 1000);
      signal.addEventListener("abort", () => clearInterval(timer));
      return hanging(signal);
    });
    wrapper = mount(ImageImporter);
    const file = new File([new Uint8Array(1)], "big.zip");
    Object.defineProperty(file, "size", { value: total });
    wrapper.vm.startImport([file]);

    await vi.advanceTimersByTimeAsync(2_010_000);
    expect(api.stageFiles).toHaveBeenCalledTimes(1);
    expect(api.stageFiles.mock.calls[0][0].signal.aborted).toBe(false);
  });

  it("gives up on an attempt that has sent nothing after a minute", async () => {
    api.stageFiles.mockImplementation(({ signal }) => hanging(signal));
    wrapper = mount(ImageImporter);
    const file = new File([new Uint8Array(1)], "big.zip");
    // 3 GB, for which the batch's size-scaled deadline is five minutes.
    Object.defineProperty(file, "size", { value: 3000 * 1024 * 1024 });
    wrapper.vm.startImport([file]);

    await vi.advanceTimersByTimeAsync(61_000);
    expect(api.stageFiles.mock.calls[0][0].signal.aborted).toBe(true);
  });

  it("still retries an upload that stalls before its last byte", async () => {
    hangAfter(50);
    await startImport();

    await vi.advanceTimersByTimeAsync(20_000);
    expect(api.stageFiles.mock.calls[0][0].signal.aborted).toBe(true);
    expect(api.stageFiles).toHaveBeenCalledTimes(2);
  });

  it("sends where each file sat in the drop, the same again on a resend", async () => {
    // Stalls before its last byte, so the batch goes a second time.
    hangAfter(50);
    const onUnreadable = vi.fn();
    const dropped = await extractSupportedImportFilesFromDataTransfer(
      folderDrop({ "/a": ["x.png", "x.txt"], "/b": ["x.png"] }),
      { onUnreadable },
    );
    // Every folder listed cleanly: the paths below come from a whole walk.
    expect(onUnreadable).not.toHaveBeenCalled();
    wrapper = mount(ImageImporter);
    wrapper.vm.startImport([...dropped, new File(["p"], "p.png")]);

    await vi.advanceTimersByTimeAsync(20_000);
    const sent = api.stageFiles.mock.calls.map(([args]) => args.relpaths);
    // A picked file has no place in a drop, so it goes as a loose file.
    const paths = ["/a/x.png", "/a/x.txt", "/b/x.png", ""];
    expect(sent).toEqual([paths, paths]);
  });

  it("cancel while checking keeps what arrived and drops the rest", async () => {
    let keys = [];
    api.stageFiles.mockImplementation(async (args) => {
      keys = args.keys;
      args.onUploadProgress({ loaded: 200, total: 200 });
      return { staged: 2, received: [], skipped: [] };
    });
    api.commitStaging.mockResolvedValue({ taskId: "t1", stagedCount: 2 });
    let stopped = false;
    api.cancelStaging.mockImplementation(async () => {
      stopped = true;
      return {};
    });
    api.fetchStagingStatus.mockImplementation(async ({ outcomesFrom }) => ({
      stage: stopped ? "completed" : "importing",
      total: 2,
      processed: 1,
      importedCount: 1,
      cancelledCount: stopped ? 1 : null,
      outcomes:
        outcomesFrom === 0 ? [{ key: keys[0], outcome: "new" }] : [],
    }));
    wrapper = mount(ImageImporter);
    wrapper.vm.startImport([
      new File([new Uint8Array(100)], "a.png"),
      new File([new Uint8Array(100)], "b.png"),
    ]);
    await vi.advanceTimersByTimeAsync(1500);

    const arrivals = useImportArrivalsStore();
    const tasks = useTasksStore();
    const run = arrivals.runs[0];
    expect(run.stage).toBe("checking");
    expect(tasks.importRuns[run.id].abortable).toBe(true);

    tasks.abortImportRun(run.id);
    expect(run.stopping).toBe(true);
    expect(api.cancelStaging).toHaveBeenCalledWith(
      expect.objectContaining({ stagingId: "s1" }),
    );
    await vi.advanceTimersByTimeAsync(2000);

    expect(run.stage).toBe("landed");
    expect(run.tiles.map((t) => [t.name, t.state])).toEqual([
      ["a.png", "landed"],
    ]);
    expect(run.counts.cancelled).toBe(1);
    expect(wrapper.emitted("import-cancelled")).toBeUndefined();
    expect(wrapper.emitted("import-finished")?.[0]?.[0].importedCount).toBe(1);
  });
});
