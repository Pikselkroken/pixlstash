import { beforeEach, describe, expect, it, vi } from "vitest";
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

import { useWorkbenchStore } from "./useWorkbenchStore";
import { useProjectStore } from "./useProjectStore";

// A fake server: one bench (set 40), the ids on it.
let bench;
let setId;

beforeEach(() => {
  setActivePinia(createPinia());
  bench = [];
  setId = null;
  getWorkbench.mockReset().mockImplementation(async () => ({
    set_id: setId,
    picture_ids: [...bench],
  }));
  addToWorkbench.mockReset().mockImplementation(async (_scope, ids) => {
    setId = 40;
    bench.push(...ids);
    return { set_id: setId, picture_ids: ids };
  });
  removeFromWorkbench.mockReset().mockImplementation(async (_scope, ids) => {
    bench = bench.filter((id) => !ids.includes(id));
    return { set_id: setId, picture_ids: ids };
  });
  const projects = useProjectStore();
  projects.projectViewMode = "project";
  projects.selectedProjectId = 7;
});

describe("useWorkbenchStore", () => {
  it("adds to the project Media shows, and W again takes them off", async () => {
    const store = useWorkbenchStore();
    expect(await store.toggle([1, 2])).toEqual({ added: [1, 2] });
    expect(addToWorkbench).toHaveBeenCalledWith(7, [1, 2]);
    expect(store.has(1) && store.has(2)).toBe(true);
    expect(store.setId).toBe(40);

    expect(await store.toggle([1, 2])).toEqual({ removed: [1, 2] });
    expect(removeFromWorkbench).toHaveBeenCalledWith(7, [1, 2]);
    expect(store.has(1)).toBe(false);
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

  it("makes the bench's set on first use and only once", async () => {
    const store = useWorkbenchStore();
    await store.refresh();
    expect(store.setId).toBe(null);
    expect(await store.ensureSet()).toBe(40);
    expect(addToWorkbench).toHaveBeenCalledWith(7, []);
    expect(await store.ensureSet()).toBe(40);
    expect(addToWorkbench).toHaveBeenCalledTimes(1);
  });

  it("marks what arrives on its own as new, not what W put there", async () => {
    const store = useWorkbenchStore();
    await store.refresh();
    await store.add([1]);
    expect(store.fresh.size).toBe(0);
    expect(store.news).toBe("");

    bench.push(8, 9); // a scene's takes, filed by the server
    await store.refresh({ from: "Night ferry" });
    expect([...store.fresh]).toEqual([8, 9]);
    expect(store.news).toBe("Night ferry's new takes landed here");

    store.seen(8);
    expect([...store.fresh]).toEqual([9]);
    await store.remove([9]);
    expect(store.fresh.size).toBe(0);
  });

  it("a first read, or another project's bench, brings nothing new", async () => {
    bench = [1, 2];
    const store = useWorkbenchStore();
    await store.refresh();
    expect(store.fresh.size).toBe(0);
    useProjectStore().selectedProjectId = 8;
    bench = [3];
    await store.refresh();
    expect(store.fresh.size).toBe(0);
    expect(store.news).toBe("");
  });

  it("keeps the dock's place on this machine, clamped", async () => {
    window.localStorage.clear();
    const store = useWorkbenchStore();
    expect(store.docked).toBe(false);
    store.docked = true;
    store.dockHeight = 9999;
    await Promise.resolve();
    setActivePinia(createPinia());
    const again = useWorkbenchStore();
    expect(again.docked).toBe(true);
    expect(again.dockHeight).toBe(560);
  });

  it("a project switch during the first read reads the new project's bench", async () => {
    let answer;
    getWorkbench.mockImplementationOnce(
      () => new Promise((resolve) => (answer = resolve)),
    );
    const store = useWorkbenchStore();
    const first = store.refresh();
    bench = [5]; // project 8's
    useProjectStore().selectedProjectId = 8;
    await Promise.resolve();
    answer({ set_id: 40, picture_ids: [1, 2] }); // project 7's, too late
    await first;
    await new Promise((r) => setTimeout(r, 0));
    expect(getWorkbench).toHaveBeenLastCalledWith(8);
    expect(store.pictureIds).toEqual([5]);
  });
});

