// The stars and hearts under the filmstrip (#3826): what each thumb shows, and
// that rating a neighbour saves, locks and undoes as the open picture does.
// Lightbox harness as in LightboxStackScoreReturn.test.js.

import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { watch } from "vue";

import Lightbox from "./Lightbox.vue";
import LightboxFilmstrip from "./LightboxFilmstrip.vue";
import { useLockedSetsStore } from "../../stores/useLockedSetsStore";
import { useSidebarStore } from "../../stores/useSidebarStore";
import { isReadOnly } from "../../utils/apiClient";
import { COVER, COVER_OUTLINE } from "../../utils/iconPaths";

const listPicturesByIds = vi.hoisted(() => vi.fn(async () => []));
vi.mock("../../api/pictures", async (importOriginal) => ({
  ...(await importOriginal()),
  listPicturesByIds,
}));

vi.mock("../../utils/apiClient", async () => ({
  API_BASE_URL: "/api/v1",
  onSessionReset: () => () => {},
  sessionContext: { value: null },
  apiClient: {
    get: vi.fn(async (url) => {
      if (typeof url === "string" && url.includes("/workflow")) {
        const notFound = new Error("no workflow");
        notFound.response = { status: 404 };
        throw notFound;
      }
      return { data: url.includes("/metadata") ? { tags: [] } : [] };
    }),
    post: vi.fn(async () => ({ data: {} })),
    delete: vi.fn(),
  },
  appendShareToken: (u) => u,
  isReadOnly: (await import("vue")).ref(false),
}));

enableAutoUnmount(afterEach);

beforeEach(() => {
  window.localStorage.clear();
  setActivePinia(createPinia());
  listPicturesByIds.mockReset();
  listPicturesByIds.mockResolvedValue([]);
});
afterEach(() => {
  isReadOnly.value = false;
});

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

describe("the lane under a thumb", () => {
  function mountStrip(items, props = {}, stubs = {}) {
    return mount(LightboxFilmstrip, {
      props: {
        items: items.map((item, index) => ({ index, rating: 0, ...item })),
        offsets: items.map((_, i) => i * 100),
        widths: items.map(() => 98),
        ratings: true,
        favouritable: true,
        ...props,
      },
      global: {
        stubs: {
          "transition-group": false,
          Tooltip: { props: ["text"], template: "<i :data-tip='text'></i>" },
          ...stubs,
        },
      },
      attachTo: document.body,
    });
  }
  const thumb = (strip, at) => strip.findAll(".filmstrip-thumb")[at];
  const row = (strip) => strip.find(".filmstrip-rate-row");

  it("shows a number and one star at every width, dim with no number when unrated", () => {
    const strip = mountStrip(
      [{ id: 7, rating: 4 }, { id: 5, rating: 4 }, { id: 3 }],
      { widths: [40, 240, 240] },
    );
    const shown = [0, 1, 2].map((at) => {
      const rate = thumb(strip, at).find(".filmstrip-rate");
      return [
        rate.text(),
        rate.findAll(".filmstrip-star").length,
        rate.findAll(".filmstrip-star--on").length,
      ];
    });
    expect(shown).toEqual([
      ["4", 1, 1],
      ["4", 1, 1],
      ["", 1, 0],
    ]);
  });

  it("shows a heart where the picture has one", () => {
    const strip = mountStrip([{ id: 7, favourite: true }, { id: 5 }]);
    expect(thumb(strip, 0).find(".filmstrip-fav--on").exists()).toBe(true);
    expect(thumb(strip, 1).find(".filmstrip-fav--on").exists()).toBe(false);
  });

  it("opens a row of stars that rates that picture, not the one on screen", async () => {
    const strip = mountStrip([{ id: 7, isActive: true }, { id: 5 }]);
    expect(row(strip).exists()).toBe(false);
    await thumb(strip, 1).find(".filmstrip-rate").trigger("click");
    const stars = strip.findComponent({ name: "StarRatingOverlay" });
    stars.vm.$emit("set-score", 4);
    await flush();
    const [item, n] = strip.emitted("set-score")[0];
    expect([item.id, n]).toEqual([5, 4]);
    expect(strip.emitted("select")).toBeUndefined();
    expect(row(strip).exists()).toBe(false);
  });

  it("favourites without opening the picture", async () => {
    const strip = mountStrip([{ id: 7 }, { id: 5 }]);
    await thumb(strip, 1).find(".filmstrip-fav").trigger("click");
    expect(strip.emitted("toggle-favourite")[0][0].id).toBe(5);
    expect(strip.emitted("select")).toBeUndefined();
  });

  it("leaves Ctrl- and Shift-click to the thumb's picks", async () => {
    const strip = mountStrip([{ id: 7 }, { id: 5 }]);
    await thumb(strip, 1).find(".filmstrip-rate").trigger("click", { ctrlKey: true });
    await thumb(strip, 0).find(".filmstrip-fav").trigger("click", { shiftKey: true });
    expect(strip.emitted("pick")[0][0].id).toBe(5);
    expect(strip.emitted("pick-range")[0][0].id).toBe(7);
    expect(strip.emitted("toggle-favourite")).toBeUndefined();
    expect(row(strip).exists()).toBe(false);
  });

  it("shuts the row on Escape, which goes no further", async () => {
    const strip = mountStrip([{ id: 7 }]);
    const heard = vi.fn();
    window.addEventListener("keydown", heard);
    const escape = () =>
      thumb(strip, 0).element.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
      );
    try {
      await thumb(strip, 0).find(".filmstrip-rate").trigger("click");
      escape();
      await flush();
      expect(row(strip).exists()).toBe(false);
      expect(heard).not.toHaveBeenCalled();
      // With the row gone, Escape is the lightbox's again.
      escape();
      expect(heard).toHaveBeenCalledTimes(1);
    } finally {
      window.removeEventListener("keydown", heard);
    }
  });

  it("shuts the row on a press elsewhere and when the strip scrolls", async () => {
    const strip = mountStrip([{ id: 7 }]);
    const rate = thumb(strip, 0).find(".filmstrip-rate");
    await rate.trigger("click");
    await row(strip).trigger("pointerdown");
    expect(row(strip).exists()).toBe(true);
    document.body.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    await flush();
    expect(row(strip).exists()).toBe(false);

    await rate.trigger("click");
    expect(row(strip).exists()).toBe(true);
    await strip.find(".filmstrip-viewport").trigger("scroll");
    expect(row(strip).exists()).toBe(false);
  });

  it("keeps the row in view for a narrow thumb at the strip's right edge", async () => {
    const strip = mountStrip([{ id: 7 }, { id: 5 }], {
      offsets: [0, 560],
      widths: [558, 40],
    });
    const view = strip.find(".filmstrip-viewport").element;
    Object.defineProperty(view, "clientWidth", { value: 600 });
    const width = vi
      .spyOn(HTMLElement.prototype, "offsetWidth", "get")
      .mockReturnValue(130);
    try {
      await thumb(strip, 1).find(".filmstrip-rate").trigger("click");
      await flush();
      expect(row(strip).attributes("style")).toContain("left: 470px");
    } finally {
      width.mockRestore();
    }
  });

  it("moves the row into view before the keyboard's focus goes into it", async () => {
    // A scroll shuts the row, so the focus must not scroll the strip to it.
    const strip = mountStrip(
      [{ id: 7 }, { id: 5, rating: 5 }],
      { offsets: [0, 560], widths: [558, 40] },
      {
        StarRatingOverlay: {
          name: "StarRatingOverlay",
          template: `<span><button v-for="n in 5" :key="n" type="button"
            :data-n="n">{{ n }}</button></span>`,
        },
      },
    );
    const view = strip.find(".filmstrip-viewport").element;
    Object.defineProperty(view, "clientWidth", { value: 600 });
    const width = vi
      .spyOn(HTMLElement.prototype, "offsetWidth", "get")
      .mockReturnValue(130);
    const realFocus = HTMLElement.prototype.focus;
    const seen = [];
    const focus = vi
      .spyOn(HTMLElement.prototype, "focus")
      .mockImplementation(function (options) {
        if (this.dataset.n) {
          seen.push([this.dataset.n, options, this.closest("[style]").style.left]);
        }
        return realFocus.call(this, options);
      });
    try {
      const rate = thumb(strip, 1).find(".filmstrip-rate").element;
      rate.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 0 }));
      await flush();
      expect(seen).toEqual([["5", { preventScroll: true }, "470px"]]);
      expect(row(strip).exists()).toBe(true);
    } finally {
      focus.mockRestore();
      width.mockRestore();
    }
  });

  it("says why a locked picture cannot be rated, and opens nothing", async () => {
    const strip = mountStrip([{ id: 7, ratingLock: "Locked by the set Final" }]);
    const rate = thumb(strip, 0).find(".filmstrip-rate");
    expect(rate.attributes("aria-disabled")).toBe("true");
    expect(rate.find("[data-tip]").attributes("data-tip")).toBe(
      "Locked by the set Final",
    );
    await rate.trigger("click");
    expect(row(strip).exists()).toBe(false);
    expect(strip.emitted("select")).toBeUndefined();
  });

  it("draws nothing when it is off, and no hearts where there are none", () => {
    const off = mountStrip([{ id: 7, rating: 3 }], { ratings: false });
    expect(off.find(".filmstrip-lane").exists()).toBe(false);
    expect(off.find(".lightbox-rail--ratings").exists()).toBe(false);
    const guest = mountStrip([{ id: 7, rating: 3 }], { favouritable: false });
    expect(guest.find(".filmstrip-rate").exists()).toBe(true);
    expect(guest.find(".filmstrip-fav").exists()).toBe(false);
  });

  it("puts no control inside another, so the keyboard reaches each one", () => {
    const strip = mountStrip([
      { id: 7, stackPlace: { position: 0, count: 2 } },
      { id: 5, stackPlace: { position: 1, count: 2 } },
    ]);
    const CONTROL = "button, [role='button'], [tabindex]";
    const controls = [
      ...strip.find(".filmstrip-list").element.querySelectorAll(CONTROL),
    ];
    const nested = controls.filter((el) =>
      el.parentElement.closest(CONTROL),
    );
    expect(nested.map((el) => el.className)).toEqual([]);
    const lane = [".filmstrip-rate", ".filmstrip-fav", ".filmstrip-stack-btn"];
    for (const at of [0, 1]) {
      for (const control of lane) {
        expect(thumb(strip, at).find(control).element.tagName).toBe("BUTTON");
      }
    }
  });

  it("rates and hearts from the keyboard, and gives the focus back", async () => {
    // The row's own stars as real buttons, as the Enter key needs them.
    const strip = mountStrip([{ id: 7 }, { id: 5, rating: 3 }], {}, {
      StarRatingOverlay: {
        name: "StarRatingOverlay",
        emits: ["set-score"],
        template: `<span><button v-for="n in 5" :key="n" type="button"
          :data-n="n" @click="$emit('set-score', n)">{{ n }}</button></span>`,
      },
    });
    // Enter on a focused button is a click with no press count.
    const press = (el) =>
      el.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 0 }));
    const rate = thumb(strip, 1).find(".filmstrip-rate").element;
    rate.focus();
    press(rate);
    await flush();
    expect(row(strip).exists()).toBe(true);
    // On the star the picture has now.
    expect(document.activeElement.dataset.n).toBe("3");
    press(row(strip).find("[data-n='5']").element);
    await flush();
    const [item, n] = strip.emitted("set-score")[0];
    expect([item.id, n]).toEqual([5, 5]);
    expect(row(strip).exists()).toBe(false);
    expect(document.activeElement).toBe(rate);

    const fav = thumb(strip, 1).find(".filmstrip-fav").element;
    press(fav);
    expect(strip.emitted("toggle-favourite")[0][0].id).toBe(5);
    expect(strip.emitted("select")).toBeUndefined();
  });

  it("gives the focus back to the star when Escape shuts the row", async () => {
    const strip = mountStrip([{ id: 7 }], {}, {
      StarRatingOverlay: {
        name: "StarRatingOverlay",
        template: `<span><button type="button" data-n="1">1</button></span>`,
      },
    });
    const rate = thumb(strip, 0).find(".filmstrip-rate").element;
    rate.focus();
    rate.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 0 }));
    await flush();
    expect(document.activeElement.dataset.n).toBe("1");
    document.activeElement.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
    );
    await flush();
    expect(row(strip).exists()).toBe(false);
    expect(document.activeElement).toBe(rate);
  });

  it("presses the row's own stars with Enter and Space", async () => {
    // The real stars: icons Vuetify makes focusable (role "button") but gives
    // no key of their own.
    const { VIcon } = await vi.importActual("vuetify/components");
    const { createVuetify } = await import("vuetify");
    const strip = mount(LightboxFilmstrip, {
      props: {
        items: [{ id: 5, index: 0, rating: 2 }],
        offsets: [0],
        widths: [98],
        ratings: true,
      },
      global: {
        plugins: [createVuetify({ components: { VIcon } })],
        stubs: {
          "transition-group": false,
          Tooltip: true,
          "v-icon": VIcon,
        },
      },
      attachTo: document.body,
    });
    const rate = strip.find(".filmstrip-rate").element;
    const openFromKeyboard = async () => {
      rate.focus();
      rate.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 0 }));
      await flush();
    };
    const key = (k) => {
      const event = new KeyboardEvent("keydown", {
        key: k,
        bubbles: true,
        cancelable: true,
      });
      document.activeElement.dispatchEvent(event);
      return event;
    };

    await openFromKeyboard();
    expect(document.activeElement.getAttribute("aria-label")).toBe(
      "Set rating 2 (2)",
    );
    expect(key("Enter").defaultPrevented).toBe(true);
    await flush();
    expect(strip.emitted("set-score")[0][1]).toBe(2);
    expect(row(strip).exists()).toBe(false);
    expect(document.activeElement).toBe(rate);

    await openFromKeyboard();
    expect(key(" ").defaultPrevented).toBe(true);
    await flush();
    expect(strip.emitted("set-score")[1][1]).toBe(2);
    expect(document.activeElement).toBe(rate);
  });

  it("names the cover in the stack bar, where pressing it does nothing", async () => {
    const strip = mountStrip([
      { id: 7, stackPlace: { position: 0, count: 2 } },
      { id: 5, stackPlace: { position: 1, count: 2 } },
    ]);
    const cover = (at) => thumb(strip, at).findAll(".filmstrip-stack-btn")[1];
    expect(cover(0).attributes("aria-label")).toBe("This is the cover");
    expect(cover(0).html()).toContain(COVER);
    expect(cover(0).html()).not.toContain(COVER_OUTLINE);
    expect(cover(1).html()).toContain(COVER_OUTLINE);
    await cover(0).trigger("click");
    expect(strip.emitted("stack-move")).toBeUndefined();
    await cover(1).trigger("click");
    expect(strip.emitted("stack-move")[0][1]).toBe("cover");
  });
});

describe("rating a neighbour from the lightbox's filmstrip", () => {
  async function openOn(id, allImages, props = {}, stubs = {}) {
    const wrapper = mount(Lightbox, {
      props: {
        open: false,
        initialImageId: id,
        allImages,
        backendUrl: "http://test",
        ...props,
      },
      global: {
        stubs: {
          RailTags: true,
          LightboxDescriptionPanel: {
            template: "<div></div>",
            methods: { cancelEditDescription() {}, resetCopyState() {} },
          },
          AddToEntityControl: true,
          CharacterEditor: true,
          PluginParametersUI: true,
          ProgressOverlay: true,
          RailPicture: {
            name: "RailPicture",
            props: ["score", "card"],
            template: "<div></div>",
          },
          LightboxFilmstrip: {
            name: "LightboxFilmstrip",
            props: ["items", "ratings", "favouritable"],
            emits: ["select", "set-score", "toggle-favourite", "toggle-ratings"],
            methods: { reveal() {} },
            template: "<div></div>",
          },
          ...stubs,
        },
      },
      attachTo: document.body,
    });
    await wrapper.setProps({ open: true });
    await flush();
    await flush();
    return wrapper;
  }
  const strip = (wrapper) =>
    wrapper.findComponent({ name: "LightboxFilmstrip" });
  const rail = (wrapper) => wrapper.findComponent({ name: "RailPicture" });
  const item = (wrapper, id) =>
    strip(wrapper)
      .props("items")
      .find((one) => one.id === id);
  async function rate(wrapper, id, n) {
    strip(wrapper).vm.$emit("set-score", item(wrapper, id), n);
    await flush();
  }
  const PAIR = () => [
    { id: 1, tags: [], score: 2 },
    { id: 2, tags: [], score: 4 },
  ];

  it("saves that picture's score and leaves the open one alone", async () => {
    const wrapper = await openOn(1, PAIR());
    await rate(wrapper, 2, 5);
    const [saved, score, previous] = wrapper.emitted("apply-score")[0];
    expect([saved.id, score, previous]).toEqual([2, 5, 4]);
    expect(item(wrapper, 2).rating).toBe(5);
    expect(item(wrapper, 1).rating).toBe(2);
    expect(rail(wrapper).props("card").id).toBe(1);
    expect(rail(wrapper).props("score")).toBe(2);
    // The same star again clears it.
    await rate(wrapper, 2, 5);
    expect(item(wrapper, 2).rating).toBe(0);
  });

  it("leaves Space to a filmstrip button the keyboard is on", async () => {
    // The real strip: Space on its focused heart must press the heart, not
    // hide the lightbox's controls.
    const wrapper = await openOn(1, PAIR(), {}, {
      LightboxFilmstrip: false,
      Tooltip: true,
    });
    const hidden = () =>
      wrapper.find(".lightbox-shell").classes().includes("chrome-hidden");
    const space = (target) => {
      const event = new KeyboardEvent("keydown", {
        key: " ",
        bubbles: true,
        cancelable: true,
      });
      target.dispatchEvent(event);
      return event;
    };
    const fav = wrapper.findAll(".lightbox-rail .filmstrip-fav")[1].element;
    fav.focus();
    expect(space(fav).defaultPrevented).toBe(false);
    await flush();
    expect(hidden()).toBe(false);
    // Anywhere else it still hides them.
    fav.blur();
    expect(space(window).defaultPrevented).toBe(true);
    await flush();
    expect(hidden()).toBe(true);
  });

  it("hearts it, and puts back what the server refused", async () => {
    const wrapper = await openOn(1, PAIR());
    strip(wrapper).vm.$emit("toggle-favourite", item(wrapper, 2));
    await flush();
    const [saved, on] = wrapper.emitted("apply-favourite")[0];
    expect([saved.id, on]).toEqual([2, true]);
    expect(item(wrapper, 2).favourite).toBe(true);
    wrapper.vm.restoreRating(2, "favourite", true, false);
    await flush();
    expect(item(wrapper, 2).favourite).toBe(false);
  });

  it("shows the open picture's new rating in the strip and the Info tab", async () => {
    const wrapper = await openOn(1, PAIR());
    await rate(wrapper, 1, 5);
    expect(item(wrapper, 1).rating).toBe(5);
    expect(rail(wrapper).props("score")).toBe(5);
  });

  it("refuses a locked picture, but not its heart", async () => {
    const locks = useLockedSetsStore();
    vi.spyOn(locks, "isLocked").mockImplementation((id) => id === 2);
    vi.spyOn(locks, "lockReason").mockReturnValue("Locked by the set Final");
    const wrapper = await openOn(1, PAIR());
    expect(item(wrapper, 2).ratingLock).toBe("Locked by the set Final");
    expect(item(wrapper, 1).ratingLock).toBe("");
    await rate(wrapper, 2, 5);
    expect(wrapper.emitted("apply-score")).toBeUndefined();
    expect(item(wrapper, 2).rating).toBe(4);
    strip(wrapper).vm.$emit("toggle-favourite", item(wrapper, 2));
    expect(wrapper.emitted("apply-favourite")).toHaveLength(1);
  });

  it("rates nothing in the Scrapheap, where the server would not save it", async () => {
    const wrapper = await openOn(1, PAIR(), { inScrapheap: true });
    expect(item(wrapper, 2).ratingLock).toBe("Restore this picture to rate it");
    await rate(wrapper, 2, 5);
    await rate(wrapper, 1, 5);
    expect(wrapper.emitted("apply-score")).toBeUndefined();
    expect(item(wrapper, 2).rating).toBe(4);
  });

  it("rewrites the strip once for an undo of many ratings", async () => {
    const many = Array.from({ length: 30 }, (_, i) => ({ id: i + 1, tags: [], score: 5 }));
    const wrapper = await openOn(1, many);
    listPicturesByIds.mockResolvedValue(many.map(({ id }) => ({ id, score: 2 })));
    let rewrites = 0;
    const stop = watch(
      () => wrapper.vm.$.setupState.lightboxImages,
      () => (rewrites += 1),
      { flush: "sync" },
    );
    await wrapper.setProps({
      ratingUpdate: { key: 1, pictureIds: many.map(({ id }) => id) },
    });
    await flush();
    stop();
    expect(item(wrapper, 1).rating).toBe(2);
    expect(item(wrapper, 20).rating).toBe(2);
    expect(rewrites).toBe(1);
  });

  it("follows an undo, for a neighbour and for the open picture", async () => {
    const wrapper = await openOn(1, PAIR());
    await rate(wrapper, 1, 5);
    await rate(wrapper, 2, 5);
    listPicturesByIds.mockResolvedValue([
      { id: 1, score: 2, favourite: false },
      { id: 2, score: 4, favourite: true },
    ]);
    await wrapper.setProps({ ratingUpdate: { key: 1, pictureIds: [1, 2, 99] } });
    await flush();
    // Only the pictures held here are read.
    expect(listPicturesByIds.mock.calls[0][0]).toEqual(["1", "2"]);
    expect(rail(wrapper).props("score")).toBe(2);
    expect(item(wrapper, 2).rating).toBe(4);
    expect(item(wrapper, 2).favourite).toBe(true);
  });

  it("does the same when it opened before the grid had any rows", async () => {
    // A reload on an open picture, and always the detached Lightbox window:
    // the list arrives after the open, so no snapshot of it is ever frozen.
    const wrapper = await openOn(1, []);
    await wrapper.setProps({ allImages: PAIR() });
    await flush();
    await rate(wrapper, 2, 5);
    expect(item(wrapper, 2).rating).toBe(5);
    // The grid's own rows are the grid's to write.
    expect(wrapper.props("allImages")[1].score).toBe(4);

    listPicturesByIds.mockResolvedValue([{ id: 2, score: 4, favourite: true }]);
    await wrapper.setProps({ ratingUpdate: { key: 1, pictureIds: [2] } });
    await flush();
    expect(item(wrapper, 2).rating).toBe(4);
    expect(item(wrapper, 2).favourite).toBe(true);

    await rate(wrapper, 2, 1);
    wrapper.vm.restoreRating(2, "score", 1, 4);
    await flush();
    expect(item(wrapper, 2).rating).toBe(4);
    // Nor does the refused rating come back when the grid hands over new rows.
    await wrapper.setProps({ allImages: PAIR() });
    await flush();
    expect(item(wrapper, 2).rating).toBe(4);
  });

  it("keeps a rating made while an older read was still out", async () => {
    const wrapper = await openOn(1, PAIR());
    let answer;
    listPicturesByIds.mockReturnValue(new Promise((r) => (answer = r)));
    await wrapper.setProps({ ratingUpdate: { key: 1, pictureIds: [2] } });
    await rate(wrapper, 2, 1);
    answer([{ id: 2, score: 4, favourite: false }]);
    await flush();
    expect(item(wrapper, 2).rating).toBe(1);
  });

  it("shows a guest their own ratings, rates as the guest, and has no heart", async () => {
    isReadOnly.value = true;
    const wrapper = await openOn(1, PAIR(), { guestScores: new Map([[2, 1]]) });
    expect(item(wrapper, 2).rating).toBe(1);
    expect(item(wrapper, 1).rating).toBe(2);
    expect(strip(wrapper).props("favouritable")).toBe(false);
    await rate(wrapper, 2, 3);
    const [saved, n] = wrapper.emitted("set-guest-score")[0];
    expect([saved.id, n]).toEqual([2, 3]);
    expect(wrapper.emitted("apply-score")).toBeUndefined();
    // Stepping to it, the Info tab agrees with the strip.
    strip(wrapper).vm.$emit("select", 1);
    await flush();
    expect(rail(wrapper).props("score")).toBe(1);
  });

  it("is on at first, and remembers being switched off", async () => {
    const wrapper = await openOn(1, PAIR());
    expect(strip(wrapper).props("ratings")).toBe(true);
    strip(wrapper).vm.$emit("toggle-ratings");
    await flush();
    expect(strip(wrapper).props("ratings")).toBe(false);
    setActivePinia(createPinia());
    expect(useSidebarStore().filmstripRatings).toBe(false);
  });
});
