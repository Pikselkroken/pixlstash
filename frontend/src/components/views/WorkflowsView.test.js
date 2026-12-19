// The Workflows grid (v1.12 F1a) — the four things the design decides that a
// reading of the component cannot confirm.
//
// jsdom has no layout, so the column count comes from a stubbed
// `clientWidth`/`ResizeObserver` pair rather than from a real box. That is the
// point of the arithmetic being in JS: the grid is TOLD how many columns to
// draw, so what the cursor computes and what the browser paints cannot drift,
// and the number is testable without a browser.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { reactive } from "vue";
import { createPinia, setActivePinia } from "pinia";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  const stubs = vuetifyComponentStubs();
  // Gated on `modelValue`: an always-open stub makes "the menu is not open
  // yet" unassertable.
  const VMenu = {
    name: "VMenu",
    props: ["modelValue"],
    template: `<div><slot name="activator" :props="{}" /><slot v-if="modelValue" /></div>`,
  };
  // Lazy like the real one: its content mounts when it opens, which is when a
  // rename field selects the name it was seeded with.
  const VDialog = {
    name: "VDialog",
    props: ["modelValue"],
    template: `<div><slot v-if="modelValue" /></div>`,
  };
  const own = { VMenu, VDialog };
  return new Proxy(stubs, {
    get: (target, prop) => own[prop] ?? target[prop],
  });
});

const push = vi.fn();
// REACTIVE, and not a plain object: the component watches
// `() => route.query?.topology`, and in the real app `useRoute()` is reactive,
// so a test whose route is inert silently cannot see a query CHANGE - only
// whatever was set before mount. That gap hid a bug where the note outlived
// the query that caused it.
// `path` is read by the cover link's `?from=`, so a route without one silently
// produces `from: undefined` — which is a link that does not come back.
const route = reactive({ name: "workflows", path: "/workflows", query: {} });
vi.mock("vue-router", () => ({
  useRouter: () => ({
    push,
    replace: ({ query }) => {
      route.query = query;
    },
  }),
  useRoute: () => route,
}));

const listWorkflowCards = vi.fn();
const getWorkflowCard = vi.fn();
const patchWorkflowCard = vi.fn();
const duplicateWorkflow = vi.fn();
const inpaintCopyWorkflow = vi.fn();
const deleteWorkflow = vi.fn();
const exportWorkflow = vi.fn();
const setWorkflowThumbnail = vi.fn();
const preflightWorkflowRun = vi.fn();
vi.mock("../../api/workflows", () => ({
  preflightWorkflowRun: (...args) => preflightWorkflowRun(...args),
  listWorkflowCards: (...args) => listWorkflowCards(...args),
  getWorkflowCard: (...args) => getWorkflowCard(...args),
  // `WorkflowCard` renders its covers through this, so a mock without it
  // throws in the render and every assertion in the file goes with it.
  workflowCoverUrl: (cover) => cover?.url ?? "",
  patchWorkflowCard: (...args) => patchWorkflowCard(...args),
  // The selection bar's verbs. Named here even where nothing in this file
  // calls them: `vi.mock` replaces the WHOLE module, so a name the store
  // imports and this factory omits is `undefined` at the call - which fails
  // as "not a function" inside a handler rather than as a missing mock.
  duplicateWorkflow: (...args) => duplicateWorkflow(...args),
  sheetCopyWorkflow: vi.fn(),
  outpaintCopyWorkflow: vi.fn(),
  faceDetailerCopyWorkflow: vi.fn(),
  inpaintCopyWorkflow: (...args) => inpaintCopyWorkflow(...args),
  deleteWorkflow: (...args) => deleteWorkflow(...args),
  exportWorkflow: (...args) => exportWorkflow(...args),
  setWorkflowThumbnail: (...args) => setWorkflowThumbnail(...args),
}));
const startModelDownload = vi.fn();
vi.mock("../../api/modelDownloads", () => ({
  startModelDownload: (...args) => startModelDownload(...args),
  cancelModelDownload: vi.fn(),
}));
vi.mock("../../api/modelShelf", () => ({
  listAdapters: vi.fn(async () => []),
}));
// #1578: an in-memory server, so the store's first read sees what a test set.
const server = { model: [], workflow: [], set: [] };
const listFavourites = vi.fn(async () => ({ ...server }));
const setFavourites = vi.fn(async (kind, keys, favourite) => {
  const next = new Set(server[kind]);
  for (const key of keys) favourite ? next.add(key) : next.delete(key);
  server[kind] = [...next];
  return { ...server };
});
vi.mock("../../api/favourites", () => ({
  listFavourites: (...args) => listFavourites(...args),
  setFavourites: (...args) => setFavourites(...args),
}));
const listImportFolders = vi.fn();
vi.mock("../../api/folders", () => ({
  listImportFolders: (...args) => listImportFolders(...args),
}));
const listUnfiledRecipes = vi.fn();
// The Unfiled recipes section is the Recipes tab in its `unfiled` mode, so it
// reads through this module the moment the view mounts.
vi.mock("../../api/recipes", () => ({
  listUnfiledRecipes: (...args) => listUnfiledRecipes(...args),
  listSavedRecipes: vi.fn(async () => []),
  listUsedLooks: vi.fn(async () => []),
  deleteSavedRecipe: vi.fn(),
  editSavedRecipe: vi.fn(),
  reorderSavedRecipes: vi.fn(),
  extractRecipeWorkflow: vi.fn(),
  exportSavedRecipe: vi.fn(),
}));
const importWorkflow = vi.fn();
const getPixlstashNode = vi.fn();
const listTemplates = vi.fn();
const addTemplates = vi.fn();
vi.mock("../../api/comfyui", async () => ({
  importWorkflow: (...args) => importWorkflow(...args),
  // The real reader of a refusal: what the view does with a 409 is the test.
  existingWorkflow: (await vi.importActual("../../api/comfyui")).existingWorkflow,
  getPixlstashNode: (...args) => getPixlstashNode(...args),
  // The Templates tab (#2000).
  listTemplates: (...args) => listTemplates(...args),
  addTemplates: (...args) => addTemplates(...args),
  templateThumbnailUrl: ({ name }) => `/thumbs/${name}`,
}));

import WorkflowsView from "./WorkflowsView.vue";
import { useWorkflowsStore } from "../../stores/useWorkflowsStore";
import { useRunDialogStore } from "../../stores/useRunDialogStore";
import { useSidebarStore } from "../../stores/useSidebarStore";
import { useFilterStore } from "../../stores/useFilterStore";
import { useTasksStore } from "../../stores/useTasksStore";
import { useWorkflowTemplatesStore } from "../../stores/useWorkflowTemplatesStore";
import { useWorkflowOperationsStore } from "../../stores/useWorkflowOperationsStore";
import { useSearchStore } from "../../stores/useSearchStore";
import { useOperationStore } from "../../stores/useOperationStore";

// `key` is the workflow's `id`; the grid row carries it as `data-key`.
const card = (key, extra = {}) => ({
  id: key,
  name: key,
  base_topology: `topology-${key}`,
  topologies: [`topology-${key}`],
  models: [],
  loras: [],
  picture_count: 1,
  rating: 3,
  rank: 1,
  covers: [],
  ...extra,
});

// Six cards; "b" holds two topologies. `last_used` runs
// OPPOSITE to `rank` on purpose, so switching the sort genuinely reverses the
// grid: a test that asserts the cursor stayed on its card proves nothing
// against an order that did not move.
const DAYS = ["01", "02", "03", "04", "05", "06"];
const CARDS = [
  card("a", { rank: 9, last_used: `2026-03-${DAYS[0]}T00:00:00Z` }),
  card("b", {
    rank: 8,
    last_used: `2026-03-${DAYS[1]}T00:00:00Z`,
    topologies: ["topology-b", "topology-b2"],
  }),
  card("c", { rank: 7, last_used: `2026-03-${DAYS[2]}T00:00:00Z` }),
  card("d", { rank: 6, last_used: `2026-03-${DAYS[3]}T00:00:00Z` }),
  card("e", { rank: 5, last_used: `2026-03-${DAYS[4]}T00:00:00Z` }),
  card("f", { rank: 4, last_used: `2026-03-${DAYS[5]}T00:00:00Z` }),
];

/** The ResizeObserver callbacks jsdom does not provide. */
let observers = [];

function setWidth(wrapper, width) {
  Object.defineProperty(wrapper.find(".wfv-grid").element, "clientWidth", {
    value: width,
    configurable: true,
  });
  observers.forEach((callback) => callback([]));
}

// `attachTo: document.body` leaves its DOM behind, so every wrapper is
// tracked and unmounted: without it each test reads a document holding every
// earlier test's grid, and `document.activeElement` is whatever the last one
// focused.
const mounted = [];

function mountView() {
  const wrapper = mount(WorkflowsView, { attachTo: document.body });
  mounted.push(wrapper);
  return wrapper;
}

/**
 * The source the sidebar chooses, which is `shown` in the templates store. The
 * view has no tabs now (#2165): these stand in for the sidebar's two rows.
 */
async function showTemplates() {
  useWorkflowTemplatesStore().shown = true;
  await flush();
}
async function showMine() {
  useWorkflowTemplatesStore().shown = false;
  await flush();
}

/** Mounted, loaded, and measured at `width` px of grid. */
async function grid(width = 1008) {
  const wrapper = mountView();
  await flush();
  setWidth(wrapper, width);
  await flush();
  return wrapper;
}

const flush = async () => {
  await new Promise((resolve) => setTimeout(resolve, 0));
};

/**
 * A pointer click (`detail` 1) and a right-button press: `trigger` cannot set
 * either field, jsdom makes them getters. A keyboard click has `detail` 0.
 */
async function mouseClick(wrapper) {
  wrapper.element.dispatchEvent(
    new MouseEvent("click", { bubbles: true, detail: 1 }),
  );
}

async function rightPress(wrapper) {
  wrapper.element.dispatchEvent(
    new MouseEvent("pointerdown", { bubbles: true, button: 2 }),
  );
}

function leftPress(wrapper) {
  wrapper.element.dispatchEvent(
    new MouseEvent("pointerdown", { bubbles: true, button: 0 }),
  );
}

const cardKeys = (wrapper) =>
  wrapper.findAll(".wfv-row").map((el) => el.attributes("data-key"));

const cursorKey = (wrapper) =>
  wrapper
    .findAll(".wfv-grid [data-key]")
    .find((el) => el.attributes("tabindex") === "0")
    ?.attributes("data-key");

beforeEach(() => {
  setActivePinia(createPinia());
  // The Templates place lists only with a ComfyUI set up (#2166).
  useFilterStore().comfyuiConfigured = true;
  useFilterStore().comfyuiConfigRead = true;
  // Both rails' open flags are persisted; a test that closes the inspector
  // must not hand the next one a closed inspector.
  window.localStorage.clear();
  observers = [];
  push.mockClear();
  route.query = {};
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback) {
        observers.push(callback);
      }
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  listImportFolders.mockResolvedValue({ folders: [] });
  listUnfiledRecipes.mockResolvedValue([]);
  listFavourites.mockClear();
  setFavourites.mockClear();
  Object.assign(server, { model: [], workflow: [], set: [] });
  patchWorkflowCard.mockReset();
  patchWorkflowCard.mockResolvedValue({ card: card("b") });
  // A FRESH array per call, as a real response is: the store assigns it to
  // `cards`, and handing back the same object would make a refetch a no-op
  // that no watcher on the list could see.
  listWorkflowCards.mockImplementation(() =>
    Promise.resolve({ cards: [...CARDS], one_offs: 0, hidden: 0 }),
  );
  getWorkflowCard.mockImplementation((key) =>
    Promise.resolve({ card: card(key) }),
  );
});

afterEach(() => {
  while (mounted.length) mounted.pop().unmount();
});

describe("Show all pictures using these workflows (#1797)", () => {
  it("lands on the grid with one Workflow entry per selected card, and a clean view", async () => {
    const wrapper = await grid();
    const filters = useFilterStore();
    filters.tagFilter = ["hat"];
    useWorkflowsStore().selectRange(["a", "c"]);
    await flush();

    await wrapper.find('[data-verb="show-pictures"]').trigger("click");

    // "All pictures" says all: the tag filter goes, the two workflows stay.
    expect(filters.tagFilter).toEqual([]);
    expect(filters.workflowFilter).toEqual([
      { id: "a", name: "a" },
      { id: "c", name: "c" },
    ]);
    expect(push).toHaveBeenCalledWith("/");
  });
});

describe("Shift+click ranges from the row clicked last", () => {
  it("extends from the row clicked last, not the first one selected", async () => {
    const wrapper = await grid(1008);
    const store = useWorkflowsStore();
    const rows = wrapper.findAll(".wfv-row");
    const keys = rows.map((row) => row.attributes("data-key"));
    await rows[0].trigger("click");
    await rows[3].trigger("click", { ctrlKey: true });
    await rows[1].trigger("click", { shiftKey: true });
    expect([...store.selectedKeys].sort()).toEqual([keys[1], keys[2], keys[3]].sort());
  });
});

describe("Ctrl+A", () => {
  it("selects every card from the empty background, with nothing selected", async () => {
    const wrapper = await grid(1008);
    const store = useWorkflowsStore();
    expect(store.selectedKeys).toEqual([]);
    // A click on the background focuses the scroller, not `<body>`, so the
    // key arrives with the scroller itself as its target.
    const scroller = wrapper.find(".wfv-scroll");
    scroller.element.focus();
    expect(document.activeElement).toBe(scroller.element);
    await scroller.trigger("keydown", { key: "a", ctrlKey: true });
    expect(store.selectedKeys).toHaveLength(6);
  });

  it("the background takes no key that acts on the unseen cursor card", async () => {
    const wrapper = await grid(1008);
    const store = useWorkflowsStore();
    const scroller = wrapper.find(".wfv-scroll");
    await scroller.trigger("keydown", { key: " " });
    await scroller.trigger("keydown", { key: "ArrowRight" });
    expect(store.selectedKeys).toEqual([]);
    expect(cursorKey(wrapper)).toBe("a");
  });

  it("a key on a row is handled once, not again by the scroller", async () => {
    const wrapper = await grid(1008);
    await wrapper.find(".wfv-row").trigger("keydown", { key: "ArrowRight" });
    expect(cursorKey(wrapper)).toBe("b");
  });
});

describe("Escape", () => {
  it("clears the selection", async () => {
    const wrapper = await grid(1008);
    const store = useWorkflowsStore();
    store.select("b");
    await wrapper.find(".wfv-grid").trigger("keydown", { key: "Escape" });
    expect(store.selectedKeys).toEqual([]);
  });

  it("a click on the background clears it too, a click on a card does not", async () => {
    const wrapper = await grid(1008);
    const store = useWorkflowsStore();
    store.select("b");
    await wrapper.find(".wfv-row").trigger("click", { ctrlKey: true });
    expect(store.selectedKeys).toEqual(["b", "a"]);
    // A press that slips from one card to another clicks the grid, their
    // common ancestor: that is a fumbled pick and leaves the selection alone.
    await wrapper.find(".wfv-row").trigger("pointerdown");
    await mouseClick(wrapper.find(".wfv-grid"));
    expect(store.selectedKeys).toEqual(["b", "a"]);
    // A right-press on the background ends without a click; a later keyboard
    // click (detail 0) must not find it armed.
    await rightPress(wrapper.find(".wfv-grid"));
    await mouseClick(wrapper.find(".wfv-grid"));
    expect(store.selectedKeys).toEqual(["b", "a"]);
    await wrapper.find(".wfv-grid").trigger("pointerdown");
    await wrapper.find(".wfv-grid").trigger("click");
    expect(store.selectedKeys).toEqual(["b", "a"]);
    await wrapper.find(".wfv-grid").trigger("pointerdown");
    await mouseClick(wrapper.find(".wfv-grid"));
    expect(store.selectedKeys).toEqual([]);
    store.select("b");
    await wrapper.find(".wfv-scroll").trigger("pointerdown");
    await mouseClick(wrapper.find(".wfv-scroll"));
    expect(store.selectedKeys).toEqual([]);
    // A background press that never became a click (a scrollbar drag) leaves
    // nothing armed for the next card click: that click's own press reaches
    // the scroller first and re-records where it started.
    store.select("b");
    await wrapper.find(".wfv-scroll").trigger("pointerdown");
    await wrapper.find(".wfv-row").trigger("pointerdown");
    await mouseClick(wrapper.find(".wfv-row"));
    expect(store.selectedKeys).toEqual(["a"]);
  });

  it("the sort popover owns its own Escape", async () => {
    const wrapper = await grid(1008);
    const store = useWorkflowsStore();
    store.select("b");
    wrapper.vm.sortMenuOpen = true;
    await wrapper.vm.$nextTick();
    await wrapper.find(".wfv-grid").trigger("keydown", { key: "Escape" });
    // The popover is what Escape was for; the selection stays behind it.
    expect(store.selectedKeys).toEqual(["b"]);
  });
});

describe("the cursor survives the list being rebuilt", () => {

  it("keeps its card when the sort reorders the grid under it", async () => {
    const wrapper = await grid(1008);
    const store = useWorkflowsStore();
    await wrapper.findAll(".wfv-row")[0].trigger("click");
    expect(cursorKey(wrapper)).toBe("a");

    // `last_used` runs opposite to `rank`, so this flips the grid end to end
    // and "a" goes from first to last. The cursor is an id, so it travels with
    // the card; held as an index it would now be sitting on "f".
    store.setSortKey("used");
    await wrapper.vm.$nextTick();
    expect(cardKeys(wrapper)).toEqual(["f", "e", "d", "c", "b", "a"]);
    expect(cursorKey(wrapper)).toBe("a");
  });

  // Falling back to the first row focused it after a Delete, and the browser
  // scrolled the grid to the top to show it.
  it.each([
    [["d"], "d", "e"],
    [["f"], "f", "e"],
    [["d", "e"], "d", "f"],
    [["d", "e"], null, "f"],
  ])(
    "moves beside %j, not to the first card, when deleted (cursor on %s)",
    async (gone, clicked, next) => {
      const manual = CARDS.map((entry) => ({ ...entry, manual: true }));
      listWorkflowCards.mockImplementation(() =>
        Promise.resolve({
          cards: manual.filter((entry) => !gone.includes(entry.id)),
          one_offs: 0,
          hidden: 0,
        }),
      );
      const wrapper = await grid(1008);
      const store = useWorkflowsStore();
      store.cards = manual;
      await flush();
      // `null`: selected without the cursor ever landing, as Ctrl+A does.
      if (clicked) {
        await wrapper.find(`.wfv-row[data-key="${clicked}"]`).trigger("click");
        expect(cursorKey(wrapper)).toBe(clicked);
      }
      store.selectRange(gone);

      const ask = vi.spyOn(window, "confirm").mockReturnValue(true);
      deleteWorkflow.mockResolvedValue({});
      await wrapper
        .findComponent({ name: "WorkflowSelectionBar" })
        .vm.$emit("delete");
      await flush();
      expect(cardKeys(wrapper)).toEqual(
        CARDS.map((entry) => entry.id).filter((id) => !gone.includes(id)),
      );
      expect(cursorKey(wrapper)).toBe(next);
      expect(document.activeElement.dataset.key).toBe(next);
      ask.mockRestore();
    },
  );

});

describe("the empty state", () => {
  it("offers the two routes in that do not need a connection", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [], one_offs: 0, hidden: 0 });
    useFilterStore().comfyuiConfigured = false;
    const wrapper = mountView();
    await flush();
    expect(wrapper.find(".wfv-empty__title").text()).toBe("Nothing found yet");
    // The stubbed icon renders as its own glyph name beside the label.
    const actions = wrapper
      .findAll(".wfv-empty__actions button")
      .map((el) => el.text())
      .join(" | ");
    expect(actions).toContain("Drop a workflow file");
    // ComfyUI is not connected here, so its route out is offered.
    expect(actions).toContain("Connect ComfyUI");
    // No watched folder in this library, so neither the button nor the path.
    expect(actions).not.toContain("Open watched folder");
    expect(wrapper.find(".wfv-empty__path").exists()).toBe(false);
  });

  it("says a library is empty because of what is left out, without counting the hidden", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [], one_offs: 1, hidden: 37 });
    const wrapper = mountView();
    await flush();
    const lead = wrapper.find(".wfv-empty__lead").text().replace(/\s+/g, " ");
    expect(lead).toContain(
      "left out of the grid: hidden workflows and 1 one-off. Nothing has been lost.",
    );
    expect(lead).not.toMatch(/37|38/);
  });

  it("names the watched folder by its host path and opens it", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [], one_offs: 0, hidden: 0 });
    listImportFolders.mockResolvedValue({
      folders: [
        // `folder` is where the server sees it; `host_path` is where the person
        // does, and is what a person can act on, so it wins when both exist.
        {
          id: 7,
          folder: "/srv/incoming",
          host_path: "/home/me/ComfyUI/output",
        },
        { id: 8, folder: "/srv/second" },
      ],
    });
    const wrapper = mountView();
    await flush();

    expect(wrapper.find(".wfv-empty__path").text()).toBe(
      "/home/me/ComfyUI/output",
    );
    const open = wrapper
      .findAll(".wfv-empty__actions button")
      .find((button) => button.text().includes("Open watched folder"));
    await open.trigger("click");
    // Everything the folder brought in: the library, Imported from it.
    expect(useFilterStore().importedFromFilter).toBe("/srv/incoming");
    expect(push).toHaveBeenCalledWith({ name: "all-pictures" });
  });
});

// ── An operation's page ───────────────────────────────────────────────────
describe("an operation's page", () => {
  it("opens from ?operation=, and taking the link away goes back to the grid", async () => {
    const operations = useWorkflowOperationsStore();
    route.query = { operation: "inpaint" };
    const wrapper = mountView();
    await flush();
    expect(operations.shown).toBe("inpaint");
    expect(wrapper.find(".owp").exists()).toBe(true);

    route.query = {};
    await flush();
    expect(operations.shown).toBe(null);
    expect(wrapper.find(".owp").exists()).toBe(false);
  });

  it("drops the link when the sidebar leaves the linked page", async () => {
    const operations = useWorkflowOperationsStore();
    route.query = { operation: "inpaint", keep: "1" };
    mountView();
    await flush();
    expect(operations.shown).toBe("inpaint");

    // The sidebar's "All workflows" (pickPlace) changes only the store.
    operations.shown = null;
    await flush();
    expect(route.query).toEqual({ keep: "1" });
    expect(operations.shown).toBe(null);
  });

  it("moves the link to another operation picked in the sidebar", async () => {
    const operations = useWorkflowOperationsStore();
    route.query = { operation: "inpaint" };
    const wrapper = mountView();
    await flush();

    // The sidebar's pickOperation changes only the store.
    operations.shown = "outpaint";
    await flush();
    expect(route.query).toEqual({ operation: "outpaint" });
    expect(operations.shown).toBe("outpaint");
    expect(wrapper.find(".owp").exists()).toBe(true);
  });

  it("clears the Type and Base model facets when an operation is picked", async () => {
    const operations = useWorkflowOperationsStore();
    const store = useWorkflowsStore();
    mountView();
    await flush();
    store.setFilters({
      type: "inpaint",
      baseModel: "sdxl",
      name: "keep",
      favouritesOnly: true,
    });
    await flush();

    // The sidebar's pickOperation changes only the store.
    operations.shown = "outpaint";
    await flush();
    expect(store.filters.type).toBe(null);
    expect(store.filters.baseModel).toBe(null);
    expect(store.filters.name).toBe("keep");
    expect(store.filters.favouritesOnly).toBe(true);
  });

  it("clears a facet left set when a page is opened from another screen", async () => {
    const store = useWorkflowsStore();
    store.setFilters({ type: "inpaint" });
    route.query = { operation: "outpaint" };
    mountView();
    await flush();
    expect(store.filters.type).toBe(null);
  });

  it("keeps a page picked in the sidebar, which has no link", async () => {
    const operations = useWorkflowOperationsStore();
    operations.shown = "outpaint";
    const wrapper = mountView();
    await flush();
    expect(operations.shown).toBe("outpaint");
    expect(wrapper.find(".owp").exists()).toBe(true);
  });
});

// ── Selecting on an operation's page ──────────────────────────────────────
//
// The page's rows take the grid's own clicks, keys, pill and card menu.
describe("selecting on an operation's page", () => {
  const ids = (wrapper) =>
    wrapper.findAll(".owp-row").map((el) => el.attributes("data-key"));
  const row = (wrapper, id) => wrapper.find(`.owp-row[data-key="${id}"]`);
  const marked = (wrapper) =>
    wrapper.findAll(".owp-row--selected").map((el) => el.attributes("data-key"));
  const verbs = (wrapper) =>
    wrapper
      .findAll('[data-testid="wf-verbs"] .ctx-item')
      .map((el) => el.attributes("data-verb"));

  /** The Inpaint page: "own" built in, "tick" listed, then x, y and z. */
  async function page() {
    preflightWorkflowRun.mockResolvedValue({ groups: [] });
    const manual = (id, extra) =>
      card(id, { manual: true, type: "inpaint", ...extra });
    let left = [
      manual("z"),
      manual("x"),
      manual("tick"),
      manual("y", { type: "txt2img" }),
      manual("own", { built_in: true }),
    ];
    listWorkflowCards.mockImplementation(async () => ({
      cards: [...left],
      one_offs: 0,
      hidden: 0,
    }));
    deleteWorkflow.mockReset();
    deleteWorkflow.mockImplementation(async (id) => {
      left = left.filter((entry) => entry.id !== id);
      return { deleted: id };
    });
    const operations = useWorkflowOperationsStore();
    operations.choices = {
      ...operations.choices,
      inpaint: { listed: ["tick"], off: [], default_id: null },
    };
    operations.shown = "inpaint";
    const wrapper = mountView();
    await flush();
    expect(ids(wrapper)).toEqual(["own", "tick", "x", "z", "y"]);
    return wrapper;
  }

  it("clicks, Ctrl-clicks and Shift-clicks rows, across the sections", async () => {
    const wrapper = await page();
    const store = useWorkflowsStore();
    await row(wrapper, "tick").trigger("click");
    expect(marked(wrapper)).toEqual(["tick"]);
    await row(wrapper, "y").trigger("click", { ctrlKey: true });
    expect(store.selectedKeys).toEqual(["tick", "y"]);

    await row(wrapper, "tick").trigger("click");
    await row(wrapper, "z").trigger("click", { shiftKey: true });
    expect(store.selectedKeys).toEqual(["tick", "x", "z"]);
  });

  it("leaves a press on a row's own control to that control", async () => {
    const wrapper = await page();
    const store = useWorkflowsStore();
    store.select("x");
    await row(wrapper, "tick").find(".owp-check").trigger("click");
    await row(wrapper, "tick").find("button.owp-handle").trigger("click");
    expect(store.selectedKeys).toEqual(["x"]);

    // Space on the checkbox ticks; only the row itself selects with it.
    await row(wrapper, "tick").find(".owp-check").trigger("keydown", { key: " " });
    expect(store.selectedKeys).toEqual(["x"]);
    await row(wrapper, "tick").trigger("keydown", { key: " " });
    expect(store.selectedKeys).toEqual(["x", "tick"]);
  });

  it("clears on a press beside the rows, not on a press that began on one", async () => {
    const wrapper = await page();
    const store = useWorkflowsStore();
    const body = wrapper.find(".owp-body");
    store.select("x");
    leftPress(row(wrapper, "x"));
    await mouseClick(body);
    expect(store.selectedKeys).toEqual(["x"]);

    leftPress(body);
    await mouseClick(body);
    expect(store.selectedKeys).toEqual([]);
  });

  it("walks the rows with the arrow keys, one column whatever the grid had", async () => {
    const wrapper = await page();
    await row(wrapper, "own").trigger("click");
    for (const id of ["tick", "x", "z", "y", "y"]) {
      await wrapper
        .find('.owp-row[tabindex="0"]')
        .trigger("keydown", { key: "ArrowDown" });
      await flush();
      expect(document.activeElement.dataset.key).toBe(id);
    }
  });

  it("deletes every selected row after asking once, and lands beside them", async () => {
    const wrapper = await page();
    const ask = vi.spyOn(window, "confirm").mockReturnValue(true);
    await row(wrapper, "x").trigger("click");
    await row(wrapper, "z").trigger("click", { ctrlKey: true });
    await row(wrapper, "z").trigger("keydown", { key: "Delete" });
    await flush();
    await flush();
    expect(ask).toHaveBeenCalledTimes(1);
    expect(deleteWorkflow.mock.calls.map(([id]) => id)).toEqual(["x", "z"]);
    expect(ids(wrapper)).toEqual(["own", "tick", "y"]);
    expect(document.activeElement.dataset.key).toBe("y");
    ask.mockRestore();
  });

  it("Ctrl+A takes the rows the page draws, not the grid's cards", async () => {
    const wrapper = await page();
    const store = useWorkflowsStore();
    // The search narrows the last section only, so "own" and "tick", which it
    // hides from the grid, are still on the page.
    store.setFilters({ name: "z" });
    await flush();
    expect(ids(wrapper)).toEqual(["own", "tick", "z"]);
    await wrapper.find(".owp").trigger("keydown", { key: "a", ctrlKey: true });
    expect(store.selectedKeys).toEqual(["own", "tick", "z"]);

    // Back on the grid, what it does not draw is not left selected.
    useWorkflowOperationsStore().shown = null;
    await flush();
    expect(store.selectedKeys).toEqual(["z"]);
  });

  it("right-click opens the card menu, without the verbs the page has no place for", async () => {
    const wrapper = await page();
    const store = useWorkflowsStore();
    store.selectRange(["x", "z"]);
    await row(wrapper, "z").trigger("contextmenu", { clientX: 10, clientY: 20 });
    await flush();
    expect(store.selectedKeys).toEqual(["x", "z"]);
    expect(verbs(wrapper)).toEqual([
      "favourite",
      "run",
      "show-pictures",
      "download-missing",
      "rename",
      "hide",
      "export",
      "duplicate",
      "inpaint-copy",
      "outpaint-copy",
      "delete",
    ]);

    await row(wrapper, "y").trigger("contextmenu", { clientX: 10, clientY: 20 });
    await flush();
    expect(store.selectedKeys).toEqual(["y"]);
  });

  it("H keeps the row selected under Favourites, and says what a verb refused", async () => {
    const wrapper = await page();
    const store = useWorkflowsStore();
    store.setFilters({ favouritesOnly: true });
    await row(wrapper, "x").trigger("click");
    await row(wrapper, "x").trigger("keydown", { key: "h" });
    await flush();
    expect(row(wrapper, "x").find(".fav-heart").exists()).toBe(true);
    await row(wrapper, "x").trigger("keydown", { key: "h" });
    await flush();
    expect(row(wrapper, "x").find(".fav-heart").exists()).toBe(false);
    expect(store.selectedKeys).toEqual(["x"]);

    inpaintCopyWorkflow.mockRejectedValue(new Error("No sampler."));
    await wrapper
      .findComponent({ name: "WorkflowSelectionBar" })
      .vm.$emit("inpaint-copy");
    await flush();
    expect(wrapper.find('.wfv-error[role="alert"]').text()).toBe("No sampler.");
  });

  it("does not nudge the inspector, which shows the menu and not the row", async () => {
    const wrapper = await page();
    const sidebar = useSidebarStore();
    const before = sidebar.inspectorNudge;
    await row(wrapper, "x").trigger("click");
    await flush();
    expect(sidebar.inspectorNudge).toBe(before);
    useWorkflowOperationsStore().shown = null;
    await flush();
    useWorkflowsStore().select("z");
    await flush();
    expect(sidebar.inspectorNudge).toBe(before + 1);
  });
});

// ── Arriving by workflow id ───────────────────────────────────────────────
//
// `/workflows?workflow=<id>` is what the Run popup's Open in Workflows and the
// lightbox Edit tab's Open push. WorkflowTab selects the card; the grid has to
// show it, which means the cursor (and so focus, and so the scroll) on its row.
describe("arriving on ?workflow=", () => {
  it("puts the cursor and focus on that workflow's row", async () => {
    route.query = { workflow: "f" };
    const wrapper = await grid();
    await flush();

    expect(cursorKey(wrapper)).toBe("f");
    expect(document.activeElement?.dataset?.key).toBe("f");
  });

  it("moves nothing for an id the grid does not list, and says so", async () => {
    route.query = { workflow: "nothing" };
    const wrapper = await grid();
    await flush();

    expect(cursorKey(wrapper)).toBe("a");
    expect(wrapper.find(".wfv-note").text()).toContain(
      "That workflow is not in this grid",
    );
  });

  it("says a filter is hiding it, as ?topology= does", async () => {
    const wrapper = await grid();
    useWorkflowsStore().setFilters({ minRating: 5 });
    await flush();

    route.query = { workflow: "d" };
    await flush();

    const note = wrapper.find('[data-testid="wfv-link-filtered"]');
    expect(note.text()).toContain("in this grid, but a filter is hiding it");
    await note.find(".wfv-note-clear").trigger("click");
    await flush();
    expect(wrapper.find('[data-testid="wfv-link-filtered"]').exists()).toBe(false);
    expect(cursorKey(wrapper)).toBe("d");
  });
});

// ── The Recipe section's Open ─────────────────────────────────────────────
//
// `/workflows?topology=<hash>` is the link a picture's Recipe section pushes.
// The shelf honoured it and the grid replaced the shelf, so it has to land on
// the card rather than at the top of the list.
describe("arriving on ?topology=", () => {
  it("selects the card that topology made and puts the cursor on it", async () => {
    route.query = { topology: "topology-d" };
    const wrapper = await grid();

    expect(useWorkflowsStore().selectedKeys).toEqual(["d"]);
    expect(cursorKey(wrapper)).toBe("d");
  });

  // The grid is not every card: `GET /workflows` leaves out the hidden
  // ones and the one-offs, which is the ordinary state of a workflow used
  // once. Saying nothing would drop the reader at the top of a grid that does
  // not hold what they clicked, looking as though the link did nothing.
  it("says so, rather than nothing, when the grid does not list it", async () => {
    route.query = { topology: "topology-nothing" };
    const wrapper = await grid();

    expect(useWorkflowsStore().selectedKeys).toEqual([]);
    // The grid's own default: the first row holds the only tab stop.
    expect(cursorKey(wrapper)).toBe("a");
    expect(wrapper.find(".wfv-note").text()).toContain(
      "That workflow is not in this grid",
    );
  });

  // The verdict is the PAYLOAD's, not the drawn grid's. A client-side filter
  // hiding the card is one × away from fixed, and calling that "not in this
  // grid" sends the reader looking for a workflow they already have.
  it("tells a filtered-out card apart from one the answer never held", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    // Every card is rated 3, so 5★ and up hides all of them — including `d`,
    // which the link below names and the payload plainly holds.
    store.setFilters({ minRating: 5 });
    await flush();

    route.query = { topology: "topology-d" };
    await flush();

    const note = wrapper.find('[data-testid="wfv-link-filtered"]');
    expect(note.exists()).toBe(true);
    expect(note.text()).toContain("in this grid, but a filter is hiding it");
    expect(wrapper.text()).not.toContain("That workflow is not in this grid");

    // And it is one control away from fixed, which the other note never is.
    await note.find(".wfv-note-clear").trigger("click");
    await flush();
    expect(wrapper.find('[data-testid="wfv-link-filtered"]').exists()).toBe(
      false,
    );
    expect(store.selectedKeys).toEqual(["d"]);
  });

  it("names what is being left out, since that is usually the reason", async () => {
    listWorkflowCards.mockImplementation(() =>
      Promise.resolve({ cards: [...CARDS], one_offs: 12, hidden: 40 }),
    );
    route.query = { topology: "topology-nothing" };
    const wrapper = await grid();

    const note = wrapper.find(".wfv-note").text();
    expect(note).toContain("Left out: hidden workflows and 12 one-offs.");
    // Hidden workflows are named, never counted: not alone, not in a total.
    expect(note).not.toMatch(/40|52/);
    // The live region is built from the same parts and says it too.
    const said = wrapper.find('[role="status"]').text();
    expect(said).toContain("Left out: hidden workflows and 12 one-offs.");
    expect(said).not.toMatch(/40|52/);
  });

  it("names hidden workflows alone when no one-off is left out", async () => {
    listWorkflowCards.mockImplementation(() =>
      Promise.resolve({ cards: [...CARDS], one_offs: 0, hidden: 1 }),
    );
    route.query = { topology: "topology-nothing" };
    const wrapper = await grid();

    expect(wrapper.find(".wfv-note").text()).toContain(
      "Left out: hidden workflows.",
    );
  });

  // Shown is not left out: with the hidden cards drawn, a miss is not theirs.
  it("does not name hidden workflows while they are being shown", async () => {
    listWorkflowCards.mockImplementation(() =>
      Promise.resolve({ cards: [...CARDS], one_offs: 1, hidden: 40 }),
    );
    route.query = { topology: "topology-nothing" };
    const wrapper = await grid();
    useWorkflowsStore().setFilters({ showHidden: true });
    await flush();

    expect(wrapper.find(".wfv-note").text()).toContain("Left out: 1 one-off.");
  });

  it("says nothing is left out when nothing is", async () => {
    listWorkflowCards.mockImplementation(() =>
      Promise.resolve({ cards: [...CARDS], one_offs: 0, hidden: 0 }),
    );
    route.query = { topology: "topology-nothing" };
    const wrapper = await grid();

    const note = wrapper.find(".wfv-note").text();
    expect(note).toContain("That workflow is not in this grid.");
    expect(note).not.toContain("Left out");
  });

  it("says nothing while the cards are still on the wire", async () => {
    // "Not here" is false until the grid has been read, and a note that
    // appears and then corrects itself is worse than one that waits.
    let land;
    listWorkflowCards.mockImplementation(
      () => new Promise((resolve) => (land = resolve)),
    );
    route.query = { topology: "topology-d" };
    const wrapper = mountView();
    await flush();

    expect(wrapper.find(".wfv-note").exists()).toBe(false);

    land({ cards: [...CARDS], one_offs: 0, hidden: 0 });
    await flush();
    expect(wrapper.find(".wfv-note").exists()).toBe(false);
    expect(useWorkflowsStore().selectedKeys).toEqual(["d"]);
  });

  // The store outlives the component, so the `immediate` pass runs during
  // setup against whatever the last visit left in `cards` - before
  // `onMounted` refetches. A verdict reached there must stay revisable.
  it("revises a miss decided on a stale card list", async () => {
    await grid();
    mounted.pop().unmount(); // leaves `cards` and `loaded` in the store

    // The workflow crossed the one-off threshold while we were away, so the
    // fresh answer holds a card the stale list does not.
    const arrived = card("newcomer", { rank: 1 });
    listWorkflowCards.mockImplementation(() =>
      Promise.resolve({ cards: [...CARDS, arrived], one_offs: 0, hidden: 0 }),
    );
    route.query = { topology: "topology-newcomer" };

    const second = await grid();

    expect(second.find(".wfv-note").exists()).toBe(false);
    expect(useWorkflowsStore().selectedKeys).toEqual(["newcomer"]);
  });

  // The sidebar's Workflows entry pushes this same route with no query, so
  // the query can go without a remount. The note belongs to the link.
  it("drops the note when the query goes away", async () => {
    route.query = { topology: "topology-nothing" };
    const wrapper = await grid();
    expect(wrapper.find(".wfv-note").exists()).toBe(true);

    route.query = {};
    await flush();

    expect(wrapper.find(".wfv-note").exists()).toBe(false);
  });

  it("does not yank focus out of the open Sort popover", async () => {
    // The cards arrive asynchronously, so this can fire a second after the
    // screen went interactive — possibly mid-gesture.
    let land;
    listWorkflowCards.mockImplementation(
      () => new Promise((resolve) => (land = resolve)),
    );
    route.query = { topology: "topology-d" };
    const wrapper = mountView();
    await flush();
    setWidth(wrapper, 1008);

    wrapper.vm.sortMenuOpen = true;
    await wrapper.vm.$nextTick();
    land({ cards: [...CARDS], one_offs: 0, hidden: 0 });
    await flush();

    // Selected, because that is what the link asked for and it costs no focus.
    expect(useWorkflowsStore().selectedKeys).toEqual(["d"]);
    // But the cursor never moved, so nothing was taken off the popover.
    expect(document.activeElement).not.toBe(
      wrapper.find('[data-key="d"]').element,
    );
  });

  it("does not take focus back after a refetch", async () => {
    route.query = { topology: "topology-d" };
    const wrapper = await grid();
    expect(cursorKey(wrapper)).toBe("d");

    // The reader moves on, and something re-reads the grid under them - a
    // file added, a LoRA slot flipped. The link must not be applied twice.
    await wrapper.find('[data-key="f"]').trigger("click");
    expect(cursorKey(wrapper)).toBe("f");

    await useWorkflowsStore().fetchCards();
    await flush();

    expect(cursorKey(wrapper)).toBe("f");
  });
});

// ── The closed inspector ──────────────────────────────────────────────────
//
// The Workflows inspector has its own open flag and defaults OPEN, so a click
// never reflows the grid. Closed, a vertical edge tab names the selection and
// bounces on a new one, and the rail toggle's glyph flashes. Nothing but the
// reader (or a deep link) opens it.
describe("the closed inspector", () => {
  const edgeTab = (wrapper) =>
    wrapper.find('[data-testid="inspector-edge-tab"]');
  const tabLabel = (wrapper) => {
    const label = edgeTab(wrapper).find(".inspector-edge-tab__label");
    return label.exists() ? label.text() : "";
  };
  const railButton = (wrapper) => wrapper.find(".wfv-toolbar .tb-stats-btn");
  const nudgeClass = (el) =>
    el.classes().find((name) => /--nudge-[ab]$/.test(name)) ?? "";

  async function closedGrid() {
    const wrapper = await grid();
    useSidebarStore().workflowInspectorOpen = false;
    await flush();
    return wrapper;
  }

  it("is open on a fresh install, and the Library's stats stay shut", () => {
    const sidebar = useSidebarStore();
    expect(sidebar.workflowInspectorOpen).toBe(true);
    expect(sidebar.statsOpen).toBe(false);
  });

  it("keeps a closed inspector closed on the next visit", () => {
    window.localStorage.setItem("pixlstash:workflowInspectorOpen", "false");
    setActivePinia(createPinia());
    expect(useSidebarStore().workflowInspectorOpen).toBe(false);
  });

  it("does not open or close on a plain card click", async () => {
    const wrapper = await closedGrid();
    const sidebar = useSidebarStore();
    await wrapper.findAll(".wfv-row")[0].trigger("click");
    await flush();
    expect(sidebar.workflowInspectorOpen).toBe(false);
    expect(sidebar.statsOpen).toBe(false);

    sidebar.workflowInspectorOpen = true;
    await wrapper.findAll(".wfv-row")[2].trigger("click");
    await flush();
    expect(sidebar.workflowInspectorOpen).toBe(true);
    expect(sidebar.statsOpen).toBe(false);
  });

  it("opens, and keeps open, on a card's double-click", async () => {
    const wrapper = await closedGrid();
    const sidebar = useSidebarStore();
    await wrapper.findAll(".wfv-row")[0].trigger("dblclick");
    await flush();
    expect(sidebar.workflowInspectorOpen).toBe(true);
    expect(sidebar.cardTabRequest).toBe(1);
    expect(window.localStorage.getItem("pixlstash:workflowInspectorOpen")).toBe(
      "true",
    );

    // Open already: the reader's tab is left alone.
    await wrapper.findAll(".wfv-row")[2].trigger("dblclick");
    await flush();
    expect(sidebar.cardTabRequest).toBe(1);
  });

  it("leaves a double-click on a card's own button to the button", async () => {
    const wrapper = await closedGrid();
    await wrapper.findAll(".wfv-row")[0].find("button").trigger("dblclick");
    await flush();
    expect(useSidebarStore().workflowInspectorOpen).toBe(false);
  });

  it("opens, without persisting, on a ?topology= hit", async () => {
    route.query = { topology: "topology-d" };
    window.localStorage.setItem("pixlstash:workflowInspectorOpen", "false");
    setActivePinia(createPinia());
    await grid();
    const sidebar = useSidebarStore();
    expect(useWorkflowsStore().selectedKeys).toEqual(["d"]);
    expect(sidebar.workflowInspectorOpen).toBe(true);
    expect(window.localStorage.getItem("pixlstash:workflowInspectorOpen")).toBe(
      "false",
    );
  });

  it("stays closed when ?topology= names a card the grid does not list", async () => {
    route.query = { topology: "topology-nothing" };
    window.localStorage.setItem("pixlstash:workflowInspectorOpen", "false");
    setActivePinia(createPinia());
    await grid();
    expect(useSidebarStore().workflowInspectorOpen).toBe(false);
  });

  it("stays closed when ?topology= names a card a filter hides", async () => {
    const wrapper = await closedGrid();
    useWorkflowsStore().setFilters({ minRating: 5 });
    await flush();
    route.query = { topology: "topology-d" };
    await flush();
    expect(wrapper.find('[data-testid="wfv-link-filtered"]').exists()).toBe(
      true,
    );
    expect(useSidebarStore().workflowInspectorOpen).toBe(false);
  });

  it("draws the edge tab only while the inspector is closed", async () => {
    const wrapper = await grid();
    expect(edgeTab(wrapper).exists()).toBe(false);
    useSidebarStore().workflowInspectorOpen = false;
    await flush();
    expect(edgeTab(wrapper).exists()).toBe(true);
  });

  it("names one workflow, counts several, and hides for none", async () => {
    const wrapper = await closedGrid();
    expect(tabLabel(wrapper)).toBe("");
    expect(edgeTab(wrapper).isVisible()).toBe(false);

    await wrapper.findAll(".wfv-row")[0].trigger("click");
    await flush();
    expect(edgeTab(wrapper).isVisible()).toBe(true);
    expect(tabLabel(wrapper)).toBe("a");
    expect(edgeTab(wrapper).attributes("aria-label")).toBe(
      "Show inspector: a",
    );

    await wrapper.findAll(".wfv-row")[2].trigger("click", { ctrlKey: true });
    await flush();
    expect(tabLabel(wrapper)).toBe("2 workflows");
  });

  it("opens the inspector on a click, and keeps it open", async () => {
    const wrapper = await closedGrid();
    await edgeTab(wrapper).trigger("click");
    await flush();
    expect(useSidebarStore().workflowInspectorOpen).toBe(true);
    expect(window.localStorage.getItem("pixlstash:workflowInspectorOpen")).toBe(
      "true",
    );
    expect(edgeTab(wrapper).exists()).toBe(false);
  });

  // The tab unmounts as it opens the inspector; focus must follow into the
  // inspector (its active tab), never drop to `body`. The inspector lives in
  // App.vue, so a stand-in carrying its classes is mounted beside the grid.
  it("hands focus to the inspector's active tab", async () => {
    const wrapper = await closedGrid();
    const pane = document.createElement("div");
    pane.className = "wftab";
    pane.innerHTML =
      '<button class="inspector-tab">Recipes</button>' +
      '<button class="inspector-tab inspector-tab--active">Workflow</button>';
    document.body.appendChild(pane);
    try {
      edgeTab(wrapper).element.focus();
      await edgeTab(wrapper).trigger("click");
      await flush();
      expect(document.activeElement).toBe(pane.children[1]);
    } finally {
      pane.remove();
    }
  });

  it("nudges once per NEW selection, never for the same one again", async () => {
    const wrapper = await closedGrid();
    const sidebar = useSidebarStore();
    const start = sidebar.inspectorNudge;

    await wrapper.findAll(".wfv-row")[0].trigger("click");
    await flush();
    expect(sidebar.inspectorNudge).toBe(start + 1);
    const first = nudgeClass(edgeTab(wrapper));
    expect(first).not.toBe("");
    expect(nudgeClass(railButton(wrapper))).not.toBe("");

    // The same card again: a fresh array, the same selection.
    await wrapper.findAll(".wfv-row")[0].trigger("click");
    await flush();
    expect(sidebar.inspectorNudge).toBe(start + 1);
    expect(nudgeClass(edgeTab(wrapper))).toBe(first);

    // Another card: news, and both animations restart on the twin class.
    const rail = nudgeClass(railButton(wrapper));
    await wrapper.findAll(".wfv-row")[2].trigger("click");
    await flush();
    expect(sidebar.inspectorNudge).toBe(start + 2);
    expect(nudgeClass(edgeTab(wrapper))).not.toBe(first);
    expect(nudgeClass(railButton(wrapper))).not.toBe(rail);
  });

  it("does not flash the rail glyph while the inspector is open", async () => {
    const wrapper = await grid();
    await wrapper.findAll(".wfv-row")[0].trigger("click");
    await flush();
    expect(useSidebarStore().inspectorNudge).toBe(1);
    expect(nudgeClass(railButton(wrapper))).toBe("");
  });

  // Running work lives in the title bar's Tasks pill, so the rail toggle has
  // no busy pulse of its own and the flash is not held back while tasks run.
  it("flashes the glyph and bounces the tab while tasks run, with no busy pulse", async () => {
    const wrapper = await closedGrid();
    useTasksStore().setImportRun("run-1", { status: "running" });
    await flush();
    expect(railButton(wrapper).classes().join(" ")).not.toMatch(/busy/);
    expect(railButton(wrapper).attributes("aria-label")).toBe("Inspector");
    await wrapper.findAll(".wfv-row")[0].trigger("click");
    await flush();
    expect(nudgeClass(railButton(wrapper))).not.toBe("");
    expect(nudgeClass(edgeTab(wrapper))).not.toBe("");
  });
});

// ── The app-wide toolbar tail ─────────────────────────────────────────────
//
// #1415: this view replaces the grid and its toolbar, so without the tail
// nothing on this screen opens Settings or the right rail - and `WorkflowTab`
// only renders while that rail is open (`AppInspector` gates it on
// `sidebarStore.workflowInspectorOpen`), so F3's whole deliverable is
// unreachable.
//
// Six assertions ported from the retired shelf's suite, which pinned exactly
// this and went with the shelf. `Toolbar.test.js` does NOT stand in for them:
// it reads the `<style>` block as text, so it stays green against a component
// whose template no longer draws the tail at all.
describe("the app-wide toolbar tail", () => {
  it("toggles the rail itself, and leaves Settings to the title bar", async () => {
    const wrapper = await grid();
    const sidebar = useSidebarStore();
    expect(
      wrapper.find(".wfv-toolbar button[aria-label='Settings']").exists(),
    ).toBe(false);

    // From the open state a fresh session starts in: the first press closes
    // the inspector, the second opens it again. Only the Workflows flag moves,
    // and the reader's choice is kept; the Library's stats sidebar is not
    // touched.
    expect(sidebar.workflowInspectorOpen).toBe(true);
    await wrapper.find(".wfv-toolbar .tb-stats-btn").trigger("click");
    expect(sidebar.workflowInspectorOpen).toBe(false);
    expect(
      window.localStorage.getItem("pixlstash:workflowInspectorOpen"),
    ).toBe("false");
    await wrapper.find(".wfv-toolbar .tb-stats-btn").trigger("click");
    expect(sidebar.workflowInspectorOpen).toBe(true);
    expect(
      window.localStorage.getItem("pixlstash:workflowInspectorOpen"),
    ).toBe("true");
    expect(sidebar.statsOpen).toBe(false);
    expect(window.localStorage.getItem("pixlstash:statsSidebarOpen")).toBe(
      null,
    );
  });

  it("orders the tail separator → UndoControl → rail toggle, last in the bar", async () => {
    // Placement, not presence: the app-wide chrome sits after this view's own
    // controls, ruled off from them, at the end - as ModelShelf's bar does.
    const wrapper = await grid();
    const bar = wrapper.find(".wfv-toolbar").element;
    const tail = wrapper.find(".wfv-bar-tail").element;
    // TbGlobalActions is multi-root; its rail toggle is a stable anchor.
    const toggle = wrapper.find(".wfv-toolbar .tb-stats-btn").element;
    const separator = wrapper.find(".wfv-toolbar .bar-separator").element;
    // The Search field is the last of this view's own controls.
    const add = wrapper.find(".wfv-search").element;
    const follows = (a, b) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

    expect(follows(add, separator)).toBe(true);
    // Adjacency, not merely order: the rule marks the boundary, so nothing may
    // slip between it and the chrome it rules off.
    const undo = wrapper.find(".wfv-toolbar .uc").element;
    expect(separator.nextElementSibling).toBe(undo);
    expect(undo.nextElementSibling).toBe(toggle);
    // Nothing of this view's own follows the app-wide chrome. TbGlobalActions
    // is multi-root, so its stats button is the tail's last element.
    expect(bar.lastElementChild).toBe(tail);
    expect(tail.lastElementChild.classList.contains("tb-stats-btn")).toBe(true);
  });

  // Undo/redo and History are app-wide: they ride in TbGlobalActions, so this
  // screen carries them in the same place every other screen does.
  it("mounts the undo control in its tail", async () => {
    const wrapper = await grid();
    expect(
      wrapper.find(".wfv-bar-tail").findComponent({ name: "UndoControl" }).exists(),
    ).toBe(true);
  });

  // ...and an undo taken from that control is narrated here: the receipt is
  // not local-only any more, so a library step's pill draws on this screen.
  it("draws the receipt for a library undo", async () => {
    const wrapper = await grid();
    const operations = useOperationStore();
    operations.showReceipt(
      operations.buildReceipt(
        {
          id: 10,
          created_at: "2026-07-29T12:00:00",
          op_type: "pictures.tags.add",
          target_count: 1,
          undoable: true,
          status: "applied",
          summary: "Added tag 'portrait'",
        },
        "undone",
      ),
    );
    await wrapper.vm.$nextTick();
    expect(wrapper.find(".receipt").exists()).toBe(true);
  });

  // The toggle's tooltip is its accessible name, and the rail on this screen
  // is the workflow inspector, not the stats sidebar it is everywhere else.
  // A fixed name: open or shut is said by `aria-pressed`, not by Show/Hide.
  it("names the rail it actually opens here", async () => {
    const wrapper = await grid();
    const stats = wrapper.find(".wfv-toolbar .tb-stats-btn");
    expect(stats.attributes("aria-label")).toBe("Inspector");
    expect(stats.attributes("aria-pressed")).toBe("true");
    useSidebarStore().workflowInspectorOpen = false;
    await wrapper.vm.$nextTick();
    expect(stats.attributes("aria-label")).toBe("Inspector");
    expect(stats.attributes("aria-pressed")).toBe("false");
  });

  // The emit above is only half of it: App.vue has to listen, and nothing else
  // in this suite fails if that binding is deleted. Asserted against the source
  // because App.vue needs a mount harness this suite does not have - the same
  // `readFileSync` shape `Toolbar.test.js` uses for its bar recipe.
  it("is listened to by App.vue, which owns the Settings dialog", async () => {
    const { readFileSync } = await import("node:fs");
    const app = readFileSync(`${process.cwd()}/src/App.vue`, "utf8");
    const tag = app.slice(
      app.indexOf("<WorkflowsView"),
      app.indexOf(">", app.indexOf("<WorkflowsView")),
    );
    expect(tag).toContain('@open-settings="openSettingsDialog"');
  });

  // Nothing contends for this rail any more. The run panel that used to
  // outrank it became a popup in v1.12 F5 (#1407) - mounted in App.vue over
  // everything rather than in the rail - so `/workflows` is the one branch
  // left ahead of the stats panel, and a second one reappearing here would
  // mean the rail could open on the wrong thing again. Source-asserted for
  // the reason above.
  it("gives the rail to the Workflow tab, with nothing contending", async () => {
    const { readFileSync } = await import("node:fs");
    const app = readFileSync(`${process.cwd()}/src/App.vue`, "utf8");
    expect(app).not.toContain("WorkflowRunPanel");
    // The Templates tab's inspector (#2000) is the one other branch, and only
    // on this view while that tab is shown; the Workflow tab follows it.
    const rail = app.indexOf("<TemplateInspector");
    expect(rail).toBeGreaterThan(-1);
    expect(app.slice(rail, rail + 120)).toContain(
      'v-if="isWorkflowsView && workflowTemplatesStore.shown"',
    );
    const tab = app.indexOf('<WorkflowTab v-else-if="isWorkflowsView"');
    expect(tab).toBeGreaterThan(rail);
    // The stats panel is still the fallback, not a second branch above it.
    expect(app.slice(tab, tab + 200)).toContain("<StatsSidebar v-else");
  });
});

// ── Selection is visible ─────────────────────────────────────────────────
//
// `aria-selected` on the row was right all along; what was missing was
// anything a sighted reader could see, because the mark sat on the cell under
// an opaque card. These assert the PAINTED class, on both sides of the panel
// boundary, since a mixed selection has to read as one thing.
describe("the selection mark", () => {
  const markedKeys = (wrapper) =>
    wrapper
      .findAll(".wf-card--selected")
      .map((el) => el.element.closest("[data-key]")?.dataset.key);

  it("marks a selected grid card", async () => {
    const wrapper = await grid();

    await wrapper.find('[data-key="c"]').trigger("click");

    expect(useWorkflowsStore().selectedKeys).toEqual(["c"]);
    expect(markedKeys(wrapper)).toEqual(["c"]);
  });

  it("marks nothing when nothing is selected", async () => {
    const wrapper = await grid();
    expect(wrapper.findAll(".wf-card--selected")).toHaveLength(0);
  });
});

// The Filters panel's three surfaces on the screen itself (F7). The panel's
// own rules are in `WorkflowFilterMenu.test.js`; what is asserted here is that
// the chip strip, the button's badge and the subtitle all read the SAME list,
// so none of them can go on describing a filter another one has dropped.
describe("WorkflowsView filters", () => {
  const filterButton = (wrapper) =>
    wrapper.findAll(".wfv-toolbar button").find((b) => b.text().includes("Filter"));

  it("has no chips, no badge and no withheld counts on a clean grid", async () => {
    const wrapper = await grid();
    expect(wrapper.find(".filter-strip").exists()).toBe(false);
    expect(filterButton(wrapper).find(".bar-filter-badge").exists()).toBe(
      false,
    );
  });

  it("draws one chip and one badge per filter that is on", async () => {
    const wrapper = await grid();
    useWorkflowsStore().setFilters({ type: "upscale", ghosts: true });
    await flush();

    expect(filterButton(wrapper).find(".bar-filter-badge").text()).toBe("2");
    expect(wrapper.findAll(".filter-chip")).toHaveLength(2);
  });

  it("filters by origin: each option keeps only its own cards", async () => {
    listWorkflowCards.mockResolvedValue({
      cards: [
        card("a", { origin_category: "comfyui" }),
        card("b", { origin_category: "pictures" }),
        card("c", { origin_category: "own" }),
        card("d", { origin_category: "comfyui" }),
      ],
      one_offs: 0,
      hidden: 0,
    });
    const wrapper = await grid();
    const store = useWorkflowsStore();
    const keys = () =>
      wrapper.findAll(".wfv-row").map((row) => row.attributes("data-key"));
    expect(keys()).toHaveLength(4);

    for (const [origin, expected] of [
      ["comfyui", ["a", "d"]],
      ["pictures", ["b"]],
      ["own", ["c"]],
    ]) {
      store.setFilters({ origin });
      await flush();
      expect([...keys()].sort()).toEqual(expected);
      expect(wrapper.find(".filter-chip").text()).toContain(
        { comfyui: "ComfyUI", pictures: "From pictures", own: "Our own" }[
          origin
        ],
      );
    }
    // All: back to every card, no chip.
    store.setFilters({ origin: null });
    await flush();
    expect(keys()).toHaveLength(4);
    expect(wrapper.find(".filter-chip").exists()).toBe(false);
  });

  it("says so when the filters leave nothing, rather than showing first-run help", async () => {
    const wrapper = await grid();
    useWorkflowsStore().setFilters({ minRating: 5 });
    await flush();

    expect(wrapper.findAll(".wfv-row")).toHaveLength(0);
    expect(wrapper.find(".wfv-empty").exists()).toBe(false);
    expect(wrapper.text()).toContain("No workflow matches these filters");

    await wrapper.find(".wfv-note-clear").trigger("click");
    await flush();
    expect(wrapper.findAll(".wfv-row")).toHaveLength(6);
  });
});

// ── The toolbar (#2165): sort, filter, chips, search, the rail ───────────
describe("the browse toolbar", () => {
  const searchInput = (wrapper) => wrapper.find(".wfv-search input");

  it("has no title, source switch, Add or name field: those are the sidebar's", async () => {
    const wrapper = await grid();
    const bar = wrapper.find(".wfv-toolbar");
    expect(bar.find(".wfv-title").exists()).toBe(false);
    expect(bar.text()).not.toContain("Workflows");
    expect(wrapper.find('[data-testid="wfv-tab-mine"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="wfv-tab-templates"]').exists()).toBe(false);
    expect(
      bar.findAll("button").some((b) => b.text().includes("Add")),
    ).toBe(false);
    expect(bar.find(".wfv-name-bar").exists()).toBe(false);
  });

  it("puts the active filters on their own row under the bar, not in it", async () => {
    const wrapper = await grid();
    useWorkflowsStore().setFilters({ type: "upscale" });
    await flush();
    expect(wrapper.find(".wfv-toolbar .filter-strip").exists()).toBe(false);
    const strip = wrapper.find(".wfv > .filter-strip");
    expect(strip.exists()).toBe(true);
    expect(strip.find(".filter-chip").exists()).toBe(true);
    // Straight after the bar, above the grid.
    expect(strip.element.previousElementSibling.classList).toContain(
      "wfv-toolbar",
    );
  });

  it("Search is bound to the workflow name filter, and types into it", async () => {
    const wrapper = await grid();
    const input = searchInput(wrapper);
    expect(input.attributes("placeholder")).toBe("Search");
    expect(input.attributes("aria-label")).toBe("Search workflows by name");
    expect(wrapper.find(".wfv-search-key").text()).toBe("F");

    await input.setValue("upscale");
    expect(useWorkflowsStore().filters.name).toBe("upscale");
    expect(useWorkflowTemplatesStore().filters.name).toBe("");
    // The same text the Filters menu's field edits: one store value.
    expect(input.element.value).toBe("upscale");
  });

  it("Search is bound to the templates name filter while Templates is shown", async () => {
    listTemplates.mockResolvedValue({ reachable: true, templates: [] });
    const wrapper = await grid();
    await showTemplates();
    const input = searchInput(wrapper);
    expect(input.attributes("aria-label")).toBe(
      "Search templates by title, tag or model",
    );

    await input.setValue("ready");
    expect(useWorkflowTemplatesStore().filters.name).toBe("ready");
    expect(useWorkflowsStore().filters.name).toBe("");
  });

  it("F focuses the Search field", async () => {
    const wrapper = await grid();
    expect(document.activeElement).not.toBe(searchInput(wrapper).element);
    useSearchStore().requestSearchFocus();
    await flush();
    expect(document.activeElement).toBe(searchInput(wrapper).element);
  });

  it("the sidebar's Add workflow opens the workflow file picker", async () => {
    const wrapper = await grid();
    const picker = wrapper.find('input[accept=".json,application/json"]').element;
    const click = vi.spyOn(picker, "click").mockImplementation(() => {});
    const store = useWorkflowsStore();

    store.requestAdd();
    await flush();
    expect(click).toHaveBeenCalledTimes(1);

    store.requestAdd();
    await flush();
    expect(click).toHaveBeenCalledTimes(2);
  });

  it("the Search field shrinks, and the bar is the same height it was", async () => {
    // jsdom has no layout: this pins the rule that lets the field give way,
    // which is what keeps the bar from overflowing at a narrow width.
    const { readFileSync } = await import("node:fs");
    const source = readFileSync(
      `${process.cwd()}/src/components/views/WorkflowsView.vue`,
      "utf8",
    );
    expect(source).toMatch(/\.wfv-search \{[^}]*flex: 0 1 260px;[^}]*min-width: 96px;/);
    expect(source).toMatch(/\.wfv-toolbar \{[^}]*height: var\(--toolbar-height\);/);
  });
});

// ── A narrow bar (#2629): Sort folds into the ⋯ ──────────────────────────
describe("the browse toolbar when narrow", () => {
  const overflow = (wrapper) => wrapper.find('[data-testid="wfv-overflow"]');
  async function openOverflow(wrapper) {
    await overflow(wrapper).find("button").trigger("click");
    await flush();
  }
  const sortRows = (wrapper) =>
    wrapper.findAll('[data-testid="wfv-overflow-sort"]');
  const directionRows = (wrapper) =>
    wrapper.findAll('[data-testid="wfv-overflow-direction"]');
  // A row's words, without its glyphs' ligature names.
  const words = (rows) => rows.map((r) => r.find(".ctx-label-text").text());

  // jsdom has no container queries, so the ladder is pinned in the source:
  // each rung's rule inside the `wfvbar` query that is meant to carry it.
  function rung(source, width) {
    const at = source.indexOf(`@container wfvbar (max-width: ${width}px) {`);
    expect(at).toBeGreaterThan(-1);
    // A rung's block ends at the first line that closes it at column 0.
    const rest = source.slice(at);
    return rest.slice(0, rest.search(/\r?\n\}\r?\n/));
  }

  it("folds in steps, and the app-wide tail is in none of them", async () => {
    const { readFileSync } = await import("node:fs");
    const source = readFileSync(
      `${process.cwd()}/src/components/views/WorkflowsView.vue`,
      "utf8",
    );
    // The bar is the container the rungs query.
    expect(source).toMatch(
      /\.wfv-toolbar \{[^}]*container-name: wfvbar[^;]*;/,
    );
    // Above the fold the ⋯ is not drawn.
    expect(source).toMatch(/\.wfv-toolbar \.wfv-overflow \{\s*display: none;/);

    // The chips are not a rung: they have their own row, so no width hides
    // them.
    expect(source).not.toContain("@container wfvbar (max-width: 960px)");
    expect(source).not.toMatch(/\.wfv-strip \{\s*display: none;/);

    const sort = rung(source, 700);
    expect(sort).toMatch(/\.wfv-sort \{\s*display: none;/);
    expect(sort).toMatch(/\.wfv-overflow \{\s*display: flex;/);

    const filter = rung(source, 480);
    expect(filter).toMatch(/\.wfv-filter-label \{\s*display: none;/);

    for (const block of [sort, filter]) {
      expect(block).not.toMatch(/wfv-bar-tail|tb-stats-btn|wfv-search/);
    }
  });

  it("the Filter button keeps its name and count when its word drops", async () => {
    const wrapper = await grid();
    const filter = () =>
      wrapper.findAll(".wfv-toolbar button").find((b) => b.text().includes("Filter"));
    expect(filter().attributes("aria-label")).toBe("Filter");
    useWorkflowsStore().setFilters({ type: "upscale" });
    await flush();
    expect(filter().attributes("aria-label")).toBe("1 Filter");
    // The word is its own element, which is what the last rung hides.
    expect(filter().find(".wfv-filter-label").text()).toBe("Filter");
  });

  it("the ⋯ rows set the workflow sort key and its direction", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    await openOverflow(wrapper);
    expect(words(sortRows(wrapper))).toEqual([
      "Your ratings",
      "Recently used",
      "Recently changed",
      "Recently created",
      "Picture count",
      "Name",
    ]);
    const checked = () =>
      sortRows(wrapper).filter((r) => r.attributes("aria-checked") === "true");
    expect(words(checked())).toEqual(["Your ratings"]);

    await sortRows(wrapper)
      .find((r) => r.find(".ctx-label-text").text() === "Name")
      .trigger("click");
    await flush();
    expect(store.sortKey).toBe("name");
    // A row closes the menu, as a pick from any menu does.
    expect(sortRows(wrapper)).toHaveLength(0);

    await openOverflow(wrapper);
    // The direction rows speak the key's own words, the current one checked.
    expect(words(directionRows(wrapper))).toEqual([
      "A to Z",
      "Z to A",
    ]);
    expect(store.sortDirection).toBe("asc");
    expect(directionRows(wrapper)[0].attributes("aria-checked")).toBe("true");
    // Picking the direction already in force changes nothing.
    await directionRows(wrapper)[0].trigger("click");
    await flush();
    expect(store.sortDirection).toBe("asc");

    await openOverflow(wrapper);
    await directionRows(wrapper)[1].trigger("click");
    await flush();
    expect(store.sortDirection).toBe("desc");
  });

  it("the ⋯ opens with focus on the current sort, and the arrows move between rows", async () => {
    const wrapper = await grid();
    await openOverflow(wrapper);
    const current = () => document.activeElement;
    // "Your ratings" is the store's default key.
    expect(current().getAttribute("aria-checked")).toBe("true");
    expect(current().textContent).toContain("Your ratings");

    const panel = wrapper.find('[data-testid="wfv-overflow"] .tbo-panel');
    await panel.trigger("keydown", { key: "ArrowDown" });
    expect(current().textContent).toContain("Recently used");
    await panel.trigger("keydown", { key: "ArrowUp" });
    await panel.trigger("keydown", { key: "ArrowUp" });
    // Up from the first row wraps to the last: Favourites first.
    expect(current().dataset.testid).toBe("wfv-overflow-favourites");
    await panel.trigger("keydown", { key: "Home" });
    expect(current().textContent).toContain("Your ratings");
    // The heading names its rows and is no row itself.
    const group = panel.find('[role="group"]');
    expect(
      wrapper.find(`#${group.attributes("aria-labelledby")}`).text(),
    ).toBe("Sort by");
    expect(group.findAll('[role="menuitemradio"]')).toHaveLength(6);
  });

  it("the ⋯ carries Mine's Favourites first, and Templates has none", async () => {
    listTemplates.mockResolvedValue({ reachable: true, templates: [] });
    const wrapper = await grid();
    const store = useWorkflowsStore();
    const favourites = () =>
      wrapper.find('[data-testid="wfv-overflow-favourites"]');
    const before = store.favouritesLead;
    await openOverflow(wrapper);
    expect(favourites().attributes("aria-checked")).toBe(String(before));
    await favourites().trigger("click");
    await flush();
    expect(store.favouritesLead).toBe(!before);

    await showTemplates();
    await openOverflow(wrapper);
    expect(sortRows(wrapper).length).toBeGreaterThan(0);
    expect(favourites().exists()).toBe(false);
  });

  it("while Templates is shown the ⋯ sorts the templates", async () => {
    listTemplates.mockResolvedValue({ reachable: true, templates: [] });
    const wrapper = await grid();
    await showTemplates();
    const templates = useWorkflowTemplatesStore();
    const mineKey = useWorkflowsStore().sortKey;
    await openOverflow(wrapper);
    expect(words(sortRows(wrapper))).toEqual([
      "Readiness",
      "Most used",
      "Newest",
      "Name",
      "Model size",
    ]);
    await sortRows(wrapper)
      .find((r) => r.find(".ctx-label-text").text() === "Model size")
      .trigger("click");
    await flush();
    expect(templates.sortKey).toBe("size");
    expect(useWorkflowsStore().sortKey).toBe(mineKey);

    await openOverflow(wrapper);
    expect(words(directionRows(wrapper))).toEqual([
      "Smallest first",
      "Largest first",
    ]);
    await directionRows(wrapper)[1].trigger("click");
    await flush();
    expect(templates.sortDirection).toBe("desc");
  });
});

// ── Opening a picture is a MENU verb, never a click (#1455) ──────────────
describe("a cover tile", () => {
  const WITH_COVERS = [
    card("p", {
      rank: 9,
      picture_count: 2,
      covers: [
        { url: "/pictures/thumbnails/11.webp", picture_id: 11 },
        { url: "/pictures/thumbnails/22.webp", picture_id: 22 },
      ],
    }),
  ];

  async function coverGrid() {
    listWorkflowCards.mockResolvedValue({
      cards: WITH_COVERS,
      one_offs: 0,
      hidden: 0,
    });
    return grid();
  }

  it("is not a control: clicking one selects the card, as it always did", async () => {
    const wrapper = await coverGrid();
    const tiles = wrapper.findAll('.wfv-row[data-key="p"] .wf-card__pic');
    expect(tiles.length).toBeGreaterThan(0);
    // No button, no tabstop, nothing drawn over the picture. A cover tile was
    // briefly all three and it cost the card its ordinary click.
    for (const tile of tiles) {
      expect(tile.element.tagName).toBe("SPAN");
      expect(tile.attributes("tabindex")).toBeUndefined();
    }
    expect(wrapper.find(".wf-card__open").exists()).toBe(false);

    await tiles[1].trigger("click");
    expect(useWorkflowsStore().selectedKeys).toEqual(["p"]);
    expect(push).not.toHaveBeenCalled();
  });

  it("carries its picture's identity, which only a right-click reads", async () => {
    const wrapper = await coverGrid();
    const tiles = wrapper.findAll('.wfv-row[data-key="p"] .wf-card__pic');
    expect(tiles[1].attributes("data-picture-id")).toBe("22");
    expect(tiles[1].attributes("data-picture-index")).toBe("2");
    expect(tiles[1].attributes("data-picture-total")).toBe("2");
  });
});

// ── The card menu (#1455) ─────────────────────────────────────────────────
describe("right-clicking a card", () => {
  const menuLabels = (wrapper) =>
    wrapper
      .findAll(".wf-menu .ctx-item")
      .map((el) => el.find(".ctx-label-text").text());

  it("selects an unselected card, and leaves a selection it is part of alone", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();

    await wrapper
      .find('.wfv-row[data-key="c"]')
      .trigger("contextmenu", { clientX: 10, clientY: 20 });
    expect(store.selectedKeys).toEqual(["c"]);

    // Select three, then right-click one of them: the other two must survive,
    // or the commonest gesture in a bulk edit silently drops them.
    store.selectRange(["a", "c", "d"]);
    await wrapper
      .find('.wfv-row[data-key="d"]')
      .trigger("contextmenu", { clientX: 10, clientY: 20 });
    expect(store.selectedKeys).toEqual(["a", "c", "d"]);
  });

  it("the ContextMenu key opens the card menu, where it used to open ⓘ", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    // Nothing is open before the key: the menu stub only renders its content
    // once `modelValue` is set, so an always-open stub would make this pass
    // vacuously.
    expect(menuLabels(wrapper)).toHaveLength(0);

    await wrapper.find(".wfv-grid").trigger("keydown", { key: "ContextMenu" });
    await flush();

    expect(store.selectedKeys).toEqual(["a"]);
    expect(menuLabels(wrapper)).toContain("Run…");
  });
});

// ── Two verbs whose consequences outlive the click (#1455) ────────────────
describe("the verbs the bar fires", () => {
  const bar = (wrapper) =>
    wrapper.findComponent({ name: "WorkflowSelectionBar" });

  it("Run opens the popup on the selected workflow, by id", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    store.select("b");

    await bar(wrapper).vm.$emit("run");
    await flush();
    expect(useRunDialogStore().source).toMatchObject({
      kind: "card",
      workflowId: "b",
    });
    expect(useRunDialogStore().source.workflowKey).toBeUndefined();
  });

  it("Open in ComfyUI opens the selected workflow, adapted or original", async () => {
    getPixlstashNode.mockResolvedValue({ can_open_workflows: true });
    useFilterStore().comfyuiUrl = "http://127.0.0.1:8188/";
    const wrapper = await grid();
    useWorkflowsStore().select("b");
    const opened = vi.spyOn(window, "open").mockReturnValue(null);
    try {
      await bar(wrapper).vm.$emit("open-comfyui", false);
      await bar(wrapper).vm.$emit("open-comfyui", true);
      const [adapted, original] = opened.mock.calls.map(
        ([url]) => new URL(url).searchParams,
      );
      expect(adapted.get("pixlstash_workflow")).toBe("b");
      expect(adapted.has("pixlstash_original")).toBe(false);
      expect(original.get("pixlstash_workflow")).toBe("b");
      expect(original.get("pixlstash_original")).toBe("1");
    } finally {
      opened.mockRestore();
    }
  });

  it("Delete asks first, and deletes nothing when the answer is no", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    store.cards = [card("a", { imported: true, manual: true })];
    store.selectRange(["a"]);

    const ask = vi.spyOn(window, "confirm").mockReturnValue(false);
    await bar(wrapper).vm.$emit("delete");
    await flush();
    expect(ask).toHaveBeenCalled();
    expect(deleteWorkflow).not.toHaveBeenCalled();

    // And with a yes it goes through, so the refusal above is the ANSWER
    // being no rather than the verb being unwired.
    ask.mockReturnValue(true);
    deleteWorkflow.mockResolvedValue({ deleted: "a" });
    await bar(wrapper).vm.$emit("delete");
    await flush();
    expect(deleteWorkflow).toHaveBeenCalledWith("a");
    // It says the pictures stay, where they go, and what becomes of recipes.
    const asked = ask.mock.calls.at(-1)[0];
    expect(asked).toContain("pictures stay");
    expect(asked).toContain("automatic workflow");
    expect(asked).toContain("Unfiled recipes");
    expect(wrapper.find('[role="status"]').text()).toBe("Workflow deleted");

    // A workflow that saves video is told its videos stay.
    store.cards = [card("v", { manual: true, type: "video" })];
    store.selectRange(["v"]);
    await bar(wrapper).vm.$emit("delete");
    await flush();
    expect(ask.mock.calls.at(-1)[0]).toContain("The videos stay");
    ask.mockRestore();
  });

  it("the Delete key asks the same question, and only of a manual workflow", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    store.cards = [card("a"), card("b", { imported: true, manual: true })];
    await flush();
    const ask = vi.spyOn(window, "confirm").mockReturnValue(true);
    deleteWorkflow.mockResolvedValue({ deleted: "b" });

    // Nothing selected: the key acts on the selection, so it does nothing,
    // not even select the cursor card.
    await wrapper.find(".wfv-grid").trigger("keydown", { key: "Delete" });
    await flush();
    expect(ask).not.toHaveBeenCalled();
    expect(store.selectedKeys).toEqual([]);

    // An automatic card: the menu row is disabled, so the key does nothing.
    store.select("a");
    await wrapper.find(".wfv-grid").trigger("keydown", { key: "Delete" });
    await flush();
    expect(ask).not.toHaveBeenCalled();

    // A held key repeats; one press, one dialog.
    store.select("b");
    await wrapper
      .find(".wfv-grid")
      .trigger("keydown", { key: "Delete", repeat: true });
    await flush();
    expect(ask).not.toHaveBeenCalled();

    await wrapper.find(".wfv-grid").trigger("keydown", { key: "Delete" });
    await flush();
    expect(ask).toHaveBeenCalledTimes(1);
    expect(deleteWorkflow).toHaveBeenCalledWith("b");
    ask.mockRestore();
  });

  it("the Delete key works from the background too, after Ctrl+A", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    store.cards = [card("b", { imported: true, manual: true })];
    await flush();
    const ask = vi.spyOn(window, "confirm").mockReturnValue(false);
    const scroller = wrapper.find(".wfv-scroll");

    await scroller.trigger("keydown", { key: "a", ctrlKey: true });
    await scroller.trigger("keydown", { key: "Delete" });
    await flush();
    expect(ask).toHaveBeenCalledTimes(1);
    ask.mockRestore();
  });

  it("the menu's Delete… row teaches the key", async () => {
    const wrapper = await grid();
    await wrapper.find(".wfv-grid").trigger("keydown", { key: "ContextMenu" });
    await flush();
    const row = wrapper
      .findAll(".wf-menu .ctx-item")
      .find((el) => el.find(".ctx-label-text").text() === "Delete…");
    expect(row.find(".ctx-shortcut").text()).toBe("Del");
  });

  it("Duplicate selects the new workflow and puts the cursor on it", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    store.select("a");
    duplicateWorkflow.mockResolvedValue({ name: "a (2)", workflow_id: "e" });

    await bar(wrapper).vm.$emit("duplicate");
    await flush();
    await flush();
    expect(duplicateWorkflow).toHaveBeenCalledWith("a");
    expect(store.selectedKeys).toEqual(["e"]);
    expect(cursorKey(wrapper)).toBe("e");
    // Said as the verb is named (rule 9 of #1846).
    const { useNoticeStore } = await import("../../stores/useNoticeStore");
    expect(useNoticeStore().notices.at(-1).text).toBe("Duplicated as a (2).");
  });

  it("Convert to Inpainting selects the new workflow and says so", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    store.select("a");
    inpaintCopyWorkflow.mockResolvedValue({ name: "a (inpaint)", workflow_id: "e" });

    await bar(wrapper).vm.$emit("inpaint-copy");
    await flush();
    await flush();
    expect(inpaintCopyWorkflow).toHaveBeenCalledWith("a");
    expect(store.selectedKeys).toEqual(["e"]);
    const { useNoticeStore } = await import("../../stores/useNoticeStore");
    expect(useNoticeStore().notices.at(-1).text).toBe("Converted as a (inpaint).");
  });

  it("Convert to Inpainting shows the server's reason when it refuses", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    store.select("a");
    const refusal = Object.assign(new Error("422"), {
      response: { status: 422, data: { detail: "This workflow loads 2 pictures." } },
    });
    inpaintCopyWorkflow.mockRejectedValue(refusal);

    await bar(wrapper).vm.$emit("inpaint-copy");
    await flush();
    await flush();
    expect(store.selectedKeys).toEqual(["a"]);
    expect(wrapper.find(".wfv-error").text()).toBe("This workflow loads 2 pictures.");
  });

  it("Choose thumbnail… uploads the picked image onto the one card", async () => {
    const wrapper = await grid();
    useWorkflowsStore().selectRange(["a"]);
    setWorkflowThumbnail.mockReset();
    setWorkflowThumbnail.mockResolvedValue({});
    const input = wrapper.find('input[accept="image/png,image/jpeg,image/webp"]');
    const opened = vi.spyOn(input.element, "click");

    await bar(wrapper).vm.$emit("set-thumbnail");
    expect(opened).toHaveBeenCalledTimes(1);
    const file = new File(["x"], "cover.png", { type: "image/png" });
    Object.defineProperty(input.element, "files", { value: [file] });
    await input.trigger("change");
    await flush();
    expect(setWorkflowThumbnail).toHaveBeenCalledWith("a", file);
    // Opened from code, so focus is handed back to the card, either way out.
    expect(cursorKey(wrapper)).toBe("a");
    expect(document.activeElement?.dataset.key).toBe("a");
    document.activeElement.blur();
    expect(document.activeElement).toBe(document.body);
    await bar(wrapper).vm.$emit("set-thumbnail");
    await input.trigger("cancel");
    await flush();
    expect(document.activeElement?.dataset.key).toBe("a");
  });

  it("the pin row's answer reaches the server as thumbnail_pinned", async () => {
    const wrapper = await grid();
    useWorkflowsStore().selectRange(["a"]);
    patchWorkflowCard.mockResolvedValue({});
    await bar(wrapper).vm.$emit("pin-thumbnail", false);
    await flush();
    expect(patchWorkflowCard).toHaveBeenLastCalledWith("a", {
      thumbnail_pinned: false,
    });
  });

  it("Rename opens on the current name and writes only a changed one", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    store.selectRange(["a"]);
    patchWorkflowCard.mockResolvedValue({});
    const rename = () =>
      wrapper.find(".app-dialog__footer button:last-child").trigger("click");

    await bar(wrapper).vm.$emit("rename");
    await flush();
    // Seeded with the card's name, which may be generated: pressing Rename
    // untouched must not freeze it into a stored one, so nothing is sent.
    const field = wrapper.find(".app-dialog input").element;
    expect(field.value).toBe("a");
    expect([field.selectionStart, field.selectionEnd]).toEqual([0, 1]);
    await rename();
    await flush();
    expect(patchWorkflowCard).not.toHaveBeenCalled();

    // Emptying the field is what clears the stored name.
    await bar(wrapper).vm.$emit("rename");
    await flush();
    await wrapper.find(".app-dialog input").setValue("");
    await rename();
    await flush();
    expect(patchWorkflowCard).toHaveBeenCalledWith("a", { name: null });

    await bar(wrapper).vm.$emit("rename");
    await flush();
    await wrapper.find(".app-dialog input").setValue("  Portrait pass  ");
    await rename();
    await flush();
    expect(patchWorkflowCard).toHaveBeenLastCalledWith("a", {
      name: "Portrait pass",
    });
  });
});

describe("Change model set… from the grid's menu", () => {
  const useSetRow = (wrapper) =>
    wrapper
      .findAll(".wf-menu .ctx-item")
      .find((el) => el.attributes("data-verb") === "use-set");

  it("asks the Workflow tab for its menu on that workflow, and opens the rail", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    const sidebar = useSidebarStore();
    sidebar.workflowInspectorOpen = false;
    // Not the first card, which is where the cursor starts.
    await wrapper
      .find('.wfv-row[data-key="b"]')
      .trigger("contextmenu", { clientX: 10, clientY: 20 });
    await flush();
    expect(useSetRow(wrapper).find(".ctx-label-text").text()).toBe("Change model set…");

    await useSetRow(wrapper).trigger("click");
    await flush();
    // The menu is the tab's own, in the rail: the request names the card,
    // and it would land on a closed rail without the second line.
    expect(store.useSetKey).toBe("b");
    expect(sidebar.workflowInspectorOpen).toBe(true);
  });

  it("asks for nothing with several workflows selected", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    store.selectRange(["a", "b"]);
    await wrapper
      .find('.wfv-row[data-key="b"]')
      .trigger("contextmenu", { clientX: 10, clientY: 20 });
    await flush();

    expect(useSetRow(wrapper).attributes("aria-disabled")).toBe("true");
    await useSetRow(wrapper).trigger("click");
    await flush();
    expect(store.useSetKey).toBe("");
  });
});

// ── What the UX review asked for (#1455) ──────────────────────────────────
describe("the keyboard can reach everything the pointer can", () => {
  const bar = (wrapper) =>
    wrapper.findComponent({ name: "WorkflowSelectionBar" });

  it("opens the cover picture from the menu, not only from the tile", async () => {
    listWorkflowCards.mockResolvedValue({
      cards: [
        card("p", {
          picture_count: 2,
          covers: [
            { url: "/a", picture_id: 7 },
            { url: "/b", picture_id: 8 },
          ],
        }),
      ],
      one_offs: 0,
      hidden: 0,
    });
    const wrapper = await grid();
    useWorkflowsStore().selectRange(["p"]);
    await flush();

    // The tiles are at `tabindex="-1"` — the grid owns Tab — so this row is
    // the ONLY way a keyboard reaches the new action (WCAG 2.1.1).
    await bar(wrapper).vm.$emit("open-cover");
    expect(push).toHaveBeenCalledWith({
      name: "all-pictures",
      query: { overlay: "7", from: "/workflows" },
    });
  });

  it("opens a picture the Recipes tab asks for, and clears the ask", async () => {
    await grid();
    const store = useWorkflowsStore();
    store.requestOpenPicture(55);
    await flush();
    expect(push).toHaveBeenCalledWith({
      name: "all-pictures",
      query: { overlay: "55", from: "/workflows" },
    });
    expect(store.pictureToOpen).toBe(null);
  });

  it("hands focus back to the cursor row when the menu closes", async () => {
    const wrapper = await grid();
    await wrapper.find(".wfv-grid").trigger("keydown", { key: "ContextMenu" });
    await flush();
    // A context menu's activator is a pair of coordinates, so Vuetify has
    // nothing to restore focus to and it lands on `document.body` — outside
    // the grid, with the cursor's row marked and the next arrow key dead.
    document.body.focus();

    bar(wrapper).vm.$emit("menu-closed");
    await flush();
    expect(document.activeElement.getAttribute("data-key")).toBe("a");
  });
});

describe("a bulk verb that half worked says so", () => {
  const bar = (wrapper) =>
    wrapper.findComponent({ name: "WorkflowSelectionBar" });

  it("names how many went rather than claiming none did", async () => {
    // This assertion moved here with the verb: it used to live on the rail's
    // own Hide button, which the pill now owns (#1455). Losing it would lose
    // the whole reason the loop runs to the end instead of throwing on the
    // first refusal.
    const wrapper = await grid();
    const store = useWorkflowsStore();
    store.selectRange(["a", "c"]);
    patchWorkflowCard
      .mockResolvedValueOnce({})
      .mockRejectedValueOnce(new Error("nope"));

    await bar(wrapper).vm.$emit("hide", false);
    await flush();

    expect(patchWorkflowCard).toHaveBeenCalledTimes(2);
    const { useNoticeStore } = await import("../../stores/useNoticeStore");
    expect(useNoticeStore().notices.at(-1).text).toContain("1 of 2");
  });

  it("refuses a second press while the first is still out", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    store.selectRange(["a", "c"]);
    let release;
    patchWorkflowCard.mockImplementation(
      () => new Promise((resolve) => (release = resolve)),
    );

    bar(wrapper).vm.$emit("hide", false);
    await flush();
    // A second press re-issues writes against state the first has already
    // changed; the 404s that come back are counted as refusals, so the
    // reader is told it FAILED right after it succeeded.
    bar(wrapper).vm.$emit("hide", false);
    await flush();
    expect(patchWorkflowCard).toHaveBeenCalledTimes(1);

    release({});
    await flush();
  });
});

// ── Right-click names the picture under the pointer ───────────────────────
describe("the card menu opens the picture you pointed at", () => {
  const WITH_THREE = [
    card("p", {
      rank: 9,
      picture_count: 3,
      covers: [
        { url: "/1", picture_id: 11 },
        { url: "/2", picture_id: 22 },
        { url: "/3", picture_id: 33 },
      ],
    }),
  ];

  async function threeGrid() {
    listWorkflowCards.mockResolvedValue({
      cards: WITH_THREE,
      one_offs: 0,
      hidden: 0,
    });
    return grid();
  }

  const openRow = (wrapper) =>
    wrapper
      .findAll('[data-testid="wf-verbs"] .ctx-item')
      .find((el) => el.attributes("data-verb") === "open-cover");

  it("names and opens the tile that was right-clicked", async () => {
    const wrapper = await threeGrid();
    const tiles = wrapper.findAll('.wfv-row[data-key="p"] .wf-card__pic');
    expect(tiles).toHaveLength(3);

    // Right-click the THIRD thumbnail. The press lands on the <img> inside
    // the button, which is why the lookup walks up with `closest`.
    await tiles[2].find("img").trigger("contextmenu", {
      clientX: 5,
      clientY: 6,
    });
    await flush();

    expect(openRow(wrapper).find(".ctx-label-text").text()).toBe(
      "Open picture 3 of 3",
    );
    await openRow(wrapper).trigger("click");
    expect(push).toHaveBeenCalledWith({
      name: "all-pictures",
      query: { overlay: "33", from: "/workflows" },
    });
  });

  it("names a video tile a video, even in a mixed selection", async () => {
    const wrapper = await threeGrid();
    const store = useWorkflowsStore();
    store.cards = [{ ...WITH_THREE[0], type: "video" }, card("a")];
    store.selectRange(["p", "a"]);
    await flush();

    const tiles = wrapper.findAll('.wfv-row[data-key="p"] .wf-card__pic');
    await tiles[1].find("img").trigger("contextmenu", {
      clientX: 5,
      clientY: 6,
    });
    await flush();

    // The selection as a whole is "pictures"; the tile is its own card's.
    expect(store.selectedKeys).toHaveLength(2);
    expect(openRow(wrapper).find(".ctx-label-text").text()).toBe(
      "Open video 2 of 3",
    );
  });

  it("falls back to the cover when the right-click missed a tile", async () => {
    const wrapper = await threeGrid();
    // The name row is part of the card and not a picture, so "this card's
    // picture" is the cover.
    await wrapper
      .find('.wfv-row[data-key="p"] .wf-card__name')
      .trigger("contextmenu", { clientX: 5, clientY: 6 });
    await flush();

    expect(openRow(wrapper).find(".ctx-label-text").text()).toBe(
      "Open cover picture",
    );
    await openRow(wrapper).trigger("click");
    expect(push).toHaveBeenCalledWith({
      name: "all-pictures",
      query: { overlay: "11", from: "/workflows" },
    });
  });
});

describe("Add…, a dropped file, and Unfiled recipes", () => {
  it("imports each file as a new workflow and opens the last one", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    importWorkflow.mockReset();
    importWorkflow.mockResolvedValue({
      status: "imported",
      name: "flow",
      matched: false,
      workflow_id: "d",
    });
    const input = wrapper.find(".wfv-file-input");
    const file = new File(['{"nodes": []}'], "flow.json", {
      type: "application/json",
    });
    Object.defineProperty(input.element, "files", {
      value: [file],
      configurable: true,
    });
    await input.trigger("change");
    await flush();
    await flush();

    // Only the name and the file: there is no overwrite or keep-both any more.
    expect(importWorkflow).toHaveBeenCalledWith({
      name: "flow",
      workflow: { nodes: [] },
    });
    expect(store.selectedKeys).toEqual(["d"]);
    expect(cursorKey(wrapper)).toBe("d");
    expect(wrapper.find('[role="status"]').text()).toBe("Added flow");
  });

  it("announces how many workflows a multi-file add brought in", async () => {
    const wrapper = await grid();
    importWorkflow.mockReset();
    importWorkflow.mockResolvedValue({ name: "flow", workflow_id: "d" });
    const input = wrapper.find(".wfv-file-input");
    const files = ["a.json", "b.json"].map(
      (name) => new File(['{"nodes": []}'], name, { type: "application/json" }),
    );
    Object.defineProperty(input.element, "files", {
      value: files,
      configurable: true,
    });
    await input.trigger("change");
    await flush();
    await flush();
    expect(wrapper.find('[role="status"]').text()).toBe("Added 2 workflows");
  });

  it("adds a .json dropped on the view the way Add… does, and leaves the rest", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    importWorkflow.mockReset();
    importWorkflow.mockResolvedValue({ name: "flow", workflow_id: "d" });
    const files = [
      new File(['{"nodes": []}'], "flow.JSON", { type: "application/json" }),
      new File(["x"], "holiday.jpg", { type: "image/jpeg" }),
    ];
    const dataTransfer = { files, types: ["Files"], dropEffect: "none" };
    const card = wrapper.find(".wfv-row");
    await card.trigger("dragenter", { dataTransfer });
    expect(wrapper.find(".wfv").classes()).toContain("wfv--drop");
    await card.trigger("drop", { dataTransfer });
    await flush();
    await flush();

    expect(wrapper.find(".wfv").classes()).not.toContain("wfv--drop");
    // The picture is the window-wide importer's, never posted as a workflow.
    expect(importWorkflow).toHaveBeenCalledTimes(1);
    expect(importWorkflow).toHaveBeenCalledWith({
      name: "flow",
      workflow: { nodes: [] },
    });
    expect(store.selectedKeys).toEqual(["d"]);
    expect(wrapper.find('[role="status"]').text()).toBe("Added flow");
  });

  /** A rejection as axios hands over the server's "already here" 409. */
  function alreadyHere(workflowId, name, hidden = false) {
    return Object.assign(new Error("Request failed with status code 409"), {
      response: {
        status: 409,
        data: {
          detail: {
            code: "workflow_exists",
            message: `This workflow is already here as ${name}.`,
            workflow_id: workflowId,
            name,
            hidden,
          },
        },
      },
    });
  }

  async function chooseFiles(wrapper, names) {
    const input = wrapper.find(".wfv-file-input");
    Object.defineProperty(input.element, "files", {
      value: names.map(
        (name) =>
          new File(['{"nodes": []}'], name, { type: "application/json" }),
      ),
      configurable: true,
    });
    await input.trigger("change");
    await flush();
    await flush();
  }

  it("lands on the workflow a refused file already is, and names it", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    importWorkflow.mockReset();
    importWorkflow.mockRejectedValue(alreadyHere("c", "Card c"));
    await chooseFiles(wrapper, ["flow.json"]);

    expect(store.selectedKeys).toEqual(["c"]);
    expect(cursorKey(wrapper)).toBe("c");
    expect(store.error).toBe("");
    const note = wrapper.find('[data-testid="wfv-already-here"]');
    expect(note.text()).toContain(
      "flow.json is already here as Card c, so it was not added again.",
    );
    expect(wrapper.find('[role="status"]').text()).toBe(
      "flow.json is already here as Card c",
    );
    // The card it is pulses; no other does.
    const pulsing = wrapper.findAll(".wfv-cell--pulse");
    expect(pulsing).toHaveLength(1);
    expect(pulsing[0].element.closest(".wfv-row").dataset.key).toBe("c");
    await note.findAll("button").at(-1).trigger("click");
    expect(wrapper.find('[data-testid="wfv-already-here"]').exists()).toBe(false);
  });

  it("adds the new files of a drop and names the ones already here", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    importWorkflow.mockReset();
    importWorkflow
      .mockResolvedValueOnce({ name: "a", workflow_id: "a" })
      .mockRejectedValueOnce(alreadyHere("c", "Card c"))
      .mockResolvedValueOnce({ name: "b", workflow_id: "b" });
    await chooseFiles(wrapper, ["a.json", "dup.json", "b.json"]);

    // On the last NEW card, with the duplicate still pointed at.
    expect(store.selectedKeys).toEqual(["b"]);
    expect(wrapper.find('[role="status"]').text()).toBe(
      "Added 2 workflows; 1 is already here as Card c",
    );
    expect(
      wrapper.find(".wfv-cell--pulse").element.closest(".wfv-row").dataset.key,
    ).toBe("c");
  });

  it("turns Show hidden on to reach a hidden workflow a file already is", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    importWorkflow.mockReset();
    importWorkflow.mockRejectedValue(alreadyHere("e", "Card e", true));
    await chooseFiles(wrapper, ["flow.json"]);

    expect(store.filters.showHidden).toBe(true);
    expect(listWorkflowCards).toHaveBeenLastCalledWith(
      expect.objectContaining({ includeHidden: true }),
    );
    expect(store.selectedKeys).toEqual(["e"]);
    expect(wrapper.find('[data-testid="wfv-already-here"]').text()).toContain(
      "It is hidden, so hidden workflows are shown now.",
    );
  });

  it("puts the wash out when the window importer claims the drop", async () => {
    const wrapper = await grid();
    const dataTransfer = { files: [], types: ["Files"] };
    await wrapper.find(".wfv-row").trigger("dragenter", { dataTransfer });
    expect(wrapper.find(".wfv").classes()).toContain("wfv--drop");
    // A model-only drop: stopped at the window, the view never sees it.
    const drop = new Event("drop");
    window.addEventListener("drop", (e) => e.stopPropagation(), {
      capture: true,
      once: true,
    });
    window.dispatchEvent(drop);
    await flush();
    expect(wrapper.find(".wfv").classes()).not.toContain("wfv--drop");
  });

  it("says nothing about a picture dropped on the view", async () => {
    const wrapper = await grid();
    const store = useWorkflowsStore();
    importWorkflow.mockReset();
    const files = [new File(["x"], "holiday.jpg", { type: "image/jpeg" })];
    await wrapper
      .find(".wfv-row")
      .trigger("drop", { dataTransfer: { files, types: ["Files"] } });
    await flush();
    // Not read as a workflow, so not reported as one that failed to add.
    expect(store.error).toBe("");
    expect(importWorkflow).not.toHaveBeenCalled();
  });

  it("is not a drop target for an in-app picture drag the desktop fills with files", async () => {
    const wrapper = await grid();
    const dataTransfer = { files: [], types: ["Files", "application/json"] };
    await wrapper.find(".wfv-row").trigger("dragenter", { dataTransfer });
    expect(wrapper.find(".wfv").classes()).not.toContain("wfv--drop");
  });

  it("is not a drop target for a drag that carries no files", async () => {
    const wrapper = await grid();
    importWorkflow.mockReset();
    const dataTransfer = { files: [], types: ["text/plain"] };
    await wrapper.find(".wfv-row").trigger("dragenter", { dataTransfer });
    expect(wrapper.find(".wfv").classes()).not.toContain("wfv--drop");
    await wrapper.find(".wfv-row").trigger("drop", { dataTransfer });
    await flush();
    expect(importWorkflow).not.toHaveBeenCalled();
  });

  it("lists the unfiled recipes below the grid, and nothing while there are none", async () => {
    const empty = await grid();
    expect(empty.find(".wfv-unfiled .wfrt-head").exists()).toBe(false);

    listUnfiledRecipes.mockResolvedValue([
      { id: 9, name: "Orphan", workflow_id: null, loras: [], overrides: {} },
    ]);
    const wrapper = await grid();
    expect(wrapper.find(".wfv-unfiled .wfrt-title").text()).toBe(
      "Unfiled recipes",
    );
    expect(wrapper.find(".wfv-unfiled .wfrt-name").text()).toBe("Orphan");
  });
});

it("names a card's shelf files for a model file dropped on it", async () => {
  // The window's drop handler reads them to put the file beside the
  // workflow's own models (useModelDropTarget). A slot the shelf does not hold
  // has no hash and names nothing.
  listWorkflowCards.mockResolvedValue({
    cards: [
      card("a", {
        models: [{ sha256: "a".repeat(64) }],
        loras: [{ sha256: "b".repeat(64) }, { sha256: null }],
      }),
    ],
    one_offs: 0,
    hidden: 0,
  });
  const wrapper = await grid(1008);
  expect(
    wrapper.find(".wfv-cell").attributes("data-model-drop-models"),
  ).toBe(`${"a".repeat(64)} ${"b".repeat(64)}`);
});

// #2000: the Templates tab beside Mine. The grid, the toolbar's controls and
// the right rail switch over; Mine is left exactly as it was.
describe("Mine | Templates", () => {
  const TEMPLATES = [
    {
      key: "default/ready",
      module: "default",
      name: "ready",
      source: "builtin",
      title: "Ready one",
      files: [{ name: "ae.safetensors", directory: "vae", present: true }],
    },
    {
      key: "default/api_x",
      module: "default",
      name: "api_x",
      source: "partner",
      title: "Partner one",
      files: [],
    },
  ];

  beforeEach(() => {
    listTemplates.mockReset();
    addTemplates.mockReset();
  });

  it("reads the templates only when the tab is first shown, and draws them", async () => {
    listTemplates.mockResolvedValue({
      comfyui_url: "http://127.0.0.1:8188",
      reachable: true,
      templates: TEMPLATES,
    });
    const wrapper = await grid();
    expect(listTemplates).not.toHaveBeenCalled();
    expect(useWorkflowTemplatesStore().shown).toBe(false);

    await showTemplates();

    expect(listTemplates).toHaveBeenCalledTimes(1);
    expect(wrapper.find(".wfv-grid").exists()).toBe(false);
    // The partner template is hidden by default, and the strip says so.
    const titles = wrapper
      .findAll('[data-testid="template-card"]')
      .map((card) => card.attributes("aria-label"));
    expect(titles).toEqual(["Ready one, ComfyUI template, Ready to run"]);
    expect(wrapper.text()).toContain("hidden (1)");
    expect(wrapper.find('[data-testid="wtp-source"]').attributes("aria-label")).toContain(
      "http://127.0.0.1:8188",
    );

    await showMine();
    expect(cardKeys(wrapper)).toEqual(["a", "b", "c", "d", "e", "f"]);
  });

  it("shows no filter chips or count over the not-set-up card", async () => {
    // With no ComfyUI saved the list read is the shipped copy, which the card
    // stands in for: "1 of 2" and "Partner API hidden (1)" would count
    // templates nobody can see.
    useFilterStore().comfyuiConfigured = false;
    listTemplates.mockResolvedValue({ reachable: false, templates: TEMPLATES });
    const wrapper = await grid();
    await showTemplates();
    await flush();
    expect(wrapper.find('[data-testid="wtp-not-set-up"]').exists()).toBe(true);
    expect(wrapper.text()).not.toContain("hidden (1)");
    expect(wrapper.text()).not.toContain("1 of 2");

    // Once one is saved the list is drawn, and its chips with it.
    useFilterStore().comfyuiConfigured = true;
    await flush();
    expect(wrapper.find('[data-testid="wtp-not-set-up"]').exists()).toBe(false);
    expect(wrapper.text()).toContain("hidden (1)");
  });

  it("shows Mine with the workflow a file dropped on Templates made", async () => {
    listTemplates.mockResolvedValue({ reachable: true, templates: [] });
    importWorkflow.mockReset();
    importWorkflow.mockResolvedValue({ name: "flow", workflow_id: "d" });
    const wrapper = await grid();
    await showTemplates();
    await flush();
    const files = [new File(['{"nodes": []}'], "flow.json", { type: "application/json" })];
    await wrapper.find(".wfv").trigger("drop", { dataTransfer: { files, types: ["Files"] } });
    await flush();
    await flush();

    expect(useWorkflowTemplatesStore().shown).toBe(false);
    expect(useWorkflowsStore().selectedKeys).toEqual(["d"]);
    expect(cursorKey(wrapper)).toBe("d");
  });

  it("says where the list comes from when ComfyUI does not answer", async () => {
    listTemplates.mockResolvedValue({
      comfyui_url: "http://127.0.0.1:8188",
      reachable: false,
      detail: "Nothing is answering for templates at http://127.0.0.1:8188.",
      templates: [],
    });
    const wrapper = await grid();
    await showTemplates();
    await flush();
    const empty = wrapper.find('[data-testid="wtp-unreachable"]');
    expect(empty.text()).toContain("Templates come from your ComfyUI");
    expect(empty.text()).toContain("Nothing is answering at http://127.0.0.1:8188");
    await empty.find("button").trigger("click");
    expect(wrapper.emitted("open-settings")).toEqual([["comfyui"]]);
  });

  it("lists the shipped templates when ComfyUI does not answer, and adds drafts", async () => {
    listTemplates.mockResolvedValue({
      comfyui_url: "http://127.0.0.1:8188",
      reachable: false,
      detail: "Nothing is answering for templates at http://127.0.0.1:8188.",
      templates: TEMPLATES,
    });
    addTemplates.mockResolvedValue({
      added: [{ module: "default", name: "ready", workflow_id: "c", draft: true }],
      failed: [],
    });
    const wrapper = await grid();
    await showTemplates();
    await flush();
    expect(wrapper.find('[data-testid="wtp-unreachable"]').exists()).toBe(false);
    // Partner templates are hidden by default, shipped or not.
    expect(wrapper.findAll('[data-testid="template-card"]').length).toBe(
      TEMPLATES.filter((t) => t.source !== "partner").length,
    );
    const source = wrapper.find('[data-testid="wtp-source"]');
    expect(source.attributes("aria-label")).toContain("PixlStash ships");
    expect(source.find(".wtp-link-off").text()).toContain("mdi-close-thick");
    expect(source.find(".wtp-link-dot").exists()).toBe(false);

    await wrapper.find('[data-testid="template-card"]').trigger("click");
    await flush();
    await wrapper.find('[data-testid="wtp-add"]').trigger("click");
    await flush();
    await flush();
    const { useNoticeStore } = await import("../../stores/useNoticeStore");
    expect(JSON.stringify(useNoticeStore().$state)).toContain(
      "It is a draft: once ComfyUI runs, Finish in ComfyUI makes it runnable.",
    );
  });

  it("words a shipped Add by its drafts only when every one is a draft", async () => {
    listTemplates.mockResolvedValue({
      comfyui_url: "http://127.0.0.1:8188",
      reachable: false,
      templates: TEMPLATES,
    });
    addTemplates.mockResolvedValue({
      added: [
        { module: "default", name: "ready", workflow_id: "c", draft: true },
        { module: "default", name: "other", workflow_id: "d", draft: false },
      ],
      failed: [],
    });
    const wrapper = await grid();
    await showTemplates();
    await flush();
    await wrapper.find('[data-testid="template-card"]').trigger("click");
    await flush();
    await wrapper.find('[data-testid="wtp-add"]').trigger("click");
    await flush();
    await flush();
    const { useNoticeStore } = await import("../../stores/useNoticeStore");
    const said = JSON.stringify(useNoticeStore().$state);
    expect(said).toContain("1 of them are drafts");
    expect(said).not.toContain("They are drafts");
  });

  it("adds the selection, then lands on Mine with what was made selected", async () => {
    listTemplates.mockResolvedValue({
      comfyui_url: "http://127.0.0.1:8188",
      reachable: true,
      templates: TEMPLATES,
    });
    addTemplates.mockResolvedValue({
      added: [{ module: "default", name: "ready", workflow_id: "c", draft: true }],
      failed: [],
    });
    const wrapper = await grid();
    await showTemplates();
    await flush();
    await wrapper.find('[data-testid="template-card"]').trigger("click");
    await flush();
    await wrapper.find('[data-testid="wtp-add"]').trigger("click");
    await flush();
    await flush();

    expect(addTemplates.mock.calls[0][0].map((t) => t.key)).toEqual([
      "default/ready",
    ]);
    expect(useWorkflowTemplatesStore().shown).toBe(false);
    expect(useWorkflowsStore().selectedKeys).toEqual(["c"]);
    const { useNoticeStore } = await import("../../stores/useNoticeStore");
    expect(JSON.stringify(useNoticeStore().$state)).toContain(
      "It is a draft: open it in ComfyUI and save it to finish it.",
    );
  });

  it("keeps what did not go in picked on Templates, to try again", async () => {
    listTemplates.mockResolvedValue({ reachable: true, templates: TEMPLATES });
    addTemplates.mockResolvedValue({
      added: [{ module: "default", name: "ready", workflow_id: "c", draft: false }],
      failed: [{ module: "default", name: "api_x", detail: "gone" }],
    });
    const wrapper = await grid();
    await showTemplates();
    await flush();
    const { useWorkflowTemplatesStore } = await import(
      "../../stores/useWorkflowTemplatesStore"
    );
    const templates = useWorkflowTemplatesStore();
    templates.selectRange(["default/ready", "default/api_x"]);
    await flush();
    await wrapper.find('[data-testid="wtp-add"]').trigger("click");
    await flush();
    await flush();
    expect(useWorkflowsStore().selectedKeys).toEqual(["c"]);
    expect(templates.selectedKeys).toEqual(["default/api_x"]);
  });

});

describe("favourites (#1578)", () => {
  it("reads the favourites when the grid mounts", async () => {
    await grid();
    expect(listFavourites).toHaveBeenCalled();
  });

  it("H favourites the focused card, and selects it first when it is not selected", async () => {
    const wrapper = await grid();
    await wrapper.find(".wfv-grid").trigger("keydown", { key: "h" });
    await flush();
    expect(setFavourites).toHaveBeenCalledWith("workflow", ["a"], true);
    expect(useWorkflowsStore().selectedKeys).toEqual(["a"]);
  });

  it("R runs the focused card, selecting it first, as the rail's Run… keycap says", async () => {
    const wrapper = await grid();
    const runDialog = useRunDialogStore();
    const openRun = vi.spyOn(runDialog, "openRun").mockImplementation(() => {});
    await wrapper.find(".wfv-grid").trigger("keydown", { key: "r" });
    await flush();
    expect(useWorkflowsStore().selectedKeys).toEqual(["a"]);
    expect(openRun).toHaveBeenCalledWith(
      expect.objectContaining({ kind: "card", workflowId: "a" }),
    );
  });

  it("R and H typed into Search are text, not Run or Favourite", async () => {
    const wrapper = await grid();
    const openRun = vi.spyOn(useRunDialogStore(), "openRun").mockImplementation(() => {});
    const input = wrapper.find(".wfv-search input");
    for (const key of ["r", "h"]) await input.trigger("keydown", { key });
    await flush();
    expect(openRun).not.toHaveBeenCalled();
    expect(setFavourites).not.toHaveBeenCalled();
    expect(useWorkflowsStore().selectedKeys).toEqual([]);
  });

  it("H on a card inside the selection favourites the whole selection", async () => {
    const wrapper = await grid();
    await wrapper.find('[data-key="c"]').trigger("click");
    await wrapper.find('[data-key="d"]').trigger("click", { ctrlKey: true });
    await wrapper.find(".wfv-grid").trigger("keydown", { key: "h" });
    await flush();
    expect(setFavourites).toHaveBeenCalledWith("workflow", ["c", "d"], true);
  });

  it("a click on the heart favourites its card without selecting it", async () => {
    const wrapper = await grid();
    // The vuetify stubs do not draw a Tooltip's activator, so the heart's own
    // button is not in this DOM; the card emits what the heart would, and the
    // heart's click is covered in WorkflowCard.test.js.
    wrapper
      .findAllComponents({ name: "WorkflowCard" })
      .find((card) => card.props("card").id === "b")
      .vm.$emit("toggle-favourite");
    await flush();
    expect(setFavourites).toHaveBeenCalledWith("workflow", ["b"], true);
    expect(useWorkflowsStore().selectedKeys).toEqual([]);
  });

  it("offers Favourites first in Sort on Mine only, since templates are not favourites", async () => {
    listTemplates.mockResolvedValue({ reachable: true, templates: [] });
    const wrapper = await grid();
    const box = () =>
      wrapper.findAll(".fm-check-label").filter((el) => el.text() === "Favourites first");
    wrapper.vm.sortMenuOpen = true;
    await flush();
    expect(box()).toHaveLength(1);
    await showTemplates();
    await flush();
    wrapper.vm.sortMenuOpen = true;
    await flush();
    // The menu is open on Templates too: its own sort keys are drawn.
    expect(wrapper.text()).toContain("Sort by");
    expect(box()).toHaveLength(0);
  });

  it("Favourites only narrows the grid to the favourites, in the sort's order", async () => {
    server.workflow = ["e", "b"];
    const wrapper = await grid();
    useWorkflowsStore().setFilters({ favouritesOnly: true });
    await flush();
    expect(cardKeys(wrapper)).toEqual(["b", "e"]);
  });

  it("under Favourites only, H on a selected favourite drops it from the selection", async () => {
    server.workflow = ["c", "d"];
    const wrapper = await grid();
    const store = useWorkflowsStore();
    store.setFilters({ favouritesOnly: true });
    await flush();
    await wrapper.find('[data-key="c"]').trigger("click");
    await wrapper.find('[data-key="d"]').trigger("click", { ctrlKey: true });
    expect(store.selectedKeys).toEqual(["c", "d"]);
    await wrapper.find(".wfv-grid").trigger("keydown", { key: "h" });
    await flush();
    expect(setFavourites).toHaveBeenCalledWith("workflow", ["c", "d"], false);
    expect(store.selectedKeys).toEqual([]);
  });
});

// Download missing models from the card menu: what each selected workflow's
// pre-flight marks downloadable, once each, and a word for the ones unchecked.
describe("Download missing models", () => {
  const bar = (wrapper) =>
    wrapper.findComponent({ name: "WorkflowSelectionBar" });
  const answer = (...files) => ({
    groups: [
      {
        reasons: [
          {
            code: "missing_models",
            models: files.map((file) => ({ file, downloadable: true })),
          },
        ],
      },
    ],
  });

  beforeEach(() => {
    preflightWorkflowRun.mockReset();
    startModelDownload.mockReset();
    startModelDownload.mockImplementation(async (file) => ({
      id: file,
      file,
      status: "running",
    }));
  });

  it("asks each selected workflow but a draft, and starts each file once", async () => {
    listWorkflowCards.mockResolvedValue({
      cards: [card("a"), card("c"), card("x", { manual: true, draft: true })],
      one_offs: 0,
      hidden: 0,
    });
    preflightWorkflowRun.mockImplementation(async ({ workflow_id }) =>
      workflow_id === "a"
        ? answer("vae.safetensors", "shared.safetensors")
        : answer("shared.safetensors"),
    );
    const wrapper = await grid();
    useWorkflowsStore().selectRange(["a", "c", "x"]);
    await flush();
    await bar(wrapper).vm.$emit("download-missing");
    await flush();
    expect(preflightWorkflowRun.mock.calls.map(([body]) => body.workflow_id)).toEqual([
      "a",
      "c",
    ]);
    expect(preflightWorkflowRun.mock.calls[0][1]).toEqual({ cached: true });
    expect(startModelDownload.mock.calls.map(([file]) => file)).toEqual([
      "vae.safetensors",
      "shared.safetensors",
    ]);
  });

  it("says how many it could not check, and one press runs once", async () => {
    let release;
    preflightWorkflowRun
      .mockImplementationOnce(
        () => new Promise((resolve) => (release = () => resolve(answer("m.safetensors")))),
      )
      .mockRejectedValueOnce(new Error("ComfyUI went away"));
    const wrapper = await grid();
    useWorkflowsStore().selectRange(["a", "c"]);
    await flush();
    await bar(wrapper).vm.$emit("download-missing");
    // A second press while the first is still asking does nothing.
    await bar(wrapper).vm.$emit("download-missing");
    release();
    await flush();
    await flush();
    expect(preflightWorkflowRun).toHaveBeenCalledTimes(2);
    expect(startModelDownload.mock.calls.map(([file]) => file)).toEqual([
      "m.safetensors",
    ]);
    const { useNoticeStore } = await import("../../stores/useNoticeStore");
    expect(useNoticeStore().notices.map((n) => n.text)).toContain(
      "Could not check what 1 of these 2 workflows are missing.",
    );
  });
});
