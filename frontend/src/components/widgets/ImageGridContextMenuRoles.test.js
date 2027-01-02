// The grid context menu is a role="menu", so a screen reader announces what
// sits in it by role. Every row that does something must be a menu item, every
// flyout a menu, and every rule a separator; the section headings stay plain
// text that focus never lands on. The lightbox's action set always followed
// this; the grid's rows were bare buttons, read out as "button" with no place
// in the menu.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { nextTick } from "vue";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
    apiClient: { get: vi.fn().mockResolvedValue({ data: [] }), post: vi.fn(), delete: vi.fn() },
    isReadOnly: ref(false),
    onSessionReset: () => () => {},
    // An owner session, so the Project row renders.
    sessionContext: ref(null),
  };
});
vi.mock("../../api/snapshots", () => ({
  hashCompareSnapshot: vi.fn().mockResolvedValue({ identical: false }),
}));

const { listOpenWithApps } = vi.hoisted(() => ({ listOpenWithApps: vi.fn() }));
vi.mock("../../api/pictures", async (importOriginal) => ({
  ...(await importOriginal()),
  listOpenWithApps,
}));

import ImageGridContextMenu from "./ImageGridContextMenu.vue";
import { clearOpenWithCache } from "./OpenWithMenu.vue";
import { useLibrariesStore } from "../../stores/useLibrariesStore";
import { useSnapshotsStore } from "../../stores/useSnapshotsStore";

const ITEM_ROLES = ["menuitem", "menuitemcheckbox", "menuitemradio"];

const TooltipStub = {
  name: "Tooltip",
  props: ["text", "activator"],
  template: '<span class="tip"><slot name="activator" :props="{}" /></span>',
};

const PICTURE = {
  id: 42,
  format: "png",
  mediaKind: "picture",
  faces: [
    { id: 7, frame_index: 0, bbox: [0, 0, 1, 1] },
    { id: 9, frame_index: 0, bbox: [1, 1, 2, 2] },
  ],
};
const PLUGIN = { name: "p", display_name: "P", default_enabled: true };

// Between them the three cases draw every row the grid menu has: one picture
// (faces, share, Open with, Show in folder, every tool group), two pictures
// sorted by likeness (Stack, Stack groups), and the Scrapheap (Restore,
// Permanently delete).
const CASES = {
  "one picture": { selectedImageIds: ["42"], contextImage: PICTURE, isShared: true },
  "two pictures by likeness": {
    selectedImageIds: ["42", "43"],
    contextImage: PICTURE,
    selectedSort: "LIKENESS_GROUPS",
  },
  "the Scrapheap": {
    selectedImageIds: ["42"],
    contextImage: PICTURE,
    selectedCharacter: "SCRAPHEAP",
  },
  "the lightbox": { selectedImageIds: ["42"], contextImage: PICTURE, lightboxMode: true },
};

let mounted = null;

beforeEach(() => {
  setActivePinia(createPinia());
  clearOpenWithCache();
  listOpenWithApps.mockReset();
  listOpenWithApps.mockResolvedValue({
    apps: [{ id: "paint", name: "Paint", editor: true, default: true }],
    other: true,
  });
  // Open with and Show in folder show only where the server runs here.
  window.pixlstashDesktop = {};
  useLibrariesStore().canManage = true;
  useLibrariesStore().libraries = [
    { uuid: "a", name: "Main", is_active: true, is_reachable: true },
    { uuid: "b", name: "Archive", is_active: false, is_reachable: true },
  ];
  useSnapshotsStore().snapshots = [
    { id: 1, label: "Before", kind: "manual", is_compatible: true, created_at: "2026-01-01T00:00:00" },
  ];
});

afterEach(() => {
  mounted?.unmount();
  mounted = null;
  delete window.pixlstashDesktop;
});

const menuEl = () => document.querySelector(".image-ctx-menu");

/** What breaks the menu pattern in the menu as drawn now. */
function offenders() {
  const menu = menuEl();
  const found = [];
  // The Add-to triggers are rows of AddToEntityControl, not of this file.
  for (const el of menu.querySelectorAll("button")) {
    if (el.closest(".ate")) continue;
    if (!ITEM_ROLES.includes(el.getAttribute("role"))) {
      found.push(`button "${el.textContent.trim()}" has role ${el.getAttribute("role")}`);
    }
  }
  for (const el of menu.querySelectorAll(".ctx-submenu")) {
    if (el.getAttribute("role") !== "menu") found.push(`flyout "${el.textContent.trim().slice(0, 30)}" is not a menu`);
  }
  for (const el of menu.querySelectorAll(".ctx-sep")) {
    if (el.getAttribute("role") !== "separator") found.push("a rule is not a separator");
  }
  for (const el of menu.querySelectorAll(".ctx-label")) {
    if (el.hasAttribute("tabindex") || ITEM_ROLES.includes(el.getAttribute("role"))) {
      found.push(`heading "${el.textContent.trim()}" is focusable`);
    }
  }
  return found;
}

describe("grid context menu roles", () => {
  it.each(Object.keys(CASES))("in %s, every row is a menu item and every rule a separator", async (name) => {
    mounted = mount(ImageGridContextMenu, {
      props: {
        allPicturesId: "ALL",
        unassignedPicturesId: "UNASSIGNED",
        scrapheapPicturesId: "SCRAPHEAP",
        backendUrl: "http://x",
        visible: true,
        selectedCharacter: "ALL",
        comfyuiConfigured: true,
        taggerPlugins: [PLUGIN],
        captionerPlugins: [PLUGIN],
        availablePlugins: [{ name: "f" }],
        stackEdit: { kind: "member", count: 4, position: 1 },
        ...CASES[name],
      },
      attachTo: document.body,
      global: {
        stubs: { "v-icon": true, "v-progress-circular": true, Tooltip: TooltipStub },
      },
    });
    await flushPromises();

    const found = offenders();
    expect(menuEl().querySelectorAll("button").length).toBeGreaterThan(1);
    const wraps = Array.from(menuEl().querySelectorAll(".ctx-submenu-wrap"));
    for (const wrap of wraps) {
      wrap.dispatchEvent(new MouseEvent("mouseenter"));
      await flushPromises();
      await nextTick();
      expect(wrap.querySelector(".ctx-submenu")).not.toBeNull();
      found.push(...offenders());
      wrap.dispatchEvent(new MouseEvent("mouseleave"));
      await nextTick();
    }
    expect([...new Set(found)]).toEqual([]);
  });
});
