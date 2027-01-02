export function getTagLabel(tag) {
  if (typeof tag === 'string') return tag;
  if (tag && typeof tag === 'object') return String(tag.tag || '');
  return '';
}

/**
 * Returns true if the tag name is a pending-retag sentinel (`__tag` or `__tag:…`).
 */
export function isSentinelTag(name) {
  return typeof name === 'string' && name.startsWith('__tag');
}

// The server's normal form for a tag, step for step (`normalise_tag` in
// pixlstash/services/tag_group_defaults.py, which says why each step is there).
// The same invisible characters are dropped.
const IGNORABLE_TAG_CHARS =
  // eslint-disable-next-line no-misleading-character-class -- every character is matched on its own, to drop it
  /[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u200b\u200e\u200f\u202a-\u202e\u2060-\u206f\u3164\ufeff\uffa0\ufff0-\ufff8\u{1bca0}-\u{1bca3}\u{1d173}-\u{1d17a}\u{e0000}-\u{e001f}\u{e0080}-\u{e00ff}\u{e01f0}-\u{e0fff}]/gu;
// Where the fullwidth and halfwidth forms are.
const WIDTH_FORMS = /[\u3000\uff01-\uffee]/g;
// NFKC gives each form the character the server maps it to, but for these:
// a halfwidth Hangul letter is a narrow compatibility jamo (U+3131 on), where
// NFKC gives a conjoining one, and the fullwidth macron is U+00AF.
const HALFWIDTH_HANGUL = [
  [0xffa1, 0xffbe, 0x3131],
  [0xffc2, 0xffc7, 0x314f],
  [0xffca, 0xffcf, 0x3155],
  [0xffd2, 0xffd7, 0x315b],
  [0xffda, 0xffdc, 0x3161],
];
// Python's `str.split()` also splits on U+001C-001F and U+0085.
// eslint-disable-next-line no-control-regex -- the separators Python splits on
const WHITESPACE = /[\s\x1c-\x1f\x85]+/u;

function usualWidth(ch) {
  const code = ch.codePointAt(0);
  if (code === 0xffe3) return '\u00af';
  for (const [start, end, to] of HALFWIDTH_HANGUL) {
    if (code >= start && code <= end) return String.fromCodePoint(to + code - start);
  }
  return ch.normalize('NFKC');
}

/**
 * A tag in the form the server stores it: no invisible characters, the usual
 * width, underscores as spaces, lower case, single spaces, NFC. Compare a tag
 * someone typed or configured with stored tags in this form, or "long_hair"
 * never finds the "long hair" the server made of it. A pending-retag sentinel
 * stays as it is, as it does on the server.
 *
 * @param {string} name
 * @returns {string}
 */
export function normaliseTag(name) {
  if (isSentinelTag(name)) return name;
  return String(name || '')
      .replace(IGNORABLE_TAG_CHARS, '')
      .replace(WIDTH_FORMS, usualWidth)
      .replaceAll('_', ' ')
      .toLowerCase()
      .split(WHITESPACE)
      .filter(Boolean)
      .join(' ')
      .normalize('NFC');
}

/**
 * Returns a user-friendly display label for a tag name.
 * Sentinel tags are converted to readable strings; all others are returned unchanged.
 *   '__tag'        → 'Tagging…'
 *   '__tag:engine' → 'Tagging with engine…'
 */
export function formatSentinelTag(name) {
  if (typeof name !== 'string') return name;
  if (name === '__tag') return 'Tagging\u2026';
  if (name.startsWith('__tag:')) {
    const engine = name.slice('__tag:'.length);
    return `Tagging with ${engine}\u2026`;
  }
  return name;
}


export function getTagId(tag) {
  if (tag && typeof tag === 'object' && tag.id != null) {
    return tag.id;
  }
  return null;
}

export function TagItem(tag) {
  const label = getTagLabel(tag).trim();
  if (!label) return null;
  return {id: getTagId(tag), tag: label};
}

export function getTagList(tags) {
  return (Array.isArray(tags) ? tags : []).map(TagItem).filter(Boolean);
}

export function dedupeTagList(tags) {
  const byTag = new Map();
  for (const tag of tags) {
    if (!tag || !tag.tag) continue;
    const key = String(tag.tag).trim().toLowerCase();
    if (!key) continue;
    const existing = byTag.get(key);
    if (!existing || (existing.id == null && tag.id != null)) {
      byTag.set(key, tag);
    }
  }
  return Array.from(byTag.values())
      .sort(
          (a, b) =>
              a.tag.localeCompare(b.tag, undefined, {sensitivity: 'base'}),
      );
}

export function tagMatches(tag, target) {
  if (!tag) return false;
  if (tag.id != null && target?.id != null) {
    return String(tag.id) === String(target.id);
  }
  if (target?.tag) return tag.tag === target.tag;
  if (typeof target === 'string') return tag.tag === target;
  return false;
}

export function hasPenalisedTags(img) {
  return Array.isArray(img?.penalised_tags) && img.penalised_tags.length > 0;
}

export function penalisedTagsTitle(img) {
  const tags = Array.isArray(img?.penalised_tags) ? img.penalised_tags : [];
  if (!tags.length) return '';
  return `Penalised tags: ${tags.join(', ')}`;
}

// Sum the configured weights for all penalised tags present on img.
// Falls back to tag count (weight 1 each) when no weights map is provided.
function _penalisedTotalWeight(img, weights) {
  const tags = Array.isArray(img?.penalised_tags) ? img.penalised_tags : [];
  if (!tags.length) return 0;
  if (weights && typeof weights === 'object' && Object.keys(weights).length > 0) {
    return tags.reduce((sum, t) => {
      const key = String(t || '').trim().toLowerCase();
      return sum + (weights[key] ?? 1);
    }, 0);
  }
  return tags.length;
}

// Returns 0 (mild), 1 (moderate) or 2 (severe) based on combined weight.
// Thresholds: <7 = mild, 7-12 = moderate, >12 = severe.
// With default weight 3: 1-2 tags → amber, 3+ tags → orange, 5+ tags → red.
function _penalisedSeverity(img, weights) {
  const total = _penalisedTotalWeight(img, weights);
  if (total > 12) return 2;
  if (total >= 7) return 1;
  return 0;
}

// Icon grading: neutral mouth → sad → angry.
// Use outline variant in dark mode; filled in light mode (better contrast on bright backgrounds).
export function penalisedTagIcon(img, weights, outline = false) {
  const suffix = outline ? '-outline' : '';
  const level = _penalisedSeverity(img, weights);
  if (level === 2) return `mdi-emoticon-angry${suffix}`;
  if (level === 1) return `mdi-emoticon-sad${suffix}`;
  return `mdi-emoticon-neutral${suffix}`;
}

// Colour grading: bright yellow → bright orange → deep red.
export function penalisedTagColor(img, weights) {
  const level = _penalisedSeverity(img, weights);
  if (level === 2) return '#c62828';
  if (level === 1) return '#ff9100';
  return '#ffea00';
}
