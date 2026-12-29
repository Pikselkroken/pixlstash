// The Models sidebar's Run-on picker (#4581): it names the computer training
// runs on, changes it in two clicks, and sends an unconnected Vast.ai row to
// the connect step rather than choosing it.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const { getTrainingComputers, setDefaultComputer } = vi.hoisted(() => ({
  getTrainingComputers: vi.fn(),
  setDefaultComputer: vi.fn(),
}));
vi.mock("../../api/trainingComputers", async (importOriginal) => ({
  ...(await importOriginal()),
  getTrainingComputers,
  setDefaultComputer,
}));

import TrainingComputerSlot from "./TrainingComputerSlot.vue";
import { useTrainingComputerStore } from "../../stores/useTrainingComputerStore";

function listing(over = {}) {
  return {
    default: "this",
    this: { gpu_name: "RTX 3060", vram_mb: 12288 },
    vast: {
      connected: true,
      balance_usd: 18.4,
      countries: ["DE"],
      preference: "balanced",
      limit_usd: 5,
    },
    ...over,
  };
}

function mountSlot() {
  return mount(TrainingComputerSlot, {
    global: {
      stubs: {
        "v-icon": true,
        "v-menu": {
          template: "<div><slot name='activator' :props='{}' /><slot /></div>",
        },
      },
    },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  getTrainingComputers.mockReset();
  setDefaultComputer.mockReset();
});

describe("TrainingComputerSlot", () => {
  it("names this computer and its card", async () => {
    getTrainingComputers.mockResolvedValue(listing());
    const wrapper = mountSlot();
    await flushPromises();
    expect(wrapper.find("[data-testid='models-computer-slot']").text()).toContain(
      "Run on This computer",
    );
    expect(wrapper.find("[data-testid='models-computer-this']").text()).toContain(
      "RTX 3060 · 12 GB",
    );
    expect(
      wrapper.find("[data-testid='models-computer-this']").attributes("aria-checked"),
    ).toBe("true");
  });

  it("chooses a connected Vast.ai and shows its credit and limit", async () => {
    getTrainingComputers.mockResolvedValue(listing());
    setDefaultComputer.mockResolvedValue(listing({ default: "vastai" }));
    const wrapper = mountSlot();
    await flushPromises();
    expect(wrapper.find("[data-testid='models-computer-vast-line']").text()).toBe(
      "$18.40 credit · limit $5.00 a run",
    );
    expect(wrapper.text()).not.toContain("commission");
    await wrapper.find("[data-testid='models-computer-vast']").trigger("click");
    await flushPromises();
    expect(setDefaultComputer).toHaveBeenCalledWith("vastai");
    expect(wrapper.find("[data-testid='models-computer-slot']").text()).toContain(
      "Run on Vast.ai",
    );
  });

  it("leaves the limit out of the Vast.ai line when it is unknown", async () => {
    getTrainingComputers.mockResolvedValue(
      listing({ vast: { connected: true, balance_usd: 18.4, countries: ["DE"] } }),
    );
    const wrapper = mountSlot();
    await flushPromises();
    expect(wrapper.find("[data-testid='models-computer-vast-line']").text()).toBe(
      "$18.40 credit",
    );
  });

  it("sends an unconnected Vast.ai row to the connect step, with the disclosure", async () => {
    getTrainingComputers.mockResolvedValue(
      listing({ vast: { connected: false, limit_usd: 5, countries: [] } }),
    );
    const wrapper = mountSlot();
    await flushPromises();
    expect(wrapper.find("[data-testid='models-computer-vast-line']").text()).toBe(
      "Rent a GPU by the hour",
    );
    expect(wrapper.text()).toContain(
      "PixlStash gets a commission if you sign up through its link.",
    );
    await wrapper.find("[data-testid='models-computer-vast']").trigger("click");
    await flushPromises();
    expect(setDefaultComputer).not.toHaveBeenCalled();
    expect(useTrainingComputerStore().vastDialogOpen).toBe(true);
  });

  it("opens Vast.ai settings from its own row", async () => {
    getTrainingComputers.mockResolvedValue(listing());
    const wrapper = mountSlot();
    await flushPromises();
    await wrapper.find("[data-testid='models-computer-vast-settings']").trigger("click");
    expect(useTrainingComputerStore().vastDialogOpen).toBe(true);
  });
});
