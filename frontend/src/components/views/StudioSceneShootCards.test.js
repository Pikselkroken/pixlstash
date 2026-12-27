// A scene's Shoot waits for the workflow cards, since only they say whether
// the kept workflow is the 3D-figure route.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { DEFAULT_SCENE_WORKFLOW, FIGURES_SCENE_WORKFLOW } from "../../utils/studioWorkflows";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const api = vi.hoisted(() => ({
  getScene: vi.fn(),
  writeShot: vi.fn(),
  getFiguresStatus: vi.fn(),
  listWorkflowCards: vi.fn(),
  preflightWorkflowRun: vi.fn(),
  runWorkflowCard: vi.fn(),
}));
vi.mock("../../api/studio", () => ({
  getScene: api.getScene,
  writeShot: api.writeShot,
  getFiguresStatus: api.getFiguresStatus,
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
  cast: [{ character_id: 5, outfit_set_id: null, doing: "", pose: "", brings: "text", box: [0.1, 0.2, 0.2, 0.7] }],
  props: [],
  runs: [],
  takes: [],
  ended: [],
};
const FIGURES = { id: "builtin:figures", name: FIGURES_SCENE_WORKFLOW, built_in: true, type: "img2img", reference_inputs: 3 };
// Listed first, so it is the choice when the kept one is not.
const DEFAULT = { id: "builtin:scene", name: DEFAULT_SCENE_WORKFLOW, built_in: true, type: "img2img", reference_inputs: 1 };

let mounted = null;

beforeEach(() => {
  setActivePinia(createPinia());
  for (const fn of Object.values(api)) fn.mockReset();
  api.getScene.mockResolvedValue(SCENE);
  api.writeShot.mockResolvedValue({ prompt: "A medium shot.", negative: "", references: [31], loras: [] });
  api.getFiguresStatus.mockResolvedValue({ installed: true, installing: false, running: false });
  api.preflightWorkflowRun.mockResolvedValue({
    groups: [{ picture_inputs: [{ slot_label: "Location", input_name: "image", mode: "fill" }] }],
  });
  api.runWorkflowCard.mockResolvedValue({ prompts: [{ run_id: "run-a" }] });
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

describe("a scene's Shoot before the workflow cards answer", () => {
  it("does not run a kept 3D-figure choice as an ordinary workflow", async () => {
    localStorage.setItem("pixlstash:studioWorkflow:still", FIGURES.id);
    let answerCards = null;
    api.listWorkflowCards.mockImplementation(
      () => new Promise((resolve) => (answerCards = () => resolve({ cards: [FIGURES, DEFAULT] }))),
    );
    mounted = mount(StudioScene, { props: { sceneId: 1 }, attachTo: document.body });
    await flushPromises();

    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true }));
    await flushPromises();

    expect(api.runWorkflowCard).not.toHaveBeenCalled();

    answerCards();
    await flushPromises();

    // The kept choice holds once the cards say it is offered.
    expect(mounted.find('[data-testid="scene-shoot"]').text()).toContain("Shoot 1");
  });

  it("says the workflows are loading, not that none fits, while the cards are read", async () => {
    api.listWorkflowCards.mockImplementation(() => new Promise(() => {}));
    mounted = mount(StudioScene, { props: { sceneId: 1 }, attachTo: document.body });
    await flushPromises();

    expect(mounted.find('[data-testid="scene-still-workflow"] select').text()).toBe("Loading workflows…");
  });

  it("says why Shoot is off when the cards cannot be read", async () => {
    localStorage.setItem("pixlstash:studioWorkflow:still", FIGURES.id);
    api.listWorkflowCards.mockRejectedValue(new Error("offline"));
    mounted = mount(StudioScene, { props: { sceneId: 1 }, attachTo: document.body });
    await flushPromises();

    expect(mounted.find('[role="alert"]').text()).toContain("Couldn't list the workflows");
    // The picker does not claim the library has no such workflow.
    expect(mounted.find('[data-testid="scene-still-workflow"] select').text()).toBe("Couldn't list the workflows");
  });
});
