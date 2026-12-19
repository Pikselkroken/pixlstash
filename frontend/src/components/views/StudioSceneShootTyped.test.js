// Ctrl+Enter while a scene field is still being typed in shoots with the
// typed text, not with the scene as it was saved before.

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
  api.patchScene.mockImplementation(async (id, body) => ({
    ...SCENE,
    ...body,
  }));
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

describe("a scene's Shoot from the keyboard", () => {
  it("saves a setting field still being typed in before writing the shot", async () => {
    mounted = mount(StudioScene, {
      props: { sceneId: 1 },
      attachTo: document.body,
    });
    await flushPromises();

    // Typed, and Ctrl+Enter pressed in the same field: it is never left.
    const weather = mounted.find('input[placeholder="heavy rain"]');
    await weather.setValue("snow");
    // The prompt panel writes shots too: look only at those asked for after the key.
    const shotsBefore = api.writeShot.mock.calls.length;
    await weather.trigger("keydown", { key: "Enter", ctrlKey: true });
    await flushPromises();

    expect(api.runWorkflowCard).toHaveBeenCalledTimes(1);
    const saved = api.patchScene.mock.calls.findIndex(
      ([, body]) => body.setting?.weather === "snow",
    );
    expect(saved).toBeGreaterThanOrEqual(0);
    const shots = api.writeShot.mock.invocationCallOrder.slice(shotsBefore);
    expect(api.patchScene.mock.invocationCallOrder[saved]).toBeLessThan(
      Math.min(...shots),
    );
  });
});
