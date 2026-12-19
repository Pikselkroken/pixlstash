import { describe, it, expect, beforeEach, vi } from "vitest";

// Pattern for API-module tests: mock the singleton apiClient, assert the module
// builds the right URL and returns the mapped body (never the axios envelope).
vi.mock("../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  apiClient: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

import { apiClient } from "../utils/apiClient";
import {
  fetchStagingStatus,
  IMPORT_ENDPOINTS,
  stageFiles,
} from "./pictureImport";

beforeEach(() => {
  apiClient.get.mockReset();
  apiClient.post.mockReset();
});

describe("api/pictureImport: staging status buckets", () => {
  it("maps every completion bucket, Scrapheap matches included", async () => {
    apiClient.get.mockResolvedValue({
      data: {
        stage: "completed",
        staged: 4,
        total: 4,
        processed: 4,
        task_id: "t-1",
        imported_count: 1,
        duplicate_count: 1,
        scrapheaped_count: 2,
        scrapheaped_picture_ids: [7],
        failed_count: 0,
        cancelled_count: 0,
      },
    });

    const status = await fetchStagingStatus({
      backendUrl: "/be",
      stagingId: "s1",
    });

    expect(apiClient.get).toHaveBeenCalledWith(
      IMPORT_ENDPOINTS.status("/be", "s1"),
      { params: { outcomes_from: 0 } },
    );
    expect(status.importedCount).toBe(1);
    expect(status.duplicateCount).toBe(1);
    expect(status.scrapheapedCount).toBe(2);
    // Per-PICTURE, while the count is per-FILE: two staged copies of one
    // scrapheaped picture name its id once.
    expect(status.scrapheapedPictureIds).toEqual([7]);
    // The buckets are disjoint and sum to the total, so no summary line can
    // overstate what happened.
    expect(
      status.importedCount +
        status.duplicateCount +
        status.scrapheapedCount +
        status.failedCount +
        status.cancelledCount,
    ).toBe(status.total);
  });

  it("defaults the Scrapheap fields when an older backend omits them", async () => {
    apiClient.get.mockResolvedValue({
      data: { stage: "completed", imported_count: 3 },
    });
    const status = await fetchStagingStatus({
      backendUrl: "",
      stagingId: "s2",
    });
    expect(status.scrapheapedCount).toBeNull();
    // An array, never null: the caller iterates it to build the restore offer.
    expect(status.scrapheapedPictureIds).toEqual([]);
  });

  it("ignores a non-array scrapheaped_picture_ids rather than passing it on", async () => {
    apiClient.get.mockResolvedValue({
      data: { stage: "completed", scrapheaped_picture_ids: "7" },
    });
    const status = await fetchStagingStatus({
      backendUrl: "",
      stagingId: "s3",
    });
    expect(status.scrapheapedPictureIds).toEqual([]);
  });

  it("asks only for the outcomes it has not seen, and passes them on (#2512)", async () => {
    const outcomes = [{ key: "k2", outcome: "duplicate", picture_id: 9 }];
    apiClient.get.mockResolvedValue({
      data: { stage: "importing", outcomes },
    });
    const status = await fetchStagingStatus({
      backendUrl: "",
      stagingId: "s4",
      outcomesFrom: 1,
    });
    expect(apiClient.get).toHaveBeenCalledWith(
      IMPORT_ENDPOINTS.status("", "s4"),
      { params: { outcomes_from: 1 } },
    );
    expect(status.outcomes).toEqual(outcomes);
  });
});

describe("api/pictureImport: where each file sat in the drop", () => {
  it("sends one relpath per file, in file order", async () => {
    apiClient.post.mockResolvedValue({ data: { staged: 3 } });
    await stageFiles({
      backendUrl: "/be",
      stagingId: "s1",
      files: [
        new File(["x"], "x.png"),
        new File(["x"], "x.png"),
        new File(["x"], "y.png"),
      ],
      relpaths: ["/a/x.png", "/b/x.png", ""],
    });
    const form = apiClient.post.mock.calls[0][1];
    expect(form.getAll("relpath")).toEqual(["/a/x.png", "/b/x.png", ""]);
    expect(form.getAll("file")).toHaveLength(3);
  });

  it("hands back why the server refused each file", async () => {
    const refused = [{ name: "e.png", key: "k1", reason: "empty" }];
    apiClient.post.mockResolvedValue({
      data: { staged: 0, received: [], skipped: ["e.png"], refused },
    });
    const batch = await stageFiles({
      backendUrl: "/be",
      stagingId: "s1",
      files: [new File([], "e.png")],
      keys: ["k1"],
    });
    expect(batch.refused).toEqual(refused);
  });

  it("sends an empty relpath for each file the caller has no path for", async () => {
    apiClient.post.mockResolvedValue({ data: { staged: 2 } });
    await stageFiles({
      backendUrl: "/be",
      stagingId: "s1",
      files: [new File(["x"], "a.png"), new File(["x"], "b.png")],
    });
    const form = apiClient.post.mock.calls[0][1];
    expect(form.getAll("relpath")).toEqual(["", ""]);
  });
});
