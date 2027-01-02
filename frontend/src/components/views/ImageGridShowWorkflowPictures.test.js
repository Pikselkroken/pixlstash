// "Show all from this workflow" (#4067), as ImageGrid answers it. The menu
// emits `{id, name}`; every way in must end on All Pictures with that one
// Workflow chip - and from the lightbox, with the lightbox out of the way, or
// the grid behind it would change unseen.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { ref } from "vue";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useProjectStore } from "../../stores/useProjectStore.js";
import { useSortStore } from "../../stores/useSortStore.js";
import { useFilterStore } from "../../stores/useFilterStore.js";
import { useLightboxWindowStore } from "../../stores/useLightboxWindowStore.js";

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef, computed: makeComputed } = await import("vue");
  return {
    onSessionReset: () => () => {},
    apiClient: {
      get: vi.fn().mockResolvedValue({ data: [] }),
      post: vi.fn().mockResolvedValue({ data: {} }),
      patch: vi.fn(),
      put: vi.fn(),
      delete: vi.fn(),
    },
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated: makeRef(true),
    isReadOnly: makeComputed(() => false),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext: makeRef({ scope: "ALL" }),
    setRequestClientId: vi.fn(),
    API_BASE_URL: "/api/v1",
  };
});

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const routerPush = vi.fn();
vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({
    push: routerPush,
    replace: vi.fn().mockResolvedValue(undefined),
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";

function mountGrid(props = {}) {
  const selectionStore = useSelectionStore();
  const projectStore = useProjectStore();
  const sortStore = useSortStore();
  selectionStore.selectedCharacter = "ALL";
  selectionStore.selectedSet = null;
  selectionStore.selectedSetIds = [];
  projectStore.projectViewMode = "global";
  projectStore.selectedProjectId = null;
  sortStore.selectedSort = "DATE";
  sortStore.selectedDescending = true;

  return mount(ImageGrid, {
    shallow: true,
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
        // The line above is a COMPILER option and this template was compiled by
        // Vite long before the test ran, so it cannot take effect: every
        // Vuetify tag warns "Failed to resolve component" instead, once per
        // mount. That says the mount is deliberately shallow, not that anything
        // is wrong, so it is dropped - and only it.
        //
        // Worth dropping because this file is FAST: vitest forwards console
        // output to the main process over rpc, and a write still in flight when
        // a quick worker tears down reds the whole run with every test passing
        // (`testing/setup.js`). This file was named in three of the five such
        // errors that failed #1446's gate.
        warnHandler(message, _instance, trace) {
          if (message.startsWith("Failed to resolve component")) return;
          console.warn(`[Vue warn]: ${message}${trace}`);
        },
      },
    },
    props: { backendUrl: "/api/v1", ...props },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  // `markEnd` logs every timed interaction in a dev build. Real behaviour,
  // nothing here asserts it, and the rpc argument above applies.
  vi.spyOn(console, "debug").mockImplementation(() => {});
  routerPush.mockReset();
});

const PORTRAITS = { id: "wf-7", name: "Portraits" };

/** The grid's own context menu, not the lightbox's `lightbox-mode` one. */
function gridMenu(wrapper) {
  return wrapper
    .findAllComponents({ name: "ImageGridContextMenu" })
    .find((menu) => !menu.props("lightboxMode"));
}

describe("showing all pictures from a picture's workflow", () => {
  it("filters the grid to it from the grid's menu", async () => {
    const wrapper = mountGrid();
    useFilterStore().tagFilter = ["cat"];

    gridMenu(wrapper).vm.$emit("show-workflow-pictures", PORTRAITS);

    expect(useFilterStore().workflowFilter).toEqual([PORTRAITS]);
    // "All" from this workflow: the view it lands in is cleared of the rest.
    expect(useFilterStore().tagFilter).toEqual([]);
    expect(routerPush).toHaveBeenCalledWith("/");
  });

  it("closes the lightbox first when it comes from the lightbox's menu", () => {
    const wrapper = mountGrid();
    wrapper.vm.lightboxOpen = true;
    wrapper.vm.lightboxImageId = 42;

    wrapper.vm.handleLightboxShowWorkflowPictures(PORTRAITS);

    expect(wrapper.vm.lightboxOpen).toBe(false);
    expect(useFilterStore().workflowFilter).toEqual([PORTRAITS]);
    expect(routerPush).toHaveBeenCalledWith("/");
  });

  it("hands it to the main window from a detached lightbox", () => {
    const wrapper = mountGrid();
    const store = useLightboxWindowStore();
    store.isLightboxWindow = true;
    const send = vi.spyOn(store, "sendGridAction").mockImplementation(() => {});

    wrapper.vm.handleLightboxShowWorkflowPictures(PORTRAITS);

    expect(send).toHaveBeenCalledWith("show-workflow-pictures", PORTRAITS);
    expect(useFilterStore().workflowFilter).toEqual([]);
    expect(routerPush).not.toHaveBeenCalled();
  });

  it("is what the main window does with the detached window's message", () => {
    const wrapper = mountGrid();

    wrapper.vm.runDisplay2GridAction("show-workflow-pictures", PORTRAITS);

    expect(useFilterStore().workflowFilter).toEqual([PORTRAITS]);
    expect(routerPush).toHaveBeenCalledWith("/");
  });
});
