// The host-path picker's FILE mode (the shelf's `Add file`, plan F6).
//
// The directory mode is exercised through the dialogs that use it; what needed
// its own suite is the mode that changes what a click MEANS. A click on a file
// selects it and never confirms - a single click that started a copy would be
// one slip of the pointer away from writing a file nobody chose - and the flag
// is opt-in on both sides, so every other picker keeps a directory-only list.

import { describe, it, expect, afterEach, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";

const browseFilesystem = vi.fn();
const fetchFilesystemPlaces = vi.fn();
const createFilesystemFolder = vi.fn();
vi.mock("../../api/folders", () => ({
  browseFilesystem: (...args) => browseFilesystem(...args),
  createFilesystemFolder: (...args) => createFilesystemFolder(...args),
  fetchFilesystemPlaces: (...args) => fetchFilesystemPlaces(...args),
}));

import FolderBrowser from "./FolderBrowser.vue";

const globalOpts = {
  global: {
    stubs: {
      AppDialog: {
        name: "AppDialog",
        props: ["open", "title", "size"],
        emits: ["close", "accept"],
        template: '<div><slot /><slot name="footer" /></div>',
      },
      "v-icon": true,
      "v-checkbox": true,
      "v-progress-circular": true,
      Tooltip: true,
    },
  },
};

const LISTING = {
  path: "/home/u/Downloads",
  parent: "/home/u",
  entries: [
    { name: "sub", path: "/home/u/Downloads/sub", is_dir: true, is_file: false },
    {
      name: "loose.safetensors",
      path: "/home/u/Downloads/loose.safetensors",
      is_dir: false,
      is_file: true,
    },
  ],
};

/**
 * Mount closed, then open it - the dialog listens for the *transition*, which
 * is also how every caller uses it: the component lives in the parent's
 * template and `open` flips.
 */
async function open(props = {}) {
  const wrapper = mount(FolderBrowser, {
    ...globalOpts,
    props: { open: false, ...props },
  });
  await wrapper.setProps({ open: true });
  await new Promise((resolve) => setTimeout(resolve, 0));
  await wrapper.vm.$nextTick();
  return wrapper;
}

/** The footer's confirm button, which is the last one in the actions row. */
function selectButton(wrapper) {
  const buttons = wrapper.findAll("button");
  return buttons[buttons.length - 1];
}

beforeEach(() => {
  browseFilesystem.mockReset();
  browseFilesystem.mockResolvedValue(LISTING);
  fetchFilesystemPlaces.mockReset();
  fetchFilesystemPlaces.mockResolvedValue({ drives: [], places: [] });
  createFilesystemFolder.mockReset();
});

describe("FolderBrowser in file mode", () => {
  it("asks for files only when it is the one picking them", async () => {
    await open({ pickModelFile: true });
    expect(browseFilesystem).toHaveBeenCalledWith(null, {
      showHidden: false,
      includeModelFiles: true,
    });

    browseFilesystem.mockClear();
    await open();
    expect(browseFilesystem).toHaveBeenCalledWith(null, {
      showHidden: false,
      includeModelFiles: false,
    });
  });

  it("selects the file a click chose rather than confirming it", async () => {
    const wrapper = await open({ pickModelFile: true });
    expect(selectButton(wrapper).attributes("disabled")).toBeDefined();

    const file = wrapper.findAll(".browse-entry").at(-1);
    await file.trigger("click");

    // Chosen, not committed: nothing has been emitted yet.
    expect(wrapper.emitted("select")).toBeUndefined();
    expect(file.classes()).toContain("browse-entry--picked");
    expect(selectButton(wrapper).attributes("disabled")).toBeUndefined();
    expect(selectButton(wrapper).text()).toContain("loose.safetensors");

    await selectButton(wrapper).trigger("click");
    expect(wrapper.emitted("select")[0]).toEqual([
      "/home/u/Downloads/loose.safetensors",
    ]);
  });

  it("drops the choice when the listing moves on from it", async () => {
    // A choice belongs to the directory it was made in; keeping it would leave
    // the footer offering a file the list no longer shows.
    const wrapper = await open({ pickModelFile: true });
    await wrapper.findAll(".browse-entry").at(-1).trigger("click");

    await wrapper.findAll(".browse-entry").at(0).trigger("click");
    await new Promise((resolve) => setTimeout(resolve, 0));
    await wrapper.vm.$nextTick();

    expect(selectButton(wrapper).attributes("disabled")).toBeDefined();
  });

  it("still selects the browsed directory when it is not picking a file", async () => {
    // Over-blocking is its own regression: the mode is additive, and every
    // folder picker in the app is this component.
    const wrapper = await open();
    await wrapper.findAll(".browse-entry").at(-1).trigger("click");
    expect(wrapper.emitted("select")).toBeUndefined();

    await selectButton(wrapper).trigger("click");
    expect(wrapper.emitted("select")[0]).toEqual(["/home/u/Downloads"]);
  });
});

describe("FolderBrowser plain-Enter accept", () => {
  it("selects the browsed directory, but not while a new folder is being named", async () => {
    // The new-folder field's own Enter creates the folder; the dialog-level
    // accept must not also confirm the picker behind it.
    const wrapper = await open();
    const dialog = wrapper.findComponent({ name: "AppDialog" });

    await wrapper
      .findAll("button")
      .find((b) => b.text().includes("New folder"))
      .trigger("click");
    dialog.vm.$emit("accept");
    expect(wrapper.emitted("select")).toBeUndefined();

    await wrapper.find(".browse-entry--naming input").trigger("keydown", {
      key: "Escape",
    });
    dialog.vm.$emit("accept");
    expect(wrapper.emitted("select")[0]).toEqual(["/home/u/Downloads"]);
  });
});

function newFolderButton(wrapper) {
  return wrapper.findAll("button").find((b) => b.text() === "New folder");
}

async function settle(wrapper) {
  await new Promise((resolve) => setTimeout(resolve, 0));
  await wrapper.vm.$nextTick();
}

describe("FolderBrowser New folder", () => {
  it("is in every folder picker and not in the file picker", async () => {
    expect(newFolderButton(await open())).toBeDefined();
    expect(newFolderButton(await open({ pickModelFile: true }))).toBeUndefined();
  });

  it("names the folder in the list, then stays with it picked for Select", async () => {
    createFilesystemFolder.mockResolvedValue({
      path: "/home/u/Downloads/summer",
    });
    const wrapper = await open();
    await newFolderButton(wrapper).trigger("click");

    // Nothing is chosen while the name is typed.
    expect(selectButton(wrapper).attributes("disabled")).toBeDefined();
    const input = wrapper.find(".browse-entry--naming input");
    await input.setValue("summer");
    await input.trigger("keydown", { key: "Enter" });
    await settle(wrapper);

    expect(createFilesystemFolder).toHaveBeenCalledWith(
      "/home/u/Downloads/summer",
    );
    // No navigation: the listing is the one it was made in.
    expect(browseFilesystem).toHaveBeenCalledTimes(1);
    expect(wrapper.find(".browse-entry--naming").exists()).toBe(false);
    const picked = wrapper.find(".browse-entry--picked");
    expect(picked.attributes("data-path")).toBe("/home/u/Downloads/summer");
    expect(picked.text()).toContain("New");
    expect(wrapper.findAll(".browse-entry").at(1).element).toBe(picked.element);
    expect(selectButton(wrapper).text()).toContain('Select "summer"');

    await selectButton(wrapper).trigger("click");
    expect(wrapper.emitted("select")[0]).toEqual(["/home/u/Downloads/summer"]);
  });

  it("keeps the name and says why when the folder cannot be made", async () => {
    createFilesystemFolder.mockRejectedValue({
      response: { data: { detail: "Folder already exists." } },
    });
    const wrapper = await open();
    await newFolderButton(wrapper).trigger("click");
    const input = wrapper.find(".browse-entry--naming input");
    await input.setValue("sub");
    await input.trigger("keydown", { key: "Enter" });
    await settle(wrapper);

    const row = wrapper.find(".browse-entry--naming");
    expect(row.text()).toContain("Folder already exists.");
    expect(row.find("input").element.value).toBe("sub");
  });

  it("picks nothing when the folder is made after another one was opened", async () => {
    let finish;
    createFilesystemFolder.mockReturnValue(
      new Promise((resolve) => (finish = resolve)),
    );
    const wrapper = await open();
    await newFolderButton(wrapper).trigger("click");
    const input = wrapper.find(".browse-entry--naming input");
    await input.setValue("late");
    await input.trigger("keydown", { key: "Enter" });

    browseFilesystem.mockResolvedValue({ ...LISTING, path: "/home/u/Downloads/sub" });
    await wrapper.find('[data-path="/home/u/Downloads/sub"]').trigger("click");
    await settle(wrapper);
    finish({ path: "/home/u/Downloads/late" });
    await settle(wrapper);

    expect(wrapper.find(".browse-entry--picked").exists()).toBe(false);
    expect(wrapper.find('[data-path="/home/u/Downloads/late"]').exists()).toBe(false);
    await selectButton(wrapper).trigger("click");
    expect(wrapper.emitted("select")[0]).toEqual(["/home/u/Downloads/sub"]);
  });

  it("drops the pick when another row is opened", async () => {
    createFilesystemFolder.mockResolvedValue({ path: "/home/u/Downloads/new" });
    const wrapper = await open();
    await newFolderButton(wrapper).trigger("click");
    const input = wrapper.find(".browse-entry--naming input");
    await input.setValue("new");
    await input.trigger("keydown", { key: "Enter" });
    await settle(wrapper);

    await wrapper.find('[data-path="/home/u/Downloads/sub"]').trigger("click");
    await settle(wrapper);
    await selectButton(wrapper).trigger("click");
    expect(wrapper.emitted("select")[0]).toEqual(["/home/u/Downloads"]);
  });
});

// #3665: on Windows the picker could not leave the drive it opened on. The up
// row looped at `C:\` and nothing listed the other drives.
describe("FolderBrowser start folder", () => {
  const asked = () => browseFilesystem.mock.calls.map(([path]) => path);

  it("opens the folder the caller starts from", async () => {
    await open({ initialPath: "/home/u/Downloads" });
    expect(asked()).toEqual(["/home/u/Downloads"]);
  });

  it("opens the usual folder when that one does not exist yet", async () => {
    browseFilesystem.mockRejectedValueOnce({
      response: { data: { detail: "Directory not found." } },
    });
    const wrapper = await open({ initialPath: "/data/trained-loras" });
    expect(asked()).toEqual(["/data/trained-loras", null]);
    expect(wrapper.text()).not.toContain("Directory not found.");
    expect(wrapper.find(".browse-path-text").text()).toBe("/home/u/Downloads");
    expect(selectButton(wrapper).attributes("disabled")).toBeUndefined();
  });

  it("says why when the usual folder cannot be listed either", async () => {
    browseFilesystem.mockRejectedValue({
      response: { data: { detail: "Permission denied." } },
    });
    const wrapper = await open({ initialPath: "/data/trained-loras" });
    expect(wrapper.text()).toContain("Permission denied.");
    expect(asked()).toHaveLength(2);
  });
});

describe("FolderBrowser drives and places", () => {
  const PLACES = {
    drives: [
      { name: "Windows", path: "C:\\", kind: "drive", ready: true, letter: "C:" },
      { name: "Data", path: "D:\\", kind: "drive", ready: true, letter: "D:" },
      { name: "DVD drive", path: "F:\\", kind: "disc", ready: false, letter: "F:" },
    ],
    places: [
      { name: "Home", path: "C:\\Users\\me", kind: "home", ready: true },
    ],
  };

  function listing(path, parent) {
    return { path, parent, entries: [] };
  }

  async function settle(wrapper) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    await wrapper.vm.$nextTick();
  }

  function railItem(wrapper, name) {
    return wrapper
      .findAll(".browse-rail-item")
      .find((item) => item.text().includes(name));
  }

  beforeEach(() => {
    fetchFilesystemPlaces.mockResolvedValue(PLACES);
  });

  it("opens another drive from the rail and marks the drive it is on", async () => {
    browseFilesystem.mockResolvedValue(listing("C:\\Users\\me\\art", "C:\\Users\\me"));
    const wrapper = await open();
    await settle(wrapper);

    expect(railItem(wrapper, "Windows").attributes("aria-current")).toBe("location");
    expect(railItem(wrapper, "Data").attributes("aria-current")).toBeUndefined();
    expect(railItem(wrapper, "Data").text()).toContain("D:");

    browseFilesystem.mockResolvedValue(listing("D:\\", null));
    await railItem(wrapper, "Data").trigger("click");
    await settle(wrapper);

    expect(browseFilesystem).toHaveBeenLastCalledWith("D:\\", expect.any(Object));
    expect(railItem(wrapper, "Data").attributes("aria-current")).toBe("location");
    expect(railItem(wrapper, "Windows").attributes("aria-current")).toBeUndefined();
  });

  it("marks a place only while the dialog is exactly at it", async () => {
    browseFilesystem.mockResolvedValue(listing("C:\\Users\\me", "C:\\Users"));
    const wrapper = await open();
    await settle(wrapper);

    expect(railItem(wrapper, "Home").attributes("aria-current")).toBe("location");
    expect(railItem(wrapper, "Windows").attributes("aria-current")).toBeUndefined();
  });

  it("does not open a drive that is not ready", async () => {
    const wrapper = await open();
    await settle(wrapper);
    browseFilesystem.mockClear();

    const dvd = railItem(wrapper, "DVD drive");
    expect(dvd.attributes("aria-disabled")).toBe("true");
    await dvd.trigger("click");
    expect(browseFilesystem).not.toHaveBeenCalled();
  });

  it("shows the up row only when the server names a parent", async () => {
    browseFilesystem.mockResolvedValue(listing("C:\\", null));
    const wrapper = await open();
    await settle(wrapper);
    expect(wrapper.find(".browse-entry--up").exists()).toBe(false);

    browseFilesystem.mockResolvedValue(listing("C:\\Users", "C:\\"));
    await railItem(wrapper, "Windows").trigger("click");
    await settle(wrapper);

    browseFilesystem.mockClear();
    await wrapper.find(".browse-entry--up").trigger("click");
    expect(browseFilesystem).toHaveBeenCalledWith("C:\\", expect.any(Object));
  });

  it("still browses when the drives cannot be listed", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    fetchFilesystemPlaces.mockRejectedValue(new Error("offline"));
    const wrapper = await open();
    await settle(wrapper);

    expect(wrapper.find(".browse-rail").exists()).toBe(false);
    expect(wrapper.findAll(".browse-entry").length).toBeGreaterThan(0);
    expect(warn).toHaveBeenCalled();
    warn.mockRestore();
  });
});

// Windows round 13: the rows were click-only divs, so the keyboard could reach
// the rail and the footer but never open a folder in the list.
describe("FolderBrowser keyboard reach", () => {
  const SUB = {
    path: "/home/u/Downloads/sub",
    parent: "/home/u/Downloads",
    entries: [
      { name: "deeper", path: "/home/u/Downloads/sub/deeper", is_dir: true, is_file: false },
    ],
  };

  let wrapper;

  async function openAttached(props = {}) {
    wrapper = mount(FolderBrowser, {
      ...globalOpts,
      attachTo: document.body,
      props: { open: false, ...props },
    });
    await wrapper.setProps({ open: true });
    await settle();
    return wrapper;
  }

  async function settle() {
    await new Promise((resolve) => setTimeout(resolve, 0));
    await wrapper.vm.$nextTick();
  }

  function row(path) {
    return wrapper.find(`.browse-entry[data-path="${path}"]`);
  }

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
  });

  it("makes every row a button, and keeps a refused row focusable", async () => {
    await openAttached({ registeredPaths: ["/home/u/Downloads/sub"] });

    const rows = wrapper.findAll(".browse-entry");
    expect(rows.length).toBe(3);
    for (const r of rows) {
      expect(r.element.tagName).toBe("BUTTON");
      expect(r.attributes("type")).toBe("button");
    }
    expect(wrapper.find(".browse-entry--up").attributes("aria-label")).toBe(
      "Up one folder",
    );
    // aria-disabled, not disabled: the row stays in the Tab order so its
    // reason is read out, and the click handler refuses it.
    const sub = row("/home/u/Downloads/sub");
    expect(sub.attributes("aria-disabled")).toBe("true");
    expect(sub.attributes("disabled")).toBeUndefined();
    expect(row("/home/u/Downloads/loose.safetensors").attributes("aria-disabled")).toBeUndefined();
  });

  it("moves focus to the first row of the folder it opens", async () => {
    await openAttached();
    const sub = row("/home/u/Downloads/sub");
    sub.element.focus();
    expect(document.activeElement).toBe(sub.element);

    browseFilesystem.mockResolvedValue(SUB);
    // Enter or Space on a focused button is a click.
    await sub.trigger("click");
    await settle();

    expect(browseFilesystem).toHaveBeenLastCalledWith(
      "/home/u/Downloads/sub",
      expect.any(Object),
    );
    // The first row is the up row, so a second Enter goes straight back.
    expect(document.activeElement).toBe(
      wrapper.find(".browse-entry--up").element,
    );
  });

  it("puts focus on the folder it came from after going up", async () => {
    browseFilesystem.mockResolvedValue(SUB);
    await openAttached();
    const up = wrapper.find(".browse-entry--up");
    up.element.focus();

    browseFilesystem.mockResolvedValue(LISTING);
    await up.trigger("click");
    await settle();

    expect(browseFilesystem).toHaveBeenLastCalledWith(
      "/home/u/Downloads",
      expect.any(Object),
    );
    expect(document.activeElement).toBe(row("/home/u/Downloads/sub").element);
  });

  it("keeps focus in the list when the opened folder has no rows", async () => {
    await openAttached();
    const sub = row("/home/u/Downloads/sub");
    sub.element.focus();

    browseFilesystem.mockResolvedValue({ path: "/home/u/Downloads/sub", parent: null, entries: [] });
    await sub.trigger("click");
    await settle();

    expect(document.activeElement).toBe(wrapper.find(".browse-entries").element);
  });

  it("does not take focus back from a control chosen while the folder loads", async () => {
    await openAttached();
    const sub = row("/home/u/Downloads/sub");
    sub.element.focus();

    let finish;
    browseFilesystem.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    await sub.trigger("click");
    const select = selectButton(wrapper);
    select.element.focus();
    finish(SUB);
    await settle();

    expect(wrapper.find(".browse-entry--up").exists()).toBe(true);
    expect(document.activeElement).toBe(select.element);
  });

  it("leaves focus alone when the list did not have it", async () => {
    await openAttached();
    const select = selectButton(wrapper);
    select.element.focus();

    browseFilesystem.mockResolvedValue(SUB);
    await row("/home/u/Downloads/sub").trigger("click");
    await settle();

    expect(document.activeElement).toBe(select.element);
  });
});
