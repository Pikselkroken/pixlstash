// An editor opened again right after a save shows what was saved.
//
// Saving a set, a project or a person starts a read of the lists and does not
// wait for it. Until it lands, the row in the list still holds the old values.
// An editor filled from that row told the owner that a set they had just
// unlocked was locked, and saving it again would have written the old values
// back. These tests hold the list reads back, so the listed row stays old for
// as long as the assertions need.
//
// The three editors are the real ones: each notes its own save. The rest of
// the sidebar is a shallow mount, as in SideBarSmartSetReload.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";

const apiGet = vi.fn();
const apiPatch = vi.fn();
const apiPut = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef } = await import("vue");
  return {
    apiClient: {
      get: (...args) => apiGet(...args),
      post: vi.fn().mockResolvedValue({ data: {} }),
      patch: (...args) => apiPatch(...args),
      put: (...args) => apiPut(...args),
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
    currentRoute: { value: { query: {} } },
  }),
}));

import { useEntityListsStore } from "../../stores/useEntityListsStore";
import CharacterEditor from "../editors/CharacterEditor.vue";
import PictureSetEditor from "../editors/PictureSetEditor.vue";
import ProjectEditor from "../editors/ProjectEditor.vue";
import SideBar from "./SideBar.vue";

const SET = {
  id: 7,
  name: "Eval slice",
  description: "frozen",
  set_icon: "layers-triple",
  set_color: "#b0732b",
  project_ids: [3],
  locked: true,
};
const PROJECTS = [
  { id: 3, name: "Book", description: "First draft", image_count: 4 },
  { id: 4, name: "Film", description: "", image_count: 0 },
];
const PERSON = { id: 1, name: "Ada", description: "", project_ids: [3] };

/** Set while a test holds the list reads back, until `landLists`. */
let holdLists = false;
/** The reads held back, each a function that answers it. */
let heldReads = [];
/** What the server changed since the first read, per list. */
let changed = {};

function listAnswer(list) {
  const rows = { picture_sets: [SET], projects: PROJECTS, characters: [PERSON] };
  const [first, ...rest] = rows[list];
  return { data: [{ ...first, ...changed[list] }, ...rest.map((r) => ({ ...r }))] };
}

/** Let the lists arrive, with what the server holds by now. */
async function landLists(now) {
  changed = now;
  holdLists = false;
  heldReads.splice(0).forEach((answer) => answer());
  await settle();
}

function respond(url) {
  const path = String(url ?? "").split("?")[0];
  const list = /\/(picture_sets|projects|characters)$/.exec(path)?.[1];
  if (list && holdLists) {
    return new Promise((resolve) => {
      heldReads.push(() => resolve(listAnswer(list)));
    });
  }
  if (list) return listAnswer(list);
  if (path.includes("/summary")) return { data: { image_count: 0 } };
  return { data: [] };
}

const field = (tag) => ({
  props: ["modelValue", "disabled", "label"],
  emits: ["update:modelValue"],
  template: `<${tag} :data-label="label" :disabled="disabled" :value="modelValue"
    @input="$emit('update:modelValue', $event.target.value)" />`,
});

async function settle() {
  for (let i = 0; i < 5; i += 1) await flushPromises();
}

let wrapper;
afterEach(() => wrapper.unmount());

/** A mounted sidebar whose lists are loaded and whose next list reads hang. */
async function mountSidebar() {
  wrapper = mount(SideBar, {
    shallow: true,
    props: { backendUrl: "/api/v1" },
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
      stubs: {
        // The context menu is drawn on the page's body.
        teleport: false,
        CharacterEditor: false,
        CharacterFields: false,
        PictureSetEditor: false,
        ProjectEditor: false,
        AppDialog: {
          props: ["open"],
          template: `<div v-if="open"><slot /><slot name="footer" /></div>`,
        },
        AppInput: field("input"),
        AppTextarea: field("textarea"),
        AppSelect: {
          name: "AppSelect",
          props: ["modelValue", "disabled", "label", "options", "multiple"],
          emits: ["update:modelValue"],
          template: `<div />`,
        },
        AppButton: { template: `<button type="button"><slot /></button>` },
        Tooltip: { template: `<span><slot name="activator" :props="{}" /></span>` },
      },
    },
  });
  await settle();
  wrapper.vm.refreshSidebar();
  await settle();
  holdLists = true;
}

const nameOf = (editor) => editor.find('input[data-label="Name *"]');

async function save(editor) {
  await editor
    .findAll("button")
    .find((button) => button.text() === "Save")
    .trigger("click");
  await settle();
}

beforeEach(() => {
  setActivePinia(createPinia());
  window.localStorage.clear();
  holdLists = false;
  heldReads = [];
  changed = {};
  apiGet.mockReset().mockImplementation(async (url) => respond(url));
  apiPatch.mockReset().mockResolvedValue({ data: {} });
  apiPut.mockReset().mockResolvedValue({ data: {} });
});

describe("a set's editor, opened again before the list is read", () => {
  /** The row the menu hands over: still the old one. */
  function listedSet() {
    const row = useEntityListsStore().pictureSets[0];
    expect(row).toMatchObject({ locked: true, set_icon: SET.set_icon });
    return row;
  }

  it("is unlocked after its own save unlocked the set", async () => {
    await mountSidebar();
    wrapper.vm.openSetEditor(listedSet());
    await settle();
    const editor = wrapper.findComponent(PictureSetEditor);
    expect(nameOf(editor).element.disabled).toBe(true);

    await editor.find('input[type="checkbox"]').setValue(false);
    await save(editor);
    expect(editor.props("open")).toBe(false);

    wrapper.vm.openSetEditor(listedSet());
    await settle();
    expect(nameOf(editor).element.disabled).toBe(false);
    expect(editor.find('input[type="checkbox"]').element.checked).toBe(false);
    // What the save did not send is still the row's.
    expect(nameOf(editor).element.value).toBe(SET.name);
  });

  it("is unlocked after the menu unlocked the set", async () => {
    await mountSidebar();
    await wrapper.vm.toggleSetLock(listedSet());
    wrapper.vm.openSetEditor(listedSet());
    await settle();
    const editor = wrapper.findComponent(PictureSetEditor);
    expect(nameOf(editor).element.disabled).toBe(false);
  });

  it("shows the colour the menu gave the set", async () => {
    await mountSidebar();
    await wrapper.vm.applySetAppearance(SET.id, null, "#4a7a5c");
    wrapper.vm.openSetEditor(listedSet());
    await settle();
    expect(wrapper.vm.setEditorSet.set_color).toBe("#4a7a5c");
  });

  it("shows the projects the add menu gave it after a save", async () => {
    await mountSidebar();
    const editor = wrapper.findComponent(PictureSetEditor);
    await wrapper.vm.toggleSetLock(listedSet());
    wrapper.vm.openSetEditor(listedSet());
    await settle();
    await save(editor);

    wrapper.vm.menuProjectId = 4;
    await wrapper.vm.toggleSetProjectMembership(SET.id);
    wrapper.vm.openSetEditor(listedSet());
    await settle();
    expect(
      editor.findComponent({ name: "AppSelect" }).props("modelValue"),
    ).toEqual(["3", "4"]);
  });

  it("is locked again when the save was refused", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    await mountSidebar();
    apiPatch.mockRejectedValue(new Error("refused"));
    await wrapper.vm.toggleSetLock(listedSet());
    wrapper.vm.openSetEditor(listedSet());
    await settle();
    expect(
      nameOf(wrapper.findComponent(PictureSetEditor)).element.disabled,
    ).toBe(true);
  });
});

it("a project's editor, opened again before the list is read, shows the saved name", async () => {
  await mountSidebar();
  const listed = () => useEntityListsStore().projects[0];
  apiPut.mockResolvedValue({
    data: { id: 3, name: "Novel", description: "First draft", image_count: null },
  });
  wrapper.vm.openProjectEditor(listed());
  await settle();
  const editor = wrapper.findComponent(ProjectEditor);
  await nameOf(editor).setValue("Novel");
  await save(editor);
  expect(editor.props("open")).toBe(false);

  expect(listed().name).toBe("Book");
  wrapper.vm.openProjectEditor(listed());
  await settle();
  expect(nameOf(editor).element.value).toBe("Novel");
  // The answer to a save has no picture count, so the row keeps its own.
  expect(editor.props("project").image_count).toBe(4);
});

describe("a person's editor, opened again before the list is read", () => {
  const listed = () => useEntityListsStore().characters[0];

  it("shows the saved name", async () => {
    await mountSidebar();
    apiPatch.mockResolvedValue({
      data: { status: "success", character: { ...PERSON, name: "Grace" } },
    });
    wrapper.vm.openCharacterEditor(listed());
    await settle();
    const editor = wrapper.findComponent(CharacterEditor);
    await nameOf(editor).setValue("Grace");
    await save(editor);
    wrapper.vm.closeCharacterEditor();
    await settle();

    expect(listed().name).toBe("Ada");
    wrapper.vm.openCharacterEditor(listed());
    await settle();
    expect(nameOf(editor).element.value).toBe("Grace");
  });

  it("shows the projects the add menu gave them", async () => {
    await mountSidebar();
    apiPatch.mockResolvedValue({
      data: { status: "success", character: { ...PERSON } },
    });
    wrapper.vm.openCharacterEditor(listed());
    await settle();
    const editor = wrapper.findComponent(CharacterEditor);
    await save(editor);
    wrapper.vm.closeCharacterEditor();

    wrapper.vm.menuProjectId = 4;
    await wrapper.vm.toggleCharacterProjectMembership(PERSON.id);
    wrapper.vm.openCharacterEditor(listed());
    await settle();
    expect(editor.props("character").project_ids).toEqual([3, 4]);
  });
});

describe("a menu opened before the list is read", () => {
  const openMenu = async (type, row) => {
    wrapper.vm.openSidebarCtxMenu(type, row, { clientX: 0, clientY: 0 });
    await settle();
  };
  const menuItem = (text) =>
    [...document.querySelectorAll(".sidebar-ctx-menu button.ctx-item")].find(
      (button) =>
        // The icon's name comes first in the text of a stubbed icon.
        button.textContent.trim().replace(/^mdi-\S+\s*/, "").startsWith(text),
    );

  it("offers what the set just unlocked allows", async () => {
    await mountSidebar();
    const [row] = useEntityListsStore().pictureSets;
    await openMenu("set", row);
    expect(menuItem("Delete").disabled).toBe(true);
    menuItem("Unlock set").click();
    await settle();

    await openMenu("set", row);
    expect(row.locked).toBe(true);
    expect(menuItem("Delete").disabled).toBe(false);
    expect(menuItem("Lock set")).toBeTruthy();
  });

  it.each([
    ["set", "pictureSets", "picture_sets", PictureSetEditor],
    ["project", "projects", "projects", ProjectEditor],
    ["character", "characters", "characters", CharacterEditor],
  ])(
    "opens the %s's editor on the row that landed while it was open",
    async (type, kind, list, Editor) => {
      await mountSidebar();
      const store = useEntityListsStore();
      wrapper.vm.refreshSidebar();
      await openMenu(type, store[kind][0]);

      await landLists({ [list]: { name: "Renamed", locked: false } });
      menuItem("Edit").click();
      await settle();
      const name = nameOf(wrapper.findComponent(Editor)).element;
      expect(name.value).toBe("Renamed");
      expect(name.disabled).toBe(false);
    },
  );
});
