import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api/skinDetail", () => ({
  getSkinBuild: vi.fn(),
  getSkinDetail: vi.fn(),
  createSkinLayer: vi.fn(),
  createSkinSet: vi.fn(),
  copySkinLayer: vi.fn(),
  deleteSkinLayer: vi.fn(),
  deleteSkinSet: vi.fn(),
  patchSkinLayer: vi.fn(),
  patchSkinSet: vi.fn(),
}));

import { getSkinBuild } from "../api/skinDetail";
import { pollSkinBuild } from "./useSkinDetail";

beforeEach(() => {
  vi.useFakeTimers();
  getSkinBuild.mockReset();
});
afterEach(() => vi.useRealTimers());

describe("pollSkinBuild", () => {
  // A freckle build is polled until it is done: the layer id comes back, and
  // the poll stops (no read after done).
  it("stops on done and returns the layer id", async () => {
    getSkinBuild
      .mockResolvedValueOnce({ status: "running", progress: "Redrawing" })
      .mockResolvedValueOnce({ status: "done", layer_id: 12 });
    const progress = vi.fn();
    const pending = pollSkinBuild(3, "b1", { intervalMs: 1000, onProgress: progress });
    await vi.advanceTimersByTimeAsync(1000);
    const final = await pending;
    expect(final).toEqual({ status: "done", layer_id: 12 });
    expect(getSkinBuild).toHaveBeenCalledTimes(2);
    expect(progress).toHaveBeenCalledWith({ status: "running", progress: "Redrawing" });
  });

  // A failed build says why, in the server's words, and stops polling.
  it("stops on failed and returns the server's message", async () => {
    getSkinBuild.mockResolvedValueOnce({ status: "failed", message: "ComfyUI is not reachable." });
    const final = await pollSkinBuild(3, "b1", { intervalMs: 1000 });
    expect(final.status).toBe("failed");
    expect(final.message).toBe("ComfyUI is not reachable.");
    expect(getSkinBuild).toHaveBeenCalledTimes(1);
  });

  it("stops asking once its signal is aborted", async () => {
    const controller = new AbortController();
    getSkinBuild.mockResolvedValue({ status: "running" });
    const pending = pollSkinBuild(3, "b1", { intervalMs: 1000, signal: controller.signal });
    await vi.advanceTimersByTimeAsync(0);
    controller.abort();
    await vi.advanceTimersByTimeAsync(2000);
    await pending;
    expect(getSkinBuild.mock.calls.length).toBeLessThanOrEqual(2);
  });
});
