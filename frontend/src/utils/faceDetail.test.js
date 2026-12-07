import { describe, expect, it, vi } from "vitest";

vi.mock("./apiClient", () => ({ apiClient: { post: vi.fn() } }));
vi.mock("../api/modelShelf", () => ({ listAdapters: vi.fn() }));

import {
  defaultFace,
  faceBlockedReason,
  faceSelection,
  findFaceDetailer,
  hasDetailerLora,
} from "./faceDetail";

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
    expect(hasDetailerLora([])).toBeNull();
    expect(hasDetailerLora([{ sha256: "a", base_model_family: "krea2" }])).toBe(
      false,
    );
    expect(
      hasDetailerLora([
        { sha256: "a", base_model_family: "krea2" },
        { sha256: "b", base_model_family: "zimage" },
      ]),
    ).toBe(true);
    // A base model nobody recorded is offered; the Run popup checks the fit.
    expect(hasDetailerLora([{ sha256: "c" }])).toBe(true);
    expect(hasDetailerLora([{ sha256: "d", hidden: true }])).toBeNull();
  });

  it("says why a face is greyed, and nothing for one that can be detailed", () => {
    expect(faceBlockedReason(nobody, null, undefined)).toMatch(/Nobody is named/);
    expect(faceBlockedReason(big, "The Baker", null)).toBe(
      "The Baker has no LoRA.",
    );
    expect(faceBlockedReason(big, "The Baker", false)).toMatch(/no Z-Image LoRA/);
    expect(faceBlockedReason(big, "The Baker", true)).toBe("");
  });

  it("finds the built-in by name, never a copy the owner made", () => {
    const cards = [
      { id: "manual:1", name: "Z-Image Face Detailer (PixlStash)", built_in: false },
      { id: "manual:2", name: "Z-Image Face Detailer (PixlStash)", built_in: true },
    ];
    expect(findFaceDetailer(cards).id).toBe("manual:2");
    expect(findFaceDetailer([])).toBeNull();
  });
});
