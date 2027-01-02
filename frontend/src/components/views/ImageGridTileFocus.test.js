// Keyboard focus on a grid tile that is moved to the Scrapheap (it goes grey
// and inert) or taken out of the view: it passes to the nearest live tile
// rather than falling to the page.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { ref, computed } from "vue";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useSortStore } from "../../stores/useSortStore.js";
import { useOperationStore } from "../../stores/useOperationStore.js";

const apiGet = vi.fn();
const apiPost = vi.fn();
const apiPatch = vi.fn();
const apiPut = vi.fn();
const apiDelete = vi.fn();

vi.mock("../../utils/apiClient", () => {
  const isAuthenticated = ref(true);
  const sessionContext = ref({ scope: "ALL" });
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
    isReadOnly: computed(() => false),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext,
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

async function mountGrid() {
  const selectionStore = useSelectionStore();
  const sortStore = useSortStore();
  selectionStore.selectedCharacter = "ALL";
  selectionStore.selectedSet = null;
  selectionStore.selectedSetIds = [];
  sortStore.selectedSort = "DATE";
  sortStore.selectedDescending = true;
  const wrapper = mount(ImageGrid, {
    shallow: true,
    attachTo: document.body,
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
    props: { backendUrl: "/api/v1" },
  });
  for (let i = 0; i < 4; i += 1) await wrapper.vm.$nextTick();
  await wrapper.vm.insertGridImagesById([1, 2, 3]);
  for (let i = 0; i < 4; i += 1) await wrapper.vm.$nextTick();
  // jsdom lays nothing out: open the render window on all three tiles.
  wrapper.vm.visibleStart = 0;
  wrapper.vm.visibleEnd = 3;
  await wrapper.vm.$nextTick();
  return wrapper;
}

beforeEach(() => {
  setActivePinia(createPinia());
  apiGet.mockReset();
  apiGet.mockImplementation((url) => {
    const u = String(url ?? "");
    if (u.includes("/pictures/count")) {
      return Promise.resolve({ data: { count: 3 } });
    }
    if (u.includes("/pictures/stream")) {
      return Promise.resolve({ data: { pictures: [], done: true } });
    }
    if (u.includes("/pictures?")) {
      const pictures = [1, 2, 3].map((id) => ({
        id,
        score: 0,
        created_at: `2026-01-0${id}T00:00:00Z`,
      }));
      return Promise.resolve({ data: pictures });
    }
    return Promise.resolve({ data: [] });
  });
  apiPost.mockResolvedValue({ data: {} });
});

const card = (wrapper, idx) => wrapper.findAll(".image-card")[idx].element;
const idAt = (wrapper, idx) => wrapper.vm.allGridImages[idx].id;

async function settle(wrapper) {
  for (let i = 0; i < 4; i += 1) await wrapper.vm.$nextTick();
}

describe("keyboard focus on a tile that goes", () => {
  it("moves to the next live tile when the focused one goes grey", async () => {
    const wrapper = await mountGrid();
    card(wrapper, 1).focus();
    // Moved to the Scrapheap: the tile stays, grey and inert, for the undo.
    expect(useOperationStore().markGhosted([idAt(wrapper, 1)])).toBe(true);
    await settle(wrapper);
    expect(document.activeElement).toBe(card(wrapper, 2));
    wrapper.unmount();
  });

  it("moves to the tile before when the last one goes grey", async () => {
    const wrapper = await mountGrid();
    card(wrapper, 2).focus();
    useOperationStore().markGhosted([idAt(wrapper, 2)]);
    await settle(wrapper);
    expect(document.activeElement).toBe(card(wrapper, 1));
    wrapper.unmount();
  });

  it("moves to the tile now in its place when the focused one is removed", async () => {
    const wrapper = await mountGrid();
    const after = idAt(wrapper, 2);
    card(wrapper, 1).focus();
    wrapper.vm.removeImagesById([idAt(wrapper, 1)]);
    await settle(wrapper);
    expect(document.activeElement).toBe(card(wrapper, 1));
    expect(idAt(wrapper, 1)).toBe(after);
    wrapper.unmount();
  });

  it("stays put when another tile goes", async () => {
    const wrapper = await mountGrid();
    card(wrapper, 0).focus();
    useOperationStore().markGhosted([idAt(wrapper, 2)]);
    await settle(wrapper);
    expect(document.activeElement).toBe(card(wrapper, 0));
    wrapper.unmount();
  });
});
