/**
 * Windows High Contrast (docs/design/visual-language.md §11).
 *
 * Forced colors drops box-shadows and backgrounds and forces borders to the
 * text colour, so focus, the selected tile, the chosen segment, the current
 * workspace and the active row all vanished there. These assert the
 * stylesheet, because the defect is a missing cascade rule that no mounted
 * component would show under jsdom.
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const read = (path) =>
  readFileSync(fileURLToPath(new URL(path, import.meta.url)), "utf8").replace(
    /\/\*[\s\S]*?\*\//g,
    "",
  );

/** The text of every `@media (forced-colors: active)` block in *css*. */
function forcedBlocks(css) {
  const out = [];
  const re = /@media\s*\(forced-colors:\s*active\)\s*\{/g;
  while (re.exec(css)) {
    let depth = 1;
    let i = re.lastIndex;
    while (depth && i < css.length) {
      if (css[i] === "{") depth += 1;
      if (css[i] === "}") depth -= 1;
      i += 1;
    }
    out.push(css.slice(re.lastIndex, i - 1));
  }
  return out.join("\n").replace(/\s+/g, " ");
}

/** The declarations of the rule for *selector* inside the forced blocks. */
function forcedRule(path, selector) {
  const blocks = forcedBlocks(read(path));
  const at = blocks.indexOf(`${selector} {`);
  if (at < 0) return "";
  return blocks.slice(at, blocks.indexOf("}", at));
}

describe("forced colors", () => {
  it("rings every focused control in Highlight", () => {
    const rule = forcedRule(
      "../style.css",
      ":focus-visible:not( :where(.v-overlay__content, .v-overlay__content > .v-card, .v-field *) )",
    );
    expect(rule).toContain(
      "outline: var(--focus-width) solid Highlight !important",
    );
    expect(
      forcedRule("../style.css", ".v-field:has(:focus-visible)"),
    ).toContain("solid Highlight");
  });

  it("rings a selected tile in the square grid", () => {
    expect(
      forcedRule(
        "../components/views/ImageGrid.css",
        ".image-grid:not(.image-grid--justified) .selection-overlay",
      ),
    ).toContain("outline: var(--rail-w) solid Highlight");
    // The raised overlay covers the card's focus outline; focus gets its own
    // ring inside the selection ring.
    const focusRing = forcedRule(
      "../components/views/ImageGrid.css",
      ".image-grid:not(.image-grid--justified) .image-card:focus-visible .selection-overlay::before",
    );
    expect(focusRing).toContain("inset: var(--rail-w)");
    expect(focusRing).toContain("border: var(--focus-width) solid CanvasText");
    // Touch-select mode owns the overlay's ::after for its ✓ badge.
    expect(
      forcedRule(
        "../components/views/ImageGrid.css",
        ".image-grid:not(.image-grid--justified) .image-card:focus-visible .selection-overlay::after",
      ),
    ).toBe("");
  });

  it("fills the chosen segment and the current workspace", () => {
    for (const [path, selector] of [
      ["../components/widgets/Segmented.vue", ".seg__opt--on"],
      ["../components/TitleBar.vue", ".titlebar-ws--current"],
    ]) {
      const rule = forcedRule(path, selector);
      expect(rule, path).toContain("forced-color-adjust: none");
      expect(rule, path).toContain("background-color: Highlight");
      expect(rule, path).toContain("color: HighlightText");
      // The global focus outline is Highlight and would vanish on the fill.
      expect(forcedRule(path, `${selector}:focus-visible`), path).toContain(
        "outline-color: HighlightText !important",
      );
    }
  });

  it("hides the resting rail and paints the active one", () => {
    expect(
      forcedRule(
        "../components/panels/SideBar.global.css",
        ".sidebar-list-item, .sidebar-section-header, .ps-row",
      ),
    ).toContain("border-left-color: Canvas");
    for (const [path, selector] of [
      ["../components/panels/SidebarNav.css", ".sidebar-list-item.active"],
      [
        "../components/panels/SideBar.css",
        ".sidebar-section-header--holds-view",
      ],
      ["../components/panels/ModelFolderTree.vue", ".mft-row.active"],
    ]) {
      expect(forcedRule(path, selector), path).toContain(
        "border-left-color: Highlight",
      );
    }
    expect(
      forcedRule(
        "../components/settings/UserSettingsDialog.vue",
        ".settings-nav-item__bar",
      ),
    ).toContain("background: Highlight");
  });

  // Forced colors paints both star colours in the text colour, so a picture
  // rated 2 and an unrated one showed the same five stars.
  it("greys the stars a rating has not reached", () => {
    const rule = forcedRule(
      "../components/widgets/StarRatingOverlay.vue",
      ".star-overlay__star--off",
    );
    expect(rule).toContain("forced-color-adjust: none");
    // Vuetify sets the star's colour inline, so the rule needs !important.
    expect(rule).toContain("color: GrayText !important");
  });
});
