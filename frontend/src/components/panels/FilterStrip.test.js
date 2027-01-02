// The active-filter strip hands keyboard focus on when a chip goes: to the
// chip now in its place, else the one before it, else the screen's Filters
// button once the strip itself is gone. Without that, the focused × unmounts
// and focus falls to the page.

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { defineComponent, h, ref } from "vue";
import { flushPromises, mount } from "@vue/test-utils";

import FilterStrip from "./FilterStrip.vue";

let wrapper;

beforeEach(() => {
  setActivePinia(createPinia());
});

afterEach(() => {
  wrapper?.unmount();
});

/** A screen with a Filters button and a strip of `names`, one chip each. */
function mountScreen(names) {
  const chips = ref([]);
  chips.value = names.map((name) => ({
    key: name,
    kind: "Tag",
    value: name,
    remove: () => {
      chips.value = chips.value.filter((c) => c.key !== name);
    },
  }));
  const Screen = defineComponent({
    setup: () => () =>
      h("div", [
        h("button", { "data-filters-button": "" }, "Filter"),
        h(FilterStrip, {
          inline: true,
          chips: chips.value,
          ofLabel: "3 of 9",
          onClearAll: () => (chips.value = []),
        }),
      ]),
  });
  wrapper = mount(Screen, {
    attachTo: document.body,
    global: { stubs: { "v-icon": true, Tooltip: true } },
  });
  return chips;
}

/** Click a button as a keyboard press leaves it: focused first. */
async function press(button) {
  button.element.focus();
  await button.trigger("click");
  await flushPromises();
}

const xs = () => wrapper.findAll(".filter-chip-x");

describe("FilterStrip", () => {
  it("hands focus to the next chip, then the one before, then Filters", async () => {
    const chips = mountScreen(["hat", "rain", "sea"]);

    await press(xs()[1]);
    expect(chips.value.map((c) => c.key)).toEqual(["hat", "sea"]);
    expect(document.activeElement).toBe(xs()[1].element);
    expect(document.activeElement.getAttribute("aria-label")).toBe(
      "Remove filter: Tag sea",
    );

    await press(xs()[1]);
    expect(document.activeElement.getAttribute("aria-label")).toBe(
      "Remove filter: Tag hat",
    );

    await press(xs()[0]);
    expect(wrapper.find(".filter-strip").exists()).toBe(false);
    expect(document.activeElement).toBe(
      wrapper.find("[data-filters-button]").element,
    );
  });

  it("hands focus to Filters after Clear all", async () => {
    const chips = mountScreen(["hat", "rain"]);
    await press(wrapper.find(".filter-strip-clear"));
    expect(chips.value).toEqual([]);
    expect(document.activeElement).toBe(
      wrapper.find("[data-filters-button]").element,
    );
  });

  it("leaves focus alone when it was not in the strip", async () => {
    mountScreen(["hat", "rain"]);
    const outside = document.createElement("input");
    document.body.appendChild(outside);
    outside.focus();
    await xs()[0].trigger("click");
    await flushPromises();
    expect(document.activeElement).toBe(outside);
    outside.remove();
  });
});
