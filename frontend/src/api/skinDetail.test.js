import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  apiClient: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

import { apiClient } from "../utils/apiClient";
import {
  copySkinLayer,
  deleteSkinSet,
  getSkinDetailVersions,
  previewSkinDetail,
  patchSkinSet,
  createSkinSet,
} from "./skinDetail";

beforeEach(() => {
  for (const fn of Object.values(apiClient)) fn.mockReset();
});

describe("api/skinDetail", () => {
  // Route 8: the copy takes the set's reference with replace_in_set.
  it("copySkinLayer sends replace_in_set for a copy that replaces one set's reference", async () => {
    apiClient.post.mockResolvedValue({ data: { id: 9 } });
    await copySkinLayer(3, 7, { replaceInSet: 1 });
    expect(apiClient.post).toHaveBeenCalledWith(
      "/characters/3/skin-detail/layers/7/copy",
      { replace_in_set: 1 },
    );
  });

  // Route 4: delete_layers is sent as the string the query expects, and only
  // true when the caller asked for it.
  it("deleteSkinSet sends delete_layers=false by default", async () => {
    apiClient.delete.mockResolvedValue({ data: {} });
    await deleteSkinSet(3, 1);
    expect(apiClient.delete).toHaveBeenCalledWith(
      "/characters/3/skin-detail/sets/1",
      { params: { delete_layers: "false" } },
    );
  });

  it("deleteSkinSet sends delete_layers=true when asked", async () => {
    apiClient.delete.mockResolvedValue({ data: {} });
    await deleteSkinSet(3, 1, { deleteLayers: true });
    expect(apiClient.delete.mock.calls[0][1]).toEqual({
      params: { delete_layers: "true" },
    });
  });

  it("patchSkinSet passes the strengths list through unchanged", async () => {
    apiClient.patch.mockResolvedValue({ data: { id: 1 } });
    const layers = [{ layer_id: 7, strength: 0.4 }];
    await patchSkinSet(3, 1, { layers });
    expect(apiClient.patch).toHaveBeenCalledWith("/characters/3/skin-detail/sets/1", { layers });
  });

  it("createSkinSet posts copy_of for a copy", async () => {
    apiClient.post.mockResolvedValue({ data: { id: 2 } });
    await createSkinSet(3, { name: "Close-up", colour: 1, copy_of: 1 });
    expect(apiClient.post).toHaveBeenCalledWith("/characters/3/skin-detail/sets", {
      name: "Close-up",
      colour: 1,
      copy_of: 1,
    });
  });

  // Route 10: the preview is a Blob, with the counts from the headers. The
  // people map is sent as given.
  it("previewSkinDetail returns the blob and header counts, and posts the people map", async () => {
    const blob = new Blob(["jpeg"], { type: "image/jpeg" });
    apiClient.post.mockResolvedValue({
      data: blob,
      headers: {
        "x-skin-detail-drawn": "2",
        "x-skin-detail-skipped": "1",
        "x-skin-detail-applied": "7,12",
      },
    });
    const people = { 3: { set_id: 1, strengths: { 7: 0.5 } } };
    const answer = await previewSkinDetail(42, people);
    expect(apiClient.post).toHaveBeenCalledWith(
      "/pictures/42/skin-detail/preview",
      { people },
      { responseType: "blob" },
    );
    expect(answer).toEqual({ blob, drawn: 2, skipped: 1, applied: [7, 12] });
  });

  // No layer on the picture yet: the header is empty, and so is the list.
  it("previewSkinDetail reads an empty applied header as no layers", async () => {
    apiClient.post.mockResolvedValue({
      data: new Blob(["jpeg"]),
      headers: { "x-skin-detail-applied": "" },
    });
    expect((await previewSkinDetail(42, {})).applied).toEqual([]);
  });

  it("getSkinDetailVersions reads the versions of a picture", async () => {
    const answer = { original_id: 41, stack_id: 5, versions: [{ picture_id: 41, strengths: {} }] };
    apiClient.get.mockResolvedValue({ data: answer });
    expect(await getSkinDetailVersions(42)).toEqual(answer);
    expect(apiClient.get).toHaveBeenCalledWith("/pictures/42/skin-detail/versions");
  });
});
