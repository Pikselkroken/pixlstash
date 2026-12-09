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

/** The face-detailer cards among *cards*, in the server's order. */
export function detailerCards(cards) {
  return (cards || []).filter((card) => DETAILER_TYPES.has(card?.type));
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
    return `Could not read ${name || "this person"}'s LoRAs. Try Detail face again.`;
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
