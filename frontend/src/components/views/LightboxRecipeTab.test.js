// The lightbox sidebar's Recipe tab appears only for a picture that HAS a
// recipe.
//
// It used to be permanent, on the reasoning that a disabled tab is a dead
// control and the panel could say "nothing here was made in ComfyUI" in a
// sentence instead. That is still true of a *disabled* tab; it is not an
// argument for a tab whose only content is its own denial, which is what every
// holiday photo in the library got.
//
// The two things that make hiding it safe rather than merely tidy, and which
// are what this file actually guards:
//
//   1. It does not flicker. The read takes a file read, and the tab is not
//      taken away for the length of it - so walking the filmstrip does not
//      remove and replace a tab under the reader's cursor.
//   2. It does not lose the reader's choice. Stepping over a photo in a run of
//      ComfyUI pictures must not silently move them to Info for the rest of
//      the walk.

import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";

// As the sibling lightbox suites: the tab band renders a Vuetify `VIcon` and
// this file mounts without the Vuetify plugin.
vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

import Lightbox from "./Lightbox.vue";
import { isReadOnly } from "../../utils/apiClient";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useSidebarStore } from "../../stores/useSidebarStore";

enableAutoUnmount(afterEach);

// Which picture ids the recipe read answers for. Everything else answers the
// honest "this picture was not generated", which is what the route returns as
// `no_prompt_chunk` and the lightbox maps to no recipe at all.
let picturesWithARecipe = new Set([7]);
// Resolved by hand, so a test can hold the read open and look at the tab band
// while the answer is still in flight.
let pendingRecipe = null;

// Set by a test that wants the "this is a ComfyUI picture PixlStash cannot
// hand back to ComfyUI" answer instead of the runnable one.
let recipeRefusal = null;

const recipeBody = (id) =>
  recipeRefusal ?? {
    available: true,
    reason: null,
    source: "comfyui",
    summary: `Editor Workflow · 4 nodes`,
    positive_prompt: `prompt for ${id}`,
    conversion_problems: [],
  };

// Set by the test that drives the read's failure path.
let recipeThrows = false;

// What a read of pictures by id (`/pictures?id=…&fields=grid`) answers.
let gridRows = [];

// What `GET /stacks/{id}` answers, by stack id: its members in stack order.
let stacksById = {};

// What `POST /stacks` answers; set by the tests that stack from the strip.
const postMock = vi.fn();

const getMock = vi.fn(async (url) => {
  if (typeof url === "string" && url.includes("/recipe")) {
    if (recipeThrows) {
      const error = new Error("gone");
      error.response = { status: 404 };
      throw error;
    }
    const id = Number(url.match(/pictures\/(\d+)\/recipe/)[1]);
    const answer = picturesWithARecipe.has(id)
      ? recipeBody(id)
      : { available: false, reason: "no_prompt_chunk" };
    if (pendingRecipe) {
      return new Promise((resolve) => {
        pendingRecipe.release = () => resolve({ data: answer });
      });
    }
    return { data: answer };
  }
  if (typeof url === "string" && url.startsWith("/pictures?id=")) {
    return { data: gridRows };
  }
  if (typeof url === "string" && /^\/stacks\/\d+$/.test(url)) {
    return { data: stacksById[url.slice("/stacks/".length)] };
  }
  if (typeof url === "string" && url.includes("/metadata")) {
    return { data: { id: 7, tags: [] } };
  }
  if (typeof url === "string" && url.includes("/workflow")) {
    const e = new Error("no workflow");
    e.response = { status: 404 };
    throw e;
  }
  return { data: [] };
});

// A real ref, so a session turning read-only under an open lightbox re-renders.
vi.mock("../../utils/apiClient", async () => ({
  API_BASE_URL: "/api/v1",
  onSessionReset: () => () => {},
  sessionContext: { value: null },
  apiClient: {
    get: (...a) => getMock(...a),
    post: (...a) => postMock(...a),
    delete: vi.fn(),
  },
  appendShareToken: (u) => u,
  isReadOnly: (await import("vue")).ref(false),
}));

const STUBS = {
  RailTags: true,
  LightboxFilmstrip: true,
  LightboxDescriptionPanel: true,
  // Real-but-thin, so the payload the lightbox hands the panel can be read off
  // its prop. A `true` stub swallows it, and the field the whole refusal path
  // exists to deliver could then be deleted with the suite still green.
  LightboxRecipePanel: {
    name: "LightboxRecipePanel",
    props: ["recipe", "pictureId", "canGenerateVariants", "comfyuiConfigured"],
    template: "<div class='recipe-stub'></div>",
  },
  AddToEntityControl: true,
  CharacterEditor: true,
  StarRatingOverlay: true,
  PluginParametersUI: true,
  ProgressOverlay: true,
  VTooltip: true,
  LightboxEditPanel: {
    name: "LightboxEditPanel",
    props: [
      "pictureId",
      "active",
      "comfyuiProgress",
      "comfyuiProgressPercent",
      "paint",
      "applyToIds",
      "comfyuiConfigured",
    ],
    methods: {
      submit: (...args) => editSubmit(...args),
      isDrafting: () => editDrafting(),
      nothingToRun() {
        return !this.comfyuiConfigured || !editHasWorkflow;
      },
    },
    template: "<div class='edit-stub'></div>",
  },
};

const flush = () => new Promise((r) => setTimeout(r, 0));

// The icon stub renders its name as text, so the label is what follows it.
const labelOf = (el) => el.text().replace(/^mdi-[\w-]+\s*/, "").trim();

/** The labels on the sidebar's tab band, in order. */
const tabLabels = (wrapper) =>
  wrapper.findAll(".inspector-tab").map(labelOf);

const activeTab = (wrapper) => labelOf(wrapper.find(".inspector-tab--active"));

// The Edit tab's Run, as the lightbox's Ctrl+Enter reaches it.
const editSubmit = vi.fn();
const editDrafting = vi.fn(() => false);
// Whether the Edit tab has a workflow that takes a single picture.
let editHasWorkflow = true;

async function openOn(
  id,
  allImages,
  { attach = false, comfyuiConfigured = false } = {},
) {
  const wrapper = mount(Lightbox, {
    // Focus only moves for real in an attached tree, so the test that is
    // about focus asks for one; the rest do not pay for it.
    ...(attach ? { attachTo: document.body } : {}),
    props: {
      open: false,
      initialImageId: id,
      allImages: allImages ?? [{ id, tags: [] }],
      backendUrl: "http://test",
      tagUpdate: { key: 0, pictureIds: [] },
      descriptionUpdate: { key: 0, pictureIds: [] },
      smartScoreUpdate: { key: 0, pictureIds: [] },
      comfyuiConfigured,
    },
    global: { stubs: STUBS },
  });
  await wrapper.setProps({ open: true });
  await flush();
  await flush();
  return wrapper;
}

beforeEach(() => {
  editSubmit.mockClear();
  editHasWorkflow = true;
  setActivePinia(createPinia());
  // The pane, open here unless a test says otherwise.
  useSidebarStore().lightboxRailOpen = true;
  picturesWithARecipe = new Set([7]);
  pendingRecipe = null;
  recipeRefusal = null;
  recipeThrows = false;
  gridRows = [];
  stacksById = {};
  getMock.mockClear();
  postMock.mockReset();
  isReadOnly.value = false;
});

const recipePanel = (wrapper) =>
  wrapper.findComponent({ name: "LightboxRecipePanel" });

describe("the lightbox Recipe tab follows the picture", () => {
  // A writable session always has the Edit tab (it holds the Quick changes);
  // read-only, the band is Info and Recipe alone, which is what this follows.
  beforeEach(() => {
    isReadOnly.value = true;
  });

  it("is offered for a picture that has a recipe", async () => {
    const wrapper = await openOn(7);
    expect(tabLabels(wrapper)).toEqual(["Info", "Recipe"]);
  });

  it("takes every tab away for a picture that has none, the rating heading Info", async () => {
    picturesWithARecipe = new Set();
    const wrapper = await openOn(7);
    // The regression this replaces: a tab whose whole content was "nothing
    // here was made in ComfyUI". And NOT a lone Info button either - a tab
    // band with one tab is a control with nothing to switch to.
    expect(tabLabels(wrapper)).toEqual([]);
    // The stars and the heart head Info now, not the band.
    expect(wrapper.find(".inspector-tabs").exists()).toBe(false);
    expect(
      wrapper.find(".lightbox-sidebar-group .rail-picture__strip").exists(),
    ).toBe(true);
  });

  it("goes away when the reader steps onto a picture without one", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [] },
      { id: 8, tags: [] },
    ]);
    expect(tabLabels(wrapper)).toEqual(["Info", "Recipe"]);
    await wrapper.findAll(".inspector-tab")[1].trigger("click");
    expect(activeTab(wrapper)).toBe("Recipe");

    await wrapper.setProps({ initialImageId: 8 });
    await flush();
    await flush();
    expect(tabLabels(wrapper)).toEqual([]);
    // And the reader is looking at the Info panel rather than at a pane whose
    // tab has gone.
    expect(wrapper.find(".lightbox-sidebar-group").isVisible()).toBe(true);
  });

  it("comes back, still selected, on the next picture that has one", async () => {
    picturesWithARecipe = new Set([7, 9]);
    const wrapper = await openOn(7, [
      { id: 7, tags: [] },
      { id: 8, tags: [] },
      { id: 9, tags: [] },
    ]);
    await wrapper.findAll(".inspector-tab")[1].trigger("click");

    await wrapper.setProps({ initialImageId: 8 });
    await flush();
    await flush();
    expect(tabLabels(wrapper)).toEqual([]);

    await wrapper.setProps({ initialImageId: 9 });
    await flush();
    await flush();
    // Not "Info": somebody reading recipes wants the next picture's recipe,
    // and having to re-pick the tab after every photo would make the walk
    // useless.
    expect(tabLabels(wrapper)).toEqual(["Info", "Recipe"]);
    expect(activeTab(wrapper)).toBe("Recipe");
  });

  it("keeps the tab for a recipe that could not be rebuilt", async () => {
    // The case the change exists for. `available: false` is not `no recipe`:
    // the picture was made in ComfyUI, its prompt and models are readable, and
    // only the offer to run it again is withheld.
    recipeRefusal = {
      available: false,
      reason: "editor_graph",
      source: "comfyui",
      summary: "Editor Workflow · 4 nodes · 3 links",
      positive_prompt: "a cat in a hat",
      conversion_problems: ["this ComfyUI has no node class 'SomePackNode'"],
    };
    const wrapper = await openOn(7);
    expect(tabLabels(wrapper)).toEqual(["Info", "Recipe"]);
  });

  it("hands the panel the reasons the rebuild failed", async () => {
    recipeRefusal = {
      available: false,
      reason: "editor_graph",
      source: "comfyui",
      summary: "Editor Workflow · 4 nodes · 3 links",
      conversion_problems: [
        "this ComfyUI has no node class 'SomePackNode'",
        "KSampler (node 3) carries 5 widget values, and its inputs account for 4",
      ],
    };
    const wrapper = await openOn(7);
    await wrapper.findAll(".inspector-tab")[1].trigger("click");
    const recipe = recipePanel(wrapper).props("recipe");
    expect(recipe.reason).toBe("editor_graph");
    // Read straight off the response's snake_case field: the panel prints
    // these under its refusal, and a dropped mapping would leave it saying
    // "could not rebuild it" with nothing to act on.
    expect(recipe.conversionProblems).toEqual(
      recipeRefusal.conversion_problems,
    );
  });

  it("gives an ordinary recipe an empty problem list, not undefined", async () => {
    const wrapper = await openOn(7);
    await wrapper.findAll(".inspector-tab")[1].trigger("click");
    expect(recipePanel(wrapper).props("recipe").conversionProblems).toEqual([]);
  });

  it("moves focus off a tab button before it unmounts", async () => {
    // Arrow keys are a window listener, so a reader can walk the filmstrip
    // with focus on a tab button. Losing it to `document.body` is silent:
    // the shortcuts keep working and only the focus ring goes.
    const wrapper = await openOn(
      7,
      [
        { id: 7, tags: [] },
        { id: 8, tags: [] },
      ],
      { attach: true },
    );
    const recipeTab = wrapper.findAll(".inspector-tab")[1];
    recipeTab.element.focus();
    expect(document.activeElement).toBe(recipeTab.element);

    await wrapper.setProps({ initialImageId: 8 });
    await flush();
    await flush();
    expect(tabLabels(wrapper)).toEqual([]);
    expect(document.activeElement).not.toBe(document.body);
    expect(document.activeElement).toBe(
      wrapper.find(".lightbox-canvas").element,
    );
  });

  it("takes the tab away when the recipe read fails outright", async () => {
    // The `catch` path. A 404 means the picture or its file is gone, so the
    // tab must not stay up over a recipe that will never arrive.
    const wrapper = await openOn(7, [
      { id: 7, tags: [] },
      { id: 8, tags: [] },
    ]);
    expect(tabLabels(wrapper)).toEqual(["Info", "Recipe"]);
    recipeThrows = true;
    await wrapper.setProps({ initialImageId: 8 });
    await flush();
    await flush();
    expect(tabLabels(wrapper)).toEqual([]);
  });

  it("does not blink out while the next picture's recipe is being read", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [] },
      { id: 8, tags: [] },
    ]);
    expect(tabLabels(wrapper)).toEqual(["Info", "Recipe"]);

    // Hold the next read open: this is the window in which the lightbox knows
    // nothing about picture 8's recipe.
    pendingRecipe = {};
    await wrapper.setProps({ initialImageId: 8 });
    await flush();
    expect(tabLabels(wrapper)).toEqual(["Info", "Recipe"]);

    pendingRecipe.release();
    pendingRecipe = null;
    await flush();
    await flush();
    expect(tabLabels(wrapper)).toEqual([]);
  });
});

// No Tasks tab (#2163): the task list is the title bar's pill, so the rail's
// tabs are Info | Recipe | Edit.
describe("the lightbox and the task list", () => {
  it("offers no Tasks tab", async () => {
    const wrapper = await openOn(7, undefined, { comfyuiConfigured: true });
    expect(tabLabels(wrapper)).toEqual(["Info", "Recipe", "Edit"]);
    expect(wrapper.findComponent({ name: "TasksPanel" }).exists()).toBe(false);
  });

  it("hands a deep link to the Tasks tab to the title bar's pill", async () => {
    const wrapper = await openOn(7);
    const sidebar = useSidebarStore();
    sidebar.showTasksTab();
    await flush();
    expect(sidebar.tasksPillRequest).toBe(1);
    wrapper.unmount();
  });

  // Space was the chrome toggle's even on a focused button, so no button in
  // the pane could be pressed with it.
  it("leaves Space to a keyboard-focused button in the pane", async () => {
    const wrapper = await openOn(7, undefined, { attach: true });
    const tab = wrapper.findAll(".inspector-tab")[1];
    tab.element.focus({ focusVisible: true });
    const press = new KeyboardEvent("keydown", { key: " ", bubbles: true, cancelable: true });
    tab.element.dispatchEvent(press);
    await flush();
    expect(press.defaultPrevented).toBe(false);
  });
});

// The pane stands where the right rail stands (#2163) but has its own open
// flag, default open, which the grid's stats rail neither sets nor follows.
describe("the lightbox rail", () => {
  it("is open on a fresh install, with the grid's rail shut", async () => {
    window.localStorage.removeItem("pixlstash:lightboxRailOpen");
    window.localStorage.removeItem("pixlstash:statsSidebarOpen");
    setActivePinia(createPinia());
    const sidebar = useSidebarStore();
    expect(sidebar.statsOpen).toBe(false);
    const wrapper = await openOn(7);
    expect(wrapper.find(".lightbox-sidebar").classes()).not.toContain(
      "inspector--collapsed",
    );
  });

  it("opens and shuts on its own flag, kept, leaving the grid's alone", async () => {
    const sidebar = useSidebarStore();
    sidebar.lightboxRailOpen = false;
    sidebar.statsOpen = true;
    const wrapper = await openOn(7);
    const pane = () => wrapper.find(".lightbox-sidebar");
    expect(pane().classes()).toContain("inspector--collapsed");

    await wrapper
      .find(".lightbox-topbar-sidebar-toggle .tb-stats-btn")
      .trigger("click");
    expect(sidebar.lightboxRailOpen).toBe(true);
    expect(pane().classes()).not.toContain("inspector--collapsed");
    expect(window.localStorage.getItem("pixlstash:lightboxRailOpen")).toBe(
      "true",
    );

    // S is the same toggle.
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "s" }));
    await flush();
    expect(sidebar.lightboxRailOpen).toBe(false);
    expect(window.localStorage.getItem("pixlstash:lightboxRailOpen")).toBe(
      "false",
    );
    expect(sidebar.statsOpen).toBe(true);
  });

  it("leaves Escape to a menu open beside it, such as the title bar's", async () => {
    const wrapper = await openOn(7);
    const menu = document.createElement("div");
    menu.className = "v-overlay v-overlay--active v-menu";
    document.body.appendChild(menu);
    try {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
      expect(wrapper.emitted("close")).toBeUndefined();
    } finally {
      menu.remove();
    }
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("still closes on Escape under a snackbar, which ignores the key", async () => {
    // The read-only guest banner is a snackbar that stays up.
    const wrapper = await openOn(7);
    const banner = document.createElement("div");
    banner.className = "v-overlay v-overlay--active v-snackbar";
    document.body.appendChild(banner);
    try {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
      expect(wrapper.emitted("close")).toHaveLength(1);
    } finally {
      banner.remove();
    }
  });

  it("opens for T, which needs the tag field, without keeping it open", async () => {
    window.localStorage.removeItem("pixlstash:lightboxRailOpen");
    window.localStorage.removeItem("pixlstash:statsSidebarOpen");
    setActivePinia(createPinia());
    const sidebar = useSidebarStore();
    sidebar.lightboxRailOpen = false;
    const focusTags = vi.fn();
    const wrapper = mount(Lightbox, {
      props: { open: true, initialImageId: 7, allImages: [{ id: 7, tags: [] }] },
      global: {
        stubs: {
          ...STUBS,
          RailPicture: {
            template: "<div></div>",
            methods: { focusTags },
          },
        },
      },
    });
    await flush();
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "t" }));
    await flush();
    expect(sidebar.lightboxRailOpen).toBe(true);
    expect(sidebar.statsOpen).toBe(false);
    expect(focusTags).toHaveBeenCalledTimes(1);
    expect(wrapper.find(".lightbox-sidebar").classes()).not.toContain(
      "inspector--collapsed",
    );
    expect(window.localStorage.getItem("pixlstash:lightboxRailOpen")).toBeNull();
  });
});

// The Edit tab (#1381) hangs off the machine and the session, never the
// picture's recipe: a holiday photo gets it too. Absent, not disabled, where it
// cannot be used - the Recipe tab's rule.
describe("the lightbox Edit tab", () => {
  const configured = { comfyuiConfigured: true };

  it("sits after Recipe when ComfyUI is configured", async () => {
    const wrapper = await openOn(7, undefined, configured);
    expect(tabLabels(wrapper)).toEqual(["Info", "Recipe", "Edit"]);
  });

  it("is offered on a picture with no recipe", async () => {
    picturesWithARecipe = new Set();
    const wrapper = await openOn(7, undefined, configured);
    expect(tabLabels(wrapper)).toEqual(["Info", "Edit"]);
  });

  it("holds only the Quick changes without ComfyUI", async () => {
    const wrapper = await openOn(7);
    expect(tabLabels(wrapper)).toEqual(["Info", "Recipe", "Edit"]);
    expect(editPanel(wrapper).props("comfyuiConfigured")).toBe(false);
  });

  it("is absent in a read-only session", async () => {
    isReadOnly.value = true;
    const wrapper = await openOn(7, undefined, configured);
    expect(tabLabels(wrapper)).not.toContain("Edit");
    expect(wrapper.find(".edit-stub").exists()).toBe(false);
  });

  it("is absent on a video, and the choice comes back after it", async () => {
    const wrapper = await openOn(
      7,
      [
        { id: 7, tags: [] },
        { id: 9, tags: [], format: "mp4" },
      ],
      configured,
    );
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    expect(activeTab(wrapper)).toBe("Edit");
    expect(
      wrapper.findComponent({ name: "LightboxEditPanel" }).props("active"),
    ).toBe(true);

    await wrapper.setProps({ initialImageId: 9 });
    await flush();
    await flush();
    expect(tabLabels(wrapper)).not.toContain("Edit");
    expect(wrapper.find(".lightbox-sidebar-group").isVisible()).toBe(true);
    // Hidden, not unmounted: the typed instruction and a run in flight live
    // in the panel.
    expect(wrapper.find(".edit-stub").exists()).toBe(true);

    await wrapper.setProps({ initialImageId: 7 });
    await flush();
    await flush();
    expect(activeTab(wrapper)).toBe("Edit");
  });

  const editPanel = (wrapper) =>
    wrapper.findComponent({ name: "LightboxEditPanel" });
  const lightboxBar = (wrapper) =>
    wrapper.find(".lightbox-progress--comfyui").exists();
  const running = { visible: true, status: "running", message: "ComfyUI" };

  it("drops the lightbox ComfyUI bar only while the Edit tab shows the run", async () => {
    const wrapper = await openOn(7, undefined, configured);
    await wrapper.setProps({ comfyuiProgress: running });
    // A run from the grid's menus: the Edit tab has nothing of its own.
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    expect(lightboxBar(wrapper)).toBe(true);
    editPanel(wrapper).vm.$emit("running", true);
    await flush();
    expect(lightboxBar(wrapper)).toBe(false);
    // On Info the tab's bar is out of sight, so the lightbox's comes back.
    await wrapper.findAll(".inspector-tab")[0].trigger("click");
    expect(lightboxBar(wrapper)).toBe(true);
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    editPanel(wrapper).vm.$emit("running", false);
    await flush();
    expect(lightboxBar(wrapper)).toBe(true);
  });

  it("runs the Edit tab on Ctrl+Enter wherever focus is, only on that tab", async () => {
    const wrapper = await openOn(7, undefined, configured);
    const ctrlEnter = () =>
      document.body.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          ctrlKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
    ctrlEnter();
    expect(editSubmit).not.toHaveBeenCalled();
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    expect(ctrlEnter()).toBe(false);
    expect(editSubmit).toHaveBeenCalledOnce();
    // Under an open menu (the workflow picker) the key is the menu's.
    const menu = document.createElement("div");
    menu.className = "v-overlay--active v-menu";
    document.body.append(menu);
    try {
      ctrlEnter();
      expect(editSubmit).toHaveBeenCalledOnce();
    } finally {
      menu.remove();
    }
  });

  it("shows an edit result the grid has not inserted yet", async () => {
    gridRows = [{ id: 8, stack_id: "s1", tags: [] }];
    const wrapper = await openOn(
      7,
      [
        { id: 7, stack_id: "s1", tags: [] },
        { id: 5, tags: [] },
      ],
      configured,
    );
    editPanel(wrapper).vm.$emit("show-picture", 8, 7);
    await flush();
    await flush();
    expect(editPanel(wrapper).props("pictureId")).toBe(8);
    expect(wrapper.emitted("show-picture")).toEqual([[8]]);
    expect(getMock).toHaveBeenCalledWith("/pictures?id=8&fields=grid");
  });

  it("stays put and says so when the result cannot be read", async () => {
    const wrapper = await openOn(7, undefined, configured);
    const error = vi.spyOn(useNoticeStore(), "error");
    editPanel(wrapper).vm.$emit("show-picture", 8, 7);
    await flush();
    await flush();
    expect(editPanel(wrapper).props("pictureId")).toBe(7);
    expect(wrapper.emitted("show-picture")).toBeUndefined();
    expect(error).toHaveBeenCalledOnce();
  });

  it("lays the original over a result it stepped to, for the compare slider", async () => {
    gridRows = [{ id: 8, stack_id: "s1", tags: [], format: "png" }];
    const wrapper = await openOn(
      7,
      [
        { id: 7, stack_id: "s1", tags: [], format: "png" },
        { id: 5, tags: [] },
      ],
      configured,
    );
    editPanel(wrapper).vm.$emit("show-picture", 8, 7);
    await flush();
    await flush();
    expect(wrapper.vm.compare).toMatchObject({ resultId: "8" });
    expect(wrapper.vm.compare.beforeSrc).toContain("/7");
  });

  it("opens a run's comparison on Info, unless the next instruction is being typed", async () => {
    gridRows = [{ id: 8, stack_id: "s1", tags: [], format: "png" }];
    const showResult = async () => {
      const wrapper = await openOn(
        7,
        [{ id: 7, stack_id: "s1", tags: [], format: "png" }],
        configured,
      );
      await wrapper.findAll(".inspector-tab")[2].trigger("click");
      expect(activeTab(wrapper)).toBe("Edit");
      wrapper.vm.showRunResult(8, 7, "s1");
      await flush();
      await flush();
      expect(wrapper.vm.compare).toMatchObject({ resultId: "8" });
      return activeTab(wrapper);
    };
    expect(await showResult()).toBe("Info");
    editDrafting.mockReturnValue(true);
    try {
      expect(await showResult()).toBe("Edit");
    } finally {
      editDrafting.mockReturnValue(false);
    }
  });

  it("drags the compare cut anywhere on the picture, whatever tool is in hand", async () => {
    gridRows = [{ id: 8, stack_id: "s1", tags: [], format: "png" }];
    const wrapper = await openOn(
      7,
      [{ id: 7, stack_id: "s1", tags: [], format: "png" }],
      configured,
    );
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    wrapper.vm.paint.setTool("rect");
    editPanel(wrapper).vm.$emit("show-picture", 8, 7);
    await flush();
    await flush();
    // A measured picture, as the lightbox has once the result has loaded.
    const img = wrapper.find(".lightbox-img");
    for (const [property, value] of [
      ["complete", true],
      ["naturalWidth", 800],
      ["naturalHeight", 600],
      ["clientWidth", 400],
      ["clientHeight", 300],
    ]) {
      Object.defineProperty(img.element, property, { configurable: true, value });
    }
    await img.trigger("load");
    await flush();
    // The rectangle tool's input layer would sit over the slider.
    expect(wrapper.find(".paint-input-layer").exists()).toBe(false);
    const range = wrapper.find(".paint-compare-range");
    range.element.getBoundingClientRect = () => ({ left: 100, width: 400 });
    range.element.setPointerCapture = () => {};
    range.element.hasPointerCapture = () => true;
    // jsdom has no PointerEvent; a MouseEvent of the same name carries clientX.
    const pointer = (type, clientX) =>
      range.element.dispatchEvent(
        new MouseEvent(type, { clientX, bubbles: true, cancelable: true }),
      );
    pointer("pointerdown", 200);
    expect(wrapper.vm.comparePosition).toBe(25);
    pointer("pointermove", 460);
    expect(wrapper.vm.comparePosition).toBe(90);
    // Out again without leaving the lightbox: Escape on the slider...
    await range.trigger("keydown", { key: "Escape" });
    expect(wrapper.find(".paint-compare").exists()).toBe(false);
    expect(wrapper.emitted("close")).toBeUndefined();
    // ...Escape anywhere else, or the Done button.
    const reopen = async () => {
      wrapper.vm.compare = { resultId: "8", beforeSrc: "http://test/pictures/7.png" };
      await flush();
    };
    await reopen();
    expect(wrapper.find(".paint-compare").exists()).toBe(true);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flush();
    expect(wrapper.find(".paint-compare").exists()).toBe(false);
    expect(wrapper.emitted("close")).toBeUndefined();
    await reopen();
    await wrapper.find(".compare-exit-main").trigger("click");
    expect(wrapper.find(".paint-compare").exists()).toBe(false);
  });

  it("sets no compare when the reader was not on the original", async () => {
    gridRows = [{ id: 8, tags: [] }];
    const wrapper = await openOn(5, [{ id: 5, tags: [] }], configured);
    editPanel(wrapper).vm.$emit("show-picture", 8, 7);
    await flush();
    await flush();
    expect(wrapper.vm.compare).toBeNull();
  });

  it("opens on the Edit tab for the grid's Edit…, offering every picture", async () => {
    const wrapper = await openOn(7, undefined, configured);
    expect(activeTab(wrapper)).toBe("Info");
    await wrapper.setProps({ editRequest: { pictureIds: [7, 5, 3] } });
    await flush();
    expect(activeTab(wrapper)).toBe("Edit");
    expect(editPanel(wrapper).props("applyToIds")).toEqual([7, 5, 3]);
    // One picture is no batch: nothing extra to offer.
    await wrapper.setProps({ editRequest: { pictureIds: [7] } });
    await flush();
    expect(editPanel(wrapper).props("applyToIds")).toEqual([]);
  });

  it("takes the Paint keys only while the Edit tab is open", async () => {
    const wrapper = await openOn(7, undefined, configured);
    const press = (key) =>
      window.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true }));
    press("b");
    expect(wrapper.vm.paint.tool.value).toBeNull();
    // There it shows the boxes (#3811); on the Edit tab it is only the Brush.
    expect(wrapper.vm.boxesHeld).toBe(true);
    window.dispatchEvent(new KeyboardEvent("keyup", { key: "b" }));
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    press("b");
    expect(wrapper.vm.paint.tool.value).toBe("brush");
    expect(wrapper.vm.boxesHeld).toBe(false);
    press("e");
    expect(wrapper.vm.paint.tool.value).toBe("eraser");
  });

  it.each([
    ["without ComfyUI", false],
    ["with no workflow for a picture", true],
  ])(
    "%s takes the mark tools' keys on Skin alone, and never Extend",
    async (_, comfyuiConfigured) => {
      editHasWorkflow = false;
      const wrapper = await openOn(7, undefined, { comfyuiConfigured });
      await wrapper.findAll(".inspector-tab")[2].trigger("click");
      const press = (key) =>
        window.dispatchEvent(
          new KeyboardEvent("keydown", { key, bubbles: true }),
        );
      press("b");
      expect(wrapper.vm.paint.tool.value).toBeNull();
      wrapper.vm.editWhat = "skin";
      await flush();
      press("b");
      expect(wrapper.vm.paint.tool.value).toBe("brush");
      press("x");
      expect(wrapper.vm.paint.tool.value).toBe("brush");
    },
  );

  it("wears the edit glyph, not the workflow one", async () => {
    const wrapper = await openOn(7, undefined, configured);
    const edit = wrapper.vm.sidebarTabs.find((tab) => tab.value === "edit");
    expect(edit.icon).toBe("mdi-image-edit-outline");
  });

  it("opens on E from another tab, the pane with it, even behind hidden chrome", async () => {
    useSidebarStore().lightboxRailOpen = false;
    const wrapper = await openOn(7, undefined, configured);
    wrapper.vm.chromeHidden = true;
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "e" }));
    await flush();
    expect(useSidebarStore().lightboxRailOpen).toBe(true);
    expect(activeTab(wrapper)).toBe("Edit");
    expect(wrapper.vm.chromeHidden).toBe(false);
    // The key that opened the tab is not also the Eraser.
    expect(wrapper.vm.paint.tool.value).toBeNull();
    // Ctrl+E is the browser's.
    await wrapper.findAll(".inspector-tab")[0].trigger("click");
    window.dispatchEvent(
      new KeyboardEvent("keydown", { key: "e", ctrlKey: true }),
    );
    await flush();
    expect(activeTab(wrapper)).toBe("Info");
    // And a bare E with the chrome showing.
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "E" }));
    await flush();
    expect(activeTab(wrapper)).toBe("Edit");
  });

  it("has a chip on the canvas that opens it and goes while it is up", async () => {
    useSidebarStore().lightboxRailOpen = false;
    const wrapper = await openOn(7, undefined, configured);
    const chip = () => wrapper.find(".lightbox-edit-chip");
    expect(chip().exists()).toBe(true);
    await chip().trigger("click");
    expect(useSidebarStore().lightboxRailOpen).toBe(true);
    expect(activeTab(wrapper)).toBe("Edit");
    expect(chip().exists()).toBe(false);
    await wrapper.findAll(".inspector-tab")[0].trigger("click");
    expect(chip().exists()).toBe(true);
  });

  // The shut pane is the witness: the tab getter falls back to Info by
  // itself, so the tab read alone would pass with the guard gone.
  it("has no chip, and E does nothing, in a read-only session", async () => {
    isReadOnly.value = true;
    useSidebarStore().lightboxRailOpen = false;
    const wrapper = await openOn(7, undefined, configured);
    expect(wrapper.find(".lightbox-edit-chip").exists()).toBe(false);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "e" }));
    await flush();
    expect(useSidebarStore().lightboxRailOpen).toBe(false);
  });

  it("keeps the chip and E in a small desktop window (900 px or less)", async () => {
    useSidebarStore().lightboxRailOpen = false;
    const wrapper = await openOn(7, undefined, configured);
    wrapper.vm.isMobile = true;
    await flush();
    expect(wrapper.find(".lightbox-edit-chip").exists()).toBe(true);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "e" }));
    await flush();
    expect(useSidebarStore().lightboxRailOpen).toBe(true);
  });

  it("has no chip, and E does nothing, in a window with no rail", async () => {
    useSidebarStore().lightboxRailOpen = false;
    const wrapper = await openOn(7, undefined, configured);
    wrapper.vm.isMobile = true;
    wrapper.vm.railDropped = true;
    await flush();
    expect(wrapper.find(".lightbox-edit-chip").exists()).toBe(false);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "e" }));
    await flush();
    expect(useSidebarStore().lightboxRailOpen).toBe(false);
    expect(wrapper.vm.paintActive).toBe(false);
  });

  it("leaves E to the Eraser on the Edit tab, chrome hidden or not", async () => {
    const wrapper = await openOn(7, undefined, configured);
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    wrapper.vm.chromeHidden = true;
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "e" }));
    await flush();
    // A tool key brings the chrome back first, then takes its tool (#3776).
    expect(wrapper.vm.chromeHidden).toBe(false);
    expect(wrapper.vm.paint.tool.value).toBe("eraser");
  });

  it("keeps the chrome on a canvas click while an Edit tool is in hand", async () => {
    // Attached: a click on a detached target never hides the chrome at all.
    const wrapper = await openOn(7, undefined, { ...configured, attach: true });
    const shellHidden = () =>
      wrapper.find(".lightbox-shell").classes().includes("chrome-hidden");
    // Past the 500 ms guard that follows opening the lightbox.
    const now = vi.spyOn(Date, "now").mockReturnValue(Date.now() + 1000);
    try {
      await wrapper.findAll(".inspector-tab")[2].trigger("click");
      wrapper.vm.paint.tool.value = "brush";
      await wrapper.find(".lightbox-canvas").trigger("click");
      expect(shellHidden()).toBe(false);
      // With no tool held the same click hides it, as on any tab (#3776).
      wrapper.vm.paint.tool.value = null;
      await wrapper.find(".lightbox-canvas").trigger("click");
      expect(shellHidden()).toBe(true);
    } finally {
      now.mockRestore();
    }
  });

  it("keeps the chrome on a canvas tap while an Edit tool is in hand", async () => {
    const wrapper = await openOn(7, undefined, configured);
    wrapper.vm.isMobile = true;
    const shellHidden = () =>
      wrapper.find(".lightbox-shell").classes().includes("chrome-hidden");
    const tap = async () => {
      const canvas = wrapper.find(".lightbox-canvas");
      await canvas.trigger("touchstart", {
        touches: [{ clientX: 10, clientY: 10 }],
      });
      await canvas.trigger("touchend");
    };
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    wrapper.vm.paint.tool.value = "brush";
    await tap();
    expect(shellHidden()).toBe(false);
    // With no tool held the same tap hides it, as on any tab (#3776).
    wrapper.vm.paint.tool.value = null;
    await tap();
    expect(shellHidden()).toBe(true);
  });

  it("lets go of the instruction box on Escape, then clears the selection", async () => {
    const wrapper = await openOn(7, undefined, configured);
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    wrapper.vm.paint.setTool("wand");
    wrapper.vm.paint.begin({ x: 0.5, y: 0.5 });
    wrapper.vm.paint.end();
    wrapper.vm.paint.setTool(null);
    // The Edit tab's "What goes there?" box, as the stubbed panel lacks it.
    const pane = document.createElement("div");
    pane.className = "edit-pane";
    const box = document.createElement("textarea");
    pane.appendChild(box);
    document.body.appendChild(pane);
    try {
      box.focus();
      // The Escape that drops an input method's composition is the input method's.
      box.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Escape",
          keyCode: 229,
          bubbles: true,
        }),
      );
      expect(document.activeElement).toBe(box);
      box.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
      );
      expect(document.activeElement).not.toBe(box);
      expect(wrapper.vm.paint.hasSelection.value).toBe(true);
      document.body.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
      );
      expect(wrapper.vm.paint.hasSelection.value).toBe(false);
      expect(wrapper.emitted("close")).toBeUndefined();
    } finally {
      pane.remove();
    }
  });

  it("puts the tool down, then clears the selection, then closes on Escape", async () => {
    const wrapper = await openOn(7, undefined, configured);
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    wrapper.vm.paint.setTool("wand");
    wrapper.vm.paint.begin({ x: 0.5, y: 0.5 });
    wrapper.vm.paint.end();
    // From a Refine slider just let go of, as from anywhere else.
    const slider = document.createElement("input");
    slider.type = "range";
    document.body.appendChild(slider);
    slider.focus();
    slider.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
    );
    slider.remove();
    expect(wrapper.vm.paint.tool.value).toBeNull();
    expect(wrapper.vm.paint.hasSelection.value).toBe(true);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    expect(wrapper.vm.paint.hasSelection.value).toBe(false);
    expect(wrapper.emitted("close")).toBeUndefined();
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("leaves the lightbox on the Escape after the one that put the tool down", async () => {
    const wrapper = await openOn(7, undefined, configured);
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    wrapper.vm.paint.setTool("brush");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    expect(wrapper.vm.paint.tool.value).toBeNull();
    expect(wrapper.emitted("close")).toBeUndefined();
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("favourites on H with the Edit tab open, and no tool takes the key", async () => {
    const wrapper = await openOn(7, undefined, configured);
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    const press = () =>
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "h" }));
    press();
    expect(wrapper.vm.paint.tool.value).toBeNull();
    expect(wrapper.emitted("apply-favourite")?.[0]?.[1]).toBe(true);
    wrapper.vm.paint.setTool("brush");
    press();
    expect(wrapper.vm.paint.tool.value).toBe("brush");
    expect(wrapper.emitted("apply-favourite")?.[1]?.[1]).toBe(false);
  });

  it("puts the crop tool down once the crop is sent", async () => {
    const wrapper = await openOn(7, undefined, configured);
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    wrapper.vm.paint.setTool("crop");
    wrapper.vm.paint.setCropBox([0, 0, 0.5, 0.5]);
    wrapper.vm.applyCrop([0, 0, 0.5, 0.5]);
    expect(wrapper.emitted("run-plugin")?.[0]?.[0].pluginName).toBe("crop");
    expect(wrapper.vm.paint.tool.value).toBeNull();
  });

  it("asks for a filter's result as a before / after, and not a crop's", async () => {
    const wrapper = await openOn(7, undefined, configured);
    wrapper.vm.lightboxSelectedPluginName = "blur";
    wrapper.vm.runLightboxPlugin();
    wrapper.vm.applyCrop([0, 0, 0.5, 0.5]);
    const [filter, crop] = wrapper.emitted("run-plugin").map(([run]) => run);
    expect(filter).toMatchObject({ pluginName: "blur", compare: true });
    expect(crop.compare).toBeUndefined();
  });

  it("hides the face boxes while the Paint tools are out", async () => {
    const wrapper = await openOn(
      7,
      [{ id: 7, tags: [], format: "png" }],
      configured,
    );
    const img = wrapper.find(".lightbox-img");
    for (const [property, value] of [
      ["complete", true],
      ["naturalWidth", 800],
      ["naturalHeight", 600],
      ["clientWidth", 400],
      ["clientHeight", 300],
    ]) {
      Object.defineProperty(img.element, property, { configurable: true, value });
    }
    await img.trigger("load");
    // B held asks for every box; with none found, the note says so.
    wrapper.vm.boxesHeld = true;
    await flush();
    expect(wrapper.find(".face-bbox-empty").exists()).toBe(true);
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    expect(wrapper.find(".face-bbox-empty").exists()).toBe(false);
    await wrapper.findAll(".inspector-tab")[0].trigger("click");
    expect(wrapper.find(".face-bbox-empty").exists()).toBe(true);
  });

  it("leaves the pointer to the pan with no tool held", async () => {
    const wrapper = await openOn(
      7,
      [{ id: 7, tags: [], format: "png" }],
      configured,
    );
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    const img = wrapper.find(".lightbox-img");
    for (const [property, value] of [
      ["complete", true],
      ["naturalWidth", 800],
      ["naturalHeight", 600],
      ["clientWidth", 400],
      ["clientHeight", 300],
    ]) {
      Object.defineProperty(img.element, property, { configurable: true, value });
    }
    await img.trigger("load");
    await flush();
    expect(wrapper.find(".paint-input-layer").exists()).toBe(false);
    wrapper.vm.paint.setTool("lasso");
    await flush();
    expect(wrapper.find(".paint-input-layer").exists()).toBe(true);
    // Escape puts the tool down (the Edit tab's grid does it on a second press).
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flush();
    expect(wrapper.vm.paint.tool.value).toBeNull();
    expect(wrapper.find(".paint-input-layer").exists()).toBe(false);
  });

  it("compares two pictures Ctrl-clicked in the filmstrip, ComfyUI or not", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
    ]);
    const compareButton = () => wrapper.find(".lightbox-compare-btn");
    // Shown, and greyed with how to pick, before there are two.
    expect(compareButton().attributes("aria-disabled")).toBe("true");
    expect(compareButton().attributes("aria-label")).toContain("Ctrl-click");
    await compareButton().trigger("click");
    expect(wrapper.vm.compare).toBeNull();
    // One Ctrl-click on another thumb adds it to the picture on screen, which
    // Compare lays under it.
    wrapper
      .findComponent({ name: "LightboxFilmstrip" })
      .vm.$emit("pick", { id: 5, index: 1 });
    await flush();
    expect(wrapper.vm.filmstripPicks).toEqual(["7", "5"]);
    expect(compareButton().attributes("aria-disabled")).toBeUndefined();
    await compareButton().trigger("click");
    await flush();
    expect(wrapper.vm.compare).toMatchObject({
      resultId: "5",
      beforeLabel: "A",
      afterLabel: "B",
    });
    expect(wrapper.vm.compare.beforeSrc).toContain("/7");
    expect(wrapper.vm.image.id).toBe(5);
    expect(wrapper.vm.filmstripPicks).toEqual([]);
  });

  it("leaves the comparison onto either side, from the pill or the tags", async () => {
    const wrapper = await openOn(5, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
    ]);
    const start = async () => {
      await wrapper.setProps({ compareRequest: { beforeId: 7, afterId: 5 } });
      await flush();
    };
    // Measured, so the comparison draws over the picture.
    const img = wrapper.find(".lightbox-img");
    for (const [property, value] of [
      ["complete", true],
      ["naturalWidth", 800],
      ["naturalHeight", 600],
      ["clientWidth", 400],
      ["clientHeight", 300],
    ]) {
      Object.defineProperty(img.element, property, { configurable: true, value });
    }
    await img.trigger("load");
    await start();
    // The pill's After side stays on the picture under the cut.
    await wrapper.find(".compare-exit-side--after").trigger("click");
    expect(wrapper.vm.compare).toBeNull();
    expect(wrapper.vm.image.id).toBe(5);
    // The tag's Before side goes to the picture laid over it.
    await start();
    expect(wrapper.find(".paint-compare-tag--before").text()).toContain("A");
    await wrapper.find(".paint-compare-tag--before").trigger("click");
    await flush();
    expect(wrapper.vm.compare).toBeNull();
    expect(wrapper.vm.image.id).toBe(7);
  });

  it("leaves the Paint keys alone under a comparison", async () => {
    const wrapper = await openOn(
      7,
      [{ id: 7, tags: [], format: "png" }],
      configured,
    );
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    const img = wrapper.find(".lightbox-img");
    for (const [property, value] of [
      ["complete", true],
      ["naturalWidth", 800],
      ["naturalHeight", 600],
      ["clientWidth", 400],
      ["clientHeight", 300],
    ]) {
      Object.defineProperty(img.element, property, { configurable: true, value });
    }
    await img.trigger("load");
    wrapper.vm.compare = { resultId: "7", beforeSrc: "http://test/pictures/5.png" };
    await flush();
    const press = (key) =>
      window.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true }));
    press("b");
    press("i");
    expect(wrapper.vm.paint.tool.value).toBeNull();
    expect(wrapper.vm.paint.steps.value).toEqual([]);
  });

  it("counts a pick whose row is not loaded, refusing only a known video", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 4, tags: [], format: "mp4" },
    ]);
    const filmstrip = wrapper.findComponent({ name: "LightboxFilmstrip" });
    filmstrip.vm.$emit("pick", { id: 99, index: 5 });
    await flush();
    expect(wrapper.vm.filmstripCompareReason).toBeNull();
    filmstrip.vm.$emit("pick", { id: 99, index: 5 });
    filmstrip.vm.$emit("pick", { id: 4, index: 1 });
    await flush();
    expect(wrapper.vm.filmstripCompareReason).toBe(
      "Compare works on pictures, not videos",
    );
  });

  it("refuses to compare a video it could only guess was a picture", async () => {
    gridRows = [{ id: 99, tags: [], format: "mp4" }];
    const wrapper = await openOn(7, [{ id: 7, tags: [], format: "png" }]);
    const filmstrip = wrapper.findComponent({ name: "LightboxFilmstrip" });
    filmstrip.vm.$emit("pick", { id: 99, index: 5 });
    await flush();
    expect(wrapper.vm.filmstripCompareReason).toBeNull();
    wrapper.vm.compareFilmstripPicks();
    await flush();
    await flush();
    expect(wrapper.vm.compare).toBeNull();
    // Still picked, so the video can be swapped out rather than re-picked.
    expect(wrapper.vm.filmstripPicks).toEqual(["7", "99"]);
  });

  // The filmstrip's right-click menu, opened on `item` at a fake thumb.
  async function rightClickStrip(wrapper, item, thumb) {
    wrapper
      .findComponent({ name: "LightboxFilmstrip" })
      .vm.$emit("context-menu", item, {
        clientX: 40,
        clientY: 80,
        currentTarget: thumb,
      });
    await flush();
  }
  const stripMenu = () => document.body.querySelector(".filmstrip-ctx-menu");
  const stripVerb = (verb) =>
    stripMenu()?.querySelector(`[data-verb="${verb}"]`) ?? null;

  it("offers Compare with the picture on screen on a filmstrip right-click", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
    ]);
    const thumb = document.body.appendChild(document.createElement("button"));
    // The picture on screen has nothing to be laid over.
    await rightClickStrip(wrapper, { id: 7, index: 0 }, thumb);
    expect(stripVerb("compare").disabled).toBe(true);
    expect(stripVerb("compare").textContent).toContain("Ctrl-click another");
    // Escape closes the menu, not the lightbox, and hands focus back.
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flush();
    expect(stripMenu()).toBeNull();
    expect(wrapper.emitted("close")).toBeUndefined();
    expect(document.activeElement).toBe(thumb);
    // A press anywhere else closes it too.
    await rightClickStrip(wrapper, { id: 7, index: 0 }, thumb);
    window.dispatchEvent(new MouseEvent("pointerdown"));
    await flush();
    expect(stripMenu()).toBeNull();
    // Another picture: compared with the one on screen, without picking it.
    await rightClickStrip(wrapper, { id: 5, index: 1 }, thumb);
    expect(wrapper.vm.filmstripPicks).toEqual([]);
    expect(stripMenu().querySelector(".ctx-label")).toBeNull();
    expect(stripVerb("compare").disabled).toBe(false);
    expect(stripVerb("compare").textContent).toContain(
      "Compare with the picture on screen",
    );
    stripVerb("compare").click();
    await flush();
    await flush();
    expect(wrapper.vm.compare).toMatchObject({ resultId: "5", beforeLabel: "A" });
    expect(wrapper.vm.compare.beforeSrc).toContain("/7");
    expect(stripMenu()).toBeNull();
    thumb.remove();
  });

  it("acts on every pick from a right-click on one of them", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
      { id: 3, tags: [], format: "png" },
      { id: 9, tags: [], format: "png" },
    ]);
    const thumb = document.body.appendChild(document.createElement("button"));
    const filmstrip = wrapper.findComponent({ name: "LightboxFilmstrip" });
    for (const id of [5, 3, 9]) filmstrip.vm.$emit("pick", { id });
    await flush();
    await rightClickStrip(wrapper, { id: 3, index: 2 }, thumb);
    expect(stripMenu().querySelector(".ctx-label").textContent).toContain(
      "4 pictures picked",
    );
    // Four is not a pair.
    expect(stripVerb("compare").disabled).toBe(true);
    expect(stripVerb("compare").textContent).toContain("Pick two");
    expect(stripVerb("save").textContent).toContain("Save 4 pictures");
    expect(stripVerb("delete").textContent).toContain("Delete 4 pictures");
    stripVerb("delete").click();
    await flush();
    expect(wrapper.emitted("delete-picture")).toEqual([
      [null, { ids: ["7", "5", "3", "9"] }],
    ]);
    expect(stripMenu()).toBeNull();
    // The grid takes them out; only the ones it removed leave the picks.
    wrapper.vm.removePictures(["5", "9"]);
    await flush();
    expect(wrapper.vm.filmstripPicks).toEqual(["7", "3"]);
    thumb.remove();
  });

  it("acts on one thumb alone when it is not picked, keeping the picks", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
      { id: 3, tags: [], format: "png" },
    ]);
    const thumb = document.body.appendChild(document.createElement("button"));
    wrapper
      .findComponent({ name: "LightboxFilmstrip" })
      .vm.$emit("pick", { id: 5 });
    await flush();
    await rightClickStrip(wrapper, { id: 3, index: 2 }, thumb);
    expect(stripMenu().querySelector(".ctx-label")).toBeNull();
    expect(stripVerb("clear-picks")).toBeNull();
    expect(stripVerb("save").textContent).toContain("Save picture");
    expect(stripVerb("delete").textContent.replace("mdi-delete", "").trim()).toBe(
      "Delete",
    );
    stripVerb("delete").click();
    await flush();
    expect(wrapper.emitted("delete-picture")).toEqual([[null, { ids: ["3"] }]]);
    expect(wrapper.vm.filmstripPicks).toEqual(["7", "5"]);
    // Clear picks, from a pick's own menu.
    await rightClickStrip(wrapper, { id: 5, index: 1 }, thumb);
    expect(stripMenu().querySelector(".ctx-label").textContent).toContain(
      "2 pictures picked",
    );
    stripVerb("clear-picks").click();
    await flush();
    expect(wrapper.vm.filmstripPicks).toEqual([]);
    expect(stripMenu()).toBeNull();
    thumb.remove();
  });

  it("counts every member of a stack shut in the strip in Delete", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png", stack_id: 40, stack_count: 4 },
    ]);
    const thumb = document.body.appendChild(document.createElement("button"));
    await rightClickStrip(wrapper, { id: 5, index: 1 }, thumb);
    expect(stripVerb("delete").textContent).toContain("Delete 4 pictures");
    expect(stripVerb("save").textContent).toContain("Save picture");
    thumb.remove();
  });

  it("counts a picture it cannot save against every one Save offered", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
      // No format, so it cannot be downloaded at all.
      { id: 6, tags: [] },
      { id: 3, tags: [], format: "png" },
    ]);
    const thumb = document.body.appendChild(document.createElement("button"));
    const filmstrip = wrapper.findComponent({ name: "LightboxFilmstrip" });
    // 99 is picked but not loaded: no row to save from. The picture on screen
    // is picked off again.
    for (const id of [5, 6, 99, 3, 7]) filmstrip.vm.$emit("pick", { id });
    await flush();
    const created = URL.createObjectURL;
    const revoked = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:test-save");
    URL.revokeObjectURL = vi.fn();
    const notices = useNoticeStore();
    const error = vi.spyOn(notices, "error");
    try {
      await rightClickStrip(wrapper, { id: 5, index: 1 }, thumb);
      expect(stripVerb("save").textContent).toContain("Save 4 pictures");
      stripVerb("save").click();
      await flush();
      await flush();
      // Only 5 and 3: never the picture on screen in place of the missing one.
      expect(URL.createObjectURL).toHaveBeenCalledTimes(2);
      expect(error).toHaveBeenCalledWith(
        "Saved 2 of 4 pictures. The rest could not be read.",
        { key: "save-lightbox-media" },
      );
    } finally {
      URL.createObjectURL = created;
      URL.revokeObjectURL = revoked;
      thumb.remove();
    }
  });

  it("names Delete forever in the Scrapheap and offers no Delete read-only", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
    ]);
    await wrapper.setProps({ inScrapheap: true });
    const thumb = document.body.appendChild(document.createElement("button"));
    await rightClickStrip(wrapper, { id: 5, index: 1 }, thumb);
    expect(stripVerb("delete").textContent).toContain("Delete forever…");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flush();
    isReadOnly.value = true;
    await flush();
    await rightClickStrip(wrapper, { id: 5, index: 1 }, thumb);
    expect(stripVerb("delete")).toBeNull();
    expect(stripVerb("stack")).toBeNull();
    expect(stripVerb("save")).not.toBeNull();
    thumb.remove();
  });

  it("Shift-click picks the run from the last pick, or the picture on screen", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
      { id: 3, tags: [], format: "png" },
      { id: 9, tags: [], format: "png" },
      { id: 2, tags: [], format: "png" },
    ]);
    const filmstrip = wrapper.findComponent({ name: "LightboxFilmstrip" });
    // Nothing picked: the run starts on the picture on screen.
    filmstrip.vm.$emit("pick-range", { id: 3, index: 2 });
    await flush();
    expect(wrapper.vm.filmstripPicks).toEqual(["7", "5", "3"]);
    // Carried on from the last pick, without picking it twice.
    filmstrip.vm.$emit("pick-range", { id: 2, index: 4 });
    await flush();
    expect(wrapper.vm.filmstripPicks).toEqual(["7", "5", "3", "9", "2"]);
    // A run leftwards is picked in its own direction, ending on the click.
    wrapper.vm.filmstripPicks = ["9"];
    filmstrip.vm.$emit("pick-range", { id: 5, index: 1 });
    await flush();
    expect(wrapper.vm.filmstripPicks).toEqual(["9", "3", "5"]);
  });

  it("stacks the picks in the strip's order and folds them at once", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
      { id: 3, tags: [], format: "png" },
      { id: 9, tags: [], format: "png" },
    ]);
    const thumb = document.body.appendChild(document.createElement("button"));
    const filmstrip = wrapper.findComponent({ name: "LightboxFilmstrip" });
    // Picked out of order; one thumb alone has nothing to stack with.
    await rightClickStrip(wrapper, { id: 9, index: 3 }, thumb);
    expect(stripVerb("stack").disabled).toBe(true);
    expect(stripVerb("stack").textContent).toContain("Pick two or more");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    for (const id of [9, 5, 7]) filmstrip.vm.$emit("pick", { id });
    await flush();
    // The server picks 9 as the cover.
    postMock.mockResolvedValue({
      data: { id: 60, picture_ids: [9, 5] },
    });
    await rightClickStrip(wrapper, { id: 5, index: 1 }, thumb);
    expect(stripVerb("stack").disabled).toBe(false);
    expect(stripVerb("stack").textContent).toContain("Stack 2 pictures");
    stripVerb("stack").click();
    await flush();
    await flush();
    expect(postMock).toHaveBeenCalledWith("/stacks", { picture_ids: [5, 9] });
    expect(stripMenu()).toBeNull();
    expect(wrapper.vm.filmstripPicks).toEqual([]);
    expect(wrapper.emitted("lightbox-change")).toContainEqual([
      { imageId: 7, fields: { stack: true }, stackId: "60" },
    ]);
    // Folded under the server's cover, where the cover was in the strip.
    const strip = wrapper.vm.filmstripImages;
    expect(strip.map((item) => item.id)).toEqual([7, 3, 9]);
    expect(strip[2].stackCount).toBe(2);
    // The two now share a stack, so stacking them again is refused.
    wrapper.vm.filmstripPicks = ["9", "5"];
    await rightClickStrip(wrapper, { id: 9, index: 2 }, thumb);
    expect(stripVerb("stack").disabled).toBe(true);
    expect(stripVerb("stack").textContent).toContain("Already stacked");
    thumb.remove();
  });

  it("keeps the picture on screen when it folds under another cover", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png", stack_id: 40, stack_count: 3 },
      { id: 3, tags: [], format: "png" },
    ]);
    const thumb = document.body.appendChild(document.createElement("button"));
    postMock.mockResolvedValue({
      data: { id: 40, picture_ids: [5, 8, 9, 7] },
    });
    wrapper.vm.filmstripPicks = ["7", "5"];
    await rightClickStrip(wrapper, { id: 5, index: 1 }, thumb);
    // The shut stack's members count, as the server merges it whole.
    expect(stripVerb("stack").textContent).toContain("Stack 4 pictures");
    stripVerb("stack").click();
    await flush();
    await flush();
    expect(wrapper.vm.image.id).toBe(7);
    expect(wrapper.vm.image.stack_id).toBe(40);
    expect(wrapper.vm.image.stack_position).toBe(3);
    // Its stack opens for it, so the picture on screen is still in the strip.
    const ids = wrapper.vm.filmstripImages.map((item) => String(item.id));
    expect(ids).toContain("7");
    expect(ids).toContain("3");
    thumb.remove();
  });

  // The detached Lightbox's own window never closes while the reader stacks in
  // the main window's grid, so the change cannot wait for close (#3773).
  it("folds a stack made in another window, and an unstack", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
      { id: 3, tags: [], format: "png" },
      { id: 9, tags: [], format: "png" },
    ]);
    // The server picked 9 as the cover; 8 is a member this strip never held.
    // A `fields=grid` row has no count, so the stack is read for it.
    gridRows = [
      { id: 9, stack_id: 60, stack_position: 0 },
      { id: 5, stack_id: 60, stack_position: 1 },
    ];
    stacksById = { 60: { id: 60, picture_ids: [9, 5, 8] } };
    getMock.mockClear();
    await wrapper.setProps({ stackUpdate: { key: 1, pictureIds: [5, 8, 9] } });
    await flush();
    await flush();
    const reads = getMock.mock.calls
      .map(([url]) => url)
      .filter((url) => url.startsWith("/pictures?id=") || url.startsWith("/stacks/"));
    expect(reads).toEqual(["/pictures?id=5&id=9&fields=grid", "/stacks/60"]);
    let strip = wrapper.vm.filmstripImages;
    expect(strip.map((item) => item.id)).toEqual([7, 3, 9]);
    expect(strip[2].stackCount).toBe(3);
    // The same signal again is the same change, read once.
    await wrapper.setProps({ stackUpdate: { key: 1, pictureIds: [5, 8, 9] } });
    await flush();
    expect(
      getMock.mock.calls.filter(([url]) => url.startsWith("/pictures?id=")),
    ).toHaveLength(1);
    // Unstacked in the other window: the pictures stand alone again.
    gridRows = [
      { id: 9, stack_id: null, stack_position: null },
      { id: 5, stack_id: null, stack_position: null },
    ];
    await wrapper.setProps({ stackUpdate: { key: 2, pictureIds: [5, 9] } });
    await flush();
    await flush();
    strip = wrapper.vm.filmstripImages;
    expect(strip.map((item) => item.id)).toEqual([7, 5, 3, 9]);
  });

  it("lets no slow read undo a newer stack change, nor lose its own", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
      { id: 3, tags: [], format: "png" },
      { id: 9, tags: [], format: "png" },
    ]);
    // The first read is held open; it answers with what was true before.
    let releaseFirst;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          releaseFirst = () =>
            resolve({ data: [{ id: 5, stack_id: null }, { id: 9, stack_id: null }] });
        }),
    );
    await wrapper.setProps({ stackUpdate: { key: 1, pictureIds: [5, 9] } });
    await flush();
    // Then 3 joins: the newer read covers 5 and 9 as well.
    gridRows = [
      { id: 3, stack_id: 60, stack_position: 2 },
      { id: 5, stack_id: 60, stack_position: 1 },
      { id: 9, stack_id: 60, stack_position: 0 },
    ];
    stacksById = { 60: { id: 60, picture_ids: [9, 5, 3] } };
    await wrapper.setProps({ stackUpdate: { key: 2, pictureIds: [3] } });
    await flush();
    await flush();
    expect(wrapper.vm.filmstripImages.map((item) => item.id)).toEqual([7, 9]);
    releaseFirst();
    await flush();
    await flush();
    const strip = wrapper.vm.filmstripImages;
    expect(strip.map((item) => item.id)).toEqual([7, 9]);
    expect(strip[1].stackCount).toBe(3);
  });

  it("still folds the other stacks when one could not be read", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
      { id: 3, tags: [], format: "png" },
      { id: 9, tags: [], format: "png" },
    ]);
    gridRows = [
      { id: 9, stack_id: 60, stack_position: 0 },
      { id: 5, stack_id: 60, stack_position: 1 },
      { id: 3, stack_id: 61, stack_position: 0 },
    ];
    // Stack 61 was merged away meanwhile: its read answers 404.
    stacksById = { 60: { id: 60, picture_ids: [9, 5] } };
    getMock.mockImplementationOnce(async () => ({ data: gridRows }));
    getMock.mockImplementationOnce(async () => ({
      data: stacksById[60],
    }));
    getMock.mockImplementationOnce(async () => {
      const gone = new Error("Stack not found");
      gone.response = { status: 404 };
      throw gone;
    });
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    await wrapper.setProps({ stackUpdate: { key: 1, pictureIds: [3, 5, 9] } });
    await flush();
    await flush();
    const strip = wrapper.vm.filmstripImages;
    expect(strip.map((item) => item.id)).toEqual([7, 3, 9]);
    expect(strip[2].stackCount).toBe(2);
    expect(error).toHaveBeenCalledWith(
      expect.stringContaining("Could not re-read stack 61"),
      expect.any(Error),
    );
    error.mockRestore();
  });

  it("reads nothing for a stack change among pictures it does not hold", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
    ]);
    getMock.mockClear();
    await wrapper.setProps({ stackUpdate: { key: 1, pictureIds: [40, 41] } });
    await flush();
    expect(
      getMock.mock.calls.filter(([url]) => url.startsWith("/pictures?id=")),
    ).toHaveLength(0);
    expect(wrapper.vm.filmstripImages.map((item) => item.id)).toEqual([7, 5]);
  });

  it("keeps the strip and the picks when the server refuses a stack", async () => {
    const wrapper = await openOn(7, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
      { id: 3, tags: [], format: "png" },
    ]);
    const thumb = document.body.appendChild(document.createElement("button"));
    const error = vi.spyOn(useNoticeStore(), "error");
    const refusal = new Error("locked");
    refusal.response = {
      status: 423,
      data: { detail: "A locked set would grow." },
    };
    postMock.mockRejectedValue(refusal);
    const filmstrip = wrapper.findComponent({ name: "LightboxFilmstrip" });
    for (const id of [5, 3, 7]) filmstrip.vm.$emit("pick", { id });
    await flush();
    await rightClickStrip(wrapper, { id: 3, index: 2 }, thumb);
    stripVerb("stack").click();
    await flush();
    await flush();
    expect(error).toHaveBeenCalledWith(
      expect.stringContaining("Couldn't stack those pictures."),
      { key: "filmstrip-stack" },
    );
    expect(wrapper.vm.filmstripPicks).toEqual(["5", "3"]);
    expect(wrapper.vm.filmstripImages.map((item) => item.id)).toEqual([7, 5, 3]);
    expect(wrapper.emitted("lightbox-change")).toBeUndefined();
    thumb.remove();
  });

  it("brings a selection step back with Ctrl+Y before any library redo", async () => {
    const wrapper = await openOn(7, undefined, configured);
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    wrapper.vm.paint.setTool("wand");
    wrapper.vm.paint.begin({ x: 0.5, y: 0.5 });
    wrapper.vm.paint.end();
    const key = (init) =>
      window.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, ...init }));
    key({ key: "z", ctrlKey: true });
    expect(wrapper.vm.paint.hasSelection.value).toBe(false);
    key({ key: "y", ctrlKey: true });
    expect(wrapper.vm.paint.hasSelection.value).toBe(true);
    // With a selection and nothing of it to redo, still never a library redo.
    const redo = vi.spyOn(wrapper.vm.operationStore, "redo");
    key({ key: "y", ctrlKey: true });
    expect(redo).not.toHaveBeenCalled();
  });

  it("gets unapplied Edit work back after a reload onto the same picture", async () => {
    const before = await openOn(7, undefined, configured);
    await before.findAll(".inspector-tab")[2].trigger("click");
    before.vm.paint.loadSelection({
      steps: [{ tool: "rect", mode: "new", box: [0.2, 0.1, 0.4, 0.4] }],
      refine: { grow: 5, feather: 6, fill_holes: 7 },
    });
    before.vm.paint.setTool("crop");
    before.vm.paint.cropBox.value = [0.1, 0.1, 0.5, 0.5];
    // As the window keeps it over the reload: JSON in the session storage.
    const kept = JSON.parse(
      JSON.stringify({
        ...before.vm.handoffState(),
        editDraft: before.vm.editDraft(),
      }),
    );
    before.unmount();

    setActivePinia(createPinia());
    useSidebarStore().lightboxRailOpen = true;
    const after = await openOn(7, undefined, configured);
    after.vm.restoreHandoff(kept);
    await flush();
    expect(activeTab(after)).toBe("Edit");
    expect(after.vm.paint.hasSelection.value).toBe(true);
    expect(after.vm.editDraft()).toEqual(kept.editDraft);
  });

  it("keeps every filmstrip pick, in the order picked", async () => {
    const wrapper = await openOn(7, [{ id: 7, tags: [], format: "png" }]);
    const filmstrip = wrapper.findComponent({ name: "LightboxFilmstrip" });
    filmstrip.vm.$emit("pick", { id: 5, index: 1 });
    filmstrip.vm.$emit("pick", { id: 3, index: 2 });
    filmstrip.vm.$emit("pick", { id: 9, index: 3 });
    await flush();
    expect(wrapper.vm.filmstripPicks).toEqual(["7", "5", "3", "9"]);
    // Compare greys with more than two, rather than dropping one.
    expect(wrapper.vm.filmstripCompareReason).toContain("two pictures");
  });

  const pressDelete = () =>
    window.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Delete", bubbles: true }),
    );
  const rows = (...ids) => ids.map((id) => ({ id, tags: [], format: "png" }));

  it("deletes every filmstrip pick with the Delete key", async () => {
    const wrapper = await openOn(7, rows(7, 5, 3, 9));
    const filmstrip = wrapper.findComponent({ name: "LightboxFilmstrip" });
    for (const id of [5, 3]) filmstrip.vm.$emit("pick", { id });
    await flush();
    pressDelete();
    expect(wrapper.emitted("delete-picture")).toEqual([
      [null, { ids: ["7", "5", "3"], repeat: false }],
    ]);
    // Ctrl-clicked off, the picture on screen stays.
    filmstrip.vm.$emit("pick", { id: 7 });
    await flush();
    pressDelete();
    expect(wrapper.emitted("delete-picture")[1]).toEqual([
      null,
      { ids: ["5", "3"], repeat: false },
    ]);
  });

  it("goes on to the picture on screen while a delete of the picks is under way", async () => {
    const wrapper = await openOn(7, rows(7, 5, 3, 9));
    const filmstrip = wrapper.findComponent({ name: "LightboxFilmstrip" });
    filmstrip.vm.$emit("pick", { id: 5 });
    await flush();
    wrapper.vm.previewDelete(["7", "5"]);
    // Before Vue has run the watcher that drops the picks.
    pressDelete();
    const [picture, options] = wrapper.emitted("delete-picture")[0];
    expect(picture.id).toBe(3);
    expect(options).toEqual({ repeat: false });
  });

  it("selects the new picture alone once the reader goes to another", async () => {
    const wrapper = await openOn(7, rows(7, 5, 3, 9));
    const filmstrip = wrapper.findComponent({ name: "LightboxFilmstrip" });
    filmstrip.vm.$emit("pick", { id: 5 });
    await flush();
    // By place in the strip: picture 9.
    filmstrip.vm.$emit("select", 3);
    await flush();
    expect(wrapper.vm.filmstripPicks).toEqual([]);
    pressDelete();
    expect(wrapper.emitted("delete-picture")[0][0].id).toBe(9);
  });

  it("lays the grid's first picked picture over the second", async () => {
    const wrapper = await openOn(5, [
      { id: 7, tags: [], format: "png" },
      { id: 5, tags: [], format: "png" },
    ]);
    await wrapper.setProps({ compareRequest: { beforeId: 7, afterId: 5 } });
    await flush();
    expect(wrapper.vm.compare).toMatchObject({ resultId: "5", beforeLabel: "A" });
    expect(wrapper.vm.compare.beforeSrc).toContain("/7");
  });

  it.each([
    [1, "Recipe"],
    [2, "Edit"],
  ])("opens the grid's comparison on Info after tab %i, %s", async (index, label) => {
    const wrapper = await openOn(
      7,
      [
        { id: 7, tags: [], format: "png" },
        { id: 5, tags: [], format: "png" },
      ],
      configured,
    );
    await wrapper.findAll(".inspector-tab")[index].trigger("click");
    expect(activeTab(wrapper)).toBe(label);
    await wrapper.setProps({ compareRequest: { beforeId: 5, afterId: 7 } });
    await flush();
    expect(wrapper.vm.compare).toMatchObject({ resultId: "7" });
    expect(activeTab(wrapper)).toBe("Info");
  });

  it("keeps the chrome up when a control's own click re-renders the part clicked", async () => {
    // Run edit's play icon goes as the run starts, before the lightbox sees
    // the click: detached, it has no button left to find above it.
    const wrapper = await openOn(7, undefined, configured);
    const later = vi.spyOn(Date, "now").mockReturnValue(Date.now() + 1000);
    const button = document.createElement("button");
    const icon = document.createElement("i");
    button.appendChild(icon);
    wrapper.find(".lightbox-canvas").element.appendChild(button);
    icon.addEventListener("click", () => icon.remove());
    icon.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    await flush();
    expect(wrapper.find(".lightbox-shell").classes()).not.toContain(
      "chrome-hidden",
    );
    later.mockRestore();
  });

  it("keeps the chrome up when the options strip is clicked between its buttons", async () => {
    const wrapper = await openOn(7, undefined, configured);
    await wrapper.findAll(".inspector-tab")[2].trigger("click");
    const later = vi.spyOn(Date, "now").mockReturnValue(Date.now() + 1000);
    // The tools are in the tab now; the strip floats for a selection tool.
    wrapper.vm.paint.setTool("rect");
    await flush();
    for (const selector of [".paint-options"]) {
      const strip = wrapper.find(selector);
      expect(strip.exists()).toBe(true);
      await strip.trigger("click");
      expect(wrapper.find(".lightbox-shell").classes()).not.toContain(
        "chrome-hidden",
      );
    }
    later.mockRestore();
  });

  it("does not move a reader who stepped on while the result was read", async () => {
    gridRows = [{ id: 8, tags: [] }];
    const wrapper = await openOn(
      7,
      [
        { id: 7, tags: [] },
        { id: 5, tags: [] },
      ],
      configured,
    );
    editPanel(wrapper).vm.$emit("show-picture", 8, 7);
    await wrapper.setProps({ initialImageId: 5 });
    await flush();
    await flush();
    expect(editPanel(wrapper).props("pictureId")).toBe(5);
    expect(wrapper.emitted("show-picture")).toBeUndefined();
  });
});
