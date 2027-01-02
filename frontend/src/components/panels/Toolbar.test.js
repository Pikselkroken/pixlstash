// The grid toolbar: browse only (#2160), its app-wide tail, and no ⋯ overflow.
//
// jsdom does not evaluate container queries, so the width steps themselves are
// not simulated here. What these tests pin is the part jsdom can see: the
// canonical tail order, and View being a plain bar button that no width folds
// away.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { h } from "vue";
import { setActivePinia, createPinia } from "pinia";
import { flushPromises, mount } from "@vue/test-utils";

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    onSessionReset: () => () => {},
    sessionContext: { value: null },
    apiClient: {
      get: vi.fn().mockResolvedValue({ data: {} }),
      post: vi.fn().mockResolvedValue({ data: {} }),
    },
    isReadOnly: ref(false),
    setRequestClientId: vi.fn(),
    API_BASE_URL: "http://backend.test/api/v1",
    newOperationBatchId: () => "cli-test",
  };
});

import Toolbar from "./Toolbar.vue";
import { isReadOnly as readOnlyRef } from "../../utils/apiClient";
import { useFilterStore } from "../../stores/useFilterStore";
import { useSortStore } from "../../stores/useSortStore";
import { useSidebarStore } from "../../stores/useSidebarStore";

// Vuetify is not installed in the test app; v-menu is stubbed with the
// behaviours the toolbar relies on (activator slot props carry the toggle and,
// as Vuetify 3's VMenu does, the popup ARIA merged with `activatorProps`;
// default slot renders inline while open).
const VMenuStub = {
  name: "VMenu",
  props: {
    modelValue: { type: Boolean, default: false },
    location: { type: String, default: "" },
    origin: { type: String, default: "" },
    activatorProps: { type: Object, default: () => ({}) },
  },
  emits: ["update:modelValue"],
  setup(props, { slots, emit }) {
    return () =>
      h(
        "div",
        {
          class: "v-menu-stub",
          "data-location": props.location,
          "data-origin": props.origin,
        },
        [
          slots.activator?.({
            props: {
              "aria-haspopup": "menu",
              "aria-expanded": String(props.modelValue),
              ...props.activatorProps,
              onClick: () => emit("update:modelValue", !props.modelValue),
            },
          }),
          props.modelValue ? slots.default?.() : null,
        ],
      );
  },
};

const globalOpts = {
  global: {
    stubs: {
      "v-icon": true,
      "v-menu": VMenuStub,
      "v-slider": true,
      "v-switch": true,
      VTooltip: true,
      FilterMenu: true,
      UndoControl: true,
      TbGlobalActions: true,
      // AppDialog's VDialog needs an installed Vuetify; these tests are about
      // the toolbar's menus.
      AppDialog: true,
    },
  },
};

function mountToolbar(props = {}, stubs = {}) {
  return mount(Toolbar, {
    global: {
      ...globalOpts.global,
      stubs: { ...globalOpts.global.stubs, ...stubs },
    },
    props: {
      allPicturesId: "ALL",
      unassignedPicturesId: "UNASSIGNED",
      ...props,
    },
  });
}

describe("Toolbar - the search field", () => {
  // The field itself, not a trigger for a popover: at rest the 260 px field
  // with F on it; focused it widens in place and Sort's label and View step
  // aside.
  it("rests as a field named Search, with F on it", () => {
    const wrapper = mountToolbar();
    const field = wrapper.find('.stf button.stf-rest[aria-label="Search"]');
    expect(field.exists()).toBe(true);
    expect(field.attributes("aria-keyshortcuts")).toBe("F");
    expect(field.text()).toContain("Search");
    expect(field.find("kbd").text()).toBe("F");
    expect(wrapper.find(".gb-search-panel").exists()).toBe(false);
  });

  it("opens in place on F, and the bar steps aside while it is open", async () => {
    const { useSearchStore } = await import("../../stores/useSearchStore");
    const wrapper = mountToolbar();
    const bar = wrapper.find(".selection-bar-overlay");
    expect(bar.classes()).not.toContain("selection-bar-overlay--searching");

    useSearchStore().requestSearchFocus();
    await flushPromises();
    expect(wrapper.find(".stf").classes()).toContain("stf--open");
    expect(wrapper.find("input.stf-input").exists()).toBe(true);
    expect(bar.classes()).toContain("selection-bar-overlay--searching");
  });

  // At rest the field grows into the bar's spare room, up to its open width:
  // the right group takes that room and the field takes it from the group.
  // jsdom computes no layout, so the rules are what is pinned.
  it("grows the resting field into spare room, up to 560px", async () => {
    const { readFileSync } = await import("node:fs");
    const blockOf = (path, selector) => {
      const source = readFileSync(`${process.cwd()}/${path}`, "utf8");
      const start = source.indexOf(`\n${selector} {`);
      expect(start).toBeGreaterThan(-1);
      return source.slice(start, source.indexOf("}", start));
    };
    const field = blockOf("src/components/panels/SearchTokenField.vue", ".stf");
    expect(field).toMatch(/flex: [1-9] 1 260px;/);
    expect(field).toContain("max-width: 560px;");
    const right = blockOf(
      "src/components/panels/Toolbar.vue",
      ".selection-bar-right",
    );
    expect(right).toMatch(/flex: [1-9] [01] auto;/);
    expect(right).toContain("justify-content: flex-end;");
    // The fixed margin is what keeps a gap once the field takes the room.
    expect(right).toContain("margin-left: var(--space-5);");
  });

  // jsdom applies no scoped CSS, so the rules themselves are what can be
  // pinned: the open field hides View, and hides Sort's menu only inside the
  // 700px container step, where the field would otherwise be squeezed. The
  // left group does not shrink while the field is open, so outside that step
  // Sort's value keeps its full width; the one other open-field rule for Sort
  // only drops the split button's floor, which a group that does not shrink
  // does not need.
  it("keeps Sort's value visible while the search is open, wide bars only", async () => {
    const { readFileSync } = await import("node:fs");
    const source = readFileSync(
      `${process.cwd()}/src/components/panels/Toolbar.vue`,
      "utf8",
    ).replace(/\/\*[\s\S]*?\*\//g, "");
    // The open-field rules: selector, declarations, and the at-rule each sits
    // in. A `:not(...--searching)` rule is a closed-field rule.
    const searching = (selector) =>
      selector.replace(/:not\([^)]*\)/g, "").includes("--searching");
    const rules = [];
    const stack = [];
    let text = "";
    for (const ch of source) {
      if (ch === "{") {
        stack.push(text.trim());
        text = "";
      } else if (ch === "}") {
        const selector = stack.pop();
        if (!selector.startsWith("@") && searching(selector)) {
          rules.push({ selector, body: text.trim(), parent: stack.at(-1) });
        }
        text = "";
      } else {
        text += ch;
      }
    }
    const sortRule = /bar-split|bar-btn-sort/;
    const hides = (rule) => /display:\s*none/.test(rule.body);
    const unconditional = rules.filter(
      (rule) => !rule.parent?.startsWith("@"),
    );
    expect(
      unconditional
        .filter(hides)
        .map((rule) => rule.selector)
        .join(),
    ).toContain(".tb-view");
    for (const rule of unconditional.filter((r) => sortRule.test(r.selector))) {
      expect(rule.body).toMatch(/^min-width: 0;?$/);
    }
    const left = unconditional.find((rule) =>
      rule.selector.endsWith(".selection-bar-left"),
    );
    expect(left, "an open-field rule for .selection-bar-left").toBeDefined();
    expect(left.body).toMatch(/flex-shrink: 0/);
    const sortHides = rules.filter(
      (rule) => sortRule.test(rule.selector) && hides(rule),
    );
    expect(sortHides.map((rule) => rule.parent)).toEqual([
      "@container selbar (max-width: 700px)",
    ]);
  });

  it("shows a committed query and the filters as its summary", async () => {
    const { useSearchStore } = await import("../../stores/useSearchStore");
    useSearchStore().searchQuery = "red hair";
    useFilterStore().tagFilter = ["rain"];
    const wrapper = mountToolbar();
    const field = wrapper.find("button.stf-rest");
    expect(field.text()).toContain("red hair · rain");
    expect(field.classes()).toContain("stf-rest--active");
  });

  // One state, several views: the funnel counts what the strip shows.
  it("counts the active filters on the Filter button", () => {
    useFilterStore().tagFilter = ["rain", "umbrella"];
    const wrapper = mountToolbar();
    expect(
      wrapper.find('[aria-label="Filters"] .bar-filter-badge').text(),
    ).toBe("2");
  });
});

/** Whether `a` precedes `b` in document order. */
function precedes(a, b) {
  return Boolean(
    a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING,
  );
}

beforeEach(() => {
  window.localStorage.clear();
  setActivePinia(createPinia());
  readOnlyRef.value = false;
  vi.spyOn(console, "warn").mockImplementation(() => {});
});

describe("Toolbar - narrow-screen composition", () => {
  it("offers a real navigation control when the sidebar is forced into a drawer", async () => {
    const sidebar = useSidebarStore();
    sidebar.sidebarForcedHidden = true;
    const wrapper = mountToolbar();

    const trigger = wrapper.get('[aria-label="Open library navigation"]');
    expect(trigger.attributes("aria-expanded")).toBe("false");

    await trigger.trigger("click");
    expect(sidebar.sidebarVisible).toBe(true);
    expect(trigger.attributes("aria-expanded")).toBe("true");
  });

  it("keeps toolbar height and grid offset on the same narrow-width ladder", async () => {
    const { readFileSync } = await import("node:fs");
    const toolbar = readFileSync(
      `${process.cwd()}/src/components/panels/Toolbar.vue`,
      "utf8",
    );
    const grid = readFileSync(
      `${process.cwd()}/src/components/views/ImageGrid.css`,
      "utf8",
    );

    for (const height of [96, 112]) {
      expect(toolbar).toContain(`height: ${height}px`);
      expect(grid).toContain(`--selbar-height: ${height}px`);
    }
  });
});

describe("Toolbar - the shell band's one box recipe", () => {
  // jsdom computes no layout, so rendered heights cannot be asserted; what
  // CAN be pinned is the coupling itself. `.selection-bar-overlay` is the
  // point of truth for the 36px band recipe and `.dq-toolbar` and
  // `.shelf-toolbar` copy it - the drift this guards against: the dq bar
  // shipped with `min-height` + vertical padding on a content-box, which
  // rendered 41px next to the grid's exact 36px once the 32px app-wide tail
  // buttons landed, and the shelf bar shipped at `--bar-height` (48px), which
  // stepped the whole content area 12px on every switch to /models.
  // The band is `--toolbar-height` (36px at Medium), a rem token so it
  // follows the Font size setting with the bar buttons inside it; a bar that
  // spelled 36px would step against the sidebar's slot at Small or Large.
  it("every view bar declares the identical height-determining recipe", async () => {
    const { readFileSync } = await import("node:fs");
    // Vitest serves modules from a virtual scheme, so the SFC sources are
    // read relative to the frontend/ working directory instead.
    const blockOf = (path, selector) => {
      // Comments stripped: the dq bar's comment NAMES the drifted recipe it
      // replaced, and the guard is about declarations, not prose.
      const source = readFileSync(`${process.cwd()}/${path}`, "utf8").replace(
        /\/\*[\s\S]*?\*\//g,
        "",
      );
      const start = source.indexOf(`${selector} {`);
      expect(start).toBeGreaterThan(-1);
      return source.slice(start, source.indexOf("}", start));
    };

    const grid = blockOf(
      "src/components/panels/Toolbar.vue",
      ".selection-bar-overlay",
    );
    const dq = blockOf(
      "src/components/views/DuplicateQueue.vue",
      ".dq-toolbar",
    );
    const shelf = blockOf(
      "src/components/views/ModelShelf.vue",
      ".shelf-toolbar",
    );
    const insights = blockOf(
      "src/components/views/LibraryInsights.vue",
      ".ins-toolbar",
    );
    // The three bars that gained the app-wide tail in #1415. The Workflows
    // one is `WorkflowsView` since F1b; it copied the shelf's box recipe so
    // the screen that replaced it sits at the same height.
    const workflows = blockOf(
      "src/components/views/WorkflowsView.vue",
      ".wfv-toolbar",
    );
    const moves = blockOf(
      "src/components/views/MovesReview.vue",
      ".mv-toolbar",
    );

    for (const block of [grid, dq, shelf, insights, workflows, moves]) {
      expect(block).toContain("height: var(--toolbar-height)");
      expect(block).toContain("box-sizing: border-box");
      // min-height + vertical padding is exactly the recipe that drifted.
      expect(block).not.toContain("min-height");
      expect(block).toMatch(/padding: 0 var\(--space-\d\)/);
      // And every bar paints the chrome surface, not the page. The shelf bar
      // painted nothing, so `.shelf`'s `background` showed through and the
      // strip read as page rather than chrome. (The grid bar's `rgba(…, .95)`
      // is allowed: it is absolutely positioned over the scrolling grid.)
      //
      // EVERY background declaration in the block is checked, not merely that
      // one of them matches: a `toMatch` alone passes on a block that paints
      // the token and then overrides it with `transparent` on the next line,
      // which is the shipped defect itself.
      const paints = block.match(/background:[^;]*/g) ?? [];
      expect(paints).toHaveLength(1);
      expect(paints[0]).toMatch(/rgba?\(var\(--v-theme-toolbar\)/);
    }

    // The RIGHT insets must be the same token: the app-wide tail is a stable
    // anchor only if its icons land at the identical distance from the edge
    // in every view. (The dq and shelf bars' LEFT insets may differ - each
    // aligns with its own view's content gutter.) Shorthand forms accepted:
    // `0 X` (right = X) and `0 R 0 L` (right = first var).
    const rightInset = (block) => {
      const match = block.match(/padding:\s*0\s+var\((--space-\d)\)/);
      expect(match).toBeTruthy();
      return match[1];
    };
    expect(rightInset(dq)).toBe(rightInset(grid));
    expect(rightInset(shelf)).toBe(rightInset(grid));
    expect(rightInset(insights)).toBe(rightInset(grid));
    expect(rightInset(workflows)).toBe(rightInset(grid));
    expect(rightInset(moves)).toBe(rightInset(grid));

    // The queue LEADS with an identity and a quieter count beside it; the
    // shelf dropped its title (the sidebar names the view) but keeps the count.
    // They read as one bar in two contexts only if that count is one size and
    // one ink: the shelf once shipped its count at a third alpha.
    const decl = (block, property) => {
      const match = block.match(new RegExp(`${property}:\\s*([^;]+);`));
      expect(match, `${property} in ${block.slice(0, 24)}`).toBeTruthy();
      return match[1].trim();
    };
    const qtitle = blockOf(
      "src/components/views/DuplicateQueue.vue",
      ".qtitle",
    );
    const qsub = blockOf("src/components/views/DuplicateQueue.vue", ".qsub");
    const shelfSub = blockOf(
      "src/components/views/ModelShelf.vue",
      ".shelf-sub",
    );

    const insTitle = blockOf(
      "src/components/views/LibraryInsights.vue",
      ".ins-title",
    );
    const insSub = blockOf(
      "src/components/views/LibraryInsights.vue",
      ".ins-sub",
    );

    expect(decl(shelfSub, "font-size")).toBe(decl(qsub, "font-size"));
    expect(decl(shelfSub, "color")).toBe(decl(qsub, "color"));
    expect(decl(insTitle, "font-size")).toBe(decl(qtitle, "font-size"));
    expect(decl(insTitle, "font-weight")).toBe(decl(qtitle, "font-weight"));
    expect(decl(insSub, "font-size")).toBe(decl(qsub, "font-size"));
    expect(decl(insSub, "color")).toBe(decl(qsub, "color"));

    // Moves leads with an identity too, and was unguarded: the workflow
    // library shipped its title at --text-lg and its count at a fourth ink,
    // the same drift the shelf's --text-xl was (#1415). The Workflows bar is
    // browse-only since #2165: its view is named by the rail head and the
    // sidebar counts it, so it carries no identity pair to drift.
    expect(readFileSync(
      `${process.cwd()}/src/components/views/WorkflowsView.vue`,
      "utf8",
    )).not.toMatch(/class="wfv-(title|sub)"/);
    const mvTitle = blockOf(
      "src/components/views/MovesReview.vue",
      ".mv-title",
    );
    const mvSub = blockOf("src/components/views/MovesReview.vue", ".mv-sub");

    for (const [title, sub] of [[mvTitle, mvSub]]) {
      expect(decl(title, "font-size")).toBe(decl(qtitle, "font-size"));
      expect(decl(title, "font-weight")).toBe(decl(qtitle, "font-weight"));
      expect(decl(sub, "font-size")).toBe(decl(qsub, "font-size"));
      expect(decl(sub, "color")).toBe(decl(qsub, "color"));
    }

    // And the identity is also where each bar GIVES. Every member of these
    // bars is `nowrap`, so a bar with no shrinking member pushes its surplus
    // through the right edge, where the grid area's `overflow: hidden` clips
    // it - and what sits at that edge is the app-wide tail, including the
    // toggle that had just narrowed the column by opening the rail (#1415).
    // `min-width: 0` is the half that actually lets a nowrap flex item shrink.
    const wfTail = blockOf(
      "src/components/views/WorkflowsView.vue",
      ".wfv-bar-tail",
    );
    expect(mvTitle).toContain("min-width: 0");
    expect(mvTitle).toMatch(/flex-shrink: [1-9]/);
    // The Workflows bar has no identity since #2165; its Search field gives.
    const wfSearch = blockOf(
      "src/components/views/WorkflowsView.vue",
      ".wfv-search",
    );
    expect(wfSearch).toMatch(/flex: 0 [1-9] 260px/);
    expect(wfTail).toContain("flex: 0 0 auto");

    // The Media bar gives in its left group: Sort's value shrinks to an
    // ellipsis, above a floor that keeps the split button's toggle and
    // chevron. The search field shrinks with it. The tail is fixed-width icon
    // buttons, so it keeps its room (#1415 again: the rail toggle was the
    // first thing clipped).
    const gridLeft = blockOf(
      "src/components/panels/Toolbar.vue",
      ".selection-bar-left",
    );
    expect(gridLeft).toContain("min-width: 0");
    expect(gridLeft).toMatch(/flex-shrink: [1-9]/);
    const gridSplit = blockOf(
      "src/components/panels/Toolbar.vue",
      ".selection-bar-left .bar-split-button",
    );
    expect(decl(gridSplit, "min-width")).not.toBe("0");
    const gridSortMenu = blockOf(
      "src/components/panels/Toolbar.vue",
      ".selection-bar-left .bar-split-menu",
    );
    expect(gridSortMenu).toContain("min-width: 0");
    const gridRight = blockOf(
      "src/components/panels/Toolbar.vue",
      ".selection-bar-right",
    );
    expect(gridRight).toContain("min-width: 0");
    expect(gridRight).toMatch(/flex: [1-9] [1-9] auto/);
    const iconButton = blockOf("src/App.css", ".bar-btn.bar-btn--icon");
    expect(decl(iconButton, "flex-shrink")).toBe("0");
    expect(decl(iconButton, "width")).toBe("var(--control-h-bar)");
  });
});

describe("Toolbar - Recently changed stacks", () => {
  const options = [
    { label: "Date Created", value: "DATE" },
    { label: "Recently changed stacks", value: "STACK_UPDATED_AT" },
  ];

  async function openSortMenu(wrapper) {
    await wrapper.find(".bar-split-menu").trigger("click");
  }

  it("offers the decorated stack-time sort only in the stacked view", async () => {
    const sortStore = useSortStore();
    const filterStore = useFilterStore();
    sortStore.setSortOptions(options);

    const ordinary = mountToolbar();
    await openSortMenu(ordinary);
    expect(ordinary.text()).not.toContain("Recently changed stacks");
    ordinary.unmount();

    filterStore.stackStateFilter = "stacked";
    const stacked = mountToolbar();
    await openSortMenu(stacked);
    expect(stacked.text()).toContain("Recently changed stacks");
    const badge = stacked.find(".gb-sort-filter-badge");
    expect(badge.exists()).toBe(true);
    expect(badge.findComponent({ name: "Tooltip" }).props("text")).toBe(
      "Only available when viewing stacks",
    );
    expect(badge.attributes("aria-label")).toBe(
      "Only available when viewing stacks",
    );
  });

  it("falls back to Date when the stacked view is left", async () => {
    const sortStore = useSortStore();
    const filterStore = useFilterStore();
    sortStore.setSortOptions(options);
    filterStore.stackStateFilter = "stacked";
    sortStore.selectedSort = "STACK_UPDATED_AT";
    const wrapper = mountToolbar();

    filterStore.stackStateFilter = "all";
    await wrapper.vm.$nextTick();

    expect(sortStore.selectedSort).toBe("DATE");
  });
});

describe("Toolbar - the Random sort (#3822)", () => {
  const options = [
    { label: "Date Created", value: "DATE" },
    { label: "Random", value: "RANDOM" },
  ];

  it("offers Random, and picking it again draws a new order", async () => {
    const sortStore = useSortStore();
    sortStore.setSortOptions(options);
    const wrapper = mountToolbar();
    await wrapper.find(".bar-split-menu").trigger("click");

    const row = wrapper.find('[data-testid="sort-RANDOM"]');
    expect(row.exists()).toBe(true);
    expect(row.text()).toContain("Random");

    await row.trigger("click");
    expect(sortStore.selectedSort).toBe("RANDOM");
    await flushPromises();
    const firstSeed = sortStore.randomSeed;

    // Paging and reloads reuse the seed: nothing here changes it.
    await flushPromises();
    expect(sortStore.randomSeed).toBe(firstSeed);

    // Off and on again: a new seed, so a new order. Math.random is pinned so
    // the two draws cannot collide by chance.
    const spy = vi.spyOn(Math, "random").mockReturnValue(0.123);
    sortStore.selectedSort = "DATE";
    await flushPromises();
    sortStore.selectedSort = "RANDOM";
    await flushPromises();
    spy.mockRestore();
    expect(sortStore.randomSeed).toBe(Math.floor(0.123 * 2 ** 31));
    expect(sortStore.randomSeed).not.toBe(firstSeed);

    // Picking Random while it is already the sort shuffles too. The menu
    // emits no sort change for the row that is already on.
    const spyAgain = vi.spyOn(Math, "random").mockReturnValue(0.789);
    await wrapper.find(".bar-split-menu").trigger("click");
    await wrapper.find('[data-testid="sort-RANDOM"]').trigger("click");
    await flushPromises();
    spyAgain.mockRestore();
    expect(sortStore.selectedSort).toBe("RANDOM");
    expect(sortStore.randomSeed).toBe(Math.floor(0.789 * 2 ** 31));
  });

  it("turns the direction button into Shuffle, which keeps the direction", async () => {
    const sortStore = useSortStore();
    sortStore.setSortOptions(options);
    sortStore.selectedSort = "RANDOM";
    const wrapper = mountToolbar();
    const button = wrapper.find('[data-testid="sort-direction"]');
    expect(button.attributes("aria-label")).toBe("Shuffle");

    const direction = sortStore.selectedDescending;
    const spy = vi.spyOn(Math, "random").mockReturnValue(0.321);
    await button.trigger("click");
    spy.mockRestore();
    expect(sortStore.randomSeed).toBe(Math.floor(0.321 * 2 ** 31));
    expect(sortStore.selectedDescending).toBe(direction);

    // Every other order still reverses, and keeps the seed.
    sortStore.selectedSort = "DATE";
    await flushPromises();
    const seed = sortStore.randomSeed;
    expect(button.attributes("aria-label")).toBe("Descending");
    await button.trigger("click");
    expect(sortStore.selectedDescending).toBe(!direction);
    expect(sortStore.randomSeed).toBe(seed);
  });
});

describe("Toolbar - browse only (#2160)", () => {
  // With nothing selected, the bar holds no verb that acts on pictures: Export
  // and Train LoRA live on the selection pill, Import and Review tags in the
  // sidebar. Undo is not a picture verb: it rides in the app-wide tail
  // (TbGlobalActions), as it does on every screen.
  it("carries no selection verb, no import and no review", () => {
    const filterStore = useFilterStore();
    filterStore.comfyuiConfigured = true;
    const wrapper = mountToolbar();
    expect(wrapper.find(".tb-export-btn").exists()).toBe(false);
    expect(wrapper.find(".tb-train-btn").exists()).toBe(false);
    expect(wrapper.find('button[aria-label="Import photos"]').exists()).toBe(
      false,
    );
    expect(
      wrapper.find('button[aria-label="Review and fix tags"]').exists(),
    ).toBe(false);
  });

  // The tail (undo/redo and the rail toggle) comes after the search field.
  it("ends with the search field, then the rail toggle", () => {
    const wrapper = mountToolbar();
    const right = wrapper.find(".selection-bar-right").element;
    const globalActions = wrapper.findComponent({
      name: "TbGlobalActions",
    }).element;
    expect(right.lastElementChild).toBe(globalActions);
    expect(
      precedes(wrapper.find(".stf").element, globalActions),
    ).toBe(true);
  });

  // The 420px step hides Redo. App.css's `.bar-btn.bar-btn--icon` sets
  // `display: flex` with two classes and loads after the scoped styles, so a
  // fold selector of equal weight loses and Redo stays (it did, at 272px).
  // Vue adds one attribute to a scoped selector; the rest must outweigh it.
  it("folds Redo at 420px over the icon button's display", async () => {
    const { readFileSync } = await import("node:fs");
    const read = (path) =>
      readFileSync(`${process.cwd()}/${path}`, "utf8").replace(
        /\/\*[\s\S]*?\*\//g,
        "",
      );
    const weight = (selector) =>
      (selector.match(/\.[\w-]+|\[[^\]]+\]|:[\w-]+/g) ?? []).length;
    const appCss = read("src/App.css");
    const iconRule = appCss.match(/\n(\.bar-btn\.bar-btn--icon) \{([^}]*)\}/);
    expect(iconRule[2]).toMatch(/display: flex;/);
    const undo = read("src/components/panels/UndoControl.vue");
    const step = undo.indexOf("@container toolbar (max-width: 420px) {");
    expect(step).toBeGreaterThan(-1);
    const fold = undo.slice(step).match(/\{\s*([^{}]*?) \{\s*display: none;/);
    expect(fold[1]).toContain(".uc-btn--redo");
    expect(weight(fold[1]) + 1).toBeGreaterThan(weight(iconRule[1]));
  });

  // The ⋯ held View alone, so it was View's glyph behind an extra click. The
  // bar has no overflow, and View carries no fold class to hide it.
  it("has no ⋯ overflow, and View never folds", () => {
    const wrapper = mountToolbar();
    expect(wrapper.findComponent({ name: "TbOverflowMenu" }).exists()).toBe(
      false,
    );
    const view = wrapper.find('button[aria-label="View options"]');
    expect(view.exists()).toBe(true);
    expect(view.classes().some((c) => c.startsWith("tb-fold"))).toBe(false);
  });

  // Generate left the bar, and with it the rule that marked the lens run |
  // Generate boundary: nothing follows the lens run for it to separate.
  it("offers no Generate and draws no rule, even with ComfyUI set up", () => {
    const filterStore = useFilterStore();
    filterStore.comfyuiConfigured = true;
    const wrapper = mountToolbar();
    expect(wrapper.findAll(".selection-bar-left .bar-separator")).toHaveLength(
      0,
    );
    expect(
      wrapper.find('button[aria-label^="Generate new pictures"]').exists(),
    ).toBe(false);
  });

  it("keeps the tail and View in a read-only session", () => {
    readOnlyRef.value = true;
    const wrapper = mountToolbar();
    expect(wrapper.findComponent({ name: "TbGlobalActions" }).exists()).toBe(
      true,
    );
    expect(wrapper.find('button[aria-label="View options"]').exists()).toBe(
      true,
    );
  });
});

describe("Toolbar - the funnel is lit by the filter strip's chips", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  function funnel(wrapper) {
    return wrapper
      .findAll(".v-menu-stub")
      .map((menu) => menu.find("button"))
      .find((b) => b.exists() && b.attributes("aria-label") === "Filters");
  }

  it("is lit while a filter is on, and off when none is", async () => {
    const wrapper = mountToolbar({ selectedCharacter: "ALL" });
    expect(funnel(wrapper).classes()).not.toContain("bar-btn--active");
    useFilterStore().tagFilter = ["hat"];
    await wrapper.vm.$nextTick();
    expect(funnel(wrapper).classes()).toContain("bar-btn--active");
  });

  // "No character" only applies in All Pictures, where it has a chip. In a set
  // view it has none, so the funnel must not claim a filter nobody can see.
  it("stays dark for a No character flag left over outside All Pictures", async () => {
    useFilterStore().noCharacterFilter = true;
    const wrapper = mountToolbar({ selectedCharacter: "null" });
    expect(funnel(wrapper).classes()).not.toContain("bar-btn--active");
  });
});

describe("Toolbar - the Inbox's Added menu", () => {
  // What each period holds, keyed by the `inbox=` the count asks for.
  const COUNTS = { "24h": 12, "7d": 36, "14d": 56, "30d": 271, "90d": 403, all: 1903 };

  beforeEach(async () => {
    setActivePinia(createPinia());
    const { apiClient } = await import("../../utils/apiClient");
    apiClient.get.mockImplementation(async (url) => {
      const period = new URLSearchParams(String(url).split("?")[1]).get("inbox");
      return { data: { count: COUNTS[period] ?? 0 } };
    });
    window.localStorage.removeItem("pixlstash:inboxPeriod");
  });

  async function openInbox() {
    const { useSelectionStore } = await import("../../stores/useSelectionStore");
    useSelectionStore().selectedFolderFilter = { inbox: true, label: "Inbox" };
  }

  it("is only there in the Inbox", async () => {
    const wrapper = mountToolbar();
    expect(wrapper.find('[data-testid="inbox-period"]').exists()).toBe(false);
    await openInbox();
    await flushPromises();
    const button = wrapper.find('[data-testid="inbox-period"]');
    expect(button.text()).toContain("Added:");
    expect(button.text()).toContain("Last 2 weeks");
  });

  it("counts every period as it opens, and marks the current one", async () => {
    await openInbox();
    const wrapper = mountToolbar();
    await wrapper.find('[data-testid="inbox-period"]').trigger("click");
    await flushPromises();
    const rows = wrapper.findAll('.ctx-item[role="menuitemradio"]');
    expect(rows.map((r) => r.find(".ctx-label-text").text())).toEqual([
      "Last 24 hours",
      "Last 7 days",
      "Last 2 weeks",
      "Last 30 days",
      "Last 3 months",
      "Any time",
    ]);
    expect(rows.map((r) => r.find(".ctx-meta").text())).toEqual([
      "12",
      "36",
      "56",
      "271",
      "403",
      "1,903",
    ]);
    expect(rows.map((r) => r.attributes("aria-checked"))).toEqual([
      "false",
      "false",
      "true",
      "false",
      "false",
      "false",
    ]);
  });

  it("picks a period, closes, and remembers it", async () => {
    await openInbox();
    const wrapper = mountToolbar();
    await wrapper.find('[data-testid="inbox-period"]').trigger("click");
    await wrapper.find('[data-testid="inbox-period-30d"]').trigger("click");
    await flushPromises();
    expect(wrapper.find('[data-testid="inbox-period-30d"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="inbox-period"]').text()).toContain(
      "Last 30 days",
    );
    expect(window.localStorage.getItem("pixlstash:inboxPeriod")).toBe("30d");
    const { useInboxStore } = await import("../../stores/useInboxStore");
    expect(useInboxStore().count).toBe(271);
  });
});

describe("Toolbar - the Size slider skips steps that change nothing", () => {
  // The square grid caps a level's columns at what fits the width
  // (`maxColumns`, floor((width - 8) / 72) from useViewportLayout). In a
  // narrow window the small levels all draw the same grid, so the slider
  // stops at the largest of them. The stored level is left alone.
  async function openSize({ maxColumns, sizeLevel = 3, mode = "square" }) {
    const { useGridStore } = await import("../../stores/useGridStore");
    const gridStore = useGridStore();
    gridStore.maxColumns = maxColumns;
    gridStore.sizeLevel = sizeLevel;
    gridStore.setThumbnailMode(mode);
    const wrapper = mountToolbar();
    await wrapper.find('button[aria-label="View options"]').trigger("click");
    await flushPromises();
    const slider = wrapper.find(".gb-columns-slider");
    const tip = wrapper
      .findAllComponents({ name: "Tooltip" })
      .find((t) => t.props("text") === "Smallest that fits this window");
    return { gridStore, wrapper, slider, tip };
  }

  it("stops at Large in a 500px grid, where Tiny to Large all draw 6", async () => {
    const { gridStore, wrapper, slider, tip } = await openSize({
      maxColumns: 6,
    });
    expect(slider.attributes("modelvalue")).toBe("4");
    expect(wrapper.find(".gb-size-value").text()).toBe("Large");
    expect(tip.props("disabled")).toBe(false);
    expect(gridStore.sizeLevel).toBe(3);

    await wrapper
      .findComponent(".gb-columns-slider")
      .vm.$emit("update:modelValue", 0);
    await flushPromises();
    expect(slider.attributes("modelvalue")).toBe("4");

    await wrapper
      .findComponent(".gb-columns-slider")
      .vm.$emit("update:modelValue", 5);
    await flushPromises();
    expect(slider.attributes("modelvalue")).toBe("5");
    expect(wrapper.find(".gb-size-value").text()).toBe("Very Large");
    expect(tip.props("disabled")).toBe(true);
    await wrapper.findComponent(".gb-columns-slider").vm.$emit("end");
    expect(gridStore.sizeLevel).toBe(5);
  });

  it("keeps a stored Tiny while a narrow grid shows it at the stop", async () => {
    const { gridStore, slider } = await openSize({
      maxColumns: 6,
      sizeLevel: 0,
    });
    expect(slider.attributes("modelvalue")).toBe("4");
    expect(gridStore.sizeLevel).toBe(0);
    expect(gridStore.columns).toBe(gridStore.columnsForLevel(4));
  });

  it("offers every step in a 1400px grid, where each draws its own count", async () => {
    const { wrapper, slider, tip } = await openSize({ maxColumns: 19 });
    expect(slider.attributes("modelvalue")).toBe("3");
    await wrapper
      .findComponent(".gb-columns-slider")
      .vm.$emit("update:modelValue", 0);
    await flushPromises();
    expect(slider.attributes("modelvalue")).toBe("0");
    expect(wrapper.find(".gb-size-value").text()).toBe("Tiny");
    expect(tip.props("disabled")).toBe(true);
  });

  it("offers every step in the justified layout, whose rows use each level", async () => {
    const { slider } = await openSize({
      maxColumns: 6,
      sizeLevel: 0,
      mode: "justified",
    });
    expect(slider.attributes("modelvalue")).toBe("0");
  });
});
