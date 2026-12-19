// The grid context menu's side of #759. The three Add-to controls own their own
// keyboard once open (AddToEntityControl.test.js covers that); the menu only has
// to let them be reached and then get out of the way:
//
// * its roving focus must include the `.ate-btn` triggers, which are not
//   `.ctx-item` - while it walked `.ctx-item` alone, arrow keys skipped Project,
//   Person and Set entirely and assignment was pointer-only;
// * ArrowRight must open the focused trigger's flyout and land in its search box;
// * its capture-phase Escape handler must exempt events from inside `.ate-menu`,
//   or the first Escape in that search box tore down the whole menu.
//
// The flyouts are REAL here, not stubbed: the point of these cases is the seam
// between the two components.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { nextTick } from "vue";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
    apiClient: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
    isReadOnly: ref(false),
    onSessionReset: () => () => {},
    // An owner session, so the Project row renders.
    sessionContext: ref(null),
  };
});
vi.mock("../../api/snapshots", () => ({ hashCompareSnapshot: vi.fn() }));
vi.mock("../../api/characters", () => ({
  getCharacterName: vi.fn(),
  listCharacters: vi.fn().mockResolvedValue([{ id: 1, name: "Alice" }]),
  getCharacterMembership: vi.fn().mockResolvedValue({
    character_assignments: {},
    pictures_with_faces: [],
  }),
  addCharacterFaces: vi.fn(),
  removeCharacterFaces: vi.fn(),
}));
vi.mock("../../api/pictureSets", () => ({
  listPictureSets: vi
    .fn()
    .mockResolvedValue([{ id: 7, name: "Portraits", picture_count: 1 }]),
  getPictureSetMembership: vi.fn().mockResolvedValue({}),
  bulkAddPicturesToSet: vi.fn(),
  removePictureFromSet: vi.fn(),
}));
vi.mock("../../api/projects", () => ({
  listProjects: vi.fn().mockResolvedValue([{ id: 4, name: "Shoot" }]),
  getProjectMembership: vi.fn().mockResolvedValue({
    project_assignments: {},
    unassigned_picture_ids: [],
  }),
}));

const { listOpenWithApps } = vi.hoisted(() => ({ listOpenWithApps: vi.fn() }));
vi.mock("../../api/pictures", async (importOriginal) => ({
  ...(await importOriginal()),
  listOpenWithApps,
}));

import ImageGridContextMenu from "./ImageGridContextMenu.vue";
import { clearOpenWithCache } from "./OpenWithMenu.vue";
import { useLibrariesStore } from "../../stores/useLibrariesStore";

const REQUIRED = {
  allPicturesId: "ALL",
  unassignedPicturesId: "UNASSIGNED",
  scrapheapPicturesId: "SCRAPHEAP",
  backendUrl: "http://x",
};

beforeEach(() => {
  setActivePinia(createPinia());
  clearOpenWithCache();
  listOpenWithApps.mockReset();
  listOpenWithApps.mockResolvedValue({
    apps: [{ id: "paint", name: "Paint", editor: true, default: true }],
    other: true,
  });
});

// The tooltip is stubbed to carry its text on the element it wraps or sits in:
// the real one renders nothing until it opens, and needs Vuetify besides.
const TooltipStub = {
  name: "Tooltip",
  props: ["text", "activator"],
  template:
    '<span class="tip" :data-text="text"><slot name="activator" :props="{}" /></span>',
};

async function mountMenu() {
  const wrapper = mount(ImageGridContextMenu, {
    props: {
      ...REQUIRED,
      visible: true,
      selectedImageIds: ["10", "11"],
      selectedCharacter: "ALL",
    },
    attachTo: document.body,
    // Teleport stays real so the menu lands in <body> like it does in the app;
    // the wrapper still queries it, and focus assertions need it in the document.
    global: { stubs: { "v-icon": true, Tooltip: TooltipStub } },
  });
  await flushPromises();
  return wrapper;
}

const menuEl = () => document.querySelector(".image-ctx-menu");
const press = async (el, key) => {
  el.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true }));
  await nextTick();
};

describe("grid context menu keyboard reach into the Add-to controls", () => {
  it("includes the Add-to triggers in its roving focus order", async () => {
    const wrapper = await mountMenu();
    const triggers = Array.from(menuEl().querySelectorAll(".ate-btn"));
    expect(triggers).toHaveLength(3); // Project, Person, Set

    // Walking down from the top of the menu reaches all three. Before the fix
    // the roving query was `.ctx-item` only and none of them were reachable.
    const seen = new Set();
    let cursor = menuEl();
    for (let i = 0; i < 60; i += 1) {
      await press(cursor, "ArrowDown");
      cursor = document.activeElement;
      if (triggers.includes(cursor)) seen.add(cursor);
      if (seen.size === triggers.length) break;
    }
    expect(seen.size).toBe(3);
    wrapper.unmount();
  });

  it("opens the focused trigger's flyout on ArrowRight, with the caret in its search box", async () => {
    const wrapper = await mountMenu();
    const trigger = menuEl().querySelectorAll(".ate-btn")[0];
    trigger.focus();

    await press(trigger, "ArrowRight");
    await flushPromises();
    await nextTick();

    const flyout = trigger.closest(".ate").querySelector(".ate-menu");
    expect(flyout.classList.contains("open")).toBe(true);
    expect(document.activeElement).toBe(flyout.querySelector("input"));
    wrapper.unmount();
  });

  it("leaves Escape inside a flyout to the flyout, and takes the second press", async () => {
    const wrapper = await mountMenu();
    const trigger = menuEl().querySelectorAll(".ate-btn")[0];
    trigger.focus();
    await press(trigger, "ArrowRight");
    await flushPromises();
    await nextTick();

    const flyout = trigger.closest(".ate").querySelector(".ate-menu");
    const search = flyout.querySelector("input");
    await press(search, "Escape");

    // The flyout is gone, the menu behind it is not, and focus is back on the
    // trigger so the next Escape has somewhere to land.
    expect(flyout.classList.contains("open")).toBe(false);
    expect(wrapper.emitted("close")).toBeUndefined();
    expect(document.activeElement).toBe(trigger);

    await press(trigger, "Escape");
    expect(wrapper.emitted("close")).toBeTruthy();
    wrapper.unmount();
  });

  it("lets Enter through to the flyout row's native activation", async () => {
    // The menu's own key handling must not preventDefault on its way past: the
    // rows are real buttons and Enter/Space activation is the browser's job.
    const wrapper = await mountMenu();
    const trigger = menuEl().querySelectorAll(".ate-btn")[0];
    trigger.focus();
    await press(trigger, "ArrowRight");
    await flushPromises();
    await nextTick();

    const row = trigger.closest(".ate").querySelector(".ate-item");
    const event = new KeyboardEvent("keydown", {
      key: "Enter",
      bubbles: true,
      cancelable: true,
    });
    row.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(false);
    wrapper.unmount();
  });

  it("does not steal arrow keys while a flyout is driving them", async () => {
    const wrapper = await mountMenu();
    const trigger = menuEl().querySelectorAll(".ate-btn")[0];
    trigger.focus();
    await press(trigger, "ArrowRight");
    await flushPromises();
    await nextTick();

    const flyout = trigger.closest(".ate").querySelector(".ate-menu");
    await press(flyout.querySelector("input"), "ArrowDown");

    // Focus moved to the flyout's first row, not to the next menu item.
    expect(document.activeElement).toBe(flyout.querySelector(".ate-item"));
    expect(document.activeElement.closest(".ate-menu")).toBe(flyout);
    wrapper.unmount();
  });

  // Firefox sends a composition's real keys flagged `isComposing`; others send
  // keyCode 229. Either way the key is the input method's, and it goes no
  // further than the flyout: other host menus take the arrows or close on Tab.
  it("leaves a composition's keys in the flyout's search box to the input method", async () => {
    const wrapper = await mountMenu();
    const trigger = menuEl().querySelectorAll(".ate-btn")[0];
    trigger.focus();
    await press(trigger, "ArrowRight");
    await flushPromises();
    await nextTick();

    const flyout = trigger.closest(".ate").querySelector(".ate-menu");
    const search = flyout.querySelector("input");
    const leaked = vi.fn();
    trigger.closest(".ate").addEventListener("keydown", leaked);
    // The box is empty, so its caret is at the start, where ArrowLeft closes.
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      for (const key of ["ArrowDown", "ArrowUp", "ArrowLeft", "Tab"]) {
        const event = new KeyboardEvent("keydown", {
          key,
          bubbles: true,
          cancelable: true,
          ...init,
        });
        search.dispatchEvent(event);
        await nextTick();
        expect(event.defaultPrevented).toBe(false);
        expect(document.activeElement).toBe(search);
        expect(flyout.classList.contains("open")).toBe(true);
      }
    }
    expect(leaked).not.toHaveBeenCalled();

    await press(search, "ArrowDown");
    expect(document.activeElement).toBe(flyout.querySelector(".ate-item"));
    await press(document.activeElement, "ArrowUp");
    expect(document.activeElement).toBe(search);
    await press(search, "ArrowLeft");
    expect(flyout.classList.contains("open")).toBe(false);
    wrapper.unmount();
  });
});

// The tools sit behind four group rows, so a keyboard user reaches them only if
// ArrowRight opens a group and ArrowLeft comes back out of it.
describe("grid context menu keyboard reach into the tool groups", () => {
  it("opens a group on ArrowRight, roves inside it, and returns on ArrowLeft", async () => {
    const wrapper = await mountMenu();
    const wrap = menuEl().querySelector('[data-group="adjust"]');
    const trigger = wrap.querySelector(":scope > .ctx-item");
    trigger.focus();

    await press(trigger, "ArrowRight");
    await nextTick();
    const rows = Array.from(wrap.querySelectorAll(".ctx-submenu .ctx-item"));
    expect(rows.length).toBeGreaterThan(1);
    expect(document.activeElement).toBe(rows[0]);

    // ArrowDown stays inside the group rather than walking the outer menu.
    await press(rows[0], "ArrowDown");
    expect(document.activeElement).toBe(rows[1]);

    await press(rows[1], "ArrowLeft");
    await nextTick();
    expect(wrap.querySelector(".ctx-submenu")).toBeNull();
    expect(document.activeElement).toBe(trigger);
    wrapper.unmount();
  });

  it("keeps a hover-opened group's rows out of the outer roving order", async () => {
    const wrapper = await mountMenu();
    const wrap = menuEl().querySelector('[data-group="adjust"]');
    wrap.dispatchEvent(new MouseEvent("mouseenter"));
    await nextTick();
    expect(wrap.querySelector(".ctx-submenu")).not.toBeNull();
    const trigger = wrap.querySelector(":scope > .ctx-item");
    trigger.focus();
    await press(trigger, "ArrowDown");
    // The next submenu's trigger, not the first row of the one open beside it.
    expect(document.activeElement).toBe(
      menuEl().querySelector('[data-group="restore"] > .ctx-item'),
    );
    wrapper.unmount();
  });
});

// Every submenu of this menu answers the keyboard one way (the WAI-ARIA menu
// pattern): ArrowRight or Enter on its row opens it and focuses its first row,
// ArrowLeft or Escape closes only it and puts focus back on its row, and only
// then does Escape close the menu. Escape once went straight to the menu's
// capture-phase handler, which closed the whole menu from inside any submenu;
// the lightbox's own submenus and Edit stack also opened on focus alone.
describe("every submenu answers the keyboard the same way", () => {
  const TWO_FACES = [
    { id: 7, frame_index: 0, bbox: [0, 0, 1, 1] },
    { id: 9, frame_index: 0, bbox: [1, 1, 2, 2] },
  ];
  const PICTURE = { id: 42, format: "png", mediaKind: "picture", faces: TWO_FACES };

  // Unmounted after each case, passed or failed, so a failed case cannot leave
  // its teleported menu in <body> for the next one to find first.
  let mounted = null;

  async function mountEveryRow({ lightboxMode }) {
    // Open with shows only where the server runs on this machine.
    window.pixlstashDesktop = {};
    useLibrariesStore().canManage = true;
    useLibrariesStore().libraries = [
      { uuid: "a", name: "Main", is_active: true, is_reachable: true },
      { uuid: "b", name: "Archive", is_active: false, is_reachable: true },
    ];
    const wrapper = mount(ImageGridContextMenu, {
      props: {
        ...REQUIRED,
        visible: true,
        lightboxMode,
        comfyuiConfigured: true,
        selectedImageIds: ["42"],
        selectedCharacter: "ALL",
        contextImage: PICTURE,
        stackEdit: { kind: "member", count: 4, position: 1 },
      },
      attachTo: document.body,
      global: {
        stubs: { "v-icon": true, "v-progress-circular": true, Tooltip: TooltipStub },
      },
    });
    mounted = wrapper;
    await flushPromises();
    return wrapper;
  }

  /** The submenu row whose label starts with `label`, and its wrap. */
  function submenuRow(label) {
    const trigger = Array.from(
      menuEl().querySelectorAll(".ctx-submenu-wrap > .ctx-item"),
    ).find((el) => el.textContent.trim().startsWith(label));
    return { trigger, wrap: trigger?.parentElement };
  }

  const settle = async () => {
    await flushPromises();
    await nextTick();
  };

  afterEach(() => {
    mounted?.unmount();
    mounted = null;
    delete window.pixlstashDesktop;
  });

  const LIGHTBOX = ["Open with", "Find similar faces", "Restore from snapshot", "Edit stack"];
  const GRID = [
    "Edit stack",
    "Analyse",
    "Generate",
    "Adjust",
    "Restore from snapshot",
    "Find & compare",
    "Open with",
    "Move to library",
  ];
  const CASES = [
    ...LIGHTBOX.map((label) => [true, label]),
    ...GRID.map((label) => [false, label]),
  ];

  it.each(CASES)("lightbox %s, %s: opens on Enter or ArrowRight, closes alone on ArrowLeft or Escape", async (lightboxMode, label) => {
    const wrapper = await mountEveryRow({ lightboxMode });
    const leaked = vi.fn();
    window.addEventListener("keydown", leaked);
    try {
      const { trigger, wrap } = submenuRow(label);
      expect(trigger).toBeTruthy();
      trigger.focus();

      await press(trigger, "Enter");
      await settle();
      const firstRow = () => wrap.querySelector(".ctx-submenu .ctx-item:not([disabled])");
      expect(wrap.querySelector(".ctx-submenu")).not.toBeNull();
      expect(document.activeElement).toBe(firstRow());

      await press(document.activeElement, "ArrowLeft");
      await settle();
      expect(wrap.querySelector(".ctx-submenu")).toBeNull();
      expect(document.activeElement).toBe(trigger);

      await press(trigger, "ArrowRight");
      await settle();
      expect(document.activeElement).toBe(firstRow());

      await press(document.activeElement, "Escape");
      await settle();
      expect(wrap.querySelector(".ctx-submenu")).toBeNull();
      expect(document.activeElement).toBe(trigger);
      expect(wrapper.emitted("close")).toBeUndefined();
      // The lightbox, the grid and the global shortcuts listen on window; the
      // Escape the submenu took must not reach them and close the lightbox.
      expect(leaked).not.toHaveBeenCalled();

      await press(trigger, "Escape");
      expect(wrapper.emitted("close")).toBeTruthy();
      expect(leaked).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener("keydown", leaked);
    }
  });

  it("keeps a lightbox submenu shut while ArrowDown walks past its row", async () => {
    await mountEveryRow({ lightboxMode: true });
    const faces = submenuRow("Find similar faces");
    faces.trigger.focus();
    await press(faces.trigger, "ArrowDown");
    await settle();
    // Focus alone opens nothing, so the next stop is the next row of the menu,
    // not the first face of a submenu that opened behind the cursor.
    expect(faces.wrap.querySelector(".ctx-submenu")).toBeNull();
    expect(document.activeElement.closest(".ctx-submenu")).toBeNull();
    // On a row of the menu, not dropped to <body>, whose text holds every row.
    expect(document.activeElement.matches(".ctx-item")).toBe(true);
    expect(document.activeElement.textContent).toContain("Reverse image search");
  });

  it("Open with: puts focus on 'Looking for apps…' at once, then on the first app when the list arrives", async () => {
    let answer;
    listOpenWithApps.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    await mountEveryRow({ lightboxMode: true });
    const { trigger, wrap } = submenuRow("Open with");
    trigger.focus();

    await press(trigger, "ArrowRight");
    await nextTick();
    expect(document.activeElement.closest(".ctx-submenu")).toBe(
      wrap.querySelector(".ctx-submenu"),
    );
    expect(document.activeElement.textContent).toContain("Looking for apps");

    answer({
      apps: [
        { id: "paint", name: "Paint", editor: true, default: true },
        { id: "photos", name: "Photos", editor: false },
      ],
      other: true,
    });
    await settle();
    // On the app's row, not dropped to <body>, whose text holds every row.
    expect(document.activeElement.closest(".ctx-submenu")).toBe(
      wrap.querySelector(".ctx-submenu"),
    );
    expect(document.activeElement.textContent).toContain("Paint");
  });

  it("Open with: puts focus on the empty answer's row when the system names no app", async () => {
    listOpenWithApps.mockResolvedValue({ apps: [], other: false });
    await mountEveryRow({ lightboxMode: true });
    const { trigger, wrap } = submenuRow("Open with");
    trigger.focus();

    await press(trigger, "ArrowRight");
    await settle();
    expect(document.activeElement.closest(".ctx-submenu")).toBe(
      wrap.querySelector(".ctx-submenu"),
    );
    expect(document.activeElement.textContent).toContain("No apps found");
  });

  // Positive controls: what the fix must leave alone.
  it("still closes the whole menu on Escape from a top-level row", async () => {
    const wrapper = await mountEveryRow({ lightboxMode: true });
    const leaked = vi.fn();
    window.addEventListener("keydown", leaked);
    try {
      const first = menuEl().querySelector(".ctx-item");
      first.focus();
      await press(first, "Escape");
      expect(wrapper.emitted("close")).toBeTruthy();
      expect(leaked).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener("keydown", leaked);
    }
  });

  it.each(CASES)("lightbox %s, %s: still opens on hover and shuts when the pointer leaves", async (lightboxMode, label) => {
    await mountEveryRow({ lightboxMode });
    const { wrap } = submenuRow(label);
    wrap.dispatchEvent(new MouseEvent("mouseenter"));
    await settle();
    expect(wrap.querySelector(".ctx-submenu")).not.toBeNull();
    wrap.dispatchEvent(new MouseEvent("mouseleave"));
    await settle();
    expect(wrap.querySelector(".ctx-submenu")).toBeNull();
  });
});

// The grid opens this menu from a tile by the Menu key or Shift+F10 as well as
// by right-click. Opened from the keyboard it must take focus, or the arrows
// meant for its rows reach the grid and move the cursor behind it. A
// right-click stays focus-neutral.
describe("grid context menu opened from the keyboard", () => {
  async function openFrom(invoker, focusOnOpen) {
    invoker.focus();
    const wrapper = mount(ImageGridContextMenu, {
      props: {
        ...REQUIRED,
        visible: false,
        focusOnOpen,
        selectedImageIds: ["10"],
        selectedCharacter: "ALL",
      },
      attachTo: document.body,
      global: { stubs: { "v-icon": true, Tooltip: TooltipStub } },
    });
    await wrapper.setProps({ visible: true });
    await flushPromises();
    return wrapper;
  }

  let tile;
  beforeEach(() => {
    tile = document.createElement("div");
    tile.tabIndex = 0;
    document.body.appendChild(tile);
  });
  afterEach(() => tile.remove());

  it("focuses its first item, and gives focus back to the tile on close", async () => {
    const wrapper = await openFrom(tile, true);
    const first = menuEl().querySelector(".ctx-item:not([disabled])");
    expect(document.activeElement).toBe(first);

    await wrapper.setProps({ visible: false });
    await flushPromises();
    expect(document.activeElement).toBe(tile);
    wrapper.unmount();
  });

  it("leaves focus on the tile when opened by right-click", async () => {
    const wrapper = await openFrom(tile, false);
    expect(document.activeElement).toBe(tile);
    wrapper.unmount();
  });
});
