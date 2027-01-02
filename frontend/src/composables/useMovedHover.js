import { onBeforeUpdate, onUpdated } from "vue";

const isUnderPointer = (el) => el.matches(":hover");

/** The elements below `root` that the pointer is on, innermost first. */
function elementsUnderPointer(root) {
  const found = [];
  let el = root && isUnderPointer(root) ? root : null;
  while ((el = el && Array.from(el.children).find(isUnderPointer))) {
    found.unshift(el);
  }
  return found;
}

/**
 * Send the `mouseleave` that the browser leaves out when a list is reordered.
 *
 * To move a keyed card, Vue takes its element out of the page and puts it back
 * somewhere else. The pointer is then no longer on the card, but no event says
 * so: a tip that was about to open still opens, and a hovered video plays on.
 * A card that lands under the pointer again does get its `mouseenter`.
 *
 * Call it in the component whose template holds the `v-for`.
 *
 * @param {import("vue").Ref<HTMLElement|null>} container - Holds the cards.
 */
export function useMovedHover(container) {
  let under = null;
  onBeforeUpdate(() => {
    // The list can be drawn twice before `onUpdated` runs. The first drawing
    // may already have moved the card, so the first answer is the one to keep.
    under ??= elementsUnderPointer(container.value);
  });
  onUpdated(() => {
    const left = under.filter((el) => el.isConnected && !isUnderPointer(el));
    under = null;
    for (const el of left) el.dispatchEvent(new MouseEvent("mouseleave"));
  });
}
