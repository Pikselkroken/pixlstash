import { describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";

vi.mock("vuetify/components", () => ({
  VIcon: { name: "v-icon", template: "<i><slot /></i>" },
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
    await wrapper.get('[data-testid="skin-layer-save"]').trigger("click");
    expect(wrapper.emitted("save").at(-1)[0].body).toEqual({ count: 5 });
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
});
