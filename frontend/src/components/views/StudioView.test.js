// The Studio (#2819): its grids and their filters, Favourites mixing kinds,
// the project carried by the route, and a scene's Shoot running the chosen
// workflow with the shot the scene writes and handing the runs to the scene.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const api = vi.hoisted(() => ({
  getStudioOverview: vi.fn(),
  getScene: vi.fn(),
  patchScene: vi.fn(),
  writeShot: vi.fn(),
  followSceneRuns: vi.fn(),
  createScene: vi.fn(),
  setStudioFavourite: vi.fn(),
  listWorkflowCards: vi.fn(),
  preflightWorkflowRun: vi.fn(),
  runWorkflowCard: vi.fn(),
  deleteScene: vi.fn(),
  confirm: vi.fn(),
  listSetInStudio: vi.fn(),
  createPictureSet: vi.fn(),
  deletePictureSet: vi.fn(),
  patchPictureSet: vi.fn(),
  bulkAddPicturesToSet: vi.fn(),
  deleteCharacter: vi.fn(),
  patchCharacter: vi.fn(),
  removePictureFromSet: vi.fn(),
  removeTake: vi.fn(),
  fileFinishedTakes: vi.fn(),
  deletePictures: vi.fn(),
  listPicturePlugins: vi.fn(),
  runPicturePlugin: vi.fn(),
  getReferencePictures: vi.fn(),
  getFiguresStatus: vi.fn(),
  installFigures: vi.fn(),
  startFigureShoot: vi.fn(),
  getFigureShoot: vi.fn(),
}));
vi.mock("../../composables/useConfirm", () => ({
  useConfirm: () => ({ confirm: api.confirm }),
}));
vi.mock("../../api/studio", () => ({
  getStudioOverview: api.getStudioOverview,
  getScene: api.getScene,
  patchScene: api.patchScene,
  writeShot: api.writeShot,
  followSceneRuns: api.followSceneRuns,
  createScene: api.createScene,
  setStudioFavourite: api.setStudioFavourite,
  deleteScene: api.deleteScene,
  removeTake: api.removeTake,
  fileFinishedTakes: api.fileFinishedTakes,
  listSetInStudio: api.listSetInStudio,
  stopUsingSetInStudio: vi.fn(),
  getFiguresStatus: api.getFiguresStatus,
  installFigures: api.installFigures,
  startFigureShoot: api.startFigureShoot,
  getFigureShoot: api.getFigureShoot,
}));
vi.mock("../../api/workflows", () => ({
  listWorkflowCards: api.listWorkflowCards,
  preflightWorkflowRun: api.preflightWorkflowRun,
  runWorkflowCard: api.runWorkflowCard,
}));
vi.mock("../../api/pictures", () => ({
  deletePictures: api.deletePictures,
  listPicturePlugins: api.listPicturePlugins,
  runPicturePlugin: api.runPicturePlugin,
  pictureThumbnailUrl: (id) => `/thumb/${id}.webp`,
  pictureMediaUrl: (id, format) => `/media/${id}.${format}`,
}));
vi.mock("../../api/pictureSets", () => ({
  listPictureSets: vi.fn(),
  createPictureSet: api.createPictureSet,
  deletePictureSet: api.deletePictureSet,
  patchPictureSet: api.patchPictureSet,
  bulkAddPicturesToSet: api.bulkAddPicturesToSet,
  removePictureFromSet: api.removePictureFromSet,
}));
vi.mock("../../api/characters", () => ({
  characterThumbnailUrl: (id) => `/character/${id}.webp`,
  deleteCharacter: api.deleteCharacter,
  patchCharacter: api.patchCharacter,
  getReferencePictures: api.getReferencePictures,
}));

import { useProjectStore } from "../../stores/useProjectStore";
import { useStudioStore } from "../../stores/useStudioStore";
import { useLocationDrawStore } from "../../stores/useLocationDrawStore";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useSheetDrawsStore } from "../../stores/useSheetDrawsStore";
import { useTasksStore } from "../../stores/useTasksStore";
import { lightboxCloseTarget } from "../../utils/lightboxRoute";
import { SCENE_CLIPS } from "../../utils/studioWorkflows";
import StudioView from "./StudioView.vue";
import AddToEntityControl from "../widgets/AddToEntityControl.vue";
import StudioSelectionBar from "../panels/StudioSelectionBar.vue";

const OVERVIEW = {
  scenes: [
    {
      id: 1, kind: "scene", name: "Rain at the taxi rank", location_set_id: 30,
      cast_ids: [5, 6], outfit_ids: [20], prop_ids: [40], take_count: 2,
      running: 0, cover_picture_id: 900, favourite: true,
    },
    {
      id: 2, kind: "scene", name: "Shoreline walk", location_set_id: null,
      cast_ids: [6], outfit_ids: [], prop_ids: [], take_count: 0,
      running: 0, cover_picture_id: null, favourite: false,
    },
  ],
  cast: [
    { id: 5, name: "Mira", outfit_ids: [20], scene_count: 1, favourite: true, thumbnail_picture_id: 50 },
    { id: 6, name: "Juno", outfit_ids: [], scene_count: 2, favourite: false, thumbnail_picture_id: 60 },
  ],
  outfits: [
    { id: 20, name: "Mustard raincoat", character_id: 5, picture_ids: [21, 22, 23, 24], favourite: false, scene_count: 1 },
  ],
  locations: [
    { id: 30, name: "Neon rain street", picture_ids: [31, 32, 33, 34], favourite: true, scene_count: 1 },
  ],
  props: [
    { id: 40, name: "Red umbrella", picture_ids: [41, 42, 43, 44], favourite: false, scene_count: 1 },
  ],
};

const SCENE = {
  id: 1,
  name: "Rain at the taxi rank",
  project_id: 7,
  location_set_id: 30,
  camera: { shot: "medium", view: 0 },
  setting: { weather: "heavy rain", time: "night", happening: "", light: "" },
  cast: [
    { character_id: 5, outfit_set_id: 20, doing: "hailing the taxi", pose: "", brings: "refs", box: [0.1, 0.2, 0.2, 0.7] },
    { character_id: 6, outfit_set_id: null, doing: "", pose: "", brings: "text", box: [0.5, 0.2, 0.2, 0.7] },
  ],
  props: [{ set_id: 40, state: "open", held_by: 6, box: null }],
  runs: [],
  takes: [{ picture_id: 900, kind: "still", from_picture_id: null, format: "png" }],
  ended: [],
  favourite: true,
};

let router;

async function mountAt(path) {
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/studio", name: "studio", component: { template: "<div />" } },
      { path: "/", name: "all-pictures", component: { template: "<div />" } },
    ],
  });
  await router.push(path);
  await router.isReady();
  const wrapper = mount(StudioView, { global: { plugins: [router] }, attachTo: document.body });
  mounted = wrapper;
  await flushPromises();
  return wrapper;
}

const cardKeys = (wrapper) =>
  wrapper
    .findAll("[data-testid^=studio-card-]")
    .map((el) => el.attributes("data-testid").replace("studio-card-", ""));

beforeEach(() => {
  setActivePinia(createPinia());
  for (const fn of Object.values(api)) fn.mockReset();
  // A copy: a test that unstars an item must not unstar it for the next.
  api.getStudioOverview.mockResolvedValue(structuredClone(OVERVIEW));
  api.getScene.mockResolvedValue(SCENE);
  api.getReferencePictures.mockResolvedValue({ reference_picture_ids: [] });
  api.writeShot.mockResolvedValue({
    prompt: "A medium shot in a neon street (picture 1).",
    negative: "blurry",
    references: [31, 77, 21],
    loras: [],
  });
  api.listWorkflowCards.mockResolvedValue({
    cards: [
      { id: "manual:edit", name: "Image Edit", type: "img2img", reference_inputs: 2 },
      { id: "manual:i2v", name: "MiniMax H3: Image to Video", type: "video", reference_inputs: 0 },
    ],
  });
  api.preflightWorkflowRun.mockResolvedValue({
    groups: [
      {
        picture_inputs: [
          { slot_label: "Picture 1", input_name: "image", mode: "fill" },
          { slot_label: "Picture 2", input_name: "image", mode: "fill" },
          { slot_label: "Mask", input_name: "image", mode: "fixed" },
        ],
      },
    ],
  });
  api.runWorkflowCard.mockResolvedValue({ prompts: [{ run_id: "run-a" }, { run_id: "run-b" }] });
  api.followSceneRuns.mockResolvedValue({ ...SCENE, runs: [{ key: "run-a" }, { key: "run-b" }] });
  try {
    localStorage.clear();
  } catch {
    // jsdom always has it; nothing to clear otherwise.
  }
});

let mounted = null;

afterEach(() => {
  vi.useRealTimers();
  mounted?.unmount();
  mounted = null;
});

describe("the Studio's grids", () => {
  it("lists the scenes and filters them by who is in them", async () => {
    const wrapper = await mountAt("/studio");
    expect(api.getStudioOverview).toHaveBeenCalledWith("any");
    expect(cardKeys(wrapper)).toEqual(["scene-1", "scene-2"]);
    const filter = wrapper.findComponent('[data-testid="studio-filter-person"]');
    // A native select hands back a string.
    await filter.vm.$emit("update:modelValue", "5");
    await flushPromises();
    expect(cardKeys(wrapper)).toEqual(["scene-1"]);
  });

  it("mixes kinds in Favourites, each card named by its kind, and filters by kind", async () => {
    const wrapper = await mountAt("/studio?section=favourites");
    expect(cardKeys(wrapper)).toEqual(["scene-1", "cast-5", "location-30"]);
    // Each badge keeps its icon and its word, so the kind reads without hue.
    const badges = wrapper.findAll(".studio-badge");
    expect(badges.map((b) => b.text().replace(/^mdi-[a-z-]+/, ""))).toEqual([
      "Scene",
      "Cast",
      "Location",
    ]);
    expect(badges.every((b) => b.find(".studio-tile").exists())).toBe(true);
    const seg = wrapper.findComponent({ name: "Segmented" });
    await seg.vm.$emit("update:modelValue", "location");
    await flushPromises();
    expect(cardKeys(wrapper)).toEqual(["location-30"]);
  });

  it("falls back to All when the last favourite of the chosen kind is unstarred", async () => {
    const wrapper = await mountAt("/studio?section=favourites");
    await wrapper.findComponent({ name: "Segmented" }).vm.$emit("update:modelValue", "location");
    await flushPromises();
    useStudioStore().overview.locations[0].favourite = false;
    await flushPromises();
    expect(cardKeys(wrapper)).toEqual(["scene-1", "cast-5"]);
  });

  it("reads the project from the route into the shared project store", async () => {
    await mountAt("/studio?project=7");
    const projectStore = useProjectStore();
    expect(projectStore.projectViewMode).toBe("project");
    expect(projectStore.selectedProjectId).toBe(7);
    expect(api.getStudioOverview).toHaveBeenLastCalledWith(7);
  });

  it("opens an item's lightbox from its card and closes back to the grid", async () => {
    const wrapper = await mountAt("/studio?section=locations");
    // One click selects; it takes two to open.
    await wrapper.find('[data-testid="studio-card-location-30"]').trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.query.open).toBeUndefined();
    await wrapper.find('[data-testid="studio-card-location-30"]').trigger("dblclick");
    await flushPromises();
    expect(router.currentRoute.value.query.open).toBe("location:30");
    expect(wrapper.find('[data-testid="studio-item"]').exists()).toBe(true);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    expect(router.currentRoute.value.query).toEqual({ section: "locations" });
  });

  it("opens New scene at the location a sidebar row menu asked for", async () => {
    const wrapper = await mountAt("/studio?section=scenes&new=location:30");
    expect(router.currentRoute.value.query.new).toBeUndefined();
    const dialog = wrapper.findAllComponents({ name: "AppDialog" }).find((d) => d.props("title") === "New scene");
    expect(dialog.props("open")).toBe(true);
    const location = wrapper.findComponent('[data-testid="studio-new-location"]');
    expect(location.props("modelValue")).toBe("30");
  });

  it("lists every outfit in the Wardrobe, filtered by who wears it, and adds a set as an outfit", async () => {
    const overview = structuredClone(OVERVIEW);
    overview.outfits.push({ id: 25, name: "Yellow wellies", character_id: null, picture_ids: [26], favourite: false, scene_count: 0 });
    api.getStudioOverview.mockResolvedValue(overview);
    const wrapper = await mountAt("/studio?section=wardrobe");
    expect(wrapper.find(".studio-title").text()).toBe("Wardrobe");
    expect(cardKeys(wrapper)).toEqual(["outfit-20", "outfit-25"]);
    expect(wrapper.text()).toContain("Mira's outfit");
    expect(wrapper.text()).toContain("Not anyone's");

    const filter = wrapper.findComponent('[data-testid="studio-filter-wearer"]');
    await filter.vm.$emit("update:modelValue", "nobody");
    expect(cardKeys(wrapper)).toEqual(["outfit-25"]);
    await filter.vm.$emit("update:modelValue", "5");
    expect(cardKeys(wrapper)).toEqual(["outfit-20"]);

    await wrapper.find('[data-testid="studio-draw-sheets"]').trigger("click");
    expect(wrapper.emitted("item-sheets")).toEqual([[{ kind: "outfit" }]]);
    await wrapper.find('[data-testid="studio-add-set"]').trigger("click");
    await flushPromises();
    const dialog = wrapper.findAllComponents({ name: "AppDialog" }).find((d) => d.props("title") === "Add an outfit");
    expect(dialog.props("open")).toBe(true);
    await wrapper.findComponent('[data-testid="studio-add-set-pick"]').vm.$emit("update:modelValue", "88");
    await dialog.findAllComponents({ name: "AppButton" }).find((b) => b.text() === "Add").trigger("click");
    await flushPromises();
    expect(api.listSetInStudio).toHaveBeenCalledWith(88, "outfit");
  });

  it("opens Add a set when a sidebar row menu asks for it", async () => {
    const wrapper = await mountAt("/studio?section=props&add=1");
    expect(router.currentRoute.value.query).toEqual({ section: "props" });
    const dialog = wrapper.findAllComponents({ name: "AppDialog" }).find((d) => d.props("title") === "Add a prop");
    expect(dialog.props("open")).toBe(true);
  });
});

const selected = (wrapper) =>
  wrapper
    .findAll(".studio-card[aria-pressed=true]")
    .map((el) => el.attributes("data-key"));
const menu = () => document.body.querySelector('[data-testid="studio-card-menu"]');
const verb = (name) => menu()?.querySelector(`[data-verb="${name}"]`);

describe("selecting Studio cards", () => {
  it("selects on click, adds with Ctrl, ranges with Shift, and clears on Esc or the empty grid", async () => {
    const wrapper = await mountAt("/studio?section=favourites");
    const card = (key) => wrapper.find(`[data-key="${key}"]`);
    expect(selected(wrapper)).toEqual([]);

    await card("scene:1").trigger("click");
    expect(selected(wrapper)).toEqual(["scene:1"]);
    await card("location:30").trigger("click", { ctrlKey: true });
    expect(selected(wrapper)).toEqual(["scene:1", "location:30"]);
    await card("scene:1").trigger("click", { ctrlKey: true });
    expect(selected(wrapper)).toEqual(["location:30"]);

    const keys = wrapper.findAll(".studio-card").map((el) => el.attributes("data-key"));
    await card(keys[0]).trigger("click");
    await card(keys[2]).trigger("click", { shiftKey: true });
    expect(selected(wrapper)).toEqual(keys.slice(0, 3));
    expect(router.currentRoute.value.query.open).toBeUndefined();

    await card(keys[0]).trigger("keydown", { key: "Escape" });
    expect(selected(wrapper)).toEqual([]);

    await card("scene:1").trigger("click");
    const scroller = wrapper.find(".studio-scroll--tiles");
    await scroller.trigger("pointerdown");
    // A real click carries its count; trigger() cannot set it.
    scroller.element.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 1 }));
    await flushPromises();
    expect(selected(wrapper)).toEqual([]);
  });

  it("wears the selection pill: its verbs act on the selection, and Clear ends it", async () => {
    api.confirm.mockResolvedValue(true);
    const wrapper = await mountAt("/studio?section=scenes");
    expect(wrapper.find('[data-testid="studio-selbar"]').exists()).toBe(false);
    await wrapper.find('[data-key="scene:1"]').trigger("click");
    await wrapper.find('[data-key="scene:2"]').trigger("click", { ctrlKey: true });
    const pill = () => wrapper.find('[data-testid="studio-selbar"]');
    expect(pill().exists()).toBe(true);
    const verbs = pill().findAll("[data-verb]").map((b) => b.attributes("data-verb"));
    // Destructive last, then Clear.
    expect(verbs.slice(-2)).toEqual(["delete", "clear"]);
    expect(verbs).toContain("duplicate");

    await pill().find('[data-verb="delete"]').trigger("click");
    await flushPromises();
    expect(api.deleteScene.mock.calls.map(([id]) => id)).toEqual([1, 2]);

    await wrapper.find('[data-key="scene:1"]').trigger("click");
    await pill().find('[data-verb="clear"]').trigger("click");
    expect(pill().exists()).toBe(false);
  });

  it("opens the menu on a right-click, on that card alone when it was not selected", async () => {
    const wrapper = await mountAt("/studio?section=scenes");
    await wrapper.find('[data-key="scene:2"]').trigger("click");
    await wrapper.find('[data-key="scene:1"]').trigger("contextmenu");
    await flushPromises();
    expect(selected(wrapper)).toEqual(["scene:1"]);
    expect(verb("open")).toBeTruthy();
    expect(verb("duplicate").disabled).toBe(false);

    verb("open").click();
    await flushPromises();
    expect(router.currentRoute.value.query.open).toBe("scene:1");
    expect(menu()).toBeNull();
  });

  it("leaves the grid's keys to the card menu while it is open", async () => {
    const wrapper = await mountAt("/studio?section=scenes");
    await wrapper.find('[data-key="scene:1"]').trigger("contextmenu");
    await flushPromises();
    // Focus stays on the card the menu was opened on: its keys reach the grid.
    await wrapper.find('[data-key="scene:1"]').trigger("keydown", { key: "Delete" });
    await wrapper.find('[data-key="scene:1"]').trigger("keydown", { key: "a", ctrlKey: true });
    await flushPromises();
    expect(api.confirm).not.toHaveBeenCalled();
    expect(selected(wrapper)).toEqual(["scene:1"]);
    expect(menu()).not.toBeNull();
  });

  // The menu holds the project search. Firefox flags a composition's keys
  // `isComposing`; others send keyCode 229. That Escape cancels the
  // composition, not the menu.
  it("leaves an input method's Escape to it while the card menu is open", async () => {
    const wrapper = await mountAt("/studio?section=scenes");
    await wrapper.find('[data-key="scene:1"]').trigger("contextmenu");
    await flushPromises();
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      menu().dispatchEvent(
        new KeyboardEvent("keydown", { key: "Escape", bubbles: true, ...init }),
      );
      await flushPromises();
      expect(menu()).not.toBeNull();
    }
    menu().dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await flushPromises();
    expect(menu()).toBeNull();
  });

  it("ranges from the card clicked last, as the photo grid does", async () => {
    const overview = structuredClone(OVERVIEW);
    overview.scenes.push({
      id: 3, kind: "scene", name: "Harbour", location_set_id: null, cast_ids: [], outfit_ids: [],
      prop_ids: [], take_count: 0, running: 0, cover_picture_id: null, favourite: false,
    });
    api.getStudioOverview.mockResolvedValue(overview);
    const wrapper = await mountAt("/studio?section=scenes");
    await wrapper.find('[data-key="scene:1"]').trigger("click");
    await wrapper.find('[data-key="scene:3"]').trigger("click", { ctrlKey: true });
    await wrapper.find('[data-key="scene:2"]').trigger("click", { shiftKey: true });
    await flushPromises();
    // From scene 3, the card clicked last, not from scene 1 the first selected.
    expect(selected(wrapper)).toEqual(["scene:2", "scene:3"]);
  });

  it("closes the pill's Project popover once a project is picked", async () => {
    const wrapper = await mountAt("/studio?section=scenes");
    await wrapper.find('[data-key="scene:1"]').trigger("click");
    await wrapper.find('[data-key="scene:2"]').trigger("click", { ctrlKey: true });
    const bar = wrapper.findComponent(StudioSelectionBar);
    bar.vm.projectOpen = true;
    await flushPromises();
    bar.findComponent(AddToEntityControl).vm.$emit("selected", { projectId: 9, action: "added" });
    await flushPromises();
    expect(bar.vm.projectOpen).toBe(false);
    // The popover's menu takes the keyboard as the count menu does.
    expect(bar.findAll(".ctx-menu").map((m) => m.attributes("tabindex"))).toContain("-1");
  });

  it("deletes the selected cards with Backspace, as the photo grid does", async () => {
    api.confirm.mockResolvedValue(true);
    api.deleteScene.mockResolvedValue({});
    const wrapper = await mountAt("/studio?section=scenes");
    await wrapper.find('[data-key="scene:2"]').trigger("click");
    await wrapper.find('[data-key="scene:2"]').trigger("keydown", { key: "Backspace" });
    await flushPromises();
    expect(api.deleteScene).toHaveBeenCalledWith(2);
  });

  it("returns focus to the card when an outside press closes its menu", async () => {
    const wrapper = await mountAt("/studio?section=scenes");
    const card = wrapper.find('[data-key="scene:1"]');
    await card.trigger("contextmenu");
    await flushPromises();
    document.body.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    await flushPromises();
    expect(menu()).toBeNull();
    expect(document.activeElement).toBe(card.element);
  });

  it("duplicates a scene with its cast, props, setting and camera under a free name", async () => {
    api.createScene.mockResolvedValue({ id: 9 });
    const wrapper = await mountAt("/studio?section=scenes");
    await wrapper.find('[data-key="scene:1"]').trigger("contextmenu");
    await flushPromises();
    verb("duplicate").click();
    await flushPromises();
    expect(api.createScene).toHaveBeenCalledWith({
      name: "Rain at the taxi rank copy",
      project_id: 7,
      location_set_id: 30,
    });
    expect(api.patchScene).toHaveBeenCalledWith(9, {
      camera: SCENE.camera,
      setting: SCENE.setting,
      cast: SCENE.cast,
      props: SCENE.props,
    });
  });

  it("takes a half-made scene copy away again when its cast cannot be written", async () => {
    api.createScene.mockResolvedValue({ id: 9 });
    api.patchScene.mockRejectedValueOnce(new Error("offline"));
    api.deleteScene.mockResolvedValue({});
    const wrapper = await mountAt("/studio?section=scenes");
    await wrapper.find('[data-key="scene:1"]').trigger("contextmenu");
    await flushPromises();
    verb("duplicate").click();
    await flushPromises();
    expect(api.deleteScene).toHaveBeenCalledWith(9);
  });

  it("takes a half-made set copy away again when its pictures cannot be added", async () => {
    api.createPictureSet.mockResolvedValue({ picture_set: { id: 32 } });
    api.bulkAddPicturesToSet.mockRejectedValueOnce(new Error("offline"));
    api.deletePictureSet.mockResolvedValue({});
    const wrapper = await mountAt("/studio?section=props");
    await wrapper.find('[data-key="prop:40"]').trigger("contextmenu");
    await flushPromises();
    verb("duplicate").click();
    await flushPromises();
    expect(api.deletePictureSet).toHaveBeenCalledWith(32);
    expect(api.listSetInStudio).not.toHaveBeenCalled();
  });

  it("duplicates a set as a set of the same pictures, listed as the same kind; never a person", async () => {
    api.createPictureSet.mockResolvedValue({ picture_set: { id: 31 } });
    const wrapper = await mountAt("/studio?section=favourites");
    await wrapper.find('[data-key="location:30"]').trigger("contextmenu");
    await flushPromises();
    verb("duplicate").click();
    await flushPromises();
    expect(api.createPictureSet).toHaveBeenCalledWith(
      expect.objectContaining({ name: "Neon rain street copy" }),
    );
    expect(api.bulkAddPicturesToSet).toHaveBeenCalledWith(31, [31, 32, 33, 34]);
    expect(api.listSetInStudio).toHaveBeenCalledWith(31, "location");

    await wrapper.find('[data-key="cast:5"]').trigger("contextmenu");
    await flushPromises();
    expect(verb("duplicate").disabled).toBe(true);
  });

  it("deletes the whole selection, each by its kind, after asking once", async () => {
    api.confirm.mockResolvedValue(true);
    const wrapper = await mountAt("/studio?section=favourites");
    await wrapper.find('[data-key="scene:1"]').trigger("click");
    await wrapper.find('[data-key="cast:5"]').trigger("click", { ctrlKey: true });
    await wrapper.find('[data-key="location:30"]').trigger("click", { ctrlKey: true });
    await wrapper.find('[data-key="location:30"]').trigger("contextmenu");
    await flushPromises();
    expect(verb("delete").textContent).toContain("Delete 3");
    verb("delete").click();
    await flushPromises();
    expect(api.confirm).toHaveBeenCalledTimes(1);
    expect(api.deleteScene).toHaveBeenCalledWith(1);
    expect(api.deleteCharacter).toHaveBeenCalledWith(5);
    expect(api.deletePictureSet).toHaveBeenCalledWith(30);
  });

  it("deletes nothing when the ask is declined", async () => {
    api.confirm.mockResolvedValue(false);
    const wrapper = await mountAt("/studio?section=scenes");
    await wrapper.find('[data-key="scene:1"]').trigger("click");
    await wrapper.find('[data-key="scene:1"]').trigger("keydown", { key: "Delete" });
    await flushPromises();
    expect(api.confirm).toHaveBeenCalledTimes(1);
    expect(api.deleteScene).not.toHaveBeenCalled();
  });

  it("puts the selection in a project: a scene moves, a person or a set gains it", async () => {
    api.getStudioOverview.mockResolvedValue({
      ...OVERVIEW,
      scenes: OVERVIEW.scenes.map((sc) => ({ ...sc, project_ids: sc.id === 1 ? [3] : [] })),
      cast: OVERVIEW.cast.map((c) => ({ ...c, project_ids: [3] })),
      locations: OVERVIEW.locations.map((l) => ({ ...l, project_ids: [] })),
    });
    const wrapper = await mountAt("/studio?section=favourites");
    await wrapper.find('[data-key="scene:1"]').trigger("click");
    await wrapper.find('[data-key="cast:5"]').trigger("click", { ctrlKey: true });
    await wrapper.find('[data-key="location:30"]').trigger("click", { ctrlKey: true });
    await wrapper.find('[data-key="location:30"]').trigger("contextmenu");
    await flushPromises();
    const picker = wrapper.findComponent(AddToEntityControl);
    // Project 3 holds two of the three: the flyout shows it partly ticked.
    expect([...picker.props("membership")["project-3"]].sort()).toEqual(["cast:5", "scene:1"]);

    picker.vm.$emit("selected", { projectId: 9, action: "added" });
    await flushPromises();
    expect(api.patchScene).toHaveBeenCalledWith(1, { project_id: 9 });
    expect(api.patchCharacter).toHaveBeenCalledWith(5, { project_ids: [3, 9] });
    expect(api.patchPictureSet).toHaveBeenCalledWith(30, { project_ids: [9] });

    picker.vm.$emit("selected", { projectId: 3, action: "removed" });
    await flushPromises();
    expect(api.patchScene).toHaveBeenLastCalledWith(1, { project_id: null });
    expect(api.patchCharacter).toHaveBeenLastCalledWith(5, { project_ids: [] });
  });
});

describe("adding existing outfits to a wardrobe", () => {
  async function pickFor(personKey, ids) {
    const overview = structuredClone(OVERVIEW);
    overview.outfits.push(
      { id: 25, name: "Yellow wellies", character_id: null, picture_ids: [26], favourite: false, scene_count: 0 },
    );
    api.getStudioOverview.mockResolvedValue(overview);
    const wrapper = await mountAt(`/studio?section=cast&open=${personKey}`);
    await wrapper.find('[data-testid="studio-add-outfit"]').trigger("click");
    await flushPromises();
    for (const id of ids) await wrapper.find(`[data-testid="outfit-pick-${id}"]`).trigger("click");
    await wrapper.find('[data-testid="outfit-add"]').trigger("click");
    await flushPromises();
    return wrapper;
  }

  it("makes an outfit that is no one's the person's, and copies another person's", async () => {
    api.patchPictureSet.mockResolvedValue({});
    api.createPictureSet.mockResolvedValue({ picture_set: { id: 90 } });
    await pickFor("cast:6", [25, 20]);
    // A name of its own is kept.
    expect(api.patchPictureSet).toHaveBeenCalledWith(25, { parent_character_id: 6 });
    // Mira's raincoat is taken from nobody: Juno gets a set of the same pictures.
    expect(api.patchPictureSet).not.toHaveBeenCalledWith(20, expect.anything());
    expect(api.createPictureSet).toHaveBeenCalledWith(
      expect.objectContaining({ name: "Mustard raincoat", parent_character_id: 6 }),
    );
    expect(api.bulkAddPicturesToSet).toHaveBeenCalledWith(90, [21, 22, 23, 24]);
    expect(api.listSetInStudio).toHaveBeenCalledWith(90, "outfit");
  });

  it("names the copy for the person when its name is taken", async () => {
    api.createPictureSet
      .mockRejectedValueOnce(Object.assign(new Error("taken"), { response: { status: 409 } }))
      .mockResolvedValueOnce({ picture_set: { id: 91 } });
    await pickFor("cast:6", [20]);
    expect(api.createPictureSet).toHaveBeenLastCalledWith(
      expect.objectContaining({ name: "Mustard raincoat (Juno)" }),
    );
    expect(api.listSetInStudio).toHaveBeenCalledWith(91, "outfit");
  });

  it("names an outfit still called New outfit from its sheet's words when it is given", async () => {
    api.patchPictureSet.mockResolvedValue({});
    const overview = structuredClone(OVERVIEW);
    overview.outfits.push({
      id: 26, name: "New outfit", description: "a yellow raincoat, hood up",
      character_id: null, picture_ids: [27], favourite: false, scene_count: 0,
    });
    api.getStudioOverview.mockResolvedValue(overview);
    const wrapper = await mountAt("/studio?section=cast&open=cast:6");
    await wrapper.find('[data-testid="studio-add-outfit"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="outfit-pick-26"]').trigger("click");
    await wrapper.find('[data-testid="outfit-add"]').trigger("click");
    await flushPromises();
    expect(api.patchPictureSet).toHaveBeenCalledWith(26, {
      parent_character_id: 6,
      name: "Yellow raincoat",
    });
  });

  it("offers nothing the person already wears", async () => {
    const overview = structuredClone(OVERVIEW);
    api.getStudioOverview.mockResolvedValue(overview);
    const wrapper = await mountAt("/studio?section=cast&open=cast:5");
    await wrapper.find('[data-testid="studio-add-outfit"]').trigger("click");
    await flushPromises();
    expect(wrapper.find('[data-testid="outfit-pick-20"]').exists()).toBe(false);
  });
});

describe("renaming Studio items", () => {
  const field = (w) => w.find('[data-testid="studio-rename"]');

  it("renames from the menu, with F2 and by double-clicking the title", async () => {
    api.patchPictureSet.mockResolvedValue({});
    api.patchScene.mockResolvedValue({});
    const wrapper = await mountAt("/studio?section=props");
    await wrapper.find('[data-key="prop:40"]').trigger("contextmenu");
    await flushPromises();
    verb("rename").click();
    await flushPromises();
    expect(field(wrapper).element.value).toBe("Red umbrella");
    // Typing Delete in the field deletes no card.
    await field(wrapper).trigger("keydown", { key: "Delete" });
    expect(api.confirm).not.toHaveBeenCalled();
    await field(wrapper).setValue("Big red umbrella");
    await field(wrapper).trigger("keydown", { key: "Enter" });
    await flushPromises();
    expect(api.patchPictureSet).toHaveBeenCalledWith(40, { name: "Big red umbrella" });
    wrapper.unmount();

    const scenes = await mountAt("/studio?section=scenes");
    await scenes.find('[data-key="scene:2"]').trigger("click");
    await scenes.find('[data-key="scene:2"]').trigger("keydown", { key: "F2" });
    await flushPromises();
    expect(field(scenes).element.value).toBe("Shoreline walk");
    await field(scenes).trigger("keydown", { key: "Escape" });
    expect(field(scenes).exists()).toBe(false);
    // The title's double-click renames; it does not open the scene.
    await scenes.find('[data-testid="studio-title-scene-1"]').trigger("dblclick");
    await flushPromises();
    expect(router.currentRoute.value.query.open).toBeUndefined();
    await field(scenes).setValue("Rain at the rank");
    await field(scenes).trigger("blur");
    await flushPromises();
    expect(api.patchScene).toHaveBeenCalledWith(1, { name: "Rain at the rank" });
    expect(api.patchScene).toHaveBeenCalledTimes(1);
  });

  it("names props called New prop from their descriptions, all at once", async () => {
    api.patchPictureSet.mockResolvedValue({});
    const overview = structuredClone(OVERVIEW);
    overview.props = [
      { id: 40, name: "New prop", description: "a red umbrella, open", picture_ids: [41], favourite: false, scene_count: 0 },
      { id: 45, name: "New prop", description: "an old brass lantern", picture_ids: [46], favourite: false, scene_count: 0 },
      { id: 47, name: "Teacup", description: "a teacup", picture_ids: [48], favourite: false, scene_count: 0 },
    ];
    api.getStudioOverview.mockResolvedValue(overview);
    const wrapper = await mountAt("/studio?section=props");
    await wrapper.find('[data-key="prop:40"]').trigger("click");
    await wrapper.find('[data-key="prop:45"]').trigger("click", { ctrlKey: true });
    await wrapper.find('[data-key="prop:47"]').trigger("click", { ctrlKey: true });
    await wrapper.find('[data-key="prop:40"]').trigger("contextmenu");
    await flushPromises();
    // The teacup is named so already: two to name.
    expect(verb("name-from-description").textContent).toContain("Name 2 from their descriptions");
    verb("name-from-description").click();
    await flushPromises();
    expect(api.patchPictureSet.mock.calls).toEqual([
      [40, { name: "Red umbrella" }],
      [45, { name: "Old brass lantern" }],
    ]);
  });

  it("renames the item on F2 with one of its pictures selected, as its title says", async () => {
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    await wrapper.find('[data-testid="studio-pic-31"]').trigger("click");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "F2" }));
    await flushPromises();
    expect(wrapper.find('[data-testid="studio-item-rename"]').exists()).toBe(true);
  });

  it("renames an item from its lightbox title, and opens renaming from a sidebar Rename", async () => {
    api.patchCharacter.mockResolvedValue({});
    const wrapper = await mountAt("/studio?section=cast&open=cast:5");
    await wrapper.find('[data-testid="studio-item-title"]').trigger("dblclick");
    await flushPromises();
    const input = wrapper.find('[data-testid="studio-item-rename"]');
    expect(input.element.value).toBe("Mira");
    await input.setValue("Mira Holt");
    await input.trigger("keydown", { key: "Enter" });
    await flushPromises();
    expect(api.patchCharacter).toHaveBeenCalledWith(5, { name: "Mira Holt" });
    wrapper.unmount();

    const asked = await mountAt("/studio?section=locations&open=location:30&rename=1");
    await flushPromises();
    expect(asked.find('[data-testid="studio-item-rename"]').exists()).toBe(true);
    expect(router.currentRoute.value.query.rename).toBeUndefined();
  });
});

describe("a person's reference pictures", () => {
  it("shows them beside the wardrobe, and opens one in the Lightbox", async () => {
    api.getReferencePictures.mockImplementation(async (id) => ({
      reference_picture_ids: id === 5 ? [70, 71] : [],
    }));
    const wrapper = await mountAt("/studio?section=cast&open=cast:5");
    expect(api.getReferencePictures).toHaveBeenCalledWith(5);
    const refs = wrapper.findAll('[data-testid^="studio-ref-"]');
    expect(refs.map((r) => r.find("img").attributes("src"))).toEqual(["/thumb/70.webp", "/thumb/71.webp"]);
    await refs[1].trigger("dblclick");
    await flushPromises();
    expect(router.currentRoute.value.query.overlay).toBe("71");
  });

  it("draws a character sheet from the toolbar, or the blank after the pictures", async () => {
    api.getReferencePictures.mockResolvedValue({ reference_picture_ids: [70] });
    const wrapper = await mountAt("/studio?section=cast&open=cast:5");
    const last = wrapper.findAll('[data-testid="studio-refs"] button').at(-1);
    expect(last.attributes("data-testid")).toBe("studio-new-sheet-card");
    await last.trigger("click");
    await wrapper.find('[data-testid="studio-new-character-sheet"]').trigger("click");
    const asked = wrapper.emitted("item-sheets").map(([p]) => p);
    expect(asked).toHaveLength(2);
    for (const p of asked) {
      expect(p).toMatchObject({ kind: "character", character: { id: 5, name: "Mira", image_count: 0 } });
    }
  });

  it("says where they come from when there are none", async () => {
    const wrapper = await mountAt("/studio?section=cast&open=cast:6");
    expect(wrapper.find('[data-testid="studio-refs-none"]').text()).toContain("Juno's faces in Media");
    // The blank to draw a sheet is there with no pictures before it.
    expect(wrapper.find('[data-testid="studio-new-sheet-card"]').exists()).toBe(true);
  });

  it("does not say there are none when the read failed, and says it failed", async () => {
    api.getReferencePictures.mockRejectedValue(new Error("server down"));
    const notices = useNoticeStore();
    const error = vi.spyOn(notices, "error");
    const wrapper = await mountAt("/studio?section=cast&open=cast:6");
    expect(wrapper.find('[data-testid="studio-refs-none"]').exists()).toBe(false);
    expect(error).toHaveBeenCalledWith(expect.stringContaining("Couldn't read the reference pictures"), expect.anything());
  });
});

describe("a picture from the Studio in the Lightbox", () => {
  // Opened over All Pictures, and closed back onto the Studio as it was.
  async function opensAndComesBack(open) {
    const here = router.currentRoute.value.fullPath;
    await open();
    await flushPromises();
    const at = router.currentRoute.value;
    expect(at.name).toBe("all-pictures");
    await router.replace(lightboxCloseTarget(at.query));
    expect(router.currentRoute.value.fullPath).toBe(here);
    return at.query.overlay;
  }

  it("opens a location's picture on a double-click, and Esc comes back to the location", async () => {
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    const overlay = await opensAndComesBack(() =>
      wrapper.find('[data-testid="studio-pic-32"]').trigger("dblclick"),
    );
    expect(overlay).toBe("32");
  });

  // A scene's take opens from the sidebar (StudioSidebar.test.js).
  it("opens a person's picture the same way", async () => {
    const person = await mountAt("/studio?section=cast&open=cast:5");
    expect(
      await opensAndComesBack(() => person.find('[data-testid="studio-person-face"]').trigger("dblclick")),
    ).toBe("50");
  });
});

describe("placeholders for what is drawing in the background", () => {
  const drawing = (keys) => ({ phase: "drawing", runs: keys.map((key) => ({ key, status: "running" })) });

  it("puts a placeholder where outfit sheets will land, in the Wardrobe and the wearer's lightbox", async () => {
    // Still running, as Tasks lists them.
    useTasksStore().comfyuiRuns = [{ run_id: "r1", percent: 40 }, { run_id: "r2", percent: 0 }];
    useSheetDrawsStore().keep("outfit:5", {
      kind: "outfit",
      character: { id: 5, name: "Mira" },
      label: "Raincoat",
      snapshot: drawing(["r1", "r2"]),
    });
    const wardrobe = await mountAt("/studio?section=wardrobe");
    const placeholder = wardrobe.find('[data-testid="studio-sheet-placeholder-outfit"]');
    expect(placeholder.text()).toContain("Raincoat");
    expect(placeholder.text()).toContain("Drawing 2 sheets…");
    await placeholder.find(".draw-placeholder__frame").trigger("click");
    expect(wardrobe.emitted("item-sheets").at(-1)).toEqual([
      { kind: "outfit", character: { id: 5, name: "Mira" }, sheet: true },
    ]);
    // Worn by someone else, or by nobody, the outfit would not land here.
    const filter = wardrobe.findComponent('[data-testid="studio-filter-wearer"]');
    await filter.vm.$emit("update:modelValue", "6");
    expect(wardrobe.find('[data-testid="studio-sheet-placeholder-outfit"]').exists()).toBe(false);
    await filter.vm.$emit("update:modelValue", "nobody");
    expect(wardrobe.find('[data-testid="studio-sheet-placeholder-outfit"]').exists()).toBe(false);
    await filter.vm.$emit("update:modelValue", "5");
    expect(wardrobe.find('[data-testid="studio-sheet-placeholder-outfit"]').exists()).toBe(true);
    wardrobe.unmount();

    const person = await mountAt("/studio?section=cast&open=cast:5");
    expect(person.find('[data-testid="studio-outfit-placeholder"]').exists()).toBe(true);
    person.unmount();
    const other = await mountAt("/studio?section=cast&open=cast:6");
    expect(other.find('[data-testid="studio-outfit-placeholder"]').exists()).toBe(false);
  });

  it("puts a person's bar under their card while their outfit sheets draw", async () => {
    useTasksStore().comfyuiRuns = [{ run_id: "r1", percent: 40 }];
    useSheetDrawsStore().keep("outfit:5", {
      kind: "outfit",
      character: { id: 5, name: "Mira" },
      label: "Raincoat",
      snapshot: drawing(["r1"]),
    });
    const wrapper = await mountAt("/studio?section=cast");
    expect(wrapper.find('[data-testid="studio-sheets-progress-5"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="studio-sheets-progress-6"]').exists()).toBe(false);
  });

  it("puts a bar under a person whose sheets are drawing, and placeholders in Locations", async () => {
    const draws = useSheetDrawsStore();
    draws.keep("5", { kind: "character", character: { id: 5, name: "Mira" }, label: "Mira's sheets", snapshot: drawing(["c1"]) });
    draws.keep("location:", { kind: "location", character: null, label: "Pub", snapshot: drawing(["l1"]) });
    const cast = await mountAt("/studio?section=cast");
    expect(cast.find('[data-testid="studio-sheets-progress-5"]').exists()).toBe(true);
    expect(cast.find('[data-testid="studio-sheets-progress-6"]').exists()).toBe(false);
    cast.unmount();
    const places = await mountAt("/studio?section=locations");
    expect(places.find('[data-testid="studio-sheet-placeholder-location"]').text()).toContain("Pub");
  });

  it("puts a placeholder for each view More angles is drawing in the location's lightbox", async () => {
    useLocationDrawStore().report({
      locationId: 30, name: "Neon rain street", status: "Filming the place…",
      fraction: 0.3, ready: false, count: 3, making: "views",
    });
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    const tiles = wrapper.findAll('[data-testid^="studio-view-placeholder-"]');
    expect(tiles).toHaveLength(3);
    expect(tiles[0].text()).toContain("Filming the place…");
    expect(tiles[0].find(".draw-progress__track span").attributes("style")).toContain("width: 30%");
  });

  it("puts each placeholder where its item will land, among the cards by name", async () => {
    const overview = structuredClone(OVERVIEW);
    overview.locations.push({ id: 35, name: "Zen garden", picture_ids: [], favourite: false, scene_count: 0 });
    // The overview lists sets by name, as the server sorts them.
    overview.outfits.unshift({ id: 27, name: "Apron", character_id: 5, picture_ids: [28], favourite: false, scene_count: 0 });
    api.getStudioOverview.mockResolvedValue(overview);
    useSheetDrawsStore().keep("location:", { kind: "location", character: null, label: "Attic", snapshot: drawing(["l1"]) });
    useLocationDrawStore().report({ locationId: null, name: "The Office", status: "Filming the place…", fraction: 0.4, ready: false });
    const places = await mountAt("/studio?section=locations");
    const titles = places.findAll('[role="listitem"] .studio-card__title').map((t) => t.text());
    expect(titles).toEqual(["Attic", "Neon rain street", "The Office", "Zen garden"]);
    // A Shift range counts cards, not the placeholders between them.
    await places.find('[data-key="location:35"]').trigger("click");
    await places.find('[data-key="location:30"]').trigger("click", { shiftKey: true });
    expect(selected(places)).toEqual(["location:30", "location:35"]);
    places.unmount();

    useSheetDrawsStore().keep("outfit:5", { kind: "outfit", character: { id: 5, name: "Mira" }, label: "Beanie", snapshot: drawing(["o1"]) });
    const person = await mountAt("/studio?section=cast&open=cast:5");
    const wardrobe = person.find('[data-testid="studio-outfit-placeholder"]').element.parentElement;
    const names = ["Apron", "Beanie", "Mustard raincoat"];
    expect([...wardrobe.children].map((c, i) => c.textContent.includes(names[i]))).toEqual([true, true, true]);
  });
});

describe("a location draw in the background", () => {
  it("shows its progress under the location's card, and opens it from there", async () => {
    const draws = useLocationDrawStore();
    draws.report({ locationId: 30, name: "Neon rain street", status: "Filming the place…", fraction: 0.4, ready: false });
    const wrapper = await mountAt("/studio?section=locations");
    const bar = wrapper.find('[data-testid="studio-draw-progress-30"]');
    expect(bar.text()).toContain("Filming the place…");
    expect(bar.find(".draw-progress__track span").attributes("style")).toContain("width: 40%");
    await bar.trigger("click");
    expect(draws.dialogOpen).toBe(true);
    // The card itself still selects: the bar is its own control.
    expect(wrapper.find('[data-key="location:30"]').attributes("aria-pressed")).toBe("false");
  });

  it("shows a new location being drawn as a card of its own until its set exists", async () => {
    const draws = useLocationDrawStore();
    draws.report({ locationId: null, name: "Hotel room", status: "Wide pictures to choose from", fraction: 1, ready: true });
    const wrapper = await mountAt("/studio?section=locations");
    const card = wrapper.find('[data-testid="studio-new-location-draw"]');
    expect(card.text()).toContain("Hotel room");
    expect(card.element.parentElement.textContent).toContain("Wide pictures to choose from");
    await card.find(".draw-placeholder__frame").trigger("click");
    expect(draws.dialogOpen).toBe(true);
    draws.report(null);
    await flushPromises();
    expect(wrapper.find('[data-testid="studio-new-location-draw"]').exists()).toBe(false);
  });
});

describe("a location's pictures", () => {
  const pic = (wrapper, id) => wrapper.find(`[data-testid="studio-pic-${id}"]`);
  const chosen = (wrapper) =>
    wrapper.findAll(".studio-angle__pick[aria-pressed=true]").map((b) => b.attributes("data-testid"));

  it("shows every picture, the first four named, and takes the selected out of the location", async () => {
    const overview = structuredClone(OVERVIEW);
    overview.locations[0].picture_ids = [31, 32, 33, 34, 35];
    api.getStudioOverview.mockResolvedValue(overview);
    api.removePictureFromSet.mockResolvedValue({});
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    expect(wrapper.findAll("figcaption").map((f) => f.text())).toEqual([
      "Front", "Reverse", "Left", "Right", "Picture 5",
    ]);
    await pic(wrapper, 31).trigger("click");
    await pic(wrapper, 33).trigger("click", { ctrlKey: true });
    expect(chosen(wrapper)).toEqual(["studio-pic-31", "studio-pic-33"]);
    // The selection pill, as on every grid.
    await wrapper.find('[data-testid="studio-pics-bar"] [data-verb="remove"]').trigger("click");
    await flushPromises();
    expect(api.removePictureFromSet.mock.calls).toEqual([[30, 31], [30, 33]]);
    // The picture is only taken out of the location, never deleted.
    expect(api.deletePictures).not.toHaveBeenCalled();
  });

  it("deletes the selected pictures from the pill, to the Scrapheap", async () => {
    api.deletePictures.mockResolvedValue({});
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    await pic(wrapper, 32).trigger("click");
    await wrapper.find('[data-testid="studio-pics-bar"] [data-verb="delete"]').trigger("click");
    await flushPromises();
    expect(api.deletePictures).toHaveBeenCalledWith([32]);
    expect(wrapper.find('[data-testid="studio-pics-bar"]').exists()).toBe(false);
  });

  it("deletes a Shift range with the Delete key, and Esc clears before it closes", async () => {
    api.deletePictures.mockResolvedValue({});
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    await pic(wrapper, 31).trigger("click");
    await pic(wrapper, 33).trigger("click", { shiftKey: true });
    expect(chosen(wrapper)).toEqual(["studio-pic-31", "studio-pic-32", "studio-pic-33"]);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Delete" }));
    await flushPromises();
    expect(api.deletePictures).toHaveBeenCalledWith([31, 32, 33]);

    await pic(wrapper, 34).trigger("click");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    expect(chosen(wrapper)).toEqual([]);
    expect(router.currentRoute.value.query.open).toBe("location:30");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    expect(router.currentRoute.value.query.open).toBeUndefined();
  });

  it("deletes from the right-click menu, the picture under it alone when it was not selected", async () => {
    api.deletePictures.mockResolvedValue({});
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    await pic(wrapper, 31).trigger("click");
    await pic(wrapper, 34).trigger("contextmenu");
    await flushPromises();
    expect(chosen(wrapper)).toEqual(["studio-pic-34"]);
    document.body.querySelector('[data-testid="studio-pics-menu"] [data-verb="delete"]').click();
    await flushPromises();
    expect(api.deletePictures).toHaveBeenCalledWith([34]);
    expect(document.body.querySelector('[data-testid="studio-pics-menu"]')).toBeNull();
  });

  it("closes only the picture menu on Esc, keeping the selection and the lightbox", async () => {
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    await pic(wrapper, 31).trigger("contextmenu");
    await flushPromises();
    // Any other Esc handler, as an overlay further out would have.
    const heard = vi.fn();
    window.addEventListener("keydown", heard);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    window.removeEventListener("keydown", heard);
    await flushPromises();
    expect(heard).not.toHaveBeenCalled();
    expect(document.body.querySelector('[data-testid="studio-pics-menu"]')).toBeNull();
    expect(chosen(wrapper)).toEqual(["studio-pic-31"]);
    expect(router.currentRoute.value.query.open).toBe("location:30");
  });

  it("keeps the lightbox's keys off while the picture menu is open", async () => {
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    await pic(wrapper, 31).trigger("contextmenu");
    await flushPromises();
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Delete" }));
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight" }));
    await flushPromises();
    expect(api.deletePictures).not.toHaveBeenCalled();
    expect(router.currentRoute.value.query.open).toBe("location:30");
  });

  it("steps with Right, but not behind the pill's open menu", async () => {
    const overview = structuredClone(OVERVIEW);
    overview.locations.push({ ...overview.locations[0], id: 35, name: "Pier" });
    api.getStudioOverview.mockResolvedValue(overview);
    await mountAt("/studio?section=locations&open=location:30");
    // The count button, as Vuetify leaves it: focus stays on it.
    const count = document.createElement("button");
    count.setAttribute("aria-haspopup", "menu");
    document.body.appendChild(count);
    try {
      for (const [expanded, open] of [
        ["true", "location:30"],
        ["false", "location:35"],
      ]) {
        count.setAttribute("aria-expanded", expanded);
        count.dispatchEvent(
          new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }),
        );
        await flushPromises();
        expect(router.currentRoute.value.query.open).toBe(open);
      }
    } finally {
      count.remove();
    }
  });

  it("ranges from the picture clicked last, as the photo grid does", async () => {
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    await pic(wrapper, 31).trigger("click");
    await pic(wrapper, 34).trigger("click", { ctrlKey: true });
    await pic(wrapper, 33).trigger("click", { shiftKey: true });
    expect(chosen(wrapper)).toEqual(["studio-pic-33", "studio-pic-34"]);
  });

  it("deletes the selected pictures with Backspace, as the photo grid does", async () => {
    api.deletePictures.mockResolvedValue({});
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    await pic(wrapper, 32).trigger("click");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Backspace" }));
    await flushPromises();
    expect(api.deletePictures).toHaveBeenCalledWith([32]);
  });

  it("returns focus to the picture when an outside press closes its menu", async () => {
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    await pic(wrapper, 31).trigger("contextmenu");
    await flushPromises();
    document.body.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    await flushPromises();
    expect(document.body.querySelector('[data-testid="studio-pics-menu"]')).toBeNull();
    expect(document.activeElement).toBe(pic(wrapper, 31).element);
  });

  it("does not bring the menu back when Esc closes it while it is opening", async () => {
    const wrapper = await mountAt("/studio?section=locations&open=location:30");
    const opening = pic(wrapper, 31).trigger("contextmenu");
    // Esc lands after the menu is drawn and before its reposition runs.
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await opening;
    await flushPromises();
    expect(document.body.querySelector('[data-testid="studio-pics-menu"]')).toBeNull();
  });
});

describe("a scene", () => {
  it("asks before it deletes a scene", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    const remove = () =>
      wrapper.findAll("button").find((b) => b.text().includes("Delete the scene"));
    api.confirm.mockResolvedValueOnce(false);
    await remove().trigger("click");
    await flushPromises();
    expect(api.confirm).toHaveBeenCalledWith(expect.objectContaining({ danger: true }));
    expect(api.deleteScene).not.toHaveBeenCalled();
    api.confirm.mockResolvedValueOnce(true);
    api.deleteScene.mockResolvedValue({});
    await remove().trigger("click");
    await flushPromises();
    expect(api.deleteScene).toHaveBeenCalledWith(1);
  });

  it("keeps following its shoots after one failed read", async () => {
    vi.useFakeTimers();
    api.getScene
      .mockResolvedValueOnce({ ...SCENE, runs: [{ key: "run-a" }] })
      .mockRejectedValueOnce(new Error("network"))
      .mockResolvedValue({ ...SCENE, runs: [] });
    await mountAt("/studio?open=scene:1");
    await vi.advanceTimersByTimeAsync(3100);
    await vi.advanceTimersByTimeAsync(3100);
    expect(api.getScene).toHaveBeenCalledTimes(3);
  });

  it("tries a failed first read of the scene again, but not a refused one", async () => {
    vi.useFakeTimers();
    api.getScene.mockRejectedValueOnce(new Error("network"));
    const wrapper = await mountAt("/studio?open=scene:1");
    expect(wrapper.text()).toContain("Couldn't read the scene");
    await vi.advanceTimersByTimeAsync(3100);
    expect(wrapper.find('[data-testid="scene-mark-person-0"]').exists()).toBe(true);

    api.getScene.mockReset();
    api.getScene.mockRejectedValue(
      Object.assign(new Error("gone"), { response: { status: 404, data: { detail: "No scene 2." } } }),
    );
    await router.push("/studio?open=scene:2");
    await vi.advanceTimersByTimeAsync(10000);
    expect(api.getScene).toHaveBeenCalledTimes(1);
  });

  it("puts a box on the stage for each person and prop", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    expect(wrapper.find('[data-testid="studio-scene"]').exists()).toBe(true);
    const marks = wrapper.findAll("[data-testid^=scene-mark-]").map((m) => m.text());
    expect(marks[0]).toContain("Mira");
    expect(marks[1]).toContain("Juno");
    expect(marks[2]).toContain("Red umbrella · held by Juno");
  });

  it("puts a person's face in the corner of a box that shows their outfit, not twice", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    expect(wrapper.find('[data-testid="scene-pic-person-0"]').attributes("src")).toBe("/thumb/21.webp");
    expect(wrapper.find('[data-testid="scene-face-person-0"]').attributes("src")).toBe("/thumb/50.webp");
    // Juno has no outfit, so the box already shows their own picture.
    expect(wrapper.find('[data-testid="scene-pic-person-1"]').attributes("src")).toBe("/thumb/60.webp");
    expect(wrapper.find('[data-testid="scene-face-person-1"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="scene-face-prop-0"]').exists()).toBe(false);
  });

  it("hides box outlines and names but the selected box's, and keeps the choice", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    const stage = () => wrapper.find('[data-testid="scene-stage"]');
    const toggle = () => wrapper.find('[data-testid="scene-outlines"]');
    expect(stage().classes()).not.toContain("scene-stage--bare");
    expect(toggle().attributes("aria-pressed")).toBe("false");
    expect(toggle().attributes("aria-label")).toBe("Hide box outlines and names");

    await toggle().trigger("click");
    expect(stage().classes()).toContain("scene-stage--bare");
    expect(toggle().attributes("aria-pressed")).toBe("true");
    expect(toggle().attributes("aria-label")).toBe("Hide box outlines and names");
    // Only the chrome goes: the face stays, it is the picture.
    expect(wrapper.find('[data-testid="scene-face-person-0"]').exists()).toBe(true);
    expect(localStorage.getItem("pixlstash:studioOutlines")).toBe("off");
    await wrapper.find('[data-testid="scene-mark-person-0"]').trigger("pointerdown");
    expect(wrapper.find('[data-testid="scene-mark-person-0"]').classes()).toContain("scene-mark--on");

    wrapper.unmount();
    const again = await mountAt("/studio?open=scene:1");
    expect(again.find('[data-testid="scene-stage"]').classes()).toContain("scene-stage--bare");
    await again.find('[data-testid="scene-outlines"]').trigger("click");
    expect(again.find('[data-testid="scene-stage"]').classes()).not.toContain("scene-stage--bare");
    expect(localStorage.getItem("pixlstash:studioOutlines")).toBe("on");
  });

  it("gives the stage its location picture's shape, so a box is a share of the shot's frame", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    const stage = wrapper.find('[data-testid="scene-stage"]');
    const picture = stage.find("img");
    expect(picture.exists()).toBe(true);
    Object.defineProperty(picture.element, "naturalWidth", { value: 2560 });
    Object.defineProperty(picture.element, "naturalHeight", { value: 1440 });
    await picture.trigger("load");
    expect(stage.element.style.aspectRatio).toBe("2560 / 1440");
  });

  it("places and sizes a box from the keyboard", async () => {
    vi.useFakeTimers();
    api.patchScene.mockImplementation(async (_id, body) => ({ ...SCENE, ...body }));
    const wrapper = await mountAt("/studio?open=scene:1");
    const mira = wrapper.find('[data-testid="scene-mark-person-0"]');
    await mira.trigger("keydown", { key: "ArrowRight" });
    await mira.trigger("keydown", { key: "ArrowDown", altKey: true });
    await vi.advanceTimersByTimeAsync(700);
    const cast = api.patchScene.mock.calls.at(-1)[1].cast;
    expect(cast[0].box.map((v) => Math.round(v * 100))).toEqual([12, 20, 20, 72]);
  });

  it("warns on a selected standing person's box too short to be followed, not a lying one", async () => {
    api.getScene.mockResolvedValue({
      ...SCENE,
      cast: [
        { ...SCENE.cast[0], box: [0.1, 0.4, 0.1, 0.39] },
        { ...SCENE.cast[1], pose: "Lying on the bench", box: [0.5, 0.6, 0.3, 0.2] },
      ],
      props: [],
    });
    api.patchScene.mockImplementation(async (_id, body) => ({ ...SCENE, ...body }));
    const wrapper = await mountAt("/studio?open=scene:1");
    const warning = () => wrapper.find('[data-testid="scene-small-person-0"]');
    const status = () => wrapper.find('[data-testid="scene-small-status"]').text();
    // Said while the box is worked on, not on every box on the stage.
    expect(warning().exists()).toBe(false);
    expect(status()).toBe("");
    const mira = wrapper.find('[data-testid="scene-mark-person-0"]');
    await mira.trigger("keydown", { key: "ArrowRight" });
    expect(warning().text()).toContain("bigger than this box");
    expect(status()).toContain("bigger than this box");
    // More of the stage is above this box than below it: the chip goes there.
    expect(warning().classes()).toContain("scene-small--above");
    // A seated person's box is low by design.
    await wrapper.find("textarea[placeholder^='on her toes']").setValue("Seated on the kerb");
    expect(warning().exists()).toBe(false);
    await wrapper.find("textarea[placeholder^='on her toes']").setValue("Crouching behind the bin");
    expect(warning().exists()).toBe(false);
    await wrapper.find("textarea[placeholder^='on her toes']").setValue("");
    expect(warning().exists()).toBe(true);
    // Sized to the line, the engine follows it.
    await mira.trigger("keydown", { key: "ArrowDown", altKey: true });
    expect(warning().exists()).toBe(false);
    expect(status()).toBe("");
    await mira.trigger("keydown", { key: "ArrowUp", altKey: true });
    expect(warning().exists()).toBe(true);

    await wrapper.find('[data-testid="scene-mark-person-1"]').trigger("pointerdown");
    expect(warning().exists()).toBe(false);
    expect(wrapper.find('[data-testid="scene-small-person-1"]').exists()).toBe(false);
    expect(status()).toBe("");
  });

  it("never sizes a box past the stage's edge into a negative size", async () => {
    vi.useFakeTimers();
    api.getScene.mockResolvedValue({
      ...SCENE,
      cast: [{ ...SCENE.cast[0], box: [1.05, 1.05, 0.2, 0.2] }],
      props: [],
    });
    api.patchScene.mockImplementation(async (_id, body) => ({ ...SCENE, ...body }));
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper
      .find('[data-testid="scene-mark-person-0"]')
      .trigger("keydown", { key: "ArrowLeft", altKey: true });
    await vi.advanceTimersByTimeAsync(700);
    const [, , w, h] = api.patchScene.mock.calls.at(-1)[1].cast[0].box;
    expect(w).toBeGreaterThan(0);
    expect(h).toBeGreaterThan(0);
  });

  it("puts down what a person held when they are taken out of the scene", async () => {
    api.patchScene.mockImplementation(async (_id, body) => ({ ...SCENE, ...body }));
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper.find('[data-testid="scene-mark-person-1"]').trigger("pointerdown");
    await wrapper.find('[data-testid="scene-remove"]').trigger("click");
    await flushPromises();
    const body = api.patchScene.mock.calls.at(-1)[1];
    expect(body.cast.map((m) => m.character_id)).toEqual([5]);
    expect(body.props[0].held_by).toBeNull();
  });

  it("never moves a box wider than the stage off its left edge", async () => {
    vi.useFakeTimers();
    api.getScene.mockResolvedValue({
      ...SCENE,
      cast: [{ ...SCENE.cast[0], box: [0, 0, 1.2, 1.2] }],
      props: [],
    });
    api.patchScene.mockImplementation(async (_id, body) => ({ ...SCENE, ...body }));
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper.find('[data-testid="scene-mark-person-0"]').trigger("keydown", { key: "ArrowRight" });
    await vi.advanceTimersByTimeAsync(700);
    const [x, y] = api.patchScene.mock.calls.at(-1)[1].cast[0].box;
    expect(x).toBeGreaterThanOrEqual(0);
    expect(y).toBeGreaterThanOrEqual(0);
  });

  it("shoots with the chosen workflow, filling its picture inputs from the shot", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper.find('[data-testid="scene-shoot"]').trigger("click");
    await flushPromises();
    // The fixed input is not counted, so two references are asked for.
    expect(api.writeShot).toHaveBeenLastCalledWith(1, {
      kind: "still",
      max_references: 2,
      picture_tag: "picture {n}",
    });
    const body = api.runWorkflowCard.mock.calls[0][0];
    expect(body.workflow_id).toBe("manual:edit");
    expect(body.prompt).toBe("A medium shot in a neon street (picture 1).");
    expect(body.inputs).toEqual([
      { slot_label: "Picture 1", input_name: "image", picture_id: 31 },
      { slot_label: "Picture 2", input_name: "image", picture_id: 77 },
    ]);
    expect(body.count).toBe(2);
    expect(api.followSceneRuns).toHaveBeenCalledWith(1, [
      { key: "run-a", kind: "still", from_picture_id: null },
      { key: "run-b", kind: "still", from_picture_id: null },
    ]);
    expect(useStudioStore().sceneTakes.runs).toHaveLength(2);
  });

  it("shoots one take through the 3D figure route, installing its packages first", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const figures = {
      id: "manual:figures",
      name: "Qwen-Image 2.1 3D Figures Scene (PixlStash)",
      built_in: true,
      type: null,
      reference_inputs: 0,
    };
    api.listWorkflowCards.mockResolvedValue({ cards: [figures] });
    const idle = { installed: false, installing: false, error: null, size_mb: 500, running: false };
    api.getFiguresStatus.mockResolvedValue(idle);
    api.installFigures.mockResolvedValue({ ...idle, installing: true });
    const wrapper = await mountAt("/studio?open=scene:1");
    await flushPromises();
    const shootButton = () => wrapper.find('[data-testid="scene-shoot"]');
    expect(shootButton().attributes("disabled")).toBeDefined();
    expect(wrapper.find('[data-testid="scene-figures-install-hint"]').text()).toContain("500 MB");

    api.getFiguresStatus.mockResolvedValue({ ...idle, installed: true });
    await wrapper.find('[data-testid="scene-figures-install"]').trigger("click");
    await vi.advanceTimersByTimeAsync(3100);
    await flushPromises();
    expect(api.installFigures).toHaveBeenCalledTimes(1);
    expect(wrapper.find('[data-testid="scene-figures-install"]').exists()).toBe(false);

    api.startFigureShoot.mockResolvedValue({ job_id: "job-1" });
    const job = { job_id: "job-1", scene_id: 1, state: "running", step: "Building the 3D figures", notes: [] };
    api.getFigureShoot.mockResolvedValue(job);
    expect(shootButton().text()).toContain("Shoot 1");
    await shootButton().trigger("click");
    await flushPromises();
    expect(api.startFigureShoot).toHaveBeenCalledWith(1);
    // Not run as a workflow: the server does the whole chain.
    expect(api.runWorkflowCard).not.toHaveBeenCalled();
    expect(wrapper.find('[data-testid="scene-figures-step"]').text()).toContain("Building the 3D figures");

    const reads = api.getScene.mock.calls.length;
    api.getFigureShoot.mockResolvedValue({
      ...job,
      state: "done",
      step: "Done",
      picture_id: 900,
      notes: ["Ben was moved 1.9 m to stand on free floor."],
    });
    await vi.advanceTimersByTimeAsync(3100);
    await flushPromises();
    expect(wrapper.find('[data-testid="scene-figures-step"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="scene-figures-note"]').text()).toContain("Ben was moved");
    expect(api.getScene.mock.calls.length).toBeGreaterThan(reads);
  });

  it("waits out a 3D figure shoot started elsewhere, then shows its take", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    api.listWorkflowCards.mockResolvedValue({
      cards: [
        {
          id: "manual:figures",
          name: "Qwen-Image 2.1 3D Figures Scene (PixlStash)",
          built_in: true,
          type: null,
          reference_inputs: 0,
        },
      ],
    });
    const busy = { installed: true, installing: false, error: null, size_mb: 500, running: true };
    api.getFiguresStatus.mockResolvedValue(busy);
    const wrapper = await mountAt("/studio?open=scene:1");
    await flushPromises();
    expect(wrapper.find('[data-testid="scene-shoot"]').attributes("disabled")).toBeDefined();
    expect(wrapper.find('[data-testid="scene-figures-busy"]').exists()).toBe(true);
    // Ctrl+Enter gets past a disabled button, but not past a running shoot.
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true }));
    await flushPromises();
    expect(api.startFigureShoot).not.toHaveBeenCalled();

    const reads = api.getScene.mock.calls.length;
    api.getFiguresStatus.mockResolvedValue({ ...busy, running: false });
    await vi.advanceTimersByTimeAsync(3100);
    await flushPromises();
    expect(api.getScene.mock.calls.length).toBeGreaterThan(reads);
    expect(wrapper.find('[data-testid="scene-shoot"]').attributes("disabled")).toBeUndefined();
  });

  it("offers a scene workflow first and fans every picture into its one input", async () => {
    api.listWorkflowCards.mockResolvedValue({
      cards: [
        { id: "manual:edit", name: "Image Edit", type: "img2img", reference_inputs: 2 },
        {
          id: "builtin:scene",
          name: "MiniMax H3 Image Scene (PixlStash)",
          type: "txt2img",
          reference_inputs: 1,
          built_in: true,
        },
      ],
    });
    api.preflightWorkflowRun.mockResolvedValue({
      groups: [
        {
          picture_inputs: [
            {
              slot_label: "Scene pictures",
              input_name: "image",
              mode: "fill",
              more_pictures: 98,
              picture_tag: "<Picture {n}>",
            },
          ],
        },
      ],
    });
    const collage = [
      { picture_id: 77, box: [0.1, 0.2, 0.2, 0.7] },
      { picture_id: 21, box: [0.5, 0.2, 0.2, 0.7] },
    ];
    api.writeShot.mockResolvedValue({
      prompt: "A scene",
      negative: "",
      references: [31, 77, 21],
      loras: [],
      composition: collage,
    });
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper.find('[data-testid="scene-shoot"]').trigger("click");
    await flushPromises();
    // One fanning input: the shot is asked for a collage of the boxes.
    expect(api.writeShot).toHaveBeenLastCalledWith(1, {
      kind: "still",
      max_references: 99,
      picture_tag: "<Picture {n}>",
      composition: true,
    });
    const body = api.runWorkflowCard.mock.calls[0][0];
    expect(body.workflow_id).toBe("builtin:scene");
    expect(body.inputs).toEqual([
      {
        slot_label: "Scene pictures",
        input_name: "image",
        picture_id: 31,
        more_picture_ids: [77, 21],
        composition: collage,
      },
    ]);
    // No frame chosen: the run keeps the location's shape and the workflow's size.
    expect(body.canvas).toBeUndefined();
  });

  it("asks for no collage through a scene workflow that does not read MiniMax's tags", async () => {
    api.preflightWorkflowRun.mockResolvedValue({
      groups: [
        {
          picture_inputs: [
            { slot_label: "Scene pictures", input_name: "image", mode: "fill", more_pictures: 99, picture_tag: "picture {n}" },
          ],
        },
      ],
    });
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper.find('[data-testid="scene-shoot"]').trigger("click");
    await flushPromises();
    // Krea 2 pastes a collage in as content: it fans, but gets no collage.
    expect(api.writeShot.mock.calls.at(-1)[1].composition).toBeUndefined();
    expect(api.runWorkflowCard.mock.calls.at(-1)[0].inputs[0].composition).toBeUndefined();
    // Nor box lines: its model was not trained on them.
    expect(api.writeShot.mock.calls.at(-1)[1].grounded).toBeUndefined();
  });

  it("asks for box lines through a workflow whose model reads them", async () => {
    api.preflightWorkflowRun.mockResolvedValue({
      groups: [
        {
          picture_inputs: [
            {
              slot_label: "Scene pictures",
              input_name: "image",
              mode: "fill",
              more_pictures: 99,
              picture_tag: "picture {n}",
              box_lines: true,
            },
          ],
        },
      ],
    });
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper.find('[data-testid="scene-shoot"]').trigger("click");
    await flushPromises();
    expect(api.writeShot.mock.calls.at(-1)[1]).toMatchObject({ kind: "still", grounded: true });
    expect(api.writeShot.mock.calls.at(-1)[1].composition).toBeUndefined();
  });

  it("frames the shot: a chosen shape crops the stage, and the run gets the shape and size", async () => {
    vi.useFakeTimers();
    api.patchScene.mockImplementation(async (_id, body) => ({ ...SCENE, ...body }));
    api.preflightWorkflowRun.mockResolvedValue({
      groups: [
        {
          canvas: { megapixels: 16 },
          picture_inputs: [
            { slot_label: "Scene pictures", input_name: "image", mode: "fill", more_pictures: 9, picture_tag: "picture {n}" },
          ],
        },
      ],
    });
    const wrapper = await mountAt("/studio?open=scene:1");
    await flushPromises();
    const select = (id) =>
      wrapper.findAllComponents({ name: "AppSelect" }).find((c) => c.attributes("data-testid") === id);
    // The workflow's own size is offered by name, from its pre-flight.
    expect(select("scene-megapixels").props("options")[0].label).toBe("The workflow's (16 MP)");

    select("scene-aspect").vm.$emit("update:modelValue", "1:1");
    select("scene-megapixels").vm.$emit("update:modelValue", "4");
    await vi.advanceTimersByTimeAsync(700);
    const camera = api.patchScene.mock.calls.at(-1)[1].camera;
    expect(camera).toMatchObject({ aspect: "1:1", megapixels: 4 });
    // The stage shows the frame the shot is drawn in: the location cropped square.
    const stage = wrapper.find('[data-testid="scene-stage"]');
    expect(stage.element.style.aspectRatio).toBe("1 / 1");
    expect(wrapper.find('[data-testid="scene-frame-pixels"]').text()).toBe("About 2048 × 2048 pixels");

    await wrapper.find('[data-testid="scene-shoot"]').trigger("click");
    await vi.advanceTimersByTimeAsync(10);
    await flushPromises();
    expect(api.runWorkflowCard.mock.calls.at(-1)[0].canvas).toEqual({ aspect: "1:1", megapixels: 4 });
  });

  it("picks the framing in the camera band: shot, any of the location's pictures, and the hold", async () => {
    vi.useFakeTimers();
    const overview = structuredClone(OVERVIEW);
    overview.locations[0].picture_ids = [31, 32, 33, 34, 35, 36, 37, 38];
    api.getStudioOverview.mockResolvedValue(overview);
    // Nobody in a box, so the shot size is said.
    const unboxed = SCENE.cast.map((m) => ({ ...m, box: null }));
    api.getScene.mockResolvedValue({ ...SCENE, cast: unboxed, camera: { shot: "medium", view: 6 } });
    api.patchScene.mockImplementation(async (_id, body) => ({ ...SCENE, ...body }));
    const wrapper = await mountAt("/studio?open=scene:1");
    await flushPromises();
    const radios = (id) => wrapper.findAll(`[data-testid="${id}"] [role="radio"]`);
    const names = (id) => radios(id).map((r) => r.attributes("aria-label"));
    expect(names("scene-shot")).toEqual(["Shot: Wide", "Shot: Medium", "Shot: Close"]);
    // Past six pictures the track shows five, the chosen one fifth.
    expect(names("scene-view")).toEqual([
      "Seen from: Front", "Seen from: Reverse", "Seen from: Left", "Seen from: Right", "Seen from: Picture 7",
    ]);
    expect(radios("scene-view")[4].attributes("aria-checked")).toBe("true");
    expect(radios("scene-view")[4].find("img").attributes("src")).toContain("37");
    // The rest are in the "+n" menu.
    const rows = wrapper.findAll('[data-testid="scene-view-menu"] [role="menuitemradio"]');
    expect(rows.map((r) => r.text())).toEqual(["Picture 5", "Picture 6", "Picture 8"]);
    await rows[2].trigger("click");
    await flushPromises();
    expect(api.patchScene.mock.calls.at(-1)[1].camera).toMatchObject({ view: 7 });
    expect(names("scene-view")[4]).toBe("Seen from: Picture 8");

    // Exact until it is changed; the shot is unchanged by it.
    expect(names("scene-hold")).toEqual(["Camera may move: Exact", "Camera may move: Near", "Camera may move: Loose"]);
    expect(radios("scene-hold")[0].attributes("aria-checked")).toBe("true");
    await radios("scene-hold")[1].trigger("click");
    await flushPromises();
    expect(api.patchScene.mock.calls.at(-1)[1].camera).toMatchObject({ shot: "medium", view: 7, hold: "near" });
  });

  it("offers only the camera choices the shot will say", async () => {
    const radios = (wrapper, id) => wrapper.findAll(`[data-testid="${id}"] [role="radio"]`);
    // Laid out (the location pictured, people in boxes): the boxes frame it.
    let wrapper = await mountAt("/studio?open=scene:1");
    await flushPromises();
    expect(radios(wrapper, "scene-shot")).toHaveLength(0);
    expect(radios(wrapper, "scene-view").length).toBeGreaterThan(0);
    expect(radios(wrapper, "scene-hold")).toHaveLength(3);
    wrapper.unmount();

    // A model that reads box lines still says the shot size.
    api.preflightWorkflowRun.mockResolvedValue({
      groups: [{ picture_inputs: [{ slot_label: "Picture 1", input_name: "image", mode: "fill", box_lines: true }] }],
    });
    wrapper = await mountAt("/studio?open=scene:1");
    await flushPromises();
    expect(radios(wrapper, "scene-shot")).toHaveLength(3);
    wrapper.unmount();

    // The 3D-figure route says neither, boxed or not.
    api.listWorkflowCards.mockResolvedValue({
      cards: [{ id: "manual:figures", name: "Qwen-Image 2.1 3D Figures Scene (PixlStash)", built_in: true, type: null, reference_inputs: 0 }],
    });
    api.getFiguresStatus.mockResolvedValue({ installed: true, installing: false, error: null, size_mb: 500, running: false });
    api.getScene.mockResolvedValue({ ...SCENE, cast: SCENE.cast.map((m) => ({ ...m, box: null })) });
    wrapper = await mountAt("/studio?open=scene:1");
    await flushPromises();
    expect(radios(wrapper, "scene-shot")).toHaveLength(0);
    expect(radios(wrapper, "scene-hold")).toHaveLength(0);
    expect(radios(wrapper, "scene-view").length).toBeGreaterThan(0);
  });

  it("keeps handing a shoot's runs to the scene when the first hand-over fails", async () => {
    vi.useFakeTimers();
    api.followSceneRuns.mockRejectedValueOnce(new Error("network"));
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper.find('[data-testid="scene-shoot"]').trigger("click");
    await vi.advanceTimersByTimeAsync(3100);
    expect(api.followSceneRuns).toHaveBeenCalledTimes(2);
    expect(api.followSceneRuns.mock.calls[1]).toEqual(api.followSceneRuns.mock.calls[0]);
    expect(useStudioStore().sceneTakes.runs).toHaveLength(2);
  });

  it("stops handing a shoot's runs over when the scene refuses them", async () => {
    vi.useFakeTimers();
    api.followSceneRuns.mockRejectedValue(
      Object.assign(new Error("gone"), { response: { status: 404, data: { detail: "No scene 1." } } }),
    );
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper.find('[data-testid="scene-shoot"]').trigger("click");
    await vi.advanceTimersByTimeAsync(10000);
    expect(api.followSceneRuns).toHaveBeenCalledTimes(1);
  });

  const TAKES = [
    { picture_id: 900, kind: "still", from_picture_id: null, format: "png" },
    { picture_id: 901, kind: "still", from_picture_id: null, format: "png" },
    { picture_id: 902, kind: "clip", from_picture_id: 900, format: "mp4" },
  ];
  // The sidebar selects the takes (StudioSidebar.test.js); the scene acts on them.
  const select = async (...ids) => {
    useStudioStore().selectedTakes = ids;
    await flushPromises();
  };

  it("keeps the stage under one selected take, until a person is picked", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    const store = useStudioStore();
    expect(store.sceneTakes).toEqual({ sceneId: 1, takes: SCENE.takes, runs: [] });
    // The lightbox draws no takes of its own: the sidebar lists them.
    expect(wrapper.find("[data-testid^=scene-take-]").exists()).toBe(false);
    await select(900);
    // Selecting only selects: the blocking stays, with the takes' pill over it.
    expect(wrapper.find('[data-testid="scene-stage"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="scene-mark-person-0"]').exists()).toBe(true);
    expect(wrapper.find('img[src="/thumb/900.webp"]').exists()).toBe(false);
    expect(wrapper.findComponent({ name: "StudioSelectionBar" }).props("count")).toBe(1);
    // Enter on someone in the scene picks them and puts the take away.
    await wrapper.find('[data-testid="scene-shelf-cast-5"]').trigger("keydown", { key: "Enter" });
    expect(store.selectedTakes).toEqual([]);
    expect(wrapper.find('[data-testid="scene-stage"]').exists()).toBe(true);
    // Esc clears the takes before it closes the scene.
    await select(900);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    expect(store.selectedTakes).toEqual([]);
    expect(router.currentRoute.value.query.open).toBe("scene:1");
    wrapper.unmount();
    expect(store.sceneTakes).toBe(null);
  });

  it("puts a selected take away when a later read no longer has it", async () => {
    vi.useFakeTimers();
    api.getScene.mockResolvedValue({ ...SCENE, runs: [{ key: "run-a", kind: "still" }] });
    await mountAt("/studio?open=scene:1");
    const store = useStudioStore();
    store.selectedTakes = [900];
    api.getScene.mockResolvedValue({ ...SCENE, takes: [] });
    await vi.advanceTimersByTimeAsync(3100);
    expect(store.sceneTakes.takes).toEqual([]);
    expect(store.selectedTakes).toEqual([]);
  });

  it("keeps the stage under several selected takes, and films only one still", async () => {
    api.getScene.mockResolvedValue({ ...SCENE, takes: TAKES });
    const wrapper = await mountAt("/studio?open=scene:1");
    await select(900, 902);
    expect(wrapper.find('[data-testid="scene-stage"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="scene-mark-person-0"]').exists()).toBe(true);
    const bar = wrapper.findComponent({ name: "StudioSelectionBar" });
    expect(bar.props("count")).toBe(2);
    if (SCENE_CLIPS) expect(bar.props("verbs")[0].reason).toBe("Make a clip: select one still");
  });

  it.skipIf(SCENE_CLIPS)("offers no clip while scene clips are off", async () => {
    api.getScene.mockResolvedValue({ ...SCENE, takes: TAKES });
    const wrapper = await mountAt("/studio?open=scene:1");
    await select(900);
    expect(wrapper.find('[data-testid="scene-clip-workflow"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="scene-clip"]').exists()).toBe(false);
    const bar = wrapper.findComponent({ name: "StudioSelectionBar" });
    expect(bar.props("verbs").map((v) => v.key)).toEqual(["finish", "drop", "delete"]);
    expect(api.preflightWorkflowRun.mock.calls.some(([body]) => body.workflow_id === "manual:i2v")).toBe(false);
  });

  it("finishes the selected stills with the filter's own settings, each filed beside its take", async () => {
    api.getScene.mockResolvedValue({ ...SCENE, takes: TAKES });
    api.listPicturePlugins.mockResolvedValue({
      plugins: [
        {
          name: "saturation_match",
          display_name: "Saturation Match",
          parameters: [
            { name: "strength", label: "Strength", type: "integer", default: 80, enum: [25, 50, 80, 100], unit: "%" },
          ],
        },
      ],
    });
    // 901 had nobody louder than the room: it comes back as itself.
    api.runPicturePlugin.mockResolvedValue({ output_picture_ids: [950, 901] });
    const filed = [{ picture_id: 950, kind: "still", from_picture_id: 900, format: "png" }, ...TAKES];
    api.fileFinishedTakes.mockResolvedValue({ takes: filed });
    const wrapper = await mountAt("/studio?open=scene:1");
    const store = useStudioStore();

    await select(900, 902);
    const bar = wrapper.findComponent({ name: "StudioSelectionBar" });
    expect(bar.props("verbs").find((v) => v.key === "finish").reason).toBe("Finish: select stills only");

    await select(900, 901);
    await wrapper.find('[data-testid="scene-takes-bar"] [data-verb="finish"]').trigger("click");
    await flushPromises();
    const range = wrapper.find('[data-testid="studio-finish-parameters"] input[type="range"]');
    expect(range.attributes("aria-valuetext")).toBe("80%");
    await range.setValue("3");
    await wrapper.find('[data-testid="studio-finish-run"]').trigger("click");
    await flushPromises();

    expect(api.runPicturePlugin).toHaveBeenCalledWith("saturation_match", {
      picture_ids: [900, 901],
      parameters: { strength: 100 },
      stack: true,
    });
    expect(api.fileFinishedTakes).toHaveBeenCalledWith(1, [{ picture_id: 950, from_picture_id: 900 }]);
    expect(store.sceneTakes.takes).toEqual(filed);
    expect(store.selectedTakes).toEqual([950]);
  });

  it("says a finishing step failed on a take, rather than that the take was fine", async () => {
    api.getScene.mockResolvedValue({ ...SCENE, takes: TAKES });
    api.listPicturePlugins.mockResolvedValue({
      plugins: [{ name: "saturation_match", display_name: "Saturation Match", parameters: [] }],
    });
    // Both come back as themselves; 900 because the filter failed on it.
    api.runPicturePlugin.mockResolvedValue({
      output_picture_ids: [900, 901],
      errors: [{ index: 0, message: "Failed to match saturation", details: { error: "no model" } }],
    });
    const wrapper = await mountAt("/studio?open=scene:1");
    const notices = useNoticeStore();
    const error = vi.spyOn(notices, "error");
    const info = vi.spyOn(notices, "info");

    await select(900, 901);
    await wrapper.find('[data-testid="scene-takes-bar"] [data-verb="finish"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="studio-finish-run"]').trigger("click");
    await flushPromises();

    expect(error.mock.calls.at(-1)[0]).toBe("Couldn't finish one take. no model");
    expect(info).not.toHaveBeenCalled();
    expect(api.fileFinishedTakes).not.toHaveBeenCalled();
  });

  it("files a take whose step left something out, and says what was left out", async () => {
    api.getScene.mockResolvedValue({ ...SCENE, takes: TAKES });
    api.listPicturePlugins.mockResolvedValue({
      plugins: [{ name: "saturation_match", display_name: "Saturation Match", parameters: [] }],
    });
    const sentence = "No ffmpeg on this install, so the filtered video has no sound.";
    api.runPicturePlugin.mockResolvedValue({
      output_picture_ids: [950, 901],
      errors: [],
      notices: [{ plugin: "saturation_match", message: sentence, index: 0 }],
    });
    api.fileFinishedTakes.mockResolvedValue({ ...SCENE, takes: TAKES });
    const wrapper = await mountAt("/studio?open=scene:1");
    const notices = useNoticeStore();
    const error = vi.spyOn(notices, "error");
    const info = vi.spyOn(notices, "info");

    await select(900, 901);
    await wrapper.find('[data-testid="scene-takes-bar"] [data-verb="finish"]').trigger("click");
    await flushPromises();
    await wrapper.find('[data-testid="studio-finish-run"]').trigger("click");
    await flushPromises();

    expect(error).not.toHaveBeenCalled();
    expect(info.mock.calls.filter(([text]) => text === sentence)).toHaveLength(1);
    expect(api.fileFinishedTakes).toHaveBeenCalledWith(1, [{ picture_id: 950, from_picture_id: 900 }]);
  });

  it("takes the selected takes out of the scene, and deletes from the menu the sidebar asks for", async () => {
    api.confirm.mockResolvedValue(true);
    api.getScene.mockResolvedValue({ ...SCENE, takes: TAKES });
    api.removeTake.mockResolvedValue({ takes: [TAKES[2]] });
    api.deletePictures.mockResolvedValue({});
    const wrapper = await mountAt("/studio?open=scene:1");
    const store = useStudioStore();
    await select(900, 901);
    await wrapper.find('[data-testid="scene-takes-bar"] [data-verb="drop"]').trigger("click");
    await flushPromises();
    expect(api.removeTake.mock.calls).toEqual([[1, 900], [1, 901]]);
    expect(api.deletePictures).not.toHaveBeenCalled();

    store.takeMenuRequest = { sceneId: 1, pictureId: 902, clientX: 10, clientY: 10, currentTarget: null };
    await flushPromises();
    expect(store.selectedTakes).toEqual([902]);
    document.body.querySelector('[data-testid="scene-takes-menu"] [data-verb="delete"]').click();
    await flushPromises();
    expect(api.deletePictures).toHaveBeenCalledWith([902]);
    expect(document.body.querySelector('[data-testid="scene-takes-menu"]')).toBeNull();
  });

  it("asks before deleting takes, and keeps them when the ask is declined", async () => {
    api.confirm.mockResolvedValue(false);
    api.getScene.mockResolvedValue({ ...SCENE, takes: TAKES });
    api.deletePictures.mockResolvedValue({});
    await mountAt("/studio?open=scene:1");
    await select(901);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Delete" }));
    await flushPromises();
    expect(api.confirm).toHaveBeenCalledTimes(1);
    expect(api.deletePictures).not.toHaveBeenCalled();
    expect(useStudioStore().selectedTakes).toEqual([901]);
  });

  it("takes an Esc that clears the takes before a window listener registered earlier", async () => {
    const earlier = vi.fn();
    window.addEventListener("keydown", earlier);
    try {
      await mountAt("/studio?open=scene:1");
      await select(900);
      document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await flushPromises();
      expect(useStudioStore().selectedTakes).toEqual([]);
      expect(earlier).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener("keydown", earlier);
    }
  });

  it("deletes the selected takes with Backspace, as the photo grid does", async () => {
    api.confirm.mockResolvedValue(true);
    api.getScene.mockResolvedValue({ ...SCENE, takes: TAKES });
    api.deletePictures.mockResolvedValue({});
    await mountAt("/studio?open=scene:1");
    await select(900);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Backspace" }));
    await flushPromises();
    expect(api.deletePictures).toHaveBeenCalledWith([900]);
  });

  it("sends a repeated Delete for the selected takes once", async () => {
    api.confirm.mockResolvedValue(true);
    api.getScene.mockResolvedValue({ ...SCENE, takes: TAKES });
    let finish;
    api.deletePictures.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    await mountAt("/studio?open=scene:1");
    await select(901);
    // A held key repeats its keydown while the first delete is in flight.
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Delete" }));
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Delete" }));
    finish({});
    await flushPromises();
    expect(api.deletePictures).toHaveBeenCalledTimes(1);
    expect(api.deletePictures).toHaveBeenCalledWith([901]);
  });

  it("deletes the selected takes with Delete, and Esc clears them before the scene closes", async () => {
    api.confirm.mockResolvedValue(true);
    api.getScene.mockResolvedValue({ ...SCENE, takes: TAKES });
    api.deletePictures.mockResolvedValue({});
    await mountAt("/studio?open=scene:1");
    await select(901);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Delete" }));
    await flushPromises();
    expect(api.deletePictures).toHaveBeenCalledWith([901]);

    await select(900);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    expect(useStudioStore().selectedTakes).toEqual([]);
    expect(router.currentRoute.value.query.open).toBe("scene:1");
  });

  it.runIf(SCENE_CLIPS)("makes a clip from a still take with the video workflow", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    useStudioStore().selectedTakes = [900];
    await flushPromises();
    await wrapper.find('[data-testid="scene-takes-bar"] [data-verb="clip"]').trigger("click");
    await flushPromises();
    expect(api.writeShot).toHaveBeenLastCalledWith(1, {
      kind: "clip",
      from_picture_id: 900,
      max_references: 2,
      picture_tag: "picture {n}",
    });
    const body = api.runWorkflowCard.mock.calls[0][0];
    expect(body.workflow_id).toBe("manual:i2v");
    expect(body.count).toBe(1);
    expect(api.followSceneRuns.mock.calls[0][1][0]).toEqual({
      key: "run-a",
      kind: "clip",
      from_picture_id: 900,
    });
  });

  it.runIf(SCENE_CLIPS)("offers Lightning, on, for a clip workflow with a speed LoRA switch, and sends it", async () => {
    const answer = (lightning) => ({
      groups: [
        {
          prompt: { lightning, lightning_on: false },
          picture_inputs: [{ slot_label: "Picture 1", input_name: "image", mode: "fill" }],
        },
      ],
    });
    api.preflightWorkflowRun.mockResolvedValue(answer(false));
    let wrapper = await mountAt("/studio?open=scene:1");
    expect(wrapper.find('[data-testid="scene-lightning"]').exists()).toBe(false);
    await wrapper.find('[data-testid="scene-clip"]').trigger("click");
    await flushPromises();
    expect(api.runWorkflowCard.mock.calls[0][0]).not.toHaveProperty("lightning");
    wrapper.unmount();

    api.runWorkflowCard.mockClear();
    api.preflightWorkflowRun.mockResolvedValue(answer(true));
    wrapper = await mountAt("/studio?open=scene:1");
    const box = wrapper.find('[data-testid="scene-lightning"]');
    // On although the workflow saved it off.
    expect(box.element.checked).toBe(true);
    await wrapper.find('[data-testid="scene-clip"]').trigger("click");
    await flushPromises();
    expect(api.runWorkflowCard.mock.calls[0][0].lightning).toBe(true);
    await box.setValue(false);
    await wrapper.find('[data-testid="scene-clip"]').trigger("click");
    await flushPromises();
    expect(api.runWorkflowCard.mock.calls[1][0].lightning).toBe(false);
  });

  it.runIf(SCENE_CLIPS)("keeps a video workflow listed, not checked, when its pre-flight fails", async () => {
    api.preflightWorkflowRun.mockRejectedValue(new Error("server down"));
    const wrapper = await mountAt("/studio?open=scene:1");
    await flushPromises();
    const options = wrapper
      .findAllComponents({ name: "AppSelect" })
      .map((select) => select.props("options"))
      .find((opts) => opts.some((o) => o.value === "manual:i2v"));
    expect(options.find((o) => o.value === "manual:i2v").label).toBe(
      "MiniMax H3: Image to Video · not checked",
    );
  });

  it("takes an Esc that clears a selection before a window listener registered earlier", async () => {
    const earlier = vi.fn();
    window.addEventListener("keydown", earlier);
    try {
      const wrapper = await mountAt("/studio?section=locations&open=location:30");
      await wrapper.find('[data-testid="studio-pic-31"]').trigger("click");
      expect(wrapper.findAll(".studio-angle__pick[aria-pressed=true]")).toHaveLength(1);
      document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await flushPromises();
      expect(wrapper.findAll(".studio-angle__pick[aria-pressed=true]")).toHaveLength(0);
      expect(earlier).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener("keydown", earlier);
    }
  });

  it("does not bring the take menu back when Esc closes it while it is opening", async () => {
    await mountAt("/studio?open=scene:1");
    const store = useStudioStore();
    store.takeMenuRequest = { sceneId: 1, pictureId: 901, clientX: 10, clientY: 10, currentTarget: null };
    // The request's watcher has drawn the menu; its reposition is still waiting.
    await Promise.resolve();
    expect(document.body.querySelector('[data-testid="scene-takes-menu"]')).not.toBeNull();
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    expect(document.body.querySelector('[data-testid="scene-takes-menu"]')).toBeNull();
  });

  it("drops another scene's takes request, and opens no menu for it", async () => {
    await mountAt("/studio?open=scene:1");
    const store = useStudioStore();
    store.takeMenuRequest = { sceneId: 2, pictureId: 901, clientX: 10, clientY: 10, currentTarget: null };
    await flushPromises();
    expect(store.takeMenuRequest).toBeNull();
    expect(document.body.querySelector('[data-testid="scene-takes-menu"]')).toBeNull();
  });

  it("returns focus to the take when an outside press closes its menu", async () => {
    api.getScene.mockResolvedValue({ ...SCENE, takes: TAKES });
    await mountAt("/studio?open=scene:1");
    const trigger = document.createElement("button");
    document.body.append(trigger);
    useStudioStore().takeMenuRequest = { sceneId: 1, pictureId: 901, clientX: 10, clientY: 10, currentTarget: trigger };
    await flushPromises();
    expect(document.body.querySelector('[data-testid="scene-takes-menu"]')).not.toBeNull();
    document.body.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    await flushPromises();
    expect(document.body.querySelector('[data-testid="scene-takes-menu"]')).toBeNull();
    expect(document.activeElement).toBe(trigger);
    trigger.remove();
  });

  it.runIf(SCENE_CLIPS)("offers no video workflow that takes no picture, and says why a clip cannot be made", async () => {
    api.preflightWorkflowRun.mockResolvedValue({ groups: [{ picture_inputs: [] }] });
    const wrapper = await mountAt("/studio?open=scene:1");
    useStudioStore().selectedTakes = [900];
    await flushPromises();
    const button = wrapper.find('[data-testid="scene-takes-bar"] [data-verb="clip"]');
    expect(button.attributes("disabled")).toBeDefined();
    expect(wrapper.findComponent({ name: "StudioSelectionBar" }).props("verbs")[0].reason).toBe(
      "No video workflow here starts from a picture",
    );
    await button.trigger("click");
    await flushPromises();
    expect(api.runWorkflowCard).not.toHaveBeenCalled();
  });

  it("offers only the workflows that can shoot a scene", async () => {
    api.listWorkflowCards.mockResolvedValue({
      cards: [
        { id: "manual:edit", name: "Image Edit", type: "img2img", reference_inputs: 2 },
        { id: "manual:restyle", name: "Restyle", type: "img2img", reference_inputs: 0 },
        { id: "manual:inpaint", name: "Inpaint", type: "inpaint", reference_inputs: 0 },
        { id: "manual:sheet", name: "Edit (sheet)", type: "img2img", reference_inputs: 1 },
        { id: "manual:hidden", name: "Old edit", type: "img2img", reference_inputs: 1, hidden: true },
        { id: "manual:i2v", name: "MiniMax H3: Image to Video", type: "video", reference_inputs: 0 },
        { id: "manual:shots", name: "MiniMax H3 Location Shots (PixlStash)", type: "video", reference_inputs: 0 },
      ],
    });
    const wrapper = await mountAt("/studio?open=scene:1");
    await flushPromises();
    const selects = wrapper.findAllComponents({ name: "AppSelect" });
    const offered = (pick) =>
      selects.map((s) => s.props("options").map((o) => o.value)).find(pick) ?? [];
    expect(offered((v) => v.includes("manual:edit"))).toEqual(["manual:edit"]);
    expect(offered((v) => v.includes("manual:i2v"))).toEqual(SCENE_CLIPS ? ["manual:i2v"] : []);
  });
});

describe("the sheet tiles", () => {
  const panels = (wrapper, testid) =>
    wrapper
      .find(`[data-testid="${testid}"]`)
      .findAll(".studio-tile-panel")
      .map((p) => {
        const img = p.find("img");
        return [p.attributes("style"), img.exists() ? img.attributes("src") : null];
      });

  const withCast = (cast) =>
    api.getStudioOverview.mockResolvedValue({ ...OVERVIEW, cast });

  it("draws a person as their sheet: four headshots two by two, two body shots", async () => {
    withCast([
      { ...OVERVIEW.cast[0], headshot_ids: [50, 51, 52, 53], body_ids: [54, 55], picture_count: 9 },
    ]);
    const wrapper = await mountAt("/studio?section=cast");
    expect(panels(wrapper, "studio-card-cast-5")).toEqual([
      ["grid-area: 1 / 1;", "/thumb/50.webp"],
      ["grid-area: 1 / 2;", "/thumb/51.webp"],
      ["grid-area: 2 / 1;", "/thumb/52.webp"],
      ["grid-area: 2 / 2;", "/thumb/53.webp"],
      ["grid-area: 1 / 3 / 3 / 4;", "/thumb/54.webp"],
      ["grid-area: 1 / 4 / 3 / 5;", "/thumb/55.webp"],
    ]);
    expect(wrapper.find('[data-testid="studio-draw-sheet-5"]').exists()).toBe(false);
    // A single-kind grid drops the kind badge: the toolbar names the kind.
    expect(wrapper.find(".studio-badge").exists()).toBe(false);
  });

  it("shows a person short of pictures without holes, and offers a sheet", async () => {
    withCast([
      { ...OVERVIEW.cast[0], headshot_ids: [50, 51], body_ids: [], picture_count: 2 },
      { ...OVERVIEW.cast[1], headshot_ids: [60], body_ids: [], picture_count: 1 },
    ]);
    const wrapper = await mountAt("/studio?section=cast");
    // Two pictures: the first fills the headshot half, the other the body half.
    expect(panels(wrapper, "studio-card-cast-5")).toEqual([
      ["grid-area: 1 / 1 / 3 / 3;", "/thumb/50.webp"],
      ["grid-area: 1 / 3 / 3 / 5;", "/thumb/51.webp"],
    ]);
    // One picture: it fills the headshot half and the rest offers a sheet.
    expect(panels(wrapper, "studio-card-cast-6")).toEqual([
      ["grid-area: 1 / 1 / 3 / 3;", "/thumb/60.webp"],
      ["grid-area: 1 / 3 / 3 / 5;", null],
    ]);
    expect(wrapper.text()).toContain("One picture. A sheet fills the other five.");
    await wrapper.find('[data-testid="studio-draw-sheet-6"]').trigger("click");
    const [[payload]] = wrapper.emitted("item-sheets");
    expect(payload.kind).toBe("character");
    expect(payload.character).toMatchObject({ id: 6, name: "Juno", image_count: 1 });
    expect(router.currentRoute.value.query.open).toBeUndefined();
  });

  it("says a person with no pictures has none", async () => {
    withCast([{ ...OVERVIEW.cast[1], thumbnail_picture_id: null, headshot_ids: [], body_ids: [], picture_count: 0 }]);
    const wrapper = await mountAt("/studio?section=cast");
    expect(wrapper.text()).toContain("No pictures yet");
    expect(wrapper.find('[data-testid="studio-draw-sheet-6"]').exists()).toBe(true);
  });

  it("ends All people with a blank person that starts the new-person wizard", async () => {
    const wrapper = await mountAt("/studio?section=cast&project=7");
    const cells = wrapper.findAll('.studio-grid [role="listitem"]');
    expect(cells.at(-1).find('[data-testid="studio-generate-person"]').exists()).toBe(true);
    await wrapper.find('[data-testid="studio-generate-person"]').trigger("click");
    const [[payload]] = wrapper.emitted("item-sheets");
    expect(payload).toMatchObject({ kind: "character", newPerson: true, projectId: 7 });
  });

  it("offers the blank person with nobody in All people yet", async () => {
    withCast([]);
    const wrapper = await mountAt("/studio?section=cast");
    expect(wrapper.find('[data-testid="studio-generate-person"]').exists()).toBe(true);
    expect(wrapper.find(".studio-empty").exists()).toBe(false);
  });

  it("offers a new character sheet on one person's card menu", async () => {
    const wrapper = await mountAt("/studio?section=cast");
    await wrapper.find('[data-key="cast:6"]').trigger("contextmenu");
    verb("character-sheet").click();
    const [[payload]] = wrapper.emitted("item-sheets");
    expect(payload).toMatchObject({ kind: "character", character: { id: 6, name: "Juno" } });
  });

  it("labels a location's four views and keeps a scene's take with its cast", async () => {
    const wrapper = await mountAt("/studio?section=locations");
    const labels = wrapper
      .find('[data-testid="studio-card-location-30"]')
      .findAll(".studio-tile-label")
      .map((l) => l.text());
    expect(labels).toEqual(["Front", "Reverse", "Left", "Right"]);

    const scenes = await mountAt("/studio");
    const take = scenes.find('[data-testid="studio-card-scene-1"]');
    expect(take.find(".studio-tile-media--scene").exists()).toBe(true);
    expect(take.findAll(".studio-tile-chips img")).toHaveLength(2);
  });

  it("shapes an item's and a scene's card as their pictures, never cropping them", async () => {
    const overview = structuredClone(OVERVIEW);
    overview.locations[0].aspect = 1.7778;
    overview.outfits[0].aspect = 0.8;
    overview.scenes[0].cover_aspect = 1.5;
    api.getStudioOverview.mockResolvedValue(overview);
    const shape = (w, key) =>
      w.find(`[data-testid="studio-card-${key}"] .studio-tile-media`).attributes("style") ?? "";
    const places = await mountAt("/studio?section=locations");
    expect(shape(places, "location-30")).toContain("--tile-aspect: 1.7778");
    places.unmount();
    const clothes = await mountAt("/studio?section=wardrobe");
    expect(shape(clothes, "outfit-20")).toContain("--tile-aspect: 0.8");
    clothes.unmount();
    const scenes = await mountAt("/studio?section=scenes");
    expect(shape(scenes, "scene-1")).toContain("--tile-aspect: 1.5");
    // Not measured: the card keeps the shape its kind's sheet has.
    expect(shape(scenes, "scene-2")).not.toContain("--tile-aspect");
  });

  it("shows an item short of its four angles as its first picture, whole", async () => {
    api.getStudioOverview.mockResolvedValue({
      ...OVERVIEW,
      props: [{ ...OVERVIEW.props[0], picture_ids: [41, 42] }],
    });
    const wrapper = await mountAt("/studio?section=props");
    expect(panels(wrapper, "studio-card-prop-40")).toEqual([
      ["grid-area: 1 / 1;", "/thumb/41.webp"],
    ]);
  });
});

describe("the shelf under a scene's stage", () => {
  // Ivo is in no project and no favourite: the shelf lists him all the same.
  const IVO = { id: 7, name: "Ivo", outfit_ids: [25], favourite: false, thumbnail_picture_id: 70, project_ids: [] };
  const withIvo = (ivo = IVO) => {
    const overview = structuredClone(OVERVIEW);
    overview.cast.push(ivo);
    overview.outfits.push({ id: 25, name: "Yellow coat", character_id: 7, picture_ids: [26], aspect: 0.5 });
    overview.props.push({ id: 45, name: "Teacup", picture_ids: [46], favourite: true, aspect: 1 });
    api.getStudioOverview.mockResolvedValue(overview);
  };
  const saved = () => api.patchScene.mock.calls.at(-1)[1];
  const sizeStage = (wrapper) => {
    const stage = wrapper.find('[data-testid="scene-stage"]').element;
    stage.getBoundingClientRect = () => ({ left: 0, top: 0, width: 500, height: 300, right: 500, bottom: 300 });
  };
  const dataTransfer = () => ({ setData: vi.fn(), effectAllowed: "" });
  const drag = async (wrapper, tile, onto, at) => {
    await wrapper.find(`[data-testid="${tile}"]`).trigger("dragstart", { dataTransfer: dataTransfer() });
    await wrapper.find(`[data-testid="${onto}"]`).trigger("dragover", at);
  };

  beforeEach(() => {
    api.patchScene.mockImplementation(async (_id, body) => ({ ...SCENE, ...body }));
  });

  it("lists the cast and props, marking who is in the scene and how often a prop is placed", async () => {
    withIvo();
    const wrapper = await mountAt("/studio?open=scene:1");
    const shelf = wrapper.find('[data-testid="scene-shelf"]');
    // Any project: everyone, favourite or not, until Find narrows it.
    expect(shelf.find('[data-testid="scene-shelf-cast-7"]').exists()).toBe(true);
    expect(shelf.find('[data-testid="scene-shelf-cast-5"]').attributes("aria-label")).toContain("in the scene");
    expect(shelf.find('[data-testid="scene-shelf-prop-40"]').attributes("aria-label")).toContain("placed 1×");
    expect(shelf.find('[data-testid="scene-shelf-prop-45"]').attributes("aria-label")).not.toContain("placed");
    await shelf.find('[data-testid="scene-shelf-find"] input').setValue("iv");
    expect(shelf.find('[data-testid="scene-shelf-cast-7"]').exists()).toBe(true);
    expect(shelf.find('[data-testid="scene-shelf-cast-5"]').exists()).toBe(false);
    // The chip row and its two lists are gone.
    expect(wrapper.find('[data-testid="scene-add-person"]').exists()).toBe(false);
  });

  it("puts each box's picture in it: an outfit's front angle, a prop's first", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    expect(wrapper.find('[data-testid="scene-pic-person-0"]').attributes("src")).toBe("/thumb/21.webp");
    // Juno wears their own clothes: their headshot stands in.
    expect(wrapper.find('[data-testid="scene-pic-person-1"]').attributes("src")).toBe("/thumb/60.webp");
    expect(wrapper.find('[data-testid="scene-pic-prop-0"]').attributes("src")).toBe("/thumb/41.webp");
    // Every picture before every outline, so overlaps show both.
    const stage = wrapper.find('[data-testid="scene-stage"]').element;
    const layers = [...stage.children].map((el) => el.className);
    expect(layers.lastIndexOf("scene-pic")).toBeLessThan(layers.findIndex((c) => c.includes("scene-mark")));
  });

  it("shows a person's face on their tile, their picture when no face is found", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    const img = wrapper.find('[data-testid="scene-shelf-cast-5"] img');
    expect(img.attributes("src")).toBe("/character/5.webp");
    await img.trigger("error");
    expect(wrapper.find('[data-testid="scene-shelf-cast-5"] img').attributes("src")).toBe("/thumb/50.webp");
    // A prop has no face: its picture as before.
    expect(wrapper.find('[data-testid="scene-shelf-prop-40"] img').attributes("src")).toBe("/thumb/41.webp");
  });

  it("adds a box where a thumbnail is dropped, bigger the lower it lands", async () => {
    withIvo();
    const wrapper = await mountAt("/studio?open=scene:1");
    sizeStage(wrapper);
    await drag(wrapper, "scene-shelf-cast-7", "scene-stage", { clientX: 400, clientY: 240 });
    expect(wrapper.find('[data-testid="scene-drop"]').text()).toBe("Ivo · on the right in the foreground");
    // High on the stage the box is too short for him to be drawn that small.
    await wrapper.find('[data-testid="scene-stage"]').trigger("dragover", { clientX: 400, clientY: 6 });
    expect(wrapper.find('[data-testid="scene-small-drop"]').text()).toContain("bigger than this box");
    // At the stage's top the chip goes under the box, not off the stage.
    expect(wrapper.find('[data-testid="scene-small-drop"]').classes()).not.toContain("scene-small--above");
    await wrapper.find('[data-testid="scene-stage"]').trigger("dragover", { clientX: 400, clientY: 240 });
    expect(wrapper.find('[data-testid="scene-small-drop"]').exists()).toBe(false);
    await wrapper.find('[data-testid="scene-stage"]').trigger("drop", { clientX: 400, clientY: 240 });
    await flushPromises();
    const ivo = saved().cast.at(-1);
    expect(ivo).toMatchObject({ character_id: 7, outfit_set_id: 25, brings: "refs" });
    // 0.35 + 0.5 × 0.8 of the stage high, the outfit's shape wide.
    const [x, y, w, h] = ivo.box;
    expect(h).toBeCloseTo(0.75);
    expect(w).toBeCloseTo((0.75 * 0.5 * 300) / 500);
    expect(x + w / 2).toBeCloseTo(0.8);
    expect(y + h).toBeLessThanOrEqual(1);
    expect(wrapper.find('[data-testid="scene-drop"]').exists()).toBe(false);
    // The box is selected: its inspector is open on him.
    expect(wrapper.find(".scene-inspector-title").text()).toBe("Ivo in Rain at the taxi rank");

    // A prop can be placed twice.
    await drag(wrapper, "scene-shelf-prop-40", "scene-stage", { clientX: 100, clientY: 60 });
    await wrapper.find('[data-testid="scene-stage"]').trigger("drop", { clientX: 100, clientY: 60 });
    await flushPromises();
    expect(saved().props.map((p) => p.set_id)).toEqual([40, 40]);
  });

  it("recasts a box a thumbnail is dropped on, keeping its place, pose and what it holds", async () => {
    withIvo();
    const wrapper = await mountAt("/studio?open=scene:1");
    sizeStage(wrapper);
    await drag(wrapper, "scene-shelf-cast-7", "scene-mark-person-1", { clientX: 300, clientY: 150 });
    const juno = wrapper.find('[data-testid="scene-mark-person-1"]');
    expect(juno.classes()).toContain("scene-mark--target");
    expect(juno.find(".scene-mark__tag").text()).toContain("Juno → Ivo");
    expect(wrapper.find('[data-testid="scene-drop"]').exists()).toBe(false);
    await juno.trigger("drop", { clientX: 300, clientY: 150 });
    await flushPromises();
    const body = saved();
    expect(body.cast.map((m) => m.character_id)).toEqual([5, 7]);
    expect(body.cast[1]).toMatchObject({ box: SCENE.cast[1].box, brings: "text", outfit_set_id: 25 });
    // Juno's umbrella goes to whoever takes their place.
    expect(body.props[0].held_by).toBe(7);
  });

  it("swaps places when someone already in the scene is picked from a box's label", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper.find('[data-testid="scene-label-person-0"]').trigger("click");
    const menu = () => document.body.querySelector('[data-testid="scene-picker"]');
    const rows = [...menu().querySelectorAll("[data-pick]")].map((r) =>
      [r.querySelector(".ctx-label-text").textContent, r.querySelector(".ctx-meta")?.textContent]
        .filter(Boolean)
        .join(" · "),
    );
    expect(rows).toEqual(["Mira", "Juno · swap places", "New cast member…", "Remove from the scene"]);
    expect(menu().querySelector('[data-pick="cast-5"]').getAttribute("aria-checked")).toBe("true");
    menu().querySelector('[data-pick="swap-6"]').click();
    await flushPromises();
    expect(menu()).toBeNull();
    const cast = saved().cast;
    expect(cast.map((m) => m.character_id)).toEqual([5, 6]);
    expect(cast[0].box).toEqual(SCENE.cast[1].box);
    expect(cast[1].box).toEqual(SCENE.cast[0].box);
  });

  it("closes only the label's picker on an Esc from one of its rows", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper.find('[data-testid="scene-mark-person-0"]').trigger("pointerdown");
    await wrapper.find('[data-testid="scene-label-person-0"]').trigger("click");
    const row = document.body.querySelector('[data-testid="scene-picker"] [data-pick="cast-5"]');
    row.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await flushPromises();
    expect(document.body.querySelector('[data-testid="scene-picker"]')).toBeNull();
    expect(wrapper.find('[data-testid="scene-back"]').text()).toMatch(/Scene/);
    expect(wrapper.emitted("close")).toBeUndefined();

    // A press outside closes it too, and gives focus back to the label.
    const label = wrapper.find('[data-testid="scene-label-person-0"]');
    await label.trigger("click");
    document.body.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    await flushPromises();
    expect(document.body.querySelector('[data-testid="scene-picker"]')).toBeNull();
    expect(document.activeElement).toBe(label.element);
  });

  it("takes a box out from its label, its inspector, Delete or the shelf", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper.find('[data-testid="scene-label-prop-0"]').trigger("click");
    document.body.querySelector('[data-testid="scene-picker"] [data-pick="remove"]').click();
    await flushPromises();
    expect(saved().props).toEqual([]);

    await wrapper.find('[data-testid="scene-mark-person-1"]').trigger("pointerdown");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Delete" }));
    await flushPromises();
    expect(saved().cast.map((m) => m.character_id)).toEqual([5]);

    // Dragged off the stage and let go over the shelf.
    sizeStage(wrapper);
    const shelf = wrapper.find('[data-testid="scene-shelf"]').element;
    shelf.getBoundingClientRect = () => ({ left: 0, top: 320, width: 500, height: 200, right: 500, bottom: 520 });
    // jsdom's pointerdown starts at (0, 0).
    await wrapper.find('[data-testid="scene-mark-person-0"]').trigger("pointerdown");
    window.dispatchEvent(Object.assign(new Event("pointermove"), { clientX: 100, clientY: 400 }));
    await flushPromises();
    expect(wrapper.find(".shelf-tile--slot").exists()).toBe(true);
    window.dispatchEvent(Object.assign(new Event("pointerup"), { clientX: 100, clientY: 400 }));
    await flushPromises();
    expect(saved().cast).toEqual([]);
    expect(wrapper.find(".shelf-tile--slot").exists()).toBe(false);
  });

  it("shows only the box in its inspector, and goes back one level at a time", async () => {
    const wrapper = await mountAt("/studio?open=scene:1");
    const back = () => wrapper.find('[data-testid="scene-back"]');
    const label = () => back().text().replace(/^mdi-chevron-left|Esc$/g, "");
    const backTo = label();
    await wrapper.find('[data-testid="scene-mark-person-0"]').trigger("pointerdown");
    expect(label()).toBe("Scene");
    expect(wrapper.find('[data-testid="scene-shoot"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="scene-remove"]').exists()).toBe(true);
    expect(wrapper.text()).toContain("Likeness by");
    await wrapper.find('[data-testid="scene-inspector-close"]').trigger("click");
    expect(wrapper.find('[data-testid="scene-shoot"]').exists()).toBe(true);
    expect(label()).toBe(backTo);

    await wrapper.find('[data-testid="scene-mark-person-0"]').trigger("pointerdown");
    await back().trigger("click");
    expect(wrapper.find('[data-testid="scene-shoot"]').exists()).toBe(true);
    expect(router.currentRoute.value.query.open).toBe("scene:1");
    await wrapper.find('[data-testid="scene-mark-person-0"]').trigger("pointerdown");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    expect(router.currentRoute.value.query.open).toBe("scene:1");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    expect(router.currentRoute.value.query.open).toBeUndefined();
  });

  it("recasts the selected box with Shift+Enter on a thumbnail, and adds with Enter", async () => {
    withIvo();
    const wrapper = await mountAt("/studio?open=scene:1");
    await wrapper.find('[data-testid="scene-mark-person-0"]').trigger("pointerdown");
    await wrapper.find('[data-testid="scene-shelf-cast-7"]').trigger("keydown", { key: "Enter", shiftKey: true });
    await flushPromises();
    expect(saved().cast.map((m) => m.character_id)).toEqual([7, 6]);
    expect(saved().cast[0].box).toEqual(SCENE.cast[0].box);
    await wrapper.find('[data-testid="scene-shelf-prop-45"]').trigger("keydown", { key: "Enter" });
    await flushPromises();
    expect(saved().props.map((p) => p.set_id)).toEqual([40, 45]);
  });
});
