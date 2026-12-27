// The sidebar's smart-set actions read the grid again (#2148).
//
// Resetting a smart set, unlocking it, changing its projects or deleting a
// project that scopes it makes the server run its filter again. The change
// events that follow name this tab, so the grid takes them for the echo of an
// edit it already made and keeps its cards. Each of these actions must ask the
// grid to read the view again. An ordinary set must not.
//
// The harness is SideBarReviewRowMenu's: the same module mocks and a shallow
// mount.

import { afterEach, describe, it, expect, beforeEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";

const apiGet = vi.fn();
const apiPatch = vi.fn();
const apiDelete = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef } = await import("vue");
  return {
    apiClient: {
      get: (...args) => apiGet(...args),
      post: vi.fn().mockResolvedValue({ data: {} }),
      patch: (...args) => apiPatch(...args),
      put: vi.fn().mockResolvedValue({ data: {} }),
      delete: (...args) => apiDelete(...args),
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
import { useGridStore } from "../../stores/useGridStore";
import { useNoticeStore } from "../../stores/useNoticeStore";
import SideBar from "./SideBar.vue";

const SMART = {
  id: 7,
  name: "Red hair",
  smart: { rule: "tag:red-hair", override_count: 1 },
  locked: false,
  project_ids: [3],
};
const LOCKED_SMART = { ...SMART, id: 8, name: "Frozen", locked: true };
const PLAIN = { id: 9, name: "Picks", smart: null, locked: false, project_ids: [3] };

function respond(url) {
  const u = String(url ?? "");
  if (u.includes("/projects")) return { data: [{ id: 3, name: "Book" }] };
  if (u.includes("/summary")) return { data: { image_count: 0 } };
  return { data: [] };
}

async function mountSidebar() {
  apiGet.mockImplementation(async (url) => respond(url));
  const wrapper = mount(SideBar, {
    shallow: true,
    props: { backendUrl: "/api/v1" },
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
  });
  for (let i = 0; i < 5; i += 1) await flushPromises();
  // The sidebar reads its sets from the shared list cache.
  useEntityListsStore().lists.sets = [SMART, LOCKED_SMART, PLAIN];
  return wrapper;
}

/** How many times `act` asked the grid to read the view again. */
async function gridReloads(act) {
  const grid = useGridStore();
  const before = grid.gridVersion;
  await act();
  await flushPromises();
  return grid.gridVersion - before;
}

beforeEach(() => {
  setActivePinia(createPinia());
  window.localStorage.clear();
  apiGet.mockReset();
  apiPatch.mockReset();
  apiPatch.mockResolvedValue({ data: {} });
  apiDelete.mockReset();
  apiDelete.mockResolvedValue({ data: {} });
});

describe("smart-set actions read the grid again (#2148)", () => {
  it("after Reset to automatic", async () => {
    const wrapper = await mountSidebar();
    expect(await gridReloads(() => wrapper.vm.resetSmartSet(SMART))).toBe(1);
  });

  it("after unlocking a smart set, not after locking one", async () => {
    const wrapper = await mountSidebar();
    expect(await gridReloads(() => wrapper.vm.toggleSetLock(LOCKED_SMART))).toBe(1);
    expect(await gridReloads(() => wrapper.vm.toggleSetLock(SMART))).toBe(0);
  });

  it("after changing a smart set's projects, not an ordinary set's", async () => {
    const wrapper = await mountSidebar();
    wrapper.vm.menuProjectId = 3;
    expect(
      await gridReloads(() => wrapper.vm.toggleSetProjectMembership(SMART.id)),
    ).toBe(1);
    expect(
      await gridReloads(() => wrapper.vm.toggleSetProjectMembership(PLAIN.id)),
    ).toBe(0);
  });

  // The set list may already have been read again without the project when
  // the delete returns, so the grid is read for any project.
  it("after deleting a project, even one no listed smart set names", async () => {
    const wrapper = await mountSidebar();
    expect(await gridReloads(() => wrapper.vm.projectDeleted(4))).toBe(1);
    expect(await gridReloads(() => wrapper.vm.projectDeleted(3))).toBe(1);
  });
});

// A refused change used to reach the console only, so the menu closed and the
// row stayed as it was with no reason given.
describe("a refused change to a set or person says why", () => {
  const ADA = { id: 5, name: "Ada", project_ids: [] };
  const errors = () =>
    useNoticeStore()
      .notices.filter((n) => n.level === "error")
      .map((n) => n.text);
  const refuse = (status, detail) =>
    apiPatch.mockRejectedValue({ response: { status, data: { detail } } });

  beforeEach(() => {
    vi.spyOn(console, "error").mockImplementation(() => {});
  });
  afterEach(() => vi.restoreAllMocks());

  it("names a locked set whose projects cannot change", async () => {
    const wrapper = await mountSidebar();
    wrapper.vm.menuProjectId = 3;
    refuse(423, { code: "set_locked", sets: [{ id: 8, name: "Frozen" }] });
    await wrapper.vm.toggleSetProjectMembership(LOCKED_SMART.id);
    expect(errors()).toEqual([
      "Couldn't change the projects of Frozen. It is locked; unlock it first.",
    ]);
  });

  it.each([
    ["a set's lock", (vm) => vm.toggleSetLock(PLAIN), "Couldn't lock Picks."],
    [
      "a set's icon",
      (vm) => vm.applySetAppearance(PLAIN.id, "star", null),
      "Couldn't change how that set looks.",
    ],
    [
      "a person's projects",
      (vm) => vm.toggleCharacterProjectMembership(ADA.id),
      "Couldn't change the projects of Ada.",
    ],
  ])("says %s was not saved", async (_, act, text) => {
    const wrapper = await mountSidebar();
    useEntityListsStore().lists.characters = [ADA];
    wrapper.vm.menuProjectId = 3;
    refuse(500, "The library is busy.");
    await act(wrapper.vm);
    expect(errors()).toEqual([`${text} The library is busy.`]);
  });

  it("says the share links may still work when they were not revoked", async () => {
    const wrapper = await mountSidebar();
    apiDelete.mockRejectedValue(new Error("Network Error"));
    wrapper.vm.openRevokeSharesDialog("picture_set", PLAIN.id, PLAIN.name);
    await wrapper.vm.confirmRevokeShares();
    expect(errors()).toEqual([
      "Couldn't revoke those share links. They may still work. Network Error",
    ]);
  });
});
