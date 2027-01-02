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
import { sessionContext } from "../../utils/apiClient";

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
  sessionContext.value = null;
});

describe("TbExportPanel export-to-folder (#291)", () => {
  it("opens the folder picker without emitting confirm-export", async () => {
    const wrapper = mountPanel();
    const button = wrapper.get(".tb-export-folder-btn");

    expect(button.attributes("aria-disabled")).toBeUndefined();
    await button.trigger("click");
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

  // The server refuses this export to every token, so a guest met a folder
  // window with only an error in it.
  it("is switched off for a guest, and says why", async () => {
    sessionContext.value = { scope: "READ" };
    const wrapper = mountPanel();
    const button = wrapper.getComponent(".tb-export-folder-btn");

    expect(button.attributes("aria-disabled")).toBe("true");
    expect(button.props("tooltip")).toBe(
      "Exporting to a folder is only available in your own library",
    );
    await button.trigger("click");
    await flushPromises();

    expect(wrapper.findComponent(FolderBrowser).props("open")).toBe(false);
    expect(browseFilesystem).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("a guest can still export a ZIP", async () => {
    sessionContext.value = { scope: "READ" };
    const wrapper = mountPanel();

    await wrapper.get(".app-btn--primary").trigger("click");

    expect(wrapper.emitted("confirm-export")).toHaveLength(1);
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
