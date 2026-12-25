import { useConfirm } from "./useConfirm";

// Retag deletes the tags the tagger wrote and the ones of unknown origin (tags
// from before tag sources were recorded). Tags a person added or confirmed, and
// tags read from caption files, stay. Older hand-added tags still go, so every
// retag gesture asks first.
// ponytail: dismissal lives in localStorage, so it is per browser and has no
// "reset warnings" control; move it to user config if one is ever built.
const HIDE_KEY = "pixlstash:hideRetagWarning";

function isHidden() {
  try {
    return window.localStorage?.getItem(HIDE_KEY) === "true";
  } catch (err) {
    console.warn("Could not read the retag warning preference:", err);
    return false;
  }
}

function hide() {
  try {
    window.localStorage?.setItem(HIDE_KEY, "true");
  } catch (err) {
    console.warn("Could not save the retag warning preference:", err);
  }
}

/**
 * Ask before retagging `count` pictures.
 * @param {number} count
 * @returns {Promise<boolean>} true when the retag should go ahead.
 */
export function confirmRetag(count) {
  if (isHidden()) return Promise.resolve(true);
  const many = count !== 1;
  return useConfirm().confirm({
    title: many ? `Retag ${count} pictures?` : "Retag this picture?",
    message: `This removes the tags PixlStash gave ${many ? "them" : "it"} and tags ${many ? "them" : "it"} again. Tags you add or confirm yourself are kept, and so are tags read from caption files. Tags from before this version are removed too.`,
    confirmLabel: "Retag",
    danger: true,
    onDontShowAgain: hide,
  });
}
