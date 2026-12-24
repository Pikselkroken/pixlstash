// Caption files - the dialog off the active library's overflow menu.

import { describe, it, expect, vi, beforeEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

import { useLibrariesStore } from "../../stores/useLibrariesStore";

vi.mock("vuetify/components", () => ({
  VCheckbox: {
    props: { modelValue: Boolean, disabled: Boolean, label: String },
    emits: ["update:modelValue"],
    template:
      '<label><input type="checkbox" :checked="modelValue" :disabled="disabled" @change="$emit(\'update:modelValue\', $event.target.checked)" />{{ label }}</label>',
  },
  VIcon: { template: "<i><slot /></i>" },
}));

const getCaptionSettings = vi.fn();
const setCaptionSettings = vi.fn();
vi.mock("../../api/serverConfig", () => ({
  getCaptionSettings: (...a) => getCaptionSettings(...a),
  setCaptionSettings: (...a) => setCaptionSettings(...a),
}));

import LibraryCaptionsDialog from "./LibraryCaptionsDialog.vue";

// The field whose caption reads `label` (AppInput puts the label above the box).
function field(wrapper, label) {
  const box = wrapper
    .findAll("label.app-input")
    .find((el) => el.find(".field-label").text() === label);
  return box ? box.find("input") : wrapper.find("input.no-such-field");
}

// The checkbox whose label reads `label`.
function box(wrapper, label) {
  const found = wrapper.findAll("label").find((el) => el.text() === label);
  return found ? found.find("input[type=checkbox]") : wrapper.find("input.no-such-box");
}

const TAGGER_LABEL = "Also run the tagger on pictures that have a tags file";

const STORED = {
  sync_tags: true,
  sync_descriptions: false,
  tagger_adds_to_captions: false,
  tags_suffix: ".txt",
  description_suffix: null,
  default_tags_suffix: "_tags.txt",
  default_description_suffix: "_description.txt",
};

const AppDialogStub = {
  props: ["open", "title"],
  template:
    "<div v-if='open'><h2>{{ title }}</h2><slot /><footer><slot name='footer' /></footer></div>",
};
const AppButtonStub = {
  props: ["disabled", "loading"],
  emits: ["click"],
  template:
    '<button :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>',
};

function mountDialog({ canManage = true } = {}) {
  const store = useLibrariesStore();
  store.canManage = canManage;
  store.hasLoadedSuccessfully = true;
  return mount(LibraryCaptionsDialog, {
    props: { open: true },
    global: { stubs: { AppDialog: AppDialogStub, AppButton: AppButtonStub } },
  });
}

const saveButton = (w) => w.findAll("button").find((b) => b.text() === "Save");

describe("LibraryCaptionsDialog", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    getCaptionSettings.mockReset().mockResolvedValue(STORED);
    setCaptionSettings.mockReset().mockResolvedValue(STORED);
  });

  it("loads the stored settings into the form", async () => {
    const wrapper = mountDialog();
    await flushPromises();

    expect(box(wrapper, "Sync tags").element.checked).toBe(true);
    expect(box(wrapper, "Sync descriptions").element.checked).toBe(false);
    expect(box(wrapper, TAGGER_LABEL).element.checked).toBe(false);
    expect(field(wrapper, "Suffix for new tags files").element.value).toBe(".txt");
    expect(field(wrapper, "Suffix for new description files").exists()).toBe(false);
    expect(wrapper.text()).toContain("image.txt");
    expect(saveButton(wrapper).attributes("disabled")).toBeUndefined();
  });

  it("saves all five fields and closes", async () => {
    const wrapper = mountDialog();
    await flushPromises();
    await box(wrapper, "Sync descriptions").setValue(true);
    await box(wrapper, TAGGER_LABEL).setValue(true);
    await field(wrapper, "Suffix for new description files").setValue(" _caption.txt ");
    await saveButton(wrapper).trigger("click");
    await flushPromises();

    expect(setCaptionSettings).toHaveBeenCalledWith({
      syncTags: true,
      syncDescriptions: true,
      taggerAddsToCaptions: true,
      tagsSuffix: ".txt",
      descriptionSuffix: "_caption.txt",
    });
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("offers the tagger switch only while tags files are read", async () => {
    getCaptionSettings.mockResolvedValue({ ...STORED, tagger_adds_to_captions: true });
    const wrapper = mountDialog();
    await flushPromises();
    expect(box(wrapper, TAGGER_LABEL).element.checked).toBe(true);

    await box(wrapper, "Sync tags").setValue(false);
    expect(box(wrapper, TAGGER_LABEL).exists()).toBe(false);
    expect(wrapper.text()).toContain("not read when pictures are imported");
  });

  it("shows a refused save and stays open", async () => {
    setCaptionSettings.mockRejectedValue({
      response: { status: 400, data: { detail: "Tags and descriptions cannot share a suffix" } },
    });
    const wrapper = mountDialog();
    await flushPromises();
    await saveButton(wrapper).trigger("click");
    await flushPromises();

    expect(wrapper.find("[role=alert]").text()).toContain("cannot share a suffix");
    expect(wrapper.emitted("close")).toBeUndefined();
  });

  it("shows the locality sentence and no Save to a remote owner", async () => {
    getCaptionSettings.mockRejectedValue({ response: { status: 403 } });
    const wrapper = mountDialog();
    await flushPromises();

    expect(wrapper.text()).toContain("only be set up on the machine running PixlStash");
    expect(saveButton(wrapper)).toBeUndefined();
    expect(wrapper.find("input[type=checkbox]").exists()).toBe(false);
  });
});
