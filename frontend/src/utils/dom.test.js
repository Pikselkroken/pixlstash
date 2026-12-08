import { afterEach, describe, it, expect } from "vitest";

import { cssDurationMs, cssLengthPx } from "./dom.js";

const styleOf = (value) => ({ getPropertyValue: () => value });

describe("cssDurationMs", () => {
  it("reads milliseconds and the minifier's seconds alike", () => {
    expect(cssDurationMs(styleOf("700ms"), "--d")).toBe(700);
    expect(cssDurationMs(styleOf(" .7s"), "--d")).toBe(700);
    expect(cssDurationMs(styleOf("1s"), "--d")).toBe(1000);
  });

  it("falls back when the property is unset", () => {
    expect(cssDurationMs(styleOf(""), "--d")).toBe(0);
    expect(cssDurationMs(styleOf(""), "--d", 420)).toBe(420);
  });
});

describe("cssLengthPx", () => {
  afterEach(() => {
    document.documentElement.style.fontSize = "";
  });

  it("resolves a rem token against the root font size", () => {
    document.documentElement.style.fontSize = "12px";
    expect(cssLengthPx(styleOf("2rem"), "--h")).toBe(24);
  });

  it("reads px as written", () => {
    document.documentElement.style.fontSize = "12px";
    expect(cssLengthPx(styleOf(" 32px"), "--h")).toBe(32);
  });

  it("falls back when the property is unset", () => {
    expect(cssLengthPx(styleOf(""), "--h", 32)).toBe(32);
  });
});
