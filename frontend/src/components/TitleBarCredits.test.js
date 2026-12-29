// The credits left on Comfy Cloud, in the title bar once it is connected.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { nextTick, reactive } from "vue";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});
const getComfyCloudCredits = vi.hoisted(() => vi.fn());
vi.mock("../api/comfyui", () => ({ getComfyCloudCredits }));
const state = vi.hoisted(() => ({}));
vi.mock("../stores/useTasksStore", () => ({ useTasksStore: () => state.tasks }));
vi.mock("../stores/useFilterStore", () => ({ useFilterStore: () => state.filter }));

import TitleBarCredits from "./TitleBarCredits.vue";
import { COMFY_CLOUD_BILLING_URL } from "../utils/comfyCloud";

async function show(answer, props = {}) {
  getComfyCloudCredits.mockResolvedValue(answer);
  const wrapper = mount(TitleBarCredits, { props });
  await flushPromises();
  return wrapper;
}
const link = (wrapper) => wrapper.find('[data-testid="titlebar-credits"]');

beforeEach(() => {
  setActivePinia(createPinia());
  getComfyCloudCredits.mockReset();
  state.tasks = reactive({ comfyuiRuns: [] });
  state.filter = reactive({ comfyuiUrl: "" });
});

describe("Comfy Cloud credits", () => {
  it("shows nothing while Comfy Cloud is not connected", async () => {
    const wrapper = await show({ connected: false, credits: null });
    expect(link(wrapper).exists()).toBe(false);
  });

  it("shows what is left, and opens the account", async () => {
    const wrapper = await show({ connected: true, credits: 12345 });
    expect(link(wrapper).text()).toContain("12,345");
    expect(link(wrapper).attributes("href")).toBe(COMFY_CLOUD_BILLING_URL);
    expect(link(wrapper).attributes("aria-label")).toContain("12,345 Comfy Cloud credits left");
    await wrapper.setProps({ compact: true });
    expect(link(wrapper).text()).toContain("12.3K");
  });

  it("warns at none left, and never shows an unknown number as 0", async () => {
    const empty = await show({ connected: true, credits: 0 });
    expect(link(empty).classes()).toContain("tcc--none");
    const unknown = await show({ connected: true, credits: null });
    expect(link(unknown).text()).toContain("–");
    expect(link(unknown).classes()).not.toContain("tcc--none");
  });

  it("reads again when the connection changes and when a run ends", async () => {
    await show({ connected: true, credits: 5 });
    state.filter.comfyuiUrl = "https://cloud.comfy.org/";
    await nextTick();
    expect(getComfyCloudCredits).toHaveBeenCalledTimes(2);
    await flushPromises();
    state.tasks.comfyuiRuns = [{ run_id: "run-1" }];
    await nextTick();
    expect(getComfyCloudCredits).toHaveBeenCalledTimes(2);
    // One ended and another began between two polls.
    state.tasks.comfyuiRuns = [{ run_id: "run-2" }];
    await nextTick();
    expect(getComfyCloudCredits).toHaveBeenCalledTimes(3);
    await flushPromises();
    state.tasks.comfyuiRuns = [];
    await nextTick();
    expect(getComfyCloudCredits).toHaveBeenCalledTimes(4);
  });
});
