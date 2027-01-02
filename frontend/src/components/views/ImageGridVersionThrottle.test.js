// A gridVersion bump inside ImageGrid's 1200ms refresh window is held for the
// window's end instead of being dropped, and a skipped realtime reload held
// with it does not swallow it.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { computed, ref } from "vue";
import { createPinia, setActivePinia } from "pinia";
import { useFilterStore } from "../../stores/useFilterStore.js";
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

  // A realtime reload that finds the grid scrolled reads in place and skips the
  // bump that comes with it. When the window holds that bump together with a
  // caller's own, the caller still gets its read; on its own it gives no
  // second one.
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
    await settle(100);

    // What the realtime layer does, in a grid scrolled down.
    wrapper.vm.gridEl.scrollTop = 5000;
    gridStore.wsUpdateKey = Date.now();
    gridStore.refreshGridVersion();
    // The read in place has gone out; the window still holds the bump.
    await settle(1050);
    const afterInPlace = gridQueryCount();
    if (withCallerBump) gridStore.refreshGridVersion();
    await settle(3000);
    if (withCallerBump) {
      expect(gridQueryCount()).toBeGreaterThan(afterInPlace);
    } else {
      expect(gridQueryCount()).toBe(afterInPlace);
    }
    expect(wrapper.vm.preserveScrollOnNextFetch).toBe(false);
    wrapper.unmount();
  });

  // The place a reload keeps belongs to the view it reloads. The next filter
  // starts at the top, whoever asked for that reload.
  it.each([
    [
      "a scrolled realtime reload",
      (_vm, gridStore) => {
        gridStore.wsUpdateKey = Date.now();
        gridStore.refreshGridVersion();
      },
    ],
    [
      "a stack change",
      (vm) => vm.handleLightboxChange({ imageId: 1, fields: { stack: true } }),
    ],
  ])("a filter change after %s keeps no place", async (_label, reload) => {
    const wrapper = mount(ImageGrid, {
      shallow: true,
      global: {
        config: {
          compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
        },
      },
      props: { backendUrl: "/api/v1" },
    });
    await settle(3000);
    wrapper.vm.gridEl.scrollTop = 5000;
    reload(wrapper.vm, useGridStore());
    await settle(3000);
    // A streamed reload leaves its place behind, for its own view only. Take it
    // out of the way: a place set below would be the new view's.
    wrapper.vm.pendingScrollTop = null;

    wrapper.vm.gridEl.scrollTop = 5000;
    // The new view's load stays open: a finished one uses its place up.
    apiGet.mockImplementation(() => new Promise(() => {}));
    useFilterStore().favouriteOnlyFilter = true;
    await flushPromises();
    expect(wrapper.vm.pendingScrollTop).toBe(null);
    wrapper.unmount();
  });
});
