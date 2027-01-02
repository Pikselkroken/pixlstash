// The shortcuts table spells each chord the way the platform's keyboard does,
// so a macOS reader is not taught Ctrl for a key the menus spell ⌘.

import { describe, it, expect, vi, afterEach } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia } from "pinia";

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return { isReadOnly: ref(false) };
});

import ShortcutsDialog from "./ShortcutsDialog.vue";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";

const AppDialogStub = { template: "<div><slot /></div>" };

/** A row's keys, by name: a chord is its keycaps, ⌘ read as its hidden name. */
const keyNames = (row) =>
  row
    .find("td")
    .findAll("kbd")
    .map((k) => k.text());

function stackRows(agent) {
  vi.stubGlobal("navigator", { userAgent: agent });
  const wrapper = mount(ShortcutsDialog, {
    props: { modelValue: true },
    global: { plugins: [createPinia()], stubs: { AppDialog: AppDialogStub } },
  });
  return wrapper
    .findAll("tr")
    .filter((row) => row.text().includes("In an open stack"))
    .map(keyNames);
}

afterEach(() => {
  vi.unstubAllGlobals();
});

// Heading navigation jumps between the table's sections: each one is a heading
// inside its cell, so the table keeps its rows of cells around it.
describe("ShortcutsDialog: the section titles", () => {
  it("are headings inside the table's cells", () => {
    vi.stubGlobal("navigator", { userAgent: "Mozilla/5.0 (X11; Linux x86_64)" });
    const wrapper = mount(ShortcutsDialog, {
      props: { modelValue: true },
      global: { plugins: [createPinia()], stubs: { AppDialog: AppDialogStub } },
    });
    const headings = wrapper.findAll('[role="heading"]');
    expect(headings.map((h) => h.text())).toEqual([
      "Grid view",
      "Lightbox",
      "General",
    ]);
    for (const heading of headings) {
      expect(heading.attributes("aria-level")).toBe("3");
      const cell = heading.element.closest("td");
      expect(cell?.getAttribute("role")).toBeNull();
      expect(cell?.colSpan).toBe(2);
    }
  });
});

describe("ShortcutsDialog: the stack reorder keys", () => {
  it("spells the modifier ⌘ on Apple platforms", () => {
    expect(stackRows("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)")).toEqual([
      ["Command", "←", "Command", "→"],
      ["Command", "Home"],
    ]);
  });

  // Vue drops whitespace that holds a newline between tags, and `kbd-or` zeroes
  // the chord gap, so a lost word space leaves the caps flush.
  it("keeps a word space between alternatives", () => {
    vi.stubGlobal("navigator", { userAgent: "Mozilla/5.0 (X11; Linux x86_64)" });
    const wrapper = mount(ShortcutsDialog, {
      props: { modelValue: true },
      global: { plugins: [createPinia()], stubs: { AppDialog: AppDialogStub } },
    });
    // The browser shows any run of spaces as one.
    const keyCells = wrapper
      .findAll("tr td:first-child")
      .map((td) => td.text().replace(/\s+/g, " "));
    expect(keyCells).toContain("← → ↑ ↓");
    expect(keyCells).toContain("Ctrl ← Ctrl →");
  });

  it("spells it Ctrl elsewhere", () => {
    expect(stackRows("Mozilla/5.0 (X11; Linux x86_64)")).toEqual([
      ["Ctrl", "←", "Ctrl", "→"],
      ["Ctrl", "Home"],
    ]);
  });
});

describe("ShortcutsDialog: the lightbox's left-hand keys (#3898)", () => {
  function lightboxRows(tags) {
    vi.stubGlobal("navigator", { userAgent: "Mozilla/5.0 (X11; Linux x86_64)" });
    const pinia = createPinia();
    if (tags) useUserPrefsStore(pinia).hydrateTagShortcuts({ tag_shortcuts: tags });
    const rows = mount(ShortcutsDialog, {
      props: { modelValue: true },
      global: { plugins: [pinia], stubs: { AppDialog: AppDialogStub } },
    }).findAll("tr");
    const start = rows.findIndex((row) => row.text() === "Lightbox");
    return rows.slice(start + 1).map((row) =>
      row.findAll("td").map((td) => td.text().replace(/\s+/g, " ")),
    );
  }

  it("lists each key, A and D beside the arrows", () => {
    const rows = lightboxRows(["portfolio", ""]);
    expect(rows).toContainEqual(["← → A D", "Previous / next image"]);
    expect(rows).toContainEqual([
      "Ctrl ← Ctrl → Ctrl A Ctrl D",
      "Previous / next stack",
    ]);
    expect(rows).toContainEqual(["G", "Add to the set last added to"]);
    expect(rows).toContainEqual(["Hold B", "Show all face and object boxes"]);
    expect(rows).toContainEqual([
      "Delete / X",
      "Delete the picture (on the Edit tab, with ComfyUI, X is Extend)",
    ]);
    expect(rows).toContainEqual(["Q", "Add or remove the tag “portfolio”"]);
    expect(rows).toContainEqual(["Q / R", "Give the key the selected tags"]);
    expect(rows).toContainEqual([
      "R",
      "Add or remove a tag you choose: press R to choose it (on the Edit tab, with ComfyUI: Rectangle)",
    ]);
  });

  it("names every tag of a key that holds several", () => {
    const rows = lightboxRows([["portfolio", "hero"], ""]);
    expect(rows).toContainEqual(["Q", "Add or remove the tags “portfolio”, “hero”"]);
  });
});

describe("ShortcutsDialog: the shelf's cut and paste (#2204)", () => {
  it("lists cut, paste and putting a cut back", () => {
    vi.stubGlobal("navigator", { userAgent: "Mozilla/5.0 (X11; Linux x86_64)" });
    const wrapper = mount(ShortcutsDialog, {
      props: { modelValue: true },
      global: { plugins: [createPinia()], stubs: { AppDialog: AppDialogStub } },
    });
    const rows = wrapper
      .findAll("tr")
      .filter((row) => row.text().includes("On Models"))
      .map(keyNames);
    expect(rows).toEqual([
      ["Ctrl", "X"],
      ["Ctrl", "V"],
      ["Esc"],
      // The Folders tree's own verbs (#2206).
      ["F2"],
      ["Ctrl", "Shift", "N"],
    ]);
  });
});

// The lightbox shows and hides its info panel on S everywhere; I does it only
// in full screen.
describe("ShortcutsDialog: the lightbox info panel", () => {
  it("names S, and I only for full screen", () => {
    vi.stubGlobal("navigator", { userAgent: "Mozilla/5.0 (X11; Linux x86_64)" });
    const wrapper = mount(ShortcutsDialog, {
      props: { modelValue: true },
      global: { plugins: [createPinia()], stubs: { AppDialog: AppDialogStub } },
    });
    const row = wrapper
      .findAll("tr")
      .find((r) => r.text().includes("info panel"));
    expect(keyNames(row)).toEqual(["S"]);
    expect(row.findAll("td")[1].text()).toBe(
      "Toggle info panel (in full screen, also I)",
    );
  });
});
