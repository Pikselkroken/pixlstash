// The ai-toolkit training-runs view - the model shelf's second tab.
//
// The assertions worth having are the ones guarding promises this view is the
// only place to keep. Drawing the grid must import nothing. A run with no bare
// final file must SAY its cover is a guess (it is still training or was
// interrupted, and importing it silently is how the wrong step becomes the
// cover of a stack). A reload happens unprompted, so it must not move the
// ground under someone mid-decision. And a batch must go out SEQUENTIALLY -
// `POST /model-imports` holds a non-blocking lock, so a concurrent fan-out
// would 409 every request after the first.

import { describe, it, expect, afterEach, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";

vi.mock("vuetify/components", async (importOriginal) => ({
  ...(await importOriginal()),
  // Tooltip.vue wraps VTooltip: render the activator only, as a closed tip does.
  VTooltip: {
    name: "VTooltip",
    setup:
      (_p, { slots }) =>
      () =>
        slots.activator?.({ props: {} }),
  },
}));

const listRuns = vi.fn();
const importRun = vi.fn();
const trashRun = vi.fn();
vi.mock("../../api/modelImports", () => ({
  listRuns: (...args) => listRuns(...args),
  importRun: (...args) => importRun(...args),
  trashRun: (...args) => trashRun(...args),
  runSampleUrl: (folderId, runName, filename) =>
    `/api/v1/model-folders/${folderId}/runs/${runName}/samples/${filename}`,
}));

const listTrainingJobs = vi.fn();
const cancelTrainingJob = vi.fn();
const getTrainingJob = vi.fn();
const createTrainingJob = vi.fn();
const deleteTrainingJob = vi.fn();
vi.mock("../../api/training", () => ({
  listTrainingJobs: (...args) => listTrainingJobs(...args),
  cancelTrainingJob: (...args) => cancelTrainingJob(...args),
  getTrainingJob: (...args) => getTrainingJob(...args),
  createTrainingJob: (...args) => createTrainingJob(...args),
  deleteTrainingJob: (...args) => deleteTrainingJob(...args),
}));

// The route the tab is on: `?run=<uuid>` opens a run's page.
const nav = vi.hoisted(() => ({ route: null, push: vi.fn() }));
vi.mock("vue-router", async () => {
  const { reactive } = await import("vue");
  nav.route = reactive({ name: "models-runs", query: {} });
  return {
    useRoute: () => nav.route,
    useRouter: () => ({ push: (...args) => nav.push(...args) }),
  };
});

import TrainingRuns from "./TrainingRuns.vue";
import { useModelFoldersStore } from "../../stores/useModelFoldersStore";
import { useModelShelfStore } from "../../stores/useModelShelfStore";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useSidebarStore } from "../../stores/useSidebarStore";
import { useTrainingRunsStore } from "../../stores/useTrainingRunsStore";
import { useTrainingStore } from "../../stores/useTrainingStore";

const globalOpts = {
  global: {
    stubs: {
      "v-icon": true,
      AiToolkitIcon: true,
      TrainingRunLive: {
        props: ["jobId", "run", "folderId"],
        template:
          "<div class='live-stub'>{{ jobId ?? `${folderId}/${run?.name}` }}</div>",
      },
      // Renders the activator AND the panel inline. The real one teleports, so
      // nothing inside a menu would be findable.
      "v-menu": {
        props: ["modelValue"],
        template: "<div><slot name='activator' :props='{}' /><slot /></div>",
      },
      AppButton: {
        template:
          "<button :disabled='disabled' :aria-busy='loading ? `true` : undefined'><slot /></button>",
        props: ["disabled", "loading", "variant", "iconLeft", "size"],
      },
    },
  },
};

const FOLDERS = [
  { id: 1, path: "/runs", kind: "source", delete_after_import: false },
  { id: 2, path: "/models/store", kind: "managed", movable: "root_only" },
  { id: 3, path: "/hf-cache", kind: "foreign", movable: "external" },
];

function run(name = "Clementine", overrides = {}) {
  return {
    name,
    checkpoints: [
      { filename: `${name}_000000500.safetensors`, step: 500, size: 1000 },
      { filename: `${name}.safetensors`, step: null, size: 1000 },
    ],
    samples: [
      { filename: "s_500_0.jpg", step: 500, index: 0 },
      { filename: "s_250_0.jpg", step: 250, index: 0 },
    ],
    base_model: "flux.1-dev",
    trigger_words: [],
    rank: 32,
    config_error: null,
    ...overrides,
  };
}

async function settle(wrapper) {
  await new Promise((resolve) => setTimeout(resolve, 0));
  await wrapper.vm.$nextTick();
  await wrapper.vm.$nextTick();
}

// Every mount is tracked and torn down. This view registers listeners on
// `document` and `window`, so a wrapper left mounted keeps answering the events
// a later test fires - which is exactly how the teardown assertion below first
// counted twenty-five reloads instead of one.
const mounted = [];

async function openWith(runs, folders = FOLDERS) {
  listRuns.mockResolvedValue(runs);
  const store = useModelFoldersStore();
  store.folders = folders;
  // Already read, so mounting does not go to the network for the registry.
  store.loaded = true;
  const wrapper = mount(TrainingRuns, globalOpts);
  mounted.push(wrapper);
  await settle(wrapper);
  return wrapper;
}

/** Ctrl+click the card whose name matches: adds it to the selection. */
async function tick(wrapper, name, modifiers = { ctrlKey: true }) {
  const card = wrapper
    .findAll(".tr-card")
    .find((c) => c.find(".tr-card-name").text() === name);
  await card.trigger("click", modifiers);
  return card;
}

const chosenNow = () => useTrainingRunsStore().chosen;

const importBtn = (wrapper) =>
  wrapper.findAll("button").find((b) => b.text().startsWith("Import"));

beforeEach(() => {
  setActivePinia(createPinia());
  listRuns.mockReset();
  importRun.mockReset();
  listTrainingJobs.mockReset();
  listTrainingJobs.mockResolvedValue([]);
  cancelTrainingJob.mockReset();
  nav.push.mockReset();
  nav.route.query = {};
  useModelShelfStore().fetchRows = vi.fn();
  // An import re-reads the registry. Left real it goes to the network and
  // lands after the test, and the store action it then runs makes THAT
  // test's pinia the active one again under the next test.
  useModelFoldersStore().refresh = vi.fn(async () => {});
});

afterEach(async () => {
  while (mounted.length) mounted.pop().unmount();
  // Let a test's trailing reads land before the next test's pinia is made: a
  // store action resolving late makes ITS pinia the active one again, and the
  // next test would then read the old test's notices.
  await new Promise((resolve) => setTimeout(resolve, 0));
});

describe("drawing the grid", () => {
  it("describes every run without importing any of it", async () => {
    // The listing route's whole promise: it hashes, copies and writes nothing,
    // so the grid is drawn before the user has decided about anything. It is
    // also what makes reloading on every focus affordable.
    const wrapper = await openWith([run(), run("Foxglove")]);
    expect(wrapper.findAll(".tr-card")).toHaveLength(2);
    expect(importRun).not.toHaveBeenCalled();
  });

  it("marks each run with its base model's tile, or none with no base model", async () => {
    const tile = { label: "FLUX.1 Dev", mark: ["Dev", "1"], mark_tab: null, mark_colors: ["#484c53"], mark_icon: "flux", mark_letters: null, mark_band: true };
    const wrapper = await openWith([
      run("Known", { base_tile: tile }),
      run("Unknown", { base_model: "someone/my-base", base_tile: null }),
      run("Unrecorded", { base_model: null }),
    ]);
    const mark = (name) =>
      wrapper
        .findAll(".tr-card")
        .find((c) => c.find(".tr-card-name").text() === name)
        .find("[data-testid='tr-card-mark']");
    // The release's glyph, the tile a workflow card draws FLUX.1 Dev with.
    expect(mark("Known").find(".mmark-named--release img").exists()).toBe(true);
    // A base nobody knows still wears a mark: the generated one.
    expect(mark("Unknown").find(".mmark-initials").exists()).toBe(true);
    expect(mark("Unrecorded").exists()).toBe(false);
  });

  it("covers with the first prompt at the highest step", async () => {
    // Highest step is what the run has learned so far. First PROMPT, not the
    // last rendered: `index` separates prompts within a step rather than time,
    // so the cover stays on one prompt and two cards stay comparable.
    const wrapper = await openWith([
      run("Clementine", {
        samples: [
          { filename: "s_250_0.jpg", step: 250, index: 0 },
          { filename: "s_500_1.jpg", step: 500, index: 1 },
          { filename: "s_500_0.jpg", step: 500, index: 0 },
        ],
      }),
    ]);
    expect(wrapper.find(".tr-card-preview").attributes("src")).toContain(
      "s_500_0.jpg",
    );
  });

  it("says so when a run has no final file, rather than picking silently", async () => {
    const unfinished = run("Clementine", {
      checkpoints: [
        { filename: "Clementine_000000500.safetensors", step: 500, size: 1 },
      ],
    });
    const wrapper = await openWith([unfinished]);
    expect(wrapper.find(".tr-card-note").text()).toContain("No final file yet");
  });

  it("says a failed run failed, and why, instead of calling it unfinished", async () => {
    listTrainingJobs.mockResolvedValue([
      {
        uuid: "u1",
        name: "Clementine",
        status: "error",
        error: "CUDA out of memory",
        run_name: "Clementine",
        started_at: "2026-10-01T00:01:00Z",
        step: 500,
        total_steps: 1000,
      },
    ]);
    const wrapper = await openWith([
      run("Clementine", {
        checkpoints: [
          { filename: "Clementine_000000500.safetensors", step: 500, size: 1 },
        ],
      }),
    ]);
    expect(wrapper.find(".tr-card-chip--err").text()).toBe("Failed");
    expect(wrapper.find("[data-testid='tr-card-reason']").text()).toBe(
      "CUDA out of memory",
    );
    expect(wrapper.text()).not.toContain("No final file yet");
  });

  it("keeps a card for a run that failed before it had a folder", async () => {
    // Nothing on disk to draw, so the job is the whole card (#2293).
    listTrainingJobs.mockResolvedValue([
      {
        uuid: "u1",
        name: "Clementine",
        status: "error",
        error: "Dataset build failed",
        run_name: null,
        created_at: "2026-10-01T00:00:00Z",
      },
    ]);
    const wrapper = await openWith([]);
    const card = wrapper.find(".tr-card");
    // The chip says it failed; where the state would be, it offers a retry.
    expect(card.find(".tr-card-chip--err").text()).toBe("Failed");
    expect(card.find(".tr-card-preview--none").text()).toBe("Retry");
    expect(card.find("[data-testid='tr-card-reason']").text()).toBe(
      "Dataset build failed",
    );
    // There is nothing to import from it.
    await tick(wrapper, "Clementine");
    expect(importBtn(wrapper)).toBeUndefined();
  });

  describe("retrying a failed run", () => {
    const failedJob = {
      id: 7,
      uuid: "u1",
      name: "Clementine",
      status: "error",
      error: "Dataset build failed",
      run_name: null,
      created_at: "2026-10-01T00:00:00Z",
    };
    const detail = {
      ...failedJob,
      set_id: 4,
      character_id: null,
      trigger_word: "clem",
      preset: "flux-dev@3",
      resolved_profile: {
        preset: "flux-dev@3",
        subject: "style",
        effort: "strong",
        fit: "save_memory",
        captions: "none",
      },
      advanced_pins: { "train.steps": 1200 },
    };
    const queued = {
      id: 8,
      uuid: "u2",
      name: "Clementine",
      status: "queued",
      run_name: null,
      created_at: "2026-10-02T00:00:00Z",
    };

    beforeEach(() => {
      getTrainingJob.mockReset().mockResolvedValue(detail);
      createTrainingJob.mockReset().mockResolvedValue(queued);
      deleteTrainingJob.mockReset().mockResolvedValue({});
    });

    const cardNamed = (wrapper, name) =>
      wrapper
        .findAll(".tr-card")
        .find((c) => c.find(".tr-card-name").text() === name);

    async function retried(wrapper, click) {
      listTrainingJobs.mockResolvedValue([queued]);
      await click();
      await settle(wrapper);
    }

    it("queues it again with its settings, in its card's place", async () => {
      listTrainingJobs.mockResolvedValue([failedJob]);
      const wrapper = await openWith([]);
      await retried(wrapper, () =>
        wrapper.find("[data-testid='tr-card-retry']").trigger("click"),
      );
      expect(createTrainingJob).toHaveBeenCalledWith({
        name: "Clementine",
        set_id: 4,
        trigger_word: "clem",
        preset: "flux-dev",
        subject: "style",
        effort: "strong",
        fit: "save_memory",
        captions: "none",
        pins: { "train.steps": 1200 },
      });
      // Created first, so a refused retry leaves the failed run alone.
      expect(deleteTrainingJob).toHaveBeenCalledWith(7);
      expect(
        createTrainingJob.mock.invocationCallOrder[0],
      ).toBeLessThan(deleteTrainingJob.mock.invocationCallOrder[0]);
      const cards = wrapper.findAll(".tr-card");
      expect(cards).toHaveLength(1);
      expect(cards[0].attributes("data-run-key")).toBe("job:u2");
      expect(cards[0].attributes("aria-selected")).toBe("true");
    });

    it("keeps the failed run when the retry is refused", async () => {
      listTrainingJobs.mockResolvedValue([failedJob]);
      createTrainingJob.mockRejectedValue({
        response: { status: 422, data: { detail: "AI-toolkit is not set up." } },
      });
      const wrapper = await openWith([]);
      await wrapper.find("[data-testid='tr-card-retry']").trigger("click");
      await settle(wrapper);
      expect(deleteTrainingJob).not.toHaveBeenCalled();
      expect(useNoticeStore().notices.at(-1).text).toContain(
        "AI-toolkit is not set up.",
      );
    });

    it("leaves the keyboard place alone when the retry is refused", async () => {
      // A folder card has no job; a refused retry must not read it as the
      // replacement and move the cursor there.
      listTrainingJobs.mockResolvedValue([failedJob]);
      createTrainingJob.mockRejectedValue({
        response: { status: 422, data: { detail: "AI-toolkit is not set up." } },
      });
      const wrapper = await openWith([run("Foxglove")]);
      const tabbable = () =>
        wrapper.find(".tr-card[tabindex='0'] .tr-card-name").text();
      expect(tabbable()).toBe("Clementine");
      await wrapper.find("[data-testid='tr-card-retry']").trigger("click");
      await settle(wrapper);
      expect(tabbable()).toBe("Clementine");
    });

    it("says why when the run no longer fits this GPU", async () => {
      listTrainingJobs.mockResolvedValue([failedJob]);
      createTrainingJob.mockRejectedValue({
        response: {
          status: 422,
          data: {
            detail: {
              message: "Needs 24 GB of GPU memory; 12 GB is free.",
              budget: "vram",
              need_mb: 24576,
              free_mb: 12288,
            },
          },
        },
      });
      const wrapper = await openWith([]);
      await wrapper.find("[data-testid='tr-card-retry']").trigger("click");
      await settle(wrapper);
      expect(deleteTrainingJob).not.toHaveBeenCalled();
      expect(useNoticeStore().notices.at(-1).text).toBe(
        "Needs 24 GB of GPU memory; 12 GB is free.",
      );
    });

    it("says so when the failed run could not be removed after the retry", async () => {
      listTrainingJobs.mockResolvedValue([failedJob]);
      deleteTrainingJob.mockRejectedValue({
        response: { status: 409, data: { detail: "Job is still stopping" } },
      });
      const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
      try {
        const wrapper = await openWith([]);
        await wrapper.find("[data-testid='tr-card-retry']").trigger("click");
        await settle(wrapper);
        expect(createTrainingJob).toHaveBeenCalledTimes(1);
        const notice = useNoticeStore().notices.at(-1);
        expect(notice.level).toBe("warning");
        expect(notice.text).toContain("could not remove the failed run");
      } finally {
        warn.mockRestore();
      }
    });

    it("offers Retry training in a failed card's menu, and only there", async () => {
      listTrainingJobs.mockResolvedValue([
        failedJob,
        { ...queued, id: 9, uuid: "u3", name: "Foxglove", status: "stopped" },
      ]);
      const wrapper = await openWith([]);
      await cardNamed(wrapper, "Foxglove").trigger("contextmenu");
      expect(wrapper.find("[data-testid='tr-menu-retry']").exists()).toBe(false);
      await cardNamed(wrapper, "Clementine").trigger("contextmenu");
      await retried(wrapper, () =>
        wrapper.find("[data-testid='tr-menu-retry']").trigger("click"),
      );
      expect(createTrainingJob).toHaveBeenCalledTimes(1);
      expect(deleteTrainingJob).toHaveBeenCalledWith(7);
    });

    it("offers Train longer on an ended run with a checkpoint, in the menu and on a one-run pill", async () => {
      const ended = (name, id, status) => ({
        id,
        uuid: `u-${name}`,
        name,
        status,
        run_name: name,
        started_at: "2026-10-01T00:00:00Z",
        completed_at: "2026-10-01T02:00:00Z",
        created_at: "2026-10-01T00:00:00Z",
      });
      listTrainingJobs.mockResolvedValue([
        ended("Clementine", 21, "completed"),
        ended("Foxglove", 22, "stopped"),
        { ...ended("Heron", 23, "running") },
      ]);
      const wrapper = await openWith([run("Clementine"), run("Foxglove"), run("Heron")]);
      const item = "[data-testid='tr-menu-train-longer']";
      const pill = "[data-testid='tr-pill-train-longer']";

      await cardNamed(wrapper, "Heron").trigger("contextmenu");
      expect(wrapper.find(item).exists()).toBe(false);

      await cardNamed(wrapper, "Clementine").trigger("contextmenu");
      expect(wrapper.find(item).text()).toContain("Train longer…");
      expect(wrapper.find(pill).exists()).toBe(true);

      // Two picked: one popover cannot set two runs' steps, so it is hidden.
      await cardNamed(wrapper, "Foxglove").trigger("click", { ctrlKey: true });
      expect(wrapper.find(pill).exists()).toBe(false);
    });
  });

  it("keeps a run importable when its config could not be read", async () => {
    // Steps and samples come from filenames, so the config is decoration.
    const wrapper = await openWith([
      run("Clementine", { config_error: "bad" }),
    ]);
    expect(wrapper.text()).toContain("The steps still import");
    await tick(wrapper, "Clementine");
    expect(importBtn(wrapper).attributes("disabled")).toBeUndefined();
  });

  it("lets go of a folder's failure once the folder is forgotten", async () => {
    listRuns.mockRejectedValue(new Error("gone"));
    const folders = useModelFoldersStore();
    folders.folders = FOLDERS;
    folders.loaded = true;
    const wrapper = mount(TrainingRuns, globalOpts);
    mounted.push(wrapper);
    await settle(wrapper);
    expect(useTrainingRunsStore().error).not.toBe("");
    useModelFoldersStore().folders = [FOLDERS[1]];
    await settle(wrapper);
    expect(useTrainingRunsStore().error).toBe("");
    expect(wrapper.find("[role='alert']").exists()).toBe(false);
  });

  it("offers the way out when no output folder is set", async () => {
    const wrapper = await openWith([], [FOLDERS[1]]);
    expect(wrapper.text()).toContain("No ai-toolkit output folder is set");
    expect(listRuns).not.toHaveBeenCalled();
    await wrapper
      .findAll("button")
      .find((b) => b.text().includes("Set ai-toolkit folder"))
      .trigger("click");
    expect(wrapper.emitted("set-folder")).toBeTruthy();
  });

  it("reads the runs the moment the folder is set, without a remount", async () => {
    // The case this view is most likely to be in when the folder is set: its
    // OWN empty state is the control that sets it, so the shelf's "show the
    // runs" answer is a no-op - the runs tab is already showing. Depending on
    // `onMounted` alone left the panel blank beside a folder it now had.
    const wrapper = await openWith([], [FOLDERS[1]]);
    expect(wrapper.text()).toContain("No ai-toolkit output folder is set");
    expect(listRuns).not.toHaveBeenCalled();

    listRuns.mockResolvedValue([run(), run("Foxglove")]);
    useModelFoldersStore().folders = FOLDERS;
    await settle(wrapper);

    expect(listRuns).toHaveBeenCalledWith(1);
    expect(wrapper.findAll(".tr-card")).toHaveLength(2);
  });

  it("says it is working while the first read runs, rather than showing blank", async () => {
    // A directory walk plus a config parse per run is not instant, and an empty
    // panel reads as "there is nothing here" rather than as "working".
    let release;
    listRuns.mockReturnValue(new Promise((r) => (release = r)));
    const store = useModelFoldersStore();
    store.folders = FOLDERS;
    store.loaded = true;
    const wrapper = mount(TrainingRuns, globalOpts);
    mounted.push(wrapper);
    await wrapper.vm.$nextTick();

    expect(wrapper.find(".tr-loading").exists()).toBe(true);
    expect(wrapper.text()).toContain("Reading runs…");

    release([run()]);
    await settle(wrapper);
    expect(wrapper.find(".tr-loading").exists()).toBe(false);
    expect(wrapper.findAll(".tr-card")).toHaveLength(1);
  });

  it("keeps the grid up while a RELOAD runs, instead of replacing it", async () => {
    // The reload button carries its own spinner. Swapping a list somebody is
    // reading for a loading state is worse than leaving it up a moment longer.
    const wrapper = await openWith([run()]);
    let release;
    listRuns.mockReturnValue(new Promise((r) => (release = r)));
    document.dispatchEvent(new Event("visibilitychange"));
    await wrapper.vm.$nextTick();

    expect(wrapper.find(".tr-loading").exists()).toBe(false);
    expect(wrapper.findAll(".tr-card")).toHaveLength(1);
    release([run(), run("Foxglove")]);
    await settle(wrapper);
    expect(wrapper.findAll(".tr-card")).toHaveLength(2);
  });

  it("spins the reload button only for a reload it started", async () => {
    // Focus, and the poll while a run trains, reload unprompted; the button
    // spinning for those made it blink every few seconds.
    const wrapper = await openWith([run()]);
    const button = () =>
      wrapper.find("button[aria-label='Reload the training runs']");
    let release;
    listRuns.mockReturnValue(new Promise((r) => (release = r)));
    document.dispatchEvent(new Event("visibilitychange"));
    await wrapper.vm.$nextTick();
    expect(useTrainingRunsStore().loading).toBe(true);
    expect(button().attributes("aria-busy")).toBeUndefined();
    release([run()]);
    await settle(wrapper);

    listRuns.mockReturnValue(new Promise((r) => (release = r)));
    await button().trigger("click");
    expect(button().attributes("aria-busy")).toBe("true");
    release([run()]);
    await settle(wrapper);
    expect(button().attributes("aria-busy")).toBeUndefined();
  });

  it("still finds a destination when the registry lands after mount", async () => {
    // The cold-start / direct-navigation case: `folders.refresh()` is not
    // awaited, so `destinations` is EMPTY at mount. Choosing the default there
    // left `destinationId` null with nothing to re-derive it, and `canSubmit`
    // requires one - so the reader could tick runs and find Import disabled
    // with nothing on screen saying why.
    listRuns.mockResolvedValue([run()]);
    const store = useModelFoldersStore();
    store.folders = [];
    store.loaded = true;
    const wrapper = mount(TrainingRuns, globalOpts);
    mounted.push(wrapper);
    await settle(wrapper);

    store.folders = FOLDERS;
    await settle(wrapper);

    await tick(wrapper, "Clementine");
    expect(importBtn(wrapper).attributes("disabled")).toBeUndefined();
    importRun.mockResolvedValue({ run_name: "Clementine", files: [] });
    await importBtn(wrapper).trigger("click");
    await settle(wrapper);
    expect(importRun.mock.calls[0][0].destinationFolderId).toBe(2);
  });

  it("re-chooses when the selected destination stops being one", async () => {
    // Forgotten, or relocated into `external`. Holding the id would send an
    // import at a folder the server refuses.
    const wrapper = await openWith([run()]);
    await tick(wrapper, "Clementine");
    const store = useModelFoldersStore();
    store.folders = [
      FOLDERS[0],
      { id: 9, path: "/models/other", kind: "user", movable: "per_item" },
    ];
    await settle(wrapper);

    importRun.mockResolvedValue({ run_name: "Clementine", files: [] });
    await importBtn(wrapper).trigger("click");
    await settle(wrapper);
    expect(importRun.mock.calls[0][0].destinationFolderId).toBe(9);
  });

  it("counts the runs for the sidebar and the toolbar", async () => {
    await openWith([run(), run("Foxglove")]);
    expect(useTrainingRunsStore().count).toBe(2);
  });

  it("leads with a New training run tile that opens the Train on picker", async () => {
    const wrapper = await openWith([run()]);
    const training = useTrainingStore();
    training.openToPick = vi.fn();
    const tile = wrapper.find("[data-testid='tr-new-run']");
    expect(tile.element.nextElementSibling.getAttribute("role")).toBe("listbox");
    await tile.trigger("click");
    expect(training.openToPick).toHaveBeenCalled();
    expect(wrapper.findAll(".tr-card")).toHaveLength(1);
  });

  it("draws the highest step's samples as the card's strip, prompt order", async () => {
    const wrapper = await openWith([
      run("Clementine", {
        samples: [
          { filename: "s_500_1.jpg", step: 500, index: 1 },
          { filename: "s_250_0.jpg", step: 250, index: 0 },
          { filename: "s_500_0.jpg", step: 500, index: 0 },
        ],
      }),
    ]);
    const srcs = wrapper
      .findAll(".tr-card-strip img")
      .map((img) => img.attributes("src"));
    expect(srcs).toHaveLength(2);
    expect(srcs[0]).toContain("s_500_0.jpg");
    expect(srcs[1]).toContain("s_500_1.jpg");
  });

  it("reserves a slot per prompt while a step's samples are still landing", async () => {
    // Three prompts, and step 500 has drawn only the second so far: the strip
    // keeps three slots in prompt order rather than shrinking to one frame.
    const wrapper = await openWith([
      run("Clementine", {
        sample_prompts: ["a", "b", "c"],
        samples: [
          { filename: "s_250_0.jpg", step: 250, index: 0 },
          { filename: "s_250_1.jpg", step: 250, index: 1 },
          { filename: "s_500_1.jpg", step: 500, index: 1 },
        ],
      }),
    ]);
    const slots = wrapper.findAll(".tr-card-strip > *");
    expect(slots.map((el) => el.element.tagName)).toEqual(["SPAN", "IMG", "SPAN"]);
    expect(slots[1].attributes("src")).toContain("s_500_1.jpg");
    expect(wrapper.findAll(".tr-card-blank")).toHaveLength(2);
    // No job is training it, so nothing is coming: the blanks hold still.
    expect(wrapper.findAll(".tr-card-blank--live")).toHaveLength(0);
  });

  it("counts slots from the samples when the config names no prompts", async () => {
    const wrapper = await openWith([
      run("Clementine", {
        samples: [
          { filename: "s_250_0.jpg", step: 250, index: 0 },
          { filename: "s_250_1.jpg", step: 250, index: 1 },
          { filename: "s_500_0.jpg", step: 500, index: 0 },
        ],
      }),
    ]);
    expect(wrapper.findAll(".tr-card-strip > *")).toHaveLength(2);
    expect(wrapper.find(".tr-card-strip img").attributes("src")).toContain(
      "s_500_0.jpg",
    );
    expect(wrapper.findAll(".tr-card-blank")).toHaveLength(1);
  });
});

describe("choosing runs", () => {
  it("takes more than one, because an import is a batch", async () => {
    const wrapper = await openWith([run(), run("Foxglove"), run("Hazel")]);
    await tick(wrapper, "Clementine");
    await tick(wrapper, "Hazel");
    expect(wrapper.findAll(".tr-card--checked")).toHaveLength(2);
    expect(importBtn(wrapper).text()).toContain("2 runs");
  });

  it("unticks what is already ticked", async () => {
    const wrapper = await openWith([run(), run("Foxglove")]);
    await tick(wrapper, "Clementine");
    await tick(wrapper, "Clementine");
    expect(wrapper.findAll(".tr-card--checked")).toHaveLength(0);
    // With nothing ticked the pill is gone, not merely disabled.
    expect(wrapper.find(".selbar").exists()).toBe(false);
  });

  it("selects all shown and clears again", async () => {
    const wrapper = await openWith([run(), run("Foxglove"), run("Hazel")]);
    await tick(wrapper, "Clementine");
    await wrapper
      .findAll(".ctx-item")
      .find((b) => b.text().includes("Select all shown"))
      .trigger("click");
    expect(wrapper.findAll(".tr-card--checked")).toHaveLength(3);

    await wrapper
      .findAll(".ctx-item")
      .find((b) => b.text().includes("Clear selection"))
      .trigger("click");
    expect(wrapper.findAll(".tr-card--checked")).toHaveLength(0);
  });

  it("selects the clicked card alone on a plain click", async () => {
    const wrapper = await openWith([run(), run("Foxglove"), run("Hazel")]);
    await tick(wrapper, "Clementine", {});
    await tick(wrapper, "Foxglove", {});
    expect(chosenNow()).toEqual(["run:Foxglove"]);
    // A second plain click keeps it, rather than unticking it.
    await tick(wrapper, "Foxglove", {});
    expect(chosenNow()).toEqual(["run:Foxglove"]);
  });

  it("adds and removes with Ctrl or Cmd", async () => {
    const wrapper = await openWith([run(), run("Foxglove"), run("Hazel")]);
    await tick(wrapper, "Clementine", {});
    await tick(wrapper, "Hazel", { metaKey: true });
    expect(chosenNow()).toEqual(["run:Clementine", "run:Hazel"]);
    await tick(wrapper, "Clementine");
    expect(chosenNow()).toEqual(["run:Hazel"]);
  });

  it("takes a range with Shift, from the last card clicked", async () => {
    const wrapper = await openWith([run(), run("Foxglove"), run("Hazel")]);
    const order = wrapper
      .findAll(".tr-card")
      .map((c) => c.find(".tr-card-name").text());
    await tick(wrapper, order[0], {});
    await tick(wrapper, order[2], { shiftKey: true });
    expect(chosenNow()).toEqual(order.map((name) => `run:${name}`));
    // The anchor stays put: a shorter range replaces the longer one.
    await tick(wrapper, order[1], { shiftKey: true });
    expect(chosenNow()).toEqual(order.slice(0, 2).map((name) => `run:${name}`));
  });

  it("selects all shown on Ctrl+A", async () => {
    const wrapper = await openWith([run(), run("Foxglove"), run("Hazel")]);
    await wrapper
      .find(".tr-grid")
      .trigger("keydown", { key: "a", ctrlKey: true });
    expect(wrapper.findAll(".tr-card--checked")).toHaveLength(3);
  });

  it("clears on Escape", async () => {
    const wrapper = await openWith([run(), run("Foxglove")]);
    await tick(wrapper, "Clementine");
    await wrapper.find(".tr-grid").trigger("keydown", { key: "Escape" });
    expect(wrapper.findAll(".tr-card--checked")).toHaveLength(0);
  });

  it("offers the checkpoint picker only while exactly one run is chosen", async () => {
    // At two or more the answer is every checkpoint in each: a per-step list
    // across five runs is forty checkboxes for a decision nobody came here for.
    const wrapper = await openWith([run(), run("Foxglove")]);
    await tick(wrapper, "Clementine");
    expect(wrapper.findAll(".tr-step")).toHaveLength(2);

    await tick(wrapper, "Foxglove");
    expect(wrapper.findAll(".tr-step")).toHaveLength(0);
    expect(importBtn(wrapper).text()).toBe("Import 2 runs · 4 checkpoints");
  });

  it("never offers a source or an external folder as a destination", async () => {
    // A source folder is taken from, never written into (the server refuses
    // it); an external one is shared with other software.
    const wrapper = await openWith([run()]);
    await tick(wrapper, "Clementine");
    const paths = wrapper
      .findAll('[role="menuitemradio"]')
      .map((b) => b.text());
    expect(paths).toEqual(["/models/store"]);
  });

  it("warns before importing when the folder deletes its runs", async () => {
    const wrapper = await openWith(
      [run()],
      [{ ...FOLDERS[0], delete_after_import: true }, FOLDERS[1]],
    );
    await tick(wrapper, "Clementine");
    expect(wrapper.find(".tr-warning").text()).toContain(
      "will be gone from disk",
    );
  });
});

describe("importing the batch", () => {
  it("sends one request per run, in order, never concurrently", async () => {
    // `POST /model-imports` takes SHELF_IO_LOCK with blocking=False, so a
    // fan-out would 409 everything after the first. Each call must therefore be
    // settled before the next is made.
    let inFlight = 0;
    let overlapped = false;
    importRun.mockImplementation(async () => {
      inFlight += 1;
      if (inFlight > 1) overlapped = true;
      await new Promise((r) => setTimeout(r, 0));
      inFlight -= 1;
      return { run_name: "x", files: [] };
    });

    const wrapper = await openWith([run(), run("Foxglove")]);
    await tick(wrapper, "Clementine");
    await tick(wrapper, "Foxglove");
    await importBtn(wrapper).trigger("click");
    await settle(wrapper);

    expect(overlapped).toBe(false);
    expect(importRun.mock.calls.map((c) => c[0].runName)).toEqual([
      "Clementine",
      "Foxglove",
    ]);
  });

  it("sends only the ticked checkpoints when one run is chosen", async () => {
    const wrapper = await openWith([run()]);
    await tick(wrapper, "Clementine");
    await wrapper.findAll(".tr-step input")[0].setValue(false);
    importRun.mockResolvedValue({ run_name: "Clementine", files: [] });

    await importBtn(wrapper).trigger("click");
    await settle(wrapper);

    expect(importRun).toHaveBeenCalledWith({
      sourceFolderId: 1,
      runName: "Clementine",
      destinationFolderId: 2,
      steps: [null],
    });
  });

  it("re-reads the jobs after an import, so Go to model can name what landed", async () => {
    const wrapper = await openWith([run()]);
    await tick(wrapper, "Clementine");
    importRun.mockResolvedValue({ run_name: "Clementine", files: [] });
    listTrainingJobs.mockClear();

    await importBtn(wrapper).trigger("click");
    await settle(wrapper);

    expect(listTrainingJobs).toHaveBeenCalled();
  });

  it("sends every checkpoint of every run when several are chosen", async () => {
    const wrapper = await openWith([run(), run("Foxglove")]);
    await tick(wrapper, "Clementine");
    await tick(wrapper, "Foxglove");
    importRun.mockResolvedValue({ run_name: "x", files: [] });

    await importBtn(wrapper).trigger("click");
    await settle(wrapper);

    expect(importRun.mock.calls.map((c) => c[0].steps)).toEqual([
      [500, null],
      [500, null],
    ]);
  });

  it("imports what was picked at the press, whatever is picked meanwhile", async () => {
    const longer = run("Foxglove");
    longer.checkpoints.unshift({
      filename: "Foxglove_000000250.safetensors",
      step: 250,
      size: 9,
    });
    const wrapper = await openWith([run(), longer]);
    await tick(wrapper, "Clementine");
    await tick(wrapper, "Foxglove");
    let landed;
    importRun.mockImplementationOnce(() => new Promise((r) => (landed = r)));
    importRun.mockResolvedValue({ run_name: "x", files: [] });
    await importBtn(wrapper).trigger("click");
    // The first run is still copying when the second is unticked.
    await tick(wrapper, "Foxglove");
    landed({ run_name: "Clementine", files: [] });
    await settle(wrapper);

    expect(importRun.mock.calls.map((c) => [c[0].runName, c[0].steps])).toEqual([
      ["Clementine", [500, null]],
      ["Foxglove", [250, 500, null]],
    ]);
  });

  it("finishes the batch when one run fails, and names it", async () => {
    // Stopping at the first failure would leave the user unable to tell which
    // of the five are now on the shelf.
    importRun.mockImplementation(async ({ runName }) => {
      if (runName === "Foxglove") throw new Error("nope");
      return { run_name: runName, files: [] };
    });

    const wrapper = await openWith([run(), run("Foxglove"), run("Hazel")]);
    await tick(wrapper, "Clementine");
    await tick(wrapper, "Foxglove");
    await tick(wrapper, "Hazel");
    await importBtn(wrapper).trigger("click");
    await settle(wrapper);

    expect(importRun).toHaveBeenCalledTimes(3);
    const notice = useNoticeStore().notices.at(-1);
    expect(notice.level).toBe("warning");
    expect(notice.text).toContain("Imported 2 runs");
    expect(notice.text).toContain("Foxglove");
  });

  it("cannot be submitted with no checkpoints ticked", async () => {
    const wrapper = await openWith([run()]);
    await tick(wrapper, "Clementine");
    for (const box of wrapper.findAll(".tr-step input"))
      await box.setValue(false);
    expect(importBtn(wrapper).attributes("disabled")).toBeDefined();
  });

  it("cannot be submitted with no source root registered", async () => {
    // Both ends have to be named. Without the source clause, `submit` reaches
    // its loop with no `sourceFolderId` and spends a request per run to be
    // told so - and the receipt reports each refusal against the run rather
    // than against the missing folder.
    //
    // Asserted BEFORE the flush deliberately. The watcher empties the rows and
    // the tick when the root goes away, so a tick later `chosenRuns` is empty
    // and every other clause of `canSubmit` is false too - the assertion would
    // then pass with the source clause deleted. This instant, with the folder
    // already gone from the registry and the rows still up, is the only one
    // where the clause is what answers.
    const wrapper = await openWith([run()]);
    await tick(wrapper, "Clementine");
    expect(wrapper.vm.canSubmit).toBe(true);

    useModelFoldersStore().folders = [FOLDERS[1], FOLDERS[2]];
    expect(wrapper.vm.canSubmit).toBe(false);

    await settle(wrapper);
    expect(wrapper.vm.canSubmit).toBe(false);
    expect(importRun).not.toHaveBeenCalled();
  });
});

describe("staying current without moving the ground", () => {
  it("picks up runs that appeared since the list was read", async () => {
    // The whole reason this is a view and not a dialog. A dialog was read once
    // and dismissed, so a run that finished while it was open was invisible.
    const wrapper = await openWith([run()]);
    expect(wrapper.findAll(".tr-card")).toHaveLength(1);

    listRuns.mockResolvedValue([run(), run("Foxglove")]);
    document.dispatchEvent(new Event("visibilitychange"));
    await settle(wrapper);

    expect(wrapper.findAll(".tr-card")).toHaveLength(2);
  });

  it("keeps every ticked run, and the ticked checkpoints, across a reload", async () => {
    // A reload fires on its own, so it must not discard a decision in progress.
    const wrapper = await openWith([run(), run("Foxglove")]);
    await tick(wrapper, "Clementine");
    await wrapper.findAll(".tr-step input")[0].setValue(false);

    listRuns.mockResolvedValue([run(), run("Foxglove")]);
    window.dispatchEvent(new Event("focus"));
    await settle(wrapper);

    expect(wrapper.findAll(".tr-card--checked")).toHaveLength(1);
    const boxes = wrapper.findAll(".tr-step input");
    expect(boxes[0].element.checked).toBe(false);
    expect(boxes[1].element.checked).toBe(true);
  });

  it("offers no import once a re-read of the folder fails", async () => {
    // The error hides the grid; the pill and its delete warning must not stay
    // behind it, importing runs the failed read could not confirm.
    const wrapper = await openWith([run()]);
    await tick(wrapper, "Clementine");
    expect(importBtn(wrapper)).toBeDefined();

    listRuns.mockRejectedValue(new Error("gone"));
    window.dispatchEvent(new Event("focus"));
    await settle(wrapper);

    expect(wrapper.find("[role='alert']").exists()).toBe(true);
    expect(wrapper.find(".selbar-float").exists()).toBe(false);
    expect(importBtn(wrapper)).toBeUndefined();
    expect(wrapper.find(".tr-warning").exists()).toBe(false);
  });

  it("drops only the runs that are gone, keeping the rest ticked", async () => {
    const wrapper = await openWith([run(), run("Foxglove"), run("Hazel")]);
    await tick(wrapper, "Clementine");
    await tick(wrapper, "Foxglove");

    listRuns.mockResolvedValue([run("Foxglove"), run("Hazel")]);
    document.dispatchEvent(new Event("visibilitychange"));
    await settle(wrapper);

    const checked = wrapper
      .findAll(".tr-card--checked")
      .map((c) => c.find(".tr-card-name").text());
    expect(checked).toEqual(["Foxglove"]);
  });

  // Mount, a folder change, a visibility change and a window focus each start a
  // read, and none of them cancels the last, so two are in flight whenever one
  // is slow. Ordering is not promised: the older read can answer last, and what
  // it carries is another folder's runs - or the same folder's, from before the
  // run that just finished existed.
  describe("with two reads in flight", () => {
    const SOURCE_B = {
      id: 4,
      path: "/other-runs",
      kind: "source",
      delete_after_import: false,
    };

    function deferred() {
      let resolve;
      let reject;
      const promise = new Promise((res, rej) => {
        resolve = res;
        reject = rej;
      });
      return { promise, resolve, reject };
    }

    /** Mount against folder 1 with its read held, then register folder 4. */
    async function switchSource() {
      const a = deferred();
      const b = deferred();
      listRuns.mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise);
      const store = useModelFoldersStore();
      store.folders = FOLDERS;
      store.loaded = true;
      const wrapper = mount(TrainingRuns, globalOpts);
      mounted.push(wrapper);
      await wrapper.vm.$nextTick();
      expect(listRuns).toHaveBeenNthCalledWith(1, 1);

      store.folders = [SOURCE_B, FOLDERS[1], FOLDERS[2]];
      await wrapper.vm.$nextTick();
      expect(listRuns).toHaveBeenNthCalledWith(2, 4);
      return { wrapper, a, b };
    }

    it("takes the old folder's rows down the moment the folder changes", async () => {
      // The window that makes #1019 reachable without any response ordering at
      // all: the new folder's walk takes as long as it takes, and until it
      // lands the OLD folder's cards are sitting under the NEW folder's path
      // with Import live. A tick that survives that sends the new folder's id
      // with a run name read from the old one.
      const wrapper = await openWith([run(), run("Foxglove")]);
      await tick(wrapper, "Clementine");

      let release;
      listRuns.mockReturnValue(new Promise((r) => (release = r)));
      useModelFoldersStore().folders = [SOURCE_B, FOLDERS[1], FOLDERS[2]];
      await wrapper.vm.$nextTick();

      expect(wrapper.findAll(".tr-card")).toHaveLength(0);
      expect(importBtn(wrapper)).toBeUndefined();
      expect(useTrainingRunsStore().runs).toEqual([]);
      expect(wrapper.find(".tr-loading").exists()).toBe(true);

      release([run("Hazel")]);
      await settle(wrapper);
      expect(wrapper.findAll(".tr-card-name").map((n) => n.text())).toEqual([
        "Hazel",
      ]);
    });

    it("keeps the new folder's runs when the old folder answers last", async () => {
      const { wrapper, a, b } = await switchSource();

      b.resolve([run("Foxglove")]);
      await settle(wrapper);
      a.resolve([run("Clementine")]);
      await settle(wrapper);

      expect(wrapper.findAll(".tr-card-name").map((n) => n.text())).toEqual([
        "Foxglove",
      ]);
      expect(useTrainingRunsStore().count).toBe(1);
    });

    it("does not report the current read finished when an older one ends", async () => {
      const { wrapper, a } = await switchSource();

      a.resolve([run("Clementine")]);
      await settle(wrapper);

      // Folder 4's read is still running, so the panel must still say so
      // rather than showing folder 1's grid or an empty one.
      expect(wrapper.findAll(".tr-card")).toHaveLength(0);
      expect(wrapper.find(".tr-loading").exists()).toBe(true);
    });

    it("does not show the old folder's failure against the new folder", async () => {
      const { wrapper, a, b } = await switchSource();

      b.resolve([run("Foxglove")]);
      await settle(wrapper);
      a.reject(new Error("gone"));
      await settle(wrapper);

      expect(wrapper.find('[role="alert"]').exists()).toBe(false);
      expect(wrapper.findAll(".tr-card")).toHaveLength(1);
    });

    it("imports from the folder the chosen runs were read under", async () => {
      // The batch is sequential and each request is awaited, so the registry
      // can change between two of them. Every run in the batch came out of ONE
      // listing, and both roots can hold a run of the same name - so naming
      // whichever folder is registered when its turn arrives is how run 2 gets
      // imported from a folder its row was never read from.
      const wrapper = await openWith([run(), run("Foxglove")]);
      await tick(wrapper, "Clementine");
      await tick(wrapper, "Foxglove");

      const store = useModelFoldersStore();
      importRun.mockImplementation(async () => {
        store.folders = [SOURCE_B, FOLDERS[1], FOLDERS[2]];
        return { run_name: "x", files: [] };
      });
      await importBtn(wrapper).trigger("click");
      await settle(wrapper);

      expect(importRun.mock.calls.map((c) => c[0].sourceFolderId)).toEqual([
        1, 1,
      ]);
    });

    it("drops the selection when the folder changes, rather than re-matching names", async () => {
      const wrapper = await openWith([run(), run("Foxglove")]);
      await tick(wrapper, "Clementine");
      expect(wrapper.findAll(".tr-card--checked")).toHaveLength(1);

      listRuns.mockResolvedValue([run(), run("Foxglove")]);
      useModelFoldersStore().folders = [SOURCE_B, FOLDERS[1], FOLDERS[2]];
      await settle(wrapper);

      expect(wrapper.findAll(".tr-card")).toHaveLength(2);
      expect(wrapper.findAll(".tr-card--checked")).toHaveLength(0);
    });

    it("keeps the newer listing when the same folder is read twice", async () => {
      // Two focus events, no folder change: the older read still must not win,
      // or a run that has just finished importing comes back.
      const wrapper = await openWith([run()]);
      const first = deferred();
      const second = deferred();
      listRuns
        .mockReturnValueOnce(first.promise)
        .mockReturnValueOnce(second.promise);
      window.dispatchEvent(new Event("focus"));
      document.dispatchEvent(new Event("visibilitychange"));
      await wrapper.vm.$nextTick();

      second.resolve([run("Foxglove")]);
      await settle(wrapper);
      first.resolve([run(), run("Foxglove"), run("Hazel")]);
      await settle(wrapper);

      expect(wrapper.findAll(".tr-card-name").map((n) => n.text())).toEqual([
        "Foxglove",
      ]);
    });
  });

  it("stops listening once it is left", async () => {
    // The listeners are on `document` and `window`, so an unmounted view that
    // kept them would keep fetching runs for a screen nobody is looking at.
    const wrapper = await openWith([run()]);
    wrapper.unmount();
    mounted.pop();
    listRuns.mockClear();

    document.dispatchEvent(new Event("visibilitychange"));
    window.dispatchEvent(new Event("focus"));
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(listRuns).not.toHaveBeenCalled();
  });
});

describe("the runs PixlStash trains (#2118)", () => {
  const job = (overrides = {}) => ({
    id: 7,
    uuid: "abcd1234ef",
    name: "Clementine",
    status: "running",
    step: 1000,
    total_steps: 1500,
    base_model: "Z-Image",
    run_name: "Clementine_abcd1234",
    ...overrides,
  });
  const DONE_AT = "2026-10-26T09:00:00+00:00";

  it("offers no import for a run still drawing its previews or being imported", async () => {
    // Trained, no completed_at yet: the worker still reads its folder (#2291).
    listTrainingJobs.mockResolvedValue([job({ status: "completed", completed_at: null })]);
    const wrapper = await openWith([run("Clementine_abcd1234"), run("Foxglove")]);
    const card = wrapper
      .findAll(".tr-card")
      .find((c) => c.find(".tr-card-name").text() === "Clementine");
    expect(card.find(".tr-card-chip").text()).toBe("Finishing");
    await tick(wrapper, "Foxglove");
    await card.trigger("click");
    expect(card.attributes("aria-selected")).toBe("true");
    expect(importBtn(wrapper)).toBeUndefined();
  });

  it("pulses a slot still to come only while its run trains", async () => {
    const halfDrawn = () =>
      run("Clementine_abcd1234", {
        sample_prompts: ["a", "b"],
        samples: [{ filename: "s_500_0.jpg", step: 500, index: 0 }],
      });
    listTrainingJobs.mockResolvedValue([job()]);
    let wrapper = await openWith([halfDrawn()]);
    expect(wrapper.findAll(".tr-card-blank--live")).toHaveLength(1);

    listTrainingJobs.mockResolvedValue([
      job({ status: "completed", completed_at: DONE_AT }),
    ]);
    wrapper = await openWith([halfDrawn()]);
    expect(wrapper.findAll(".tr-card-blank")).toHaveLength(1);
    expect(wrapper.findAll(".tr-card-blank--live")).toHaveLength(0);
  });

  it("picks a live run on its own, and offers no import for it", async () => {
    listTrainingJobs.mockResolvedValue([job()]);
    const wrapper = await openWith([run("Clementine_abcd1234"), run("Foxglove")]);
    const card = wrapper
      .findAll(".tr-card")
      .find((c) => c.find(".tr-card-name").text() === "Clementine");
    expect(card.find(".tr-card-chip").text()).toBe("Training");
    expect(card.text()).toContain("1,000 / 1,500 steps");

    // Live first: the grid leads with the run that is training.
    expect(wrapper.findAll(".tr-card")[0].element).toBe(card.element);

    await tick(wrapper, "Foxglove");
    await card.trigger("click");
    // Selecting the live run replaces the batch, and opens nothing.
    expect(nav.push).not.toHaveBeenCalled();
    expect(card.attributes("aria-selected")).toBe("true");
    expect(wrapper.findAll(".tr-card--checked")).toHaveLength(1);
    expect(importBtn(wrapper)).toBeUndefined();

    // A finished run picked next takes the live one's place.
    await tick(wrapper, "Foxglove");
    expect(card.attributes("aria-selected")).toBe("false");
    expect(importBtn(wrapper).text()).toBe("Import 2 checkpoints");
  });

  it("imports nothing while it cannot tell which runs are training", async () => {
    // A run still training would read as finished, and a folder set to delete
    // what it imports would then lose the run under the trainer.
    listTrainingJobs.mockRejectedValue(new Error("offline"));
    const wrapper = await openWith([run()]);
    await tick(wrapper, "Clementine");
    expect(importBtn(wrapper)).toBeUndefined();
    expect(wrapper.text()).toContain("nothing can be imported until it can");

    listTrainingJobs.mockResolvedValue([]);
    await wrapper.findAll("button").find((b) => b.text() === "Retry").trigger("click");
    await settle(wrapper);
    expect(importBtn(wrapper)).toBeDefined();
  });

  it("keeps a tick on its run when the job list lands after the folder", async () => {
    let release;
    listTrainingJobs.mockReturnValue(new Promise((r) => (release = r)));
    const wrapper = await openWith([run("Clementine_abcd1234"), run("Foxglove")]);
    await tick(wrapper, "Foxglove");
    release([job({ status: "completed", completed_at: DONE_AT, run_name: "Clementine_abcd1234" })]);
    await settle(wrapper);
    expect(useTrainingRunsStore().chosen).toEqual(["run:Foxglove"]);
    expect(importBtn(wrapper)).toBeDefined();
  });

  it("carries a queued run's tick to its card once its folder appears", async () => {
    listTrainingJobs.mockResolvedValue([job({ run_name: null })]);
    const wrapper = await openWith([]);
    await wrapper.find(".tr-card").trigger("click");
    const runsStore = useTrainingRunsStore();
    expect(runsStore.chosen).toEqual(["job:abcd1234ef"]);

    listRuns.mockResolvedValue([run("Clementine_abcd1234")]);
    listTrainingJobs.mockResolvedValue([job()]);
    await runsStore.reload();
    await settle(wrapper);
    expect(runsStore.chosen).toEqual(["run:Clementine_abcd1234"]);
    expect(wrapper.findAll(".tr-card")).toHaveLength(1);
  });

  it("enters the cards at the near end from the New tile", async () => {
    const wrapper = await openWith([run(), run("Foxglove"), run("Hazel")], FOLDERS);
    const cards = wrapper.findAll(".tr-card");
    // The cursor sits on the middle card, as if it was focused last; a step
    // from it would land on a neighbour, never on the near end.
    const tile = wrapper.find("[data-testid='tr-new-run']");
    await cards[1].trigger("focus");
    await tile.trigger("keydown", { key: "ArrowDown" });
    expect(cards[0].attributes("tabindex")).toBe("0");
    await cards[1].trigger("focus");
    await tile.trigger("keydown", { key: "ArrowUp" });
    expect(cards[2].attributes("tabindex")).toBe("0");
  });

  it("gives a queued run a card before it has a folder", async () => {
    listTrainingJobs.mockResolvedValue([
      job({ status: "queued", step: 0, run_name: null }),
      job({ uuid: "old", status: "completed", completed_at: DONE_AT, run_name: null }),
    ]);
    const wrapper = await openWith([]);
    const cards = wrapper.findAll(".tr-card");
    expect(cards).toHaveLength(1);
    expect(cards[0].text()).toContain("Waiting for the GPU");
    await cards[0].trigger("click");
    expect(cards[0].attributes("aria-selected")).toBe("true");
    expect(useTrainingRunsStore().chosenCards[0].job.uuid).toBe("abcd1234ef");
  });

  it("says a queued run whose memory is being checked is checking, not waiting", async () => {
    listTrainingJobs.mockResolvedValue([job({ status: "queued", step: 0, phase: "checking" })]);
    const wrapper = await openWith([]);
    const card = wrapper.find(".tr-card");
    expect(card.text()).toContain("Checking memory and speed");
    expect(card.text()).not.toContain("Waiting for the GPU");
  });

  it("draws the run's page for ?run=, and says so when it is not here", async () => {
    listTrainingJobs.mockResolvedValue([job()]);
    nav.route.query = { run: "abcd1234ef" };
    const wrapper = await openWith([run("Clementine_abcd1234")]);
    expect(wrapper.find(".live-stub").text()).toBe("7");
    expect(wrapper.find(".tr-grid").exists()).toBe(false);

    nav.route.query = { run: "somebody-elses" };
    await settle(wrapper);
    expect(wrapper.find(".live-stub").exists()).toBe(false);
    expect(wrapper.text()).toContain("That training run is not in this library.");
  });

  it("does not call a run missing when the job list could not be read", async () => {
    listTrainingJobs.mockRejectedValue(new Error("offline"));
    nav.route.query = { run: "abcd1234ef" };
    const wrapper = await openWith([]);
    expect(wrapper.text()).toContain("Could not read the training runs.");
    expect(wrapper.text()).not.toContain("not in this library");
  });

  const cardNamed = (wrapper, name) =>
    wrapper
      .findAll(".tr-card")
      .find((c) => c.find(".tr-card-name").text() === name);

  it("opens a run it trained on a double-click, and only selects on the first click", async () => {
    listTrainingJobs.mockResolvedValue([job()]);
    const wrapper = await openWith([run("Clementine_abcd1234")]);
    const card = cardNamed(wrapper, "Clementine");
    // A real double-click: two clicks, the second with `detail: 2`, then dblclick.
    for (const detail of [1, 2]) {
      card.element.dispatchEvent(new MouseEvent("click", { detail, bubbles: true }));
    }
    await card.trigger("dblclick");
    expect(nav.push).toHaveBeenCalledWith({
      name: "models-runs",
      query: { run: "abcd1234ef" },
    });
    expect(card.attributes("aria-selected")).toBe("true");
  });

  it("keeps an already-selected card selected when it is double-clicked open", async () => {
    listTrainingJobs.mockResolvedValue([job()]);
    const wrapper = await openWith([run("Clementine_abcd1234")]);
    const card = cardNamed(wrapper, "Clementine");
    await card.trigger("click");
    for (const detail of [1, 2]) {
      card.element.dispatchEvent(new MouseEvent("click", { detail, bubbles: true }));
    }
    await card.trigger("dblclick");
    expect(card.attributes("aria-selected")).toBe("true");
    expect(nav.push).toHaveBeenCalledTimes(1);
  });

  it("acts on the job as it is now, not as it was when the menu opened", async () => {
    listTrainingJobs.mockResolvedValue([job()]);
    const wrapper = await openWith([run("Clementine_abcd1234")]);
    await cardNamed(wrapper, "Clementine").trigger("contextmenu");
    expect(wrapper.find("[data-testid='tr-menu-stop']").exists()).toBe(true);
    listTrainingJobs.mockResolvedValue([job({ status: "stopping" })]);
    await useTrainingRunsStore().loadJobs();
    await settle(wrapper);
    expect(wrapper.find("[data-testid='tr-menu-stop']").exists()).toBe(false);
  });

  it("opens a run trained elsewhere from its folder", async () => {
    const wrapper = await openWith([run("Foxglove")]);
    await cardNamed(wrapper, "Foxglove").trigger("dblclick");
    expect(nav.push).toHaveBeenCalledWith({
      name: "models-runs",
      query: { "folder-run": "Foxglove" },
    });
    await cardNamed(wrapper, "Foxglove").trigger("contextmenu");
    expect(wrapper.find("[data-testid='tr-menu-open']").exists()).toBe(true);
  });

  it("draws a folder run's page for ?folder-run=, and says so when it is not there", async () => {
    nav.route.query = { "folder-run": "Foxglove" };
    const wrapper = await openWith([run("Foxglove")]);
    expect(wrapper.find(".live-stub").text()).toBe("1/Foxglove");
    expect(wrapper.find(".tr-grid").exists()).toBe(false);

    nav.route.query = { "folder-run": "Gone" };
    await settle(wrapper);
    expect(wrapper.find(".live-stub").exists()).toBe(false);
    expect(wrapper.text()).toContain("That run is not in the training folder.");
  });

  it("does not call a folder run trained elsewhere when the job list could not be read", async () => {
    listTrainingJobs.mockRejectedValue(new Error("offline"));
    nav.route.query = { "folder-run": "Foxglove" };
    const wrapper = await openWith([run("Foxglove")]);
    expect(wrapper.find(".live-stub").exists()).toBe(false);
    expect(wrapper.text()).toContain("Could not read the training runs.");
  });

  it("opens the job's own page when ?folder-run= names a run PixlStash trained", async () => {
    listTrainingJobs.mockResolvedValue([job()]);
    nav.route.query = { "folder-run": "Clementine_abcd1234" };
    const wrapper = await openWith([run("Clementine_abcd1234")]);
    expect(wrapper.find(".live-stub").text()).toBe("7");
  });

  it("draws no check disc on a selected card", async () => {
    const wrapper = await openWith([run("Foxglove")]);
    const card = await tick(wrapper, "Foxglove");
    expect(card.classes()).toContain("tr-card--checked");
    expect(card.find(".tr-card-check").exists()).toBe(false);
  });

  it("selects a right-clicked card and offers to open it from the menu", async () => {
    listTrainingJobs.mockResolvedValue([job()]);
    const wrapper = await openWith([run("Clementine_abcd1234"), run("Foxglove")]);
    await tick(wrapper, "Foxglove");
    const card = cardNamed(wrapper, "Clementine");
    await card.trigger("contextmenu");
    expect(useTrainingRunsStore().chosen).toEqual(["run:Clementine_abcd1234"]);
    await wrapper.find("[data-testid='tr-menu-open']").trigger("click");
    expect(nav.push).toHaveBeenCalledWith({
      name: "models-runs",
      query: { run: "abcd1234ef" },
    });
  });

  it("goes to the model a run put on the shelf, its stack's cover", async () => {
    listTrainingJobs.mockResolvedValue([
      job({ status: "completed", completed_at: DONE_AT, model_ids: [12, 11] }),
    ]);
    const wrapper = await openWith([run("Clementine_abcd1234"), run("Foxglove")]);
    await cardNamed(wrapper, "Clementine").trigger("contextmenu");
    await wrapper.find("[data-testid='tr-menu-model']").trigger("click");
    expect(nav.push).toHaveBeenCalledWith({
      name: "models",
      query: { model: "12" },
    });
  });

  it("offers no Go to model for a run with nothing on the shelf", async () => {
    listTrainingJobs.mockResolvedValue([
      job({ status: "completed", completed_at: DONE_AT, model_ids: [] }),
    ]);
    const wrapper = await openWith([run("Clementine_abcd1234"), run("Foxglove")]);
    await cardNamed(wrapper, "Clementine").trigger("contextmenu");
    expect(wrapper.find("[data-testid='tr-menu-open']").exists()).toBe(true);
    expect(wrapper.find("[data-testid='tr-menu-model']").exists()).toBe(false);
    // Nor for one trained elsewhere: only a job knows its models.
    await cardNamed(wrapper, "Foxglove").trigger("contextmenu");
    expect(wrapper.find("[data-testid='tr-menu-open']").exists()).toBe(true);
    expect(wrapper.find("[data-testid='tr-menu-model']").exists()).toBe(false);
  });

  it("keeps the batch when the right-clicked card is already in it", async () => {
    const wrapper = await openWith([run("Clementine"), run("Foxglove")]);
    await tick(wrapper, "Clementine");
    await tick(wrapper, "Foxglove");
    await cardNamed(wrapper, "Foxglove").trigger("contextmenu");
    expect(useTrainingRunsStore().chosen).toEqual([
      "run:Clementine",
      "run:Foxglove",
    ]);
    expect(wrapper.find("[data-testid='tr-menu-import']").text()).toBe(
      "Import 2 runs · 4 checkpoints",
    );
  });

  it("stops a training run from the menu, after asking", async () => {
    listTrainingJobs.mockResolvedValue([job()]);
    cancelTrainingJob.mockResolvedValue({});
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    try {
      const wrapper = await openWith([run("Clementine_abcd1234")]);
      await cardNamed(wrapper, "Clementine").trigger("contextmenu");
      await wrapper.find("[data-testid='tr-menu-stop']").trigger("click");
      await settle(wrapper);
      expect(confirm).toHaveBeenCalled();
      expect(cancelTrainingJob).toHaveBeenCalledWith(7);
    } finally {
      confirm.mockRestore();
    }
  });

  it("offers no Stop for a trained run still finishing", async () => {
    listTrainingJobs.mockResolvedValue([job({ status: "completed", completed_at: null })]);
    const wrapper = await openWith([run("Clementine_abcd1234")]);
    await cardNamed(wrapper, "Clementine").trigger("contextmenu");
    expect(wrapper.find("[data-testid='tr-menu-stop']").exists()).toBe(false);
    expect(wrapper.find("[data-testid='tr-menu-open']").exists()).toBe(true);
  });
});

describe("the closed Models rail's handle", () => {
  // The nudge every other inspector takes (visual-language "Closed
  // inspector"): a NEW pick bounces the handle and flashes the toolbar glyph;
  // re-picking what is picked, or clearing it, is not news.
  it("names the pick and nudges only on a new one", async () => {
    const sidebar = useSidebarStore();
    sidebar.modelsRailOpen = false;
    const wrapper = await openWith([run(), run("Foxglove")]);
    const handle = () => wrapper.find("[data-testid='runs-rail-handle']");
    const before = sidebar.inspectorNudge;

    await tick(wrapper, "Clementine", {});
    expect(sidebar.inspectorNudge).toBe(before + 1);
    expect(handle().text()).toContain("Clementine");

    await tick(wrapper, "Clementine", {});
    expect(sidebar.inspectorNudge).toBe(before + 1);

    await tick(wrapper, "Foxglove");
    expect(sidebar.inspectorNudge).toBe(before + 2);
    expect(handle().text()).toContain("2 runs");

    // A reload that drops a picked run narrows the pick: not news either.
    listRuns.mockResolvedValue([run()]);
    await useTrainingRunsStore().reload();
    await settle(wrapper);
    expect(chosenNow()).toEqual(["run:Clementine"]);
    expect(sidebar.inspectorNudge).toBe(before + 2);

    useTrainingRunsStore().clearSelection();
    await wrapper.vm.$nextTick();
    expect(sidebar.inspectorNudge).toBe(before + 2);

    sidebar.modelsRailOpen = true;
    await wrapper.vm.$nextTick();
    expect(handle().exists()).toBe(false);
  });
});

describe("deleting runs", () => {
  const confirmSpy = () => vi.spyOn(window, "confirm");
  const cardNamed = (wrapper, name) =>
    wrapper
      .findAll(".tr-card")
      .find((c) => c.find(".tr-card-name").text() === name);
  const del = (wrapper, key = "Delete") =>
    wrapper.find(".tr-card--checked").trigger("keydown", { key });

  beforeEach(() => {
    trashRun.mockReset();
    trashRun.mockResolvedValue({ run_name: "x", trash_name: "Trash" });
    deleteTrainingJob.mockReset();
    deleteTrainingJob.mockResolvedValue({});
  });

  afterEach(() => vi.restoreAllMocks());

  it("trashes each picked run in turn on Delete, after asking", async () => {
    const ask = confirmSpy().mockReturnValue(true);
    let inFlight = 0;
    trashRun.mockImplementation(async () => {
      inFlight += 1;
      expect(inFlight).toBe(1);
      await new Promise((resolve) => setTimeout(resolve, 0));
      inFlight -= 1;
      return {};
    });
    const wrapper = await openWith([run(), run("Foxglove")]);
    await tick(wrapper, "Clementine");
    await tick(wrapper, "Foxglove");
    listRuns.mockResolvedValue([]);
    await del(wrapper);
    await settle(wrapper);
    await settle(wrapper);
    expect(ask).toHaveBeenCalledTimes(1);
    expect(ask.mock.calls[0][0]).toContain("2 training runs go");
    expect(ask.mock.calls[0][0]).toContain("Checkpoints already imported stay");
    expect(trashRun.mock.calls.map((c) => c[1]).sort()).toEqual([
      "Clementine",
      "Foxglove",
    ]);
    expect(trashRun.mock.calls[0][0]).toBe(1);
    // No job trained either of them, so there is no record to remove.
    expect(deleteTrainingJob).not.toHaveBeenCalled();
    expect(useNoticeStore().notices.at(-1).text).toBe("Cleared 2 runs.");
    expect(wrapper.findAll(".tr-card")).toHaveLength(0);
  });

  it("names a single run in the question, and takes Backspace too", async () => {
    const ask = confirmSpy().mockReturnValue(false);
    const wrapper = await openWith([run()]);
    await tick(wrapper, "Clementine");
    await del(wrapper, "Backspace");
    expect(ask.mock.calls[0][0]).toContain('"Clementine" goes to your');
  });

  it("does not delete on Backspace from a control inside a card", async () => {
    const ask = confirmSpy().mockReturnValue(true);
    listTrainingJobs.mockResolvedValue([
      {
        id: 9,
        uuid: "u1",
        name: "Clementine",
        status: "error",
        run_name: null,
        created_at: "2026-10-01T00:00:00Z",
      },
    ]);
    const wrapper = await openWith([]);
    await tick(wrapper, "Clementine");
    await wrapper
      .find("[data-testid='tr-card-retry']")
      .trigger("keydown", { key: "Backspace" });
    expect(ask).not.toHaveBeenCalled();
  });

  it("deletes nothing when the question is declined", async () => {
    confirmSpy().mockReturnValue(false);
    const wrapper = await openWith([run()]);
    await tick(wrapper, "Clementine");
    await del(wrapper);
    await settle(wrapper);
    expect(trashRun).not.toHaveBeenCalled();
  });

  it("offers Delete in the card menu and on the pill", async () => {
    confirmSpy().mockReturnValue(true);
    const wrapper = await openWith([run()]);
    await cardNamed(wrapper, "Clementine").trigger("contextmenu");
    const item = wrapper.find("[data-testid='tr-menu-delete']");
    expect(item.text()).toContain("Delete run");
    expect(wrapper.find("[data-testid='tr-pill-delete']").exists()).toBe(true);
    await item.trigger("click");
    await settle(wrapper);
    expect(trashRun).toHaveBeenCalledWith(1, "Clementine", {
      permanent: false,
    });
  });

  it("removes the job a run was trained with, after its folder", async () => {
    confirmSpy().mockReturnValue(true);
    listTrainingJobs.mockResolvedValue([
      {
        id: 7,
        uuid: "abcd1234ef",
        name: "Clementine",
        status: "completed",
        completed_at: "2026-10-26T09:00:00+00:00",
        run_name: "Clementine_abcd1234",
      },
    ]);
    const order = [];
    trashRun.mockImplementation(async () => order.push("trash"));
    deleteTrainingJob.mockImplementation(async () => order.push("job"));
    const wrapper = await openWith([run("Clementine_abcd1234")]);
    await tick(wrapper, "Clementine");
    await del(wrapper);
    await settle(wrapper);
    expect(trashRun).toHaveBeenCalledWith(1, "Clementine_abcd1234", {
      permanent: false,
    });
    expect(deleteTrainingJob).toHaveBeenCalledWith(7);
    expect(order).toEqual(["trash", "job"]);
  });

  it("keeps the job when its folder would not go", async () => {
    confirmSpy().mockReturnValue(true);
    listTrainingJobs.mockResolvedValue([
      {
        id: 7,
        uuid: "abcd1234ef",
        name: "Clementine",
        status: "error",
        run_name: "Clementine_abcd1234",
        started_at: "2026-10-26T08:00:00+00:00",
      },
    ]);
    trashRun.mockRejectedValue({
      response: { status: 409, data: { detail: "An import is using it" } },
    });
    const wrapper = await openWith([run("Clementine_abcd1234")]);
    await tick(wrapper, "Clementine");
    await del(wrapper);
    await settle(wrapper);
    expect(deleteTrainingJob).not.toHaveBeenCalled();
    const notice = useNoticeStore().notices.at(-1);
    expect(notice.level).toBe("warning");
    expect(notice.text).toContain("An import is using it");
  });

  it("offers runs the trash did not take for a permanent delete, once", async () => {
    const job = (id, name) => ({
      id,
      uuid: `abcd123${id}ef`,
      name,
      status: "completed",
      completed_at: "2026-10-26T09:00:00+00:00",
      run_name: `${name}_abcd123${id}`,
    });
    listTrainingJobs.mockResolvedValue([job(7, "Clementine"), job(8, "Olive")]);
    trashRun.mockImplementation(async (folder, name, { permanent }) => {
      if (permanent) return;
      throw {
        response: {
          status: 409,
          data: { detail: { code: "trash_unavailable", message: "No trash." } },
        },
      };
    });
    const ask = confirmSpy();
    const wrapper = await openWith([
      run("Clementine_abcd1237"),
      run("Olive_abcd1238"),
    ]);
    await tick(wrapper, "Clementine");
    await tick(wrapper, "Olive");

    // Kept: the delete was agreed to, the permanent one was not.
    ask.mockReturnValueOnce(true).mockReturnValueOnce(false);
    await del(wrapper);
    await settle(wrapper);
    expect(ask).toHaveBeenCalledTimes(2);
    expect(ask.mock.calls[1][0]).toContain("2 training runs");
    expect(trashRun.mock.calls.some(([, , o]) => o.permanent)).toBe(false);
    expect(deleteTrainingJob).not.toHaveBeenCalled();
    expect(useNoticeStore().notices).toEqual([]);

    trashRun.mockClear();
    ask.mockReturnValue(true);
    await del(wrapper);
    await settle(wrapper);
    expect(
      trashRun.mock.calls.filter(([, , o]) => o.permanent).map(([, name]) => name),
    ).toEqual(["Clementine_abcd1237", "Olive_abcd1238"]);
    expect(deleteTrainingJob.mock.calls.map(([id]) => id)).toEqual([7, 8]);
    expect(useNoticeStore().notices.at(-1).text).toBe("Cleared 2 runs.");
  });

  it("deletes only the record of a run that never made a folder", async () => {
    confirmSpy().mockReturnValue(true);
    listTrainingJobs.mockResolvedValue([
      {
        id: 9,
        uuid: "u1",
        name: "Clementine",
        status: "error",
        run_name: null,
        created_at: "2026-10-01T00:00:00Z",
      },
    ]);
    const wrapper = await openWith([]);
    await tick(wrapper, "Clementine");
    // The pill is up for it although there is nothing to import.
    expect(wrapper.find(".selbar").exists()).toBe(true);
    expect(importBtn(wrapper)).toBeUndefined();
    await del(wrapper);
    await settle(wrapper);
    expect(trashRun).not.toHaveBeenCalled();
    expect(deleteTrainingJob).toHaveBeenCalledWith(9);
  });

  it("never offers to delete a run that is training", async () => {
    const ask = confirmSpy().mockReturnValue(true);
    listTrainingJobs.mockResolvedValue([
      {
        id: 7,
        uuid: "abcd1234ef",
        name: "Clementine",
        status: "running",
        run_name: "Clementine_abcd1234",
      },
    ]);
    const wrapper = await openWith([run("Clementine_abcd1234")]);
    await cardNamed(wrapper, "Clementine").trigger("contextmenu");
    expect(wrapper.find("[data-testid='tr-menu-delete']").exists()).toBe(false);
    expect(wrapper.find(".selbar").exists()).toBe(false);
    await del(wrapper);
    await settle(wrapper);
    expect(ask).not.toHaveBeenCalled();
    expect(trashRun).not.toHaveBeenCalled();
  });
});
