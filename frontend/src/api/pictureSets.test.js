import { describe, it, expect, beforeEach, vi } from "vitest";

vi.mock("../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  apiClient: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  operationBatchHeaders: () => undefined,
}));

import { apiClient } from "../utils/apiClient";
import {
  listPictureSets,
  createPictureSet,
  patchPictureSet,
  deletePictureSet,
  getPictureSetMembership,
  bulkAddPicturesToSet,
  removePictureFromSet,
  getLockedMembers,
} from "./pictureSets";

beforeEach(() => {
  apiClient.get.mockReset();
  apiClient.post.mockReset();
  apiClient.patch.mockReset();
  apiClient.delete.mockReset();
});

describe("api/pictureSets", () => {
  // One call, so the server records one operation and the user gets one Undo.
  it("bulkAddPicturesToSet POSTs every id in one request", async () => {
    apiClient.post.mockResolvedValue({ data: { added: 3 } });
    await bulkAddPicturesToSet(7, [1, 2, 3]);
    expect(apiClient.post).toHaveBeenCalledTimes(1);
    expect(apiClient.post).toHaveBeenCalledWith("/picture_sets/7/members", {
      picture_ids: [1, 2, 3],
    });
  });

  it("listPictureSets GETs /picture_sets with no config by default", async () => {
    apiClient.get.mockResolvedValue({ data: [{ id: 1 }] });
    const result = await listPictureSets();
    expect(apiClient.get).toHaveBeenCalledWith("/picture_sets", undefined);
    expect(result).toEqual([{ id: 1 }]);
  });

  it("listPictureSets requests the picture_sets route", async () => {
    apiClient.get.mockResolvedValue({ data: [] });
    await listPictureSets();
    expect(apiClient.get).toHaveBeenCalledWith(
      "/picture_sets",
      undefined,
    );
  });

  // The internal reference sets come back from the server; filtering them is
  // the caller's decision, not this module's.
  it("listPictureSets returns reference sets unfiltered", async () => {
    apiClient.get.mockResolvedValue({
      data: [{ reference_character: 3 }, { name: "Holiday" }],
    });
    expect(await listPictureSets()).toHaveLength(2);
  });

  it("createPictureSet POSTs the set body", async () => {
    apiClient.post.mockResolvedValue({ data: { id: 5 } });
    const result = await createPictureSet({ name: "Trip" });
    expect(apiClient.post).toHaveBeenCalledWith("/picture_sets", {
      name: "Trip",
    });
    expect(result).toEqual({ id: 5 });
  });

  it("patchPictureSet addresses the set by id", async () => {
    apiClient.patch.mockResolvedValue({ data: {} });
    await patchPictureSet(5, { name: "Trip 2" });
    expect(apiClient.patch).toHaveBeenCalledWith("/picture_sets/5", {
      name: "Trip 2",
    });
  });

  it("deletePictureSet DELETEs the set", async () => {
    apiClient.delete.mockResolvedValue({ data: {} });
    await deletePictureSet(5);
    expect(apiClient.delete).toHaveBeenCalledWith("/picture_sets/5");
  });

  it("getPictureSetMembership defaults include_deleted to false", async () => {
    apiClient.post.mockResolvedValue({ data: {} });
    await getPictureSetMembership([1, 2]);
    expect(apiClient.post).toHaveBeenCalledWith("/picture_sets/membership", {
      picture_ids: [1, 2],
      include_deleted: false,
    });
  });

  it("getPictureSetMembership forwards include_deleted when asked", async () => {
    apiClient.post.mockResolvedValue({ data: {} });
    await getPictureSetMembership([1], { includeDeleted: true });
    expect(apiClient.post).toHaveBeenCalledWith("/picture_sets/membership", {
      picture_ids: [1],
      include_deleted: true,
    });
  });

  // Removal is per-picture, so it addresses one picture at a time.
  it("removePictureFromSet addresses one picture within one set", async () => {
    apiClient.delete.mockResolvedValue({ data: {} });
    await removePictureFromSet(5, 42);
    expect(apiClient.delete).toHaveBeenCalledWith(
      "/picture_sets/5/members/42",
      undefined,
    );
  });

  it("removePictureFromSet takes a picture that had already left as removed", async () => {
    apiClient.delete.mockRejectedValueOnce({ response: { status: 404 } });
    await expect(removePictureFromSet(5, 42)).resolves.toBeNull();

    const refused = { response: { status: 423 } };
    apiClient.delete.mockRejectedValueOnce(refused);
    await expect(removePictureFromSet(5, 42)).rejects.toBe(refused);
  });

  it("getLockedMembers GETs the locked-members route", async () => {
    apiClient.get.mockResolvedValue({ data: { sets: [] } });
    const result = await getLockedMembers();
    expect(apiClient.get).toHaveBeenCalledWith("/picture_sets/locked-members");
    expect(result).toEqual({ sets: [] });
  });
});
