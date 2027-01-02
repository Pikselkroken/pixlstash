// Import photos: a file dropped on the Local import drop area is imported by
// the dialog, into the project it names. The window's capture handler
// (useWindowFileImport) sees the drop first and must leave it to the dialog.

import { afterEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { defineComponent, h, ref } from "vue";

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

function mountDialog() {
  setActivePinia(createPinia());
  startLocalImport.mockClear();
  onLocalImport.mockClear();
  return mount(Host, {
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
}

async function dropOnDropzone(name, type, more) {
  const wrapper = mountDialog();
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

  it("that cannot be imported, beside a picture, is counted", async () => {
    const picture = new File(["x"], "scan.jpg", { type: "image/jpeg" });
    await dropOnDropzone("notes.docx", "application/octet-stream", [picture]);

    expect(onLocalImport.mock.calls[0][0].files).toEqual([picture]);
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      "1 of those files is not a supported image, video or archive, and was skipped.",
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

/** Choose `files` with the Local import file picker. */
async function pick(files) {
  const input = mountDialog().find(".local-import-input");
  Object.defineProperty(input.element, "files", { value: files });
  await input.trigger("change");
  await flushPromises();
}

describe("files chosen with Choose files", () => {
  it("say how many were skipped as unsupported", async () => {
    const picture = new File(["x"], "scan.jpg", { type: "image/jpeg" });
    await pick([
      picture,
      new File(["x"], "notes.docx"),
      new File(["x"], "sheet.xlsx"),
    ]);

    expect(onLocalImport.mock.calls[0][0].files).toEqual([picture]);
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      "2 of those files are not a supported image, video or archive, and were skipped.",
    ]);
  });

  it("none of which can be imported are reported", async () => {
    await pick([new File(["x"], "notes.docx")]);

    expect(onLocalImport).not.toHaveBeenCalled();
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      "None of those files are a supported image, video or archive.",
    ]);
  });
});
