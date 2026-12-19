// Long words a person types stay inside their box.
//
// A 200-character tag or query ran out of the box that shows it: a search
// token 1261 px wide in a 273 px field, a filter chip past the strip's edge,
// and the sidebar finder's "Search pictures for …" button about 1500 px wide.
// The token's and the chip's × went out of view with them. The rule: a chip,
// a token or a button with typed text in it is no wider than its container
// and ends the text in an ellipsis, its × never shrinks, and a no-match line
// that repeats the query wraps.
//
// jsdom lays nothing out, so these read the stylesheets. The words stay whole
// in the markup: a chip's or token's text has the native title the design
// allows for clipped text, and every × names all of it.

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { createPinia, setActivePinia } from "pinia";
import { mount } from "@vue/test-utils";

import FilterStrip from "./panels/FilterStrip.vue";

// vitest runs from the frontend/ package root.
const COMPONENTS = join(process.cwd(), "src", "components");

/** The CSS of a .css file, or of every <style> block in a .vue file. */
function stylesheet(file) {
  const source = readFileSync(join(COMPONENTS, file), "utf8");
  const css = file.endsWith(".vue")
    ? source
        .split(/<style[^>]*>/)
        .slice(1)
        .join("")
        .replaceAll("</style>", "")
    : source;
  return css.replace(/\/\*[\s\S]*?\*\//g, "");
}

/** Every declaration of the rules whose selector list holds `selector`. */
function declarations(file, selector) {
  const want = selector.replace(/\s+/g, " ").trim();
  return stylesheet(file)
    .split("}")
    .filter((rule) =>
      rule
        .split("{")[0]
        .split(",")
        .map((s) => s.replace(/\s+/g, " ").trim())
        .includes(want),
    )
    .map((rule) => rule.split("{")[1] ?? "")
    .join(";")
    .replace(/\s+/g, " ");
}

const LONG = "a".repeat(200);

describe("a long word stays inside its box", () => {
  it.each([
    [
      "panels/SearchTokenField.vue",
      ".stf-token",
      ".stf-token-body",
      ".stf-token-tag",
      ".stf-token-x",
    ],
    [
      "panels/FilterStrip.vue",
      ".filter-chip",
      ".filter-chip-text",
      ".filter-chip-value",
      ".filter-chip-x",
    ],
  ])(
    "%s: the chip is capped, its text ellipsised, its × kept",
    (file, chip, body, text, x) => {
      expect(declarations(file, chip)).toMatch(
        /max-width: (100%|calc\(100% - )/,
      );
      // A flex item does not shrink below its content without this.
      expect(declarations(file, body)).toMatch(/min-width: 0/);
      expect(declarations(file, text)).toMatch(/overflow: hidden/);
      expect(declarations(file, text)).toMatch(/text-overflow: ellipsis/);
      expect(declarations(file, x)).toMatch(/flex-shrink: 0/);
    },
  );

  it("the search token leaves room for the glyph and the sticky clear", () => {
    // The clear sits over the field's end, so a token as wide as the field
    // would put its × under it.
    expect(declarations("panels/SearchTokenField.vue", ".stf-token")).toContain(
      "max-width: calc(100% - 2 * (var(--control-h-sm) + var(--space-2)))",
    );
  });

  it("the sidebar finder's button is capped and ends its label in an ellipsis", () => {
    expect(declarations("panels/SideBar.css", ".sidebar-find-search")).toMatch(
      /max-width: 100%/,
    );
    const label = declarations(
      "panels/SideBar.css",
      ".sidebar-find-search :deep(.app-btn__label)",
    );
    expect(label).toMatch(/overflow: hidden/);
    expect(label).toMatch(/text-overflow: ellipsis/);
  });

  it.each([
    ["panels/SideBar.css", ".sidebar-find-none p"],
    ["guide/GuideView.vue", ".gv-empty"],
    ["panels/ModelsRailShelf.vue", ".mrsh-empty"],
    ["reviews/NewReviewDialog.vue", ".rs-dialog-nomatch"],
  ])("%s: the no-match line that repeats the query wraps", (file, selector) => {
    expect(declarations(file, selector)).toMatch(/overflow-wrap: anywhere/);
  });
});

describe("a long filter chip keeps its words", () => {
  let wrapper;

  beforeEach(() => setActivePinia(createPinia()));
  afterEach(() => wrapper?.unmount());

  it("shows all of the value on hover and names all of it on the ×", () => {
    wrapper = mount(FilterStrip, {
      props: {
        inline: true,
        chips: [{ key: "t", kind: "Tag", value: LONG, remove: () => {} }],
        ofLabel: "3 of 9",
      },
      global: { stubs: { "v-icon": true, Tooltip: true } },
    });
    expect(wrapper.find(".filter-chip-value").attributes("title")).toBe(LONG);
    expect(wrapper.find(".filter-chip-x").attributes("aria-label")).toBe(
      `Remove filter: Tag ${LONG}`,
    );
  });
});
