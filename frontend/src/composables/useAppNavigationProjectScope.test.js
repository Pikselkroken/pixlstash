// "Not in a project" in the URL (#2159). The other scopes have routes of their
// own (`/` and `/project/:id`); this one rides as `?project=none` on the
// global routes, so a reload or Back lands in the same scope rather than
// silently widening the grid to the whole library.
// `useViewStore.test.js` pins the read half.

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
import { useSelectionStore } from "../stores/useSelectionStore";
import { useWsStore } from "../stores/useWsStore";
import { useFilterStore } from "../stores/useFilterStore";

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

const NONE = { mode: "project", projectId: null };

beforeEach(() => {
  setActivePinia(createPinia());
  nav.push.mockReset().mockReturnValue(Promise.resolve());
  nav.replace.mockReset().mockReturnValue(Promise.resolve());
});

describe("the Not in a project scope in the URL", () => {
  it("marks All media", async () => {
    const { wrapper, api } = mountNav();
    await api.handleSelectCharacter({ id: "ALL", projectContext: NONE });
    expect(nav.push.mock.calls.at(-1)[0]).toMatchObject({
      name: "all-pictures",
      query: { project: "none" },
    });
    wrapper.unmount();
  });

  it("marks a person and a set", async () => {
    const { wrapper, api } = mountNav();
    await api.handleSelectCharacter({ id: 7, ids: [7], projectContext: NONE });
    expect(nav.push.mock.calls.at(-1)[0]).toMatchObject({
      name: "character",
      query: { project: "none" },
    });
    await api.handleSelectSet({ id: 3, ids: [3], projectContext: NONE });
    expect(nav.push.mock.calls.at(-1)[0]).toMatchObject({
      name: "set",
      query: { project: "none" },
    });
    wrapper.unmount();
  });

  it("leaves Any project and a real project unmarked", async () => {
    const { wrapper, api } = mountNav();
    await api.handleSelectCharacter({
      id: "ALL",
      projectContext: { mode: "global", projectId: null },
    });
    expect(nav.push.mock.calls.at(-1)[0].query ?? {}).toEqual({});
    await api.handleSelectCharacter({
      id: "ALL",
      projectContext: { mode: "project", projectId: 4 },
    });
    expect(nav.push.mock.calls.at(-1)[0]).toMatchObject({
      name: "project",
      params: { id: "4" },
    });
    wrapper.unmount();
  });
});

// #3321: re-clicking the view already showing no longer refetches the grid,
// so it must not drop the "new pictures" and "re-sorted" pills either - that
// would lose the pill and never bring the pictures in.
describe("the pills on a sidebar click", () => {
  const ANY = { mode: "global", projectId: null };

  it("survive a re-click on the view already showing", async () => {
    const { wrapper, api } = mountNav();
    await api.handleSelectCharacter({ id: "ALL", projectContext: ANY });
    const ws = useWsStore();
    ws.addPendingExternalImportIds([11]);
    ws.addSortChangedExternalIds([12]);

    await api.handleSelectCharacter({ id: "ALL", projectContext: ANY });

    expect(ws.pendingExternalImportIds).toEqual([11]);
    expect(ws.sortChangedExternalIds).toEqual([12]);
    wrapper.unmount();
  });

  it("are cleared when the click goes somewhere else", async () => {
    const { wrapper, api } = mountNav();
    await api.handleSelectCharacter({ id: "ALL", projectContext: ANY });
    const ws = useWsStore();
    ws.addPendingExternalImportIds([11]);
    ws.addSortChangedExternalIds([12]);

    await api.handleSelectCharacter({ id: 7, ids: [7], projectContext: ANY });

    expect(ws.pendingExternalImportIds).toEqual([]);
    expect(ws.sortChangedExternalIds).toEqual([]);
    wrapper.unmount();
  });

  it("are cleared when leaving a set for All Pictures", async () => {
    const { wrapper, api } = mountNav();
    await api.handleSelectCharacter({ id: "ALL", projectContext: ANY });
    useSelectionStore().selectedSetIds = [3];
    useSelectionStore().selectedSet = 3;
    const ws = useWsStore();
    ws.addPendingExternalImportIds([11]);

    await api.handleSelectCharacter({ id: "ALL", projectContext: ANY });

    expect(ws.pendingExternalImportIds).toEqual([]);
    wrapper.unmount();
  });

  it("are cleared when a Scrapheap re-click turns Favourites off", async () => {
    // Turning the filter off refetches the grid, so it is not a re-click.
    const { wrapper, api } = mountNav();
    await api.handleSelectCharacter({ id: "SCRAPHEAP", projectContext: ANY });
    useFilterStore().favouriteOnlyFilter = true;
    const ws = useWsStore();
    ws.addPendingExternalImportIds([11]);

    await api.handleSelectCharacter({ id: "SCRAPHEAP", projectContext: ANY });

    expect(useFilterStore().favouriteOnlyFilter).toBe(false);
    expect(ws.pendingExternalImportIds).toEqual([]);
    wrapper.unmount();
  });

  it("are cleared when a person re-click turns a person-only filter off", async () => {
    const { wrapper, api } = mountNav();
    await api.handleSelectCharacter({ id: 7, ids: [7], projectContext: ANY });
    useFilterStore().noSetFilter = true;
    const ws = useWsStore();
    ws.addPendingExternalImportIds([11]);

    await api.handleSelectCharacter({ id: 7, ids: [7], projectContext: ANY });

    expect(ws.pendingExternalImportIds).toEqual([]);
    wrapper.unmount();
  });

  it("survive an All Pictures re-click with a person-only filter on", async () => {
    // All Pictures keeps those filters, so nothing refetches.
    const { wrapper, api } = mountNav();
    await api.handleSelectCharacter({ id: "ALL", projectContext: ANY });
    useFilterStore().noCharacterFilter = true;
    const ws = useWsStore();
    ws.addPendingExternalImportIds([11]);

    await api.handleSelectCharacter({ id: "ALL", projectContext: ANY });

    expect(useFilterStore().noCharacterFilter).toBe(true);
    expect(ws.pendingExternalImportIds).toEqual([11]);
    wrapper.unmount();
  });

  it("are cleared when a re-click resets the multi mode to union", async () => {
    const { wrapper, api } = mountNav();
    await api.handleSelectCharacter({ id: 7, ids: [7], projectContext: ANY });
    useSelectionStore().setCharacterMultiMode("intersection");
    const ws = useWsStore();
    ws.addPendingExternalImportIds([11]);

    await api.handleSelectCharacter({ id: 7, ids: [7], projectContext: ANY });

    expect(useSelectionStore().characterMultiMode).toBe("union");
    expect(ws.pendingExternalImportIds).toEqual([]);
    wrapper.unmount();
  });
});

describe("a difference of people in the URL", () => {
  const ANY = { mode: "global", projectId: null };

  function startFrom(baseId) {
    const selection = useSelectionStore();
    selection.setCharacterMultiMode("difference");
    selection.setCharacterDifferenceBaseId(baseId);
    return selection;
  }

  it("names the person it starts from", async () => {
    const { wrapper, api } = mountNav();
    startFrom(9);
    const query = { ids: "7,9", mode: "difference", base: "9" };
    await api.handleSelectCharacter({
      id: 7,
      ids: [7, 9],
      projectContext: ANY,
    });
    expect(nav.push.mock.calls.at(-1)[0]).toMatchObject({
      name: "character",
      query,
    });
    await api.handleSelectCharacter({
      id: 7,
      ids: [7, 9],
      projectContext: { mode: "project", projectId: 4 },
    });
    expect(nav.push.mock.calls.at(-1)[0]).toMatchObject({
      name: "project-character",
      query,
    });
    wrapper.unmount();
  });

  it("forgets that person once they leave the selection", async () => {
    const { wrapper, api } = mountNav();
    const selection = startFrom(9);
    await api.handleSelectCharacter({
      id: 7,
      ids: [7, 8],
      projectContext: ANY,
    });
    expect(selection.characterDifferenceBaseId).toBeNull();
    expect(nav.push.mock.calls.at(-1)[0].query).not.toHaveProperty("base");

    selection.setCharacterDifferenceBaseId(8);
    await api.handleSelectCharacter({ id: 8, ids: [8], projectContext: ANY });
    expect(selection.characterDifferenceBaseId).toBeNull();
    wrapper.unmount();
  });
});
