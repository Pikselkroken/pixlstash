import { describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";

vi.mock("vuetify/components", () => ({
  VIcon: { name: "v-icon", template: "<i><slot /></i>" },
  VTooltip: { name: "v-tooltip", template: "<span><slot /></span>" },
}));
vi.mock("../../api/skinDetail.js", () => ({ faceMapForPicture: vi.fn() }));

import SkinDetailLayerEditor from "./SkinDetailLayerEditor.vue";
import { faceMapForPicture } from "../../api/skinDetail.js";

const LIMITS = {
  strength: { freckles: [0, 1, 1], moles: [0.4, 0.65, 0.5], blemishes: [0, 1, 1] },
  freckles: {
    amount: [0, 1.1, 0.24],
    nose: [0, 1, 0.3],
    size: [0, 1, 0.5],
    uneven: [0, 1, 0.5],
    colour: [0, 1, 0.6],
  },
  max_moles: 3,
  max_blemishes: 24,
  blemish_count: [0, 24, 3],
};

describe("SkinDetailLayerEditor", () => {
  // An existing blemish layer opens at its own count (here 5, not the default
  // 3), so saving it without touching the count keeps its blemishes.
  it("an existing blemish layer opens and saves at its own count", async () => {
    const layer = {
      id: 8,
      name: "Blemishes · five",
      kind: "blemishes",
      set_ids: [1],
      blemishes: [{ id: "a" }, { id: "b" }, { id: "c" }, { id: "d" }, { id: "e" }],
    };
    const wrapper = mount(SkinDetailLayerEditor, {
      props: { layer, kind: "blemishes", characterId: 3, limits: LIMITS },
    });
    expect(wrapper.get('[data-testid="skin-layer-count"]').element.value).toBe("5");
    // Nothing is saved by the editor itself: it reports what it shows as saved.
    expect(wrapper.emitted("draft")).toBeUndefined();
    expect(wrapper.emitted("baseline").at(-1)[0]).toEqual({ count: 5 });
  });

  it("previews and saves the blemish size with the count", async () => {
    const limits = { ...LIMITS, blemish_count: [0, 40, 3], blemishes: { size_scale: [1, 1.75, 1] } };
    const layer = { id: 8, name: "Blemishes", kind: "blemishes", set_ids: [1], blemishes: [], size_scale: 1.2 };
    const wrapper = mount(SkinDetailLayerEditor, {
      props: { layer, kind: "blemishes", characterId: 3, limits },
    });
    const size = wrapper.get('[data-testid="skin-layer-blemish-size"]');
    expect(size.element.value).toBe("1.2");
    await wrapper.get('[data-testid="skin-layer-count"]').setValue("40");
    await size.setValue("1.75");
    const body = { count: 40, size_scale: 1.75 };
    expect(wrapper.emitted("draft").at(-1)[0]).toEqual(body);
    // A slider let go (its change bubbles up) asks the section to save now.
    await size.trigger("change");
    expect(wrapper.emitted("settle")).toBeTruthy();
  });

  // The Light angle opens at the layer's own value, or at the default for a layer saved before the dial,
  // and goes with the count on every draft and save.
  it("shows the blemish light angle and sends it with the count", async () => {
    const limits = { ...LIMITS, blemishes: { light_angle: [0, 40, 20] } };
    const base = { id: 8, name: "Blemishes", kind: "blemishes", set_ids: [1], blemishes: [{ id: "a" }] };
    const old = mount(SkinDetailLayerEditor, {
      props: { layer: { ...base, light_angle: null }, kind: "blemishes", characterId: 3, limits },
    });
    expect(old.get('[data-testid="skin-layer-light-angle"]').element.value).toBe("20");
    const wrapper = mount(SkinDetailLayerEditor, {
      props: { layer: { ...base, light_angle: 12 }, kind: "blemishes", characterId: 3, limits },
    });
    const slider = wrapper.get('[data-testid="skin-layer-light-angle"]');
    expect(slider.element.value).toBe("12");
    await slider.setValue("30");
    expect(wrapper.emitted("draft").at(-1)[0]).toEqual({ count: 1, light_angle: 30 });
    await slider.trigger("change");
    expect(wrapper.emitted("settle")).toBeTruthy();
  });

  // Each slider move is reported for the preview, with the kind's settings only; the
  // layer's visibility is its row's slider, not the editor's.
  it("reports each freckle slider move as a draft, and has no visibility slider of its own", async () => {
    const layer = {
      id: 9,
      name: "Freckles",
      kind: "freckles",
      set_ids: [1],
      amount: 0.24,
      nose: 0.3,
      size: 0,
      uneven: 0.2,
      colour: 0,
    };
    const wrapper = mount(SkinDetailLayerEditor, {
      props: { layer, kind: "freckles", characterId: 3, limits: LIMITS },
    });
    expect(wrapper.emitted("draft")).toBeUndefined();
    const amount = wrapper.get('[data-testid="skin-layer-amount"]');
    expect(amount.attributes("max")).toBe("1.1");
    await amount.setValue(0.9);
    expect(wrapper.emitted("draft").at(-1)[0]).toEqual({ amount: 0.9, nose: 0.3, size: 0, uneven: 0.2, colour: 0 });
    // The layer's own dials, not the defaults, so an old layer (size and colour 0) opens as it draws.
    expect(wrapper.get('[data-testid="skin-layer-size"]').element.value).toBe("0");
    await wrapper.get('[data-testid="skin-layer-colour"]').setValue(0.7);
    expect(wrapper.emitted("draft").at(-1)[0]).toEqual({ amount: 0.9, nose: 0.3, size: 0, uneven: 0.2, colour: 0.7 });
    expect(wrapper.find('[data-testid="skin-layer-strength"]').exists()).toBe(false);
    // No swatches from the server, no colour mark.
    expect(wrapper.find('[data-testid="skin-layer-colour-mark"]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain("Darkness");
  });

  // The Colour slider shows the freckle colour at its value, picked from the
  // server's swatches (one per 0.01 step), and follows the slider.
  it("marks the Colour slider with the freckle colour at its value", async () => {
    const colour_swatches = Array.from({ length: 101 }, (_, i) => `#0000${i.toString(16).padStart(2, "0")}`);
    const layer = { id: 9, name: "Freckles", kind: "freckles", set_ids: [1], colour: 0.6, colour_swatches };
    const wrapper = mount(SkinDetailLayerEditor, {
      props: { layer, kind: "freckles", characterId: 3, limits: LIMITS },
    });
    const mark = () => wrapper.get('[data-testid="skin-layer-colour-mark"]').attributes("style");
    expect(mark()).toContain("--swatch: #00003c");
    await wrapper.get('[data-testid="skin-layer-colour"]').setValue(1);
    expect(mark()).toContain("--swatch: #000064");
    await wrapper.get('[data-testid="skin-layer-colour"]').setValue(0);
    expect(mark()).toContain("--swatch: #000000");
  });

  // With the server's ranges, Size and Colour become two-ended sliders (and Darkness is added): the single Size and
  // Colour sliders go, each end keeps at or past the other, and the draft carries both ends.
  it("shows two-ended Size, Darkness and Colour sliders when the server gives ranges", async () => {
    const limits = {
      ...LIMITS,
      freckles: {
        ...LIMITS.freckles,
        sizes_mm: [0.2, 5, [0.3, 2.5]],
        darkness: [0, 0.4, [0.03, 0.28]],
        colours: [0, 1, [0.3, 0.9]],
      },
    };
    const layer = { id: 9, kind: "freckles", set_ids: [1], amount: 0.24, nose: 0.3, uneven: 0.5, sizes_mm: [0.5, 2] };
    const wrapper = mount(SkinDetailLayerEditor, { props: { layer, kind: "freckles", characterId: 3, limits } });
    expect(wrapper.find('[data-testid="skin-layer-size"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="skin-layer-colour"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="skin-layer-sizes_mm-low"]').element.value).toBe("0.5");
    await wrapper.get('[data-testid="skin-layer-darkness-high"]').setValue(0.35);
    expect(wrapper.emitted("draft").at(-1)[0]).toEqual({
      amount: 0.24,
      nose: 0.3,
      uneven: 0.5,
      sizes_mm: [0.5, 2],
      darkness: [0.03, 0.35],
      colours: [0.3, 0.9],
    });
    // Dragging the low end past the high end pushes the high end along.
    await wrapper.get('[data-testid="skin-layer-sizes_mm-low"]').setValue(3);
    expect(wrapper.emitted("draft").at(-1)[0].sizes_mm).toEqual([3, 3]);
    // Where the ends meet, the high end's thumb (drawn on top) lets the pointer through to the low end's, so both
    // stay reachable; at the slider's bottom only the high end can move and keeps the pointer.
    const passive = (key) => wrapper.get(`[data-testid="skin-layer-${key}-high"]`).classes("skin-layer__range-end--passive");
    expect(passive("sizes_mm")).toBe(true);
    expect(passive("darkness")).toBe(false);
    await wrapper.get('[data-testid="skin-layer-darkness-high"]').setValue(0);
    expect(wrapper.emitted("draft").at(-1)[0].darkness).toEqual([0, 0]);
    expect(passive("darkness")).toBe(false);
  });

  it("shows the Edges and Large ones paler dials, marks Colour past 1, and opens another layer at the defaults", async () => {
    const limits = {
      ...LIMITS,
      freckles: {
        ...LIMITS.freckles,
        paler: [0, 1, 0],
        edges: [0, 1, 0.5],
        sizes_mm: [0.2, 5, [0.3, 3.5]],
        darkness: [0, 0.4, [0.03, 0.16]],
        colours: [0, 2.5, [0.3, 1.1]],
      },
    };
    // One swatch per 0.01 step from 0 to 2.5, each named by its step.
    const swatches = Array.from({ length: 251 }, (_, i) => `#${i.toString(16).padStart(6, "0")}`);
    const first = { id: 9, kind: "freckles", set_ids: [1], amount: 0.5, paler: 0.4, edges: 0.9, colours: [0.3, 2], colour_swatches: swatches };
    const wrapper = mount(SkinDetailLayerEditor, { props: { layer: first, kind: "freckles", characterId: 3, limits } });
    expect(wrapper.get('[data-testid="skin-layer-paler"]').element.value).toBe("0.4");
    expect(wrapper.get('[data-testid="skin-layer-edges"]').element.value).toBe("0.9");
    // The high end, 2.0, is step 200 of the swatches, not 2.0 x 250.
    const marks = wrapper.findAll(".skin-layer__colour-mark").map((m) => m.attributes("style"));
    expect(marks.at(-1)).toContain(swatches[200]);
    // A layer that carries none of the settings opens at the defaults, not at the last layer's values.
    await wrapper.setProps({ layer: { id: 10, kind: "freckles", set_ids: [1], amount: 0.24 } });
    await wrapper.get('[data-testid="skin-layer-amount"]').setValue(0.3);
    const draft = wrapper.emitted("draft").at(-1)[0];
    expect([draft.paler, draft.edges, draft.colours, draft.sizes_mm]).toEqual([0, 0.5, [0.3, 1.1], [0.3, 3.5]]);
  });

  it("sets every slider from a freckle preset and shows Custom once a slider moves", async () => {
    const presets = {
      subtle: { amount: 2, nose: 0.3, uneven: 0.5, edges: 0.5, paler: 0, sizes_mm: [0.25, 1.5], darkness: [0.008, 0.07], colours: [0.3, 1.1] },
      medium: { amount: 20, nose: 0.3, uneven: 0.5, edges: 0.5, paler: 0, sizes_mm: [0.3, 3.5], darkness: [0.03, 0.12], colours: [0.2, 0.8] },
      full: { amount: 35, nose: 0.3, uneven: 0.5, edges: 0.5, paler: 0, sizes_mm: [0.2, 2], darkness: [0.1, 0.4], colours: [0.8, 2.5] },
    };
    const limits = {
      ...LIMITS,
      freckle_presets: presets,
      freckles: {
        ...LIMITS.freckles,
        amount: [0, 40, 20],
        paler: [0, 1, 0],
        edges: [0, 1, 0.5],
        sizes_mm: [0.2, 5, [0.3, 3.5]],
        darkness: [0, 0.4, [0.03, 0.12]],
        colours: [0, 2.5, [0.2, 0.8]],
      },
    };
    const layer = { id: 9, kind: "freckles", set_ids: [1], ...presets.medium };
    const wrapper = mount(SkinDetailLayerEditor, { props: { layer, kind: "freckles", characterId: 3, limits } });
    const on = () => wrapper.find('[data-testid="skin-layer-presets"] [aria-checked="true"]').attributes("data-testid");
    expect(on()).toBe("skin-layer-preset-medium");
    const labels = wrapper.findAll('[data-testid="skin-layer-presets"] .seg__label').map((b) => b.text());
    expect(labels).toEqual(["Subtle", "Medium", "Full"]);
    // Custom is an icon, so the words fit the side panel; its name is its accessible name.
    const custom = wrapper.get('[data-testid="skin-layer-preset-custom"]');
    expect([custom.attributes("aria-label"), custom.find("i").text()]).toEqual(["Custom", "mdi-tune-variant"]);
    await wrapper.get('[data-testid="skin-layer-preset-full"]').trigger("click");
    expect(on()).toBe("skin-layer-preset-full");
    const draft = wrapper.emitted("draft").at(-1)[0];
    expect([draft.amount, draft.sizes_mm, draft.darkness, draft.colours]).toEqual([35, [0.2, 2], [0.1, 0.4], [0.8, 2.5]]);
    await wrapper.get('[data-testid="skin-layer-amount"]').setValue(30);
    expect(on()).toBe("skin-layer-preset-custom");
  });

  it("links the freckle research PDF as How? in the footer, with no Cancel or Save", async () => {
    const layer = { id: 9, kind: "freckles", set_ids: [1] };
    const wrapper = mount(SkinDetailLayerEditor, { props: { layer, kind: "freckles", characterId: 3, limits: LIMITS } });
    const footer = wrapper.get(".skin-layer__footer");
    // One link, to the PDF on the website, opened outside the app.
    const about = footer.get('[data-testid="skin-layer-about"]');
    expect([about.attributes("href"), about.attributes("target"), about.attributes("rel"), about.text()]).toEqual([
      "https://pixlstash.dev/freckle-distributions.pdf",
      "_blank",
      "noopener noreferrer",
      expect.stringMatching(/^How\?/),
    ]);
    expect(about.attributes("aria-label")).toContain("How we create freckles");
    expect(wrapper.findAll('a[href*="pixlstash.dev"]')).toHaveLength(1);
    expect(footer.findAll("button")).toHaveLength(0);
    expect(footer.text()).not.toContain("Save layer");
    expect(footer.text()).not.toContain("Cancel");
    // Moles and blemishes have no freckle research to link.
    const moles = mount(SkinDetailLayerEditor, {
      props: { layer: { id: 5, kind: "moles", set_ids: [1], moles: [] }, kind: "moles", characterId: 3, limits: LIMITS },
    });
    expect(moles.find('[data-testid="skin-layer-about"]').exists()).toBe(false);
  });

  it("places a mole where the face is clicked without a separate add button", async () => {
    const layer = { id: 5, kind: "moles", set_ids: [1], moles: [] };
    const wrapper = mount(SkinDetailLayerEditor, {
      props: { layer, kind: "moles", characterId: 3, pictureId: 7, pictureSrc: "x.png", limits: LIMITS },
    });
    expect(wrapper.findAll("button").some((button) => /add a mole/i.test(button.text()))).toBe(false);

    const image = wrapper.get("img");
    Object.defineProperty(image.element, "naturalWidth", { value: 1000 });
    Object.defineProperty(image.element, "naturalHeight", { value: 1200 });
    image.element.getBoundingClientRect = () => ({ left: 10, top: 20, width: 500, height: 600 });
    await image.trigger("load");
    const mole = { u: 0.2, v: 0.6, d_mm: 2 };
    faceMapForPicture.mockResolvedValueOnce({ to_map: [mole] }).mockResolvedValueOnce({
      to_picture: [{ x: 200, y: 720, d_px: 4 }],
    });
    await image.trigger("click", { clientX: 110, clientY: 380 });
    await flushPromises();
    expect(faceMapForPicture).toHaveBeenCalledWith(7, {
      character_id: 3,
      to_map: [{ x: 200, y: 720, d_px: 1 }],
    });
    expect(wrapper.emitted("draft").at(-1)[0]).toEqual({ moles: [mole] });
  });

  // The selected mole is obvious in both places: its list row carries the
  // selection mark, and on the picture its mark is the one drawn selected,
  // larger than its tiny ring and larger than the others. Both follow a click.
  it("marks the selected mole in the list and on the picture, and follows a click", async () => {
    faceMapForPicture.mockResolvedValue({
      to_picture: [
        { x: 100, y: 200, d_px: 4 },
        { x: 300, y: 400, d_px: 4 },
      ],
    });
    const layer = {
      id: 5,
      name: "Moles",
      kind: "moles",
      set_ids: [1],
      moles: [
        { u: 0.4, v: 0.4, d_mm: 2.5, part: "cheek" },
        { u: 0.6, v: 0.6, d_mm: 2.5, part: "chin" },
      ],
    };
    const wrapper = mount(SkinDetailLayerEditor, {
      props: { layer, kind: "moles", characterId: 3, pictureId: 7, pictureSrc: "x.png", limits: LIMITS },
    });
    const img = wrapper.get("img").element;
    Object.defineProperty(img, "naturalWidth", { value: 1000 });
    Object.defineProperty(img, "naturalHeight", { value: 1200 });
    await wrapper.get("img").trigger("load");
    await flushPromises();

    const selectedMark = () => wrapper.findAll('[data-testid="skin-layer-mark-selected"]');
    const rows = () => wrapper.findAll(".skin-layer__moles li");
    expect(selectedMark()).toHaveLength(1);
    expect(selectedMark()[0].get("text").text()).toBe("1");
    expect(rows()[0].classes()).toContain("skin-layer__row--selected");
    expect(rows()[1].classes()).not.toContain("skin-layer__row--selected");
    expect(rows()[0].get(".skin-layer__mole").attributes("aria-pressed")).toBe("true");
    expect(selectedMark()[0].get("circle").attributes("cx")).toBe("100");
    // A 4px ring on a 1000px picture gets a mark of 3 % of the width, the others 1.5 %.
    expect(Number(selectedMark()[0].get("circle").attributes("r"))).toBe(30);
    expect(Number(wrapper.get('[data-testid="skin-layer-mark"] circle').attributes("r"))).toBe(15);

    await rows()[1].get(".skin-layer__mole").trigger("click");
    expect(selectedMark()).toHaveLength(1);
    expect(selectedMark()[0].get("text").text()).toBe("2");
    expect(rows()[1].classes()).toContain("skin-layer__row--selected");
    expect(rows()[0].classes()).not.toContain("skin-layer__row--selected");
    expect(rows()[1].get(".skin-layer__mole").attributes("aria-pressed")).toBe("true");
    expect(selectedMark()[0].get("circle").attributes("cy")).toBe("400");
    // The selected mark is drawn last, on top of the others.
    expect(wrapper.findAll(".skin-layer__mark").at(-1).attributes("data-testid")).toBe("skin-layer-mark-selected");
  });

  // A size drag asks where the rings sit at every step; the step before's
  // request is cancelled, not left to run on the server for nothing.
  it("cancels the rings request of a size step the next one replaces", async () => {
    faceMapForPicture.mockImplementation(() => new Promise(() => {}));
    const layer = { id: 7, name: "Moles", kind: "moles", set_ids: [1], moles: [{ u: 0.5, v: 0.4, d_mm: 2, part: "chin" }] };
    const wrapper = mount(SkinDetailLayerEditor, {
      props: {
        layer,
        kind: "moles",
        characterId: 3,
        pictureId: 42,
        pictureSrc: "/api/v1/pictures/42.jpg",
        limits: { ...LIMITS, moles_d_mm: [1, 6, 2] },
      },
    });
    const img = wrapper.get("img");
    Object.defineProperty(img.element, "naturalWidth", { value: 800 });
    Object.defineProperty(img.element, "naturalHeight", { value: 600 });
    await img.trigger("load");
    const size = wrapper.get('[data-testid="skin-layer-mole-size"]');
    await size.setValue(2.1);
    await size.setValue(2.2);
    const aborted = faceMapForPicture.mock.calls.map(([, , options]) => options?.signal?.aborted);
    expect(aborted).toEqual([true, true, false]);
  });

  // A save that failed while the pane is open shows in its error line.
  it("shows a save error in its line", async () => {
    const layer = { id: 9, kind: "freckles", set_ids: [1] };
    const wrapper = mount(SkinDetailLayerEditor, {
      props: { layer, kind: "freckles", characterId: 3, limits: LIMITS, saveError: "Couldn't save that." },
    });
    expect(wrapper.get('[role="alert"]').text()).toBe("Couldn't save that.");
  });
});
