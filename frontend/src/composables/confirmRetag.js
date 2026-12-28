import { useConfirm } from "./useConfirm";

// What a retag does with the tags a picture has; the ids are the `mode` of
// `resetPicturesTags`. Replacing deletes the tags the tagger wrote and the ones
// of unknown origin (tags from before tag sources were recorded). Tags a person
// added or confirmed, and tags read from caption files, stay. Older hand-added
// tags still go, so every retag gesture asks first.
export const RETAG_MODES = [
  { id: "replace", label: "Replace the tags PixlStash gave" },
  { id: "add", label: "Add new tags and keep the old ones" },
  { id: "untagged", label: "Only tag pictures without tags" },
];

// The mode picked with "Don't show this again". Per browser, like the warning
// before it; Settings > Tagging changes it or asks again. Whoever hid the
// warning before there were modes is asked once more.
const MODE_KEY = "pixlstash:retagMode";

/** The mode every retag uses without asking, or null while each one asks. */
export function storedRetagMode() {
  try {
    const mode = window.localStorage?.getItem(MODE_KEY);
    return RETAG_MODES.some((m) => m.id === mode) ? mode : null;
  } catch (err) {
    console.warn("Could not read how to retag, so asking:", err);
    return null;
  }
}

/** Retag with `mode` from now on; null asks every time. */
export function storeRetagMode(mode) {
  try {
    if (mode) window.localStorage?.setItem(MODE_KEY, mode);
    else window.localStorage?.removeItem(MODE_KEY);
  } catch (err) {
    console.warn("Could not save how to retag:", mode, err);
  }
}

/**
 * Ask how to retag `count` pictures.
 * @param {number} count
 * @returns {Promise<string|false>} the mode to retag with, or false to leave it.
 */
export function confirmRetag(count) {
  const stored = storedRetagMode();
  if (stored) return Promise.resolve(stored);
  const many = count !== 1;
  const them = many ? "them" : "it";
  const messages = {
    replace: `This removes the tags PixlStash gave ${them} and tags ${them} again. Tags you add or confirm yourself are kept, and so are tags read from caption files. Tags from before this version are removed too.`,
    add: `This tags ${them} again and adds the tags that are new. No tag is removed.`,
    untagged: "Pictures that have a tag already are left as they are.",
  };
  return useConfirm().confirm({
    title: many ? `Retag ${count} pictures?` : "Retag this picture?",
    choices: RETAG_MODES.map((mode) => ({
      ...mode,
      message: messages[mode.id],
      danger: mode.id === "replace",
    })),
    confirmLabel: "Retag",
    onDontShowAgain: storeRetagMode,
  });
}

/**
 * What to say about the pictures an "untagged" retag passed over.
 * @param {number} count
 * @returns {string} empty when there are none.
 */
export function alreadyTagged(count) {
  if (count <= 0) return "";
  return count === 1
    ? "1 picture already has tags and stays as it is."
    : `${count} pictures already have tags and stay as they are.`;
}
