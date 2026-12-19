import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api/studio", () => ({
  createScene: vi.fn(async () => ({ id: 2 })),
  deleteScene: vi.fn(),
  getScene: vi.fn(async () => ({ id: 1, camera: {}, setting: {}, cast: [], props: [] })),
  listSetInStudio: vi.fn(),
  patchScene: vi.fn(async () => ({})),
}));

import { createScene } from "../api/studio";
import { duplicateCard } from "./studioCardActions";

beforeEach(() => vi.clearAllMocks());

describe("duplicateCard", () => {
  it("cuts a long scene name so its copy fits the 200 characters the server keeps", async () => {
    const long = "a".repeat(200);
    const { name } = await duplicateCard({ kind: "scene", id: 1, name: long }, [
      `${"a".repeat(195)} copy`,
    ]);
    expect(name).toBe(`${"a".repeat(193)} copy 2`);
    expect(createScene).toHaveBeenCalledWith(expect.objectContaining({ name }));
  });
});
