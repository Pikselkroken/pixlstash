// The server's own explanation for a refusal, for the 70-odd places that show
// one.
//
// FastAPI answers a refusal with `detail`, and the app's habit was to inline
// `err?.response?.data?.detail || err?.message || "…"` at every catch site.
// That chain is wrong whenever `detail` is not a string: the backend serves the
// locked-set refusal as `{code, action, sets, picture_ids}` precisely so the
// client can write its own copy, and `object || fallback` takes the OBJECT -
// which reaches the user as "[object Object]", with the one refusal they could
// have acted on being the one that breaks.
//
// So the extraction lives here, once, and knows the difference.

import { isLockedRefusal, lockedSetsSentence } from "./dedup";

/**
 * The server's sentence for a rejection, or "" when it did not give one.
 *
 * Always a string. A structured locked-set refusal becomes the sentence naming
 * the sets. Any other structured refusal that carries its own `message` (the
 * purged-picture 410, the not-the-newest-step undo 409) gives that message.
 * Any other non-string detail becomes "", so the caller's own fallback is what
 * the user reads.
 *
 * @param {*} err - the rejection a catch block received.
 * @returns {string}
 */
export function errorDetail(err) {
  const detail = err?.response?.data?.detail;
  if (Array.isArray(detail)) return tooLongSentence(detail);
  if (typeof detail === "string") return detail.trim();
  if (isLockedRefusal(err)) return lockedSetsSentence(detail?.sets);
  if (typeof detail?.message === "string") return detail.message.trim();
  return "";
}

/**
 * The sentence to show the user for a failed request.
 *
 * The server's reason if it gave one, then the transport's message, then the
 * caller's own copy. Pass a fallback that says what failed - `err.message` on
 * its own is "Request failed with status code 500".
 *
 * @param {*} err
 * @param {string} fallback
 * @returns {string}
 */
export function errorMessage(err, fallback) {
  return errorDetail(err) || err?.message || fallback;
}

/**
 * The sentence for a text field over the server's length limit, or "".
 *
 * FastAPI refuses a request with a list of `{type, loc, msg}`. The other types
 * mostly name a mistake in the request itself, which nobody can fix by typing.
 *
 * @param {Array<{type: string, loc: Array, msg: string}>} errors
 * @returns {string}
 */
function tooLongSentence(errors) {
  const error = errors.find((entry) => entry?.type === "string_too_long");
  const limit = error?.msg?.match(/\d+/)?.[0];
  const field = error?.loc?.findLast((part) => typeof part === "string");
  if (!limit || !field) return "";
  return `Too long: the ${field.replaceAll("_", " ")} can have at most ${limit} characters.`;
}

/**
 * Whether a request got no answer from PixlStash itself: the connection
 * dropped or timed out, or a proxy in front answered 502-504 in its place.
 * The server may still have done the work, so ask it again before giving up.
 * PixlStash's own 503 (no open library) carries a `detail`; a proxy's does
 * not.
 *
 * @param {*} err
 * @returns {boolean}
 */
export function noServerAnswer(err) {
  const status = err?.response?.status;
  if (status === undefined) return true;
  return status >= 502 && status <= 504 && !errorDetail(err);
}
