// Import photos: a file dropped on the Local import drop area is imported by
// the dialog, into the project it names. The window's capture handler
// (useWindowFileImport) sees the drop first and must leave it to the dialog.

import { afterEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { defineComponent, h, ref } from "vue";
import { createVuetify } from "vuetify";
import * as components from "vuetify/components";

vi.mock("../../api/projects.js", () => ({
  listProjects: vi.fn().mockResolvedValue([]),
}));

import PhotosImportDialog from "./PhotosImportDialog.vue";
import { useWindowFileImport } from "../../composables/useWindowFileImport";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { resetShareDragForTests, runShareDrag } from "../../utils/shareDrag.js";

enableAutoUnmount(afterEach);
afterEach(() => {
  resetShareDragForTests();
  delete window.pixlstashDesktop;
});

const startLocalImport = vi.fn();
const onLocalImport = vi.fn();

const Host = defineComponent({
  setup() {
    useWindowFileImport({
      sidebarRef: ref({ startLocalImport, currentProjectId: null }),
    });
    return () => h(PhotosImportDialog, { open: true, onLocalImport });
  },
});

const Slot = { template: "<div><slot /></div>" };

/** A drop of the file `name`, and of `more` beside it. */
function fileDrop(name, type, more = []) {
  const file = new File(["x"], name, { type });
  const entry = {
    isFile: true,
    isDirectory: false,
    name: file.name,
    fullPath: `/${file.name}`,
    file: (ok) => ok(file),
  };
  const event = new Event("drop", { bubbles: true, cancelable: true });
  event.dataTransfer = {
    types: ["Files"],
    files: [file, ...more],
    items: [
      { kind: "file", webkitGetAsEntry: () => entry, getAsFile: () => file },
      ...more.map((extra) => ({ kind: "file", getAsFile: () => extra })),
    ],
    getData: () => "",
  };
  return { event, file };
}

async function dropOnDropzone(name, type, more) {
  setActivePinia(createPinia());
  startLocalImport.mockClear();
  onLocalImport.mockClear();
  const wrapper = mount(Host, {
    attachTo: document.body,
    global: {
      stubs: {
        AppDialog: Slot,
        AppButton: Slot,
        ProjectEditor: true,
        "v-select": true,
        "v-tabs": true,
        "v-tab": true,
        "v-window": Slot,
        "v-window-item": Slot,
      },
    },
  });
  const { event, file } = fileDrop(name, type, more);
  wrapper.find(".local-import-dropzone").element.dispatchEvent(event);
  // Both handlers await the DataTransfer walk before importing.
  await new Promise((resolve) => setTimeout(resolve, 0));
  await flushPromises();
  return file;
}

describe("a file dropped on the Local import drop area", () => {
  it("is imported once, by the dialog", async () => {
    const file = await dropOnDropzone("scan.jpg", "image/jpeg");

    expect(onLocalImport).toHaveBeenCalledTimes(1);
    expect(onLocalImport.mock.calls[0][0].files).toEqual([file]);
    expect(startLocalImport).not.toHaveBeenCalled();
  });

  it("that cannot be imported is reported", async () => {
    await dropOnDropzone("notes.docx", "application/octet-stream");

    expect(onLocalImport).not.toHaveBeenCalled();
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      "None of those files are a supported image, video or archive.",
    ]);
  });

  it("that is a model file is left to the model shelf", async () => {
    await dropOnDropzone("lora.safetensors", "", [
      new File(["{}"], "config.json", { type: "application/json" }),
    ]);

    expect(onLocalImport).not.toHaveBeenCalled();
    // In a browser tab the shelf can only say where to add it from.
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      expect.stringMatching(/^A model file has to be added/),
    ]);
  });

  it("from an earlier drag-out is reported once", async () => {
    const copy = "/share-copies/0123abcd/101.png";
    window.pixlstashDesktop = {
      startShareDrag: async () => ({}),
      getDroppedFilePath: () => copy,
    };
    await runShareDrag([101], [copy]);
    // A startDrag that returned at once ends at the next pointer press.
    window.dispatchEvent(new Event("pointerdown"));

    await dropOnDropzone("101.png", "image/png");

    expect(onLocalImport).not.toHaveBeenCalled();
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      "Those are copies of pictures already in your library, so nothing was imported.",
    ]);
  });
});

// The project field sat beside an "Import to" text that did not name it, so a
// screen reader read it as "Open", the menu icon's text.
describe("the Import to field", () => {
  it("is named Import to", async () => {
    setActivePinia(createPinia());
    const wrapper = mount(PhotosImportDialog, {
      props: { open: true },
      attachTo: document.body,
      global: {
        plugins: [createVuetify({ components })],
        stubs: {
          AppDialog: Slot,
          AppButton: Slot,
          ProjectEditor: true,
          "v-tabs": true,
          "v-tab": true,
          "v-window": Slot,
          "v-window-item": Slot,
        },
      },
    });
    await flushPromises();

    const field = wrapper.find(".import-project-select input");
    expect(field.exists()).toBe(true);
    expect(field.attributes("aria-label")).toBe("Import to");
  });
});
