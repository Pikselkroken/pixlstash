import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";

const { getWorkbench, addToWorkbench, removeFromWorkbench } = vi.hoisted(() => ({
  getWorkbench: vi.fn(),
  addToWorkbench: vi.fn(),
  removeFromWorkbench: vi.fn(),
}));
vi.mock("../api/studio", () => ({
  getWorkbench,
  addToWorkbench,
  removeFromWorkbench,
}));

import { DRAIN_MS, useWorkbenchStore } from "./useWorkbenchStore";
import { useProjectStore } from "./useProjectStore";

// A fake server: one bench, the ids on it.
let bench;
const row = (id) => ({ picture_id: id, project_id: 7, added_at: "2026-12-03" });

beforeEach(() => {
  setActivePinia(createPinia());
  bench = [];
  getWorkbench.mockReset().mockImplementation(async () => ({
    items: bench.map(row),
  }));
  addToWorkbench.mockReset().mockImplementation(async (_scope, ids) => {
    bench.push(...ids);
    return { picture_ids: ids };
  });
  removeFromWorkbench.mockReset().mockImplementation(async (_scope, ids) => {
    bench = bench.filter((id) => !ids.includes(id));
    return { picture_ids: ids };
  });
  const projects = useProjectStore();
  projects.projectViewMode = "project";
  projects.selectedProjectId = 7;
});

afterEach(() => vi.useRealTimers());

describe("useWorkbenchStore", () => {
  it("adds to the project Media shows, and W again takes them off", async () => {
    const store = useWorkbenchStore();
    expect(await store.toggle([1, 2])).toEqual({ added: [1, 2] });
    expect(addToWorkbench).toHaveBeenCalledWith(7, [1, 2]);
    expect(store.has(1) && store.has(2)).toBe(true);
    expect(store.landing).toEqual([1, 2]);

    expect(await store.toggle([1, 2])).toEqual({ removed: [1, 2] });
    expect(removeFromWorkbench).toHaveBeenCalledWith(7, [1, 2]);
    expect(store.has(1)).toBe(false);
    expect(store.leaving).toEqual([1, 2]);
  });

  it("a second W before the first answer takes off what the first put on", async () => {
    const store = useWorkbenchStore();
    const first = store.toggle([5]);
    const second = store.toggle([5]);
    expect(await first).toEqual({ added: [5] });
    expect(await second).toEqual({ removed: [5] });
    expect(store.has(5)).toBe(false);
  });

  it("puts on only the ones not there when some are", async () => {
    const store = useWorkbenchStore();
    await store.add([1]);
    expect(await store.toggle([1, 2])).toEqual({ added: [2] });
    expect(addToWorkbench).toHaveBeenLastCalledWith(7, [2]);
  });

  it("with any project chosen, adds to no project's bench", async () => {
    const projects = useProjectStore();
    projects.projectViewMode = "global";
    projects.selectedProjectId = null;
    const store = useWorkbenchStore();
    await store.add([3]);
    expect(addToWorkbench).toHaveBeenCalledWith("any", [3]);
  });

  it("sinks the tray after the drain, but not while pinned or held", async () => {
    vi.useFakeTimers();
    const store = useWorkbenchStore();
    await store.add([1]);
    expect(store.trayOpen).toBe(true);
    vi.advanceTimersByTime(DRAIN_MS - 1);
    expect(store.trayOpen).toBe(true);
    vi.advanceTimersByTime(1);
    expect(store.trayOpen).toBe(false);

    await store.add([2]);
    store.holdTray(true);
    vi.advanceTimersByTime(DRAIN_MS * 2);
    expect(store.trayOpen).toBe(true);
    // Leaving starts the drain again from full.
    store.holdTray(false);
    vi.advanceTimersByTime(DRAIN_MS);
    expect(store.trayOpen).toBe(false);

    await store.add([3]);
    store.togglePin();
    vi.advanceTimersByTime(DRAIN_MS * 2);
    expect(store.trayOpen).toBe(true);
    store.closeTray();
    expect(store.trayOpen).toBe(false);
    expect(store.trayPinned).toBe(false);
  });

  it("clears the bench without raising the tray", async () => {
    const store = useWorkbenchStore();
    await store.add([1, 2], { tray: false });
    await store.clear();
    expect(removeFromWorkbench).toHaveBeenCalledWith(7, [1, 2]);
    expect(store.pictureIds).toEqual([]);
    expect(store.trayOpen).toBe(false);
  });
});
