// Sidebar drop targets accept a payload kind or they refuse it (issue #757).
//
// Two defects lived here. The rows bound `@dragover.prevent`, and the modifier
// runs preventDefault() BEFORE the handler body and regardless of what the
// handler decides, so every row accepted every drag on the page and painted the
// full `droppable` highlight for payloads it would do nothing with. And because
// all internal payloads shared one MIME key (`application/json`, whose body is
// unreadable during dragover), the drop handlers could only key off `imageIds`
// - which a face-bbox payload also carries - so a face drag landed in a set as
// if it were a picture drag.
//
// Both directions matter. Over-blocking a picture drag is its own regression,
// so every assertion that a face drag is refused is paired with the picture
// drag still being accepted on the same row.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";
import { defineComponent, ref } from "vue";

const apiGet = vi.fn();
const apiPost = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef } = await import("vue");
  return {
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
      patch: vi.fn().mockResolvedValue({ data: {} }),
      put: vi.fn().mockResolvedValue({ data: {} }),
      delete: vi.fn().mockResolvedValue({ data: {} }),
    },
    onSessionReset: () => () => {},
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated: makeRef(true),
    isReadOnly: makeRef(false),
    sessionContext: makeRef(null),
    login: vi.fn(),
    logout: vi.fn(),
    newOperationBatchId: () => "cli-test",
    operationBatchHeaders: () => undefined,
    setRequestClientId: vi.fn(),
    notifySessionReset: vi.fn(),
    toBackendWebSocketUrl: () => "",
    API_BASE_URL: "/api/v1",
  };
});

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "all-pictures" }),
  useRouter: () => ({
    push: vi.fn(),
    replace: vi.fn(),
    currentRoute: ref({ query: {} }),
  }),
}));

import { isReadOnly, sessionContext } from "../../utils/apiClient";
import { FACE_DRAG_MIME, PICTURE_DRAG_MIME } from "../../utils/media.js";
import {
  resetShareDragForTests,
  runShareDrag,
} from "../../utils/shareDrag.js";
import { useWindowFileImport } from "../../composables/useWindowFileImport";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useProjectStore } from "../../stores/useProjectStore";
import { useSelectionStore } from "../../stores/useSelectionStore";
import SideBar from "./SideBar.vue";

/**
 * The element's own tooltip text: its direct `Tooltip` child, stubbed by the
 * shallow mount. `undefined` when it has none or the text is empty, because an
 * empty text is a disabled tip.
 */
function tipText(el) {
  const tip = el
    .findAll("tooltip-stub")
    .find((t) => t.element.parentElement === el.element);
  return tip?.attributes("text") || undefined;
}

const ADA = { id: 7, name: "Ada", image_count: 3, project_image_count: 3 };
const SET = { id: 11, name: "Shoot", image_count: 2 };
const PROJECT = { id: 3, name: "Book", image_count: 118 };

function respond(url) {
  const u = String(url ?? "");
  if (u.includes("/characters")) return { data: [ADA] };
  if (u.includes("/projects")) return { data: [PROJECT] };
  if (u.includes("/picture_sets")) return { data: [SET] };
  if (u.includes("/summary")) return { data: { image_count: 3 } };
  return { data: [] };
}

async function mountSidebar({ attachTo, stubs } = {}) {
  const wrapper = mount(SideBar, {
    shallow: true,
    attachTo,
    props: { backendUrl: "/api/v1" },
    global: {
      stubs,
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
  });
  wrapper.vm.refreshSidebar();
  for (let i = 0; i < 5; i += 1) await flushPromises();
  return wrapper;
}

function rowByTitle(wrapper, prefix, selector = ".sidebar-list-item") {
  const row = wrapper
    .findAll(selector)
    .find((el) => String(tipText(el) ?? "").startsWith(prefix));
  if (!row) throw new Error(`no ${selector} titled ${prefix}`);
  return row;
}

/** A dataTransfer whose `types` is all a dragover handler may read. */
function transfer(payload) {
  const json = JSON.stringify(payload);
  const marker =
    payload.type === "face-bbox" ? FACE_DRAG_MIME : PICTURE_DRAG_MIME;
  return {
    types: ["application/json", marker],
    dropEffect: "",
    effectAllowed: "move",
    files: [],
    // Protected during dragover, readable on drop - the same asymmetry the
    // browser enforces, so a handler that cheats fails here.
    getData: (type) => (type === "application/json" ? json : ""),
  };
}

/** Dispatch a real cancelable event so `defaultPrevented` can be asserted. */
async function fire(row, name, dataTransfer) {
  const event = new Event(name, { bubbles: true, cancelable: true });
  Object.defineProperty(event, "dataTransfer", { value: dataTransfer });
  row.element.dispatchEvent(event);
  await flushPromises();
  return event;
}

const PICTURES = { type: "image-ids", imageIds: [101, 102] };
// The shape useMultiSelect sends: it carries imageIds too, which is exactly why
// "has imageIds" was never a safe test for "is a picture drag".
const FACES = {
  type: "face-bbox",
  faceIds: [55],
  imageIds: [101],
  faces: [{ imageId: 101, faceIdx: 0, faceId: 55 }],
};

beforeEach(() => {
  setActivePinia(createPinia());
  isReadOnly.value = false;
  sessionContext.value = null;
  apiGet.mockReset().mockImplementation((url) => Promise.resolve(respond(url)));
  apiPost.mockReset().mockResolvedValue({ data: { added: 2 } });
  vi.spyOn(console, "warn").mockImplementation(() => {});
  vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("sidebar rows judge the drag payload during dragover", () => {
  it("accepts a picture drag on a set row and highlights it", async () => {
    const wrapper = await mountSidebar();
    const row = rowByTitle(wrapper, `${SET.name} (`);

    const dataTransfer = transfer(PICTURES);
    const event = await fire(row, "dragover", dataTransfer);

    expect(event.defaultPrevented).toBe(true);
    expect(dataTransfer.dropEffect).toBe("move");
    expect(row.classes()).toContain("droppable");
    expect(row.classes()).not.toContain("not-droppable");

    wrapper.unmount();
  });

  it("refuses a face drag on a set row instead of inviting the drop", async () => {
    const wrapper = await mountSidebar();
    const row = rowByTitle(wrapper, `${SET.name} (`);

    const event = await fire(row, "dragover", transfer(FACES));

    // Not preventing default is what makes the browser refuse the drop.
    expect(event.defaultPrevented).toBe(false);
    expect(row.classes()).not.toContain("droppable");
    expect(row.classes()).toContain("not-droppable");

    wrapper.unmount();
  });

  it("accepts both pictures and faces on a character row", async () => {
    const wrapper = await mountSidebar();
    const row = rowByTitle(wrapper, `${ADA.name} (`);

    for (const payload of [PICTURES, FACES]) {
      const event = await fire(row, "dragover", transfer(payload));
      expect(event.defaultPrevented).toBe(true);
      expect(row.classes()).toContain("droppable");
      await fire(row, "dragleave", transfer(payload));
    }

    wrapper.unmount();
  });

  it("keeps the highlight when the pointer crosses into a child element", async () => {
    // dragleave fires on the way into the row's own label/icon; only a leave
    // that lands outside the row is a real leave.
    const wrapper = await mountSidebar();
    const row = rowByTitle(wrapper, `${SET.name} (`);
    await fire(row, "dragover", transfer(PICTURES));
    expect(row.classes()).toContain("droppable");

    const child = row.element.querySelector("*") ?? row.element;
    const leave = new Event("dragleave", { bubbles: true, cancelable: true });
    Object.defineProperty(leave, "relatedTarget", { value: child });
    row.element.dispatchEvent(leave);
    await flushPromises();

    expect(row.classes()).toContain("droppable");

    // Leaving the row for good does clear it.
    const out = new Event("dragleave", { bubbles: true, cancelable: true });
    Object.defineProperty(out, "relatedTarget", { value: document.body });
    row.element.dispatchEvent(out);
    await flushPromises();

    expect(row.classes()).not.toContain("droppable");

    wrapper.unmount();
  });
});

describe("a picture dragged out of the Scrapheap", () => {
  afterEach(() => {
    resetShareDragForTests();
    delete window.pixlstashDesktop;
  });

  function desktopImageDrag() {
    const dt = transfer(PICTURES);
    // The desktop shell adds the dragged image as a file.
    dt.types = [...dt.types, "Files"];
    return dt;
  }

  function desktopDragOut() {
    // A drag-out in flight: an OS file drag, its files hidden until the drop.
    window.pixlstashDesktop = {
      startShareDrag: () => new Promise(() => {}),
      getDroppedFilePath: () => "",
    };
    void runShareDrag(PICTURES.imageIds, ["/tmp/share/scan.jpg"]);
    return { types: ["Files"], files: [], getData: () => "" };
  }

  it.each([
    ["in the browser", () => transfer(PICTURES)],
    ["on the desktop, with a file", desktopImageDrag],
    ["on the desktop, as a drag-out", desktopDragOut],
  ])(
    "is refused by a set and a person, and taken again in the library: %s",
    async (_, makeDrag) => {
      const wrapper = await mountSidebar();
      const selection = useSelectionStore();
      const drag = makeDrag();
      for (const name of [SET.name, ADA.name]) {
        const row = rowByTitle(wrapper, `${name} (`);
        for (const [view, taken] of [
          ["SCRAPHEAP", false],
          ["ALL", true],
        ]) {
          selection.selectedCharacter = view;
          const over = await fire(row, "dragover", drag);
          expect(over.defaultPrevented, `${name} in ${view}`).toBe(taken);
          expect(row.classes("droppable")).toBe(taken);
          expect(row.classes("not-droppable")).toBe(!taken);
        }
      }
      wrapper.unmount();
    },
  );

  it("does not stop a file from outside being imported", async () => {
    const wrapper = await mountSidebar();
    useSelectionStore().selectedCharacter = "SCRAPHEAP";
    const row = rowByTitle(wrapper, `${SET.name} (`);
    const over = await fire(row, "dragover", {
      types: ["Files"],
      files: [],
      getData: () => "",
    });
    expect(over.defaultPrevented).toBe(true);
    wrapper.unmount();
  });
});

describe("sidebar drops read the payload kind, not just imageIds", () => {
  it("adds pictures to a set when the payload is a picture drag", async () => {
    const wrapper = await mountSidebar();
    const row = rowByTitle(wrapper, `${SET.name} (`);

    await fire(row, "drop", transfer(PICTURES));

    expect(wrapper.emitted("images-moved")?.[0]?.[0]).toEqual({
      imageIds: PICTURES.imageIds,
    });

    wrapper.unmount();
  });

  it("still files the rest when one dragged picture is already in the set", async () => {
    // The per-picture route answers 400 for a picture already in the set; the
    // drop must not let that one refusal fail the pictures that are new.
    apiPost.mockImplementation((url) =>
      /\/members\/102$/.test(String(url))
        ? Promise.reject({ response: { status: 400, data: { detail: "already in set" } } })
        : Promise.resolve({ data: { status: "success", added: 1 } }),
    );
    const wrapper = await mountSidebar();
    const row = rowByTitle(wrapper, `${SET.name} (`);

    await fire(row, "drop", transfer(PICTURES));

    expect(apiPost).toHaveBeenCalledWith(`/picture_sets/${SET.id}/members`, {
      picture_ids: PICTURES.imageIds,
    });
    expect(wrapper.emitted("images-moved")?.[0]?.[0]).toEqual({
      imageIds: PICTURES.imageIds,
    });

    wrapper.unmount();
  });

  it("moves nothing when every dragged picture is already in the set", async () => {
    apiPost.mockResolvedValue({ data: { status: "success", added: 0 } });
    const wrapper = await mountSidebar();
    const row = rowByTitle(wrapper, `${SET.name} (`);

    await fire(row, "drop", transfer(PICTURES));

    expect(wrapper.emitted("images-moved")).toBeUndefined();

    wrapper.unmount();
  });

  it("files nothing into a set when the payload is a face drag", async () => {
    const wrapper = await mountSidebar();
    const row = rowByTitle(wrapper, `${SET.name} (`);

    await fire(row, "drop", transfer(FACES));

    expect(wrapper.emitted("images-moved")).toBeUndefined();
    const setPosts = apiPost.mock.calls.filter(([url]) =>
      String(url ?? "").includes("picture_sets"),
    );
    expect(setPosts).toEqual([]);

    wrapper.unmount();
  });
});

/** The answer of POST /characters/{id}/faces for a picture assignment. */
function assignAnswer({ assigned = [], pending = [], noFace = [] } = {}) {
  return {
    status: "success",
    character_id: ADA.id,
    face_ids: [],
    assigned_picture_ids: assigned,
    pending_picture_ids: pending,
    no_face_picture_ids: noFace,
    // The pictures here are not stacked, so every one with no face is left out.
    left_out_picture_ids: noFace,
  };
}

// A picture with no face cannot join a person (F1). The row says so, and the
// app is not told it joined, or the Unassigned view would drop its tile.
describe("a picture drag dropped on a person row", () => {
  it("says no face was found and reports nothing assigned", async () => {
    apiPost.mockResolvedValue({ data: assignAnswer({ noFace: [101, 102] }) });
    const wrapper = await mountSidebar({ attachTo: document.body });
    const row = rowByTitle(wrapper, `${ADA.name} (`);

    await fire(row, "drop", transfer(PICTURES));

    expect(apiPost).toHaveBeenCalledWith(`/characters/${ADA.id}/faces`, {
      picture_ids: PICTURES.imageIds,
    });
    expect(wrapper.emitted("images-assigned-to-character")).toBeUndefined();
    expect(document.body.querySelector(".sidebar-inline-notice")?.textContent.trim()).toBe(
      "No face found in these 2 pictures",
    );
    wrapper.unmount();
  });

  it("counts the pictures that joined and reports only those", async () => {
    apiPost.mockResolvedValue({
      data: assignAnswer({ assigned: [101], noFace: [102] }),
    });
    const wrapper = await mountSidebar({ attachTo: document.body });
    const row = rowByTitle(wrapper, `${ADA.name} (`);

    await fire(row, "drop", transfer(PICTURES));

    expect(wrapper.emitted("images-assigned-to-character")?.[0]?.[0]).toEqual({
      characterId: ADA.id,
      imageIds: [101],
    });
    expect(document.body.querySelector(".sidebar-inline-notice")?.textContent.trim()).toBe(
      "Assigned 1 of 2 to Ada; 1 has no face",
    );
    wrapper.unmount();
  });

  it("counts pictures still waiting for face detection as assigned", async () => {
    apiPost.mockResolvedValue({ data: assignAnswer({ pending: [101, 102] }) });
    const wrapper = await mountSidebar({ attachTo: document.body });
    const row = rowByTitle(wrapper, `${ADA.name} (`);

    await fire(row, "drop", transfer(PICTURES));

    expect(wrapper.emitted("images-assigned-to-character")?.[0]?.[0]).toEqual({
      characterId: ADA.id,
      imageIds: PICTURES.imageIds,
    });
    expect(document.body.querySelector(".sidebar-inline-notice")?.textContent.trim()).toBe(
      "Assigned to Ada; 2 pictures wait for face detection",
    );
    wrapper.unmount();
  });
});

// In the desktop app a picture drag is an OS file drag of share copies with no
// JSON (#2420). The rows must still take it: dropping on sets must not break.
describe("sidebar rows take a desktop drag-out", () => {
  const COPY = "/home/me/share-copies/0123abcd/101.png";
  function fileTransfer(path) {
    const name = path ? path.split("/").pop() : "";
    const files = path ? [Object.assign(new File(["x"], name), { path })] : [];
    return {
      types: ["Files"],
      dropEffect: "",
      effectAllowed: "copyLink",
      files,
      items: [],
      getData: () => "",
    };
  }

  beforeEach(() => {
    resetShareDragForTests();
    window.pixlstashDesktop = {
      startShareDrag: () => new Promise(() => {}),
      getDroppedFilePath: (file) => file.path,
    };
    void runShareDrag(PICTURES.imageIds, [COPY]);
  });
  afterEach(() => {
    resetShareDragForTests();
    delete window.pixlstashDesktop;
  });

  it("accepts it during dragover and files the pictures into a set on drop", async () => {
    const wrapper = await mountSidebar();
    const row = rowByTitle(wrapper, `${SET.name} (`);

    const overTransfer = fileTransfer();
    const over = await fire(row, "dragover", overTransfer);
    expect(over.defaultPrevented).toBe(true);
    // The OS drag allows copy and link only; "move" makes Chromium drop
    // nothing, with no drop event at all.
    expect(overTransfer.dropEffect).toBe("copy");
    await fire(row, "drop", fileTransfer(COPY));

    expect(wrapper.emitted("images-moved")?.[0]?.[0]).toEqual({
      imageIds: PICTURES.imageIds,
    });
    wrapper.unmount();
  });

  it("asks only for an effect the drag allows", async () => {
    const wrapper = await mountSidebar();
    const row = rowByTitle(wrapper, `${ADA.name} (`);

    const moveOnly = { ...fileTransfer(), effectAllowed: "move" };
    await fire(row, "dragover", moveOnly);

    expect(moveOnly.dropEffect).toBe("move");
    wrapper.unmount();
  });

  it("assigns the pictures to a person on drop", async () => {
    apiPost.mockResolvedValue({ data: assignAnswer({ assigned: [101, 102] }) });
    const wrapper = await mountSidebar();
    const row = rowByTitle(wrapper, `${ADA.name} (`);

    await fire(row, "drop", fileTransfer(COPY));

    expect(wrapper.emitted("images-assigned-to-character")?.[0]?.[0]).toEqual({
      characterId: ADA.id,
      imageIds: PICTURES.imageIds,
    });
    wrapper.unmount();
  });

  it("never files the dragged pictures for another file dropped meanwhile", async () => {
    const wrapper = await mountSidebar();
    const row = rowByTitle(wrapper, `${SET.name} (`);

    // Not a picture, so the import it rightly falls to has nothing to take.
    await fire(row, "drop", fileTransfer("/home/me/Documents/other.bin"));

    expect(wrapper.emitted("images-moved")).toBeUndefined();
    wrapper.unmount();
  });
});

// A picture file dropped on a set or person row is imported into that set or
// person by the row. The window's capture-phase importer sees the drop first
// and must leave it to the row, or a second import starts beside it.
describe("a picture file dropped on a set or person row", () => {
  const startImport = vi.fn();
  const startLocalImport = vi.fn();
  const ImporterStub = defineComponent({
    setup(_props, { expose }) {
      expose({ startImport });
      return () => null;
    },
  });
  const WindowImport = defineComponent({
    setup() {
      useWindowFileImport({
        sidebarRef: ref({ startLocalImport, currentProjectId: null }),
      });
      return () => null;
    },
  });
  // A set filed under Ada, drawn inside her row once it is open.
  const ADAS_SET = { id: 12, name: "Sketches", image_count: 1, parent_character_id: ADA.id };
  // GET /library/folders: Ada's folder, filed under the project, and her set's.
  const FOLDERS = [
    { path: "Book", name: "Book", kind: "project", entity_id: PROJECT.id, project_id: PROJECT.id, count: 3 },
    { path: "Book/Ada", name: "Ada", kind: "character", entity_id: ADA.id, project_id: PROJECT.id, count: 3 },
    { path: "Book/Ada/Sketches", name: "Sketches", kind: "set", entity_id: ADAS_SET.id, project_id: PROJECT.id, count: 1 },
  ];
  const mounted = [];

  beforeEach(() => {
    startImport.mockClear();
    startLocalImport.mockClear();
    apiGet.mockImplementation((url) => {
      const u = String(url);
      if (u.includes("/library/folders"))
        return Promise.resolve({ data: { folders: FOLDERS } });
      if (u.includes("/picture_sets"))
        return Promise.resolve({ data: [SET, ADAS_SET] });
      return Promise.resolve(respond(url));
    });
  });
  afterEach(() => {
    for (const wrapper of mounted.splice(0)) wrapper.unmount();
    resetShareDragForTests();
    delete window.pixlstashDesktop;
  });

  /** A file an earlier drag-out handed out, that drag since ended. */
  async function handedOutEarlier(path) {
    window.pixlstashDesktop = {
      startShareDrag: async () => ({}),
      getDroppedFilePath: () => path,
    };
    await runShareDrag(PICTURES.imageIds, [path]);
    // A startDrag that returned at once ends at the next pointer press.
    window.dispatchEvent(new Event("pointerdown"));
  }

  function fileDrop(name = "scan.jpg", type = "image/jpeg") {
    const file = new File(["x"], name, { type });
    const entry = {
      isFile: true,
      isDirectory: false,
      name: file.name,
      fullPath: `/${file.name}`,
      file: (ok) => ok(file),
    };
    return {
      file,
      dataTransfer: {
        types: ["Files"],
        files: [file],
        items: [
          { kind: "file", webkitGetAsEntry: () => entry, getAsFile: () => file },
        ],
        getData: () => "",
      },
    };
  }

  async function folderRow(wrapper) {
    wrapper.vm.setTreeMode("folders");
    wrapper.vm.expandTreeKeys(["f:Book"]);
    await flushPromises();
    return wrapper.find('[data-testid="sidebar-folder-character"]');
  }

  async function folderSetRow(wrapper) {
    wrapper.vm.setTreeMode("folders");
    wrapper.vm.expandTreeKeys(["f:Book", "f:Book/Ada"]);
    await flushPromises();
    return wrapper.find('[data-testid="sidebar-folder-set"]');
  }

  async function nestedSetRow(wrapper) {
    wrapper.vm.expandTreeKeys([`c:${ADA.id}`]);
    await flushPromises();
    return rowByTitle(wrapper, `${ADAS_SET.name} (`);
  }

  it.each([
    ["a set row", (w) => rowByTitle(w, `${SET.name} (`), { setId: SET.id }],
    ["a set inside a person row", nestedSetRow, { setId: ADAS_SET.id }],
    ["a person row", (w) => rowByTitle(w, `${ADA.name} (`), { characterId: ADA.id }],
    ["a person in the Folders tree", folderRow, { characterId: ADA.id }],
    ["a set in the Folders tree", folderSetRow, { setId: ADAS_SET.id }],
  ])("on %s imports once, into it", async (_, findRow, options) => {
    mounted.push(mount(WindowImport));
    const wrapper = await mountSidebar({
      attachTo: document.body,
      stubs: { ImageImporter: ImporterStub },
    });
    mounted.push(wrapper);
    const row = await findRow(wrapper);
    const { file, dataTransfer } = fileDrop();

    await fire(row, "drop", dataTransfer);
    // The window handler awaits the DataTransfer walk before importing.
    await new Promise((resolve) => setTimeout(resolve, 0));
    await flushPromises();

    expect(startImport).toHaveBeenCalledTimes(1);
    expect(startImport.mock.calls[0][0]).toEqual([file]);
    expect(startImport.mock.calls[0][1]).toMatchObject(options);
    expect(startLocalImport).not.toHaveBeenCalled();
    wrapper.vm.setTreeMode("library");
  });

  it("on a person row keeps the project of the drop, though another is opened during the read", async () => {
    const wrapper = await mountSidebar({
      attachTo: document.body,
      stubs: { ImageImporter: ImporterStub },
    });
    mounted.push(wrapper);
    wrapper.vm.selectedProjectId = PROJECT.id;
    const dropped = wrapper.vm.onCharacterDrop(ADA.id, fileDrop());
    wrapper.vm.selectedProjectId = null;
    await dropped;

    expect(startImport.mock.calls[0][1]).toEqual({
      characterId: ADA.id,
      projectId: PROJECT.id,
    });
  });

  it.each([
    ["a project", PROJECT.id, { characterId: ADA.id, projectId: PROJECT.id }],
    ["Global", null, { characterId: ADA.id }],
  ])(
    "on a person under %s in the Folders tree does not join the project on screen",
    async (_, projectId, options) => {
      const folders = FOLDERS.map((f) => ({ ...f, project_id: projectId }));
      apiGet.mockImplementation((url) =>
        Promise.resolve(
          String(url).includes("/library/folders")
            ? { data: { folders } }
            : respond(url),
        ),
      );
      const wrapper = await mountSidebar({
        stubs: { ImageImporter: ImporterStub },
      });
      mounted.push(wrapper);
      const projectStore = useProjectStore();
      projectStore.projectViewMode = "project";
      projectStore.selectedProjectId = PROJECT.id + 1;
      await flushPromises();
      const row = await folderRow(wrapper);

      await fire(row, "drop", fileDrop().dataTransfer);
      await flushPromises();
      wrapper.vm.setTreeMode("library");

      expect(startImport.mock.calls.map(([, sent]) => sent)).toEqual([options]);
    },
  );

  it.each([
    ["a set row", `${SET.name} (`],
    ["a person row", `${ADA.name} (`],
  ])("of nothing importable on %s says so", async (_, title) => {
    mounted.push(mount(WindowImport));
    const wrapper = await mountSidebar({
      attachTo: document.body,
      stubs: { ImageImporter: ImporterStub },
    });
    mounted.push(wrapper);
    const { dataTransfer } = fileDrop("notes.docx", "application/octet-stream");

    await fire(rowByTitle(wrapper, title), "drop", dataTransfer);
    await new Promise((resolve) => setTimeout(resolve, 0));
    await flushPromises();

    expect(startImport).not.toHaveBeenCalled();
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      "None of those files are a supported image, video or archive.",
    ]);
  });

  it.each([
    ["a set row", `${SET.name} (`],
    ["a person row", `${ADA.name} (`],
  ])("of a model file on %s leaves it to the model shelf", async (_, title) => {
    mounted.push(mount(WindowImport));
    const wrapper = await mountSidebar({
      attachTo: document.body,
      stubs: { ImageImporter: ImporterStub },
    });
    mounted.push(wrapper);
    const files = [
      new File(["x"], "lora.safetensors"),
      new File(["{}"], "config.json", { type: "application/json" }),
    ];
    const dataTransfer = {
      types: ["Files"],
      files,
      items: files.map((file) => ({ kind: "file", getAsFile: () => file })),
      getData: () => "",
    };

    await fire(rowByTitle(wrapper, title), "drop", dataTransfer);
    await new Promise((resolve) => setTimeout(resolve, 0));
    await flushPromises();

    expect(startImport).not.toHaveBeenCalled();
    // In a browser tab the shelf can only say where to add it from.
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      expect.stringMatching(/^A model file has to be added/),
    ]);
  });

  it.each([
    ["a set row", `${SET.name} (`],
    ["a person row", `${ADA.name} (`],
  ])("of earlier drag-out copies on %s is reported once", async (_, title) => {
    await handedOutEarlier("/share-copies/0123abcd/101.png");
    mounted.push(mount(WindowImport));
    const wrapper = await mountSidebar({
      attachTo: document.body,
      stubs: { ImageImporter: ImporterStub },
    });
    mounted.push(wrapper);
    const { dataTransfer } = fileDrop("101.png", "image/png");

    await fire(rowByTitle(wrapper, title), "drop", dataTransfer);
    await new Promise((resolve) => setTimeout(resolve, 0));
    await flushPromises();

    expect(startImport).not.toHaveBeenCalled();
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      "Those are copies of pictures already in your library, so nothing was imported.",
    ]);
  });
});

// A dropped folder can hold files the browser will not hand over (moved away
// mid-drag, or no permission). The rows import the rest and say how many.
describe("sidebar rows say how many dropped items could not be read", () => {
  /** A folder drop: one readable picture, one the browser refuses. */
  function folderTransfer() {
    const fileEntry = (name, file) => ({
      isFile: true,
      isDirectory: false,
      name,
      fullPath: `/shoot/${name}`,
      file: (ok, fail) =>
        file ? ok(file) : fail?.(new DOMException("gone", "NotFoundError")),
    });
    const children = [
      fileEntry("keep.jpg", new File(["x"], "keep.jpg")),
      fileEntry("gone.jpg", null),
    ];
    const entry = {
      isFile: false,
      isDirectory: true,
      name: "shoot",
      fullPath: "/shoot",
      createReader: () => {
        let done = false;
        return {
          readEntries(cb) {
            if (done) return cb([]);
            done = true;
            cb(children);
          },
        };
      },
    };
    return {
      types: ["Files"],
      dropEffect: "",
      effectAllowed: "copy",
      files: [new File([], "shoot")],
      items: [{ kind: "file", webkitGetAsEntry: () => entry }],
      getData: () => "",
    };
  }
  const unreadableNotices = () =>
    useNoticeStore().notices.filter((n) => n.key === "import-unreadable-items");

  for (const [rowKind, title] of [
    ["set", `${SET.name} (`],
    ["person", `${ADA.name} (`],
  ]) {
    it(`warns once for a folder dropped on a ${rowKind} row, and imports the rest`, async () => {
      const startImport = vi.fn();
      const wrapper = await mountSidebar({
        stubs: {
          ImageImporter: { render: () => null, methods: { startImport } },
        },
      });
      await fire(rowByTitle(wrapper, title), "drop", folderTransfer());

      expect(startImport.mock.calls[0][0].map((f) => f.name)).toEqual([
        "keep.jpg",
      ]);
      expect(unreadableNotices().map((n) => [n.text, n.count])).toEqual([
        ["1 item could not be read and was skipped", 1],
      ]);
      wrapper.unmount();
    });
  }
});
