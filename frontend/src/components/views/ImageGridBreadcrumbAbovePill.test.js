// The breadcrumb and the grid's action pill share the bottom edge. In a narrow
// grid a loaded pill can span the grid and cover the breadcrumb (#4118). While
// the pill is up, the breadcrumb takes a class that a `@container selbar` step
// lifts to the line notices rest on.
//
// jsdom does not evaluate container queries, so the width step itself is
// pinned from the stylesheet, as Toolbar.test.js does.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { defineComponent, h, ref } from "vue";
import { useBottomAnchor } from "../../composables/useBottomAnchor";

vi.mock("../../utils/apiClient", async () => {
  const { ref, computed } = await import("vue");
  return {
    apiClient: {
      get: vi.fn(async () => ({ data: { pictures: [], count: 0, total: 0 } })),
      post: vi.fn(async () => ({ data: {} })),
      patch: vi.fn(),
      put: vi.fn(),
      delete: vi.fn(),
    },
    onSessionReset: () => () => {},
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated: ref(true),
    isReadOnly: computed(() => false),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext: ref({ scope: "ALL" }),
    setRequestClientId: vi.fn(),
    API_BASE_URL: "/api/v1",
  };
});
vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});
vi.mock("vue-router", () => ({
  useRoute: () => ({
    query: {},
    params: {},
    path: "/",
    name: "all-pictures",
  }),
  useRouter: () => ({
    push: vi.fn(async () => {}),
    replace: vi.fn(async () => {}),
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";

// Stands in for the pill: registers the "selection-bar" anchor with a
// measured height, as GridActionPill does while it is up.
const PillProbe = defineComponent({
  setup() {
    const el = ref(null);
    useBottomAnchor("selection-bar", el);
    return () => h("div", { ref: el });
  },
});

let heightSpy = null;

function mountGrid() {
  return mount(ImageGrid, {
    shallow: true,
    props: { backendUrl: "/api/v1" },
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  heightSpy = vi
    .spyOn(HTMLElement.prototype, "offsetHeight", "get")
    .mockReturnValue(54);
});

afterEach(() => {
  heightSpy?.mockRestore();
});

describe("Breadcrumb above the grid's action pill", () => {
  it("takes the lift class only while the pill is up", async () => {
    const grid = mountGrid();
    await flushPromises();
    const crumb = () => grid.find("nav.grid-breadcrumb");
    try {
      expect(crumb().exists()).toBe(true);
      expect(crumb().classes()).not.toContain("grid-breadcrumb--pill-up");

      // Shallow too: a plain mount here would drop the stubs of the app above.
      const pill = mount(PillProbe, { shallow: true });
      await flushPromises();
      expect(crumb().classes()).toContain("grid-breadcrumb--pill-up");

      pill.unmount();
      await flushPromises();
      expect(crumb().classes()).not.toContain("grid-breadcrumb--pill-up");
    } finally {
      grid.unmount();
    }
  });

  it("lifts it to the notice line at the 1100px container step", async () => {
    const { readFileSync } = await import("node:fs");
    const css = readFileSync(
      `${process.cwd()}/src/components/views/ImageGrid.css`,
      "utf8",
    );
    expect(css).toMatch(
      /@container selbar \(max-width: 1100px\) \{\s*\.grid-breadcrumb--pill-up \{\s*bottom: var\(--notice-safe-bottom\);\s*\}\s*\}/,
    );
  });
});
