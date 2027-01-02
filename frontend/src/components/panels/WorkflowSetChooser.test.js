// The slot picker's ranking (#1578): a favourite model leads inside its own
// group and shows the passive heart; it never leaves the group. A checklist
// keeps the order its caller gave.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { h, ref } from "vue";

const listFavourites = vi.fn();
vi.mock("../../api/favourites", () => ({
  listFavourites: (...args) => listFavourites(...args),
  setFavourites: vi.fn(),
}));

import { dropFocusWhileHidden } from "../../testing/hiddenFocus";
import WorkflowSetChooser from "./WorkflowSetChooser.vue";

// Vuetify is not installed in the test app; the menu renders its content inline.
const VMenuStub = {
  name: "VMenu",
  props: { modelValue: { type: Boolean, default: false } },
  emits: ["update:modelValue"],
  setup(props, { slots }) {
    return () => (props.modelValue ? slots.default?.() : null);
  },
};

const row = (id, name, sha256) => ({
  id,
  display_name: name,
  filename: `${name.toLowerCase()}.safetensors`,
  sha256,
});

const SECTION = {
  id: "checkpoint",
  label: "Used with this checkpoint",
  items: [
    { id: 1, row: row(1, "Plain", "p".repeat(64)), detail: "2 GB" },
    { id: 2, row: row(2, "Liked", "f".repeat(64)), detail: "1 GB" },
    { id: 3, row: row(3, "Other", "o".repeat(64)), detail: "3 GB" },
  ],
};

function mountChooser(sections = [SECTION]) {
  const wrapper = mount(WorkflowSetChooser, {
    props: { open: true, sections, pick: true, label: "Add model" },
    global: {
      plugins: [createPinia()],
      stubs: { VMenu: VMenuStub, VIcon: true, ModelMark: true, Segmented: true },
    },
    attachTo: document.body,
  });
  return wrapper;
}

const names = (wrapper) =>
  wrapper.findAll(".wsc__nm").map((entry) => entry.text());

describe("the slot picker's favourites (#1578)", () => {
  beforeEach(() => {
    listFavourites.mockReset().mockResolvedValue({
      model: ["f".repeat(64)],
      workflow: [],
      set: [],
    });
  });

  it("a favourite model leads its group, and draws the passive heart", async () => {
    const wrapper = mountChooser();
    await flushPromises();
    expect(names(wrapper)).toEqual(["Liked", "Plain", "Other"]);
    const hearts = wrapper.findAll(".fav-heart--passive");
    expect(hearts).toHaveLength(1);
    expect(hearts[0].element.closest('[role="option"]').textContent).toContain("Liked");
    wrapper.unmount();
  });

  it("with no favourite the order is the caller's, and no heart is drawn", async () => {
    listFavourites.mockResolvedValue({ model: [], workflow: [], set: [] });
    const wrapper = mountChooser();
    await flushPromises();
    expect(names(wrapper)).toEqual(["Plain", "Liked", "Other"]);
    expect(wrapper.findAll(".fav-heart--passive")).toHaveLength(0);
    wrapper.unmount();
  });

  it("a favourite in a lower group never climbs over the group above", async () => {
    const above = {
      id: "sets",
      label: "In your SDXL sets",
      items: [{ id: 1, row: row(1, "Plain", "p".repeat(64)), detail: "" }],
    };
    const below = {
      id: "all",
      label: "All other models",
      items: [{ id: 2, row: row(2, "Liked", "f".repeat(64)), detail: "" }],
    };
    const wrapper = mountChooser([above, below]);
    await flushPromises();
    expect(names(wrapper)).toEqual(["Plain", "Liked"]);
    wrapper.unmount();
  });

  it("a checklist keeps the order its caller gave", async () => {
    const wrapper = mountChooser([{ ...SECTION, items: SECTION.items.map((i) => ({ ...i, checked: true })) }]);
    wrapper.setProps({ pick: false });
    await flushPromises();
    expect(names(wrapper)).toEqual(["Plain", "Liked", "Other"]);
    wrapper.unmount();
  });
});

describe("the checklist's keys", () => {
  beforeEach(() => {
    listFavourites.mockReset().mockResolvedValue({ model: [], workflow: [], set: [] });
  });

  it("leaves an input method's Space to it", async () => {
    const wrapper = mountChooser();
    await wrapper.setProps({ pick: false });
    const field = wrapper.find("input");
    const ticked = () => wrapper.findAll('[aria-selected="true"]').length;
    await field.trigger("keydown", { key: "ArrowDown" });
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      await field.trigger("keydown", { key: " ", ...init });
      expect(ticked()).toBe(0);
    }
    await field.trigger("keydown", { key: " " });
    expect(ticked()).toBe(1);
    wrapper.unmount();
  });

  it("leaves the arrows and Enter of an input method's composition to it", async () => {
    const wrapper = mountChooser();
    await flushPromises();
    const field = wrapper.find("input");
    const cursor = () => wrapper.find(".wsc__r--cur .wsc__nm");
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      await field.trigger("keydown", { key: "ArrowDown", ...init });
      expect(cursor().exists()).toBe(false);
      await field.trigger("keydown", { key: "Enter", ...init });
      expect(wrapper.emitted("add")).toBeUndefined();
    }
    await field.trigger("keydown", { key: "ArrowDown" });
    await field.trigger("keydown", { key: "ArrowDown" });
    const second = cursor().text();
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      await field.trigger("keydown", { key: "ArrowUp", ...init });
      expect(cursor().text()).toBe(second);
    }

    await field.trigger("keydown", { key: "ArrowUp" });
    expect(cursor().text()).not.toBe(second);
    await field.trigger("keydown", { key: "Enter" });
    expect(wrapper.emitted("add")).toHaveLength(1);
    wrapper.unmount();
  });
});

it("has focus in its field once the menu's transition shows it", async () => {
  // Without it the first letter typed went to the page's own shortcuts.
  const focusSpy = dropFocusWhileHidden();
  const visibility = ref("hidden");
  const MenuEntering = {
    setup: (_props, { slots }) => {
      setTimeout(() => (visibility.value = "visible"), 40);
      return () =>
        h("div", { style: { visibility: visibility.value } }, slots.default?.());
    },
  };
  const wrapper = mount(WorkflowSetChooser, {
    props: { open: true, sections: [SECTION], pick: true, label: "Add model" },
    global: {
      plugins: [createPinia()],
      stubs: { VMenu: MenuEntering, VIcon: true, ModelMark: true, Segmented: true },
    },
    attachTo: document.body,
  });
  await vi.waitFor(() =>
    expect(document.activeElement.getAttribute("role")).toBe("combobox"),
  );
  wrapper.unmount();
  focusSpy.mockRestore();
});
