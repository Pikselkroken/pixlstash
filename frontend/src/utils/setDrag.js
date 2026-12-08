// Set tabs on grid cards, and dragging a set onto a picture (#3320).
//
// A card shows each set its picture is in as a tab in the set's colour. A set
// can be dragged from a sidebar row or from a tab onto a card to add the
// picture to it. The drag carries its own marker type (`SET_DRAG_MIME`), so it
// never reads as a picture drag or a stack reorder.

import { ref } from "vue";
import { SET_DRAG_MIME, setInternalDragPayload } from "./media.js";

/** Collapsed tabs shown before the last one turns into `+N`. */
export const MAX_SET_TABS = 4;

/**
 * The set being dragged right now, or null.
 *
 * A drop target can read only the drag's *types* during dragover, never its
 * payload. Both drag sources are in this window, so they record the set here
 * and a card can say "Already in Favourites" before the drop.
 */
export const activeSetDrag = ref(null);

/** True when the drag carries a picture set. */
export function isSetDrag(dataTransfer) {
  const types = dataTransfer?.types ? Array.from(dataTransfer.types) : [];
  return types.includes(SET_DRAG_MIME);
}

/**
 * Start dragging a set.
 *
 * @param {DragEvent} event - the dragstart event.
 * @param {Object} set - the set row (`id`, `name`, `set_color`, `locked`).
 */
export function startSetDrag(event, set) {
  const dt = event?.dataTransfer;
  if (!dt || !set?.id) return;
  setInternalDragPayload(dt, { type: "picture-set", setId: set.id });
  // A drop adds the picture; the source keeps its own membership.
  dt.effectAllowed = "copy";
  activeSetDrag.value = {
    id: set.id,
    name: set.name || "Picture set",
    color: set.set_color || null,
    icon: set.set_icon || null,
    locked: Boolean(set.locked),
  };
}

/** End the set drag, dropped or not. */
export function endSetDrag() {
  activeSetDrag.value = null;
}

/**
 * Whether a glyph on a fill of `hex` takes the dark ink or the light one.
 *
 * Above a relative luminance of 0.179, dark text contrasts better than light
 * text; below it, light does. That is where black and white tie, and the two
 * inks (`dark-surface`, `on-dark-surface`) sit close to black and white.
 *
 * @param {string|null} hex - a `#rrggbb` set colour.
 * @returns {"dark"|"light"}
 */
export function setTabInk(hex) {
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || ""));
  if (!m) return "light";
  const channel = (i) => {
    const c = parseInt(m[1].slice(i, i + 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  const luminance =
    0.2126 * channel(0) + 0.7152 * channel(2) + 0.0722 * channel(4);
  return luminance > 0.179 ? "dark" : "light";
}

/**
 * The sets a card shows, in the order of `setIds`.
 *
 * Unknown sets (another project's, a deleted one), the internal reference
 * sets and the sets being viewed are left out: inside "Favourites" a heart on
 * every card says nothing.
 *
 * @param {Array<number>|undefined} setIds - the picture's `set_ids`.
 * @param {Map<number, Object>} setsById - the set rows the sidebar lists.
 * @param {Array<number>} [hiddenIds=[]] - the sets being viewed.
 * @returns {Array<Object>} the set rows to draw.
 */
export function cardSets(setIds, setsById, hiddenIds = []) {
  if (!Array.isArray(setIds) || !setIds.length) return [];
  const hidden = new Set(hiddenIds.map(Number));
  const result = [];
  for (const id of setIds) {
    const set = setsById.get(Number(id));
    if (!set || set.reference_character || hidden.has(Number(id))) continue;
    result.push(set);
  }
  return result;
}

/**
 * Why a set cannot be dropped on these pictures, or null when it can.
 *
 * @param {Object} drag - `activeSetDrag`'s value.
 * @param {Array<Object>} targets - the pictures the drop would add.
 * @returns {string|null} the refusal, worded like the sidebar's.
 */
export function setDropRefusal(drag, targets) {
  if (!drag) return null;
  if (drag.locked) return `${drag.name} is locked`;
  const missing = targets.filter(
    (img) => !(img?.set_ids || []).map(Number).includes(Number(drag.id)),
  );
  if (!missing.length) return `Already in ${drag.name}`;
  return null;
}

// Membership changes made from this window. The grid patches its cards'
// `set_ids` from these, because the server's echo of this tab's own change is
// suppressed (useGridRealtimeSync) and the tabs would otherwise wait for the
// next fetch.
const membershipListeners = new Set();

/**
 * Listen for set membership changes made in this window.
 *
 * @param {(change: {setId: number, pictureIds: number[], added: boolean}) => void} fn
 * @returns {() => void} stop listening.
 */
export function onSetMembershipChange(fn) {
  membershipListeners.add(fn);
  return () => membershipListeners.delete(fn);
}

/** Tell the listeners that pictures joined or left a set. */
export function notifySetMembershipChange(setId, pictureIds, added) {
  const change = {
    setId: Number(setId),
    pictureIds: (pictureIds || []).map(Number).filter(Number.isFinite),
    added: Boolean(added),
  };
  for (const fn of membershipListeners) {
    try {
      fn(change);
    } catch (err) {
      console.error("A set membership listener failed", change, err);
    }
  }
}

// A tab can be unmounted mid-drag (the grid is virtualised), and then its
// dragend never fires. Any drag ending anywhere ends the set drag too.
if (typeof window !== "undefined") {
  window.addEventListener("dragend", endSetDrag, true);
  window.addEventListener("drop", () => setTimeout(endSetDrag), true);
}
