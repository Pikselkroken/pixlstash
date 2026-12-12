// Project Files: a file dropped on the panel is an attachment, not a picture
// to import. The window's capture handler (useWindowFileImport) sees the drop
// first; a drop elsewhere still imports (useWindowFileImport.test.js).

import { afterEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { defineComponent, h, ref } from "vue";

vi.mock("vuetify/components", () => ({
  VProgressCircular: { template: "<i />" },
}));

const api = vi.hoisted(() => ({
  listProjectAttachments: vi.fn(),
  uploadProjectAttachment: vi.fn(),
  addProjectAttachmentUrl: vi.fn(),
  deleteProjectAttachment: vi.fn(),
}));
vi.mock("../../api/projects", () => api);

import ProjectFiles from "./ProjectFiles.vue";
import { activateShareToken } from "../../utils/apiClient";
import { useWindowFileImport } from "../../composables/useWindowFileImport";

enableAutoUnmount(afterEach);

const startLocalImport = vi.fn();

const Host = defineComponent({
  setup() {
    useWindowFileImport({
      sidebarRef: ref({ startLocalImport, currentProjectId: 3 }),
    });
    return () => h(ProjectFiles, { projectId: 3, backendUrl: "/api/v1" });
  },
});

function fileDrop(files) {
  const entry = (file) => ({
    isFile: true,
    isDirectory: false,
    name: file.name,
    fullPath: `/${file.name}`,
    file: (ok) => ok(file),
  });
  const event = new Event("drop", { bubbles: true, cancelable: true });
  event.dataTransfer = {
    types: ["Files"],
    files,
    items: files.map((file) => ({
      kind: "file",
      webkitGetAsEntry: () => entry(file),
      getAsFile: () => file,
    })),
    getData: () => "",
  };
  return event;
}

function pictureDrop() {
  const file = new File(["x"], "reference.jpg", { type: "image/jpeg" });
  return { event: fileDrop([file]), file };
}

async function dropOn(selector, { open }) {
  setActivePinia(createPinia());
  startLocalImport.mockClear();
  api.listProjectAttachments.mockReset().mockResolvedValue([]);
  api.uploadProjectAttachment.mockReset().mockResolvedValue({});
  const wrapper = mount(Host, {
    attachTo: document.body,
    global: {
      stubs: {
        Tooltip: true,
        "v-icon": { template: "<i />" },
        AppButton: { template: '<button type="button"><slot /></button>' },
      },
    },
  });
  if (open) {
    await wrapper.find(".pf-header").trigger("click");
    await flushPromises();
  }
  const { event, file } = pictureDrop();
  wrapper.find(selector).element.dispatchEvent(event);
  // The window handler awaits the DataTransfer walk before importing.
  await new Promise((resolve) => setTimeout(resolve, 0));
  await flushPromises();
  return file;
}

describe("a picture dropped on Project Files", () => {
  it.each([
    ["the collapsed header", ".pf-header", false],
    ["the open panel", ".pf-panel", true],
  ])("on %s is attached and not imported", async (_, selector, open) => {
    const file = await dropOn(selector, { open });

    expect(api.uploadProjectAttachment).toHaveBeenCalledWith(3, file);
    expect(startLocalImport).not.toHaveBeenCalled();
  });
});

describe("a model file dropped on Project Files with other files", () => {
  it("is left to the model shelf, and the others are attached", async () => {
    setActivePinia(createPinia());
    api.listProjectAttachments.mockReset().mockResolvedValue([]);
    api.uploadProjectAttachment.mockReset().mockResolvedValue({});
    const wrapper = mount(ProjectFiles, {
      props: { projectId: 3, backendUrl: "/api/v1" },
      global: {
        stubs: {
          Tooltip: true,
          "v-icon": { template: "<i />" },
          AppButton: { template: '<button type="button"><slot /></button>' },
        },
      },
    });
    await wrapper.find(".pf-header").trigger("click");
    await flushPromises();
    const model = new File(["x"], "style.safetensors");
    const notes = new File(["x"], "brief.pdf", { type: "application/pdf" });

    wrapper.find(".pf-panel").element.dispatchEvent(fileDrop([model, notes]));
    await flushPromises();

    expect(api.uploadProjectAttachment.mock.calls).toEqual([[3, notes]]);
  });
});

describe("Project Files across a scope switch", () => {
  function renderPanel(projectId) {
    setActivePinia(createPinia());
    return mount(ProjectFiles, {
      props: { projectId, backendUrl: "/api/v1" },
      attachTo: document.body,
      global: {
        stubs: {
          Tooltip: true,
          "v-icon": { template: "<i />" },
          AppButton: { template: '<button type="button"><slot /></button>' },
        },
      },
    });
  }

  function documentDrop(names) {
    const event = new Event("drop", { bubbles: true, cancelable: true });
    event.dataTransfer = {
      types: ["Files"],
      files: names.map((n) => new File(["x"], n, { type: "application/pdf" })),
      items: [],
      getData: () => "",
    };
    return event;
  }

  it("files dropped on one project all go to it, spinner included, when the scope moves mid-upload", async () => {
    api.listProjectAttachments.mockReset().mockResolvedValue([]);
    const pending = [];
    api.uploadProjectAttachment
      .mockReset()
      .mockImplementation(
        () => new Promise((resolve) => pending.push(resolve)),
      );
    const wrapper = renderPanel(3);
    await flushPromises();

    wrapper
      .find(".pf-header")
      .element.dispatchEvent(documentDrop(["a.pdf", "b.pdf", "c.pdf"]));
    await flushPromises();
    await wrapper.setProps({ projectId: 4 });
    expect(wrapper.find(".pf-uploading").exists()).toBe(false);
    while (pending.length) {
      pending.shift()({});
      await flushPromises();
    }

    expect(
      api.uploadProjectAttachment.mock.calls.map(([projectId]) => projectId),
    ).toEqual([3, 3, 3]);
  });

  it("an upload that ends for one project leaves the next project's spinner up until its own ends", async () => {
    api.listProjectAttachments.mockReset().mockResolvedValue([]);
    const pending = [];
    api.uploadProjectAttachment
      .mockReset()
      .mockImplementation(
        () => new Promise((resolve) => pending.push(resolve)),
      );
    const wrapper = renderPanel(3);
    await flushPromises();

    wrapper.find(".pf-header").element.dispatchEvent(documentDrop(["a.pdf"]));
    await flushPromises();
    await wrapper.setProps({ projectId: 4 });
    wrapper.find(".pf-header").element.dispatchEvent(documentDrop(["b.pdf"]));
    await flushPromises();
    pending.shift()({});
    await flushPromises();

    expect(wrapper.find(".pf-uploading").exists()).toBe(true);
    pending.shift()({});
    await flushPromises();
    expect(wrapper.find(".pf-uploading").exists()).toBe(false);
  });

  it("a list read for one project never shows under the next", async () => {
    let answerForThree;
    api.listProjectAttachments
      .mockReset()
      .mockImplementation((projectId) =>
        projectId === 3
          ? new Promise((resolve) => (answerForThree = resolve))
          : Promise.resolve([]),
      );
    const wrapper = renderPanel(3);
    await wrapper.setProps({ projectId: 4 });
    answerForThree([{ id: 1, original_filename: "only-in-three.pdf" }]);
    await flushPromises();
    await wrapper.find(".pf-header").trigger("click");
    await flushPromises();

    expect(wrapper.text()).not.toContain("only-in-three.pdf");
    expect(api.listProjectAttachments).toHaveBeenCalledWith(4);
  });

  it("a link added to one project never shows under the next", async () => {
    api.listProjectAttachments.mockReset().mockResolvedValue([]);
    let answerAdd;
    api.addProjectAttachmentUrl
      .mockReset()
      .mockImplementation(
        () => new Promise((resolve) => (answerAdd = resolve)),
      );
    const wrapper = renderPanel(3);
    await flushPromises();
    await wrapper.find(".pf-header").trigger("click");
    await wrapper.find(".pf-add-url-btn--empty").trigger("click");
    const input = wrapper.find(".pf-url-input");
    await input.setValue("https://example.com/brief");
    await input.trigger("keydown", { key: "Enter" });
    await wrapper.setProps({ projectId: 4 });
    answerAdd({
      id: 9,
      url: "https://example.com/brief",
      original_filename: "https://example.com/brief",
    });
    await flushPromises();

    expect(api.addProjectAttachmentUrl).toHaveBeenCalledWith(
      3,
      "https://example.com/brief",
      "https://example.com/brief",
    );
    expect(wrapper.text()).not.toContain("example.com/brief");
  });

  it("a link that fails for one project shows no error under the next", async () => {
    api.listProjectAttachments.mockReset().mockResolvedValue([]);
    let failAdd;
    api.addProjectAttachmentUrl
      .mockReset()
      .mockImplementation(
        () => new Promise((resolve, reject) => (failAdd = reject)),
      );
    const wrapper = renderPanel(3);
    await flushPromises();
    await wrapper.find(".pf-header").trigger("click");
    await wrapper.find(".pf-add-url-btn--empty").trigger("click");
    const input = wrapper.find(".pf-url-input");
    await input.setValue("https://example.com/brief");
    await input.trigger("keydown", { key: "Enter" });
    await wrapper.setProps({ projectId: 4 });
    failAdd({ response: { data: { detail: "Project not found" } } });
    await flushPromises();

    expect(wrapper.find(".pf-error").exists()).toBe(false);
  });

  it("a dropped link that fails for one project shows no error under the next", async () => {
    api.listProjectAttachments.mockReset().mockResolvedValue([]);
    let failAdd;
    api.addProjectAttachmentUrl
      .mockReset()
      .mockImplementation(
        () => new Promise((resolve, reject) => (failAdd = reject)),
      );
    const wrapper = renderPanel(3);
    await flushPromises();
    const drop = new Event("drop", { bubbles: true, cancelable: true });
    drop.dataTransfer = {
      types: ["text/uri-list"],
      files: [],
      items: [],
      getData: (type) =>
        type === "text/uri-list" ? "https://example.com/brief" : "",
    };

    wrapper.find(".pf-header").element.dispatchEvent(drop);
    await flushPromises();
    await wrapper.setProps({ projectId: 4 });
    failAdd({ response: { data: { detail: "Project not found" } } });
    await flushPromises();

    expect(wrapper.find(".pf-error").exists()).toBe(false);
  });

  it("an upload that fails for one project shows no error under the next", async () => {
    api.listProjectAttachments.mockReset().mockResolvedValue([]);
    let failUpload;
    api.uploadProjectAttachment
      .mockReset()
      .mockImplementation(
        () => new Promise((resolve, reject) => (failUpload = reject)),
      );
    const wrapper = renderPanel(3);
    await flushPromises();

    wrapper.find(".pf-header").element.dispatchEvent(documentDrop(["a.pdf"]));
    await flushPromises();
    await wrapper.setProps({ projectId: 4 });
    failUpload({ response: { data: { detail: "Project not found" } } });
    await flushPromises();

    expect(wrapper.find(".pf-error").exists()).toBe(false);
  });

  it("a delete that fails for one project shows no error under the next", async () => {
    api.listProjectAttachments
      .mockReset()
      .mockImplementation((projectId) =>
        Promise.resolve(
          projectId === 3 ? [{ id: 1, original_filename: "brief.pdf" }] : [],
        ),
      );
    let failDelete;
    api.deleteProjectAttachment
      .mockReset()
      .mockImplementation(
        () => new Promise((resolve, reject) => (failDelete = reject)),
      );
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    try {
      const wrapper = renderPanel(3);
      await flushPromises();
      await wrapper.find(".pf-header").trigger("click");
      await flushPromises();

      await wrapper.find(".pf-file-delete").trigger("click");
      await wrapper.setProps({ projectId: 4 });
      failDelete(new Error("Network Error"));
      await flushPromises();

      expect(api.deleteProjectAttachment).toHaveBeenCalledWith(3, 1);
      expect(wrapper.find(".pf-error").exists()).toBe(false);
    } finally {
      confirm.mockRestore();
    }
  });

  it("an older read never lands after a switch away and back", async () => {
    let answerFirstForThree;
    let readsForThree = 0;
    api.listProjectAttachments.mockReset().mockImplementation((projectId) => {
      if (projectId !== 3) return Promise.resolve([]);
      readsForThree += 1;
      return readsForThree === 1
        ? new Promise((resolve) => (answerFirstForThree = resolve))
        : Promise.resolve([{ id: 2, original_filename: "current.pdf" }]);
    });
    const wrapper = renderPanel(4);
    await flushPromises();
    await wrapper.find(".pf-header").trigger("click");
    await flushPromises();
    await wrapper.setProps({ projectId: 3 });
    await wrapper.setProps({ projectId: 4 });
    await wrapper.setProps({ projectId: 3 });
    await flushPromises();
    answerFirstForThree([{ id: 1, original_filename: "older.pdf" }]);
    await flushPromises();

    expect(wrapper.text()).toContain("current.pdf");
    expect(wrapper.text()).not.toContain("older.pdf");
  });
});

describe("a Project Files failure the server gave no reason for", () => {
  async function mountPanel() {
    setActivePinia(createPinia());
    api.listProjectAttachments.mockReset().mockResolvedValue([]);
    const wrapper = mount(ProjectFiles, {
      props: { projectId: 3, backendUrl: "/api/v1" },
      global: {
        stubs: {
          Tooltip: true,
          "v-icon": { template: "<i />" },
          AppButton: { template: '<button type="button"><slot /></button>' },
        },
      },
    });
    await flushPromises();
    return wrapper;
  }

  it("on a typed link still shows an error", async () => {
    api.addProjectAttachmentUrl
      .mockReset()
      .mockRejectedValue(new Error("Network Error"));
    const wrapper = await mountPanel();
    await wrapper.find(".pf-header").trigger("click");
    await wrapper.find(".pf-add-url-btn--empty").trigger("click");
    const input = wrapper.find(".pf-url-input");
    await input.setValue("https://example.com/brief");
    await input.trigger("keydown", { key: "Enter" });
    await flushPromises();

    expect(wrapper.text()).toContain("Could not save URL.");
  });

  it("on a dropped link still shows an error", async () => {
    api.addProjectAttachmentUrl
      .mockReset()
      .mockRejectedValue(new Error("Network Error"));
    const wrapper = await mountPanel();
    const drop = new Event("drop", { bubbles: true, cancelable: true });
    drop.dataTransfer = {
      types: ["text/uri-list"],
      files: [],
      items: [],
      getData: (type) =>
        type === "text/uri-list" ? "https://example.com/brief" : "",
    };

    wrapper.find(".pf-header").element.dispatchEvent(drop);
    await flushPromises();

    expect(wrapper.text()).toContain("Could not save URL.");
  });

  it("on an upload still shows an error", async () => {
    api.uploadProjectAttachment
      .mockReset()
      .mockRejectedValue(new Error("Network Error"));
    const wrapper = await mountPanel();
    const file = new File(["x"], "a.pdf", { type: "application/pdf" });

    wrapper.find(".pf-header").element.dispatchEvent(fileDrop([file]));
    await flushPromises();

    expect(wrapper.text()).toContain("Upload failed. Please try again.");
  });
});

describe("downloading a Project Files attachment", () => {
  afterEach(() => activateShareToken(null));

  async function downloadHref() {
    api.listProjectAttachments
      .mockReset()
      .mockResolvedValue([{ id: 5, original_filename: "brief.pdf" }]);
    const hrefs = [];
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function record() {
        hrefs.push(this.href);
      });
    const wrapper = mount(ProjectFiles, {
      props: { projectId: 3, backendUrl: "/api/v1" },
      global: { stubs: { Tooltip: true, "v-icon": true, AppButton: true } },
    });
    await flushPromises();
    await wrapper.find(".pf-header").trigger("click");
    await wrapper.find(".pf-file-card").trigger("click");
    click.mockRestore();
    expect(hrefs).toHaveLength(1);
    return new URL(hrefs[0]);
  }

  it("carries a share-link reader's token", async () => {
    activateShareToken("share-secret");
    const href = await downloadHref();
    expect(href.pathname).toBe("/api/v1/projects/3/attachments/5");
    expect(href.searchParams.get("token")).toBe("share-secret");
  });

  it("carries no token for a signed-in user", async () => {
    const href = await downloadHref();
    expect(href.searchParams.has("token")).toBe(false);
  });
});
