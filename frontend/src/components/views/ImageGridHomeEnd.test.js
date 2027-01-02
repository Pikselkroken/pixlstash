// Home and End take the keyboard cursor to the first and last picture. On a
// long grid that picture is far outside the rendered tiles, so the jump must
// render it before it focuses it, or focus falls back to the page. Mounts the
// real grid the way ImageGridOpenGesture.test.js does.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { ref } from "vue";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useProjectStore } from "../../stores/useProjectStore.js";
import { useSortStore } from "../../stores/useSortStore.js";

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

vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({
    push: vi.fn(),
    replace: vi.fn().mockResolvedValue(undefined),
    resolve: () => ({ name: "all-pictures", matched: [{}] }),
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";

let wrapper = null;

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
    // Attached, so a focused tile becomes document.activeElement.
    attachTo: document.body,
    global: {
      config: {
        // The shallow mount leaves every Vuetify tag unresolved; that warning
        // says nothing about the code (see ImageGridOpenGesture.test.js).
        warnHandler(message, _instance, trace) {
          if (message.startsWith("Failed to resolve component")) return;
          console.warn(`[Vue warn]: ${message}${trace}`);
        },
      },
    },
    props: { backendUrl: "/api/v1" },
  });
}

// A grid of `count` pictures in a 600 px viewport, rendered at the top the way
// a finished fetch leaves it. jsdom does no layout, so the scroll box is given
// its height and a scrollTop that keeps what is written to it.
async function longGrid(count) {
  wrapper = mountGrid();
  await flushPromises();
  const box = wrapper.find(".grid-scroll-wrapper").element;
  let top = 0;
  Object.defineProperty(box, "clientHeight", { get: () => 600 });
  Object.defineProperty(box, "scrollTop", {
    get: () => top,
    set: (value) => {
      top = value;
    },
  });
  wrapper.vm.allGridImages = Array.from({ length: count }, (_, i) => ({
    id: i + 1,
    idx: i,
  }));
  await flushPromises();
  wrapper.vm.recalculateVisibleRange();
  await flushPromises();
  return box;
}

const key = (name) => ({
  key: name,
  target: document.body,
  shiftKey: false,
  ctrlKey: false,
  metaKey: false,
  preventDefault: vi.fn(),
});

beforeEach(() => {
  setActivePinia(createPinia());
  window.localStorage.clear();
  vi.spyOn(console, "debug").mockImplementation(() => {});
});

afterEach(() => {
  wrapper?.unmount();
  wrapper = null;
});

describe("Home and End on a long grid", () => {
  it("End renders the last picture and focuses it", async () => {
    await longGrid(2000);
    expect(wrapper.vm.renderEnd, "starts rendered at the top").toBeLessThan(
      1999,
    );

    wrapper.vm.onGlobalKeyPress("End", key("End"));
    await flushPromises();

    expect(wrapper.vm.cursorIdx).toBe(1999);
    expect(wrapper.vm.selectedImageIds).toEqual([2000]);
    expect(document.activeElement?.getAttribute("aria-label")).toBe(
      "Picture item 2000",
    );
  });

  it("Home from the bottom renders the first picture and focuses it", async () => {
    await longGrid(2000);
    // Scrolled to the bottom and rendered there, as a wheel scroll leaves it.
    wrapper.vm.scrollCursorIntoView(1999);
    wrapper.vm.recalculateVisibleRange();
    await flushPromises();
    expect(
      wrapper.vm.renderStart,
      "starts rendered at the bottom",
    ).toBeGreaterThan(0);

    wrapper.vm.onGlobalKeyPress("Home", key("Home"));
    await flushPromises();

    expect(wrapper.vm.cursorIdx).toBe(0);
    expect(document.activeElement?.getAttribute("aria-label")).toBe(
      "Picture item 1",
    );
  });
});
