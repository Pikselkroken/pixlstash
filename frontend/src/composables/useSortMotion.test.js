import { describe, expect, it } from "vitest";
import { sortMoves } from "./useSortMotion.js";

const TOKENS = {
  leaveMs: 250,
  travelMs: 420,
  beatMs: 500,
  standard: "standard",
  accelerate: "accelerate",
  decelerate: "decelerate",
};
const at = (col, row, size = 100) => ({
  x: col * 100,
  y: row * 100,
  w: size,
  h: size,
});
const card = (id, from, to, more = {}) => ({
  id,
  from,
  to,
  side: 0,
  selected: false,
  ...more,
});
const HELD = card("held", at(0, 1), at(3, 1), { selected: true });

function movesOf(cards, more = {}) {
  const moves = sortMoves(
    { heldId: "held", cards, viewHeight: 400, reduced: false, ...more },
    TOKENS,
  );
  return new Map(moves.map((move) => [move.id, move]));
}

describe("sortMoves", () => {
  it("slides the held picture to its column, over the others", () => {
    const { frames, timing, leaving } = movesOf([HELD]).get("held");
    expect(leaving).toBe(false);
    expect(frames[0].transform).toBe("translate(-300px, 0px)");
    expect(frames.at(-1).transform).toBe("none");
    expect(frames.every((f) => f.opacity === undefined)).toBe(true);
    expect(timing).toEqual({ duration: 420, delay: 120, easing: "standard" });
  });

  it("sends a card one row towards the side the new order puts it", () => {
    const moves = movesOf([
      HELD,
      card("earlier", at(1, 1), null, { side: -1 }),
      card("later", at(1, 2), null, { side: 1 }),
      card("from-above", null, at(1, 1), { side: -1 }),
      card("from-below", null, at(1, 2), { side: 1 }),
    ]);
    expect(moves.get("earlier").frames.at(-1)).toMatchObject({
      transform: "translateY(-100px)",
      opacity: 0,
    });
    expect(moves.get("later").frames.at(-1).transform).toBe(
      "translateY(100px)",
    );
    expect(moves.get("from-above").frames[0].transform).toBe(
      "translateY(-100px)",
    );
    expect(moves.get("from-below").frames[0].transform).toBe(
      "translateY(100px)",
    );
    expect(moves.get("earlier").leaving).toBe(true);
    expect(moves.get("from-above").leaving).toBe(false);
  });

  it("starts the cards nearest the held picture first", () => {
    const moves = movesOf([
      HELD,
      card("near", null, at(2, 1), { side: 1 }),
      card("far", null, at(0, 1), { side: 1 }),
    ]);
    expect(moves.get("near").timing.delay).toBe(155);
    expect(moves.get("far").timing.delay).toBe(225);
  });

  it("keeps a selected card at full strength, off the edge", () => {
    const { frames } = movesOf([
      HELD,
      card("picked", at(1, 1), null, { side: 1, selected: true }),
    ]).get("picked");
    expect(frames.map((f) => f.opacity)).toEqual([1, 1]);
    // From row 1 past the bottom of a 400 px view.
    expect(frames.at(-1).transform).toBe("translateY(300px)");
  });

  it("takes a crossing card round the held picture, and others straight", () => {
    const moves = movesOf([
      card("held", at(2, 2), at(2, 2), { selected: true }),
      card("through", at(2, 1), at(2, 3)),
      card("clear", at(9, 1), at(9, 3)),
    ]);
    expect(moves.get("clear").frames).toHaveLength(2);
    const path = moves.get("through").frames;
    expect(path).toHaveLength(13);
    // Half way it is beside the held picture, not on it.
    const [, x] = path[6].transform.match(/translate\((-?[\d.]+)px/);
    expect(Math.abs(Number(x))).toBeGreaterThanOrEqual(100);
    expect(path.at(-1).opacity).toBe(1);
  });

  it("resizes a card whose new row is another height", () => {
    const { frames } = movesOf([
      card("held", at(0, 1, 100), at(0, 1, 200), { selected: true }),
    ]).get("held");
    expect(frames[0].transform).toBe("translate(0px, 0px) scale(0.5, 0.5)");
  });

  it("only fades the new order in when nothing was held", () => {
    const cards = [card("a", at(0, 0), null), card("b", null, at(0, 0))];
    const moves = movesOf(cards, { heldId: null });
    expect([...moves.keys()]).toEqual(["b"]);
    expect(moves.get("b").frames).toEqual([{ opacity: 0 }, { opacity: 1 }]);
  });

  it("does not move anything, or fade the held picture, under reduced motion", () => {
    const moves = movesOf(
      [HELD, card("a", at(0, 0), at(1, 2)), card("b", at(1, 0), null)],
      { reduced: true },
    );
    expect([...moves.keys()]).toEqual(["a"]);
    expect(moves.get("a").frames).toEqual([{ opacity: 0 }, { opacity: 1 }]);
  });
});
