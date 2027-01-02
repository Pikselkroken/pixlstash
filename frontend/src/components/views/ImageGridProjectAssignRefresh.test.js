// Assigning pictures to a project must only refetch the grid where project
// membership can actually change what the grid shows.
//
// Reported bug: assigning pictures to a project from **All Pictures** reloaded
// the whole grid. useGridFetch only appends `project_id` to the grid query when
// `projectViewMode === "project"`, so in the global view an assignment changes
// neither which pictures match nor their order, so the refetch was pure churn
// (flicker plus lost scroll position and selection). Reproduced end to end:
// the assignment issued GET /pictures/count + GET /pictures/stream?...&offset=0.
//
// This mounts the REAL ImageGrid.vue and counts the grid queries that reach the
// (mocked) apiClient, which is the same measurement the e2e reproduction makes
// on the wire. Both directions are asserted: no refetch in the global view, and
// a refetch still happens in the project-scoped view, because over-blocking
// would be its own regression (a picture leaving the project view has to go).

import { describe, it, expect, beforeEach, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useProjectStore } from "../../stores/useProjectStore.js";
import { useSortStore } from "../../stores/useSortStore.js";
import { ref } from "vue";

// One seam for every network call: all `src/api/*` modules go through this
// axios instance, so counting its GETs counts the grid's actual queries.
const apiGet = vi.fn();
const apiPost = vi.fn();
const apiPatch = vi.fn();
const apiPut = vi.fn();
const apiDelete = vi.fn();

// Async factory with a local `await import("vue")`: the store imports above
// pull in apiClient, so this factory runs BEFORE the file's own top-level `vue`
// import has initialised. Closing over that binding throws "Cannot access
// __vi_import__ before initialization".
vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef, computed: makeComputed } = await import("vue");
  const isAuthenticated = makeRef(true);
  const sessionContext = makeRef({ scope: "ALL" });
  return {
    onSessionReset: () => () => {},
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
      patch: (...args) => apiPatch(...args),
      put: (...args) => apiPut(...args),
      delete: (...args) => apiDelete(...args),
    },
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated,
    isReadOnly: makeComputed(() => false),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext,
    setRequestClientId: vi.fn(),
    API_BASE_URL: "/api/v1",
  };
});

// The `vuetify/components` barrel pulls component CSS that Vitest cannot load
// from node_modules. ImageGrid only needs these to exist as components; a proxy
// hands back a trivial stub for whatever name is imported anywhere in its tree.
vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});



vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({
    push: vi.fn(),
    replace: vi.fn(),
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";

const ALL_PICTURES_ID = "ALL";

/** Count the grid's own list queries (the signature of a full grid reload). */
function gridQueryCount() {
  return apiGet.mock.calls.filter(([url]) => {
    const u = String(url ?? "");
    return u.includes("/pictures/stream") || u.includes("/pictures/count");
  }).length;
}

// Selection, project and sort state live in the stores now; the old
// `mountGrid({ projectViewMode: ... })` prop overrides write them instead.
function mountGrid(state = {}) {
  const selectionStore = useSelectionStore();
  const projectStore = useProjectStore();
  const sortStore = useSortStore();
  selectionStore.selectedCharacter = ALL_PICTURES_ID;
  selectionStore.selectedSet = null;
  selectionStore.selectedSetIds = [];
  projectStore.projectViewMode = "global";
  projectStore.selectedProjectId = null;
  sortStore.selectedSort = "DATE";
  sortStore.selectedDescending = true;
  for (const [key, value] of Object.entries(state)) {
    if (key in projectStore) projectStore[key] = value;
    else if (key in sortStore) sortStore[key] = value;
    else selectionStore[key] = value;
  }

  return mount(ImageGrid, {
    shallow: true,
    global: {
      // Vuetify's components are registered globally by main.js, which the test
      // does not run; treat the `v-*` tags as custom elements so the template
      // compiles without a wall of resolve warnings.
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
    props: { backendUrl: "/api/v1" },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  apiGet.mockReset();
  apiPost.mockReset();
  apiPatch.mockReset();
  apiPut.mockReset();
  apiDelete.mockReset();
  // Every read returns an empty, well-shaped payload; the grid never needs real
  // data here, only the record of which queries it decided to issue.
  apiGet.mockResolvedValue({ data: { pictures: [], count: 0, total: 0 } });
  apiPatch.mockResolvedValue({ data: { updated: 3 } });
  apiPost.mockResolvedValue({ data: {} });
});

describe("project assignment: refetch only where the view is project-scoped", () => {
  it("does not refetch the grid in the global view (All Pictures)", async () => {
    const wrapper = mountGrid();
    await wrapper.vm.$nextTick();
    apiGet.mockClear();

    await wrapper.vm.handleSetProjectForSelected({
      projectId: 7,
      action: "added",
      pictureIds: [101, 102, 103],
      expandStacks: false,
    });

    // The assignment itself must still be sent...
    expect(apiPatch).toHaveBeenCalledTimes(1);
    expect(String(apiPatch.mock.calls[0][0])).toContain("/pictures/project");
    // ...but nothing about the All Pictures query depends on project
    // membership, so the grid must not re-query itself.
    expect(
      gridQueryCount(),
      `grid re-queried in the global view: ${JSON.stringify(
        apiGet.mock.calls.map(([u]) => u),
      )}`,
    ).toBe(0);

    wrapper.unmount();
  });

  it("still refetches the grid in the project-scoped view", async () => {
    const wrapper = mountGrid({
      projectViewMode: "project",
      selectedProjectId: 7,
    });
    await wrapper.vm.$nextTick();
    apiGet.mockClear();

    await wrapper.vm.handleSetProjectForSelected({
      projectId: 7,
      action: "added",
      pictureIds: [101, 102, 103],
      expandStacks: false,
    });

    expect(apiPatch).toHaveBeenCalledTimes(1);
    // Membership genuinely decides what this view shows, so the pictures that
    // just entered (or left) it have to be reconciled. Over-blocking here would
    // strand a picture in a project view it no longer belongs to.
    expect(gridQueryCount()).toBeGreaterThan(0);

    wrapper.unmount();
  });

  it("refetches in the unassigned-project view, where an add removes pictures", async () => {
    // projectViewMode "project" with no selected project is the
    // `project_id=UNASSIGNED` pseudo-view: assigning a project to a picture
    // takes it out of that view.
    const wrapper = mountGrid({
      projectViewMode: "project",
      selectedProjectId: null,
    });
    await wrapper.vm.$nextTick();
    apiGet.mockClear();

    await wrapper.vm.handleSetProjectForSelected({
      projectId: 7,
      action: "added",
      pictureIds: [101],
      expandStacks: false,
    });

    expect(gridQueryCount()).toBeGreaterThan(0);

    wrapper.unmount();
  });
});

describe("project assignment: one member of an opened stack is selected in the grid", () => {
  async function chooseProjectFor(pictureId, { lightboxOpen }) {
    const wrapper = mountGrid();
    await flushPromises();
    const grid = wrapper.vm.$.setupState;
    grid.allGridImages = [
      { id: 1100, idx: 0 },
      { id: 1200, idx: 1, stack_id: 7 },
      { id: 1201, idx: 2, stack_id: 7 },
    ];
    grid.expandedStackIds = new Set(["7"]);
    grid.selectedImageIds = [1200];
    grid.lightboxOpen = lightboxOpen;

    await wrapper.vm.handleSetProjectForSelected({
      projectId: 7,
      action: "added",
      pictureIds: [pictureId],
      expandStacks: false,
    });
    wrapper.unmount();
    return apiPatch.mock.calls.map(([url, body]) => [url, body.picture_ids]);
  }

  it("does not stop the lightbox, which asks for the picture it shows", async () => {
    expect(await chooseProjectFor(1100, { lightboxOpen: true })).toEqual([
      ["/pictures/project", [1100]],
    ]);
  });

  it("is refused from the grid, where the stack changes as a whole", async () => {
    expect(await chooseProjectFor(1200, { lightboxOpen: false })).toEqual([]);
  });
});
