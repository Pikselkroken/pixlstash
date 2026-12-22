// The score strip's favourite heart: drawn only where the host asks for it,
// red (the `--on` class) only while the picture is a favourite, and a click
// on it toggles without setting a score.

import { describe, it, expect } from "vitest";
import { mount } from "@vue/test-utils";
import { h } from "vue";

import StarRatingOverlay from "./StarRatingOverlay.vue";

const mountStrip = (props) =>
  mount(StarRatingOverlay, {
    props: { score: 3, ...props },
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
    expect(heart.attributes("aria-pressed")).toBe("true");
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

// A deleted (Scrapheap) or locked picture shows its rating, but the server
// takes no new one, so the strip offers none. The icon stand-in follows
// Vuetify's rule: any click listener makes the icon a focusable button, and an
// icon without one is hidden from a screen reader.
const VIconStub = {
  inheritAttrs: false,
  setup: (_, { attrs }) => () =>
    h("i", {
      ...attrs,
      role: attrs.onClick ? "button" : undefined,
      "aria-hidden": String(!attrs.onClick),
      tabindex: attrs.onClick ? 0 : undefined,
    }),
};

const mountReadable = (props) =>
  mount(StarRatingOverlay, {
    props: { score: 3, ...props },
    global: { components: { "v-icon": VIconStub }, stubs: { Tooltip: true } },
  });

describe("StarRatingOverlay readonly", () => {
  it("is one labelled picture with no buttons in it", () => {
    for (const props of [{ shortens: true }, { numberMode: true }]) {
      const wrapper = mountReadable({ readonly: true, ...props });
      expect(wrapper.findAll("[role='button']")).toHaveLength(0);
      expect(wrapper.findAll("[tabindex]")).toHaveLength(0);
      const image = wrapper.findAll("[role='img']");
      expect(image).toHaveLength(1);
      expect(image[0].attributes("aria-label")).toBe("Rated 3");
    }
    const unrated = mountReadable({ readonly: true, score: 0 });
    expect(unrated.find("[role='img']").attributes("aria-label")).toBe(
      "Not rated",
    );
  });

  it("offers no 'Set rating' and sets none when pressed", async () => {
    for (const props of [{ shortens: true }, { numberMode: true }]) {
      const wrapper = mountReadable({ readonly: true, ...props });
      for (const el of wrapper.findAll("i, .star-overlay__short")) {
        await el.trigger("click");
      }
      expect(wrapper.emitted("set-score")).toBeUndefined();
      expect(wrapper.html()).not.toContain("Set rating");
    }
  });

  it("keeps the heart a button, outside the labelled picture", async () => {
    const wrapper = mountReadable({ readonly: true, favouritable: true });
    const buttons = wrapper.findAll("[role='button']");
    expect(buttons).toHaveLength(1);
    expect(wrapper.find("[role='img'] [role='button']").exists()).toBe(false);
    await buttons[0].trigger("click");
    expect(wrapper.emitted("toggle-favourite")).toHaveLength(1);
  });

  it("still gives a live strip its buttons, and no picture role", async () => {
    const wrapper = mountReadable({});
    const stars = wrapper.findAll("[role='button']");
    expect(stars.map((s) => s.attributes("aria-label"))).toEqual(
      [1, 2, 3, 4, 5].map((n) => `Set rating ${n} (${n})`),
    );
    expect(wrapper.find("[role='img']").exists()).toBe(false);
    await stars[4].trigger("click");

    const number = mountReadable({ numberMode: true });
    await number.find("[role='button']").trigger("click");
    expect(wrapper.emitted("set-score")).toEqual([[5]]);
    expect(number.emitted("set-score")).toEqual([[4]]);
  });
});
