// A closed menu stays mounted so it can fade out. It must not take focus: Tab
// from the trigger used to land in the hidden search box and its rows.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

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
  listPictureSets: vi.fn(async () => [{ id: 1, name: "Best birds" }]),
  getPictureSetMembership: vi.fn(async () => ({})),
  bulkAddPicturesToSet: vi.fn(),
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

enableAutoUnmount(afterEach);
afterEach(() => vi.restoreAllMocks());

beforeEach(() => {
  setActivePinia(createPinia());
});

const menu = (props) =>
  mount(AddToEntityControl, {
    props: { type: "set", subjectIds: ["10"], ...props },
    global: { stubs: { "v-icon": true, Tooltip: true, teleport: true } },
    attachTo: document.body,
  });

describe("a closed Add to set menu", () => {
  it.each([
    ["below its button", {}],
    ["as a flyout", { placement: "right" }],
  ])(
    "is inert until it opens, and again once it closes (%s)",
    async (_where, props) => {
      const wrapper = menu(props);
      const panel = () => wrapper.find(".ate-menu").element;
      // Opening moves the caret into the search box; an inert panel there
      // would swallow that focus in a browser.
      const inertAtFocus = [];
      vi.spyOn(HTMLElement.prototype, "focus").mockImplementation(() => {
        inertAtFocus.push(panel().hasAttribute("inert"));
      });
      await flushPromises();
      expect(panel().hasAttribute("inert")).toBe(true);

      await wrapper.find(".ate-btn").trigger("click");
      await flushPromises();
      expect(panel().hasAttribute("inert")).toBe(false);
      expect(inertAtFocus).toEqual([false]);

      await wrapper.find(".ate-btn").trigger("click");
      await flushPromises();
      expect(panel().hasAttribute("inert")).toBe(true);
    },
  );
});
