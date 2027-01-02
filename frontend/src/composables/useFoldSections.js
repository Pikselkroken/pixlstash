import { reactive } from "vue";

/**
 * What the picture panes remember about their sections (`FoldList`): which are
 * wanted open, and in what order they were last used. One map for the whole
 * app, so the lightbox and the grid's rail share it, and a step to the next
 * picture finds the same sections open.
 *
 * A pane shows as many of the wanted sections as fit (`fitSections`), most
 * recently used first. A section folded for want of room is still wanted, so
 * it opens again when there is room.
 */

const STORAGE_KEY = "pixlstash:foldSections";

function load() {
  try {
    const parsed = JSON.parse(window.localStorage?.getItem(STORAGE_KEY) || "{}");
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? parsed
      : {};
  } catch (e) {
    console.warn("Couldn't read the folded sections; they start as new", e);
    return {};
  }
}

// `{ [name]: { open?: boolean, used?: number } }`; absent means untouched.
const memory = reactive(load());

function save() {
  try {
    window.localStorage?.setItem(STORAGE_KEY, JSON.stringify(memory));
  } catch (e) {
    console.warn("Couldn't save the folded sections", e);
  }
}

const usedAt = (name) => Number(memory[name]?.used) || 0;

/** @returns {boolean} the section is wanted open, room or not. */
export function isWanted(name, defaultOpen = true) {
  return memory[name]?.open ?? defaultOpen;
}

/** Want a section open, as the one used last. */
export function openSection(name) {
  const latest = Math.max(0, ...Object.keys(memory).map(usedAt));
  if (memory[name]?.open && usedAt(name) === latest && latest) return;
  memory[name] = { open: true, used: latest + 1 };
  save();
}

/** Fold a section until it is asked for again. */
export function foldSection(name) {
  memory[name] = { ...memory[name], open: false };
  save();
}

/** Changes with every press on a head, and with nothing else. */
export const foldSignature = () => JSON.stringify(memory);

/** Forget everything (tests: one app's memory must not leak into the next). */
export function resetFoldSections() {
  for (const name of Object.keys(memory)) delete memory[name];
  save();
}

/** The least height a section too tall for the pane scrolls in, px. */
const MIN_BODY = 80;

/**
 * Which sections show their body in a pane `height` px tall.
 *
 * The heads always show. The section used longest ago folds first, until the
 * rest fit. Sections nobody has used yet only fill the room that is left, each
 * where it fits. The one used last always shows; taller than the pane, it is given
 * a limit and scrolls inside itself. A height of 0 (not laid out yet) folds
 * nothing for want of room.
 *
 * @param {Array<{name: string, rank: number, defaultOpen: boolean,
 *   head: number, body: number}>} sections - `rank` orders the sections nobody
 *   has used yet, highest first.
 * @param {number} height
 * @returns {Map<string, number|null>} the open sections, each with the height
 *   its body is held to, or null for its own.
 */
export function fitSections(sections, height) {
  const wanted = sections
    .filter((s) => isWanted(s.name, s.defaultOpen))
    .sort((a, b) => usedAt(b.name) - usedAt(a.name) || b.rank - a.rank);
  if (!height) return new Map(wanted.map((s) => [s.name, null]));
  const shown = new Map();
  let room = height - sections.reduce((sum, s) => sum + s.head, 0);
  let full = false;
  for (const s of wanted) {
    if (full && usedAt(s.name)) continue;
    if (s.body <= room) {
      shown.set(s.name, null);
      room -= s.body;
    } else if (!shown.size) {
      shown.set(s.name, Math.max(MIN_BODY, room));
      break;
    } else {
      full = true;
    }
  }
  return shown;
}
