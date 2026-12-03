// The Workbench docked under the Studio: its tiles, the "new" dot on what
// arrived on its own, taking off, and the Lightbox over the bench's set.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const api = vi.hoisted(() => ({
  getWorkbench: vi.fn(),
  addToWorkbench: vi.fn(),
  removeFromWorkbench: vi.fn(),
}));
vi.mock("../../api/studio", () => api);
vi.mock("../../api/pictures", () => ({
  pictureThumbnailUrl: (id) => `/thumb/${id}.webp`,
}));

import { useProjectStore } from "../../stores/useProjectStore";
import { useWorkbenchStore } from "../../stores/useWorkbenchStore";
import StudioWorkbenchDock from "./StudioWorkbenchDock.vue";

enableAutoUnmount(afterEach);

let bench;
let router;

beforeEach(() => {
  setActivePinia(createPinia());
  window.localStorage.clear();
  bench = [1, 2, 3];
  api.getWorkbench.mockReset().mockImplementation(async () => ({
    set_id: 40,
    picture_ids: [...bench],
  }));
  api.removeFromWorkbench.mockReset().mockImplementation(async (_scope, ids) => {
    bench = bench.filter((id) => !ids.includes(id));
    return { set_id: 40, picture_ids: ids };
  });
  const projects = useProjectStore();
  projects.projectViewMode = "project";
  projects.selectedProjectId = 7;
});

async function mountDock() {
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/studio", component: { template: "<div />" } },
      { path: "/project/:projectId/set/:id", name: "project-set", component: { template: "<div />" } },
      { path: "/set/:id", name: "set", component: { template: "<div />" } },
    ],
  });
  await router.push("/studio?project=7&section=scenes");
  await router.isReady();
  const wrapper = mount(StudioWorkbenchDock, {
    global: {
      plugins: [router],
      stubs: { Tooltip: true, PicturePicker: true },
    },
  });
  await flushPromises();
  return wrapper;
}

const tile = (wrapper, id) => wrapper.find(`[data-testid="workbench-dock-${id}"]`);

describe("the Workbench dock", () => {
  it("shows the bench's pictures, new arrivals dotted until looked at", async () => {
    const wrapper = await mountDock();
    expect(wrapper.findAll("[role=option]").map((t) => t.attributes("data-testid"))).toEqual([
      "workbench-dock-1",
      "workbench-dock-2",
      "workbench-dock-3",
    ]);
    expect(wrapper.find("[data-testid^=workbench-dock-new-]").exists()).toBe(false);

    bench.push(9);
    await useWorkbenchStore().refresh({ from: "Night ferry" });
    await flushPromises();
    expect(wrapper.find("[data-testid=workbench-dock-new-9]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=workbench-dock-news]").text()).toBe(
      "· Night ferry's new take landed here",
    );

    await tile(wrapper, 9).trigger("click");
    expect(wrapper.find("[data-testid=workbench-dock-new-9]").exists()).toBe(false);
    expect(tile(wrapper, 9).attributes("aria-selected")).toBe("true");
  });

  it("× takes one off; W takes off the selection it is in", async () => {
    const wrapper = await mountDock();
    await wrapper.find("[data-testid=workbench-dock-off-2]").trigger("click");
    await flushPromises();
    expect(api.removeFromWorkbench).toHaveBeenLastCalledWith(7, [2]);
    expect(tile(wrapper, 2).exists()).toBe(false);

    await tile(wrapper, 1).trigger("click");
    await tile(wrapper, 3).trigger("click", { ctrlKey: true });
    await tile(wrapper, 3).trigger("keydown", { key: "w" });
    await flushPromises();
    expect(api.removeFromWorkbench).toHaveBeenLastCalledWith(7, [1, 3]);
    expect(wrapper.findAll("[role=option]")).toHaveLength(0);
  });

  it("a double-click opens the Lightbox over the bench's set, back to the Studio", async () => {
    const wrapper = await mountDock();
    await tile(wrapper, 2).trigger("dblclick");
    await flushPromises();
    const at = router.currentRoute.value;
    expect(at.name).toBe("project-set");
    expect(at.params).toEqual({ projectId: "7", id: "40" });
    expect(at.query).toEqual({ overlay: "2", from: "/studio?project=7&section=scenes" });
  });

  it("closes from its own bar", async () => {
    const store = useWorkbenchStore();
    store.docked = true;
    const wrapper = await mountDock();
    await wrapper.find("[data-testid=workbench-dock-close]").trigger("click");
    expect(store.docked).toBe(false);
  });
});
