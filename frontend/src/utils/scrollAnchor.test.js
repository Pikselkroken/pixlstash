// Stacking 50 pictures folds them into one tile. The grid must stay on the
// picture the person was looking at, not on the old pixel (#3337).

import { describe, expect, it } from "vitest";
import { captureScrollAnchor, resolveScrollAnchor } from "./scrollAnchor";

const COLS = 5;
const ROW = 100;
const topOf = (i) => Math.floor(i / COLS) * ROW;
const grid = (ids) => ids.map((id) => ({ id }));
const range = (from, to) =>
  Array.from({ length: to - from }, (_, i) => from + i);

describe("scroll anchor", () => {
  it("keeps the first picture on screen when tiles above it fold away", () => {
    // Pictures 0..199, scrolled so picture 100 is the first one on screen.
    const before = grid(range(0, 200));
    const anchor = captureScrollAnchor(before, topOf, 2000);
    expect(anchor[0]).toEqual({ id: "100", offset: 0 });
    // 10..59 become one stack with 10 as its cover: 49 tiles leave the list.
    const after = grid([...range(0, 11), ...range(60, 200)]);
    const top = resolveScrollAnchor(anchor, after, topOf);
    // Picture 100 is now at index 51 (row 10), so the view moves up by 1000px
    // instead of staying at 2000, where picture 149 would be.
    expect(top).toBe(1000);
  });

  it("shows the new stack when the picture on screen went into it", () => {
    const before = grid(range(0, 200));
    // Picture 50 is first on screen; 10..59 become a stack with cover 10.
    const anchor = captureScrollAnchor(before, topOf, 1000);
    const after = grid([...range(0, 11), ...range(60, 200)]);
    // The cover was above the view, so it comes to the top of the view.
    expect(resolveScrollAnchor(anchor, after, topOf)).toBe(topOf(10));
  });

  it("keeps a still-present picture at its own offset inside the view", () => {
    const before = grid(range(0, 50));
    const anchor = captureScrollAnchor(before, topOf, 250);
    expect(anchor[0]).toEqual({ id: "15", offset: 50 });
    expect(resolveScrollAnchor(anchor, before, topOf)).toBe(250);
  });

  it("holds nothing at the very top or on an empty grid", () => {
    expect(captureScrollAnchor(grid(range(0, 50)), topOf, 0)).toBeNull();
    expect(captureScrollAnchor([], topOf, 500)).toBeNull();
    expect(resolveScrollAnchor(null, grid([1]), topOf)).toBeNull();
  });

  it("skips a picture whose place in the new layout is unknown", () => {
    const anchor = captureScrollAnchor(grid(range(0, 50)), topOf, 500);
    // Picture 25 has no measured top yet; 24 has one and holds the view.
    const top = resolveScrollAnchor(anchor, grid(range(0, 50)), (i) =>
      i === 25 ? null : topOf(i),
    );
    expect(top).toBe(topOf(24));
  });

  it("gives up when none of the pictures is left", () => {
    const anchor = captureScrollAnchor(grid(range(0, 50)), topOf, 500);
    expect(resolveScrollAnchor(anchor, grid(range(100, 150)), topOf)).toBe(
      null,
    );
  });
});
