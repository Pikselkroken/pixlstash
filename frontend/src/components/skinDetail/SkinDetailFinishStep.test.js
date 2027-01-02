import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia } from "pinia";

vi.mock("vuetify/components", () => ({
  VIcon: { name: "v-icon", template: "<i><slot /></i>" },
  VMenu: { name: "v-menu", template: '<div><slot name="activator" :props="{}" /><slot /></div>' },
  VDialog: { name: "v-dialog", template: "<div><slot /></div>" },
  VTooltip: { template: '<slot name="activator" :props="{}" :is-active="false" />' },
}));
vi.mock("../../api/skinDetail.js", () => ({
  getSkinDetail: vi.fn(),
  createSkinSet: vi.fn(),
  patchSkinSet: vi.fn(),
}));
vi.mock("../../api/pictures.js", () => ({ listPictureFaces: vi.fn() }));
vi.mock("../../api/characters.js", () => ({ getCharacterName: vi.fn() }));

import * as skinApi from "../../api/skinDetail.js";
import * as picturesApi from "../../api/pictures.js";
import * as charactersApi from "../../api/characters.js";
import SkinDetailFinishStep from "./SkinDetailFinishStep.vue";
import SkinDetailSetBand from "./SkinDetailSetBand.vue";
import SkinDetailSetDialog from "./SkinDetailSetDialog.vue";

const LIMITS = {
  strength: { freckles: [0, 1, 1], moles: [0.4, 0.65, 0.5], blemishes: [0, 1, 1] },
};
const LAYERS = [{ id: 8, name: "Blemishes · six", kind: "blemishes", set_ids: [1] }];
const SETS = [{ id: 1, name: "Everyday", colour: 0, layers: [{ layer_id: 8, strength: 0.8 }] }];

async function settle() {
  await flushPromises();
  await flushPromises();
}

async function mountWithADraft() {
  const wrapper = mount(SkinDetailFinishStep, {
    props: { pictureIds: [42] },
    global: { plugins: [createPinia()] },
    attachTo: document.body,
  });
  await settle();
  const slider = wrapper.get('[data-testid="skin-finish-strength-8"]');
  slider.element.value = "0.4";
  await slider.trigger("input");
  const saveAsNew = wrapper.findAll("button").find((b) => b.text() === "Save as new set…");
  await saveAsNew.trigger("click");
  await settle();
  return wrapper;
}

beforeEach(() => {
  vi.clearAllMocks();
  picturesApi.listPictureFaces.mockResolvedValue([{ character_id: 3 }]);
  charactersApi.getCharacterName.mockResolvedValue({ name: "The Botanist" });
  skinApi.getSkinDetail.mockResolvedValue({ limits: LIMITS, layers: LAYERS, sets: SETS });
  skinApi.createSkinSet.mockResolvedValue({ id: 5, name: "New", colour: 1, layers: [] });
  skinApi.patchSkinSet.mockResolvedValue({});
});

describe("SkinDetailFinishStep", () => {
  // The write replaces the set's layers, so it is built from the stored ones.
  it("saving a strength keeps a layer another window added to the set", async () => {
    const wrapper = await mountWithADraft();
    skinApi.getSkinDetail.mockResolvedValue({
      limits: LIMITS,
      layers: [...LAYERS, { id: 9, name: "Moles", kind: "moles", set_ids: [1] }],
      sets: [
        {
          ...SETS[0],
          layers: [...SETS[0].layers, { layer_id: 9, strength: 0.5 }],
        },
      ],
    });
    const save = wrapper.findAll("button").find((b) => b.text() === "Save to Everyday");
    await save.trigger("click");
    await settle();
    expect(skinApi.patchSkinSet).toHaveBeenCalledWith(3, 1, {
      layers: [
        { layer_id: 8, strength: 0.4 },
        { layer_id: 9, strength: 0.5 },
      ],
    });
  });

  // The sets and the sliders stay in use while the stored set is read.
  it("a set chosen while another saves gets none of its strengths, and keeps its own", async () => {
    const other = { id: 2, name: "Stage", colour: 1, layers: [{ layer_id: 8, strength: 0.6 }] };
    const detail = {
      limits: LIMITS,
      layers: [{ ...LAYERS[0], set_ids: [1, 2] }],
      sets: [...SETS, other],
    };
    skinApi.getSkinDetail.mockResolvedValue(detail);
    const wrapper = await mountWithADraft();
    let land;
    skinApi.getSkinDetail.mockImplementationOnce(
      () => new Promise((resolve) => (land = () => resolve(detail))),
    );
    const save = wrapper.findAll("button").find((b) => b.text() === "Save to Everyday");
    await save.trigger("click");
    wrapper.findComponent(SkinDetailSetBand).vm.$emit("choose", other);
    await settle();
    const slider = wrapper.get('[data-testid="skin-finish-strength-8"]');
    slider.element.value = "0.9";
    await slider.trigger("input");
    land();
    await settle();
    expect(skinApi.patchSkinSet.mock.calls).toEqual([
      [3, 1, { layers: [{ layer_id: 8, strength: 0.4 }] }],
    ]);
    expect(slider.element.value).toBe("0.9");
  });

  // A new set started empty stays empty: the run's strengths are not copied in.
  it("a new set started empty gets no layers", async () => {
    const wrapper = await mountWithADraft();
    wrapper.findComponent(SkinDetailSetDialog).vm.$emit("save", { name: "New", colour: 1 });
    await settle();
    expect(skinApi.createSkinSet).toHaveBeenCalledWith(3, { name: "New", colour: 1 });
    expect(skinApi.patchSkinSet).not.toHaveBeenCalled();
  });

  // A copy gets the run's strengths; when that fails, the retry finishes the
  // set already made instead of making a second one.
  it("a copy whose strengths failed to save is finished on retry, not made twice", async () => {
    skinApi.patchSkinSet.mockRejectedValueOnce(new Error("offline"));
    const wrapper = await mountWithADraft();
    const body = { name: "New", colour: 1, copy_of: 1 };
    wrapper.findComponent(SkinDetailSetDialog).vm.$emit("save", body);
    await settle();
    wrapper.findComponent(SkinDetailSetDialog).vm.$emit("save", body);
    await settle();
    expect(skinApi.createSkinSet).toHaveBeenCalledTimes(1);
    expect(skinApi.patchSkinSet).toHaveBeenLastCalledWith(3, 5, {
      layers: [{ layer_id: 8, strength: 0.4 }],
    });
  });
});
