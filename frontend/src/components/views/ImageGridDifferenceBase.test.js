// A difference of several people takes the others away from one of them, so
// the toolbar has to say which one and let you change it, as it does for sets.
// The choice has to reach the grid's own queries too: a select that changes
// nothing on screen would look the same from the store's side.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { ref } from "vue";
import { useEntityListsStore } from "../../stores/useEntityListsStore.js";
import { useSearchStore } from "../../stores/useSearchStore.js";
import { useSelectionStore } from "../../stores/useSelectionStore.js";

const apiGet = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef, computed: makeComputed } = await import("vue");
  const answer = () => Promise.resolve({ data: {} });
  return {
    apiClient: {
      get: (...args) => apiGet(...args),
      post: answer,
      patch: answer,
      put: answer,
      delete: answer,
    },
    activateShareToken: vi.fn(),
    onSessionReset: () => () => {},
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

const BASE = ".multi-select-toolbar__base";

function mountGrid() {
  return mount(ImageGrid, {
    shallow: true,
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
    props: {
      backendUrl: "/api/v1",
      allPicturesId: "ALL",
      unassignedPicturesId: "UNASSIGNED",
      scrapheapPicturesId: "SCRAPHEAP",
    },
  });
}

/** Let the watchers, the debounce and the mocked answers run. */
async function settle(wrapper) {
  for (let i = 0; i < 3; i += 1) {
    await wrapper.vm.$nextTick();
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
}

/** The person each of the grid's own list queries starts from. */
function basesAsked() {
  return apiGet.mock.calls
    .map(([url]) => String(url ?? ""))
    .filter((url) => /\/pictures\/(stream|count)\?/.test(url))
    .map((url) =>
      new URLSearchParams(url.split("?")[1]).get("base_character_id"),
    );
}

/** The base select as `[value, the options' text]`, or null when absent. */
function baseSelect(wrapper) {
  const select = wrapper.find(BASE);
  if (!select.exists()) return null;
  return [
    select.element.value,
    select.findAll("option").map((option) => option.text()),
  ];
}

beforeEach(() => {
  // The store keeps the choice for the tab, so it outlives a test's Pinia.
  sessionStorage.clear();
  setActivePinia(createPinia());
  apiGet.mockReset();
  apiGet.mockResolvedValue({ data: { pictures: [], count: 0, total: 0 } });
  useEntityListsStore().lists = {
    characters: [
      { id: 7, name: "Ada" },
      { id: 9, name: "Grace" },
    ],
    sets: [],
    projects: [],
  };
});

describe("the person a difference starts from", () => {
  function selectPeople(ids) {
    const selection = useSelectionStore();
    selection.selectedCharacter = ids[0];
    selection.selectedCharacterIds = ids;
    return selection;
  }

  it("is shown by name, and choosing another one reloads the grid", async () => {
    const selection = selectPeople([9, 7, 12]);
    selection.setCharacterMultiMode("difference");
    const wrapper = mountGrid();
    await settle(wrapper);
    // The server starts from the lowest id when it is told nothing. A person
    // whose name is not loaded yet still gets a row.
    expect(baseSelect(wrapper)).toEqual(["7", ["Ada", "Grace", "Person 12"]]);

    apiGet.mockClear();
    await wrapper.find(BASE).setValue("9");
    await settle(wrapper);

    expect(baseSelect(wrapper)?.[0]).toBe("9");
    const asked = basesAsked();
    expect(asked.length).toBeGreaterThan(0);
    expect(new Set(asked)).toEqual(new Set(["9"]));
    wrapper.unmount();
  });

  it("ends a picture search when it changes, as every change of view does", async () => {
    const selection = selectPeople([7, 9]);
    selection.setCharacterMultiMode("difference");
    const wrapper = mountGrid();
    await settle(wrapper);
    const search = useSearchStore();
    search.imageSearchPictureIds = [5];
    await settle(wrapper);
    expect(search.imageSearchPictureIds).toEqual([5]);

    await wrapper.find(BASE).setValue("9");
    await settle(wrapper);

    expect(search.imageSearchPictureIds).toEqual([]);
    wrapper.unmount();
  });

  it("is offered for a difference only", async () => {
    const selection = selectPeople([7, 9]);
    const wrapper = mountGrid();
    for (const mode of ["union", "intersection", "xor"]) {
      selection.setCharacterMultiMode(mode);
      await settle(wrapper);
      expect(baseSelect(wrapper), mode).toBeNull();
    }
    wrapper.unmount();
  });

  it("left over from an earlier selection, does not reload one person", async () => {
    const selection = selectPeople([7]);
    selection.setCharacterMultiMode("difference");
    selection.setCharacterDifferenceBaseId(9);
    const wrapper = mountGrid();
    await settle(wrapper);
    apiGet.mockClear();

    selection.setCharacterDifferenceBaseId(null);
    await settle(wrapper);

    expect(basesAsked()).toEqual([]);
    wrapper.unmount();
  });
});

describe("the set a difference starts from", () => {
  it("is still shown and chosen in the same place", async () => {
    const selection = useSelectionStore();
    selection.selectedCharacter = null;
    selection.selectedSet = 4;
    selection.selectedSetIds = [4, 3];
    selection.selectedSetNames = { 3: "Portraits", 4: "Outdoors" };
    selection.setSetMultiMode("difference");
    const wrapper = mountGrid();
    await settle(wrapper);
    expect(baseSelect(wrapper)?.[1].toSorted()).toEqual([
      "Outdoors",
      "Portraits",
    ]);

    await wrapper.find(BASE).setValue("3");
    await settle(wrapper);

    expect(selection.setDifferenceBaseId).toBe(3);
    expect(baseSelect(wrapper)?.[0]).toBe("3");
    wrapper.unmount();
  });
});
