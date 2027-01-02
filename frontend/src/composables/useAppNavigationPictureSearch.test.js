// A sidebar click on a person, a set, All Pictures, a folder or the Inbox ends
// a search by picture or face (#4271), also on the place already open: nothing
// in the view changes then, so the grid's view watcher cannot see it.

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
import { useSearchStore } from "../stores/useSearchStore";
import { useSelectionStore } from "../stores/useSelectionStore";

function mountNav(options) {
  let api = null;
  const wrapper = mount(
    defineComponent({
      setup() {
        api = useAppNavigation(options);
        return () => h("div");
      },
    }),
  );
  return { wrapper, api };
}

beforeEach(() => {
  setActivePinia(createPinia());
  nav.push.mockReset();
  nav.push.mockResolvedValue(undefined);
  nav.replace.mockReset();
  nav.replace.mockResolvedValue(undefined);
  nav.route.name = "all-pictures";
});

describe("a sidebar click ends a search by picture", () => {
  it("ends it on a click on All Pictures, the place already open", async () => {
    const { wrapper, api } = mountNav();
    const search = useSearchStore();
    search.imageSearchPictureIds = [7];
    search.suggestSet = { id: 5, name: "Beach" };

    await api.handleSelectCharacter({ id: "ALL", label: "All Pictures" });

    expect(search.imageSearchPictureIds).toEqual([]);
    expect(search.suggestSet).toBe(null);
    wrapper.unmount();
  });

  it("ends it on a click on a set", async () => {
    const { wrapper, api } = mountNav();
    const search = useSearchStore();
    search.faceSearchFaceId = 11;

    await api.handleSelectSet({ id: 5, label: "Beach" });

    expect(search.faceSearchFaceId).toBe(null);
    wrapper.unmount();
  });

  it("ends it on a click on the folder already open, and keeps a text search", () => {
    const onClearSearch = vi.fn();
    const { wrapper, api } = mountNav({ onClearSearch });
    const search = useSearchStore();
    const folder = { pathPrefix: "/home/me/Pictures", label: "Pictures" };
    useSelectionStore().selectedFolderFilter = folder;
    search.imageSearchPictureIds = [7];
    search.searchQuery = "beach";

    api.handleSelectFolder(folder);

    expect(search.imageSearchPictureIds).toEqual([]);
    expect(onClearSearch).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("ends it on a click on the Inbox already open", () => {
    nav.route.name = "inbox";
    const { wrapper, api } = mountNav();
    const search = useSearchStore();
    search.imageSearchPictureIds = [7];

    api.handleSelectInbox();

    expect(search.imageSearchPictureIds).toEqual([]);
    wrapper.unmount();
  });

  it("leaves it to the grid when the click opens the Inbox", () => {
    // The route changes a moment after the click: ending the search first
    // would load the place being left.
    const { wrapper, api } = mountNav();
    const search = useSearchStore();
    search.imageSearchPictureIds = [7];

    api.handleSelectInbox();

    expect(search.imageSearchPictureIds).toEqual([7]);
    expect(nav.push).toHaveBeenCalledWith({ name: "inbox" });
    wrapper.unmount();
  });
});
