// A folder click and what the URL says afterwards.
//
// The sidebar's folder tree emits `{referenceFolderId, pathPrefix, label}` for
// EVERY node, `rfId` included, so a subfolder click
// and its folder's root click differ only in `pathPrefix`. The route builder
// keyed off the id alone, so both pushed `/ref-folder/5` and the subfolder
// vanished from the URL: a reload or a shared link landed one level up, on the
// whole folder, showing pictures the person had just navigated away from.
//
// The id still owns the payload (`useViewStore.applyView` refuses to overwrite
// a folder route's filter from `?path=`, or `reference_folder_id` would drop
// out of the grid query); `?path=` only says which folder INSIDE it is open.
// The sidebar half of the round trip is `SideBarFolderRouteRestore.test.js`.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { defineComponent, h, ref } from "vue";
import { mount } from "@vue/test-utils";

const nav = vi.hoisted(() => ({ route: null, push: null, replace: null }));
vi.mock("vue-router", async () => {
  const { reactive } = await vi.importActual("vue");
  const { vi: vitest } = await import("vitest");
  nav.route = reactive({
    path: "/",
    name: "all-pictures",
    params: {},
    query: {},
  });
  nav.push = vitest.fn();
  nav.replace = vitest.fn();
  return {
    useRoute: () => nav.route,
    useRouter: () => ({
      push: nav.push,
      replace: nav.replace,
      currentRoute: { value: nav.route },
    }),
  };
});

import { useAppNavigation } from "./useAppNavigation";
import { useAppEntityActions } from "./useAppEntityActions";
import { useProjectStore } from "../stores/useProjectStore";
import { useSelectionStore } from "../stores/useSelectionStore";

function mountNav() {
  let api = null;
  const wrapper = mount(
    defineComponent({
      setup() {
        const navigation = useAppNavigation();
        const actions = useAppEntityActions({
          gridContainer: ref(null),
          refreshSidebar: () => {},
          // As App.vue wires the two.
          onViewReset: () => navigation.pushRouteForCurrentSelection(),
        });
        api = { ...navigation, ...actions };
        return () => h("div");
      },
    }),
  );
  return { wrapper, api };
}

const ROOT = "/home/me/library/refs";
const SUB = "/home/me/library/refs/2024/summer";
/** SUB said the way the URL now says it: relative to the folder the id names. */
const SUBTAIL = "2024/summer";

beforeEach(() => {
  setActivePinia(createPinia());
  nav.route.name = "all-pictures";
  nav.route.path = "/";
  nav.route.query = {};
  nav.push.mockReset().mockReturnValue(Promise.resolve());
  nav.replace.mockReset().mockReturnValue(Promise.resolve());
});

describe("a reference-folder click", () => {
  it("keeps the subfolder in the URL, relative to the folder", () => {
    // `subPath`, not `pathPrefix`: the id already names the folder, so the
    // query only has to say which folder inside it. Repeating the absolute
    // path put the owner's folder tree in the address bar and in their browser
    // history for no navigational gain (#1206 item 9).
    const { wrapper, api } = mountNav();

    api.handleSelectFolder({
      referenceFolderId: 5,
      pathPrefix: SUB,
      subPath: SUBTAIL,
      label: "summer",
    });

    expect(nav.push).toHaveBeenCalledWith({
      name: "ref-folder",
      params: { id: "5" },
      query: { path: SUBTAIL },
    });
    expect(JSON.stringify(nav.push.mock.calls)).not.toContain(ROOT);

    wrapper.unmount();
  });

  it("names the folder root with no query at all", () => {
    // The root row's click carries `pathPrefix: folder.folder` and no
    // `subPath`, because the root is not inside itself. `/ref-folder/5` says
    // everything there is to say.
    const { wrapper, api } = mountNav();

    api.handleSelectFolder({
      referenceFolderId: 5,
      pathPrefix: ROOT,
      label: "refs",
    });

    expect(nav.push).toHaveBeenCalledWith({
      name: "ref-folder",
      params: { id: "5" },
      query: {},
    });

    wrapper.unmount();
  });

  it("keeps the Inbox on its own route", () => {
    // The Inbox facet is a grid view of its own: a selection change made while
    // it shows (or Back onto it) keeps `/inbox`.
    const { wrapper, api } = mountNav();

    api.handleSelectFolder({ inbox: true });
    expect(nav.push).toHaveBeenLastCalledWith({ name: "inbox" });

    wrapper.unmount();
  });

  it("still sends an id-less folder payload to all-pictures with its path", () => {
    // "About your library" points at folders that are not registered as either
    // kind. Unchanged by the above.
    const { wrapper, api } = mountNav();

    api.handleSelectFolder({ pathPrefix: SUB, label: "summer" });

    expect(nav.push).toHaveBeenCalledWith({
      name: "all-pictures",
      query: { path: SUB },
    });

    wrapper.unmount();
  });
});

// The grid's own ways back to every picture. Each wrote the selection and left
// the URL on the old view, so a reload or Back opened what had been let go.
describe("going back to every picture from the grid", () => {
  const lastPush = () => nav.push.mock.calls.at(-1)?.[0];

  it("Show all pictures leaves the folder, and its URL", () => {
    const { wrapper, api } = mountNav();
    const sel = useSelectionStore();
    api.handleSelectFolder({ referenceFolderId: 5, pathPrefix: ROOT });

    api.handleResetToAll();

    expect(sel.selectedFolderFilter).toBeNull();
    expect(lastPush()).toMatchObject({ name: "all-pictures", query: {} });
    wrapper.unmount();
  });

  it("Show all pictures leaves several people at once", async () => {
    const { wrapper, api } = mountNav();
    await api.handleSelectCharacter({ id: 1, ids: [1, 2] });

    api.handleResetToAll();

    expect(useSelectionStore().selectedCharacterIds).toEqual([]);
    expect(lastPush()).toMatchObject({ name: "all-pictures", query: {} });
    wrapper.unmount();
  });

  it("Deselect All drops several people or sets from the URL, in the same project", async () => {
    const { wrapper, api } = mountNav();
    const sel = useSelectionStore();
    await api.handleSelectCharacter({ id: 1, ids: [1, 2] });
    api.handleClearMultiSelection();
    expect(sel.selectedCharacterIds).toEqual([]);
    expect(lastPush()).toMatchObject({ name: "all-pictures", query: {} });

    useProjectStore().projectViewMode = "project";
    useProjectStore().selectedProjectId = 4;
    await api.handleSelectSet({ id: 3, ids: [3, 8] });
    expect(lastPush()).toMatchObject({ name: "project-set" });
    api.handleClearMultiSelection();
    expect(sel.selectedSetIds).toEqual([]);
    expect(sel.selectedCharacter).toBe("ALL");
    expect(lastPush()).toMatchObject({ name: "project", params: { id: "4" } });
    wrapper.unmount();
  });
});
