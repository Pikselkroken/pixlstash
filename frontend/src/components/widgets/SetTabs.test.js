// A picture's sets as tabs on its grid card (#3320).

import { afterEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import SetTabs from "./SetTabs.vue";
import { activeSetDrag, endSetDrag } from "../../utils/setDrag.js";

const globalOpts = { global: { stubs: { "v-icon": true } } };

const SETS = [1, 2, 3, 4, 5].map((id) => ({
  id,
  name: `Set ${id}`,
  set_icon: "mdi-heart",
  set_color: "#e53935",
  picture_count: id * 10,
}));

function mountTabs(props) {
  return mount(SetTabs, { ...globalOpts, props, attachTo: document.body });
}

afterEach(() => {
  vi.useRealTimers();
  endSetDrag();
  document.body.innerHTML = "";
});

describe("SetTabs", () => {
  it("draws nothing for a picture in no set", () => {
    const wrapper = mountTabs({ sets: [] });
    expect(wrapper.find('[data-testid="set-tabs"]').exists()).toBe(false);
  });

  it("draws four tabs, the fourth turning into +N past that", () => {
    expect(
      mountTabs({ sets: SETS.slice(0, 4) }).findAll('[data-testid="set-tab"]'),
    ).toHaveLength(4);
    const wrapper = mountTabs({ sets: SETS });
    expect(wrapper.findAll('[data-testid="set-tab"]')).toHaveLength(3);
    expect(wrapper.get('[data-testid="set-tab-more"]').text()).toBe("+2");
  });

  it("opens the set from a collapsed tab, without opening the shelf", async () => {
    const wrapper = mountTabs({ sets: SETS.slice(0, 2) });
    const tab = wrapper.findAll('[data-testid="set-tab"]')[1];
    expect(tab.attributes("aria-label")).toBe("Open set Set 2");
    await tab.trigger("click");
    expect(wrapper.emitted("open")).toEqual([[SETS[1]]]);
    expect(wrapper.vm.open).toBe(false);
  });

  it("pulls out labelled tabs after the pointer rests", async () => {
    vi.useFakeTimers();
    const wrapper = mountTabs({ sets: SETS.slice(0, 2) });
    await wrapper.get('[data-testid="set-tabs"]').trigger("mouseenter");
    expect(wrapper.text()).not.toContain("Set 1");
    // Generous, so a pointer that came to click a tab gets there first.
    vi.advanceTimersByTime(999);
    await wrapper.vm.$nextTick();
    expect(wrapper.text()).not.toContain("Set 1");
    vi.advanceTimersByTime(1);
    await wrapper.vm.$nextTick();
    expect(wrapper.text()).toContain("Set 1");
    expect(wrapper.text()).toContain("20");
    await wrapper.get('[data-testid="set-tabs"]').trigger("mouseleave");
    expect(wrapper.text()).not.toContain("Set 1");
  });

  it("+N pins the shelf open with every set in it", async () => {
    const wrapper = mountTabs({ sets: SETS });
    await wrapper.get('[data-testid="set-tab-more"]').trigger("click");
    expect(wrapper.findAll('[data-testid="set-tab"]')).toHaveLength(5);
    expect(wrapper.emitted("open")).toBeUndefined();
    await wrapper.get('[data-testid="set-tabs"]').trigger("mouseleave");
    expect(wrapper.findAll('[data-testid="set-tab"]')).toHaveLength(5);
  });

  it("+N hands focus to the first hidden set, and Escape gives it back", async () => {
    const wrapper = mountTabs({ sets: SETS });
    const more = wrapper.get('[data-testid="set-tab-more"]');
    more.element.focus();
    await more.trigger("click");
    await wrapper.vm.$nextTick();
    expect(document.activeElement?.getAttribute("aria-label")).toBe(
      "Open set Set 4",
    );

    const outer = vi.fn();
    document.body.addEventListener("keydown", outer);
    await wrapper.get('[data-testid="set-tabs"]').trigger("keydown", {
      key: "Escape",
    });
    await wrapper.vm.$nextTick();
    document.body.removeEventListener("keydown", outer);
    expect(wrapper.vm.open).toBe(false);
    expect(document.activeElement?.dataset.testid).toBe("set-tab-more");
    // The grid's own Escape (clear the selection) is not set off as well.
    expect(outer).not.toHaveBeenCalled();
  });

  it("dragging a tab drags its set", async () => {
    const wrapper = mountTabs({ sets: SETS.slice(0, 1) });
    const data = new Map();
    const dataTransfer = {
      setData: (k, v) => data.set(k, v),
      get types() {
        return [...data.keys()];
      },
    };
    await wrapper.get('[data-testid="set-tab"]').trigger("dragstart", {
      dataTransfer,
    });
    expect(activeSetDrag.value).toMatchObject({ id: 1, name: "Set 1" });
  });
});
