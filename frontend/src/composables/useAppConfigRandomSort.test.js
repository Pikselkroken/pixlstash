// The Random sort is kept for the session only (#3822). Saving it would make
// an older build, or an older backend, reject the stored sort.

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
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

describe("the Random sort and the saved config", () => {
  it("never saves Random, and still saves the next real sort", async () => {
    getUserConfig.mockResolvedValue({ ...BASE, sort: "DATE" });
    await useAppConfig({}).fetchConfig();
    const sortStore = useSortStore();

    sortStore.selectedSort = "RANDOM";
    sortStore.selectedDescending = false;
    await nextTick();
    await nextTick();
    expect(patchUserConfig).toHaveBeenCalled();
    for (const [patch] of patchUserConfig.mock.calls) {
      expect(patch).not.toHaveProperty("sort");
    }

    patchUserConfig.mockClear();
    sortStore.selectedSort = "NAME";
    await nextTick();
    await nextTick();
    expect(patchUserConfig.mock.calls.at(-1)[0].sort).toBe("NAME");
  });
});
