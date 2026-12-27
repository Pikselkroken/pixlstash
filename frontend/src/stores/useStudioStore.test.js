// useStudioStore.test.js - the debounced re-read a person change asks for.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";

const { getStudioOverview } = vi.hoisted(() => ({
  getStudioOverview: vi.fn().mockResolvedValue({}),
}));
vi.mock("../api/studio", () => ({ getStudioOverview }));

import { useStudioStore } from "./useStudioStore";

beforeEach(() => {
  setActivePinia(createPinia());
  getStudioOverview.mockClear();
  vi.useFakeTimers();
});

afterEach(() => vi.useRealTimers());

describe("useStudioStore.refreshSoon", () => {
  // A face auto-assignment sends two person changes back to back.
  it("reads the overview once for a burst", () => {
    const store = useStudioStore();
    store.refreshSoon();
    store.refreshSoon();
    expect(getStudioOverview).not.toHaveBeenCalled();
    vi.runAllTimers();
    expect(getStudioOverview).toHaveBeenCalledTimes(1);
  });

  it("drops a pending read on a session reset", () => {
    const store = useStudioStore();
    store.refreshSoon();
    store.reset();
    vi.runAllTimers();
    expect(getStudioOverview).not.toHaveBeenCalled();
  });
});
