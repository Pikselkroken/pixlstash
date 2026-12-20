// The ComfyUI runs in the tasks store (#1862): they are whatever the backend's
// poll last reported, so a run's row is there for a tab that did not start it
// and survives every view switch, and its abort asks the backend.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { flushPromises } from "@vue/test-utils";

import { useTasksStore } from "./useTasksStore";
import { getWorkerProgress } from "../api/workers";
import { stopRun } from "../api/workflows";
import { cancelModelDownload } from "../api/modelDownloads";
import { cancelLease, freeComfyui, runLeaseAnyway } from "../api/resources";
import { useNoticeStore, ACTION_TIMEOUT_MS } from "./useNoticeStore";
import { notifySessionReset } from "../utils/apiClient";

vi.mock("../api/workers", () => ({ getWorkerProgress: vi.fn() }));
vi.mock("../api/workflows", () => ({
  stopRun: vi.fn(async () => ({ stopped: 1 })),
}));
vi.mock("../api/modelDownloads", () => ({
  cancelModelDownload: vi.fn(async () => ({ cancelled: true })),
}));
vi.mock("../api/resources", () => ({
  runLeaseAnyway: vi.fn(async () => ({ status: "success" })),
  cancelLease: vi.fn(async () => ({ status: "success" })),
  freeComfyui: vi.fn(async () => ({ status: "success", freed_mb: 100 })),
}));

const RUN = {
  prompt_id: "p-1",
  label: "Night market",
  workflow_id: "auto:a",
  status: "running",
  percent: 25,
};

function answer(runs) {
  return { status: "success", workers: {}, process: {}, ...(runs ? { runs } : {}) };
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

describe("a credential change", () => {
  it("drops the owner's runs, readings and snapshot warning", async () => {
    const store = useTasksStore();
    getWorkerProgress.mockResolvedValue({
      ...answer([RUN]),
      resources: { devices: [], leases: [] },
      automatic_snapshot_failure: { at: "2026-12-10T03:00:00+00:00", reason: "Disk full" },
    });
    store.startPolling();
    await flushPromises();
    try {
      expect(store.comfyuiRuns).toEqual([RUN]);
      expect(useNoticeStore().notices).toHaveLength(1);
      notifySessionReset("test");
      expect(store.comfyuiRuns).toEqual([]);
      expect(store.resources).toBeNull();
      expect(useNoticeStore().notices).toEqual([]);
    } finally {
      store.stopPolling();
    }
  });

  it("drops a poll that was already on the wire", async () => {
    const store = useTasksStore();
    let answerPoll;
    getWorkerProgress.mockImplementation(
      () => new Promise((resolve) => (answerPoll = resolve)),
    );
    store.startPolling();
    try {
      notifySessionReset("test");
      answerPoll(answer([RUN]));
      await flushPromises();
      expect(store.comfyuiRuns).toEqual([]);
    } finally {
      store.stopPolling();
    }
  });
});

describe("the runs in flight", () => {
  it("are read from the poll, and gone when the poll stops listing them", async () => {
    const store = useTasksStore();
    getWorkerProgress.mockResolvedValue(answer([RUN]));
    store.startPolling();
    await flushPromises();
    try {
      expect(store.comfyuiRuns).toEqual([RUN]);
      expect(store.activeEntries).toEqual([
        {
          kind: "comfyui",
          key: "run:p-1",
          runId: "p-1",
          figureMb: null,
          run: {
            status: "running",
            percent: 25,
            label: "Night market",
            message: "ComfyUI running…",
          },
        },
      ]);
      expect(store.hasActiveTasks).toBe(true);

      // The run ended: the backend no longer lists it.
      getWorkerProgress.mockResolvedValue(answer([]));
      store.nudge();
      await vi.waitFor(() => expect(store.comfyuiRuns).toEqual([]));
      expect(store.activeEntries).toEqual([]);

      // A backend that says nothing of runs (an older one) lists none.
      getWorkerProgress.mockResolvedValue(answer([RUN]));
      store.nudge();
      await vi.waitFor(() => expect(store.comfyuiRuns).toEqual([RUN]));
      getWorkerProgress.mockResolvedValue(answer(null));
      store.nudge();
      await vi.waitFor(() => expect(store.comfyuiRuns).toEqual([]));
    } finally {
      store.stopPolling();
    }
  });

  it("are stopped by the backend, and read again at once", async () => {
    const store = useTasksStore();
    getWorkerProgress.mockResolvedValue(answer([RUN]));
    store.startPolling();
    await flushPromises();
    try {
      const polls = getWorkerProgress.mock.calls.length;
      getWorkerProgress.mockResolvedValue(answer([]));
      expect(await store.stopComfyuiRun("run-1")).toBe(1);
      expect(stopRun.mock.calls).toEqual([["run-1"]]);
      await vi.waitFor(() =>
        expect(getWorkerProgress.mock.calls.length).toBeGreaterThan(polls),
      );
      await vi.waitFor(() => expect(store.comfyuiRuns).toEqual([]));
      expect(useNoticeStore().notices).toEqual([]);
    } finally {
      store.stopPolling();
    }
  });

  it("say so when the backend could not stop them", async () => {
    const warned = vi.spyOn(console, "warn").mockImplementation(() => {});
    stopRun.mockRejectedValueOnce(new Error("ComfyUI unreachable"));
    expect(await useTasksStore().stopComfyuiRun("run-1")).toBe(0);
    expect(useNoticeStore().notices.map((notice) => notice.text)).toEqual([
      "The run could not be stopped.",
    ]);
    warned.mockRestore();
  });
});

describe("model downloads", () => {
  const RUNNING = {
    id: "d-1",
    file: "flux1-dev.safetensors",
    status: "running",
    received: 1024 ** 3,
    total: 4 * 1024 ** 3,
    percent: 25,
    error: null,
  };

  async function poll(store, downloads) {
    getWorkerProgress.mockResolvedValue({ ...answer([]), downloads });
    const asked = getWorkerProgress.mock.calls.length;
    store.nudge();
    await vi.waitFor(() =>
      expect(getWorkerProgress.mock.calls.length).toBeGreaterThan(asked),
    );
    await flushPromises();
  }

  it("are a row each while running, with a cancel that asks the backend", async () => {
    const store = useTasksStore();
    getWorkerProgress.mockResolvedValue({ ...answer([]), downloads: [RUNNING] });
    store.startPolling();
    await flushPromises();
    try {
      expect(store.activeEntries).toEqual([
        {
          kind: "download",
          key: "download-d-1",
          id: "d-1",
          run: {
            status: "running",
            percent: 25,
            label: "flux1-dev.safetensors",
            message: "Downloading… 1.0 GB of 4.0 GB",
          },
        },
      ]);
      expect(store.runningDownloadFiles.has("flux1-dev.safetensors")).toBe(true);
      await store.cancelDownload("d-1");
      expect(cancelModelDownload).toHaveBeenCalledWith("d-1");
    } finally {
      store.stopPolling();
    }
  });

  it("tell how they ended once, and only an ending this tab saw", async () => {
    const store = useTasksStore();
    const notices = useNoticeStore();
    getWorkerProgress.mockResolvedValue({
      ...answer([]),
      // Ended before this tab first looked: old news, not told.
      downloads: [RUNNING, { ...RUNNING, id: "d-0", status: "failed" }],
    });
    store.startPolling();
    await flushPromises();
    try {
      expect(notices.notices).toEqual([]);
      const done = { ...RUNNING, status: "done", received: RUNNING.total };
      await poll(store, [done]);
      expect(store.activeEntries).toEqual([]);
      expect(store.downloadsLanded).toBe(1);
      expect(notices.notices.map((n) => n.text)).toEqual([
        "Downloaded flux1-dev.safetensors.",
      ]);
      // Still listed on the next poll: not told twice.
      await poll(store, [done]);
      expect(notices.notices).toHaveLength(1);
      expect(store.downloadsLanded).toBe(1);

      store.downloadStarted({ ...RUNNING, id: "d-2" });
      await poll(store, [{ ...RUNNING, id: "d-2", status: "failed", error: "404" }]);
      expect(notices.notices.at(-1).text).toBe(
        "Could not download flux1-dev.safetensors: 404",
      );
      // A plain failure has nothing to open.
      expect(notices.notices.at(-1).action).toBeNull();
      expect(store.downloadsLanded).toBe(1);
    } finally {
      store.stopPolling();
    }
  });

  it("offer a gated model's page, where its licence is accepted", async () => {
    const store = useTasksStore();
    const notices = useNoticeStore();
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    getWorkerProgress.mockResolvedValue({ ...answer([]), downloads: [] });
    store.startPolling();
    await flushPromises();
    try {
      const page = "https://huggingface.co/org/repo";
      store.downloadStarted(RUNNING);
      await poll(store, [
        { ...RUNNING, status: "failed", error: "Accept it.", page_url: page },
      ]);
      const card = notices.notices.at(-1);
      expect(card.action.label).toBe("Open page");
      // The action window: time to reach the page, but never sticky (#3668).
      expect(card.timeout).toBeGreaterThanOrEqual(ACTION_TIMEOUT_MS);
      notices.invokeAction(card.id);
      expect(open).toHaveBeenCalledWith(page, "_blank", "noopener,noreferrer");
    } finally {
      open.mockRestore();
      store.stopPolling();
    }
  });
});

// ── The GPU queue: what the poll's `resources` says, placed in groups ─────────

const GPU = {
  uuid: "GPU-1",
  name: "NVIDIA GeForce RTX 4090",
  total_mb: 24576,
  used_mb: 13000,
  free_mb: 11576,
  reserved_mb: 0,
  budget_mb: 10000,
  measurable: true,
  pixlstash: true,
};

function lease(over) {
  return {
    id: "lease-x",
    tenant: "pixlstash",
    label: "Tagging",
    kind: "light",
    state: "granted",
    device: "GPU-1",
    need_mb: 2000,
    ram_mb: 0,
    reserved_mb: 0,
    held_mb: 0,
    peak_mb: null,
    since: "2026-10-22T10:00:00Z",
    worker_type: null,
    run_id: null,
    job_id: null,
    on_cpu: false,
    warnings: [],
    waiting_reason: null,
    ...over,
  };
}

function resourcesAnswer(over = {}) {
  return {
    enforcing: true,
    devices: [GPU],
    ram: { total_mb: 65536, available_mb: 40000 },
    holders: [],
    leases: [],
    preempted: [],
    summary: { state: "idle", headline: "" },
    ...over,
  };
}

async function pollWith(progress) {
  const store = useTasksStore();
  getWorkerProgress.mockResolvedValue({ status: "success", workers: {}, process: {}, ...progress });
  store.startPolling();
  await flushPromises();
  return store;
}

describe("the GPU queue", () => {
  it("is null on a server that sends no resources, and nothing is folded or barred", async () => {
    const store = await pollWith({ runs: [] });
    try {
      expect(store.resources).toBeNull();
      expect(store.vramBars).toEqual([]);
      expect(store.pixlstashEntry).toBeNull();
      expect(store.waitingEntries).toEqual([]);
    } finally {
      store.stopPolling();
    }
  });

  it("puts a waiting ComfyUI run in Waiting, joined to its lease, in queue order", async () => {
    const waiting = {
      run_id: "run-b",
      prompt_id: null,
      label: "Klein inpaint",
      workflow_id: "auto:k",
      status: "waiting",
      percent: 0,
    };
    const held = {
      run_id: "run-a",
      prompt_id: "p-9",
      label: "Portrait upscale",
      workflow_id: "auto:p",
      status: "running",
      percent: 40,
    };
    const store = await pollWith({
      runs: [held, waiting],
      resources: resourcesAnswer({
        leases: [
          lease({ id: "lease-run-a", tenant: "comfyui", label: "ComfyUI 'Portrait upscale'", kind: "exclusive", run_id: "run-a", held_mb: 9800 }),
          lease({
            id: "lease-run-b",
            tenant: "comfyui",
            label: "ComfyUI 'Klein inpaint'",
            kind: "heavy",
            state: "waiting",
            device: null,
            need_mb: 14600,
            run_id: "run-b",
            waiting_reason: {
              code: "vram",
              text: "Needs 14.6 GB; 11.5 GB is free.",
              need_mb: 14600,
              free_mb: 11500,
              short_by_mb: 3100,
              position: 1,
              blocked_by: [],
              actions: ["run_anyway", "cancel"],
            },
          }),
        ],
      }),
    });
    try {
      // The running run is a row of its own, with the figure its lease holds.
      expect(store.runningEntries.filter((e) => e.kind === "comfyui")).toEqual([
        expect.objectContaining({ key: "run:run-a", figureMb: 9800 }),
      ]);
      // The waiting run is in Waiting and not in Running, once: through its lease.
      expect(store.waitingEntries).toEqual([
        expect.objectContaining({
          key: "lease:lease-run-b",
          runId: "run-b",
          tenant: "comfyui",
          label: "ComfyUI 'Klein inpaint'",
          needMb: 14600,
          text: "Needs 14.6 GB; 11.5 GB is free.",
          actions: ["run_anyway", "cancel"],
        }),
      ]);
      expect(store.activeEntries.map((e) => e.key)).toEqual([
        "run:run-a",
        "lease:lease-run-b",
      ]);
    } finally {
      store.stopPolling();
    }
  });

  it("shows ComfyUI's memory on the running run only, not on one queued behind it", async () => {
    // Each granted ComfyUI lease reports all of what ComfyUI holds.
    const store = await pollWith({
      runs: [
        { run_id: "run-a", prompt_id: "p-a", label: "Location shots", status: "running", percent: 40 },
        { run_id: "run-b", prompt_id: "p-b", label: "Scene", status: "queued", percent: 0 },
      ],
      resources: resourcesAnswer({
        leases: [
          lease({ id: "lease-a", tenant: "comfyui", kind: "heavy", run_id: "run-a", held_mb: 27955 }),
          lease({ id: "lease-b", tenant: "comfyui", kind: "heavy", run_id: "run-b", held_mb: 27955 }),
        ],
      }),
    });
    try {
      expect(store.runningEntries.filter((e) => e.kind === "comfyui")).toEqual([
        expect.objectContaining({ key: "run:run-a", figureMb: 27955 }),
        expect.objectContaining({ key: "run:run-b", figureMb: null }),
      ]);
    } finally {
      store.stopPolling();
    }
  });

  it("gives a waiting run with no lease yet its own waiting row", async () => {
    const store = await pollWith({
      runs: [{ run_id: "run-z", prompt_id: null, label: "Upscale", status: "waiting", percent: 0 }],
      resources: resourcesAnswer(),
    });
    try {
      expect(store.waitingEntries).toEqual([
        expect.objectContaining({ key: "run:run-z", lease: null, actions: [] }),
      ]);
      expect(store.runningEntries.filter((e) => e.kind === "comfyui")).toEqual([]);
    } finally {
      store.stopPolling();
    }
  });

  it("orders waiting leases by their queue position, whatever order they came in", async () => {
    const waitingAt = (id, position) =>
      lease({
        id,
        tenant: "aitoolkit",
        label: id,
        state: "waiting",
        device: null,
        waiting_reason: { code: "aitoolkit_busy", text: "", need_mb: 1, free_mb: 0, short_by_mb: 1, position, blocked_by: [], actions: [] },
      });
    const store = await pollWith({
      resources: resourcesAnswer({ leases: [waitingAt("third", 3), waitingAt("first", 1), waitingAt("second", 2)] }),
    });
    try {
      expect(store.waitingEntries.map((e) => e.label)).toEqual(["first", "second", "third"]);
    } finally {
      store.stopPolling();
    }
  });

  it("folds PixlStash's granted leases into one row, a worker's lease on that worker", async () => {
    const store = await pollWith({
      workers: {
        TagTask: { label: "pictures_tagged", current: 3, total: 10, running: true, active: true },
      },
      resources: resourcesAnswer({
        leases: [
          lease({ id: "a", label: "Tagging", worker_type: "TagTask", held_mb: 2000 }),
          lease({ id: "b", label: "OCR", held_mb: 600 }),
          lease({ id: "c", label: "Quality scores", held_mb: 400, on_cpu: true }),
        ],
        preempted: [{ worker_type: "FaceTask", caused_by: "lease-z", since: "2026-10-22T10:01:00Z", text: "Stopped to make room" }],
      }),
    });
    try {
      const fold = store.pixlstashEntry;
      expect(fold.kind).toBe("pixlstash");
      // The tagger, two leases no worker reports and one stopped task: four
      // tasks, and only the VRAM of the leases.
      expect(fold.count).toBe(4);
      expect(fold.mb).toBe(3000);
      expect(fold.children.map((c) => c.key)).toEqual(["worker:TagTask", "lease:b", "lease:c", "preempted:0"]);
      // The tagger's lease is on the tagger's child, not a line of its own.
      expect(fold.children[0]).toMatchObject({ workerKey: "TagTask", mb: 2000 });
      expect(fold.children[0].snapshot).toMatchObject({ current: 3, total: 10 });
      expect(fold.children[2].onCpu).toBe(true);
      expect(fold.children[3].stopped).toBe(true);
      expect(store.activeCount).toBe(4);
      // The folded worker is not listed a second time.
      expect(store.runningEntries.map((e) => e.key)).toEqual(["pixlstash"]);
      // Its tracker is still there for the taggingActive reader.
      expect(store.taggingActive).toBe(true);
    } finally {
      store.stopPolling();
    }
  });

  it("folds every backend worker, with or without a lease, and on a server with no resources", async () => {
    const workers = {
      ImageEmbeddingTask: { label: "Image embeddings", current: 5, total: 9, running: true, active: true },
      TagTask: { label: "Tags", current: 1, total: 9, running: false, active: true },
    };
    // Between batches no worker holds a lease; the server may send no resources at all.
    for (const resources of [undefined, resourcesAnswer()]) {
      const store = await pollWith({ workers, ...(resources ? { resources } : {}) });
      try {
        expect(store.runningEntries.map((e) => e.key)).toEqual(["pixlstash"]);
        expect(store.pixlstashEntry.children.map((c) => c.key)).toEqual([
          "worker:ImageEmbeddingTask",
          "worker:TagTask",
        ]);
        expect(store.activeCount).toBe(2);
      } finally {
        store.stopPolling();
      }
      setActivePinia(createPinia());
    }
  });

  it("marks a worker the backend stopped on that worker's child", async () => {
    const store = await pollWith({
      workers: { FaceTask: { label: "Faces", current: 2, total: 9, running: false, active: true } },
      resources: resourcesAnswer({
        preempted: [{ worker_type: "FaceTask", caused_by: "lease-z", since: "2026-10-22T10:01:00Z", text: "Stopped to make room" }],
      }),
    });
    try {
      expect(store.pixlstashEntry.children).toEqual([
        expect.objectContaining({ key: "worker:FaceTask", stopped: true, text: "Stopped to make room" }),
      ]);
    } finally {
      store.stopPolling();
    }
  });

  it("keeps a worker paused by two waiting runs as one task with both reasons", async () => {
    const paused = (by) => ({ worker_type: "FaceTask", caused_by: by, since: "2026-10-22T10:01:00Z", text: `Paused: making room for ${by}` });
    for (const workers of [{ FaceTask: { label: "Faces", current: 2, total: 9, running: false, active: true } }, {}]) {
      const store = await pollWith({
        workers,
        resources: resourcesAnswer({ preempted: [paused("run A"), paused("run B")] }),
      });
      try {
        expect(store.pixlstashEntry.count).toBe(1);
        expect(store.pixlstashEntry.children[0]).toMatchObject({
          stopped: true,
          text: "Paused: making room for run A · Paused: making room for run B",
        });
      } finally {
        store.stopPolling();
      }
      setActivePinia(createPinia());
    }
  });

  it("has no PixlStash row when none of its leases is granted", async () => {
    const store = await pollWith({
      resources: resourcesAnswer({ leases: [lease({ tenant: "comfyui", label: "x", run_id: "run-q" })] }),
    });
    try {
      expect(store.pixlstashEntry).toBeNull();
    } finally {
      store.stopPolling();
    }
  });

  it("splits each device's memory into the four segments, with the spare margin kept back", async () => {
    const store = await pollWith({
      resources: resourcesAnswer({
        holders: [
          { device: "GPU-1", tenant: "comfyui", label: "ComfyUI", used_mb: 10035, measured_by: "nvml", lease_id: null, outside_pixlstash: false },
          { device: "GPU-1", tenant: "pixlstash", label: "PixlStash", used_mb: 2150, measured_by: "torch_reserved", lease_id: null, outside_pixlstash: false },
        ],
      }),
    });
    try {
      const [bar] = store.vramBars;
      expect(bar.device.name).toBe("NVIDIA GeForce RTX 4090");
      expect(bar.total).toBe(24576);
      expect(bar.free).toBe(11576);
      const kinds = bar.segments.map((segment) => segment.kind);
      // Used: ComfyUI, PixlStash, and 815 MB no holder claims (other apps). Then
      // 1576 MB spare: free memory above the 10000 MB a request could get.
      expect(kinds).toEqual(["pixlstash", "comfyui", "other", "spare"]);
      expect(bar.segments.find((s) => s.kind === "other").mb).toBe(13000 - 10035 - 2150);
      expect(bar.segments.find((s) => s.kind === "spare").mb).toBe(1576);
    } finally {
      store.stopPolling();
    }
  });

  it("starts a waiting lease with a call, and nudges the poll afterwards", async () => {
    const store = await pollWith({ resources: resourcesAnswer() });
    try {
      await store.runWaitingAnyway("lease-run-b");
      expect(runLeaseAnyway).toHaveBeenCalledWith("lease-run-b");
      await store.cancelWaiting("lease-run-b");
      expect(cancelLease).toHaveBeenCalledWith("lease-run-b");
      await store.freeComfyuiCache();
      expect(freeComfyui).toHaveBeenCalled();
    } finally {
      store.stopPolling();
    }
  });

  it("reports a refused action as an error notice, not a silent failure", async () => {
    const store = await pollWith({ resources: resourcesAnswer() });
    try {
      runLeaseAnyway.mockRejectedValueOnce(new Error("409"));
      const notices = useNoticeStore();
      const errorSpy = vi.spyOn(notices, "error");
      const answer = await store.runWaitingAnyway("lease-gone");
      expect(answer).toBeNull();
      expect(errorSpy).toHaveBeenCalledWith("Could not start that run.", expect.anything());
    } finally {
      store.stopPolling();
    }
  });

  it("keeps two different refused actions as two notices", async () => {
    const store = await pollWith({ resources: resourcesAnswer() });
    try {
      runLeaseAnyway.mockRejectedValueOnce(new Error("409"));
      cancelLease.mockRejectedValueOnce(new Error("409"));
      await store.runWaitingAnyway("lease-gone");
      await store.cancelWaiting("lease-gone");
      expect(useNoticeStore().notices.map((n) => [n.text, n.count])).toEqual([
        ["Could not start that run.", 1],
        ["Could not cancel that run.", 1],
      ]);
    } finally {
      store.stopPolling();
    }
  });
});


describe("runningDownload", () => {
  beforeEach(() => setActivePinia(createPinia()));

  it("matches a running one by name of its kind, or by digest of any", () => {
    // Wrong if a VAE named like a checkpoint being fetched reads as on its
    // way, if a digest match is held to a kind, or if an ended one matches.
    const store = useTasksStore();
    const sha = "a".repeat(64);
    store.modelDownloads = [
      { id: "1", file: "Shared.safetensors", status: "running", slot: "checkpoint", sha256: sha },
      { id: "2", file: "done.safetensors", status: "done", slot: "vae" },
    ];
    expect(store.runningDownload({ file: "sdxl/shared.safetensors", slot: "checkpoint" })?.id).toBe("1");
    expect(store.runningDownload({ file: "shared.safetensors" })?.id).toBe("1");
    expect(store.runningDownload({ file: "shared.safetensors", slot: "vae" })).toBe(null);
    expect(store.runningDownload({ sha256: sha.toUpperCase(), slot: "vae" })?.id).toBe("1");
    expect(store.runningDownload({ file: "done.safetensors" })).toBe(null);
    // Asked for by another digest: another file, though named the same.
    expect(
      store.runningDownload({ file: "shared.safetensors", sha256: "b".repeat(64) }),
    ).toBe(null);
  });
});

describe("a waiting run's ComfyUI clear", () => {
  function lease(phase, over = {}) {
    return {
      id: "lease-t",
      tenant: "aitoolkit",
      label: "LoRA training 'Grandad'",
      state: phase === "done" ? "granted" : "waiting",
      waiting_reason: phase === "done" ? null : { code: "vram", short_by_mb: 2458, actions: [] },
      comfyui_clear: { phase, jobs: 0, freed_mb: 12902, failed: false, ...over },
    };
  }

  async function poll(store, leases) {
    getWorkerProgress.mockResolvedValue({ ...answer([]), resources: { devices: [], leases } });
    const asked = getWorkerProgress.mock.calls.length;
    store.nudge();
    await vi.waitFor(() =>
      expect(getWorkerProgress.mock.calls.length).toBeGreaterThan(asked),
    );
    await flushPromises();
  }

  it("tells each change of phase this tab saw, and the first poll's phase not at all", async () => {
    const store = useTasksStore();
    const notices = useNoticeStore();
    getWorkerProgress.mockResolvedValue({
      ...answer([]),
      resources: { devices: [], leases: [lease("jobs", { jobs: 2, freed_mb: null })] },
    });
    store.startPolling();
    await flushPromises();
    try {
      expect(notices.notices).toEqual([]);
      await poll(store, [lease("clearing", { freed_mb: 0 })]);
      expect(notices.notices.at(-1).text).toBe("ComfyUI's jobs finished. Clearing its memory.");
      await poll(store, [lease("cleared")]);
      const short = notices.notices.at(-1);
      expect(short.level).toBe("warning");
      expect(short.text).toBe(
        "Cleared 12.6 GB; LoRA training 'Grandad' is still 2.4 GB short and waits.",
      );
      expect(short.action.label).toBe("Open Tasks");
      // Granted after the owner's answer (a quit, Run anyway): not a clear.
      const told = notices.notices.length;
      await poll(store, [lease("done")]);
      expect(notices.notices.length).toBe(told);
    } finally {
      store.stopPolling();
    }
  });

  it("says what was freed when the run starts", async () => {
    const store = useTasksStore();
    const notices = useNoticeStore();
    getWorkerProgress.mockResolvedValue({
      ...answer([]),
      resources: { devices: [], leases: [lease("clearing", { freed_mb: 0 })] },
    });
    store.startPolling();
    await flushPromises();
    try {
      // Already clearing when this tab first looked: not told.
      expect(notices.notices).toEqual([]);
      await poll(store, [lease("done", { freed_mb: 17203 })]);
      expect(notices.notices.at(-1).text).toBe(
        "Cleared 16.8 GB from ComfyUI. LoRA training 'Grandad' started.",
      );
    } finally {
      store.stopPolling();
    }
  });
});

describe("a failed automatic snapshot", () => {
  const FAILED = { at: "2026-12-10T03:00:00+00:00", reason: "No space left on device" };

  async function poll(store, failure) {
    getWorkerProgress.mockResolvedValue({ ...answer([]), automatic_snapshot_failure: failure });
    const asked = getWorkerProgress.mock.calls.length;
    store.nudge();
    await vi.waitFor(() =>
      expect(getWorkerProgress.mock.calls.length).toBeGreaterThan(asked),
    );
    await flushPromises();
  }

  it("is a sticky warning in a tab opened after it, gone once one succeeds", async () => {
    const store = useTasksStore();
    const notices = useNoticeStore();
    getWorkerProgress.mockResolvedValue({ ...answer([]), automatic_snapshot_failure: FAILED });
    store.startPolling();
    await flushPromises();
    try {
      expect(notices.notices).toHaveLength(1);
      const [card] = notices.notices;
      expect(card.level).toBe("warning");
      expect(card.timeout).toBe(0);
      expect(card.text).toMatch(/^The automatic snapshot of .+ failed: No space left on device$/);
      await poll(store, null);
      expect(notices.notices).toEqual([]);
    } finally {
      store.stopPolling();
    }
  });

  it("is told once in an open tab until one succeeds, however often it fails", async () => {
    const store = useTasksStore();
    const notices = useNoticeStore();
    getWorkerProgress.mockResolvedValue({ ...answer([]), automatic_snapshot_failure: null });
    store.startPolling();
    await flushPromises();
    try {
      expect(notices.notices).toEqual([]);
      await poll(store, FAILED);
      expect(notices.notices).toHaveLength(1);
      // Closed by the owner: the retry that fails again stays closed.
      notices.dismiss(notices.notices[0].id);
      await poll(store, { ...FAILED, at: "2026-12-10T03:05:00+00:00" });
      expect(notices.notices).toEqual([]);
      await poll(store, null);
      await poll(store, FAILED);
      expect(notices.notices).toHaveLength(1);
    } finally {
      store.stopPolling();
    }
  });
});
