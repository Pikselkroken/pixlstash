// Three things the grid publishes about what is on screen:
// - while the floating action pill is up, the scroll area keeps room below the
//   last row so the pill does not cover it;
// - the range pill names Image Size and Score sorts, unrated pictures included;
// - the "N of M" match count counts a stack opened in place once, as the "of M"
//   (stack leaders) does.
// Harness as in ImageGridThumbnailVersion.test.js.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { ref } from "vue";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useProjectStore } from "../../stores/useProjectStore.js";
import { useSortStore } from "../../stores/useSortStore.js";

const apiGet = vi.fn();
const apiPost = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef, computed: makeComputed } = await import("vue");
  return {
    onSessionReset: () => () => {},
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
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

vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({
    push: vi.fn(),
    replace: vi.fn(),
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";

function mountGrid(sort = "DATE", stubs = {}) {
  const selectionStore = useSelectionStore();
  const projectStore = useProjectStore();
  const sortStore = useSortStore();
  selectionStore.selectedCharacter = "ALL";
  selectionStore.selectedSet = null;
  selectionStore.selectedSetIds = [];
  projectStore.projectViewMode = "global";
  projectStore.selectedProjectId = null;
  sortStore.selectedSort = sort;
  sortStore.selectedDescending = true;

  return mount(ImageGrid, {
    shallow: true,
    global: {
      stubs,
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
    props: { backendUrl: "/api/v1" },
  });
}

async function settle(wrapper) {
  await wrapper.vm.$nextTick();
  await new Promise((r) => setTimeout(r, 0));
  await new Promise((r) => setTimeout(r, 0));
}

beforeEach(() => {
  setActivePinia(createPinia());
  apiGet.mockReset();
  apiPost.mockReset();
  apiGet.mockResolvedValue({ data: { pictures: [], count: 0, total: 0 } });
  apiPost.mockResolvedValue({ data: {} });
});

describe("ImageGrid - room under the floating action pill", () => {
  it("pads the scroll area by the pill, its inset and its gap while it is up", async () => {
    // jsdom lays nothing out; give the pill the height the browser measures.
    const offsetHeight = Object.getOwnPropertyDescriptor(
      HTMLElement.prototype,
      "offsetHeight",
    );
    Object.defineProperty(HTMLElement.prototype, "offsetHeight", {
      configurable: true,
      get() {
        return this.classList?.contains("grid-action-pill") ? 54 : 0;
      },
    });
    try {
      // The real pill, which registers and measures itself.
      const wrapper = mountGrid("DATE", { GridActionPill: false });
      await settle(wrapper);
      wrapper.vm.allGridImages = [{ id: 1, idx: 0, format: "jpg", tags: [] }];
      await settle(wrapper);
      const scroller = () => wrapper.find(".grid-scroll-wrapper").element;
      expect(scroller().style.paddingBottom).toBe("");

      wrapper.vm.selectedImageIds = [1];
      await settle(wrapper);
      expect(wrapper.find(".grid-action-pill").exists()).toBe(true);
      const room = "calc(54px + var(--space-5) + var(--space-3))";
      expect(scroller().style.paddingBottom).toBe(room);
      // Cursor scrolling reads this to keep a row clear of the pill.
      expect(scroller().style.scrollPaddingBottom).toBe(room);

      wrapper.vm.selectedImageIds = [];
      await settle(wrapper);
      expect(scroller().style.paddingBottom).toBe("");
      expect(scroller().style.scrollPaddingBottom).toBe("");
      wrapper.unmount();
    } finally {
      Object.defineProperty(
        HTMLElement.prototype,
        "offsetHeight",
        offsetHeight,
      );
    }
  });
});

describe("ImageGrid - the range pill under Image Size and Score", () => {
  it("names the first and last picture by their pixel size", async () => {
    const wrapper = mountGrid("IMAGE_SIZE");
    await settle(wrapper);
    wrapper.vm.allGridImages = [
      { id: 1, idx: 0, format: "jpg", width: 4096, height: 3072, tags: [] },
      { id: 2, idx: 1, format: "jpg", width: 1024, height: 768, tags: [] },
    ];
    wrapper.vm.visibleStart = 0;
    wrapper.vm.visibleEnd = 2;
    await settle(wrapper);
    expect(wrapper.vm.visibleRangeLabel).toBe("4096×3072 – 1024×768");
    wrapper.unmount();
  });

  it("calls 0 stars and no score unrated, never a star with 0", async () => {
    const wrapper = mountGrid("SCORE");
    await settle(wrapper);
    wrapper.vm.allGridImages = [
      { id: 1, idx: 0, format: "jpg", score: 4, tags: [] },
      { id: 2, idx: 1, format: "jpg", score: 0, tags: [] },
    ];
    wrapper.vm.visibleStart = 0;
    wrapper.vm.visibleEnd = 2;
    await settle(wrapper);
    expect(wrapper.vm.visibleRangeLabel).toBe("★ 4 – Unrated");

    wrapper.vm.allGridImages = [
      { id: 3, idx: 0, format: "jpg", score: null, tags: [] },
      { id: 4, idx: 1, format: "jpg", score: 0, tags: [] },
    ];
    await settle(wrapper);
    expect(wrapper.vm.visibleRangeLabel).toBe("Unrated");
    wrapper.unmount();
  });
});

describe("ImageGrid - the match count", () => {
  it("counts a stack opened in place once, as the strip's total does", async () => {
    const wrapper = mountGrid();
    await settle(wrapper);
    const stacked = [
      { id: 1, idx: 0, format: "jpg", stack_id: 9, stack_position: 0 },
      { id: 2, idx: 1, format: "jpg", stack_id: 9, stack_position: 1 },
      { id: 3, idx: 2, format: "jpg", stack_id: 9, stack_position: 2 },
      { id: 4, idx: 3, format: "jpg" },
    ];
    wrapper.vm.expandedStackIds = new Set(["9"]);
    wrapper.vm.allGridImages = stacked;
    await settle(wrapper);
    expect(wrapper.emitted("update:match-count").at(-1)[0]).toBe(2);

    // A load that keeps every row (Random) counts every row.
    wrapper.vm.loadFoldsStacks = false;
    await settle(wrapper);
    expect(wrapper.emitted("update:match-count").at(-1)[0]).toBe(4);
    wrapper.unmount();
  });
});
