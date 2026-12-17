// Character sheets - see `pixlstash/routes/character_sheets.py`.
//
// A sheet is drawn with an ordinary `POST /workflows/run` of a MOSS-Image
// (or Krea 2) workflow, `hold` set so it lands in the Scrapheap rather than the library;
// these calls are what is particular to sheets: the prompt and canvas to run
// with, the ranking of what was drawn, the cut of the kept sheets into
// pictures on the character. The sheets themselves stay in the Scrapheap.

import { apiClient } from "../utils/apiClient";
import { unwrap } from "../utils/unwrap";

/**
 * The layout prompt, negative and canvas for one sheet of the character.
 *
 * @param {{description: string, body?: string, top?: string, trousers?: string,
 *   shoes?: string, framing?: string, subject?: string, trigger?: string,
 *   reference?: boolean, layout?: "moss"|"prose"|"regions",
 *   style?: "photo"|"render_3d"|"anime"|"cartoon"|"claymation"}} body
 *   `reference` names the person in the run's reference picture; `prose` is
 *   the sheet as one sentence, for an edit model or Krea 2; `regions` is the
 *   layout for a sheet copy of another text-to-image workflow; any `style`
 *   but `photo` names no photo and takes no photo look.
 * @returns {Promise<{prompt: string, negative: string, width: number, height: number}>}
 */
export async function buildSheetPrompt(body) {
  return unwrap(apiClient.post("/character-sheets/prompt", body));
}

/**
 * Score drawn sheets by their own faces, and against the character's.
 *
 * @param {number} characterId
 * @param {number[]} pictureIds
 * @param {number[]} [referencePictureIds] the pictures the sheets were drawn
 *   from: closeness is measured against their faces, not the character's.
 * @returns {Promise<{sheets: Array<Object>, references: number}>}
 */
export async function rankSheets(characterId, pictureIds, referencePictureIds) {
  return unwrap(
    apiClient.post(`/characters/${characterId}/sheets/rank`, {
      picture_ids: pictureIds,
      ...(referencePictureIds
        ? { reference_picture_ids: referencePictureIds }
        : {}),
    }),
  );
}

/**
 * Cut the chosen sheets into their six panels each, filed on the character.
 *
 * @param {number} characterId
 * @param {number[]} pictureIds
 * @param {Record<number, number[][]>} [boxes] the photo boxes drawn by hand,
 *   keyed by sheet picture id: six `[left, top, right, bottom]` fractions each.
 *   A sheet without one is cut automatically; none sends no `boxes` at all.
 * @returns {Promise<{picture_ids: number[]}>} sheet by sheet, passport photos first.
 */
export async function useSheets(characterId, pictureIds, boxes = {}) {
  return unwrap(
    apiClient.post(`/characters/${characterId}/sheets/use`, {
      picture_ids: pictureIds,
      ...(Object.keys(boxes).length ? { boxes } : {}),
    }),
  );
}

/**
 * Score drawn outfit, location or prop sheets by how their four panels agree.
 * No faces to wait for: a sheet is scored as soon as it is imported.
 *
 * @param {"outfit"|"location"|"prop"} kind
 * @param {number[]} pictureIds
 * @returns {Promise<{sheets: Array<Object>}>}
 */
export async function rankItemSheets(kind, pictureIds) {
  return unwrap(
    apiClient.post("/item-sheets/rank", { kind, picture_ids: pictureIds }),
  );
}

/**
 * Cut the chosen item sheets into their four panels each, filed on nobody.
 *
 * @param {"outfit"|"location"|"prop"} kind
 * @param {number[]} pictureIds
 * @param {Record<number, number[][]>} [boxes] four hand-drawn boxes a sheet.
 * @returns {Promise<{picture_ids: number[]}>} sheet by sheet, row by row.
 */
export async function useItemSheets(kind, pictureIds, boxes = {}) {
  return unwrap(
    apiClient.post("/item-sheets/use", {
      kind,
      picture_ids: pictureIds,
      ...(Object.keys(boxes).length ? { boxes } : {}),
    }),
  );
}

/**
 * The prompt for a location's shots video (More angles): the picture as shot
 * 1, then one static shot per row, joined by hard cuts.
 *
 * @param {{description: string, layout: string, light?: string,
 *   shots: Array<{preset: string, words: string}>}} body
 * @returns {Promise<{prompt: string, seconds: number}>}
 */
export async function buildLocationShotsPrompt(body) {
  return unwrap(apiClient.post("/item-sheets/shots/prompt", body));
}

/**
 * Import the sharpest frame of each new shot of a shots video, in shot order.
 * A 409 when the video holds no new shot.
 *
 * @param {number} videoPictureId
 * @param {number} shots - new shots, the picture's own left out.
 * @param {boolean} [endsOnPicture] - the last shot is a second picture.
 * @returns {Promise<{picture_ids: number[]}>}
 */
export async function takeLocationShots(videoPictureId, shots, endsOnPicture = false) {
  return unwrap(
    apiClient.post("/item-sheets/shots", {
      video_picture_id: videoPictureId,
      shots,
      ...(endsOnPicture ? { ends_on_picture: true } : {}),
    }),
  );
}

/**
 * Whether each restored view is still its frame and not the original again.
 *
 * @param {number} originalId
 * @param {Array<{frame_id: number, restored_id: number}>} pairs
 * @returns {Promise<{views: Array<{frame_id: number, restored_id: number, ok: boolean, reason: string}>}>}
 */
export async function checkLocationShots(originalId, pairs) {
  return unwrap(
    apiClient.post("/item-sheets/shots/check", { original_id: originalId, pairs }),
  );
}

/**
 * What a new view of a location's picture could show, as Florence-2 sees the
 * picture: phrases like "the brick fireplace on the left", biggest first.
 *
 * @param {number} pictureId
 * @returns {Promise<{things: string[]}>}
 */
export async function locationPictureThings(pictureId) {
  return unwrap(
    apiClient.post("/item-sheets/shots/things", { picture_id: pictureId }),
  );
}

/**
 * The picture as its own camera sees it turned 30 degrees to each side asked,
 * imported in no set, for *Qwen-Image 2.1 Location Turn* to outpaint: the
 * photo part kept (opaque), the rest white (transparent). Reads the room's
 * camera the first time, which can take a minute, so no timeout.
 *
 * @param {number} pictureId
 * @param {Array<"left"|"right">} sides
 * @returns {Promise<{picture_ids: number[]}>} in the order of *sides*.
 */
export async function turnLocationPicture(pictureId, sides) {
  return unwrap(
    apiClient.post("/item-sheets/turns", { picture_id: pictureId, sides }, { timeout: 0 }),
  );
}

/**
 * A prompt rewritten richer by the LLM a workflow already loads as its text
 * encoder (its CLIPLoader node), run on ComfyUI's Generate Text node.
 *
 * @param {{class_type: string, inputs: Object<string, string>}} loader
 * @param {string} prompt
 * @param {string} [askId] names it for stopEmbellish
 * @returns {Promise<{prompt: string}>}
 */
export async function embellishPrompt(loader, prompt, askId) {
  return unwrap(
    apiClient.post(
      "/item-sheets/prompt/embellish",
      { loader, prompt, ask_id: askId },
      { timeout: 0 },
    ),
  );
}

/**
 * Stop the rewrite embellishPrompt was asked for with *askId*.
 *
 * @param {string} askId
 * @returns {Promise<{stopped: boolean}>}
 */
export async function stopEmbellish(askId) {
  return unwrap(
    apiClient.post(`/item-sheets/prompt/embellish/${encodeURIComponent(askId)}/stop`),
  );
}
