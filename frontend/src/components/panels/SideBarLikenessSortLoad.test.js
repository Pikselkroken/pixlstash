// A likeness sort set before the people list arrives is kept.
//
// The second display takes the main window's sort from its URL while the
// sidebar is still reading the people list. An empty list then means "not
// read yet", not "this library has no people", so the sidebar must not drop
// the likeness sort or its reference person.
//
// The harness is SideBarSmartSetReload's: the same module mocks and a shallow
// mount.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";

const apiGet = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef } = await import("vue");
  return {
    apiClient: {
      get: (...args) => apiGet(...args),
      post: vi.fn().mockResolvedValue({ data: {} }),
      patch: vi.fn().mockResolvedValue({ data: {} }),
      put: vi.fn().mockResolvedValue({ data: {} }),
      delete: vi.fn().mockResolvedValue({ data: {} }),
    },
    onSessionReset: () => () => {},
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated: makeRef(true),
    isReadOnly: makeRef(false),
    sessionContext: makeRef(null),
    login: vi.fn(),
    logout: vi.fn(),
    newOperationBatchId: () => "cli-test",
    operationBatchHeaders: () => undefined,
    setRequestClientId: vi.fn(),
    notifySessionReset: vi.fn(),
    toBackendWebSocketUrl: () => "",
    API_BASE_URL: "/api/v1",
  };
});

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "all-pictures" }),
  useRouter: () => ({
    push: vi.fn(),
    replace: vi.fn(),
    currentRoute: { value: { query: {} } },
  }),
}));

import { useEntityListsStore } from "../../stores/useEntityListsStore";
import { useSortStore } from "../../stores/useSortStore";
import SideBar from "./SideBar.vue";

const SORTS = [
  { key: "DATE", description: "Date" },
  { key: "CHARACTER_LIKENESS", description: "Likeness to person" },
];
const PEOPLE = [
  { id: 4, name: "Ada", image_count: 2 },
  { id: 6, name: "Grace", image_count: 1 },
];

beforeEach(() => {
  setActivePinia(createPinia());
  window.localStorage.clear();
  apiGet.mockReset();
});

/**
 * Mount the sidebar with the people list held back, set a likeness sort the
 * way the detached window does after mount, then let the list arrive.
 */
async function likenessSortThenPeople(rows, reference = 6) {
  return sortThenPeople("CHARACTER_LIKENESS", rows, reference);
}

async function sortThenPeople(sort, rows, reference = null) {
  let releasePeople;
  const people = new Promise((resolve) => {
    releasePeople = () => resolve({ data: rows });
  });
  apiGet.mockImplementation(async (url) => {
    const u = String(url ?? "");
    if (u.includes("/sort_mechanisms")) return { data: SORTS };
    if (u.includes("/characters")) return people;
    if (u.includes("/summary")) return { data: { image_count: 0 } };
    return { data: [] };
  });
  mount(SideBar, {
    shallow: true,
    props: { backendUrl: "/api/v1" },
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
  });
  const sortStore = useSortStore();
  sortStore.selectedSort = sort;
  sortStore.selectedSimilarityCharacter = reference;
  // The sidebar's first read of its lists, as on start-up.
  const reading = useEntityListsStore().refresh("characters");
  for (let i = 0; i < 5; i += 1) await flushPromises();
  expect(useEntityListsStore().has("characters")).toBe(false);

  releasePeople();
  await reading;
  for (let i = 0; i < 5; i += 1) await flushPromises();
  expect(useEntityListsStore().has("characters")).toBe(true);
  return sortStore;
}

describe("a likeness sort set before the people list arrives", () => {
  it("keeps the sort and its person once the list is read", async () => {
    const sortStore = await likenessSortThenPeople(PEOPLE);
    expect(sortStore.selectedSort).toBe("CHARACTER_LIKENESS");
    expect(sortStore.selectedSimilarityCharacter).toBe(6);
  });

  it("replaces a person who is no longer in the list", async () => {
    const sortStore = await likenessSortThenPeople(PEOPLE, 9);
    expect(sortStore.selectedSort).toBe("CHARACTER_LIKENESS");
    expect(sortStore.selectedSimilarityCharacter).toBe(4);
  });

  it("falls back to date order when the library has no people", async () => {
    const sortStore = await likenessSortThenPeople([]);
    expect(sortStore.selectedSort).toBe("DATE");
    expect(sortStore.selectedSimilarityCharacter).toBe(null);
  });
});

describe("an empty sort", () => {
  // A share link never reads the saved settings, so this is the only thing
  // that gives its visitor a sort. A link to one set has no people at all.
  it("becomes date order when the people list arrives empty", async () => {
    const sortStore = await sortThenPeople("", []);
    expect(sortStore.selectedSort).toBe("DATE");
  });
});
