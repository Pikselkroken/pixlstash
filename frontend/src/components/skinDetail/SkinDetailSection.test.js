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
  getSkinDetailOriginal: vi.fn(),
  createSkinSet: vi.fn(),
  patchSkinSet: vi.fn(),
  deleteSkinSet: vi.fn(),
  createSkinLayer: vi.fn(),
  copySkinLayer: vi.fn(),
  deleteSkinLayer: vi.fn(),
  patchSkinLayer: vi.fn(),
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
import { useNoticeStore } from "../../stores/useNoticeStore.js";

// Limits chosen so that no value in the component could be a coincidence:
// the mole range here is 0.3 to 0.7, not the 0.4 to 0.65 default.
const LIMITS = {
  strength: { freckles: [0, 1, 1], moles: [0.3, 0.7, 0.45], blemishes: [0, 1, 1] },
  freckles: { amount: [0, 1.1, 0.24], nose: [0, 1, 0.3] },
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
  skinApi.getSkinDetailOriginal.mockResolvedValue({ original_id: null, format: null });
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

  // Add layer heads the section, and shows only where a set's layers do.
  it("Add layer sits in the heading, and only while a set is shown", async () => {
    const wrapper = mountSection();
    await settle();
    expect(wrapper.find('.skin-detail__title [data-testid="skin-detail-add-layer"]').exists()).toBe(true);

    skinApi.getSkinDetail.mockResolvedValue({ limits: LIMITS, layers: LAYERS, sets: [] });
    const empty = mountSection();
    await settle();
    expect(empty.find('[data-testid="skin-detail-new-set"]').exists()).toBe(true);
    expect(empty.find('[data-testid="skin-detail-add-layer"]').exists()).toBe(false);

    // A failed re-read keeps the old sets but hides the rows, so Add layer goes too.
    skinApi.getSkinDetail.mockRejectedValue(new Error("offline"));
    await wrapper.vm.$.setupState.skin.load();
    await settle();
    expect(wrapper.find('[role="alert"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="skin-detail-add-layer"]').exists()).toBe(false);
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

  // The eye switches a layer off for this run: the preview and Apply leave it
  // out, its slider rests, and its strength is kept for when it comes back.
  it("the eye leaves a layer out of the preview and Apply, and brings it back", async () => {
    const wrapper = mountSection();
    await settle();
    const eye = wrapper.get('[data-testid="skin-detail-eye-7"]');
    expect(eye.attributes("aria-pressed")).toBe("false");
    expect(eye.attributes("aria-label")).toBe("Hide Moles · face");
    await eye.trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();

    expect(eye.attributes("aria-pressed")).toBe("true");
    expect(eye.text()).toBe("mdi-eye-off-outline");
    expect(wrapper.get('[data-testid="skin-detail-strength-7"]').element.disabled).toBe(true);
    expect(wrapper.get('[data-testid="skin-detail-strength-8"]').element.disabled).toBe(false);
    expect(skinApi.previewSkinDetail).toHaveBeenLastCalledWith(42, {
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, hidden: ["7"] },
    });
    await wrapper.get('[data-testid="skin-detail-apply"]').trigger("click");
    await settle();
    const [request] = wrapper.emitted("run-plugin").at(-1);
    expect(JSON.parse(request.parameters.people)).toEqual({
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, hidden: ["7"] },
    });

    await eye.trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(eye.attributes("aria-pressed")).toBe("false");
    expect(skinApi.previewSkinDetail).toHaveBeenLastCalledWith(42, {
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } },
    });
  });

  // The Lightbox shows "Drawing skin detail" from the moment a change asks for a
  // preview until that preview lands, and not for an answer nobody wants.
  it("tells the lightbox while a preview is being drawn", async () => {
    let answer;
    skinApi.previewSkinDetail.mockImplementation(
      () => new Promise((resolve) => (answer = resolve)),
    );
    const wrapper = mountSection();
    await settle();
    expect(wrapper.emitted("preview-busy").at(-1)).toEqual([true]);
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(wrapper.get(".skin-detail__rows").attributes("aria-busy")).toBe("true");
    const first = answer;
    // A newer change: the first answer lands but is stale, so it stays busy.
    const input = wrapper.get('[data-testid="skin-detail-strength-8"]');
    input.element.value = "0.4";
    await input.trigger("input");
    first({ blob: new Blob(["x"]), drawn: 1, skipped: 0 });
    await settle();
    expect(wrapper.emitted("preview-busy").at(-1)).toEqual([true]);
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    answer({ blob: new Blob(["x"]), drawn: 1, skipped: 0 });
    await settle();
    expect(wrapper.emitted("preview-busy").at(-1)).toEqual([false]);
    expect(wrapper.get(".skin-detail__rows").attributes("aria-busy")).toBe("false");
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
  // A freckle layer needs no picture: the server makes the map and files the
  // layer in the set named in the same request.
  it("a new freckle layer names its set, sends no picture and saves no set itself", async () => {
    skinApi.createSkinLayer.mockResolvedValue({ ...LAYERS[0], id: 11 });
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-add-layer"]').trigger("click");
    const freckles = wrapper.findAll("button.ctx-item").find((b) => b.text().startsWith("Freckles"));
    await freckles.trigger("click");
    await settle();
    expect(skinApi.createSkinLayer).toHaveBeenCalledWith(3, {
      kind: "freckles",
      set_id: 1,
    });
    expect(skinApi.patchSkinSet).not.toHaveBeenCalled();
  });

  // A layer added from the menu opens its own sliders at once, inside its row;
  // Cancel takes the just-added layer back.
  it("an added layer opens its sliders in its row, and Cancel takes it back", async () => {
    const FRESH = { id: 11, character_id: 3, name: "Freckles", kind: "freckles", set_ids: [1], amount: 0.24, nose: 0.3 };
    const withFresh = {
      limits: LIMITS,
      layers: [...LAYERS, FRESH],
      sets: [{ ...SETS[0], layers: [...SETS[0].layers, { layer_id: 11, strength: 1 }] }, SETS[1]],
    };
    skinApi.createSkinLayer.mockImplementation(async () => {
      skinApi.getSkinDetail.mockResolvedValue(withFresh);
      return FRESH;
    });
    skinApi.deleteSkinLayer.mockResolvedValue(undefined);
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-add-layer"]').trigger("click");
    await wrapper.findAll("button.ctx-item").find((b) => b.text().startsWith("Freckles")).trigger("click");
    await settle();
    const rows = wrapper.findAll('[data-testid="skin-detail-layer"]');
    const fresh = rows.find((r) => r.find(".skin-detail__name").text() === "Freckles");
    expect(fresh.find('[data-testid="skin-layer-editor"]').exists()).toBe(true);
    expect(fresh.find('[data-testid="skin-layer-amount"]').exists()).toBe(true);
    expect(wrapper.findAll('[data-testid="skin-layer-editor"]')).toHaveLength(1);

    // Folding it with its own Edit button keeps it; only Cancel takes it back.
    await wrapper.get('[data-testid="skin-detail-edit-11"]').trigger("click");
    await settle();
    expect(wrapper.find('[data-testid="skin-layer-editor"]').exists()).toBe(false);
    expect(skinApi.deleteSkinLayer).not.toHaveBeenCalled();
    wrapper.vm.$.setupState.openEditor(FRESH, true);
    await settle();
    wrapper.findComponent(SkinDetailLayerEditor).vm.$emit("cancel");
    await settle();
    expect(skinApi.deleteSkinLayer).toHaveBeenCalledWith(3, 11);
    expect(wrapper.find('[data-testid="skin-layer-editor"]').exists()).toBe(false);
  });

  // Edit is a button on the layer's own line, not an item in its menu.
  it("Edit sits on the layer's line and opens and closes its sliders", async () => {
    const wrapper = mountSection();
    await settle();
    const edit = wrapper.get('[data-testid="skin-detail-edit-8"]');
    expect(edit.element.closest(".skin-detail__head")).toBeTruthy();
    const rowItems = wrapper.findAll('[data-testid="skin-detail-layer"] .ctx-item');
    expect(rowItems.length).toBeGreaterThan(0);
    expect(rowItems.some((b) => b.text().startsWith("Edit"))).toBe(false);
    await edit.trigger("click");
    await settle();
    expect(edit.attributes("aria-expanded")).toBe("true");
    expect(wrapper.find('[data-testid="skin-layer-count"]').exists()).toBe(true);
    await edit.trigger("click");
    await settle();
    expect(wrapper.find('[data-testid="skin-layer-editor"]').exists()).toBe(false);
    expect(skinApi.deleteSkinLayer).not.toHaveBeenCalled();
  });

  // Moving a slider inside a layer is drawn on the preview before it is saved.
  it("the open layer's sliders are previewed before they are saved", async () => {
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-edit-8"]').trigger("click");
    await settle();
    await wrapper.get('[data-testid="skin-layer-count"]').setValue(3);
    await new Promise((r) => setTimeout(r, 200));
    await settle();
    expect(skinApi.previewSkinDetail).toHaveBeenLastCalledWith(42, {
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, layers: { 8: { count: 3 } } },
    });
    expect(skinApi.patchSkinLayer).not.toHaveBeenCalled();
  });

  // Saving a layer keeps the set's order, and another row's unsaved strength stays unsaved.
  it("saving a layer keeps the set's order and the other rows' drafts", async () => {
    skinApi.patchSkinLayer.mockResolvedValue(LAYERS[0]);
    skinApi.patchSkinSet.mockResolvedValue(SETS[0]);
    const wrapper = mountSection();
    await settle();
    const other = wrapper.get('[data-testid="skin-detail-strength-8"]');
    other.element.value = "0.3";
    await other.trigger("input");
    const mine = wrapper.get('[data-testid="skin-detail-strength-7"]');
    mine.element.value = "0.6";
    await mine.trigger("input");
    await wrapper.get('[data-testid="skin-detail-edit-7"]').trigger("click");
    await settle();
    wrapper.findComponent(SkinDetailLayerEditor).vm.$emit("save", { body: { moles: [] } });
    await settle();
    expect(skinApi.patchSkinLayer).toHaveBeenCalledWith(3, 7, { moles: [] });
    expect(skinApi.patchSkinSet).toHaveBeenCalledWith(3, 1, {
      layers: [
        { layer_id: 7, strength: 0.6 },
        { layer_id: 8, strength: 0.8 },
      ],
    });
    expect(wrapper.vm.drafts).toEqual({ 8: 0.3 });
  });

  // Letting go of a slider saves it, with no Save link to find. A burst of keyboard steps is one save,
  // and the row's Undo puts back the strength from before the burst. No notice is shown for it.
  it("a strength is saved when the slider is let go, and Undo puts it back", async () => {
    // The server keeps what it is sent, so Undo cannot pass by re-sending what was already saved.
    let sets = SETS;
    skinApi.getSkinDetail.mockImplementation(async () => ({ limits: LIMITS, layers: LAYERS, sets }));
    skinApi.patchSkinSet.mockImplementation(async (_cid, setId, body) => {
      sets = sets.map((s) => (s.id === setId ? { ...s, layers: body.layers } : s));
      return sets.find((s) => s.id === setId);
    });
    const wrapper = mountSection();
    await settle();
    const notices = useNoticeStore();
    const input = wrapper.get('[data-testid="skin-detail-strength-8"]');
    for (const value of ["0.7", "0.6"]) {
      input.element.value = value;
      await input.trigger("input");
      await input.trigger("change");
    }
    expect(skinApi.patchSkinSet).not.toHaveBeenCalled();
    await new Promise((r) => setTimeout(r, 600));
    await settle();
    expect(skinApi.patchSkinSet).toHaveBeenCalledTimes(1);
    expect(skinApi.patchSkinSet).toHaveBeenLastCalledWith(3, 1, {
      layers: [
        { layer_id: 7, strength: 0.5 },
        { layer_id: 8, strength: 0.6 },
      ],
    });
    expect(wrapper.find('[data-testid="skin-detail-save-set"]').exists()).toBe(false);
    expect(notices.notices).toEqual([]);

    await wrapper.get('[data-testid="skin-detail-undo-8"]').trigger("click");
    await settle();
    expect(skinApi.patchSkinSet).toHaveBeenCalledTimes(2);
    expect(skinApi.patchSkinSet).toHaveBeenLastCalledWith(3, 1, {
      layers: [
        { layer_id: 7, strength: 0.5 },
        { layer_id: 8, strength: 0.8 },
      ],
    });
  });

  // Undo is the last word: a drag still waiting to be saved when it is pressed is not saved after it.
  it("Undo pressed while a newer drag waits is not overwritten by that drag", async () => {
    let sets = SETS;
    skinApi.getSkinDetail.mockImplementation(async () => ({ limits: LIMITS, layers: LAYERS, sets }));
    skinApi.patchSkinSet.mockImplementation(async (_cid, setId, body) => {
      sets = sets.map((s) => (s.id === setId ? { ...s, layers: body.layers } : s));
      return sets.find((s) => s.id === setId);
    });
    const wrapper = mountSection();
    await settle();
    const input = wrapper.get('[data-testid="skin-detail-strength-8"]');
    input.element.value = "0.6";
    await input.trigger("input");
    await input.trigger("change");
    await new Promise((r) => setTimeout(r, 600));
    await settle();
    input.element.value = "0.4";
    await input.trigger("input");
    await input.trigger("change");
    await wrapper.get('[data-testid="skin-detail-undo-8"]').trigger("click");
    await new Promise((r) => setTimeout(r, 600));
    await settle();
    expect(skinApi.patchSkinSet.mock.calls.map(([, , body]) => body.layers[1].strength)).toEqual([0.6, 0.8]);
    expect(wrapper.get('[data-testid="skin-detail-strength-8"]').element.value).toBe("0.8");
  });

  // The row has its own Undo, right after the layer name, for as long as the set is open. It moves
  // the focus to the slider since the button goes.
  it("a saved strength offers Undo on its row, beside the name", async () => {
    let sets = SETS;
    skinApi.getSkinDetail.mockImplementation(async () => ({ limits: LIMITS, layers: LAYERS, sets }));
    skinApi.patchSkinSet.mockImplementation(async (_cid, setId, body) => {
      sets = sets.map((s) => (s.id === setId ? { ...s, layers: body.layers } : s));
      return sets.find((s) => s.id === setId);
    });
    const wrapper = mountSection();
    await settle();
    expect(wrapper.find('[data-testid="skin-detail-undo-8"]').exists()).toBe(false);
    const input = wrapper.get('[data-testid="skin-detail-strength-8"]');
    input.element.value = "0.6";
    await input.trigger("input");
    await input.trigger("change");
    await new Promise((r) => setTimeout(r, 600));
    await settle();

    const undo = wrapper.get('[data-testid="skin-detail-undo-8"]');
    expect(undo.element.previousElementSibling.classList.contains("skin-detail__name")).toBe(true);
    expect(undo.attributes("aria-label")).toBe("Undo Blemishes · six visibility, back to 0.80");
    expect(wrapper.find('[data-testid="skin-detail-undo-7"]').exists()).toBe(false);

    // An Undo that fails to save keeps its button, so it can be pressed again.
    skinApi.patchSkinSet.mockRejectedValueOnce(new Error("offline"));
    await undo.trigger("click");
    await settle();
    expect(wrapper.find('[data-testid="skin-detail-undo-8"]').exists()).toBe(true);

    await wrapper.get('[data-testid="skin-detail-undo-8"]').trigger("click");
    await settle();
    expect(skinApi.patchSkinSet).toHaveBeenLastCalledWith(3, 1, {
      layers: [
        { layer_id: 7, strength: 0.5 },
        { layer_id: 8, strength: 0.8 },
      ],
    });
    expect(wrapper.find('[data-testid="skin-detail-undo-8"]').exists()).toBe(false);
    expect(document.activeElement).toBe(wrapper.get('[data-testid="skin-detail-strength-8"]').element);
  });

  // A drag made while the save before it is still out starts from that save's value, so its Undo
  // goes back one step and not past it.
  it("Undo of a drag made during an earlier save goes back to that save's value", async () => {
    let sets = SETS;
    let land = null;
    skinApi.getSkinDetail.mockImplementation(async () => ({ limits: LIMITS, layers: LAYERS, sets }));
    skinApi.patchSkinSet.mockImplementation(async (_cid, setId, body) => {
      if (!land) await new Promise((resolve) => (land = resolve));
      sets = sets.map((s) => (s.id === setId ? { ...s, layers: body.layers } : s));
      return sets.find((s) => s.id === setId);
    });
    const wrapper = mountSection();
    await settle();
    const input = wrapper.get('[data-testid="skin-detail-strength-8"]');
    input.element.value = "0.6";
    await input.trigger("input");
    await input.trigger("change");
    await new Promise((r) => setTimeout(r, 600));
    await settle();
    // The 0.6 save is out and has not landed when the slider is let go at 0.4.
    input.element.value = "0.4";
    await input.trigger("input");
    await input.trigger("change");
    land();
    await new Promise((r) => setTimeout(r, 600));
    await settle();
    await wrapper.get('[data-testid="skin-detail-undo-8"]').trigger("click");
    await settle();
    expect(skinApi.patchSkinSet.mock.calls.map(([, , body]) => body.layers[1].strength)).toEqual([0.6, 0.4, 0.6]);
  });

  // A save that fails says so and the slider goes back to what the set holds, not an unsaved value.
  it("a failed strength save puts the slider back to the saved strength", async () => {
    skinApi.patchSkinSet.mockRejectedValue(new Error("offline"));
    const wrapper = mountSection();
    await settle();
    const notices = useNoticeStore();
    const input = wrapper.get('[data-testid="skin-detail-strength-8"]');
    input.element.value = "0.3";
    await input.trigger("input");
    await input.trigger("change");
    await new Promise((r) => setTimeout(r, 600));
    await settle();
    expect(skinApi.patchSkinSet).toHaveBeenCalledTimes(1);
    expect(notices.notices.some((n) => n.key === "skin-detail-save" && n.level === "error")).toBe(true);
    expect(wrapper.find('[data-testid="skin-detail-undo-8"]').exists()).toBe(false);
    expect(wrapper.vm.drafts).toEqual({});
  });

  // The person picker answers in text; choosing the second person shows that person.
  it("choosing another person shows that person's sets", async () => {
    picturesApi.listPictureFaces.mockResolvedValue([{ character_id: 3 }, { character_id: 5 }]);
    charactersApi.getCharacterName.mockImplementation(async (id) => ({ name: id === 5 ? "The Cartographer" : "The Botanist" }));
    const wrapper = mountSection();
    await settle();
    const select = wrapper.get('[data-testid="skin-detail-person"] select');
    await select.setValue("5");
    await settle();
    expect(wrapper.find('[data-testid="skin-detail-band"]').exists()).toBe(true);
    expect(skinApi.getSkinDetail).toHaveBeenLastCalledWith(5);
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

  // A face nobody is named on cannot take skin detail: the section says so and
  // offers to name it, and the name given in the Lightbox brings the person in.
  it("a face with no person asks for a name, and the named face shows its sets", async () => {
    picturesApi.listPictureFaces.mockResolvedValue([{ id: 11, character_id: null }]);
    const wrapper = mountSection();
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-no-person"]').text()).toContain("Name the person on this face");
    const name = wrapper.get('[data-testid="skin-detail-name-faces"]');
    expect(name.text()).toBe("Name the person…");
    await name.trigger("click");
    expect(wrapper.emitted("name-faces")).toHaveLength(1);

    // The Lightbox's faces landing for this picture, unchanged, read nothing again.
    await wrapper.setProps({ facesKey: "11:" });
    await settle();
    await wrapper.setProps({ facesKey: "11:" });
    await settle();
    expect(picturesApi.listPictureFaces).toHaveBeenCalledTimes(2);

    picturesApi.listPictureFaces.mockResolvedValue([{ id: 11, character_id: 3 }]);
    await wrapper.setProps({ facesKey: "11:3" });
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-band"]').text()).toContain("Everyday");
    expect(wrapper.find('[data-testid="skin-detail-no-person"]').exists()).toBe(false);

    // Taking the name off the face takes the person away again.
    picturesApi.listPictureFaces.mockResolvedValue([{ id: 11, character_id: null }]);
    await wrapper.setProps({ facesKey: "11:" });
    await settle();
    expect(wrapper.find('[data-testid="skin-detail-band"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="skin-detail-name-faces"]').exists()).toBe(true);
  });

  it("a picture with no face offers to add one, and a drawn face asks for its name", async () => {
    picturesApi.listPictureFaces.mockResolvedValue([]);
    const wrapper = mountSection();
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-no-person"]').text()).toContain("No face was found");
    expect(wrapper.get('[data-testid="skin-detail-name-faces"]').text()).toBe("Add a face…");

    picturesApi.listPictureFaces.mockResolvedValue([{ id: 12, character_id: null }]);
    await wrapper.setProps({ facesKey: "12:" });
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-name-faces"]').text()).toBe("Name the person…");

    picturesApi.listPictureFaces.mockRejectedValue(new Error("offline"));
    await wrapper.setProps({ picture: { id: 43, format: "jpg" } });
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-no-person"]').text()).toBe("Couldn't read the faces on this picture.");
    expect(wrapper.find('[data-testid="skin-detail-name-faces"]').exists()).toBe(false);
  });

  // Naming another face keeps the person in view; the faces of the next
  // picture landing late read nothing again.
  it("a face named later keeps the person in view, and a step does not read twice", async () => {
    picturesApi.listPictureFaces.mockResolvedValue([{ id: 1, character_id: 3 }, { id: 2, character_id: 5 }]);
    charactersApi.getCharacterName.mockImplementation(async (id) => ({ name: `P${id}` }));
    const wrapper = mountSection();
    await wrapper.setProps({ facesKey: "1:3,2:5" });
    await settle();
    await wrapper.get('[data-testid="skin-detail-person"] select').setValue("5");
    await settle();
    picturesApi.listPictureFaces.mockResolvedValue([
      { id: 1, character_id: 3 }, { id: 2, character_id: 5 }, { id: 4, character_id: 6 },
    ]);
    await wrapper.setProps({ facesKey: "1:3,2:5,4:6" });
    await settle();
    expect(wrapper.vm.$.setupState.people.map((p) => p.id)).toEqual([3, 5, 6]);
    expect(wrapper.vm.$.setupState.personId).toBe(5);

    const calls = picturesApi.listPictureFaces.mock.calls.length;
    await wrapper.setProps({ picture: { id: 43, format: "jpg" } });
    await settle();
    await wrapper.setProps({ facesKey: "8:3" });
    await settle();
    expect(picturesApi.listPictureFaces.mock.calls.length).toBe(calls + 1);
  });

  // A face named while the people are still being read is read once that lands.
  it("a face named during the first read is read again after it", async () => {
    let first;
    picturesApi.listPictureFaces
      .mockImplementationOnce(() => new Promise((resolve) => (first = resolve)))
      .mockResolvedValue([{ id: 11, character_id: 3 }]);
    const wrapper = mountSection();
    await flushPromises();
    await wrapper.setProps({ facesKey: "11:" });
    await wrapper.setProps({ facesKey: "11:3" });
    first([{ id: 11, character_id: null }]);
    await settle();
    expect(picturesApi.listPictureFaces).toHaveBeenCalledTimes(2);
    expect(wrapper.get('[data-testid="skin-detail-band"]').text()).toContain("Everyday");
  });

  // Deleting the last face, or a re-read that fails, leaves no stale note.
  it("the last face deleted says no face, and a failed re-read says so", async () => {
    picturesApi.listPictureFaces.mockResolvedValue([{ id: 11, character_id: 3 }]);
    const wrapper = mountSection();
    await wrapper.setProps({ facesKey: "11:3" });
    await settle();
    expect(wrapper.find('[data-testid="skin-detail-band"]').exists()).toBe(true);

    picturesApi.listPictureFaces.mockResolvedValue([]);
    await wrapper.setProps({ facesKey: "" });
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-no-person"]').text()).toContain("No face was found");

    picturesApi.listPictureFaces.mockResolvedValue([{ id: 12, character_id: null }]);
    await wrapper.setProps({ facesKey: "12:" });
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-name-faces"]').text()).toBe("Name the person…");

    picturesApi.listPictureFaces.mockRejectedValue(new Error("offline"));
    await wrapper.setProps({ facesKey: "12:,13:" });
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-no-person"]').text()).toBe("Couldn't read the faces on this picture.");
    expect(wrapper.find('[data-testid="skin-detail-name-faces"]').exists()).toBe(false);
  });

  // After a failed first read, a face drawn or named on the picture reads again.
  it("a face change after a failed first read reads the people again", async () => {
    picturesApi.listPictureFaces
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue([{ id: 11, character_id: null }]);
    const wrapper = mountSection();
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-no-person"]').text()).toBe("Couldn't read the faces on this picture.");

    await wrapper.setProps({ facesKey: "11:" });
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-name-faces"]').text()).toBe("Name the person…");
  });

  // A skin-detail result reads its original's faces, which the Lightbox does
  // not show, so the section points there and offers no button.
  it("a result with an unnamed face on its original names the original, with no button", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({ original_id: 41, format: "png" });
    picturesApi.listPictureFaces.mockResolvedValue([{ id: 11, character_id: null }]);
    const wrapper = mountSection();
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-no-person"]').text()).toContain("original picture");
    expect(wrapper.find('[data-testid="skin-detail-name-faces"]').exists()).toBe(false);
  });

  // A layer already on the picture is left out of Apply and named, until the
  // user ticks Draw again. With every layer already on, Apply has nothing to do.
  it("layers already on the picture are named and drawn again only when asked", async () => {
    skinApi.previewSkinDetail.mockResolvedValue({ blob: new Blob(["x"]), drawn: 0, skipped: 0, applied: [7, 8] });
    const wrapper = mountSection();
    await settle();
    await new Promise((r) => setTimeout(r, 300));
    await settle();

    expect(wrapper.get('[data-testid="skin-detail-already-on"]').text()).toBe(
      "Moles · face and Blemishes · six are already on this picture, so Apply leaves them out.",
    );
    expect(wrapper.get('[data-testid="skin-detail-apply"]').attributes("disabled")).toBeDefined();

    await wrapper.get('[data-testid="skin-detail-reapply"]').setValue(true);
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(skinApi.previewSkinDetail).toHaveBeenLastCalledWith(42, {
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, reapply: true },
    });
    expect(wrapper.get('[data-testid="skin-detail-already-on"]').text()).toBe(
      "Moles · face and Blemishes · six are already on this picture. Apply draws them again.",
    );
    const apply = wrapper.get('[data-testid="skin-detail-apply"]');
    expect(apply.attributes("disabled")).toBeUndefined();
    await apply.trigger("click");
    await settle();
    const [request] = wrapper.emitted("run-plugin").at(-1);
    expect(JSON.parse(request.parameters.people)).toEqual({
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, reapply: true },
    });
  });

  // One layer on: the other is still drawn, so Apply stays on and the note names one.
  it("with one layer already on, Apply still draws the other", async () => {
    skinApi.previewSkinDetail.mockResolvedValue({ blob: new Blob(["x"]), drawn: 1, skipped: 0, applied: [7] });
    const wrapper = mountSection();
    await settle();
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-already-on"]').text()).toBe(
      "Moles · face is already on this picture, so Apply leaves it out.",
    );
    expect(wrapper.get('[data-testid="skin-detail-reapply"]').element.closest("label").textContent.trim()).toBe(
      "Draw it again",
    );
    expect(wrapper.get('[data-testid="skin-detail-apply"]').attributes("disabled")).toBeUndefined();
  });

  // A result of an earlier Apply is worked on through its original: its people,
  // preview, mole editor and Apply all use the original, so a hidden layer is gone
  // from the next result instead of staying drawn underneath.
  it("a skin-detail result is drawn on its original, and Apply names the picture on screen", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({ original_id: 41, format: "png" });
    const wrapper = mountSection();
    await settle();
    expect(skinApi.getSkinDetailOriginal).toHaveBeenCalledWith(42);
    expect(picturesApi.listPictureFaces).toHaveBeenCalledWith(41);
    // The mole editor places rings on the original.
    await wrapper.get('[data-testid="skin-detail-edit-7"]').trigger("click");
    await settle();
    expect(wrapper.getComponent(SkinDetailLayerEditor).props("pictureId")).toBe(41);
    expect(picturesApi.pictureMediaUrl).toHaveBeenLastCalledWith(41, "png");
    await wrapper.get('[data-testid="skin-detail-edit-7"]').trigger("click");
    await settle();

    await wrapper.get('[data-testid="skin-detail-eye-8"]').trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(skinApi.previewSkinDetail).toHaveBeenLastCalledWith(41, {
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, hidden: ["8"] },
    });

    await wrapper.get('[data-testid="skin-detail-apply"]').trigger("click");
    await settle();
    const [request] = wrapper.emitted("run-plugin").at(-1);
    expect(request.pictureIds).toEqual([41]);
    expect(request.shownId).toBe(42);
  });

  // Any other picture is its own original.
  it("a picture that is not a result is drawn on itself", async () => {
    const wrapper = mountSection();
    await settle();
    expect(picturesApi.listPictureFaces).toHaveBeenCalledWith(42);
    await wrapper.get('[data-testid="skin-detail-apply"]').trigger("click");
    await settle();
    const [request] = wrapper.emitted("run-plugin").at(-1);
    expect(request.pictureIds).toEqual([42]);
    expect(request.shownId).toBe(42);
  });
});
