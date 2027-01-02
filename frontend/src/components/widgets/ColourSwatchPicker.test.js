// The colour swatches (#2151) are drawn in two places: the Filters menu's
// Colour submenu, which sizes itself to the row, and the search field's list,
// which is as wide as the field. In a small window that field is narrower than
// twelve swatches, so a row that cannot wrap draws the last swatches outside
// the list, over the grid and under the right panel, where they cannot be
// clicked.

import { readFileSync } from "node:fs";

import { describe, it, expect } from "vitest";

import ColourSwatchPicker from "./ColourSwatchPicker.vue";

function cssRule(source, selector) {
  const start = source.indexOf(`${selector} {`);
  return source.slice(start, source.indexOf("}", start));
}

describe("ColourSwatchPicker layout", () => {
  it("wraps the swatch row when the list is narrower than the swatches", () => {
    // jsdom applies no CSS, so no layout assertion can catch the overflow;
    // this pins the rule that lets the row break onto a second line.
    const source = ColourSwatchPicker.__file
      ? readFileSync(ColourSwatchPicker.__file, "utf8")
      : readFileSync(
          new URL("./ColourSwatchPicker.vue", import.meta.url),
          "utf8",
        );
    const row = cssRule(source, ".csp-row");
    expect(row).toContain("display: flex");
    expect(row).toContain("flex-wrap: wrap");
  });
});
