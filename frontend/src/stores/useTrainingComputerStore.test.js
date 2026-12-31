// Where training runs: one read at a time, and every caller gets its answer.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";

const { getTrainingComputers } = vi.hoisted(() => ({
  getTrainingComputers: vi.fn(),
}));
vi.mock("../api/trainingComputers", async (importOriginal) => ({
  ...(await importOriginal()),
  getTrainingComputers,
}));

import { useTrainingComputerStore } from "./useTrainingComputerStore";

beforeEach(() => {
  setActivePinia(createPinia());
  getTrainingComputers.mockReset();
});

describe("useTrainingComputerStore", () => {
  it("lets a second caller wait for the read already under way", async () => {
    let answer;
    getTrainingComputers.mockReturnValueOnce(new Promise((r) => (answer = r)));
    const store = useTrainingComputerStore();
    const first = store.load();
    let waited = true;
    const second = store.load().then(() => (waited = false));
    await new Promise((resolve) => setTimeout(resolve, 0));
    // Still waiting: the second caller is not answered before the listing is.
    expect(waited).toBe(true);
    answer({ default: "this", this: {}, vast: {} });
    await second;
    expect(store.listing).toEqual({ default: "this", this: {}, vast: {} });
    await first;
    expect(getTrainingComputers).toHaveBeenCalledTimes(1);
  });
});
