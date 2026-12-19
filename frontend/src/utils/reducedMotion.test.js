import { afterEach, describe, expect, it, vi } from "vitest";

describe("reducedMotion", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    document.documentElement.removeAttribute("data-reduced-motion");
  });

  async function load(systemReduces) {
    let change;
    vi.stubGlobal("matchMedia", () => ({
      matches: systemReduces,
      addEventListener: (_, listener) => (change = listener),
    }));
    vi.resetModules();
    const module = await import("./reducedMotion.js");
    return { ...module, change: (matches) => change({ matches }) };
  }

  it("is on when either the system or the setting asks for it", async () => {
    const motion = await load(false);
    expect(motion.reducedMotion.value).toBe(false);
    motion.applyReducedMotionSetting(true);
    expect(motion.reducedMotion.value).toBe(true);
    expect(
      document.documentElement.hasAttribute("data-reduced-motion"),
    ).toBe(true);
    motion.applyReducedMotionSetting(false);
    expect(motion.reducedMotion.value).toBe(false);
    expect(
      document.documentElement.hasAttribute("data-reduced-motion"),
    ).toBe(false);
    motion.change(true);
    expect(motion.reducedMotion.value).toBe(true);
  });

  it("cannot be turned off against the system", async () => {
    const motion = await load(true);
    motion.applyReducedMotionSetting(false);
    expect(motion.reducedMotion.value).toBe(true);
  });
});
