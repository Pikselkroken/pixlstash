import { describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";

vi.mock("vuetify/components", () => ({
  VIcon: { name: "v-icon", template: "<i><slot /></i>" },
  VDialog: { name: "v-dialog", template: "<div><slot /></div>" },
  VTooltip: { template: '<slot name="activator" :props="{}" :is-active="false" />' },
}));

import SkinDetailDeleteSetDialog from "./SkinDetailDeleteSetDialog.vue";

const SET = { id: 4, name: "Close-up" };
const PLAN = {
  surviving: [{ id: 7, name: "Moles · face" }],
  onlyHere: [{ id: 9, name: "Freckles · dense" }],
};

function mountDialog() {
  return mount(SkinDetailDeleteSetDialog, {
    props: { open: true, set: SET, plan: PLAN },
  });
}

describe("SkinDetailDeleteSetDialog", () => {
  // Layers only in this set are kept unless the box is ticked.
  it("sends deleteLayers false by default and true only when ticked", async () => {
    const wrapper = mountDialog();
    expect(wrapper.get('[data-testid="skin-delete-layers"]').element.checked).toBe(false);
    expect(wrapper.text()).toContain("Moles · face");
    await wrapper.get('[data-testid="skin-delete-set-confirm"]').trigger("click");
    expect(wrapper.emitted("confirm")[0][0]).toEqual({ deleteLayers: false });

    await wrapper.get('[data-testid="skin-delete-layers"]').setValue(true);
    await wrapper.get('[data-testid="skin-delete-set-confirm"]').trigger("click");
    expect(wrapper.emitted("confirm")[1][0]).toEqual({ deleteLayers: true });
  });

  it("does not offer the box when every layer is used by another set", () => {
    const wrapper = mount(SkinDetailDeleteSetDialog, {
      props: { open: true, set: SET, plan: { surviving: PLAN.surviving, onlyHere: [] } },
    });
    expect(wrapper.find('[data-testid="skin-delete-layers"]').exists()).toBe(false);
  });
});
