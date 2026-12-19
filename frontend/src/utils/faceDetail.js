// Detail face (the Edit tab's Quick changes): pick a face on the picture and
// redraw it with that person's LoRA through a face detailer: a workflow whose
// file declares the `detailer` type, as the Z-Image and Krea 2 built-ins do.
//
// The face is sent as the run's selection, one rectangle, from the box
// `POST /pictures/{id}/faces/detail-boxes` answers: the detector's box widened
// as stored, without the stored box's 64 px round-up, which on a small face
// is several times too large and turns the head when redrawn.

import { apiClient } from "./apiClient";
import { unwrap } from "./unwrap";
import { listAdapters } from "../api/modelShelf";
import { checkpointModel } from "./workflowCard";

/** A face detailer's card type (`declared_workflow_type` on the server). */
export const DETAILER_TYPES = new Set(["detailer"]);

/** `{width, height, faces: [{face_id, face_index, character_id, bbox, detected}]}`. */
export async function fetchFaceDetailBoxes(pictureId) {
  return unwrap(apiClient.post(`/pictures/${pictureId}/faces/detail-boxes`));
}

/**
 * The base-model families *detailers* are for, or null when one of them has
 * no family read: that one may fit any LoRA.
 */
export function detailerFamilies(detailers) {
  const families = new Set();
  for (const card of detailers || []) {
    const family = checkpointModel(card)?.base_model_family;
    if (!family) return null;
    families.add(family);
  }
  return families;
}

/** The detailers' base models in words, such as "Z-Image or Krea 2". */
export function detailerModels(detailers) {
  const names = (detailers || []).map((card) => {
    const model = checkpointModel(card);
    return model?.base_model_folded || model?.base_model || "";
  });
  return [...new Set(names.filter(Boolean))].join(" or ");
}

/**
 * Whether *loras* (a person's shelf rows) hold one a detailer can load: one
 * for a base model in *families* (`detailerFamilies`; null fits any), or one
 * whose base model nobody recorded (the Run popup then says if it does not
 * fit). `null` for no LoRA at all, `false` for LoRAs of other models only.
 */
export function hasDetailerLora(loras, families) {
  const usable = (loras || []).filter((row) => row?.sha256 && !row.hidden);
  if (!usable.length) return null;
  return usable.some(
    (row) =>
      !families ||
      !row.base_model_family ||
      families.has(row.base_model_family),
  );
}

/** The LoRA state of one person, read from the shelf: see `hasDetailerLora`. */
export async function personLoraState(characterId, families) {
  const kinds = await Promise.all(
    ["adapter", "unknown"].map((fileKind) =>
      listAdapters({ fileKind, characterId: Number(characterId) }),
    ),
  );
  return hasDetailerLora(kinds.flat(), families);
}

function area(face) {
  const [x1, y1, x2, y2] = face.bbox;
  return (x2 - x1) * (y2 - y1);
}

/**
 * Why *face* cannot be detailed, or "" when it can. *loraState* is
 * `personLoraState`'s answer for its person (undefined while it loads);
 * *models* is `detailerModels`.
 */
export function faceBlockedReason(face, name, loraState, models) {
  if (face?.character_id == null) {
    return "Nobody is named for this face, so there is no LoRA to draw it with.";
  }
  if (loraState === undefined) return "Looking for this person's LoRA…";
  if (loraState === "unread") {
    return `Could not read ${name || "this person"}'s LoRAs. Try Detail faces again.`;
  }
  if (loraState === null) return `${name || "This person"} has no LoRA.`;
  if (loraState === false) {
    return `${name || "This person"} has no ${models || "matching"} LoRA, which the face detailers need.`;
  }
  return "";
}

/**
 * The face ringed when the mode opens: the largest face that can be
 * detailed, else the largest named one, else the largest.
 */
export function defaultFace(faces, blocked) {
  const byArea = [...(faces || [])].sort((a, b) => area(b) - area(a));
  return (
    byArea.find((face) => !blocked(face)) ||
    byArea.find((face) => face.character_id != null) ||
    byArea[0] ||
    null
  );
}

// Blend: how far past the face's box the redraw reaches and fades out, as a
// fraction of the face's shorter side. The box alone keeps the redraw at full
// strength up to where it crosses hair and neck, and the crop node's own
// fixed blend then fades it out over about 10 px on any face: a seam. Growing
// the mask by the same amount it is feathered keeps the face itself at full
// strength, and the larger mask also widens the crop's context.
export const FACE_BLEND_DEFAULT = 0.1;
export const FACE_BLEND_MAX = 0.25;
// The server's cap on a selection's grow and feather (`MAX_GROW` and
// `MAX_FEATHER` in pixlstash/services/edit_selection.py).
export const FACE_BLEND_MAX_PX = 100;

/**
 * Blend's grow and feather in px, for the face at *box* (a rect step's
 * fractions) on a picture of *width* x *height*; 0 when the size is unknown.
 */
export function faceBlendPx(box, width, height, blend) {
  if (!Array.isArray(box) || !(width > 0) || !(height > 0)) return 0;
  const side = Math.min(box[2] * width, box[3] * height);
  return Math.min(Math.max(Math.round(side * blend), 0), FACE_BLEND_MAX_PX);
}

/** *selection* grown and feathered by *px*, as the run sends it. */
export function blendedSelection(selection, px) {
  return px > 0 ? { ...selection, refine: { grow: px, feather: px } } : selection;
}

// The server's cap on the faces of one run (`MAX_RUN_FACES` in
// pixlstash/routes/workflows.py).
export const MAX_FACES = 20;

/** *faces* left to right: the order they are numbered and redrawn in. */
export function leftToRight(faces) {
  const middle = (face) => (face.bbox[0] + face.bbox[2]) / 2;
  return [...(faces || [])].sort(
    (a, b) => middle(a) - middle(b) || a.face_id - b.face_id,
  );
}

/**
 * The part of a *width* x *height* picture that shows *box* (fractions) with
 * *margin* px around it, *aspect* wide: `[x, y, w, h]` in fractions of the
 * picture. Kept on the picture where it fits.
 */
export function closeUp(box, width, height, aspect, margin) {
  const w = box[2] * width + 2 * margin;
  const h = box[3] * height + 2 * margin;
  const tall = Math.max(h, w / aspect);
  const wide = tall * aspect;
  const keep = (middle, size, whole) =>
    size > whole ? (whole - size) / 2 : Math.min(Math.max(middle - size / 2, 0), whole - size);
  return [
    keep((box[0] + box[2] / 2) * width, wide, width) / width,
    keep((box[1] + box[3] / 2) * height, tall, height) / height,
    wide / width,
    tall / height,
  ];
}

/** *box*, both in fractions of the picture, in fractions of *frame*. */
export function withinFrame(box, frame) {
  return [
    (box[0] - frame[0]) / frame[2],
    (box[1] - frame[1]) / frame[3],
    box[2] / frame[2],
    box[3] / frame[3],
  ];
}

/** The run's `selection`: the face's box as fractions of the picture. */
export function faceSelection(face, width, height) {
  const [x1, y1, x2, y2] = face.bbox;
  return {
    version: 1,
    steps: [
      {
        tool: "rect",
        mode: "new",
        box: [x1 / width, y1 / height, (x2 - x1) / width, (y2 - y1) / height],
      },
    ],
  };
}
