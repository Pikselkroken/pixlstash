// Every button on an open stack's order track keeps a name of its own.
//
// A narrow tile hides the Make cover label (ImageGrid.css, the 180px container
// rule), and a hidden span names nothing. The tooltip there is a description,
// so the name has to be in aria-label, as Move earlier and Move later have it.
//
// Asserted against the template the SFC compiler parses, because a template
// attribute is source: mounting ImageGrid with an open stack to read one
// attribute would cost more than the bug does, and jsdom applies no container
// query anyway.

import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { parse } from "@vue/compiler-sfc";

// vitest runs from the frontend/ package root.
const GRID = join(process.cwd(), "src/components/views/ImageGrid.vue");

// compiler-core NodeTypes: ELEMENT is 1; prop ATTRIBUTE is 6.
const ELEMENT = 1;
const ATTRIBUTE = 6;

function staticAttr(node, name) {
  const prop = node.props.find((p) => p.type === ATTRIBUTE && p.name === name);
  return prop?.value?.content;
}

function findByClass(node, className) {
  if (node.type === ELEMENT) {
    const classes = (staticAttr(node, "class") || "").split(/\s+/);
    if (classes.includes(className)) return node;
  }
  for (const child of node.children || []) {
    const found = findByClass(child, className);
    if (found) return found;
  }
  return null;
}

/** Every button element on the stack order track. */
function trackButtons() {
  const { descriptor } = parse(readFileSync(GRID, "utf8"), { filename: GRID });
  const track = findByClass(descriptor.template.ast, "stack-order-track");
  expect(track).not.toBeNull();
  return track.children.filter(
    (child) => child.type === ELEMENT && child.tag === "button",
  );
}

describe("ImageGrid - stack order track names", () => {
  it("names every order button in aria-label", () => {
    const buttons = trackButtons();
    expect(buttons.length).toBe(3);
    for (const button of buttons) {
      expect(staticAttr(button, "aria-label")).toBeTruthy();
    }
  });

  it("names Make cover by its visible label", () => {
    const cover = trackButtons().find((button) =>
      staticAttr(button, "class").includes("stack-order-btn--cover"),
    );
    expect(staticAttr(cover, "aria-label")).toBe("Make cover");
  });
});
