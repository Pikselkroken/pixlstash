export function toggleScore(currentScore, targetScore) {
  const current = Number(currentScore || 0);
  const target = Number(targetScore || 0);
  if (!Number.isFinite(target)) return current;
  return current === target ? 0 : target;
}

function formatDateParts(date) {
  const pad = (n) => String(n).padStart(2, '0');
  return {
    year: String(date.getFullYear()),
    month: pad(date.getMonth() + 1),
    day: pad(date.getDate()),
    hour: pad(date.getHours()),
    minute: pad(date.getMinutes()),
  };
}

// Naive ISO datetime strings from the backend represent UTC but carry no
// timezone marker. Append 'Z' so the browser parses them as UTC and
// converts to the viewer's local time correctly.
function parseUserDate(dateStr) {
  let normalized = dateStr;
  if (
    typeof dateStr === 'string' &&
    dateStr.includes('T') &&
    !dateStr.endsWith('Z') &&
    !/[+-]\d{2}:\d{2}$/.test(dateStr)
  ) {
    normalized = dateStr + 'Z';
  }
  const d = new Date(normalized);
  return Number.isNaN(d.getTime()) ? null : d;
}

const LOCALE_DATE_OPTIONS = {year: 'numeric', month: '2-digit', day: '2-digit'};
// Seconds left out on purpose.
const LOCALE_DATETIME_OPTIONS = {
  ...LOCALE_DATE_OPTIONS,
  hour: '2-digit',
  minute: '2-digit'
};
const LOCALE_TIME_OPTIONS = {hour: '2-digit', minute: '2-digit'};

// An `Intl.DateTimeFormat` costs far more to CONSTRUCT than to run, and
// `toLocaleString` builds one per call - `locale` is the DEFAULT format, so a
// list of a couple of thousand rows pays for a couple of thousand of them on
// every render. Two option sets, two formatters, kept.
//
// A formatter fixes its time zone when it is built, and the desktop app stays
// open while a laptop changes zone, so the cache is emptied when the zone
// changes. Asking `Intl` for the zone costs as much as building a formatter,
// so the zone is recognised by its UTC offsets in January and July instead:
// `Date` reads those in well under a microsecond and they follow a zone change
// at once.
const ZONE_PROBE_YEAR = new Date().getUTCFullYear();
const ZONE_PROBE_JANUARY = new Date(Date.UTC(ZONE_PROBE_YEAR, 0, 15));
const ZONE_PROBE_JULY = new Date(Date.UTC(ZONE_PROBE_YEAR, 6, 15));
const intlFormatters = new Map();
let intlFormattersJanuaryOffset = NaN;
let intlFormattersJulyOffset = NaN;
function intlFormat(date, options) {
  const januaryOffset = ZONE_PROBE_JANUARY.getTimezoneOffset();
  const julyOffset = ZONE_PROBE_JULY.getTimezoneOffset();
  if (
    januaryOffset !== intlFormattersJanuaryOffset ||
    julyOffset !== intlFormattersJulyOffset
  ) {
    intlFormatters.clear();
    intlFormattersJanuaryOffset = januaryOffset;
    intlFormattersJulyOffset = julyOffset;
  }
  let formatter = intlFormatters.get(options);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat(undefined, options);
    intlFormatters.set(options, formatter);
  }
  return formatter.format(date);
}

/**
 * The time of day alone, in the clock the user's date format names.
 *
 * Only `us` and `british` ask for AM/PM, and `locale` follows the browser.
 * Every other format is a 24-hour clock. Takes a `Date`, so each caller keeps
 * its own parsing of the timestamp it was handed.
 *
 * @param {Date} date
 * @param {string} format - the user's `dateFormat` preference.
 * @returns {string} e.g. `14:02`, `02:02 PM`, or `""` for an invalid date.
 */
export function formatUserClock(date, format) {
  if (!(date instanceof Date) || Number.isNaN(date.getTime())) return '';
  const {hour, minute} = formatDateParts(date);
  switch (format) {
    case 'us':
    case 'british': {
      const h = date.getHours();
      const h12 = String(h % 12 || 12).padStart(2, '0');
      return `${h12}:${minute} ${h >= 12 ? 'PM' : 'AM'}`;
    }
    case 'locale':
      return intlFormat(date, LOCALE_TIME_OPTIONS);
    default:
      return `${hour}:${minute}`;
  }
}

export function formatUserDate(dateStr, format) {
  if (!dateStr) return '';
  const d = parseUserDate(dateStr);
  if (!d) return dateStr;
  const {year, month, day} = formatDateParts(d);
  const time = formatUserClock(d, format);
  switch (format) {
    case 'us':
      return `${month}/${day}/${year} ${time}`;
    case 'british':
      return `${day}/${month}/${year} ${time}`;
    case 'eu':
      return `${day}/${month}/${year} ${time}`;
    case 'ymd-slash':
      return `${year}/${month}/${day} ${time}`;
    case 'ymd-dot':
      return `${year}.${month}.${day} ${time}`;
    case 'ymd-jp':
      return `${year}年${month}月${day}日 ${time}`;
    case 'locale':
      return intlFormat(d, LOCALE_DATETIME_OPTIONS);
    case 'iso':
    default:
      return `${year}-${month}-${day} ${time}`;
  }
}

/**
 * The same stamp without the clock, for a column rather than a line.
 *
 * A column is scanned, and the clock is what stops it being scannable -
 * `locale`, the default, spends about a third of its width on a time nobody is
 * comparing rows by. Built from the parts, NEVER by trimming what
 * {@link formatUserDate} returned: `locale` delegates to the browser's own
 * locale, which puts the clock wherever that locale puts it (before the date in
 * vi-VN, after an Arabic comma in ar-EG), so a caller that cut at the first
 * space would print a clock to some readers and a bare year to others.
 *
 * @param {string} dateStr - a timestamp, naive-UTC or with an offset.
 * @param {string} format - the user's `dateFormat` preference.
 * @returns {string} e.g. `2026-08-16`, `16/08/2026`, `2026年08月16日`.
 */
export function formatUserDay(dateStr, format) {
  if (!dateStr) return '';
  const d = parseUserDate(dateStr);
  if (!d) return dateStr;
  const {year, month, day} = formatDateParts(d);
  switch (format) {
    case 'us':
      return `${month}/${day}/${year}`;
    case 'british':
    case 'eu':
      return `${day}/${month}/${year}`;
    case 'ymd-slash':
      return `${year}/${month}/${day}`;
    case 'ymd-dot':
      return `${year}.${month}.${day}`;
    case 'ymd-jp':
      return `${year}年${month}月${day}日`;
    case 'locale':
      return intlFormat(d, LOCALE_DATE_OPTIONS);
    case 'iso':
    default:
      return `${year}-${month}-${day}`;
  }
}

export function getStackThreshold(value) {
  if (value === null || value === undefined || value === '') return 0.9;
  const parsed = parseFloat(value);
  if (!Number.isFinite(parsed) || parsed <= 0) return 0.9;
  return Math.max(0.5, Math.min(0.99999, parsed));
}

export function getStackColor(stackIndex) {
  // 8 hues evenly spread across the 60°–360° usable range (avoiding the
  // 0°–60° orange accent band), ordered for maximum step-to-step contrast.
  // One lightness for every stack (#3670): the old row/column swing turned a
  // teal stack near-white on every other row.
  const HUES = [220, 145, 295, 70, 183, 333, 108, 258];
  const hue = HUES[((stackIndex % 8) + 8) % 8];
  return `hsl(${hue} 60% 48%)`;
}

// The stack colour, renormalised for use as a 14px glyph on the stack badge.
//
// `getStackColor` is tuned for FIELDS (the lightbox filmstrip wash), where a
// dark, saturated value reads well. As a glyph on a scrimmed chip it fails:
// `hsl(H 60% 48%)` measures 1.04:1 against the badge's backing over a bright
// photo (the 3:1 non-text floor is WCAG 1.4.11).
//
// So the hue is kept and everything else is discarded. 72% lightness is the
// point at which the darkest hue in the palette (258) clears 3:1 on
// `--scrim-photo-strong`; the badge pairs the two and neither works alone.
const STACK_BADGE_TINT_SATURATION = 70;
const STACK_BADGE_TINT_LIGHTNESS = 72;

/**
 * The hue of an `hsl()` stack colour, or null if it is not one.
 *
 * Every grid stack mark is drawn from the hue alone, at a lightness the theme
 * sets, so a server-supplied `stackColor` in another format draws no mark
 * rather than an unverified colour.
 */
export function getStackHue(color) {
  if (!color || typeof color !== 'string') return null;
  const match = /^hsla?\(\s*([\d.]+)(?:deg)?\s*[,\s]/i.exec(color.trim());
  if (!match) return null;
  const hue = Number(match[1]);
  return Number.isFinite(hue) ? hue : null;
}

const STACK_EDGE_SOLID = 'linear-gradient(var(--stack-mat), var(--stack-mat))'

/**
 * The parts of span `own` that none of `spans` covers.
 *
 * @param {[number, number]} own
 * @param {Array<[number, number]>} spans
 * @returns {Array<[number, number]>} in order along the row.
 */
export function spanGaps(own, spans) {
  const gaps = []
  let x = own[0]
  const sorted = [...spans].sort((p, q) => p[0] - q[0])
  for (const [a, b] of sorted) {
    if (b <= x) continue
    if (a >= own[1]) break
    if (a > x) gaps.push([x, a])
    x = b
  }
  if (x < own[1]) gaps.push([x, own[1]])
  return gaps
}

/**
 * A CSS background image that paints `--stack-mat` over the parts of span
 * `own` that `spans` cover, and nothing elsewhere: one top or bottom edge of
 * an open-stack member, drawn only where it faces what `spans` names.
 *
 * Spans are along the row, in any one unit: pixels in the justified grid,
 * columns in the square grid (where the answer is always all or nothing).
 *
 * @param {[number, number]} own - the member's span.
 * @param {Array<[number, number]>} spans
 * @returns {string} solid, `none`, or a stripe, its stops in px from the
 *   member's left.
 */
export function stackEdgeStripe(own, spans) {
  const parts = spans
    .map(([a, b]) => [Math.max(a, own[0]) - own[0], Math.min(b, own[1]) - own[0]])
    .filter(([a, b]) => b > a)
    .sort((p, q) => p[0] - q[0])
  if (!parts.length) return 'none'
  const width = own[1] - own[0]
  if (parts.length === 1 && parts[0][0] <= 0 && parts[0][1] >= width) {
    return STACK_EDGE_SOLID
  }
  const stops = parts.flatMap(([a, b]) => [
    `transparent ${a}px`,
    `var(--stack-mat) ${a}px ${b}px`,
    `transparent ${b}px`,
  ])
  return `linear-gradient(to right, ${stops.join(', ')})`
}

/**
 * Renormalise a stack colour for the badge glyph, or null if it is not an
 * `hsl()` colour.
 *
 * Null on anything unparseable is deliberate: `getStackCardColor` can return a
 * server-supplied `stackColor` in an unknown format, and the badge must fall
 * back to its known-legible `on-dark-surface` glyph rather than paint an
 * unverified colour onto a photo.
 */
export function applyStackBadgeTint(color) {
  const hue = getStackHue(color);
  if (hue === null) return null;
  return `hsl(${hue} ${STACK_BADGE_TINT_SATURATION}% ${STACK_BADGE_TINT_LIGHTNESS}%)`;
}

// Add this helper below your script setup imports
export function faceBoxColor(idx) {
  // Pick from a palette, cycle if more faces than colors
  const palette = [
    '#ff5252',  // red
    '#40c4ff',  // blue
    '#ffd740',  // yellow
    '#69f0ae',  // green
    '#d500f9',  // purple
    '#ffab40',  // orange
    '#00e676',  // teal
    '#ff4081',  // pink
    '#8d6e63',  // brown
    '#7c4dff',  // indigo
  ];
  return palette[idx % palette.length];
}

export function getInfoFont(el) {
  if (typeof window === 'undefined' || !el) return null;
  const style = window.getComputedStyle(el);
  return `${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
}

export function getStackColorIndexFromId(stackId) {
  if (stackId === null || stackId === undefined) return null;
  const numeric = Number(stackId);
  if (Number.isFinite(numeric)) return numeric;
  const raw = String(stackId);
  let hash = 0;
  for (let i = 0; i < raw.length; i += 1) {
    hash = (hash * 31 + raw.charCodeAt(i)) % 2147483647;
  }
  return hash || null;
}

export function normalizePluginProgressMessage(message, fallback) {
  const raw = String(message || '').trim() || String(fallback || '').trim();
  if (!raw) return '';

  let text = raw;

  for (let i = 0; i < 3; i += 1) {
    const trimmed = text.trim();
    if (!(trimmed.startsWith('"') && trimmed.endsWith('"'))) {
      break;
    }
    try {
      const parsed = JSON.parse(trimmed);
      if (typeof parsed !== 'string') {
        break;
      }
      text = parsed;
    } catch {
      break;
    }
  }

  for (let i = 0; i < 5; i += 1) {
    const next = text.replace(/\\+r\\+n/g, '\n')
                     .replace(/\\+n/g, '\n')
                     .replace(/\\+\n/g, '\n');
    if (next === text) {
      break;
    }
    text = next;
  }

  return text;
}

function stringifyComfyuiErrorValue(value) {
  if (value == null) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') {
    return String(value);
  }
  if (Array.isArray(value)) {
    const joined = value
        .map((item) => stringifyComfyuiErrorValue(item))
        .filter(Boolean)
        .join(' ')
        .trim();
    return joined;
  }
  if (typeof value === 'object') {
    const knownKeys = [
      'message',
      'error',
      'detail',
      'details',
      'exception_message',
      'exception',
      'reason',
    ];
    for (const key of knownKeys) {
      if (key in value) {
        const text = stringifyComfyuiErrorValue(value[key]);
        if (text) return text;
      }
    }
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }
  return String(value);
}

function extractNodeErrorsMessage(nodeErrors) {
  if (!nodeErrors || typeof nodeErrors !== 'object') return '';
  for (const nodeError of Object.values(nodeErrors)) {
    const text = stringifyComfyuiErrorValue(nodeError).trim();
    if (text) return text;
  }
  return '';
}

export function extractComfyuiExecutionErrorMessage(payload, fallback = 'ComfyUI failed') {
  const data = payload?.data || {};
  const nodeErrorsMessage = extractNodeErrorsMessage(
      data?.node_errors || data?.nodeErrors,
  );
  const candidates = [
    payload?.message,
    payload?.error,
    payload?.detail,
    payload?.details,
    payload?.exception_message,
    payload?.exception,
    data?.exception_message,
    data?.exception,
    data?.error,
    data?.errors,
    data?.detail,
    data?.details,
    data?.status?.error,
    data?.status?.message,
    nodeErrorsMessage,
  ];

  for (const candidate of candidates) {
    const raw = stringifyComfyuiErrorValue(candidate);
    const normalized = normalizePluginProgressMessage(raw, '').trim();
    if (normalized) return normalized;
  }
  const fallbackText = String(fallback || '').trim();
  return fallbackText || 'ComfyUI failed';
}

export function isComfyuiOutOfMemoryMessage(message) {
  const text = String(message || '').toLowerCase();
  if (!text) return false;
  return (
    text.includes('out of memory') ||
    text.includes('allocation on device') ||
    text.includes('would exceed allowed memory') ||
    text.includes('cuda') && text.includes('memory')
  );
}

export function formatComfyuiExecutionErrorMessage(payload, fallback = 'ComfyUI failed') {
  const prefix = String(fallback || '').trim() || 'ComfyUI failed';
  const raw = extractComfyuiExecutionErrorMessage(payload, '');
  const oneLine = String(raw || '').replace(/\s+/g, ' ').trim();
  if (!oneLine) return prefix;
  if (oneLine.toLowerCase().startsWith(prefix.toLowerCase())) {
    return oneLine;
  }
  return `${prefix}: ${oneLine}`;
}

export function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function arraysEqualByString(a, b) {
  if (!Array.isArray(a) || !Array.isArray(b)) return false;
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (String(a[i]) !== String(b[i])) return false;
  }
  return true;
}

export function isRangeOverlap(startA, endA, startB, endB) {
  return Math.max(startA, startB) < Math.min(endA, endB);
}

export function rangeCovers(ranges, start, end) {
  return ranges.some(
      ([rangeStart, rangeEnd]) => start >= rangeStart && end <= rangeEnd,
  );
}

/**
 * Whether a thumbnail batch may mark its range as loaded: only when every slot
 * it read already held a picture. A placeholder slot (no id yet) is filled by a
 * later stream batch, and a range marked loaded before then never fetches the
 * thumbnails of the pictures that land in it.
 */
export function everySlotHasPicture(slots) {
  return slots.every((slot) => slot?.id != null);
}

export function shiftRangesForDelta(ranges, start, delta, end = null) {
  if (!Array.isArray(ranges) || !ranges.length || delta === 0) return ranges;
  const result = [];
  const useEnd = typeof end === 'number';
  for (const [rangeStart, rangeEnd] of ranges) {
    if (useEnd) {
      if (rangeEnd <= start) {
        result.push([rangeStart, rangeEnd]);
        continue;
      }
      if (rangeStart >= end) {
        result.push([rangeStart + delta, rangeEnd + delta]);
        continue;
      }
      continue;
    }
    if (rangeEnd <= start) {
      result.push([rangeStart, rangeEnd]);
      continue;
    }
    if (rangeStart >= start) {
      result.push([rangeStart + delta, rangeEnd + delta]);
      continue;
    }
  }
  return result;
}

/**
 * Trailing-edge debounce: run `fn` once, `wait` ms after the last call.
 *
 * Replaces lodash's `debounce` for the two call sites that used it, which is
 * the whole reason `lodash-es` was a dependency. Only the trailing edge and
 * `.cancel()` are implemented, because that is all either site uses: there is
 * no leading edge, no `maxWait`, and no return value from the deferred call.
 *
 * @param {Function} fn - the function to defer.
 * @param {number} wait - milliseconds of quiet required before it runs.
 * @returns {Function} the debounced function, carrying a `.cancel()` that
 *   drops a pending call.
 */
export function debounce(fn, wait) {
  let timer = null;
  function debounced(...args) {
    if (timer !== null) clearTimeout(timer);
    timer = setTimeout(() => {
      timer = null;
      fn.apply(this, args);
    }, wait);
  }
  debounced.cancel = () => {
    if (timer !== null) clearTimeout(timer);
    timer = null;
  };
  return debounced;
}
