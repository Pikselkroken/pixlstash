import { describe, expect, it, vi } from "vitest";

vi.mock("./apiClient", () => ({ apiClient: { post: vi.fn() } }));
vi.mock("../api/modelShelf", () => ({ listAdapters: vi.fn() }));

import {
  defaultFace,
  detailerCards,
  detailerFamilies,
  detailerModels,
  faceBlockedReason,
  faceSelection,
  hasDetailerLora,
} from "./faceDetail";

/** A detailer card on *family*'s checkpoint, as `GET /workflows` lists it. */
const detailer = (id, family, label) => ({
  id,
  type: "detailer",
  models: [
    {
      kind: "unet",
      name: `${id}.safetensors`,
      base_model_family: family,
      base_model_folded: label,
    },
  ],
});
const zimage = detailer("manual:1", "zimage", "Z-Image");
const krea = detailer("manual:2", "krea2", "Krea 2");

const big = { face_id: 1, character_id: 5, bbox: [0, 0, 200, 200] };
const small = { face_id: 2, character_id: 6, bbox: [300, 0, 350, 60] };
const nobody = { face_id: 3, character_id: null, bbox: [0, 300, 400, 700] };

describe("faceDetail", () => {
  it("sends the face as one rectangle in fractions of the picture", () => {
    expect(faceSelection(small, 1000, 500)).toEqual({
      version: 1,
      steps: [{ tool: "rect", mode: "new", box: [0.3, 0, 0.05, 0.12] }],
    });
  });

  it("rings the largest face that can be detailed, not the largest face", () => {
    const blocked = (face) => face.face_id !== 2;
    expect(defaultFace([big, small, nobody], blocked).face_id).toBe(2);
    // Nothing can be detailed: the largest named face, never the unnamed one.
    expect(defaultFace([big, small, nobody], () => true).face_id).toBe(1);
    expect(defaultFace([], () => false)).toBeNull();
  });

  it("tells no LoRA from a LoRA for another model", () => {
    const families = new Set(["zimage"]);
    expect(hasDetailerLora([], families)).toBeNull();
    expect(
      hasDetailerLora([{ sha256: "a", base_model_family: "krea2" }], families),
    ).toBe(false);
    expect(
      hasDetailerLora(
        [
          { sha256: "a", base_model_family: "krea2" },
          { sha256: "b", base_model_family: "zimage" },
        ],
        families,
      ),
    ).toBe(true);
    // A base model nobody recorded is offered; the Run popup checks the fit.
    expect(hasDetailerLora([{ sha256: "c" }], families)).toBe(true);
    expect(hasDetailerLora([{ sha256: "d", hidden: true }], families)).toBeNull();
  });

  it("takes a Krea 2 LoRA once a Krea 2 detailer is listed", () => {
    const kreaLora = [{ sha256: "a", base_model_family: "krea2" }];
    expect(hasDetailerLora(kreaLora, detailerFamilies([zimage]))).toBe(false);
    expect(hasDetailerLora(kreaLora, detailerFamilies([zimage, krea]))).toBe(
      true,
    );
    // A detailer whose base model nobody read may fit any LoRA.
    const unread = { id: "manual:3", type: "detailer", models: [] };
    expect(detailerFamilies([zimage, unread])).toBeNull();
    expect(hasDetailerLora(kreaLora, null)).toBe(true);
  });

  it("says why a face is greyed, and nothing for one that can be detailed", () => {
    expect(faceBlockedReason(nobody, null, undefined)).toMatch(/Nobody is named/);
    expect(faceBlockedReason(big, "The Baker", null)).toBe(
      "The Baker has no LoRA.",
    );
    expect(
      faceBlockedReason(big, "The Baker", false, detailerModels([zimage, krea])),
    ).toBe(
      "The Baker has no Z-Image or Krea 2 LoRA, which the face detailers need.",
    );
    expect(faceBlockedReason(big, "The Baker", true)).toBe("");
  });

  it("lists the detailers by their type, not by their name", () => {
    const inpaint = { id: "manual:4", type: "inpaint", name: "Face Detailer" };
    expect(detailerCards([inpaint, zimage, krea]).map((c) => c.id)).toEqual([
      "manual:1",
      "manual:2",
    ]);
    expect(detailerCards(undefined)).toEqual([]);
  });
});
