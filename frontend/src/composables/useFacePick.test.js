import { describe, expect, it, vi, beforeEach } from "vitest";
import { ref } from "vue";
import { createPinia, setActivePinia } from "pinia";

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
/** A face detailer on *family*'s model, as `GET /workflows` lists it. */
const detailer = (id, family, label) => ({
  id,
  type: "detailer",
  built_in: true,
  models: [
    {
      kind: "unet",
      name: `${id}.safetensors`,
      base_model_family: family,
      base_model_folded: label,
    },
  ],
});
const zimage = detailer("manual:9", "zimage", "Z-Image");
const krea = detailer("manual:8", "krea2", "Krea 2");
let listed = [zimage];
// The Face detailer operation's choice, as its page in Workflows stored it.
let choice = null;

vi.mock("../utils/apiClient", () => ({
  apiClient: { post: vi.fn(async () => ({ data: boxes })) },
  onSessionReset: () => () => {},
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
    cards: [{ id: "manual:1", type: "inpaint", models: [] }, ...listed],
  })),
}));

vi.mock("../api/workflowOperations", () => ({
  listOperationChoices: vi.fn(async () => ({
    operations: choice ? { face_detailer: choice } : {},
  })),
  setOperationChoice: vi.fn(),
}));

import { useFacePick } from "./useFacePick";

describe("useFacePick", () => {
  let store;
  beforeEach(() => {
    setActivePinia(createPinia());
    store = { openRun: vi.fn() };
    listed = [zimage];
    choice = null;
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
    // The popup picks the detailer that fits the LoRA: none is named here.
    expect(source.workflowId).toBeUndefined();
    expect(source).toMatchObject({
      kind: "edit",
      pictureIds: [42],
      fromEditTab: true,
      lora: { entityType: "character", entityId: 6, name: "The Baker" },
      // The whole picture, for the popup to draw the face's box on.
      faceDetail: { name: "The Baker", pictureUrl: "/api/v1/pictures/42.png" },
    });
    expect(source.selection.steps[0].box).toEqual([0.6, 0.2, 0.1, 0.2]);
    expect(pick.state.active).toBe(false);
  });

  // Then: a result is detailed on its original, and the skin detail it was drawn with rides along.
  it("Then runs on the original picture and sends the result's skin detail", async () => {
    const people = { 6: { set_id: 1, strengths: { 7: 0.5 } } };
    const pick = useFacePick({
      pictureId: ref(42),
      pictureUrl: ref("/api/v1/pictures/42.png"),
      runDialogStore: store,
      skinDetailThen: () => ({ pictureId: 41, people }),
    });
    await pick.start();
    expect(pick.confirm()).toBe(true);
    const source = store.openRun.mock.calls[0][0];
    expect(source.pictureIds).toEqual([41]);
    expect(source.skinDetail).toEqual(people);
  });

  it("the Face pane's Results go to the run as its count", async () => {
    const pick = useFacePick({ pictureId: ref(42), runDialogStore: store, resultCount: () => 4 });
    await pick.start();
    expect(pick.confirm()).toBe(true);
    expect(store.openRun.mock.calls[0][0].count).toBe(4);
  });

  it("without Then the run is on the picture on screen, with no skin detail", async () => {

    const pick = useFacePick({
      pictureId: ref(42),
      runDialogStore: store,
      skinDetailThen: () => null,
    });
    await pick.start();
    expect(pick.confirm()).toBe(true);
    const source = store.openRun.mock.calls[0][0];
    expect(source.pictureIds).toEqual([42]);
    expect(source.skinDetail).toBeNull();
  });

  it("details a Krea 2 person's face once a Krea 2 detailer is listed", async () => {
    listed = [zimage, krea];
    const pick = useFacePick({ pictureId: ref(42), runDialogStore: store });
    await pick.start();
    // The largest face, now that its person's Krea 2 LoRA has a detailer.
    expect(pick.state.pickedId).toBe(1);
    expect(pick.label(boxes.faces[0])).toBe("The Captain");
    expect(pick.confirm()).toBe(true);
    expect(store.openRun.mock.calls[0][0].lora.entityId).toBe(5);
  });

  it("says no detailer is listed when none is", async () => {
    listed = [];
    const pick = useFacePick({ pictureId: ref(42), runDialogStore: store });
    await pick.start();
    expect(pick.confirmReason.value).toMatch(/No face detailer is listed/);
    expect(pick.confirm()).toBe(false);
  });

  it("uses the detailers the Face detailer page lists", async () => {
    const mine = { ...krea, id: "manual:7", built_in: false };
    listed = [zimage, mine];
    // The owner's own Krea 2 detailer is not ticked: nobody fits it.
    let pick = useFacePick({ pictureId: ref(42), runDialogStore: store });
    await pick.start();
    expect(pick.state.detailers.map((c) => c.id)).toEqual(["manual:9"]);
    expect(pick.label(boxes.faces[0])).toBe("The Captain · no Z-Image LoRA");

    // Ticked, and PixlStash's Z-Image one switched off.
    setActivePinia(createPinia());
    choice = { listed: ["manual:7"], off: ["manual:9"], default_id: null };
    pick = useFacePick({ pictureId: ref(42), runDialogStore: store });
    await pick.start();
    expect(pick.state.detailers.map((c) => c.id)).toEqual(["manual:7"]);
    expect(pick.state.pickedId).toBe(1);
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
