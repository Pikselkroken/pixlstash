// Skin detail resource - /characters/{id}/skin-detail and the picture preview.
//
// Layers are what is drawn; sets point at layers with a strength each. The
// backend contract is docs/backend_architecture.md §8.3 (the drawing core) and
// the routes listed on each function below. Every request goes through the
// apiClient, so the API base and the session token are added for us; the one
// binary read (the preview) returns a Blob, and no `<img src>` is built here.

import { apiClient } from "../utils/apiClient";
import { unwrap } from "../utils/unwrap";

function skinUrl(characterId, path = "") {
  return `/characters/${encodeURIComponent(characterId)}/skin-detail${path}`;
}

/**
 * Read a person's layers, sets and the strength limits (route 1).
 * @param {number|string} characterId
 * @returns {Promise<{limits: Object, layers: Array<Object>, sets: Array<Object>}>}
 */
export async function getSkinDetail(characterId) {
  return unwrap(apiClient.get(skinUrl(characterId)));
}

/**
 * Create a set, empty or as a copy of another (route 2).
 * @param {number|string} characterId
 * @param {{name: string, colour?: number, copy_of?: number}} body
 * @returns {Promise<Object>} the new set.
 */
export async function createSkinSet(characterId, body) {
  return unwrap(apiClient.post(skinUrl(characterId, "/sets"), body));
}

/**
 * Patch a set (route 3). `layers`, when given, replaces the whole membership.
 * @param {number|string} characterId
 * @param {number|string} setId
 * @param {{name?: string, colour?: number, layers?: Array<{layer_id: number, strength: number}>}} body
 * @returns {Promise<Object>} the updated set.
 */
export async function patchSkinSet(characterId, setId, body) {
  return unwrap(
    apiClient.patch(skinUrl(characterId, `/sets/${encodeURIComponent(setId)}`), body),
  );
}

/**
 * Delete a set (route 4). `deleteLayers` also deletes the layers only this set
 * used; by default they are kept under "Not in a set".
 * @param {number|string} characterId
 * @param {number|string} setId
 * @param {{deleteLayers?: boolean}} [options]
 * @returns {Promise<{deleted_set: number, deleted_layers: Array<number>}>}
 */
export async function deleteSkinSet(characterId, setId, { deleteLayers = false } = {}) {
  return unwrap(
    apiClient.delete(
      skinUrl(characterId, `/sets/${encodeURIComponent(setId)}`),
      { params: { delete_layers: deleteLayers ? "true" : "false" } },
    ),
  );
}

/**
 * Create a layer (route 5). A freckle layer's map is made on the server from
 * stored numbers, so it needs no picture.
 * @param {number|string} characterId
 * @param {Object} body - `kind` plus the kind's fields, optional `set_id`/`name`.
 * @returns {Promise<Object>} the new Layer (201).
 */
export async function createSkinLayer(characterId, body) {
  return unwrap(apiClient.post(skinUrl(characterId, "/layers"), body));
}

/**
 * Patch a layer (route 7): name, freckle dials (amount, nose, size, uneven,
 * colour), mole list, or blemish
 * count / reshuffle.
 * @param {number|string} characterId
 * @param {number|string} layerId
 * @param {Object} body
 * @returns {Promise<Object>} the updated Layer.
 */
export async function patchSkinLayer(characterId, layerId, body) {
  return unwrap(
    apiClient.patch(skinUrl(characterId, `/layers/${encodeURIComponent(layerId)}`), body),
  );
}

/**
 * Copy a layer (route 8). With `replaceInSet`, that set's reference moves to
 * the copy at the same strength.
 * @param {number|string} characterId
 * @param {number|string} layerId
 * @param {{name?: string, replaceInSet?: number}} [options]
 * @returns {Promise<Object>} the new Layer (201).
 */
export async function copySkinLayer(characterId, layerId, { name, replaceInSet } = {}) {
  const body = {};
  if (name != null) body.name = name;
  if (replaceInSet != null) body.replace_in_set = replaceInSet;
  return unwrap(
    apiClient.post(skinUrl(characterId, `/layers/${encodeURIComponent(layerId)}/copy`), body),
  );
}

/**
 * Delete a layer (route 9). It leaves every set and its map file goes.
 * @param {number|string} characterId
 * @param {number|string} layerId
 * @returns {Promise<void>}
 */
export async function deleteSkinLayer(characterId, layerId) {
  return unwrap(
    apiClient.delete(skinUrl(characterId, `/layers/${encodeURIComponent(layerId)}`)),
  );
}

/**
 * Draw the people's sets on a picture without saving (route 10). The answer is
 * a JPEG Blob at picture resolution, plus the counts the server reports in its
 * headers.
 * @param {number|string} pictureId
 * @param {Object<string, {set_id: number, strengths?: Object<string, number>, layers?: Object<string, Object>, reapply?: boolean}>} people
 *   `layers` holds one layer's unsaved settings, drawn as if saved: `{amount, nose, size, uneven, colour}`, `{moles}` or `{count}`.
 *   A layer already on the picture is left out unless `reapply` is true.
 * @param {{signal?: AbortSignal}} [options]
 * @returns {Promise<{blob: Blob, drawn: number, skipped: number, applied: number[]}>} `applied` is the
 *   named people's layer ids already on the picture.
 */
export async function previewSkinDetail(pictureId, people, { signal } = {}) {
  let res;
  try {
    res = await apiClient.post(
      `/pictures/${encodeURIComponent(pictureId)}/skin-detail/preview`,
      { people },
      { responseType: "blob", ...(signal ? { signal } : {}) },
    );
  } catch (e) {
    // A refusal arrives as a Blob too: read its JSON so the caller can show the server's sentence.
    const data = e?.response?.data;
    if (typeof Blob !== "undefined" && data instanceof Blob) {
      try {
        e.response.data = JSON.parse(await data.text());
      } catch (parseError) {
        console.warn("The preview's error answer was not JSON", parseError);
      }
    }
    throw e;
  }
  const headers = res.headers ?? {};
  return {
    blob: res.data,
    drawn: Number(headers["x-skin-detail-drawn"] ?? 0),
    skipped: Number(headers["x-skin-detail-skipped"] ?? 0),
    applied: String(headers["x-skin-detail-applied"] ?? "")
      .split(",")
      .filter(Boolean)
      .map(Number),
  };
}

/**
 * Map a face on a picture to and from picture pixels (route 11). Used to place
 * the rings of a mole layer on the open picture and to name a new ring.
 * @param {number|string} pictureId
 * @param {Object} body - `character_id` plus `to_picture` or `to_map`.
 * @param {{signal?: AbortSignal}} [options]
 * @returns {Promise<Object>}
 */
export async function faceMapForPicture(pictureId, body, { signal } = {}) {
  return unwrap(
    apiClient.post(
      `/pictures/${encodeURIComponent(pictureId)}/skin-detail/face-map`,
      body,
      signal ? { signal } : undefined,
    ),
  );
}

/**
 * The picture a skin-detail result was drawn on. The Skin detail section works
 * on it, so a change is drawn on the original rather than over the old marks.
 * @param {number|string} pictureId
 * @returns {Promise<{original_id: number|null, format: string|null}>} both
 *   null for a picture that is not a result (or whose original the token cannot see).
 */
export async function getSkinDetailOriginal(pictureId) {
  return unwrap(
    apiClient.get(`/pictures/${encodeURIComponent(pictureId)}/skin-detail/original`),
  );
}

function paintUrl(pictureId, characterId = null) {
  const base = `/pictures/${encodeURIComponent(pictureId)}/skin-detail/paint`;
  return characterId == null ? base : `${base}/${encodeURIComponent(characterId)}`;
}

/**
 * The areas of a picture that get body freckles, one entry per person who has one (route paint 1).
 * @param {number|string} pictureId - the original picture.
 * @returns {Promise<Array<{character_id: number, layer_id: number|null, selection: Object|null, hidden: boolean}>>}
 */
export async function getSkinPaint(pictureId) {
  const body = await unwrap(apiClient.get(paintUrl(pictureId)));
  return body?.paint ?? [];
}

/**
 * Save a person's body area on a picture. `selection` is the Mark where document (`{version, steps, refine}`).
 * @param {number|string} pictureId
 * @param {number|string} characterId
 * @param {{layer_id: number, selection: Object, hidden: boolean}} body
 * @returns {Promise<Object>} the saved entry.
 */
export async function putSkinPaint(pictureId, characterId, body) {
  return unwrap(apiClient.put(paintUrl(pictureId, characterId), body));
}

/**
 * Delete a person's body area on a picture.
 * @param {number|string} pictureId
 * @param {number|string} characterId
 * @returns {Promise<void>}
 */
export async function deleteSkinPaint(pictureId, characterId) {
  return unwrap(apiClient.delete(paintUrl(pictureId, characterId)));
}

/**
 * The pictures in a picture's stack made from the same original: the original first, then the results in the order
 * they were made.
 * @param {number|string} pictureId
 * @returns {Promise<{original_id: number|null, stack_id: number|null, versions: Array<{picture_id: number, strengths: Object<string, number>|null}>}>}
 *   `strengths` is what each was drawn at, by layer id, without hidden layers; null when it was not kept.
 */
export async function getSkinDetailVersions(pictureId) {
  return unwrap(apiClient.get(`/pictures/${encodeURIComponent(pictureId)}/skin-detail/versions`));
}
