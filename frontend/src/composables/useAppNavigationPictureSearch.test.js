// Opening what is already open changes nothing the grid watches, so a search by
// picture or face used to stay on over it (#4271). Every way into a list of
// pictures asks the grid to end such a search.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { defineComponent, h } from "vue";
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
  nav.push = vitest.fn().mockResolvedValue();
  nav.replace = vitest.fn().mockResolvedValue();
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
import { useWorkflowPictures } from "./useWorkflowPictures";
import { useSearchStore } from "../stores/useSearchStore";
import { useSelectionStore } from "../stores/useSelectionStore";

let api;

function mountNav(hooks) {
  mount(
    defineComponent({
      setup() {
        api = { ...useAppNavigation(hooks), ...useWorkflowPictures() };
        return () => h("div");
      },
    }),
  );
}

const FOLDER = { referenceFolderId: 5, pathPrefix: null, label: "refs" };
const OPENINGS = {
  "All media": () => api.handleSelectCharacter({ id: "ALL" }),
  "a person": () => api.handleSelectCharacter({ id: 3, ids: [3] }),
  "a set": () => api.handleSelectSet({ id: 4, ids: [4] }),
  "a folder": () => api.handleSelectFolder(FOLDER),
  "the Inbox": () => api.handleSelectInbox(),
  "a workflow's pictures": () => api.showPictures({ id: "w1", name: "Portrait" }),
};

describe("a search by picture or face ends when a place is opened", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it.each(Object.keys(OPENINGS))("on opening %s, also twice", async (name) => {
    mountNav();
    const search = useSearchStore();
    await OPENINGS[name]();
    const once = search.pictureSearchEndToken;
    expect(once).toBeGreaterThan(0);
    await OPENINGS[name]();
    expect(search.pictureSearchEndToken).toBeGreaterThan(once);
  });

  it("without touching a text search on opening a folder", () => {
    const onClearSearch = vi.fn();
    mountNav({ onClearSearch });
    useSearchStore().searchQuery = "red car";
    api.handleSelectFolder(FOLDER);
    expect(useSelectionStore().selectedFolderFilter).toEqual(FOLDER);
    expect(onClearSearch).not.toHaveBeenCalled();
    expect(useSearchStore().searchQuery).toBe("red car");
  });
});
