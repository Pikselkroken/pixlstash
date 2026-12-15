// More angles… (#2819): one shots video from the chosen picture, its frames
// taken out by the server, each restored from its frame with the picture as
// the second reference, checked, and the kept views put in the location's set
// with the video, the frames sent to the Scrapheap.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const api = vi.hoisted(() => ({
  buildLocationShotsPrompt: vi.fn(),
  buildSheetPrompt: vi.fn(),
  createPictureSet: vi.fn(),
  listSetInStudio: vi.fn(),
  getWorkflowCard: vi.fn(),
  takeLocationShots: vi.fn(),
  checkLocationShots: vi.fn(),
  bulkAddPicturesToSet: vi.fn(),
  deletePictures: vi.fn(),
  restoreScrapheap: vi.fn(),
  getRunOutcome: vi.fn(),
  listWorkflowCards: vi.fn(),
  preflightWorkflowRun: vi.fn(),
  runWorkflowCard: vi.fn(),
  stopRun: vi.fn(),
  locationPictureThings: vi.fn(),
  listPicturesByIds: vi.fn(),
  embellishPrompt: vi.fn(),
  stopEmbellish: vi.fn(),
  exportWorkflow: vi.fn(),
  getWorkflowFormInputs: vi.fn(),
  turnLocationPicture: vi.fn(),
}));
vi.mock("../../api/characterSheets", () => ({
  buildLocationShotsPrompt: api.buildLocationShotsPrompt,
  buildSheetPrompt: api.buildSheetPrompt,
  takeLocationShots: api.takeLocationShots,
  checkLocationShots: api.checkLocationShots,
  locationPictureThings: api.locationPictureThings,
  embellishPrompt: api.embellishPrompt,
  stopEmbellish: api.stopEmbellish,
  turnLocationPicture: api.turnLocationPicture,
}));
vi.mock("../../api/pictureSets", () => ({
  bulkAddPicturesToSet: api.bulkAddPicturesToSet,
  createPictureSet: api.createPictureSet,
}));
vi.mock("../../api/studio", () => ({ listSetInStudio: api.listSetInStudio }));
vi.mock("../../api/pictures", () => ({
  deletePictures: api.deletePictures,
  restoreScrapheap: api.restoreScrapheap,
  listPicturesByIds: api.listPicturesByIds,
  pictureMediaUrl: (id, format) => `/media/${id}.${format}`,
  pictureThumbnailUrl: (id) => `/thumb/${id}.webp`,
}));
vi.mock("../../api/workflows", () => ({
  exportWorkflow: api.exportWorkflow,
  getRunOutcome: api.getRunOutcome,
  getWorkflowFormInputs: api.getWorkflowFormInputs,
  getWorkflowCard: api.getWorkflowCard,
  listWorkflowCards: api.listWorkflowCards,
  preflightWorkflowRun: api.preflightWorkflowRun,
  runWorkflowCard: api.runWorkflowCard,
  stopRun: api.stopRun,
}));

import LocationAnglesDialog from "./LocationAnglesDialog.vue";
import BaseModelInput from "../widgets/BaseModelInput.vue";
import { useLocationDrawStore } from "../../stores/useLocationDrawStore";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useSheetDrawsStore } from "../../stores/useSheetDrawsStore";
import { useTasksStore } from "../../stores/useTasksStore";
import ZoomPopout from "../widgets/ZoomPopout.vue";

const LOCATION = {
  id: 30,
  name: "The pub",
  description: "a pub",
  picture_ids: [31, 32, 33, 34],
};

const OUTPUTS = { "run-video": [500], "run-r1": [601], "run-r2": [602], "run-r3": [603] };

beforeEach(() => {
  setActivePinia(createPinia());
  // The MiniMax H3 video draws below; Qwen-Image 2.1's turns have their own block.
  localStorage.setItem("pixlstash:locationAnglesModel", "minimax");
  for (const fn of Object.values(api)) fn.mockReset();
  api.listWorkflowCards.mockResolvedValue({
    cards: [
      { id: "manual:shots", name: "MiniMax H3 Location Shots (PixlStash)" },
      { id: "manual:restore", name: "MiniMax H3 Restore a Frame (PixlStash)" },
    ],
  });
  api.preflightWorkflowRun.mockImplementation(async ({ workflow_id }) => ({
    groups: [
      {
        reasons: [{ code: "picture_input_unfilled" }],
        picture_inputs:
          workflow_id === "manual:shots"
            ? [{ slot_label: "core:a1", title: "The location", input_name: "image", mode: "picker" }]
            : [
                { slot_label: "core:b2", title: "The original", input_name: "image", mode: "picker" },
                { slot_label: "core:c3", title: "The frame", input_name: "image", mode: "picker" },
              ],
      },
    ],
  }));
  api.stopRun.mockResolvedValue({ stopped: 1 });
  // The real call answers a promise; one reset to nothing would throw on .catch.
  api.deletePictures.mockResolvedValue({});
  api.getWorkflowFormInputs.mockResolvedValue({
    nodes: [
      // Another primitive first: only the duration's is the video's length.
      { node_id: "105_120", title: "Float (strength)", class_type: "PrimitiveFloat",
        inputs: [{ slot_label: "core:str", input_name: "value", value: 0.5 }] },
      { node_id: "105_111", title: "Float (duration)", class_type: "PrimitiveFloat",
        inputs: [{ slot_label: "core:dur", input_name: "value", value: 8 }] },
      { node_id: "105_91", title: "Create Video", class_type: "CreateVideo",
        inputs: [{ slot_label: "core:fps", input_name: "fps", value: 24 }] },
    ],
  });
  api.locationPictureThings.mockImplementation(async (id) => ({
    things: [`the fireplace of ${id} on the left`],
  }));
  api.listPicturesByIds.mockImplementation(async (ids) => ids.map((id) => ({ id, format: "png" })));
  api.buildLocationShotsPrompt.mockResolvedValue({ prompt: "SHOTS PROMPT", seconds: 8 });
  let restore = 0;
  api.runWorkflowCard.mockImplementation(async ({ workflow_id }) => ({
    prompts: [{ run_id: workflow_id === "manual:shots" ? "run-video" : `run-r${(restore += 1)}` }],
  }));
  api.getRunOutcome.mockImplementation(async (key) => ({
    status: "completed",
    picture_ids: OUTPUTS[key],
  }));
  api.takeLocationShots.mockResolvedValue({ picture_ids: [701, 702, 703] });
  api.checkLocationShots.mockResolvedValue({
    views: [
      { frame_id: 701, restored_id: 601, ok: true, reason: "" },
      { frame_id: 702, restored_id: 602, ok: false, reason: "It turned back into the original picture." },
      { frame_id: 703, restored_id: 603, ok: true, reason: "" },
    ],
  });
});

function mountDialog() {
  return mount(LocationAnglesDialog, { props: { open: true, location: LOCATION } });
}

describe("More angles", () => {
  it("films, takes the frames, restores each from its frame, and keeps what passes", async () => {
    const push = vi.spyOn(useNoticeStore(), "push");
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();

    const [video, ...restores] = api.runWorkflowCard.mock.calls.map(([body]) => body);
    expect(video).toMatchObject({
      workflow_id: "manual:shots",
      prompt: "SHOTS PROMPT",
      inputs: [{ slot_label: "core:a1", input_name: "image", picture_id: 31 }],
    });
    // The video is the location's; only the restores are held until kept.
    expect(video.hold).toBeUndefined();
    expect(api.takeLocationShots).toHaveBeenCalledWith(500, 3, false);
    expect(restores).toHaveLength(3);
    expect(restores[0]).toMatchObject({ workflow_id: "manual:restore", hold: true });
    // The frame goes in as the frame, the picture as the original, by label.
    expect(restores[0].inputs).toEqual([
      { slot_label: "core:c3", input_name: "image", picture_id: 701 },
      { slot_label: "core:b2", input_name: "image", picture_id: 31 },
    ]);
    expect(api.checkLocationShots).toHaveBeenCalledWith(31, [
      { frame_id: 701, restored_id: 601 },
      { frame_id: 702, restored_id: 602 },
      { frame_id: 703, restored_id: 603 },
    ]);
    expect(wrapper.text()).toContain("turned back into the original");
    // Seen as it ended: no notice besides.
    expect(push).not.toHaveBeenCalled();

    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    expect(api.restoreScrapheap).toHaveBeenCalledWith([601, 603]);
    expect(api.bulkAddPicturesToSet).toHaveBeenCalledWith(30, [500, 601, 603]);
    expect(api.deletePictures).toHaveBeenCalledWith([701, 702, 703]);
    expect(wrapper.emitted("done")[0]).toEqual([2]);
  });

  it("draws a new location's wide pictures first, then films the views from the chosen one", async () => {
    api.listWorkflowCards.mockResolvedValue({
      cards: [
        { id: "manual:wide", name: "MiniMax H3 Image T2I (PixlStash)" },
        { id: "manual:shots", name: "MiniMax H3 Location Shots (PixlStash)" },
        { id: "manual:restore", name: "MiniMax H3 Restore a Frame (PixlStash)" },
      ],
    });
    api.getWorkflowCard.mockResolvedValue({
      card: {
        defaults: [
          { slot_label: "core:w", input_name: "width" },
          { slot_label: "core:h", input_name: "height" },
          { slot_label: "core:s", input_name: "seed" },
        ],
      },
    });
    api.buildSheetPrompt.mockResolvedValue({ prompt: "WIDE", negative: "NEG", width: 2560, height: 1440 });
    const shotRuns = api.runWorkflowCard.getMockImplementation();
    api.runWorkflowCard.mockImplementation(async (body) =>
      body.workflow_id === "manual:wide"
        ? { prompts: [1, 2, 3, 4].map((n) => ({ run_id: `run-w${n}` })) }
        : shotRuns(body),
    );
    Object.assign(OUTPUTS, { "run-w1": [41], "run-w2": [42], "run-w3": [43], "run-w4": [44] });
    api.createPictureSet.mockResolvedValue({ picture_set: { id: 77, name: "Walled garden" } });

    const wrapper = mount(LocationAnglesDialog, { props: { open: true, location: null } });
    expect(wrapper.find('[data-testid="la-draw"]').exists()).toBe(false);
    await wrapper.find('[data-testid="la-name"] input').setValue("Walled garden");
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a walled garden");
    await wrapper.find('[data-testid="la-wide"]').trigger("click");
    await flushPromises();

    expect(api.buildSheetPrompt).toHaveBeenCalledWith({
      kind: "location",
      description: "a walled garden",
      single: true,
      megapixels: 8,
      style: "photo",
    });
    const wide = api.runWorkflowCard.mock.calls[0][0];
    expect(wide).toMatchObject({ workflow_id: "manual:wide", prompt: "WIDE", count: 4, hold: true });
    expect(wide.values).toEqual([
      { slot_label: "core:w", input_name: "width", value: 2560 },
      { slot_label: "core:h", input_name: "height", value: 1440 },
    ]);
    // The four become the pictures to start from; the second is chosen.
    const sources = wrapper.findAll(".la-source");
    expect(sources).toHaveLength(4);
    await sources[1].trigger("click");
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    const video = api.runWorkflowCard.mock.calls[1][0];
    expect(video.inputs[0].picture_id).toBe(42);
    // A run takes only a kept picture: the chosen one is back before it films.
    expect(api.restoreScrapheap.mock.calls[0]).toEqual([[42]]);
    expect(api.restoreScrapheap.mock.invocationCallOrder[0]).toBeLessThan(
      api.runWorkflowCard.mock.invocationCallOrder[1],
    );
    expect(api.buildLocationShotsPrompt.mock.calls[0][0].description).toBe("a walled garden");

    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    expect(api.createPictureSet).toHaveBeenCalledWith({
      name: "Walled garden",
      description: "a walled garden",
    });
    expect(api.listSetInStudio).toHaveBeenCalledWith(77, "location");
    expect(api.restoreScrapheap).toHaveBeenCalledWith([42, 601, 603]);
    expect(api.bulkAddPicturesToSet).toHaveBeenCalledWith(77, [42, 500, 601, 603]);
    expect(wrapper.emitted("done")[0]).toEqual([2, { id: 77, name: "Walled garden" }, [42, 500, 601, 603]]);
  });

  it("retries a failed Use into the set it already made, never a second one", async () => {
    api.createPictureSet.mockResolvedValue({ picture_set: { id: 78, name: "Yard" } });
    api.bulkAddPicturesToSet.mockRejectedValueOnce(new Error("offline"));
    api.listWorkflowCards.mockResolvedValue({
      cards: [
        { id: "manual:wide", name: "MiniMax H3 Image T2I (PixlStash)" },
        { id: "manual:shots", name: "MiniMax H3 Location Shots (PixlStash)" },
        { id: "manual:restore", name: "MiniMax H3 Restore a Frame (PixlStash)" },
      ],
    });
    api.getWorkflowCard.mockResolvedValue({
      card: { defaults: [{ slot_label: "core:w", input_name: "width" }] },
    });
    api.buildSheetPrompt.mockResolvedValue({ prompt: "WIDE", width: 2560, height: 1440 });
    const shotRuns = api.runWorkflowCard.getMockImplementation();
    api.runWorkflowCard.mockImplementation(async (body) =>
      body.workflow_id === "manual:wide" ? { prompts: [{ run_id: "run-w1" }] } : shotRuns(body),
    );
    Object.assign(OUTPUTS, { "run-w1": [41] });
    const wrapper = mount(LocationAnglesDialog, { props: { open: true, location: null } });
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a yard");
    await wrapper.find('[data-testid="la-wide"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();

    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    expect(wrapper.emitted("done")).toBeUndefined();
    // Not listed in the Studio while it is still empty.
    expect(api.listSetInStudio).not.toHaveBeenCalled();
    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    expect(api.createPictureSet).toHaveBeenCalledTimes(1);
    expect(api.bulkAddPicturesToSet).toHaveBeenLastCalledWith(78, [41, 500, 601, 603]);
    expect(api.listSetInStudio).toHaveBeenCalledWith(78, "location");
    expect(wrapper.emitted("done")).toHaveLength(1);
  });

  it("sends the picture a failed Use was building on back to the Scrapheap on Discard, not before", async () => {
    api.createPictureSet.mockResolvedValue({ picture_set: { id: 79, name: "Yard" } });
    api.bulkAddPicturesToSet.mockRejectedValueOnce(new Error("offline"));
    api.deletePictures.mockResolvedValue({});
    api.listWorkflowCards.mockResolvedValue({
      cards: [
        { id: "manual:wide", name: "MiniMax H3 Image T2I (PixlStash)" },
        { id: "manual:shots", name: "MiniMax H3 Location Shots (PixlStash)" },
        { id: "manual:restore", name: "MiniMax H3 Restore a Frame (PixlStash)" },
      ],
    });
    api.getWorkflowCard.mockResolvedValue({ card: { defaults: [{ slot_label: "core:w", input_name: "width" }] } });
    api.buildSheetPrompt.mockResolvedValue({ prompt: "WIDE", width: 2560, height: 1440 });
    const shotRuns = api.runWorkflowCard.getMockImplementation();
    api.runWorkflowCard.mockImplementation(async (body) =>
      body.workflow_id === "manual:wide" ? { prompts: [{ run_id: "run-w1" }] } : shotRuns(body),
    );
    Object.assign(OUTPUTS, { "run-w1": [41] });
    const wrapper = mount(LocationAnglesDialog, { props: { open: true, location: null } });
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a yard");
    await wrapper.find('[data-testid="la-wide"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    expect(wrapper.emitted("done")).toBeUndefined();

    // Held through the failed Use: it is not sent back until the owner discards.
    expect(api.deletePictures).not.toHaveBeenCalledWith(expect.arrayContaining([41]));
    api.deletePictures.mockClear();
    await wrapper.findAll("button").find((b) => b.text() === "Discard").trigger("click");
    await flushPromises();
    // Brought back for this draw and never in a set: to the Scrapheap, not left unset in the library.
    expect(api.deletePictures).toHaveBeenCalledWith(expect.arrayContaining([41]));
  });

  it("offers what is in the chosen picture as each view's words, read again when the picture changes", async () => {
    const wrapper = mountDialog();
    await flushPromises();
    const offered = () =>
      wrapper.findAllComponents(BaseModelInput).find((c) => c.vm.$attrs["data-testid"] === "la-words-0");
    expect(offered().props("options")).toEqual(["the fireplace of 31 on the left"]);

    await wrapper.findAll(".la-source")[2].trigger("click");
    await flushPromises();
    expect(api.locationPictureThings).toHaveBeenLastCalledWith(33);
    expect(offered().props("options")).toEqual(["the fireplace of 33 on the left"]);

    // Back to a picture already read: its things again, not asked twice.
    await wrapper.findAll(".la-source")[0].trigger("click");
    await flushPromises();
    expect(offered().props("options")).toEqual(["the fireplace of 31 on the left"]);
    expect(api.locationPictureThings).toHaveBeenCalledTimes(2);

    const light = wrapper
      .findAllComponents(BaseModelInput)
      .find((c) => c.vm.$attrs["data-testid"] === "la-light");
    expect(light.props("options")).toContain("candlelight");
  });

  it("zooms a picture full size and can start from it there", async () => {
    const wrapper = mountDialog();
    await flushPromises();
    await wrapper.findAll('[data-testid="la-zoom-open"]')[3].trigger("click");
    await flushPromises();
    const zoom = wrapper.findComponent(ZoomPopout);
    expect(zoom.props("open")).toBe(true);
    expect(zoom.props("src")).toBe("/media/34.png");

    // The pop-out is a layer in <body>.
    document.body.querySelector('[data-testid="la-zoom-choose"]').click();
    zoom.vm.$emit("close");
    await flushPromises();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(api.runWorkflowCard.mock.calls[0][0].inputs[0].picture_id).toBe(34);
  });

  it("sends a wide picture drawn from back to the Scrapheap when the new location is discarded", async () => {
    api.listWorkflowCards.mockResolvedValue({
      cards: [
        { id: "manual:wide", name: "MiniMax H3 Image T2I (PixlStash)" },
        { id: "manual:shots", name: "MiniMax H3 Location Shots (PixlStash)" },
        { id: "manual:restore", name: "MiniMax H3 Restore a Frame (PixlStash)" },
      ],
    });
    api.getWorkflowCard.mockResolvedValue({ card: { defaults: [{ slot_label: "core:w", input_name: "width" }] } });
    api.buildSheetPrompt.mockResolvedValue({ prompt: "WIDE", width: 2560, height: 1440 });
    const shotRuns = api.runWorkflowCard.getMockImplementation();
    api.runWorkflowCard.mockImplementation(async (body) =>
      body.workflow_id === "manual:wide"
        ? { prompts: [{ run_id: "run-w1" }, { run_id: "run-w2" }] }
        : shotRuns(body),
    );
    Object.assign(OUTPUTS, { "run-w1": [41], "run-w2": [42] });
    api.deletePictures.mockResolvedValue({});
    const wrapper = mount(LocationAnglesDialog, { props: { open: true, location: null } });
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a yard");
    await wrapper.find('[data-testid="la-wide"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(api.restoreScrapheap).toHaveBeenCalledWith([41]);
    api.deletePictures.mockClear();

    await wrapper.findAll("button").find((b) => b.text() === "Discard").trigger("click");
    await flushPromises();
    expect(api.deletePictures).toHaveBeenCalledWith([41]);
  });

  /** A new location's dialog with the wide workflow ready. `llms` maps each
   * extra card's name to its text encoder loader's type; every MiniMax card
   * encodes with MiniMax H3's. */
  function newLocation({ llms = { "Krea 2 Scene (PixlStash)": "krea2" } } = {}) {
    const extra = Object.keys(llms).map((name, i) => ({ id: `manual:llm${i}`, name }));
    api.listWorkflowCards.mockResolvedValue({
      cards: [
        { id: "manual:wide", name: "MiniMax H3 Image T2I (PixlStash)" },
        { id: "manual:shots", name: "MiniMax H3 Location Shots (PixlStash)" },
        { id: "manual:restore", name: "MiniMax H3 Restore a Frame (PixlStash)" },
        ...extra,
      ],
    });
    api.exportWorkflow.mockImplementation(async (id) => {
      const card = extra.find((c) => c.id === id);
      const type = card ? llms[card.name] : "minimax";
      return {
        workflow: {
          4: { class_type: "CLIPLoader", inputs: { clip_name: `${type}.safetensors`, type, junk: "x" } },
          5: { class_type: "VAELoader", inputs: { vae_name: "vae.safetensors" } },
        },
      };
    });
    api.getWorkflowCard.mockResolvedValue({
      card: { defaults: [{ slot_label: "core:w", input_name: "width" }] },
    });
    api.buildSheetPrompt.mockResolvedValue({ prompt: "WIDE", negative: "NEG", width: 2560, height: 1440 });
    const shotRuns = api.runWorkflowCard.getMockImplementation();
    let round = 0;
    api.runWorkflowCard.mockImplementation(async (body) => {
      if (body.workflow_id !== "manual:wide") return shotRuns(body);
      round += 1;
      return { prompts: [1, 2].map((n) => ({ run_id: `run-w${round}-${n}` })) };
    });
    Object.assign(OUTPUTS, {
      "run-w1-1": [41], "run-w1-2": [42], "run-w2-1": [51], "run-w2-2": [52],
    });
    return mount(LocationAnglesDialog, { props: { open: true, location: null } });
  }

  it("shows the prompt the place is drawn with, read-only, and draws with it", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout"] });
    const wrapper = newLocation();
    await flushPromises();
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a pub");
    await vi.advanceTimersByTimeAsync(500);
    vi.useRealTimers();
    expect(api.buildSheetPrompt).toHaveBeenCalledWith({
      kind: "location",
      description: "a pub",
      single: true,
      megapixels: 8,
      style: "photo",
    });
    const shown = wrapper.find('[data-testid="la-prompt"]');
    expect(shown.text()).toBe("WIDE");
    // One field to write in: the prompt is shown, not edited.
    expect(shown.find("textarea").exists()).toBe(false);
    expect(wrapper.findAll("textarea")).toHaveLength(1);
    await wrapper.find('[data-testid="la-wide"]').trigger("click");
    await flushPromises();
    expect(api.runWorkflowCard.mock.calls[0][0].prompt).toBe("WIDE");
  });

  it("writes the prompt once the typing rests, from the place as it ends", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const wrapper = newLocation();
    api.buildSheetPrompt.mockImplementation(async ({ description }) => ({ prompt: `WIDE ${description}` }));
    await flushPromises();
    const place = wrapper.find('[data-testid="la-description"] textarea');
    await place.setValue("a pub");
    await vi.advanceTimersByTimeAsync(100);
    await place.setValue("a barn");
    await vi.advanceTimersByTimeAsync(500);
    vi.useRealTimers();
    expect(api.buildSheetPrompt.mock.calls.map((c) => c[0].description)).toEqual(["a barn"]);
    expect(wrapper.find('[data-testid="la-prompt"]').text()).toBe("WIDE a barn");
  });

  it("never shows the prompt of a place typed over while it was being written", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    let pub;
    const wrapper = newLocation();
    api.buildSheetPrompt.mockImplementation(({ description }) =>
      description === "a pub"
        ? new Promise((resolve) => (pub = resolve))
        : Promise.resolve({ prompt: `WIDE ${description}` }),
    );
    await flushPromises();
    const place = wrapper.find('[data-testid="la-description"] textarea');
    await place.setValue("a pub");
    await vi.advanceTimersByTimeAsync(500);
    await place.setValue("a barn");
    await vi.advanceTimersByTimeAsync(500);
    vi.useRealTimers();
    pub({ prompt: "WIDE a pub" });
    await flushPromises();
    expect(wrapper.find('[data-testid="la-prompt"]').text()).toBe("WIDE a barn");
  });

  it("draws four new wide pictures in place of the four shown, from the place as changed", async () => {
    const wrapper = newLocation();
    await flushPromises();
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a pub");
    await wrapper.find('[data-testid="la-wide"]').trigger("click");
    await flushPromises();
    const ids = () => wrapper.findAll(".la-source img").map((i) => i.attributes("src"));
    expect(ids()).toEqual(["/thumb/41.webp", "/thumb/42.webp"]);
    // Two of the four asked for: said, not left to be noticed.
    expect(wrapper.find('[data-testid="la-wide-short"]').text()).toContain("2 of the 4");
    // The prompt it drew with is the one shown.
    expect(wrapper.find('[data-testid="la-prompt-again"]').text()).toBe("WIDE");
    api.buildSheetPrompt.mockImplementation(async ({ description }) => ({ prompt: `WIDE ${description}` }));
    await wrapper.find('[data-testid="la-description-again"] textarea').setValue("a pub at dusk");
    // Too little detail: drawn again larger, from the same step.
    await wrapper.find('[data-testid="la-size-16"]').trigger("click");
    await wrapper.find('[data-testid="la-wide-again"]').trigger("click");
    await flushPromises();
    expect(api.buildSheetPrompt).toHaveBeenLastCalledWith(expect.objectContaining({ megapixels: 16 }));
    expect(api.runWorkflowCard.mock.calls[1][0]).toMatchObject({ prompt: "WIDE a pub at dusk", count: 4, hold: true });
    expect(ids()).toEqual(["/thumb/51.webp", "/thumb/52.webp"]);
    expect(wrapper.find('[data-testid="la-source-0"]').attributes("aria-checked")).toBe("true");
  });

  it("finds the LLM again after a session change, never the last library's", async () => {
    const wrapper = newLocation();
    await flushPromises();
    expect(wrapper.find('[data-testid="la-embellish"]').exists()).toBe(true);
    // The new library's workflows encode with no LLM.
    api.exportWorkflow.mockImplementation(async () => ({ workflow: {} }));
    useLocationDrawStore().reset();
    await wrapper.setProps({ open: false });
    await wrapper.setProps({ open: true });
    await flushPromises();
    expect(wrapper.find('[data-testid="la-embellish"]').exists()).toBe(false);
  });

  it("embellishes the place with Krea 2's encoder, and only with one that can write", async () => {
    api.embellishPrompt.mockResolvedValue({ prompt: "A richer pub." });
    const wrapper = newLocation();
    await flushPromises();
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a pub");
    await wrapper.find('[data-testid="la-embellish"]').trigger("click");
    await flushPromises();
    // The place is rewritten, never the prompt around it: what keeps the
    // place empty is added after, so no rewrite can drop it.
    expect(api.embellishPrompt).toHaveBeenCalledWith(
      { class_type: "CLIPLoader", inputs: { clip_name: "krea2.safetensors", type: "krea2" } },
      "a pub",
      expect.stringMatching(/^embellish-/),
    );
    expect(wrapper.find('[data-testid="la-description"] textarea').element.value).toBe("A richer pub.");
    wrapper.unmount();

    // Without Krea 2, Qwen-Image's encoder.
    api.embellishPrompt.mockClear();
    const qwen = newLocation({ llms: { "Qwen-Image 2.1 Sheet": "qwen_image" } });
    await flushPromises();
    await qwen.find('[data-testid="la-description"] textarea').setValue("a pub");
    await qwen.find('[data-testid="la-embellish"]').trigger("click");
    await flushPromises();
    expect(api.embellishPrompt.mock.calls[0][0].inputs.type).toBe("qwen_image");
    qwen.unmount();

    // MiniMax H3's encoder only writes commas: no Embellish with it alone.
    const minimax = newLocation({ llms: {} });
    await flushPromises();
    expect(minimax.find('[data-testid="la-embellish"]').exists()).toBe(false);
  });

  it("shows the picture it started from beside the views, and zooms through them from it", async () => {
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    const original = wrapper.find('[data-testid="la-original"]');
    expect(original.find("img").attributes("src")).toBe("/thumb/31.webp");
    expect(original.text()).toContain("Started from");

    await original.find('[data-testid="la-zoom-open"]').trigger("click");
    await flushPromises();
    const zoom = wrapper.findComponent(ZoomPopout);
    expect(zoom.props("caption")).toBe("The picture you started from");
    expect(zoom.props("hasNext")).toBe(true);
    zoom.vm.$emit("next");
    await flushPromises();
    expect(zoom.props("src")).toBe("/media/601.png");
    // Kept from the zoom, without leaving it.
    document.body.querySelector('[data-testid="la-zoom-keep"]').click();
    await flushPromises();
    zoom.vm.$emit("close");
    await flushPromises();
    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    expect(api.bulkAddPicturesToSet).toHaveBeenCalledWith(30, [500, 603]);
  });

  it("asks for as many new views as picked, in a video two seconds longer a view", async () => {
    api.buildLocationShotsPrompt.mockResolvedValue({ prompt: "SHOTS PROMPT", seconds: 10 });
    api.takeLocationShots.mockResolvedValue({ picture_ids: [701, 702, 703, 704] });
    const wrapper = mountDialog();
    const count = wrapper.findComponent('[data-testid="la-view-count"]');
    const presets = () =>
      wrapper.findAllComponents({ name: "AppSelect" })
        .filter((c) => /la-preset-/.test(c.attributes("data-testid") ?? ""))
        .map((c) => c.props("modelValue"));
    expect(presets()).toEqual(["closer", "opposite", "reverse"]);
    expect(wrapper.text()).toContain("8 s of video");

    // One row: the first keeps its words; then four: a fourth preset is added.
    await wrapper.findAll(".la-shot input.tbm-input")[0].setValue("the fireplace");
    await count.vm.$emit("update:modelValue", 1);
    expect(presets()).toEqual(["closer"]);
    await count.vm.$emit("update:modelValue", 4);
    expect(presets()).toEqual(["closer", "opposite", "reverse", "left"]);
    expect(wrapper.text()).toContain("10 s of video");

    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    const asked = api.buildLocationShotsPrompt.mock.calls[0][0].shots;
    expect(asked).toHaveLength(4);
    expect(asked[0].words).toBe("the fireplace");
    const video = api.runWorkflowCard.mock.calls[0][0];
    expect(video.values).toEqual([{ slot_label: "core:dur", input_name: "value", value: 10 }]);
    expect(api.takeLocationShots).toHaveBeenCalledWith(500, 4, false);
  });

  it("films between two of the location's pictures when a second is Ctrl-clicked", async () => {
    api.listWorkflowCards.mockResolvedValue({
      cards: [
        { id: "manual:shots", name: "MiniMax H3 Location Shots (PixlStash)" },
        { id: "manual:firstlast", name: "MiniMax H3 Location Shots, First and Last (PixlStash)" },
        { id: "manual:restore", name: "MiniMax H3 Restore a Frame (PixlStash)" },
      ],
    });
    const restoreInputs = api.preflightWorkflowRun.getMockImplementation();
    api.preflightWorkflowRun.mockImplementation(async (body) =>
      body.workflow_id === "manual:firstlast"
        ? {
            groups: [{
              reasons: [{ code: "picture_input_unfilled" }],
              picture_inputs: [
                // The last shot's loader first: matched by title, not order.
                { slot_label: "core:z9", title: "The location, last shot", input_name: "image", mode: "picker" },
                { slot_label: "core:a1", title: "The location", input_name: "image", mode: "picker" },
              ],
            }],
          }
        : restoreInputs(body),
    );
    api.runWorkflowCard.mockImplementation(async ({ workflow_id }) => ({
      prompts: [{ run_id: workflow_id === "manual:firstlast" ? "run-video" : `run-r${Math.random()}` }],
    }));
    api.getRunOutcome.mockImplementation(async (key) => ({
      status: "completed",
      picture_ids: key === "run-video" ? [500] : [600 + Number(String(key).length)],
    }));
    const wrapper = mountDialog();
    expect(wrapper.text()).toContain("From these pictures");
    expect(wrapper.text()).toContain("8 s of video");
    await wrapper.find('[data-testid="la-source-2"]').trigger("click", { ctrlKey: true });
    const badges = wrapper.findAll(".la-source__end").map((b) => b.text());
    expect(badges).toEqual(["Start", "End"]);
    expect(wrapper.text()).toContain("10 s of video");

    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(api.buildLocationShotsPrompt.mock.calls[0][0].last_picture).toBe(true);
    const video = api.runWorkflowCard.mock.calls[0][0];
    expect(video.workflow_id).toBe("manual:firstlast");
    expect(video.inputs).toEqual([
      { slot_label: "core:a1", input_name: "image", picture_id: 31 },
      { slot_label: "core:z9", input_name: "image", picture_id: 33 },
    ]);
    expect(api.takeLocationShots).toHaveBeenCalledWith(500, 3, true);
    expect(wrapper.find('[data-testid="la-original-end"] img').attributes("src")).toBe("/thumb/33.webp");
  });

  it("sends the frames of a discarded draw to the Scrapheap, and none on a session change", async () => {
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="la-discard"]').trigger("click");
    await flushPromises();
    // The video and the frames: library pictures no Use took.
    expect(api.deletePictures).toHaveBeenCalledWith([500, 701, 702, 703]);

    api.deletePictures.mockClear();
    // A second draw whose every restore makes a view, so it reaches the pick.
    api.getRunOutcome.mockImplementation(async (key) => ({
      status: "completed",
      picture_ids: key === "run-video" ? [500] : [601],
    }));
    wrapper.unmount();
    const again = mountDialog();
    await again.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    useLocationDrawStore().reset();
    await flushPromises();
    expect(api.deletePictures).not.toHaveBeenCalled();
  });

  it("never takes a used draw's video, and drops a failed draw's", async () => {
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    api.deletePictures.mockClear();
    // Open again, then Cancel: nothing of the used draw goes anywhere.
    await wrapper.setProps({ open: false });
    await wrapper.setProps({ open: true });
    await wrapper.findAll("button").find((b) => b.text() === "Cancel").trigger("click");
    await flushPromises();
    expect(api.deletePictures).not.toHaveBeenCalled();

    // A restore that makes nothing fails the draw: its video and frames go.
    api.getRunOutcome.mockImplementation(async (key) => ({
      status: "completed",
      picture_ids: key === "run-video" ? [500] : [],
    }));
    const failing = mountDialog();
    await failing.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(failing.find(".la-error").exists()).toBe(true);
    expect(api.deletePictures).toHaveBeenCalledWith([500, 701, 702, 703]);
  });

  it("starts from the zoomed picture alone, never the end picture twice", async () => {
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-source-2"]').trigger("click", { ctrlKey: true });
    await wrapper.findAll('[data-testid="la-zoom-open"]')[2].trigger("click");
    await flushPromises();
    document.body.querySelector('[data-testid="la-zoom-choose"]').click();
    await flushPromises();
    expect(wrapper.findAll(".la-source__end")).toHaveLength(0);
    expect(wrapper.find('[data-testid="la-source-2"]').attributes("aria-checked")).toBe("true");
    expect(wrapper.find('[data-testid="la-source-0"]').attributes("aria-checked")).toBe("false");
  });

  it("films from one picture again after a plain click", async () => {
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-source-2"]').trigger("click", { ctrlKey: true });
    await wrapper.find('[data-testid="la-source-1"]').trigger("click");
    expect(wrapper.findAll(".la-source__end")).toHaveLength(0);
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(api.runWorkflowCard.mock.calls[0][0]).toMatchObject({
      workflow_id: "manual:shots",
      inputs: [{ slot_label: "core:a1", input_name: "image", picture_id: 32 }],
    });
    expect(api.takeLocationShots).toHaveBeenCalledWith(500, 3, false);
  });

  it("films at the workflow's own length when it has no duration to set", async () => {
    api.getWorkflowFormInputs.mockResolvedValue({ nodes: [] });
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(api.runWorkflowCard.mock.calls[0][0].values).toBeUndefined();
  });

  it("sends the views a failed Use brought back to the Scrapheap when it is discarded", async () => {
    api.bulkAddPicturesToSet.mockRejectedValueOnce(new Error("offline"));
    api.deletePictures.mockResolvedValue({});
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    expect(api.restoreScrapheap).toHaveBeenCalledWith([601, 603]);
    expect(wrapper.emitted("done")).toBeUndefined();

    await wrapper.findAll("button").find((b) => b.text() === "Discard").trigger("click");
    await flushPromises();
    expect(api.deletePictures).toHaveBeenCalledWith([601, 603]);
  });

  it("makes a new location of the chosen wide picture alone, filming nothing", async () => {
    api.listWorkflowCards.mockResolvedValue({
      cards: [{ id: "manual:wide", name: "MiniMax H3 Image T2I (PixlStash)" }],
    });
    api.getWorkflowCard.mockResolvedValue({
      card: { defaults: [{ slot_label: "core:w", input_name: "width" }] },
    });
    api.buildSheetPrompt.mockResolvedValue({ prompt: "WIDE", negative: "", width: 2560, height: 1440 });
    api.runWorkflowCard.mockResolvedValue({ prompts: [1, 2, 3, 4].map((n) => ({ run_id: `run-w${n}` })) });
    Object.assign(OUTPUTS, { "run-w1": [41], "run-w2": [42], "run-w3": [43], "run-w4": [44] });
    api.createPictureSet.mockResolvedValue({ picture_set: { id: 80, name: "Snowy trail" } });

    const wrapper = mount(LocationAnglesDialog, { props: { open: true, location: null } });
    // Not before there is a picture to use.
    expect(wrapper.find('[data-testid="la-use-alone"]').exists()).toBe(false);
    await wrapper.find('[data-testid="la-name"] input').setValue("Snowy trail");
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a snowy trail");
    await wrapper.find('[data-testid="la-wide"]').trigger("click");
    await flushPromises();
    await wrapper.findAll(".la-source")[2].trigger("click");
    await wrapper.find('[data-testid="la-use-alone"]').trigger("click");
    await flushPromises();

    // Only the wide pictures ran: no video, no restore.
    expect(api.runWorkflowCard).toHaveBeenCalledTimes(1);
    expect(api.restoreScrapheap).toHaveBeenCalledWith([43]);
    expect(api.bulkAddPicturesToSet).toHaveBeenCalledWith(80, [43]);
    expect(api.listSetInStudio).toHaveBeenCalledWith(80, "location");
    expect(wrapper.emitted("done")[0]).toEqual([0, { id: 80, name: "Snowy trail" }, [43]]);
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("offers no picture-alone Use when adding angles to a location", () => {
    expect(mountDialog().find('[data-testid="la-use-alone"]').exists()).toBe(false);
  });

  it("offers the 2×2 sheet instead of a new location's video", async () => {
    const wrapper = mount(LocationAnglesDialog, { props: { open: true, location: null } });
    const field = wrapper.get('[data-testid="la-description"] textarea');
    expect(field.element.rows).toBeGreaterThanOrEqual(5);
    await field.setValue("a walled garden");
    await wrapper.get('[data-testid="la-name"] input').setValue("Garden");
    await wrapper.get('[data-testid="la-style-custom"]').trigger("click");
    await wrapper.get('[data-testid="la-custom-style"] input').setValue("ink wash");
    await wrapper.get('[data-testid="la-sheet"]').trigger("click");
    expect(wrapper.emitted("sheet")).toEqual([[{
      name: "Garden", description: "a walled garden", style: "custom", custom_style: "ink wash",
    }]]);
    await wrapper.setProps({ open: false });
    useSheetDrawsStore().keep("location:", {
      snapshot: { phase: "describe", form: { description: "a winter garden" } },
    });
    await wrapper.setProps({ open: true });
    expect(wrapper.find('[data-testid="la-custom-style"]').exists()).toBe(false);
    await wrapper.get('[data-testid="la-style-custom"]').trigger("click");
    expect(wrapper.get('[data-testid="la-custom-style"] input').element.value).toBe("");
    await wrapper.get('[data-testid="la-sheet"]').trigger("click");
    expect(wrapper.emitted("sheet").at(-1)).toEqual([null]);
    wrapper.unmount();
  });

  it.each([
    { phase: "drawing" },
    { phase: "pick" },
    { phase: "describe", runs: [{ key: "run-1" }] },
    { phase: "describe", order: [41] },
  ])("resumes a sheet without replacing its prompt or losing the draft ($phase)", async (snapshot) => {
    useSheetDrawsStore().keep("location:", { snapshot });
    const wrapper = mount(LocationAnglesDialog, { props: { open: true, location: null } });
    const field = wrapper.get('[data-testid="la-description"] textarea');
    await field.setValue("a garden");
    await wrapper.get('[data-testid="la-sheet"]').trigger("click");
    expect(wrapper.emitted("sheet")).toEqual([[null]]);
    expect(field.element.value).toBe("a garden");
    wrapper.unmount();
  });

  it("keeps the views a video with too few shots made, numbered rather than misnamed", async () => {
    api.takeLocationShots.mockResolvedValue({ picture_ids: [701, 702] });
    api.checkLocationShots.mockResolvedValue({
      views: [
        { frame_id: 701, restored_id: 601, ok: true, reason: "" },
        { frame_id: 702, restored_id: 602, ok: true, reason: "" },
      ],
    });
    const wrapper = mountDialog();
    expect(wrapper.find('[data-testid="la-count"]').exists()).toBe(false);
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();

    expect(api.runWorkflowCard.mock.calls).toHaveLength(3); // the video and two restores
    expect(wrapper.find('[data-testid="la-count"]').text()).toContain("2 of the 3 views");
    const names = wrapper.findAll(".la-view:not(.la-view--original) .la-view__foot").map((foot) => foot.text());
    expect(names).toEqual(["View 1", "View 2"]);
  });

  it("keeps Discard out of reach while the kept views are being put away", async () => {
    let finish;
    api.bulkAddPicturesToSet.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    const discard = () => wrapper.findAll("button").find((b) => b.text() === "Discard");
    expect(discard().attributes("disabled")).toBeDefined();
    finish({});
    await flushPromises();
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("leaves out a view whose restore makes nothing, and stops when none makes anything", async () => {
    api.getRunOutcome.mockImplementation(async (key) => ({
      status: "completed",
      picture_ids: key === "run-r2" ? [] : OUTPUTS[key],
    }));
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(api.checkLocationShots).toHaveBeenCalledWith(31, [
      { frame_id: 701, restored_id: 601 },
      { frame_id: 703, restored_id: 603 },
    ]);
    expect(wrapper.find('[data-testid="la-unrestored"]').text()).toContain("A restore run made nothing.");
    wrapper.unmount();

    api.checkLocationShots.mockClear();
    api.getRunOutcome.mockImplementation(async (key) => ({
      status: "completed",
      picture_ids: key === "run-video" ? OUTPUTS[key] : [],
    }));
    const again = mountDialog();
    await again.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(api.checkLocationShots).not.toHaveBeenCalled();
    expect(again.text()).toContain("A restore run made nothing");
  });

  it("rides out one lost answer while following its runs", async () => {
    vi.useFakeTimers();
    const outcome = api.getRunOutcome.getMockImplementation();
    api.getRunOutcome.mockRejectedValueOnce(new Error("network")).mockImplementation(outcome);
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await vi.advanceTimersByTimeAsync(20000);
    vi.useRealTimers();
    expect(api.stopRun).not.toHaveBeenCalled();
    expect(api.checkLocationShots).toHaveBeenCalled();
  });

  it("rides out a lost answer that hits every restore in one pass", async () => {
    vi.useFakeTimers();
    const outcome = api.getRunOutcome.getMockImplementation();
    const missed = new Set();
    api.getRunOutcome.mockImplementation(async (key) => {
      if (key.startsWith("run-r") && !missed.has(key)) {
        missed.add(key);
        throw new Error("network");
      }
      return outcome(key);
    });
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await vi.advanceTimersByTimeAsync(20000);
    vi.useRealTimers();
    expect(missed.size).toBe(3);
    expect(api.stopRun).not.toHaveBeenCalled();
    expect(api.checkLocationShots).toHaveBeenCalled();
  });

  it("keeps the other views when one restore fails, named as they were asked for", async () => {
    api.getRunOutcome.mockImplementation(async (key) =>
      key === "run-r2"
        ? { status: "failed", message: "SamplerCustomAdvanced failed: RuntimeError Fault failed: 2" }
        : { status: "completed", picture_ids: OUTPUTS[key] },
    );
    api.checkLocationShots.mockResolvedValue({
      views: [
        { frame_id: 701, restored_id: 601, ok: true, reason: "" },
        { frame_id: 703, restored_id: 603, ok: true, reason: "" },
      ],
    });
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(api.stopRun).not.toHaveBeenCalled();
    expect(api.checkLocationShots).toHaveBeenCalledWith(31, [
      { frame_id: 701, restored_id: 601 },
      { frame_id: 703, restored_id: 603 },
    ]);
    expect(wrapper.find('[data-testid="la-unrestored"]').text()).toBe(
      "One view couldn't be restored, so it is left out: SamplerCustomAdvanced failed: RuntimeError Fault failed: 2. Draw again for it.",
    );
    // The video made all three: the count line does not blame it.
    expect(wrapper.find('[data-testid="la-count"]').exists()).toBe(false);
    const names = wrapper.findAll(".la-view:not(.la-view--original) .la-view__foot").map((foot) => foot.text());
    expect(names).toEqual(["Closer", "Reverse"]);
    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    // The frame of the view left out goes to the Scrapheap with the others.
    expect(api.deletePictures).toHaveBeenCalledWith([701, 702, 703]);
  });

  it("stops with the reason when every restore fails", async () => {
    api.getRunOutcome.mockImplementation(async (key) =>
      key === "run-video"
        ? { status: "completed", picture_ids: OUTPUTS[key] }
        : { status: "failed", message: "Out of memory." },
    );
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(api.checkLocationShots).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("Couldn't draw more angles. Out of memory.");
  });

  it("says why the restores wait while none of them draws", async () => {
    const tasks = useTasksStore();
    api.getRunOutcome.mockImplementation(async (key) =>
      key === "run-video" ? { status: "completed", picture_ids: OUTPUTS[key] } : { status: "waiting", picture_ids: [] },
    );
    tasks.comfyuiRuns = ["run-r1", "run-r2", "run-r3"].map((run_id) => ({ run_id, status: "waiting" }));
    tasks.resources = {
      leases: [
        {
          id: "lease-1",
          state: "waiting",
          tenant: "comfyui",
          run_id: "run-r1",
          waiting_reason: { text: "ComfyUI is busy with work started outside PixlStash." },
        },
      ],
    };
    vi.useFakeTimers({ toFake: ["setTimeout"] });
    const wrapper = mountDialog();
    try {
      await wrapper.find('[data-testid="la-draw"]').trigger("click");
      await vi.advanceTimersByTimeAsync(10);
      expect(wrapper.find('[data-testid="la-held-up"]').text()).toBe(
        "Waiting for the GPU: ComfyUI is busy with work started outside PixlStash.",
      );
      // Granted, but behind work in ComfyUI that is not the draw's.
      tasks.resources = { leases: [] };
      tasks.comfyuiRuns = ["run-r1", "run-r2", "run-r3"].map((run_id) => ({ run_id, status: "queued" }));
      await vi.advanceTimersByTimeAsync(3000);
      expect(wrapper.find('[data-testid="la-held-up"]').text()).toBe("Queued in ComfyUI behind other work.");
      // One of them draws: nothing to explain.
      tasks.comfyuiRuns = [{ run_id: "run-r1", status: "running" }, ...tasks.comfyuiRuns.slice(1)];
      await vi.advanceTimersByTimeAsync(3000);
      expect(wrapper.find('[data-testid="la-held-up"]').exists()).toBe(false);
      // A run Tasks does not list may be the one drawing: nothing is claimed.
      tasks.comfyuiRuns = tasks.comfyuiRuns.slice(1).map((run) => ({ ...run, status: "queued" }));
      await vi.advanceTimersByTimeAsync(3000);
      expect(wrapper.find('[data-testid="la-held-up"]').exists()).toBe(false);
    } finally {
      vi.useRealTimers();
      wrapper.unmount();
    }
  });

  it("says so when a built-in it draws with is gone, and runs nothing", async () => {
    api.listWorkflowCards.mockResolvedValue({
      cards: [{ id: "manual:shots", name: "MiniMax H3 Location Shots (PixlStash)" }],
    });
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(api.runWorkflowCard).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("Restore a Frame (PixlStash) is not in Workflows");
  });

  it("goes on in the background when closed mid-draw, and shows how far it has got", async () => {
    let videoDone = false;
    api.getRunOutcome.mockImplementation(async (key) =>
      key === "run-video" && !videoDone
        ? { status: "running", picture_ids: [] }
        : { status: "completed", picture_ids: OUTPUTS[key] },
    );
    const draws = useLocationDrawStore();
    const push = vi.spyOn(useNoticeStore(), "push");
    // Only the polls' waits, not the clock: Vue drops an event stamped before
    // its handler was attached, and a button drawn under an advanced fake
    // clock would ignore every click once real time is back.
    vi.useFakeTimers({ toFake: ["setTimeout"] });
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await vi.advanceTimersByTimeAsync(10);
    expect(draws.job).toMatchObject({
      locationId: 30,
      name: "The pub",
      status: "Filming the place…",
      // How many placeholders the location's lightbox shows.
      count: 3,
      making: "views",
    });
    await wrapper.find('[data-testid="la-background"]').trigger("click");
    expect(wrapper.emitted("close")).toHaveLength(1);
    await wrapper.setProps({ open: false });
    // The video finishes with the dialog shut: the draw takes the frames on.
    videoDone = true;
    await vi.advanceTimersByTimeAsync(10000);
    vi.useRealTimers();
    await flushPromises();
    expect(api.stopRun).not.toHaveBeenCalled();
    expect(api.takeLocationShots).toHaveBeenCalledWith(500, 3, false);
    expect(draws.job).toMatchObject({ locationId: 30, ready: true, fraction: 1 });
    expect(push).toHaveBeenCalledWith(
      expect.objectContaining({ text: "The new views of The pub are ready to pick." }),
    );
    // Opened again, it is where the draw got to, not a fresh start.
    await wrapper.setProps({ open: true });
    expect(wrapper.find('[data-testid="la-use"]').exists()).toBe(true);
    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    expect(draws.job).toBeNull();
  });

  it("drops a draw when the session changes, stopping its runs and touching no picture", async () => {
    api.getRunOutcome.mockResolvedValue({ status: "running", picture_ids: [] });
    const draws = useLocationDrawStore();
    vi.useFakeTimers({ toFake: ["setTimeout"] });
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await vi.advanceTimersByTimeAsync(10);
    draws.reset();
    api.getRunOutcome.mockResolvedValue({ status: "completed", picture_ids: [500] });
    await vi.advanceTimersByTimeAsync(10000);
    vi.useRealTimers();
    expect(api.stopRun).toHaveBeenCalledWith("run-video");
    expect(api.takeLocationShots).not.toHaveBeenCalled();
    // Another library's ids: never sent anywhere from this one.
    expect(api.deletePictures).not.toHaveBeenCalled();
    expect(draws.job).toBeNull();
    // Still More angles of this location, not the new-location form.
    expect(wrapper.find('[data-testid="la-draw"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="la-wide"]').exists()).toBe(false);
  });

  it("hears no report from a poll still out when the draw was stopped", async () => {
    const answers = [];
    api.getRunOutcome.mockImplementation(
      () => new Promise((resolve) => answers.push(() => resolve({ status: "running", picture_ids: [] }))),
    );
    const draws = useLocationDrawStore();
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(answers).toHaveLength(1); // the video's poll, out
    await wrapper.find('[data-testid="la-stop"]').trigger("click");
    answers[0]();
    await flushPromises();
    expect(draws.job).toBeNull();
  });

  it("leaves no draw behind a session change while wide pictures wait to be chosen", async () => {
    const wrapper = newLocation();
    await flushPromises();
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a pub");
    await wrapper.find('[data-testid="la-wide"]').trigger("click");
    await flushPromises();
    const draws = useLocationDrawStore();
    expect(draws.job).toMatchObject({ locationId: null, ready: true });
    draws.reset();
    await flushPromises();
    expect(draws.job).toBeNull();
    expect(api.deletePictures).not.toHaveBeenCalled();
  });

  it("stops following its runs when stopped mid-draw", async () => {
    api.getRunOutcome.mockResolvedValue({ status: "running", picture_ids: [] });
    const draws = useLocationDrawStore();
    vi.useFakeTimers();
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await vi.advanceTimersByTimeAsync(10);
    await wrapper.find('[data-testid="la-stop"]').trigger("click");
    // The video then finishes: a draw still following it would take frames.
    api.getRunOutcome.mockResolvedValue({ status: "completed", picture_ids: [500] });
    await vi.advanceTimersByTimeAsync(10000);
    vi.useRealTimers();
    expect(api.stopRun).toHaveBeenCalledWith("run-video");
    expect(api.takeLocationShots).not.toHaveBeenCalled();
    expect(draws.job).toBeNull();
    expect(wrapper.find('[data-testid="la-draw"]').exists()).toBe(true);
    expect(wrapper.find(".la-error").exists()).toBe(false);
  });

  it("never takes a video a Use put in its set, even when clearing its frames fails", async () => {
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    // The video and the kept views go into the set; clearing the frames then fails.
    api.deletePictures.mockRejectedValueOnce(new Error("offline"));
    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    expect(api.bulkAddPicturesToSet).toHaveBeenCalledWith(30, [500, 601, 603]);
    expect(wrapper.find(".la-error").exists()).toBe(true);

    api.deletePictures.mockClear();
    await wrapper.find('[data-testid="la-discard"]').trigger("click");
    await flushPromises();
    // The frames the Use could not clear go now; the location's video stays.
    expect(api.deletePictures).toHaveBeenCalledWith([701, 702, 703]);
    expect(api.deletePictures.mock.calls.some(([ids]) => ids.includes(500))).toBe(false);
  });

  it("starts no run for a draw stopped while it was still getting its workflows", async () => {
    let answer;
    api.listWorkflowCards.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="la-stop"]').trigger("click");
    answer({
      cards: [
        { id: "manual:shots", name: "MiniMax H3 Location Shots (PixlStash)" },
        { id: "manual:restore", name: "MiniMax H3 Restore a Frame (PixlStash)" },
      ],
    });
    await flushPromises();
    expect(api.buildLocationShotsPrompt).not.toHaveBeenCalled();
    expect(api.runWorkflowCard).not.toHaveBeenCalled();
    expect(wrapper.find(".la-error").exists()).toBe(false);
  });

  it("tells the Studio the views are no longer being made once they are ready to pick", async () => {
    const draws = useLocationDrawStore();
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(wrapper.find('[data-testid="la-discard"]').exists()).toBe(true);
    expect(draws.job).toMatchObject({ ready: true, making: null, count: null });
  });

  it("keeps the start and the end when a double-click zooms a source tile", async () => {
    const wrapper = mountDialog();
    const tile = (i) => wrapper.find(`[data-testid="la-source-${i}"]`);
    // A click with its detail (1 a click, 2 the second of a double-click).
    const click = async (i, init) => {
      tile(i).element.dispatchEvent(new MouseEvent("click", { bubbles: true, ...init }));
      await flushPromises();
    };
    await click(3, { ctrlKey: true, detail: 1 });
    expect(tile(3).text()).toContain("End");
    // A double-click: its first click picks, its second puts the selection back.
    await click(3, { detail: 1 });
    await click(3, { detail: 2 });
    expect(tile(3).text()).toContain("End");
    expect(tile(0).text()).toContain("Start");
  });

  it("keeps the end picture when the zoom starts from another one", async () => {
    const wrapper = mountDialog();
    await flushPromises();
    const tile = (i) => wrapper.find(`[data-testid="la-source-${i}"]`);
    tile(3).element.dispatchEvent(new MouseEvent("click", { bubbles: true, ctrlKey: true, detail: 1 }));
    await flushPromises();
    await wrapper.findAll('[data-testid="la-zoom-open"]')[2].trigger("click");
    await flushPromises();
    // The pop-out is a layer in <body>; an earlier test's may still be there.
    [...document.body.querySelectorAll('[data-testid="la-zoom-choose"]')].at(-1).click();
    await flushPromises();
    expect(tile(2).text()).toContain("Start");
    expect(tile(3).text()).toContain("End");
  });

  it("drops a picture format read for the library the session left", async () => {
    let first;
    api.listPicturesByIds
      .mockImplementationOnce(() => new Promise((resolve) => (first = resolve)))
      .mockImplementationOnce(() => new Promise(() => {}));
    const draws = useLocationDrawStore();
    const wrapper = mountDialog();
    await flushPromises();
    draws.reset();
    await flushPromises();
    await wrapper.setProps({ open: false });
    await wrapper.setProps({ open: true });
    await flushPromises();
    // The last library's answer comes back now: it must not be this one's.
    first([31, 32, 33, 34].map((id) => ({ id, format: "gif" })));
    await flushPromises();
    await wrapper.findAll('[data-testid="la-zoom-open"]')[0].trigger("click");
    await flushPromises();
    expect(wrapper.findComponent(ZoomPopout).props("src")).not.toContain(".gif");
  });

  it("reads again what a picture holds once a session change is followed by a reopen", async () => {
    const draws = useLocationDrawStore();
    const wrapper = mountDialog();
    await flushPromises();
    expect(api.locationPictureThings).toHaveBeenCalledTimes(1);
    draws.reset();
    await flushPromises();
    api.listPicturesByIds.mockClear();
    await wrapper.setProps({ open: false });
    await wrapper.setProps({ open: true });
    await flushPromises();
    // The words read in the library left are not this library's: read again.
    expect(api.locationPictureThings).toHaveBeenCalledTimes(2);
    expect(api.locationPictureThings).toHaveBeenLastCalledWith(31);
    // And each picture's full-size format is read again for the library shown.
    expect(api.listPicturesByIds).toHaveBeenLastCalledWith([31, 32, 33, 34], {
      fields: "grid",
      onlyDeleted: false,
    });
  });

  it("keeps what the owner typed while Embellish was answering", async () => {
    let answer;
    api.embellishPrompt.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const wrapper = newLocation();
    await flushPromises();
    const place = wrapper.find('[data-testid="la-description"] textarea');
    await place.setValue("a pub");
    await wrapper.find('[data-testid="la-embellish"]').trigger("click");
    await flushPromises();
    await place.setValue("a pub by the sea");
    answer({ prompt: "A richer pub." });
    await flushPromises();
    expect(place.element.value).toBe("a pub by the sea");
  });

  it("turns Embellish into Abort while it waits, and Abort stops that rewrite", async () => {
    let refuse;
    api.embellishPrompt.mockReturnValue(new Promise((_, reject) => (refuse = reject)));
    api.stopEmbellish.mockResolvedValue({ stopped: true });
    const wrapper = newLocation();
    await flushPromises();
    const place = wrapper.find('[data-testid="la-description"] textarea');
    await place.setValue("a pub");
    const button = () => wrapper.find('[data-testid="la-embellish"]');
    expect(button().text()).toMatch(/Embellish$/);
    await button().trigger("click");
    await flushPromises();
    expect(button().text()).toMatch(/Abort$/);
    expect(button().attributes("disabled")).toBeUndefined();
    await button().trigger("click");
    await flushPromises();
    // The rewrite it stops is the one it asked for, and no second one starts.
    const ask = api.embellishPrompt.mock.calls[0][2];
    expect(api.stopEmbellish).toHaveBeenCalledWith(ask);
    expect(api.embellishPrompt).toHaveBeenCalledTimes(1);
    expect(button().text()).toMatch(/Embellish$/);
    // The stopped request's 409 is the stop itself, not an error to show.
    refuse(Object.assign(new Error("Stopped."), { response: { status: 409 } }));
    await flushPromises();
    expect(wrapper.find(".la-error").exists()).toBe(false);
    expect(place.element.value).toBe("a pub");
    expect(button().text()).toMatch(/Embellish$/);
  });

  it("stops a waiting Embellish when the dialog goes away", async () => {
    api.embellishPrompt.mockReturnValue(new Promise(() => {}));
    api.stopEmbellish.mockResolvedValue({ stopped: true });
    const wrapper = newLocation();
    await flushPromises();
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a pub");
    await wrapper.find('[data-testid="la-embellish"]').trigger("click");
    await flushPromises();
    wrapper.unmount();
    await flushPromises();
    expect(api.stopEmbellish).toHaveBeenCalledWith(api.embellishPrompt.mock.calls[0][2]);
  });

  it("turns Abort back into Embellish once the rewrite comes back", async () => {
    let answer;
    api.embellishPrompt.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const wrapper = newLocation();
    await flushPromises();
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a pub");
    await wrapper.find('[data-testid="la-embellish"]').trigger("click");
    await flushPromises();
    expect(wrapper.find('[data-testid="la-embellish"]').text()).toMatch(/Abort$/);
    answer({ prompt: "A richer pub." });
    await flushPromises();
    expect(wrapper.find('[data-testid="la-embellish"]').text()).toMatch(/Embellish$/);
    expect(wrapper.find('[data-testid="la-description"] textarea').element.value).toBe(
      "A richer pub.",
    );
    expect(api.stopEmbellish).not.toHaveBeenCalled();
  });

  it("drops an Embellish answer that comes back after the session changed", async () => {
    let answer;
    api.embellishPrompt.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const wrapper = newLocation();
    await flushPromises();
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a pub");
    await wrapper.find('[data-testid="la-embellish"]').trigger("click");
    await flushPromises();
    expect(api.embellishPrompt).toHaveBeenCalled();
    useLocationDrawStore().reset();
    await flushPromises();
    answer({ prompt: "The last library's pub." });
    await flushPromises();
    expect(wrapper.text()).not.toContain("The last library's pub.");
    expect(wrapper.find('[data-testid="la-description"] textarea').element.value).toBe("");
  });

  it("clears a new location's form when the session changes", async () => {
    const draws = useLocationDrawStore();
    const wrapper = mount(LocationAnglesDialog, { props: { open: true, location: null } });
    await wrapper.find('[data-testid="la-name"] input').setValue("Old place");
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a yard");
    draws.reset();
    await flushPromises();
    expect(wrapper.find('[data-testid="la-name"] input').element.value).toBe("");
    expect(wrapper.find('[data-testid="la-description"] textarea').element.value).toBe("");
  });

  it("lets the owner change a name the set could not take, and Use again with it", async () => {
    api.createPictureSet
      .mockRejectedValueOnce(new Error("Network Error"))
      .mockRejectedValueOnce(
        Object.assign(new Error("A set has that name."), { response: { status: 409 } }),
      )
      .mockResolvedValue({ picture_set: { id: 80, name: "Yard 2" } });
    api.bulkAddPicturesToSet.mockResolvedValue({});
    api.listWorkflowCards.mockResolvedValue({
      cards: [
        { id: "manual:wide", name: "MiniMax H3 Image T2I (PixlStash)" },
        { id: "manual:shots", name: "MiniMax H3 Location Shots (PixlStash)" },
        { id: "manual:restore", name: "MiniMax H3 Restore a Frame (PixlStash)" },
      ],
    });
    api.getWorkflowCard.mockResolvedValue({ card: { defaults: [{ slot_label: "core:w", input_name: "width" }] } });
    api.buildSheetPrompt.mockResolvedValue({ prompt: "WIDE", width: 2560, height: 1440 });
    const shotRuns = api.runWorkflowCard.getMockImplementation();
    api.runWorkflowCard.mockImplementation(async (body) =>
      body.workflow_id === "manual:wide" ? { prompts: [{ run_id: "run-w1" }] } : shotRuns(body),
    );
    Object.assign(OUTPUTS, { "run-w1": [41] });
    const wrapper = mount(LocationAnglesDialog, { props: { open: true, location: null } });
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a yard");
    await wrapper.find('[data-testid="la-wide"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    // A failure that is not about the name asks for no new one.
    expect(wrapper.find('[data-testid="la-name-again"]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain("Change the name above");
    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    // The field for the name is where the refusal is shown.
    await wrapper.find('[data-testid="la-name-again"] input').setValue("Yard 2");
    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    expect(api.createPictureSet).toHaveBeenLastCalledWith({ name: "Yard 2", description: "a yard" });
    expect(wrapper.emitted("done")).toHaveLength(1);
  });

  it("keeps a new location's draft across a reopen", async () => {
    const wrapper = mount(LocationAnglesDialog, { props: { open: true, location: null } });
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a yard");
    await wrapper.setProps({ open: false });
    await wrapper.setProps({ open: true });
    await flushPromises();
    expect(wrapper.find('[data-testid="la-description"] textarea').element.value).toBe("a yard");
  });

  it("clears the Studio's making once a new location's wide pictures are ready to choose", async () => {
    api.listWorkflowCards.mockResolvedValue({
      cards: [{ id: "manual:wide", name: "MiniMax H3 Image T2I (PixlStash)" }],
    });
    api.getWorkflowCard.mockResolvedValue({ card: { defaults: [{ slot_label: "core:w", input_name: "width" }] } });
    api.buildSheetPrompt.mockResolvedValue({ prompt: "WIDE", width: 2560, height: 1440 });
    api.runWorkflowCard.mockResolvedValue({ prompts: [{ run_id: "run-w1" }] });
    Object.assign(OUTPUTS, { "run-w1": [41] });
    const draws = useLocationDrawStore();
    const wrapper = mount(LocationAnglesDialog, { props: { open: true, location: null } });
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a yard");
    await wrapper.find('[data-testid="la-wide"]').trigger("click");
    await flushPromises();
    expect(wrapper.find('[data-testid="la-draw"]').exists()).toBe(true);
    expect(draws.job).toMatchObject({ ready: true, making: null, count: null });
  });

  it("draws the wide pictures in the style picked, a custom one from words offered again", async () => {
    localStorage.setItem(
      "pixlstash:characterSheetChoices",
      JSON.stringify({ recent: { custom_style: ["stained glass"] } }),
    );
    api.listWorkflowCards.mockResolvedValue({
      cards: [{ id: "manual:wide", name: "MiniMax H3 Image T2I (PixlStash)" }],
    });
    api.getWorkflowCard.mockResolvedValue({ card: { defaults: [{ slot_label: "core:w", input_name: "width" }] } });
    api.buildSheetPrompt.mockResolvedValue({ prompt: "WIDE", width: 2560, height: 1440 });
    api.runWorkflowCard.mockResolvedValue({ prompts: [{ run_id: "run-w1" }] });
    Object.assign(OUTPUTS, { "run-w1": [41] });
    const wrapper = mount(LocationAnglesDialog, { props: { open: true, location: null } });
    await wrapper.find('[data-testid="la-description"] textarea').setValue("a yard");
    expect(wrapper.find('[data-testid="la-custom-style"]').exists()).toBe(false);
    await wrapper.find('[data-testid="la-style-custom"]').trigger("click");
    const custom = wrapper.find('[data-testid="la-custom-style"] input');
    // The last custom style drawn with is filled in.
    expect(custom.element.value).toBe("stained glass");
    await custom.setValue(" ");
    expect(wrapper.find('[data-testid="la-wide"]').attributes("disabled")).toBeDefined();
    await custom.setValue("heraldic art");
    // The size picked goes with the prompt; the server answers the canvas.
    await wrapper.find('[data-testid="la-size-16"]').trigger("click");
    await wrapper.find('[data-testid="la-wide"]').trigger("click");
    await flushPromises();
    expect(api.buildSheetPrompt).toHaveBeenCalledWith(
      expect.objectContaining({ single: true, megapixels: 16, style: "custom", custom_style: "heraldic art" }),
    );
    const kept = JSON.parse(localStorage.getItem("pixlstash:characterSheetChoices")).recent;
    expect(kept.custom_style).toEqual(["heraldic art", "stained glass"]);
    localStorage.clear();
  });
});

// Qwen-Image 2.1's turned views (ideas 260, 297): the server turns the
// picture's camera and imports each turned picture; one Location Turn run
// outpaints each, held until kept. No video, layout or light.
describe("More angles with Qwen-Image 2.1", () => {
  beforeEach(() => {
    localStorage.removeItem("pixlstash:locationAnglesModel");
    api.listWorkflowCards.mockResolvedValue({
      cards: [{ id: "manual:turn", name: "Qwen-Image 2.1 Location Turn (PixlStash)" }],
    });
    api.preflightWorkflowRun.mockResolvedValue({
      groups: [
        {
          reasons: [{ code: "picture_input_unfilled" }],
          picture_inputs: [
            { slot_label: "core:t1", title: "The turned view", input_name: "image", mode: "picker" },
          ],
        },
      ],
    });
    api.turnLocationPicture.mockImplementation(async (_id, sides) => ({
      picture_ids: sides.map((side) => (side === "left" ? 901 : 902)),
    }));
  });

  it("turns the picture both ways, outpaints each turn, and keeps the views with no video", async () => {
    const wrapper = mountDialog();
    // Opens on Qwen-Image 2.1: only the way to turn is asked.
    expect(wrapper.find('[data-testid="la-turn"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="la-light"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="la-draw"]').text()).toBe("Draw 2 new views");
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();

    expect(api.turnLocationPicture).toHaveBeenCalledWith(31, ["left", "right"]);
    const runs = api.runWorkflowCard.mock.calls.map(([body]) => body);
    expect(runs).toHaveLength(2);
    expect(runs[0]).toMatchObject({
      workflow_id: "manual:turn",
      hold: true,
      inputs: [{ slot_label: "core:t1", input_name: "image", picture_id: 901 }],
    });
    expect(runs[1].inputs[0].picture_id).toBe(902);
    expect(api.buildLocationShotsPrompt).not.toHaveBeenCalled();
    expect(api.takeLocationShots).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("Turned left");
    expect(wrapper.text()).toContain("Turned right");

    await wrapper.find('[data-testid="la-use"]').trigger("click");
    await flushPromises();
    expect(api.restoreScrapheap).toHaveBeenCalledWith([601, 602]);
    // No video to file beside them.
    expect(api.bulkAddPicturesToSet).toHaveBeenCalledWith(30, [601, 602]);
    // The turned pictures were only the runs' inputs.
    expect(api.deletePictures).toHaveBeenCalledWith([901, 902]);
    expect(wrapper.emitted("done")[0]).toEqual([2]);
    expect(localStorage.getItem("pixlstash:locationAnglesModel")).toBe("qwen");
  });

  it("turns one way only when one is picked", async () => {
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-turn-right"]').trigger("click");
    expect(wrapper.find('[data-testid="la-draw"]').text()).toBe("Draw 1 new view");
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(api.turnLocationPicture).toHaveBeenCalledWith(31, ["right"]);
    expect(api.runWorkflowCard).toHaveBeenCalledTimes(1);
    expect(wrapper.text()).toContain("Turned right");
  });

  it("sends the turned pictures of a discarded draw to the Scrapheap", async () => {
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="la-discard"]').trigger("click");
    await flushPromises();
    expect(api.deletePictures).toHaveBeenCalledWith([901, 902]);
  });

  it("takes no end picture: only the video is filmed between two", async () => {
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-source-2"]').trigger("click", { ctrlKey: true });
    expect(wrapper.find('[data-testid="la-source-0"]').attributes("aria-checked")).toBe("false");
    expect(wrapper.find('[data-testid="la-source-2"]').attributes("aria-checked")).toBe("true");
    expect(wrapper.text()).not.toContain("End");
  });

  it("films with MiniMax H3 again once it is picked, and opens on it next time", async () => {
    const wrapper = mountDialog();
    await wrapper.find('[data-testid="la-model-minimax"]').trigger("click");
    expect(wrapper.find('[data-testid="la-light"]').exists()).toBe(true);
    api.listWorkflowCards.mockResolvedValue({ cards: [] });
    await wrapper.find('[data-testid="la-draw"]').trigger("click");
    await flushPromises();
    expect(api.turnLocationPicture).not.toHaveBeenCalled();
    expect(localStorage.getItem("pixlstash:locationAnglesModel")).toBe("minimax");
    wrapper.unmount();
    expect(mountDialog().find('[data-testid="la-light"]').exists()).toBe(true);
  });
});
