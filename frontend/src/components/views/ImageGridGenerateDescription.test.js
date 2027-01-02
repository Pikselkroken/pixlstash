// Generate description from the grid's two menus replaces a description for
// good: no operation is recorded, so Undo cannot bring the text back. The rule
// these tests hold: text that is there is never replaced without a question,
// and a picture without a description starts at once.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { ref } from "vue";
import {
  activeConfirm,
  registerConfirmHost,
  resolveConfirm,
  unregisterConfirmHost,
} from "../../composables/useConfirm";

const apiGet = vi.fn();
const apiPost = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef, computed: makeComputed } = await import("vue");
  return {
    onSessionReset: () => () => {},
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
      patch: vi.fn(async () => ({ data: {} })),
      put: vi.fn(async () => ({ data: {} })),
      delete: vi.fn(async () => ({ data: {} })),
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
    operationBatchHeaders: () => undefined,
    newOperationBatchId: vi.fn(() => "cli-1"),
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

// What the server holds for picture 42; an Error makes the read fail.
let stored;
let wrapper;

async function settle() {
  for (let i = 0; i < 4; i++) await new Promise((r) => setTimeout(r, 0));
}

async function mountWithSelection(ids) {
  wrapper = mount(ImageGrid, {
    shallow: true,
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
      // The selection pill is drawn in this host's slot.
      stubs: { GridActionPill: { template: '<div><slot name="selection" /></div>' } },
    },
    props: { backendUrl: "/api/v1" },
  });
  await wrapper.vm.$nextTick();
  wrapper.vm.allGridImages = ids.map((id, idx) => ({
    id,
    idx,
    format: "jpg",
    tags: [],
  }));
  wrapper.vm.selectedImageIds = ids;
  await wrapper.vm.$nextTick();
}

async function generateFrom(menu) {
  wrapper
    .findComponent({ name: menu })
    .vm.$emit("generate-description", { model: "florence" });
  await settle();
}

/** The bodies of the reset requests that reached the wire. */
function resets() {
  return apiPost.mock.calls
    .filter(([url]) => String(url).includes("/pictures/reset_description"))
    .map(([, body]) => body);
}

beforeEach(() => {
  setActivePinia(createPinia());
  window.localStorage.clear();
  registerConfirmHost();
  stored = null;
  apiGet.mockReset().mockImplementation(async (url) => {
    if (String(url).includes("/pictures/42/metadata")) {
      if (stored instanceof Error) throw stored;
      return { data: { id: 42, description: stored } };
    }
    return { data: { pictures: [], count: 0, total: 0 } };
  });
  apiPost.mockReset().mockResolvedValue({ data: {} });
});

afterEach(() => {
  wrapper.unmount();
  unregisterConfirmHost();
});

describe("ImageGrid - Generate description", () => {
  it.each(["ImageGridContextMenu", "SelectionBar"])(
    "asks before it replaces a description (%s)",
    async (menu) => {
      stored = "typed by hand";
      await mountWithSelection([42]);

      await generateFrom(menu);
      expect(activeConfirm.value?.options.title).toBe(
        "Generate a new description?",
      );
      expect(resets()).toEqual([]);
      resolveConfirm(false);
      await settle();
      expect(resets()).toEqual([]);

      await generateFrom(menu);
      resolveConfirm(true);
      await settle();
      expect(resets()).toEqual([{ picture_ids: [42], model: "florence" }]);
    },
  );

  it.each([
    ["none", null],
    ["a cleared one", ""],
    ["one being generated", "__description::joycaption"],
  ])("starts at once when the picture has %s", async (_label, value) => {
    stored = value;
    await mountWithSelection([42]);

    await generateFrom("ImageGridContextMenu");
    expect(activeConfirm.value).toBeNull();
    expect(resets()).toEqual([{ picture_ids: [42], model: "florence" }]);
  });

  it("asks when the description could not be read", async () => {
    stored = new Error("offline");
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    await mountWithSelection([42]);

    await generateFrom("ImageGridContextMenu");
    expect(activeConfirm.value).not.toBeNull();
    expect(resets()).toEqual([]);
    expect(warn).toHaveBeenCalled();
    warn.mockRestore();
  });

  it("asks once for several, and acts on the pictures it asked about", async () => {
    await mountWithSelection([42, 43, 44]);

    await generateFrom("SelectionBar");
    expect(activeConfirm.value?.options.title).toBe(
      "Generate descriptions for 3 pictures?",
    );
    expect(resets()).toEqual([]);

    wrapper.vm.selectedImageIds = [99];
    resolveConfirm(true);
    await settle();
    expect(resets()).toEqual([
      { picture_ids: [42, 43, 44], model: "florence" },
    ]);
  });
});
