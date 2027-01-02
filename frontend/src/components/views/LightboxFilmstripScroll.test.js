// The lightbox filmstrip scrolls on its own. The lightbox asks the strip to
// keep the picture on screen in view (centred on every open) and draws the
// thumbs around wherever the strip has been scrolled to, never around the
// picture. The pixel rules of `reveal` are LightboxFilmstrip.test.js's.

import { afterEach, describe, it, expect, vi } from "vitest";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

import Lightbox from "./Lightbox.vue";
import { apiClient, isReadOnly } from "../../utils/apiClient";
import { applyStackBadgeTint, getStackColor } from "../../utils/utils.js";

vi.mock("../../utils/apiClient", () => ({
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
    post: vi.fn(),
    delete: vi.fn(),
  },
  appendShareToken: (u) => u,
  isReadOnly: { value: false },
}));

vi.mock("../../api/stacks", () => ({
  listStackPictures: vi.fn(async () => ({ pictures: [] })),
}));

enableAutoUnmount(afterEach);

const reveal = vi.fn();

const STUBS = {
  RailTags: true,
  // Closing the lightbox calls into the description panel.
  LightboxDescriptionPanel: {
    template: "<div></div>",
    methods: { cancelEditDescription() {}, resetCopyState() {} },
  },
  AddToEntityControl: true,
  CharacterEditor: true,
  StarRatingOverlay: true,
  PluginParametersUI: true,
  ProgressOverlay: true,
  LightboxFilmstrip: {
    name: "LightboxFilmstrip",
    props: ["items", "offsets", "widths"],
    emits: ["select", "visible-range"],
    methods: { reveal: (...args) => reveal(...args) },
    template: "<div></div>",
  },
};

const PICTURES = Array.from({ length: 60 }, (_, i) => ({
  id: i + 1,
  tags: [],
}));

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

async function openLightboxOn(id, allImages = PICTURES, extraProps = {}) {
  setActivePinia(createPinia());
  reveal.mockClear();
  const wrapper = mount(Lightbox, {
    props: {
      open: false,
      initialImageId: id,
      allImages,
      backendUrl: "http://test",
      tagUpdate: { key: 0, pictureIds: [] },
      descriptionUpdate: { key: 0, pictureIds: [] },
      smartScoreUpdate: { key: 0, pictureIds: [] },
      ...extraProps,
    },
    global: { stubs: STUBS },
  });
  await wrapper.setProps({ open: true });
  await flush();
  await flush();
  return wrapper;
}

const strip = (wrapper) => wrapper.findComponent({ name: "LightboxFilmstrip" });
const drawn = (wrapper) =>
  strip(wrapper)
    .props("items")
    .map((item) => item.index);
const activeId = (wrapper) =>
  strip(wrapper)
    .props("items")
    .find((item) => item.isActive)?.id;

describe("Lightbox filmstrip scrolls independently", () => {
  it("opens centred on the picture", async () => {
    const wrapper = await openLightboxOn(16);
    expect(strip(wrapper).props("offsets")).toHaveLength(60);
    expect(reveal).toHaveBeenLastCalledWith(15, { centre: true });
  });

  it("says where the picture sits in the view's order", async () => {
    const wrapper = await openLightboxOn(16);
    expect(wrapper.find(".lightbox-position").text()).toBe("16 of 60");
    strip(wrapper).vm.$emit("select", 59);
    await flush();
    expect(wrapper.find(".lightbox-position").text()).toBe("60 of 60");
  });

  it("sizes each thumb to its picture's shape, 2px apart", async () => {
    const wrapper = await openLightboxOn(1, [
      { id: 1, tags: [], width: 1600, height: 900 },
      // Not yet probed: a square.
      { id: 2, tags: [] },
      // Turned a quarter: drawn as it shows, taller than wide.
      { id: 3, tags: [], width: 1600, height: 900, orientation: 6 },
      // A sliver is clamped so it can still be hit, a panorama so it does not
      // take the strip.
      { id: 4, tags: [], width: 100, height: 1000 },
      { id: 5, tags: [], width: 4000, height: 500 },
    ]);
    expect(strip(wrapper).props("widths")).toEqual([171, 96, 54, 40, 240]);
    expect(strip(wrapper).props("offsets")).toEqual([0, 173, 271, 327, 369]);
  });

  it("lays the members of a stack opened here flush, so the run reads as one", async () => {
    setActivePinia(createPinia());
    const stack = [
      { id: 1, tags: [] },
      { id: 2, tags: [], stack_id: 5, stack_position: 0, stack_count: 2 },
      { id: 3, tags: [], stack_id: 5, stack_position: 1, stack_count: 2 },
      { id: 4, tags: [] },
    ];
    const wrapper = mount(Lightbox, {
      props: {
        open: false,
        initialImageId: 2,
        initialExpandedStackIds: [5],
        allImages: stack,
        backendUrl: "http://test",
      },
      global: { stubs: STUBS },
    });
    await wrapper.setProps({ open: true });
    await flush();
    await flush();
    expect(drawn(wrapper)).toEqual([0, 1, 2, 3]);
    // 2px between pictures, none inside the stack.
    expect(strip(wrapper).props("offsets")).toEqual([0, 98, 194, 292]);
  });

  it("only asks the strip to keep a clicked thumb in view", async () => {
    const wrapper = await openLightboxOn(16);
    strip(wrapper).vm.$emit("select", 13);
    await flush();
    expect(activeId(wrapper)).toBe(14);
    expect(reveal).toHaveBeenLastCalledWith(13, { centre: false });
  });

  it("draws the thumbs round where the strip is scrolled, not the picture", async () => {
    const wrapper = await openLightboxOn(16);
    strip(wrapper).vm.$emit("visible-range", { first: 30, last: 36 });
    await flush();
    // 30 to 36 in view, and 20 either side.
    expect(drawn(wrapper)[0]).toBe(10);
    expect(drawn(wrapper).at(-1)).toBe(56);
    expect(reveal).toHaveBeenCalledTimes(1);

    strip(wrapper).vm.$emit("visible-range", { first: 55, last: 59 });
    await flush();
    expect(drawn(wrapper).at(-1)).toBe(59);
    expect(drawn(wrapper)[0]).toBe(35);
  });

  it("starts centred again on the next open", async () => {
    const wrapper = await openLightboxOn(16);
    strip(wrapper).vm.$emit("select", 13);
    await flush();
    await wrapper.setProps({ open: false });
    await flush();
    await wrapper.setProps({ open: true });
    await flush();
    await flush();
    expect(reveal).toHaveBeenLastCalledWith(13, { centre: true });
  });
});

describe("Lightbox stack chip", () => {
  const STACK = [
    { id: 1, tags: [] },
    { id: 2, tags: [], stack_id: 5, stack_position: 0, stack_count: 3 },
    { id: 3, tags: [], stack_id: 5, stack_position: 1, stack_count: 3 },
    { id: 4, tags: [], stack_id: 5, stack_position: 2, stack_count: 3 },
    { id: 9, tags: [] },
  ];
  const chipText = (wrapper) =>
    wrapper.find(".lightbox-stack-chip-text").text().replace(/\s+/g, " ");
  const step = (wrapper, i) =>
    wrapper.findAll(".lightbox-stack-chip-step")[i].trigger("click");

  it("steps through a folded stack, wrapping at either end", async () => {
    const wrapper = await openLightboxOn(2, STACK);
    expect(chipText(wrapper)).toBe("1 of 3 in this stack");
    // Washed with the stack's own hue.
    const chip = wrapper.find(".lightbox-stack-chip");
    expect(chip.classes()).toContain("lightbox-stack-chip--tinted");
    expect(chip.attributes("style")).toContain(
      `--stack-chip-tint: ${getStackColor(5)}`,
    );
    // Folded: the filmstrip shows the cover alone.
    expect(strip(wrapper).props("offsets")).toHaveLength(3);

    await step(wrapper, 1);
    await flush();
    expect(activeId(wrapper)).toBe(3);
    // Unfolded, so the member stepped to is on the strip.
    expect(strip(wrapper).props("offsets")).toHaveLength(5);
    expect(chipText(wrapper)).toBe("2 of 3 in this stack");

    await step(wrapper, 1);
    await step(wrapper, 1);
    await flush();
    expect(activeId(wrapper)).toBe(2);

    await step(wrapper, 0);
    await flush();
    expect(activeId(wrapper)).toBe(4);
    expect(chipText(wrapper)).toBe("3 of 3 in this stack");
  });

  it("wears the grid's colour for the stack, not one of its own", async () => {
    // The grid numbers stacks by where they appear, so stack 5 can be its
    // second colour while the stack id alone would give the sixth.
    const gridColor = getStackColor(1);
    const wrapper = await openLightboxOn(2, STACK, {
      stackColorFor: (item) => (item?.stack_id === 5 ? gridColor : null),
    });
    expect(wrapper.find(".lightbox-stack-chip").attributes("style")).toContain(
      `--stack-chip-tint: ${gridColor}`,
    );
    await step(wrapper, 1);
    await flush();
    const member = strip(wrapper)
      .props("items")
      .find((item) => item.id === 3);
    // The open band in the grid's mat colour, the glyph in its badge tint.
    expect(member.stackTileStyle["--filmstrip-stack-bg"]).toBe(
      "hsl(145 var(--stack-mat-saturation) var(--stack-mat-lightness))",
    );
    expect(member.stackIconStyle.color).toBe(applyStackBadgeTint(gridColor));
  });

  const arrow = async (key) => {
    window.dispatchEvent(new KeyboardEvent("keydown", { key }));
    await flush();
  };

  it("steps over a folded stack at its cover, even after the chip opened it", async () => {
    const wrapper = await openLightboxOn(1, STACK);
    await arrow("ArrowRight");
    expect(activeId(wrapper)).toBe(2);
    // Into the stack with the chip: unfolded to show the member.
    await step(wrapper, 1);
    await flush();
    expect(activeId(wrapper)).toBe(3);
    expect(strip(wrapper).props("offsets")).toHaveLength(5);
    // → leaves the stack rather than walking it, and folds it again.
    await arrow("ArrowRight");
    expect(activeId(wrapper)).toBe(9);
    expect(strip(wrapper).props("offsets")).toHaveLength(3);
    // ← comes back in at the cover.
    await arrow("ArrowLeft");
    expect(activeId(wrapper)).toBe(2);
    // ← from a member reached by the chip goes before the stack.
    await step(wrapper, 0);
    await flush();
    expect(activeId(wrapper)).toBe(4);
    await arrow("ArrowLeft");
    expect(activeId(wrapper)).toBe(1);
    expect(strip(wrapper).props("offsets")).toHaveLength(3);
  });

  it("does not step when a stack opened by the chip is the whole strip", async () => {
    const wrapper = await openLightboxOn(2, STACK.slice(1, 4));
    await step(wrapper, 1);
    await flush();
    expect(activeId(wrapper)).toBe(3);
    await arrow("ArrowLeft");
    expect(activeId(wrapper)).toBe(3);
    await arrow("ArrowRight");
    expect(activeId(wrapper)).toBe(3);
  });

  it("walks a stack the reader opened, member by member", async () => {
    const wrapper = await openLightboxOn(1, STACK);
    await arrow("ArrowRight");
    // Unfolded by the chip, folded and opened again by the reader: theirs now.
    await step(wrapper, 1);
    await flush();
    strip(wrapper).vm.$emit("toggle-expand", STACK[1]);
    await flush();
    expect(activeId(wrapper)).toBe(2);
    strip(wrapper).vm.$emit("toggle-expand", STACK[1]);
    await flush();
    await arrow("ArrowRight");
    expect(activeId(wrapper)).toBe(3);
    await arrow("ArrowRight");
    await arrow("ArrowRight");
    expect(activeId(wrapper)).toBe(9);
    // Still open: ← comes back in at its last member.
    expect(strip(wrapper).props("offsets")).toHaveLength(5);
    await arrow("ArrowLeft");
    expect(activeId(wrapper)).toBe(4);
  });

  // A and D are the arrows under the left hand (#3898): the same three steps.
  const SIDEWAYS = [
    ["ArrowLeft", "ArrowRight"],
    ["a", "d"],
  ];

  it.each(SIDEWAYS)("steps by stack with Ctrl and through the stack with Shift: %s and %s (#3810)", async (back, on) => {
    const key = async (k, mods) => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: k, ...mods }));
      await flush();
    };
    const ctrl = { ctrlKey: true };
    const shift = { shiftKey: true };
    // Opened by the reader, so a plain → would walk its members.
    const wrapper = await openLightboxOn(2, STACK, {
      initialExpandedStackIds: [5],
    });
    // Shift cycles inside the stack, wrapping at the end.
    await key(on, shift);
    expect(activeId(wrapper)).toBe(3);
    await key(on, shift);
    await key(on, shift);
    expect(activeId(wrapper)).toBe(2);
    await key(back, shift);
    expect(activeId(wrapper)).toBe(4);
    await key(back, shift);
    expect(activeId(wrapper)).toBe(3);
    // Ctrl leaves the stack from any member.
    await key(on, ctrl);
    expect(activeId(wrapper)).toBe(9);
    // And comes back in at the cover, not the last member.
    await key(back, ctrl);
    expect(activeId(wrapper)).toBe(2);
    await key(back, ctrl);
    expect(activeId(wrapper)).toBe(1);
    // A picture outside a stack has no members to step through.
    await key(on, shift);
    expect(activeId(wrapper)).toBe(1);
    // ⌘ does the same as Ctrl, as in the grid.
    await key(on, { metaKey: true });
    expect(activeId(wrapper)).toBe(2);
  });

  it.each(SIDEWAYS)("steps by stack with Ctrl in a read-only session too: %s and %s", async (_back, on) => {
    isReadOnly.value = true;
    try {
      const wrapper = await openLightboxOn(1, STACK);
      window.dispatchEvent(
        new KeyboardEvent("keydown", { key: on, ctrlKey: true }),
      );
      await flush();
      expect(activeId(wrapper)).toBe(2);
      window.dispatchEvent(
        new KeyboardEvent("keydown", { key: on, metaKey: true }),
      );
      await flush();
      expect(activeId(wrapper)).toBe(9);
    } finally {
      isReadOnly.value = false;
    }
  });

  const pressed = async (key, init = {}, target = window) => {
    const event = new KeyboardEvent("keydown", {
      key,
      bubbles: true,
      cancelable: true,
      ...init,
    });
    target.dispatchEvent(event);
    await flush();
    return event;
  };

  it("steps one picture with A and D, also for a guest and with Caps Lock", async () => {
    isReadOnly.value = true;
    try {
      const wrapper = await openLightboxOn(16);
      await pressed("d");
      expect(activeId(wrapper)).toBe(17);
      await pressed("A");
      await pressed("a", { repeat: true });
      expect(activeId(wrapper)).toBe(15);
    } finally {
      isReadOnly.value = false;
    }
  });

  it("keeps the controls hidden on A and D, and brings them back for X", async () => {
    const wrapper = await openLightboxOn(16);
    await pressed(" ");
    const hidden = () =>
      wrapper.find(".lightbox-shell").classes("chrome-hidden");
    expect(hidden()).toBe(true);
    await pressed("d");
    await pressed("d", { shiftKey: true });
    expect((await pressed("d", { ctrlKey: true })).defaultPrevented).toBe(true);
    expect(activeId(wrapper)).toBe(18);
    expect(hidden()).toBe(true);
    await pressed("x");
    expect(hidden()).toBe(false);
  });

  it.each(["shown", "hidden"])("leaves A and D to a text field, controls %s", async (chrome) => {
    const wrapper = await openLightboxOn(16);
    if (chrome === "hidden") await pressed(" ");
    const field = document.createElement("input");
    document.body.appendChild(field);
    try {
      for (const mods of [{}, { ctrlKey: true }, { metaKey: true }, { shiftKey: true }]) {
        for (const key of ["a", "d"]) {
          const event = await pressed(key, mods, field);
          expect(event.defaultPrevented).toBe(false);
          // After each press: an A and a D that both stepped end where they began.
          expect(activeId(wrapper)).toBe(16);
        }
      }
    } finally {
      field.remove();
    }
  });

  it("takes Ctrl+A and Ctrl+D from the browser, and no Alt or double chord", async () => {
    const wrapper = await openLightboxOn(16);
    expect((await pressed("d", { ctrlKey: true })).defaultPrevented).toBe(true);
    expect((await pressed("a", { ctrlKey: true })).defaultPrevented).toBe(true);
    for (const mods of [
      { altKey: true },
      { ctrlKey: true, shiftKey: true },
      { metaKey: true, ctrlKey: true },
    ]) {
      expect((await pressed("d", mods)).defaultPrevented).toBe(false);
    }
    expect(activeId(wrapper)).toBe(16);
  });
});

describe("Lightbox filmstrip thumbnails", () => {
  // The server's answer to the batch read, at a version it can move.
  let version;
  const thumbsAnswer = async (url, body) => ({
    data:
      url === "/pictures/thumbnails"
        ? Object.fromEntries(
            body.ids.map((id) => [
              id,
              { thumbnail: `/pictures/thumbnails/${id}.webp?v=${version}` },
            ]),
          )
        : {},
  });
  const thumbSrcs = (wrapper) =>
    strip(wrapper)
      .props("items")
      .map((item) => item.thumbSrc);

  afterEach(() => apiClient.post.mockReset());

  it("takes a thumb the row came without from the batch read, again on each open", async () => {
    version = "r1";
    apiClient.post.mockImplementation(thumbsAnswer);
    const wrapper = await openLightboxOn(1, [
      { id: 1, tags: [], thumbnail: "/pictures/thumbnails/1.webp?v=g1" },
      // Not drawn in the grid yet, so no thumbnail URL of its own.
      { id: 2, tags: [] },
    ]);
    await flush();
    expect(thumbSrcs(wrapper)).toEqual([
      "http://test/pictures/thumbnails/1.webp?v=g1",
      "http://test/pictures/thumbnails/2.webp?v=r1",
    ]);
    expect(apiClient.post).toHaveBeenCalledWith("/pictures/thumbnails", {
      ids: ["2"],
    });

    // Rebuilt while the lightbox was closed: the next open shows the new one.
    version = "r2";
    await wrapper.setProps({ open: false });
    await flush();
    await wrapper.setProps({ open: true });
    await flush();
    await flush();
    expect(thumbSrcs(wrapper)[1]).toBe(
      "http://test/pictures/thumbnails/2.webp?v=r2",
    );
  });

  it("reads a thumb again when the grid says it was rebuilt, without a close", async () => {
    version = "r1";
    apiClient.post.mockImplementation(thumbsAnswer);
    const wrapper = await openLightboxOn(1, [
      { id: 1, tags: [], thumbnail: "/pictures/thumbnails/1.webp?v=g1" },
      { id: 2, tags: [] },
    ]);
    await flush();
    expect(thumbSrcs(wrapper)[1]).toBe(
      "http://test/pictures/thumbnails/2.webp?v=r1",
    );

    version = "r2";
    wrapper.vm.forgetFilmstripThumbs([2]);
    await flush();
    await flush();
    expect(thumbSrcs(wrapper)[1]).toBe(
      "http://test/pictures/thumbnails/2.webp?v=r2",
    );
  });

  it("shows a rotated thumb at once, also one the row brought from the grid", async () => {
    version = "r1";
    apiClient.post.mockImplementation(thumbsAnswer);
    const wrapper = await openLightboxOn(1, [
      // The snapshot taken on open keeps this URL; the grid's new row is not it.
      { id: 1, tags: [], thumbnail: "/pictures/thumbnails/1.webp?v=g1" },
      { id: 2, tags: [] },
    ]);
    await flush();
    apiClient.post.mockClear();

    version = "r2";
    wrapper.vm.forgetFilmstripThumbs([1, 99]);
    await flush();
    await flush();
    expect(thumbSrcs(wrapper)[0]).toBe(
      "http://test/pictures/thumbnails/1.webp?v=r2",
    );
    // Only the id in the strip is read.
    expect(apiClient.post).toHaveBeenCalledWith("/pictures/thumbnails", {
      ids: ["1"],
    });
  });

  it("keeps the newest thumb when an older read lands last", async () => {
    version = "r1";
    apiClient.post.mockImplementation(thumbsAnswer);
    const wrapper = await openLightboxOn(1, [
      { id: 1, tags: [], thumbnail: "/pictures/thumbnails/1.webp?v=g1" },
    ]);
    await flush();

    // Turned twice: the first read is held back until after the second.
    let releaseFirst;
    apiClient.post.mockImplementationOnce(
      (url, body) =>
        new Promise((resolve) => {
          releaseFirst = () => {
            version = "r2";
            resolve(thumbsAnswer(url, body));
          };
        }),
    );
    wrapper.vm.forgetFilmstripThumbs([1]);
    version = "r3";
    wrapper.vm.forgetFilmstripThumbs([1]);
    await flush();
    await flush();
    releaseFirst();
    await flush();
    await flush();
    expect(thumbSrcs(wrapper)[0]).toBe(
      "http://test/pictures/thumbnails/1.webp?v=r3",
    );
  });
});
