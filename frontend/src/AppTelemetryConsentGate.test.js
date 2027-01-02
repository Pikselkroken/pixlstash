// When the privacy question is allowed on screen.
//
// It waits for two things: the library's first count (so the question does not
// land over a still-loading grid) and the folder-mapping wizard being closed
// (so two modals do not stack on a first run). It used to wait on a third -
// `useFolderMappingStore.pending` - and that one has no end. The entry is
// localStorage-backed, and the sidebar's auto-open deliberately refuses two
// whole classes of it: a `local_import` saved against a library that is no
// longer the active one, and a legacy `reference` entry. For those, no wizard
// ever opens, `pending` never clears, and the question was suppressed for the
// life of the install.
//
// It fails CLOSED - `telemetry_send_install_id` defaults false - so what was
// lost was the prompt, not the choice. Still a bug: the owner is never asked.

import { describe, it, expect, afterEach, beforeEach, vi } from "vitest";
import { watch } from "vue";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";

const nav = vi.hoisted(() => ({ route: null }));
vi.mock("vue-router", async () => {
  const { reactive } = await vi.importActual("vue");
  const { vi: vitest } = await import("vitest");
  nav.route = reactive({ path: "/", name: "all-pictures", params: {}, query: {} });
  return {
    useRoute: () => nav.route,
    useRouter: () => ({
      push: vitest.fn().mockResolvedValue(undefined),
      replace: vitest.fn().mockResolvedValue(undefined),
      currentRoute: { value: nav.route },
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

// The owner of this library has never answered the question, which is what
// makes `useAppConfig` call back and open the dialog in the first place.
vi.mock("./api/config", () => ({
  getUserConfig: vi.fn(async () => ({
    data: {
      sort: "date",
      thumbnail: 256,
      check_for_updates: null,
      telemetry_send_install_id: false,
      telemetry_consent_prompted: false,
    },
  })),
  patchUserConfig: vi.fn(async () => ({ data: {} })),
}));

vi.mock("./api/telemetry", () => ({
  getInstallId: vi.fn(async () => ({ is_new_install: true })),
}));

import App from "./App.vue";
import TelemetryConsentDialog from "./components/dialogs/TelemetryConsentDialog.vue";
import ImageGrid from "./components/views/ImageGrid.vue";
import { getInstallId } from "./api/telemetry";
import { useFolderMappingStore } from "./stores/useFolderMappingStore";
import { useGuideStore } from "./stores/useGuideStore";
import CharacterSheetsDialog from "./components/io/CharacterSheetsDialog.vue";
import LocationAnglesDialog from "./components/io/LocationAnglesDialog.vue";
import { useLocationDrawStore } from "./stores/useLocationDrawStore";
import { useNoticeStore } from "./stores/useNoticeStore";
import { useProjectStore } from "./stores/useProjectStore";
import { useSelectionStore } from "./stores/useSelectionStore";
import { sessionContext } from "./utils/apiClient";
import { useOperationStore } from "./stores/useOperationStore";
import {
  keepFullRestoreFailure,
  takeFullRestoreFailure,
} from "./utils/fullRestoreTransition";

const STORAGE_KEY = "pixlstash.pendingFolderMapping";

// The one child App.vue calls INTO rather than only renders. A bare stub has
// no `refreshSidebar`, and the mount-time call would reject unhandled.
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

/** Mount App with every child stubbed; only App.vue's own logic runs. */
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

/** Answer the grid's first count, the way ImageGrid does. */
async function libraryLoaded(wrapper, { empty = false } = {}) {
  wrapper.findComponent(ImageGrid).vm.$emit("library-loaded", { empty });
  await flushPromises();
  await flushPromises();
}

const consentOpen = (wrapper) =>
  wrapper.findComponent(TelemetryConsentDialog).props("open");

beforeEach(() => {
  window.localStorage.clear();
  setActivePinia(createPinia());
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ({ json: async () => ({}) })),
  );
  vi.stubGlobal("WebSocket", class {
    static OPEN = 1;
    constructor() {
      this.readyState = 1;
    }
    send() {}
    close() {}
  });
  vi.spyOn(console, "warn").mockImplementation(() => {});
  vi.spyOn(console, "error").mockImplementation(() => {});
});

describe("the privacy question", () => {
  it("opens once the library has been counted", async () => {
    const wrapper = await mountApp();
    expect(consentOpen(wrapper)).toBe(false);

    await libraryLoaded(wrapper);

    expect(consentOpen(wrapper)).toBe(true);
    wrapper.unmount();
  });

  it("still opens with a pending folder mapping nothing will ever act on", async () => {
    // A `local_import` entry for a library that is not the active one: the
    // sidebar's auto-open refuses it by design, so no wizard is coming and
    // nothing will ever clear the entry.
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        taskId: "task-7",
        path: "/home/me/Pictures/detached",
        label: "detached",
        mode: "local_import",
      }),
    );
    const wrapper = await mountApp();
    await libraryLoaded(wrapper);

    expect(useFolderMappingStore().pending).not.toBeNull();
    expect(consentOpen(wrapper)).toBe(true);
    wrapper.unmount();
  });

  it("waits while the folder-mapping wizard is actually on screen", async () => {
    const wrapper = await mountApp();
    const mapping = useFolderMappingStore();
    mapping.openWizard(null);
    await libraryLoaded(wrapper);

    expect(consentOpen(wrapper)).toBe(false);

    mapping.closeWizard();
    await flushPromises();
    expect(consentOpen(wrapper)).toBe(true);
    wrapper.unmount();
  });
});

describe("the Guide's welcome", () => {
  it("waits for the privacy question to be answered", async () => {
    // The config is in, but the dialog's own request is still on its way.
    let answerInstallId;
    getInstallId.mockImplementationOnce(
      () => new Promise((resolve) => (answerInstallId = resolve)),
    );
    const wrapper = await mountApp();
    wrapper
      .findComponent(ImageGrid)
      .vm.$emit("library-loaded", { empty: false, pictures: 12 });
    await flushPromises();
    await flushPromises();
    expect(useGuideStore().welcome).toBeNull();

    answerInstallId({ is_new_install: true });
    await flushPromises();
    expect(consentOpen(wrapper)).toBe(true);
    expect(useGuideStore().welcome).toBeNull();

    wrapper.findComponent(TelemetryConsentDialog).vm.$emit("decide", {
      check_for_updates: false,
      telemetry_consent_prompted: true,
    });
    await flushPromises();
    expect(consentOpen(wrapper)).toBe(false);
    expect(useGuideStore().welcome).not.toBeNull();
    wrapper.unmount();
  });
});

describe("the location draw", () => {
  it("passes the place to the location sheet for this opening only", async () => {
    const wrapper = await mountApp();
    useLocationDrawStore().openFor(null);
    await flushPromises();
    const draft = { description: "a walled garden" };
    wrapper.getComponent(LocationAnglesDialog).vm.$emit("sheet", draft);
    await flushPromises();
    const sheets = wrapper.getComponent(CharacterSheetsDialog);
    expect(sheets.props()).toMatchObject({ open: true, kind: "location", locationDraft: draft });
    sheets.vm.$emit("close");
    await flushPromises();
    expect(sheets.props("locationDraft")).toBeNull();
    wrapper.unmount();
  });


  const LOCATION = { id: 30, name: "The pub", description: "a pub", picture_ids: [31] };

  it("goes back to what opened the dialog when it closes", async () => {
    const wrapper = await mountApp();
    const opener = document.createElement("button");
    document.body.appendChild(opener);
    opener.focus();
    useLocationDrawStore().openFor(null);
    await flushPromises();
    wrapper.findComponent(LocationAnglesDialog).vm.$emit("close");
    await flushPromises();
    expect(document.activeElement).toBe(opener);
    wrapper.unmount();
    opener.remove();
  });

  it("falls to the Studio's row for the location when nothing had focus", async () => {
    const wrapper = await mountApp();
    const row = document.createElement("button");
    row.setAttribute("data-testid", "studio-item-location-30");
    document.body.appendChild(row);
    // The menu item that opened it is gone: focus is on body.
    document.activeElement?.blur?.();
    useLocationDrawStore().openFor(LOCATION);
    await flushPromises();
    wrapper.findComponent(LocationAnglesDialog).vm.$emit("close");
    await flushPromises();
    expect(document.activeElement).toBe(row);
    wrapper.unmount();
    row.remove();
  });

  it("falls to the Studio's Locations row for a new location when nothing had focus", async () => {
    const wrapper = await mountApp();
    const row = document.createElement("button");
    row.setAttribute("data-testid", "studio-row-locations");
    document.body.appendChild(row);
    document.activeElement?.blur?.();
    useLocationDrawStore().openFor(null);
    await flushPromises();
    wrapper.findComponent(LocationAnglesDialog).vm.$emit("close");
    await flushPromises();
    expect(document.activeElement).toBe(row);
    wrapper.unmount();
    row.remove();
  });
});

describe("a full restore that failed before the reload", () => {
  it("says why once the app is back", async () => {
    keepFullRestoreFailure("The archived hub is not readable.");
    await mountApp();

    expect(useNoticeStore().notices).toContainEqual(
      expect.objectContaining({
        level: "error",
        text: "Restore failed: The archived hub is not readable.",
      }),
    );
    // Shown once: the next reload finds nothing.
    expect(takeFullRestoreFailure()).toBeNull();
  });
});

// The grid loads its list again, from the top, whenever the selection changes.
// Opening a picture adds `?overlay=` to the address and closing it takes it
// away, so neither may change what a guest has selected.
describe("a guest opening and closing a picture", () => {
  const atRoute = (name, params = {}, query = {}) =>
    Object.assign(nav.route, { name, params, query });

  afterEach(() => {
    sessionContext.value = null;
    atRoute("all-pictures");
  });

  it.each([
    ["a set link", "picture_set", 3, "set", { id: "3" }],
    ["a person link", "character", 9, "character", { id: "9" }],
    ["an older person link, on /", "character", 9, "all-pictures", {}],
    ["a project link", "project", 5, "project", { id: "5" }],
    [
      "a person in a shared project",
      "project",
      5,
      "project-character",
      { projectId: "5", id: "7" },
    ],
    [
      "a set in a shared project",
      "project",
      5,
      "project-set",
      { projectId: "5", id: "3" },
    ],
  ])("keeps the selection for %s", async (_, type, id, name, params) => {
    sessionContext.value = {
      is_owner: false,
      scope: "READ",
      resource_type: type,
      resource_id: id,
    };
    atRoute(name, params);
    const wrapper = await mountApp();
    const selection = useSelectionStore();
    const changes = [];
    const stop = watch(
      () => [
        selection.selectedCharacter,
        selection.selectedCharacterIds,
        selection.selectedSet,
        selection.selectedSetIds,
      ],
      (now) => changes.push(now),
      { flush: "sync" },
    );

    atRoute(name, params, { overlay: "12" });
    await flushPromises();
    atRoute(name, params);
    await flushPromises();

    expect(changes).toEqual([]);
    stop();
    wrapper.unmount();
  });

  it("puts a project guest in their project on a page the address says nothing for", async () => {
    sessionContext.value = {
      is_owner: false,
      scope: "READ",
      resource_type: "project",
      resource_id: 5,
    };
    atRoute("no-grid-here");
    const wrapper = await mountApp();

    expect(useProjectStore().projectViewMode).toBe("project");
    expect(useProjectStore().selectedProjectId).toBe(5);
    wrapper.unmount();
  });
});

describe("the undo receipt across a route change", () => {
  const receipt = () =>
    useOperationStore().buildReceipt(
      {
        id: 10,
        batch_id: null,
        created_at: "2026-07-29T12:00:00",
        op_type: "pictures.delete",
        target_count: 1,
        origin_client_id: "me",
        undoable: true,
        status: "applied",
        summary: "Deleted 1 picture",
      },
      "did",
    );

  async function mountAt(fullPath) {
    nav.route.fullPath = fullPath;
    const wrapper = await mountApp();
    useOperationStore().showReceipt(receipt());
    return wrapper;
  }

  it("stays while the lightbox steps to the next picture", async () => {
    // A delete in the lightbox steps on to the next picture, and the step
    // writes that picture into ?overlay=. The receipt is the only way back.
    const wrapper = await mountAt("/set/4?overlay=12&sort=date");
    nav.route.fullPath = "/set/4?overlay=13&sort=date";
    await flushPromises();
    expect(useOperationStore().receipt).not.toBeNull();
    wrapper.unmount();
  });

  it("goes when the view behind the lightbox changes", async () => {
    const wrapper = await mountAt("/set/4?overlay=12");
    nav.route.fullPath = "/set/5?overlay=13";
    await flushPromises();
    expect(useOperationStore().receipt).toBeNull();
    wrapper.unmount();
  });
});
