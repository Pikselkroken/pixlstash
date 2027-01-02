// One training run's page (#2118): the step axis, the cells filling in, the
// cover, and the figures that say where they came from.

import { describe, it, expect, afterEach, beforeEach, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";

vi.mock("vuetify/components", async (importOriginal) => ({
  ...(await importOriginal()),
  VTooltip: {
    name: "VTooltip",
    setup:
      (_p, { slots }) =>
      () =>
        slots.activator?.({ props: {} }),
  },
}));

const getTrainingJobLive = vi.fn();
const setTrainingJobCover = vi.fn();
const cancelTrainingJob = vi.fn();
const quitComfyuiForTrainingJob = vi.fn();
vi.mock("../../api/training", () => ({
  getTrainingJobLive: (...args) => getTrainingJobLive(...args),
  setTrainingJobCover: (...args) => setTrainingJobCover(...args),
  cancelTrainingJob: (...args) => cancelTrainingJob(...args),
  quitComfyuiForTrainingJob: (...args) => quitComfyuiForTrainingJob(...args),
}));
const copyText = vi.fn();
vi.mock("../../utils/clipboard", () => ({
  copyText: (...args) => copyText(...args),
}));
vi.mock("../../api/modelImports", () => ({
  runSampleUrl: (folderId, runName, filename) =>
    `/samples/${folderId}/${runName}/${filename}`,
}));


import TrainingRunLive from "./TrainingRunLive.vue";
import { useSidebarStore } from "../../stores/useSidebarStore";
import { useNoticeStore } from "../../stores/useNoticeStore";

const stubs = {
  "v-icon": true,
  // The run bar's Train longer menu: its activator inline, its panel unopened.
  "v-menu": {
    props: ["modelValue"],
    template: "<div><slot name='activator' :props='{}' /><slot v-if='modelValue' /></div>",
  },
  LoraLossChart: { template: "<div class='chart-stub' />" },
  AppBarButton: {
    props: ["ariaLabel"],
    template: "<button :aria-label='ariaLabel'><slot /></button>",
  },
  AppButton: {
    props: ["disabled", "loading", "variant"],
    template: "<button class='app-btn' :disabled='disabled'><slot /></button>",
  },
  TrainingSampleDialog: {
    props: ["sample"],
    template: "<div class='tsd-stub' :data-sample='JSON.stringify(sample)' />",
  },
};

const cells = (states) =>
  states.map((state, i) => ({
    state,
    filename: state === "sample" ? `s_${i}.jpg` : null,
  }));

function payload(overrides = {}) {
  return {
    id: 7,
    uuid: "abcd",
    name: "ohwx-portrait-v2",
    status: "running",
    phase: "previews",
    previews: { drawing: 2, total: 2 },
    previews_deferred: false,
    step: 1000,
    total_steps: 1500,
    set_id: null,
    character_id: null,
    trigger_word: "ohwx",
    phases: [
      { phase: "waiting_gpu", seconds: 30 },
      { phase: "loading", seconds: 125 },
      { phase: "training", seconds: 600 },
    ],
    columns: [0, 250, 500, 750, 1000, 1250, 1500],
    rows: [
      {
        index: 0,
        prompt: "photo of ohwx woman",
        with_trigger: true,
        cells: cells(["sample", "sample", "sample", "sample", "sample", "future", "future"]),
      },
      {
        index: 1,
        prompt: "photo of a woman",
        with_trigger: false,
        cells: cells(["sample", "sample", "sample", "sample", "drawing", "future", "future"]),
      },
    ],
    run_folder: { folder_id: 3, run_name: "ohwx_abcd" },
    imported: false,
    coverable: [750, 1000, 1500],
    cover_step: 750,
    loss_curve: [],
    dataset_picture_ids: [1, 2, 3],
    streamed: null,
    speed: { seconds_per_step: 1.9, remaining_low_s: 960, remaining_high_s: 1260 },
    telemetry: {
      gpu: { total_mb: 24576, used_mb: 21811, ours_mb: null },
      ram: { total_mb: null, used_mb: null, ours_mb: null },
      need: { vram_mb: 16000, ram_mb: 16000 },
      paging: false,
    },
    waiting: null,
    finished_while_closed: null,
    error: null,
    created_at: "2026-10-26T01:00:00+00:00",
    started_at: "2026-10-26T01:00:30+00:00",
    completed_at: null,
    ...overrides,
  };
}

const mounted = [];
async function open(body, overrides = {}) {
  getTrainingJobLive.mockResolvedValue(body);
  const wrapper = mount(TrainingRunLive, {
    props: { jobId: 7 },
    global: { stubs: { ...stubs, ...overrides } },
  });
  mounted.push(wrapper);
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  setActivePinia(createPinia());
  getTrainingJobLive.mockReset();
  setTrainingJobCover.mockReset();
  cancelTrainingJob.mockReset();
  copyText.mockReset();
});

afterEach(() => {
  while (mounted.length) mounted.pop().unmount();
  vi.restoreAllMocks();
});

describe("TrainingRunLive", () => {
  it("draws the run on one step axis as it trains", async () => {
    const wrapper = await open(payload());
    expect(getTrainingJobLive).toHaveBeenCalledWith(7);
    expect(wrapper.find(".trl-status").text()).toContain("Training 1,000 / 1,500");
    expect(wrapper.find(".trl-status").text()).toContain("Generating previews 2 of 2");
    expect(wrapper.find(".trl-setup").text()).toContain("Started training after 2:35");
    // The end phases sit under it in the label column, not in a column of
    // their own after the last step.
    expect(
      wrapper.findAll(".trl-lab--setup .trl-endph span").map((s) => s.text()),
    ).toEqual(["Saving", "Importing to the shelf"]);
    expect(wrapper.findAll(".trl-board > .trl-endph")).toHaveLength(0);
    // Scrolled sideways, Step 0 takes the set-up line's slot; the end phases stay.
    expect(wrapper.find('[data-testid="trl-to-start"]').exists()).toBe(false);
    const scroller = wrapper.find(".trl-scroll");
    scroller.element.scrollLeft = 40;
    await scroller.trigger("scroll");
    const slot = wrapper.find(".trl-setup-slot");
    expect(slot.find('[data-testid="trl-to-start"]').exists()).toBe(true);
    expect(slot.find(".trl-setup").exists()).toBe(false);
    expect(wrapper.findAll(".trl-lab--setup .trl-endph span")).toHaveLength(2);
    expect(wrapper.findAll(".trl-stepn").map((n) => n.text())).toEqual([
      "Step 0", "250", "500", "750", "1,000", "1,250", "1,500",
    ]);
    // The groups, the trigger word drawn as a token.
    const groups = wrapper.findAll(".trl-gline").map((g) => g.text());
    expect(groups[0]).toContain("With the trigger word");
    expect(groups[1]).toContain("Without it");
    expect(groups[1]).toContain("should change little from step 0");
    expect(wrapper.find(".trl-trig").text()).toBe("ohwx");
    // Samples point at the run folder; the one being drawn spins.
    const img = wrapper.find("img.trl-cell");
    expect(img.attributes("src")).toBe("/samples/3/ohwx_abcd/s_0.jpg");
    expect(wrapper.find(".trl-cell--gen").text()).toContain("2 of 2");
    expect(wrapper.findAll(".trl-cell--future")).toHaveLength(4);
    // The cover is the chosen column; a kept checkpoint offers itself, except
    // the one whose previews are being drawn, which says so instead.
    expect(wrapper.findAll(".trl-step")[3].text()).toContain("Cover");
    expect(wrapper.findAll(".trl-use").map((b) => b.text())).toEqual([
      "Use this step",
    ]);
  });

  it("says what it trains on in the bar: the base model's tile and name", async () => {
    const wrapper = await open(
      payload({ base_model: "black-forest-labs/FLUX.1-dev", base_tile: { label: "FLUX.1 Dev", mark: ["Dev", "1"], mark_tab: null, mark_colors: ["#484c53"], mark_icon: "flux", mark_letters: null, mark_band: true } }),
    );
    const base = wrapper.find("[data-testid='trl-base']");
    expect(base.text()).toContain("FLUX.1 Dev");
    expect(base.find(".mmark-named--release img").exists()).toBe(true);
    // Unknown to the table: the trainer's id, last segment, on a generated mark.
    const plain = await open(payload({ base_model: "someone/my-base/", base_tile: null }));
    expect(plain.find("[data-testid='trl-base']").text()).toContain("my-base");
    expect(plain.find("[data-testid='trl-base'] .mmark-initials").exists()).toBe(true);
    const none = await open(payload({ base_model: null }));
    expect(none.find("[data-testid='trl-base']").exists()).toBe(false);
  });

  it("opens a sample full size on a click", async () => {
    const wrapper = await open(payload());
    const sample = () => JSON.parse(wrapper.find(".tsd-stub").attributes("data-sample"));
    expect(sample()).toBe(null);
    // The second row's third cell: step 500 of "photo of a woman".
    const cell = wrapper.findAll("img.trl-cell")[7];
    expect(cell.attributes("src")).toBe("/samples/3/ohwx_abcd/s_2.jpg");
    await cell.trigger("click");
    expect(sample()).toEqual({
      src: "/samples/3/ohwx_abcd/s_2.jpg",
      step: 500,
      prompt: "photo of a woman",
    });
  });

  it("draws a video model's clip previews as video, and opens one on a click", async () => {
    const base = payload();
    const clips = {
      ...base,
      rows: base.rows.map((row) => ({
        ...row,
        cells: row.cells.map((c) => (c.filename ? { ...c, filename: c.filename.replace(".jpg", ".mp4") } : c)),
      })),
    };
    const wrapper = await open(clips);
    expect(wrapper.find("img.trl-cell").exists()).toBe(false);
    const cell = wrapper.findAll("video.trl-cell")[7];
    expect(cell.attributes("src")).toBe("/samples/3/ohwx_abcd/s_2.mp4#t=0.1");
    await cell.trigger("click");
    expect(JSON.parse(wrapper.find(".tsd-stub").attributes("data-sample")).src).toBe(
      "/samples/3/ohwx_abcd/s_2.mp4",
    );
  });

  it("labels every figure, and an unreadable one is Unknown, never 0", async () => {
    const wrapper = await open(payload());
    const bar = wrapper.find(".trl-statusbar").text();
    expect(bar).toContain("21.3 / 24.0 GB");
    expect(bar).toContain("1.9 s");
    expect(bar).toContain("16–21 min");
    expect(bar).toMatch(/RAM\s*Unknown\s*Not measured/);
    expect(bar).not.toMatch(/(^|[^\d.])0(\.0)? GB/);
    expect(wrapper.findAll(".trl-prov--estimated")).toHaveLength(1);
  });

  it("says the loss stopped being finite, as the rail does, once the newest steps' was not", async () => {
    const wrapper = await open(
      payload({
        loss_curve: [
          { step: 10, loss: 0.2 },
          { step: 20, loss: null, non_finite: true },
          { step: 30, loss: null, non_finite: true },
        ],
      }),
      // The real chart: the headline says what the chart works out.
      { LoraLossChart: false, Tooltip: true },
    );
    expect(wrapper.find(".trl-loss").text()).toMatch(
      /^Not finite\s*since step 20\s*Measured$/,
    );
    // The whole "Not finite since step N" is in the error colour, as on the rail.
    const since = wrapper
      .findAll(".trl-loss span")
      .find((span) => span.text() === "since step 20");
    expect(since.classes()).toContain("trl-nonfinite");
  });

  it("makes a column the cover", async () => {
    setTrainingJobCover.mockResolvedValue({ cover_step: 1500, applied: false });
    const wrapper = await open(payload());
    getTrainingJobLive.mockResolvedValue(payload({ cover_step: 1500 }));
    await wrapper.find(".trl-use").trigger("click");
    await flushPromises();
    expect(setTrainingJobCover).toHaveBeenCalledWith(7, 1500);
    expect(wrapper.findAll(".trl-step")[6].text()).toContain("Cover");
    expect(wrapper.findAll(".trl-step")[3].text()).not.toContain("Cover");
  });

  it("says a failure once, as one sentence, with the trainer's text behind it", async () => {
    const sentence = "Ran out of GPU memory at step 500: it needed 5.06 GiB more.";
    const report = "torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 5.06 GiB";
    copyText.mockResolvedValue(true);
    const wrapper = await open(
      payload({
        status: "error",
        phase: null,
        previews: null,
        step: 500,
        error: sentence,
        report,
        rows: [
          {
            index: 0,
            prompt: "photo of ohwx woman",
            with_trigger: true,
            cells: cells(["sample", "sample", "missing", "missing", "missing", "missing", "missing"]),
          },
        ],
      }),
    );
    const notice = wrapper.find(".trl-notice");
    expect(notice.find("b").text()).toBe(sentence);
    expect(wrapper.find('[data-testid="trl-full"]').exists()).toBe(false);
    await wrapper.find('[data-testid="trl-full-toggle"]').trigger("click");
    expect(wrapper.find('[data-testid="trl-full"]').text()).toBe(report);
    await wrapper.find('[data-testid="trl-full-copy"]').trigger("click");
    await flushPromises();
    expect(copyText).toHaveBeenCalledWith(report);

    // The step it broke at says so; the steps it never reached stay quiet.
    expect(wrapper.findAll(".trl-step")[2].text()).toContain("failed here");
    const empty = wrapper.findAll(".trl-cell--future").map((c) => c.text());
    expect(empty).toEqual(["not drawn", "", "", "", ""]);
    // The trained-on pictures are the rail's, and the end of the track is
    // somewhere a failed run never gets to.
    expect(wrapper.find("[aria-label='Training pictures']").exists()).toBe(false);
    expect(wrapper.find(".trl-endph").exists()).toBe(false);
  });

  it("puts 'failed here' past a step it finished drawing", async () => {
    const wrapper = await open(
      payload({
        status: "error",
        phase: null,
        previews: null,
        step: 500,
        error: "Training failed.",
        rows: [
          {
            index: 0,
            prompt: "photo of ohwx woman",
            with_trigger: true,
            cells: cells(["sample", "sample", "sample", "missing", "missing", "missing", "missing"]),
          },
        ],
      }),
    );
    const steps = wrapper.findAll(".trl-step");
    expect(steps[2].text()).not.toContain("failed here");
    expect(steps[3].text()).toContain("failed here");
  });

  it("offers no full message when the trainer said nothing more", async () => {
    const wrapper = await open(
      payload({ status: "error", phase: null, previews: null, error: "Training failed.", report: null }),
    );
    expect(wrapper.find(".trl-notice b").text()).toBe("Training failed.");
    expect(wrapper.find('[data-testid="trl-full-toggle"]').exists()).toBe(false);
  });

  it("says when the machine is short of RAM to start", async () => {
    const wrapper = await open(
      payload({
        status: "queued",
        phase: "waiting_gpu",
        step: 0,
        phases: [{ phase: "waiting_gpu", seconds: 12 }],
        waiting: { code: "ram", text: "Needs 15.6 GB of RAM; 9.8 GB is free." },
        telemetry: {
          gpu: { total_mb: 24576, used_mb: 1500, ours_mb: null },
          ram: { total_mb: 65536, used_mb: 55500, ours_mb: null },
          need: { vram_mb: 16000, ram_mb: 16000 },
          paging: false,
        },
      }),
    );
    expect(wrapper.find(".trl-notice--err").text()).toContain(
      "Not enough system RAM to start.",
    );
    expect(wrapper.find(".trl-statusbar").text()).toContain("needs 15.6 GB, 9.8 GB free");
    expect(wrapper.find(".trl-status").text()).toContain("Waiting for the GPU");
    expect(wrapper.find(".app-btn").text()).toBe("Stop training");
  });

  it("says a run finished while PixlStash was closed, and stops asking", async () => {
    vi.useFakeTimers();
    try {
      const wrapper = await open(
        payload({
          status: "completed",
          phase: null,
          previews: null,
          step: 1500,
          imported: true,
          completed_at: "2026-10-26T09:00:00+00:00",
          finished_while_closed: { at: "2026-10-26T03:12:00+00:00" },
          speed: { seconds_per_step: 1.9, remaining_low_s: null, remaining_high_s: null },
        }),
      );
      expect(wrapper.find(".trl-notice--ok").text()).toContain(
        "Finished while PixlStash was closed",
      );
      // Nothing to stop: the bar's one button trains it longer.
      expect(wrapper.findAll(".app-btn").map((b) => b.text())).toEqual(["Train longer"]);
      getTrainingJobLive.mockClear();
      await vi.advanceTimersByTimeAsync(10_000);
      expect(getTrainingJobLive).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps a trained run live while it draws its previews, and offers to skip them", async () => {
    // Trained but not imported: `completed` with no completed_at (#2291).
    vi.useFakeTimers();
    try {
      const drawing = payload({
        status: "completed",
        phase: "previews",
        step: 1500,
        completed_at: null,
      });
      const wrapper = await open(drawing);
      expect(wrapper.find(".trl-status").text()).toContain("Generating previews");
      expect(wrapper.find(".trl-status").text()).not.toContain("Finished");
      expect(wrapper.find(".app-btn").text()).toBe("Skip previews");

      getTrainingJobLive.mockClear();
      await vi.advanceTimersByTimeAsync(2_500);
      expect(getTrainingJobLive).toHaveBeenCalled();

      cancelTrainingJob.mockResolvedValue({ status: "cancelled" });
      // Skipping keeps the trained model, so it does not ask as Stop does.
      const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
      await wrapper.find(".app-btn").trigger("click");
      await flushPromises();
      expect(confirm).not.toHaveBeenCalled();
      expect(cancelTrainingJob).toHaveBeenCalledWith(7);
    } finally {
      vi.useRealTimers();
    }
  });

  it("says in a toast while a rented run brings its files back, and drops it after", async () => {
    vi.useFakeTimers();
    try {
      const notices = useNoticeStore();
      const fetching = (value) =>
        payload({ phase: "training", previews: null, fetching: value });
      const wrapper = await open(fetching({ done: 3, total: 12 }));
      const toasts = () =>
        notices.notices.filter((n) => n.key === "training-fetching-7");
      expect(toasts()[0].text).toBe(
        "Bringing back files from the rented machine: 3 of 12.",
      );
      // The same count on the next poll is no new push: the badge stays at 1.
      getTrainingJobLive.mockResolvedValue(fetching({ done: 3, total: 12 }));
      await vi.advanceTimersByTimeAsync(2_500);
      expect(toasts()).toHaveLength(1);
      expect(toasts()[0].count ?? 1).toBe(1);
      getTrainingJobLive.mockResolvedValue(fetching({ done: 9, total: 12 }));
      await vi.advanceTimersByTimeAsync(2_500);
      expect(toasts()).toHaveLength(1);
      expect(toasts()[0].text).toContain("9 of 12");
      expect(toasts()[0].count ?? 1).toBe(1);
      getTrainingJobLive.mockResolvedValue(fetching(null));
      await vi.advanceTimersByTimeAsync(2_500);
      expect(toasts()).toHaveLength(0);
      // Leaving the page mid-catch-up takes the toast with it.
      getTrainingJobLive.mockResolvedValue(fetching({ done: 1, total: 6 }));
      await vi.advanceTimersByTimeAsync(2_500);
      expect(toasts()).toHaveLength(1);
      wrapper.unmount();
      mounted.splice(mounted.indexOf(wrapper), 1);
      expect(toasts()).toHaveLength(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it("drops a run's catch-up toast when another run is opened", async () => {
    const notices = useNoticeStore();
    const wrapper = await open(
      payload({ phase: "training", previews: null, fetching: { done: 2, total: 6 } }),
    );
    const toasts = () =>
      notices.notices.filter((n) => n.key === "training-fetching-7");
    expect(toasts()).toHaveLength(1);
    getTrainingJobLive.mockReturnValue(new Promise(() => {}));
    await wrapper.setProps({ jobId: 8 });
    await flushPromises();
    expect(toasts()).toHaveLength(0);
  });

  it("keeps an importing run live with nothing to stop", async () => {
    vi.useFakeTimers();
    try {
      const wrapper = await open(
        payload({
          status: "completed",
          phase: "importing",
          previews: null,
          step: 1500,
          completed_at: null,
        }),
      );
      expect(wrapper.find(".trl-status").text()).toContain("Importing to the shelf");
      expect(wrapper.find(".app-btn").exists()).toBe(false);
      getTrainingJobLive.mockClear();
      await vi.advanceTimersByTimeAsync(2_500);
      expect(getTrainingJobLive).toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("stops asking about a run this library does not hold", async () => {
    vi.useFakeTimers();
    try {
      getTrainingJobLive.mockRejectedValue(
        Object.assign(new Error("Training job not found"), {
          response: { status: 404 },
        }),
      );
      const wrapper = mount(TrainingRunLive, {
        props: { jobId: 7 },
        global: { stubs },
      });
      mounted.push(wrapper);
      await flushPromises();
      expect(wrapper.text()).toContain("That training run is not in this library.");
      getTrainingJobLive.mockClear();
      await vi.advanceTimersByTimeAsync(10_000);
      expect(getTrainingJobLive).not.toHaveBeenCalled();

      // Another run: the old error is gone while it loads, and it is asked for.
      let answer;
      getTrainingJobLive.mockReturnValue(new Promise((r) => (answer = r)));
      await wrapper.setProps({ jobId: 8 });
      expect(wrapper.text()).not.toContain("not in this library");
      expect(getTrainingJobLive).toHaveBeenCalledWith(8);
      answer(payload({ id: 8 }));
      await flushPromises();
    } finally {
      vi.useRealTimers();
    }
  });

  it("reads Unknown when the card's total is known but its use is not", async () => {
    const wrapper = await open(
      payload({
        telemetry: {
          gpu: { total_mb: 24576, used_mb: null, ours_mb: null },
          ram: { total_mb: null, used_mb: null, ours_mb: null },
          need: { vram_mb: 16000, ram_mb: 16000 },
          paging: false,
        },
      }),
    );
    expect(wrapper.find(".trl-statusbar").text()).toMatch(/GPU\s*Unknown/);
  });

  it("says so when a run it is showing stops answering, and does not ask again", async () => {
    vi.useFakeTimers();
    try {
      const wrapper = await open(payload());
      getTrainingJobLive.mockRejectedValue(
        Object.assign(new Error("Training job not found"), {
          response: { status: 404 },
        }),
      );
      await vi.advanceTimersByTimeAsync(2_000);
      await flushPromises();
      expect(wrapper.find(".trl-notice--err").text()).toContain("This run is gone.");
      // The last board stays up under the notice.
      expect(wrapper.find(".trl-board").exists()).toBe(true);
      getTrainingJobLive.mockClear();
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(10_000);
      expect(getTrainingJobLive).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps one poll going when it is pointed at another run", async () => {
    vi.useFakeTimers();
    try {
      const wrapper = await open(payload());
      getTrainingJobLive.mockResolvedValue(payload({ id: 8 }));
      await vi.advanceTimersByTimeAsync(1_000);
      await wrapper.setProps({ jobId: 8 });
      await flushPromises();
      getTrainingJobLive.mockClear();
      await vi.advanceTimersByTimeAsync(10_000);
      // One read every 2 s: five, not the ten two chains would make.
      expect(getTrainingJobLive).toHaveBeenCalledTimes(5);
    } finally {
      vi.useRealTimers();
    }
  });

  it("puts prompts it could not read under their own heading", async () => {
    const base = payload();
    const wrapper = await open(
      payload({
        rows: base.rows.map((row) => ({ ...row, prompt: "", with_trigger: null })),
      }),
    );
    const groups = wrapper.findAll(".trl-gline").map((g) => g.text());
    expect(groups).toHaveLength(1);
    expect(groups[0]).toContain("Previews");
    expect(groups[0]).not.toContain("With the trigger word");
  });

  it("does not print NaN for RAM it is short of when its use is unknown", async () => {
    const wrapper = await open(
      payload({
        status: "queued",
        phase: "waiting_gpu",
        waiting: { code: "ram", text: "Needs 52.0 GB of RAM." },
        telemetry: {
          gpu: { total_mb: 24576, used_mb: 1500, ours_mb: null },
          ram: { total_mb: 65536, used_mb: null, ours_mb: null },
          need: { vram_mb: 16000, ram_mb: 53248 },
          paging: false,
        },
      }),
    );
    const bar = wrapper.find(".trl-statusbar").text();
    expect(bar).not.toContain("NaN");
    expect(bar).toMatch(/RAM\s*Unknown/);
  });

  it("polls again once a run it lost answers again", async () => {
    vi.useFakeTimers();
    try {
      const wrapper = await open(payload());
      getTrainingJobLive.mockRejectedValueOnce(
        Object.assign(new Error("Training job not found"), {
          response: { status: 404 },
        }),
      );
      await vi.advanceTimersByTimeAsync(2_000);
      await flushPromises();
      expect(wrapper.find(".trl-notice--err").exists()).toBe(true);

      // Stop reads the run again, and it answers: polling resumes.
      cancelTrainingJob.mockResolvedValue({});
      vi.spyOn(window, "confirm").mockReturnValue(true);
      await wrapper.find(".app-btn").trigger("click");
      await flushPromises();
      expect(wrapper.find(".trl-notice--err").exists()).toBe(false);
      getTrainingJobLive.mockClear();
      await vi.advanceTimersByTimeAsync(4_000);
      expect(getTrainingJobLive).toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not re-arm a poll for a read that lands after the page closed", async () => {
    vi.useFakeTimers();
    try {
      let answer;
      getTrainingJobLive.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
      const wrapper = mount(TrainingRunLive, { props: { jobId: 7 }, global: { stubs } });
      wrapper.unmount();
      answer(payload());
      await flushPromises();
      getTrainingJobLive.mockClear();
      await vi.advanceTimersByTimeAsync(10_000);
      expect(getTrainingJobLive).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("asks before stopping, and stops nothing when the owner says no", async () => {
    const wrapper = await open(payload({ status: "running" }));
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    await wrapper.find(".app-btn").trigger("click");
    await flushPromises();
    expect(confirm).toHaveBeenCalledWith(
      'Stop training "ohwx-portrait-v2"? The checkpoints it saved are kept.',
    );
    expect(cancelTrainingJob).not.toHaveBeenCalled();

    confirm.mockReturnValue(true);
    await wrapper.find(".app-btn").trigger("click");
    await flushPromises();
    expect(cancelTrainingJob).toHaveBeenCalledWith(7);
  });

  it("offers a trained run that waits for the GPU to quit ComfyUI or skip its previews", async () => {
    const comfyui = { kept_mb: 1638, short_mb: 700, can_quit: true, busy: false, allowed: false };
    const wrapper = await open(
      payload({
        status: "completed",
        phase: "waiting_gpu",
        step: 1500,
        completed_at: null,
        waiting: { code: "vram", text: "Needs ComfyUI closed", comfyui },
      }),
    );
    expect(wrapper.find(".trl-status").text()).toContain("Waiting for the GPU");
    expect(wrapper.find('[data-testid="trl-quit-comfyui"]').exists()).toBe(true);
    cancelTrainingJob.mockResolvedValue({ status: "cancelled" });
    const skip = wrapper.findAll(".app-btn").find((b) => b.text() === "Skip previews");
    expect(skip).toBeDefined();
    await skip.trigger("click");
    await flushPromises();
    expect(cancelTrainingJob).toHaveBeenCalledWith(7);
  });

  it("says a run waits for ComfyUI to be closed, and offers to quit it (#2558)", async () => {
    const waitingOn = (comfyui) =>
      payload({
        status: "queued",
        phase: "waiting_gpu",
        step: 0,
        phases: [{ phase: "waiting_gpu", seconds: 12 }],
        waiting: { code: "vram", text: "Needs ComfyUI closed", comfyui },
      });
    const comfy = { kept_mb: 1638, short_mb: 700, can_quit: true, busy: false, allowed: false };
    const wrapper = await open(waitingOn(comfy));
    expect(wrapper.find(".trl-notice").text()).toContain("Queued until ComfyUI is closed.");
    expect(wrapper.find(".trl-notice").text()).toContain("needs the 1.6 GB it holds");
    getTrainingJobLive.mockResolvedValue(waitingOn({ ...comfy, allowed: true }));
    await wrapper.find('[data-testid="trl-quit-comfyui"]').trigger("click");
    await flushPromises();
    expect(quitComfyuiForTrainingJob).toHaveBeenCalledWith(7);
    expect(wrapper.find(".trl-notice").text()).toContain("PixlStash is quitting it");
    expect(wrapper.find('[data-testid="trl-quit-comfyui"]').exists()).toBe(false);

    // One PixlStash cannot close: said, never offered.
    const docker = await open(waitingOn({ ...comfy, can_quit: false }));
    expect(docker.find('[data-testid="trl-quit-comfyui"]').exists()).toBe(false);
  });

  it("says ComfyUI can be started again after a run it was quit for", async () => {
    const done = { status: "completed", phase: null, previews: null };
    const plain = await open(payload({ ...done, comfyui_quit: null }));
    expect(plain.text()).not.toContain("ComfyUI can be started again.");
    const wrapper = await open(
      payload({ ...done, comfyui_quit: { at: "2026-10-26T09:00:00+00:00" } }),
    );
    expect(wrapper.find(".trl-notice--ok").text()).toContain("ComfyUI can be started again.");
    await wrapper.find('[data-testid="trl-comfyui-dismiss"]').trigger("click");
    expect(wrapper.text()).not.toContain("ComfyUI can be started again.");

    // A run that failed after the quit still says so, beside its error.
    const failed = await open(
      payload({
        status: "error",
        phase: null,
        previews: null,
        error: "Training failed.",
        report: null,
        comfyui_quit: { at: "2026-10-26T09:00:00+00:00" },
      }),
    );
    expect(failed.find(".trl-notice--err").text()).toContain(
      "ComfyUI was quit for this run and can be started again.",
    );
  });

  it("offers Train longer on an ended run that kept a step, never on a live one", async () => {
    const button = '[data-testid="trl-train-longer"]';
    const ended = { phase: null, previews: null, coverable: [500, 1000] };
    const done = await open(
      payload({ ...ended, status: "completed", completed_at: "2026-10-26T09:00:00+00:00" }),
    );
    expect(done.find(button).exists()).toBe(true);
    const stopped = await open(payload({ ...ended, status: "stopped" }));
    expect(stopped.find(button).exists()).toBe(true);
    const nothingKept = await open(payload({ ...ended, status: "stopped", coverable: [] }));
    expect(nothingKept.find(button).exists()).toBe(false);
    const training = await open(payload({ coverable: [500] }));
    expect(training.find(button).exists()).toBe(false);
  });

  it("says where a run trained longer from while it trains on", async () => {
    const rewound = await open(
      payload({
        phase: "training",
        previews: null,
        continued: { from_step: 2500, at: "2026-11-05T14:02:00", take: "take-1" },
      }),
    );
    expect(rewound.text()).toContain("from step 2,500 · first take kept");
  });

  it("says a run queued behind another run waits for that run, not the GPU", async () => {
    const wrapper = await open(
      payload({
        status: "queued",
        phase: "waiting_gpu",
        step: 0,
        phases: [{ phase: "waiting_gpu", seconds: 12 }],
        waiting: { code: "fifo", text: "Waiting behind ComfyUI 'Klein inpaint'." },
      }),
    );
    expect(wrapper.find(".trl-status").text()).toContain("Waiting for the run ahead of it");
    expect(wrapper.find(".trl-status").text()).not.toContain("Waiting for the GPU");
    expect(wrapper.text()).toContain("Waiting for the run ahead of it.");
  });

  it("says it is checking memory and speed, not waiting, while its probe runs", async () => {
    const wrapper = await open(
      payload({
        status: "queued",
        phase: "checking",
        step: 0,
        phases: [{ phase: "checking", seconds: 40 }],
        waiting: null,
        downloading: true,
      }),
    );
    const status = wrapper.find(".trl-status").text();
    expect(status).toContain("Checking memory and speed");
    expect(status).not.toContain("Waiting for the GPU");
    expect(status).toContain("Downloading the model, once per model");
  });

  it("says nothing of a download when the trainer is not fetching one", async () => {
    const wrapper = await open(
      payload({ status: "running", phase: "loading", step: 0, downloading: false }),
    );
    expect(wrapper.find(".trl-status").text()).not.toContain("Downloading");
  });

  it("puts its status in the shelf's bar when it mounts with the shelf", async () => {
    // Opened from another tab: the shelf and this page mount in one pass, so
    // the bar's slot is not in the document while this page sets up.
    getTrainingJobLive.mockResolvedValue(payload());
    const Shelf = {
      components: { TrainingRunLive },
      provide: { "shelf-run-bar": true },
      template: '<div><div id="shelf-run-bar"></div><TrainingRunLive :job-id="7" /></div>',
    };
    const wrapper = mount(Shelf, { attachTo: document.body, global: { stubs } });
    mounted.push(wrapper);
    await flushPromises();
    expect(wrapper.find("#shelf-run-bar .trl-status").exists()).toBe(true);
    expect(wrapper.find(".trl > .trl-bar").exists()).toBe(false);
  });

  it("draws a run trained elsewhere from its folder, and says what it cannot show", async () => {
    const run = {
      name: "walter_v2",
      checkpoints: [
        { filename: "walter_v2_000000500.safetensors", step: 500 },
        { filename: "walter_v2.safetensors", step: null },
      ],
      samples: [
        { filename: "a_0_0.jpg", step: 0, index: 0 },
        { filename: "a_500_0.jpg", step: 500, index: 0 },
      ],
      trigger_words: ["w4lt"],
      sample_prompts: ["w4lt on a bike"],
      total_steps: 1000,
    };
    const wrapper = mount(TrainingRunLive, {
      props: { run, folderId: 1 },
      global: { stubs },
    });
    mounted.push(wrapper);
    await flushPromises();
    expect(getTrainingJobLive).not.toHaveBeenCalled();
    expect(wrapper.find(".trl-name").text()).toBe("walter_v2");
    expect(wrapper.find(".trl-status b").text()).toBe("1,000 steps");
    expect(wrapper.find(".trl-notice").text()).toContain("Trained outside PixlStash.");
    expect(wrapper.find(".trl-notice").text()).toContain("no loss curve");
    expect(wrapper.findAll(".trl-cell").map((img) => img.attributes("src"))).toEqual([
      "/samples/1/walter_v2/a_0_0.jpg",
      "/samples/1/walter_v2/a_500_0.jpg",
    ]);
    // Nothing a job would have measured or done is drawn as if it had.
    expect(wrapper.find(".trl-statusbar").exists()).toBe(false);
    expect(wrapper.find(".trl-endph").exists()).toBe(false);
    expect(wrapper.find(".trl-setup").exists()).toBe(false);
    expect(wrapper.text()).not.toContain("Stop training");
    expect(wrapper.text()).not.toContain("Use this step");
  });
});

describe("leaving the run with Escape, as the back button's keycap says", () => {
  const press = (target = window) =>
    target.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("closes the run", async () => {
    const wrapper = await open(payload());
    press();
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it.each([
    ["a dialog or menu", "v-overlay v-overlay--active v-dialog"],
    ["the lightbox", "lightbox"],
    ["the review overlay", "rs-overlay"],
  ])("leaves the key to %s in front of the page", async (_name, className) => {
    const wrapper = await open(payload());
    const overlay = document.createElement("div");
    overlay.className = className;
    document.body.appendChild(overlay);
    press();
    expect(wrapper.emitted("close")).toBeUndefined();
  });

  it("leaves the key to a focused row in the Models rail", async () => {
    const wrapper = await open(payload());
    const rail = document.createElement("div");
    rail.className = "mrail";
    const row = document.createElement("button");
    rail.appendChild(row);
    document.body.appendChild(rail);
    press(row);
    expect(wrapper.emitted("close")).toBeUndefined();
  });

  it("leaves the key to the auto-hide sidebar it dismisses", async () => {
    const wrapper = await open(payload());
    const sidebar = useSidebarStore();
    sidebar.setSidebarPinned(false);
    expect(sidebar.sidebarVisible && sidebar.sidebarOverlay).toBe(true);
    press();
    expect(wrapper.emitted("close")).toBeUndefined();
  });

  it("leaves the key to a text field", async () => {
    const wrapper = await open(payload());
    const input = document.createElement("input");
    document.body.appendChild(input);
    press(input);
    expect(wrapper.emitted("close")).toBeUndefined();
  });

  it("says Setting up in the bar and names the step only in the corner", async () => {
    const wrapper = await open(
      payload({
        phase: "loading",
        step: 0,
        previews: null,
        phases: [{ phase: "loading", seconds: 42 }],
        rows: payload().rows.map((row) => ({ ...row, cells: cells(Array(7).fill("future")) })),
        coverable: [],
        cover_step: null,
      }),
    );
    expect(wrapper.find(".trl-status").text()).toContain("Setting up");
    expect(wrapper.find(".trl-status").text()).not.toContain("Loading");
    expect(wrapper.find(".trl-setup").text()).toBe("Loading the model");
    // Step 0 is the before picture; later steps say when they are due, from
    // the status bar's 16-21 min spread over the 1,500 steps.
    const future = wrapper.findAll(".trl-cell--future");
    expect(future.map((cell) => cell.text())).toEqual(["before picture", "before picture"]);
    const subs = wrapper.findAll(".trl-stepsub").map((n) => n.text());
    expect(subs[1]).toBe("~3 min");
    expect(subs[6]).toBe("~19 min");
  });

  it("dates a future column from the steps still to train", async () => {
    // Step 1,000 of 1,500 with 16-21 min left: 1,250 is half way there.
    const wrapper = await open(payload());
    expect(wrapper.findAll(".trl-stepsub")[5].text()).toBe("~9 min");
  });

  it("gives a finished run no due times", async () => {
    const wrapper = await open(
      payload({ status: "completed", phase: null, completed_at: "2026-10-26T02:00:00+00:00" }),
    );
    expect(wrapper.findAll(".trl-stepsub").map((n) => n.text()).join(" ")).not.toContain("~");
  });

  it("remembers the tips folded or opened by hand", async () => {
    window.localStorage.removeItem("pixlstash.trainingRunTips");
    const first = await open(payload());
    // jsdom lays nothing out, so nothing says the tips do not fit.
    expect(first.find(".trl-tips-fold--shut").exists()).toBe(false);
    await first.find(".section-head__chevron").trigger("click");
    expect(first.find(".trl-tips-fold--shut").exists()).toBe(true);
    expect(first.find(".trl-tips").text()).toContain("4 tips on what to look for");
    first.unmount();
    mounted.length = 0;
    const second = await open(payload());
    expect(second.find(".trl-tips-fold--shut").exists()).toBe(true);
    await second.find(".section-head__chevron").trigger("click");
    expect(second.find(".trl-tips-fold--shut").exists()).toBe(false);
    expect(second.find("[data-testid='trl-tips']").text()).toContain("Pick the step");
    // Leakage is fixed on the next run; an earlier step may lose likeness.
    const tips = second.find("[data-testid='trl-tips']").text();
    expect(tips).toContain("on the next run, vary the background");
    expect(tips).not.toContain("earlier step is the better one");
    expect(window.localStorage.getItem("pixlstash.trainingRunTips")).toBe("open");
    window.localStorage.removeItem("pixlstash.trainingRunTips");
  });
});

describe("the board before it has data", () => {
  const settingUp = (overrides = {}) =>
    payload({
      phase: "loading",
      step: 0,
      previews: null,
      phases: [{ phase: "loading", seconds: 42 }],
      rows: payload().rows.map((row) => ({ ...row, cells: cells(Array(7).fill("future")) })),
      coverable: [],
      cover_step: null,
      ...overrides,
    });
  const likeness = {
    character_id: 4,
    character_name: "Someone",
    with_trigger: Array(7).fill(null),
    without_trigger: Array(7).fill(null),
    best_step: null,
    best: null,
    pending: 0,
    references: 5,
  };

  it("puts each tip where its data will land while a run waits for step 1", async () => {
    const wrapper = await open(settingUp({ likeness }));
    expect(wrapper.find("[data-testid='trl-loss-tip']").text()).toContain("Noisy is normal.");
    expect(wrapper.find("[data-testid='trl-loss-tip']").text()).toContain(
      "The curve starts with the first training step.",
    );
    expect(wrapper.find(".chart-stub").exists()).toBe(false);
    expect(wrapper.find("[data-testid='trl-likeness-tip']").text()).toContain(
      "if it climbs too, the LoRA is leaking",
    );
    // Both spill past the columns to the board's edge.
    expect(wrapper.find(".trl-chart").attributes("style")).toContain("grid-column: 2 / -1");
    expect(wrapper.find(".trl-likeness").attributes("style")).toContain("grid-column: 2 / -1");

    const cards = wrapper.findAll("[data-testid='trl-group-tip']");
    expect(cards).toHaveLength(2);
    expect(cards[0].text()).toContain("Step 0 is the base model on its own");
    expect(cards[0].text()).toContain("The first previews land at step 250, in about 3 min.");
    expect(cards[1].text()).toContain("on the next run, vary the background");
    expect(cards[0].attributes("style")).toContain("grid-column: 3 / -1");
    // One cell per prompt row: step 0's, the card covers the rest.
    expect(wrapper.findAll(".trl-cellwrap")).toHaveLength(2);
    // The folded tips would only repeat the board.
    expect(wrapper.find(".trl-tips").exists()).toBe(false);
  });

  it("gives a group's columns back once one of them starts drawing", async () => {
    const run = settingUp({ phase: "previews", previews: { drawing: 1, total: 1 } });
    run.rows[0].cells = cells(["sample", "drawing", ...Array(5).fill("future")]);
    const wrapper = await open(run);
    const cards = wrapper.findAll("[data-testid='trl-group-tip']");
    expect(cards).toHaveLength(1);
    expect(cards[0].text()).toContain("on the next run");
    expect(wrapper.findAll(".trl-cellwrap")).toHaveLength(7 + 1);
  });

  it("draws the chart and the tips once training has a step", async () => {
    const wrapper = await open(payload({ likeness }));
    expect(wrapper.find("[data-testid='trl-loss-tip']").exists()).toBe(false);
    expect(wrapper.find("[data-testid='trl-likeness-tip']").exists()).toBe(false);
    expect(wrapper.find("[data-testid='trl-group-tip']").exists()).toBe(false);
    expect(wrapper.find(".chart-stub").exists()).toBe(true);
    expect(wrapper.find(".trl-chart").attributes("style")).toContain("grid-column: 2 / span 7");
    expect(wrapper.find(".trl-tips").exists()).toBe(true);
    // Nor before step 1 with no reference faces: nothing would ever score.
    const noFaces = await open(settingUp({ likeness: { ...likeness, references: 0 } }));
    expect(noFaces.find("[data-testid='trl-likeness-tip']").exists()).toBe(false);
  });

  it("says a run that stopped before step 1 measured nothing, and promises nothing", async () => {
    const wrapper = await open(
      settingUp({ status: "stopped", phase: null, columns: [0], likeness, rows: payload().rows.map((row) => ({ ...row, cells: cells(["missing"]) })) }),
    );
    const note = wrapper.find("[data-testid='trl-loss-ended']");
    expect(note.text()).toBe("Stopped before the first step, so nothing was measured.");
    expect(wrapper.find(".trl-chart").attributes("style")).toContain("grid-column: 2 / -1");
    expect(wrapper.find(".trl-setup").text()).toBe("Stopped during set-up");
    expect(wrapper.find("[data-testid='trl-likeness']").exists()).toBe(false);
    expect(wrapper.find(".trl-gline").text()).toContain("none were drawn");
    expect(wrapper.findAll(".trl-cellwrap")).toHaveLength(0);
    expect(wrapper.find("[data-testid='trl-group-tip']").exists()).toBe(false);
    expect(wrapper.find(".trl-tips").exists()).toBe(false);

    const failed = await open(
      settingUp({ status: "error", phase: null, error: "Training failed.", report: null }),
    );
    expect(failed.find("[data-testid='trl-loss-ended']").text()).toContain(
      "Retry it from Training runs once it is fixed.",
    );
  });
});

describe("a person's run with a lookalike and a stranger", () => {
  const spaced = (el) => el.findAll("span").map((t) => t.text()).join(" ");
  function controls(on) {
    const base = payload();
    return payload({
      preservation: { on, description: "an elderly man" },
      rows: [
        base.rows[0],
        { ...base.rows[1], index: 1, prompt: "an elderly man reading", role: "lookalike" },
        { ...base.rows[1], index: 2, prompt: "a young woman at a cafe", role: "stranger" },
      ],
    });
  }

  it("protected, both controls should hold still", async () => {
    const wrapper = await open(controls(true));
    expect(wrapper.find('[data-testid="trl-mode"]').text()).toBe(
      "“an elderly man” protected",
    );
    expect(wrapper.text()).toContain("one person like him, one who is not");
    expect(wrapper.findAll('[data-testid="trl-role"]').map((r) => r.text())).toEqual([
      "Like him",
      "Someone else",
    ]);
    expect(wrapper.findAll('[data-testid="trl-expect"]').map(spaced)).toEqual([
      "Should not change protected",
      "Should not change from step 0",
    ]);
    // Under the prompt, in the fixed label column: never a column of its own.
    for (const note of wrapper.findAll('[data-testid="trl-expect"]')) {
      expect(note.element.closest(".trl-prompt")).not.toBeNull();
    }
  });

  it("unprotected, the lookalike is expected to drift", async () => {
    const wrapper = await open(controls(false));
    expect(wrapper.find('[data-testid="trl-mode"]').text()).toBe("“an elderly man” not protected");
    expect(spaced(wrapper.findAll('[data-testid="trl-expect"]')[0])).toBe(
      "Expected to drift the words that describe him",
    );
  });

  it("a run that never decided keeps the old promise and no labels", async () => {
    const wrapper = await open(payload());
    expect(wrapper.text()).toContain("should change little from step 0");
    expect(wrapper.find('[data-testid="trl-mode"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="trl-role"]').exists()).toBe(false);
  });
});

describe("likeness to the run's character (#2522)", () => {
  const scoredCells = (scores, faces = scores.map(() => true)) =>
    scores.map((likeness, i) => ({
      state: "sample",
      filename: `s_${i}.jpg`,
      face: faces[i],
      likeness,
    }));

  function scored(likeness = {}) {
    const run = payload({
      status: "completed",
      phase: null,
      previews: null,
      step: 1500,
      imported: true,
      cover_step: 1500,
      character_id: 4,
      completed_at: "2026-10-26T09:00:00+00:00",
      speed: { seconds_per_step: 1.9, remaining_low_s: null, remaining_high_s: null },
    });
    run.rows[0].cells = scoredCells(
      [14, 51, 74, 83, 86, 84, null],
      [true, true, true, true, true, true, false],
    );
    run.rows[1].cells = scoredCells([3, 5, 8, 12, 21, 33, 46]);
    run.likeness = {
      character_id: 4,
      character_name: "Someone",
      with_trigger: [14, 51, 74, 83, 86, 84, null],
      without_trigger: [3, 5, 8, 12, 21, 33, 46],
      best_step: 1000,
      best: 86,
      pending: 0,
      references: 5,
      ...likeness,
    };
    return run;
  }

  it("draws a likeness row under the loss and a score on the previews", async () => {
    const wrapper = await open(scored());
    const label = wrapper.find('[data-testid="trl-likeness"]');
    expect(label.text()).toContain("Likeness to Someone");
    expect(label.text()).toContain("86");
    expect(label.text()).toContain("at step 1,000");
    const chart = wrapper.find(".trl-likeness svg");
    expect(chart.text()).toContain("86 · most like Someone");
    // The previews without the word cross the leak line at step 1,000.
    expect(chart.text()).toContain("leaking past here");
    // The prompt groups move down one row to make room.
    expect(wrapper.find(".trl-gline").attributes("style")).toContain("grid-row: 4");
    // With the word every preview says its score or that it shows no face;
    // without it, only the ones that leak, in the warning hue.
    const chips = wrapper.findAll('[data-testid="trl-chip"]');
    expect(chips.map((c) => c.text())).toEqual([
      "14", "51", "74", "83", "86", "84", "no face", "21", "33", "46",
    ]);
    expect(chips.map((c) => c.classes().includes("trl-chip--warn"))).toEqual([
      false, false, false, false, false, false, false, true, true, true,
    ]);
    // The best step's button is marked; nothing is chosen for the owner.
    const best = wrapper.find(".trl-use--best");
    expect(best.attributes("aria-label")).toBe("Use this step, the most like Someone");
    expect(wrapper.findAll(".trl-step")[4].find(".trl-use--best").exists()).toBe(true);
    expect(wrapper.findAll(".trl-use")).toHaveLength(2);
    expect(wrapper.findAll(".trl-step")[6].text()).toContain("Cover");
  });

  it("says Unknown before a preview is scored, and why", async () => {
    const wrapper = await open(
      scored({ with_trigger: Array(7).fill(null), best_step: null, best: null, references: 0 }),
    );
    const label = wrapper.find('[data-testid="trl-likeness"]');
    expect(label.text()).toContain("Unknown");
    expect(label.text()).toContain("no reference faces yet");
    expect(wrapper.find(".trl-use--best").exists()).toBe(false);
  });

  it("draws no 50/100 scale under the waiting sentence", async () => {
    const wrapper = await open(
      scored({
        with_trigger: [null],
        without_trigger: [null],
        best_step: null,
        best: null,
      }),
    );
    const chart = wrapper.find(".trl-likeness svg");
    expect(chart.text()).toBe("Scored as the previews land");
    expect(chart.find(".tlc-grid").exists()).toBe(false);
  });

  it("draws none of it for a run with no character", async () => {
    const wrapper = await open(payload());
    expect(wrapper.find('[data-testid="trl-likeness"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="trl-chip"]').exists()).toBe(false);
    expect(wrapper.find(".trl-gline").attributes("style")).toContain("grid-row: 3");
  });

  it("keeps asking about an ended run until its previews are scored", async () => {
    vi.useFakeTimers();
    try {
      await open(scored({ pending: 3 }));
      getTrainingJobLive.mockClear();
      getTrainingJobLive.mockResolvedValue(scored());
      await vi.advanceTimersByTimeAsync(2_500);
      expect(getTrainingJobLive).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(10_000);
      expect(getTrainingJobLive).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("gives up on an ended run whose scoring has stood still for a minute", async () => {
    vi.useFakeTimers();
    try {
      await open(scored({ pending: 3 }));
      getTrainingJobLive.mockClear();
      await vi.advanceTimersByTimeAsync(10 * 60_000);
      const asked = getTrainingJobLive.mock.calls.length;
      expect(asked).toBeGreaterThan(20);
      expect(asked).toBeLessThan(40);
    } finally {
      vi.useRealTimers();
    }
  });
});
