// The score strip's favourite heart: drawn only where the host asks for it,
// red (the `--on` class) only while the picture is a favourite, and a click
// on it toggles without setting a score.

import { describe, it, expect } from "vitest";
import { mount } from "@vue/test-utils";

import StarRatingOverlay from "./StarRatingOverlay.vue";

// Mounted as the grid tile and the rail mount it: listening for both events.
const LISTENERS = { onSetScore: () => {}, onToggleFavourite: () => {} };
const mountStrip = (props) =>
  mount(StarRatingOverlay, {
    props: { score: 3, ...LISTENERS, ...props },
    global: { stubs: { Tooltip: true } },
  });

describe("StarRatingOverlay favourite heart", () => {
  it("draws no heart unless the host makes it favouritable", () => {
    const wrapper = mountStrip({});
    expect(wrapper.find(".star-overlay__heart").exists()).toBe(false);
    expect(wrapper.find(".star-overlay__rule").exists()).toBe(false);
  });

  it("ends the strip with an outline heart that turns red when on", async () => {
    const wrapper = mountStrip({ favouritable: true });
    const heart = wrapper.find(".star-overlay__heart");
    // The MDI outline heart's path; the filled one starts at its bottom tip.
    expect(heart.attributes("icon")).toMatch(/^svg:M12\.1,18\.55L/);
    expect(heart.classes()).not.toContain("star-overlay__heart--on");
    expect(wrapper.classes()).not.toContain("star-overlay--fav-on");

    await wrapper.setProps({ favourite: true });
    expect(heart.attributes("icon")).toMatch(/^svg:M12,21\.35L/);
    expect(
      wrapper.find(".star-overlay__heart-button").attributes("aria-pressed"),
    ).toBe("true");
    expect(heart.classes()).toContain("star-overlay__heart--on");
    // The host collapses a favourite's strip to its heart off this class.
    expect(wrapper.classes()).toContain("star-overlay--fav-on");
  });

  it("toggles the favourite without setting a score", async () => {
    const wrapper = mountStrip({ favouritable: true });
    await wrapper.find(".star-overlay__heart").trigger("click");
    expect(wrapper.emitted("toggle-favourite")).toHaveLength(1);
    expect(wrapper.emitted("set-score")).toBeUndefined();
  });

  // A font glyph's baseline snaps to the device pixel grid and sits off centre
  // in the pill at a fractional scale; a path is placed with its box.
  it("draws every glyph as a path, never from the icon font", () => {
    for (const props of [
      { favouritable: true, shortens: true },
      { numberMode: true },
    ]) {
      const icons = mountStrip(props).findAll("v-icon");
      expect(icons.length).toBeGreaterThan(0);
      for (const icon of icons) {
        expect(icon.attributes("icon")).toMatch(/^svg:M/);
        expect(icon.text()).toBe("");
      }
    }
  });

  // A narrow grid tile says the score as "3★" (the container query that picks
  // it is CSS, out of jsdom's reach); only a host that asks renders it.
  it("renders the short form only when the host asks for it", () => {
    expect(mountStrip({}).find(".star-overlay__short").exists()).toBe(false);
    const short = mountStrip({ shortens: true }).find(".star-overlay__short");
    expect(short.text()).toBe("3");
    expect(short.find("v-icon").attributes("color")).toContain("accent");
  });

  it("shows an unrated short form as the bare uncoloured star", () => {
    const short = mountStrip({ shortens: true, score: 0 }).find(
      ".star-overlay__short",
    );
    expect(short.find(".star-overlay__short-n").exists()).toBe(false);
    expect(short.find("v-icon").attributes("color")).not.toContain("accent");
  });

  it("steps the rating from the short form, wrapping past the top", async () => {
    const wrapper = mountStrip({ shortens: true, score: 4 });
    await wrapper.find(".star-overlay__short").trigger("click");
    await wrapper.setProps({ score: 5 });
    await wrapper.find(".star-overlay__short").trigger("click");
    expect(wrapper.emitted("set-score")).toEqual([[5], [0]]);
  });

  it("keeps the heart when the stars are switched off", () => {
    const wrapper = mountStrip({ favouritable: true, stars: false });
    expect(wrapper.findAll(".star-slot")).toHaveLength(1);
    expect(wrapper.find(".star-overlay__heart").exists()).toBe(true);
  });
});

// Each star is named for what a click does ("Set rating 3"), and set and unset
// stars differ only by colour. The row itself says the current rating, so a
// screen reader can tell which stars are set.
describe("StarRatingOverlay rating state", () => {
  it("names the star row with the current rating", async () => {
    const wrapper = mountStrip({ score: 3 });
    const row = wrapper.find(".star-overlay__full");
    expect(row.attributes("role")).toBe("group");
    expect(row.attributes("aria-label")).toBe("Rating: 3 of 5");

    await wrapper.setProps({ score: 0 });
    expect(row.attributes("aria-label")).toBe("Rating: not rated");

    // A read-only strip is one labelled picture, with no group inside it.
    await wrapper.setProps({ readonly: true });
    expect(wrapper.find("[role='group']").exists()).toBe(false);
  });
});

// Every tab stop activates from the keyboard, or it is not a tab stop. A
// clickable v-icon is a `role="button"` tab stop with no key handler, so each
// star and the heart is a real button: the platform gives Enter and Space.
describe("StarRatingOverlay from the keyboard", () => {
  it("makes the heart and every star a real button", () => {
    for (const props of [
      { favouritable: true, shortens: true },
      { numberMode: true },
    ]) {
      const wrapper = mountStrip(props);
      const buttons = wrapper.findAll("button");
      const slots = wrapper.findAll(".star-slot");
      expect(buttons.length).toBeGreaterThan(0);
      expect(buttons).toHaveLength(slots.length);
      for (const button of buttons) {
        expect(button.attributes("type")).toBe("button");
        expect(button.attributes("aria-label")).toBeTruthy();
      }
      // The glyph inside is decoration: no second tab stop, no click of its own.
      for (const icon of wrapper.findAll("v-icon")) {
        expect(icon.attributes("role")).toBeUndefined();
        expect(icon.attributes("aria-label")).toBeUndefined();
      }
    }
  });

  // The dedup row's hover strip and the person editor's reference pictures
  // show a score and take none. A star there that Tab reached would do
  // nothing.
  it("draws a strip no host rates through as no tab stops", () => {
    for (const props of [{ compact: true }, { numberMode: true }]) {
      const wrapper = mount(StarRatingOverlay, {
        props: { score: 3, ...props },
        global: { stubs: { Tooltip: true } },
      });
      expect(wrapper.findAll(".star-slot").length).toBeGreaterThan(0);
      expect(
        wrapper.findAll("button, [role='button'], [tabindex]"),
      ).toHaveLength(0);
    }
  });

  it("says on the heart button whether the picture is a favourite", async () => {
    const wrapper = mountStrip({ favouritable: true });
    const heart = wrapper.find("button.star-overlay__heart-button");
    expect(heart.attributes("aria-pressed")).toBe("false");
    await wrapper.setProps({ favourite: true });
    expect(heart.attributes("aria-pressed")).toBe("true");
    await heart.trigger("click");
    expect(wrapper.emitted("toggle-favourite")).toHaveLength(1);
  });

  // The grid tile draws the strip on hover only. jsdom computes no style, so
  // what is pinned is the rule that keeps a focused strip drawn, and opens a
  // favourite's collapsed stars, rather than leaving an invisible tab stop.
  it("keeps the grid tile's strip drawn while a star or the heart has focus", async () => {
    const { readFileSync } = await import("node:fs");
    const grid = readFileSync(
      `${process.cwd()}/src/components/views/ImageGrid.css`,
      "utf8",
    ).replace(/\s+/g, " ");
    expect(grid).toContain(
      ".thumbnail-top-right-badges > .star-overlay:has(:focus-visible),",
    );
    expect(grid).toContain(
      ".thumbnail-top-right-badges > .star-overlay--fav-on:has(:focus-visible) :deep(.star-overlay__stars) {",
    );
  });

  // The grid's window key handler opens the lightbox on Enter and selects on
  // Space, and cancels the key: that would also cancel the button's own click.
  it("keeps Enter and Space on a star or the heart from the grid", () => {
    const wrapper = mount(StarRatingOverlay, {
      props: { score: 3, favouritable: true, shortens: true, ...LISTENERS },
      global: { stubs: { Tooltip: true } },
      attachTo: document.body,
    });
    const reachedWindow = [];
    const onWindowKey = (e) => reachedWindow.push(e.key);
    window.addEventListener("keydown", onWindowKey);
    try {
      const controls = wrapper.findAll("button, [role='button']");
      expect(controls.length).toBeGreaterThan(0);
      for (const button of controls) {
        for (const key of ["Enter", " "]) {
          const event = new KeyboardEvent("keydown", {
            key,
            bubbles: true,
            cancelable: true,
          });
          button.element.dispatchEvent(event);
          expect(event.defaultPrevented).toBe(false);
        }
      }
      expect(reachedWindow).toEqual([]);
    } finally {
      window.removeEventListener("keydown", onWindowKey);
      wrapper.unmount();
    }
  });
});

// A deleted (Scrapheap) or locked picture shows its rating, but the server
// takes no new one, so the strip offers none, whoever listens.
describe("StarRatingOverlay readonly", () => {
  it("is one labelled picture with no buttons in it", () => {
    for (const props of [{ shortens: true }, { numberMode: true }]) {
      const wrapper = mountStrip({ readonly: true, ...props });
      expect(
        wrapper.findAll("button, [role='button'], [tabindex]"),
      ).toHaveLength(0);
      const image = wrapper.findAll("[role='img']");
      expect(image).toHaveLength(1);
      expect(image[0].attributes("aria-label")).toBe("Rated 3");
    }
    const unrated = mountStrip({ readonly: true, score: 0 });
    expect(unrated.find("[role='img']").attributes("aria-label")).toBe(
      "Not rated",
    );
  });

  it("offers no 'Set rating' and sets none when pressed", async () => {
    for (const props of [{ shortens: true }, { numberMode: true }]) {
      const wrapper = mountStrip({ readonly: true, ...props });
      for (const el of wrapper.findAll("v-icon, .star-slot, span")) {
        await el.trigger("click");
      }
      expect(wrapper.emitted("set-score")).toBeUndefined();
      expect(wrapper.html()).not.toContain("Set rating");
      expect(wrapper.html()).not.toContain("click to change");
    }
  });

  it("keeps the heart a button, outside the labelled picture", async () => {
    const wrapper = mountStrip({ readonly: true, favouritable: true });
    const buttons = wrapper.findAll("button");
    expect(buttons).toHaveLength(1);
    expect(wrapper.find("[role='img'] button").exists()).toBe(false);
    await buttons[0].trigger("click");
    expect(wrapper.emitted("toggle-favourite")).toHaveLength(1);
  });

  it("still gives a live strip its buttons, and no picture role", async () => {
    const wrapper = mountStrip({});
    const stars = wrapper.findAll("button");
    expect(stars.map((s) => s.attributes("aria-label"))).toEqual(
      [1, 2, 3, 4, 5].map((n) => `Set rating ${n} (${n})`),
    );
    expect(wrapper.find("[role='img']").exists()).toBe(false);
    await stars[4].trigger("click");

    const number = mountStrip({ numberMode: true });
    await number.find("button").trigger("click");
    expect(wrapper.emitted("set-score")).toEqual([[5]]);
    expect(number.emitted("set-score")).toEqual([[4]]);
  });
});
