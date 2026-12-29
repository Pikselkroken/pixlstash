// useOperationStore.js - the undo/redo stack, mirrored from the backend's
// append-only operation log (backend_architecture.md §21).
//
// The server owns the history. This store is a read model over it plus the
// transient "action receipt" state that narrates what just happened:
//
//   • `operations`  the newest 50 rows of GET /operations, newest FIRST.
//   • `canUndo` / `canRedo` / `nextUndo` / `nextRedo` from GET /operations/undo-state,
//     which is what enables and labels the toolbar control.
//   • `receipt`     at most one live receipt. Never two - the newest replaces
//     the current one in place (design rule), which is why this is a single ref
//     and not a queue like `useNoticeStore`.
//
// Origin discipline (integration_architecture.md §8.1, pitfall 14). Every
// operation row carries the `origin_client_id` of the tab that caused it. The
// receipt narrates THIS client's actions only: an operation that arrives from
// another tab or from a background job updates the stack silently, because a
// pill offering "Undo" for something the user did not just do is a trap. The id
// is used for echo-matching and nothing else - it is attacker-controllable and
// never an access decision.
//
// Undo is OWNER_ONLY on the server, so a share/read-only session never calls
// these endpoints and never renders the control.

import { computed, onScopeDispose, ref } from "vue";
import { defineStore } from "pinia";

import { isReadOnly, onSessionReset } from "../utils/apiClient";
import { errorDetail } from "../utils/apiError";
import { formatUserClock } from "../utils/utils";
import {
  getOperationPictures,
  getUndoState,
  listOperations,
  redoOperation,
  undoBatch,
  undoLastOperation,
  undoOperation,
} from "../api/operations";
import { useNoticeStore } from "./useNoticeStore";
import { TARGET_TAG_GROUP, useTagGroupsStore } from "./useTagGroupsStore";
import { useWsStore } from "./useWsStore";

/** How many history steps the popover shows (design rule: capped at 50). */
const HISTORY_LIMIT = 50;

/**
 * The 409 `detail.code` for an undo of a step that is not the newest one.
 * Undo is last-in-first-out; the refusal says how to get back to the step.
 */
export const UNDO_NOT_LATEST = "undo_not_latest";

/**
 * How serious a receipt looks, and how long it stays (#3858).
 *
 * Grey for a small change, amber from 100 pictures, red from 500. Red has no
 * countdown: it stays until it is undone, dismissed or replaced.
 */
export const AMBER_AT = 100;
export const RED_AT = 500;
export const RECEIPT_MS = 8000;
export const AMBER_RECEIPT_MS = 15000;

/** The dwell per level. `null`: no countdown. */
const RECEIPT_MS_BY_LEVEL = {
  plain: RECEIPT_MS,
  amber: AMBER_RECEIPT_MS,
  red: null,
};

/** Trailing-edge window for WS-driven re-reads. */
export const WS_REFRESH_DEBOUNCE_MS = 400;

/**
 * Ghost tiles - the design's `none → pending → committed` machine.
 *
 * A move to the Scrapheap does not take its thumbnails away immediately. The
 * tiles stay exactly where they are, ghosted, for as long as the undo is still
 * one click away; only when that window closes does the grid close the gap.
 *
 * The window is the RECEIPT's, not a clock of its own. The receipt already
 * knows the destructive dwell, the hover/focus freeze (WCAG 2.2.1) and the
 * hidden-tab pause, so the ghosts are expressed as "this set lives as long as
 * receipt `key` is the live one". A second timer running alongside
 * `receiptRemaining` would drift out of that agreement within one hover.
 *
 * `pending` and `committed` are the only two the grid ever sees: `none` is the
 * absence of a set. `committed` is delivered as `collapsingPictureIds` - a
 * hand-off, because collapsing is an imperative grid op (`removeImagesById`)
 * and the store must not reach into the grid.
 */
const GHOST_NONE = "none";
export const GHOST_PENDING = "pending";
const GHOST_COMMITTED = "committed";

/**
 * How long a fresh ghost set waits for the receipt that will own its window.
 *
 * Ghosting starts optimistically, at the moment of the move, because the
 * receipt cannot arrive before the WS trailing edge plus the `/operations`
 * round trip. If none arrives - the socket dropped, the operation was not
 * recorded, another tab's action took the newest slot - the set would stay
 * ghosted forever with nothing left to un-ghost it. This is the liveness bound
 * on that gap, not a second dwell timer: it is cleared the moment a receipt
 * adopts the set, and a set that hits it collapses exactly as it would have.
 */
export const GHOST_ADOPT_TIMEOUT_MS = 2500;

/**
 * How many Ctrl+Z presses may queue behind an in-flight undo. A cap, because a
 * held key or a panicked burst should not walk the whole stack.
 */
const MAX_QUEUED_STEPS = 5;

/**
 * History operations whose undo and redo repaint their own cards. The server
 * publishes a `pixels` change for them, which the grid applies for every
 * origin, so the history card refresh leaves their pictures alone.
 */
const SELF_RECONCILED_OP_TYPES = new Set(["pictures.rotate"]);

/**
 * History operations that set a rating or a heart, and the card field each one
 * sets. An open lightbox takes only these fields from the server after an undo:
 * any other rating or heart it shows may be an edit still being saved.
 */
const RATING_FIELD_BY_OP_TYPE = {
  "pictures.score": "score",
  "pictures.favourite": "favourite",
};

/**
 * `op_type` → mdi glyph. Exact matches first; anything unknown falls through
 * `OP_ICON_RULES` and finally to `FALLBACK_ICON`.
 *
 * Deliberately generic: op types are added by whichever backend lane needs
 * them (the scrapheap-move lane lands its own alongside these), and a history
 * row for an unrecognised type must still render as a sensible step rather
 * than a blank or a crash.
 */
const OP_ICONS = {
  "pictures.tags.add": "mdi-tag-plus-outline",
  "pictures.tags.bulk_add": "mdi-tag-plus-outline",
  "pictures.tags.remove": "mdi-tag-minus-outline",
  "pictures.tags.remove_all": "mdi-tag-off-outline",
  "pictures.tags.bulk_remove": "mdi-tag-off-outline",
  "pictures.tags.clear": "mdi-tag-off-outline",
  "pictures.tags.replace": "mdi-tag-multiple-outline",
  "pictures.score": "mdi-star-outline",
  "pictures.fields": "mdi-pencil-outline",
  // One glyph for both directions: the op type does not name which way the
  // picture turned, and a receipt that guessed would be wrong half the time.
  "pictures.rotate": "mdi-rotate-right",
  "pictures.project": "mdi-folder-outline",
  "characters.assign": "mdi-account-check-outline",
  "characters.unassign": "mdi-account-off-outline",
  "picture_sets.members.add": "mdi-playlist-plus",
  "picture_sets.members.remove": "mdi-playlist-minus",
  "picture_sets.members.replace": "mdi-playlist-edit-outline",
  "stacks.create": "mdi-layers-outline",
  "stacks.dissolve": "mdi-layers-off-outline",
  "stacks.reorder": "mdi-swap-horizontal",
  // The inverse of the mdi-layers-plus the user pressed to build the stack, and
  // the same glyph the menu item and the confirm button carry, so the operation
  // is named identically at all three moments.
  "stack.keep_cover_only": "mdi-layers-minus",
  // Its own glyph, not the layers family: it states that the picture could be
  // made again rather than how much of the stack goes (`lead-designer`).
  "stack.keep_recipes_only": "mdi-image-refresh",
};

/** Substring rules applied when `OP_ICONS` has no exact entry. Order matters. */
const OP_ICON_RULES = [
  [/scrapheap|trash|delete/, "mdi-trash-can-outline"],
  [/restore|recover/, "mdi-backup-restore"],
  [/tag/, "mdi-tag-outline"],
  [/score|rating/, "mdi-star-outline"],
  [/character|face/, "mdi-account-outline"],
  [/set|collection/, "mdi-playlist-edit-outline"],
  [/stack/, "mdi-layers-outline"],
  [/project/, "mdi-folder-outline"],
  [/description|caption/, "mdi-text-box-outline"],
];

const FALLBACK_ICON = "mdi-history";

/** Op types that take nothing away. Checked first: `restore` names the scrapheap. */
const NO_LOSS_RULES = [
  /restore/,
  /\.(bulk_)?add$/,
  /\.confirm$/,
  /\.assign$/,
  /^stacks\.create$/,
  /^dedup\.(stack|keep_separate)$/,
];

/**
 * Op types that send pictures to the Scrapheap. A pattern, so a scrapheap op
 * type this build has never seen is still treated as a loss. The two stack
 * verbs are named because their op type says what the user asked for, not where
 * the pictures went.
 */
const PICTURE_LOSS_RULES = [
  /scrapheap/,
  /delete/,
  /keep_cover_only/,
  /keep_recipes_only/,
];

/**
 * What an operation took away: the `"pictures"` themselves, a `"detail"` of
 * pictures that stay (a tag, a set, a rating), or `"nothing"`.
 *
 * @param {string} opType
 * @returns {"pictures"|"detail"|"nothing"}
 */
export function lossOfOpType(opType) {
  const key = String(opType ?? "");
  const matches = (pattern) => pattern.test(key);
  if (!key || NO_LOSS_RULES.some(matches)) return "nothing";
  return PICTURE_LOSS_RULES.some(matches) ? "pictures" : "detail";
}

/**
 * The colour of a receipt. Losing a detail is one step calmer than losing the
 * pictures: amber from 500, never red.
 *
 * @param {"pictures"|"detail"|"nothing"} loss
 * @param {number} count - pictures touched.
 * @returns {"plain"|"amber"|"red"}
 */
export function receiptLevel(loss, count) {
  if (loss === "nothing" || count < AMBER_AT) return "plain";
  if (loss === "pictures") return count < RED_AT ? "amber" : "red";
  return count < RED_AT ? "plain" : "amber";
}

/**
 * The mdi glyph for an operation type.
 * @param {string} opType - dotted verb, e.g. `"pictures.tags.add"`.
 * @returns {string} an mdi class name, never empty.
 */
export function iconForOpType(opType) {
  const key = String(opType ?? "");
  if (OP_ICONS[key]) return OP_ICONS[key];
  for (const [pattern, icon] of OP_ICON_RULES) {
    if (pattern.test(key)) return icon;
  }
  return FALLBACK_ICON;
}

/**
 * Human label for an operation. The server's `summary` is the single source of
 * truth for the wording; the target count is appended so one glance answers
 * "how much would this undo?" - the design's `Add tag "portrait" · 12` shape.
 *
 * Falls back to the dotted `op_type`, de-dotted, when a lane records a row
 * without a summary: an unlabelled step is still better than a blank row.
 *
 * @param {Object} operation - an operation row from the API.
 * @returns {string}
 */
export function summarizeOperation(operation) {
  if (!operation) return "";
  const raw = String(operation.summary ?? "").trim();
  const base = raw || humanizeOpType(operation.op_type);
  const count = Number(operation.target_count);
  // Grouped, like every other count in the product: "2,700", not "2700".
  if (Number.isFinite(count) && count > 1) {
    return `${base} · ${count.toLocaleString()}`;
  }
  return base;
}

/** The picture count inside a server sentence, with the words joining it on. */
const COUNT_IN_SUMMARY =
  /'[^']*'| \u00b7 [\d,]+ pictures? to the Scrapheap$|(?: (?:for|from|to|with))? [\d,]+ (?:picture\(s\)|pictures?|duplicates)(?=\s|$)/g;

/**
 * The server's sentence without its picture count, for a receipt that shows
 * the count on its own: "Moved 1284 pictures to the Scrapheap" reads "Moved to
 * the Scrapheap". A quoted name is left alone, whatever it says.
 *
 * @param {Object} operation
 * @returns {string}
 */
export function receiptTitle(operation) {
  const raw = String(operation?.summary ?? "").trim();
  if (!raw) return humanizeOpType(operation?.op_type);
  return raw
    .replace(COUNT_IN_SUMMARY, (part) => (part.startsWith("'") ? part : ""))
    .trim();
}

function humanizeOpType(opType) {
  const key = String(opType ?? "").trim();
  if (!key) return "Change";
  const words = key.replace(/[._]/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** The order the kinds of skipped part are named in. */
const SKIPPED_KINDS = [
  "picture",
  "face",
  "set",
  "project",
  "person",
  "pending",
];

/**
 * Say what an undo or redo could not put back, from the server's results.
 *
 * Each result lists, per kind of part, how many pictures or faces had nothing
 * left to write to and the deleted sets, projects or people they named
 * (`skipped`). The server applied the rest. The counts of every result are
 * added up per kind, and the deleted targets joined, before the note is
 * worded, so two steps that each skipped one picture read as two. When every
 * result says that left nothing to change, the note says so first.
 *
 * @param {Array<Object|null>} results - the undo or redo responses of one step.
 * @returns {string} the note, or "" when nothing was skipped.
 */
export function skippedNote(results) {
  const list = results.filter(Boolean);
  const totals = new Map();
  for (const result of list) {
    for (const part of Array.isArray(result.skipped) ? result.skipped : []) {
      if (!SKIPPED_KINDS.includes(part?.kind)) continue;
      const total = totals.get(part.kind) ?? { count: 0, targets: new Set() };
      total.count += Number(part.count) || 0;
      for (const id of part.target_ids ?? []) total.targets.add(id);
      totals.set(part.kind, total);
    }
  }
  const was = (n) => (n === 1 ? "was" : "were");
  const pictures = (n) => (n === 1 ? "1 picture" : `${n} pictures`);
  const faces = (n) => (n === 1 ? "1 face" : `${n} faces`);
  const deleted = (kind, targets) => {
    const noun = kind === "pending" ? "person" : kind;
    if (targets === 1) return `a deleted ${noun}`;
    return `${targets} deleted ${noun === "person" ? "people" : `${noun}s`}`;
  };
  const sentences = SKIPPED_KINDS.filter((kind) => totals.has(kind)).map(
    (kind) => {
      const { count: n, targets } = totals.get(kind);
      const where = deleted(kind, targets.size);
      if (kind === "picture") {
        return `${pictures(n)} ${was(n)} deleted for good and ${was(n)} skipped`;
      }
      if (kind === "face") {
        return `${faces(n)} no longer ${n === 1 ? "exists" : "exist"}`;
      }
      if (kind === "person") {
        return `${faces(n)} ${was(n)} not put back on ${where}`;
      }
      if (kind === "pending") {
        return `${pictures(n)} ${was(n)} not left waiting for ${where}`;
      }
      return `${pictures(n)} ${was(n)} not put back in ${where}`;
    },
  );
  if (!sentences.length) return "";
  const text = sentences.join(". ");
  return list.every((result) => result.nothing_applied)
    ? `Nothing changed: ${text}`
    : text;
}

/**
 * Local time-of-day label for a history row, matching the design's `14:02`.
 * @param {string} createdAt - ISO timestamp from the API (UTC, naive).
 * @param {string} format - the user's `dateFormat` preference; it picks the
 *   12- or 24-hour clock.
 * @returns {string} `HH:MM`, or `""` when unparseable.
 */
export function formatOperationTime(createdAt, format) {
  if (!createdAt) return "";
  // The API serialises naive UTC datetimes; without the marker the browser
  // reads them as local and every row is off by the UTC offset.
  const text = String(createdAt);
  const iso = /(Z|[+-]\d{2}:?\d{2})$/.test(text) ? text : `${text}Z`;
  return formatUserClock(new Date(iso), format);
}

export const useOperationStore = defineStore("operation", () => {
  // ── Server state ─────────────────────────────────────────────────────────
  /** The newest rows of the log, newest FIRST (the order the API returns). */
  const operations = ref([]);
  /**
   * The newest `applied` rows, read on their own: in `operations` the undone
   * and superseded rows take places in the window, so the undo stack would
   * shrink with every undo ever made rather than hold the newest 50 steps.
   */
  const appliedOperations = ref([]);
  const canUndo = ref(false);
  const canRedo = ref(false);
  const nextUndo = ref(null);
  const nextRedo = ref(null);
  /** True while an undo/redo round-trip is in flight - the control disables. */
  const busy = ref(false);
  /** True once the first successful refresh has landed. */
  const loaded = ref(false);

  // ── Receipt state ────────────────────────────────────────────────────────
  // At most one. `key` increments on every raise so the component can re-run
  // its enter transition and restart the drain even when the pill is replaced
  // in place rather than unmounted.
  const receipt = ref(null);
  let receiptKey = 0;
  let receiptTimer = null;
  let receiptRemaining = 0;
  let receiptStartedAt = 0;
  let receiptPaused = false;
  /** Is the notice drawn large, with the pictures in it? */
  const receiptOpen = ref(false);
  /** Large until it is closed: opened by a click or by itself, not by a hover. */
  const receiptPinned = ref(false);

  /**
   * A second sentence the CALLER wants on the next receipt of one op type.
   *
   * The server's `summary` says what an operation did; some actions also have
   * something to say about what they deliberately did NOT do: Keep cover only
   * skips a whole stack when a locked set or a character link would lose data.
   * That belongs on the same pill as the move: two surfaces for one action means
   * the user reads the reassuring half and dismisses the half that needed a
   * decision.
   *
   * Held as `{ opType, note }` and consumed by the FIRST receipt built, matching
   * op type or not, so a note can never drift onto a later unrelated action. A
   * mismatched receipt drops it instead of carrying it forward.
   */
  let pendingReceiptNote = null;

  // Highest operation id seen by a completed refresh. Used to tell a genuinely
  // new operation from a re-read of the same history - an id we have already
  // seen must never raise a second receipt. `null` means never loaded; `0`
  // means loaded and the log was empty (ids start at 1), so the first
  // operation a fresh library records still narrates.
  let highWaterMark = null;

  // Coalesce overlapping refreshes: WS bursts collapse into one in-flight
  // request plus at most one trailing refetch. A queued call that wanted a
  // receipt keeps it: the refetch narrates if any caller behind it asked to.
  // A queued caller goes on once that refetch is in, so an undo never names a
  // step from a read that started before it.
  let inFlight = false;
  let queuedReads = [];
  let queuedNarrate = false;

  // Every request belongs to exactly one authentication epoch. Reset aborts
  // the transport where possible and the epoch check remains the backstop for
  // mocks/transports that settle after abort.
  let sessionEpoch = 0;
  const activeRequests = new Set();
  // Changes the app still sends, a large rating in parts for example. An undo
  // waits for them: a part stored after it would leave half of the step.
  const openSends = new Set();

  /** @param {Promise<*>} sending - ends with the last answer. */
  function holdUndoFor(sending) {
    openSends.add(sending);
    const end = () => openSends.delete(sending);
    sending.then(end, end);
  }

  async function waitForSends() {
    // Again, as another change can start meanwhile.
    while (openSends.size) {
      await Promise.allSettled(openSends);
      // Without this the receipt would name the step before the one just sent.
      await refresh({ narrate: false });
    }
  }

  function beginRequest() {
    const request = { epoch: sessionEpoch, controller: new AbortController() };
    activeRequests.add(request);
    return request;
  }

  function finishRequest(request) {
    activeRequests.delete(request);
  }

  function requestIsCurrent(request) {
    return request.epoch === sessionEpoch && !request.controller.signal.aborted;
  }

  // Trailing-edge debounce for WS-driven re-reads, and whether anything in the
  // current window came from this client (and may therefore narrate itself).
  let wsDebounceTimer = null;
  let wsNarrate = false;

  // Ctrl+Z presses waiting behind an in-flight undo.
  let queuedUndos = 0;

  // ── Ghost state ──────────────────────────────────────────────────────────
  /** `{ids}` of the pictures the latest undo/redo brought back, or null. */
  const lastRestore = ref(null);
  /**
   * `{ids}` of the pictures the latest undo/redo changed in place (a rating, a
   * heart, ...), or null. Pictures it moved in or out of the Scrapheap are not
   * in it: those have their own paths.
   */
  const lastHistoryChange = ref(null);
  /** Picture ids whose tiles are ghosted in place, awaiting their undo window. */
  const ghostPictureIds = ref([]);
  /** `none` | `pending` | `committed` - see the constants above. */
  const ghostState = ref(GHOST_NONE);
  /**
   * Ids whose window has closed and which the grid must now drop. A hand-off
   * queue, not a state: collapsing is an imperative grid op and the store does
   * not reach into the grid. The grid drains it with `takeCollapsingGhosts()`.
   */
  const collapsingPictureIds = ref([]);
  /**
   * The latest "take me back to that step" request from an undo refusal's
   * notice: `{kind, operationIds?, seq}`, or null. `UndoControl` acts on it.
   */
  const recoveryRequest = ref(null);
  let recoverySeq = 0;
  /** The `receipt.key` that owns the live set, or null while unadopted. */
  let ghostReceiptKey = null;
  let ghostAdoptTimer = null;

  // ── Derived history ──────────────────────────────────────────────────────
  /**
   * The undo stack, newest first, capped at `HISTORY_LIMIT`. Only `applied`
   * rows: an `undone` row belongs to the redo side and a `superseded` one was
   * cleared by a later action and can never come back.
   */
  const past = computed(() =>
    appliedOperations.value
      .filter((op) => op?.status === "applied")
      .slice(0, HISTORY_LIMIT),
  );

  /**
   * Steps that have been undone and can still be redone - the struck-through
   * rows at the top of the History popover. `superseded` rows are excluded:
   * a new action cleared them, which is exactly when the design says they go.
   */
  const future = computed(() =>
    operations.value.filter((op) => op?.status === "undone"),
  );

  /** How many steps the footer reports. */
  const historyCount = computed(() => past.value.length);

  /** Nothing recorded yet → the toolbar control is disabled, not hidden. */
  const hasHistory = computed(
    () => past.value.length > 0 || future.value.length > 0,
  );

  /**
   * Was the step Ctrl+Z would take back done somewhere else?
   *
   * An external operation updates the stack silently (a pill offering to undo
   * something the user did not just do is a trap), but the CONSEQUENCE is that
   * the undo target quietly becomes another tab's action while the control
   * looks unchanged. The affordance has to say so before it reverts something
   * the user never did.
   */
  const nextUndoIsExternal = computed(() => {
    if (!nextUndo.value) return false;
    const origin = nextUndo.value.origin_client_id;
    // No origin at all means a background job - also not this tab.
    if (!origin) return true;
    return origin !== myClientId();
  });

  function myClientId() {
    try {
      return useWsStore().clientId;
    } catch (e) {
      // Pinia not active (a bare unit test of a helper). Not fatal: without an
      // id every operation reads as external, which is the safe direction.
      console.warn("useOperationStore: no ws store for the client id", e);
      return null;
    }
  }

  // ── Receipt lifecycle ────────────────────────────────────────────────────
  function clearReceiptTimer() {
    if (receiptTimer != null) clearTimeout(receiptTimer);
    receiptTimer = null;
  }

  function armReceiptTimer(ms) {
    clearReceiptTimer();
    receiptRemaining = ms;
    receiptStartedAt = Date.now();
    receiptPaused = false;
    // Red has no countdown.
    if (ms != null) receiptTimer = setTimeout(dismissReceipt, ms);
  }

  /** The ids of every loaded row of one step: its batch, or just itself. */
  function stepRows(operation) {
    const batchId = operation?.batch_id;
    const rows = batchId
      ? operations.value.filter((op) => op?.batch_id === batchId)
      : [];
    return rows.length ? rows : [operation];
  }

  /** Are these two the same undo step? */
  function isSameStep(entry, operation) {
    if (!entry || !operation || entry.local) return false;
    return entry.batchId
      ? entry.batchId === operation.batch_id
      : entry.operationId != null && entry.operationId === operation.id;
  }

  /**
   * Build the receipt payload for one operation.
   *
   * @param {Object} operation - the operation row being narrated.
   * @param {'did'|'undone'|'blocked'} mode - `did` after the action, `undone`
   *   after reverting it (the pill flips in place and offers Redo), `blocked`
   *   when the operation was recorded for audit but cannot be reversed.
   * @param {number} [steps=1] - how many history steps this receipt covers, so
   *   a multi-step undo says so instead of naming only the newest one.
   * @param {Object|null} [pictures=null] - the step's whole-batch count and
   *   previews from {@link getOperationPictures}. Without it the count comes
   *   from the rows already loaded, and there is nothing to show large.
   * @param {string} [skipped=""] - what an undo or redo could not put back,
   *   from {@link skippedNote}.
   * @returns {Object} the receipt.
   */
  function buildReceipt(
    operation,
    mode,
    steps = 1,
    pictures = null,
    skipped = "",
  ) {
    const opType = operation?.op_type ?? "";
    const loss = lossOfOpType(opType);
    const batchId = operation?.batch_id ?? null;
    // One gesture can be several rows, and they can touch the same pictures.
    const rows = stepRows(operation);
    const targets = new Set(rows.flatMap((op) => op?.target_ids ?? []));
    const targetCount =
      pictures?.picture_count ??
      Math.max(targets.size, Number(operation?.target_count) || 0);
    // A gesture over several tags is named by its newest one, and says so.
    const title = receiptTitle(operation);
    const others = new Set(rows.map(receiptTitle));
    others.delete(title);
    const level =
      mode === "did" ? receiptLevel(loss, targetCount) : "plain";
    // Consumed by the first receipt built after it was set, whether or not the
    // op type matches: carrying it forward would eventually land it on an
    // unrelated action, and a wrong second sentence is worse than none.
    const note =
      pendingReceiptNote && pendingReceiptNote.opType === opType
        ? pendingReceiptNote.note
        : "";
    pendingReceiptNote = null;
    receiptKey += 1;
    return {
      key: receiptKey,
      mode,
      operationId: operation?.id ?? null,
      batchId,
      opType,
      icon: iconForOpType(opType),
      summary: others.size ? `${title} and ${others.size} more` : title,
      // What the action deliberately left alone, as a second sentence on the
      // same pill. Empty for everything that has nothing to add.
      note,
      // What the undo or redo behind this pill could not put back. Unlike the
      // note it stays once the pill reads "Undone": that is when it applies.
      skipped,
      targetCount,
      pictures,
      steps,
      loss,
      level,
      // Whether the step behind this pill can actually be taken back. The
      // ghosted tiles read it: holding them open for an undo that does not
      // exist would promise something the Undo button cannot deliver.
      undoable: operation?.undoable !== false,
      durationMs: RECEIPT_MS_BY_LEVEL[level],
    };
  }

  /**
   * Build and raise the receipt of one undo step, its pictures included.
   *
   * The count and the previews are read first, so the notice arrives once, at
   * its final size and colour. A failed read costs only the previews and is
   * logged. Dropped when another receipt was raised in the meantime: that one
   * is newer.
   *
   * @param {Object} operation
   * @param {'did'|'undone'|'blocked'} mode
   * @param {number} [steps=1]
   * @param {string} [skipped=""] - from {@link skippedNote}.
   * @returns {Promise<void>}
   */
  async function raiseReceipt(operation, mode, steps = 1, skipped = "") {
    let pictures = null;
    if (steps === 1 && operation?.target_type !== TARGET_TAG_GROUP) {
      const live = receipt.value;
      if (mode === "undone" && isSameStep(live, operation) && live.pictures) {
        pictures = live.pictures;
      } else {
        const raisedBefore = receiptKey;
        const request = beginRequest();
        try {
          pictures = await getOperationPictures(operation.id, {
            signal: request.controller.signal,
          });
        } catch (e) {
          if (requestIsCurrent(request)) {
            console.warn(
              `useOperationStore: no pictures for operation ${operation?.id}; ` +
                "its notice is shown without them",
              e,
            );
          }
        } finally {
          finishRequest(request);
        }
        if (!requestIsCurrent(request) || receiptKey !== raisedBefore) return;
      }
    }
    showReceipt(buildReceipt(operation, mode, steps, pictures, skipped));
  }

  /**
   * Arm a second sentence for the next receipt of `opType`.
   *
   * Call it immediately BEFORE the `refresh()` that will narrate the action, so
   * the note and the operation it describes arrive together. A blank note
   * clears any armed one rather than queueing an empty sentence.
   *
   * An action sent as several requests under one batch can be narrated by a
   * picture event before its last request answers. Given that batch, a note
   * arriving after its pill is up is written onto the pill instead.
   *
   * @param {string} opType - the dotted op type the note belongs to.
   * @param {string} note - the sentence, already worded for the user.
   * @param {string|null} [batchId=null] - the action's batch, if it has one.
   * @returns {void}
   */
  function noteNextReceipt(opType, note, batchId = null) {
    const text = String(note ?? "").trim();
    const type = String(opType ?? "");
    const live = receipt.value;
    if (
      batchId != null &&
      live?.mode === "did" &&
      live.batchId === batchId &&
      live.opType === type
    ) {
      receipt.value = { ...live, note: text };
      pendingReceiptNote = null;
      return;
    }
    pendingReceiptNote = text ? { opType: type, note: text } : null;
  }

  /**
   * Raise a receipt, replacing any live one in place (never stacked).
   * @param {Object} entry - a payload from {@link buildReceipt}.
   */
  function showReceipt(entry) {
    if (!entry) return;
    // Before the swap, so a set whose pill is being replaced sees the raise.
    reconcileGhostsWithReceipt(entry);
    const live = receipt.value;
    // A large delete can narrate twice, once per request of its batch. The
    // second one updates the count and keeps what the reader did to the first.
    const grew =
      live?.mode === entry.mode &&
      entry.batchId != null &&
      live.batchId === entry.batchId &&
      live.level === entry.level;
    // The pill's second sentence belongs to the whole batch.
    if (grew && !entry.note && live.note) entry.note = live.note;
    receipt.value = entry;
    armReceiptTimer(entry.durationMs);
    if (!grew) {
      const opens = entry.level === "red" && Boolean(entry.pictures);
      receiptOpen.value = opens;
      receiptPinned.value = opens;
    }
    if (receiptPinned.value) pauseReceipt();
  }

  /**
   * Draw the live notice large or small.
   *
   * Pinned, it stays large and its countdown stops until it is made small.
   * Unpinned is the hover's: the countdown is held by the pointer instead.
   *
   * @param {boolean} open
   * @param {Object} [options]
   * @param {boolean} [options.pinned=open]
   */
  function setReceiptOpen(open, { pinned = open } = {}) {
    if (!receipt.value) return;
    receiptOpen.value = open;
    receiptPinned.value = open && pinned;
    if (receiptPinned.value) pauseReceipt();
  }

  /** Bumped to ask the toolbar's undo control to open its History list. */
  const historyRequests = ref(0);
  function requestHistory() {
    historyRequests.value += 1;
  }

  /**
   * Whether a screen that narrates local receipts is showing. Set by that
   * screen (the model shelf's list tab); off, a local receipt is neither raised
   * nor kept, so its Undo can never act where nothing shows it.
   */
  let localReceiptHost = false;

  /**
   * Mark a local-receipt screen as showing or gone. Going retires a live local
   * receipt: its Undo means nothing on another screen.
   *
   * @param {boolean} on
   */
  function setLocalReceiptHost(on) {
    localReceiptHost = Boolean(on);
    if (!localReceiptHost && receipt.value?.local) dismissReceipt();
  }

  /**
   * Raise a receipt for a write that is not in the operation log.
   *
   * The model shelf's workflow sets live in the hub, not the library, so there
   * is no operation row to narrate - but a receipt reads the same wherever it
   * is raised, so the pill is this one rather than a second system. The write
   * brings its own way back: `undo` resolves false when it failed (and said
   * so), and `redo` redoes the write and raises its own receipt. Always grey
   * and small: it touches no pictures, so there is no count and none to show.
   *
   * Dropped when no host screen is showing: a write that lands after the
   * reader left must not put its pill, or its Undo, on the grid.
   *
   * @param {Object} options
   * @param {string} options.summary - what just happened, worded for the user.
   * @param {string} options.icon - the mdi glyph for the action.
   * @param {Function} options.undo - `() => Promise<boolean>`.
   * @param {Function} options.redo - `() => Promise<*>`, null when it failed.
   */
  function showLocalReceipt({
    summary,
    icon,
    undo,
    redo,
  }) {
    if (!localReceiptHost) return;
    receiptKey += 1;
    showReceipt({
      key: receiptKey,
      mode: "did",
      operationId: null,
      batchId: null,
      opType: "",
      icon,
      summary: String(summary ?? "").replace(/\.$/, ""),
      note: "",
      skipped: "",
      targetCount: 0,
      pictures: null,
      steps: 1,
      loss: "nothing",
      level: "plain",
      undoable: true,
      durationMs: RECEIPT_MS,
      local: { undo, redo },
    });
  }

  /**
   * Take the live local receipt's action: Undo flips it to "Undone" with Redo,
   * Redo raises the write's own receipt again.
   *
   * The countdown is held while the call is out, so an undo that outlasts the
   * window is still narrated. An undo that raised a receipt of its own
   * (undoing a create goes through the delete verb) keeps that one up: it
   * carries the way back.
   *
   * @returns {Promise<void>}
   */
  async function takeLocalReceiptAction() {
    const entry = receipt.value;
    if (!entry?.local || busy.value) return;
    busy.value = true;
    // A hover or focus already holding it keeps holding it afterwards.
    const heldByReader = receiptPaused;
    pauseReceipt();
    try {
      if (entry.mode === "undone") {
        const done = await entry.local.redo();
        if (!done && receipt.value === entry) dismissReceipt();
        return;
      }
      const ok = await entry.local.undo();
      if (receipt.value !== entry) return;
      if (!ok || !localReceiptHost) {
        dismissReceipt();
        return;
      }
      receiptKey += 1;
      showReceipt({
        ...entry,
        key: receiptKey,
        mode: "undone",
        durationMs: RECEIPT_MS,
      });
    } finally {
      busy.value = false;
      if (receipt.value === entry && !heldByReader) resumeReceipt();
    }
  }

  /**
   * Retire the live receipt and its countdown.
   *
   * This is the single place the ghost window ends on time: the dwell timer
   * fires here, `resumeReceipt` funnels a drained countdown here, and an
   * explicit dismissal lands here too. Binding the ghosts to it - rather than
   * to a clock of their own - is what makes the hover freeze, the focus freeze
   * and the hidden-tab pause apply to the tiles for free.
   */
  function dismissReceipt() {
    clearReceiptTimer();
    if (ghostReceiptKey != null && receipt.value?.key === ghostReceiptKey) {
      commitGhosts();
    }
    receipt.value = null;
    receiptOpen.value = false;
    receiptPinned.value = false;
  }

  /**
   * The reader moved to another view. The receipt goes with the view it spoke
   * about, except a red one, which has no countdown and stays until it is
   * undone, dismissed or replaced. Its ghosted tiles close either way: a
   * filmstrip opened now must not list pictures that are in the Scrapheap.
   */
  function leaveView() {
    if (receipt.value?.level !== "red") dismissReceipt();
    else if (receipt.value.key === ghostReceiptKey) commitGhosts();
  }

  /**
   * Freeze the countdown (hover / focus-within). WCAG 2.2.1 - the user must be
   * able to read and reach an Undo button without it disappearing.
   */
  function pauseReceipt() {
    if (!receipt.value || receiptPaused || receiptTimer == null) return;
    clearTimeout(receiptTimer);
    receiptTimer = null;
    receiptRemaining = Math.max(
      0,
      receiptRemaining - (Date.now() - receiptStartedAt),
    );
    receiptPaused = true;
  }

  /** Resume a frozen countdown from where it stopped. */
  function resumeReceipt() {
    if (!receipt.value || !receiptPaused || receiptPinned.value) return;
    receiptPaused = false;
    if (receiptRemaining <= 0) {
      dismissReceipt();
      return;
    }
    receiptStartedAt = Date.now();
    receiptTimer = setTimeout(dismissReceipt, receiptRemaining);
  }

  // ── Ghost lifecycle ──────────────────────────────────────────────────────
  function clearGhostAdoptTimer() {
    if (ghostAdoptTimer != null) clearTimeout(ghostAdoptTimer);
    ghostAdoptTimer = null;
  }

  function resetGhostSet() {
    clearGhostAdoptTimer();
    ghostReceiptKey = null;
    ghostPictureIds.value = [];
    ghostState.value = GHOST_NONE;
  }

  /**
   * End the live set's window: hand its ids to the grid to remove, then forget
   * it. `pending → committed → none`, in one call, because `committed` only
   * exists as the hand-off.
   */
  function commitGhosts() {
    if (!ghostPictureIds.value.length) {
      resetGhostSet();
      return;
    }
    ghostState.value = GHOST_COMMITTED;
    collapsingPictureIds.value = [
      ...collapsingPictureIds.value,
      ...ghostPictureIds.value,
    ];
    resetGhostSet();
  }

  /**
   * Ghost a set of pictures that just went to the Scrapheap: their tiles stay
   * mounted, greyed, until the undo window closes.
   *
   * Any set already live is committed first - the design never stacks two
   * receipts, so the older set's one-click undo is gone the moment the newer
   * action raises its own pill, and a ghost with no live undo behind it is a
   * lie about what a click can still do.
   *
   * @param {Array<number|string>} ids - the pictures the server accepted.
   * @returns {boolean} false when ghosting does not apply (read-only session,
   *   or nothing to ghost) and the caller should drop the tiles outright.
   */
  function markGhosted(ids) {
    const wanted = (Array.isArray(ids) ? ids : []).filter(
      (id) => id !== null && id !== undefined,
    );
    if (!wanted.length) return false;
    // A read-only session never calls the undo endpoints and never renders the
    // control, so there is no window to hold the tiles open for.
    if (isReadOnly.value) return false;
    commitGhosts();
    ghostPictureIds.value = wanted;
    ghostState.value = GHOST_PENDING;
    ghostReceiptKey = null;
    clearGhostAdoptTimer();
    ghostAdoptTimer = setTimeout(() => {
      ghostAdoptTimer = null;
      console.warn(
        "useOperationStore: no receipt adopted the ghosted pictures within " +
          `${GHOST_ADOPT_TIMEOUT_MS}ms; collapsing them. The operation log did ` +
          "not report this action back to this tab (dropped socket, unrecorded " +
          "operation, or another tab's action took the newest slot).",
        wanted,
      );
      commitGhosts();
    }, GHOST_ADOPT_TIMEOUT_MS);
    return true;
  }

  /**
   * Take pictures back out of the ghost set - an undo landed and the tiles stay
   * where they are, at full strength, with no refetch flash.
   * @param {Array<number|string>} ids
   */
  function unghostPictures(ids) {
    const back = new Set((Array.isArray(ids) ? ids : []).map(String));
    if (!back.size) return;
    // The grid may hold a collapse back for a moment (behind the lightbox).
    if (collapsingPictureIds.value.some((id) => back.has(String(id)))) {
      collapsingPictureIds.value = collapsingPictureIds.value.filter(
        (id) => !back.has(String(id)),
      );
    }
    if (!ghostPictureIds.value.length) return;
    const remaining = ghostPictureIds.value.filter(
      (id) => !back.has(String(id)),
    );
    if (remaining.length === ghostPictureIds.value.length) return;
    if (!remaining.length) {
      resetGhostSet();
      return;
    }
    ghostPictureIds.value = remaining;
  }

  /**
   * Forget the ghost set WITHOUT collapsing it - the grid was rebuilt from a
   * fresh fetch, so the scrapheaped pictures are already absent and there is
   * nothing left to grey out. The receipt is deliberately untouched: undo stays
   * offered, it just has no tiles to un-ghost any more.
   */
  function dropGhosts() {
    if (ghostState.value === GHOST_NONE) return;
    resetGhostSet();
  }

  /** Drain the collapse queue. Returns the ids the grid must now remove. */
  function takeCollapsingGhosts() {
    const ids = collapsingPictureIds.value;
    collapsingPictureIds.value = [];
    return ids;
  }

  /**
   * Bind a fresh ghost set to the receipt that will own its window, or end the
   * set when a receipt that is not its own takes the pill's slot.
   */
  function reconcileGhostsWithReceipt(entry) {
    if (ghostState.value !== GHOST_PENDING) return;
    // The next request of the same delete narrates in place: same set, new key.
    if (
      ghostReceiptKey != null &&
      entry.mode === "did" &&
      entry.batchId != null &&
      entry.batchId === receipt.value?.batchId
    ) {
      ghostReceiptKey = entry.key;
      return;
    }
    const unadopted = ghostReceiptKey == null;
    if (unadopted && entry.mode === "did" && entry.loss === "pictures") {
      ghostReceiptKey = entry.key;
      clearGhostAdoptTimer();
      // Recorded for audit but not reversible: there is no undo to wait for, so
      // holding the tiles open would promise one that does not exist.
      if (!entry.undoable) commitGhosts();
      return;
    }
    // Any other raise replaced our pill in place (the design never stacks two),
    // so the one-click undo for this set is gone and the grid closes the gap.
    if (entry.key !== ghostReceiptKey) commitGhosts();
  }

  /** Un-ghost whatever an undo/redo response says it put back. */
  function applyLifecycleToGhosts(result) {
    const restored = result?.restored_picture_ids;
    if (Array.isArray(restored) && restored.length) {
      unghostPictures(restored);
      // A new object per undo, so a watcher sees the same ids twice.
      lastRestore.value = { ids: restored.slice() };
    }
  }

  // ── Server reads ─────────────────────────────────────────────────────────
  /**
   * Re-read the log and the undo state.
   *
   * @param {Object} [options]
   * @param {boolean} [options.narrate=true] - raise a receipt when the refresh
   *   reveals a new operation from THIS client. Own undo/redo actions pass
   *   `false` and raise their own receipt, so the two never race.
   * @returns {Promise<void>} ends after a read that began after this call.
   */
  async function refresh({ narrate = true } = {}) {
    if (isReadOnly.value) return;
    if (inFlight) {
      queuedNarrate = queuedNarrate || narrate;
      return new Promise((resolve) => queuedReads.push(resolve));
    }
    inFlight = true;
    const request = beginRequest();
    try {
      const [rows, appliedRows, state] = await Promise.all([
        listOperations({ limit: HISTORY_LIMIT, signal: request.controller.signal }),
        listOperations({
          status: "applied",
          limit: HISTORY_LIMIT,
          signal: request.controller.signal,
        }),
        getUndoState({ signal: request.controller.signal }),
      ]);
      if (!requestIsCurrent(request)) return;
      operations.value = Array.isArray(rows) ? rows : [];
      appliedOperations.value = Array.isArray(appliedRows) ? appliedRows : [];
      canUndo.value = Boolean(state?.can_undo);
      canRedo.value = Boolean(state?.can_redo);
      nextUndo.value = state?.next_undo ?? null;
      nextRedo.value = state?.next_redo ?? null;
      const previous = highWaterMark;
      const newest = operations.value[0];
      highWaterMark = Math.max(previous ?? 0, newest?.id ?? 0);
      loaded.value = true;
      retireSettledReceipt();
      if (narrate) await narrateNewest(previous, newest);
    } catch (e) {
      if (!requestIsCurrent(request)) return;
      // The stack is an affordance over a server that stays correct either
      // way, so a failed read must never break the toolbar - log and keep the
      // last known state rather than clearing it into a dead control.
      console.warn(
        "useOperationStore: failed to refresh the operation log; keeping last state",
        e,
      );
    } finally {
      finishRequest(request);
      if (requestIsCurrent(request)) {
        inFlight = false;
        if (queuedReads.length) {
          const narrateNext = narrate || queuedNarrate;
          const waiting = queuedReads;
          queuedReads = [];
          queuedNarrate = false;
          refresh({ narrate: narrateNext }).then(() =>
            waiting.forEach((resolve) => resolve()),
          );
        }
      }
    }
  }

  /**
   * Retire a notice whose step was undone somewhere else (another tab, or the
   * History list). A red one has no countdown, so nothing else would end it.
   */
  function retireSettledReceipt() {
    const live = receipt.value;
    if (busy.value || live?.mode !== "did" || live.operationId == null) return;
    const row = operations.value.find((op) => op?.id === live.operationId);
    if (!row || row.status === "applied") return;
    // The pictures are back, so their tiles must not collapse.
    if (live.key === ghostReceiptKey) resetGhostSet();
    dismissReceipt();
  }

  /**
   * Raise a receipt for a newly-arrived operation, but only for this client's
   * own actions. An operation from another tab or a background job updates the
   * stack silently.
   */
  async function narrateNewest(previousHighWaterMark, newest) {
    if (!newest || newest.id == null) return;
    // First load: the whole history is "new". Narrating it would pop a receipt
    // for something that happened before the tab existed.
    if (previousHighWaterMark == null) return;
    if (newest.id <= previousHighWaterMark) return;
    if (newest.status !== "applied") return;
    const mine =
      newest.origin_client_id && newest.origin_client_id === myClientId();
    if (!mine) return;
    await raiseReceipt(newest, newest.undoable ? "did" : "blocked");
  }

  /**
   * A WebSocket picture-change event landed. The log has no event of its own,
   * so any picture mutation is the signal that the stack may have moved.
   * Origin is read from the event `data` (never a contextvar, never a guess),
   * and only to decide whether the change may narrate itself.
   *
   * Debounced on the trailing edge: a bulk action over thousands of pictures
   * emits a continuous stream of these, and the stack does not need to be
   * sub-second fresh. Without it the two reads would poll back to back at
   * round-trip speed for the whole run.
   *
   * @param {Object} payload - the parsed WS envelope.
   * @returns {Promise<void>} resolves once the re-read has landed.
   */
  function onPictureEvent(payload) {
    if (isReadOnly.value || !payload) return Promise.resolve();
    const mine =
      payload.origin_client_id && payload.origin_client_id === myClientId();
    // Any own-origin event in the window makes the whole window narratable:
    // dropping the flag because a background job's event arrived last would
    // silently swallow the user's own receipt.
    wsNarrate = wsNarrate || Boolean(mine);
    if (wsDebounceTimer != null) clearTimeout(wsDebounceTimer);
    return new Promise((resolve) => {
      wsDebounceTimer = setTimeout(() => {
        wsDebounceTimer = null;
        const narrate = wsNarrate;
        wsNarrate = false;
        refresh({ narrate }).then(resolve, resolve);
      }, WS_REFRESH_DEBOUNCE_MS);
    });
  }

  // ── Mutations ────────────────────────────────────────────────────────────
  /**
   * An undo or redo of a change that is not a picture's (filing tags under a
   * group, #2469) announces no picture: re-read what it restored.
   *
   * One that changed pictures in place announces them, but to THIS tab the
   * announcement is its own echo, which the grid suppresses because an
   * optimistic edit has usually applied it already. An undo or redo has no
   * optimistic edit, so name the pictures here for the views to re-read.
   * @param {Object} result - the undo/redo response.
   */
  function reloadRestoredDomains(result) {
    const moved = new Set([
      ...(result?.restored_picture_ids ?? []),
      ...(result?.scrapheaped_picture_ids ?? []),
    ]);
    const ops = result?.operations ?? [];
    // A turn reconciles itself: its undo or redo publishes a `pixels` event that
    // the grid applies for every origin, this tab's own echo included. Leave out
    // the pictures only a turn touched, so a turn's undo costs no card re-read
    // and, under an open lightbox, no whole-grid refetch on close.
    const reconciled = new Set();
    const other = new Set();
    const ratingFields = {};
    for (const op of ops) {
      if (op?.target_type !== "picture") continue;
      const into = SELF_RECONCILED_OP_TYPES.has(op?.op_type) ? reconciled : other;
      const field = RATING_FIELD_BY_OP_TYPE[op?.op_type];
      for (const id of op?.target_ids ?? []) {
        into.add(id);
        if (field) (ratingFields[String(id)] ??= []).push(field);
      }
    }
    const changed = (result?.picture_ids ?? []).filter(
      (id) => !moved.has(id) && (!reconciled.has(id) || other.has(id)),
    );
    // A new object per call, so a watcher sees the same ids twice.
    // `ratingFields` maps a picture id to the rating fields the step set on it.
    if (changed.length) lastHistoryChange.value = { ids: changed, ratingFields };
    if (ops.some((op) => op?.target_type === TARGET_TAG_GROUP)) {
      const tagGroups = useTagGroupsStore();
      void tagGroups.fetch({ force: true }).then(() => tagGroups.refilterGroupTerms());
    }
  }

  /**
   * Surface a failed undo/redo. Three shapes, because they mean three things:
   *
   *   409 - the stack moved under you (another tab got there first, or a new
   *         action superseded the redo stack). Ordinary, not a defect. When
   *         the step asked for is not the newest one (`undo_not_latest`), the
   *         notice says how to get back to it and offers the way there.
   *   423 - a locked picture set froze one of the targets. A state, not a
   *         failure: the user has to unlock the set, and the server's detail
   *         names it.
   *   else - a real error, on the error level's longest window.
   *
   * The text goes through `errorDetail`, never the raw `detail`: the 409, 410
   * and 423 refusals are objects, and an object pushed as text reads
   * "[object Object]".
   */
  function reportFailure(action, error) {
    const status = error?.response?.status;
    const said = errorDetail(error);
    let level = "error";
    let text;
    let noticeAction = null;
    if (status === 409) {
      level = "warning";
      text = said || `Nothing left to ${action}.`;
      noticeAction = recoveryAction(error?.response?.data?.detail);
    } else if (status === 423) {
      level = "warning";
      text =
        said ||
        `Could not ${action}: a locked picture set has frozen one of the pictures. Unlock the set to change it.`;
    } else {
      text = said || `Could not ${action}. ${error?.message ?? ""}`.trim();
    }
    console.warn(`useOperationStore: ${action} failed`, error);
    // A receipt still offering the action that just failed is a lie; retire it
    // before the notice explains what happened.
    dismissReceipt();
    try {
      useNoticeStore().push({
        level,
        text,
        key: `operation-${action}`,
        action: noticeAction,
      });
    } catch (e) {
      console.warn("useOperationStore: could not surface the failure", e);
    }
  }

  /** A press waited behind an undo, and another window's step landed meanwhile. */
  function reportNewerStep() {
    useNoticeStore().push({
      level: "warning",
      text: "Something else changed after that. The Undo button now shows it.",
      key: "operation-undo",
    });
  }

  /** A notice's own step is no longer the newest, so it cannot go back alone. */
  function reportBuriedStep(error) {
    console.warn("useOperationStore: the notice's step is not the newest", error);
    dismissReceipt();
    useNoticeStore().push({
      level: "warning",
      text: "Something else changed after this. Open History to undo back to it.",
      key: "operation-undo",
    });
  }

  /**
   * Did the server refuse *named* only because this window's own newer step
   * came after it? Its event is debounced, so an undo pressed right after an
   * action still names the step before it. Another window's newer step is not
   * ours to take back unseen, so for that the refusal stands.
   */
  async function ownStepCameAfter(error, named) {
    if (error?.response?.data?.detail?.code !== UNDO_NOT_LATEST) return false;
    await refresh({ narrate: false });
    return !nextUndoIsExternal.value && nextUndo.value?.id > (named?.id ?? 0);
  }

  /**
   * The one way back offered on an `undo_not_latest` refusal, or null.
   *
   * A notice carries one action (§9.4), so it is the recovery that loses
   * nothing: pictures the step put in the Scrapheap that are still there can
   * be restored from it without undoing the later work. Otherwise History,
   * opened on that step, so "undo back to it" is one choice away.
   *
   * @param {*} detail - the refusal's `detail`.
   * @returns {{label: string, handler: Function}|null}
   */
  function recoveryAction(detail) {
    if (detail?.code !== UNDO_NOT_LATEST) return null;
    if (detail.scrapheap_picture_ids?.length) {
      return {
        label: "Open Scrapheap",
        handler: () => requestRecovery({ kind: "scrapheap" }),
      };
    }
    return {
      label: "Show history",
      handler: () =>
        requestRecovery({
          kind: "history",
          operationIds: detail.operation_ids ?? [],
        }),
    };
  }

  /**
   * Hand a recovery to the toolbar's History control, which owns the popover
   * and the router. A hand-off, like `collapsingPictureIds`: the store does not
   * reach into components. The sequence number makes a repeat of the same
   * request a new one.
   *
   * @param {{kind: "history"|"scrapheap", operationIds?: number[]}} request
   */
  function requestRecovery(request) {
    recoverySeq += 1;
    recoveryRequest.value = { ...request, seq: recoverySeq };
  }

  /**
   * Tell the user that a shortcut they pressed had nothing to act on. A global
   * key binding that silently does nothing is the one unacceptable answer:
   * the user cannot tell it from a broken feature.
   */
  function reportNothingToDo(action) {
    try {
      useNoticeStore().push({
        level: "info",
        text: `Nothing to ${action}.`,
        key: `operation-nothing-to-${action}`,
      });
    } catch (e) {
      console.warn("useOperationStore: could not surface the empty stack", e);
    }
  }

  /**
   * Undo the newest reversible operation (and its whole batch).
   *
   * Pressing Ctrl+Z repeatedly is the canonical undo idiom, and each press
   * takes a round trip. A press that lands while one is in flight is QUEUED
   * (up to `MAX_QUEUED_STEPS`) rather than dropped, or four of five presses
   * would silently do nothing.
   *
   * Every press names the step it takes back: a notice its own
   * (`operationId`), the button and Ctrl+Z the one this window shows. Another
   * tab or a background file move can put a newer step on top, and an undo must
   * never take back something this window did not show: the server refuses a
   * step that is not the newest.
   *
   * @param {Object} [options]
   * @param {number|null} [options.operationId=null]
   * @returns {Promise<Object|null>} the API result, or null when it failed.
   */
  async function undo({ operationId = null } = {}) {
    if (isReadOnly.value) return null;
    if (busy.value) {
      if (queuedUndos < MAX_QUEUED_STEPS) queuedUndos += 1;
      return null;
    }
    if (!canUndo.value) {
      reportNothingToDo("undo");
      return null;
    }
    let target = null;
    busy.value = true;
    const request = beginRequest();
    const send = () =>
      undoLastOperation({
        operationId: operationId ?? target?.id ?? null,
        signal: request.controller.signal,
      });
    try {
      if (openSends.size) {
        const shownId = nextUndo.value?.id ?? 0;
        await waitForSends();
        if (!requestIsCurrent(request)) return null;
        if (
          operationId == null &&
          nextUndoIsExternal.value &&
          nextUndo.value.id > shownId
        ) {
          queuedUndos = 0;
          reportNewerStep();
          return null;
        }
      }
      target =
        operationId == null
          ? nextUndo.value
          : (operations.value.find((op) => op?.id === operationId) ?? null);
      const result = await send().catch(async (e) => {
        if (operationId != null || !(await ownStepCameAfter(e, target))) throw e;
        if (!requestIsCurrent(request)) throw e;
        target = nextUndo.value;
        return send();
      });
      if (!requestIsCurrent(request)) return null;
      // Before the receipt: the raise below would otherwise read as "a pill
      // that is not this set's" and collapse the very tiles the undo just
      // brought back.
      applyLifecycleToGhosts(result);
      reloadRestoredDomains(result);
      await refresh({ narrate: false });
      if (!requestIsCurrent(request)) return null;
      const reverted = target ?? result?.operations?.[0] ?? null;
      if (reverted) {
        await raiseReceipt(reverted, "undone", 1, skippedNote([result]));
      }
      if (
        queuedUndos > 0 &&
        nextUndoIsExternal.value &&
        nextUndo.value.id > (reverted?.id ?? 0)
      ) {
        queuedUndos = 0;
        reportNewerStep();
      }
      return result;
    } catch (e) {
      if (!requestIsCurrent(request)) return null;
      queuedUndos = 0;
      if (operationId != null && e?.response?.status === 409) {
        reportBuriedStep(e);
      } else {
        reportFailure("undo", e);
      }
      await refresh({ narrate: false });
      return null;
    } finally {
      finishRequest(request);
      if (requestIsCurrent(request)) {
        busy.value = false;
        if (queuedUndos > 0 && canUndo.value) {
          queuedUndos -= 1;
          undo();
        } else {
          queuedUndos = 0;
        }
      }
    }
  }

  /**
   * Re-apply the most recently undone operation (and its whole batch). Names
   * the step like `undo`, so the server refuses when another one is next.
   *
   * @param {Object} [options]
   * @param {number|null} [options.operationId=null] - a notice's own step.
   * @returns {Promise<Object|null>} the API result, or null when it failed.
   */
  async function redo({ operationId = null } = {}) {
    if (isReadOnly.value || busy.value) return null;
    if (!canRedo.value) {
      reportNothingToDo("redo");
      return null;
    }
    const target =
      operations.value.find((op) => op?.id === operationId) ?? nextRedo.value;
    busy.value = true;
    const request = beginRequest();
    try {
      const result = await redoOperation({
        operationId: operationId ?? target?.id ?? null,
        signal: request.controller.signal,
      });
      if (!requestIsCurrent(request)) return null;
      reloadRestoredDomains(result);
      await refresh({ narrate: false });
      if (!requestIsCurrent(request)) return null;
      // Redoing a move puts the pictures back in the Scrapheap. Their tiles are
      // on screen again (the undo reinstated them), so they ghost again for the
      // new receipt's window rather than vanishing - the same offer, both ways.
      const rescrapheaped = result?.scrapheaped_picture_ids;
      if (Array.isArray(rescrapheaped) && rescrapheaped.length) {
        markGhosted(rescrapheaped);
      }
      const replayed = target ?? result?.operations?.[0] ?? null;
      if (replayed) {
        await raiseReceipt(replayed, "did", 1, skippedNote([result]));
      }
      return result;
    } catch (e) {
      if (!requestIsCurrent(request)) return null;
      reportFailure("redo", e);
      await refresh({ narrate: false });
      return null;
    } finally {
      finishRequest(request);
      if (requestIsCurrent(request)) busy.value = false;
    }
  }

  /**
   * Undo every step from the newest down to, and including, `operationId` -
   * the History popover's "click a step to undo back to it".
   *
   * The server has no multi-step call: `POST /operations/{id}/undo` reverts
   * that operation and its batch, nothing newer. So the walk happens here,
   * newest first, and each response tells us which ids it actually reverted
   * (a batch takes its siblings with it), so a member already handled by an
   * earlier iteration is dropped rather than re-requested into a 409. Nothing
   * is swallowed: a real failure stops the walk and surfaces.
   *
   * @param {number} operationId - the step to stop at (it is undone too).
   * @returns {Promise<number>} how many operations were reverted.
   */
  async function undoTo(operationId) {
    if (isReadOnly.value || busy.value || operationId == null) return 0;
    const stepsTo = () => {
      const stopAt = past.value.findIndex((op) => op?.id === operationId);
      return past.value.slice(0, stopAt + 1);
    };
    if (!stepsTo().length) return 0;

    busy.value = true;
    const request = beginRequest();
    let reverted = 0;
    const results = [];
    let progressKey = null;
    try {
      if (openSends.size) await waitForSends();
      if (!requestIsCurrent(request)) return reverted;
      // Read after the wait: a change stored meanwhile is the newest step, and
      // the server refuses a step while a newer one is not undone.
      const targets = stepsTo();
      const oldest = targets[targets.length - 1];
      const steps = targets.length;
      const pending = targets
        .map((op) => op?.id)
        .filter((id) => id != null)
        .sort((a, b) => b - a);
      // One POST per step: a 20-step walk on a slow link would otherwise look
      // like the app froze, with the popover shut and both buttons greyed until
      // a receipt appeared from nowhere. Say what is happening while it happens.
      if (steps > 1) {
        progressKey = "operation-undo-progress";
        try {
          useNoticeStore().push({
            level: "info",
            text: `Undoing ${steps} steps…`,
            key: progressKey,
          });
        } catch (e) {
          console.warn("useOperationStore: could not report undo progress", e);
        }
      }
      while (pending.length) {
        const id = pending.shift();
        const result = await undoOperation(id, {
          signal: request.controller.signal,
        });
        if (!requestIsCurrent(request)) return reverted;
        results.push(result);
        applyLifecycleToGhosts(result);
        reloadRestoredDomains(result);
        const done = new Set((result?.operations ?? []).map((op) => op?.id));
        done.add(id);
        reverted += done.size;
        for (let i = pending.length - 1; i >= 0; i -= 1) {
          if (done.has(pending[i])) pending.splice(i, 1);
        }
      }
      await refresh({ narrate: false });
      if (!requestIsCurrent(request)) return reverted;
      if (oldest) {
        await raiseReceipt(oldest, "undone", steps, skippedNote(results));
      }
      return reverted;
    } catch (e) {
      if (!requestIsCurrent(request)) return reverted;
      reportFailure("undo", e);
      await refresh({ narrate: false });
      return reverted;
    } finally {
      finishRequest(request);
      if (requestIsCurrent(request)) busy.value = false;
      if (progressKey && requestIsCurrent(request)) {
        try {
          useNoticeStore().dismissByKey(progressKey);
        } catch (e) {
          console.warn(
            "useOperationStore: could not retire the progress notice",
            e,
          );
        }
      }
    }
  }

  /**
   * Undo one whole bulk action by its batch id - the single-call revert behind
   * a bulk report ("Collapsed 2,700 groups - Undo").
   * @param {string} batchId
   * @returns {Promise<Object|null>} the API result, or null when it failed.
   */
  async function undoBatchById(batchId) {
    if (isReadOnly.value || busy.value || !batchId) return null;
    busy.value = true;
    const request = beginRequest();
    try {
      if (openSends.size) await waitForSends();
      if (!requestIsCurrent(request)) return null;
      const target =
        operations.value.find((op) => op?.batch_id === batchId) ?? null;
      const result = await undoBatch(batchId, {
        signal: request.controller.signal,
      });
      if (!requestIsCurrent(request)) return null;
      applyLifecycleToGhosts(result);
      reloadRestoredDomains(result);
      await refresh({ narrate: false });
      if (!requestIsCurrent(request)) return null;
      const reverted = target ?? result?.operations?.[0] ?? null;
      if (reverted) {
        await raiseReceipt(reverted, "undone", 1, skippedNote([result]));
      }
      return result;
    } catch (e) {
      if (!requestIsCurrent(request)) return null;
      reportFailure("undo", e);
      await refresh({ narrate: false });
      return null;
    } finally {
      finishRequest(request);
      if (requestIsCurrent(request)) busy.value = false;
    }
  }

  /** Drop every trace of the previous session (logout / vault switch). */
  function reset() {
    sessionEpoch += 1;
    for (const request of activeRequests) request.controller.abort();
    activeRequests.clear();
    openSends.clear();
    inFlight = false;
    queuedReads.forEach((resolve) => resolve());
    queuedReads = [];
    queuedNarrate = false;
    busy.value = false;
    dismissReceipt();
    resetGhostSet();
    collapsingPictureIds.value = [];
    recoveryRequest.value = null;
    if (wsDebounceTimer != null) clearTimeout(wsDebounceTimer);
    wsDebounceTimer = null;
    wsNarrate = false;
    queuedUndos = 0;
    pendingReceiptNote = null;
    try {
      useNoticeStore().dismissByKey("operation-undo-progress");
    } catch (e) {
      console.warn("useOperationStore: could not retire stale undo progress", e);
    }
    operations.value = [];
    appliedOperations.value = [];
    canUndo.value = false;
    canRedo.value = false;
    nextUndo.value = null;
    nextRedo.value = null;
    loaded.value = false;
    highWaterMark = null;
  }

  // The undo stack is the previous credential's history - it goes with the rest
  // of the session state, through the one chokepoint in apiClient.
  const unsubscribeSessionReset = onSessionReset(reset);
  onScopeDispose(() => unsubscribeSessionReset());

  return {
    // state
    operations,
    appliedOperations,
    canUndo,
    canRedo,
    nextUndo,
    nextRedo,
    busy,
    loaded,
    receipt,
    receiptOpen,
    receiptPinned,
    historyRequests,
    ghostPictureIds,
    lastRestore,
    lastHistoryChange,
    ghostState,
    collapsingPictureIds,
    recoveryRequest,
    // computed
    past,
    future,
    historyCount,
    hasHistory,
    nextUndoIsExternal,
    // actions
    refresh,
    onPictureEvent,
    holdUndoFor,
    undo,
    redo,
    undoTo,
    undoBatchById,
    showReceipt,
    setReceiptOpen,
    requestHistory,
    showLocalReceipt,
    takeLocalReceiptAction,
    setLocalReceiptHost,
    buildReceipt,
    noteNextReceipt,
    dismissReceipt,
    leaveView,
    pauseReceipt,
    resumeReceipt,
    markGhosted,
    unghostPictures,
    dropGhosts,
    takeCollapsingGhosts,
    reset,
  };
});
