import { useConfirm } from "./useConfirm";

/**
 * Past this many pictures a tag removal asks first (#3323). Undo reverses it,
 * but a change this far beyond what is on screen gets one look.
 * ponytail: a fixed guess, as the plan says; make it a setting if it chafes.
 */
export const LARGE_REMOVAL = 500;

// ponytail: per browser, like confirmRetag, with no control to bring it back.
const HIDE_KEY = "pixlstash:hideLargeTagRemovalWarning";

function isHidden() {
  try {
    return window.localStorage?.getItem(HIDE_KEY) === "true";
  } catch (err) {
    console.warn("Could not read the tag removal warning preference:", err);
    return false;
  }
}

function hide() {
  try {
    window.localStorage?.setItem(HIDE_KEY, "true");
  } catch (err) {
    console.warn("Could not save the tag removal warning preference:", err);
  }
}

/**
 * Ask once before removing tags from more than {@link LARGE_REMOVAL} pictures.
 *
 * One call per gesture: removing several selected chips asks once, not once
 * per tag.
 *
 * @param {Array<{label: string, count: number, locked?: number}>} tags - the
 *   chips being removed, with how many pictures carry each and how many of
 *   those a locked set freezes.
 * @returns {Promise<boolean>} true when the removal should go ahead.
 */
export function confirmTagRemoval(tags) {
  const count = Math.max(0, ...tags.map((t) => Number(t.count) || 0));
  if (count <= LARGE_REMOVAL || isHidden()) return Promise.resolve(true);
  const locked = Math.max(0, ...tags.map((t) => Number(t.locked) || 0));
  const n = count.toLocaleString();
  // The button names what changes: the locked pictures stay as they are.
  const changes = Math.max(
    0,
    ...tags.map((t) => (Number(t.count) || 0) - (Number(t.locked) || 0)),
  ).toLocaleString();
  const one = tags.length === 1;
  let lockedSentence = "";
  if (locked === 1) lockedSentence = " 1 is in a locked set and stays as it is.";
  else if (locked) {
    lockedSentence = ` ${locked.toLocaleString()} are in a locked set and stay as they are.`;
  }
  return useConfirm().confirm({
    title: one
      ? `Remove “${tags[0].label}” from ${n} pictures?`
      : `Remove ${tags.length} tags from up to ${n} pictures?`,
    message:
      (one
        ? "The tag goes from every selected picture. The tagger will not add it back."
        : "The tags go from every selected picture. The tagger will not add them back.") +
      " You can undo this with Ctrl+Z." +
      lockedSentence,
    confirmLabel: `Remove from ${changes}`,
    danger: true,
    onDontShowAgain: hide,
    dontShowAgainLabel: "Don't ask again for large removals",
  });
}
