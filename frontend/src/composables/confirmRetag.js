import { useConfirm } from "./useConfirm";

// Retag deletes the tags the tagger wrote and the ones of unknown origin (tags
// from before tag sources were recorded). Tags a person added or confirmed, and
// tags read from caption files, stay. Older hand-added tags still go, so every
// retag gesture asks first.
// ponytail: dismissal lives in localStorage, so it is per browser and has no
// "reset warnings" control; move it to user config if one is ever built.
const HIDE_KEY = "pixlstash:hideRetagWarning";

function isHidden(hideKey) {
  try {
    return window.localStorage?.getItem(hideKey) === "true";
  } catch (err) {
    console.warn(`Could not read the warning preference ${hideKey}:`, err);
    return false;
  }
}

function hide(hideKey) {
  try {
    window.localStorage?.setItem(hideKey, "true");
  } catch (err) {
    console.warn(`Could not save the warning preference ${hideKey}:`, err);
  }
}

/**
 * Ask a danger question the person can switch off with "Don't show this again".
 * @param {string} hideKey - the localStorage key that remembers the switch.
 * @param {Object} options - as `useConfirm().confirm` takes them.
 * @returns {Promise<boolean>} true when confirmed, or when switched off.
 */
export function confirmUnlessHidden(hideKey, options) {
  if (isHidden(hideKey)) return Promise.resolve(true);
  return useConfirm().confirm({
    ...options,
    danger: true,
    onDontShowAgain: () => hide(hideKey),
  });
}

/**
 * Ask before retagging `count` pictures.
 * @param {number} count
 * @returns {Promise<boolean>} true when the retag should go ahead.
 */
export function confirmRetag(count) {
  const many = count !== 1;
  return confirmUnlessHidden(HIDE_KEY, {
    title: many ? `Retag ${count} pictures?` : "Retag this picture?",
    message: `This removes the tags PixlStash gave ${many ? "them" : "it"} and tags ${many ? "them" : "it"} again. Tags you add or confirm yourself are kept, and so are tags read from caption files. Tags from before this version are removed too.`,
    confirmLabel: "Retag",
  });
}
