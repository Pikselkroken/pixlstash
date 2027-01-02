// The filter menu's own rules, which the strip then shows: a tag is required or
// excluded but never both, raising the minimum score drags the maximum up, a
// tag-confidence rule is one chip per tag that another pick moves, every
// pick-one list follows the radiogroup contract (arrows select, one tab stop),
// its leading All/Any row puts each kind back to its own "off" value, and every
// count is the view plus exactly one filter.

import { readFileSync } from "node:fs";
import { describe, it, expect, beforeEach, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";

import FilterMenu from "./FilterMenu.vue";
import { useFilterStore } from "../../stores/useFilterStore.js";
import { useGridStore } from "../../stores/useGridStore.js";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { getFaceClusters } from "../../api/characters";
import { filterChips } from "../../utils/filterChips";
import { getPictureCount } from "../../api/pictures";
import { getTagGroups } from "../../api/tagGroups";
import { resetFilterCounts } from "../../composables/useFilterCounts";

vi.mock("../../api/tags", () => ({
  listTags: vi.fn().mockResolvedValue([
    { tag: "hat", count: 12 },
    { tag: "outdoors", count: 7 },
  ]),
}));
// No groups unless a test files some: the Tags menu then lists none.
vi.mock("../../api/tagGroups", () => ({
  getTagGroups: vi.fn(),
  createTagGroup: vi.fn(),
  reorderTagGroups: vi.fn(),
  assignTagsToGroup: vi.fn(),
}));
vi.mock("../../api/pictures", () => ({
  listComfyuiModels: vi
    .fn()
    .mockResolvedValue([{ value: "flux1-dev.safetensors", name: null }]),
  listComfyuiLoras: vi.fn().mockResolvedValue([]),
  getPictureCount: vi.fn().mockResolvedValue({ count: 3 }),
  pictureThumbnailUrl: (id) => `http://api/thumb/${id}`,
}));
vi.mock("../../api/characters", () => ({
  getFaceClusters: vi.fn(),
}));

vi.mock("../../api/workflows", () => ({
  listWorkflowCards: vi.fn().mockResolvedValue({
    cards: [
      { id: "auto:few", name: "Few", type: "img2img", picture_count: 3 },
      {
        id: "auto:hid",
        name: "Hidden one",
        hidden: true,
        picture_count: 90,
      },
      {
        id: "auto:many",
        name: "Many",
        type: "txt2img",
        picture_count: 40,
        covers: [{ url: "/c/1.webp" }, { url: "/c/2.webp" }],
      },
    ],
    one_offs: 0,
    hidden: 1,
  }),
  workflowCoverUrl: (cover) => `http://api${cover.url}`,
}));

async function mountMenu() {
  const wrapper = mount(FilterMenu, {
    props: { countBaseQuery: "set_id=4", open: true },
    global: { stubs: { "v-icon": true, Tooltip: true } },
  });
  await flushPromises();
  return wrapper;
}

async function openKind(wrapper, label) {
  const row = wrapper
    .findAll("button.fm-row")
    .find((b) => b.find(".fm-row-label").text() === label);
  expect(row, `no row "${label}"`).toBeTruthy();
  await row.trigger("click");
  await flushPromises();
}

beforeEach(() => {
  setActivePinia(createPinia());
  getPictureCount.mockClear();
  resetFilterCounts();
});

describe("FilterMenu", () => {
  it("ticks any number of workflows, one chip each, and drops a lone LoRA beside a second (#1797)", async () => {
    const store = useFilterStore();
    // The Workflow tab's LoRA pile: one workflow narrowed to one LoRA.
    store.workflowFilter = [
      { id: "auto:few", name: "Few", lora: "asset:feed", loraName: "Bo" },
    ];
    const wrapper = await mountMenu();
    await openKind(wrapper, "Workflow");

    // Most pictures first, hidden after the rest; type and covers on the row.
    const rows = wrapper.findAll(".fm-sub label.fm-check");
    expect(rows.map((r) => r.find(".fm-check-label").text())).toEqual([
      "Many",
      "Few",
      "Hidden one",
    ]);
    expect(rows[0].find(".fm-check-tag").text()).toBe("T2I");
    expect(rows[0].findAll(".fm-mosaic img").map((i) => i.attributes("src"))).toEqual([
      "http://api/c/1.webp",
      "http://api/c/2.webp",
    ]);
    expect(rows[2].find(".fm-check-hidden").exists()).toBe(true);
    expect(rows[1].find("input").element.checked).toBe(true);

    await rows[0].find("input").setValue(true);
    expect(store.workflowFilter).toEqual([
      { id: "auto:few", name: "Few" },
      { id: "auto:many", name: "Many" },
    ]);
    const workflowRow = wrapper
      .findAll("button.fm-row")
      .find((b) => b.find(".fm-row-label").text() === "Workflow");
    expect(workflowRow.find(".fm-n").text()).toBe("2");

    await rows[1].find("input").setValue(false);
    expect(store.workflowFilter).toEqual([{ id: "auto:many", name: "Many" }]);

    // A default-recipe row's value goes with its workflow, as on the chip's ×,
    // or a checkpoint filter would be left narrowing the whole library.
    store.workflowFilter = [
      ...store.workflowFilter,
      {
        id: "auto:few",
        name: "Few",
        opened: { kind: "model", value: "x.safetensors", label: "X" },
      },
    ];
    store.comfyuiModelFilter = ["x.safetensors"];
    await flushPromises();
    await rows[1].find("input").setValue(false);
    expect(store.comfyuiModelFilter).toEqual([]);
    expect(store.workflowFilter).toEqual([{ id: "auto:many", name: "Many" }]);

    await wrapper
      .findAll(".fm-sub button.tbm-ghost")
      .find((b) => b.text() === "Clear")
      .trigger("click");
    expect(store.workflowFilter).toEqual([]);
    wrapper.unmount();
  });

  it("shows no counts during a search, where the view cannot be counted", async () => {
    const wrapper = mount(FilterMenu, {
      props: { countBaseQuery: null, open: true },
      global: { stubs: { "v-icon": true, Tooltip: true } },
    });
    await flushPromises();
    await openKind(wrapper, "Faces");
    expect(getPictureCount).not.toHaveBeenCalled();
    expect(wrapper.find(".fm-sub .fm-n").text()).toBe("");
  });

  it("says the header's match count is unknown until the grid has counted", async () => {
    useGridStore().matchCount = null;
    const wrapper = await mountMenu();
    const of = wrapper.find(".fm-of");
    expect(of.find(".visually-hidden").text()).toBe("unknown");
    expect(of.find("[aria-hidden='true']").text()).toBe("–");
    wrapper.unmount();
  });

  it("adds a typed tag as has on Enter, lacks on Shift+Enter, and flips on click", async () => {
    const store = useFilterStore();
    const wrapper = await mountMenu();
    await openKind(wrapper, "Tags");
    const field = wrapper.find(".fm-sub input");

    // Nothing is listed until something is typed, and each empty row says so.
    expect(wrapper.findAll('[role="option"]')).toHaveLength(0);
    expect(wrapper.findAll(".ftf-none").map((n) => n.text())).toEqual([
      "None",
      "None",
    ]);
    await field.setValue("ha");
    expect(wrapper.findAll('[role="option"]').map((o) => o.text())).toEqual([
      "hat12Tab",
    ]);
    await field.trigger("keydown", { key: "Enter" });
    expect(store.tagFilter).toEqual(["hat"]);
    expect(field.element.value).toBe("");
    expect(wrapper.findAll(".ftf-none")).toHaveLength(1);

    await field.setValue("out");
    await field.trigger("keydown", { key: "Enter", shiftKey: true });
    expect(store.tagRejectedFilter).toEqual(["outdoors"]);

    // A tag is required or excluded, never both: its chip moves.
    const chip = (name) =>
      wrapper
        .findAll(".ftf-chip")
        .find((c) => c.find(".ftf-chip-name").text() === name);
    expect(chip("hat").classes()).toContain("ftf-chip--has");
    await chip("hat").find(".ftf-chip-body").trigger("click");
    expect(store.tagFilter).toEqual([]);
    expect(store.tagRejectedFilter).toEqual(["outdoors", "hat"]);
    expect(chip("hat").classes()).toContain("ftf-chip--lacks");

    await field.setValue("hat");
    await field.trigger("keydown", { key: "Enter" });
    expect(store.tagFilter).toEqual(["hat"]);
    expect(store.tagRejectedFilter).toEqual(["outdoors"]);

    // Tab completes like Enter, Shift+Tab like Shift+Enter.
    await field.setValue("ha");
    await field.trigger("keydown", { key: "Tab", shiftKey: true });
    expect(store.tagRejectedFilter).toEqual(["outdoors", "hat"]);
    await field.setValue("ha");
    await field.trigger("keydown", { key: "Tab" });
    expect(store.tagFilter).toEqual(["hat"]);
    // With nothing to complete, Tab is left to move focus.
    const tab = new KeyboardEvent("keydown", { key: "Tab", cancelable: true });
    field.element.dispatchEvent(tab);
    expect(tab.defaultPrevented).toBe(false);

    // Backspace in the empty field takes the last chip, never while typing.
    await field.setValue("x");
    await field.trigger("keydown", { key: "Backspace" });
    expect(store.tagRejectedFilter).toEqual(["outdoors"]);
    await field.setValue("");
    await field.trigger("keydown", { key: "Backspace" });
    expect(store.tagRejectedFilter).toEqual([]);
    expect(store.tagFilter).toEqual(["hat"]);
  });

  it("gives Problems no footer in All Pictures, and says why No character is off elsewhere", async () => {
    const wrapper = await mountMenu();
    await openKind(wrapper, "Problems");
    expect(wrapper.find(".fm-sub .tbm-footer").exists()).toBe(false);

    await wrapper.setProps({ allPicturesView: false });
    expect(wrapper.find(".fm-sub .tbm-footer").text()).toBe(
      "No character and In no set work in All Pictures.",
    );
  });

  it("raises At most to a new At least above it", async () => {
    const store = useFilterStore();
    store.maxScoreFilter = 2;
    const wrapper = await mountMenu();
    await openKind(wrapper, "Score");

    await wrapper.find('[aria-label="At least 4 stars"]').trigger("click");
    expect(store.minScoreFilter).toBe(4);
    expect(store.maxScoreFilter).toBe(4);
    expect(
      wrapper.find('[aria-label="At most 3 stars"]').attributes("disabled"),
    ).toBeDefined();
  });

  it("names the one-star rows in the singular", async () => {
    const wrapper = await mountMenu();
    await openKind(wrapper, "Score");
    const labels = wrapper
      .findAll('.fm-sub [role="radio"]')
      .map((r) => r.attributes("aria-label"));
    expect(labels).toContain("At least 1 star");
    expect(labels).toContain("At most 1 star");
    expect(labels).toContain("At least 2 stars");
    expect(labels).not.toContain("At least 1 stars");
  });

  // A Clear disables itself once it has cleared, and a disabled button cannot
  // hold focus: without a hand-off a keyboard user lands on the page.
  it("moves focus into the menu's body when a Clear disables itself", async () => {
    const store = useFilterStore();
    store.noCharacterFilter = true;
    const wrapper = mount(FilterMenu, {
      props: { countBaseQuery: "set_id=4", open: true },
      attachTo: document.body,
      global: { stubs: { "v-icon": true, Tooltip: true } },
    });
    await flushPromises();
    await openKind(wrapper, "Problems");

    const clear = wrapper.find(".fm-sub .tbm-ghost");
    clear.element.focus();
    await clear.trigger("click");
    await flushPromises();
    expect(store.noCharacterFilter).toBe(false);
    expect(clear.attributes("disabled")).toBeDefined();
    expect(document.activeElement).toBe(
      wrapper.find(".fm-sub .tbm-section input").element,
    );

    store.favouriteOnlyFilter = true;
    await flushPromises();
    const clearAll = wrapper.find(".fm-root .tbm-ghost");
    clearAll.element.focus();
    await clearAll.trigger("click");
    await flushPromises();
    expect(store.favouriteOnlyFilter).toBe(false);
    expect(document.activeElement).toBe(
      wrapper.find(".fm-root .tbm-section input").element,
    );
    wrapper.unmount();
  });

  it("keeps one confidence chip per tag: its % or the other kind moves it", async () => {
    const store = useFilterStore();
    const wrapper = await mountMenu();
    await openKind(wrapper, "Tag confidence");
    const field = wrapper.find(".fm-sub input");

    await field.setValue("hat");
    await field.trigger("keydown", { key: "Enter" });
    expect(store.tagConfidenceAboveFilter).toEqual(["hat:0.80"]);

    await wrapper.find(".ftf-thr-select").setValue("0.9");
    expect(store.tagConfidenceAboveFilter).toEqual(["hat:0.90"]);

    await field.setValue("hat");
    await field.trigger("keydown", { key: "Enter", shiftKey: true });
    expect(store.tagConfidenceAboveFilter).toEqual([]);
    expect(store.tagConfidenceBelowFilter).toEqual(["hat:0.40"]);

    // Clicking the chip is the mouse path between the two kinds.
    await wrapper.find(".ftf-chip-body").trigger("click");
    expect(store.tagConfidenceBelowFilter).toEqual([]);
    expect(store.tagConfidenceAboveFilter).toEqual(["hat:0.80"]);

    await wrapper.find(".ftf-chip-x").trigger("click");
    expect(store.tagConfidenceAboveFilter).toEqual([]);
  });

  it("edits one of the stats sidebar's per-bucket entries without the others", async () => {
    const store = useFilterStore();
    store.tagConfidenceAboveFilter = ["hat:0.20", "hat:0.40"];
    const wrapper = await mountMenu();
    await openKind(wrapper, "Tag confidence");

    const [first] = wrapper.findAll(".ftf-thr-select");
    await first.setValue("0.9");
    expect(store.tagConfidenceAboveFilter).toEqual(["hat:0.90", "hat:0.40"]);
    await wrapper.findAll(".ftf-chip-x")[1].trigger("click");
    expect(store.tagConfidenceAboveFilter).toEqual(["hat:0.90"]);
  });

  it("moves the highlight with the arrows, and Enter adds the highlighted tag", async () => {
    const store = useFilterStore();
    const wrapper = await mountMenu();
    await openKind(wrapper, "Tags");
    const field = wrapper.find(".fm-sub input");

    // "t" is in both; hat leads as the more used.
    await field.setValue("t");
    const tabRow = () =>
      wrapper.find(".ftf-row-kbd").element.closest('[role="option"]');
    expect(tabRow().textContent).toContain("hat");
    await field.trigger("keydown", { key: "ArrowDown" });
    // The Tab keycap follows the highlight to the row it will take.
    expect(wrapper.findAll(".ftf-row-kbd")).toHaveLength(1);
    expect(tabRow().textContent).toContain("outdoors");
    await field.trigger("keydown", { key: "Enter" });
    expect(store.tagFilter).toEqual(["outdoors"]);
  });

  it("keeps Enter, and a Tab that takes a tag, from the menu around the field", async () => {
    const wrapper = await mountMenu();
    await openKind(wrapper, "Tags");
    const field = wrapper.find(".fm-sub input");
    // The VMenu's own listener sits outside: Enter or Tab reaching it moves
    // focus on, or closes the whole menu when nothing follows.
    const reached = [];
    wrapper.element.addEventListener("keydown", (e) => reached.push(e.key));

    // No match (or a vocabulary not loaded yet): Enter does nothing at all.
    await field.setValue("no such tag");
    await field.trigger("keydown", { key: "Enter" });
    await field.setValue("hat");
    await field.trigger("keydown", { key: "Enter" });
    await field.setValue("outdoors");
    await field.trigger("keydown", { key: "Tab" });
    expect(reached).toEqual([]);

    // With nothing to take, Tab moves focus on as usual.
    await field.trigger("keydown", { key: "Tab" });
    expect(reached).toEqual(["Tab"]);
  });

  it("keeps Enter in a checklist's field from the menu around it", async () => {
    const store = useFilterStore();
    const wrapper = await mountMenu();
    await openKind(wrapper, "Workflow");
    const field = wrapper.find(".fm-sub input");
    const reached = [];
    wrapper.element.addEventListener("keydown", (e) => reached.push(e.key));

    await field.trigger("keydown", { key: "Enter" });
    expect(store.workflowFilter.map((w) => w.id)).toEqual(["auto:many"]);
    // No row matches: Enter does nothing, and still stays in the field.
    await field.setValue("no such workflow");
    await field.trigger("keydown", { key: "Enter" });
    expect(reached).toEqual([]);
  });

  it("leaves a composition's arrows and Enter in a checklist's field to the input method", async () => {
    const store = useFilterStore();
    const wrapper = await mountMenu();
    await openKind(wrapper, "Workflow");
    const field = wrapper.find(".fm-sub input");
    const highlighted = () => wrapper.find(".fm-check--kbd .fm-check-label").text();
    const composing = [{ isComposing: true }, { keyCode: 229 }];
    expect(highlighted()).toBe("Many");

    for (const init of composing) {
      await field.trigger("keydown", { key: "ArrowDown", ...init });
    }
    expect(highlighted()).toBe("Many");
    await field.trigger("keydown", { key: "ArrowDown" });
    expect(highlighted()).toBe("Few");

    for (const init of composing) {
      await field.trigger("keydown", { key: "ArrowUp", ...init });
    }
    expect(highlighted()).toBe("Few");
    await field.trigger("keydown", { key: "ArrowUp" });
    expect(highlighted()).toBe("Many");

    // Checked after each: a second toggle would undo the first.
    for (const init of composing) {
      await field.trigger("keydown", { key: "Enter", ...init });
      expect(store.workflowFilter).toEqual([]);
    }
    await field.trigger("keydown", { key: "Enter" });
    expect(store.workflowFilter.map((w) => w.id)).toEqual(["auto:many"]);
  });

  it("leads with Favourites only, counted as the view plus favourite=1", async () => {
    const store = useFilterStore();
    const wrapper = await mountMenu();
    const row = wrapper.findAll("label.fm-check")[0];
    expect(row.find(".fm-check-label").text()).toBe("Favourites only");
    expect(getPictureCount.mock.calls.map(([q]) => q)).toContain(
      "set_id=4&favourite=1",
    );
    expect(row.find(".fm-n").text()).toBe("3");
    await row.find("input").setValue(true);
    expect(store.favouriteOnlyFilter).toBe(true);
    wrapper.unmount();
  });

  it("counts each choice as the view plus that one filter", async () => {
    const store = useFilterStore();
    store.tagFilter = ["outdoors"];
    const wrapper = await mountMenu();
    await openKind(wrapper, "Faces");

    const queries = getPictureCount.mock.calls.map(([q]) => q);
    expect(queries).toContain("set_id=4");
    expect(queries).toContain("set_id=4&face_filter=with_face");
    // The other active filters stay out of a row's count.
    expect(queries.some((q) => q.includes("tag="))).toBe(false);
    expect(wrapper.find(".fm-sub .fm-n").text()).toBe("3");
  });

  // One case per "off" sentinel: "all", null and false. A coerced sentinel is
  // how a pick-one filter ends up stuck on or silently off.
  it.each([
    ["Media", "mediaTypeFilter", "Images", "images", "all"],
    ["Faces", "faceBboxFilter", "Has face", "with_face", null],
    ["Stacks", "stackStateFilter", "Stacked", "stacked", "all"],
    ["Sharing", "sharedOnlyFilter", "Shared", true, false],
  ])(
    "%s: arrow selects, Enter keeps it, the off row restores the off value",
    async (kind, field, label, on, off) => {
      const store = useFilterStore();
      const wrapper = await mountMenu();
      await openKind(wrapper, kind);
      const group = wrapper.find('.fm-sub [role="radiogroup"]');
      const row = () =>
        wrapper
          .findAll('[role="radio"]')
          .find((b) => b.text().startsWith(label));

      await group.trigger("keydown", { key: "ArrowDown" });
      expect(store[field]).toBe(on);
      // An arrow browses; only a deliberate pick closes the submenu.
      expect(wrapper.find(".fm-sub").exists()).toBe(true);
      // Enter on the chosen row is a click on it: it confirms, never undoes.
      await row().trigger("click");
      expect(store[field]).toBe(on);
      expect(wrapper.find(".fm-sub").exists()).toBe(false);

      await openKind(wrapper, kind);
      const radios = wrapper.findAll('.fm-sub [role="radio"]');
      expect(radios[0].attributes("aria-checked")).toBe("false");
      await radios[0].trigger("click");
      expect(store[field]).toBe(off);
      expect(wrapper.find(".fm-sub").exists()).toBe(false);
    },
  );

  it("leads each pick-one list with its off row, All or Any", async () => {
    const wrapper = await mountMenu();
    for (const [kind, any] of [
      ["Media", "All"],
      ["Faces", "Any"],
      ["Stacks", "All"],
      ["Sharing", "All"],
    ]) {
      await openKind(wrapper, kind);
      const first = wrapper.find('.fm-sub [role="radio"]');
      expect(first.find(".optrow__label").text()).toBe(any);
      expect(first.attributes("aria-checked")).toBe("true");
      expect(wrapper.find(".fm-sub .tbm-footer").exists()).toBe(false);
    }
  });

  it("marks each Score row's radio from its own group's value", async () => {
    const store = useFilterStore();
    store.minScoreFilter = 3;
    store.maxScoreFilter = 4;
    const wrapper = mount(FilterMenu, {
      props: { countBaseQuery: "set_id=4", open: true },
      // Renders the icon name, which the `true` stub drops.
      global: { stubs: { "v-icon": { template: "<i><slot /></i>" } } },
    });
    await flushPromises();
    await openKind(wrapper, "Score");
    const marked = (group) =>
      group
        .findAll('[role="radio"]')
        .filter((b) => b.text().includes("mdi-radiobox-marked"))
        .map((b) => b.attributes("aria-label"));

    const [atLeast, atMost] = wrapper.findAll('.fm-sub [role="radiogroup"]');
    expect(marked(atLeast)).toEqual(["At least 3 stars"]);
    expect(marked(atMost)).toEqual(["At most 4 stars"]);
  });

  // 0 stars is unrated: a range from 0 takes the unrated with it, At most 0 is
  // them alone, and 0 to 5 is no filter at all.
  it("reads 0 stars as unrated, with no separate unscored switch", async () => {
    const store = useFilterStore();
    const wrapper = await mountMenu();
    await openKind(wrapper, "Score");
    const checked = () =>
      wrapper
        .findAll('.fm-sub [role="radio"][aria-checked="true"]')
        .map((b) => b.attributes("aria-label"));
    const click = (label) =>
      wrapper.find(`[aria-label="${label}"]`).trigger("click");
    const state = () => [
      store.minScoreFilter,
      store.maxScoreFilter,
      store.unscoredOnlyFilter,
    ];

    expect(checked()).toEqual(["At least 0 stars", "At most 5 stars"]);
    expect(wrapper.text()).not.toContain("Include unscored");

    await click("At most 0 stars");
    expect(state()).toEqual([null, null, true]);
    expect(checked()).toEqual(["At least 0 stars", "At most 0 stars"]);
    await click("At most 3 stars");
    expect(state()).toEqual([null, 3, true]);
    await click("At least 2 stars");
    expect(state()).toEqual([2, 3, false]);
    await click("At least 0 stars");
    await click("At most 5 stars");
    expect(state()).toEqual([null, null, false]);
    expect(checked()).toEqual(["At least 0 stars", "At most 5 stars"]);
  });

  it("shows the stats sidebar's unrated-only filter as At most 0", async () => {
    const store = useFilterStore();
    store.unscoredOnlyFilter = true;
    const wrapper = await mountMenu();
    await openKind(wrapper, "Score");
    expect(
      wrapper.find('[aria-label="At most 0 stars"]').attributes("aria-checked"),
    ).toBe("true");

    // Clicking the marked At least 0 confirms it, never drops the filter.
    await wrapper.find('[aria-label="At least 0 stars"]').trigger("click");
    expect(store.unscoredOnlyFilter).toBe(true);
    expect(store.minScoreFilter).toBeNull();
    expect(
      wrapper.find('[aria-label="At most 0 stars"]').attributes("aria-checked"),
    ).toBe("true");

    // A minimum above the shown At most 0 drags it up, as it would anywhere.
    await wrapper.find('[aria-label="At least 2 stars"]').trigger("click");
    expect([
      store.minScoreFilter,
      store.maxScoreFilter,
      store.unscoredOnlyFilter,
    ]).toEqual([2, 2, false]);
  });

  it("gives each Score radiogroup one tab stop, moved and selected by arrows", async () => {
    const store = useFilterStore();
    const wrapper = await mountMenu();
    await openKind(wrapper, "Score");
    const [atLeast] = wrapper.findAll('.fm-sub [role="radiogroup"]');
    const stops = () =>
      atLeast
        .findAll('[role="radio"]')
        .filter((b) => b.attributes("tabindex") === "0");

    expect(stops()).toHaveLength(1);
    await atLeast.trigger("keydown", { key: "ArrowDown" });
    expect(store.minScoreFilter).toBe(1);
    await atLeast.trigger("keydown", { key: "ArrowDown" });
    expect(store.minScoreFilter).toBe(2);
    expect(stops()).toHaveLength(1);
    expect(stops()[0].attributes("aria-label")).toBe("At least 2 stars");
  });

  it("opens a submenu with focus in its body, not on Clear", async () => {
    const store = useFilterStore();
    store.stackStateFilter = "stacked";
    const wrapper = mount(FilterMenu, {
      props: { countBaseQuery: "set_id=4", open: true },
      global: { stubs: { "v-icon": true, Tooltip: true } },
      attachTo: document.body,
    });
    await flushPromises();
    await openKind(wrapper, "Stacks");
    expect(document.activeElement?.getAttribute("role")).toBe("radio");
    wrapper.unmount();
  });

  it("returns ← from a pick-one submenu to its row without changing the pick", async () => {
    const store = useFilterStore();
    store.stackStateFilter = "stacked";
    const wrapper = mount(FilterMenu, {
      props: { countBaseQuery: "set_id=4", open: true },
      global: { stubs: { "v-icon": true, Tooltip: true } },
      attachTo: document.body,
    });
    await flushPromises();
    await openKind(wrapper, "Stacks");
    const radio = document.activeElement;
    expect(radio?.getAttribute("role")).toBe("radio");

    radio.dispatchEvent(
      new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true }),
    );
    await flushPromises();
    expect(store.stackStateFilter).toBe("stacked");
    expect(wrapper.find(".fm-sub").exists()).toBe(false);
    expect(document.activeElement?.textContent).toContain("Stacks");
    wrapper.unmount();
  });

  // The menu sits in a v-menu that cancels Enter inside its content, so a
  // focused row gets no click from Enter: the row must open on Enter itself.
  it("opens a row's submenu on Enter, as on →", async () => {
    const wrapper = mount(FilterMenu, {
      props: { countBaseQuery: "set_id=4", open: true },
      global: { stubs: { "v-icon": true, Tooltip: true } },
      attachTo: document.body,
    });
    await flushPromises();
    for (const label of ["Sharing", "Colour", "Problems"]) {
      const row = wrapper
        .findAll("button.fm-row")
        .find((b) => b.find(".fm-row-label").text() === label);
      await row.trigger("keydown", { key: "Enter" });
      await flushPromises();
      expect(row.attributes("aria-expanded"), label).toBe("true");
      expect(wrapper.find(".fm-sub").exists(), label).toBe(true);
    }
    wrapper.unmount();
  });

  it("lets ← move the caret in a search field, and leaves once it is at the start", async () => {
    const wrapper = mount(FilterMenu, {
      props: { countBaseQuery: "set_id=4", open: true },
      global: { stubs: { "v-icon": true, Tooltip: true } },
      attachTo: document.body,
    });
    await flushPromises();
    await openKind(wrapper, "Checkpoint");
    const field = wrapper.find(".fm-sub input");
    await field.setValue("flux");
    field.element.setSelectionRange(4, 4);
    await field.trigger("keydown", { key: "ArrowLeft" });
    expect(wrapper.find(".fm-sub").exists()).toBe(true);
    // A selection from the start still collapses first.
    field.element.setSelectionRange(0, 2);
    await field.trigger("keydown", { key: "ArrowLeft" });
    expect(wrapper.find(".fm-sub").exists()).toBe(true);

    field.element.setSelectionRange(0, 0);
    await field.trigger("keydown", { key: "ArrowLeft" });
    expect(wrapper.find(".fm-sub").exists()).toBe(false);
    expect(document.activeElement?.textContent).toContain("Checkpoint");
    wrapper.unmount();
  });

  it("leaves a composition's ← to the input method, though the caret reads at the start", async () => {
    const wrapper = mount(FilterMenu, {
      props: { countBaseQuery: "set_id=4", open: true },
      global: { stubs: { "v-icon": true, Tooltip: true } },
      attachTo: document.body,
    });
    await flushPromises();
    await openKind(wrapper, "Checkpoint");
    // The first composition in an empty field: the value is still "".
    const field = wrapper.find(".fm-sub input");
    field.element.setSelectionRange(0, 0);
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      await field.trigger("keydown", { key: "ArrowLeft", ...init });
      expect(wrapper.find(".fm-sub").exists()).toBe(true);
    }

    await field.trigger("keydown", { key: "ArrowLeft" });
    expect(wrapper.find(".fm-sub").exists()).toBe(false);
    wrapper.unmount();
  });

  it("leaves ← to a chip's threshold select", async () => {
    const store = useFilterStore();
    store.tagConfidenceAboveFilter = ["hat:0.20"];
    const wrapper = await mountMenu();
    await openKind(wrapper, "Tag confidence");
    await wrapper
      .find(".ftf-thr-select")
      .trigger("keydown", { key: "ArrowLeft" });
    expect(wrapper.find(".fm-sub").exists()).toBe(true);
  });

  it("keeps an input method's Esc in an empty-looking tag field from the menu", async () => {
    const wrapper = await mountMenu();
    await openKind(wrapper, "Tags");
    const field = wrapper.find(".fm-sub input");
    const reached = [];
    wrapper.element.addEventListener("keydown", (e) => reached.push(e.key));

    // v-model holds the composed text back until the composition ends, so
    // the field still reads empty while an Esc cancels the composition.
    await field.trigger("keydown", { key: "Escape", isComposing: true });
    await field.trigger("keydown", { key: "Escape", keyCode: 229 });
    expect(reached).toEqual([]);

    // A plain Esc in the empty field still closes the menu.
    await field.trigger("keydown", { key: "Escape" });
    expect(reached).toEqual(["Escape"]);
  });

  it("sets Date's From and To, each capping the other, and keeps ← in the field", async () => {
    const store = useFilterStore();
    const wrapper = await mountMenu();
    await openKind(wrapper, "Date");
    const [from, to] = wrapper.findAll(".fm-sub input[type='date']");
    await from.setValue("2026-01-15");
    expect(store.dateFromFilter).toBe("2026-01-15");
    expect(to.attributes("min")).toBe("2026-01-15");
    await to.setValue("2026-03-31");
    expect(store.dateToFilter).toBe("2026-03-31");
    expect(from.attributes("max")).toBe("2026-03-31");
    // ← moves between the day, month and year, so it must not leave.
    await from.trigger("keydown", { key: "ArrowLeft" });
    expect(wrapper.find(".fm-sub").exists()).toBe(true);
    await wrapper.find(".fm-sub .tbm-ghost").trigger("click");
    expect([store.dateFromFilter, store.dateToFilter]).toEqual(["", ""]);
  });

  it("keeps Problems in reach on a short window: the rows scroll under the header", async () => {
    // jsdom lays nothing out, so the cap is read from the style block and the
    // sizes and the scroll are set by hand.
    const source = readFileSync(
      `${process.cwd()}/src/components/panels/FilterMenu.vue`,
      "utf8",
    ).replace(/\/\*[\s\S]*?\*\//g, "");
    const blockOf = (selector) => {
      const start = source.indexOf(`\n${selector} {`);
      expect(start, selector).toBeGreaterThan(-1);
      return source.slice(start, source.indexOf("}", start));
    };
    expect(blockOf(".fm-root")).toContain("max-height: min(80vh, 760px);");
    expect(blockOf(".fm-root")).toContain("flex-direction: column;");
    expect(blockOf(".fm-root-body")).toContain("overflow-y: auto;");

    const proto = HTMLElement.prototype;
    const saved = Object.getOwnPropertyDescriptor(proto, "offsetHeight");
    Object.defineProperty(proto, "offsetHeight", {
      configurable: true,
      get() {
        if (this.classList.contains("fm-root")) return 480;
        if (this.classList.contains("fm-sub-slot")) return 100;
        return 0;
      },
    });
    try {
      const wrapper = await mountMenu();
      const body = wrapper.find(".fm-root > .fm-root-body");
      expect(body.exists()).toBe(true);
      const problems = wrapper
        .findAll(".fm-root-body button.fm-row")
        .find((b) => b.find(".fm-row-label").text() === "Problems");
      expect(problems, "Problems is not in the scrolling body").toBeTruthy();
      // Scrolled 200px down to reach Problems, 450px down the rows.
      Object.defineProperty(problems.element, "offsetTop", { value: 450 });
      Object.defineProperty(body.element, "scrollTop", { value: 200 });
      await openKind(wrapper, "Problems");
      expect(wrapper.find(".fm-sub-slot").attributes("style")).toContain(
        "margin-top: 242px",
      );
      wrapper.unmount();
    } finally {
      if (saved) Object.defineProperty(proto, "offsetHeight", saved);
    }
  });
});

describe("FilterMenu: tag groups in the Tags menu (#2469)", () => {
  const GROUPS = {
    groups: [
      { id: 1, name: "Character", position: 0 },
      { id: 2, name: "Copyright", position: 1 },
    ],
    tags: { hat: 1, wolf: 1, sun: 1, moss: 1, outdoors: 2 },
  };

  beforeEach(() => {
    getTagGroups.mockReset();
    getTagGroups.mockResolvedValue({ groups: [], tags: {} });
  });

  it("files the groups under the empty Tags field, and a group term reads its words", async () => {
    getTagGroups.mockResolvedValue(GROUPS);
    const store = useFilterStore();
    const wrapper = await mountMenu();
    await openKind(wrapper, "Tags");
    // Opening the Tags menu reads the map.
    expect(getTagGroups).toHaveBeenCalled();
    // The Tags menu explains nothing in a footer.
    expect(wrapper.find(".tbm-footer").exists()).toBe(false);

    const row = (name) =>
      wrapper
        .findAll('[role="option"]')
        .find((o) => o.find(".fm-check-label").text() === name);
    // Click requires the group; Shift-click excludes Ungrouped.
    await row("Character").trigger("click");
    expect(store.tagFilter).toEqual(["__group:1"]);
    const chipNames = () => wrapper.findAll(".ftf-chip-name").map((n) => n.text());
    expect(chipNames()).toEqual(["any Character tag"]);

    await row("Ungrouped").trigger("click", { shiftKey: true });
    expect(store.tagRejectedFilter).toEqual(["__group:none"]);
    expect(chipNames()).toEqual(["any Character tag", "any Ungrouped tag"]);

    // A chip flips like a tag's; a group term leaves the other list.
    await wrapper.find(".ftf-chip-body").trigger("click");
    expect(store.tagFilter).toEqual([]);
    expect(store.tagRejectedFilter).toEqual(["__group:none", "__group:1"]);
    expect(wrapper.findAll(".ftf-chip--lacks .ftf-chip-name")[1].text()).toBe(
      "any Character tag",
    );

    // Backspace in the empty field takes the lacks row's last chip, the group.
    await wrapper.find(".fm-sub input").trigger("keydown", { key: "Backspace" });
    expect(store.tagRejectedFilter).toEqual(["__group:none"]);
  });

  it("reads a group term that is not in the map as a tag in a group, and nothing crashes", async () => {
    const store = useFilterStore();
    store.tagFilter = ["__group:9", "__group:none"];
    const wrapper = await mountMenu();
    await openKind(wrapper, "Tags");
    expect(wrapper.findAll(".ftf-chip-name").map((n) => n.text())).toEqual([
      "any tag in a group",
      "any Ungrouped tag",
    ]);
  });

  it("gives the Tags menu no footer and no group list when no groups are filed", async () => {
    const wrapper = await mountMenu();
    await openKind(wrapper, "Tags");
    expect(wrapper.find(".tbm-footer").exists()).toBe(false);
    expect(wrapper.text()).not.toContain("By group");
  });
});

describe("FilterMenu: Likeness, a person's face clusters", () => {
  const rowLabels = (wrapper) =>
    wrapper.findAll("button.fm-row .fm-row-label").map((l) => l.text());

  beforeEach(() => {
    getFaceClusters.mockReset();
    getFaceClusters.mockImplementation(async (_id, threshold) => ({
      clusters:
        threshold === 0.45
          ? [
              { size: 5, is_reference: true, members: [{ picture_id: 11 }] },
              { size: 2, is_reference: false, members: [{ picture_id: 22 }] },
            ]
          : [{ size: 7, is_reference: false, members: [{ picture_id: 33 }] }],
    }));
  });

  it("is offered in one person's view only", async () => {
    expect(rowLabels(await mountMenu())).not.toContain("Likeness");
    useSelectionStore().selectedCharacter = "7";
    expect(rowLabels(await mountMenu())).toContain("Likeness");
  });

  it("lists the cluster view's clusters and picks one at its strictness", async () => {
    const selection = useSelectionStore();
    selection.selectedCharacter = "7";
    const store = useFilterStore();
    const wrapper = await mountMenu();
    await openKind(wrapper, "Likeness");

    expect(getFaceClusters).toHaveBeenLastCalledWith(7, 0.45);
    const rows = wrapper.findAll(".fm-sub .optrow");
    expect(rows.map((r) => r.find(".optrow__label").text())).toEqual([
      "Any",
      "Cluster 1 · reference",
      "Cluster 2",
    ]);
    expect(rows[2].find("img").attributes("src")).toBe("http://api/thumb/22");

    await rows[2].trigger("click");
    expect(store.faceClusterFilter).toMatchObject({
      cluster: 2,
      strictness: "normal",
      threshold: 0.45,
    });
    const chip = filterChips(store).find((c) => c.kind === "Likeness");
    expect(chip.value).toBe("cluster 2 · normal");

    // Another strictness numbers other groups: the pick does not carry over.
    await openKind(wrapper, "Likeness");
    const loose = wrapper
      .findAll(".fm-sub .seg__opt")
      .find((b) => b.text() === "Loose");
    await loose.trigger("click");
    await flushPromises();
    expect(getFaceClusters).toHaveBeenLastCalledWith(7, 0.35);
    // No row is marked, not even Any: the grid is still on the pick.
    expect(wrapper.findAll('.fm-sub .optrow[aria-checked="true"]')).toHaveLength(0);
    expect(wrapper.text()).toContain("Showing cluster 2 · normal");
    expect(store.faceClusterFilter.cluster).toBe(2);

    // The same person by another spelling keeps it; another person, or
    // several, drops it.
    selection.selectedCharacter = 7;
    expect(store.faceClusterFilter).not.toBeNull();
    selection.selectedCharacterIds = ["7", "8"];
    expect(store.faceClusterFilter).toBeNull();
    selection.selectedCharacterIds = [];
    store.faceClusterFilter = { cluster: 1, strictness: "normal" };
    selection.selectedCharacter = "8";
    expect(store.faceClusterFilter).toBeNull();
  });
});
