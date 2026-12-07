// Detail face (the Edit tab's Quick changes): pick a face on the picture and
// redraw it with that person's LoRA through the face-detailer built-in.
//
// The face is sent as the run's selection, one rectangle, from the box
// `POST /pictures/{id}/faces/detail-boxes` answers: the detector's box widened
// as stored, without the stored box's 64 px round-up, which on a small face
// is several times too large and turns the head when redrawn.

import { apiClient } from "./apiClient";
import { unwrap } from "./unwrap";
import { listAdapters } from "../api/modelShelf";

/** The built-in this tool opens, by the name its file is listed under. */
export const FACE_DETAILER_NAME = "Z-Image Face Detailer (PixlStash)";
/** The base-model family its LoRAs must be for (`known_base_models`). */
export const FACE_DETAILER_FAMILY = "zimage";

/** `{width, height, faces: [{face_id, face_index, character_id, bbox, detected}]}`. */
export async function fetchFaceDetailBoxes(pictureId) {
  return unwrap(apiClient.post(`/pictures/${pictureId}/faces/detail-boxes`));
}

/** The face-detailer built-in's card, or null when it is not listed. */
export function findFaceDetailer(cards) {
  return (
    (cards || []).find(
      (card) => card?.built_in && card.name === FACE_DETAILER_NAME,
    ) || null
  );
}

/**
 * Whether *loras* (a person's shelf rows) hold one the detailer can load: a
 * Z-Image LoRA, or one whose base model nobody recorded (the Run popup then
 * says if it does not fit). `null` for no LoRA at all, `false` for LoRAs of
 * another model only.
 */
export function hasDetailerLora(loras) {
  const usable = (loras || []).filter((row) => row?.sha256 && !row.hidden);
  if (!usable.length) return null;
  return usable.some(
    (row) =>
      !row.base_model_family || row.base_model_family === FACE_DETAILER_FAMILY,
  );
}

/** The LoRA state of one person, read from the shelf: see `hasDetailerLora`. */
export async function personLoraState(characterId) {
  const kinds = await Promise.all(
    ["adapter", "unknown"].map((fileKind) =>
      listAdapters({ fileKind, characterId: Number(characterId) }),
    ),
  );
  return hasDetailerLora(kinds.flat());
}

function area(face) {
  const [x1, y1, x2, y2] = face.bbox;
  return (x2 - x1) * (y2 - y1);
}

/**
 * Why *face* cannot be detailed, or "" when it can. *loraState* is
 * `personLoraState`'s answer for its person (undefined while it loads).
 */
export function faceBlockedReason(face, name, loraState) {
  if (face?.character_id == null) {
    return "Nobody is named for this face, so there is no LoRA to draw it with.";
  }
  if (loraState === undefined) return "Looking for this person's LoRA…";
  if (loraState === "unread") {
    return `Could not read ${name || "this person"}'s LoRAs. Try Detail face again.`;
  }
  if (loraState === null) return `${name || "This person"} has no LoRA.`;
  if (loraState === false) {
    return `${name || "This person"} has no Z-Image LoRA, which the face detailer needs.`;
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
