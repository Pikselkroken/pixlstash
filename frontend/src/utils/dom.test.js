import { afterEach, describe, it, expect, vi } from "vitest";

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
    vi.restoreAllMocks();
  });

  it("measures the token on a probe and leaves no probe behind", () => {
    const widths = [];
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      function () {
        widths.push(this.style.width);
        return { width: 28 };
      },
    );
    const before = document.body.childElementCount;
    expect(cssLengthPx("--control-h-bar", 32)).toBe(28);
    expect(widths).toEqual(["var(--control-h-bar)"]);
    expect(document.body.childElementCount).toBe(before);
  });

  it("falls back when nothing is laid out", () => {
    expect(cssLengthPx("--control-h-bar", 32)).toBe(32);
  });
});
