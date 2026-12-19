import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { ref } from "vue";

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
  getSkinPaint: vi.fn(),
  putSkinPaint: vi.fn(),
  deleteSkinPaint: vi.fn(),
  redrawSkinDetail: vi.fn(),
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
import Tooltip from "../widgets/Tooltip.vue";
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

/** Every section mounted by a test: unmounted after it, so a save one still has pending cannot reach the next. */
const mounted = [];

/** The Mark where as the Lightbox holds it, for a body area: its selection and whether it has steps. */
const RECT = { tool: "rect", mode: "new", box: [0.1, 0.1, 0.5, 0.5] };
const DOC = { version: 1, steps: [RECT], refine: { grow: 0, feather: 0, fill_holes: 0 } };
const DOC2 = { version: 1, steps: [{ ...RECT, box: [0.2, 0.2, 0.6, 0.6] }], refine: { grow: 0, feather: 0, fill_holes: 0 } };
function fakePaint(selection = null) {
  const sel = ref(selection ?? { version: 1, steps: [], refine: { grow: 0, feather: 0, fill_holes: 0 } });
  return {
    hasSelection: ref(!!selection),
    selection: sel,
    steps: ref(sel.value.steps),
    loadSelection: vi.fn(),
  };
}

function mountSection(options = {}) {
  const wrapper = mount(SkinDetailSection, {
    props: { picture: PICTURE, paint: null, ...options },
    global: { plugins: [createPinia()] },
    attachTo: document.body,
  });
  mounted.push(wrapper);
  return wrapper;
}

async function settle() {
  await flushPromises();
  await flushPromises();
}

/** What the "?" beside Body says. */
function helpText(wrapper) {
  const help = wrapper.get('[data-testid="skin-body-help"]').element;
  return wrapper.findAllComponents(Tooltip).find((tip) => tip.element.parentElement === help).props("text");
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
  skinApi.getSkinPaint.mockResolvedValue([]);
  skinApi.putSkinPaint.mockImplementation(async (pictureId, characterId, body) => ({ character_id: characterId, ...body }));
  skinApi.deleteSkinPaint.mockResolvedValue(undefined);
  skinApi.redrawSkinDetail.mockResolvedValue({ picture_id: 42, drawn: 1, skipped: 0 });
  skinApi.deleteSkinSet.mockResolvedValue({ deleted_set: 1, deleted_layers: [] });
  globalThis.URL.createObjectURL = vi.fn(() => "blob:preview");
  globalThis.URL.revokeObjectURL = vi.fn();
});

afterEach(() => {
  while (mounted.length) mounted.pop().unmount();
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
    }, { signal: expect.any(AbortSignal) });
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

  // A full-resolution preview nobody will show is cancelled rather than drawn
  // and downloaded: one a newer change replaces, and one still out at unmount.
  it("cancels a preview a newer change replaces, and one still out at unmount", async () => {
    skinApi.previewSkinDetail.mockImplementation(() => new Promise(() => {}));
    const wrapper = mountSection();
    await settle();
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    const input = wrapper.get('[data-testid="skin-detail-strength-8"]');
    input.element.value = "0.4";
    await input.trigger("input");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    const aborted = () => skinApi.previewSkinDetail.mock.calls.map(([, , options]) => options?.signal?.aborted);
    expect(aborted()).toEqual([true, false]);
    wrapper.unmount();
    expect(aborted()).toEqual([true, true]);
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
    }, { signal: expect.any(AbortSignal) });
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
    }, { signal: expect.any(AbortSignal) });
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

  // A layer added from the menu opens its own sliders at once, inside its row. Folding the pane keeps the
  // layer: nothing is deleted, there is no Cancel any more.
  it("an added layer opens its sliders in its row, and folding the pane keeps it", async () => {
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

    await wrapper.get('[data-testid="skin-detail-edit-11"]').trigger("click");
    await settle();
    expect(wrapper.find('[data-testid="skin-layer-editor"]').exists()).toBe(false);
    expect(skinApi.deleteSkinLayer).not.toHaveBeenCalled();
    expect(wrapper.findAll('[data-testid="skin-detail-layer"]').some((r) => r.text().includes("Freckles"))).toBe(true);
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

  // The layer's menu names the layer it deletes, and asks first: only a yes deletes it.
  it("the layer menu's Delete names the layer and asks before it deletes", async () => {
    skinApi.deleteSkinLayer.mockResolvedValue(undefined);
    const ask = vi.spyOn(window, "confirm").mockReturnValue(false);
    const wrapper = mountSection();
    await settle();
    const del = wrapper.get('[data-testid="skin-detail-delete-8"]');
    expect(del.text()).toBe("Delete Blemishes · six…");
    await del.trigger("click");
    await settle();
    expect(ask).toHaveBeenCalledTimes(1);
    expect(skinApi.deleteSkinLayer).not.toHaveBeenCalled();
    ask.mockReturnValue(true);
    await del.trigger("click");
    await settle();
    expect(skinApi.deleteSkinLayer).toHaveBeenCalledWith(3, 8);
    ask.mockRestore();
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
    }, { signal: expect.any(AbortSignal) });
    expect(skinApi.patchSkinLayer).not.toHaveBeenCalled();
  });

  // A change to a layer's settings is saved by itself once the changes pause. Nothing is saved while they
  // keep coming, and the set's order is kept.
  it("a layer's settings are saved once the changes pause, and the set's order is kept", async () => {
    skinApi.patchSkinLayer.mockResolvedValue(LAYERS[0]);
    // The server keeps what it is sent: a reload after a save shows the saved moles.
    let layers = LAYERS;
    skinApi.getSkinDetail.mockImplementation(async () => ({ limits: LIMITS, layers, sets: SETS }));
    skinApi.patchSkinLayer.mockImplementation(async (_cid, id, body) => {
      layers = layers.map((l) => (l.id === id ? { ...l, moles: body.moles } : l));
      return layers.find((l) => l.id === id);
    });
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-edit-7"]').trigger("click");
    await settle();
    const editorComp = wrapper.findComponent(SkinDetailLayerEditor);
    editorComp.vm.$emit("draft", { moles: [{ u: 1, v: 2, d_mm: 3 }] });
    editorComp.vm.$emit("draft", { moles: [{ u: 1, v: 2, d_mm: 4 }] });
    await settle();
    expect(skinApi.patchSkinLayer).not.toHaveBeenCalled();
    await new Promise((r) => setTimeout(r, 600));
    await settle();
    expect(skinApi.patchSkinLayer).toHaveBeenCalledTimes(1);
    expect(skinApi.patchSkinLayer).toHaveBeenCalledWith(3, 7, { moles: [{ u: 1, v: 2, d_mm: 4 }] });
    expect(skinApi.patchSkinSet).not.toHaveBeenCalled();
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
    }, { signal: expect.any(AbortSignal) });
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

  // A result is drawn again from its original, in place: no preview, and its layers are the ones it was drawn with.
  it("a skin-detail result shows its own layers and redraws itself, not a preview", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, hidden: ["8"] } },
    });
    const wrapper = mountSection();
    await settle();
    expect(skinApi.getSkinDetailOriginal).toHaveBeenCalledWith(42);
    expect(picturesApi.listPictureFaces).toHaveBeenCalledWith(41);
    expect(wrapper.get('[data-testid="skin-detail-eye-8"]').attributes("aria-pressed")).toBe("true");
    expect(wrapper.get('[data-testid="skin-detail-scope"]').text()).toBe("On this picture");

    // Turning every layer off is the original's pixels: the redraw gets no people.
    await wrapper.get('[data-testid="skin-detail-eye-7"]').trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(skinApi.redrawSkinDetail).toHaveBeenLastCalledWith(42, {});
    expect(skinApi.previewSkinDetail).not.toHaveBeenCalled();

    await wrapper.get('[data-testid="skin-detail-eye-7"]').trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(skinApi.redrawSkinDetail).toHaveBeenLastCalledWith(42, {
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, hidden: ["8"] },
    });
    expect(skinApi.previewSkinDetail).not.toHaveBeenCalled();
    expect(skinApi.patchSkinSet).not.toHaveBeenCalled();
  });

  // A result keeps the layer tools: a layer added or edited is the person's, and the result is drawn again with it.
  it("on a result, Add layer and Edit are there, and each saved change redraws the result", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } } },
    });
    skinApi.createSkinLayer.mockResolvedValue({ ...LAYERS[0], id: 11 });
    skinApi.patchSkinLayer.mockResolvedValue(LAYERS[0]);
    const wrapper = mountSection();
    await settle();
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(skinApi.redrawSkinDetail).not.toHaveBeenCalled();

    await wrapper.get('[data-testid="skin-detail-add-layer"]').trigger("click");
    const freckles = wrapper.findAll("button.ctx-item").find((b) => b.text().startsWith("Freckles"));
    await freckles.trigger("click");
    await settle();
    expect(skinApi.createSkinLayer).toHaveBeenCalledWith(3, { kind: "freckles", set_id: 1 });
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(skinApi.redrawSkinDetail).toHaveBeenCalledTimes(1);

    await wrapper.get('[data-testid="skin-detail-edit-7"]').trigger("click");
    await settle();
    wrapper.findComponent(SkinDetailLayerEditor).vm.$emit("draft", { moles: [{ u: 1, v: 2, d_mm: 3 }] });
    await new Promise((r) => setTimeout(r, 600));
    await settle();
    expect(skinApi.patchSkinLayer).toHaveBeenLastCalledWith(3, 7, { moles: [{ u: 1, v: 2, d_mm: 3 }] });
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(skinApi.redrawSkinDetail).toHaveBeenCalledTimes(2);
    expect(skinApi.redrawSkinDetail.mock.calls[1][0]).toBe(42);
    expect(skinApi.previewSkinDetail).not.toHaveBeenCalled();
  });

  // Apply on a result makes an extra copy from its original: the result it was made from stays.
  it("Apply on a result asks for a copy that does not replace the results", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } } },
    });
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-strength-7"]').setValue("0.6");
    await wrapper.get('[data-testid="skin-detail-apply"]').trigger("click");
    await settle();
    const [request] = wrapper.emitted("run-plugin").at(-1);
    expect(request.pictureIds).toEqual([41]);
    expect(request.shownId).toBe(42);
    expect(request.replace).toBe(false);
    expect(wrapper.get('[data-testid="skin-detail-apply-note"]').text()).toContain("this one stays");
  });

  // Stepping to a result starts the preview's pause before the picture is known to be a result. A preview drawn
  // then would lie over the result and hide every redraw made under it.
  it("stepping to a result draws no preview over it, and a strength change redraws it", async () => {
    const wrapper = mountSection();
    await settle();
    await vi.waitFor(() => expect(wrapper.emitted("preview")?.at(-1)[0]?.url).toBe("blob:preview"));
    skinApi.previewSkinDetail.mockClear();

    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } } },
    });
    await wrapper.setProps({ picture: { id: 43, format: "png" } });
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(skinApi.previewSkinDetail).not.toHaveBeenCalled();
    expect(wrapper.emitted("preview").at(-1)[0]).toBe(null);
    expect(wrapper.emitted("preview-busy").at(-1)[0]).toBe(false);

    await wrapper.get('[data-testid="skin-detail-strength-7"]').setValue("0.6");
    await vi.waitFor(() =>
      expect(skinApi.redrawSkinDetail).toHaveBeenLastCalledWith(43, {
        3: { set_id: 1, strengths: { 7: 0.6, 8: 0.8 } },
      }),
    );
    expect(skinApi.previewSkinDetail).not.toHaveBeenCalled();
  });

  // A redraw can take seconds: the lightbox is told from the change until the last redraw ends, also when it fails.
  it("tells the lightbox while a result is being redrawn", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } } },
    });
    const answers = [];
    skinApi.redrawSkinDetail.mockImplementation(
      () => new Promise((resolve, reject) => answers.push({ resolve, reject })),
    );
    const wrapper = mountSection();
    await settle();
    const told = () => wrapper.emitted("preview-busy")?.at(-1)[0] ?? false;
    expect(told()).toBe(false);

    const slider = wrapper.get('[data-testid="skin-detail-strength-7"]');
    await slider.setValue("0.6");
    expect(told()).toBe(true);
    await vi.waitFor(() => expect(answers).toHaveLength(1));
    // A change made during the redraw waits for it: still busy between the two.
    await slider.setValue("0.7");
    await new Promise((r) => setTimeout(r, 200));
    const before = wrapper.emitted("preview-busy").length;
    answers[0].resolve({ picture_id: 42, drawn: 1, skipped: 0 });
    await vi.waitFor(() => expect(answers).toHaveLength(2));
    await settle();
    expect(wrapper.emitted("preview-busy")).toHaveLength(before);
    expect(wrapper.get(".skin-detail__rows").attributes("aria-busy")).toBe("true");

    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    answers[1].reject(new Error("offline"));
    await settle();
    error.mockRestore();
    expect(told()).toBe(false);
    expect(wrapper.get(".skin-detail__rows").attributes("aria-busy")).toBe("false");
  });

  // A layer's settings are saved before the result is drawn with them: that wait counts too.
  it("on a result, a layer's change is shown as busy from the slider to the end of the redraw", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } } },
    });
    let saved;
    skinApi.patchSkinLayer.mockImplementation(() => new Promise((r) => (saved = r)));
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-edit-7"]').trigger("click");
    await settle();
    const editor = wrapper.findComponent(SkinDetailLayerEditor);
    editor.vm.$emit("draft", { moles: [{ u: 1, v: 2, d_mm: 3 }] });
    await settle();
    const told = () => wrapper.emitted("preview-busy").at(-1)[0];
    expect(told()).toBe(true);
    const since = wrapper.emitted("preview-busy").length;
    editor.vm.$emit("settle");
    await vi.waitFor(() => expect(saved).toBeTruthy());
    saved(LAYERS[0]);
    await vi.waitFor(() => expect(wrapper.emitted("redrawn")).toHaveLength(1));
    await settle();
    // One change only: it never went off between the save and the redraw.
    expect(wrapper.emitted("preview-busy").slice(since)).toEqual([[false]]);
  });

  // A copy of a result nobody changed is the same picture twice.
  it("Apply on a result is off until something changes, and off again on the next result", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } } },
    });
    const wrapper = mountSection();
    await settle();
    const apply = () => wrapper.get('[data-testid="skin-detail-apply"]').attributes("disabled");
    expect(apply()).toBeDefined();
    expect(wrapper.get('[data-testid="skin-detail-apply-note"]').text()).toContain("Off until something changes");

    await wrapper.get('[data-testid="skin-detail-strength-7"]').setValue("0.6");
    expect(apply()).toBeUndefined();
    // Still on once the change is drawn.
    await vi.waitFor(() => expect(wrapper.emitted("redrawn")).toHaveLength(1));
    expect(apply()).toBeUndefined();

    await wrapper.setProps({ picture: { id: 43, format: "png" } });
    await settle();
    expect(apply()).toBeDefined();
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
    // An ordinary picture keeps the plugin's default: the new result replaces the earlier ones.
    expect(request).not.toHaveProperty("replace");
  });
});

// A layer's settings save by themselves; the body freckles block.
describe("SkinDetailSection: settings and body freckles", () => {

  // Undo puts back what the layer held before the changes: the editor reports its first settings as saved.
  it("Undo puts a layer's settings back to what they were before the changes", async () => {
    skinApi.patchSkinLayer.mockResolvedValue(LAYERS[0]);
    // The server keeps what it is sent: a reload after a save shows the saved moles.
    let layers = LAYERS;
    skinApi.getSkinDetail.mockImplementation(async () => ({ limits: LIMITS, layers, sets: SETS }));
    skinApi.patchSkinLayer.mockImplementation(async (_cid, id, body) => {
      layers = layers.map((l) => (l.id === id ? { ...l, moles: body.moles } : l));
      return layers.find((l) => l.id === id);
    });
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-edit-7"]').trigger("click");
    await settle();
    wrapper.findComponent(SkinDetailLayerEditor).vm.$emit("draft", { moles: [{ u: 1, v: 2, d_mm: 3 }] });
    await new Promise((r) => setTimeout(r, 600));
    await settle();
    expect(skinApi.patchSkinLayer).toHaveBeenLastCalledWith(3, 7, { moles: [{ u: 1, v: 2, d_mm: 3 }] });

    await wrapper.get('[data-testid="skin-detail-settings-undo-7"]').trigger("click");
    await settle();
    expect(skinApi.patchSkinLayer).toHaveBeenLastCalledWith(3, 7, { moles: [{ u: 1, v: 2, d_mm: 2 }] });
  });

  // Closing the pane is the way out of a change that has not paused yet: it is saved, not thrown away.
  it("closing the pane saves a pending change at once", async () => {
    skinApi.patchSkinLayer.mockResolvedValue(LAYERS[0]);
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-edit-7"]').trigger("click");
    await settle();
    wrapper.findComponent(SkinDetailLayerEditor).vm.$emit("draft", { moles: [{ u: 1, v: 2, d_mm: 3 }] });
    await wrapper.get('[data-testid="skin-detail-edit-7"]').trigger("click");
    await settle();
    expect(wrapper.find('[data-testid="skin-layer-editor"]').exists()).toBe(false);
    expect(skinApi.patchSkinLayer).toHaveBeenCalledWith(3, 7, { moles: [{ u: 1, v: 2, d_mm: 3 }] });
  });

  // A save that fails while the pane is open says so in the pane's own line.
  it("a failed settings save shows in the open pane", async () => {
    skinApi.patchSkinLayer.mockRejectedValue(new Error("server said no"));
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-edit-7"]').trigger("click");
    await settle();
    const editorComp = wrapper.findComponent(SkinDetailLayerEditor);
    editorComp.vm.$emit("draft", { moles: [{ u: 1, v: 2, d_mm: 3 }] });
    await new Promise((r) => setTimeout(r, 600));
    await settle();
    expect(wrapper.findComponent(SkinDetailLayerEditor).props("saveError")).not.toBe("");
    expect(wrapper.find('[data-testid="skin-layer-editor"] [role="alert"]').exists()).toBe(true);
  });

  it("the body block offers a new freckle layer when the person has none", async () => {
    skinApi.getSkinDetail.mockResolvedValue({ limits: LIMITS, layers: LAYERS.slice(0, 2), sets: [SETS[0]] });
    const wrapper = mountSection({ paint: fakePaint() });
    await settle();
    expect(wrapper.get('[data-testid="skin-body"]').text()).toContain("has none yet");
    expect(wrapper.find('[data-testid="skin-body-fill"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="skin-body-new-layer"]').exists()).toBe(true);
  });

  // The body is off until something is marked; it can only be switched on with a Mark.
  it("the body switch is disabled until the Mark where tools has a selection", async () => {
    const wrapper = mountSection({ paint: fakePaint() });
    await settle();
    expect(wrapper.get('[data-testid="skin-body-fill"]').attributes("disabled")).toBeDefined();
    expect(wrapper.get('[data-testid="skin-body-hint"]').text()).toBe("Mark an area above first.");
  });

  // Fill saves the Mark as the body's area, on the freckle look, and starts editing it.
  it("Fill the selection with freckles saves the Mark as the area, on the freckle look", async () => {
    const paint = fakePaint(DOC);
    const wrapper = mountSection({ paint });
    await settle();
    const fill = wrapper.get('[data-testid="skin-body-fill"]');
    expect(fill.attributes("disabled")).toBeUndefined();
    await fill.trigger("click");
    await settle();
    expect(skinApi.putSkinPaint).toHaveBeenCalledWith(42, 3, { layer_id: 9, selection: DOC, hidden: false });
    expect(wrapper.get('[data-testid="skin-body-look"]').text()).toContain("Freckles · light");
  });

  // While editing, a change to the Mark is the area, saved after a short pause.
  it("a change to the Mark while editing saves the new area after a pause", async () => {
    const paint = fakePaint(DOC);
    const wrapper = mountSection({ paint });
    await settle();
    await wrapper.get('[data-testid="skin-body-fill"]').trigger("click");
    await settle();
    skinApi.putSkinPaint.mockClear();
    paint.selection.value = DOC2;
    await new Promise((r) => setTimeout(r, 450));
    await settle();
    expect(skinApi.putSkinPaint).toHaveBeenCalledTimes(1);
    expect(skinApi.putSkinPaint).toHaveBeenLastCalledWith(42, 3, { layer_id: 9, selection: DOC2, hidden: false });
  });

  // The eye hides the area and shows it again; Edit area puts the saved area back into the Mark.
  it("the eye hides the saved area and shows it again, and Edit area loads it into the Mark", async () => {
    skinApi.getSkinPaint.mockResolvedValue([{ character_id: 3, layer_id: 9, selection: DOC, hidden: false }]);
    const paint = fakePaint();
    const wrapper = mountSection({ paint });
    await settle();
    expect(wrapper.get('[data-testid="skin-body-area-text"]').text()).toBe("1 area");
    // The eye draws the state, as a layer row's does: open while the freckles show.
    const eye = wrapper.get('[data-testid="skin-body-eye"]');
    expect(eye.text()).toBe("mdi-eye-outline");
    await eye.trigger("click");
    await settle();
    expect(skinApi.putSkinPaint).toHaveBeenLastCalledWith(42, 3, { layer_id: 9, selection: DOC, hidden: true });
    expect(eye.text()).toBe("mdi-eye-off-outline");
    expect(wrapper.get('[data-testid="skin-body-area-text"]').text()).toBe("1 area · hidden");
    await eye.trigger("click");
    await settle();
    expect(skinApi.putSkinPaint).toHaveBeenLastCalledWith(42, 3, { layer_id: 9, selection: DOC, hidden: false });

    await wrapper.get('[data-testid="skin-body-edit-area"]').trigger("click");
    expect(paint.loadSelection).toHaveBeenCalledWith(DOC);
  });

  // Opening a result draws nothing: loading its layers is not a change the user made.
  it("opening a result makes no redraw and no save", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, hidden: ["8"] } },
    });
    mountSection();
    await settle();
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(skinApi.redrawSkinDetail).not.toHaveBeenCalled();
    expect(skinApi.putSkinPaint).not.toHaveBeenCalled();
  });

  // The area being edited is saved before the picture is left: the pause has not ended yet.
  it("a picture switch saves the area being edited before it leaves the picture", async () => {
    skinApi.getSkinPaint.mockResolvedValue([{ character_id: 3, layer_id: 9, selection: DOC, hidden: false }]);
    const paint = fakePaint(DOC);
    const wrapper = mountSection({ paint });
    await settle();
    await wrapper.get('[data-testid="skin-body-edit-area"]').trigger("click");
    paint.selection.value = DOC2;
    await settle();
    expect(skinApi.putSkinPaint).not.toHaveBeenCalled();
    await wrapper.setProps({ picture: { id: 43, format: "jpg" } });
    await settle();
    expect(skinApi.putSkinPaint).toHaveBeenCalledWith(42, 3, { layer_id: 9, selection: DOC2, hidden: false });
  });

  // A redraw's answer is the result's spec from then on: the people it sent are what the result now holds.
  it("a redraw tells the lightbox the people it sent, and that is what the next redraw starts from", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, hidden: ["8"] } },
    });
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-eye-7"]').trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(wrapper.emitted("redrawn")[0][0]).toEqual({ pictureId: 42, people: {} });
    await wrapper.get('[data-testid="skin-detail-eye-7"]').trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(wrapper.emitted("redrawn")[1][0]).toEqual({
      pictureId: 42,
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, hidden: ["8"] } },
    });
  });

  // One redraw at a time; a spec made while one is in flight waits, and only the newest of those runs next.
  it("redraws run one at a time, and only the newest spec runs after the one in flight", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } } },
    });
    let release;
    skinApi.redrawSkinDetail.mockImplementationOnce(() => new Promise((r) => (release = r)));
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-eye-7"]').trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(skinApi.redrawSkinDetail).toHaveBeenCalledTimes(1);
    await wrapper.get('[data-testid="skin-detail-eye-8"]').trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    await wrapper.get('[data-testid="skin-detail-eye-7"]').trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    // The first is still out: nothing else has been sent.
    expect(skinApi.redrawSkinDetail).toHaveBeenCalledTimes(1);
    release({ picture_id: 42, drawn: 0, skipped: 0 });
    await settle();
    expect(skinApi.redrawSkinDetail).toHaveBeenCalledTimes(2);
    expect(skinApi.redrawSkinDetail.mock.calls[1][1]).toEqual({
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, hidden: ["8"] },
    });
  });

  // A failed redraw is logged with the picture it was for, not dropped.
  it("a failed redraw is logged with its picture", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } } },
    });
    skinApi.redrawSkinDetail.mockRejectedValueOnce(new Error("no"));
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-eye-7"]').trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(log).toHaveBeenCalledWith("Couldn't redraw skin detail on picture 42", expect.any(Error));
    log.mockRestore();
  });

  // A redraw asked for just before the section goes is sent when it goes, not dropped.
  it("a redraw still in its pause is sent when the section is unmounted", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } } },
    });
    const wrapper = mountSection();
    await settle();
    await wrapper.get('[data-testid="skin-detail-eye-7"]').trigger("click");
    expect(skinApi.redrawSkinDetail).not.toHaveBeenCalled();
    mounted.splice(mounted.indexOf(wrapper), 1);
    wrapper.unmount();
    await settle();
    expect(skinApi.redrawSkinDetail).toHaveBeenCalledWith(42, {
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, hidden: ["7"] },
    });
  });

  // A redraw's answer becomes the result's spec: a person switched away and back reads the area as it now is.
  it("after a redraw, switching person and back keeps the result's area hidden", async () => {
    picturesApi.listPictureFaces.mockResolvedValue([{ character_id: 3 }, { character_id: 4 }]);
    // A fresh reading each time, as the server gives: a switch of person must reload the sets.
    skinApi.getSkinDetail.mockImplementation(async () => ({ limits: LIMITS, layers: LAYERS, sets: JSON.parse(JSON.stringify(SETS)) }));
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, paint: { layer_id: 9, selection: DOC } } },
    });
    const wrapper = mountSection({ paint: fakePaint() });
    await settle();
    await wrapper.get('[data-testid="skin-body-eye"]').trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    wrapper.vm.onPersonPick(4);
    await settle();
    wrapper.vm.onPersonPick(3);
    await settle();
    expect(wrapper.get('[data-testid="skin-body-eye"]').attributes("aria-pressed")).toBe("true");
  });

  describe("a result with two people on it", () => {
    const DRAWN = { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } };
    const pause = async () => {
      await new Promise((r) => setTimeout(r, 300));
      await settle();
    };
    beforeEach(() => {
      picturesApi.listPictureFaces.mockResolvedValue([{ character_id: 3 }, { character_id: 4 }]);
      skinApi.getSkinDetail.mockImplementation(async () => ({ limits: LIMITS, layers: LAYERS, sets: JSON.parse(JSON.stringify(SETS)) }));
    });

    // Looking at someone is not a change, and coming back shows the eyes as the result was drawn.
    it("switching person and back redraws nothing and keeps the hidden layer hidden", async () => {
      skinApi.getSkinDetailOriginal.mockResolvedValue({ original_id: 41, format: "png", people: { 3: { ...DRAWN, hidden: ["8"] } } });
      const wrapper = mountSection();
      await settle();
      wrapper.vm.onPersonPick(4);
      await pause();
      wrapper.vm.onPersonPick(3);
      await pause();
      expect(wrapper.get('[data-testid="skin-detail-eye-8"]').attributes("aria-pressed")).toBe("true");
      expect(skinApi.redrawSkinDetail).not.toHaveBeenCalled();
    });

    it("a change still being drawn is kept by a change to the other person", async () => {
      skinApi.getSkinDetailOriginal.mockResolvedValue({ original_id: 41, format: "png", people: { 3: DRAWN } });
      let release;
      skinApi.redrawSkinDetail.mockImplementationOnce(() => new Promise((r) => (release = r)));
      const wrapper = mountSection();
      await settle();
      await wrapper.get('[data-testid="skin-detail-eye-7"]').trigger("click");
      await pause();
      wrapper.vm.onPersonPick(4);
      await settle();
      await wrapper.get('[data-testid="skin-detail-eye-8"]').trigger("click");
      await pause();
      release({ picture_id: 42, drawn: 0, skipped: 0 });
      await settle();
      expect(skinApi.redrawSkinDetail).toHaveBeenCalledTimes(2);
      const [, people] = skinApi.redrawSkinDetail.mock.calls[1];
      expect(people[3]).toEqual({ ...DRAWN, hidden: ["7"] });
      expect(people[4].hidden).toEqual(["8"]);
    });

    it("a change made just before switching person is drawn, for the person it was made on", async () => {
      skinApi.getSkinDetailOriginal.mockResolvedValue({ original_id: 41, format: "png", people: { 3: DRAWN } });
      const wrapper = mountSection();
      await settle();
      await wrapper.get('[data-testid="skin-detail-eye-7"]').trigger("click");
      wrapper.vm.onPersonPick(4);
      await pause();
      expect(skinApi.redrawSkinDetail.mock.calls).toEqual([[42, { 3: { ...DRAWN, hidden: ["7"] } }]]);
    });

    it("a change on an ordinary picture does not redraw the result opened next", async () => {
      skinApi.getSkinDetailOriginal.mockImplementation(async (id) =>
        id === 43 ? { original_id: 41, format: "png", people: { 3: { ...DRAWN, hidden: ["8"] } } } : { original_id: null, format: null },
      );
      const wrapper = mountSection();
      await settle();
      await wrapper.get('[data-testid="skin-detail-eye-7"]').trigger("click");
      await wrapper.setProps({ picture: { id: 43, format: "png" } });
      await pause();
      expect(wrapper.get('[data-testid="skin-detail-eye-8"]').attributes("aria-pressed")).toBe("true");
      expect(skinApi.redrawSkinDetail).not.toHaveBeenCalled();
    });
  });

  // On a result, Fill saves the area to the original, and the result is drawn again with it.
  it("on a result, Fill saves the area to the original and redraws the result with it", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } } },
    });
    const wrapper = mountSection({ paint: fakePaint(DOC) });
    await settle();
    await wrapper.get('[data-testid="skin-body-fill"]').trigger("click");
    await settle();
    expect(skinApi.putSkinPaint).toHaveBeenCalledWith(41, 3, { layer_id: 9, selection: DOC, hidden: false });
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(skinApi.redrawSkinDetail).toHaveBeenLastCalledWith(42, {
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, paint: { layer_id: 9, selection: DOC, hidden: false } },
    });
  });

  // On a result the area's eye is the result's own: it is sent hidden, and nothing is saved to the original.
  it("on a result, the eye hides the area in the redraw and saves nothing", async () => {
    skinApi.getSkinDetailOriginal.mockResolvedValue({
      original_id: 41,
      format: "png",
      people: { 3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, paint: { layer_id: 9, selection: DOC } } },
    });
    const wrapper = mountSection({ paint: fakePaint() });
    await settle();
    await wrapper.get('[data-testid="skin-body-eye"]').trigger("click");
    await new Promise((r) => setTimeout(r, 300));
    await settle();
    expect(skinApi.putSkinPaint).not.toHaveBeenCalled();
    expect(skinApi.redrawSkinDetail).toHaveBeenLastCalledWith(42, {
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 }, paint: { layer_id: 9, selection: DOC, hidden: true } },
    });
  });

  // The area is the user's: a Mark made under Change, or a Mark cleared, never writes or deletes it.
  it("a Change selection and a cleared Mark leave the saved area untouched", async () => {
    skinApi.getSkinPaint.mockResolvedValue([{ character_id: 3, layer_id: 9, selection: DOC, hidden: false }]);
    const paint = fakePaint(DOC);
    const wrapper = mountSection({ paint });
    await settle();
    paint.selection.value = DOC2;
    await new Promise((r) => setTimeout(r, 450));
    await settle();
    paint.hasSelection.value = false;
    paint.selection.value = { version: 1, steps: [], refine: { grow: 0, feather: 0, fill_holes: 0 } };
    await new Promise((r) => setTimeout(r, 450));
    await settle();
    expect(skinApi.putSkinPaint).not.toHaveBeenCalled();
    expect(skinApi.deleteSkinPaint).not.toHaveBeenCalled();
    expect(wrapper.get('[data-testid="skin-body-area-text"]').text()).toBe("1 area");
  });

  // Editing ends at Done: what was saved stays, and later marks save nothing.
  it("Done keeps what was saved, and marks after it save nothing", async () => {
    skinApi.getSkinPaint.mockResolvedValue([{ character_id: 3, layer_id: 9, selection: DOC, hidden: false }]);
    const paint = fakePaint(DOC);
    const wrapper = mountSection({ paint });
    await settle();
    await wrapper.get('[data-testid="skin-body-edit-area"]').trigger("click");
    paint.selection.value = DOC2;
    await new Promise((r) => setTimeout(r, 450));
    await settle();
    expect(skinApi.putSkinPaint).toHaveBeenLastCalledWith(42, 3, { layer_id: 9, selection: DOC2, hidden: false });
    skinApi.putSkinPaint.mockClear();
    await wrapper.get('[data-testid="skin-body-done"]').trigger("click");
    paint.selection.value = DOC;
    await new Promise((r) => setTimeout(r, 450));
    await settle();
    expect(skinApi.putSkinPaint).not.toHaveBeenCalled();
    expect(wrapper.find('[data-testid="skin-body-done"]').exists()).toBe(false);
  });

  // Delete… names what goes and asks first; only a yes deletes the area.
  it("Delete… asks first, and only a yes deletes the area from this picture", async () => {
    skinApi.getSkinPaint.mockResolvedValue([{ character_id: 3, layer_id: 9, selection: DOC, hidden: false }]);
    const ask = vi.spyOn(window, "confirm").mockReturnValue(false);
    const wrapper = mountSection({ paint: fakePaint() });
    await settle();
    await wrapper.get('[data-testid="skin-body-delete"]').trigger("click");
    await settle();
    expect(ask).toHaveBeenCalledTimes(1);
    expect(skinApi.deleteSkinPaint).not.toHaveBeenCalled();
    ask.mockReturnValue(true);
    await wrapper.get('[data-testid="skin-body-delete"]').trigger("click");
    await settle();
    expect(skinApi.deleteSkinPaint).toHaveBeenCalledWith(42, 3);
    ask.mockRestore();
  });

  // Another picture of the person: the body says it is empty in one line; why is in the "?" beside its heading.
  it("a picture with no body area for the person says so, and the ? says why", async () => {
    skinApi.getSkinPaint.mockResolvedValue([]);
    const wrapper = mountSection({ paint: fakePaint(DOC) });
    await settle();
    expect(wrapper.get('[data-testid="skin-body-hint"]').text()).toBe("No body freckles on this picture.");
    expect(helpText(wrapper)).toBe(
      "Body freckles copy The Botanist's face freckles. " +
        "They stay on this picture: the body has no landmarks to carry them to another one.",
    );
    expect(wrapper.get('[data-testid="skin-body-fill"]').text()).toContain("Fill the selection with freckles");
  });

  // A face named while the body area is being edited reads the people again, and the edit is kept and saved.
  it("a face change keeps the body area being edited", async () => {
    skinApi.getSkinPaint.mockResolvedValue([]);
    const paint = fakePaint(DOC);
    const wrapper = mountSection({ paint, facesKey: "1:3" });
    await settle();
    await wrapper.get('[data-testid="skin-body-fill"]').trigger("click");
    await settle();
    expect(wrapper.vm.$.setupState.editingArea).toBe(true);
    skinApi.putSkinPaint.mockClear();
    paint.selection.value = DOC2; // not saved yet: it waits for the pause

    const reads = picturesApi.listPictureFaces.mock.calls.length;
    await wrapper.setProps({ facesKey: "1:3,2:" });
    await settle();
    expect(picturesApi.listPictureFaces.mock.calls.length).toBe(reads + 1);
    expect(skinApi.getSkinPaint).toHaveBeenCalledTimes(1);
    expect(wrapper.vm.$.setupState.editingArea).toBe(true);
    expect(wrapper.vm.$.setupState.body.selection).toEqual(DOC2);
    await vi.waitFor(() => expect(skinApi.putSkinPaint).toHaveBeenCalledTimes(1));
    expect(skinApi.putSkinPaint).toHaveBeenLastCalledWith(42, 3, { layer_id: 9, selection: DOC2, hidden: false });
  });

  // No face on the picture: the section says so, and Body is not offered.
  it("a picture with no face says that Skin detail needs one", async () => {
    picturesApi.listPictureFaces.mockResolvedValue([]);
    const wrapper = mountSection();
    await settle();
    expect(wrapper.get('[data-testid="skin-detail-no-person"]').text()).toContain("No face was found on this picture.");
    expect(wrapper.find('[data-testid="skin-body"]').exists()).toBe(false);
  });

  // Two people on the picture: Body names whose look it uses, and warns about the other person's skin.
  it("with several people, Body names whose look it uses and warns about the other skin", async () => {
    picturesApi.listPictureFaces.mockResolvedValue([{ character_id: 3 }, { character_id: 4 }]);
    const wrapper = mountSection({ paint: fakePaint() });
    await settle();
    expect(wrapper.get('[data-testid="skin-body-several"]').text()).toBe("Mark only The Botanist's body.");
    expect(helpText(wrapper)).toContain("copy The Botanist's face freckles");
    expect(helpText(wrapper)).toContain("another person's skin may match too.");
  });

  // The look's numbers are for reference: folded away until asked for, with Change… beside them.
  it("the body's look is folded until opened, and Change… in it opens the freckle layer's editor", async () => {
    skinApi.getSkinDetail.mockResolvedValue({ limits: LIMITS, layers: LAYERS, sets: [SETS[1]] });
    const wrapper = mountSection({ paint: fakePaint() });
    await settle();
    const look = wrapper.get('[data-testid="skin-body-look"]');
    expect(look.element.tagName).toBe("DETAILS");
    expect(look.element.open).toBe(false);
    expect(look.get("summary").text()).not.toContain("Amount");
    expect(look.get("dl").text()).toContain("Amount");
    await look.get('[data-testid="skin-body-change-look"]').trigger("click");
    await settle();
    expect(wrapper.findComponent(SkinDetailLayerEditor).props("layer").id).toBe(9);
  });

  // Apply stays on screen: the panel's foot is outside its scroll area, and the section draws Apply there.
  it("Apply is drawn in the panel's foot once there is one, and still applies from there", async () => {
    const foot = document.body.appendChild(document.createElement("div"));
    const wrapper = mountSection({ paint: fakePaint() });
    await settle();
    const inSection = () => wrapper.element.querySelector('[data-testid="skin-detail-apply"]');
    expect(inSection()).not.toBe(null);
    await wrapper.setProps({ foot });
    expect(inSection()).toBe(null);
    foot.querySelector('[data-testid="skin-detail-apply"]').click();
    await settle();
    expect(wrapper.emitted("run-plugin")).toHaveLength(1);
    wrapper.unmount();
    expect(foot.childElementCount).toBe(0);
  });

  // The preview and Apply carry the body fill; a hidden one is sent with hidden: true.
  it("buildPeople carries the body area only while the body is on", async () => {
    skinApi.getSkinPaint.mockResolvedValue([{ character_id: 3, layer_id: 9, selection: DOC, hidden: false }]);
    const shown = mountSection({ paint: fakePaint() });
    await settle();
    expect((await shown.vm.buildPeople())["3"].paint).toEqual({ layer_id: 9, selection: DOC, hidden: false });

    skinApi.getSkinPaint.mockResolvedValue([{ character_id: 3, layer_id: 9, selection: DOC, hidden: true }]);
    const hidden = mountSection({ paint: fakePaint() });
    await settle();
    // Hidden is sent, not dropped: the server keeps the area and draws nothing from it.
    expect((await hidden.vm.buildPeople())["3"].paint).toEqual({ layer_id: 9, selection: DOC, hidden: true });
  });
});

