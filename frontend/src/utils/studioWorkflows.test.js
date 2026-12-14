import { describe, expect, it } from "vitest";
import {
  FIGURES_SCENE_WORKFLOW,
  isFiguresWorkflow,
  isSceneClipCandidate,
  isSceneStillWorkflow,
  isSceneWorkflow,
  sceneWorkflowRank,
} from "./studioWorkflows";

const card = (over) => ({ name: "Some workflow", type: "img2img", reference_inputs: 1, ...over });

describe("the workflows a scene offers", () => {
  it("offers an image workflow that takes reference pictures", () => {
    expect(isSceneStillWorkflow(card())).toBe(true);
    expect(isSceneStillWorkflow(card({ type: "txt2img", reference_inputs: 2 }))).toBe(true);
  });

  it("offers none that takes no reference, makes no picture, or has a job elsewhere", () => {
    expect(isSceneStillWorkflow(card({ reference_inputs: 0 }))).toBe(false);
    for (const type of ["inpaint", "outpaint", "upscale", "video", null]) {
      expect(isSceneStillWorkflow(card({ type })), String(type)).toBe(false);
    }
    expect(isSceneStillWorkflow(card({ name: "FLUX.2 [Klein] 9B: Image Edit (sheet)" }))).toBe(false);
    expect(isSceneStillWorkflow(card({ sheet_layout: true }))).toBe(false);
    expect(isSceneStillWorkflow(card({ hidden: true }))).toBe(false);
    expect(isSceneStillWorkflow(card({ draft: true }))).toBe(false);
    expect(isSceneStillWorkflow(card({ name: "MiniMax H3 Restore a Frame (PixlStash)" }))).toBe(false);
  });

  it("weighs a video workflow for a clip, never the location shots", () => {
    expect(isSceneClipCandidate(card({ type: "video", reference_inputs: 0 }))).toBe(true);
    expect(isSceneClipCandidate(card({ type: "img2img" }))).toBe(false);
    expect(
      isSceneClipCandidate(card({ type: "video", name: "MiniMax H3 Location Shots (PixlStash)" })),
    ).toBe(false);
  });

  it("knows the built-in scene workflows, and only those", () => {
    expect(isSceneWorkflow(card({ name: "Krea 2 Scene (PixlStash)", built_in: true }))).toBe(true);
    expect(isSceneWorkflow(card({ name: "Krea 2 Scene (PixlStash)" }))).toBe(false);
    expect(isSceneWorkflow(card({ name: "MiniMax H3 Image Sheet (PixlStash)", built_in: true }))).toBe(false);
  });

  it("offers the built-in 3D figures workflow whatever its card says, never the face edit", () => {
    const figures = card({ name: FIGURES_SCENE_WORKFLOW, built_in: true, type: null, reference_inputs: 0 });
    expect(isFiguresWorkflow(figures)).toBe(true);
    expect(isSceneStillWorkflow(figures)).toBe(true);
    expect(isSceneStillWorkflow({ ...figures, hidden: true })).toBe(false);
    // A copy the owner saved is an ordinary workflow, run as one.
    expect(isFiguresWorkflow({ ...figures, built_in: false })).toBe(false);
    expect(isSceneStillWorkflow(card({ name: "Qwen-Image 2.1 Face Edit (PixlStash)", built_in: true }))).toBe(
      false,
    );
  });

  it("ranks MiniMax's scene workflow first, then the other scene workflows", () => {
    const minimax = card({ name: "MiniMax H3 Image Scene (PixlStash)", built_in: true });
    const krea = card({ name: "Krea 2 Scene (PixlStash)", built_in: true });
    const other = card({ name: "Image Edit" });
    expect([other, krea, minimax].sort((a, b) => sceneWorkflowRank(b) - sceneWorkflowRank(a))).toEqual([
      minimax,
      krea,
      other,
    ]);
  });
});
