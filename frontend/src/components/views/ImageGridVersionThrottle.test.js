// A gridVersion bump inside ImageGrid's 1200ms refresh window is held for the
// window's end instead of being dropped, and a skipped realtime reload held
// with it does not swallow it.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { computed, ref } from "vue";
import { createPinia, setActivePinia } from "pinia";
import { useGridStore } from "../../stores/useGridStore.js";
import { useSelectionStore } from "../../stores/useSelectionStore.js";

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

function gridQueryCount() {
  return apiGet.mock.calls.filter(([url]) =>
    String(url ?? "").includes("/pictures/count"),
  ).length;
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date", "setTimeout", "clearTimeout"] });
  setActivePinia(createPinia());
  apiGet.mockReset();
  apiGet.mockImplementation(async (url) => {
    const value = String(url ?? "");
    if (value.includes("/pictures/count")) return { data: { count: 0 } };
    if (value.includes("/pictures/stream")) return { data: { pictures: [] } };
    return { data: {} };
  });
});

afterEach(() => {
  vi.useRealTimers();
});

async function settle(ms) {
  await vi.advanceTimersByTimeAsync(ms);
  await flushPromises();
}

describe("grid version refresh throttle", () => {
  // A caller bumps gridVersion after its own change, whose echo the realtime
  // layer keeps back. A second bump inside the 1200ms window must still give
  // a read once the window ends, or the grid keeps the first read's pictures.
  it("reads the grid again for a bump inside the throttle window", async () => {
    const selectionStore = useSelectionStore();
    selectionStore.selectedSet = null;
    const wrapper = mount(ImageGrid, {
      shallow: true,
      global: {
        config: {
          compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
        },
      },
      props: { backendUrl: "/api/v1" },
    });
    const gridStore = useGridStore();
    await settle(3000);

    gridStore.refreshGridVersion();
    await settle(1100);
    const afterFirst = gridQueryCount();

    gridStore.refreshGridVersion();
    await settle(3000);
    expect(gridQueryCount()).toBeGreaterThan(afterFirst);
    wrapper.unmount();
  });

  // A realtime reload that finds the grid scrolled is skipped. When the
  // window holds it together with a caller's own bump, the caller still gets
  // its read; a skipped realtime bump on its own still gives none.
  it.each([
    ["a held caller bump still reads", true],
    ["a held scrolled realtime bump alone does not", false],
  ])("%s", async (_label, withCallerBump) => {
    const selectionStore = useSelectionStore();
    selectionStore.selectedSet = null;
    const wrapper = mount(ImageGrid, {
      shallow: true,
      global: {
        config: {
          compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
        },
      },
      props: { backendUrl: "/api/v1" },
    });
    const gridStore = useGridStore();
    await settle(3000);

    gridStore.refreshGridVersion();
    await settle(1000);
    const afterFirst = gridQueryCount();

    // What the realtime layer does, with the scroll check's verdict.
    gridStore.wsUpdateKey = Date.now();
    wrapper.vm.skipNextWsRefresh = true;
    gridStore.refreshGridVersion();
    await settle(50);
    if (withCallerBump) gridStore.refreshGridVersion();
    await settle(3000);
    if (withCallerBump) {
      expect(gridQueryCount()).toBeGreaterThan(afterFirst);
    } else {
      expect(gridQueryCount()).toBe(afterFirst);
    }
    wrapper.unmount();
  });
});
