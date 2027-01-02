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

  it("a second click on Create set while the first is saving makes one set", async () => {
    let answer;
    skinApi.createSkinSet.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const wrapper = await mountWithADraft();
    const dialog = wrapper.findComponent(SkinDetailSetDialog);
    await dialog.get('[data-testid="skin-set-name"] input').setValue("New");
    const create = dialog.get('[data-testid="skin-set-save"]');
    await create.trigger("click");
    await create.trigger("click");
    answer({ id: 5, name: "New", colour: 1, layers: [] });
    await settle();
    expect(skinApi.createSkinSet).toHaveBeenCalledTimes(1);
    expect(wrapper.findComponent(SkinDetailSetDialog).exists()).toBe(false);
  });
});
