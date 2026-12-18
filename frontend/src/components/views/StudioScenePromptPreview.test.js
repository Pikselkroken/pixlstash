// A scene's "The whole prompt" shows the shot Shoot sends through the chosen
// still workflow: its picture tag, how many pictures it takes, its collage or
// box lines.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const api = vi.hoisted(() => ({
  getScene: vi.fn(),
  writeShot: vi.fn(),
  followSceneRuns: vi.fn(),
  listWorkflowCards: vi.fn(),
  preflightWorkflowRun: vi.fn(),
  runWorkflowCard: vi.fn(),
}));
vi.mock("../../api/studio", () => ({
  getScene: api.getScene,
  writeShot: api.writeShot,
  followSceneRuns: api.followSceneRuns,
}));
vi.mock("../../api/workflows", () => ({
  listWorkflowCards: api.listWorkflowCards,
  preflightWorkflowRun: api.preflightWorkflowRun,
  runWorkflowCard: api.runWorkflowCard,
}));

import StudioScene from "./StudioScene.vue";
import AppSelect from "../widgets/AppSelect.vue";
import { useStudioStore } from "../../stores/useStudioStore";

const SCENE = {
  id: 1,
  name: "Rain at the taxi rank",
  location_set_id: 30,
  camera: { shot: "medium", view: 0 },
  setting: { weather: "heavy rain", time: "night", happening: "", light: "" },
  cast: [{ character_id: 5, outfit_set_id: null, doing: "", pose: "", brings: "text", box: [0.1, 0.2, 0.2, 0.7] }],
  props: [],
  runs: [],
  takes: [],
  ended: [],
};

// The picture input each workflow's pre-flight names.
const INPUTS = {
  "builtin:minimax": { more_pictures: 3, picture_tag: "<Picture {n}>" },
  "builtin:krea": { more_pictures: 9, picture_tag: "picture {n}", box_lines: true },
};

let mounted = null;

async function openScene() {
  useStudioStore().overview = {
    scenes: [],
    cast: [{ id: 5, name: "Mira", outfit_ids: [] }],
    outfits: [],
    locations: [{ id: 30, name: "Neon rain street", picture_ids: [31, 32] }],
    props: [],
  };
  mounted = mount(StudioScene, { props: { sceneId: 1 } });
  await flushPromises();
  return mounted;
}

async function shoot(wrapper) {
  await wrapper.find('[data-testid="scene-shoot"]').trigger("click");
  await flushPromises();
  expect(api.runWorkflowCard).toHaveBeenCalledTimes(1);
  return api.writeShot.mock.calls.at(-1)[1];
}

beforeEach(() => {
  setActivePinia(createPinia());
  for (const fn of Object.values(api)) fn.mockReset();
  api.getScene.mockResolvedValue(SCENE);
  api.writeShot.mockResolvedValue({ prompt: "A medium shot.", negative: "", references: [31], loras: [] });
  api.listWorkflowCards.mockResolvedValue({
    cards: [
      { id: "builtin:minimax", name: "MiniMax", type: "img2img", reference_inputs: 1 },
      { id: "builtin:krea", name: "Krea", type: "img2img", reference_inputs: 1 },
    ],
  });
  api.preflightWorkflowRun.mockImplementation(async ({ workflow_id }) => ({
    groups: [
      {
        picture_inputs: [
          { slot_label: "Scene pictures", input_name: "image", mode: "fill", ...INPUTS[workflow_id] },
        ],
      },
    ],
  }));
  api.runWorkflowCard.mockResolvedValue({ prompts: [{ run_id: "run-a" }] });
  api.followSceneRuns.mockResolvedValue({ ...SCENE, runs: [{ key: "run-a" }] });
  localStorage.clear();
});

afterEach(() => {
  mounted?.unmount();
  mounted = null;
});

describe("a scene's whole prompt", () => {
  it("is the shot Shoot sends", async () => {
    const wrapper = await openScene();
    const shown = api.writeShot.mock.calls.at(-1)[1];

    expect(await shoot(wrapper)).toEqual(shown);
  });

  it("is written again for another still workflow", async () => {
    const wrapper = await openScene();
    const picker = wrapper
      .findAllComponents(AppSelect)
      .find((select) => select.attributes("data-testid") === "scene-still-workflow");
    picker.vm.$emit("update:modelValue", "builtin:krea");
    await flushPromises();
    const shown = api.writeShot.mock.calls.at(-1)[1];

    expect(await shoot(wrapper)).toEqual(shown);
  });

  it("drops the old prompt when the workflow's check fails", async () => {
    const wrapper = await openScene();
    expect(wrapper.find('[data-testid="scene-prompt"]').text()).toBe("A medium shot.");
    api.preflightWorkflowRun.mockRejectedValue(new Error("Workflow not found"));
    const picker = wrapper
      .findAllComponents(AppSelect)
      .find((select) => select.attributes("data-testid") === "scene-still-workflow");
    picker.vm.$emit("update:modelValue", "builtin:krea");
    await flushPromises();

    expect(wrapper.find('[data-testid="scene-prompt"]').text()).toBe("…");
  });
});
