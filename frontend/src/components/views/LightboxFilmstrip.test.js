// The lightbox filmstrip's picks: Ctrl or Cmd picks a thumb, a plain click
// still goes to it, and each pick wears its place in the order picked.

import { describe, it, expect, vi } from "vitest";
import { mount } from "@vue/test-utils";

vi.mock("vuetify/components", async (importOriginal) => ({
  ...(await importOriginal()),
  // Tooltip.vue wraps VTooltip: render the activator only, as a closed tip does.
  VTooltip: {
    name: "VTooltip",
    setup:
      (_p, { slots }) =>
      () =>
        slots.activator?.({ props: {} }),
  },
}));

import LightboxFilmstrip from "./LightboxFilmstrip.vue";

const ITEMS = [
  { id: 7, index: 0, thumbSrc: "t7.webp" },
  { id: 5, index: 1, thumbSrc: "t5.webp" },
  { id: 3, index: 2, thumbSrc: "t3.webp" },
];

function mountStrip(pickedIds = []) {
  return mount(LightboxFilmstrip, {
    props: { items: ITEMS, pickedIds },
    global: { stubs: { "v-icon": true, "transition-group": false } },
  });
}

describe("LightboxFilmstrip picks", () => {
  it("picks with Ctrl or Cmd and goes to the picture on a plain click", async () => {
    const strip = mountStrip();
    const thumbs = strip.findAll(".filmstrip-thumb");
    await thumbs[1].trigger("click", { ctrlKey: true });
    await thumbs[2].trigger("click", { metaKey: true });
    await thumbs[0].trigger("click");
    expect(strip.emitted("pick").map(([item]) => item.id)).toEqual([5, 3]);
    expect(strip.emitted("select")).toEqual([[0]]);
  });

  it("asks for the run up to a thumb on a Shift-click", async () => {
    const strip = mountStrip();
    await strip.findAll(".filmstrip-thumb")[2].trigger("click", {
      shiftKey: true,
    });
    expect(strip.emitted("pick-range")[0][0].id).toBe(3);
    expect(strip.emitted("pick")).toBeUndefined();
    expect(strip.emitted("select")).toBeUndefined();
  });

  it("says which thumb the pointer is on, but not a finger", async () => {
    const strip = mountStrip();
    const thumb = strip.findAll(".filmstrip-thumb")[1];
    const pointer = (type, pointerType) => {
      const event = new Event(type);
      event.pointerType = pointerType;
      thumb.element.dispatchEvent(event);
    };
    pointer("pointerenter", "touch");
    pointer("pointerleave", "touch");
    expect(strip.emitted("point")).toBeUndefined();
    pointer("pointerenter", "mouse");
    pointer("pointerleave", "mouse");
    expect(strip.emitted("point")).toEqual([[ITEMS[1]], [null]]);
  });

  it("hands a right-click on a thumb to the lightbox's menu", async () => {
    const strip = mountStrip();
    await strip.findAll(".filmstrip-thumb")[1].trigger("contextmenu");
    expect(strip.emitted("context-menu")[0][0].id).toBe(5);
  });

  it("numbers each pick in the order picked", () => {
    const strip = mountStrip(["5", "7"]);
    const thumbs = strip.findAll(".filmstrip-thumb");
    expect(thumbs[1].find(".filmstrip-badge--pick").text()).toBe("1");
    expect(thumbs[0].find(".filmstrip-badge--pick").text()).toBe("2");
    expect(thumbs[2].find(".filmstrip-badge--pick").exists()).toBe(false);
    expect(thumbs[1].classes()).toContain("filmstrip-thumb--picked");
    expect(
      thumbs[2].find(".filmstrip-picture").attributes("aria-pressed"),
    ).toBe("false");
  });

  it("names each thumb for its picture, as the grid names its tiles", () => {
    // Every thumb read "Thumbnail", so a screen reader could not tell them apart.
    const strip = mount(LightboxFilmstrip, {
      props: {
        items: [
          { ...ITEMS[0], file_path: "/pics/a.jpg", width: 640, height: 480 },
          { ...ITEMS[1], file_path: "C:\\pics\\b.mp4", isVideo: true },
          { id: 3, index: 2 },
        ],
      },
      global: { stubs: { "v-icon": true, "transition-group": false } },
    });
    const names = strip
      .findAll(".filmstrip-picture")
      .map((picture) => picture.attributes("aria-label"));
    expect(names).toEqual([
      "Picture a.jpg, 640 by 480 pixels",
      "Video b.mp4",
      "Picture ID 3",
    ]);
    // The picture inside adds nothing to the button's name.
    expect(strip.find(".filmstrip-thumb-image").attributes("alt")).toBe("");
  });
});

describe("LightboxFilmstrip selection ring", () => {
  const selected = (pickedIds) =>
    mount(LightboxFilmstrip, {
      props: {
        items: ITEMS.map((item) => ({ ...item, isActive: item.id === 7 })),
        pickedIds,
      },
      global: { stubs: { "v-icon": true, "transition-group": false } },
    })
      .findAll(".filmstrip-thumb")
      .map((thumb) => thumb.classes("filmstrip-thumb--selected"));

  it("is on the picture on screen until others are picked", () => {
    expect(selected([])).toEqual([true, false, false]);
  });

  it("is on every pick, and on the picture on screen only as one of them", () => {
    expect(selected(["7", "5"])).toEqual([true, true, false]);
    expect(selected(["5", "3"])).toEqual([false, true, true]);
  });
});

// Scrolled natively over a spacer: 30 thumbs of 100px in a 700px viewport,
// side by side.
describe("LightboxFilmstrip scrolling", () => {
  const OFFSETS = Array.from({ length: 30 }, (_, i) => i * 100);
  const WIDTHS = OFFSETS.map(() => 100);

  function mountScrolling(scrollLeft = 0, props = {}) {
    const strip = mount(LightboxFilmstrip, {
      props: {
        items: ITEMS.map((item, i) => ({ ...item, index: i + 4 })),
        offsets: OFFSETS,
        widths: WIDTHS,
        ...props,
      },
      global: { stubs: { "v-icon": true, "transition-group": false } },
    });
    const el = strip.find(".filmstrip-viewport").element;
    Object.defineProperty(el, "clientWidth", { value: 700, configurable: true });
    el.scrollLeft = scrollLeft;
    el.scrollTo = vi.fn();
    return { strip, el };
  }

  it("is as wide as every thumb, with the drawn ones placed where they belong", () => {
    const { strip } = mountScrolling();
    expect(strip.find(".filmstrip-sizer").attributes("style")).toContain(
      "width: 3000px",
    );
    const style = strip.findAll(".filmstrip-thumb")[0].attributes("style");
    expect(style).toContain("left: 400px");
    expect(style).toContain("width: 100px");
  });

  it("draws each thumb at the width it is given", () => {
    // The lightbox sizes each thumb to its picture's shape.
    const { strip } = mountScrolling(0, {
      offsets: [0, 58, 100],
      widths: [56, 40, 75],
      items: ITEMS,
    });
    const thumbs = strip.findAll(".filmstrip-thumb");
    expect(thumbs[1].attributes("style")).toContain("left: 58px");
    expect(thumbs[1].attributes("style")).toContain("width: 40px");
    expect(strip.find(".filmstrip-sizer").attributes("style")).toContain(
      "width: 175px",
    );
  });

  it("marks the picture on screen", () => {
    const { strip } = mountScrolling(0, {
      items: ITEMS.map((item, i) => ({ ...item, index: i, isActive: i === 1 })),
    });
    const thumbs = strip.findAll(".filmstrip-thumb");
    expect(thumbs[1].classes()).toContain("filmstrip-thumb--active");
    expect(
      thumbs[1].find(".filmstrip-picture").attributes("aria-current"),
    ).toBe("true");
    expect(thumbs[0].classes()).not.toContain("filmstrip-thumb--active");
  });

  it("drops a thumb that scrolls out of the window at once", async () => {
    // A leaving thumb kept in the DOM for a frame shifted the strip on each
    // step of a scroll.
    const { strip } = mountScrolling();
    await strip.setProps({ items: ITEMS.slice(1) });
    expect(strip.findAll(".filmstrip-thumb")).toHaveLength(ITEMS.length - 1);
  });

  it("reports the thumbs in view as it scrolls", async () => {
    const { strip, el } = mountScrolling();
    el.scrollLeft = 350;
    await strip.find(".filmstrip-viewport").trigger("scroll");
    expect(strip.emitted("visible-range")).toEqual([[{ first: 3, last: 10 }]]);
  });

  it("reports the thumbs in view again when the strip widens", () => {
    // Shutting the rail widens the strip with no scroll to say so.
    let resized = null;
    const Original = globalThis.ResizeObserver;
    globalThis.ResizeObserver = class {
      constructor(callback) {
        resized = callback;
      }
      observe() {}
      disconnect() {}
    };
    try {
      const { strip, el } = mountScrolling(0);
      Object.defineProperty(el, "clientWidth", { value: 1000 });
      resized();
      expect(strip.emitted("visible-range").at(-1)).toEqual([
        { first: 0, last: 10 },
      ]);
    } finally {
      globalThis.ResizeObserver = Original;
    }
  });

  it("turns a mouse wheel into a sideways scroll", async () => {
    const { strip, el } = mountScrolling(100);
    const wheel = new WheelEvent("wheel", {
      deltaY: 120,
      bubbles: true,
      cancelable: true,
    });
    el.dispatchEvent(wheel);
    expect(el.scrollLeft).toBe(220);
    expect(wheel.defaultPrevented).toBe(true);
    // A trackpad's own sideways swipe is left to the browser.
    const swipe = new WheelEvent("wheel", {
      deltaX: 80,
      deltaY: 10,
      bubbles: true,
      cancelable: true,
    });
    el.dispatchEvent(swipe);
    expect(swipe.defaultPrevented).toBe(false);
    expect(el.scrollLeft).toBe(220);
    // A wheel that counts lines (Firefox) moves by more than a pixel a line.
    el.dispatchEvent(
      new WheelEvent("wheel", { deltaY: 3, deltaMode: 1, cancelable: true }),
    );
    expect(el.scrollLeft).toBe(340);
    strip.unmount();
  });

  it("leaves a thumb that is in view where it is", () => {
    const { strip, el } = mountScrolling(0);
    strip.vm.reveal(6);
    expect(el.scrollLeft).toBe(0);
    expect(el.scrollTo).not.toHaveBeenCalled();
  });

  it("eases a thumb just past an edge in by the least that shows it", () => {
    const { strip, el } = mountScrolling(500);
    strip.vm.reveal(12);
    expect(el.scrollTo).toHaveBeenLastCalledWith({
      left: 600,
      behavior: "smooth",
    });
    strip.vm.reveal(4);
    expect(el.scrollTo).toHaveBeenLastCalledWith({
      left: 400,
      behavior: "smooth",
    });
  });

  it("centres a far thumb at once, and reports it", () => {
    const { strip, el } = mountScrolling(0);
    strip.vm.reveal(20);
    expect(el.scrollTo).not.toHaveBeenCalled();
    expect(el.scrollLeft).toBe(1700);
    expect(strip.emitted("visible-range")).toEqual([[{ first: 17, last: 24 }]]);
  });

  it("centres when asked, and stops at the ends", () => {
    const { strip, el } = mountScrolling(0);
    strip.vm.reveal(5, { centre: true });
    expect(el.scrollLeft).toBe(200);
    strip.vm.reveal(29, { centre: true });
    expect(el.scrollLeft).toBe(2300);
    strip.vm.reveal(1, { centre: true });
    expect(el.scrollLeft).toBe(0);
  });

  // jsdom has no PointerEvent: a MouseEvent carrying its two fields, with
  // the button held from the press until the release.
  function pointer(target, type, pointerType, clientX = 0) {
    const buttons = type === "pointerup" ? 0 : 1;
    const event = new MouseEvent(type, { bubbles: true, clientX, buttons });
    Object.assign(event, { pointerType, pointerId: 1 });
    target.element.dispatchEvent(event);
  }

  it("pans with a mouse drag, and the drag opens no picture", async () => {
    const { strip, el } = mountScrolling(500);
    const thumb = strip.findAll(".filmstrip-thumb")[1];
    pointer(thumb, "pointerdown", "mouse", 300);
    // A wobble is still a click.
    pointer(thumb, "pointermove", "mouse", 302);
    expect(el.scrollLeft).toBe(500);
    pointer(thumb, "pointermove", "mouse", 180);
    expect(el.scrollLeft).toBe(620);
    pointer(thumb, "pointermove", "mouse", 400);
    expect(el.scrollLeft).toBe(400);
    pointer(thumb, "pointerup", "mouse", 400);
    thumb.element.dispatchEvent(
      new MouseEvent("click", { bubbles: true, detail: 1 }),
    );
    expect(strip.emitted("select")).toBeUndefined();
    el.dispatchEvent(new Event("scroll"));
    expect(strip.emitted("visible-range").at(-1)).toEqual([
      { first: 4, last: 11 },
    ]);

    // The next press is a click again.
    pointer(thumb, "pointerdown", "mouse", 300);
    pointer(thumb, "pointerup", "mouse", 300);
    await thumb.trigger("click");
    expect(strip.emitted("select")).toEqual([[5]]);
  });

  it("lets a thumb take the keyboard straight after a drag", () => {
    const { strip } = mountScrolling(500);
    const thumb = strip.findAll(".filmstrip-thumb")[1];
    pointer(thumb, "pointerdown", "mouse", 300);
    pointer(thumb, "pointermove", "mouse", 200);
    pointer(thumb, "pointerup", "mouse", 200);
    // Enter on a focused button: a click with detail 0.
    thumb.element.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(strip.emitted("select")).toEqual([[5]]);
  });

  it("forgets a press released outside the strip", () => {
    const { strip, el } = mountScrolling(500);
    const thumb = strip.findAll(".filmstrip-thumb")[1];
    pointer(thumb, "pointerdown", "mouse", 300);
    // Released over the stage, before the pan took the pointer.
    window.dispatchEvent(new MouseEvent("pointerup"));
    // A later press elsewhere, dragged across the strip, pans nothing.
    pointer(thumb, "pointermove", "mouse", 100);
    pointer(thumb, "pointermove", "mouse", 50);
    expect(el.scrollLeft).toBe(500);
  });

  it("leaves a touch to pan natively", () => {
    const { strip, el } = mountScrolling(500);
    const thumb = strip.findAll(".filmstrip-thumb")[1];
    pointer(thumb, "pointerdown", "touch", 300);
    pointer(thumb, "pointermove", "touch", 100);
    expect(el.scrollLeft).toBe(500);
  });

  it("leaves the arrow keys to the lightbox instead of scrolling", () => {
    const { strip } = mountScrolling();
    const thumb = strip.find(".filmstrip-thumb").element;
    for (const key of ["ArrowDown", "ArrowUp", "PageDown"]) {
      const event = new KeyboardEvent("keydown", {
        key,
        bubbles: true,
        cancelable: true,
      });
      thumb.dispatchEvent(event);
      expect(event.defaultPrevented).toBe(key !== "PageDown");
    }
  });
});
