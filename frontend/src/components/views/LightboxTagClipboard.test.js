// Keys in the lightbox (#2139): a bare digit rates and Ctrl+2 does not;
// Ctrl+V pastes the copied tags wherever focus is, except a text field; an
// input method's Escape in the New person dialog is the input method's.

import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

import { computed } from "vue";
import Lightbox from "./Lightbox.vue";
import { isReadOnly } from "../../utils/apiClient";
import { useEntityListsStore } from "../../stores/useEntityListsStore";
import { useLockedSetsStore } from "../../stores/useLockedSetsStore";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useSidebarStore } from "../../stores/useSidebarStore";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";

enableAutoUnmount(afterEach);

const getMock = vi.fn(async () => ({ data: [] }));

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
    onSessionReset: () => () => {},
    sessionContext: { value: null },
    apiClient: { get: (...a) => getMock(...a), post: vi.fn(), delete: vi.fn() },
    appendShareToken: (u) => u,
    isReadOnly: ref(false),
    setRequestClientId: vi.fn(),
  };
});

vi.mock("../../api/operations", () => ({
  listOperations: vi.fn().mockResolvedValue([]),
  getUndoState: vi.fn().mockResolvedValue({ can_undo: true, can_redo: true }),
  undoLastOperation: vi.fn().mockResolvedValue({ operations: [] }),
  redoOperation: vi.fn().mockResolvedValue({ operations: [] }),
  undoOperation: vi.fn().mockResolvedValue({ operations: [] }),
  undoBatch: vi.fn().mockResolvedValue({ operations: [] }),
}));

const pasteTags = vi.fn();
const switchTag = vi.fn();
const chooseKeyTag = vi.fn();
const addToLastSet = vi.fn();
const toggleMenu = vi.fn();

// Info's one-picture view, reduced to what the lightbox's keys reach into.
// Escape, Delete and Ctrl+C on selected chips are RailTags' own
// (RailTags.test.js).
const RailPictureStub = {
  template: "<div />",
  setup(_, { expose }) {
    expose({ pasteTags, switchTag, chooseKeyTag, focusFaceRow: vi.fn() });
  },
};

// The Set menu's shared last set, where the lightbox's G reads it.
const AddToEntityControlStub = {
  props: ["type", "disabled"],
  template: "<div class='filing' :data-type='type' :data-disabled='disabled' />",
  setup(_, { expose }) {
    const lists = useEntityListsStore();
    expose({
      lastUsedSet: computed(() => lists.lastUsedSet),
      addToLastSet,
      toggleMenu,
    });
  },
};

const STUBS = {
  RailPicture: RailPictureStub,
  LightboxFilmstrip: true,
  LightboxDescriptionPanel: true,
  AddToEntityControl: AddToEntityControlStub,
  CharacterEditor: true,
  StarRatingOverlay: true,
  PluginParametersUI: true,
  "v-icon": true,
  "v-menu": true,
  // The Set menu sits in a tooltip's activator slot.
  "v-tooltip": {
    template: "<div><slot name='activator' :props='{}' /></div>",
  },
};

const flush = () => new Promise((r) => setTimeout(r, 0));

async function openLightbox(picture = {}, props = {}) {
  const wrapper = mount(Lightbox, {
    props: {
      open: false,
      initialImageId: 7,
      allImages: [{ id: 7, format: "jpg", tags: [], score: 0, ...picture }],
      backendUrl: "http://test",
      tagUpdate: { key: 0, pictureIds: [] },
      descriptionUpdate: { key: 0, pictureIds: [] },
      smartScoreUpdate: { key: 0, pictureIds: [] },
      ...props,
    },
    global: { stubs: STUBS },
    attachTo: document.body,
  });
  await wrapper.setProps({ open: true });
  await flush();
  await flush();
  return wrapper;
}

function press(key, init = {}, target = window) {
  const event = new KeyboardEvent("keydown", {
    key,
    bubbles: true,
    cancelable: true,
    ...init,
  });
  target.dispatchEvent(event);
  return event;
}

beforeEach(() => {
  setActivePinia(createPinia());
  for (const fn of [pasteTags, switchTag, chooseKeyTag, addToLastSet, toggleMenu]) {
    fn.mockReset();
  }
});

describe("Lightbox - the left-hand keys (#3898)", () => {
  async function openWithTags(tags = [["portfolio", "hero"], "retouch"]) {
    const wrapper = await openLightbox();
    useUserPrefsStore().hydrateTagShortcuts({ tag_shortcuts: tags });
    useEntityListsStore().lastUsedSet = { id: 3, name: "Calendar 2027" };
    await flush();
    return wrapper;
  }

  /** What X, Q, R and G did, and forget it. */
  function took(wrapper) {
    const did = {
      deleted: (wrapper.emitted("delete-picture") || []).length,
      tagged: switchTag.mock.calls.length + chooseKeyTag.mock.calls.length,
      added: addToLastSet.mock.calls.length + toggleMenu.mock.calls.length,
    };
    delete wrapper.emitted()["delete-picture"];
    for (const fn of [switchTag, chooseKeyTag, addToLastSet, toggleMenu]) fn.mockClear();
    return did;
  }
  const NOTHING = { deleted: 0, tagged: 0, added: 0 };
  function pressAll(init, target) {
    for (const key of ["x", "q", "r", "g"]) press(key, init, target);
  }

  it("X deletes, Q and R switch their tags and G adds to the last set", async () => {
    const wrapper = await openWithTags();
    press("x");
    const [[picture, options]] = wrapper.emitted("delete-picture");
    expect(picture.id).toBe(7);
    expect(options).toEqual({ repeat: false });
    press("q");
    press("R");
    expect(switchTag.mock.calls).toEqual([
      [7, ["portfolio", "hero"]],
      [7, ["retouch"]],
    ]);
    press("g");
    expect(addToLastSet).toHaveBeenCalledTimes(1);
    expect(toggleMenu).not.toHaveBeenCalled();
  });

  it("acts once on a held key, and only on the bare letter", async () => {
    const wrapper = await openWithTags();
    pressAll({ repeat: true });
    for (const mod of ["ctrlKey", "shiftKey", "altKey", "metaKey"]) {
      pressAll({ [mod]: true });
    }
    expect(took(wrapper)).toEqual(NOTHING);
    pressAll();
    expect(took(wrapper)).toEqual({ deleted: 1, tagged: 2, added: 1 });
  });

  it("does nothing in a text field or for a guest", async () => {
    const wrapper = await openWithTags();
    const field = document.createElement("input");
    document.body.appendChild(field);
    pressAll({}, field);
    field.remove();
    expect(took(wrapper)).toEqual(NOTHING);
    isReadOnly.value = true;
    try {
      await flush();
      pressAll();
    } finally {
      isReadOnly.value = false;
    }
    expect(took(wrapper)).toEqual(NOTHING);
  });

  it.each([
    ["a Vuetify menu", "v-overlay--active v-menu"],
    ["the picture's menu", "image-ctx-menu"],
  ])("does nothing under %s, and a tooltip is no menu", async (_name, classes) => {
    const wrapper = await openWithTags();
    const over = document.createElement("div");
    document.body.appendChild(over);
    try {
      over.className = classes;
      pressAll();
      expect(took(wrapper)).toEqual(NOTHING);
      over.className = "v-overlay--active v-tooltip";
      pressAll();
      expect(took(wrapper)).toEqual({ deleted: 1, tagged: 2, added: 1 });
    } finally {
      over.remove();
    }
  });

  // No ComfyUI here, so Extend and Rectangle do not take X and R.
  it("X, Q and R do nothing on the Edit tab, where no tool takes them", async () => {
    const wrapper = await openWithTags();
    useSidebarStore().lightboxRailOpen = true;
    press("e");
    await flush();
    expect(wrapper.vm.paintActive).toBe(true);
    pressAll();
    expect(took(wrapper)).toEqual({ ...NOTHING, added: 1 });
  });

  it("leaves a locked picture's tags alone", async () => {
    const wrapper = await openWithTags();
    useLockedSetsStore().sets = [{ id: 3, name: "Frozen", picture_ids: [7] }];
    await flush();
    press("q");
    press("r");
    expect(took(wrapper)).toEqual(NOTHING);
  });

  it("Q with no tag opens the pane and asks; before the tags load it waits", async () => {
    await openLightbox();
    useSidebarStore().lightboxRailOpen = false;
    press("q");
    expect(chooseKeyTag).not.toHaveBeenCalled();
    useUserPrefsStore().hydrateTagShortcuts({ tag_shortcuts: ["", ""] });
    press("q");
    expect(useSidebarStore().lightboxRailOpen).toBe(true);
    expect(chooseKeyTag.mock.calls).toEqual([[0, 7]]);
    expect(switchTag).not.toHaveBeenCalled();
  });

  it("G with no set used yet opens the Set menu", async () => {
    await openLightbox();
    press("g");
    expect(toggleMenu).toHaveBeenCalledTimes(1);
    expect(addToLastSet).not.toHaveBeenCalled();
  });

  it("G on a stacked picture says to unstack it, as the greyed control does", async () => {
    await openLightbox({ stack_id: 5, stack_count: 3, stack_position: 0 });
    useEntityListsStore().lastUsedSet = { id: 3, name: "Calendar 2027" };
    press("g");
    expect(addToLastSet).not.toHaveBeenCalled();
    expect(toggleMenu).not.toHaveBeenCalled();
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      expect.stringContaining("Unstack first"),
    ]);
  });

  it("refreshes the pictures a tag change names, not the one on screen", async () => {
    const wrapper = await openLightbox();
    wrapper.findComponent(RailPictureStub).vm.$emit("tags-applied", {
      tag: "portfolio",
      pictureIds: [42],
      action: "add",
    });
    expect(
      wrapper.emitted("lightbox-change").map(([change]) => change.imageId),
    ).toEqual([42]);
  });
});

// The server files a stack as a whole, so Set, Project and G stay locked on
// every picture of one. Its count is on the cover alone.
describe("Lightbox - Set and Project on a picture of a stack", () => {
  const member = (id, extra = {}) => ({
    id,
    format: "jpg",
    tags: [],
    score: 0,
    stack_id: 5,
    stack_position: id - 7,
    ...extra,
  });
  const cover = member(7, { stack_count: 3 });
  const loose = { id: 20, format: "jpg", tags: [], score: 0 };

  beforeEach(() => {
    getMock.mockImplementation(async (url) => {
      if (url === "/stacks/5/pictures") {
        return { data: [member(7), member(8), member(9)] };
      }
      const id = Number(/^\/pictures\/(\d+)\/metadata/.exec(url)?.[1]);
      if (id === 8) return { data: { ...member(8), description: null } };
      return { data: [] };
    });
  });
  afterEach(() => {
    getMock.mockImplementation(async () => ({ data: [] }));
  });

  async function open(props) {
    const wrapper = await openLightbox({}, props);
    useEntityListsStore().lastUsedSet = { id: 3, name: "Calendar 2027" };
    await flush();
    return wrapper;
  }

  /** What Set, Project and G do on the picture on screen. */
  function filing(wrapper) {
    addToLastSet.mockClear();
    press("g");
    const disabled = Object.fromEntries(
      wrapper
        .findAll(".filing")
        .map((n) => [n.attributes("data-type"), n.attributes("data-disabled")]),
    );
    return {
      id: Number(wrapper.vm.image.id),
      set: disabled.set,
      project: disabled.project,
      filedByG: addToLastSet.mock.calls.length,
    };
  }
  const LOCKED = { set: "true", project: "true", filedByG: 0 };
  const FREE = { set: "false", project: "false", filedByG: 1 };

  it("stay locked on the later pictures of a stack opened in the grid", async () => {
    const wrapper = await open({
      allImages: [cover, member(8), member(9), loose],
      initialExpandedStackIds: ["5"],
    });
    expect(filing(wrapper)).toEqual({ id: 7, ...LOCKED });
    press("ArrowRight");
    await flush();
    expect(filing(wrapper)).toEqual({ id: 8, ...LOCKED });
    press("ArrowRight");
    await flush();
    expect(filing(wrapper)).toEqual({ id: 9, ...LOCKED });
    press("ArrowRight");
    await flush();
    expect(filing(wrapper)).toEqual({ id: 20, ...FREE });
  });

  it("stay locked on a picture stepped to inside a closed stack", async () => {
    const wrapper = await open({ allImages: [cover, loose] });
    press("ArrowRight", { shiftKey: true });
    await flush();
    expect(filing(wrapper)).toEqual({ id: 8, ...LOCKED });
  });

  it("are locked under the Random sort, which lists every picture without a count", async () => {
    const wrapper = await open({
      allImages: [member(9), loose, member(7), member(8)],
      foldsStacks: false,
    });
    expect(filing(wrapper)).toEqual({ id: 7, ...LOCKED });
  });

  it("are locked on a later picture opened by its id over the folded grid", async () => {
    const wrapper = await open({
      allImages: [cover, loose],
      initialImageId: "8",
    });
    await flush();
    expect(filing(wrapper)).toEqual({ id: 8, ...LOCKED });
    expect(wrapper.find(".lightbox-stack-chip").text()).toContain(
      "2 / 3 in this stack",
    );
  });

  it("are locked under the Random sort when a filter hides the rest of the stack", async () => {
    const wrapper = await open({
      allImages: [member(8), loose],
      foldsStacks: false,
      initialImageId: "8",
    });
    expect(filing(wrapper)).toEqual({ id: 8, ...LOCKED });
    press("ArrowRight");
    await flush();
    expect(filing(wrapper)).toEqual({ id: 20, ...FREE });
  });

  it("are locked on a picture opened by its address with its stack outside the view", async () => {
    const wrapper = await open({ allImages: [loose], initialImageId: "8" });
    await flush();
    expect(filing(wrapper)).toEqual({ id: 8, ...LOCKED });
  });

  it("are free on a stack with one picture left", async () => {
    const wrapper = await open({
      allImages: [member(7, { stack_count: 1 }), loose],
    });
    expect(filing(wrapper)).toEqual({ id: 7, ...FREE });
  });
});

describe("Lightbox - star keys", () => {
  it("a bare digit rates the picture and Ctrl+2 does not", async () => {
    const wrapper = await openLightbox();
    press("2", { code: "Digit2", ctrlKey: true });
    expect(wrapper.emitted("apply-score")).toBeUndefined();
    press("2", { code: "Digit2" });
    expect(wrapper.emitted("apply-score")).toHaveLength(1);
  });
});

describe("Lightbox - Ctrl+V", () => {
  it("pastes the copied tags with nothing in particular focused", async () => {
    await openLightbox();
    const event = press("v", { code: "KeyV", ctrlKey: true });
    expect(pasteTags).toHaveBeenCalledTimes(1);
    expect(event.defaultPrevented).toBe(true);
  });

  it("still pastes while some text on the page is selected", async () => {
    await openLightbox();
    const text = document.createElement("p");
    text.textContent = "a description";
    document.body.appendChild(text);
    window.getSelection().selectAllChildren(text);
    try {
      press("v", { code: "KeyV", ctrlKey: true });
    } finally {
      window.getSelection().removeAllRanges();
      text.remove();
    }
    expect(pasteTags).toHaveBeenCalledTimes(1);
  });

  it("leaves a text field its own paste", async () => {
    await openLightbox();
    const input = document.createElement("input");
    document.body.appendChild(input);
    try {
      const event = press("v", { code: "KeyV", ctrlKey: true }, input);
      expect(event.defaultPrevented).toBe(false);
    } finally {
      input.remove();
    }
    expect(pasteTags).not.toHaveBeenCalled();
  });
});

describe("Lightbox - Escape in the New person dialog", () => {
  // Firefox flags a composition's keys `isComposing`; others send keyCode 229.
  // An Escape in the name field then cancels the composition, not the dialog.
  it("leaves an input method's Escape to it, and closes on a plain one", async () => {
    const wrapper = await openLightbox();
    wrapper
      .findComponent(RailPictureStub)
      .vm.$emit("create-person", { id: 5 }, "Alice");
    await flush();
    const editor = () => wrapper.findComponent({ name: "CharacterEditor" });
    expect(editor().props("open")).toBe(true);

    const field = document.createElement("input");
    editor().element.appendChild(field);
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      press("Escape", init, field);
      await flush();
      expect(editor().props("open")).toBe(true);
    }
    press("Escape", {}, field);
    await flush();
    expect(editor().props("open")).toBe(false);
  });
});
