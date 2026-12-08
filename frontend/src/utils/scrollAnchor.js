/**
 * Keep the grid on the same picture, not the same pixel, across a list change.
 *
 * A stack folds many tiles into one, so after the change the old `scrollTop`
 * shows other pictures. Instead, remember the first picture on screen and put
 * it back under the same pixel. When that picture has left the list (it went
 * into the new stack), use the nearest earlier picture that is still there:
 * that is the new stack's cover, or what stood before it.
 */
import { getPictureId } from "./media.js";

// ponytail: walking back further than this falls back to the old pixel.
const MAX_FALLBACKS = 2000;

/**
 * Remember where the view is, as pictures.
 *
 * @param {Array<Object>} images - the grid list before the change.
 * @param {(index: number) => number|null} topOf - pixel top of item `index`.
 * @param {number} scrollTop - the scroller's current position.
 * @returns {Array<{id: *, offset: number}>|null} candidates, first one on
 *   screen first, then each earlier picture; null when there is nothing to
 *   hold on to.
 */
export function captureScrollAnchor(images, topOf, scrollTop) {
  if (!Array.isArray(images) || !images.length || !(scrollTop > 0)) {
    return null;
  }
  let first = -1;
  for (let i = 0; i < images.length; i += 1) {
    const top = topOf(i);
    if (top === null) return null;
    if (top >= scrollTop) {
      first = i;
      break;
    }
  }
  if (first < 0) first = images.length - 1;
  const candidates = [];
  for (let i = first; i >= 0 && candidates.length < MAX_FALLBACKS; i -= 1) {
    const id = getPictureId(images[i]?.id);
    if (id === null) continue;
    const top = topOf(i);
    if (top === null) break;
    candidates.push({ id, offset: top - scrollTop });
  }
  return candidates.length ? candidates : null;
}

/**
 * Where to scroll so the remembered picture is back in its place.
 *
 * A picture that was above the top of the view (a fallback) is put at the top,
 * so the new stack is what the person sees.
 *
 * @param {Array<{id: *, offset: number}>|null} candidates
 * @param {Array<Object>} images - the grid list after the change.
 * @param {(index: number) => number|null} topOf - pixel top in the new layout.
 * @returns {number|null} the new `scrollTop`, or null when nothing matched.
 */
export function resolveScrollAnchor(candidates, images, topOf) {
  if (!Array.isArray(candidates) || !candidates.length) return null;
  if (!Array.isArray(images) || !images.length) return null;
  const indexById = new Map();
  images.forEach((img, i) => {
    const id = getPictureId(img?.id);
    if (id !== null && !indexById.has(id)) indexById.set(id, i);
  });
  for (const { id, offset } of candidates) {
    const index = indexById.get(id);
    if (index === undefined) continue;
    const top = topOf(index);
    if (top === null) return null;
    return Math.max(0, top - Math.max(0, offset));
  }
  return null;
}
