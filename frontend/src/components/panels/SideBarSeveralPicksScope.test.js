// Several people or sets picked with Ctrl-click ask for their pictures in the
// project they were picked in. The whole path runs: the sidebar's rows, the
// navigation, the URL it pushes read back as a reload does, and the query the
// grid, Select all, the export and "save as smart set" share.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";
import { computed, reactive, ref } from "vue";

const apiGet = vi.fn();
vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef } = await import("vue");
  return {
    apiClient: {
      get: (...args) => apiGet(...args),
      post: vi.fn(),
      patch: vi.fn(),
      put: vi.fn(),
      delete: vi.fn(),
    },
    onSessionReset: () => () => {},
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated: makeRef(true),
    isReadOnly: makeRef(false),
    sessionContext: makeRef(null),
    login: vi.fn(),
    logout: vi.fn(),
    newOperationBatchId: () => "cli-test",
    operationBatchHeaders: () => undefined,
    setRequestClientId: vi.fn(),
    notifySessionReset: vi.fn(),
    toBackendWebSocketUrl: () => "",
    API_BASE_URL: "/api/v1",
  };
});

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const push = vi.hoisted(() => vi.fn());
vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "all-pictures" }),
  useRouter: () => ({
    push,
    replace: vi.fn(),
    currentRoute: ref({ query: {} }),
  }),
}));

import SideBar from "./SideBar.vue";
import { useAppNavigation } from "../../composables/useAppNavigation";
import { useGridFetch } from "../../composables/useGridFetch";
import { useProjectStore } from "../../stores/useProjectStore";
import { useSelectionStore } from "../../stores/useSelectionStore";
import { useViewStore } from "../../stores/useViewStore";

const PROJECTS = [
  { id: 1, name: "One", image_count: 9 },
  { id: 2, name: "Two", image_count: 9 },
];
// `project_id` is what the server sends: the lowest of `project_ids`.
const PEOPLE = [
  { id: 5, name: "Ada", project_id: 1, project_ids: [1, 2] },
  { id: 6, name: "Bea", project_id: 1, project_ids: [1, 2] },
  { id: 7, name: "Cleo", project_id: 2, project_ids: [2] },
  { id: 8, name: "Dora", project_id: 1, project_ids: [1] },
  { id: 9, name: "Eve", project_id: null, project_ids: [] },
  { id: 10, name: "Finn", project_id: null, project_ids: [] },
];
const SETS = [
  { id: 15, name: "Autumn", project_id: 1, project_ids: [1, 2] },
  { id: 16, name: "Beach", project_id: 1, project_ids: [1, 2] },
  { id: 17, name: "City", project_id: 2, project_ids: [2] },
];
const FOLDERS = [
  ["One", "project", 1, 1],
  ["One/Ada", "character", 5, 1],
  ["One/Dora", "character", 8, 1],
  ["Two", "project", 2, 2],
  ["Two/Ada", "character", 5, 2],
  ["Two/Cleo", "character", 7, 2],
  ["Two/City", "set", 17, 2],
  ["Global", "global", null, null],
  ["Global/Eve", "character", 9, null],
  ["Global/Finn", "character", 10, null],
].map(([path, kind, entity_id, project_id]) => ({
  path,
  name: path.split("/").at(-1),
  kind,
  entity_id,
  project_id,
  count: 1,
}));

function respond(url) {
  const u = String(url ?? "");
  if (u.includes("/library/folders")) return { data: { folders: FOLDERS } };
  if (u.includes("/projects")) return { data: PROJECTS };
  if (u.includes("/characters")) return { data: PEOPLE };
  if (u.includes("/picture_sets")) return { data: SETS };
  return { data: [] };
}

/** What the grid asks the server for, from the stores alone. */
function gridQuery() {
  const selection = useSelectionStore();
  const people = computed(() => selection.selectedCharacterIds.map(Number));
  const sets = computed(() => selection.selectedSetIds.map(Number));
  const refs = {
    normalizedSelectedCharacterIds: people,
    normalizedSelectedSetIds: sets,
    hasSetSelection: computed(() => sets.value.length > 0),
    isSetOverlapView: computed(() => sets.value.length > 1),
    isMultiCharacterView: computed(() => people.value.length > 1),
    primarySelectedSetId: computed(() => sets.value[0] ?? null),
    allGridImages: ref([]),
    reverseImageSearchPictureIds: ref([]),
    faceLikenessSearchFaceId: ref(null),
    textSearchResults: ref(null),
    preserveScrollOnNextFetch: ref(false),
  };
  const grid = useGridFetch(refs, reactive({ backendUrl: "http://test" }), {});
  const params = new URLSearchParams(grid.buildPictureIdsQueryParams());
  return {
    picked: [
      ...params.getAll("character_ids"),
      ...params.getAll("character_id"),
      ...params.getAll("set_ids"),
      ...params.getAll("set_id"),
    ].map(Number),
    project: params.get("project_id"),
  };
}

/** The same query after opening the last pushed URL in a fresh app. */
function queryAfterReload() {
  setActivePinia(createPinia());
  useViewStore().applyRoute({
    query: {},
    params: {},
    ...push.mock.calls.at(-1)[0],
  });
  return gridQuery();
}

let wrapper;
let nav;

/** Hand the navigation what the sidebar's last click asked for. */
async function navigate(event) {
  const [payload] = wrapper.emitted(event).at(-1);
  await (event === "select-set"
    ? nav.handleSelectSet(payload)
    : nav.handleSelectCharacter(payload));
  await flushPromises();
}

/** Click a Library row by its name. */
async function click(name, init = {}) {
  const row = wrapper
    .findAll(".sidebar-list-item")
    .find((el) => el.html().includes(name));
  await row.trigger("click", init);
  await navigate(
    SETS.some((s) => s.name === name) ? "select-set" : "select-character",
  );
}

/** Click a Folders row by its path. */
async function clickFolder(path, init = {}) {
  const row = wrapper.vm.folderRows.find((r) => r.key === `f:${path}`);
  wrapper.vm.openFolderRow(row, init);
  await navigate(row.kind === "set" ? "select-set" : "select-character");
}

/** Show the view the `n`th click opened again, as Back and Forward do. */
async function goToEntry(n) {
  useViewStore().applyRoute({
    query: {},
    params: {},
    ...push.mock.calls[n][0],
  });
  await flushPromises();
}

async function showFolders() {
  wrapper.vm.setTreeMode("folders");
  await flushPromises();
  wrapper.vm.expandTreeKeys(["f:One", "f:Two", "f:Global"]);
  await flushPromises();
}

const CTRL = { ctrlKey: true };

beforeEach(async () => {
  setActivePinia(createPinia());
  window.localStorage.clear();
  push.mockReset().mockResolvedValue(undefined);
  apiGet.mockReset();
  apiGet.mockImplementation((url) => Promise.resolve(respond(url)));
  nav = useAppNavigation({});
  wrapper = mount(SideBar, {
    shallow: true,
    props: { backendUrl: "/api/v1" },
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
  });
  wrapper.vm.refreshSidebar();
  for (let i = 0; i < 5; i += 1) await flushPromises();
});

afterEach(() => {
  wrapper.vm.setTreeMode("library");
  wrapper.unmount();
});

describe("several picks in Library stay in the project in view", () => {
  it.each([
    ["people who are both in another project too", "Ada", "Bea", [5, 6]],
    ["people of whom one is in another project too", "Ada", "Cleo", [5, 7]],
    ["sets that are both in another project too", "Autumn", "Beach", [15, 16]],
    ["sets of which one is in another project too", "Autumn", "City", [15, 17]],
  ])("%s", async (_what, first, second, picked) => {
    useProjectStore().projectViewMode = "project";
    useProjectStore().selectedProjectId = 2;
    await flushPromises();

    await click(first);
    expect(gridQuery().project).toBe("2");
    await click(second, CTRL);
    expect(gridQuery()).toEqual({ picked, project: "2" });
    expect(queryAfterReload()).toEqual({ picked, project: "2" });
  });

  it("asks for no project when none is in view", async () => {
    await click("Ada");
    await click("Bea", CTRL);
    expect(gridQuery()).toEqual({ picked: [5, 6], project: null });
    expect(queryAfterReload()).toEqual({ picked: [5, 6], project: null });
  });
});

describe("several picks in Folders", () => {
  it.each([
    ["a project's folder", "Two/Ada", "Two/Cleo", [5, 7], "2"],
    ["Global", "Global/Eve", "Global/Finn", [9, 10], "UNASSIGNED"],
  ])("stay in %s when they were all picked there", async (_what, first, second, picked, sent) => {
    await showFolders();
    await clickFolder(first);
    await clickFolder(second, CTRL);
    expect(gridQuery()).toEqual({ picked, project: sent });
    expect(queryAfterReload()).toEqual({ picked, project: sent });
  });

  it("open the whole library when they come from two projects", async () => {
    await showFolders();
    await clickFolder("One/Dora");
    await clickFolder("Two/Cleo", CTRL);
    expect(gridQuery()).toEqual({ picked: [7, 8], project: null });
    expect(queryAfterReload()).toEqual({ picked: [7, 8], project: null });
  });

  it("go back to one project when the others of a mix are let go", async () => {
    await showFolders();
    await clickFolder("Two/Ada");
    await clickFolder("One/Dora", CTRL);
    await clickFolder("Two/Cleo", CTRL);
    expect(gridQuery()).toEqual({ picked: [5, 7, 8], project: null });
    await clickFolder("One/Dora", CTRL);
    expect(gridQuery()).toEqual({ picked: [5, 7], project: "2" });
    await clickFolder("Two/Cleo", CTRL);
    expect(gridQuery()).toEqual({ picked: [5], project: "2" });
  });

  it("stay in the whole library beside someone picked there", async () => {
    // The earlier mix must not lend Ada its project.
    await showFolders();
    await clickFolder("Two/Ada");
    await clickFolder("One/Dora", CTRL);
    wrapper.vm.setTreeMode("library");
    await flushPromises();
    await click("Ada");
    expect(gridQuery()).toEqual({ picked: [5], project: null });
    await showFolders();
    await clickFolder("Two/Cleo", CTRL);
    expect(gridQuery()).toEqual({ picked: [5, 7], project: null });
  });

  it.each([
    ["a mix", ["One/Dora"]],
    ["the one person left of a mix", ["One/Dora", "One/Dora"]],
  ])("stay in the whole library after Back from %s", async (_what, toggled) => {
    // Ada is in view library-wide again; Two is where a later view had them.
    await click("Ada");
    await showFolders();
    await clickFolder("Two/Ada");
    for (const path of toggled) await clickFolder(path, CTRL);
    await goToEntry(0);
    expect(gridQuery()).toEqual({ picked: [5], project: null });
    await clickFolder("Two/Cleo", CTRL);
    expect(gridQuery()).toEqual({ picked: [5, 7], project: null });
  });

  it("stay in the project in view after Back from a mix of the same people", async () => {
    await showFolders();
    await clickFolder("One/Ada");
    await clickFolder("One/Dora", CTRL);
    await clickFolder("Two/Ada");
    await clickFolder("One/Dora", CTRL);
    await goToEntry(1);
    expect(gridQuery()).toEqual({ picked: [5, 8], project: "1" });
    await clickFolder("One/Dora", CTRL);
    expect(gridQuery()).toEqual({ picked: [5], project: "1" });
  });

  it("stay in the whole library when a mix was picked again in Library", async () => {
    await showFolders();
    await clickFolder("Two/Ada");
    await clickFolder("One/Dora", CTRL);
    wrapper.vm.setTreeMode("library");
    await flushPromises();
    await click("Dora", CTRL);
    await click("Dora", CTRL);
    expect(gridQuery()).toEqual({ picked: [5, 8], project: null });
    await showFolders();
    await clickFolder("One/Dora", CTRL);
    expect(gridQuery()).toEqual({ picked: [5], project: null });
  });

  it.each([
    ["Back", ["Global/Eve"], [1]],
    ["Back and Forward", [], [0, 1]],
  ])("know the projects of a mix again after %s", async (_what, opened, entries) => {
    await showFolders();
    await clickFolder("Two/Ada");
    await clickFolder("One/Dora", CTRL);
    for (const path of opened) await clickFolder(path);
    for (const n of entries) await goToEntry(n);
    expect(gridQuery()).toEqual({ picked: [5, 8], project: null });
    await clickFolder("One/Dora", CTRL);
    expect(gridQuery()).toEqual({ picked: [5], project: "2" });
  });

  it("open sets whole, also beside one picked inside a project", async () => {
    useProjectStore().projectViewMode = "project";
    useProjectStore().selectedProjectId = 2;
    await flushPromises();
    await click("Autumn");
    await showFolders();
    await clickFolder("Two/City", CTRL);
    expect(gridQuery()).toEqual({ picked: [15, 17], project: null });
    expect(queryAfterReload()).toEqual({ picked: [15, 17], project: null });
  });
});
