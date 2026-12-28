// A picture's sets as tabs on its grid card (#3320).

import { afterEach, describe, expect, it, vi } from "vitest";
import { DOMWrapper, flushPromises, mount } from "@vue/test-utils";
import SetTabs from "./SetTabs.vue";
import { activeSetDrag, endSetDrag } from "../../utils/setDrag.js";

const globalOpts = { global: { stubs: { "v-icon": true, Tooltip: true } } };

const SETS = [1, 2, 3, 4, 5].map((id) => ({
  id,
  name: `Set ${id}`,
  set_icon: "mdi-heart",
  set_color: "#e53935",
  picture_count: id * 10,
}));

let mounted = [];

function mountTabs(props) {
  const wrapper = mount(SetTabs, {
    ...globalOpts,
    props,
    attachTo: document.body,
  });
  mounted.push(wrapper);
  return wrapper;
}

// The pulled-out shelf is teleported to the page body (#3664).
const body = () => new DOMWrapper(document.body);
const shelf = () => body().find('[data-testid="set-shelf"]');
const shelfTabs = () =>
  body().findAll('[data-testid="set-shelf"] [data-testid="set-tab"]');

// jsdom lays nothing out: give the resting strip and the shelf a size.
function stubLayout({ tabsLeft, shelfWidth, tabsTop = 100 }) {
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
    function () {
      return this.dataset.testid === "set-tabs"
        ? {
            left: tabsLeft,
            right: tabsLeft + 16,
            top: tabsTop,
            bottom: tabsTop + 40,
          }
        : { left: 0, right: 0, top: 0, bottom: 0 };
    },
  );
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockImplementation(
    function () {
      return this.dataset.testid === "set-shelf" ? shelfWidth : 0;
    },
  );
}

afterEach(() => {
  // Unmounting closes the shelf, which takes its window listeners with it.
  mounted.forEach((wrapper) => wrapper.unmount());
  mounted = [];
  vi.useRealTimers();
  vi.restoreAllMocks();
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
    expect(shelf().exists()).toBe(false);
    // Generous, so a pointer that came to click a tab gets there first.
    vi.advanceTimersByTime(999);
    await wrapper.vm.$nextTick();
    expect(shelf().exists()).toBe(false);
    vi.advanceTimersByTime(1);
    await wrapper.vm.$nextTick();
    expect(shelf().text()).toContain("Set 1");
    expect(shelf().text()).toContain("20");
    await wrapper.get('[data-testid="set-tabs"]').trigger("mouseleave");
    expect(shelf().exists()).toBe(false);
  });

  it("+N pins the shelf open with every set in it", async () => {
    const wrapper = mountTabs({ sets: SETS });
    await wrapper.get('[data-testid="set-tab-more"]').trigger("click");
    await flushPromises();
    expect(shelfTabs()).toHaveLength(5);
    expect(wrapper.emitted("open")).toBeUndefined();
    await shelf().trigger("mouseleave");
    expect(shelfTabs()).toHaveLength(5);
  });

  it("+N hands focus to the first hidden set, and Escape gives it back", async () => {
    const wrapper = mountTabs({ sets: SETS });
    const more = wrapper.get('[data-testid="set-tab-more"]');
    more.element.focus();
    await more.trigger("click");
    await flushPromises();
    expect(document.activeElement?.getAttribute("aria-label")).toBe(
      "Open set Set 4",
    );

    const outer = vi.fn();
    document.body.addEventListener("keydown", outer);
    await shelf().trigger("keydown", { key: "Escape" });
    await wrapper.vm.$nextTick();
    document.body.removeEventListener("keydown", outer);
    expect(wrapper.vm.open).toBe(false);
    expect(document.activeElement?.dataset.testid).toBe("set-tab-more");
    // The grid's own Escape (clear the selection) is not set off as well.
    expect(outer).not.toHaveBeenCalled();
  });

  it("draws the shelf above the grid, outside the clipping photo frame", async () => {
    const wrapper = mountTabs({ sets: SETS.slice(0, 2) });
    await wrapper.vm.$nextTick();
    wrapper.vm.open = true;
    await wrapper.vm.$nextTick();
    expect(shelf().exists()).toBe(true);
    expect(shelf().element.parentElement).toBe(document.body);
    // The resting strip it covers is hidden with it, out of the tab order.
    expect(wrapper.get('[data-testid="set-tabs"]').classes()).toContain(
      "set-tabs--lifted",
    );
  });

  it("puts the shelf in the app shell even when the shell came after the card", async () => {
    const wrapper = mountTabs({ sets: SETS });
    // On the app's first render the cards are set up before the shell is in
    // the page: the shelf must still go into it, under the lightbox.
    const shell = document.createElement("div");
    shell.className = "app-viewport";
    document.body.appendChild(shell);
    try {
      await wrapper.get('[data-testid="set-tab-more"]').trigger("click");
      await flushPromises();
      expect(shelf().element.parentElement).toBe(shell);
    } finally {
      wrapper.unmount();
      mounted = mounted.filter((w) => w !== wrapper);
      shell.remove();
    }
  });

  it("slides out to the right from where the tabs rested", async () => {
    stubLayout({ tabsLeft: 200, shelfWidth: 180 });
    const wrapper = mountTabs({ sets: SETS.slice(0, 2) });
    vi.useFakeTimers();
    await wrapper.get('[data-testid="set-tabs"]').trigger("mouseenter");
    vi.advanceTimersByTime(1000);
    vi.useRealTimers();
    await flushPromises();
    expect(wrapper.vm.flipped).toBe(false);
    expect(shelf().element.style.left).toBe("200px");
    expect(shelf().element.style.top).toBe("100px");
  });

  it("flips to the left where there is no room on the right", async () => {
    stubLayout({ tabsLeft: window.innerWidth - 40, shelfWidth: 180 });
    const wrapper = mountTabs({ sets: SETS });
    await wrapper.get('[data-testid="set-tab-more"]').trigger("click");
    await flushPromises();
    expect(wrapper.vm.flipped).toBe(true);
    // Its right edge on the resting tabs' right edge.
    expect(shelf().element.style.left).toBe(
      `${window.innerWidth - 40 + 16 - 180}px`,
    );
  });

  it("stays open while the pointer moves from the tabs onto the shelf", async () => {
    const wrapper = mountTabs({ sets: SETS.slice(0, 2) });
    wrapper.vm.open = true;
    await wrapper.vm.$nextTick();
    await wrapper.get('[data-testid="set-tabs"]').trigger("mouseleave", {
      relatedTarget: shelfTabs()[0].element,
    });
    expect(shelf().exists()).toBe(true);
    await shelf().trigger("mouseleave", { relatedTarget: document.body });
    expect(shelf().exists()).toBe(false);
  });

  it("opens the set from a pulled-out tab", async () => {
    const wrapper = mountTabs({ sets: SETS.slice(0, 2) });
    wrapper.vm.open = true;
    await wrapper.vm.$nextTick();
    await shelfTabs()[1].trigger("click");
    expect(wrapper.emitted("open")).toEqual([[SETS[1]]]);
  });

  it("closes once its card has scrolled out of the grid", async () => {
    stubLayout({ tabsLeft: 200, shelfWidth: 180 });
    const wrapper = mountTabs({ sets: SETS });
    await wrapper.get('[data-testid="set-tab-more"]').trigger("click");
    await flushPromises();
    expect(shelf().exists()).toBe(true);
    vi.restoreAllMocks();
    stubLayout({ tabsLeft: 200, shelfWidth: 180, tabsTop: -200 });
    window.dispatchEvent(new Event("scroll"));
    await flushPromises();
    expect(shelf().exists()).toBe(false);
    // +N had handed focus to the shelf: it comes back, not to the page body.
    expect(document.activeElement?.dataset.testid).toBe("set-tab-more");
  });

  it("closes when its card moves to another place in the list", async () => {
    const wrapper = mountTabs({ sets: SETS, cardIdx: 4 });
    await wrapper.find('[data-testid="set-tab-more"]').trigger("click");
    await flushPromises();
    expect(shelf().exists()).toBe(true);
    await wrapper.setProps({ cardIdx: 7 });
    expect(shelf().exists()).toBe(false);
  });

  it("does not open for a card that moved while the pointer rested", async () => {
    vi.useFakeTimers();
    const wrapper = mountTabs({ sets: SETS, cardIdx: 4 });
    await wrapper.get('[data-testid="set-tabs"]').trigger("mouseenter");
    await wrapper.setProps({ cardIdx: 7 });
    vi.advanceTimersByTime(1000);
    await wrapper.vm.$nextTick();
    expect(shelf().exists()).toBe(false);
  });

  it("a press elsewhere closes the pinned shelf without taking focus back", async () => {
    const wrapper = mountTabs({ sets: SETS });
    await wrapper.get('[data-testid="set-tab-more"]').trigger("click");
    await flushPromises();
    expect(shelf().element.contains(document.activeElement)).toBe(true);
    document.body.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    await flushPromises();
    expect(shelf().exists()).toBe(false);
    expect(document.activeElement?.dataset.testid).not.toBe("set-tab-more");
  });

  it("closes when the picture leaves its last set", async () => {
    const wrapper = mountTabs({ sets: SETS.slice(0, 1) });
    wrapper.vm.open = true;
    await wrapper.vm.$nextTick();
    await wrapper.setProps({ sets: [] });
    await wrapper.setProps({ sets: SETS.slice(0, 1) });
    expect(wrapper.vm.open).toBe(false);
    expect(shelf().exists()).toBe(false);
  });

  it("tabbing off the end of the shelf hands focus back to +N", async () => {
    const wrapper = mountTabs({ sets: SETS });
    await wrapper.get('[data-testid="set-tab-more"]').trigger("click");
    await flushPromises();
    const tabs = shelfTabs();
    tabs[tabs.length - 1].element.focus();
    await shelf().trigger("keydown", { key: "Tab" });
    await flushPromises();
    expect(shelf().exists()).toBe(false);
    expect(document.activeElement?.dataset.testid).toBe("set-tab-more");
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
