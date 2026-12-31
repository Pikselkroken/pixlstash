// The Random sort is saved as its seed, so the order is the same after a
// restart (#3822). The stored `sort` never reads "RANDOM": an older build, or
// an older backend, would reject it.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { nextTick } from "vue";
import { setActivePinia, createPinia } from "pinia";

vi.mock("../api/config", () => ({
  getUserConfig: vi.fn(),
  patchUserConfig: vi.fn(async () => ({})),
}));

vi.mock("../utils/apiClient", () => ({
  isReadOnly: { value: false },
  onSessionReset: () => () => {},
}));

import { getUserConfig, patchUserConfig } from "../api/config";
import { useAppConfig } from "./useAppConfig";
import { useSortStore } from "../stores/useSortStore";

// Answered, so the telemetry prompt stays out of the way.
const BASE = { telemetry_consent_prompted: true };

beforeEach(() => {
  window.history.replaceState(null, "", "/");
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

async function start(cfg) {
  getUserConfig.mockResolvedValue({ ...BASE, ...cfg });
  await useAppConfig({}).fetchConfig();
  await nextTick();
  return useSortStore();
}

// What the server would hold after every patch sent so far.
function saved() {
  return Object.assign({}, ...patchUserConfig.mock.calls.map(([patch]) => patch));
}

describe("the Random sort and the saved config", () => {
  it("comes back in the same order after a restart", async () => {
    const sortStore = await start({ sort: "DATE", random_sort_seed: 4242 });
    expect(sortStore.selectedSort).toBe("RANDOM");
    expect(sortStore.randomSeed).toBe(4242);
    expect(saved()).not.toHaveProperty("random_sort_seed");
  });

  it("comes back with the last other sort when Random was off", async () => {
    const sortStore = await start({ sort: "NAME", random_sort_seed: null });
    expect(sortStore.selectedSort).toBe("NAME");
  });

  it("saves each new seed, and never Random as the sort", async () => {
    const sortStore = await start({ sort: "DATE", random_sort_seed: null });

    sortStore.selectedSort = "RANDOM";
    await nextTick();
    expect(saved().random_sort_seed).toBe(sortStore.randomSeed);

    vi.spyOn(Math, "random").mockReturnValueOnce(0.5);
    sortStore.reshuffleRandom();
    await nextTick();
    expect(saved().random_sort_seed).toBe(2 ** 30);
    expect(saved()).not.toHaveProperty("sort");

    sortStore.selectedSort = "NAME";
    await nextTick();
    expect(saved()).toMatchObject({ sort: "NAME", random_sort_seed: null });
  });

  it("clears the seed when Random is left before its save is answered", async () => {
    const sortStore = await start({ sort: "DATE", random_sort_seed: null });
    patchUserConfig.mockReturnValueOnce(new Promise(() => {}));
    sortStore.selectedSort = "RANDOM";
    await nextTick();
    sortStore.selectedSort = "DATE";
    await nextTick();
    expect(saved().random_sort_seed).toBeNull();
  });

  it("sends the seed again after a save that failed", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const sortStore = await start({ sort: "DATE", random_sort_seed: null });
    patchUserConfig.mockRejectedValueOnce(new Error("offline"));
    sortStore.selectedSort = "RANDOM";
    await nextTick();
    await nextTick();
    patchUserConfig.mockClear();
    sortStore.selectedDescending = !sortStore.selectedDescending;
    await nextTick();
    expect(saved().random_sort_seed).toBe(sortStore.randomSeed);
  });

  it("the detached Lightbox window keeps the main window's seed, and saves none", async () => {
    // Display 2 (#3886): its `?listing=` set the sort before the config loads.
    window.history.replaceState(null, "", "/?window=lightbox&pair=p");
    const sortStore = useSortStore();
    sortStore.selectedSort = "RANDOM";
    sortStore.randomSeed = 4242;
    await start({ sort: "DATE", descending: false, random_sort_seed: 77 });
    expect(sortStore.selectedSort).toBe("RANDOM");
    expect(sortStore.randomSeed).toBe(4242);
    expect(sortStore.selectedDescending).toBe(true);

    sortStore.reshuffleRandom();
    sortStore.selectedSort = "NAME";
    await nextTick();
    for (const key of ["sort", "random_sort_seed", "descending"]) {
      expect(saved()).not.toHaveProperty(key);
    }
  });
});
