// Settings › Training's "Where training runs" (#4581): the sidebar slot's
// choice, here too. Vast.ai unconnected opens its connect step instead.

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

import TrainingComputerSection from "./TrainingComputerSection.vue";
import { useTrainingComputerStore } from "../../stores/useTrainingComputerStore";

function listing(connected, current = "this") {
  return {
    default: current,
    this: { gpu_name: "RTX 4090", vram_mb: 24564 },
    vast: { connected, balance_usd: 18.4, limit_usd: 5, countries: ["DE"] },
    huggingface: { connected: false },
  };
}

async function pickVast(wrapper) {
  const vast = wrapper
    .findAll('[data-testid="training-computer"] [role="radio"]')
    .find((b) => b.text() === "Vast.ai");
  await vast.trigger("click");
  await flushPromises();
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

describe("TrainingComputerSection", () => {
  it("names this computer's card and switches to a connected Vast.ai", async () => {
    getTrainingComputers.mockResolvedValue(listing(true));
    setDefaultComputer.mockResolvedValue(listing(true, "vastai"));
    const wrapper = mount(TrainingComputerSection);
    await flushPromises();
    expect(wrapper.find('[data-testid="training-computer-status"]').text()).toBe(
      "RTX 4090 · 24 GB",
    );
    await pickVast(wrapper);
    expect(setDefaultComputer).toHaveBeenCalledWith("vastai");
    expect(wrapper.find('[data-testid="training-computer-status"]').text()).toBe(
      "Vast.ai · $18.40 credit · limit $5.00 a run",
    );
  });

  it("opens Vast.ai's connect step rather than choosing it unconnected", async () => {
    getTrainingComputers.mockResolvedValue(listing(false));
    const wrapper = mount(TrainingComputerSection);
    await flushPromises();
    await pickVast(wrapper);
    expect(setDefaultComputer).not.toHaveBeenCalled();
    expect(useTrainingComputerStore().vastDialogOpen).toBe(true);
  });
});
