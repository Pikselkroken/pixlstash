// A scene's camera band marks the view the shot is taken from.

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
}));
vi.mock("../../api/studio", () => ({
  getScene: api.getScene,
  writeShot: api.writeShot,
  followSceneRuns: api.followSceneRuns,
}));
vi.mock("../../api/workflows", () => ({
  listWorkflowCards: api.listWorkflowCards,
}));

import StudioScene from "./StudioScene.vue";
import { useStudioStore } from "../../stores/useStudioStore";

let mounted = null;

beforeEach(() => {
  setActivePinia(createPinia());
  for (const fn of Object.values(api)) fn.mockReset();
  api.writeShot.mockResolvedValue({ prompt: "A medium shot.", negative: "", references: [31], loras: [] });
  api.listWorkflowCards.mockResolvedValue({ cards: [] });
  api.followSceneRuns.mockResolvedValue(null);
  localStorage.clear();
});

afterEach(() => {
  mounted?.unmount();
  mounted = null;
});

describe("a scene's camera band", () => {
  it("marks the front when the location has no picture for the scene's view", async () => {
    useStudioStore().overview = {
      scenes: [],
      cast: [],
      outfits: [],
      // One picture: the Reverse view kept from another location is not here.
      locations: [{ id: 30, name: "Neon rain street", picture_ids: [31] }],
      props: [],
    };
    api.getScene.mockResolvedValue({
      id: 1,
      name: "Rain at the taxi rank",
      location_set_id: 30,
      camera: { shot: "medium", view: 1 },
      setting: { weather: "", time: "", happening: "", light: "" },
      cast: [],
      props: [],
      runs: [],
      takes: [],
      ended: [],
    });
    mounted = mount(StudioScene, { props: { sceneId: 1 } });
    await flushPromises();

    const views = mounted.findAll('[data-testid="scene-view"] [role="radio"]');
    expect(views.map((r) => r.attributes("aria-label"))).toEqual(["Seen from: Front"]);
    expect(views[0].attributes("aria-checked")).toBe("true");
  });
});
