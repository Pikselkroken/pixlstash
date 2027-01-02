// The server refuses a request that names too many pictures. These are its
// per-request limits (`pixlstash/routes/pictures/_crud.py`), and the one way a
// larger selection is split to fit them.

/** `ROTATE_MAX_IDS`: every picture is a file rewrite. */
export const ROTATE_MAX_IDS = 200;

/** `DETECT_MAX_IDS`: object detection and "Detect faces again". */
export const DETECT_MAX_IDS = 1000;

/**
 * Split ids into request-sized pieces, in order.
 *
 * @param {Array<number|string>} ids
 * @param {number} size - the most ids one request may carry.
 * @returns {Array<Array<number|string>>}
 */
export function requestChunks(ids, size) {
  const chunks = [];
  for (let i = 0; i < ids.length; i += size) chunks.push(ids.slice(i, i + size));
  return chunks;
}
