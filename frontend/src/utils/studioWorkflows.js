/**
 * Which workflows a scene's Shoot offers (#2819): the ones that can render a
 * scene, not every workflow in the library.
 *
 * A still is composed from the scene's pictures (the location's view, the
 * cast's references, outfits, props), so it takes reference pictures and
 * makes a new picture of them: an image workflow with at least one reference
 * input. A clip is made from a still take, so a video workflow that takes a
 * picture (decided by its pre-flight, since a card cannot say). Never offered:
 * a hidden workflow, a draft that cannot run yet, a sheet workflow, or one of
 * the Studio's own pipeline steps, each made for one job elsewhere.
 */
export const STUDIO_PIPELINE_WORKFLOWS = new Set([
  "MiniMax H3 Location Shots (PixlStash)",
  "MiniMax H3 Location Shots, First and Last (PixlStash)",
  "MiniMax H3 Restore a Frame (PixlStash)",
  "MiniMax H3 Image Sheet (PixlStash)",
  "MiniMax H3 Image Sheet from Reference (PixlStash)",
  "MiniMax H3 Image Inpaint (PixlStash)",
  "MiniMax H3 Image T2I (PixlStash)",
  "Qwen-Image 2.1 Face Edit (PixlStash)",
  "Qwen-Image 2.1 Location Turn (PixlStash)",
]);

const IMAGE_TYPES = new Set(["img2img", "txt2img"]);

/** One of the built-in scene workflows, made to take every picture a scene
 * sends (its picture input fans out), so Shoot offers it first. */
export function isSceneWorkflow(card) {
  return !!card?.built_in && /\bScene \(PixlStash\)$/.test(card.name || "");
}

/** The scene workflow Shoot offers first: MiniMax H3 Image, which keeps the
 * location and follows the boxes through its collage. Krea 2 BBOX places by
 * box lines but redraws the room, or fills the boxes with what does not fit. */
export const DEFAULT_SCENE_WORKFLOW = "MiniMax H3 Image Scene (PixlStash)";

/** How early Shoot lists *card*: the default scene workflow, then the other
 * scene workflows, then the rest. */
export function sceneWorkflowRank(card) {
  if (!isSceneWorkflow(card)) return 0;
  return card.name === DEFAULT_SCENE_WORKFLOW ? 2 : 1;
}

/** Whether *card* may be offered at all, whatever it makes. */
function offerable(card) {
  return (
    !!card &&
    !card.hidden &&
    !card.draft &&
    !card.sheet_layout &&
    !/\bsheet\b/i.test(card.name || "") &&
    !STUDIO_PIPELINE_WORKFLOWS.has(card.name)
  );
}

/** The built-in workflow that shoots a still through the 3D-figure route:
 * the server builds a figure of each person, renders over their depth and
 * swaps the heads (`POST /studio/scenes/{id}/figure-shoot`). */
export const FIGURES_SCENE_WORKFLOW = "Qwen-Image 2.1 3D Figures Scene (PixlStash)";

export function isFiguresWorkflow(card) {
  return !!card?.built_in && card.name === FIGURES_SCENE_WORKFLOW;
}

/** A workflow a scene's still can be shot with. */
export function isSceneStillWorkflow(card) {
  if (isFiguresWorkflow(card)) return offerable(card);
  return offerable(card) && IMAGE_TYPES.has(card.type) && (card.reference_inputs || 0) > 0;
}

/** A video workflow that may make a scene's clip, before its pre-flight
 * says whether it takes the still. */
export function isSceneClipCandidate(card) {
  return offerable(card) && card.type === "video";
}

/** Whether a scene offers clips at all. Off for now: they are not yet good
 * enough. Clips already taken still list and play. */
export const SCENE_CLIPS = false;
