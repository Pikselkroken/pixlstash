// The Set picker's pinned person block (#2124): when the view is a person, or a
// selection shows exactly one person, that person's child sets and "New set in
// <Person>…" sit above "Other sets", and search filters only the rest.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";

const membership = vi.hoisted(() => ({ character_assignments: {} }));

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
    apiClient: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
    isReadOnly: ref(false),
    newOperationBatchId: () => "cli-1",
    onSessionReset: () => () => {},
    sessionContext: ref(null),
  };
});
vi.mock("../../api/pictureSets", () => ({
  listPictureSets: vi.fn(async () => SETS),
  getPictureSetMembership: vi.fn(async () => ({})),
  bulkAddPicturesToSet: vi.fn(),
  removePictureFromSet: vi.fn(),
}));
vi.mock("../../api/characters", () => ({
  listCharacters: vi.fn(async () => PEOPLE),
  getCharacterMembership: vi.fn(async () => membership),
  addCharacterFaces: vi.fn(),
  removeCharacterFaces: vi.fn(),
  characterThumbnailUrl: (id) => `/thumb/${id}`,
}));
vi.mock("../../api/projects", () => ({
  listProjects: vi.fn(async () => []),
  getProjectMembership: vi.fn(async () => ({})),
}));

import AddToEntityControl from "./AddToEntityControl.vue";
import { useSelectionStore } from "../../stores/useSelectionStore";
import { addCharacterFaces, removeCharacterFaces } from "../../api/characters";

const PEOPLE = [
  { id: 7, name: "Wren" },
  { id: 8, name: "Juno" },
];
const SETS = [
  { id: 1, name: "LoRA v3", parent_character_id: 7 },
  { id: 2, name: "Rainy neon streets" },
  { id: 3, name: "Juno LoRA", parent_character_id: 8 },
];

beforeEach(() => {
  setActivePinia(createPinia());
  membership.character_assignments = {};
});

async function openPicker(props = {}) {
  const wrapper = mount(AddToEntityControl, {
    props: {
      type: "set",
      subjectIds: ["10", "11"],
      backendUrl: "http://x",
      allowCreate: true,
      ...props,
    },
    global: {
      stubs: { "v-icon": true, Tooltip: true, teleport: true },
    },
    attachTo: document.body,
  });
  await wrapper.find(".ate-btn").trigger("click");
  await flushPromises();
  return wrapper;
}

const names = (el) => el.findAll(".ate-item-name").map((n) => n.text());

describe("the pinned person block", () => {
  it("leads with the viewed person's sets and keeps them through search", async () => {
    useSelectionStore().selectedCharacter = 7;
    const wrapper = await openPicker();

    const pin = wrapper.find(".ate-pin");
    expect(pin.find(".ate-pin-name").text()).toBe("Wren");
    expect(names(pin)).toEqual(["LoRA v3", "New set in Wren…2 pictures"]);
    expect(wrapper.find(".ate-section-label").text()).toBe("Other sets");
    // The trigger controls both lists, the person's first.
    const pinnedId = pin.find('[role="listbox"]').attributes("id");
    const otherId = wrapper
      .findAll('[role="listbox"]')
      .find((lb) => !lb.element.closest(".ate-pin"))
      .attributes("id");
    expect(wrapper.find(".ate-btn").attributes("aria-controls")).toBe(
      `${pinnedId} ${otherId}`,
    );

    await wrapper.find(".ate-search input").setValue("zzz");
    expect(names(wrapper.find(".ate-pin"))).toContain("LoRA v3");
    const others = wrapper
      .findAll('[role="listbox"]')
      .filter((lb) => !lb.element.closest(".ate-pin"));
    expect(others.flatMap(names)).toEqual([]);
    // The emptied rest says so under its heading.
    expect(wrapper.find(".ate-section-label + .ate-empty").text()).toBe("No sets found");
    wrapper.unmount();
  });

  it("creates under the pinned person", async () => {
    useSelectionStore().selectedCharacter = 7;
    const wrapper = await openPicker();
    const create = wrapper
      .findAll(".ate-item--create")
      .find((b) => b.text().includes("New set in Wren"));
    expect(create.text()).toContain("2 pictures");
    await create.trigger("click");
    expect(wrapper.emitted("create")).toEqual([[{ characterId: 7, name: "Wren" }]]);
    wrapper.unmount();
  });

  it("takes the one person every selected picture shows", async () => {
    membership.character_assignments = { 8: ["10", "11"] };
    const wrapper = await openPicker();
    expect(wrapper.find(".ate-pin-name").text()).toBe("Juno");
    wrapper.unmount();
  });

  it("pins nobody when someone else is in the pictures too", async () => {
    membership.character_assignments = { 7: ["10", "11"], 8: ["11"] };
    const wrapper = await openPicker();
    expect(wrapper.find(".ate-pin").exists()).toBe(false);
    wrapper.unmount();
  });

  it("pins nobody for a mixed selection and offers a plain New set…", async () => {
    membership.character_assignments = { 7: ["10"], 8: ["11"] };
    const wrapper = await openPicker();
    expect(wrapper.find(".ate-pin").exists()).toBe(false);
    const create = wrapper
      .findAll(".ate-item--create")
      .find((b) => b.text() === "New set…");
    await create.trigger("click");
    expect(wrapper.emitted("create")).toEqual([[{ characterId: null, name: "" }]]);
    wrapper.unmount();
  });
});

describe("unticking a person", () => {
  async function untick(props) {
    membership.character_assignments = { 8: ["10", "11"] };
    membership.pictures_with_faces = ["10", "11"];
    removeCharacterFaces.mockClear();
    const wrapper = await openPicker({ type: "character", ...props });
    await wrapper
      .findAll(".ate-item")
      .find((b) => b.text().includes("Juno"))
      .trigger("click");
    await flushPromises();
    wrapper.unmount();
    return removeCharacterFaces.mock.calls;
  }

  // Under a sort that does not fold stacks every member is its own card, so
  // the pictures beside it in its stack were not picked.
  it("takes only the pictures named when none is a closed stack", async () => {
    const calls = await untick();
    expect(calls).toEqual([[8, ["10", "11"], { batchId: "cli-1" }]]);
  });

  it("takes a closed stack whole and a single picture alone, as one undo step", async () => {
    const calls = await untick({ closedStackIds: [10] });
    expect(calls).toEqual([
      [8, ["10"], { expandStacks: true, batchId: "cli-1" }],
      [8, ["11"], { batchId: "cli-1" }],
    ]);
  });
});

// The Person picker says what an assignment did (F1). A picture scanned with no
// face is not assigned, so the picker must not say it was, and must not tell
// the host it was (the Unassigned view would drop its tile).
describe("assigning pictures to a person", () => {
  async function assignToWren(answer) {
    addCharacterFaces.mockResolvedValueOnce({
      status: "success",
      character_id: 7,
      face_ids: [],
      assigned_picture_ids: [],
      pending_picture_ids: [],
      no_face_picture_ids: [],
      ...answer,
    });
    const wrapper = mount(AddToEntityControl, {
      props: {
        type: "character",
        subjectIds: ["10", "11"],
        backendUrl: "http://x",
      },
      global: { stubs: { "v-icon": true, Tooltip: true, teleport: true } },
      attachTo: document.body,
    });
    await wrapper.find(".ate-btn").trigger("click");
    await flushPromises();
    const wren = wrapper
      .findAll(".ate-item")
      .find((row) => row.find(".ate-item-name").text() === "Wren");
    await wren.trigger("click");
    await flushPromises();
    return wrapper;
  }

  it("says no face was found when no picture had one", async () => {
    const wrapper = await assignToWren({ no_face_picture_ids: [10, 11] });
    expect(wrapper.find(".ate-status").text()).toBe(
      "No face found in these 2 pictures",
    );
    expect(wrapper.emitted("added")).toBeUndefined();
    wrapper.unmount();
  });

  it("counts the pictures that joined when some had no face", async () => {
    const wrapper = await assignToWren({
      face_ids: [5],
      assigned_picture_ids: [10],
      no_face_picture_ids: [11],
      left_out_picture_ids: [11],
    });
    expect(wrapper.find(".ate-status").text()).toBe(
      "Assigned 1 of 2 to Wren; 1 has no face",
    );
    expect(wrapper.emitted("added")).toEqual([
      [{ characterId: 7, pictureIds: ["10"] }],
    ]);
    wrapper.unmount();
  });

  it("counts a picture still waiting for face detection as assigned", async () => {
    const wrapper = await assignToWren({ pending_picture_ids: [10, 11] });
    expect(wrapper.find(".ate-status").text()).toBe(
      "Assigned to Wren; 2 pictures wait for face detection",
    );
    expect(wrapper.emitted("added")).toEqual([
      [{ characterId: 7, pictureIds: ["10", "11"] }],
    ]);
    wrapper.unmount();
  });
});
