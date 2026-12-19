// The "?" button sits in the grid's bottom-right corner, where the grid's
// action pill can cover it in a narrow grid (#4118). It is fixed to the
// viewport and rendered outside `.app-viewport`, so it does not inherit
// `--floating-bottom-h` from there: App.vue binds the variable on the button
// and adds a class that lifts it while the pill is up.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { flushPromises, mount } from "@vue/test-utils";
import { defineComponent, h, ref } from "vue";
import { useBottomAnchor } from "./composables/useBottomAnchor";

vi.mock("vue-router", async () => {
  const { reactive } = await vi.importActual("vue");
  const { vi: vitest } = await import("vitest");
  const route = reactive({
    path: "/",
    name: "all-pictures",
    params: {},
    query: {},
  });
  return {
    useRoute: () => route,
    useRouter: () => ({
      push: vitest.fn().mockResolvedValue(undefined),
      replace: vitest.fn().mockResolvedValue(undefined),
      currentRoute: { value: route },
    }),
  };
});

vi.mock("vuetify", () => ({
  useTheme: () => ({ global: { name: { value: "dark" } } }),
}));

vi.mock("./utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
    appendShareToken: (url) => url,
    isReadOnly: ref(false),
    sessionContext: ref(null),
    onSessionReset: () => () => {},
    toBackendWebSocketUrl: () => "",
    newOperationBatchId: () => "cli-test",
    operationBatchHeaders: () => undefined,
    setRequestClientId: vi.fn(),
    notifySessionReset: vi.fn(),
    activateShareToken: vi.fn(),
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated: ref(true),
    login: vi.fn(),
    logout: vi.fn(),
    apiClient: {
      get: vi.fn().mockResolvedValue({ data: {} }),
      post: vi.fn().mockResolvedValue({ data: {} }),
      patch: vi.fn().mockResolvedValue({ data: {} }),
      put: vi.fn().mockResolvedValue({ data: {} }),
      delete: vi.fn().mockResolvedValue({ data: {} }),
    },
  };
});

vi.mock("./api/config", () => ({
  getUserConfig: vi.fn(async () => ({
    data: {
      sort: "date",
      thumbnail: 256,
      check_for_updates: null,
      telemetry_send_install_id: false,
      telemetry_consent_prompted: true,
    },
  })),
  patchUserConfig: vi.fn(async () => ({ data: {} })),
}));

vi.mock("./api/telemetry", () => ({
  getInstallId: vi.fn(async () => ({ is_new_install: false })),
}));

import App from "./App.vue";

const SideBarStub = {
  name: "SideBar",
  template: "<div />",
  methods: {
    refreshSidebar() {},
    async offerLoosePictures() {},
    openSettingsDialog() {},
    startLocalImport() {},
  },
};

// Stands in for the pill: registers the "selection-bar" anchor with a
// measured height, as GridActionPill does while it is up.
const PillProbe = defineComponent({
  setup() {
    const el = ref(null);
    useBottomAnchor("selection-bar", el);
    return () => h("div", { ref: el });
  },
});

async function mountApp() {
  const wrapper = mount(App, {
    shallow: true,
    global: {
      stubs: { SideBar: SideBarStub },
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
  });
  await flushPromises();
  return wrapper;
}

let heightSpy = null;

beforeEach(() => {
  window.localStorage.clear();
  setActivePinia(createPinia());
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ({ json: async () => ({}) })),
  );
  vi.stubGlobal(
    "WebSocket",
    class {
      static OPEN = 1;
      constructor() {
        this.readyState = 1;
      }
      send() {}
      close() {}
    },
  );
  vi.spyOn(console, "warn").mockImplementation(() => {});
  vi.spyOn(console, "error").mockImplementation(() => {});
  heightSpy = vi
    .spyOn(HTMLElement.prototype, "offsetHeight", "get")
    .mockReturnValue(54);
});

afterEach(() => {
  heightSpy?.mockRestore();
  vi.unstubAllGlobals();
});

describe('The "?" button above the grid\'s action pill', () => {
  it("rises with the variable bound on it while the pill is up", async () => {
    const app = await mountApp();
    const fab = () => app.find("button.shortcuts-fab");
    try {
      expect(fab().exists()).toBe(true);
      expect(fab().classes()).not.toContain("shortcuts-fab--above-pill");

      // Shallow too: a plain mount here would drop the stubs of the app above.
      const pill = mount(PillProbe, { shallow: true });
      await flushPromises();
      expect(fab().classes()).toContain("shortcuts-fab--above-pill");
      // 54px of pill plus the 8px gap, the same inset the notices use.
      expect(fab().element.style.getPropertyValue("--floating-bottom-h")).toBe(
        "62px",
      );

      pill.unmount();
      await flushPromises();
      expect(fab().classes()).not.toContain("shortcuts-fab--above-pill");
    } finally {
      app.unmount();
    }
  });

  it("lifts it to the notice line", async () => {
    const { readFileSync } = await import("node:fs");
    const css = readFileSync(`${process.cwd()}/src/App.css`, "utf8");
    expect(css).toMatch(
      /\.shortcuts-fab--above-pill \{\s*bottom: calc\(\s*var\(--space-5\) \+ var\(--floating-bottom-h\) \+ env\(safe-area-inset-bottom\)\s*\);\s*\}/,
    );
  });
});
