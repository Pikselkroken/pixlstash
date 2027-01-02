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

  // Forced colors paints a slider's filled track, drawn as a background or a
  // gradient, in Canvas, so the View options Size slider showed an empty frame.
  it("fills a slider's track up to its thumb in Highlight", () => {
    // Vuetify's `color="primary"` sets the fill with `!important`.
    expect(
      forcedRule("../style.css", ".v-slider .v-slider-track__fill"),
    ).toContain("background-color: Highlight !important");
    expect(
      forcedRule("../style.css", ".v-slider .v-slider-track__background"),
    ).toContain("background-color: Canvas !important");
    expect(
      forcedRule(
        "../style.css",
        ".v-slider.v-input--disabled .v-slider-track__fill, .v-slider.v-input--disabled .v-slider-thumb__surface",
      ),
    ).toContain("background-color: GrayText !important");

    // Gradients are dropped, so the face cut's track opts out and draws its
    // gradient in system colours; the thumb opts back in.
    const face = "../components/io/FaceClustersDialog.vue";
    for (const track of [
      ".fc-slider::-webkit-slider-runnable-track",
      ".fc-slider::-moz-range-track",
    ]) {
      const rule = forcedRule(face, track);
      expect(rule, track).toContain("forced-color-adjust: none");
      expect(rule, track).toContain(
        "linear-gradient( 90deg, Canvas var(--fc-cut), Highlight var(--fc-cut) )",
      );
    }
    for (const thumb of [
      ".fc-slider::-webkit-slider-thumb",
      ".fc-slider::-moz-range-thumb",
    ]) {
      const rule = forcedRule(face, thumb);
      expect(rule, thumb).toContain("forced-color-adjust: auto");
      expect(rule, thumb).toContain("background: Highlight");
    }

    // The drawn sliders: the fill, each thumb and the playhead.
    for (const [path, selector] of [
      [
        "../components/skinDetail/SkinDetailLayerEditor.vue",
        ".skin-layer__range::after",
      ],
      [
        "../components/skinDetail/SkinDetailLayerEditor.vue",
        ".skin-layer__range input::-webkit-slider-thumb",
      ],
      [
        "../components/skinDetail/SkinDetailLayerEditor.vue",
        ".skin-layer__range input::-moz-range-thumb",
      ],
      ["../components/views/TrainingSetBuild.vue", ".cts-range__fill"],
      [
        "../components/views/TrainingSetBuild.vue",
        ".cts-range--kept .cts-range__input::-webkit-slider-thumb",
      ],
      [
        "../components/views/TrainingSetBuild.vue",
        ".cts-range--kept .cts-range__input::-moz-range-thumb",
      ],
      [
        "../components/widgets/VideoStoryboard.vue",
        ".storyboard-playhead, .storyboard-playhead::before",
      ],
    ]) {
      expect(forcedRule(path, selector), `${path} ${selector}`).toContain(
        "background: Highlight",
      );
    }
    // The freckle track has no frame of its own, so it gets one.
    expect(
      forcedRule(
        "../components/skinDetail/SkinDetailLayerEditor.vue",
        ".skin-layer__range::before",
      ),
    ).toContain("border: 1px solid ButtonText");
    expect(
      forcedRule("../components/views/TrainingSetBuild.vue", ".cts-range__cap"),
    ).toContain("background: GrayText");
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
