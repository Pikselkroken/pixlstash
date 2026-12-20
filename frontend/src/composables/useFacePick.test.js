import { afterEach, describe, expect, it, vi, beforeEach } from "vitest";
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
    expect(pick.state.pickedIds).toEqual([2]);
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
      faceDetail: {
        name: "The Baker",
        pictureUrl: "/api/v1/pictures/42.png",
        width: boxes.width,
        height: boxes.height,
      },
    });
    expect(source.selection.steps[0].box).toEqual([0.6, 0.2, 0.1, 0.2]);
    expect(pick.state.active).toBe(false);
  });

  it("opens the popup with the Edit tab's Stack with the original", async () => {
    for (const on of [true, false]) {
      const pick = useFacePick({ pictureId: ref(42), runDialogStore: store, stack: () => on });
      await pick.start();
      pick.confirm();
      expect(store.openRun.mock.lastCall[0].stack).toBe(on);
    }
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
    expect(pick.state.pickedIds).toEqual([1]);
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
    expect(pick.state.pickedIds).toEqual([1]);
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
    expect(pick.state.pickedIds).toEqual([2]);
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

  describe("several faces", () => {
    // Left to right 4, 2, 3 (nobody), 5; the Captain (1) has no Z-Image LoRA.
    const more = [
      { face_id: 5, face_index: 3, character_id: 6, bbox: [920, 0, 980, 60] },
      { face_id: 4, face_index: 4, character_id: 7, bbox: [420, 0, 480, 60] },
    ];
    const [, baker] = boxes.faces;
    const [right, left] = more;

    async function open() {
      const pick = useFacePick({ pictureId: ref(42), runDialogStore: store });
      await pick.start();
      return pick;
    }
    beforeEach(() => {
      boxes.faces.push(...more);
      loras[7] = [{ sha256: "z7", base_model_family: "zimage" }];
    });
    afterEach(() => {
      boxes.faces.splice(3);
      delete loras[7];
    });

    it("adds and removes with Ctrl, numbered left to right", async () => {
      const pick = await open();
      expect(pick.state.pickedIds).toEqual([2]);
      // Not picked: the place it would take.
      expect(pick.runNumber(left)).toBe(1);
      pick.pick(right, { ctrlKey: true });
      pick.pick(left, { metaKey: true });
      expect(pick.picked.value.map((f) => f.face_id)).toEqual([4, 2, 5]);
      expect([left, baker, right].map(pick.runNumber)).toEqual([1, 2, 3]);
      pick.pick(baker, { ctrlKey: true });
      expect(pick.picked.value.map((f) => f.face_id)).toEqual([4, 5]);
      // A plain click is back to one.
      pick.pick(baker);
      expect(pick.state.pickedIds).toEqual([2]);
    });

    it("picks every face up to a Shift-click, from the last one clicked", async () => {
      const pick = await open();
      pick.pick(left);
      pick.pick(right, { shiftKey: true });
      // The unnamed face between them cannot be detailed and is passed over.
      expect(pick.picked.value.map((f) => f.face_id)).toEqual([4, 2, 5]);
      // The range starts where it did: Shift does not move it.
      pick.pick(baker, { shiftKey: true });
      expect(pick.picked.value.map((f) => f.face_id)).toEqual([4, 2]);
    });

    it("never adds a face that cannot be detailed", async () => {
      const pick = await open();
      const [captain, , nobody] = boxes.faces;
      pick.pick(captain, { ctrlKey: true });
      pick.pick(nobody, { shiftKey: true });
      expect(pick.state.pickedIds).toEqual([2]);
      expect(pick.runNumber(nobody)).toBe(0);
      // Clicked alone, to read why; the next Ctrl-click does not keep it.
      pick.pick(captain);
      expect(pick.confirmReason.value).toMatch(/no Z-Image LoRA/);
      pick.pick(left, { ctrlKey: true });
      expect(pick.state.pickedIds).toEqual([4]);
    });

    it("opens the popup on all of them, and picks them again on the way back", async () => {
      const pick = await open();
      pick.pick(left, { ctrlKey: true });
      expect(pick.confirm()).toBe(true);
      const source = store.openRun.mock.calls[0][0];
      expect(source.lora.entityId).toBe(7);
      expect(source.faceDetail.faces.map((f) => [f.faceId, f.personId])).toEqual([
        [4, 7],
        [2, 6],
      ]);
      expect(source.faceDetail.faces[1].selection.steps[0].box).toEqual([0.6, 0.2, 0.1, 0.2]);
      expect(source.selection).toEqual(source.faceDetail.faces[0].selection);
      await pick.start({ keep: true });
      expect(pick.picked.value.map((f) => f.face_id)).toEqual([4, 2]);
      await pick.start();
      expect(pick.picked.value).toHaveLength(1);
    });
  });
});
