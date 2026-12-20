// A prop edit made while a cast save is on its way is kept when that save answers.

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
  listWorkflowCards: vi.fn(),
}));
vi.mock("../../api/studio", () => ({
  getScene: api.getScene,
  patchScene: api.patchScene,
  writeShot: api.writeShot,
}));
vi.mock("../../api/workflows", () => ({ listWorkflowCards: api.listWorkflowCards }));

import StudioScene from "./StudioScene.vue";
import { useStudioStore } from "../../stores/useStudioStore";

const SCENE = {
  id: 1,
  name: "Rain at the taxi rank",
  location_set_id: null,
  camera: { shot: "medium", view: 0 },
  setting: { weather: "", time: "", happening: "", light: "" },
  cast: [{ character_id: 5, outfit_set_id: null, doing: "", pose: "", brings: "text", box: [0.1, 0.2, 0.2, 0.7] }],
  props: [{ set_id: 40, state: "closed", held_by: null, box: [0.6, 0.6, 0.12, 0.2] }],
  runs: [],
  takes: [],
  ended: [],
};

let mounted = null;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  setActivePinia(createPinia());
  for (const fn of Object.values(api)) fn.mockReset();
  api.getScene.mockResolvedValue(SCENE);
  api.writeShot.mockResolvedValue({ prompt: "A medium shot.", negative: "", references: [], loras: [] });
  api.listWorkflowCards.mockResolvedValue({ cards: [] });
  useStudioStore().overview = {
    scenes: [],
    cast: [{ id: 5, name: "Mira", outfit_ids: [] }],
    outfits: [],
    locations: [],
    props: [{ id: 40, name: "Umbrella", picture_ids: [] }],
  };
});

afterEach(() => {
  mounted?.unmount();
  mounted = null;
  vi.useRealTimers();
});

describe("a scene's cast save", () => {
  it("keeps a prop's state typed while it was on its way", async () => {
    // The server answers the cast save later, with the props it had.
    let answerCast = null;
    api.patchScene.mockImplementation((id, body) =>
      body.cast
        ? new Promise((resolve) => (answerCast = () => resolve({ ...SCENE, ...body })))
        : Promise.resolve({ ...SCENE, ...body }),
    );
    mounted = mount(StudioScene, { props: { sceneId: 1 }, attachTo: document.body });
    await flushPromises();

    await mounted.find('[data-testid="scene-mark-person-0"]').trigger("keydown", { key: "ArrowRight" });
    vi.advanceTimersByTime(600);
    await flushPromises();
    expect(api.patchScene).toHaveBeenCalledTimes(1);

    await mounted.find('[data-testid="scene-mark-prop-0"]').trigger("keydown", { key: "Enter" });
    const state = mounted.find('textarea[placeholder^="open, tilted back"]');
    await state.setValue("open");
    answerCast();
    await flushPromises();
    vi.advanceTimersByTime(600);
    await flushPromises();

    expect(state.element.value).toBe("open");
    expect(api.patchScene).toHaveBeenLastCalledWith(1, {
      props: [expect.objectContaining({ set_id: 40, state: "open" })],
    });
  });
});
