// The Studio sidebar's row menus: every row offers what its grid's toolbar or
// its lightbox can do, from a right-click or the Menu key.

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
  setStudioFavourite: vi.fn(),
  deleteScene: vi.fn(),
  stopUsingSetInStudio: vi.fn(),
  confirm: vi.fn(),
}));
vi.mock("../../composables/useConfirm", () => ({
  useConfirm: () => ({ confirm: api.confirm }),
}));
vi.mock("../../api/studio", () => ({
  getStudioOverview: api.getStudioOverview,
  setStudioFavourite: api.setStudioFavourite,
  deleteScene: api.deleteScene,
  stopUsingSetInStudio: api.stopUsingSetInStudio,
}));
vi.mock("../../api/projects", () => ({ listProjects: vi.fn(async () => []) }));
vi.mock("../../api/pictures", () => ({
  pictureThumbnailUrl: (id) => `/thumb/${id}.webp`,
}));

import { useProjectStore } from "../../stores/useProjectStore";
import { useStudioStore } from "../../stores/useStudioStore";
import { useWorkbenchStore } from "../../stores/useWorkbenchStore";
import { sessionContext } from "../../utils/apiClient";
import { useLocationDrawStore } from "../../stores/useLocationDrawStore";
import StudioSidebar from "./StudioSidebar.vue";

const OVERVIEW = {
  scenes: [
    { id: 1, name: "Rain at the taxi rank", location_set_id: 30, cast_ids: [5], outfit_ids: [], prop_ids: [], favourite: false },
  ],
  cast: [{ id: 5, name: "Mira", outfit_ids: [20], favourite: true, thumbnail_picture_id: null }],
  outfits: [{ id: 20, name: "Mustard raincoat", character_id: 5, picture_ids: [21], favourite: false }],
  locations: [{ id: 30, name: "Neon rain street", picture_ids: [], favourite: false }],
  props: [{ id: 40, name: "Red umbrella", picture_ids: [41], favourite: false }],
};

let router;
let mounted = null;

async function mountAt(path, { inProject = true, attach = false } = {}) {
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/studio", component: { template: "<div />" } },
      { path: "/pictures", name: "all-pictures", component: { template: "<div />" } },
    ],
  });
  await router.push(path);
  await router.isReady();
  if (inProject) {
    const projects = useProjectStore();
    projects.projectViewMode = "project";
    projects.selectedProjectId = 7;
  }
  const store = useStudioStore();
  store.overview = structuredClone(OVERVIEW);
  store.loaded = true;
  const wrapper = mount(StudioSidebar, {
    attachTo: attach ? document.body : undefined,
    global: {
      plugins: [router],
      stubs: {
        teleport: true,
        SidebarScopeSlot: true,
        LocationAnglesDialog: true,
        Tooltip: true,
      },
    },
  });
  await flushPromises();
  mounted = wrapper;
  return wrapper;
}

async function rightClick(wrapper, testid) {
  await wrapper.find(`[data-testid="${testid}"]`).trigger("contextmenu", {
    clientX: 20,
    clientY: 40,
  });
  await flushPromises();
}

const verbs = (wrapper) =>
  wrapper.findAll("[data-testid=studio-menu] .ctx-item").map((b) => b.attributes("data-verb"));

const verb = (wrapper, key) => wrapper.find(`[data-testid=studio-menu] [data-verb="${key}"]`);

beforeEach(() => {
  setActivePinia(createPinia());
  for (const fn of Object.values(api)) fn.mockReset();
  api.getStudioOverview.mockResolvedValue(OVERVIEW);
});

// Each sidebar listens on the document for Escape; a leftover one would take it.
afterEach(() => {
  mounted?.unmount();
  mounted = null;
});

describe("the Studio sidebar's row menus", () => {
  it("offers each kind's verbs on its item rows", async () => {
    const wrapper = await mountAt("/studio?project=7");
    await rightClick(wrapper, "studio-item-scene-1");
    expect(verbs(wrapper)).toEqual(["open", "rename", "favourite", "delete"]);
    await rightClick(wrapper, "studio-item-cast-5");
    expect(verbs(wrapper)).toEqual(["open", "rename", "favourite", "character-sheet", "new-outfit"]);
    await verb(wrapper, "character-sheet").trigger("click");
    expect(wrapper.emitted("item-sheets").at(-1)).toEqual([
      { kind: "character", character: { id: 5, name: "Mira", image_count: 0 } },
    ]);
    await rightClick(wrapper, "studio-item-cast-5");
    await rightClick(wrapper, "studio-item-location-30");
    expect(verbs(wrapper)).toEqual([
      "open",
      "rename",
      "favourite",
      "new-scene-here",
      "more-angles",
      "new-sheets",
      "stop-using",
    ]);
    // A location with no pictures has nothing to draw more angles from.
    expect(verb(wrapper, "more-angles").attributes("disabled")).toBeDefined();
    await rightClick(wrapper, "studio-item-prop-40");
    expect(verbs(wrapper)).toEqual(["open", "rename", "favourite", "new-sheets", "stop-using"]);
  });

  it("offers each section's toolbar on its row, with Any project too", async () => {
    const wrapper = await mountAt("/studio", { inProject: false });
    await rightClick(wrapper, "studio-row-scenes");
    expect(verbs(wrapper)).toEqual(["show", "new-scene"]);
    await rightClick(wrapper, "studio-row-favourites");
    expect(verbs(wrapper)).toEqual(["show"]);
    await rightClick(wrapper, "studio-row-cast");
    expect(verbs(wrapper)).toEqual(["show", "generate-person"]);
    // The new-person wizard, the person made in no project here.
    await verb(wrapper, "generate-person").trigger("click");
    expect(wrapper.emitted("item-sheets").shift()).toEqual([
      { kind: "character", newPerson: true, projectId: null },
    ]);
    await rightClick(wrapper, "studio-row-props");
    expect(verbs(wrapper)).toEqual(["show", "add-set", "draw-sheets"]);

    await verb(wrapper, "draw-sheets").trigger("click");
    expect(wrapper.emitted("item-sheets")).toEqual([[{ kind: "prop" }]]);
    expect(wrapper.find("[data-testid=studio-menu]").exists()).toBe(false);

    await rightClick(wrapper, "studio-row-locations");
    await verb(wrapper, "add-set").trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.query).toMatchObject({ section: "locations", add: "1" });
  });

  it("shows a location draw's progress under Locations and under the location's row", async () => {
    const draws = useLocationDrawStore();
    draws.report({ locationId: 30, name: "Neon rain street", status: "Filming the place…", fraction: 0.4, ready: false });
    const top = await mountAt("/studio", { inProject: false });
    expect(top.find("[data-testid=studio-row-draw-progress]").exists()).toBe(true);
    await top.find("[data-testid=studio-row-draw-progress]").trigger("click");
    expect(draws.dialogOpen).toBe(true);
    top.unmount();

    const wrapper = await mountAt("/studio");
    expect(wrapper.find("[data-testid=studio-item-draw-progress-30]").exists()).toBe(true);
  });

  it("offers Rename on an item's row, opening it with its name ready", async () => {
    const wrapper = await mountAt("/studio");
    await rightClick(wrapper, "studio-item-location-30");
    await verb(wrapper, "rename").trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.query).toMatchObject({ open: "location:30", rename: "1" });
  });

  it("opens More angles on the one draw of the whole app", async () => {
    const draws = useLocationDrawStore();
    const wrapper = await mountAt("/studio");
    useStudioStore().overview.locations[0].picture_ids = [31];
    await flushPromises();
    await rightClick(wrapper, "studio-item-location-30");
    await verb(wrapper, "more-angles").trigger("click");
    expect(draws.dialogOpen).toBe(true);
    expect(draws.dialogLocation?.id).toBe(30);
  });

  it("lists the Wardrobe as its own section, every outfit in it, a person's too", async () => {
    const top = await mountAt("/studio", { inProject: false });
    expect(top.find("[data-testid=studio-row-wardrobe]").text()).toContain("Wardrobe");
    await rightClick(top, "studio-row-wardrobe");
    expect(verbs(top)).toEqual(["show", "add-set", "draw-sheets"]);
    await verb(top, "draw-sheets").trigger("click");
    expect(top.emitted("item-sheets")).toEqual([[{ kind: "outfit" }]]);
    top.unmount();

    const wrapper = await mountAt("/studio");
    // Under the Wardrobe, and still under its wearer once they are open.
    expect(wrapper.find("[data-testid=studio-item-outfit-20]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=studio-all-wardrobe]").exists()).toBe(true);
  });

  it("asks for a new scene at the location it was opened on", async () => {
    const wrapper = await mountAt("/studio?project=7");
    await rightClick(wrapper, "studio-item-location-30");
    await verb(wrapper, "new-scene-here").trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.query).toMatchObject({
      section: "scenes",
      new: "location:30",
    });
  });

  it("stars and unstars the item it was opened on", async () => {
    const wrapper = await mountAt("/studio?project=7");
    await rightClick(wrapper, "studio-item-cast-5");
    expect(verb(wrapper, "favourite").text()).toContain("Remove from favourites");
    await verb(wrapper, "favourite").trigger("click");
    await flushPromises();
    expect(api.setStudioFavourite).toHaveBeenCalledWith("cast", 5, false);
    expect(api.getStudioOverview).toHaveBeenCalled();
  });

  it("deletes a scene only once confirmed, and closes it if it was open", async () => {
    const wrapper = await mountAt("/studio?project=7&section=scenes&open=scene:1");
    api.confirm.mockResolvedValueOnce(false);
    await rightClick(wrapper, "studio-item-scene-1");
    await verb(wrapper, "delete").trigger("click");
    await flushPromises();
    expect(api.deleteScene).not.toHaveBeenCalled();

    api.confirm.mockResolvedValueOnce(true);
    await rightClick(wrapper, "studio-item-scene-1");
    await verb(wrapper, "delete").trigger("click");
    await flushPromises();
    expect(api.deleteScene).toHaveBeenCalledWith(1);
    expect(router.currentRoute.value.query.open).toBeUndefined();
  });

  it("stops using a set in the Studio", async () => {
    const wrapper = await mountAt("/studio?project=7");
    await rightClick(wrapper, "studio-item-prop-40");
    await verb(wrapper, "stop-using").trigger("click");
    await flushPromises();
    expect(api.stopUsingSetInStudio).toHaveBeenCalledWith(40);
  });

  it("opens from the Menu key on a focused row, and Escape closes it", async () => {
    const wrapper = await mountAt("/studio?project=7");
    await wrapper.find('[data-testid="studio-item-prop-40"]').trigger("keydown", {
      key: "F10",
      shiftKey: true,
    });
    await flushPromises();
    expect(verbs(wrapper)).toEqual(["open", "rename", "favourite", "new-sheets", "stop-using"]);
    // A lightbox listens for Esc on the window; the menu's Esc must not reach it.
    const lightboxEsc = vi.fn();
    window.addEventListener("keydown", lightboxEsc);
    try {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await flushPromises();
      expect(wrapper.find("[data-testid=studio-menu]").exists()).toBe(false);
      expect(lightboxEsc).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener("keydown", lightboxEsc);
    }
  });

  it("closes when the Studio moves somewhere else", async () => {
    const wrapper = await mountAt("/studio?project=7");
    await rightClick(wrapper, "studio-item-prop-40");
    expect(verbs(wrapper)).not.toEqual([]);
    await router.push("/studio?project=7&section=props");
    await flushPromises();
    expect(wrapper.find("[data-testid=studio-menu]").exists()).toBe(false);
  });
});

describe("the open scene's takes in the Studio sidebar", () => {
  const TAKES = {
    sceneId: 1,
    runs: [{ key: "run-a", kind: "still" }],
    takes: [
      { picture_id: 900, kind: "still" },
      { picture_id: 901, kind: "clip" },
    ],
  };

  it("lists them under the open scene and a click selects only that one", async () => {
    useStudioStore().sceneTakes = TAKES;
    const wrapper = await mountAt("/studio?project=7&section=scenes&open=scene:1");
    const store = useStudioStore();
    const takes = wrapper.find("[data-testid=studio-takes]");
    expect(takes.findAll(".studio-take--drawing")).toHaveLength(1);
    expect(takes.find("[data-testid=scene-take-901]").text()).toContain("Clip");
    // Newest first, numbered so a screen reader can tell them apart.
    expect(takes.find("[data-testid=scene-take-900]").attributes("aria-label")).toBe("Take 2, a still");
    expect(takes.find("[data-testid=scene-take-901]").attributes("aria-label")).toBe("Take 1, a clip");
    await takes.find("[data-testid=scene-take-900]").trigger("click");
    expect(store.selectedTakes).toEqual([900]);
    expect(takes.find("[data-testid=scene-take-900]").attributes("aria-pressed")).toBe("true");
    // Clicked again it stays selected, as a picture in Media's grid does, so
    // a double click never selects and drops it on the way to the Lightbox.
    await takes.find("[data-testid=scene-take-900]").trigger("click");
    expect(store.selectedTakes).toEqual([900]);
    await takes.find("[data-testid=scene-take-901]").trigger("click");
    expect(store.selectedTakes).toEqual([901]);
  });

  it("ranges from the take clicked last, as the picture grid does", async () => {
    useStudioStore().sceneTakes = {
      ...TAKES,
      takes: [...TAKES.takes, { picture_id: 902, kind: "still" }],
    };
    const wrapper = await mountAt("/studio?project=7&section=scenes&open=scene:1");
    const store = useStudioStore();
    const take = (id) => wrapper.find(`[data-testid=scene-take-${id}]`);
    await take(900).trigger("click");
    await take(902).trigger("click", { ctrlKey: true });
    await take(901).trigger("click", { shiftKey: true });
    expect(store.selectedTakes).toEqual([901, 902]);
  });

  it("returns focus to the row when an outside press closes its menu", async () => {
    const wrapper = await mountAt("/studio?section=scenes", { inProject: false, attach: true });
    await rightClick(wrapper, "studio-row-scenes");
    expect(verbs(wrapper).length).toBeGreaterThan(0);
    document.body.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    await flushPromises();
    expect(wrapper.find("[data-testid=studio-menu]").exists()).toBe(false);
    expect(document.activeElement).toBe(wrapper.find('[data-testid="studio-row-scenes"]').element);
  });

  it("selects them as the picture grid does, and opens one in the Lightbox", async () => {
    useStudioStore().sceneTakes = {
      ...TAKES,
      takes: [...TAKES.takes, { picture_id: 902, kind: "still" }],
    };
    const wrapper = await mountAt("/studio?project=7&section=scenes&open=scene:1");
    const store = useStudioStore();
    const take = (id) => wrapper.find(`[data-testid=scene-take-${id}]`);
    await take(900).trigger("click");
    await take(902).trigger("click", { shiftKey: true });
    expect(store.selectedTakes).toEqual([900, 901, 902]);
    await take(901).trigger("click", { ctrlKey: true });
    expect(store.selectedTakes).toEqual([900, 902]);
    // A right-click inside the selection keeps it and asks the scene for the
    // menu; outside it, selects that one.
    await take(902).trigger("contextmenu", { clientX: 40, clientY: 50 });
    expect(store.selectedTakes).toEqual([900, 902]);
    expect(store.takeMenuRequest).toMatchObject({ sceneId: 1, pictureId: 902, clientX: 40, clientY: 50 });
    await take(901).trigger("contextmenu");
    expect(store.selectedTakes).toEqual([901]);
    // A double click is two clicks and a dblclick: the take stays selected.
    await take(900).trigger("click");
    await take(900).trigger("click");
    await take(900).trigger("dblclick");
    await flushPromises();
    expect(store.selectedTakes).toEqual([900]);
    expect(router.currentRoute.value.query.overlay).toBe("900");
  });

  it("lists them with Any project too, and only for the scene they were read for", async () => {
    useStudioStore().sceneTakes = { ...TAKES, sceneId: 2 };
    const wrapper = await mountAt("/studio?section=scenes&open=scene:1", { inProject: false });
    expect(wrapper.find("[data-testid=studio-takes]").exists()).toBe(false);
    useStudioStore().sceneTakes = TAKES;
    await flushPromises();
    expect(wrapper.text()).toContain("Rain at the taxi rank");
    expect(wrapper.findAll("[data-testid=studio-takes] .studio-take")).toHaveLength(3);
  });

  it("says when the scene has no takes yet", async () => {
    useStudioStore().sceneTakes = { sceneId: 1, runs: [], takes: [] };
    const wrapper = await mountAt("/studio?project=7&section=scenes&open=scene:1");
    expect(wrapper.find("[data-testid=studio-takes]").text()).toContain("No takes yet");
  });
});

describe("the Studio sidebar's Workbench row", () => {
  it("opens and closes the dock in place, never leaving the Studio", async () => {
    window.localStorage.clear();
    const wrapper = await mountAt("/studio?project=7&section=scenes");
    const row = wrapper.find("[data-testid=studio-row-workbench]");
    const mark = () => wrapper.find("[data-testid=studio-row-workbench-dock]");
    expect(row.attributes("aria-pressed")).toBe("false");
    expect(mark().classes()).not.toContain("studio-sidebar__dock-mark--on");

    await row.trigger("click");
    await flushPromises();
    expect(useWorkbenchStore().docked).toBe(true);
    expect(row.attributes("aria-pressed")).toBe("true");
    expect(mark().classes()).toContain("studio-sidebar__dock-mark--on");
    // A toggle, not a place: no olive wash, and the route is where it was.
    expect(row.classes()).not.toContain("active");
    expect(router.currentRoute.value.fullPath).toBe("/studio?project=7&section=scenes");

    await row.trigger("click");
    expect(useWorkbenchStore().docked).toBe(false);
  });

  it("is not there for a share link, which has no Workbench", async () => {
    sessionContext.value = { scope: "READ" };
    try {
      const wrapper = await mountAt("/studio?project=7&section=scenes");
      expect(wrapper.find("[data-testid=studio-row-workbench]").exists()).toBe(false);
    } finally {
      sessionContext.value = null;
    }
  });
});
