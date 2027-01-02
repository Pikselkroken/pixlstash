import { describe, it, expect, beforeEach, vi } from "vitest";

vi.mock("../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  apiClient: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

import { apiClient } from "../utils/apiClient";
import {
  discardLibrary,
  downgradeActiveLibrary,
  setActiveLibrary,
} from "./libraries";

beforeEach(() => {
  apiClient.post.mockReset();
  apiClient.post.mockResolvedValue({ data: { ok: true } });
});

// Each of these answers only when the server has closed one library and opened,
// backed up or cleared another. Given up on early, the app reports a failure
// for work that then succeeds.
describe("api/libraries calls that can outlast the default timeout", () => {
  it.each([
    [
      "setActiveLibrary",
      () => setActiveLibrary("u-1"),
      "/libraries/active",
      { uuid: "u-1" },
    ],
    [
      "downgradeActiveLibrary",
      () => downgradeActiveLibrary(),
      "/libraries/active/downgrade",
      undefined,
    ],
    [
      "discardLibrary",
      () => discardLibrary("u-1"),
      "/libraries/u-1/discard",
      undefined,
    ],
  ])("%s waits for the answer", async (_name, call, url, body) => {
    expect(await call()).toEqual({ ok: true });
    expect(apiClient.post).toHaveBeenCalledWith(url, body, { timeout: 0 });
  });
});
