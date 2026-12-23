import { describe, expect, it } from "vitest";
import { SET_COLORS } from "./setAppearance";
import {
  changedLayerIds,
  deletePlan,
  layerSummary,
  layersOfSet,
  nextSetColourIndex,
  peopleParam,
  setColour,
  strengthRange,
  versionNames,
} from "./skinDetail";

const layers = [
  { id: 7, name: "Moles · face", kind: "moles", set_ids: [1, 4], moles: [{}, {}, {}] },
  { id: 8, name: "Blemishes · six", kind: "blemishes", set_ids: [1], blemishes: [{}] },
  { id: 9, name: "Freckles · light", kind: "freckles", set_ids: [4], amount: 0.24, nose: 0.3 },
];
const everyday = {
  id: 1,
  name: "Everyday",
  colour: 0,
  layers: [
    { layer_id: 7, strength: 0.5 },
    { layer_id: 8, strength: 0.8 },
  ],
};
const closeUp = { id: 4, name: "Close-up", colour: 1, layers: [{ layer_id: 7, strength: 0.6 }, { layer_id: 9, strength: 1 }] };

describe("skin detail helpers", () => {
  // The palette wraps, so a set past the end still has a colour.
  it("setColour cycles through the set palette", () => {
    const n = SET_COLORS.length;
    expect(setColour(0)).toBe(SET_COLORS[0].value);
    expect(setColour(n)).toBe(SET_COLORS[0].value);
    expect(setColour(1)).toBe(SET_COLORS[1].value);
  });

  it("nextSetColourIndex is the count of the person's sets, wrapped", () => {
    expect(nextSetColourIndex([])).toBe(0);
    expect(nextSetColourIndex([{}, {}])).toBe(2);
    expect(nextSetColourIndex(new Array(SET_COLORS.length).fill({}))).toBe(0);
  });

  // The range comes from the server's limits, whatever they say.
  it("strengthRange reads [min, max, default] for the kind from limits", () => {
    const limits = { strength: { moles: [0.3, 0.7, 0.45] } };
    expect(strengthRange(limits, "moles")).toEqual({ min: 0.3, max: 0.7, default: 0.45 });
    expect(strengthRange(limits, "freckles")).toBeNull();
    expect(strengthRange(null, "moles")).toBeNull();
  });

  it("layersOfSet keeps the set's display order and each strength", () => {
    const rows = layersOfSet(everyday, layers);
    expect(rows.map((l) => [l.id, l.strength])).toEqual([
      [7, 0.5],
      [8, 0.8],
    ]);
  });

  // Delete set: a layer used by another set survives; one only here is listed
  // as only-here, so the confirm can offer to delete it.
  it("deletePlan splits the set's layers into surviving and only-here", () => {
    const plan = deletePlan(closeUp, layers);
    expect(plan.surviving.map((l) => l.id)).toEqual([7]);
    expect(plan.onlyHere.map((l) => l.id)).toEqual([9]);
  });

  it("layerSummary states what a layer holds", () => {
    expect(layerSummary(layers[0])).toBe("3 moles");
    expect(layerSummary(layers[1])).toBe("1 mark");
    expect(layerSummary(layers[2])).toBe("amount 0.24 · nose 0.30");
  });

  // The people parameter the plugin reads: person id -> set and strengths.
  it("peopleParam maps each person to her set and its strengths", () => {
    expect(peopleParam([{ characterId: 3, set: everyday }])).toEqual({
      3: { set_id: 1, strengths: { 7: 0.5, 8: 0.8 } },
    });
  });

  it("changedLayerIds lists only the strengths that differ from saved", () => {
    expect(changedLayerIds({ 7: 0.5, 8: 0.8 }, { 7: 0.5, 8: 0.6 })).toEqual([8]);
    expect(changedLayerIds({ 7: 0.5 }, { 7: 0.5 })).toEqual([]);
  });
});

describe("versionNames", () => {
  const named = (...ids) => [...versionNames(ids.map((picture_id) => ({ picture_id })), 1).values()];

  it("numbers the tries after the original", () => {
    expect(named(1, 2, 5)).toEqual(["Original", "Try 1", "Try 2"]);
  });

  it("has no Original when the original is gone", () => {
    expect(named(2, 5)).toEqual(["Try 1", "Try 2"]);
  });
});
