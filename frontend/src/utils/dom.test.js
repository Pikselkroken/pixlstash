import { afterEach, describe, it, expect, vi } from "vitest";

import { cssDurationMs, cssLengthPx, isTypingTarget } from "./dom.js";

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

describe("isTypingTarget", () => {
  const element = (html) => {
    const host = document.createElement("div");
    host.innerHTML = html;
    return host.firstElementChild;
  };

  it("counts a text field and the controls that own their letters or arrows", () => {
    for (const html of [
      "<input>",
      '<input type="search">',
      '<input type="range">',
      '<input type="radio">',
      "<textarea></textarea>",
      "<select></select>",
      '<div role="textbox"></div>',
    ]) {
      expect(isTypingTarget(element(html)), html).toBe(true);
    }
  });

  it("does not count a checkbox, which takes no text", () => {
    expect(isTypingTarget(element('<input type="checkbox">'))).toBe(false);
    expect(
      isTypingTarget(element('<input type="checkbox" role="switch">')),
    ).toBe(false);
  });
});
