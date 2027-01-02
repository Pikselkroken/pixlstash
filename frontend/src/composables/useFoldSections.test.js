import { beforeEach, describe, expect, it } from "vitest";
import {
  fitSections,
  foldSection,
  isWanted,
  openSection,
  resetFoldSections,
} from "./useFoldSections";

// Heads of 36, so five take 180 of the pane.
const section = (name, rank, body, extra = {}) => ({
  name,
  rank,
  body,
  head: 36,
  defaultOpen: true,
  ...extra,
});
const INFO = [
  section("tags", 5, 180),
  section("rejected", 3, 120),
  section("description", 4, 220),
  section("colours", 2, 60),
  section("file", 1, 130),
];
const open = (height, sections = INFO) =>
  [...fitSections(sections, height).keys()].sort();

beforeEach(() => {
  window.localStorage.clear();
  resetFoldSections();
});

describe("fitSections", () => {
  it("opens every section where they all fit, to the pixel", () => {
    expect(open(180 + 710)).toHaveLength(5);
    expect(open(180 + 709)).not.toContain("file");
  });

  it("folds nothing before the pane has a height", () => {
    expect(open(0)).toHaveLength(5);
  });

  it("fills the room untouched sections leave, highest rank first", () => {
    // 260 for bodies: tags, then not the description or the rejected tags,
    // then the colours.
    expect(open(180 + 260)).toEqual(["colours", "tags"]);
  });

  it("folds the section used longest ago first", () => {
    openSection("file");
    openSection("rejected");
    openSection("description");
    // 380: description 220 and rejected 120 fit, file does not.
    expect(open(180 + 380)).toEqual(["description", "rejected"]);
    openSection("file");
    // Now rejected is the oldest, and stays folded though it is wanted.
    expect(open(180 + 380)).toEqual(["description", "file"]);
    expect(isWanted("rejected")).toBe(true);
  });

  it("does not let an older used section past one that was folded for room", () => {
    openSection("colours");
    openSection("description");
    openSection("tags");
    expect(open(180 + 260)).toEqual(["tags"]);
  });

  it("keeps a section folded by hand folded, however much room there is", () => {
    foldSection("tags");
    expect(open(5000)).not.toContain("tags");
    openSection("tags");
    expect(open(5000)).toContain("tags");
  });

  it("holds the last used section to the room when it is taller than that", () => {
    openSection("description");
    const fit = fitSections(INFO, 180 + 150);
    expect([...fit]).toEqual([["description", 150]]);
    // Never to nothing.
    expect(fitSections(INFO, 200).get("description")).toBe(80);
  });

  it("leaves a section that starts folded until it is asked for", () => {
    const json = [section("json", 9, 40, { defaultOpen: false })];
    expect(open(1000, json)).toEqual([]);
    openSection("json");
    expect(open(1000, json)).toEqual(["json"]);
  });

  it("changes nothing on screen when an open section is used again", () => {
    for (const name of ["file", "colours", "tags"]) openSection(name);
    const before = open(180 + 380);
    for (const name of before) {
      openSection(name);
      expect(open(180 + 380)).toEqual(before);
    }
  });
});
