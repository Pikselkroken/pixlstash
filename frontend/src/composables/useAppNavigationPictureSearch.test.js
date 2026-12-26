// A sidebar click on a person, a set or All Pictures ends a search by picture
// or face (#4271), also on the place already open: nothing in the view
// changes then, so the grid's view watcher cannot see it.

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

function mountNav() {
  let api = null;
  const wrapper = mount(
    defineComponent({
      setup() {
        api = useAppNavigation();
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
});
