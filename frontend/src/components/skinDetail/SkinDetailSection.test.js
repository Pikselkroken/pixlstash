import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia } from "pinia";

vi.mock("vuetify/components", () => ({
  VIcon: { name: "v-icon", template: "<i><slot /></i>" },
  // Menus render their content inline, so each menu item is in the DOM.
  VMenu: { name: "v-menu", template: '<div><slot name="activator" :props="{}" /><slot /></div>' },
  VDialog: { name: "v-dialog", template: "<div><slot /></div>" },
  VCheckbox: { name: "v-checkbox", template: "<input type='checkbox' />" },
  VTooltip: { template: '<slot name="activator" :props="{}" :is-active="false" />' },
}));

vi.mock("../../api/skinDetail.js", () => ({
  getSkinDetail: vi.fn(),
  createSkinSet: vi.fn(),
  patchSkinSet: vi.fn(),
  deleteSkinSet: vi.fn(),
  createSkinLayer: vi.fn(),
  copySkinLayer: vi.fn(),
  deleteSkinLayer: vi.fn(),
  patchSkinLayer: vi.fn(),
  getSkinBuild: vi.fn(),
  previewSkinDetail: vi.fn(),
  faceMapForPicture: vi.fn(),
}));
vi.mock("../../api/pictures.js", () => ({
  listPictureFaces: vi.fn(),
  pictureMediaUrl: vi.fn(() => "/api/v1/pictures/42.jpg"),
}));
vi.mock("../../api/characters.js", () => ({
  getCharacterName: vi.fn(),
}));

import * as skinApi from "../../api/skinDetail.js";
import * as picturesApi from "../../api/pictures.js";
import * as charactersApi from "../../api/characters.js";
import SkinDetailSection from "./SkinDetailSection.vue";
import SkinDetailSetBand from "./SkinDetailSetBand.vue";
import SkinDetailDeleteSetDialog from "./SkinDetailDeleteSetDialog.vue";
import SkinDetailLayerEditor from "./SkinDetailLayerEditor.vue";

// Limits chosen so that no value in the component could be a coincidence:
// the mole range here is 0.3 to 0.7, not the 0.4 to 0.65 default.
const LIMITS = {
  strength: { freckles: [0, 1, 1], moles: [0.3, 0.7, 0.45], blemishes: [0, 1, 1] },
  freckles: { amount: [0, 0.67, 0.24], nose: [0, 1, 0.3] },
  max_moles: 3,
  max_blemishes: 8,
  blemish_count: [0, 8, 6],
};
const LAYERS = [
  { id: 7, character_id: 3, name: "Moles · face", kind: "moles", set_ids: [1, 4], moles: [{ u: 1, v: 2, d_mm: 2, part: "chin" }] },
  { id: 8, character_id: 3, name: "Blemishes · six", kind: "blemishes", set_ids: [1], blemishes: [] },
  { id: 9, character_id: 3, name: "Freckles · light", kind: "freckles", set_ids: [4], amount: 0.24, nose: 0.3 },
];
const SETS = [
  { id: 1, character_id: 3, name: "Everyday", colour: 0, layers: [{ layer_id: 7, strength: 0.5 }, { layer_id: 8, strength: 0.8 }] },
  { id: 4, character_id: 3, name: "Close-up", colour: 1, layers: [{ layer_id: 7, strength: 0.6 }, { layer_id: 9, strength: 1 }] },
];
const PICTURE = { id: 42, format: "jpg" };

function mountSection() {
  return mount(SkinDetailSection, {
    props: { picture: PICTURE },
    global: { plugins: [createPinia()] },
    attachTo: document.body,
  });
}

async function settle() {
  await flushPromises();
  await flushPromises();
}

function rowNames(wrapper) {
  return wrapper.findAll('[data-testid="skin-detail-layer"] .skin-detail__name').map((n) => n.text());
}

beforeEach(() => {
  vi.clearAllMocks();
  picturesApi.listPictureFaces.mockResolvedValue([{ character_id: 3 }]);
  charactersApi.getCharacterName.mockResolvedValue({ name: "The Botanist" });
  skinApi.getSkinDetail.mockResolvedValue({ limits: LIMITS, layers: LAYERS, sets: SETS });
  skinApi.previewSkinDetail.mockResolvedValue({ blob: new Blob(["x"]), drawn: 1, skipped: 0 });
  skinApi.copySkinLayer.mockResolvedValue(undefined);
  skinApi.deleteSkinSet.mockResolvedValue({ deleted_set: 1, deleted_layers: [] });
  globalThis.URL.createObjectURL = vi.fn(() => "blob:preview");
  globalThis.URL.revokeObjectURL = vi.fn();
});

afterEach(() => {
  document.body.innerHTML = "";
});

describe("SkinDetailSection", () => {
  // The band shows the chosen set; picking another set swaps the layer list.
  it("the band lists the person's sets and switching changes the layer list", async () => {
    const wrapper = mountSection();
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-band"]').text()).toContain("Everyday");
    expect(rowNames(wrapper)).toEqual(["Moles · face", "Blemishes · six"]);

    const closeUp = wrapper
      .findAll('[role="menuitemradio"]')
      .find((b) => b.text().includes("Close-up"));
    expect(closeUp).toBeTruthy();
    await closeUp.trigger("click");
    await settle();

    expect(wrapper.get('[data-testid="skin-detail-band"]').text()).toContain("Close-up");
    expect(rowNames(wrapper)).toEqual(["Moles · face", "Freckles · light"]);
  });

  // A slider takes the kind's range from the server's limits.
  it("a strength slider uses the kind's range from limits", async () => {
    const wrapper = mountSection();
    await settle();
    const slider = wrapper.get('[data-testid="skin-detail-strength-7"]');
    expect(slider.attributes("min")).toBe("0.3");
    expect(slider.attributes("max")).toBe("0.7");
    const blemish = wrapper.get('[data-testid="skin-detail-strength-8"]');
    expect(blemish.attributes("min")).toBe("0");
    expect(blemish.attributes("max")).toBe("1");
  });

  // Make a copy for this set only: route 8 with replace_in_set = the set.
  it("Make a copy for the set calls the copy route with replace_in_set", async () => {
    const wrapper = mountSection();
    await settle();
    const copy = wrapper
      .findAll("button")
      .find((b) => b.text() === "Make a copy for Everyday only");
    expect(copy).toBeTruthy();
    await copy.trigger("click");
    await settle();
    expect(skinApi.copySkinLayer).toHaveBeenCalledWith(3, 7, { replaceInSet: 1 });
  });

  // The delete confirm passes its own choice through: the section sends
  // delete_layers as the dialog reported it.
  it("deleting a set sends the confirm's delete_layers choice", async () => {
    const wrapper = mountSection();
    await settle();
    const band = wrapper.findComponent(SkinDetailSetBand);
    band.vm.$emit("act", "delete", SETS[1]);
    await settle();
    const dialog = wrapper.findComponent(SkinDetailDeleteSetDialog);
    expect(dialog.props("open")).toBe(true);
    dialog.vm.$emit("confirm", { deleteLayers: false });
    await settle();
    expect(skinApi.deleteSkinSet).toHaveBeenLastCalledWith(3, 4, { deleteLayers: false });

    band.vm.$emit("act", "delete", SETS[1]);
    await settle();
    wrapper.findComponent(SkinDetailDeleteSetDialog).vm.$emit("confirm", { deleteLayers: true });
    await settle();
    expect(skinApi.deleteSkinSet).toHaveBeenLastCalledWith(3, 4, { deleteLayers: true });
  });

  // Preview asks the server for the set, unsaved, and the picture is shown with
  // it; Apply sends the people map (with the changed strength) to the plugin.
  it("preview and apply send the set and its strengths for this picture", async () => {
    const wrapper = mountSection();
    await settle();

    const input = wrapper.get('[data-testid="skin-detail-strength-7"]');
    input.element.value = "0.65";
    await input.trigger("input");
    await new Promise((r) => setTimeout(r, 300));
    await settle();

    expect(skinApi.previewSkinDetail).toHaveBeenLastCalledWith(42, {
      3: { set_id: 1, strengths: { 7: 0.65, 8: 0.8 } },
    });
    expect(wrapper.emitted("preview").at(-1)[0]).toEqual({ url: "blob:preview", label: "Everyday" });
    expect(wrapper.get('[data-testid="skin-detail-preview-label"]').text()).toBe(
      "Previewing Everyday · not applied",
    );

    await wrapper.get('[data-testid="skin-detail-apply"]').trigger("click");
    await settle();
    const [request] = wrapper.emitted("run-plugin").at(-1);
    expect(request.pluginName).toBe("skin_detail");
    expect(request.pictureIds).toEqual([42]);
    expect(request.compare).toBe(true);
    expect(JSON.parse(request.parameters.people)).toEqual({
      3: { set_id: 1, strengths: { 7: 0.65, 8: 0.8 } },
    });
  });
  // A preview that answers after the section is gone must not make an object URL
  // nobody will revoke, nor hand the lightbox a picture to show.
  it("a preview still in flight when the section unmounts is dropped", async () => {
    let answer;
    skinApi.previewSkinDetail.mockImplementation(
      () => new Promise((resolve) => (answer = resolve)),
    );
    const wrapper = mountSection();
    await settle();
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(answer).toBeTypeOf("function");
    wrapper.unmount();
    answer({ blob: new Blob(["x"]), drawn: 1, skipped: 0 });
    await settle();
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });

  // Apply reads the other people's sets first; when that fails no run starts.
  it("apply says so when the sets cannot be read", async () => {
    picturesApi.listPictureFaces.mockResolvedValue([{ character_id: 3 }, { character_id: 5 }]);
    const wrapper = mountSection();
    await settle();
    skinApi.getSkinDetail.mockRejectedValue(new Error("offline"));
    await wrapper.get('[data-testid="skin-detail-apply"]').trigger("click");
    await settle();
    expect(wrapper.emitted("run-plugin")).toBeUndefined();
  });
  // The server files the new freckle layer in the set the build started from,
  // so switching person or set during the build cannot misfile it.
  it("a freckle build names its set when it starts and saves no set itself", async () => {
    skinApi.createSkinLayer.mockResolvedValue({ build_id: "b1" });
    skinApi.getSkinBuild.mockResolvedValue({ status: "done", layer_id: 11 });
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-add-layer"]').trigger("click");
    const freckles = wrapper.findAll("button.ctx-item").find((b) => b.text().startsWith("Freckles"));
    await freckles.trigger("click");
    await settle();
    expect(skinApi.createSkinLayer).toHaveBeenCalledWith(3, {
      kind: "freckles",
      picture_id: 42,
      set_id: 1,
    });
    expect(skinApi.patchSkinSet).not.toHaveBeenCalled();
  });

  // A new layer whose strength save fails is kept: the retry saves that layer
  // again rather than making a second one.
  it("retrying a new layer after its set save failed does not make it twice", async () => {
    skinApi.createSkinLayer.mockResolvedValue({ ...LAYERS[0], id: 12 });
    skinApi.patchSkinSet.mockRejectedValueOnce(new Error("offline"));
    skinApi.patchSkinLayer.mockResolvedValue({ ...LAYERS[0], id: 12 });
    skinApi.patchSkinSet.mockResolvedValue(SETS[0]);
    const wrapper = mountSection();
    await settle();
    wrapper.vm.$.setupState.startNewLayer("moles");
    await settle();
    const save = { body: { moles: [] }, strength: 0.5 };
    wrapper.findComponent(SkinDetailLayerEditor).vm.$emit("save", save);
    await settle();
    expect(skinApi.createSkinLayer).toHaveBeenCalledTimes(1);
    expect(skinApi.createSkinLayer.mock.calls[0][1].set_id).toBe(1);
    wrapper.findComponent(SkinDetailLayerEditor).vm.$emit("save", save);
    await settle();
    expect(skinApi.createSkinLayer).toHaveBeenCalledTimes(1);
    expect(skinApi.patchSkinLayer).toHaveBeenCalledWith(3, 12, { moles: [] });
  });
  // A reading of the people that fails after the picture has moved on must not
  // wipe the newer picture's people.
  it("a stale failed reading of the people leaves the newer picture's people", async () => {
    let failFirst;
    picturesApi.listPictureFaces
      .mockImplementationOnce(() => new Promise((_resolve, reject) => (failFirst = reject)))
      .mockResolvedValue([{ character_id: 3 }]);
    const wrapper = mountSection();
    await wrapper.setProps({ picture: { id: 43, format: "jpg" } });
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-band"]').text()).toContain("Everyday");
    failFirst(new Error("offline"));
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-band"]').text()).toContain("Everyday");
  });
});
