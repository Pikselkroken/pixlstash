import { describe, it, expect } from "vitest";
import { changedOnlyAt } from "./gridSelection.js";

describe("changedOnlyAt", () => {
  const SORT = [1, 2];

  it("is true when only the listed sources changed", () => {
    expect(
      changedOnlyAt(["all", "DATE", true], ["all", "SCORE", true], SORT),
    ).toBe(true);
    expect(
      changedOnlyAt(["all", "DATE", false], ["all", "SCORE", true], SORT),
    ).toBe(true);
  });

  it("is false when another source changed as well", () => {
    expect(
      changedOnlyAt(["set", "DATE", true], ["all", "SCORE", true], SORT),
    ).toBe(false);
    expect(
      changedOnlyAt(["set", "DATE", true], ["all", "DATE", true], SORT),
    ).toBe(false);
  });

  it("is false when nothing changed or there is no previous value", () => {
    expect(
      changedOnlyAt(["all", "DATE", true], ["all", "DATE", true], SORT),
    ).toBe(false);
    expect(changedOnlyAt(["all", "DATE", true], undefined, SORT)).toBe(false);
  });
});
