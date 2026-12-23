import { describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";

vi.mock("vuetify/components", () => ({
  VIcon: { name: "v-icon", template: "<i><slot /></i>" },
  VDialog: { name: "v-dialog", template: "<div><slot /></div>" },
  VTooltip: { template: '<slot name="activator" :props="{}" :is-active="false" />' },
}));

import SkinDetailSetDialog from "./SkinDetailSetDialog.vue";
import { SET_COLORS } from "../../utils/setAppearance.js";

const SETS = [
  { id: 1, name: "Everyday", colour: 0, layers: [] },
  { id: 4, name: "Close-up", colour: 1, layers: [] },
];

const swatches = (wrapper) => wrapper.findAll(".skin-set-dialog__swatch");

describe("SkinDetailSetDialog", () => {
  // A new set takes the next colour in the cycle: no colour is offered to choose.
  it("offers no colour for a new set and gives it the next one in the cycle", async () => {
    const wrapper = mount(SkinDetailSetDialog, {
      props: { open: true, mode: "new", sets: SETS },
    });
    expect(swatches(wrapper)).toHaveLength(0);
    expect(wrapper.text()).not.toContain("Colour");

    await wrapper.get('[data-testid="skin-set-name"] input').setValue("Studio");
    await wrapper.get('[data-testid="skin-set-save"]').trigger("click");
    expect(wrapper.emitted("save")[0][0]).toEqual({
      name: "Studio",
      colour: SETS.length % SET_COLORS.length,
    });
  });

  // Editing a set still recolours it.
  it("still lets Edit set change the colour", async () => {
    const wrapper = mount(SkinDetailSetDialog, {
      props: { open: true, mode: "edit", set: SETS[1], sets: SETS },
    });
    expect(swatches(wrapper)).toHaveLength(SET_COLORS.length);
    await swatches(wrapper)[3].trigger("click");
    await wrapper.get('[data-testid="skin-set-save"]').trigger("click");
    expect(wrapper.emitted("save")[0][0]).toEqual({ name: "Close-up", colour: 3 });
  });
});
