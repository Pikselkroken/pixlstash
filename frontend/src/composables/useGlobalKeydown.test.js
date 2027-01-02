// useGlobalKeydown - where the undo chord is allowed to act.
//
// The handler's own invariant is that every undo raises a receipt, which is why
// it already declines behind a modal scrim. The model shelf is the same rule
// reached from the other side: it mounts no `ActionReceipt` and no
// `UndoControl`, so an undo fired there would revert a library action taken on
// a screen the reader has left, with nothing on this one to say so. These tests
// pin the positive control beside the negative - over-declining would be its
// own regression.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { ref } from "vue";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

import { SHELF_NO_UNDO_KEY, useGlobalKeydown } from "./useGlobalKeydown";
import { useNoticeStore } from "../stores/useNoticeStore";
import { useOperationStore } from "../stores/useOperationStore";
import { useSearchStore } from "../stores/useSearchStore";

/** A host component whose only job is to install the listener. */
const Host = {
  setup() {
    useGlobalKeydown({
      gridContainer: ref(null),
      sidebarRef: ref(null),
      shortcutsDialogOpen: ref(false),
    });
    return () => null;
  },
};

let wrapper;
let store;
let notices;

function press(key, init = {}) {
  window.dispatchEvent(
    new KeyboardEvent("keydown", {
      key,
      ctrlKey: true,
      bubbles: true,
      ...init,
    }),
  );
}

/** Mount the shelf's root signal - the class `ModelShelf.vue` renders. */
function mountShelfMarker(className = "shelf") {
  const el = document.createElement("div");
  el.className = className;
  document.body.appendChild(el);
  return el;
}

beforeEach(() => {
  setActivePinia(createPinia());
  store = useOperationStore();
  notices = useNoticeStore();
  vi.spyOn(store, "undo").mockResolvedValue(undefined);
  vi.spyOn(store, "redo").mockResolvedValue(undefined);
  wrapper = mount(Host, { attachTo: document.body });
});

afterEach(() => {
  wrapper?.unmount();
  document.body.innerHTML = "";
  vi.restoreAllMocks();
});

describe("the undo chord", () => {
  it("undoes and redoes from a narrating view, silently", () => {
    press("z");
    expect(store.undo).toHaveBeenCalledTimes(1);
    press("y");
    expect(store.redo).toHaveBeenCalledTimes(1);
    press("z", { shiftKey: true });
    expect(store.redo).toHaveBeenCalledTimes(2);
    // The receipt narrates a real undo; a notice here would be a second voice.
    expect(notices.notices).toHaveLength(0);
  });

  it("takes a live local receipt's action on the shelf ahead of the log", async () => {
    mountShelfMarker();
    const undo = vi.fn().mockResolvedValue(true);
    const redo = vi.fn().mockResolvedValue({});
    store.setLocalReceiptHost(true);
    store.showLocalReceipt({ summary: "Added", icon: "mdi-plus", undo, redo });
    press("y");
    expect(undo).not.toHaveBeenCalled();
    // The wrong direction says which way works, never "not undoable".
    expect(notices.notices.at(-1).text).toContain(
      "Undo takes that change back",
    );
    expect(notices.notices.at(-1).key).toBe(SHELF_NO_UNDO_KEY);
    press("z");
    await vi.waitFor(() => expect(store.receipt?.mode).toBe("undone"));
    expect(undo).toHaveBeenCalledTimes(1);
    press("y");
    await vi.waitFor(() => expect(redo).toHaveBeenCalledTimes(1));
    expect(store.undo).not.toHaveBeenCalled();
    expect(store.redo).not.toHaveBeenCalled();
  });

  // Every grid-replacing destination now carries UndoControl (in
  // TbGlobalActions) and an ActionReceipt, so the chord acts there as it does
  // on the grid. They used to decline (#1415) because they had neither.
  it.each([
    ["the model shelf", "shelf"],
    ["the Workflows grid", "wfv"],
    ["Moves", "mv"],
    ["Insights", "ins"],
  ])("undoes and redoes on %s, silently", (_name, className) => {
    mountShelfMarker(className);
    press("z");
    expect(store.undo).toHaveBeenCalledTimes(1);
    press("z", { shiftKey: true });
    expect(store.redo).toHaveBeenCalledTimes(1);
    expect(notices.notices).toHaveLength(0);
  });
});

describe("Escape and the sidebar's Find in library (#2448)", () => {
  let sidebar;
  let host;

  beforeEach(() => {
    sidebar = { clearFind: vi.fn(() => true) };
    const sidebarRef = ref(sidebar);
    host = mount(
      {
        setup() {
          useGlobalKeydown({
            gridContainer: ref(null),
            sidebarRef,
            shortcutsDialogOpen: ref(false),
          });
          return () => null;
        },
      },
      { attachTo: document.body },
    );
  });

  afterEach(() => host.unmount());

  it("clears Find from anywhere outside a text field", () => {
    press("Escape", { ctrlKey: false });
    expect(sidebar.clearFind).toHaveBeenCalled();
  });

  it("leaves it alone while typing elsewhere or under a dialog", () => {
    const input = document.createElement("input");
    document.body.appendChild(input);
    input.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
    );
    expect(sidebar.clearFind).not.toHaveBeenCalled();

    const overlay = document.createElement("div");
    overlay.className = "v-overlay--active";
    overlay.innerHTML = '<div class="v-overlay__scrim"></div>';
    document.body.appendChild(overlay);
    press("Escape", { ctrlKey: false });
    expect(sidebar.clearFind).not.toHaveBeenCalled();
  });
});

describe("F1 is the Guide, ? is Keyboard shortcuts (#2825)", () => {
  let openGuide;
  let shortcuts;
  let host;

  beforeEach(() => {
    openGuide = vi.fn();
    shortcuts = ref(false);
    host = mount(
      {
        setup() {
          useGlobalKeydown({
            gridContainer: ref(null),
            sidebarRef: ref(null),
            shortcutsDialogOpen: shortcuts,
            openGuide,
          });
          return () => null;
        },
      },
      { attachTo: document.body },
    );
  });

  afterEach(() => host.unmount());

  it("F1 opens the Guide and leaves the shortcuts closed", () => {
    press("F1", { ctrlKey: false });
    expect(openGuide).toHaveBeenCalledTimes(1);
    expect(shortcuts.value).toBe(false);
  });

  it("F1 in a text field leaves the page alone", () => {
    const input = document.createElement("input");
    document.body.appendChild(input);
    input.dispatchEvent(
      new KeyboardEvent("keydown", { key: "F1", bubbles: true }),
    );
    input.remove();
    expect(openGuide).not.toHaveBeenCalled();
  });

  it("? toggles the shortcuts and does not open the Guide", () => {
    press("?", { ctrlKey: false });
    expect(shortcuts.value).toBe(true);
    expect(openGuide).not.toHaveBeenCalled();
  });

  // The lightbox owns the keyboard, but not the help sheet: the shortcuts
  // button over it says "(?)". The undo chord stays the lightbox's.
  it("? opens the shortcuts over the lightbox, and nothing else does", () => {
    const lightbox = mountShelfMarker("lightbox");
    vi.spyOn(useOperationStore(), "undo").mockResolvedValue(undefined);
    press("z");
    expect(useOperationStore().undo).not.toHaveBeenCalled();
    press("?", { ctrlKey: false, shiftKey: true });
    lightbox.remove();
    expect(shortcuts.value).toBe(true);
  });
});

// A key pressed in a dialog or a menu is that overlay's. Vuetify lets the keys
// bubble to the window, where Home or PageDown scrolled the grid behind it, F
// moved focus to the search field and Ctrl+Z undid a library change.
describe("the app's shortcuts behind a dialog or menu", () => {
  let grid;
  let shortcutsDialogOpen;
  let host;
  let searchFocus;

  beforeEach(() => {
    grid = { onGlobalKeyPress: vi.fn() };
    shortcutsDialogOpen = ref(false);
    host = mount(
      {
        setup() {
          useGlobalKeydown({
            gridContainer: ref(grid),
            sidebarRef: ref(null),
            shortcutsDialogOpen,
          });
          return () => null;
        },
      },
      { attachTo: document.body },
    );
    searchFocus = vi.spyOn(useSearchStore(), "requestSearchFocus");
  });

  afterEach(() => host.unmount());

  /** An open Vuetify overlay holding one button; a menu has no scrim. */
  function openOverlay(className, { scrim = false } = {}) {
    const overlay = document.createElement("div");
    overlay.className = `v-overlay v-overlay--active ${className}`;
    overlay.innerHTML =
      (scrim ? '<div class="v-overlay__scrim"></div>' : "") +
      '<div class="v-overlay__content"><button type="button">Item</button></div>';
    document.body.appendChild(overlay);
    return overlay.querySelector("button");
  }

  function pressOn(target, key, init = {}) {
    const event = new KeyboardEvent("keydown", {
      key,
      bubbles: true,
      cancelable: true,
      ...init,
    });
    target.dispatchEvent(event);
    return event;
  }

  it("leaves a key pressed inside an overlay to the overlay", () => {
    const item = openOverlay("v-menu");
    for (const key of ["Home", "PageDown", "f", "?"]) pressOn(item, key);
    pressOn(item, "z", { ctrlKey: true });

    expect(grid.onGlobalKeyPress).not.toHaveBeenCalled();
    expect(searchFocus).not.toHaveBeenCalled();
    expect(shortcutsDialogOpen.value).toBe(false);
    expect(store.undo).not.toHaveBeenCalled();
  });

  it("leaves keys to an open modal dialog", () => {
    openOverlay("v-dialog", { scrim: true });
    const presses = ["Home", "End", "PageUp", "PageDown", "f", "?"].map((key) =>
      pressOn(document.body, key),
    );

    expect(grid.onGlobalKeyPress).not.toHaveBeenCalled();
    expect(searchFocus).not.toHaveBeenCalled();
    expect(shortcutsDialogOpen.value).toBe(false);
    expect(presses.some((event) => event.defaultPrevented)).toBe(false);
  });

  it("still handles a key on the grid with no dialog open", () => {
    pressOn(document.body, "PageDown");
    pressOn(document.body, "f");
    pressOn(document.body, "?");

    expect(grid.onGlobalKeyPress).toHaveBeenCalledWith(
      "PageDown",
      expect.any(KeyboardEvent),
    );
    expect(searchFocus).toHaveBeenCalled();
    expect(shortcutsDialogOpen.value).toBe(true);

    // The keyboard-help sheet is a dialog too; its own key still closes it.
    const button = openOverlay("v-dialog", { scrim: true });
    pressOn(button, "?");
    expect(shortcutsDialogOpen.value).toBe(false);
  });
});

describe("Alt+Left and Alt+Right in the desktop app", () => {
  /** An app entry with history both ways, as the router records it. */
  function onEntry({ back = "/", forward = "/guide" } = {}) {
    window.history.replaceState({ back, current: "/scrapheap", forward }, "");
  }

  function pressAlt(key, init = {}) {
    const event = new KeyboardEvent("keydown", {
      key,
      altKey: true,
      bubbles: true,
      cancelable: true,
      ...init,
    });
    (init.target ?? document.body).dispatchEvent(event);
    return event;
  }

  let goBack;
  let goForward;
  beforeEach(() => {
    window.pixlstashDesktop = {};
    vi.stubGlobal("navigator", {
      userAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    });
    goBack = vi.spyOn(window.history, "back").mockImplementation(() => {});
    goForward = vi
      .spyOn(window.history, "forward")
      .mockImplementation(() => {});
    onEntry();
  });

  afterEach(() => {
    delete window.pixlstashDesktop;
    vi.unstubAllGlobals();
    window.history.replaceState(null, "");
  });

  it("goes back and forward, as the mouse buttons do", () => {
    expect(pressAlt("ArrowLeft").defaultPrevented).toBe(true);
    expect(goBack).toHaveBeenCalledTimes(1);
    expect(pressAlt("ArrowRight").defaultPrevented).toBe(true);
    expect(goForward).toHaveBeenCalledTimes(1);
  });

  it("goes back from inside an open dialog, so the dialog can close", () => {
    const overlay = document.createElement("div");
    overlay.className = "v-overlay v-overlay--active";
    overlay.innerHTML =
      '<div class="v-overlay__scrim"></div>' +
      '<div class="v-overlay__content"><button type="button">OK</button></div>';
    document.body.appendChild(overlay);
    pressAlt("ArrowLeft", { target: overlay.querySelector("button") });
    expect(goBack).toHaveBeenCalledTimes(1);
  });

  it("stays inside the app's own history", () => {
    onEntry({ back: null, forward: null });
    expect(pressAlt("ArrowLeft").defaultPrevented).toBe(false);
    expect(pressAlt("ArrowRight").defaultPrevented).toBe(false);
    expect(goBack).not.toHaveBeenCalled();
    expect(goForward).not.toHaveBeenCalled();
  });

  it("leaves a text field, a held key and other chords alone", () => {
    const field = document.createElement("input");
    document.body.appendChild(field);
    field.focus();
    pressAlt("ArrowLeft", { target: field });
    field.blur();
    pressAlt("ArrowLeft", { repeat: true });
    pressAlt("ArrowLeft", { shiftKey: true });
    pressAlt("ArrowLeft", { ctrlKey: true });
    expect(goBack).not.toHaveBeenCalled();
  });

  it("leaves the keys to a focused control that took them", () => {
    const box = document.createElement("button");
    document.body.appendChild(box);
    pressAlt("ArrowLeft", { target: box });
    expect(goBack).toHaveBeenCalledTimes(1);
    box.addEventListener("keydown", (event) => event.preventDefault());
    pressAlt("ArrowLeft", { target: box });
    pressAlt("ArrowRight", { target: box });
    expect(goBack).toHaveBeenCalledTimes(1);
    expect(goForward).not.toHaveBeenCalled();
  });

  it("leaves the keys to a browser and to macOS", () => {
    delete window.pixlstashDesktop;
    pressAlt("ArrowLeft");
    window.pixlstashDesktop = {};
    vi.stubGlobal("navigator", {
      userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)",
    });
    pressAlt("ArrowLeft");
    expect(goBack).not.toHaveBeenCalled();
  });
});
