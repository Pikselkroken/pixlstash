import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import {
  useConfirm,
  registerConfirmHost,
  unregisterConfirmHost,
  activeConfirm,
  resolveConfirm,
} from "./useConfirm";

// Module-level singleton state - reset the host registration between tests so
// the native-fallback and host paths don't leak into each other.
beforeEach(() => {
  unregisterConfirmHost();
  vi.stubGlobal("confirm", vi.fn());
});

afterEach(() => {
  unregisterConfirmHost();
  vi.unstubAllGlobals();
});

describe("useConfirm - native fallback (no host mounted)", () => {
  it("resolves true when window.confirm accepts", async () => {
    window.confirm.mockReturnValue(true);
    const { confirm } = useConfirm();
    await expect(confirm("Delete it?")).resolves.toBe(true);
    expect(window.confirm).toHaveBeenCalledWith("Delete it?");
  });

  it("resolves false when window.confirm cancels", async () => {
    window.confirm.mockReturnValue(false);
    const { confirm } = useConfirm();
    await expect(confirm({ message: "Sure?" })).resolves.toBe(false);
  });
});

describe("useConfirm - host mounted", () => {
  it("does NOT call window.confirm and waits for the host to resolve", async () => {
    registerConfirmHost();
    const { confirm } = useConfirm();
    const pending = confirm({ title: "T", message: "M", danger: true });

    // The request is exposed for the host to render, native confirm untouched.
    expect(window.confirm).not.toHaveBeenCalled();
    expect(activeConfirm.value).toMatchObject({
      options: { title: "T", message: "M", danger: true },
    });

    resolveConfirm(true);
    await expect(pending).resolves.toBe(true);
    expect(activeConfirm.value).toBeNull();
  });

  it("normalizes a bare string into the message", async () => {
    registerConfirmHost();
    const { confirm } = useConfirm();
    const pending = confirm("just a message");
    expect(activeConfirm.value.options.message).toBe("just a message");
    resolveConfirm(false);
    await expect(pending).resolves.toBe(false);
  });

  describe("with choices", () => {
    const choices = [
      { id: "all", label: "All", message: "Every one goes.", danger: true },
      { id: "some", label: "Some", message: "A few go." },
    ];

    it("resolves to the picked id, and false when cancelled", async () => {
      registerConfirmHost();
      const { confirm } = useConfirm();
      const onDontShowAgain = vi.fn();
      const picked = confirm({ choices, onDontShowAgain });
      // The first one stands until another is picked.
      expect(activeConfirm.value.options).toMatchObject({
        choice: "all",
        message: "Every one goes.",
        danger: true,
      });
      resolveConfirm(true, true, "some");
      await expect(picked).resolves.toBe("some");
      expect(onDontShowAgain).toHaveBeenCalledWith("some");

      const cancelled = confirm({ choices });
      resolveConfirm(false, false, "some");
      await expect(cancelled).resolves.toBe(false);
    });

    it("asks about the first one natively while no host is mounted", async () => {
      window.confirm.mockReturnValue(true);
      await expect(useConfirm().confirm({ choices })).resolves.toBe("all");
      expect(window.confirm).toHaveBeenCalledWith("Every one goes.");
    });
  });

  it("unregistering the host cancels a dangling request", async () => {
    registerConfirmHost();
    const { confirm } = useConfirm();
    const pending = confirm("hang?");
    unregisterConfirmHost();
    await expect(pending).resolves.toBe(false);
  });
});
