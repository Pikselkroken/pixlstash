// Set tabs on grid cards and dragging a set onto a picture (#3320).

import { afterEach, describe, expect, it } from "vitest";
import {
  activeSetDrag,
  cardSets,
  endSetDrag,
  isSetDrag,
  notifySetMembershipChange,
  onSetMembershipChange,
  setDropRefusal,
  setTabInk,
  startSetDrag,
} from "./setDrag.js";
import { SET_DRAG_MIME, isPictureDrag } from "./media.js";

function fakeDataTransfer() {
  const data = new Map();
  return {
    effectAllowed: "all",
    setData: (type, value) => data.set(type, value),
    getData: (type) => data.get(type) ?? "",
    get types() {
      return [...data.keys()];
    },
  };
}

afterEach(() => endSetDrag());

describe("setTabInk", () => {
  it("inks a light fill dark and a dark fill light", () => {
    expect(setTabInk("#ffd740")).toBe("dark"); // Amber
    expect(setTabInk("#039be5")).toBe("dark"); // Light Blue
    expect(setTabInk("#8e24aa")).toBe("light"); // Purple
    expect(setTabInk("#b71c1c")).toBe("light"); // Dark Red
    // Red sits just over the line: against the dark theme's two inks
    // (dark-surface, on-dark-surface) dark reads about 4.1:1, light 3.4:1.
    expect(setTabInk("#e53935")).toBe("dark");
  });

  it("falls back to light ink for a set with no colour", () => {
    expect(setTabInk(null)).toBe("light");
    expect(setTabInk("red")).toBe("light");
  });
});

describe("cardSets", () => {
  const sets = new Map([
    [1, { id: 1, name: "Favourites" }],
    [2, { id: 2, name: "Portfolio" }],
    [3, { id: 3, name: "Ref", reference_character: { id: 9 } }],
  ]);

  it("keeps the picture's order and drops unknown and reference sets", () => {
    expect(cardSets([2, 7, 3, 1], sets).map((s) => s.id)).toEqual([2, 1]);
  });

  it("leaves out the set being viewed", () => {
    expect(cardSets([1, 2], sets, [1]).map((s) => s.id)).toEqual([2]);
  });

  it("draws nothing for a picture with no sets or no set_ids", () => {
    expect(cardSets([], sets)).toEqual([]);
    expect(cardSets(undefined, sets)).toEqual([]);
  });
});

describe("setDropRefusal", () => {
  const drag = { id: 1, name: "Favourites", locked: false };

  it("accepts a picture that is not in the set", () => {
    expect(setDropRefusal(drag, [{ id: 5, set_ids: [2] }])).toBeNull();
  });

  it("refuses a picture already in the set", () => {
    expect(setDropRefusal(drag, [{ id: 5, set_ids: [1] }])).toBe(
      "Already in Favourites",
    );
  });

  it("accepts a selection when any picture in it is missing", () => {
    expect(
      setDropRefusal(drag, [
        { id: 5, set_ids: [1] },
        { id: 6, set_ids: [] },
      ]),
    ).toBeNull();
  });

  it("refuses a locked set", () => {
    expect(
      setDropRefusal({ ...drag, locked: true }, [{ id: 5, set_ids: [] }]),
    ).toBe("Favourites is locked");
  });
});

describe("startSetDrag", () => {
  it("marks the drag as a set, never as a picture", () => {
    const dt = fakeDataTransfer();
    startSetDrag({ dataTransfer: dt }, { id: 4, name: "Print queue" });
    expect(isSetDrag(dt)).toBe(true);
    expect(dt.types).toContain(SET_DRAG_MIME);
    expect(isPictureDrag(dt)).toBe(false);
    expect(JSON.parse(dt.getData("application/json"))).toEqual({
      type: "picture-set",
      setId: 4,
    });
    expect(dt.effectAllowed).toBe("copy");
    expect(activeSetDrag.value).toMatchObject({ id: 4, name: "Print queue" });
    endSetDrag();
    expect(activeSetDrag.value).toBeNull();
  });
});

describe("membership changes", () => {
  it("reach a listener until it stops listening", () => {
    const seen = [];
    const stop = onSetMembershipChange((c) => seen.push(c));
    notifySetMembershipChange("3", ["5", 6], true);
    stop();
    notifySetMembershipChange(3, [7], false);
    expect(seen).toEqual([{ setId: 3, pictureIds: [5, 6], added: true }]);
  });
});
