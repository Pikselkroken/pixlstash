import { afterEach, describe, it, expect, vi } from "vitest";

import {
  cssDurationMs,
  cssLengthPx,
  focusedControlOwnsKey,
  isTypingTarget,
} from "./dom.js";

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

const element = (html) => {
  const host = document.createElement("div");
  host.innerHTML = html;
  return host.firstElementChild;
};

describe("isTypingTarget", () => {
  it("counts a text field and the controls that own their letters or arrows", () => {
    for (const html of [
      "<input>",
      '<input type="search">',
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

  it("does not count a slider, which takes no text", () => {
    expect(isTypingTarget(element('<input type="range">'))).toBe(false);
  });
});

describe("focusedControlOwnsKey", () => {
  it("leaves a slider the keys that move it, and no letter", () => {
    const slider = element('<input type="range">');
    const button = element("<button></button>");
    for (const key of ["ArrowLeft", "ArrowUp", "Home", "PageDown"]) {
      expect(focusedControlOwnsKey({ key, target: slider }), key).toBe(true);
      expect(focusedControlOwnsKey({ key, target: button }), key).toBe(false);
    }
    expect(focusedControlOwnsKey({ key: "f", target: slider })).toBe(false);
  });
});
