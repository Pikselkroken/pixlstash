// ViewBackButton - the way out of a view that stands in for another.

import { describe, it, expect, vi } from "vitest";
import { mount } from "@vue/test-utils";

vi.mock("vuetify/components", () => ({
  VIcon: { name: "v-icon", template: "<i><slot /></i>" },
  VTooltip: { name: "v-tooltip", template: "<span><slot /></span>" },
}));

import ViewBackButton from "./ViewBackButton.vue";

const mountFrom = (template) =>
  mount({ components: { ViewBackButton }, template });

describe("ViewBackButton", () => {
  // Vue reads an undeclared `on-dark` as a listener and drops it on the way
  // through, so the label kept the light theme's dark ink on the dark toolbar.
  it("takes the on-dark ink when its parent asks for it", () => {
    const w = mountFrom(
      '<ViewBackButton label="Tags" tooltip="Back" on-dark />',
    );
    expect(w.get("button").classes()).toContain("bar-btn--on-dark");
  });

  it("keeps the theme's ink otherwise", () => {
    const w = mountFrom('<ViewBackButton label="Tags" tooltip="Back" />');
    expect(w.get("button").classes()).not.toContain("bar-btn--on-dark");
  });
});
