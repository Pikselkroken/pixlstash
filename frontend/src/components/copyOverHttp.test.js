// Every button that copies text, on a page served over plain HTTP: the browser
// gives such a page no `navigator.clipboard` at all, and only the browser's own
// copy command (`document.execCommand("copy")`) can still reach the clipboard.
//
// Two things hold for each: the text gets there, and a copy that did not happen
// is said and never reported as done.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { ref } from "vue";

const readOnly = ref(false);
vi.mock("../utils/apiClient", async (importOriginal) => ({
  ...(await importOriginal()),
  get isReadOnly() {
    return readOnly;
  },
}));

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});
vi.mock("../api/config", () => ({ patchUserConfig: vi.fn(async () => ({})) }));
vi.mock("../api/users", async (importOriginal) => ({
  ...(await importOriginal()),
  createToken: vi.fn(async () => ({ token: "test-token" })),
}));
vi.mock("../api/telemetry", () => ({
  getInstallId: vi.fn(async () => ({ available: true, install_id: "fake-id" })),
  recreateInstallId: vi.fn(),
}));
// What the search field lists when it opens.
vi.mock("../api/tags", async (importOriginal) => ({
  ...(await importOriginal()),
  listTags: vi.fn(async () => []),
}));
vi.mock("../api/pictures", async (importOriginal) => ({
  ...(await importOriginal()),
  listComfyuiModels: vi.fn(async () => []),
  listComfyuiLoras: vi.fn(async () => []),
}));
vi.mock("../api/workflows", async (importOriginal) => ({
  ...(await importOriginal()),
  listWorkflowCards: vi.fn(async () => []),
}));

import ShareDialog from "./io/ShareDialog.vue";
import MissingSetSelectionBar from "./panels/MissingSetSelectionBar.vue";
import ModelsRailModel from "./panels/ModelsRailModel.vue";
import SearchTokenField from "./panels/SearchTokenField.vue";
import ShelfSelectionBar from "./panels/ShelfSelectionBar.vue";
import PrivacySection from "./settings/PrivacySection.vue";
import { useFilterStore } from "../stores/useFilterStore";
import { useModelShelfStore } from "../stores/useModelShelfStore";
import { useNoticeStore } from "../stores/useNoticeStore";
import { useTagClipboardStore } from "../stores/useTagClipboardStore";

const button = {
  emits: ["click"],
  template: "<button @click=\"$emit('click')\"><slot /></button>",
};
const menu = {
  template: '<div><slot name="activator" :props="{}" /><slot /></div>',
};
const stubs = {
  AppButton: button,
  AppDialog: { template: "<div><slot /><slot name='footer' /></div>" },
  AppInput: true,
  AddToEntityControl: true,
  Tooltip: true,
  "v-checkbox": true,
  "v-icon": true,
  "v-menu": menu,
};

let wrapper;
const show = (component, props = {}) => {
  wrapper = mount(component, { props, global: { stubs } });
  return wrapper;
};
const press = async (label) => {
  const found = wrapper
    .findAll("button")
    .find((b) => b.text().startsWith(label));
  await found.trigger("click");
  await flushPromises();
};
const model = (id) => ({
  id,
  sha256: String(id).repeat(64),
  file_kind: "adapter",
  kind: "lora",
  display_name: `Model ${id}`,
  filename: `m${id}.safetensors`,
  base_model: "SDXL 1.0",
  trigger_words: ["fg3"],
  locations: [{ state: "present", folder_id: 1, folder_path: "/m", relpath: "x" }],
  attachments: [],
});

/** Each place: how to press its copy, the text, and what it says either way. */
const PLACES = [
  {
    place: "the share dialog's link",
    async copy() {
      show(ShareDialog, {
        modelValue: true,
        resourceType: "picture",
        resourceId: 7,
        resourceFormat: "png",
        publicUrl: "https://example.com",
      });
      await press("Create link");
      await wrapper.find('[aria-label="Copy link"]').trigger("click");
      await flushPromises();
    },
    text: "https://example.com/share/test-token.png",
    copied: () => wrapper.find('[tooltip="Copied!"]').exists(),
    failure:
      "Couldn't copy the link. Select it and press Ctrl+C, or Command-C on a Mac.",
  },
  {
    place: "the tags of a picture",
    copy: () => useTagClipboardStore().copyTags(["rain", "umbrella"]),
    text: "rain, umbrella",
    copied: () => notices().includes("Copied 2 tags"),
    failure:
      "Couldn't copy 2 tags as text. Pasting onto pictures here still works.",
  },
  {
    place: "the tags of a picture, in a shared view",
    async copy() {
      readOnly.value = true;
      await useTagClipboardStore().copyTags(["rain", "umbrella"]);
    },
    text: "rain, umbrella",
    copied: () => notices().includes("Copied 2 tags"),
    failure: "Couldn't copy 2 tags.",
  },
  {
    place: "a tag in the search field",
    async copy() {
      useFilterStore().tagFilter = ["rain"];
      show(SearchTokenField);
      await wrapper.vm.focus();
      await flushPromises();
      await wrapper.find(".stf-token-body").trigger("click");
      await flushPromises();
    },
    text: "rain",
    copied: () => wrapper.find('[role="status"]').text() !== "",
    failure:
      "Couldn't copy 1 tag as text. Pasting onto pictures here still works.",
  },
  {
    place: "a model's trigger word",
    async copy() {
      show(ModelsRailModel, { row: model(1) });
      await wrapper.find('[data-testid="mrm-copy-trigger"]').trigger("click");
      await flushPromises();
    },
    text: "fg3",
    failure: "Couldn't copy the trigger word.",
  },
  {
    place: "the hashes of selected models",
    async copy() {
      const shelf = useModelShelfStore();
      shelf.setView({ groupBy: "none" });
      shelf.rows = [model(1), model(2)];
      shelf.toggleSelected(1);
      shelf.toggleSelected(2);
      show(ShelfSelectionBar);
      await press("Copy SHA-256");
    },
    text: `${"1".repeat(64)}\n${"2".repeat(64)}`,
    copied: () => notices().includes("Copied 2 SHA-256 hashes."),
    failure: "Couldn't copy 2 SHA-256 hashes.",
  },
  {
    place: "the names of missing models",
    async copy() {
      const shelf = useModelShelfStore();
      shelf.workflowSets = {
        combinations: ["a.sft", "b.sft"].map((name) => ({
          key: `+${name}`,
          models: [],
          missing: [{ name, workflow_ids: ["auto:a"] }],
          recipes: 1,
          history_runs: 0,
          picture_count: 1,
          covers: [],
        })),
        handMade: [],
      };
      shelf.selectAllMissing();
      show(MissingSetSelectionBar);
      await press("Copy filenames");
    },
    text: "a.sft\nb.sft",
    copied: () => notices().includes("Copied 2 filenames."),
    failure: "Couldn't copy 2 filenames.",
  },
  {
    place: "the install ID",
    async copy() {
      show(PrivacySection, { open: true });
      await flushPromises();
      await press("Copy");
    },
    text: "fake-id",
    copied: () => wrapper.findAll("button").some((b) => b.text() === "Copied"),
    failure: "Could not copy. Select the ID and copy it manually.",
    said: () => wrapper.find(".pv__error").text(),
  },
];

const notices = () => useNoticeStore().notices.map((n) => n.text);

/** The browser's copy command: it hands the page's listener a clipboard. */
let clipboardText;
function browserCopies() {
  document.execCommand = vi.fn(() => {
    const event = new Event("copy", { bubbles: true, cancelable: true });
    event.clipboardData = {
      setData: (_type, text) => {
        clipboardText = text;
      },
    };
    document.dispatchEvent(event);
    return true;
  });
}
function browserRefuses() {
  document.execCommand = vi.fn(() => false);
}

beforeEach(() => {
  setActivePinia(createPinia());
  localStorage.clear();
  readOnly.value = false;
  clipboardText = "what was there before";
  vi.stubGlobal("navigator", { clipboard: undefined, userAgent: "Linux" });
});

afterEach(() => {
  wrapper?.unmount();
  wrapper = null;
  delete document.execCommand;
  vi.unstubAllGlobals();
});

describe("copying on a page served over plain HTTP", () => {
  it.each(PLACES)("puts $place on the clipboard", async ({ copy, text, copied }) => {
    browserCopies();
    await copy();
    expect(clipboardText).toBe(text);
    if (copied) expect(copied()).toBe(true);
  });

  it.each(PLACES)(
    "says so when $place could not be copied",
    async ({ copy, copied, failure, said = notices }) => {
      browserRefuses();
      await copy();
      expect([said()].flat()).toEqual([failure]);
      if (copied) expect(copied()).toBe(false);
    },
  );
});
