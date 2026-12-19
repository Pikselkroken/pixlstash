import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { flushPromises, mount } from "@vue/test-utils";

const config = vi.hoisted(() => ({ patchUserConfig: vi.fn() }));
vi.mock("../../api/config", () => config);

vi.mock("../../api/folders", () => ({
  browseFilesystem: vi.fn().mockResolvedValue({ path: "/home/me", entries: [] }),
  createFilesystemFolder: vi.fn(),
}));

import TbExportPanel from "./TbExportPanel.vue";
import FolderBrowser from "../editors/FolderBrowser.vue";
import { browseFilesystem } from "../../api/folders";
import { useExportStore } from "../../stores/useExportStore";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";

function mountPanel() {
  return mount(TbExportPanel, {
    attachTo: document.body,
    global: {
      stubs: {
        "v-icon": true,
        "v-checkbox": true,
        "v-switch": {
          props: ["modelValue"],
          emits: ["update:modelValue"],
          template:
            '<input type="checkbox" :checked="modelValue" @change="$emit(\'update:modelValue\', $event.target.checked)" />',
        },
        Tooltip: true,
        // The picker's chrome is Vuetify's VDialog, which needs an installed
        // Vuetify; the test is about the panel's wiring, not the dialog.
        AppDialog: { template: '<div><slot /><slot name="footer" /></div>' },
      },
    },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  browseFilesystem.mockClear();
});

afterEach(() => {
  document.body.innerHTML = "";
});

describe("TbExportPanel export-to-folder (#291)", () => {
  it("opens the folder picker without emitting confirm-export", async () => {
    const wrapper = mountPanel();

    await wrapper.get(".tb-export-folder-btn").trigger("click");
    await flushPromises();

    expect(wrapper.findComponent(FolderBrowser).props("open")).toBe(true);
    expect(browseFilesystem).toHaveBeenCalled();
    expect(wrapper.emitted("confirm-export")).toBeUndefined();

    wrapper.unmount();
  });

  it("emits confirm-export-folder with the chosen path and closes both menus", async () => {
    const exportStore = useExportStore();
    exportStore.exportMenuOpen = true;
    const wrapper = mountPanel();

    await wrapper.get(".tb-export-folder-btn").trigger("click");
    await flushPromises();

    await wrapper
      .findComponent(FolderBrowser)
      .vm.$emit("select", "/home/me/exports");
    await flushPromises();

    expect(wrapper.emitted("confirm-export-folder")).toEqual([
      ["/home/me/exports"],
    ]);
    expect(wrapper.findComponent(FolderBrowser).props("open")).toBe(false);
    expect(exportStore.exportMenuOpen).toBe(false);

    wrapper.unmount();
  });

  it("the plain Export button still emits confirm-export, not confirm-export-folder", async () => {
    const wrapper = mountPanel();

    await wrapper.get(".app-btn--primary").trigger("click");
    await flushPromises();

    expect(wrapper.emitted("confirm-export")).toHaveLength(1);
    expect(wrapper.emitted("confirm-export-folder")).toBeUndefined();

    wrapper.unmount();
  });
});

describe("TbExportPanel keep the workflow (#2417)", () => {
  it("starts from the remembered setting and writes it back", async () => {
    config.patchUserConfig.mockResolvedValue({});
    const prefs = useUserPrefsStore();
    prefs.keepWorkflowOnExport = true;
    const wrapper = mountPanel();
    const toggle = wrapper.get(".tb-export-keep-workflow");

    expect(toggle.element.checked).toBe(true);
    await toggle.setValue(false);
    await flushPromises();

    expect(config.patchUserConfig).toHaveBeenCalledWith({
      keep_workflow_on_export: false,
    });
    expect(prefs.keepWorkflowOnExport).toBe(false);
    wrapper.unmount();
  });
});

describe("TbExportPanel whole stacks", () => {
  it("counts stack covers until whole stacks is on", async () => {
    const exportStore = useExportStore();
    exportStore.exportTotalCount = { covers: 3, all: 7 };
    const wrapper = mountPanel();
    const toggle = wrapper.get(".tb-export-whole-stacks");

    expect(toggle.element.checked).toBe(false);
    expect(wrapper.get(".tbm-title").text()).toContain("3");
    await toggle.setValue(true);
    await flushPromises();

    expect(exportStore.exportIncludeStackMembers).toBe(true);
    expect(wrapper.get(".tbm-title").text()).toContain("7");
    wrapper.unmount();
  });

  it("counts the selection, not the view, when there is one", () => {
    const exportStore = useExportStore();
    exportStore.exportTotalCount = { covers: 3, all: 7 };
    exportStore.exportSelectedCount = { covers: 1, all: 4 };
    expect(exportStore.exportCount).toBe(1);
    exportStore.exportIncludeStackMembers = true;
    expect(exportStore.exportCount).toBe(4);
  });
});

describe("TbExportPanel face crops", () => {
  // A face crops export writes the cropped faces alone, so the options it
  // ignores read as off and cannot be changed, and Full images gets the
  // person's own choices back.
  it("turns off what face crops ignore and gives Full images its choices back", async () => {
    const exportStore = useExportStore();
    const prefs = useUserPrefsStore();
    exportStore.exportCaptionMode = "tags";
    exportStore.exportTagFormat = "underscores";
    exportStore.exportBboxMode = "coco-json";
    exportStore.exportIncludeCharacterName = true;
    exportStore.exportUseOriginalFileNames = true;
    prefs.keepWorkflowOnExport = true;
    const wrapper = mountPanel();
    const selects = () => wrapper.findAll("select.tbm-select");
    const switches = () => wrapper.findAll(".tb-export-switches input");
    // Export type, Captions, Resolution, Bounding boxes, then Tag format.
    const [type] = selects();

    await type.setValue("face");
    const [, captions, resolution, boxes] = selects();
    expect(selects()).toHaveLength(4);
    expect(captions.element.value).toBe("none");
    expect(captions.element.disabled).toBe(true);
    expect(boxes.element.value).toBe("none");
    expect(boxes.element.disabled).toBe(true);
    expect(resolution.element.disabled).toBe(false);
    const [name, original, stacks, workflow] = switches();
    expect(name.element.checked).toBe(false);
    expect(name.attributes("disabled")).toBeDefined();
    expect(original.element.checked).toBe(false);
    expect(original.attributes("disabled")).toBeDefined();
    expect(stacks.attributes("disabled")).toBeUndefined();
    expect(workflow.element.checked).toBe(false);
    expect(workflow.attributes("disabled")).toBeDefined();
    expect(wrapper.text()).toContain("Face crops save only the cropped faces.");

    await type.setValue("full");
    const [, captionsBack, , boxesBack, tagFormat] = selects();
    expect(captionsBack.element.value).toBe("tags");
    expect(captionsBack.element.disabled).toBe(false);
    expect(boxesBack.element.value).toBe("coco-json");
    expect(tagFormat.element.value).toBe("underscores");
    const [nameBack, originalBack, , workflowBack] = switches();
    expect(nameBack.element.checked).toBe(true);
    expect(nameBack.attributes("disabled")).toBeUndefined();
    expect(originalBack.element.checked).toBe(true);
    expect(workflowBack.element.checked).toBe(true);
    expect(exportStore.exportCaptionMode).toBe("tags");
    expect(exportStore.exportIncludeCharacterName).toBe(true);
    expect(wrapper.text()).not.toContain("Face crops save only");
    wrapper.unmount();
  });
});
