// A scene's Shoot waits for the saves on their way, so the shot is written
// from the scene as saved.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const api = vi.hoisted(() => ({
  getScene: vi.fn(),
  patchScene: vi.fn(),
  writeShot: vi.fn(),
  followSceneRuns: vi.fn(),
  listWorkflowCards: vi.fn(),
  preflightWorkflowRun: vi.fn(),
  runWorkflowCard: vi.fn(),
}));
vi.mock("../../api/studio", () => ({
  getScene: api.getScene,
  patchScene: api.patchScene,
  writeShot: api.writeShot,
  followSceneRuns: api.followSceneRuns,
}));
vi.mock("../../api/workflows", () => ({
  listWorkflowCards: api.listWorkflowCards,
  preflightWorkflowRun: api.preflightWorkflowRun,
  runWorkflowCard: api.runWorkflowCard,
}));

import StudioScene from "./StudioScene.vue";
import { useStudioStore } from "../../stores/useStudioStore";

const SCENE = {
  id: 1,
  name: "Rain at the taxi rank",
  location_set_id: 30,
  camera: { shot: "medium", view: 0 },
  setting: { weather: "heavy rain", time: "night", happening: "", light: "" },
  cast: [
    {
      character_id: 5,
      outfit_set_id: null,
      doing: "",
      pose: "",
      brings: "text",
      box: [0.1, 0.2, 0.2, 0.7],
    },
  ],
  props: [],
  runs: [],
  takes: [],
  ended: [],
};

let mounted = null;

beforeEach(() => {
  setActivePinia(createPinia());
  for (const fn of Object.values(api)) fn.mockReset();
  api.getScene.mockResolvedValue(SCENE);
  api.writeShot.mockResolvedValue({
    prompt: "A medium shot.",
    negative: "",
    references: [31],
    loras: [],
  });
  api.listWorkflowCards.mockResolvedValue({
    cards: [
      {
        id: "manual:edit",
        name: "Image Edit",
        type: "img2img",
        reference_inputs: 1,
      },
    ],
  });
  api.preflightWorkflowRun.mockResolvedValue({
    groups: [
      {
        picture_inputs: [
          { slot_label: "Picture 1", input_name: "image", mode: "fill" },
        ],
      },
    ],
  });
  api.runWorkflowCard.mockResolvedValue({ prompts: [{ run_id: "run-a" }] });
  api.followSceneRuns.mockResolvedValue({ ...SCENE, runs: [{ key: "run-a" }] });
  localStorage.clear();
  useStudioStore().overview = {
    scenes: [],
    cast: [{ id: 5, name: "Mira", outfit_ids: [] }],
    outfits: [],
    locations: [{ id: 30, name: "Neon rain street", picture_ids: [31, 32] }],
    props: [],
  };
});

afterEach(() => {
  mounted?.unmount();
  mounted = null;
});

describe("a scene's Shoot", () => {
  it("waits for a save still on its way before writing the shot", async () => {
    let answerSave = null;
    api.patchScene.mockImplementation(
      (id, body) =>
        new Promise(
          (resolve) => (answerSave = () => resolve({ ...SCENE, ...body })),
        ),
    );
    mounted = mount(StudioScene, {
      props: { sceneId: 1 },
      attachTo: document.body,
    });
    await flushPromises();

    // Leaving the field saves it; the click on Shoot comes before that save answers.
    const weather = mounted.find('input[placeholder="heavy rain"]');
    await weather.setValue("snow");
    await weather.trigger("blur");
    expect(api.patchScene).toHaveBeenCalledTimes(1);
    // The prompt panel writes shots too: count only those asked for after the click.
    const shotsBefore = api.writeShot.mock.calls.length;
    await mounted.find('[data-testid="scene-shoot"]').trigger("click");
    await flushPromises();

    expect(api.writeShot).toHaveBeenCalledTimes(shotsBefore);

    answerSave();
    await flushPromises();

    expect(api.runWorkflowCard).toHaveBeenCalledTimes(1);
  });

  it("sends a change whose save failed again before writing the shot", async () => {
    api.patchScene
      .mockRejectedValueOnce(new Error("Network Error"))
      .mockImplementation((id, body) => Promise.resolve({ ...SCENE, ...body }));
    mounted = mount(StudioScene, {
      props: { sceneId: 1 },
      attachTo: document.body,
    });
    await flushPromises();

    const weather = mounted.find('input[placeholder="heavy rain"]');
    await weather.setValue("snow");
    await weather.trigger("blur");
    await flushPromises();
    await mounted.find('[data-testid="scene-shoot"]').trigger("click");
    await flushPromises();

    expect(api.patchScene).toHaveBeenCalledTimes(2);
    expect(api.patchScene.mock.calls[1][1].setting.weather).toBe("snow");
    expect(api.runWorkflowCard).toHaveBeenCalledTimes(1);
  });

  it("stops when a change still can't be saved", async () => {
    api.patchScene.mockRejectedValue(new Error("Network Error"));
    mounted = mount(StudioScene, {
      props: { sceneId: 1 },
      attachTo: document.body,
    });
    await flushPromises();

    const weather = mounted.find('input[placeholder="heavy rain"]');
    await weather.setValue("snow");
    await weather.trigger("blur");
    await flushPromises();
    await mounted.find('[data-testid="scene-shoot"]').trigger("click");
    await flushPromises();

    expect(api.runWorkflowCard).not.toHaveBeenCalled();
    expect(mounted.find(".scene-error").text()).toContain("isn't saved");
  });
});

describe("a scene's saves", () => {
  it("send a change whose save failed again when the scene closes", async () => {
    api.patchScene
      .mockRejectedValueOnce(new Error("Network Error"))
      .mockImplementation((id, body) => Promise.resolve({ ...SCENE, ...body }));
    mounted = mount(StudioScene, {
      props: { sceneId: 1 },
      attachTo: document.body,
    });
    await flushPromises();

    const weather = mounted.find('input[placeholder="heavy rain"]');
    await weather.setValue("snow");
    await weather.trigger("blur");
    await flushPromises();
    mounted.unmount();
    mounted = null;
    await flushPromises();

    expect(api.patchScene).toHaveBeenCalledTimes(2);
    expect(api.patchScene.mock.calls[1][1].setting.weather).toBe("snow");
  });

  it("go out one at a time, so the server stores them in the order made", async () => {
    const answers = [];
    api.patchScene.mockImplementation(
      (id, body) =>
        new Promise((resolve) =>
          answers.push(() => resolve({ ...SCENE, ...body })),
        ),
    );
    mounted = mount(StudioScene, {
      props: { sceneId: 1 },
      attachTo: document.body,
    });
    await flushPromises();

    const weather = mounted.find('input[placeholder="heavy rain"]');
    await weather.setValue("snow");
    await weather.trigger("blur");
    await weather.setValue("snowy");
    await weather.trigger("blur");
    await flushPromises();

    // The second save waits for the first to answer.
    expect(api.patchScene).toHaveBeenCalledTimes(1);

    answers[0]();
    await flushPromises();

    expect(api.patchScene).toHaveBeenCalledTimes(2);
    expect(api.patchScene.mock.calls[1][1].setting.weather).toBe("snowy");
  });
});
