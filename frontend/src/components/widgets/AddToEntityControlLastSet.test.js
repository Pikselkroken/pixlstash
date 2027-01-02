// The set last added to is one value for every Set menu (#3898): a clock
// marks it in each, with the key beside it only where a key adds to it.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const bulkAddPicturesToSet = vi.hoisted(() => vi.fn());

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
    apiClient: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
    isReadOnly: ref(false),
    onSessionReset: () => () => {},
    sessionContext: ref(null),
  };
});
vi.mock("../../api/pictureSets", () => ({
  listPictureSets: vi.fn(async () => [
    { id: 1, name: "Best birds" },
    { id: 2, name: "Calendar 2027" },
    { id: 3, name: "Drafts" },
    { id: 4, name: "Evening light" },
  ]),
  getPictureSetMembership: vi.fn(async () => ({})),
  bulkAddPicturesToSet,
  removePictureFromSet: vi.fn(),
}));
vi.mock("../../api/characters", () => ({
  listCharacters: vi.fn(async () => []),
  getCharacterMembership: vi.fn(async () => ({})),
  addCharacterFaces: vi.fn(),
  removeCharacterFaces: vi.fn(),
  characterThumbnailUrl: (id) => `/thumb/${id}`,
}));
vi.mock("../../api/projects", () => ({
  listProjects: vi.fn(async () => []),
  getProjectMembership: vi.fn(async () => ({})),
}));

import AddToEntityControl from "./AddToEntityControl.vue";
import { useEntityListsStore } from "../../stores/useEntityListsStore";

enableAutoUnmount(afterEach);

beforeEach(() => {
  setActivePinia(createPinia());
  bulkAddPicturesToSet.mockReset().mockResolvedValue({ added: 1 });
});

const menu = (props) =>
  mount(AddToEntityControl, {
    props: { type: "set", subjectIds: ["10"], ...props },
    global: { stubs: { "v-icon": true, Tooltip: true, teleport: true } },
    attachTo: document.body,
  });

async function marked(wrapper) {
  await wrapper.find(".ate-btn").trigger("click");
  await flushPromises();
  return wrapper
    .findAll(".ate-item")
    .filter((row) => row.find(".ate-item-last").exists())
    .map((row) => [
      row.find(".ate-item-name").text(),
      row.findAll(".ate-item-key").map((key) => key.text()),
    ]);
}

describe("the set last added to", () => {
  it("is marked in the other menu too, with the key only where one adds", async () => {
    const grid = menu();
    expect(await marked(grid)).toEqual([]);
    await grid.findAll(".ate-item")[1].trigger("click");
    await flushPromises();
    expect(await marked(menu())).toEqual([["Calendar 2027", []]]);
    expect(await marked(menu({ lastSetKey: "G" }))).toEqual([
      ["Calendar 2027", ["G"]],
    ]);
  });

  it("is forgotten once the server says it is gone, and on a reset", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    const lists = useEntityListsStore();
    const wrapper = menu({ lastSetKey: "G" });
    lists.lastUsedSet = { id: 2, name: "Calendar 2027" };
    bulkAddPicturesToSet.mockRejectedValue({ response: { status: 404 } });
    await wrapper.vm.addToLastSet();
    expect(lists.lastUsedSet).toBe(null);

    lists.lastUsedSet = { id: 2, name: "Calendar 2027" };
    lists.reset();
    expect(lists.lastUsedSet).toBe(null);
  });
});

describe("the recent sets", () => {
  const groups = (wrapper) =>
    wrapper
      .findAll('[role="listbox"]')
      .map((list) => [
        list.attributes("aria-label"),
        ...list.findAll(".ate-item-name").map((name) => name.text()),
      ]);
  const open = async (wrapper) => {
    await wrapper.find(".ate-btn").trigger("click");
    await flushPromises();
  };
  const add = async (wrapper, name) => {
    await wrapper
      .findAll('[role="option"]')
      .find((row) => row.find(".ate-item-name").text() === name)
      .trigger("click");
    await flushPromises();
  };

  it("leads with the last two sets added to, newest first", async () => {
    const first = menu();
    await open(first);
    const asOpened = groups(first);
    expect(asOpened).toHaveLength(1);
    for (const name of ["Best birds", "Drafts", "Evening light"]) {
      await add(first, name);
    }
    // No row moves while the menu is open.
    expect(groups(first)).toEqual(asOpened);

    const next = menu();
    await open(next);
    expect(groups(next)).toEqual([
      ["Recent sets", "Evening light", "Drafts"],
      [expect.any(String), "Best birds", "Calendar 2027"],
    ]);
    expect(
      next.findAll(".ate-section-label").map((label) => label.text()),
    ).toEqual(["Recent", "Other sets"]);
    expect(next.find(".ate-btn").attributes("aria-controls").split(" ")).toEqual(
      next.findAll('[role="listbox"]').map((list) => list.attributes("id")),
    );

    await next.find(".ate-search input").setValue("e");
    expect(groups(next)).toEqual([
      [expect.any(String), "Best birds", "Calendar 2027", "Evening light"],
    ]);
  });

  it("are left out once deleted, and in a menu whose host does the writing", async () => {
    const lists = useEntityListsStore();
    lists.markSetUsed({ id: 99, name: "Deleted" });
    lists.markSetUsed({ id: 3, name: "Drafts" });
    const wrapper = menu();
    await open(wrapper);
    expect(groups(wrapper)[0]).toEqual(["Recent sets", "Drafts"]);

    const hosted = menu({ hostOwnsWrites: true });
    await open(hosted);
    expect(groups(hosted)).toHaveLength(1);

    lists.reset();
    expect(lists.recentSetIds).toEqual([]);
  });
});
