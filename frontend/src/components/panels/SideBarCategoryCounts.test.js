// The sidebar's top-level category counts, and the zero they must not swallow.
//
// The Scrapheap badge read `categoryCounts[SCRAPHEAP] || ""` while every
// sibling badge in the same file reads `?? ""`. `||` is falsy-tested, so a
// count of exactly 0 rendered as an empty string: an empty Scrapheap looked
// identical to one whose count had not loaded.
//
// That is the distinction `utils/sidebarCounts.js` exists as a separate module
// to protect ("a real `0` is an answer and still writes", pinned by
// `sidebarCounts.test.js`), and it is the only count binding in the sidebar
// that broke it. `scrapheapIsEmpty` nearby does use a falsy test, but it gates
// a disabled context-menu item, where 0 and "not loaded" genuinely mean the
// same thing; a displayed number is the case where they do not.
//
// Both directions: a real 0 renders "0", a genuinely absent count renders
// nothing, and the sibling badges keep behaving exactly as they did.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";
import { ref } from "vue";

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
    currentRoute: ref({ query: {} }),
  }),
}));



import SideBar from "./SideBar.vue";
import SidebarScopeSlot from "./SidebarScopeSlot.vue";
import { scopeKey, useDedupStore } from "../../stores/useDedupStore";
import { useEntityListsStore } from "../../stores/useEntityListsStore";
import { useMovesStore } from "../../stores/useMovesStore";
import { useReviewSessionsStore } from "../../stores/useReviewSessionsStore";

const SCRAPHEAP_ID = "SCRAPHEAP";
const ALL_ID = "ALL";

function respond(url) {
  const u = String(url ?? "");
  if (u.includes("/characters")) return { data: [] };
  if (u.includes("/projects")) return { data: [] };
  if (u.includes("/picture_sets")) return { data: [] };
  if (u.includes("/summary")) return { data: { image_count: 0 } };
  return { data: [] };
}

function mountSidebar({ teleport = false } = {}) {
  return mount(SideBar, {
    shallow: true,
    props: { backendUrl: "/api/v1" },
    global: {
      // The context menu is teleported to <body>, which shallow stubs away.
      ...(teleport ? { stubs: { teleport: false } } : {}),
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
  });
}

/**
 * The text of a top-level category row's trailing count badge.
 *
 * Located by the row's visible label, so the assertion follows the row a user
 * reads rather than a DOM index.
 */
function countTextFor(wrapper, label) {
  const row = wrapper
    .findAll(".sidebar-list-item")
    .find((el) => el.find(".sidebar-list-label").exists() &&
      el.find(".sidebar-list-label").text() === label);
  if (!row) return null;
  const badge = row.find(".sidebar-list-count");
  return badge.exists() ? badge.text() : null;
}

/** Put a count straight into the component's own state and re-render. */
async function setCounts(wrapper, counts) {
  wrapper.vm.categoryCounts = { ...wrapper.vm.categoryCounts, ...counts };
  await wrapper.vm.$nextTick();
}

beforeEach(() => {
  setActivePinia(createPinia());
  apiGet.mockReset().mockImplementation((url) => Promise.resolve(respond(url)));
  vi.spyOn(console, "warn").mockImplementation(() => {});
  vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("the Scrapheap count badge", () => {
  it("renders a real zero", async () => {
    // An empty Scrapheap is a fact worth stating, and it is the state the badge
    // spends most of its life in. Before the fix this rendered "".
    const wrapper = mountSidebar();
    await flushPromises();
    await setCounts(wrapper, { [SCRAPHEAP_ID]: 0 });

    expect(countTextFor(wrapper, "Scrapheap")).toBe("0");

    wrapper.unmount();
  });

  it("renders nothing when the count has not arrived", async () => {
    // The other direction, and the only case that may be blank: `undefined` is
    // "not answered yet", not "zero". A fix that rendered "undefined" or "0"
    // here would be its own regression.
    const wrapper = mountSidebar();
    await flushPromises();
    await setCounts(wrapper, { [SCRAPHEAP_ID]: undefined });

    expect(countTextFor(wrapper, "Scrapheap")).toBe("");

    wrapper.unmount();
  });

  it("still renders a non-zero count unchanged", async () => {
    const wrapper = mountSidebar();
    await flushPromises();
    await setCounts(wrapper, { [SCRAPHEAP_ID]: 42 });

    expect(countTextFor(wrapper, "Scrapheap")).toBe("42");

    wrapper.unmount();
  });
});

describe("the sibling category badges are unchanged", () => {
  it("All media keeps rendering its zero and its number", async () => {
    // These already used `?? ""`. Asserted so the Scrapheap change is visibly a
    // convergence on the existing convention rather than a new rule.
    const wrapper = mountSidebar();
    await flushPromises();

    await setCounts(wrapper, { [ALL_ID]: 0 });
    expect(countTextFor(wrapper, "All media")).toBe("0");

    await setCounts(wrapper, { [ALL_ID]: 7 });
    expect(countTextFor(wrapper, "All media")).toBe("7");

    await setCounts(wrapper, { [ALL_ID]: undefined });
    expect(countTextFor(wrapper, "All media")).toBe("");

    wrapper.unmount();
  });

  it("both badges agree on how they treat zero", async () => {
    // The single assertion the original divergence would have failed.
    const wrapper = mountSidebar();
    await flushPromises();
    await setCounts(wrapper, { [ALL_ID]: 0, [SCRAPHEAP_ID]: 0 });

    expect(countTextFor(wrapper, "Scrapheap")).toBe(
      countTextFor(wrapper, "All media"),
    );

    wrapper.unmount();
  });
});

describe("the count passes", () => {
  it("run one at a time, and calls during one owe a single pass after it", async () => {
    // A pass reads its counts one after another, so one slow read holds a
    // connection for the whole pass, and each pass beside it holds another.
    const held = [];
    apiGet.mockImplementation((url) => {
      if (String(url).includes(`/characters/${ALL_ID}/summary`)) {
        return new Promise((resolve) => held.push(resolve));
      }
      return Promise.resolve(respond(url));
    });
    const scrapheapReads = () =>
      apiGet.mock.calls.filter(([url]) =>
        String(url).includes(`/characters/${SCRAPHEAP_ID}/summary`),
      ).length;
    const wrapper = mountSidebar();
    await flushPromises();

    wrapper.vm.refreshSidebar();
    await flushPromises();
    wrapper.vm.refreshSidebar();
    wrapper.vm.refreshSidebar();
    await flushPromises();
    expect(held).toHaveLength(1);

    held[0]({ data: { image_count: 10 } });
    await flushPromises();
    // The owed pass supersedes the running one, which therefore writes nothing
    // and stops before its next read.
    expect(countTextFor(wrapper, "All media")).not.toBe("10");
    expect(scrapheapReads()).toBe(0);
    expect(held).toHaveLength(2);

    held[1]({ data: { image_count: 12 } });
    await flushPromises();
    expect(held).toHaveLength(2);
    expect(countTextFor(wrapper, "All media")).toBe("12");
    expect(scrapheapReads()).toBe(1);

    wrapper.unmount();
  });

  it("do not start the owed pass once the sidebar has unmounted", async () => {
    const held = [];
    apiGet.mockImplementation((url) => {
      if (String(url).includes(`/characters/${ALL_ID}/summary`)) {
        return new Promise((resolve) => held.push(resolve));
      }
      return Promise.resolve(respond(url));
    });
    const wrapper = mountSidebar();
    await flushPromises();
    wrapper.vm.refreshSidebar();
    await flushPromises();
    wrapper.vm.refreshSidebar();
    await flushPromises();

    wrapper.unmount();
    held[0]({ data: { image_count: 10 } });
    await flushPromises();
    expect(held).toHaveLength(1);
  });

  it("still run the owed pass when the running one fails", async () => {
    const wrapper = mountSidebar();
    await flushPromises();
    let failFirst;
    vi.spyOn(useEntityListsStore(), "refresh").mockImplementationOnce(
      () => new Promise((_, reject) => (failFirst = reject)),
    );
    apiGet.mockImplementation((url) =>
      String(url).includes(`/characters/${ALL_ID}/summary`)
        ? Promise.resolve({ data: { image_count: 7 } })
        : Promise.resolve(respond(url)),
    );

    const first = wrapper.vm.fetchSidebarData();
    const owed = wrapper.vm.fetchSidebarData();
    failFirst(new Error("test-pass-failed"));

    await expect(first).rejects.toThrow("test-pass-failed");
    await expect(owed).resolves.toBeUndefined();
    await flushPromises();
    expect(countTextFor(wrapper, "All media")).toBe("7");

    wrapper.unmount();
  });

  it("give the owed pass a flash asked for during the running pass", async () => {
    let ada = { id: 7, name: "Ada", image_count: 3, project_image_count: 3 };
    const held = [];
    let holdNextAll = false;
    apiGet.mockImplementation((url) => {
      const u = String(url);
      if (u.includes(`/characters/${ALL_ID}/summary`) && holdNextAll) {
        holdNextAll = false;
        return new Promise((resolve) => held.push(resolve));
      }
      if (u.includes("/summary")) return Promise.resolve(respond(url));
      if (u.includes("/characters")) return Promise.resolve({ data: [ada] });
      return Promise.resolve(respond(url));
    });
    const wrapper = mountSidebar();
    wrapper.vm.refreshSidebar();
    await flushPromises();

    holdNextAll = true;
    wrapper.vm.refreshSidebar();
    await flushPromises();
    ada = { ...ada, image_count: 5, project_image_count: 5 };
    wrapper.vm.refreshSidebar({ flashCounts: true });
    held[0]({ data: { image_count: 0 } });
    await flushPromises();

    expect(wrapper.findAll(".sidebar-new-tag")).toHaveLength(1);

    wrapper.unmount();
  });
});

describe("a count over a thousand", () => {
  // Grouped as the Inbox row beside them already is.
  const MANY = 2038;
  const GROUPED = MANY.toLocaleString();
  const ADA = {
    id: 7,
    name: "Ada",
    image_count: MANY,
    project_image_count: MANY,
  };
  const SETS = [
    { id: 1, name: "Trips", picture_count: MANY },
    { id: 2, name: "Ada poses", picture_count: MANY, parent_character_id: 7 },
  ];
  const badges = (wrapper, row) =>
    wrapper.findAll(`${row} .sidebar-list-count`).map((badge) => badge.text());

  beforeEach(() => {
    window.localStorage.clear();
    apiGet.mockImplementation((url) => {
      const u = String(url);
      if (u.includes("/summary")) {
        return Promise.resolve({ data: { image_count: MANY } });
      }
      if (u.includes("/library/folders")) {
        const folders = [{ path: "Global", name: "Global", kind: "global", count: MANY }];
        return Promise.resolve({ data: { folders } });
      }
      if (u.includes("/characters")) return Promise.resolve({ data: [ADA] });
      if (u.includes("/picture_sets")) return Promise.resolve({ data: SETS });
      return Promise.resolve(respond(url));
    });
  });

  async function mountFull(options) {
    const wrapper = mountSidebar(options);
    wrapper.vm.refreshSidebar();
    for (let i = 0; i < 5; i += 1) await flushPromises();
    return wrapper;
  }

  it("is grouped on every row of the Library", async () => {
    const wrapper = await mountFull();
    wrapper.vm.favouriteCount = MANY;
    useMovesStore().unambiguous = Array.from({ length: MANY }, (_, id) => ({ id }));
    const reviews = useReviewSessionsStore();
    reviews.sessions = [
      { id: 1, tag: "hat", progress: { done: MANY }, stats: { found: MANY } },
    ];
    reviews.overlayOpen = true;
    wrapper.vm.expandTreeKeys(["c:7"]);
    await flushPromises();

    for (const label of ["All media", "Favourites", "Scrapheap", "Moves"]) {
      expect(countTextFor(wrapper, label), label).toBe(GROUPED);
    }
    expect(wrapper.find(".sidebar-review-session-count").text()).toBe(
      `${GROUPED}/${GROUPED}`,
    );
    expect(badges(wrapper, '[data-tour-row="character:7"]')).toEqual([GROUPED]);
    // Ada's own set, and the one under Sets.
    expect(badges(wrapper, ".sidebar-set-item")).toEqual([GROUPED, GROUPED]);

    // In a scope, the person's number is the project's and a row names the whole.
    wrapper.vm.projectViewMode = "project";
    await flushPromises();
    expect(badges(wrapper, ".sidebar-all-of-scope")).toEqual([GROUPED]);
    expect(badges(wrapper, '[data-tour-row="character:7"]')).toEqual([GROUPED]);

    wrapper.unmount();
  });

  it("is grouped on a folder's row", async () => {
    const wrapper = await mountFull();
    wrapper.vm.setTreeMode("folders");
    await flushPromises();

    expect(wrapper.find(".sidebar-folder-row .sidebar-list-count").text()).toBe(GROUPED);

    wrapper.vm.setTreeMode("library");
    wrapper.unmount();
  });

  it("is grouped beside Find duplicates in a row's menu", async () => {
    const wrapper = await mountFull({ teleport: true });
    for (const type of ["character", "set", "project"]) {
      wrapper.vm.openSidebarCtxMenu(type, { id: 7, name: "Ada" }, { clientX: 1, clientY: 1 });
      useDedupStore().scopeCounts = { [scopeKey(type, 7)]: MANY };
      await flushPromises();
      const metas = [...document.body.querySelectorAll(".ctx-menu .ctx-meta")];
      expect(metas.map((el) => el.textContent.trim()), type).toContain(GROUPED);
      wrapper.vm.closeSidebarCtxMenu();
      await flushPromises();
    }
    wrapper.unmount();
  });

  it("is grouped in the project dropdown, where a zero stays and an unknown is blank", () => {
    const wrapper = mount(SidebarScopeSlot, {
      props: {
        projects: [
          { id: 3, name: "Book" },
          { id: 4, name: "Cards" },
        ],
        counts: { any: MANY, byId: { 3: MANY, 4: 0 } },
      },
    });

    expect(wrapper.findAll(".ctx-meta").map((el) => el.text())).toEqual([
      GROUPED,
      GROUPED,
      "0",
      "",
    ]);

    wrapper.unmount();
  });
});
