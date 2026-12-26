// The person's "Generate character sheets…": the sheet step on its own. The
// step is stubbed; what is tested is the hosting: a draw left open comes back,
// a cut closes the dialog, Cancel stops the runs and drops the draw, and a cut
// in flight cannot be closed out of. The Studio's new-person wizard makes the
// person first, and Back returns to them while nothing is drawn.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { defineComponent, ref } from "vue";
import { flushPromises, mount } from "@vue/test-utils";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const stepState = vi.hoisted(() => ({
  working: false,
  zooming: false,
  savedSeen: [],
  stopAll: null,
  snapshot: null,
  phase: "describe",
  back: null,
}));
vi.mock("./CharacterSheetStep.vue", () => ({
  default: defineComponent({
    props: { kind: String, character: Object, pictureCount: Number, saved: Object, locationDraft: Object },
    emits: ["cut", "done", "faces"],
    setup(props, { expose }) {
      stepState.savedSeen.push(props.saved);
      expose({
        working: ref(stepState.working),
        zooming: ref(stepState.zooming),
        footer: ref({
          lead: "",
          back: stepState.back,
          primary: { label: "Keep", enabled: true, run() {} },
        }),
        phase: ref(stepState.phase),
        snapshot: ref(stepState.snapshot ?? { phase: "pick", order: [41, 42] }),
        error: ref(""),
        workflowOptions: ref([]),
        stopAll: () => stepState.stopAll?.(),
      });
      return () => null;
    },
  }),
}));
vi.mock("../../api/characters", () => ({
  createCharacter: vi.fn(),
  deleteCharacter: vi.fn(),
  patchCharacter: vi.fn(),
}));
vi.mock("../../api/projects", () => ({
  listProjects: vi.fn().mockResolvedValue([{ id: 7, name: "Noir" }]),
}));
vi.mock("./FaceClustersDialog.vue", () => ({
  default: defineComponent({ props: ["open"], render: () => null }),
}));

import CharacterSheetsDialog from "./CharacterSheetsDialog.vue";
import CharacterSheetStep from "./CharacterSheetStep.vue";
import { useSheetDrawsStore } from "../../stores/useSheetDrawsStore";
import { createCharacter, deleteCharacter, patchCharacter } from "../../api/characters";

function mountDialog(character, kind = "character", locationDraft = null) {
  return mount(CharacterSheetsDialog, {
    props: { open: true, character, kind, locationDraft },
    global: { stubs: { teleport: true } },
    attachTo: document.body,
  });
}

const cancelButton = (wrapper) => wrapper.find('[data-testid="csd-cancel"]');

// By name first: the header also holds the Choose workflows button.
const closeButton = (wrapper) => {
  const named = wrapper.find('[aria-label="Close"]');
  return named.exists() ? named : wrapper.findAll(".app-dialog__actions button").at(-1);
};

// The closed draws are kept in a store: one per test, so none carries over.
beforeEach(() => setActivePinia(createPinia()));

describe("CharacterSheetsDialog", () => {
  it("keeps a draw that is closed, and hands it back on reopening", async () => {
    stepState.working = false;
    const wrapper = mountDialog({ id: 3, name: "Wren", image_count: 12 });
    await flushPromises();
    expect(stepState.savedSeen.at(-1)).toBeNull();
    expect(wrapper.findComponent(CharacterSheetStep).props("pictureCount")).toBe(12);
    await closeButton(wrapper).trigger("click");
    expect(wrapper.emitted("close")).toHaveLength(1);
    wrapper.unmount();

    const again = mountDialog({ id: 3, name: "Wren" });
    await flushPromises();
    expect(stepState.savedSeen.at(-1)).toEqual({ phase: "pick", order: [41, 42] });
    again.unmount();

    // A deleted person's id reused by a new one: the old draw is not theirs.
    const stranger = mountDialog({ id: 3, name: "Someone else" });
    await flushPromises();
    expect(stepState.savedSeen.at(-1)).toBeNull();
    stranger.unmount();
  });

  it("keeps a closed item draw where the Studio shows a placeholder for it", async () => {
    stepState.working = false;
    const wrapper = mountDialog({ id: 3, name: "Wren" }, "outfit");
    await flushPromises();
    await closeButton(wrapper).trigger("click");
    const kept = useSheetDrawsStore().get("outfit:3");
    // No name typed: the kind's own, as the set would be called.
    expect(kept).toMatchObject({
      kind: "outfit",
      character: { id: 3, name: "Wren" },
      label: "New outfit",
    });
    await mountDialog({ id: 3, name: "Wren" }, "outfit").find('[data-testid="csd-cancel"]').trigger("click");
    expect(useSheetDrawsStore().get("outfit:3")).toBeNull();

    // A name typed for it is the placeholder's.
    stepState.snapshot = { phase: "drawing", form: { name: "  Raincoat " }, runs: [] };
    const named = mountDialog({ id: 4, name: "Ash" }, "outfit");
    await flushPromises();
    await closeButton(named).trigger("click");
    stepState.snapshot = null;
    expect(useSheetDrawsStore().get("outfit:4").label).toBe("Raincoat");
  });

  it("closes once the sheets are cut, and forgets the draw", async () => {
    stepState.working = false;
    const wrapper = mountDialog({ id: 5, name: "Ash" });
    await flushPromises();
    await closeButton(wrapper).trigger("click");
    wrapper.unmount();

    const again = mountDialog({ id: 5, name: "Ash" });
    await flushPromises();
    again.findComponent(CharacterSheetStep).vm.$emit("cut", [7, 8]);
    expect(again.emitted("done")[0][0]).toEqual({
      character: { id: 5, name: "Ash" },
      pictureIds: [7, 8],
    });
    expect(again.emitted("close")).toHaveLength(1);
    again.unmount();

    const third = mountDialog({ id: 5, name: "Ash" });
    await flushPromises();
    expect(stepState.savedSeen.at(-1)).toBeNull();
    third.unmount();
  });

  it("cancels: stops what is still drawing and forgets the draw", async () => {
    stepState.working = false;
    stepState.stopAll = vi.fn();
    const wrapper = mountDialog({ id: 6, name: "Rue" });
    await flushPromises();
    await closeButton(wrapper).trigger("click");
    wrapper.unmount();

    const again = mountDialog({ id: 6, name: "Rue" });
    await flushPromises();
    expect(stepState.savedSeen.at(-1)).toEqual({ phase: "pick", order: [41, 42] });
    await cancelButton(again).trigger("click");
    expect(stepState.stopAll).toHaveBeenCalledTimes(1);
    expect(again.emitted("close")).toHaveLength(1);
    again.unmount();

    const third = mountDialog({ id: 6, name: "Rue" });
    await flushPromises();
    expect(stepState.savedSeen.at(-1)).toBeNull();
    third.unmount();
    stepState.stopAll = null;
  });

  it.each([
    ["a cut is in flight", { working: true, zooming: false }],
    ["a sheet is zoomed", { working: false, zooming: true }],
  ])("does not close while %s", async (_, state) => {
    Object.assign(stepState, state);
    const wrapper = mountDialog({ id: 9, name: "Kit" });
    await flushPromises();
    await closeButton(wrapper).trigger("click");
    await cancelButton(wrapper).trigger("click");
    expect(wrapper.emitted("close")).toBeUndefined();
    wrapper.unmount();
    Object.assign(stepState, { working: false, zooming: false });
  });

  it("draws a location with no person, and closes once its set is made", async () => {
    stepState.working = false;
    const locationDraft = { description: "a pine trail" };
    const wrapper = mountDialog(null, "location", locationDraft);
    await flushPromises();
    expect(wrapper.text()).toContain("Location sheets");
    const step = wrapper.findComponent(CharacterSheetStep);
    expect(step.props("kind")).toBe("location");
    expect(step.props("locationDraft")).toEqual(locationDraft);
    // The cut alone does not close it: the set is made after.
    step.vm.$emit("cut", [7, 8, 9, 10]);
    expect(wrapper.emitted("close")).toBeUndefined();
    step.vm.$emit("done", [7, 8, 9, 10], { id: 4, name: "Pine trail" });
    expect(wrapper.emitted("done")[0][0]).toEqual({
      kind: "location",
      character: null,
      pictureIds: [7, 8, 9, 10],
      set: { id: 4, name: "Pine trail" },
    });
    expect(wrapper.emitted("close")).toHaveLength(1);
    wrapper.unmount();
  });

  it("keeps a person's outfit draw apart from their character sheets", async () => {
    stepState.working = false;
    const outfit = mountDialog({ id: 11, name: "Mira" }, "outfit");
    await flushPromises();
    expect(outfit.text()).toContain("Outfit sheets for Mira");
    await closeButton(outfit).trigger("click");
    outfit.unmount();

    const sheets = mountDialog({ id: 11, name: "Mira" });
    await flushPromises();
    expect(stepState.savedSeen.at(-1)).toBeNull();
    // A character's step says done after its faces are read: the dialog
    // already reported its cut and does not report it again.
    sheets.findComponent(CharacterSheetStep).vm.$emit("done", [1]);
    expect(sheets.emitted("done")).toBeUndefined();
    sheets.unmount();

    const again = mountDialog({ id: 11, name: "Mira" }, "outfit");
    await flushPromises();
    expect(stepState.savedSeen.at(-1)).toEqual({ phase: "pick", order: [41, 42] });
    again.unmount();
  });

  it("makes a new person first, then draws their sheets, with Back to them", async () => {
    stepState.working = false;
    createCharacter.mockResolvedValue({ status: "ok", character: { id: 21, name: "Nova" } });
    patchCharacter.mockResolvedValue({ status: "ok", character: { id: 21, name: "Nova Vey" } });
    const wrapper = mount(CharacterSheetsDialog, {
      props: { open: true, newPerson: true, projectId: 7 },
      global: { stubs: { teleport: true } },
      attachTo: document.body,
    });
    await flushPromises();
    expect(wrapper.text()).toContain("New person");
    expect(wrapper.findComponent(CharacterSheetStep).exists()).toBe(false);
    const next = () => wrapper.find('[data-testid="csd-next"]');
    // No name, no person.
    expect(next().attributes("disabled")).toBeDefined();

    await wrapper.find('[data-testid="csd-person"] input').setValue("  Nova ");
    await wrapper.findAll('[data-testid="csd-person"] textarea')[0].setValue("Tall, red coat");
    await next().trigger("click");
    await flushPromises();
    expect(createCharacter).toHaveBeenCalledWith({
      name: "Nova",
      description: "Tall, red coat",
      extra_metadata: "",
      project_ids: [7],
    });
    expect(wrapper.emitted("people-changed")).toHaveLength(1);
    const step = wrapper.findComponent(CharacterSheetStep);
    expect(step.props("character")).toEqual({ id: 21, name: "Nova", image_count: 0 });
    expect(wrapper.text()).toContain("Character sheets for Nova");

    // Back keeps what was typed, the step's description included, and Next
    // saves it on the same person.
    stepState.snapshot = { phase: "describe", form: { description: "Tall, red coat, scar" } };
    wrapper.findComponent(CharacterSheetStep).vm.$.exposed.snapshot.value = stepState.snapshot;
    await wrapper.find('[data-testid="csd-back-person"]').trigger("click");
    stepState.snapshot = null;
    expect(wrapper.find('[data-testid="csd-person"] input').element.value).toBe("Nova");
    expect(wrapper.find('[data-testid="csd-person"] textarea').element.value).toBe(
      "Tall, red coat, scar",
    );
    await wrapper.find('[data-testid="csd-person"] input').setValue("Nova Vey");
    await next().trigger("click");
    await flushPromises();
    expect(createCharacter).toHaveBeenCalledTimes(1);
    expect(patchCharacter).toHaveBeenCalledWith(
      21,
      expect.objectContaining({ name: "Nova Vey", description: "Tall, red coat, scar" }),
    );

    // A cut reports the person the wizard made.
    wrapper.findComponent(CharacterSheetStep).vm.$emit("cut", [3]);
    expect(wrapper.emitted("done")[0][0]).toEqual({
      character: { id: 21, name: "Nova Vey", image_count: 0 },
      pictureIds: [3],
    });
    wrapper.unmount();
  });

  it("offers no Back to the person once sheets are drawn", async () => {
    stepState.back = { label: "Back to the sheets", run() {} };
    createCharacter.mockResolvedValue({ status: "ok", character: { id: 22, name: "Ode" } });
    const wizard = mount(CharacterSheetsDialog, {
      props: { open: true, newPerson: true },
      global: { stubs: { teleport: true } },
      attachTo: document.body,
    });
    await flushPromises();
    await wizard.find('[data-testid="csd-person"] input').setValue("Ode");
    await wizard.find('[data-testid="csd-next"]').trigger("click");
    await flushPromises();
    expect(wizard.findComponent(CharacterSheetStep).exists()).toBe(true);
    expect(wizard.find('[data-testid="csd-back-person"]').exists()).toBe(false);
    wizard.unmount();
    stepState.back = null;
  });

  it("says why a new person could not be made, and stays on their fields", async () => {
    createCharacter.mockRejectedValue(new Error("server down"));
    const wrapper = mount(CharacterSheetsDialog, {
      props: { open: true, newPerson: true },
      global: { stubs: { teleport: true } },
      attachTo: document.body,
    });
    await flushPromises();
    await wrapper.find('[data-testid="csd-person"] input').setValue("Ode");
    await wrapper.find('[data-testid="csd-next"]').trigger("click");
    await flushPromises();
    expect(wrapper.find('[role="alert"]').text()).toContain("Couldn't save Ode");
    expect(wrapper.findComponent(CharacterSheetStep).exists()).toBe(false);
    expect(wrapper.emitted("people-changed")).toBeUndefined();
    wrapper.unmount();
  });

  it("deletes the person it made when the wizard is cancelled, or closed on their fields", async () => {
    createCharacter.mockResolvedValue({ status: "ok", character: { id: 23, name: "Ivy" } });
    deleteCharacter.mockResolvedValue({ status: "success" });
    const open = async () => {
      const wrapper = mount(CharacterSheetsDialog, {
        props: { open: true, newPerson: true },
        global: { stubs: { teleport: true } },
        attachTo: document.body,
      });
      await flushPromises();
      await wrapper.find('[data-testid="csd-person"] input').setValue("Ivy");
      await wrapper.find('[data-testid="csd-next"]').trigger("click");
      await flushPromises();
      return wrapper;
    };

    const cancelled = await open();
    await cancelButton(cancelled).trigger("click");
    await flushPromises();
    expect(deleteCharacter).toHaveBeenCalledWith(23);
    expect(cancelled.emitted("people-changed")).toHaveLength(2);
    expect(cancelled.emitted("close")).toHaveLength(1);
    cancelled.unmount();

    // Back on the fields there is no draw to keep: the X discards too.
    deleteCharacter.mockClear();
    const backed = await open();
    await backed.find('[data-testid="csd-back-person"]').trigger("click");
    await closeButton(backed).trigger("click");
    await flushPromises();
    expect(deleteCharacter).toHaveBeenCalledWith(23);
    backed.unmount();

    // Closed on the sheets, the person stays with the draw kept for them.
    deleteCharacter.mockClear();
    const kept = await open();
    await closeButton(kept).trigger("click");
    await flushPromises();
    expect(deleteCharacter).not.toHaveBeenCalled();
    kept.unmount();

    // Outside the wizard Cancel never deletes the person it was opened on.
    const plain = mountDialog({ id: 3, name: "Wren" });
    await flushPromises();
    await cancelButton(plain).trigger("click");
    expect(deleteCharacter).not.toHaveBeenCalled();
    plain.unmount();
  });
});
