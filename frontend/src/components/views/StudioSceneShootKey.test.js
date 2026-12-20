// A scene's Ctrl+Enter shoots from the scene, not from a dialog open over it
// (Finish, a confirm, the outfit and prop sheets).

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

let mounted = null;
let dialog = null;

async function openScene() {
  useStudioStore().overview = {
    scenes: [],
    cast: [{ id: 5, name: "Mira", outfit_ids: [] }],
    outfits: [],
    locations: [{ id: 30, name: "Neon rain street", picture_ids: [31, 32] }],
    props: [],
  };
  mounted = mount(StudioScene, { props: { sceneId: 1 }, attachTo: document.body });
  await flushPromises();
  return mounted;
}

function ctrlEnter(target) {
  target.dispatchEvent(
    new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true }),
  );
}

beforeEach(() => {
  setActivePinia(createPinia());
  for (const fn of Object.values(api)) fn.mockReset();
  api.getScene.mockResolvedValue(SCENE);
  api.writeShot.mockResolvedValue({ prompt: "A medium shot.", negative: "", references: [31], loras: [] });
  api.listWorkflowCards.mockResolvedValue({
    cards: [{ id: "manual:edit", name: "Image Edit", type: "img2img", reference_inputs: 1 }],
  });
  api.preflightWorkflowRun.mockResolvedValue({
    groups: [{ picture_inputs: [{ slot_label: "Picture 1", input_name: "image", mode: "fill" }] }],
  });
  api.runWorkflowCard.mockResolvedValue({ prompts: [{ run_id: "run-a" }] });
  api.followSceneRuns.mockResolvedValue({ ...SCENE, runs: [{ key: "run-a" }] });
  localStorage.clear();
});

afterEach(() => {
  mounted?.unmount();
  mounted = null;
  dialog?.remove();
  dialog = null;
});

describe("a scene's Ctrl+Enter", () => {
  it("does not shoot when pressed in a dialog open over the scene", async () => {
    await openScene();
    // Vuetify's v-dialog, which AppDialog wraps, puts role="dialog" on its overlay.
    dialog = document.createElement("div");
    dialog.setAttribute("role", "dialog");
    const field = document.createElement("textarea");
    dialog.appendChild(field);
    document.body.appendChild(dialog);

    ctrlEnter(field);
    await flushPromises();

    expect(api.runWorkflowCard).not.toHaveBeenCalled();
  });

  it("does not shoot when a dialog is open and nothing in it has focus", async () => {
    await openScene();
    // An open v-dialog's overlay, with the scrim Vuetify draws behind it.
    dialog = document.createElement("div");
    dialog.className = "v-overlay v-overlay--active";
    const scrim = document.createElement("div");
    scrim.className = "v-overlay__scrim";
    dialog.appendChild(scrim);
    document.body.appendChild(dialog);

    ctrlEnter(document.body);
    await flushPromises();

    expect(api.runWorkflowCard).not.toHaveBeenCalled();
  });

  it("still shoots when pressed in one of the scene's own fields", async () => {
    const wrapper = await openScene();
    ctrlEnter(wrapper.find('input[placeholder="heavy rain"]').element);
    await flushPromises();

    expect(api.runWorkflowCard).toHaveBeenCalledTimes(1);
    expect(api.runWorkflowCard.mock.calls[0][0].workflow_id).toBe("manual:edit");
  });
});
