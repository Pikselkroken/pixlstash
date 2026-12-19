// A scene's name field takes no more than the 200 characters the server keeps.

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
  listWorkflowCards: vi.fn(),
}));
vi.mock("../../api/studio", () => ({
  getScene: api.getScene,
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
  cast: [],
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
  api.writeShot.mockResolvedValue({ prompt: "A medium shot.", negative: "", references: [], loras: [] });
  api.listWorkflowCards.mockResolvedValue({ cards: [] });
  useStudioStore().overview = { scenes: [], cast: [], outfits: [], locations: [], props: [] };
});

afterEach(() => {
  mounted?.unmount();
  mounted = null;
});

describe("a scene's name field", () => {
  it("takes no more than the 200 characters the server keeps", async () => {
    mounted = mount(StudioScene, { props: { sceneId: 1 } });
    await flushPromises();

    expect(mounted.find('[data-testid="scene-name"]').attributes("maxlength")).toBe("200");
  });
});
