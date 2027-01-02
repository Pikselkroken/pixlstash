// "Add a library"'s "Yes, build this library" saves a `useFolderMappingStore`
// entry with `mode: "local_import"` and switches the active library, which
// ends in a full page reload (FolderMappingWizard.vue). This is the other side
// of that reload: SideBar has to notice the saved entry and reopen
// FolderMappingWizard on its own, because there is no click left to hang the
// wizard off of - the component that would have received one does not exist
// yet when the entry was saved.
//
// An ordinary reference-folder pending entry must NOT auto-open - that one
// only ever gets the "Finish organising…" row, unchanged, because its scan is
// already running server-side regardless of what this session does.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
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

vi.mock("vue-router", async () => {
  const { reactive } = await vi.importActual("vue");
  const route = reactive({
    query: {},
    params: {},
    path: "/",
    name: "all-pictures",
  });
  const { vi: vitest } = await import("vitest");
  return {
    useRoute: () => route,
    useRouter: () => ({
      push: vitest.fn(),
      replace: vitest.fn(),
      currentRoute: { value: { query: {} } },
    }),
  };
});

import { isReadOnly, sessionContext } from "../../utils/apiClient";
import SideBar from "./SideBar.vue";
import FolderMappingWizard from "../folders/FolderMappingWizard.vue";
import { useFolderMappingStore } from "../../stores/useFolderMappingStore";
import { useLibrariesStore } from "../../stores/useLibrariesStore";
import { useNoticeStore } from "../../stores/useNoticeStore";

const STORAGE_KEY = "pixlstash.pendingFolderMapping";

function lockedSetsNotice() {
  return useNoticeStore().notices.find(
    (n) => n.key === "folder-mapping-locked-sets",
  )?.text;
}

function respond() {
  return { data: [] };
}

async function mountSidebar() {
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
  return wrapper;
}

beforeEach(() => {
  window.localStorage.clear();
  setActivePinia(createPinia());
  isReadOnly.value = false;
  sessionContext.value = null;
  apiGet.mockReset().mockImplementation(() => Promise.resolve(respond()));
  vi.spyOn(console, "warn").mockImplementation(() => {});
  vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  vi.restoreAllMocks();
});

function activeLibraryAt(path) {
  useLibrariesStore().libraries = [
    { id: 1, name: "lib", path, is_active: true },
  ];
}

describe("a pending local_import entry", () => {
  const entry = {
    taskId: "",
    path: "/home/me/Pictures/Generations",
    label: "Generations",
    mode: "local_import",
  };

  it("auto-opens the wizard, pointed at that entry", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(entry));
    activeLibraryAt(entry.path);
    const wrapper = await mountSidebar();

    const wizard = wrapper.findComponent(FolderMappingWizard);
    expect(wizard.exists()).toBe(true);
    expect(wizard.props("open")).toBe(true);
    expect(wizard.props("resume")).toEqual(entry);

    wrapper.unmount();
  });

  it("auto-opens on a library still on its first import", async () => {
    // The real shape after "Yes, build this library": the server leaves a
    // pending library out of `libraries` and names its folder separately.
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(entry));
    apiGet.mockImplementation((url) =>
      Promise.resolve(
        url === "/libraries"
          ? {
              data: {
                libraries: [
                  { uuid: "o", name: "old", path: "/home/me/old", is_active: false },
                ],
                can_manage: true,
                importing_uuid: "i",
                importing_path: entry.path,
              },
            }
          : respond(),
      ),
    );
    // Through the store's own refresh, so the response field is what is tested.
    await useLibrariesStore().refresh();
    const wrapper = await mountSidebar();

    const wizard = wrapper.findComponent(FolderMappingWizard);
    expect(wizard.props("open")).toBe(true);
    expect(wizard.props("resume")).toEqual(entry);

    wrapper.unmount();
  });

  it("clears instead of reopening when its commit already completed", async () => {
    // Promotion reloads the page before the wizard's poll sees `completed`.
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ ...entry, commitTaskId: "commit-1" }),
    );
    apiGet.mockImplementation((url) =>
      Promise.resolve(
        String(url).includes("commit/status")
          ? { data: { status: "completed" } }
          : respond(),
      ),
    );
    activeLibraryAt(entry.path);
    const wrapper = await mountSidebar();

    expect(wrapper.findComponent(FolderMappingWizard).props("open")).toBe(
      false,
    );
    expect(useFolderMappingStore().pending).toBe(null);

    wrapper.unmount();
  });

  it("still reopens when its commit is still running", async () => {
    const saved = { ...entry, commitTaskId: "commit-1" };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(saved));
    apiGet.mockImplementation((url) =>
      Promise.resolve(
        String(url).includes("commit/status")
          ? { data: { status: "running" } }
          : respond(),
      ),
    );
    activeLibraryAt(entry.path);
    const wrapper = await mountSidebar();

    const wizard = wrapper.findComponent(FolderMappingWizard);
    expect(wizard.props("open")).toBe(true);
    expect(wizard.props("resume")).toEqual(saved);

    wrapper.unmount();
  });

  it("leaves an import the owner chose to organise later to the row", async () => {
    // Finishing that library reloads the page; reopening the wizard then would
    // ask again at once.
    const saved = { ...entry, commitTaskId: "commit-1" };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(saved));
    apiGet.mockImplementation((url) =>
      Promise.resolve(
        String(url).includes("commit/status")
          ? { data: { status: "deferred" } }
          : respond(),
      ),
    );
    activeLibraryAt(entry.path);
    const wrapper = await mountSidebar();

    const wizard = wrapper.findComponent(FolderMappingWizard);
    expect(wizard.props("open")).toBe(false);
    await wrapper.find(".sidebar-mapping-resume-row").trigger("click");
    await flushPromises();
    expect(wizard.props("open")).toBe(true);
    expect(wizard.props("resume")).toEqual({ ...saved, deferred: true });

    wrapper.unmount();
  });

  it("remembers that answer after a restart, when the server no longer does", async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ ...entry, commitTaskId: "commit-1" }),
    );
    let answer = () => Promise.resolve({ data: { status: "deferred" } });
    apiGet.mockImplementation((url) =>
      String(url).includes("commit/status")
        ? answer()
        : Promise.resolve(respond()),
    );
    activeLibraryAt(entry.path);
    (await mountSidebar()).unmount();

    // The next start: a new page on the same saved entry, and a server that
    // answers 404 because it keeps its commits in memory.
    setActivePinia(createPinia());
    activeLibraryAt(entry.path);
    answer = () => Promise.reject(new Error("Task not found"));
    const wrapper = await mountSidebar();

    const wizard = wrapper.findComponent(FolderMappingWizard);
    expect(wizard.props("open")).toBe(false);
    await wrapper.find(".sidebar-mapping-resume-row").trigger("click");
    await flushPromises();
    expect(wizard.props("open")).toBe(true);

    wrapper.unmount();
  });

  it("does not auto-open against a different library", async () => {
    // A stale entry from a folder added and cancelled earlier met a
    // re-attached vault and offered to "set up" a library already set up.
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(entry));
    activeLibraryAt("/home/me/Pictures/existing-vault");
    const wrapper = await mountSidebar();

    expect(wrapper.findComponent(FolderMappingWizard).props("open")).toBe(
      false,
    );
    expect(useFolderMappingStore().pending).toEqual(entry);

    wrapper.unmount();
  });

  it("does not auto-open while the library list has no path to compare", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(entry));
    const wrapper = await mountSidebar();

    expect(wrapper.findComponent(FolderMappingWizard).props("open")).toBe(
      false,
    );

    wrapper.unmount();
  });

  it("auto-opens once the matching library loads after mount", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(entry));
    const wrapper = await mountSidebar();
    expect(wrapper.findComponent(FolderMappingWizard).props("open")).toBe(
      false,
    );

    activeLibraryAt(entry.path + "/");
    await flushPromises();

    const wizard = wrapper.findComponent(FolderMappingWizard);
    expect(wizard.props("open")).toBe(true);
    expect(wizard.props("resume")).toEqual(entry);

    wrapper.unmount();
  });

  it("does not auto-open for a read-only session", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(entry));
    activeLibraryAt(entry.path);
    isReadOnly.value = true;
    const wrapper = await mountSidebar();

    expect(wrapper.findComponent(FolderMappingWizard).props("open")).toBe(
      false,
    );

    wrapper.unmount();
  });
});

describe("an ordinary reference-folder pending entry", () => {
  const reference = {
    taskId: "task-99",
    path: "/home/me/Pictures/External",
    label: "External",
    mode: "reference",
    commitTaskId: "commit-7",
  };
  function commitStatus(status) {
    apiGet.mockImplementation((url) => {
      if (String(url).includes("commit/status")) {
        return Promise.resolve({ data: { status } });
      }
      return Promise.resolve(respond());
    });
  }

  it("drops the resume row once its commit has completed", async () => {
    // The row renders from the same entry the auto-open settles, so a finished
    // commit must not leave a "Finish organising…" that reopens the wizard.
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(reference));
    commitStatus("completed");
    const wrapper = await mountSidebar();
    await flushPromises();

    expect(useFolderMappingStore().pending).toBe(null);
    expect(wrapper.find(".sidebar-mapping-resume-row").exists()).toBe(false);

    wrapper.unmount();
  });

  it("says so when its completed commit filed nothing into a locked set", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(reference));
    apiGet.mockImplementation((url) =>
      Promise.resolve(
        String(url).includes("commit/status")
          ? {
              data: {
                status: "completed",
                result: { skipped_locked_set_ids: [4, 9] },
              },
            }
          : respond(),
      ),
    );
    const wrapper = await mountSidebar();
    await flushPromises();

    expect(lockedSetsNotice()).toBe(
      "Nothing was filed into 2 locked sets - a locked set's members can't change until it is unlocked.",
    );

    wrapper.unmount();
  });

  it("asks again when a commit that was running has since completed", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(reference));
    commitStatus("running");
    const wrapper = await mountSidebar();
    await flushPromises();
    expect(useFolderMappingStore().pending).toEqual(reference);

    commitStatus("completed");
    await wrapper.find(".sidebar-mapping-resume-row").trigger("click");
    await flushPromises();

    expect(wrapper.findComponent(FolderMappingWizard).props("open")).toBe(
      false,
    );
    expect(useFolderMappingStore().pending).toBe(null);

    wrapper.unmount();
  });

  it("keeps the resume row while its commit is unfinished", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(reference));
    commitStatus("running");
    const wrapper = await mountSidebar();
    await flushPromises();

    expect(useFolderMappingStore().pending).toEqual(reference);
    await wrapper.find(".sidebar-mapping-resume-row").trigger("click");
    await flushPromises();
    expect(wrapper.findComponent(FolderMappingWizard).props("resume")).toEqual(
      reference,
    );

    wrapper.unmount();
  });

  it("names the folder, not its path, and can be dismissed", async () => {
    const unnamed = { ...reference, label: "" };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(unnamed));
    commitStatus("running");
    const wrapper = await mountSidebar();
    await flushPromises();

    const row = wrapper.find(".sidebar-mapping-resume-row");
    expect(row.find(".sidebar-list-label-text").text()).toBe(
      "Finish organising External…",
    );

    await wrapper.find('[data-testid="sidebar-mapping-dismiss"]').trigger("click");

    expect(useFolderMappingStore().pending).toBe(null);
    expect(window.localStorage.getItem(STORAGE_KEY)).toBe(null);
    expect(wrapper.find(".sidebar-mapping-resume-row").exists()).toBe(false);
    expect(wrapper.findComponent(FolderMappingWizard).props("open")).toBe(
      false,
    );

    wrapper.unmount();
  });

  it("does not auto-open - only the resume row offers it", async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        taskId: "task-99",
        path: "/home/me/Pictures/External",
        label: "External",
        mode: "reference",
      }),
    );
    const wrapper = await mountSidebar();

    expect(wrapper.findComponent(FolderMappingWizard).props("open")).toBe(
      false,
    );

    wrapper.unmount();
  });

  it("does not auto-open a legacy entry with no mode field either", async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        taskId: "task-1",
        path: "/home/me/Pictures/Old",
        label: "Old",
      }),
    );
    const wrapper = await mountSidebar();

    expect(wrapper.findComponent(FolderMappingWizard).props("open")).toBe(
      false,
    );

    wrapper.unmount();
  });
});

describe("no pending entry", () => {
  it("does not open the wizard", async () => {
    const wrapper = await mountSidebar();

    expect(wrapper.findComponent(FolderMappingWizard).props("open")).toBe(
      false,
    );

    wrapper.unmount();
  });
});

describe("a mapping the wizard committed", () => {
  it("says when it filed nothing into a locked set", async () => {
    const wrapper = await mountSidebar();
    const wizard = wrapper.findComponent(FolderMappingWizard);

    wizard.vm.$emit("committed", { skipped_locked_set_ids: [] });
    await flushPromises();
    expect(lockedSetsNotice()).toBeUndefined();

    wizard.vm.$emit("committed", { skipped_locked_set_ids: [4] });
    await flushPromises();
    expect(lockedSetsNotice()).toBe(
      "Nothing was filed into 1 locked set - a locked set's members can't change until it is unlocked.",
    );

    wrapper.unmount();
  });
});

describe("the loose-pictures offer for an empty library", () => {
  // App.vue asks twice in one tick (`library-empty`, then `library-loaded`)
  // and holds the telemetry question on the second answer, so the second
  // call must resolve only once the first has decided about the wizard.
  it("resolves every caller only once the wizard has been opened", async () => {
    const path = "/home/me/Pictures";
    activeLibraryAt(path);
    const libraries = useLibrariesStore();
    libraries.hasLoadedSuccessfully = true;
    libraries.canManage = true;
    let answer;
    apiGet.mockImplementation((url) =>
      url.includes("inspect")
        ? new Promise((resolve) => {
            answer = () => resolve({ data: { picture_count: 12 } });
          })
        : Promise.resolve(respond()),
    );
    const wrapper = await mountSidebar();

    const first = wrapper.vm.offerLoosePictures();
    let secondSettled = false;
    const second = wrapper.vm.offerLoosePictures().then(() => {
      secondSettled = true;
    });
    await flushPromises();
    expect(secondSettled).toBe(false);
    expect(useFolderMappingStore().wizardOpen).toBe(false);

    answer();
    await Promise.all([first, second]);
    expect(useFolderMappingStore().wizardOpen).toBe(true);
    expect(useFolderMappingStore().wizardResume).toEqual({
      path,
      mode: "local_import",
    });

    wrapper.unmount();
  });

  it("offers nothing when the library was only emptied into the scrapheap", async () => {
    // Select-all, delete: the grid is empty and the folder is full of the
    // library's own pictures. That is not a library to set up.
    const path = "/home/me/Pictures";
    activeLibraryAt(path);
    const libraries = useLibrariesStore();
    libraries.hasLoadedSuccessfully = true;
    libraries.canManage = true;
    apiGet.mockImplementation((url) => {
      if (url.includes("inspect")) {
        return Promise.resolve({ data: { picture_count: 12 } });
      }
      if (url.includes("SCRAPHEAP/summary")) {
        return Promise.resolve({ data: { image_count: 12 } });
      }
      return Promise.resolve(respond());
    });
    const wrapper = await mountSidebar();

    await wrapper.vm.offerLoosePictures();

    expect(useFolderMappingStore().wizardOpen).toBe(false);

    wrapper.unmount();
  });

  it("resumes the read the desktop startup screen already finished", async () => {
    // The startup screen reads the folder while the GPU runtime downloads, so
    // the wizard has a completed task to open on. Starting a second read here
    // is what put a progress bar over an empty grid.
    const path = "/home/me/Pictures";
    activeLibraryAt(path);
    const libraries = useLibrariesStore();
    libraries.hasLoadedSuccessfully = true;
    libraries.canManage = true;
    const readResult = { picture_count: 12, levels: [{ depth: 1, folders: [] }] };
    const takePendingMapping = vi.fn(async () => ({ path, result: readResult }));
    window.pixlstashDesktop = { takePendingMapping };
    const wrapper = await mountSidebar();

    await wrapper.vm.offerLoosePictures();

    expect(takePendingMapping).toHaveBeenCalledTimes(1);
    expect(useFolderMappingStore().wizardResume).toEqual({
      path,
      result: readResult,
      mode: "local_import",
    });

    delete window.pixlstashDesktop;
    wrapper.unmount();
  });

  it("still offers when a pending entry belongs to some other library", async () => {
    // The offer used to be gated on the raw `mappingStore.pending`, the same
    // unbounded localStorage flag the telemetry question was gated on. The
    // auto-open above deliberately refuses a `local_import` saved against a
    // library that is no longer the active one, so on an empty library the
    // owner got no wizard AND no offer - for the life of the install, since
    // nothing clears the entry. The guard beside it already read
    // `pendingForThisLibrary`; now this one does too.
    const path = "/home/me/Pictures";
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        taskId: "task-3",
        path: "/home/me/Pictures/detached",
        label: "detached",
        mode: "local_import",
      }),
    );
    activeLibraryAt(path);
    const libraries = useLibrariesStore();
    libraries.hasLoadedSuccessfully = true;
    libraries.canManage = true;
    apiGet.mockImplementation((url) =>
      url.includes("inspect")
        ? Promise.resolve({ data: { picture_count: 12 } })
        : Promise.resolve(respond()),
    );
    const wrapper = await mountSidebar();

    await wrapper.vm.offerLoosePictures();

    expect(useFolderMappingStore().wizardOpen).toBe(true);
    expect(useFolderMappingStore().wizardResume).toEqual({
      path,
      mode: "local_import",
    });

    wrapper.unmount();
  });

  it("still offers when the pending entry is a legacy reference read", async () => {
    // The second of the two classes the auto-open refuses, and the one a
    // previous fix here claimed to cover and did not: `pendingForThisLibrary`
    // returns a `reference` entry UNCHANGED, so gating on its truthiness still
    // refused the offer. An empty library plus a stale `reference` entry meant
    // no wizard and no offer - no way into the library at all, permanently.
    const path = "/home/me/Pictures";
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        taskId: "task-9",
        path: "/home/me/Pictures/External",
        label: "External",
        mode: "reference",
      }),
    );
    activeLibraryAt(path);
    const libraries = useLibrariesStore();
    libraries.hasLoadedSuccessfully = true;
    libraries.canManage = true;
    apiGet.mockImplementation((url) =>
      url.includes("inspect")
        ? Promise.resolve({ data: { picture_count: 12 } })
        : Promise.resolve(respond()),
    );
    const wrapper = await mountSidebar();

    await wrapper.vm.offerLoosePictures();

    expect(useFolderMappingStore().wizardOpen).toBe(true);
    expect(useFolderMappingStore().wizardResume).toEqual({
      path,
      mode: "local_import",
    });

    wrapper.unmount();
  });

  it("stays quiet when the pending entry is this library's own", async () => {
    // The control: an entry the auto-open WILL act on must still suppress the
    // offer, or the owner gets the wizard twice.
    const path = "/home/me/Pictures";
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ taskId: "task-4", path, label: "Pictures", mode: "local_import" }),
    );
    activeLibraryAt(path);
    const libraries = useLibrariesStore();
    libraries.hasLoadedSuccessfully = true;
    libraries.canManage = true;
    const inspect = vi.fn();
    apiGet.mockImplementation((url) => {
      if (url.includes("inspect")) {
        inspect();
        return Promise.resolve({ data: { picture_count: 12 } });
      }
      return Promise.resolve(respond());
    });
    const wrapper = await mountSidebar();

    await wrapper.vm.offerLoosePictures();

    expect(inspect).not.toHaveBeenCalled();

    wrapper.unmount();
  });

  it("resumes it when the parked path only differs by a trailing separator", async () => {
    // The parked path comes from the Electron shell's folder dialog and the
    // library path from the registry, so the two agree about the folder and
    // not always about how it is spelled. `===` threw the completed read away
    // and started a second one over an empty grid; `_samePath` - the helper
    // the pending-entry match beside it already uses - does not.
    const path = "/home/me/Pictures";
    activeLibraryAt(path);
    const libraries = useLibrariesStore();
    libraries.hasLoadedSuccessfully = true;
    libraries.canManage = true;
    const readResult = { picture_count: 12, levels: [{ depth: 1, folders: [] }] };
    window.pixlstashDesktop = {
      takePendingMapping: async () => ({ path: `${path}/`, result: readResult }),
    };
    const inspect = vi.fn();
    apiGet.mockImplementation((url) => {
      if (url.includes("inspect")) {
        inspect();
        return Promise.resolve({ data: { picture_count: 12 } });
      }
      return Promise.resolve(respond());
    });
    const wrapper = await mountSidebar();

    await wrapper.vm.offerLoosePictures();

    expect(useFolderMappingStore().wizardResume).toEqual({
      path,
      result: readResult,
      mode: "local_import",
    });
    expect(inspect).not.toHaveBeenCalled();

    delete window.pixlstashDesktop;
    wrapper.unmount();
  });

  it("opens nothing when the parked read found no pictures", async () => {
    // A GPU first run parks its read even for a new, empty folder. Opening
    // the wizard on it asked to set up a library with nothing in it. The
    // inspect still runs, and it decides, like it does without a parked read.
    const path = "/home/me/Pictures";
    activeLibraryAt(path);
    const libraries = useLibrariesStore();
    libraries.hasLoadedSuccessfully = true;
    libraries.canManage = true;
    window.pixlstashDesktop = {
      takePendingMapping: async () => ({
        path,
        result: { picture_count: 0, folder_count: 0, levels: [] },
      }),
    };
    const inspect = vi.fn();
    apiGet.mockImplementation((url) => {
      if (url.includes("inspect")) {
        inspect();
        return Promise.resolve({ data: { picture_count: 0 } });
      }
      return Promise.resolve(respond());
    });
    const wrapper = await mountSidebar();

    await wrapper.vm.offerLoosePictures();

    expect(inspect).toHaveBeenCalledTimes(1);
    expect(useFolderMappingStore().wizardOpen).toBe(false);

    delete window.pixlstashDesktop;
    wrapper.unmount();
  });

  it("ignores a parked read of some other folder", async () => {
    const path = "/home/me/Pictures";
    activeLibraryAt(path);
    const libraries = useLibrariesStore();
    libraries.hasLoadedSuccessfully = true;
    libraries.canManage = true;
    window.pixlstashDesktop = {
      takePendingMapping: async () => ({
        path: "/home/me/Elsewhere",
        result: { levels: [] },
      }),
    };
    apiGet.mockImplementation((url) =>
      url.includes("inspect")
        ? Promise.resolve({ data: { picture_count: 12 } })
        : Promise.resolve(respond()),
    );
    const wrapper = await mountSidebar();

    await wrapper.vm.offerLoosePictures();

    expect(useFolderMappingStore().wizardResume).toEqual({
      path,
      mode: "local_import",
    });

    delete window.pixlstashDesktop;
    wrapper.unmount();
  });

  // The empty library's button once the offer has been dismissed: the way
  // back in is the same wizard, never "Add a library" over the library's own
  // folder.
  it("chooseLibraryFolder opens the local_import wizard over a folder that holds pictures", async () => {
    const path = "/home/me/Pictures";
    activeLibraryAt(path);
    const libraries = useLibrariesStore();
    libraries.hasLoadedSuccessfully = true;
    libraries.canManage = true;
    apiGet.mockImplementation((url) =>
      url.includes("inspect")
        ? Promise.resolve({ data: { picture_count: 12 } })
        : Promise.resolve(respond()),
    );
    const wrapper = await mountSidebar();

    await wrapper.vm.chooseLibraryFolder();

    expect(useFolderMappingStore().rootPictureCount).toBe(12);
    expect(useFolderMappingStore().wizardResume).toEqual({
      path,
      mode: "local_import",
    });

    wrapper.unmount();
  });

  it("chooseLibraryFolder resumes this library's pending entry instead of reading again", async () => {
    const path = "/home/me/Pictures";
    const entry = { taskId: "task-4", path, label: "Pictures", mode: "local_import" };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(entry));
    activeLibraryAt(path);
    const libraries = useLibrariesStore();
    libraries.hasLoadedSuccessfully = true;
    libraries.canManage = true;
    const wrapper = await mountSidebar();
    useFolderMappingStore().closeWizard();

    await wrapper.vm.chooseLibraryFolder();

    expect(useFolderMappingStore().wizardOpen).toBe(true);
    expect(useFolderMappingStore().wizardResume).toEqual(entry);

    wrapper.unmount();
  });
});
