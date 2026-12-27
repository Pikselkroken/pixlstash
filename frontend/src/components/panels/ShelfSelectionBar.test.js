// The verb layer's control surface.
//
// The assertion worth having is the Forget gate. It is enabled by the rows'
// STATE and not by the size of the selection, and `unreachable` is the one that
// matters: it means "we could not look" (an unplugged drive), so treating it as
// a deletion would wipe the curation for a whole disk on one press.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";

import ShelfSelectionBar from "./ShelfSelectionBar.vue";
import { useModelFoldersStore } from "../../stores/useModelFoldersStore";
import { useModelShelfStore } from "../../stores/useModelShelfStore";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useFavouritesStore } from "../../stores/useFavouritesStore";

// The heart verb writes through the favourites api; doubled so no test reaches
// the network and the write can be asserted.
const setFavourites = vi.fn();
vi.mock("../../api/favourites", () => ({
  listFavourites: vi.fn(async () => ({ model: [], workflow: [], set: [] })),
  setFavourites: (...args) => setFavourites(...args),
}));

// `AddToEntityControl` is stubbed rather than mounted: it reads the shared
// entity lists on mount, and what this file has to assert about it is the props
// the bar hands it, which a stub records exactly.
//
// `v-menu` is stubbed because Vuetify is not installed in these mounts, and an
// UNRESOLVED component renders its default slot and silently drops its named
// ones - so the count button and the Assign button, which are `#activator`
// content, would not exist at all and every assertion about them would pass
// vacuously. The stub renders both slots, which is what the real menu does once
// it is open.
const VMenuStub = {
  name: "VMenu",
  props: ["modelValue"],
  template:
    '<div class="v-menu-stub">' +
    '<slot name="activator" :props="{}" /><slot /></div>',
};

// The tooltip is stubbed to carry its text on the element it wraps or sits in:
// the real one renders nothing until it opens, and needs Vuetify besides.
const TooltipStub = {
  name: "Tooltip",
  props: ["text", "activator"],
  template:
    '<span class="tip" :data-text="text"><slot name="activator" :props="{}" /></span>',
};

const globalOpts = {
  global: {
    stubs: {
      "v-icon": true,
      AddToEntityControl: true,
      "v-menu": VMenuStub,
      Tooltip: TooltipStub,
    },
  },
};

/** The tooltip text a control carries, whether the tip sits inside or around it. */
function tip(wrapper) {
  const inner = wrapper.find(".tip");
  if (inner.exists()) return inner.attributes("data-text");
  return wrapper.element.parentElement?.dataset.text;
}

/** The Assign picker for one entity type, as the bar configured it. */
function picker(wrapper, type) {
  return wrapper
    .findAllComponents({ name: "AddToEntityControl" })
    .find((c) => c.props("type") === type);
}

function row(id, state, overrides = {}) {
  return {
    id,
    sha256: String(id).repeat(64).slice(0, 64),
    file_kind: "adapter",
    kind: "lora",
    display_name: `Model ${id}`,
    filename: `m${id}.safetensors`,
    base_model: "SDXL 1.0",
    locations: [{ state, folder_id: 1, folder_path: "/m", relpath: "x" }],
    attachments: [],
    ...overrides,
  };
}

/** Put rows on the shelf and select them, without going near the network. */
function selectRows(rows) {
  const store = useModelShelfStore();
  store.rows = rows;
  for (const r of rows) store.toggleSelected(r.id);
  return store;
}

/**
 * One verb on the pill, by name rather than by its label.
 *
 * The pill's verbs are ICONS with their words in the tooltip and in the context
 * menu (#904), so there is no text to match on - `data-verb` is the hook, and
 * it is also what stops a test passing because two buttons happened to share a
 * word.
 */
function verb(wrapper, name) {
  return wrapper.find(`[data-verb="${name}"]`);
}

/** The verbs drawn on the pill itself, in order: not the ones inside a menu. */
function pillVerbs(wrapper) {
  return wrapper
    .findAll(".selbar [data-verb]")
    .filter((button) => !button.element.closest(".ctx-menu"));
}

beforeEach(() => {
  setActivePinia(createPinia());
  window.localStorage.clear();
  // The ROW LIST, said out loud. Since #1438 the shelf's DEFAULT axis is the set
  // grid, and that is a different screen over the same models: `selectedRows`
  // reads the rows the screen the reader is on actually draws, so a test that
  // seeds `store.rows` and never names a screen is asking the grid about a list
  // it does not draw. `ModelShelf.test.js` makes the same choice, for the same
  // reason.
  useModelShelfStore().setView({ groupBy: "none" });
});

describe("the selection bar", () => {
  it("is absent with nothing selected", () => {
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.find(".selbar").exists()).toBe(false);
  });

  it("offers Rename for one model and refuses it for two", async () => {
    // A name is a fact about one file; in bulk it would give every selected row
    // the same one, and the server refuses it too. Disabled rather than hidden,
    // so the row of verbs does not reflow under the pointer.
    const store = selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(verb(wrapper, "rename").attributes("disabled")).toBeUndefined();

    store.rows = [...store.rows, row(2, "present")];
    store.toggleSelected(2);
    await wrapper.vm.$nextTick();
    expect(verb(wrapper, "rename").attributes("disabled")).toBeDefined();
  });

  it("hands focus back to ⋯ when a verb is picked from its menu", async () => {
    selectRows([row(1, "present")]);
    // A menu that opens on its activator's click, as the real one does.
    const opening = {
      props: ["modelValue"],
      emits: ["update:modelValue"],
      template:
        '<div class="v-menu-stub"><span @click="$emit(\'update:modelValue\', true)"><slot name="activator" :props="{}" /></span><slot /></div>',
    };
    const wrapper = mount(ShelfSelectionBar, {
      attachTo: document.body,
      global: { stubs: { ...globalOpts.global.stubs, "v-menu": opening } },
    });
    await wrapper.find('.selbar [data-verb="more"]').trigger("click");
    document.activeElement?.blur?.();
    await wrapper.find('.selbar .ctx-menu [data-verb="copy-filenames"]').trigger("click");
    expect(document.activeElement).toBe(
      wrapper.find('.selbar [data-verb="more"]').element,
    );
    wrapper.unmount();
  });

  it("moves between the rows of both verb menus with the arrow keys", async () => {
    // The ⋯ menu and the context menu: Vuetify's activator only focuses the
    // FIRST row, so every further ArrowDown is this surface's to handle.
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, {
      ...globalOpts,
      attachTo: document.body,
    });
    const menus = wrapper.findAll(".shelf-menu[role='menu']");
    const verbMenus = menus.filter((menu) =>
      menu.find('[data-verb="copy-filenames"]').exists(),
    );
    expect(verbMenus).toHaveLength(2);
    for (const menu of verbMenus) {
      const rows = menu
        .findAll(".ctx-item")
        .filter(
          (item) =>
            !item.element.disabled &&
            item.element.closest(".ctx-menu") === menu.element,
        );
      expect(rows.length).toBeGreaterThan(2);
      expect(menu.attributes("tabindex")).toBe("-1");
      await menu.trigger("keydown", { key: "ArrowDown" });
      await menu.trigger("keydown", { key: "ArrowDown" });
      expect(document.activeElement).toBe(rows[1].element);
      await menu.trigger("keydown", { key: "End" });
      expect(document.activeElement).toBe(rows.at(-1).element);
    }
    wrapper.unmount();
  });

  it("hands focus back to the row when the context menu closes", async () => {
    // A `target` menu has no activator, so Vuetify's Escape refocuses nothing
    // and focus fell to the page. The row the menu opened on gets it back.
    selectRows([row(1, "present")]);
    const opener = document.createElement("button");
    const elsewhere = document.createElement("input");
    document.body.append(opener, elsewhere);
    const wrapper = mount(ShelfSelectionBar, {
      ...globalOpts,
      attachTo: document.body,
    });
    const contextMenu = () => wrapper.findAll(".shelf-menu[role='menu']").at(-1);

    // Escape from inside the menu: focus is on a row of the closing menu.
    opener.focus();
    wrapper.vm.openContextMenu(1, 2);
    await wrapper.vm.$nextTick();
    contextMenu().find(".ctx-item:not([disabled])").element.focus();
    wrapper.vm.contextOpen = false;
    await wrapper.vm.$nextTick();
    expect(document.activeElement).toBe(opener);

    // The menu's rows gone from under focus: it dropped to the page.
    wrapper.vm.openContextMenu(1, 2);
    await wrapper.vm.$nextTick();
    document.activeElement.blur();
    wrapper.vm.contextOpen = false;
    await wrapper.vm.$nextTick();
    expect(document.activeElement).toBe(opener);

    // Something else took focus (a verb's dialog): it keeps it.
    wrapper.vm.openContextMenu(1, 2);
    await wrapper.vm.$nextTick();
    elsewhere.focus();
    wrapper.vm.contextOpen = false;
    await wrapper.vm.$nextTick();
    expect(document.activeElement).toBe(elsewhere);

    wrapper.unmount();
    opener.remove();
    elsewhere.remove();
  });

  it("refuses Forget while a copy is still on disk", async () => {
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const forget = verb(wrapper, "forget");
    expect(forget.attributes("disabled")).toBeDefined();
    expect(tip(forget)).toContain("files are gone");
  });

  it("refuses Forget on a drive it could not read", async () => {
    // The one that matters. `unreachable` is not `missing`: an unplugged NAS
    // must never be one press away from losing its curation.
    selectRows([row(1, "unreachable")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(verb(wrapper, "forget").attributes("disabled")).toBeDefined();
  });

  it("offers Forget once every copy is missing", async () => {
    selectRows([row(1, "missing")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(verb(wrapper, "forget").attributes("disabled")).toBeUndefined();
  });

  it("offers Forget on a mixed selection and says how many it will take", async () => {
    // The server forgets what it can and reports the rest, so the bar must not
    // refuse the whole gesture because one file came back.
    selectRows([row(1, "missing"), row(2, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const forget = verb(wrapper, "forget");
    expect(forget.attributes("disabled")).toBeUndefined();
    expect(tip(forget)).toContain("the 1 whose files are gone");
  });

  it("names every pill verb, and keeps the name stable as the selection changes", async () => {
    // A pill button is named by its visible words where it has them, and by
    // its aria-label where it is an icon. The name is the VERB and never
    // changes, because the tooltip beside it is the refusal and changes with the
    // selection.
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const name = (button) =>
      button.attributes("aria-label") || button.text().trim();
    const verbs = pillVerbs(wrapper);
    expect(verbs.length).toBeGreaterThan(0);
    for (const button of verbs) expect(name(button)).toBeTruthy();

    const before = name(verb(wrapper, "move"));
    expect(before).toBe("Move to…");
    selectRows([row(2, "missing")]);
    await wrapper.vm.$nextTick();
    expect(name(verb(wrapper, "move"))).toBe(before);
  });

  it("labels Assign, Move and Favourite on the pill, and puts H on the heart", () => {
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(verb(wrapper, "assign").text()).toBe("Assign");
    expect(verb(wrapper, "move").text()).toBe("Move to…");
    const favourite = verb(wrapper, "favourite");
    expect(favourite.text()).toContain("Favourite");
    expect(favourite.find("kbd").text()).toBe("H");
    expect(favourite.find("kbd").attributes("aria-hidden")).toBe("true");
  });

  it("lays the pill out as count, verbs, ⋯, then the removal and Clear", () => {
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(pillVerbs(wrapper).map((b) => b.attributes("data-verb"))).toEqual([
      "assign",
      "move",
      "favourite",
      "more",
      "forget",
      "clear",
    ]);
    // The destructive verb is the error-coloured one, and it is not last.
    const forget = verb(wrapper, "forget");
    expect(forget.classes()).toContain("bar-btn--danger");
    expect(verb(wrapper, "clear").classes()).not.toContain("bar-btn--danger");
    expect(verb(wrapper, "clear").attributes("aria-label")).toBe(
      "Clear selection (Esc)",
    );
  });

  it("moves the verbs that have no pill slot under ⋯, with their gates", () => {
    // Stack, unstack, rename, set thumbnail and delete are on the ⋯ menu and
    // not on the pill. Each keeps its gate: the refusal is the same tooltip the
    // context menu carries.
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const more = wrapper
      .findAll(".selbar .ctx-menu")
      .find((menu) => menu.find('[data-verb="delete"]').exists());
    for (const name of ["stack", "unstack", "rename", "set-icon", "delete"]) {
      expect(more.find(`[data-verb="${name}"]`).exists(), name).toBe(true);
      expect(pillVerbs(wrapper).map((b) => b.attributes("data-verb")), name)
        .not.toContain(name);
    }
    // Stack refuses one model with its reason, under ⋯ as on the menu.
    expect(more.find('[data-verb="stack"]').attributes("disabled")).toBeDefined();
    expect(tip(more.find('[data-verb="stack"]'))).toContain("Select two or more");
    // The pill's own verbs are not repeated under ⋯: Move, Favourite and
    // Remove by their data-verb, Assign by its pickers, which carry no verb.
    for (const name of ["assign", "move", "favourite", "forget"]) {
      expect(more.find(`[data-verb="${name}"]`).exists(), name).toBe(false);
    }
    const pickers = wrapper.findAllComponents({ name: "AddToEntityControl" });
    expect(pickers.some((picker) => more.element.contains(picker.element))).toBe(false);
  });

  it("offers Rename under ⋯ disabled, with its reason, on a selection of two", async () => {
    const store = selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.find(".selbar .ctx-menu [data-verb=\"rename\"]").attributes("disabled")).toBeUndefined();
    store.rows = [...store.rows, row(2, "present")];
    store.toggleSelected(2);
    await wrapper.vm.$nextTick();
    const rename = wrapper.find(".selbar .ctx-menu [data-verb=\"rename\"]");
    expect(rename.attributes("disabled")).toBeDefined();
    expect(tip(rename)).toBeTruthy();
  });

  it("clears the selection from the × on the pill", async () => {
    const store = selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    await verb(wrapper, "clear").trigger("click");
    expect(store.selectedRows).toEqual([]);
  });

  it("words Hide by the selection, and emits it rather than hiding", async () => {
    const hideRow = (wrapper) =>
      wrapper.findAll(".ctx-item").find((mi) => / models?( again)?$/.test(mi.text()));
    const store = selectRows([row(1, "present"), row(2, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(hideRow(wrapper).text()).toBe("Hide 2 models");

    await hideRow(wrapper).trigger("click");
    expect(wrapper.emitted("hide-models")).toHaveLength(1);

    // One of the two already hidden: the verb still hides, the one left.
    store.setFilters({ showHidden: true });
    store.hiddenModelIds = new Set([1]);
    await wrapper.vm.$nextTick();
    expect(hideRow(wrapper).text()).toBe("Hide model");
    // Both hidden: now it is the way back.
    store.hiddenModelIds = new Set([1, 2]);
    await wrapper.vm.$nextTick();
    expect(hideRow(wrapper).text()).toBe("Show 2 models again");
  });

  it("emits rather than acting, so the confirmations live in one place", async () => {
    // The two confirmations (Forget, Stack) are the view's, and this is what
    // keeps them there: the pill never calls a store verb of its own.
    selectRows([row(1, "missing"), row(2, "missing")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    await verb(wrapper, "forget").trigger("click");
    await verb(wrapper, "rename").trigger("click");
    expect(wrapper.emitted("forget")).toHaveLength(1);
    // Rename is disabled at two rows, so nothing is emitted - which is the
    // other half of the same contract.
    expect(wrapper.emitted("rename")).toBeUndefined();
  });

  it("hands Assign the rows it can address, not the whole selection", async () => {
    // A checkpoint 400s on the attachment route and an unhashed row has no hash
    // to be addressed by. Handing them in anyway would compute the tri-state
    // across rows that can never be attached, so a person every adapter is
    // already assigned to would still read as partial.
    selectRows([
      row(1, "present"),
      row(2, "present", { file_kind: "checkpoint" }),
      row(3, "present", { sha256: null }),
    ]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(picker(wrapper, "character").props("subjectIds")).toEqual([1]);
    expect(tip(picker(wrapper, "character"))).toContain("the 1 of 3");
  });

  it("hands Assign every member of a ticked stack, and reads theirs", async () => {
    // One row stands for the stack, with the cover's id. Handing the picker
    // that id alone assigned the cover and left the rest of the stack out, and
    // the tri-state has to read partial when only some members are attached.
    selectRows([
      row(1, "present", {
        stack_id: 7,
        stack_position: 0,
        attachments: [{ entity_type: "character", entity_id: 4 }],
      }),
      row(2, "present", { stack_id: 7, stack_position: 1 }),
      row(3, "present", {
        stack_id: 7,
        stack_position: 2,
        file_kind: "checkpoint",
      }),
    ]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(picker(wrapper, "character").props("subjectIds")).toEqual([1, 2]);
    expect(picker(wrapper, "character").props("membership")["4"]).toEqual(
      new Set(["1"]),
    );
    expect(tip(picker(wrapper, "character"))).toContain("the 2 of 3");
  });

  it("refuses Assign when nothing in the selection can take one", async () => {
    selectRows([row(1, "present", { file_kind: "checkpoint" })]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(picker(wrapper, "set").props("disabled")).toBe(true);
  });

  it("builds the membership map off the rows, so nothing is fetched", async () => {
    // `attachments` come back on the list. Supplying the map is also what
    // switches the picker out of its picture readers, which cannot answer
    // "which of these ADAPTERS is in this set" at all.
    selectRows([
      row(1, "present", {
        attachments: [
          { entity_type: "character", entity_id: 4 },
          { entity_type: "set", entity_id: 9 },
        ],
      }),
      row(2, "present", {
        attachments: [{ entity_type: "character", entity_id: 4 }],
      }),
    ]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const byCharacter = picker(wrapper, "character").props("membership");
    expect(byCharacter["4"]).toEqual(new Set(["1", "2"]));
    expect(picker(wrapper, "set").props("membership")["9"]).toEqual(
      new Set(["1"]),
    );
    // Empty and not null: an object with no keys still means "the host owns
    // this", and null would send the picker back to reading picture membership.
    expect(picker(wrapper, "set").props("membership")["4"]).toBeUndefined();
  });

  it("passes an empty map rather than null when nothing is attached", async () => {
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(picker(wrapper, "character").props("membership")).toEqual({});
  });

  it("turns the picker's attach and detach into one store call each", async () => {
    const store = selectRows([row(1, "present")]);
    const setAttachment = vi.fn();
    store.setAttachment = setAttachment;
    const wrapper = mount(ShelfSelectionBar, globalOpts);

    picker(wrapper, "character").vm.$emit("attach", {
      entityType: "character",
      entityId: 4,
      entityName: "Alice",
      subjectIds: ["1"],
    });
    picker(wrapper, "set").vm.$emit("detach", {
      entityType: "set",
      entityId: 9,
      subjectIds: ["1"],
    });
    await wrapper.vm.$nextTick();

    expect(setAttachment.mock.calls[0][0].attach).toBe(true);
    expect(setAttachment.mock.calls[1][0]).toMatchObject({
      entityType: "set",
      entityId: 9,
      attach: false,
    });
  });

  it("says what the selection weighs, stack members included", async () => {
    // The figure is what makes a bulk verb reviewable: "Forget these 2" says
    // nothing about what is reclaimed. A stack counts every member, because the
    // verbs act on the whole run and one row stands for all of it.
    selectRows([
      row(1, "present", { file_size: 1024 * 1024 * 200 }),
      row(2, "present", {
        file_size: 1024 * 1024 * 100,
        stack_id: 7,
        stack_position: 0,
      }),
      row(3, "present", {
        file_size: 1024 * 1024 * 100,
        stack_id: 7,
        stack_position: 1,
      }),
    ]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    // Two rows drawn (the stack folded into one), three files counted.
    // The pill shows the figures and the sentence is in the tooltip: it floats
    // over the list and every character of it costs a row underneath.
    expect(wrapper.find(".selbar-count").text()).toBe("2· 400.0 MB");
    expect(tip(wrapper.find(".selbar-count"))).toBe(
      "2 models selected · 400.0 MB",
    );
  });

  it("states the count alone when no size is recorded", async () => {
    // A file the hash worker has not reached has no size. `0 B` would claim the
    // selection is empty, which is a different and wrong statement.
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.find(".selbar-count").text()).toBe("1");
    expect(tip(wrapper.find(".selbar-count"))).toBe("1 model selected");
  });

  it("offers Stack for two present adapters in one folder", async () => {
    selectRows([row(1, "present"), row(2, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    await verb(wrapper, "stack").trigger("click");
    expect(wrapper.emitted("stack")).toHaveLength(1);
  });

  it("refuses Stack across folders, which would invent a run", async () => {
    // The gate the route enforces in `apply_stack`: a run is files that sit
    // together, so stacking across two drives would create one that never was.
    selectRows([
      row(1, "present"),
      row(2, "present", {
        locations: [{ state: "present", folder_id: 2, relpath: "y" }],
      }),
    ]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const stack = verb(wrapper, "stack");
    expect(stack.attributes("disabled")).toBeDefined();
    expect(tip(stack)).toContain("one folder");
  });

  it("names the missing file, not the folders, when a copy is not there", async () => {
    // The two refusals are different repairs. An unplugged drive is fixed by
    // plugging it in; being told the files are in different folders would send
    // the reader to move something instead, and they are in one folder.
    selectRows([row(1, "present"), row(2, "unreachable")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const stack = verb(wrapper, "stack");
    expect(stack.attributes("disabled")).toBeDefined();
    expect(tip(stack)).toContain("on this machine");
    expect(tip(stack)).not.toContain("folder");
  });

  it("refuses Stack on one model or a checkpoint", async () => {
    const store = selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(verb(wrapper, "stack").attributes("disabled")).toBeDefined();

    store.rows = [
      ...store.rows,
      row(2, "present", { file_kind: "checkpoint" }),
    ];
    store.toggleSelected(2);
    await wrapper.vm.$nextTick();
    expect(tip(verb(wrapper, "stack"))).toContain("Only adapters");
  });

  it("OFFERS Stack on a row that is already stacked, as a fuse", async () => {
    // This used to be a refusal - "something here is already part of a run" -
    // and it was the gate that made stacking two stacks impossible. Fusing is
    // the operation the bar now exists to offer, so the button has to be live
    // and has to say which of the two things it will do.
    selectRows([row(1, "present"), row(3, "present", { stack_id: 7 })]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    await wrapper.vm.$nextTick();

    expect(verb(wrapper, "stack").attributes("disabled")).toBeUndefined();
    expect(tip(verb(wrapper, "stack"))).toContain("Fuse");
  });

  it("refuses Ungroup unless everything selected is in a stack", async () => {
    const store = selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(verb(wrapper, "unstack").attributes("disabled")).toBeDefined();
    expect(tip(verb(wrapper, "unstack"))).toContain("not part of a stack");

    store.rows = [row(3, "present", { stack_id: 7 })];
    store.clearSelection();
    store.toggleSelected(3);
    await wrapper.vm.$nextTick();
    expect(verb(wrapper, "unstack").attributes("disabled")).toBeUndefined();
  });

  it("clears the selection without touching the rows", async () => {
    const store = selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    // Clear lives under the count, which is the pill's one dropdown: "I meant
    // all of them" and "never mind" are the two things you say about a
    // selection, so they sit on the selection itself.
    const clear = wrapper
      .findAll(".ctx-item")
      .find((item) => item.text().includes("Clear selection"));
    await clear.trigger("click");
    expect(store.selectedRows).toHaveLength(0);
    expect(store.rows).toHaveLength(1);
  });
});

describe("Set trigger words", () => {
  const item = (wrapper) =>
    wrapper
      .findAll(".ctx-item")
      .find((mi) => mi.text().includes("Set trigger words"));

  it("is offered on adapters and emits its verb", async () => {
    selectRows([row(1, "present"), row(2, "present", { file_kind: "unknown" })]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(item(wrapper).attributes("disabled")).toBeUndefined();
    await item(wrapper).trigger("click");
    expect(wrapper.emitted("set-trigger-words")).toHaveLength(1);
  });

  it("stays listed, disabled, on a selection holding a base model", async () => {
    selectRows([
      row(1, "present"),
      row(2, "present", { file_kind: "checkpoint", kind: null }),
    ]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(item(wrapper).attributes("disabled")).toBeDefined();
    await item(wrapper).trigger("click");
    expect(wrapper.emitted("set-trigger-words")).toBeUndefined();
  });
});

describe("Look up base model on Civitai", () => {
  it("is offered on a model with no base model and emits its verb", async () => {
    selectRows([row(1, "present"), row(2, "present", { base_model: null })]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(verb(wrapper, "lookup-base-model").attributes("disabled")).toBeUndefined();
    await verb(wrapper, "lookup-base-model").trigger("click");
    expect(wrapper.emitted("lookup-base-model")).toHaveLength(1);
  });

  it("stays listed, disabled with its reason, when no model would be asked about", async () => {
    selectRows([
      row(1, "present"),
      // The owner's "none of these": a ruling, not a blank to fill.
      row(2, "present", { base_model: null, base_model_source: "user" }),
      // A header naming it through modelspec outranks Civitai.
      row(5, "present", { base_model: null, base_model_source: "declared" }),
      row(3, "present", { base_model: null, sha256: null }),
      row(4, "present", { base_model: null, file_kind: "vae" }),
    ]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const item = verb(wrapper, "lookup-base-model");
    expect(item.attributes("disabled")).toBeDefined();
    expect(tip(item)).toContain("no base model");
    await item.trigger("click");
    expect(wrapper.emitted("lookup-base-model")).toBeUndefined();
  });

  it("is offered on more models than one request takes", () => {
    selectRows(
      Array.from({ length: 101 }, (_, i) =>
        row(i + 1, "present", { base_model: null }),
      ),
    );
    const item = verb(
      mount(ShelfSelectionBar, globalOpts),
      "lookup-base-model",
    );
    expect(item.attributes("disabled")).toBeUndefined();
  });

  it("waits for a lookup already in flight", async () => {
    const store = selectRows([row(1, "present", { base_model: null })]);
    store.lookupBusy = true;
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(verb(wrapper, "lookup-base-model").attributes("disabled")).toBeDefined();
    expect(tip(verb(wrapper, "lookup-base-model"))).toContain("already running");
  });
});

describe("the delete verb", () => {
  /**
   * Register folder 1, which every `row()` above puts its copy in.
   *
   * `deletable` is the server's, and not derivable from `kind`: PixlStash's own
   * download folder is `foreign` and deletable, the HuggingFace cache is
   * `foreign` and not.
   */
  function registerFolder(kind = "user", deletable = kind === "user") {
    const folders = useModelFoldersStore();
    folders.folders = [
      { id: 1, path: "/m", kind, movable: "per_item", owner: null, deletable },
    ];
    return folders;
  }

  it("offers Delete for a file in the owner's own folder", () => {
    registerFolder("user");
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const del = verb(wrapper, "delete");
    expect(del.attributes("disabled")).toBeUndefined();
    expect(del.text()).toContain("Move to Trash");
  });

  it("refuses a file in a folder PixlStash keeps for itself", () => {
    // The HuggingFace cache is a symlink store shared with every other tool on
    // the machine. The shelf lists it so the owner can see what it costs, not
    // so the shelf can unlink from it.
    registerFolder("foreign");
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const del = verb(wrapper, "delete");
    expect(del.attributes("disabled")).toBeDefined();
    expect(tip(del)).toContain("your own folders");
  });

  it("refuses a copy on a drive it could not read", () => {
    // `unreachable` is "we could not look", and the bytes are still out there.
    registerFolder("user");
    selectRows([row(1, "unreachable")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(verb(wrapper, "delete").attributes("disabled")).toBeDefined();
  });

  it("refuses the whole model when one of its copies is untouchable", () => {
    // Deleted whole or not at all: unlinking the reachable half would leave the
    // row the owner wanted gone still on the shelf.
    const folders = registerFolder("user");
    folders.folders = [
      ...folders.folders,
      { id: 2, path: "/hf", kind: "foreign", movable: "fixed", owner: "hf" },
    ];
    selectRows([
      row(1, "present", {
        locations: [
          { state: "present", folder_id: 1, relpath: "a" },
          { state: "present", folder_id: 2, relpath: "b" },
        ],
      }),
    ]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(verb(wrapper, "delete").attributes("disabled")).toBeDefined();
  });

  it("says Permanently delete while Shift is held", async () => {
    registerFolder("user");
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);

    window.dispatchEvent(new KeyboardEvent("keydown", { shiftKey: true }));
    await wrapper.vm.$nextTick();
    const del = verb(wrapper, "delete");
    expect(del.text()).toContain("Permanently delete");
    expect(tip(del)).toContain("no undo");

    window.dispatchEvent(new KeyboardEvent("keyup", { shiftKey: false }));
    await wrapper.vm.$nextTick();
    expect(verb(wrapper, "delete").text()).toContain("Move to Trash");
  });

  it("reads permanence off the press, not off the tracked key state", async () => {
    // The label may be a moment stale - a blur with Shift down never fires its
    // keyup - and a stale label must never turn a trash into an unlink.
    registerFolder("user");
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);

    await verb(wrapper, "delete").trigger("click");
    expect(wrapper.emitted("delete")).toEqual([[false]]);

    await verb(wrapper, "delete").trigger("click", { shiftKey: true });
    expect(wrapper.emitted("delete")[1]).toEqual([true]);
  });

  it("puts the same verb in the context menu, in the danger treatment", async () => {
    registerFolder("user");
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const item = wrapper
      .findAll(".ctx-item")
      .find((mi) => mi.text().includes("Move to Trash"));
    expect(item.classes()).toContain("ctx-item--danger");

    await item.trigger("click", { shiftKey: true });
    expect(wrapper.emitted("delete")).toEqual([[true]]);
  });
});

describe("Copy SHA-256", () => {
  // The hash is in the file line's tooltip; this is its route for a keyboard
  // and for anyone who needs the characters rather than a look at them.
  const item = (wrapper) =>
    wrapper.findAll(".ctx-item").find((mi) => mi.text().includes("SHA-256"));

  it("puts every selected model's whole hash on the clipboard", async () => {
    const writeText = vi.fn().mockResolvedValue();
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    try {
      selectRows([row(1, "present"), row(2, "present")]);
      const wrapper = mount(ShelfSelectionBar, globalOpts);
      await item(wrapper).trigger("click");
      expect(writeText).toHaveBeenCalledWith(
        `${"1".repeat(64)}\n${"2".repeat(64)}`,
      );
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("says how many of the selection had no hash to copy", async () => {
    const writeText = vi.fn().mockResolvedValue();
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    try {
      selectRows([
        row(1, "present"),
        row(2, "present", { sha256: null }),
        row(3, "present"),
      ]);
      const wrapper = mount(ShelfSelectionBar, globalOpts);
      await item(wrapper).trigger("click");
      await flushPromises();
      expect(useNoticeStore().notices.at(-1).text).toBe(
        "Copied 2 SHA-256 hashes. 1 of 3 selected had none.",
      );
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("is refused, with the reason, for a checkpoint not hashed yet", () => {
    selectRows([row(1, "present", { sha256: null, hash_pending: true })]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(item(wrapper).attributes("disabled")).toBeDefined();
    expect(tip(item(wrapper))).toBe("Not hashed yet");
  });

  it("does not promise a hash to a model that never gets one", () => {
    // A cached Hugging Face repo is a directory: nothing hashes it.
    selectRows([
      row(1, "present", {
        sha256: null,
        hash_pending: false,
        file_kind: "unknown",
      }),
    ]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(tip(item(wrapper))).toBe("No file hash");
    const newSet = wrapper
      .findAll(".ctx-item")
      .find((mi) => mi.text().includes("New workflow set"));
    expect(newSet.attributes("disabled")).toBeDefined();
    expect(tip(newSet)).toBe(
      "A set keeps its models by file hash, and this one has none.",
    );
  });
});

describe("Open in file manager", () => {
  // The verb acts on the machine PixlStash runs on rather than on the library,
  // so what this file can assert is the gate and the emit: whether the item is
  // offered, and that pressing it hands the decision to the view.
  const item = (wrapper) =>
    wrapper
      .findAll(".ctx-item")
      .find((mi) => mi.text().includes("Open in file manager"));

  it("is offered for one model whose file is actually there", () => {
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(item(wrapper).attributes("disabled")).toBeUndefined();
  });

  it("is offered when ONE of several copies is there", () => {
    // A model catalogued in two folders, one of them on a drive that is not
    // plugged in: the present copy is what opens, so the verb is live. `every`
    // rather than `some` would refuse it and there would be no way to reach a
    // file that is sitting right there.
    selectRows([
      row(1, "present", {
        locations: [
          {
            state: "unreachable",
            folder_id: 2,
            folder_path: "/nas",
            relpath: "x",
          },
          { state: "present", folder_id: 1, folder_path: "/m", relpath: "x" },
        ],
      }),
    ]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(item(wrapper).attributes("disabled")).toBeUndefined();
  });

  it("is refused when the copy is missing or its drive is unplugged", async () => {
    for (const state of ["missing", "unreachable"]) {
      setActivePinia(createPinia());
      selectRows([row(1, state)]);
      const wrapper = mount(ShelfSelectionBar, globalOpts);
      expect(item(wrapper).attributes("disabled")).toBeDefined();
      expect(tip(item(wrapper))).toContain("no copy of this");
    }
  });

  it("is a single-selection verb: forty rows would be forty windows", () => {
    selectRows([row(1, "present"), row(2, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(item(wrapper)).toBeUndefined();
  });

  it("emits rather than calling, like every other verb here", async () => {
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    await item(wrapper).trigger("click");
    expect(wrapper.emitted("open-location")).toHaveLength(1);
  });
});

describe("the two verbs that act inside a run", () => {
  // Cover and Take-out are the only verbs whose subject is ONE file of a
  // stack, so the gate they share is the one worth asserting: a whole run
  // selected is somebody else's business (Ungroup's), and a loose row is in no
  // run at all.

  /** A two-member run on the shelf, with only the ids given selected. */
  function selectInRun(ids) {
    const store = useModelShelfStore();
    store.rows = [
      row(1, "present", { stack_id: 7, stack_position: 0 }),
      row(2, "present", { stack_id: 7, stack_position: 1 }),
    ];
    store.clearSelection();
    for (const id of ids) store.toggleSelected(id);
    return store;
  }

  function menuItem(wrapper, text) {
    return wrapper.findAll(".ctx-item").find((b) => b.text().includes(text));
  }

  it("offers both verbs on one member of a run", () => {
    selectInRun([2]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.vm.coverable).toBe(true);
    expect(wrapper.vm.releasable).toBe(true);
    expect(
      menuItem(wrapper, "Make this the cover").attributes("disabled"),
    ).toBeUndefined();
    expect(
      menuItem(wrapper, "Take out of this run").attributes("disabled"),
    ).toBeUndefined();
  });

  it("refuses to make the cover the cover, and says so rather than hiding", () => {
    selectInRun([1]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.vm.coverable).toBe(false);
    const entry = menuItem(wrapper, "Make this the cover");
    expect(entry.attributes("disabled")).toBeDefined();
    expect(tip(entry)).toContain("already stands for its run");
    // Still releasable: the cover is a file of the run like any other, and
    // taking it out promotes the one behind it.
    expect(wrapper.vm.releasable).toBe(true);
  });

  it("refuses both on a whole run, and points at Ungroup", () => {
    // Every member selected IS the run - that is what selecting a collapsed
    // row does - and "take a run out of itself" is not a gesture.
    selectInRun([1, 2]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.vm.selectedMembers).toHaveLength(0);
    expect(wrapper.vm.coverable).toBe(false);
    expect(wrapper.vm.releasable).toBe(false);
    expect(tip(menuItem(wrapper, "Take out of this run"))).toContain("Ungroup");
  });

  it("refuses a cover on two files at once: a run has one", () => {
    const store = useModelShelfStore();
    store.rows = [
      row(1, "present", { stack_id: 7, stack_position: 0 }),
      row(2, "present", { stack_id: 7, stack_position: 1 }),
      row(3, "present", { stack_id: 7, stack_position: 2 }),
    ];
    store.clearSelection();
    store.toggleSelected(2);
    store.toggleSelected(3);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.vm.coverable).toBe(false);
    // Taking two files out at once is fine, though: they are two files.
    expect(wrapper.vm.releasable).toBe(true);
    expect(menuItem(wrapper, "Take out of their runs")).toBeDefined();
  });

  it("refuses to Ungroup a run the reader only picked one file of", () => {
    // The gate `stack_id != null` is true of a member too, so on its own it
    // would let picking one checkpoint break up the whole run of six. Take-out
    // is the verb for one file; this one is for the run.
    selectInRun([2]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.vm.unstackable).toBe(false);
    expect(tip(verb(wrapper, "unstack"))).toContain("select the run itself");

    // ...and the run itself still ungroups, which is the positive control.
    selectInRun([1, 2]);
    const whole = mount(ShelfSelectionBar, globalOpts);
    expect(whole.vm.unstackable).toBe(true);
  });

  it("refuses on a loose row, because there is no run to act inside", () => {
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.vm.coverable).toBe(false);
    expect(wrapper.vm.releasable).toBe(false);
    expect(tip(menuItem(wrapper, "Take out of this run"))).toContain(
      "not part of a run",
    );
  });

  it("emits rather than calling, like every other verb here", async () => {
    selectInRun([2]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    await menuItem(wrapper, "Make this the cover").trigger("click");
    await menuItem(wrapper, "Take out of this run").trigger("click");
    expect(wrapper.emitted("make-cover")).toHaveLength(1);
    expect(wrapper.emitted("remove-from-stack")).toHaveLength(1);
  });
});

describe("Hide, over selected cards from pictures", () => {
  const hideRows = (wrapper) =>
    wrapper.findAll(".ctx-item").filter((b) => /workflow sets?( again)?$/.test(b.text()));

  it("is not on the menu while no card from pictures is selected", () => {
    // The row list draws no sets, and a file picked in a tray is not one.
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(hideRows(wrapper)).toHaveLength(0);
  });

  it("leads both menus, counts the cards and emits", async () => {
    selectRows([row(1, "present"), row(2, "present")]);
    const wrapper = mount(ShelfSelectionBar, {
      ...globalOpts,
      props: { sets: [{ hidden: false }, { hidden: false }] },
    });
    // Under `⋯` and at the pointer: one list, drawn twice.
    expect(hideRows(wrapper).map((b) => b.text())).toEqual([
      "Hide 2 workflow sets",
      "Hide 2 workflow sets",
    ]);
    // The pill's `⋯` leads with Hide, since Favourite is on the pill; the
    // context menu, which has no pill beside it, still leads with Favourite.
    const [more, pointer] = wrapper.findAll(".shelf-menu[role='menu']").slice(-2);
    expect(more.findAll(".ctx-item")[0].text()).toBe("Hide 2 workflow sets");
    expect(pointer.findAll(".ctx-item")[0].text()).toContain("Favourite");
    for (const menu of [more, pointer]) {
      expect(
        menu.findAll(".ctx-item").map((item) => item.text()),
      ).toContain("Hide 2 workflow sets");
    }
    await hideRows(wrapper)[0].trigger("click");
    expect(wrapper.emitted("hide-sets")).toHaveLength(1);
    // Never the file verbs' emits: this one touches no file.
    expect(wrapper.emitted("delete")).toBeUndefined();
    expect(wrapper.emitted("forget")).toBeUndefined();
  });

  it("offers Show again once every selected card is hidden", () => {
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, {
      ...globalOpts,
      props: { sets: [{ hidden: true }] },
    });
    expect(hideRows(wrapper)[0].text()).toBe("Show workflow set again");
  });
});

describe("Keep one copy", () => {
  // The gate is the row's own count of copies ON THE DISK, which is what the
  // shelf calls a duplicate everywhere else: the hub is content-addressed, so a
  // second `present` copy IS the same bytes written twice.
  const twice = (id) => ({
    ...row(id, "present"),
    locations: [
      {
        state: "present",
        folder_id: 1,
        folder_path: "/a",
        relpath: "x.safetensors",
      },
      {
        state: "present",
        folder_id: 2,
        folder_path: "/b",
        relpath: "y.safetensors",
      },
    ],
  });

  it("is offered for one model with two copies on the disk", () => {
    selectRows([twice(1)]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.vm.mergeable).toBe(true);
  });

  it("is refused for a model with one copy", () => {
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.vm.mergeable).toBe(false);
  });

  it("is refused for a copy that is only registered, not on the disk", () => {
    // Two rows and one file is not a duplicate: `missing` is a registration,
    // and offering the verb there would promise to reclaim disk that is not
    // being used.
    selectRows([
      {
        ...row(1, "present"),
        locations: [
          { state: "present", folder_id: 1, folder_path: "/a", relpath: "x" },
          { state: "missing", folder_id: 2, folder_path: "/b", relpath: "y" },
        ],
      },
    ]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.vm.mergeable).toBe(false);
  });

  it("is refused for a whole run", async () => {
    // A collapsed run is one ROW and several models, and it carries the cover's
    // copy count - so the verb would be offered on the run and act on the cover
    // alone while the pill said six. It deletes bytes; it asks for a model.
    const cover = twice(1);
    selectRows([
      {
        ...cover,
        members: [cover, twice(2)],
        memberIds: [1, 2],
      },
    ]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.vm.mergeable).toBe(false);
  });

  it("is refused for two models at once", async () => {
    // The keeper is a per-model choice; a batch would be a table of radio
    // groups rather than a dialog.
    const store = selectRows([twice(1)]);
    store.rows = [...store.rows, twice(2)];
    store.toggleSelected(2);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    await wrapper.vm.$nextTick();
    expect(wrapper.vm.mergeable).toBe(false);
  });
});

describe("Edit set, on a set from pictures", () => {
  const cloneItem = (wrapper) =>
    wrapper
      .findAll(".ctx-item")
      .find((b) => b.text().includes("Edit set"));

  /** A checkpoint that ran with one LoRA, the checkpoint selected. */
  function selectHead() {
    const store = selectRows([
      row(1, "present", { file_kind: "checkpoint", kind: null }),
      row(2, "present"),
    ]);
    store.toggleSelected(2);
    store.workflowSets = {
      combinations: [
        {
          key: "1+2",
          models: [
            { id: 1, name: "m1.safetensors", kind: "checkpoint" },
            { id: 2, name: "m2.safetensors", kind: "adapter" },
          ],
          recipes: 1,
          picture_count: 1,
          covers: [],
        },
      ],
      handMade: [],
      setChecks: [],
    };
    return store;
  }

  it("is on the menu opened on a card, and names that card's set", async () => {
    selectHead();
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    wrapper.vm.openContextMenu(1, 2, "model:1");
    await wrapper.vm.$nextTick();
    await cloneItem(wrapper).trigger("click");
    expect(wrapper.emitted("clone-set")).toHaveLength(1);
    expect(wrapper.emitted("clone-set")[0][0].key).toBe("model:1");
  });

  it("is not on a menu opened on anything else, though the same file is selected", async () => {
    // A tray row, a row of the list: the head file selected, but no card.
    selectHead();
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    wrapper.vm.openContextMenu(1, 2);
    await wrapper.vm.$nextTick();
    expect(cloneItem(wrapper)).toBeUndefined();
    // Nor under the pill's ⋯ once a card's menu has closed.
    wrapper.vm.openContextMenu(1, 2, "model:1");
    wrapper.vm.contextOpen = false;
    await wrapper.vm.$nextTick();
    expect(cloneItem(wrapper)).toBeUndefined();
  });
});

describe("favourites (#1578)", () => {
  beforeEach(() => {
    setFavourites.mockReset().mockResolvedValue({ model: [], workflow: [], set: [] });
  });

  it("leads the menu with Favourite, and says Unfavourite when every keyed model already is one", async () => {
    selectRows([row(1, "present"), row(2, "present")]);
    useFavouritesStore().keys = {
      model: ["1".repeat(64), "2".repeat(64)],
      workflow: [],
      set: [],
    };
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const menu = wrapper.findAll(".shelf-menu[role='menu']").at(-1);
    expect(menu.findAll(".ctx-item")[0].text()).toContain("Unfavourite");
  });

  it("reads Favourite on a mixed selection, and the heart favourites every hash in it", async () => {
    selectRows([row(1, "present"), row(2, "present")]);
    useFavouritesStore().keys = { model: ["1".repeat(64)], workflow: [], set: [] };
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    const menu = wrapper.findAll(".shelf-menu[role='menu']").at(-1);
    expect(menu.findAll(".ctx-item")[0].text()).toContain("Favourite");
    expect(menu.findAll(".ctx-item")[0].text()).not.toContain("Unfavourite");
    await wrapper.find('[data-verb="favourite"]').trigger("click");
    await flushPromises();
    expect(setFavourites).toHaveBeenCalledWith(
      "model",
      ["1".repeat(64), "2".repeat(64)],
      true,
    );
  });

  it("forgets the card a closed context menu was opened on", async () => {
    selectRows([row(1, "present")]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    wrapper.vm.openContextMenu(1, 2, "model:9");
    wrapper.vm.contextOpen = false;
    await wrapper.vm.$nextTick();
    await wrapper.find('[data-verb="favourite"]').trigger("click");
    await flushPromises();
    expect(setFavourites.mock.calls).toEqual([["model", ["1".repeat(64)], true]]);
  });

  it("disables the heart, with its reason, when no selected model has a hash", async () => {
    selectRows([row(1, "present", { sha256: null })]);
    const wrapper = mount(ShelfSelectionBar, globalOpts);
    expect(wrapper.find('[data-verb="favourite"]').attributes("disabled")).toBeDefined();
  });
});

