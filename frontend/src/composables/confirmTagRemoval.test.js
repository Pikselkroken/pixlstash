import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { confirmTagRemoval, LARGE_REMOVAL } from "./confirmTagRemoval";
import {
  activeConfirm,
  registerConfirmHost,
  resolveConfirm,
  unregisterConfirmHost,
} from "./useConfirm";

beforeEach(() => {
  window.localStorage.clear();
  registerConfirmHost();
});
afterEach(() => unregisterConfirmHost());

describe("confirmTagRemoval", () => {
  it("goes ahead without asking up to the threshold", async () => {
    await expect(
      confirmTagRemoval([{ label: "output", count: LARGE_REMOVAL }]),
    ).resolves.toBe(true);
    expect(activeConfirm.value).toBeNull();
  });

  it("names the real count and the locked pictures past it", async () => {
    const asked = confirmTagRemoval([
      { label: "output", count: 40000, locked: 38 },
    ]);
    const { options } = activeConfirm.value;
    expect(options.title).toBe(
      `Remove “output” from ${(40000).toLocaleString()} pictures?`,
    );
    expect(options.confirmLabel).toBe(`Remove from ${(39962).toLocaleString()}`);
    expect(options.message).toContain("38 are in a locked set");
    expect(options.danger).toBe(true);
    resolveConfirm(false);
    await expect(asked).resolves.toBe(false);
  });

  it("asks once for several tags", async () => {
    const asked = confirmTagRemoval([
      { label: "a", count: 600 },
      { label: "b", count: 900 },
    ]);
    expect(activeConfirm.value.options.title).toBe(
      `Remove 2 tags from up to ${(900).toLocaleString()} pictures?`,
    );
    resolveConfirm(true);
    await expect(asked).resolves.toBe(true);
  });

  it("stops asking once confirmed with don't-ask-again", async () => {
    const first = confirmTagRemoval([{ label: "output", count: 1000 }]);
    resolveConfirm(true, true);
    await expect(first).resolves.toBe(true);
    await expect(
      confirmTagRemoval([{ label: "output", count: 1000 }]),
    ).resolves.toBe(true);
    expect(activeConfirm.value).toBeNull();
  });
});
