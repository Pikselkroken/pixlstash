import { describe, expect, it, vi, beforeEach } from "vitest";
import { ref } from "vue";

const boxes = {
  width: 1000,
  height: 500,
  faces: [
    // The largest face is a person with only a Krea 2 LoRA.
    { face_id: 1, face_index: 0, character_id: 5, bbox: [0, 0, 400, 400] },
    { face_id: 2, face_index: 1, character_id: 6, bbox: [600, 100, 700, 200] },
    { face_id: 3, face_index: 2, character_id: null, bbox: [800, 0, 900, 90] },
  ],
};
const loras = {
  5: [{ sha256: "k", base_model_family: "krea2" }],
  6: [{ sha256: "z", base_model_family: "zimage" }],
};

vi.mock("../utils/apiClient", () => ({
  apiClient: { post: vi.fn(async () => ({ data: boxes })) },
}));
vi.mock("../utils/unwrap", () => ({ unwrap: async (p) => (await p).data }));
vi.mock("../api/modelShelf", () => ({
  listAdapters: vi.fn(async ({ fileKind, characterId }) =>
    fileKind === "adapter" ? loras[characterId] || [] : [],
  ),
}));
vi.mock("../api/characters", () => ({
  getCharacterName: vi.fn(async (id) => ({ name: { 5: "The Captain", 6: "The Baker" }[id] })),
}));
vi.mock("../api/workflows", () => ({
  listWorkflowCards: vi.fn(async () => ({
    cards: [
      { id: "manual:9", name: "Z-Image Face Detailer (PixlStash)", built_in: true },
    ],
  })),
}));

import { useFacePick } from "./useFacePick";

describe("useFacePick", () => {
  let store;
  beforeEach(() => {
    store = { openRun: vi.fn() };
  });

  it("rings the face it can detail and opens the detailer on its box", async () => {
    const pick = useFacePick({
      pictureId: ref(42),
      pictureUrl: ref("/api/v1/pictures/42.png"),
      runDialogStore: store,
    });
    await pick.start();
    // Not the largest face: its person has no Z-Image LoRA.
    expect(pick.state.pickedId).toBe(2);
    expect(pick.label(boxes.faces[0])).toBe("The Captain · no Z-Image LoRA");
    expect(pick.label(boxes.faces[2])).toBe("Nobody named");
    expect(pick.confirmReason.value).toBe("");

    expect(pick.confirm()).toBe(true);
    const source = store.openRun.mock.calls[0][0];
    expect(source).toMatchObject({
      kind: "edit",
      pictureIds: [42],
      workflowId: "manual:9",
      fromEditTab: true,
      lora: { entityType: "character", entityId: 6, name: "The Baker" },
      // The whole picture, for the popup to draw the face's box on.
      faceDetail: { name: "The Baker", pictureUrl: "/api/v1/pictures/42.png" },
    });
    expect(source.selection.steps[0].box).toEqual([0.6, 0.2, 0.1, 0.2]);
    expect(pick.state.active).toBe(false);
  });

  it("keeps the mode when one person's LoRAs cannot be read", async () => {
    const shelf = await import("../api/modelShelf");
    const usual = shelf.listAdapters.getMockImplementation();
    shelf.listAdapters.mockImplementation(async (args) => {
      if (args.characterId === 5) throw new Error("403");
      return usual(args);
    });
    const pick = useFacePick({ pictureId: ref(42), runDialogStore: store });
    try {
      await pick.start();
    } finally {
      shelf.listAdapters.mockImplementation(usual);
    }
    expect(pick.state.error).toBe("");
    expect(pick.state.pickedId).toBe(2);
    expect(pick.label(boxes.faces[0])).toBe("The Captain · LoRAs unread");
    pick.pick(boxes.faces[0]);
    expect(pick.confirmReason.value).toMatch(/Could not read The Captain/);
  });

  it("will not open on a face that cannot be detailed", async () => {
    const pick = useFacePick({ pictureId: ref(42), runDialogStore: store });
    await pick.start();
    pick.pick(boxes.faces[0]);
    expect(pick.confirmReason.value).toMatch(/no Z-Image LoRA/);
    expect(pick.confirm()).toBe(false);
    expect(store.openRun).not.toHaveBeenCalled();
  });
});
