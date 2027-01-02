// The range pill over the grid names the first and the last picture on
// screen, by the sort's value (dates for Date Created). It reads the picture
// at visibleEnd - 1. A short last row once put that end past the list, so the
// pill found no last picture and showed only the first date. Harness as in
// ImageGridThumbnailVersion.test.js.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { ref } from "vue";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useProjectStore } from "../../stores/useProjectStore.js";
import { useSortStore } from "../../stores/useSortStore.js";
import { useGridStore } from "../../stores/useGridStore.js";

const apiGet = vi.fn();
const apiPost = vi.fn();
const apiPatch = vi.fn();
const apiPut = vi.fn();
const apiDelete = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef, computed: makeComputed } = await import("vue");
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
    // Not the identity here: a share token has to reach whichever URL the card
    // ends up with, and identity would hide a path that forgot to apply it.
    appendShareToken: (url) => `${url}&st=tok`,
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

function mountGrid() {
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

/** `count` pictures, one a year, newest first (index 0 is 2031). */
function datedPictures(count) {
  return Array.from({ length: count }, (_, i) => ({
    id: i + 1,
    idx: i,
    format: "jpg",
    created_at: `${2031 - i}-01-01T12:00:00`,
    imported_at: "2026-08-01T10:00:00",
    thumbnail: null,
    tags: [],
  }));
}

beforeEach(() => {
  setActivePinia(createPinia());
  apiGet.mockReset();
  apiPost.mockReset();
  apiGet.mockResolvedValue({ data: { pictures: [], count: 0, total: 0 } });
  apiPost.mockResolvedValue({ data: {} });
});

describe("ImageGrid - the date range pill", () => {
  it("names the last picture when a size change leaves a short last row", async () => {
    const wrapper = mountGrid();
    await settle(wrapper);
    const vm = wrapper.vm;
    const gridStore = useGridStore();
    gridStore.thumbnailMode = "square";
    vm.allGridImages = datedPictures(52);
    await settle(wrapper);
    // A viewport tall enough for every row, at the top.
    const el = vm.scrollWrapper;
    Object.defineProperty(el, "clientHeight", {
      configurable: true,
      value: 100000,
    });
    el.scrollTop = 0;
    expect(52 % gridStore.columns).not.toBe(0);

    gridStore.thumbnailSize = gridStore.thumbnailSize + 32;
    await settle(wrapper);

    const label = vm.visibleRangeLabel;
    expect(label).toContain("2031");
    expect(label).toContain("1980");
    expect(vm.visibleEnd).toBe(52);
    wrapper.unmount();
  });
});
