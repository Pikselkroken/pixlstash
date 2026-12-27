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
});

describe("forced colors: tabs and colour swatches", () => {
  // Forced colors draws a tab's resting transparent underline and the
  // selected one's olive underline both in the text colour, and drops a bar
  // drawn as a background, so no tab looked selected.
  it("underlines the selected tab in Highlight", () => {
    for (const [path, rest, on] of [
      [
        "../components/widgets/AppInspector.vue",
        ".inspector-tab",
        ".inspector-tab--active, .inspector--lightbox .inspector-tab--active",
      ],
      [
        "../components/views/LightboxDescriptionPanel.vue",
        ".section-tab",
        '.section-tab[aria-selected="true"]',
      ],
    ]) {
      expect(forcedRule(path, rest), path).toContain(
        "border-bottom-color: Canvas",
      );
      expect(forcedRule(path, on), path).toContain(
        "border-bottom-color: Highlight",
      );
    }
    // Its underline lies on the box's top border, so the resting one stays.
    expect(
      forcedRule(
        "../components/panels/RailTags.vue",
        '.rail-tags__tab[aria-selected="true"]',
      ),
    ).toContain("border-bottom-color: Highlight");
    for (const [path, selector] of [
      [
        "../components/io/RunDialog.vue",
        '.rund-face-row[aria-selected="true"]::after',
      ],
      [
        "../components/io/PhotosImportDialog.vue",
        ".photo-import-tabs :deep(.v-tab__slider)",
      ],
      [
        "../components/io/FaceClustersDialog.vue",
        '.fc-row[aria-selected="true"]::before',
      ],
    ]) {
      expect(forcedRule(path, selector), path).toContain(
        "background: Highlight",
      );
    }
  });

  it("fills the picture shown in the duplicate zoom", () => {
    const path = "../components/widgets/DedupCompareDialog.vue";
    // The hover wash outranks the selected rule, so the hover state is named
    // too, or a hovered selected number keeps the wash under HighlightText.
    const rule = forcedRule(path, ".dc-zv .dc-zv-on, .dc-zv .dc-zv-on:hover");
    expect(rule).toContain("forced-color-adjust: none");
    expect(rule).toContain("background-color: Highlight");
    expect(rule).toContain("color: HighlightText");
    expect(forcedRule(path, ".dc-zv .dc-zv-on:focus-visible")).toContain(
      "outline-color: HighlightText !important",
    );
  });

  // A swatch shows a colour in the picture or the search, like the picture
  // itself, and forced colors replaced its fill with Canvas.
  it("keeps a colour swatch's own fill", () => {
    for (const [path, selector] of [
      ["../App.css", ".colour-mark"],
      ["../components/panels/RailPicture.vue", ".rail-picture__colour"],
      [
        "../components/widgets/ColourSwatchPicker.vue",
        ".csp-sample, .csp-swatch",
      ],
      ["../components/editors/PictureSetEditor.vue", ".color-swatch"],
      [
        "../components/panels/SideBar.css",
        ".sidebar-ctx-color-dot, .sidebar-ctx-color-swatch",
      ],
      [
        "../components/skinDetail/SkinDetailSetDialog.vue",
        ".skin-set-dialog__swatch",
      ],
      ["../components/skinDetail/SkinDetailSetBand.vue", ".skin-band__dot"],
      ["../components/panels/SidebarScopeSlot.vue", ".scope-dot"],
      ["../components/panels/TasksPanel.vue", ".tm-vram-seg, .tm-swatch"],
    ]) {
      expect(forcedRule(path, selector), path).toContain(
        "forced-color-adjust: none",
      );
    }
  });

  it("edges the chosen set colour in Highlight", () => {
    for (const [path, selector] of [
      ["../components/editors/PictureSetEditor.vue", ".color-swatch.selected"],
      [
        "../components/panels/SideBar.css",
        ".sidebar-ctx-color-swatch.selected",
      ],
      [
        "../components/skinDetail/SkinDetailSetDialog.vue",
        '.skin-set-dialog__swatch[aria-checked="true"]',
      ],
    ]) {
      expect(forcedRule(path, selector), path).toContain(
        "border-color: Highlight",
      );
    }
  });
});
