const DESCRIPTION_SENTINEL_PREFIX = "__description::";

/**
 * Returns true if the value is a pending-redescribe sentinel (`__description::…`).
 */
export function isDescriptionSentinel(value) {
  return typeof value === "string" && value.startsWith(DESCRIPTION_SENTINEL_PREFIX);
}

/**
 * Returns a user-friendly display label for a description value.
 * Sentinel values are converted to readable strings; all others are returned unchanged.
 *   '__description::'         → 'Generating description…'
 *   '__description::joycaption' → 'Generating with joycaption…'
 */
export function formatDescriptionSentinel(value) {
  if (typeof value !== "string") return value;
  if (!value.startsWith(DESCRIPTION_SENTINEL_PREFIX)) return value;
  const engine = value.slice(DESCRIPTION_SENTINEL_PREFIX.length).trim();
  if (engine) return `Generating with ${engine}\u2026`;
  return "Generating description\u2026";
}

/**
 * Where a quote from a description sits in it, ignoring case: the head's
 * title is its first sentence, capitalised and without its article.
 *
 * @param {string} text - the description.
 * @param {string} quote
 * @returns {[number, number]|null} the quote's start and end in `text`.
 */
export function findInDescription(text, quote) {
  if (!text || !quote) return null;
  const pattern = quote.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = new RegExp(pattern, "i").exec(text);
  return match ? [match.index, match.index + match[0].length] : null;
}

const graphemes =
  typeof Intl !== "undefined" && typeof Intl.Segmenter === "function"
    ? new Intl.Segmenter(undefined, { granularity: "grapheme" })
    : null;

/**
 * How many characters a person sees in `text`: an emoji, a flag or a letter
 * with its accent is one, though JavaScript's `length` counts each UTF-16
 * unit. Without `Intl.Segmenter`, code points, which still count an emoji
 * outside the Basic Multilingual Plane once.
 *
 * @param {string} text
 * @returns {number}
 */
export function countCharacters(text) {
  if (!text) return 0;
  if (!graphemes) return [...text].length;
  let count = 0;
  for (const _segment of graphemes.segment(text)) count += 1;
  return count;
}
