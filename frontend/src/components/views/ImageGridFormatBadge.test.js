// The format badge (MP4, PNG) a grid tile shows on hover.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { ref } from "vue";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useProjectStore } from "../../stores/useProjectStore.js";
import { useSortStore } from "../../stores/useSortStore.js";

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

beforeEach(() => {
  setActivePinia(createPinia());
  for (const fn of [apiGet, apiPost, apiPatch, apiPut, apiDelete]) fn.mockReset();
  apiGet.mockResolvedValue({ data: { pictures: [], count: 0, total: 0 } });
  apiPost.mockResolvedValue({ data: {} });
  apiPatch.mockResolvedValue({ data: {} });
});

describe("the grid's format badge", () => {
  it("is on video tiles as well as still ones", async () => {
    // A video tile draws a <video> instead of an <img>. The badge used to sit
    // inside the still-image branch, so a video tile showed its size on hover
    // but never its format.
    const wrapper = mountGrid();
    for (let i = 0; i < 4; i += 1) await wrapper.vm.$nextTick();
    await new Promise((r) => setTimeout(r, 0));
    wrapper.vm.allGridImages = [
      { id: 7, idx: 0, format: "mp4", width: 854, height: 480, thumbnail: "/t/7.webp", tags: [] },
      { id: 8, idx: 1, format: "png", width: 10, height: 10, thumbnail: "/t/8.webp", tags: [] },
    ];
    wrapper.vm.visibleStart = 0;
    wrapper.vm.visibleEnd = 2;
    for (let i = 0; i < 4; i += 1) await wrapper.vm.$nextTick();

    const cards = wrapper.findAll(".image-card");
    expect(cards).toHaveLength(2);
    expect(cards[0].find("video").exists()).toBe(true);
    const badge = (card) => card.find(".thumbnail-bottom-left-badges .thumbnail-id-overlay");
    expect(badge(cards[0]).text()).toBe("MP4");
    expect(badge(cards[1]).text()).toBe("PNG");
    wrapper.unmount();
  });
});
