// Countries for the Vast.ai places picker (#4581): every code has a flag and
// a name, and the EU is a subset of the list.

import { describe, expect, it } from "vitest";

import {
  COUNTRY_CODES,
  EU_CODES,
  countryItems,
  countryName,
  flagUrl,
} from "./countries.js";

describe("countries", () => {
  it("has a flag for every code it offers", () => {
    const missing = COUNTRY_CODES.filter((code) => !flagUrl(code));
    expect(missing).toEqual([]);
  });

  it("names a country in the interface language", () => {
    expect(countryName("DE")).toBe("Germany");
  });

  it("has the 27 EU members, all in the list", () => {
    expect(EU_CODES).toHaveLength(27);
    expect(EU_CODES.every((code) => COUNTRY_CODES.includes(code))).toBe(true);
  });

  it("lists each code once, sorted by name", () => {
    const items = countryItems();
    expect(new Set(items.map((i) => i.value)).size).toBe(COUNTRY_CODES.length);
    const titles = items.map((i) => i.title);
    expect(titles).toEqual([...titles].sort((a, b) => a.localeCompare(b)));
  });

  it("has no flag for a code that is not a country", () => {
    expect(flagUrl("ZZ")).toBe("");
  });
});
