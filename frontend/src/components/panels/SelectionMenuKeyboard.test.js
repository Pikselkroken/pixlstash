// The selection pill's overflow menu and the keyboard in its submenus.
//
// Every submenu answers the keys one way, as the grid's right-click menu's do
// (ImageGridContextMenuKeyboard.test.js): ArrowRight or Enter on its row opens
// it and focuses its first row, ArrowLeft or Escape closes only it and puts
// focus back on its row, and only an Escape from a row of the menu itself
// closes the menu.
//
// The menu sits in a `v-menu`, which closes on an Escape that reaches the
// window. Vuetify is not installed here, so a listener on the window stands in
// for it: an Escape that gets there is one that closes the whole menu. That is
// what happened to an Escape pressed inside a submenu: nothing in the menu took
// it, so it closed the menu from inside any submenu.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { defineComponent, nextTick, ref } from "vue";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";
import { createVuetify } from "vuetify";
import * as vuetifyComponents from "vuetify/components";
import * as vuetifyDirectives from "vuetify/directives";
import { VMENU_DEFAULTS } from "../../utils/menuKeyboard.js";

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
    apiClient: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
    isReadOnly: ref(false),
    onSessionReset: () => () => {},
    sessionContext: ref(null),
  };
});

vi.mock("../../api/snapshots", () => ({
  hashCompareSnapshot: vi.fn(),
}));

import SelectionMenu from "./SelectionMenu.vue";
import { useLibrariesStore } from "../../stores/useLibrariesStore";
import { useSnapshotsStore } from "../../stores/useSnapshotsStore";

const TooltipStub = {
  name: "Tooltip",
  props: ["text", "activator"],
  template:
    '<span class="tip" :data-text="text"><slot name="activator" :props="{}" /></span>',
};

// Every submenu the menu can draw, by the start of its row's label.
const SUBMENUS = [
  "Edit stack",
  "Analyse",
  "Generate",
  "Adjust",
  "Restore from snapshot",
  "Find & compare",
  "Move to library",
];

let mounted = null;
let reachedWindow = null;

beforeEach(() => {
  setActivePinia(createPinia());
  reachedWindow = vi.fn();
  window.addEventListener("keydown", reachedWindow);
});

// Unmounted after each case, passed or failed, so a failed case cannot leave
// its menu in <body> for the next one to find first.
afterEach(() => {
  window.removeEventListener("keydown", reachedWindow);
  mounted?.unmount();
  mounted = null;
});

async function mountEverySubmenu(props = {}) {
  // Move to library needs a second library and the tier that may move.
  const libraries = useLibrariesStore();
  libraries.canManage = true;
  libraries.libraries = [
    { uuid: "a", name: "Main", is_active: true, is_reachable: true },
    { uuid: "b", name: "Archive", is_active: false, is_reachable: true },
  ];
  mounted = mount(SelectionMenu, {
    props: {
      open: true,
      selectedCount: 3,
      selectedImageIds: ["10", "11", "12"],
      isReadOnly: false,
      isScrapheapView: false,
      comfyuiConfigured: true,
      stackEdit: { kind: "stacks", stacks: 3 },
      keepCoverOnlyStackCount: 3,
      ...props,
    },
    attachTo: document.body,
    global: {
      stubs: {
        Tooltip: TooltipStub,
        "v-icon": true,
        AddToEntityControl: true,
      },
    },
  });
  await flushPromises();
  return mounted;
}

/** The submenu row whose label starts with `label`, and its wrap. */
function submenuRow(wrapper, label) {
  const trigger = Array.from(
    wrapper.element.querySelectorAll(".ctx-submenu-wrap > .ctx-item"),
  ).find((el) => el.textContent.trim().startsWith(label));
  return { trigger, wrap: trigger?.parentElement };
}

const press = async (el, key) => {
  el.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true }));
  await flushPromises();
  await nextTick();
};

/** The menu's own Tag… row. */
const tagRow = (wrapper) =>
  Array.from(wrapper.element.querySelectorAll(".ctx-item")).find((el) =>
    el.textContent.trim().startsWith("Tag…"),
  );

const escapesThatReachedWindow = () =>
  reachedWindow.mock.calls.filter(([event]) => event.key === "Escape").length;

describe("the selection menu's submenus and the keyboard", () => {
  const firstRow = (wrap) =>
    wrap.querySelector(".ctx-submenu button:not(:disabled)");

  it.each(SUBMENUS)("%s: Escape inside closes only that submenu and goes back to its row", async (label) => {
    const wrapper = await mountEverySubmenu();
    const { trigger, wrap } = submenuRow(wrapper, label);
    expect(trigger).toBeTruthy();
    trigger.focus();
    await press(trigger, "ArrowRight");
    expect(document.activeElement).toBe(firstRow(wrap));

    await press(document.activeElement, "Escape");
    expect(wrap.querySelector(".ctx-submenu")).toBeNull();
    expect(document.activeElement).toBe(trigger);
    expect(wrapper.emitted("close")).toBeUndefined();
    expect(escapesThatReachedWindow()).toBe(0);

    // The next Escape, from the row, is the menu's: it reaches the v-menu.
    await press(trigger, "Escape");
    expect(escapesThatReachedWindow()).toBe(1);
  });

  it.each(SUBMENUS)("%s: ArrowRight opens it on its first row and ArrowLeft goes back", async (label) => {
    const wrapper = await mountEverySubmenu();
    const { trigger, wrap } = submenuRow(wrapper, label);
    trigger.focus();
    // Focus alone opens nothing, so ArrowDown can walk past the row.
    await nextTick();
    expect(wrap.querySelector(".ctx-submenu")).toBeNull();

    await press(trigger, "ArrowRight");
    expect(document.activeElement).toBe(firstRow(wrap));

    await press(document.activeElement, "ArrowLeft");
    expect(wrap.querySelector(".ctx-submenu")).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it.each(SUBMENUS)("%s: Enter on the row opens it on its first row", async (label) => {
    const wrapper = await mountEverySubmenu();
    const { trigger, wrap } = submenuRow(wrapper, label);
    trigger.focus();
    await press(trigger, "Enter");
    expect(wrap.querySelector(".ctx-submenu")).not.toBeNull();
    expect(document.activeElement).toBe(firstRow(wrap));
  });

  it.each(SUBMENUS)("%s: still opens on hover and shuts when the pointer leaves", async (label) => {
    const wrapper = await mountEverySubmenu();
    const { wrap } = submenuRow(wrapper, label);
    wrap.dispatchEvent(new MouseEvent("mouseenter"));
    await nextTick();
    expect(wrap.querySelector(".ctx-submenu")).not.toBeNull();
    wrap.dispatchEvent(new MouseEvent("mouseleave"));
    await nextTick();
    expect(wrap.querySelector(".ctx-submenu")).toBeNull();
  });

  // Positive control: what the fix must leave alone.
  it("leaves an Escape from a row of the menu itself to the v-menu, which closes it", async () => {
    const wrapper = await mountEverySubmenu();
    const tag = tagRow(wrapper);
    tag.focus();
    await press(tag, "Escape");
    expect(escapesThatReachedWindow()).toBe(1);
  });
});

// The menu's activator says it opens a menu, so a screen reader looks for menu
// items in it. A row that is a bare button is read out with no place in it.
describe("the selection menu's roles", () => {
  /** What breaks the menu pattern in `root` as drawn now. */
  function offenders(root) {
    const found = [];
    const expectRole = (el, role) => {
      if (el.getAttribute("role") !== role) {
        found.push(`${el.className} "${el.textContent.trim().slice(0, 30)}" is no ${role}`);
      }
    };
    expectRole(root, "menu");
    root.querySelectorAll("button").forEach((el) => expectRole(el, "menuitem"));
    root.querySelectorAll(".ctx-submenu").forEach((el) => expectRole(el, "menu"));
    root.querySelectorAll(".ctx-sep").forEach((el) => expectRole(el, "separator"));
    return found;
  }

  it("makes every row a menu item, every submenu a menu, every rule a separator", async () => {
    useSnapshotsStore().snapshots = [
      { id: 1, label: "Before", is_compatible: true, created_at: "2026-01-01T00:00:00" },
    ];
    // With these the menu draws every row it has outside the Scrapheap.
    const plugin = { name: "p", display_name: "P", default_enabled: true };
    const wrapper = await mountEverySubmenu({
      taggerPlugins: [plugin],
      captionerPlugins: [plugin],
      hasPluginOptions: true,
      selectedSort: "LIKENESS_GROUPS",
    });
    const root = wrapper.element;
    const seen = offenders(root);
    for (const label of SUBMENUS) {
      const { wrap } = submenuRow(wrapper, label);
      wrap.dispatchEvent(new MouseEvent("mouseenter"));
      await flushPromises();
      expect(wrap.querySelectorAll(".ctx-submenu button").length).toBeGreaterThan(0);
      seen.push(...offenders(root));
      wrap.dispatchEvent(new MouseEvent("mouseleave"));
      await nextTick();
    }
    expect(seen).toEqual([]);
  });

  it("does so in the Scrapheap too", async () => {
    const wrapper = await mountEverySubmenu({ isScrapheapView: true, stackEdit: null });
    expect(wrapper.text()).toContain("Restore Selected");
    expect(offenders(wrapper.element)).toEqual([]);
  });
});

// Enter on a top-level row, in the real `v-menu` the selection bar puts the
// menu in, with the app's `VMENU_DEFAULTS`. jsdom does not turn an uncancelled
// Enter into a click, so `pressEnter` does what the browser does: it clicks the
// focused button unless something cancelled the key. The menu used to click the
// row itself and stop the key, so the browser clicked it a second time.
describe("Enter on a row of the selection menu in its v-menu", () => {
  let host = null;

  afterEach(() => {
    host?.unmount();
    host = null;
  });

  async function mountInVMenu() {
    const vuetify = createVuetify({
      defaults: { VMenu: VMENU_DEFAULTS },
      components: vuetifyComponents,
      directives: vuetifyDirectives,
    });
    const Host = defineComponent({
      components: { SelectionMenu },
      setup: () => ({ open: ref(true) }),
      template: `
        <v-menu v-model="open" :close-on-content-click="false">
          <template #activator="{ props }">
            <button v-bind="props" type="button">More</button>
          </template>
          <SelectionMenu
            :open="true"
            :selected-count="3"
            :selected-image-ids="['10', '11', '12']"
            :is-read-only="false"
            :is-scrapheap-view="false"
          />
        </v-menu>`,
    });
    host = mount(Host, {
      attachTo: document.body,
      global: {
        plugins: [vuetify],
        stubs: { Tooltip: TooltipStub, "v-icon": true, AddToEntityControl: true },
      },
    });
    await flushPromises();
    return host.findComponent(SelectionMenu);
  }

  async function pressEnter(el) {
    el.focus();
    const event = new KeyboardEvent("keydown", {
      key: "Enter",
      bubbles: true,
      cancelable: true,
    });
    el.dispatchEvent(event);
    if (!event.defaultPrevented) el.click();
    await flushPromises();
  }

  it("runs the row once", async () => {
    const menu = await mountInVMenu();
    const tag = tagRow(menu);
    expect(tag).toBeTruthy();
    await pressEnter(tag);
    expect(menu.emitted("open-tag-input")).toHaveLength(1);
  });
});
