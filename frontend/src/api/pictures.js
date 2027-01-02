// Pictures resource - /pictures.
//
// The largest resource in the app. Seeded here with the reads whose call sites
// have already migrated; the counts, scores, thumbnails, and export endpoints
// join it as the grid and lightbox move over.

import {
  apiClient,
  appendShareToken,
  API_BASE_URL,
  operationBatchHeaders,
} from "../utils/apiClient";
import { unwrap } from "../utils/unwrap";

/**
 * The URL a browser loads a picture's thumbnail from.
 *
 * Not a request function: an `<img src>` bypasses Axios entirely, so the share
 * token has to be appended by hand. It still belongs in this module, because
 * the path is part of the pictures contract and a second spelling of it
 * elsewhere is exactly the drift the api layer exists to prevent.
 *
 * @param {number|string} id
 * @param {Object} [options]
 * @param {number|string} [options.version] - cache-buster, bumped when the
 *   thumbnail is regenerated.
 * @returns {string}
 */
export function pictureThumbnailUrl(id, { version } = {}) {
  const query =
    version === undefined || version === null
      ? ""
      : `?v=${encodeURIComponent(version)}`;
  // An <img src> never reaches the apiClient interceptor, so the API base has
  // to be spelled out here rather than left for axios to prepend.
  return appendShareToken(
    `${API_BASE_URL}/pictures/thumbnails/${id}.webp${query}`,
  );
}

// How the server picks a storyboard's frames, raised with its cached file's
// name (`{stem}_storyboard-v2.webp`). The browser keeps a strip for an hour,
// and one cached before tiles were placed by time would not match where the
// strip now seeks.
const STORYBOARD_LAYOUT = 2;

/**
 * The URL a browser loads a video's storyboard from: its frames, first to
 * last, laid left to right in one WebP. An `<img src>` or a CSS background,
 * so the share token is appended by hand as for the thumbnail.
 *
 * @param {number|string} id
 * @param {Object} [options]
 * @param {number|string} [options.version] - the thumbnail's cache-buster,
 *   so a rewritten file is fetched again.
 * @returns {string}
 */
export function pictureStoryboardUrl(id, { version } = {}) {
  const params = new URLSearchParams();
  if (version !== undefined && version !== null) {
    params.set("v", String(version));
  }
  params.set("layout", String(STORYBOARD_LAYOUT));
  return appendShareToken(
    `${API_BASE_URL}/pictures/storyboards/${id}.webp?${params}`,
  );
}

/**
 * The URL a `<video>` plays a clip's playable copy from (#2807): an H.264 MP4
 * the server makes for a file this browser refuses. 404 until one is ready.
 *
 * @param {number|string} id
 * @returns {string}
 */
export function pictureVideoCopyUrl(id) {
  return appendShareToken(`${API_BASE_URL}/pictures/video-copies/${id}.mp4`);
}

/**
 * Read a video's audio waveform (#2807).
 *
 * @param {number|string} id
 * @returns {Promise<{duration: number|null, peaks: number[]|null}>} 512 peaks
 *   in [0, 1] over the AUDIO track's `duration` seconds; both null for a clip
 *   with no audio. 404 for a non-video, 503 with no ffmpeg.
 */
export async function fetchWaveform(id) {
  return unwrap(apiClient.get(`/pictures/waveforms/${id}.json`));
}

/**
 * Where a clip's playable copy stands. Never starts one.
 *
 * @param {number|string} id
 * @returns {Promise<Object>} `{ state, format, estimate_seconds,
 *   remaining_seconds, duration_seconds, detail }`; `state` is one of
 *   none | offered | preparing | ready | failed | unavailable.
 */
export async function fetchVideoCopyStatus(id) {
  return unwrap(apiClient.get(`/pictures/video-copies/${id}/status`));
}

/**
 * Ask for a clip's playable copy. Unconfirmed, the server starts it only when
 * it is quick (and otherwise answers `offered`); confirmed, it starts anyway.
 *
 * @param {number|string} id
 * @param {Object} options
 * @param {boolean} options.confirm
 * @returns {Promise<Object>} the status, as {@link fetchVideoCopyStatus}.
 */
export async function requestVideoCopy(id, { confirm }) {
  return unwrap(
    apiClient.post(`/pictures/video-copies/${id}`, { confirm: Boolean(confirm) }),
  );
}

/**
 * The URL a browser loads a picture's own file from, by its format ("png",
 * "mp4"). Like the thumbnail URL, an `<img src>` or `<video src>`.
 *
 * @param {number|string} id
 * @param {string} format - the picture's `format`, any case.
 * @returns {string}
 */
export function pictureMediaUrl(id, format) {
  return appendShareToken(
    `${API_BASE_URL}/pictures/${id}.${String(format).toLowerCase()}`,
  );
}

/**
 * Read a picture's thumbnail as image BYTES.
 *
 * The one caller so far is the model shelf's thumbnail verb, and the shape of
 * that verb is why this exists: `POST /models/{id}/icon` takes bytes and stores
 * them content-addressed beside the hub, deliberately with no route that
 * resolves a picture id server-side - the icon is a COPY, so it cannot break
 * when the picture is deleted or the library is switched
 * (`services/model_icons.py`). So choosing a library picture means sending its
 * pixels, and the thumbnail is the right pixels to send: it is already WebP, it
 * is generated on demand rather than having to have been made in advance, and
 * its 384px short edge is both what an icon needs and comfortably inside the
 * store's 2 MB ceiling.
 *
 * **It can still 404**, because "on demand" means generated FROM the file: the
 * route refuses when the source is missing, unreachable or undecodable - an
 * unplugged drive is a state this app models. The caller must have an answer
 * for that; it is not a read that always succeeds.
 *
 * @param {number|string} id
 * @param {Object} [options]
 * @param {string|number} [options.cacheBuster] - forces a fresh read past the
 *   route's one-hour `max-age`. Worth passing when the bytes are about to be
 *   STORED rather than merely shown: an hour-old thumbnail is a fine tile and a
 *   wrong thing to keep.
 * @returns {Promise<Blob>} the WebP bytes.
 */
export async function getPictureThumbnailBlob(id, { cacheBuster } = {}) {
  const query =
    cacheBuster == null ? "" : `?cb=${encodeURIComponent(cacheBuster)}`;
  return unwrap(
    apiClient.get(`/pictures/thumbnails/${id}.webp${query}`, {
      responseType: "blob",
    }),
  );
}

/**
 * Count the pictures matching a filter scope.
 *
 * A single indexed COUNT, deliberately separate from the stream below: the
 * grid uses it to size its placeholder scroll area before any row has loaded.
 *
 * @param {string} [query=""] - pre-encoded filter query string, no leading `?`.
 * @param {Object} [options]
 * @param {AbortSignal} [options.signal] - cancels the read when aborted.
 * @returns {Promise<Object>} the response body, whose `count` is the total.
 */
export async function getPictureCount(query = "", { signal } = {}) {
  const url = query
    ? `/pictures/count?${query}`
    : `/pictures/count`;
  return unwrap(signal ? apiClient.get(url, { signal }) : apiClient.get(url));
}

/**
 * Fetch one batch of the grid stream.
 *
 * The grid fills itself from several of these in flight at once (first batch,
 * tail batch, then sequential background batches), so the offset/limit pair is
 * the caller's, not a cursor held here.
 *
 * @param {string} query - pre-encoded stream query string, no leading `?`.
 * @param {Object} options
 * @param {number} options.offset
 * @param {number} options.batchLimit
 * @param {AbortSignal} [options.signal] - cancels the read when aborted.
 * @returns {Promise<Object>} the response body, whose `pictures` is the batch.
 */
export async function streamPictures(
  query,
  { offset, batchLimit, signal },
) {
  const url = `/pictures/stream?${query}&offset=${offset}&batch_limit=${batchLimit}`;
  return unwrap(signal ? apiClient.get(url, { signal }) : apiClient.get(url));
}

/**
 * Read the likeness groups (near-duplicate clusters) for a filter scope.
 *
 * @param {number|string} threshold - similarity cut-off.
 * @param {string} [query=""] - pre-encoded filter query string.
 * @param {Object} [options]
 * @param {AbortSignal} [options.signal] - cancels the read when aborted.
 * @returns {Promise<Array<Object>>} the grouped pictures (the response body).
 */
export async function getLikenessGroups(
  threshold,
  query = "",
  { signal } = {},
) {
  const url = `/pictures/likeness-groups?threshold=${encodeURIComponent(threshold)}${
    query ? `&${query}` : ""
  }`;
  return unwrap(signal ? apiClient.get(url, { signal }) : apiClient.get(url));
}

/**
 * Find pictures showing the same face as a given one.
 *
 * Returns ranked references (`picture_id`, `likeness`, `face_id`), not
 * pictures: the caller fetches the pictures separately and re-applies this
 * ranking, because the ranking is the result and the id-list read does not
 * preserve order. `face_id` is the detection that produced the score, which is
 * the row a character assignment writes to.
 *
 * @param {number|string} sourceFaceId
 * @param {Object} [options]
 * @param {number} [options.topN=500]
 * @param {number} [options.threshold] - minimum likeness to include.
 * @param {AbortSignal} [options.signal] - cancels the search when aborted.
 * @returns {Promise<Array<Object>>} ranked matches (the response body).
 */
export async function faceSearch(
  sourceFaceId,
  { topN = 500, threshold, signal } = {},
) {
  const params = new URLSearchParams({
    source_face_id: String(sourceFaceId),
    top_n: String(topN),
  });
  if (threshold != null) params.append("threshold", String(threshold));
  const url = `/pictures/face-search?${params.toString()}`;
  return unwrap(
    signal ? apiClient.post(url, undefined, { signal }) : apiClient.post(url),
  );
}

/**
 * Find more pictures of a character, using their reference faces as the query.
 *
 * The pictures already assigned to that character are excluded server-side, so
 * the result set is the un-assigned candidates and its length is a count the UI
 * can put on an "assign these" button without over-promising.
 *
 * Ranked like {@link faceSearch}, and each match names the `face_id` that
 * matched so the assignment can target that detection.
 *
 * Each match also carries `reference_likeness`: the winning face's similarity
 * to every one of the person's reference faces, in query order. `likeness` is
 * the maximum of that row, so it says how *well* a candidate matches; the row
 * itself is the only thing that says how *many* references agree, which is what
 * the suggestion panel's second slider cuts on, client-side, so both knobs
 * re-cut the cached list without a round trip.
 *
 * @param {number|string} characterId
 * @param {Object} [options]
 * @param {number} [options.topN=500]
 * @param {number} [options.threshold=0.5] - fetch floor, deliberately looser
 *   than the UI's default cut so the slider can be widened without a refetch.
 * @param {boolean} [options.excludeAssigned=true]
 * @param {boolean} [options.includeReferenceScores=true]
 * @param {AbortSignal} [options.signal] - cancels the search when aborted.
 * @returns {Promise<Array<Object>>} ranked matches (the response body).
 */
export async function characterFaceSearch(
  characterId,
  {
    topN = 500,
    threshold = 0.5,
    excludeAssigned = true,
    includeReferenceScores = true,
    signal,
  } = {},
) {
  const params = new URLSearchParams({
    source_character_id: String(characterId),
    top_n: String(topN),
    threshold: String(threshold),
  });
  if (excludeAssigned) {
    params.append("exclude_character_id", String(characterId));
  }
  if (includeReferenceScores) {
    params.append("include_reference_scores", "true");
  }
  const url = `/pictures/face-search?${params.toString()}`;
  return unwrap(
    signal ? apiClient.post(url, undefined, { signal }) : apiClient.post(url),
  );
}

/**
 * Find more pictures that belong in a set (#1489).
 *
 * The query is the set's centroid: the mean of its members' CLIP embeddings.
 * Its members are excluded server-side, so the result is the not-yet-added
 * candidates and its length is a count an "add these" button can promise.
 *
 * Every match carries `cohesion`, the median similarity of the set's own
 * members to that centroid - the natural default cut, since a match strength
 * that suits a tight photoshoot empties a loose set. Each also carries
 * `tags_matched` / `tags_total` against the set's signature tags, which the
 * second slider cuts on client-side. The fetch floor is zero, because the
 * slider's useful range is unknown until `cohesion` comes back.
 *
 * @param {number|string} setId
 * @param {Object} [options]
 * @param {AbortSignal} [options.signal] - cancels the search when aborted.
 * @returns {Promise<Array<Object>>} ranked matches (the response body).
 */
export async function setLikenessSearch(setId, { signal } = {}) {
  const params = new URLSearchParams({
    source_set_id: String(setId),
    top_n: "500",
    threshold: "0",
    exclude_set_id: String(setId),
    include_tag_counts: "true",
  });
  const url = `/pictures/likeness-search?${params.toString()}`;
  return unwrap(
    signal ? apiClient.post(url, undefined, { signal }) : apiClient.post(url),
  );
}

/**
 * Find pictures visually similar to one or more source pictures.
 *
 * Several source ids are combined by MINIMUM similarity, i.e. a result must
 * resemble every source, not just one. Ranked like {@link faceSearch}.
 *
 * @param {Array<number|string>} sourcePictureIds
 * @param {Object} [options]
 * @param {number} [options.topN=500]
 * @param {number} [options.threshold=0.05]
 * @param {AbortSignal} [options.signal] - cancels the search when aborted.
 * @returns {Promise<Array<Object>>} ranked matches (the response body).
 */
export async function likenessSearch(
  sourcePictureIds,
  { topN = 500, threshold = 0.05, signal } = {},
) {
  const params = new URLSearchParams();
  sourcePictureIds.forEach((id) =>
    params.append("source_picture_ids", String(id)),
  );
  params.append("top_n", String(topN));
  params.append("threshold", String(threshold));
  const url = `/pictures/likeness-search?${params.toString()}`;
  return unwrap(
    signal ? apiClient.post(url, undefined, { signal }) : apiClient.post(url),
  );
}

/** The most matches the grid asks a text search for. */
export const MAX_SEARCH_RESULTS = 10000;

/**
 * Text-search the library. The server decides which pictures answer the
 * text, so no score floor is sent.
 *
 * @param {string} text
 * @param {Object} [options]
 * @param {number} [options.topN=MAX_SEARCH_RESULTS]
 * @param {string} [options.query=""] - pre-encoded filter query string to
 *   narrow the search to the current scope.
 * @param {AbortSignal} [options.signal] - cancels the search when aborted.
 * @returns {Promise<Array<Object>>} the matching pictures (the response body).
 */
export async function searchPictures(
  text,
  { topN = MAX_SEARCH_RESULTS, query = "", signal } = {},
) {
  const url = `/pictures/search?query=${encodeURIComponent(text)}&limit=${topN}${query ? `&${query}` : ""}`;
  return unwrap(signal ? apiClient.get(url, { signal }) : apiClient.get(url));
}

/**
 * Read one picture's metadata.
 * @param {number|string} id
 * @param {Object} [options]
 * @param {boolean} [options.smartScore=false] - also compute the smart score,
 *   which is markedly more expensive than the plain read.
 * @param {string|number} [options.cacheBuster] - forces a fresh read past any
 *   HTTP cache; pass a changing value only when a stale answer is unacceptable.
 * @param {AbortSignal} [options.signal] - cancels the read when aborted.
 * @returns {Promise<Object>} the metadata (the response body).
 */
export async function getPictureMetadata(
  id,
  { smartScore = false, cacheBuster, signal } = {},
) {
  const params = new URLSearchParams();
  if (smartScore) params.set("smart_score", "true");
  if (cacheBuster != null) params.set("cb", String(cacheBuster));
  const query = params.toString();
  const url = query
    ? `/pictures/${id}/metadata?${query}`
    : `/pictures/${id}/metadata`;
  return unwrap(signal ? apiClient.get(url, { signal }) : apiClient.get(url));
}

/**
 * List the faces detected in a picture.
 * @param {number|string} id
 * @param {Object} [options]
 * @param {AbortSignal} [options.signal] - cancels the read when aborted.
 * @param {number} [options.sourceFaceId] - also gives each face its `likeness`
 *   to this one, null where the two cannot be compared.
 * @returns {Promise<Array<Object>|Object>} the response body: either a bare
 *   array of faces or an object nesting them under `faces`, depending on
 *   server version.
 */
export async function listPictureFaces(id, { signal, sourceFaceId } = {}) {
  const query = sourceFaceId ? `?source_face_id=${sourceFaceId}` : "";
  const url = `/pictures/${id}/faces${query}`;
  return unwrap(signal ? apiClient.get(url, { signal }) : apiClient.get(url));
}

/**
 * List the object detections on a picture.
 * @param {number|string} id
 * @returns {Promise<Array<Object>>} the detection rows (the response body).
 */
export async function listPictureDetections(id) {
  return unwrap(apiClient.get(`/pictures/${id}/detections`));
}

/**
 * Read the text found in a picture (OCR), one entry per word with its box.
 * @param {number|string} id
 * @param {Object} [options]
 * @param {string} [options.query] - the active text search; marks each word
 *   the search matched (`matched: true`). Omitted when no text search is on.
 * @returns {Promise<Object>} `{ state: "none"|"pending"|"read", lines }`, where
 *   `lines` is `[[{ text, box: [x, y, w, h] as fractions, matched }]]`.
 */
export async function getPictureText(id, { query } = {}) {
  const suffix = query ? `?query=${encodeURIComponent(query)}` : "";
  return unwrap(apiClient.get(`/pictures/${id}/text${suffix}`));
}

/**
 * Clear a picture's text and read it again in the background. A
 * `pictures_changed` frame with `fields: ["ocr_text"]` follows when it lands.
 * @param {number|string} id
 * @returns {Promise<Object>} `{ state: "pending" }`.
 */
export async function readPictureText(id) {
  return unwrap(apiClient.post(`/pictures/${id}/text/read`));
}

/**
 * Add a hand-drawn face box to a picture.
 * @param {number|string} id
 * @param {Object} body - `{ bbox: [x1, y1, x2, y2], frame_index }`.
 * @returns {Promise<Object>} the response body.
 */
export async function addPictureFace(id, body) {
  return unwrap(apiClient.post(`/pictures/${id}/face`, body));
}

/**
 * Patch one picture's editable fields.
 * @param {number|string} id
 * @param {Object} body - only the keys to change.
 * @returns {Promise<Object>} the updated picture (the response body).
 */
export async function patchPicture(id, body) {
  return unwrap(apiClient.patch(`/pictures/${id}`, body));
}

/**
 * List the ComfyUI models referenced by pictures in the library.
 * @returns {Promise<Array<{value: string, name: string|null}>>} `value` is
 *   the filter key; `name` is the shelf's name for that model, when it has one.
 */
export async function listComfyuiModels() {
  return unwrap(apiClient.get(`/pictures/comfyui_models`));
}

/**
 * List the ComfyUI LoRAs referenced by pictures in the library.
 * @returns {Promise<Array<{value: string, name: string|null}>>} as
 *   {@link listComfyuiModels}.
 */
export async function listComfyuiLoras() {
  return unwrap(apiClient.get(`/pictures/comfyui_loras`));
}

/**
 * Resolve thumbnail URLs for a batch of pictures.
 * @param {Array<number|string>} ids
 * @returns {Promise<Object>} the response body: picture id → thumbnail record.
 */
export async function getThumbnails(ids) {
  return unwrap(apiClient.post(`/pictures/thumbnails`, { ids }));
}

/**
 * Soft-delete pictures (move them to the scrapheap).
 *
 * Pictures frozen by a locked set are refused and reported in
 * `skipped_locked`; the caller must keep those tiles rather than assume the
 * whole request applied.
 *
 * @param {Array<number|string>} pictureIds
 * @param {string} [batchId] - one gesture id shared across request chunks.
 * @returns {Promise<Object>} the response body, including `skipped_locked`.
 */
export async function deletePictures(pictureIds, batchId) {
  return unwrap(apiClient.delete(`/pictures`, {
    data: { picture_ids: pictureIds },
    ...operationBatchHeaders(batchId),
  }));
}

/**
 * Move pictures into another library.
 *
 * The server copies each one there and then moves it to this library's
 * Scrapheap. `moved` names the pictures that left, and those are the only
 * tiles to drop; `skipped_locked`, `skipped_already_there`,
 * `skipped_scrapheaped` and `failed` say why the others are still here.
 *
 * No timeout: the copy is one request, and a selection of videos outlasts the
 * client's default.
 *
 * @param {Array<number|string>} pictureIds
 * @param {string} libraryUuid - the target's stable id, from the libraries list.
 * @param {string} [batchId] - one gesture id shared across request chunks.
 * @returns {Promise<Object>} `{ library_name, moved_count, moved,
 *   skipped_locked, copied_but_locked, skipped_already_there,
 *   skipped_scrapheaped, failed }`.
 */
export async function movePicturesToLibrary(pictureIds, libraryUuid, batchId) {
  return unwrap(
    apiClient.post(
      `/pictures/move-to-library`,
      { picture_ids: pictureIds, library_uuid: libraryUuid },
      { ...operationBatchHeaders(batchId), timeout: 0 },
    ),
  );
}

/**
 * Rotate pictures in place, by 90° in either direction or by 180°.
 *
 * The file's EXIF orientation tag is rewritten and the bitmap is left alone, so
 * this is not a new picture and nothing is stacked: the same id keeps the same
 * URL and only its bytes move. Owner-only - a share or otherwise scoped token
 * cannot call it at all.
 *
 * The response splits what happened three ways and a caller must read all
 * three: `rotated_picture_ids` (done, thumbnails will regenerate),
 * `unsupported_picture_ids` (the format cannot carry a rotation every renderer
 * agrees on - Filters > Rotate still makes a copy), and `skipped_picture_ids`
 * (a locked set, or the file is missing). `batch_id` groups the whole call as
 * one undo step.
 *
 * @param {Array<number|string>} pictureIds
 * @param {string} direction - `"cw"`, `"ccw"` or `"180"`.
 * @param {string} [batchId] - one gesture id shared across request chunks.
 * @returns {Promise<Object>} the response body.
 */
export async function rotatePictures(pictureIds, direction, batchId) {
  return unwrap(
    apiClient.post(
      `/pictures/rotate`,
      { picture_ids: pictureIds, direction },
      operationBatchHeaders(batchId),
    ),
  );
}

/**
 * Assign, add or remove a project on a set of pictures.
 * @param {Array<number|string>} pictureIds
 * @param {number|string|null} projectId
 * @param {Object} [options]
 * @param {"add"|"remove"} [options.mode] - omitted to SET the project,
 *   replacing whatever was there.
 * @returns {Promise<Object>} the response body.
 */
export async function setPicturesProject(
  pictureIds,
  projectId,
  { mode } = {},
) {
  const body = { picture_ids: pictureIds, project_id: projectId };
  if (mode) body.mode = mode;
  return unwrap(apiClient.patch(`/pictures/project`, body));
}

/**
 * Ask what a permanent scrapheap purge would destroy, before doing it.
 *
 * Callers MUST treat a rejection as "could not verify" and refuse to open the
 * destructive confirm, never as "nothing would be deleted".
 *
 * The response also carries `confirm_token`, a single-use, five-minute proof
 * bound to exactly this selection. `purgeScrapheap` will not delete without it,
 * so this call is a required step, not an optional courtesy.
 *
 * @param {Array<number|string>|null} [ids=null] - null means the whole heap.
 * @returns {Promise<Object>} the counts, the protected-file list, and
 *   `confirm_token`.
 */
export async function previewScrapheapDelete(
  ids = null,
) {
  return unwrap(apiClient.post(
    `/pictures/scrapheap/delete-preview`,
    { ids },
  ));
}

/**
 * Permanently delete pictures from the scrapheap.
 *
 * Omitting `pictureIds` empties the whole heap. Protected pictures are kept
 * unless `includeProtected` is set, and locked ones are always kept and
 * reported in `skipped_locked`.
 *
 * `confirmToken` is REQUIRED and comes from `previewScrapheapDelete` for the
 * same selection. The type-to-confirm dialog is a client control that proves
 * nothing to the server, so the server mints its own single-use confirmation
 * with the destruction preview and refuses this call without it (400 when it is
 * missing, 409 when it is spent, expired, or for a different selection).
 *
 * The route answers only when every picture is gone, which for a large heap
 * takes longer than the client's default timeout, so the request has none.
 *
 * @param {Object} [options]
 * @param {Array<number|string>} [options.pictureIds]
 * @param {boolean} [options.includeProtected=false]
 * @param {string} options.confirmToken - from the matching preview.
 * @returns {Promise<Object>} the response body, including `skipped_locked`.
 */
export async function purgeScrapheap({
  pictureIds,
  includeProtected = false,
  confirmToken,
} = {}) {
  const data = {
    include_protected: includeProtected,
    confirm_token: confirmToken,
  };
  if (pictureIds) data.picture_ids = pictureIds;
  return unwrap(apiClient.delete(`/pictures/scrapheap`, { data, timeout: 0 }));
}

/**
 * Restore pictures from the scrapheap; omit the ids to restore all of them.
 * Like the purge, the route answers only when it has finished, so the request
 * has no client timeout.
 * @param {Array<number|string>} [pictureIds]
 * @returns {Promise<Object>} the response body.
 */
export async function restoreScrapheap(pictureIds) {
  return unwrap(apiClient.post(
    `/pictures/scrapheap/restore`,
    pictureIds ? { picture_ids: pictureIds } : undefined,
    { timeout: 0 },
  ));
}

/**
 * Ask the server host to reveal a picture in its desktop file manager.
 *
 * Fails on a headless or remote server, which has no file manager to open.
 *
 * @param {number|string} id
 * @returns {Promise<Object>} the response body.
 */
export async function openPictureLocation(id) {
  return unwrap(apiClient.post(`/pictures/${id}/open-location`));
}

/**
 * The apps the server's operating system offers for a picture's file type,
 * editors first (`GET /open-with`). Loopback only.
 *
 * @param {number|string} id
 * @returns {Promise<{apps: Array<{id: string, name: string, default: boolean, editor: boolean}>, other: boolean}>}
 */
export async function listOpenWithApps(id) {
  return unwrap(apiClient.get(`/open-with`, { params: { picture_id: id } }));
}

/**
 * Open an edit copy of a picture in an app from {@link listOpenWithApps}, or
 * in the OS's own chooser. Saving the copy there imports the edit stacked on
 * the original. Loopback only.
 *
 * @param {number|string} id
 * @param {{appId?: string, other?: boolean}} choice
 * @returns {Promise<{session: string, app_name: string|null}>}
 */
export async function openPictureWith(id, { appId, other } = {}) {
  return unwrap(
    apiClient.post(
      `/open-with`,
      other ? { picture_id: id, other: true } : { picture_id: id, app_id: appId },
    ),
  );
}

/**
 * Queue object detection over a set of pictures.
 *
 * Runs as a background GPU task: this resolves once the work is accepted, and
 * the results arrive over the websocket.
 *
 * @param {Array<number|string>} pictureIds
 * @param {string} prompt
 * @returns {Promise<Object>} the response body.
 */
export async function detectPictures(pictureIds, prompt) {
  return unwrap(apiClient.post(`/pictures/detect`, {
    picture_ids: pictureIds,
    prompt,
  }));
}

/**
 * Queue a fresh face detection for pictures; people stay with their faces.
 * @param {number[]} pictureIds
 * @param {Object} [options]
 * @param {boolean} [options.sensitive] - detect at a lower confidence.
 * @returns {Promise<Object>} the response body.
 */
export async function detectFaces(pictureIds, { sensitive = false } = {}) {
  return unwrap(apiClient.post(`/pictures/detect`, {
    picture_ids: pictureIds,
    target: "faces",
    sensitive,
  }));
}

/**
 * List the installed picture plugins.
 * @returns {Promise<Object>} the response body, whose `plugins` is the list.
 */
export async function listPicturePlugins() {
  return unwrap(apiClient.get(`/pictures/plugins`));
}

/**
 * Run a picture plugin over a set of pictures.
 *
 * No timeout: the run is one request, and a model plugin's first download or
 * a large selection takes minutes. The server would finish and import the
 * outputs after the client had already reported a failure.
 *
 * @param {string} name - the plugin's name (URL-encoded here).
 * @param {Object} body - `picture_ids`, `parameters`, optional `captions`,
 *   and whether to `stack` the outputs with their sources.
 * @returns {Promise<Object>} the response body.
 */
export async function runPicturePlugin(name, body) {
  return unwrap(apiClient.post(
    `/pictures/plugins/${encodeURIComponent(name)}`,
    body,
    { timeout: 0 },
  ));
}

/**
 * Render a selection's mask on one picture: the Edit tab's preview of the MASK
 * a run with this selection hands its workflow.
 * @param {number|string} id
 * @param {Object} selection - `{version, steps, refine}`, see
 *   `pixlstash/services/edit_selection.py`.
 * @param {{signal?: AbortSignal}} [options]
 * @returns {Promise<Blob>} a greyscale PNG the size of the picture.
 */
export async function renderPictureMask(id, selection, { signal } = {}) {
  return unwrap(apiClient.post(`/pictures/${id}/mask`, selection, {
    responseType: "blob",
    signal,
  }));
}

/**
 * Re-run tagging on one picture, replacing its generated tags.
 * @param {number|string} id
 * @param {Object} [body] - `{ model }` to pick a tagger, or empty for the
 *   configured one.
 * @returns {Promise<Object>} the response body.
 */
export async function resetPictureTags(id, body = {}) {
  return unwrap(apiClient.post(
    `/pictures/${id}/reset_tags`,
    body,
  ));
}

/**
 * Re-run captioning on one picture, replacing its description.
 * @param {number|string} id
 * @param {Object} [body] - `{ model }` to pick a captioner.
 * @returns {Promise<Object>} the response body.
 */
export async function resetPictureDescription(
  id,
  body = {},
) {
  return unwrap(apiClient.post(
    `/pictures/${id}/reset_description`,
    body,
  ));
}

/**
 * Re-run tagging on many pictures in one request. The backend marks them and
 * the background tagger batches them; nothing is queued per picture.
 * @param {Array<number|string>} pictureIds
 * @param {Object} [body] - `{ model }` to pick a tagger.
 * @returns {Promise<Object>} the response body: `count` marked.
 */
export async function resetPicturesTags(pictureIds, body = {}) {
  return unwrap(apiClient.post(
    "/pictures/reset_tags",
    { ...body, picture_ids: pictureIds },
  ));
}

/**
 * Re-run captioning on many pictures in one request; see `resetPicturesTags`.
 * @param {Array<number|string>} pictureIds
 * @param {Object} [body] - `{ model }` to pick a captioner.
 * @returns {Promise<Object>} the response body: `count` marked.
 */
export async function resetPicturesDescriptions(pictureIds, body = {}) {
  return unwrap(apiClient.post(
    "/pictures/reset_description",
    { ...body, picture_ids: pictureIds },
  ));
}

/**
 * Remove tags the model could not possibly be right about.
 * @param {Array<number|string>} pictureIds
 * @param {Object} filters - the scope the caller is viewing.
 * @returns {Promise<Object>} the response body: `count` and the `removed`
 *   picture/tag pairs, which are what an undo restores.
 */
export async function clearImpossibleTags(pictureIds, filters) {
  return unwrap(apiClient.post(
    `/pictures/impossible-tags/clear`,
    { picture_ids: pictureIds, filters },
  ));
}

/**
 * Put back the picture/tag pairs a previous clear removed.
 * @param {Array<Object>} pairs - as returned by {@link clearImpossibleTags}.
 * @returns {Promise<Object>} the response body.
 */
export async function restoreImpossibleTags(pairs) {
  return unwrap(apiClient.post(
    `/pictures/impossible-tags/restore`,
    { pairs },
  ));
}

/**
 * Write scores for a signed-in owner.
 * @param {Object} scores - picture id → score.
 * @param {Object} [options]
 * @param {boolean} [options.onlyUnscored=false] - leave already-scored
 *   pictures alone.
 * @returns {Promise<Object>} the response body.
 */
export async function applyScores(
  scores,
  { onlyUnscored = false } = {},
) {
  return unwrap(apiClient.post(`/pictures/apply-scores`, {
    scores,
    only_unscored: onlyUnscored,
  }));
}

/**
 * Mark or unmark pictures as the owner's favourites.
 * @param {Array<number|string>} pictureIds
 * @param {boolean} favourite - true marks, false unmarks.
 * @returns {Promise<{updated_ids: number[]}>} the response body.
 */
export async function setPicturesFavourite(pictureIds, favourite) {
  return unwrap(
    apiClient.post(`/pictures/favourite`, {
      picture_ids: pictureIds,
      favourite,
    }),
  );
}

/**
 * Read the scores collected from this guest session.
 * @returns {Promise<Object>} the response body, whose `scores` maps picture id
 *   to score.
 */
export async function getGuestScores() {
  return unwrap(apiClient.get(`/pictures/guest-scores`));
}

/**
 * Submit scores from a guest (share-token) session.
 * @param {Object} payload - `session_id`, `set_cookie`, and `scores`.
 * @returns {Promise<Object>} the response body.
 */
export async function submitGuestScores(payload) {
  return unwrap(apiClient.post(`/pictures/guest-scores`, payload));
}

/**
 * Start a ZIP export of a picture selection or filter scope.
 *
 * Exporting is a background task: this returns a `task_id` to poll with
 * {@link getExportStatus}, which eventually yields a `download_url` for
 * {@link downloadExport}.
 *
 * A selection's ids go in the request body: one `id=` per picture in the URL
 * can make it longer than a proxy accepts (#3496).
 *
 * @param {string} [query=""] - pre-encoded filter and option query string.
 * @param {Array<number|string>|null} [pictureIds=null] - the selection's ids,
 *   or null to export what `query` names.
 * @returns {Promise<Object>} the response body, whose `task_id` drives polling.
 */
export async function startExport(query = "", pictureIds = null) {
  const url = query ? `/pictures/export?${query}` : `/pictures/export`;
  if (pictureIds) {
    return unwrap(apiClient.post(url, { picture_ids: pictureIds }));
  }
  return unwrap(apiClient.get(url));
}

/**
 * Start a folder export of a picture selection or filter scope (#291).
 *
 * The local-owner counterpart to {@link startExport}: instead of packaging a
 * ZIP to download, the server writes the pictures straight into a folder on
 * its own disk (`destination`, part of `query`) and opens it in the host
 * file manager once done. Poll the same {@link getExportStatus}; a completed
 * folder export never gets a `download_url`.
 *
 * @param {string} query - pre-encoded filter and option query string,
 *   including `destination`.
 * @param {Array<number|string>|null} [pictureIds=null] - the selection's ids,
 *   sent in the body as {@link startExport} sends them, or null to export
 *   what `query` names.
 * @returns {Promise<Object>} the response body, whose `task_id` drives polling.
 */
export async function startFolderExport(query, pictureIds = null) {
  if (pictureIds) {
    return unwrap(apiClient.post(`/pictures/export/folder/selection?${query}`, {
      picture_ids: pictureIds,
    }));
  }
  return unwrap(apiClient.post(`/pictures/export/folder?${query}`));
}

/**
 * Stage share-ready copies of pictures on the server host (#2417).
 *
 * Generation data is stripped unless `keep_generation_data` is set;
 * `link_originals` hands over the originals as hard links instead. Loopback
 * owner only: the answer is host paths, for the desktop app to hand to the
 * clipboard or a drag (integration_architecture.md §2.5).
 *
 * @param {Array<number|string>} pictureIds
 * @param {Object} [options] - `keep_generation_data`, `max_long_edge`,
 *   `watermark`, `file_names`.
 * @returns {Promise<{batch: string, directory: string, files: Array<Object>,
 *   skipped: Array<{picture_id, reason}>}>}
 */
export async function makeShareCopies(pictureIds, options = {}) {
  return unwrap(
    apiClient.post(
      `/pictures/share-copies`,
      { picture_ids: pictureIds, ...options },
      // A stripped copy of a whole view is gigabytes to write; the default
      // minute is too short.
      { timeout: 5 * 60 * 1000 },
    ),
  );
}

/**
 * Poll a running export.
 * @param {string} taskId
 * @returns {Promise<Object>} the response body: `status`, `processed`,
 *   `total`, and once complete, `download_url`.
 */
export async function getExportStatus(taskId) {
  return unwrap(apiClient.get(`/pictures/export/status`, {
    params: { task_id: taskId },
  }));
}

/**
 * Stop a running export (Abort), or drop one that has already ended.
 * @param {string} taskId
 * @returns {Promise<Object>} the response body: the task's `status` when the
 *   cancel arrived.
 */
export async function cancelExport(taskId) {
  return unwrap(apiClient.post(
    `/pictures/export/cancel/${encodeURIComponent(taskId)}`,
  ));
}

/**
 * Download a finished export.
 *
 * This is the one read whose response METADATA matters: the server names the
 * ZIP in `Content-Disposition`, and a body-only return would silently rename
 * every download to the fallback. The header is parsed here so the envelope
 * still does not escape this layer.
 *
 * No timeout: a request timeout counts the whole body, and a large archive
 * takes longer than the client's default to arrive.
 *
 * @param {string} downloadUrl - the path from {@link getExportStatus}.
 * @returns {Promise<{blob: Blob, filename: string}>} the archive and the name
 *   the server gave it (falling back to `pixlstash_export.zip`).
 */
export async function downloadExport(downloadUrl) {
  const res = await apiClient.get(`${downloadUrl}`, {
    responseType: "blob",
    timeout: 0,
  });
  let filename = "pixlstash_export.zip";
  const disposition = res.headers["content-disposition"];
  if (disposition) {
    // A name that URL quoting changes (a space, an accent) comes only as
    // filename*=utf-8''<percent-encoded>.
    const encoded = disposition.match(/filename\*=utf-8''([^;]+)/i);
    const plain = disposition.match(/filename="?([^";]+)"?/);
    if (encoded) filename = decodeURIComponent(encoded[1]);
    else if (plain) filename = plain[1];
  }
  return { blob: res.data, filename };
}

/**
 * Download one picture's original media bytes.
 *
 * No timeout, as for {@link downloadExport}: a long video takes longer than
 * the client's default to arrive.
 *
 * @param {number|string} id
 * @param {string} format - file extension without a leading dot.
 * @param {Object} [options]
 * @param {number|string} [options.version] - pixel hash cache-buster.
 * @returns {Promise<Blob>} the picture media.
 */
export async function downloadPicture(
  id,
  format,
  { version } = {},
) {
  const ext = String(format || "").replace(/^\./, "").toLowerCase();
  if (!id || !ext) throw new Error("Picture id and format are required");
  // `original=1` asks for the stored bytes. Without it the server sends a
  // format no browser draws (HEIC, TIFF) as the JPEG or PNG it displays.
  const params = new URLSearchParams({ original: "1" });
  if (version !== undefined && version !== null) {
    params.set("v", String(version));
  }
  return unwrap(apiClient.get(
    `/pictures/${id}.${encodeURIComponent(ext)}?${params}`,
    { responseType: "blob", timeout: 0 },
  ));
}

/**
 * Read library statistics for a filtered scope.
 *
 * The stats endpoint is deliberately sectioned: the caller asks for the parts
 * it is about to render via `include`, because the heavy sections
 * (co-occurrences, confidence histograms) cost far more than the summary.
 *
 * `query` is the caller's already-encoded filter string, which the sidebar
 * shares with the grid so both describe the same scope; `params` carries the
 * per-call section selectors on top of it.
 *
 * @param {string} [query=""] - pre-encoded filter query string, no leading `?`.
 * @param {Object} [params] - extra query params (`include`, `only_penalised`,
 *   `confidence_tag`, ...), encoded by Axios.
 * @returns {Promise<Object>} the statistics (the response body).
 */
export async function getPictureStats(query = "", params) {
  const url = query ? `/pictures/stats?${query}` : "/pictures/stats";
  return unwrap(apiClient.get(url, params ? { params } : undefined));
}

/**
 * Discard the guest scores collected in this browser session.
 * @returns {Promise<Object>} the response body.
 */
export async function clearGuestScoreSession() {
  return unwrap(apiClient.delete("/pictures/guest-scores/session"));
}

/**
 * Fetch a specific set of pictures by id.
 *
 * The ids go out as a repeated `id` query param, and the server is free to
 * return them in any order (and to omit ones the caller may not see), so
 * callers that need the requested order re-index the result themselves.
 *
 * @param {Array<number|string>} ids
 * @param {Object} [options]
 * @param {string} [options.fields] - projection, e.g. `"grid"`; omitted for
 *   the full record.
 * @param {boolean} [options.onlyDeleted] - read them from the Scrapheap.
 * @param {string} [options.viewQuery] - a listing query string to narrow the
 *   ids by (the grid's own view): only ids the view would list come back.
 * @param {AbortSignal} [options.signal] - cancels the read when aborted.
 * @returns {Promise<Array<Object>>} the pictures (the response body).
 */
export async function listPicturesByIds(
  ids,
  { fields, onlyDeleted, viewQuery, signal } = {},
) {
  const params = new URLSearchParams(viewQuery);
  ids.forEach((id) => params.append("id", String(id)));
  if (fields) params.set("fields", fields);
  if (onlyDeleted) params.set("only_deleted", "true");
  const url = `/pictures?${params.toString()}`;
  return unwrap(signal ? apiClient.get(url, { signal }) : apiClient.get(url));
}

/**
 * Read the region of a picture that explains an anomalous tag.
 *
 * Rejects with the raw Axios error for a tag outside the tagger vocabulary
 * (404/422) or an unavailable model (503), so the caller can cache the miss
 * rather than retry.
 *
 * @param {number|string} pictureId
 * @param {string} tag
 * @returns {Promise<Object>} the region (the response body).
 */
export async function getAnomalyRegion(pictureId, tag) {
  return unwrap(apiClient.get(`/pictures/${pictureId}/anomaly_region`, {
    params: { tag },
  }));
}
