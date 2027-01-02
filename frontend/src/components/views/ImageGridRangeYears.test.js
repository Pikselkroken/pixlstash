// The range pill over the grid names the first and the last picture on
// screen. A date in the current year drops its year, so a range that crossed
// years read "Dec 17 – Sep 9, 2018": one end had a year and the other none.
// Harness as in ImageGridThumbnailVersion.test.js.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { ref } from "vue";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useProjectStore } from "../../stores/useProjectStore.js";
import { useSortStore } from "../../stores/useSortStore.js";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore.js";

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
    // Not the identity here: a share token has to reach whichever URL the card
    // ends up with, and identity would hide a path that forgot to apply it.
    appendShareToken: (url) => `${url}&st=tok`,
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

function mountGrid(sort) {
  const selectionStore = useSelectionStore();
  const projectStore = useProjectStore();
  const sortStore = useSortStore();
  selectionStore.selectedCharacter = "ALL";
  selectionStore.selectedSet = null;
  selectionStore.selectedSetIds = [];
  projectStore.projectViewMode = "global";
  projectStore.selectedProjectId = null;
  sortStore.selectedSort = sort;
  sortStore.selectedDescending = true;
  useUserPrefsStore().dateFormat = "us";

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

async function settle(wrapper) {
  await wrapper.vm.$nextTick();
  await new Promise((r) => setTimeout(r, 0));
  await new Promise((r) => setTimeout(r, 0));
}

const THIS_YEAR = new Date().getFullYear();

function picture(id, createdAt) {
  return {
    id,
    idx: id - 1,
    format: "jpg",
    created_at: createdAt,
    imported_at: createdAt,
    thumbnail: null,
    tags: [],
  };
}

/** The pill for a screen whose first and last pictures have these dates. */
async function pillFor(firstDate, lastDate, sort = "DATE") {
  const wrapper = mountGrid(sort);
  await settle(wrapper);
  const vm = wrapper.vm;
  vm.allGridImages = [picture(1, firstDate), picture(2, lastDate)];
  vm.visibleStart = 0;
  vm.visibleEnd = 2;
  await settle(wrapper);
  const label = vm.visibleRangeLabel;
  wrapper.unmount();
  return label;
}

beforeEach(() => {
  setActivePinia(createPinia());
  apiGet.mockReset();
  apiPost.mockReset();
  apiGet.mockResolvedValue({ data: { pictures: [], count: 0, total: 0 } });
  apiPost.mockResolvedValue({ data: {} });
});

describe("ImageGrid - the date range pill's years", () => {
  it("gives both ends their year when only one is in the current year", async () => {
    expect(
      await pillFor(`${THIS_YEAR}-12-17T12:00:00`, "2018-09-09T12:00:00"),
    ).toBe(`Dec 17, ${THIS_YEAR} – Sep 9, 2018`);
  });

  it("does the same for the import date's time stamps", async () => {
    expect(
      await pillFor(
        `${THIS_YEAR}-12-17T09:05:00`,
        "2018-09-09T21:30:00",
        "IMPORTED_AT",
      ),
    ).toBe(`Dec 17, ${THIS_YEAR} 9:05 AM – Sep 9, 2018 9:30 PM`);
  });

  it("stays short when both ends are in the current year", async () => {
    expect(
      await pillFor(`${THIS_YEAR}-12-17T12:00:00`, `${THIS_YEAR}-09-09T12:00:00`),
    ).toBe("Dec 17 – Sep 9");
  });

  it("names both years when neither end is in the current year", async () => {
    expect(await pillFor("2019-12-17T12:00:00", "2018-09-09T12:00:00")).toBe(
      "Dec 17, 2019 – Sep 9, 2018",
    );
  });
});
