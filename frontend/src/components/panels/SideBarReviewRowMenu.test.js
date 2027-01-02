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

// Mutable, so a test can put the sidebar on a route other than the default.
const nav = vi.hoisted(() => ({ route: null }));
vi.mock("vue-router", async () => {
  const { reactive } = await vi.importActual("vue");
  const { vi: vitest } = await import("vitest");
  nav.route = reactive({
    query: {},
    params: {},
    path: "/",
    name: "all-pictures",
  });
  return {
    useRoute: () => nav.route,
    useRouter: () => ({
      push: vitest.fn(),
      replace: vitest.fn(),
      currentRoute: { value: { query: {} } },
    }),
  };
});

import { useReviewSessionsStore } from "../../stores/useReviewSessionsStore";
import SideBar from "./SideBar.vue";

// The sidebar's open-review rows: the row menu (right-click and Shift+F10) with
// its Continue review and End review… verbs. End goes through the shared
// ReviewEndDialog, whose Keep files the receipt (archiveSession).
//
// The harness is SideBarCharacterRowActive's: the same module mocks and a
// shallow mount. The menu and the dialog are Teleported to the body, so these
// helpers read the document rather than the wrapper.

const REVIEW = { id: 5, tag: "hair", scope: {}, stats: { found: 4 }, progress: { done: 2 } };

const ADA = { id: 7, name: "Ada", image_count: 3, project_image_count: 3 };
const BEACH = { id: 4, name: "Beach", image_count: 2, project_image_count: 2 };

function respond(url) {
  const u = String(url ?? "");
  if (u.includes("/characters")) return { data: [ADA] };
  if (u.includes("/projects")) return { data: [] };
  if (u.includes("/picture_sets")) return { data: [BEACH] };
  if (u.includes("/summary")) return { data: { image_count: 0 } };
  return { data: [] };
}

// AppDialog without Vuetify: its slots while open, and the title it is given.
const AppDialogStub = {
  props: ["open", "title"],
  emits: ["close"],
  template: `<div v-if="open" class="app-dialog"><h2>{{ title }}</h2><slot /><div class="app-dialog__footer"><slot name="footer" /></div></div>`,
};

async function mountWithReviews(sessions = [REVIEW]) {
  apiGet.mockImplementation(async (url) => respond(url));
  const reviews = useReviewSessionsStore();
  reviews.overlayOpen = true;
  reviews.sessions = sessions;
  const abort = vi.spyOn(reviews, "abortSession").mockResolvedValue();
  const undo = vi.spyOn(reviews, "undoChangesAndAbort").mockResolvedValue();
  const archive = vi.spyOn(reviews, "archiveSession").mockResolvedValue();
  const open = vi.spyOn(reviews, "openSession").mockImplementation(() => {});
  const wrapper = mount(SideBar, {
    shallow: true,
    props: { backendUrl: "/api/v1" },
    attachTo: document.body,
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
      // Teleports are flattened in place, and the end dialog is the real one
      // over a passthrough AppDialog (its Vuetify overlay is tested in
      // ReviewEndDialog.test.js): open renders its slots, close is its emit.
      stubs: {
        teleport: { template: '<div class="tp"><slot /></div>' },
        ReviewEndDialog: false,
        AppButton: false,
        AppDialog: AppDialogStub,
      },
    },
  });
  for (let i = 0; i < 5; i += 1) await flushPromises();
  return { wrapper, reviews, abort, undo, archive, open };
}

function rowOf(wrapper, tag) {
  return wrapper
    .findAll(".sidebar-review-session:not(.sidebar-review-new)")
    .find((b) => b.text().includes(tag));
}

function menuItem(label) {
  return [...document.querySelectorAll(".sidebar-ctx-menu .ctx-item")].find(
    (b) => b.textContent.includes(label),
  );
}

function dialog() {
  return document.querySelector(".app-dialog");
}

function dialogAction(label) {
  return [...document.querySelectorAll(".app-dialog__footer button")].find((b) =>
    b.textContent.trim().startsWith(label),
  );
}

beforeEach(() => {
  setActivePinia(createPinia());
});

describe("sidebar review row menu", () => {
  it("right-click offers Continue review and End review…, and no Abort or Archive", async () => {
    const { wrapper } = await mountWithReviews();
    await rowOf(wrapper, "hair").trigger("contextmenu");
    await flushPromises();

    expect(menuItem("Continue review")).toBeDefined();
    expect(menuItem("End review")).toBeDefined();
    expect(menuItem("Abort review")).toBeUndefined();
    expect(menuItem("Archive review")).toBeUndefined();
    wrapper.unmount();
  });

  it("Continue review opens that review", async () => {
    const { wrapper, open } = await mountWithReviews();
    await rowOf(wrapper, "hair").trigger("contextmenu");
    await flushPromises();
    menuItem("Continue review").click();
    await flushPromises();

    expect(open).toHaveBeenCalledWith(5);
    expect(dialog()).toBeNull();
    wrapper.unmount();
  });

  it("offers no Continue review for the review already on screen", async () => {
    const { wrapper, reviews } = await mountWithReviews();
    reviews.view = { type: "session", id: 5 };
    await rowOf(wrapper, "hair").trigger("contextmenu");
    await flushPromises();

    expect(menuItem("Continue review")).toBeUndefined();
    expect(menuItem("End review")).toBeDefined();
    wrapper.unmount();
  });

  it("End review… opens the dialog; Keep files the receipt for that id", async () => {
    const { wrapper, abort, undo, archive } = await mountWithReviews();
    await rowOf(wrapper, "hair").trigger("contextmenu");
    await flushPromises();
    menuItem("End review").click();
    for (let i = 0; i < 5; i += 1) await flushPromises();

    expect(dialog()).not.toBeNull();
    expect(dialog().textContent).toContain("hair");
    dialogAction("Keep").click();
    await flushPromises();

    expect(archive).toHaveBeenCalledTimes(1);
    expect(archive).toHaveBeenCalledWith(5);
    expect(abort).not.toHaveBeenCalled();
    expect(undo).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("Cancel in the end dialog calls nothing", async () => {
    const { wrapper, abort, undo, archive } = await mountWithReviews();
    await rowOf(wrapper, "hair").trigger("contextmenu");
    await flushPromises();
    menuItem("End review").click();
    for (let i = 0; i < 5; i += 1) await flushPromises();

    dialogAction("Cancel").click();
    for (let i = 0; i < 5; i += 1) await flushPromises();

    expect(dialog()).toBeNull();
    expect(abort).not.toHaveBeenCalled();
    expect(undo).not.toHaveBeenCalled();
    expect(archive).not.toHaveBeenCalled();
    // Focus goes back to the row the menu was opened from.
    expect(document.activeElement).toBe(rowOf(wrapper, "hair").element);
    wrapper.unmount();
  });

  it("Shift+F10 on the row opens the same menu, focused", async () => {
    const { wrapper } = await mountWithReviews();
    rowOf(wrapper, "hair").element.focus();
    await rowOf(wrapper, "hair").trigger("keydown", { key: "F10", shiftKey: true });
    await flushPromises();

    expect(document.querySelector(".sidebar-ctx-menu")).not.toBeNull();
    expect(menuItem("End review")).toBeDefined();
    expect(document.activeElement).toBe(menuItem("Continue review"));
    wrapper.unmount();
  });
});

// The row menu is built by hand and Teleported to the body, so its items leave
// the page when it closes. Focus goes back to the row it was opened on; the
// dialog an item opens (Share, New project) then reads the row as its opener
// and returns there on close, instead of leaving focus on <body>.
describe("sidebar row menu focus", () => {
  function allMediaRow(wrapper) {
    return wrapper
      .findAll("button.sidebar-list-item")
      .find((b) => b.text().includes("All media"));
  }

  it("leaves focus on the row when Share opens its dialog", async () => {
    const { wrapper } = await mountWithReviews();
    const row = allMediaRow(wrapper);
    row.element.focus();
    await row.trigger("contextmenu");
    await flushPromises();
    const share = [...document.querySelectorAll(".sidebar-ctx-menu .ctx-item")].find(
      (b) => /(^|\s)Share$/.test(b.textContent.trim()),
    );
    share.focus();
    share.click();
    await flushPromises();

    expect(document.querySelector(".sidebar-ctx-menu")).toBeNull();
    expect(document.activeElement).toBe(row.element);
    wrapper.unmount();
  });

  it("gives focus back to the row on Escape", async () => {
    const { wrapper } = await mountWithReviews();
    const row = rowOf(wrapper, "hair");
    row.element.focus();
    await row.trigger("contextmenu");
    await flushPromises();
    menuItem("End review").focus();
    document.activeElement.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
    );
    await flushPromises();

    expect(document.querySelector(".sidebar-ctx-menu")).toBeNull();
    expect(document.activeElement).toBe(row.element);
    wrapper.unmount();
  });

  // The empty-space menu opens on the list itself, which holds every row. Its
  // focus return must not pick the list's first button ("All media").
  it("gives focus back to the focused row after Escape in the empty-space menu", async () => {
    const { wrapper } = await mountWithReviews();
    const row = rowOf(wrapper, "hair");
    row.element.focus();
    await wrapper.find(".sidebar-scroll").trigger("contextmenu");
    await flushPromises();
    document.querySelector(".sidebar-ctx-menu .ctx-item").focus();
    document.activeElement.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
    );
    await flushPromises();

    expect(document.querySelector(".sidebar-ctx-menu")).toBeNull();
    expect(document.activeElement).not.toBe(allMediaRow(wrapper).element);
    expect(document.activeElement).toBe(row.element);
    wrapper.unmount();
  });
});

// Every row with a right-click menu opens it from the Menu key and Shift+F10
// too. The native contextmenu those keys fire opened it with focus left on the
// row, so ArrowDown moved the grid's cursor and selection behind the open menu.
describe("sidebar row menus from the keyboard", () => {
  const ROWS = {
    "a person row": (w) => w.find('[data-tour-row="character:7"]'),
    "a set row": (w) => w.find('[data-tour-row="set:4"]'),
    "the All media row": (w) =>
      w.findAll("button.sidebar-list-item").find((b) => b.text().includes("All media")),
    "the Sets header": (w) =>
      w
        .findAll(".sidebar-section-header")
        .find((h) => h.text().includes("Sets"))
        .find("button"),
  };

  async function openFromKey(rowName, init) {
    const { wrapper } = await mountWithReviews();
    wrapper.vm.refreshSidebar();
    for (let i = 0; i < 5; i += 1) await flushPromises();
    const row = ROWS[rowName](wrapper);
    row.element.focus();
    await row.trigger("keydown", init);
    await flushPromises();
    return { wrapper, row };
  }

  const liveItems = () =>
    [...document.querySelectorAll(".sidebar-ctx-menu .ctx-item")].filter(
      (b) =>
        b.closest(".ctx-menu, .ctx-submenu")?.classList.contains("sidebar-ctx-menu") &&
        !b.disabled &&
        !b.classList.contains("ctx-item--disabled"),
    );

  it.each([
    ["a person row", "Shift+F10", { key: "F10", shiftKey: true }],
    ["a set row", "the Menu key", { key: "ContextMenu" }],
    ["the All media row", "Shift+F10", { key: "F10", shiftKey: true }],
    ["the Sets header", "the Menu key", { key: "ContextMenu" }],
  ])("%s opens its menu from %s with focus on the first item", async (rowName, _key, init) => {
    const { wrapper, row } = await openFromKey(rowName, init);

    expect(document.querySelector(".sidebar-ctx-menu")).not.toBeNull();
    expect(document.activeElement).toBe(liveItems()[0]);

    document.activeElement.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
    );
    await flushPromises();
    expect(document.querySelector(".sidebar-ctx-menu")).toBeNull();
    expect(document.activeElement).toBe(row.element);
    wrapper.unmount();
  });

  it("the person menu is the one its right-click opens", async () => {
    const { wrapper } = await openFromKey("a person row", { key: "ContextMenu" });
    try {
      // Only the person menu offers the face clusters.
      expect(menuItem("Faces and reference cluster")).toBeDefined();
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps the arrows in the menu, away from the grid", async () => {
    const { wrapper } = await openFromKey("a set row", { key: "F10", shiftKey: true });
    const windowKeys = vi.fn();
    window.addEventListener("keydown", windowKeys);
    try {
      const [first, second] = liveItems();
      expect(document.activeElement).toBe(first);
      first.dispatchEvent(
        new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }),
      );
      expect(document.activeElement).toBe(second);
      expect(windowKeys).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener("keydown", windowKeys);
      wrapper.unmount();
    }
  });

  it("a right-click leaves focus on the row", async () => {
    const { wrapper } = await mountWithReviews();
    wrapper.vm.refreshSidebar();
    for (let i = 0; i < 5; i += 1) await flushPromises();
    const row = ROWS["a set row"](wrapper);
    row.element.focus();
    await row.trigger("contextmenu");
    await flushPromises();

    expect(document.querySelector(".sidebar-ctx-menu")).not.toBeNull();
    expect(document.activeElement).toBe(row.element);
    wrapper.unmount();
  });

  it("leaves Shift+F10 in the find field to the field", async () => {
    const { wrapper } = await mountWithReviews();
    const field = wrapper.find(".sidebar-find-input");
    field.element.focus();
    await field.trigger("keydown", { key: "F10", shiftKey: true });
    await flushPromises();

    expect(document.querySelector(".sidebar-ctx-menu")).toBeNull();
    expect(document.activeElement).toBe(field.element);
    wrapper.unmount();
  });
});
