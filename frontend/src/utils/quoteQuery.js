// A search shown back inside quotes: `for "red apple"`. Someone who typed the
// quotes themselves, to search for a phrase, would otherwise see them twice,
// so one pair of double quotes around the whole query (straight or curly) is
// taken off before the label's own pair goes on.
const ENCLOSED = /^["“”](.+)["“”]$/s;

/**
 * Wrap a search query in one pair of quotes for display.
 *
 * @param {string} query The query as typed.
 * @param {string} [open] The opening quote this label uses.
 * @param {string} [close] The closing quote, the opening one by default.
 * @returns {string} The query inside exactly one pair of quotes.
 */
export function quoteQuery(query, open = '"', close = open) {
  const text = String(query ?? "").trim();
  const inner = ENCLOSED.exec(text)?.[1].trim() || text;
  return `${open}${inner}${close}`;
}
