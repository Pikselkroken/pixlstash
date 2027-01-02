import {
  computed,
  onScopeDispose,
  reactive,
  ref,
  shallowRef,
  watch,
} from "vue";
import { defineStore } from "pinia";
import { clearModelIcons, setModelIcon } from "../api/modelIcons";
import { mergeModelCopies } from "../api/modelFiles";
import {
  addWorkflowSetMembers,
  BASE_MODEL_UNASSIGNED,
  createWorkflowSet,
  deleteModels,
  undoDeleteModels,
  deleteWorkflowSet,
  editModels,
  fetchWorkflowSets,
  fetchWorkflowTemplates,
  putSetVerdict,
  putMemberVerdict,
  forgetModels,
  listAdapters,
  listBaseModelCompletions,
  listCheckpoints,
  lookupBaseModelsOnline,
  markWorkflowSetSeen,
  mergeWorkflowSets,
  removeWorkflowSetMembers,
  renameWorkflowSet,
  setAdapterAttachments,
  setModelsHidden,
  setWorkflowSetDeclines,
  setWorkflowSetsHidden,
} from "../api/modelShelf";
import { onSessionReset } from "../utils/apiClient";
import {
  TRASH_UNAVAILABLE,
  confirmPermanentDelete,
} from "../composables/confirmPermanentDelete";
import { useConfirm } from "../composables/useConfirm";
import { useNoticeStore } from "./useNoticeStore";
import { favouritesFirst, useFavouritesStore } from "./useFavouritesStore";
import { useOperationStore } from "./useOperationStore";
import { errorDetail } from "../utils/apiError";
import {
  adapterKindKey,
  adapterKindLabel,
  allAlreadyIn,
  baseModelKey,
  collapseStacks,
  capabilityIcon,
  capabilityLabel,
  compareGroups,
  defaultSortDirection,
  deriveModelName,
  quantFromFilename,
  fileKindLabel,
  hideModelsVerb,
  inFolderScopeOf,
  locationState,
  movableCopies,
  presentCopies,
  SHELF_TYPES,
  shelfTypeLabel,
  shelfTypeOf,
  trashName,
  modelName,
  offlineFolders,
  UNSET_GROUP_KEY,
} from "../utils/modelShelf";
import {
  byEvidence,
  defaultSlot,
  handMadeBase,
  handMadeCard,
  handMadeName,
  headModel,
  headName,
  hideSetsVerb,
  identicalSets,
  PICK_ORDERS,
  railListed,
  rowBaseModel,
  rowMatches,
  setCard,
  setCheckpoint,
  setGroups,
  templateName,
  worksWith,
} from "../utils/workflowSets";
import { checksByKey, comboKey } from "../utils/setVerdicts";
import { activityOf, combinationsOfSet } from "../utils/setActivity";

/**
 * The Models sidebar's places (#2168). `sets` is the set grid; every other one
 * is the row list, narrowed. Not persisted, past the grid-or-list choice
 * `groupBy` already remembers: a place other than Sets and All models is a
 * question, as the `Show` filters below are. `folder` is one folder of the
 * Folders tree (#2203), opened by {@link setFolderScope} rather than by name.
 */
export const SHELF_PLACES = [
  "sets",
  "all",
  "favourites",
  "recent",
  "loose",
  "folder",
];

/** How far back *Recently added* reaches, by when a scan first saw the file. */
export const RECENT_DAYS = 30;

/** The list's grouping on All models and In no set yet: banded by Type. */
export const LIST_GROUP_BY = "type";

/**
 * The axes a list can be banded by, in the Sort panel's order. Workflow set is
 * the Sets place rather than an option, and folder is the sidebar's tree.
 */
export const LIST_GROUP_BY_KEYS = ["type", "base_model", "feature", "none"];

/** Where the `Show` selection is remembered between visits. */
const FILTERS_KEY = "pixlstash:modelShelfFilters";

/**
 * Bumped when a *default* below changes; a blob from another `v` is discarded.
 *
 * A remembered selection outlives the reason it was remembered. `Unclassified`
 * shipped off by default, so every blob written before this carries
 * `unclassified: false` whether or not anyone chose it - and a shelf that now
 * has something real to show under that box would have gone on hiding it from
 * exactly the people who have been using the screen longest (#927).
 */
const FILTERS_SCHEMA_VERSION = 1;

/**
 * Where the Models rail's and the slot pickers' order is remembered. Its own
 * key: it is not the shelf's sort, and a reset of the shelf's view does not
 * reach it.
 */
const PICK_ORDER_KEY = "pixlstash:modelPickOrder";

/**
 * Where the view axes are remembered: grouping, sort, and what is collapsed.
 *
 * A second key rather than more fields in {@link FILTERS_KEY}: `resetFilters`
 * clears everything under that one, and losing your sort order because you
 * cleared a filter is a different promise than the button makes.
 */
const VIEW_KEY = "pixlstash:modelShelfView";

/**
 * Bumped when the shape below changes; a blob from another `v` is discarded.
 *
 * Bumped to 2 for #1438, where `groupBy` changed DEFAULT rather than shape - and
 * **a version this file recognises rather than one it discards**, which is the
 * distinction worth keeping. Every blob written under 1 carries
 * `groupBy: "none"` whether anyone chose it or not, so the new default has to
 * reach people who already use the shelf; but nothing else in the blob went
 * stale, and the first version of this change threw the lot away because that is
 * what a bump conventionally means here. It cost every existing reader their
 * dragged column widths, their collapsed groups on five axes and their sort, for
 * a change to one field (#1479 review).
 *
 * So {@link VIEW_MIGRATIONS} names the fields a version is not allowed to carry
 * forward, and `storedView` reads every other field out of an older blob exactly
 * as it reads a current one. A future bump that really is a shape change still
 * discards: leave its version out of that table and it falls through to the
 * defaults whole.
 */
const VIEW_SCHEMA_VERSION = 3;

/**
 * Per stored version, the `view` fields a read must NOT take from it.
 *
 * A blob at version 1 predates the set grid, so its `groupBy` is not evidence of
 * a choice - `none` was the only thing it could say. Everything else it holds is
 * still exactly what the reader set.
 *
 * Below version 3 the Base column defaulted to 84px, too narrow for most labels,
 * and every view change wrote that default into the blob - so a stored `base`
 * width is not evidence of a drag either.
 */
const VIEW_MIGRATIONS = { 1: ["groupBy", "baseWidth"], 2: ["baseWidth"] };

/**
 * Ceiling on remembered collapsed groups, per axis, oldest dropped.
 *
 * Base models come from file metadata and folders from a registry, so neither
 * set is truly unbounded, but both are user-supplied strings and the blob must
 * not grow forever. Losing one only means a group opens.
 */
const MAX_COLLAPSED_KEYS = 200;

/** How long a failed completion fetch waits before the field may ask again. */
const COMPLETION_RETRY_MS = 30_000;

/**
 * The axes the shelf can group by. `none` is the flat F1 list.
 *
 * `feature` is the axis the multi-capability rule needs: a model that serves
 * several features is listed under EACH of them, which `groupsOf` supports for
 * the same reason a file copied into two folders would have needed it.
 *
 * `folder` is not an axis any more (#2168): the model folder is the sidebar's
 * slot, which limits the list rather than banding it. A stored `folder` reads
 * back as `type`, see `storedView`.
 */
export const GROUP_BY_KEYS = [
  "none",
  "workflow_set",
  "type",
  "base_model",
  "feature",
];

/**
 * The one axis that is not a band over the row list.
 *
 * `workflow_set` swaps the list for a card grid, because its groups OVERLAP: a
 * VAE belongs to every set it has run in, and a sticky band can only put a row
 * in one place. The other four stay exactly as they were - `groups` is not asked
 * to express this one, and the grid reads `setGroups` instead.
 */
export const GRID_GROUP_BY = "workflow_set";

/**
 * How an open set's tray draws its models: as cards, or as a list whose
 * columns are `Model`, `Kind`, `Size`, `In other sets`. The Workflows grid's
 * stack panel had the same pair until #1623 removed it.
 */
export const TRAY_VIEWS = ["grid", "list"];

/**
 * The four data columns the reader can resize, and what each starts at.
 *
 * `kind` and `size` are the resolved design's own
 * (ui_kits/app/model-shelf.html, row anatomy) and were fixed widths in the
 * stylesheet until the header strip gave them a grip. `base` was the kit's 84px
 * too, which ellipsised nearly every label; 140px holds the common ones whole. The Name column is
 * deliberately absent: it is the flexible track that takes whatever the others
 * leave, so it has no width of its own to remember.
 *
 * `date` is not in the kit - the column postdates it. 96px is what `ymd-jp`
 * needs, the widest of the eight day formats (`2026年08月16日`: three
 * full-width glyphs and eight tabular digits at `--text-xs`), and `locale`
 * hands back whatever the reader's browser writes - so it is the figure that
 * keeps the common formats clear of the ellipsis rather than a proof against
 * every one, and the grip is there for the reader it does not suit.
 */
export const COLUMN_KEYS = ["kind", "base", "size", "date", "sets"];

/** @type {Record<string, number>} */
export const DEFAULT_COLUMN_WIDTHS = { kind: 64, base: 140, size: 74, date: 96, sets: 56 };

/**
 * The floor each column is held above, per column rather than one figure.
 *
 * A floor keeps a column from being dragged to nothing and then being
 * unfindable to drag back, and what "nothing" means is different per column:
 * `Kind` holds a word like `Checkpoint`, `Base` holds a model name, and `Size`
 * holds five characters of right-aligned figure. One shared 48px let the two
 * wordy columns be dragged into permanent ellipsis. Each floor is at or under
 * that column's default, which is what keeps a stored default from being
 * clamped UP on read-back.
 *
 * `Date` is the fourth: 96px is what the widest of the day formats needs, so
 * its floor is the point below which the common ones start ellipsising rather
 * than a proof against every one.
 *
 * @type {Record<string, number>}
 */
export const MIN_COLUMN_WIDTHS = { kind: 64, base: 72, size: 56, date: 80, sets: 44 };

/**
 * The ceiling, which is a sanity bound on a stored blob and NOT the limit a
 * drag actually meets.
 *
 * It was a flat 200 for three columns, then 150 once the date column made it
 * four, chosen each time so every column at the ceiling could not overflow the
 * panel sideways on a 1024px window. That bound was doing the wrong job: it is
 * a guess about the narrowest panel anyone has, so on a wide one it stopped the
 * reader at four columns totalling ~600px and a Name track that could never be
 * less than about half the shelf - and it had to be re-derived every time a
 * column was added. The real limit is the panel
 * in front of the reader, so the header strip measures the Name track and
 * refuses to widen a column past `MIN_NAME_WIDTH` - see `ModelShelf.vue`. This
 * figure only has to be a number no legitimate column reaches.
 */
export const MAX_COLUMN_WIDTH = 400;

/**
 * Hold a width inside its column's bounds, or reject it.
 *
 * A finite NUMBER and nothing else. `Number()` coercion would take `null`,
 * `""`, `[]` and `false` as 0 and hand back the floor, so a stored blob
 * carrying `{"size": null}` would silently come back as a 56px column instead
 * of falling through to the default - which is the one thing the read-back
 * loop exists to prevent.
 *
 * @returns {number|null} the clamped width, or null if `px` is not one.
 */
export function clampColumnWidth(key, px) {
  if (typeof px !== "number" || !Number.isFinite(px)) return null;
  const n = Math.round(px);
  return Math.min(MAX_COLUMN_WIDTH, Math.max(MIN_COLUMN_WIDTHS[key], n));
}

/**
 * The sort keys: one per column, so every heading sorts. The first five mirror
 * `SortKey` in `routes/model_shelf.py`; `type` and `sets` are the client's own.
 *
 * Applied CLIENT-SIDE, and that is not a shortcut. `fetchRows` issues one
 * request per selected block and concatenates the results, so three
 * server-sorted lists would arrive correctly ordered and be destroyed by the
 * merge. Every field these keys read is already on the list payload, so sorting
 * here costs no request and no refetch when the user flips a direction.
 */
export const SORT_KEYS = [
  "added_at",
  "file_mtime",
  "name",
  "size",
  "base_model",
  "type",
  "sets",
];

/**
 * The set grid's own sort keys: a set card has no file date, type or base
 * column, so it does not take the row list's. Each carries its name, glyph,
 * the end it starts at (`natural`) and its directions in words, `[asc, desc]`.
 */
export const SET_SORT_LABELS = {
  used: {
    label: "Most used",
    icon: "mdi-image-multiple-outline",
    natural: "desc",
    words: ["Least used first", "Most used first"],
  },
  last_used: {
    label: "Last used",
    icon: "mdi-clock-outline",
    natural: "desc",
    words: ["Oldest first", "Newest first"],
  },
  name: {
    label: "Name",
    icon: "mdi-sort-alphabetical-variant",
    natural: "asc",
    words: ["A to Z", "Z to A"],
  },
  size: {
    label: "Size",
    icon: "mdi-harddisk",
    natural: "desc",
    words: ["Smallest first", "Largest first"],
  },
};
export const SET_SORT_KEYS = Object.keys(SET_SORT_LABELS);

const setNameCollator = new Intl.Collator(undefined, { numeric: true });

/**
 * What each set sort key reads off a card, given its combinations. `null` sorts
 * last in both directions, as an unanswered row does in `compareOn`.
 */
const SET_SORT_VALUE = {
  used: (group, combos) =>
    combos.reduce((sum, c) => sum + (Number(c.picture_count) || 0), 0),
  last_used: (group, combos) =>
    Date.parse(activityOf(combos).lastUsedAt) || null,
  name: (group) => group.card?.name || null,
  size: (group) => group.card?.sizeBytes ?? null,
};

/**
 * What each sort key reads off a row. `null` means the row cannot answer.
 * `sets` reads the model's set count from `membership` (`setMembership`), or
 * null while the sets are unread.
 */
const SORT_VALUE = {
  // A stack's date is its newest member's, never its cover's.
  added_at: (row) => row.newest_member_at || row.added_at || null,
  file_mtime: (row) => row.newest_file_mtime ?? null,
  name: (row) => row.name.text,
  // The cover alone understates a six-step run by about six times, in the
  // column the shelf exists to answer.
  size: (row) => row.total_size ?? row.file_size ?? null,
  // Sorted by the folded value so the run is by base rather than by spelling.
  base_model: (row) => baseModelKey(row) || null,
  type: (row) => shelfTypeLabel(row),
  sets: (row, membership) =>
    membership ? (membership.get(row.id)?.length ?? 0) : null,
};

/**
 * Order two rows on one key.
 *
 * A row with no value for the key sorts LAST IN BOTH DIRECTIONS, which is the
 * API's own contract for these keys. It is not "smallest": "this file records
 * no base model" is an unanswered question, and letting 37% of the shelf pile
 * up at whichever end the direction points is how a sort stops being one.
 */
function compareOn(a, b, key, direction, membership = null) {
  const left = SORT_VALUE[key](a, membership);
  const right = SORT_VALUE[key](b, membership);
  if (left === null || left === "")
    return right === null || right === "" ? 0 : 1;
  if (right === null || right === "") return -1;
  const sign = direction === "asc" ? 1 : -1;
  if (typeof left === "number" && typeof right === "number") {
    return (left - right) * sign;
  }
  return (
    String(left).localeCompare(String(right), undefined, {
      numeric: true,
      sensitivity: "base",
    }) * sign
  );
}

/** "1 model" / "12 models", so no receipt ever reads "1 models". */
function modelCount(n) {
  return `${Number(n).toLocaleString()} ${n === 1 ? "model" : "models"}`;
}

// Ceiling on one bulk thumbnail set, mirroring the clear route's
// `MAX_MODELS_PER_CLEAR` (`pixlstash/routes/model_icons.py`). The set route is
// per-model, so no server cap can see the gesture: Ctrl+A on a long shelf is
// one keystroke, and this is where it stops being one.
const MAX_MODELS_PER_ICON_SET = 500;

// How many of those uploads are in the air at once. A browser gives ~6 sockets
// per origin, so a wider fan-out only queues - and a queued request still burns
// the client's own 60 s timeout, which would report as failed writes the server
// had committed. It also leaves sockets for the row thumbnails.
const ICON_SET_CONCURRENCY = 6;

// The server's cap on a set name (`MAX_SET_NAME_LENGTH` in the set service).
const MAX_SET_NAME_LENGTH = 200;

// The glyph on each set verb's receipt: the one on the control that did it
// where there is one, else the picture sets' own add/remove glyphs.
const SET_RECEIPT_ICONS = {
  create: "mdi-plus",
  add: "mdi-playlist-plus",
  remove: "mdi-playlist-minus",
  rename: "mdi-pencil-outline",
  delete: "mdi-layers-remove",
  "keep-out": "mdi-call-split",
  restore: "mdi-restore",
  reset: "mdi-backup-restore",
  merge: "mdi-call-merge",
  hide: "mdi-eye-off-outline",
  unhide: "mdi-eye-outline",
};

/** What each curated column is called in a receipt. */
const FIELD_WORDS = {
  display_name: "name",
  base_model: "base model",
  kind: "algorithm",
  file_kind: "type",
  suggest_kind: "kind suggestion",
  capabilities: "features",
  trigger_words: "trigger words",
};

/**
 * Say what an edit did, naming the columns rather than the request.
 *
 * There is no undo here, so the receipt is the only record: it has to be
 * specific enough that a wrong bulk write is recognised as wrong immediately,
 * while the previous values are still in the reader's head.
 */
export function editReceipt(count, changes) {
  const fields = Object.keys(changes)
    .map((key) => FIELD_WORDS[key] || key)
    .join(" and ");
  // A rename is one model or one stack (the server refuses anything wider), so
  // a stack's member count is not news: it is still one name on one row. Only
  // when the name is all that was written: beside another column, the general
  // receipt below names both.
  const renameOnly = Object.keys(changes).length === 1;
  if (changes.display_name !== undefined && renameOnly) {
    return changes.display_name
      ? `Renamed to ${changes.display_name}.`
      : "Cleared the name. The shelf shows one derived from the filename.";
  }
  return `Set the ${fields} on ${modelCount(count)}.`;
}

/**
 * Say what a forget destroyed and what it left, in that order.
 *
 * The refusals are named rather than swallowed: "3 forgotten, 2 still on disk"
 * is the normal outcome of a selection made a minute ago, and a receipt that
 * reported only the 3 would read as a silent partial failure.
 *
 * The refusal reasons stay apart. "Still has a copy" is the gate doing its job
 * and the file is fine; "already gone" means the row had been forgotten before
 * this call reached it; "PixlStash's own" is a row nothing the owner does will
 * clear. Reporting any of the other two as "still has a copy" sends the reader
 * looking on the disk for a file that is not there.
 *
 * @param {number} gone - rows the call destroyed.
 * @param {number} kept - rows refused because a copy is still present or
 *   unreachable.
 * @param {number} [vanished=0] - rows that no longer existed to forget.
 * @param {number} [engines=0] - rows refused as PixlStash's own.
 */
export function forgetReceipt(gone, kept, vanished = 0, engines = 0) {
  const notes = [];
  if (kept) {
    notes.push(
      `${modelCount(kept)} still ${kept === 1 ? "has a copy" : "have copies"} and ${kept === 1 ? "was" : "were"} kept.`,
    );
  }
  if (engines) {
    notes.push(
      `${modelCount(engines)} ${engines === 1 ? "is one" : "are ones"} PixlStash downloaded for itself and would fetch again.`,
    );
  }
  if (vanished) {
    notes.push(
      `${modelCount(vanished)} ${vanished === 1 ? "was" : "were"} already gone.`,
    );
  }
  if (!gone) {
    return notes.length
      ? `Nothing was forgotten. ${notes.join(" ")}`
      : "Nothing to forget.";
  }
  return [`Forgot ${modelCount(gone)}.`, ...notes].join(" ");
}

/**
 * Say what a Civitai lookup filled, what it could not, and why.
 *
 * @param {Object} body - the route's receipt.
 * @returns {string}
 */
export function lookupReceipt(body) {
  const filled = body?.filled?.length ?? 0;
  const missing = body?.not_found?.length ?? 0;
  const skipped = body?.skipped?.length ?? 0;
  const notAsked = body?.not_asked?.length ?? 0;
  const parts = [`Filled ${modelCount(filled)}`];
  if (missing) parts.push(`${missing} not on Civitai`);
  if (skipped) parts.push(`${skipped} left alone`);
  if (notAsked) parts.push(`${notAsked} not asked (Civitai stopped answering)`);
  return parts.join(" · ");
}

/**
 * The refusals of a delete or a merge, with the models the trash did not take
 * apart: those are offered a permanent delete, and the receipt has the rest.
 */
function splitTrashRefusals(refused) {
  const trashed = (item) => item?.reason === TRASH_UNAVAILABLE;
  return {
    noTrash: (refused || []).filter(trashed).map((item) => item.id),
    others: (refused || []).filter((item) => !trashed(item)),
  };
}

/** Whether a refused model lost a file all the same. */
const someWent = (refused) =>
  (refused || []).some((item) =>
    ["partly_deleted", "deleted_for_good"].includes(item?.reason),
  );

/**
 * Say what a merge removed, where it put it, and what it left alone.
 *
 * The one sentence that has to be there is what SURVIVED: a reader who has just
 * removed a copy of a 20 GB checkpoint needs to know the shelf still holds the
 * model, or the receipt reads like the delete they did not ask for.
 *
 * The refusals reuse the delete's vocabulary where the reason is the same, and
 * the two that are this route's own are said in its own words: a keeper the shelf
 * cannot find is the refusal that saved the reader from a redownload, and "only
 * one copy" is a list that was a minute old.
 *
 * @param {number} gone - models now down to one copy.
 * @param {Array<{reason: string}>} refused - the server's refusals, verbatim.
 * @param {boolean} permanent - whether the copies were unlinked or trashed.
 * @param {string} trash - what the SERVER calls its trash.
 * @param {number} [filesRemoved=0] - how many files actually moved.
 */
export function mergeReceipt(
  gone,
  refused,
  permanent,
  trash,
  filesRemoved = 0,
) {
  const counts = new Map();
  for (const item of refused || []) {
    counts.set(item?.reason, (counts.get(item?.reason) || 0) + 1);
  }
  const notes = [];
  const note = (reason, sentence) => {
    const n = counts.get(reason);
    if (n) notes.push(sentence(n));
    counts.delete(reason);
  };
  note(
    "keeper_not_present",
    (n) =>
      `The copy you chose to keep is gone, so ${modelCount(n)} was left alone.`,
  );
  note("not_a_duplicate", (n) => `${modelCount(n)} already had only one copy.`);
  note(
    "no_such_copy",
    (n) =>
      `${modelCount(n)} no longer has the copy you chose. The shelf is catching up with that folder; try again in a moment.`,
  );
  note(
    "keeper_is_that_copy",
    (n) =>
      `${modelCount(n)} has two names for one file — a shortcut — so there was nothing to reclaim.`,
  );
  note(
    "not_a_user_folder",
    (n) =>
      `${modelCount(n)} keeps a spare copy in a folder PixlStash manages, which it will not delete from.`,
  );
  note(
    "is_a_builtin_engine",
    (n) =>
      `${modelCount(n)} ${n === 1 ? "is one" : "are ones"} PixlStash downloaded for itself and would fetch again.`,
  );
  note(
    "unreachable_copy",
    (n) =>
      `${modelCount(n)} ${n === 1 ? "has a copy" : "have copies"} on a drive that is not plugged in.`,
  );
  note(
    "partly_deleted",
    (n) => `${modelCount(n)} lost some spare copies before the removal failed.`,
  );
  note(
    "deleted_for_good",
    (n) =>
      `Windows deleted a spare copy of ${modelCount(n)} for good instead of moving it to the ${trash}.`,
  );
  note(
    "escapes_its_folder",
    (n) =>
      `${modelCount(n)} is recorded outside its own folder. The next scan of that folder corrects it.`,
  );
  note(
    "no_such_model",
    (n) => `${modelCount(n)} ${n === 1 ? "was" : "were"} already gone.`,
  );
  const rest = [...counts.values()].reduce((sum, n) => sum + n, 0);
  if (rest) {
    notes.push(`${modelCount(rest)} was left alone; the server said why.`);
  }
  if (!gone) {
    if (someWent(refused)) return notes.join(" ");
    return notes.length
      ? `Nothing was removed. ${notes.join(" ")}`
      : "There was nothing to merge.";
  }
  const spares =
    filesRemoved === 1 ? "The spare copy" : `${filesRemoved} spare copies`;
  const where = filesRemoved
    ? permanent
      ? `${spares} ${filesRemoved === 1 ? "is" : "are"} deleted.`
      : `${spares} ${filesRemoved === 1 ? "is" : "are"} in your ${trash}.`
    : "";
  return [`Kept one copy of ${modelCount(gone)}.`, where, ...notes]
    .filter(Boolean)
    .join(" ");
}

/**
 * Say what a delete destroyed, where it put it, and what it left alone.
 *
 * Where the bytes went is the first thing the reader needs, because it is the
 * difference between recoverable and not - so the trash is named rather than
 * implied, and a permanent delete says so in the same slot.
 *
 * The refusals are grouped by reason rather than counted together: "on a drive
 * that is not plugged in" is something the reader can act on, and "PixlStash's
 * own" is something they should stop trying to. Rolling both into "2 kept"
 * would leave them re-selecting rows to find out which was which.
 *
 * @param {number} gone - models whose files and rows were destroyed.
 * @param {Array<{reason: string}>} refused - the server's refusals, verbatim.
 * @param {boolean} permanent - whether the files were unlinked or trashed.
 * @param {string} trash - what the SERVER calls its trash.
 * @param {number} [filesRemoved=0] - how many files actually moved. Zero with
 *   `gone` above it is the row-only case - every copy was already off the disk -
 *   and saying "moved to the Trash" there would name a place the reader could go
 *   and fail to find them.
 */
export function deleteReceipt(
  gone,
  refused,
  permanent,
  trash,
  filesRemoved = 0,
) {
  const counts = new Map();
  for (const item of refused || []) {
    counts.set(item?.reason, (counts.get(item?.reason) || 0) + 1);
  }
  const notes = [];
  const note = (reason, sentence) => {
    const n = counts.get(reason);
    if (n) notes.push(sentence(n));
    counts.delete(reason);
  };
  note(
    "not_a_user_folder",
    (n) =>
      `${modelCount(n)} ${n === 1 ? "sits" : "sit"} in a folder PixlStash keeps for itself and ${n === 1 ? "was" : "were"} left alone.`,
  );
  note(
    "is_a_builtin_engine",
    (n) =>
      `${modelCount(n)} ${n === 1 ? "is one" : "are ones"} PixlStash downloaded for itself and would fetch again.`,
  );
  note(
    "unreachable_copy",
    (n) =>
      `${modelCount(n)} ${n === 1 ? "has a copy" : "have copies"} on a drive that is not plugged in.`,
  );
  note(
    "partly_deleted",
    (n) =>
      `${modelCount(n)} lost some of ${n === 1 ? "its" : "their"} copies before the delete failed, and ${n === 1 ? "was" : "were"} kept on the shelf so you can see what is left.`,
  );
  note(
    "deleted_for_good",
    (n) =>
      `Windows deleted a file of ${modelCount(n)} for good instead of moving it to the ${trash}. The shelf still lists ${n === 1 ? "the model" : "the models"}, so you can see what was lost.`,
  );
  note(
    "escapes_its_folder",
    (n) =>
      `${modelCount(n)} ${n === 1 ? "is" : "are"} recorded at a path outside the folder ${n === 1 ? "it belongs" : "they belong"} to; the next scan of that folder corrects it.`,
  );
  note(
    "no_such_model",
    (n) => `${modelCount(n)} ${n === 1 ? "was" : "were"} already gone.`,
  );
  // Anything the server adds later, and `delete_failed`: named as kept rather
  // than dropped, because a row still on the shelf with its file still on disk
  // is the one outcome the reader must not be left to discover for themselves.
  const rest = [...counts.values()].reduce((sum, n) => sum + n, 0);
  if (rest) {
    notes.push(
      `${modelCount(rest)} could not be deleted; the server log says why.`,
    );
  }

  if (!gone) {
    if (someWent(refused)) return notes.join(" ");
    return notes.length
      ? `Nothing was deleted. ${notes.join(" ")}`
      : "Nothing to delete.";
  }
  const head = !filesRemoved
    ? `Removed ${modelCount(gone)} from the shelf; the files were already gone.`
    : permanent
      ? `Permanently deleted ${modelCount(gone)}.`
      : `Moved ${modelCount(gone)} to the ${trash}.`;
  return [head, ...notes].join(" ");
}

/**
 * Say what an Assign wrote, and name what it could not write.
 *
 * Assign is the one shelf verb that is N calls rather than one, because the
 * route replaces a single adapter's whole attachment set. A partial failure is
 * therefore a real outcome and not an error case: four adapters attached and
 * one refused has to read as four attached, or the reader re-runs the verb on
 * the four that already landed.
 *
 * @param {number} done - adapters the call wrote.
 * @param {number} failed - adapters whose write was refused or never landed.
 * @param {string} entityName - the character or set, named rather than typed:
 *   "Assigned to Alice" is checkable against what the reader meant, and
 *   "Assigned to a character" is not.
 * @param {boolean} attaching - false when the verb was a detach.
 */
export function assignReceipt(done, failed, entityName, attaching) {
  const target = entityName || "that entity";
  const verb = attaching ? "Assigned" : "Removed";
  const preposition = attaching ? "to" : "from";
  const notes = failed ? ` ${modelCount(failed)} could not be written.` : "";
  if (!done) {
    return failed
      ? `Nothing was ${attaching ? "assigned" : "removed"}.${notes}`
      : `Nothing to ${attaching ? "assign" : "remove"}.`;
  }
  return `${verb} ${modelCount(done)} ${preposition} ${target}.${notes}`;
}

/**
 * The default view: the set grid, with the row list's grouping remembered apart.
 */
function defaultView() {
  return {
    // The set grid, not the flat list: "which of these work together" is the
    // question the shelf is actually asked, and a grouping that answers it only
    // once somebody finds the menu is not the default it deserves.
    groupBy: GRID_GROUP_BY,
    // The row list's own grouping, which `groupBy` takes whenever a place
    // other than Sets is open (#2168): remembered apart, so a visit to Sets
    // and back does not lose it.
    listGroupBy: LIST_GROUP_BY,
    sortKey: "added_at",
    sortDirection: "desc",
    // The set grid's sort, apart from the list's: its keys are its own.
    setSortKey: "used",
    setSortDirection: "desc",
    // How an open set's tray draws its models: as cards or as a comparison
    // list. Carried at all times and only read under `workflow_set`.
    // Remembered for every tray
    // rather than per tray, because the switch answers "how do I read a tray"
    // rather than anything about the one in front of you.
    trayView: "grid",
    // Favourites lead inside each group; the sort orders the rest. A tie-break,
    // never a place: off, a favourite sits where the sort puts it (#1578).
    favouritesFirst: true,
    columnWidths: { ...DEFAULT_COLUMN_WIDTHS },
  };
}

/**
 * The default `Show` selection, and therefore what "no active filter" means.
 *
 * `unclassified` is on, and it is a first-class state with its own checkbox,
 * never folded into either other bucket. `engines` is on for the same reason:
 * they are the answer to "where did my disk go", and on a measured machine
 * they are 118 GB against the adapters' few - invisible by default is how they
 * came to be missing from the shelf for three releases while the architecture
 * note claimed they were on it.
 * `adapterKinds: []` means *every* kind, not *no* kind - an empty multi-select
 * is unconstrained, the standard convention, and the only reading under which
 * a fresh install shows anything. `capabilities` reads the same way.
 */
function defaultFilters() {
  return {
    adapters: true,
    adapterKinds: [],
    checkpoints: true,
    // On, for the reason `engines` is on: a file nothing can classify is still
    // taking the disk the shelf exists to account for, and off by default is
    // how a 339 MB leftover in PixlStash's own download folder stayed invisible
    // (#927). The box is still there to turn it off.
    unclassified: true,
    engines: true,
    // The VAEs and text encoders a generation graph loads beside a checkpoint.
    // On for the same reason as the two above and rather more urgently: until
    // they had kinds of their own the big ones were counted as checkpoints, so
    // "what are my base models" answered with a list mostly made of encoders.
    support: true,
    baseModels: [],
    capabilities: [],
    // Deliberately NOT restored by `storedFilters()` on startup, unlike every box
    // above it. "Only the files written twice" is a question somebody asks once
    // while reclaiming disk, not a preference; remembered across a restart it is
    // a shelf that opens showing four rows of an eighteen-hundred-row library
    // with no obvious reason why.
    duplicatesOnly: false,
    // Draw the models this library hides too, marked, so one can be shown
    // again. Not restored on startup either, for the same reason: it is how a
    // hide is taken back, not a way to keep the shelf.
    showHidden: false,
    // The name filter's text, matched as a set's ＋ picker matches: the
    // name the row shows or its filename. Not restored on startup either: a
    // search is a question, and a shelf that opened still narrowed by
    // yesterday's would read as missing models.
    name: "",
    // Narrows to the favourites (models on the shelf, sets on the grid). Not
    // restored on startup, for the same reason as the two above: a filter is a
    // question, not a preference.
    favouritesOnly: false,
  };
}

/**
 * Read one remembered blob, or null when there is none to trust.
 *
 * Private mode, a disabled store or a corrupt blob all land here. Falling back
 * to the defaults is a fine outcome; a throwing getter that takes the whole
 * shelf with it is not.
 */
function readStored(key) {
  try {
    const raw = window.localStorage?.getItem(key);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch (err) {
    console.warn(`[shelf] could not read ${key}`, err);
    return null;
  }
}

/** Persist one blob. The choice still applies this session if this fails. */
function writeStored(key, value) {
  try {
    window.localStorage?.setItem(key, JSON.stringify(value));
  } catch (err) {
    console.warn(`[shelf] could not remember ${key} for next time`, err);
  }
}

/** Read the remembered selection, or null when there is none to trust. */
function storedFilters() {
  const parsed = readStored(FILTERS_KEY);
  // A blob an older build wrote is discarded whole rather than half-applied,
  // the same trade `storedView` makes: the alternative is carrying every past
  // default forward forever.
  if (!parsed || parsed.v !== FILTERS_SCHEMA_VERSION) return null;
  const filters = defaultFilters();
  // `support` is absent from every blob an earlier build wrote, which needs no
  // schema bump: the key simply misses this loop and keeps its default of on.
  for (const key of BLOCKS) {
    if (typeof parsed[key] === "boolean") filters[key] = parsed[key];
  }
  for (const key of ["adapterKinds", "baseModels", "capabilities"]) {
    if (Array.isArray(parsed[key])) {
      filters[key] = parsed[key].filter((v) => typeof v === "string");
    }
  }
  // Folded on the way in, because the facet and the match now key on the
  // FOLDED algorithm and a shipped build persisted the raw column. A remembered
  // `LoRA` would otherwise match no row and appear in no checkbox: the shelf
  // shows nothing, the Adapters box reads fully on, the one algorithm box reads
  // off, and the only way out is `Reset filters` - which also throws away the
  // base models and capabilities the user did not ask to lose.
  //
  // Folded rather than gated behind a `FILTERS_SCHEMA_VERSION` bump for that
  // same reason: the version discards the blob WHOLE, and this selection is
  // still exactly what the user chose. It only needs spelling the new way.
  filters.adapterKinds = [
    ...new Set(filters.adapterKinds.map(adapterKindKey).filter(Boolean)),
  ];
  return filters;
}

/** Read the remembered view axes, falling back to the defaults per field. */
function storedView() {
  const parsed = readStored(VIEW_KEY);
  const view = defaultView();
  if (!parsed) return view;
  // A blob from a version this build does not know is discarded whole rather
  // than half-applied. One it DOES know is read field by field, minus whatever
  // that version is not allowed to carry forward.
  const stale =
    parsed.v === VIEW_SCHEMA_VERSION ? [] : VIEW_MIGRATIONS[parsed.v];
  if (!stale) return view;
  // The Folder axis is gone (#2168): a grouping remembered as `folder` reads
  // back as Type, the band the sidebar's folder slot replaced it with.
  const axisOf = (key) => (key === "folder" ? "type" : key);
  if (
    !stale.includes("groupBy") &&
    GROUP_BY_KEYS.includes(axisOf(parsed.groupBy))
  ) {
    view.groupBy = axisOf(parsed.groupBy);
  }
  if (
    GROUP_BY_KEYS.includes(axisOf(parsed.listGroupBy)) &&
    axisOf(parsed.listGroupBy) !== GRID_GROUP_BY
  ) {
    view.listGroupBy = axisOf(parsed.listGroupBy);
  }
  // A list grouping remembered from before #2168 is the list's grouping now:
  // a migration, so only for a blob that carries no `listGroupBy` of its own.
  if (
    !GROUP_BY_KEYS.includes(axisOf(parsed.listGroupBy)) &&
    view.groupBy !== GRID_GROUP_BY
  ) {
    view.listGroupBy = view.groupBy;
  }
  if (TRAY_VIEWS.includes(parsed.trayView)) view.trayView = parsed.trayView;
  if (typeof parsed.favouritesFirst === "boolean") {
    view.favouritesFirst = parsed.favouritesFirst;
  }
  if (SORT_KEYS.includes(parsed.sortKey)) view.sortKey = parsed.sortKey;
  if (parsed.sortDirection === "asc" || parsed.sortDirection === "desc") {
    view.sortDirection = parsed.sortDirection;
  }
  if (SET_SORT_KEYS.includes(parsed.setSortKey)) {
    view.setSortKey = parsed.setSortKey;
    view.setSortDirection = SET_SORT_LABELS[parsed.setSortKey].natural;
  }
  if (parsed.setSortDirection === "asc" || parsed.setSortDirection === "desc") {
    view.setSortDirection = parsed.setSortDirection;
  }
  // Per column and clamped on the way in, for the reason the fields above are
  // read one at a time: a blob written before the columns could be dragged is
  // still a valid remembered sort, and a width edited by hand in devtools is
  // not a reason to hand back a shelf whose Size column is 4,000px wide.
  for (const key of COLUMN_KEYS) {
    if (key === "base" && stale.includes("baseWidth")) continue;
    const width = clampColumnWidth(key, parsed.columnWidths?.[key]);
    if (width !== null) view.columnWidths[key] = width;
  }
  return view;
}

/**
 * Read the remembered collapsed groups, keyed by the axis they belong to.
 *
 * Namespaced per axis so collapsing `Not set` under `Base model` does not also
 * collapse a folder that happens to be called the same thing, and so switching
 * axis and back restores what you had. Only the COLLAPSED set is stored: groups
 * default to expanded, so a base model that appears after this was written
 * still opens.
 */
function storedCollapsed() {
  const parsed = readStored(VIEW_KEY);
  const collapsed = {};
  for (const axis of GROUP_BY_KEYS) collapsed[axis] = new Set();
  // Same rule as `storedView`: a known older version is read, an unknown one is
  // discarded. What a reader collapsed under `Base model` did not stop being
  // true because the default axis changed.
  if (!parsed) return collapsed;
  if (parsed.v !== VIEW_SCHEMA_VERSION && !VIEW_MIGRATIONS[parsed.v]) {
    return collapsed;
  }
  for (const axis of GROUP_BY_KEYS) {
    const keys = parsed.collapsed?.[axis];
    if (!Array.isArray(keys)) continue;
    collapsed[axis] = new Set(
      keys
        .filter((k) => typeof k === "string" && k !== "")
        .slice(-MAX_COLLAPSED_KEYS),
    );
  }
  return collapsed;
}

/**
 * Every group a row belongs to on one band axis, as `{key, label, labelKind}`.
 *
 * A row belongs to exactly one Type and one base model, so those return one
 * group; `feature` returns one per capability. The list shape is what lets a
 * fan-out axis draw a row under each of its groups.
 *
 * `feature` is the axis that fans out, and for the same kind of reason:
 * Florence-2 captions AND detects, and the embedder's CLIP is both the search
 * encoder and the aesthetic scorer's backbone. Filing either under one heading
 * answers "what breaks if I delete this" wrongly, which is the question this
 * axis exists to answer, so the row appears under each. An adapter declares no
 * capability and is filed under its algorithm instead - see below.
 */
function groupsOf(row, axis) {
  if (axis === "type") {
    // The sidebar's Type rows, so a band and the row that filters to it are
    // one word (#2168). What no Type row takes (an engine, an unclassified
    // file) closes the list under one band rather than vanishing from it.
    const type = SHELF_TYPES.find((one) => one.key === shelfTypeOf(row));
    return [
      type
        ? { key: type.key, label: type.label, labelKind: "name" }
        : { key: UNSET_GROUP_KEY, label: "Other", labelKind: "name" },
    ];
  }
  if (axis === "feature") {
    const capabilities = Array.isArray(row.capabilities)
      ? row.capabilities
      : [];
    if (!capabilities.length) {
      // An adapter's algorithm IS its heading here. The row's own Kind column
      // has always read `LoRA`, so filing it under the catch-all left
      // the axis saying one thing and the cell beside it another - and it
      // swallowed most of the shelf into one bucket, which is the one shape a
      // grouping axis must not take. A checkpoint has no algorithm either, and
      // is headed by its FILE KIND two branches down for the same reason.
      //
      // `unknown` is excluded because it is not an algorithm: it is
      // `detect_adapter_kind`'s explicit refusal (`KIND_UNKNOWN`) for an
      // adapter whose tensor markers matched nothing it knows. Promoting that
      // to a heading would stand a second shrug next to the real one and call
      // it a feature - the confident wrong answer the classifier declined to
      // give. The comparison catches every spelling of it because the label is
      // trimmed and folded first.
      //
      // Keyed on the FOLDED value and labelled from it, the same split
      // `base_model` makes one branch down: the key is what a collapsed group
      // is remembered by, so keying on the label would orphan everyone's
      // stored `kind:GLoRA` the day this table learns to spell `glora`. The
      // `kind:` prefix keeps an algorithm out of the capability keyspace,
      // where a collision would silently merge two unrelated headings.
      const key = adapterKindKey(row.kind);
      if (row.file_kind === "adapter" && key && key !== "unknown") {
        return [
          {
            key: `kind:${key}`,
            label: adapterKindLabel(key),
            labelKind: "name",
          },
        ];
      }
      // The same argument one file kind over. A checkpoint, a VAE and a text
      // encoder never declare a capability - nothing scans one and writes
      // `model_capability` - so all three sat under the catch-all while
      // the cell beside them read `Checkpoint`. The sting is sharper here than
      // for adapters: a DECLARED checkpoint (an HF-cache repo, which enters as
      // `file_kind=engine`) DOES record the capability, so the axis drew a
      // `Checkpoint` header holding the one packaged model and left all eighty
      // scanned checkpoints out of it.
      //
      // Unprefixed, and that is the point - the opposite of the branch above.
      // `kind:` keeps an ALGORITHM out of the capability keyspace because a
      // collision there would merge two unrelated headings; here the collision
      // IS the fix, because `checkpoint` the file kind and `checkpoint` the
      // capability are one heading and the declared row keys on the latter. A
      // fifth file kind takes the same unprefixed key, and takes it knowingly:
      // the keyspace it shares is `CAPABILITY_LABELS`, which is short and
      // reviewable, not free text.
      //
      // `unknown` is excluded for the reason the algorithm above is: an
      // unclassified file is the classifier's shrug, and a heading called
      // "Unclassified" beside `Other` is the same shrug twice. It falls to
      // `Other` with everything else that says nothing.
      if (row.file_kind !== "unknown" && fileKindLabel(row.file_kind)) {
        return [
          {
            key: String(row.file_kind),
            label: fileKindLabel(row.file_kind),
            labelKind: "name",
            // "" for the support kinds, which no capability marks - the header
            // falls back to the axis glyph rather than borrowing a wrong one.
            icon: capabilityIcon(row.file_kind),
          },
        ];
      }
      // Whatever is left is `Other`, the SAME group the stored capability of
      // that name lands in. Two headings were two answers to one question:
      // "the classifier looked and found nothing it names" and "nobody has
      // said" are a distinction the reader cannot act on differently, and a
      // shelf that draws both makes them scan two buckets for one file.
      // Merged on the capability's own key, so it is one group and not two
      // spelled the same, exactly as `checkpoint` is above.
      return [
        {
          key: "other",
          label: capabilityLabel("other"),
          labelKind: "name",
          icon: capabilityIcon("other"),
        },
      ];
    }
    return capabilities.map((capability) => ({
      key: String(capability),
      label: capabilityLabel(capability),
      labelKind: "name",
      // The feature's own glyph, so eight headers read as eight things. Empty
      // for a capability this build does not know, which leaves the header on
      // the axis's glyph rather than on a wrong one.
      icon: capabilityIcon(capability),
    }));
  }
  if (axis === "base_model") {
    // Grouped by the FOLDED value, so four spellings of one base make one
    // header. The label is that canonical string: a header reading
    // `sdxl_base_v1-0` over rows that say `SDXL` would be the fold leaking.
    const base = baseModelKey(row);
    return base
      ? [{ key: base, label: base, labelKind: "name" }]
      : [
          {
            key: UNSET_GROUP_KEY,
            label: "Base model not set",
            labelKind: "name",
          },
        ];
  }
  return [];
}

/** The top-level type checkboxes, each one row bucket. */
const BLOCKS = [
  "adapters",
  "checkpoints",
  "unclassified",
  "engines",
  "support",
];

/** The blocks some workflow-set slot takes: what the Models rail lists. */
const RAIL_BLOCKS = ["adapters", "checkpoints", "unclassified", "support"];

/**
 * Which block a row came from, so a fetch only replaces what it asked for.
 *
 * `support` is the one block that is several kinds. A VAE, a text encoder, a
 * ControlNet and an upscaler are separate answers to "what is this file" and
 * one answer to "what does the shelf show", so they are separate `file_kind`s
 * and one checkbox - the alt being boxes nobody wants to tick separately.
 */
export const SUPPORT_KINDS = ["vae", "text_encoder", "controlnet", "upscaler"];

function blockOf(row) {
  if (row.file_kind === "checkpoint") return "checkpoints";
  if (row.file_kind === "unknown") return "unclassified";
  if (row.file_kind === "engine") return "engines";
  if (SUPPORT_KINDS.includes(row.file_kind)) return "support";
  return "adapters";
}

export const useModelShelfStore = defineStore("modelShelf", () => {
  // The per-browser hide list, retired with #1869; removed once it is seen.
  // Hides moved to the server, so the old copy is dead weight, not carried over.
  try {
    window.localStorage?.removeItem("pixlstash:modelShelfHiddenSets");
  } catch (err) {
    console.warn("[shelf] could not clear pixlstash:modelShelfHiddenSets", err);
  }
  const filters = reactive(storedFilters() || defaultFilters());
  /** Whether the Models rail is mounted; see `fetchedBlocks`. */
  const railMounted = ref(false);
  /** Grouping and sort. A view preference, not part of the `Show` selection. */
  const view = reactive(storedView());
  /** The owner's favourites (#1578); read on the shelf's mount, see ModelShelf. */
  const favouritesStore = useFavouritesStore();
  /** A model row's favourite, by its hash. A run is its cover's, as drawn. */
  const isFavouriteRow = (row) =>
    favouritesStore.isFavourite("model", row.sha256);
  /** Favourites lead inside a group, when the view asks; a tie-break only. */
  const leadFavourites = (list, isFav) =>
    view.favouritesFirst ? favouritesFirst(list, isFav) : list;
  /** Collapsed group keys, per axis. Replaced wholesale so templates react. */
  const collapsed = ref(storedCollapsed());
  /**
   * The sidebar's open place (#2168), one of {@link SHELF_PLACES}. Seeded from
   * `groupBy`, the one part of it that is remembered: the grid, or All models.
   */
  const place = ref(view.groupBy === GRID_GROUP_BY ? "sets" : "all");
  /**
   * The open folder of the Folders tree, `{folderId, path, locked}`, or null.
   * `path` is POSIX under the registered folder, `""` its root. The view is
   * one level, as a file manager's is; a `locked` folder (one PixlStash or
   * another tool lays out) cannot be browsed into, so it lists everything
   * under it. Only the `folder` place has one: the set grid never narrows by
   * folder, and opening a folder leaves Sets.
   */
  const folderScope = ref(null);
  /**
   * The axis the list is banded on. A folder is not banded: it holds a handful
   * of models, and its column headings sort them. `view.groupBy` keeps the
   * owner's grouping for when the folder is left.
   */
  const groupAxis = computed(() =>
    place.value === "folder" ? "none" : view.groupBy,
  );
  /** Every row fetched so far, across blocks. Not the shown set. */
  const rows = ref([]);
  /** Model ids the last scan added, for the `New` badge. Never persisted. */
  const newIds = ref(new Set());
  /**
   * Models arrived from the watched Downloads folder since the owner last
   * looked at the shelf: the sidebar's `new` tag on Models. The sidebar clears
   * it while the shelf is open. Never persisted.
   */
  const unseenArrivals = ref(false);
  /**
   * Model ids the Downloads intake moved in since the shelf was last left.
   * They wear the `New` badge too, and outlive the fetch that clears
   * `newIds`: the shelf re-reads on mount, so the notice's `Show` would
   * otherwise land on a row that has just lost its badge. Never persisted.
   */
  const arrivedIds = ref(new Set());
  const loading = ref(false);
  const error = ref("");
  /** True once a fetch has completed, so "empty" and "not asked yet" differ. */
  const loaded = ref(false);
  // Discards a list read the user has already overtaken, and one that was on
  // the wire when the credential changed. Every fetch takes the next number,
  // so only the newest one may write.
  let epoch = 0;

  function remember() {
    // The name text is left out: it is never restored, so writing it on every
    // keystroke would only leave a search lying in storage.
    const { name: _name, ...kept } = filters;
    writeStored(FILTERS_KEY, { v: FILTERS_SCHEMA_VERSION, ...kept });
  }

  /** Persist the view axes and the collapsed sets as one versioned blob. */
  function rememberView() {
    const blob = { v: VIEW_SCHEMA_VERSION, ...view, collapsed: {} };
    for (const axis of GROUP_BY_KEYS) {
      blob.collapsed[axis] = [...collapsed.value[axis]].slice(
        -MAX_COLLAPSED_KEYS,
      );
    }
    writeStored(VIEW_KEY, blob);
  }

  /**
   * Load every row the top-level type checkboxes ask for.
   *
   * One request per selected block, never one per kind or per base model:
   * those two narrow the fetched set in {@link visibleRows} instead. The list
   * already carries locations and attachments, so a row costs no follow-up,
   * and a base-model multi-select would otherwise be one request per option
   * with the results merged client-side anyway.
   *
   * A fetch REPLACES the blocks it asked for and LEAVES THE REST STANDING.
   * `rows` is therefore everything known, not the shown set: the type
   * checkboxes narrow in {@link visibleRows} like the other two. Overwriting
   * the whole array with a narrowed fetch is what used to delete the option
   * vocabularies, because both are derived from it: unticking Adapters
   * unmounted the kind checkboxes it is documented to grey, and unticking
   * Checkpoints dropped base models that stayed selected and persisted with
   * no box left to untick them.
   *
   * `epoch` discards a flight the user has already overtaken: three
   * checkboxes each refetch, so a slower earlier request could otherwise land
   * last and show adapters only while Checkpoints is ticked. Same shape as
   * `useLibrariesStore.refresh`.
   *
   * `markNew` is what a SCAN passes: the ids this fetch brought back that the
   * last one did not are what the scan added, and the rows wear a `New` badge
   * until the next fetch clears it. Diffed against the previous ids rather than
   * read off a timestamp, because "new" here means "this appeared while you
   * were looking", which is a fact about the two payloads and not about
   * `added_at` - a folder re-registered after a Forget hands back rows whose
   * `added_at` is months old and which are nonetheless new to this shelf.
   *
   * @param {{markNew?: boolean}} [options]
   */
  async function fetchRows({ markNew = false } = {}) {
    const startedAt = (epoch += 1);
    const before = new Set(rows.value.map((row) => row.id));
    loading.value = true;
    error.value = "";
    // Read before the request goes out: a tick while it is on the wire is the
    // next fetch's business.
    const blocks = fetchedBlocks();
    const hidesAtStart = modelHideEvents;
    try {
      const results = await Promise.all(blockRequests(blocks));
      if (startedAt !== epoch) return;
      const refreshed = new Set(blocks);
      rows.value = [
        ...rows.value.filter((row) => !refreshed.has(blockOf(row))),
        ...results.flat(),
      ];
      // Each row says whether this library hides it. Skipped when a hide was
      // sent or answered while the read was out: the local list is newer.
      if (modelHideEvents === hidesAtStart) {
        const hidden = new Set(hiddenModelIds.value);
        for (const row of results.flat()) {
          if (row.hidden) hidden.add(row.id);
          else hidden.delete(row.id);
        }
        hiddenModelIds.value = hidden;
      }
      // Cleared on every ordinary fetch, so the badge is exactly "what the scan
      // you just ran added" and never a stale mark from three refreshes ago.
      newIds.value = markNew
        ? new Set(
            rows.value.map((row) => row.id).filter((id) => !before.has(id)),
          )
        : new Set();
      loaded.value = true;
      pruneSelection();
      // A scan can add a model, and a model with no card is what the reader of
      // the set grid is looking for. Only a scan: an ordinary filter tick must
      // not re-run a window over every picture in the vault.
      if (markNew && setsLoaded.value) loadWorkflowSets({ force: true });
    } catch (err) {
      if (startedAt !== epoch) return;
      error.value = errorDetail(err) || err?.message || String(err);
      // `rows` is left standing. Clearing it was consistent while a fetch
      // replaced the whole array, but under the contract above it throws away
      // blocks the failed request never asked for, which empties
      // `adapterKindOptions` and `baseModelOptions` and unmounts the Show
      // panel's nested checkboxes: the bug this store was just fixed for,
      // reached down the error path instead. The error branch renders ahead of
      // the row list, so nothing stale is shown, and the next successful fetch
      // re-requests every ticked block anyway.
    } finally {
      if (startedAt === epoch) loading.value = false;
    }
  }

  /**
   * The requests for some blocks: one per block, one per kind for `support`.
   *
   * @param {Array<string>} blocks - `BLOCKS` entries.
   */
  function blockRequests(blocks) {
    const requests = [];
    if (blocks.includes("adapters")) requests.push(listAdapters());
    if (blocks.includes("checkpoints")) requests.push(listCheckpoints());
    if (blocks.includes("unclassified")) {
      requests.push(listAdapters({ fileKind: "unknown" }));
    }
    // The engines block: PixlStash's own taggers and scorers, the
    // InsightFace packs and every HuggingFace repo in the cache. Same
    // route, same shape, one more `file_kind`.
    if (blocks.includes("engines")) {
      requests.push(listAdapters({ fileKind: "engine" }));
    }
    // Several requests for one checkbox: the route takes a single
    // `file_kind`, and these kinds are one thing to a reader deciding what to
    // keep.
    if (blocks.includes("support")) {
      for (const fileKind of SUPPORT_KINDS) {
        requests.push(listAdapters({ fileKind }));
      }
    }
    return requests;
  }

  /**
   * The blocks a fetch reads: the ticked ones, plus every block a set slot
   * takes while the Models rail is mounted. The rail lists those whatever
   * Show says, and `rows` is everything known rather than the shown set, so
   * reading them in the same fetch keeps them as fresh as the shown ones: a
   * scan or a session reset refreshes them too.
   */
  function fetchedBlocks() {
    return BLOCKS.filter(
      (block) => filters[block] || (railMounted.value && RAIL_BLOCKS.includes(block)),
    );
  }

  /**
   * The rail asks for its blocks as it mounts (and lets go as it unmounts).
   * One extra fetch only when Show has left one of them unticked.
   */
  function setRailMounted(mounted) {
    railMounted.value = mounted;
    if (mounted && !RAIL_BLOCKS.every((block) => filters[block])) {
      return fetchRows();
    }
    return null;
  }

  /**
   * Every adapter algorithm present, for the nested kind checkboxes.
   *
   * FOLDED, like `baseModelOptions` is folded: `model.kind` is free text, so
   * `LoRA` and `lora` are one algorithm and two raw strings. Faceting on the
   * raw column offered two checkboxes that the panel now draws with the same
   * label, each ticking half the rows - and the `feature` axis folds them into
   * one group, so ticking either would have emptied half of a group the user
   * can see.
   *
   * Sorted on the KEY, like `baseModelOptions` below and unlike
   * `capabilityOptions`, which sorts on the label: these ARE the folded keys
   * and every label differs from its key only in case, so ordering by label
   * could not put a single box anywhere else.
   */
  const adapterKindOptions = computed(() =>
    [
      ...new Set(
        rows.value
          .filter((r) => r.file_kind === "adapter")
          // `.filter(Boolean)` and not `r.kind`: the hub CHECK makes an
          // adapter's kind NOT NULL but not non-empty, so a whitespace-only
          // one folds to "" and would otherwise be a checkbox with no label.
          .map((r) => adapterKindKey(r.kind))
          .filter(Boolean),
      ),
    ].sort(),
  );

  /**
   * Every capability present, for the nested feature checkboxes.
   *
   * Ordered by the label a reader sees rather than by the stored word, because
   * the list is read as labels: sorting on `scorer` would file "Quality score"
   * under S. Faceted over every row's whole set, so a model serving two
   * features contributes to both boxes - the same rule as the group axis.
   */
  const capabilityOptions = computed(() =>
    [
      ...new Set(
        rows.value.flatMap((r) =>
          (Array.isArray(r.capabilities) ? r.capabilities : []).map(String),
        ),
      ),
    ].sort((a, b) => capabilityLabel(a).localeCompare(capabilityLabel(b))),
  );

  /**
   * Every base model present, with `UNASSIGNED` last.
   *
   * A null base model is explicit, not absent: it is a bulk state (37% of real
   * adapters record nothing), so it is an option in its own right rather than
   * a row the filter quietly drops.
   */
  const baseModelOptions = computed(() => {
    // Faceted on the folded value too, or the filter offers four boxes that
    // each tick a quarter of one base - and ticking "SDXL" would hide the rows
    // whose file happens to spell it `sdxl base`.
    const named = [
      ...new Set(rows.value.map(baseModelKey).filter(Boolean)),
    ].sort();
    const hasUnset = rows.value.some((r) => !baseModelKey(r));
    return hasUnset ? [...named, BASE_MODEL_UNASSIGNED] : named;
  });

  /**
   * What the base-model FIELD completes against, which is not what the FILTER
   * facets on.
   *
   * `baseModelOptions` above is built from the rows on screen and is folded,
   * because a filter checkbox must tick exactly the rows behind it. A
   * completion list has the opposite job: it offers strings that are NOT on the
   * shelf yet - the labels the server ships, so the field is useful on a fresh
   * install where nothing records a base model at all - and it offers them in
   * the spelling they will be stored in. Two lists, two jobs; deriving one from
   * the other would break whichever one lost.
   */
  const fetchedCompletions = ref([]);
  let completionsLoaded = false;
  let completionsAttemptedAt = 0;

  /**
   * The fetched list, plus the base models on screen the server did not know.
   *
   * The fetch is not the only writer of `base_model`: the scanner and the
   * importer write it too, and neither goes anywhere near this store - so a
   * value that arrived with a scan would not be offered until a reload. The
   * rows carry their own spellings, so unioning them in costs no request and
   * closes that window.
   *
   * **A row whose `base_model_folded` is set is skipped**, which is the
   * server's own rule (`completions()` drops an extra that folds to something
   * it ships) applied to the field the server already computed for the row.
   * Without it the client hands back every alias the server deliberately
   * dropped: a shelf spelling `sdxl base`, `SDXL` and `sdxl_base_v1-0` would
   * offer three more entries for the `SDXL 1.0` already in the list, and with
   * eight slots in the menu the canonical label can be pushed off it. The
   * client cannot fold on its own - the alias table is the server's - so this
   * is the only place the rule can be honoured.
   *
   * Deduplication is on case, spacing and punctuation (the server's `_norm`),
   * with the fetched label winning: that catches two rows spelling one unknown
   * base differently, which is all it claims to catch.
   */
  const baseModelCompletions = computed(() => {
    const seen = new Set();
    const out = [];
    const add = (value) => {
      const key = String(value || "")
        .toLowerCase()
        .replace(/[^a-z0-9]/g, "");
      if (!key || seen.has(key)) return;
      seen.add(key);
      out.push(String(value).trim());
    };
    for (const value of fetchedCompletions.value) add(value);
    for (const row of rows.value) {
      if (row.base_model_folded) continue;
      add(row.base_model);
    }
    return out;
  });

  /**
   * Fetch the completion list once, then leave it alone.
   *
   * The field is opened and closed constantly and the list only moves when
   * somebody saves a base model the server has never seen, so it is fetched on
   * first use and invalidated by the write that could change it rather than
   * polled. A failure is not worth a notice: the field still takes free text,
   * which is what it took before there was a list at all.
   *
   * A failure is **throttled, not latched**. The field asks on every keystroke,
   * so clearing the stamp on the error path turned one dead endpoint into one
   * request per character typed; latching it instead would mean a single blip
   * cost completion for the rest of the session.
   */
  async function loadBaseModelCompletions() {
    const now = Date.now();
    if (completionsLoaded) return;
    if (now - completionsAttemptedAt < COMPLETION_RETRY_MS) return;
    completionsAttemptedAt = now;
    try {
      fetchedCompletions.value = await listBaseModelCompletions();
      completionsLoaded = true;
    } catch (err) {
      console.debug("[shelf] could not load base-model completions", err);
    }
  }

  /** Make the next open re-fetch: the list this holds can no longer be right. */
  function invalidateBaseModelCompletions() {
    completionsLoaded = false;
    completionsAttemptedAt = 0;
  }

  /**
   * One raw row with the fields the list and the verbs read off it.
   *
   * Extracted because `visibleRows` is no longer the only screen: the set grid
   * draws models the `Show` narrowing leaves out of it, and a row selected there
   * has to reach the verb bar wearing the same shape as one picked off the list.
   */
  function displayRow(row) {
    return {
      ...row,
      name: modelName(row),
      locState: locationState(row.locations),
      // Counted HERE, off the row's whole `locations`, and carried on the row
      // from then on, so every draw of the row reports the same count.
      copies: presentCopies(row.locations),
      isNew: newIds.value.has(row.id) || arrivedIds.value.has(row.id),
      // The store's list, not the row's own field: a hide lands here first.
      hidden: hiddenModelIds.value.has(row.id),
    };
  }

  /**
   * The rows a list may OFFER or draw: every row but the ones this library
   * hides, unless `Show` asks for those too. The row list, the rail and the
   * set tray's choosers all start here, so a hidden model is left out of each
   * by one rule rather than one check per menu.
   */
  const offeredRows = computed(() =>
    filters.showHidden
      ? rows.value
      : rows.value.filter((row) => !hiddenModelIds.value.has(row.id)),
  );

  /**
   * What the Models rail's *Models* tab lists: every offered row some set slot
   * takes, a stack folded into its leader as the row list folds it. Folded
   * after the hidden rows are left out, so a stack whose leader alone is hidden
   * is stood for by its next member.
   */
  const railRows = computed(() =>
    collapseStacks(offeredRows.value.filter(railListed)),
  );

  /** The rows the current selection actually shows, with display fields. */
  const visibleRows = computed(() => {
    const kinds = filters.adapterKinds;
    const bases = filters.baseModels;
    const capabilities = filters.capabilities;
    const needle = filters.name.trim().toLowerCase();
    const shown = offeredRows.value
      .filter((row) => {
        // The type checkboxes narrow here as well as choosing what to fetch:
        // a block already fetched stays in `rows` so its options survive.
        if (!filters[blockOf(row)]) return false;
        if (row.file_kind === "adapter" && kinds.length) {
          // Matched against the same folded key the facet list was built from,
          // exactly as the base-model filter is two branches down.
          //
          // A row whose kind folds to nothing is NOT excluded. The facet offers
          // no box for it - an unlabelled checkbox is not a control - so a kind
          // selection cannot hold an opinion about it, and hiding it would
          // leave a row no box can bring back. That is the failure this store
          // already memorialises one computed up: base models that stayed
          // selected with no box left to untick them.
          const key = adapterKindKey(row.kind);
          if (key && !kinds.includes(key)) return false;
        }
        // "HAS this capability", not "IS this kind" - the whole point of the
        // set. A model serving two features survives a tick of either.
        //
        // Scoped to the engines block for the same reason the kind boxes are
        // scoped to adapters: a nested filter narrows the block it hangs under
        // and leaves the others alone, so ticking `Captioning` no longer hides
        // every LoRA on the shelf than ticking `lora` hides every checkpoint.
        if (blockOf(row) === "engines" && capabilities.length) {
          const own = Array.isArray(row.capabilities) ? row.capabilities : [];
          if (!own.some((c) => capabilities.includes(String(c)))) return false;
        }
        if (bases.length) {
          // Matched against the same key the facet list was built from.
          const key = baseModelKey(row) || BASE_MODEL_UNASSIGNED;
          if (!bases.includes(key)) return false;
        }
        // Last, so it narrows whatever the boxes above left - the point is
        // "duplicates among the files I am looking at", not a separate screen.
        // Against the row's OWN copies, before the folder narrowing two
        // computeds down: a file written twice into one folder must survive
        // this on every grouping axis, including the one that then shows the
        // reader only one of the two.
        if (filters.duplicatesOnly && presentCopies(row.locations) < 2) {
          return false;
        }
        // Per file, before the fold below, so a run whose cover's name does
        // not match is still found by the step that does.
        if (!rowMatches(row, needle)) return false;
        // The sidebar's place, row and folder (#2168): only off the set grid,
        // which they do not narrow.
        if (place.value !== "sets" && !inSidebarView(row)) return false;
        return true;
      })
      .map(displayRow);
    // Folded LAST, so the filters narrow individual models and the stack is
    // then built from what survived. Folding first would let a stack whose
    // cover matches drag hidden members back into view.
    //
    // A stack is `New` when ANY member is: a scan that adds a seventh step to
    // a six-step run leaves the cover untouched, and a run that grew is what
    // the badge is for. The fold takes the cover's own fields, so this is the
    // one that has to be recomputed across the members.
    const folded = collapseStacks(shown).map((row) =>
      row.members ? { ...row, isNew: row.members.some((m) => m.isNew) } : row,
    );
    // Last, on the folded rows: a run is a favourite by its cover, the row the
    // run is drawn as. The Favourites place is the same question asked from
    // the sidebar.
    return filters.favouritesOnly || place.value === "favourites"
      ? folded.filter(isFavouriteRow)
      : folded;
  });

  /** Favourite models on the shelf, once per hash: the Show box's count. */
  const favouriteModelCount = computed(
    () =>
      new Set(
        offeredRows.value
          .map((row) => row.sha256)
          .filter((sha) => favouritesStore.isFavourite("model", sha)),
      ).size,
  );

  /**
   * The shown rows, sorted and cut into groups.
   *
   * Always at least one group, so the list has ONE shape to render: with
   * `groupBy: 'none'` it is a single unlabelled group and the header is not
   * drawn. That is what keeps the flat F1 list and the grouped list from
   * becoming two copies of the row markup.
   *
   * ONE level of headers. The model folder is the sidebar's slot, which limits
   * the list rather than banding it, so no axis here spends a second level.
   */
  const groups = computed(() => {
    const axis = groupAxis.value;
    const membership = setsKnown.value ? setMembership.value : null;
    // A tiebreak on id, because a refetch can reorder equal-valued rows and a
    // list that reshuffles under an unchanged sort reads as a rendering fault.
    const sorted = [...visibleRows.value].sort(
      (a, b) =>
        compareOn(a, b, view.sortKey, view.sortDirection, membership) ||
        a.id - b.id,
    );
    // The set grid draws its own cards, so its axis has no bands here: it is
    // the one flat group, as `none` is, for anything that reads `groups`.
    if (axis === "none" || axis === GRID_GROUP_BY) {
      // `rowKey` on this branch too. It was only set where a model can be drawn
      // more than once, which left every row in the DEFAULT view without one:
      // the list's `v-for` key was `undefined` for all of them, and so was
      // anything else keyed per drawn row.
      return [
        {
          key: "",
          label: "",
          labelKind: "name",
          rows: leadFavourites(
            sorted.map((row) => ({ ...row, rowKey: String(row.id) })),
            isFavouriteRow,
          ),
        },
      ];
    }

    const byKey = new Map();
    for (const row of sorted) {
      for (const group of groupsOf(row, axis)) {
        let bucket = byKey.get(group.key);
        if (!bucket) {
          bucket = {
            key: group.key,
            label: group.label,
            labelKind: group.labelKind,
            // The header's glyph, where the axis has one per group rather than
            // one for the whole axis. Empty elsewhere.
            icon: group.icon || "",
            rows: [],
          };
          byKey.set(group.key, bucket);
        }
        // `rowKey` carries the GROUP on every grouped axis: a model serving
        // two features is drawn under both, and one key across the two draws
        // is the collision that put `tabindex="0"` on several at once.
        bucket.rows.push({ ...row, rowKey: `${row.id}:${group.key}` });
      }
    }
    // Type bands keep the sidebar's order; every other axis sorts by label.
    const order = (key) => {
      const at = SHELF_TYPES.findIndex((type) => type.key === key);
      return at < 0 ? SHELF_TYPES.length : at;
    };
    const byAxis =
      axis === "type"
        ? (a, b) => order(a.key) - order(b.key)
        : compareGroups;
    return [...byKey.values()].sort(byAxis).map((bucket) => ({
      ...bucket,
      rows: leadFavourites(bucket.rows, isFavouriteRow),
      // The header's note: how many this group leads with. Counted off the rows
      // before the lead moves them, which changes nothing else.
      favourites: bucket.rows.filter(isFavouriteRow).length,
    }));
  });

  /**
   * The folders that are wholly out of reach - an unplugged drive, usually.
   *
   * Derived from `rows` and NOT from `visibleRows`, because it is a fact about
   * the disk rather than about the current `Show` selection: a filter that
   * hides the one present copy in a folder must not promote that folder to
   * "offline", and the banner's count must not shrink when the reader narrows
   * the list.
   */
  // ── The workflow sets (#1438) ─────────────────────────────────────────────
  //
  // Its own payload and its own epoch, because it is a DIFFERENT read from the
  // row list: `fetchRows` runs on every `Show` checkbox and this one is a window
  // over every kept picture in the vault. Fetched once when something needs it
  // and again after a scan, never per filter tick.
  const workflowSets = ref({
    combinations: [],
    handMade: [],
    setChecks: [],
    hiddenSets: [],
  });
  const setsLoading = ref(false);
  const setsError = ref("");
  const setsLoaded = ref(false);
  let setsEpoch = 0;
  // ComfyUI's templates against the shelf (#1999, #2001), read each time the
  // New workflow set picker opens: they follow every shelf and set change, so a
  // cached answer would offer a set that was just made. Only the count of new
  // ready ones rides on the sets read, for the New tile's line.
  const workflowTemplates = ref({ version: null, comfyuiVersion: null, rows: [] });
  const templatesLoading = ref(false);
  const templatesError = ref("");
  const templatesNewReady = ref(0);
  let templatesEpoch = 0;
  // Hide writes, numbered as they are sent. An answer is applied only when no
  // newer write has been applied, so answers that land out of order cannot put
  // an older list on top. `ponytail:` issue order stands in for the server's
  // order; a version on the answer would make it exact.
  let hideSent = 0;
  let hideApplied = 0;
  // Moves on every send and every applied answer. A read that straddles one
  // keeps the local list rather than its own snapshot, which may predate it.
  let hideEvents = 0;

  // ── Hidden models ─────────────────────────────────────────────────────────
  //
  // Which models the ACTIVE library hides, by `model.id`: a per-library answer
  // kept on the server (`model_hidden`), like a set's hide. ONE list for the
  // row list, the rail and the set grid, whichever payload brought it - every
  // model list carries `hidden` on its rows and the set payload carries the
  // whole list, so the grid can leave a model out before its block is read.
  const hiddenModelIds = ref(new Set());
  // The same ordering guards the set hides use just above, for the same race:
  // an answer landing out of order, or a read that was out while a hide landed.
  let modelHideSent = 0;
  let modelHideApplied = 0;
  let modelHideEvents = 0;

  /** The stack whose member panel is open, by its card key. */
  const openSetKey = ref("");

  /**
   * The Models rail's *Models* tab, as far as the set grid has to see it: the
   * shelf rows a drag from it carries while it is in the air, and the set its
   * *Fits* filter is on, which the set panel's *Models · N fit* sets.
   *
   * The drag is the rail's own pointer drag, not the browser's, so the rows
   * live here for its length, and `railOver` is the `data-rail-drop` key of
   * the target under the pointer, which that target lights up from.
   */
  const railDrag = shallowRef(null);
  const railOver = ref("");
  /** What the drag carries, in words: one model's name, or how many. */
  const railDragWhat = computed(() => {
    const dragged = railDrag.value ?? [];
    return dragged.length === 1
      ? modelName(dragged[0]).text || dragged[0].filename
      : `${dragged.length} models`;
  });
  const railFitsSetId = ref(null);
  /** Bumped by *Models · N fit*: the rail turns to its Models tab. */
  const railShelfRequest = ref(0);

  /**
   * The order the Models rail and every slot's ＋ picker list models in: one
   * choice for both, so the list the rail shows is the list the picker shows.
   */
  const pickOrder = ref(
    PICK_ORDERS.find((o) => o.id === readStored(PICK_ORDER_KEY)?.order)?.id ??
      "name",
  );

  function setPickOrder(order) {
    if (!PICK_ORDERS.some((o) => o.id === order)) return;
    pickOrder.value = order;
    writeStored(PICK_ORDER_KEY, { order });
  }

  /**
   * Read which models have run together, once.
   *
   * `force` is what a scan passes: a scan can add a model, and a model with no
   * card is exactly what the reader is looking at. Nothing else refetches -
   * the fold, the sort and every filter are applied to what is in hand, so
   * changing them costs no request.
   *
   * A failure leaves the previous payload standing and reports itself; the grid
   * renders the error ahead of the cards, as the row list already does.
   *
   * @param {{force?: boolean}} [options]
   */
  async function loadWorkflowSets({ force = false } = {}) {
    // Two guards, not one. `setsLoaded` drops a repeat AFTER the first read
    // landed; `setsLoading` drops one made while it is still on the wire, which
    // is the reachable case - the grid asks on mount and the dialog asks when it
    // opens, and each request is a window over every kept picture in the vault.
    // `force` overrides both: a scan has changed the answer.
    if (!force && (setsLoaded.value || setsLoading.value)) return;
    const startedAt = (setsEpoch += 1);
    const hidesAtStart = hideEvents;
    const modelHidesAtStart = modelHideEvents;
    setsLoading.value = true;
    setsError.value = "";
    try {
      const body = await fetchWorkflowSets();
      if (startedAt !== setsEpoch) return;
      workflowSets.value = {
        combinations: body.combinations,
        handMade: body.hand_made ?? [],
        setChecks: body.set_checks ?? [],
        // A hide sent or answered while this read was out is newer than the
        // read's own list, which may have been served before it landed.
        hiddenSets:
          hideEvents === hidesAtStart
            ? (body.hidden_sets ?? [])
            : workflowSets.value.hiddenSets,
      };
      templatesNewReady.value = body.templates_new_ready ?? 0;
      // The whole list, so it replaces: the same rule as the set hides above.
      // Only a payload that carries one, or the rows' own answer would be
      // wiped by a read that never asked.
      if (
        modelHideEvents === modelHidesAtStart &&
        Array.isArray(body.hidden_models)
      ) {
        hiddenModelIds.value = new Set(body.hidden_models);
      }
      setsLoaded.value = true;
    } catch (err) {
      if (startedAt !== setsEpoch) return;
      setsError.value = errorDetail(err) || err?.message || String(err);
    } finally {
      if (startedAt === setsEpoch) setsLoading.value = false;
    }
  }

  /**
   * Every model the current `Show` selection leaves on screen, runs expanded.
   *
   * **`visibleRows` is not a list of models.** `collapseStacks` draws a run as
   * its COVER, so a stacked row's `id` is the cover's and the rest of the run
   * lives in `memberIds`. Matching a combination's members against `row.id`
   * therefore dropped every set that reached the shelf through a non-cover step
   * of a run, so the grid's empty state claimed no picture recorded it.
   *
   * The `memberIds ?? [id]` fan-out is the same one `selectVisible` and
   * `modelsBehind` already use for the same reason.
   */
  const shownModelIds = computed(
    () =>
      new Set(visibleRows.value.flatMap((row) => row.memberIds ?? [row.id])),
  );

  /**
   * The combinations the current `Show` selection leaves on screen.
   *
   * A combination survives when ANY of its members is visible, and then it is
   * drawn WHOLE. Narrowing a card's member list to the ticked kinds would be a
   * lie about the combination - the files ran together and the card's offer is
   * "run exactly this" - so the filter decides which cards are shown and never
   * what a shown card contains.
   */
  const visibleCombinations = computed(() => {
    const shown = shownModelIds.value;
    return workflowSets.value.combinations.filter(
      (combination) =>
        // A combination one of the owner's sets can build is drawn on THAT
        // card and not again as evidence (#1520): evidence cards are built only
        // from the pictures no hand-made set covers.
        !combination.covered_by?.length &&
        // A card is named after its head, so a hidden head takes its card
        // with it - otherwise the hidden model would be the card's own title.
        !isHiddenHere(headModel(combination)?.id) &&
        ((combination.models ?? []).some((model) => shown.has(model.id)) ||
          // Named after a missing base model, which has no shelf row for
          // `Show` to filter on: drawn always, or hiding its support files
          // would hide the one card for that file.
          Boolean(combination.missing?.length)),
    );
  });

  /**
   * The cards the set grid draws: one per base model that has made a picture.
   *
   * Each entry carries the card, the group's members (the union, each with its
   * own evidence and how widely it is shared) and the combinations behind it - so
   * the tray under an open card needs no second lookup and nothing has to
   * re-derive the grouping to answer a question about one member.
   */
  const evidenceGroups = computed(() =>
    setGroups(visibleCombinations.value).map((whole) => {
      // The check is the whole combination's, read before the hidden members
      // are left out: a hide is a view choice and changes no verdict.
      const check = checkOf(whole.models);
      // The one narrowing of what a shown card CONTAINS. `Show` never does it
      // (see `visibleCombinations`); a model this library hides is not drawn
      // anywhere on its shelf, a tray included.
      const group = {
        ...whole,
        // Every member, hidden or not: what a copy of the set is made of
        // (`cloneSetFromPictures`), so the copy covers the same pictures.
        allModels: whole.models,
        models: whole.models
          .filter((model) => !isHiddenHere(model.id))
          // Drawn only while `Show` asks for the hidden ones, and then marked.
          .map((model) =>
            hiddenModelIds.value.has(model.id)
              ? { ...model, hidden: true }
              : model,
          ),
      };
      return {
        ...group,
        hidden: hiddenSetKeys.value.has(group.key),
        check,
        card: {
          ...setCard(group),
          hidden: hiddenSetKeys.value.has(group.key),
          // The owner's word only; PixlStash's check never reaches the card.
          verdict: check?.verdict ?? null,
        },
      };
    }),
  );

  // ── The owner's verdicts (docs/ideas/workflow-set-verdicts.md) ───────────

  const checkIndex = computed(() => checksByKey(workflowSets.value.setChecks));

  /** The `set_checks` entry for exactly these members, or null (none served). */
  function checkOf(models) {
    return checkIndex.value.get(comboKey(models.map((m) => m.id))) ?? null;
  }

  function patchCheck(key, patch) {
    workflowSets.value = {
      ...workflowSets.value,
      setChecks: workflowSets.value.setChecks.map((entry) =>
        entry.combo_key === key ? patch(entry) : entry,
      ),
    };
  }

  /** Record the owner's verdict on a whole set. */
  async function answerSetVerdict(key, verdict) {
    await putSetVerdict(key, verdict);
    patchCheck(key, (entry) => ({ ...entry, verdict }));
  }

  /** Record the owner's verdict on one member of the set `key` names. */
  async function answerMemberVerdict(key, modelId, verdict) {
    await putMemberVerdict(key, modelId, verdict);
    patchCheck(key, (entry) => ({
      ...entry,
      suspects: entry.suspects.map((s) =>
        s.model_id === modelId ? { ...s, verdict } : s,
      ),
      member_verdicts: [
        ...entry.member_verdicts.filter((m) => m.model_id !== modelId),
        { model_id: modelId, verdict },
      ],
    }));
    // The model's own row wears the mark, and the rows came from another route.
    fetchRows();
  }

  /**
   * Set cards in the grid's sort order. Stable, so a tie keeps the order the
   * cards arrived in: strongest evidence first, or the newest hand-made set.
   * Hand-made sets sort on the same key, so under Most used a new one with
   * no pictures yet follows the ones that have made some.
   */
  function sortSets(groups) {
    const key = SET_SORT_KEYS.includes(view.setSortKey)
      ? view.setSortKey
      : "used";
    const sign = view.setSortDirection === "asc" ? 1 : -1;
    const combinations = workflowSets.value.combinations;
    const valued = groups.map((group) => ({
      group,
      // Its combinations are a filter over the whole payload for a hand-made
      // set: read only for the two keys that need them.
      value: SET_SORT_VALUE[key](
        group,
        key === "used" || key === "last_used"
          ? combinationsOfSet(group, combinations)
          : null,
      ),
    }));
    valued.sort((a, b) => {
      if (a.value === null) return b.value === null ? 0 : 1;
      if (b.value === null) return -1;
      const diff =
        typeof a.value === "string"
          ? setNameCollator.compare(a.value, b.value)
          : a.value - b.value;
      return diff * sign;
    });
    return valued.map((entry) => entry.group);
  }

  /** The evidence cards drawn: the hidden ones only while Show hidden is on. */
  const setGroupList = computed(() =>
    arrangeSets(
      sortSets(
        showHiddenSets.value
          ? evidenceGroups.value
          : evidenceGroups.value.filter((group) => !group.hidden),
      ),
      isFavouriteSet,
    ),
  );

  /** How many of the sets `Show` leaves on screen are hidden. */
  const hiddenSetCount = computed(() => {
    const derived = evidenceGroups.value.filter((group) => group.hidden).length;
    const hand = handMadeSets.value.filter((set) =>
      hiddenSetKeys.value.has(`hand:${set.id}`),
    ).length;
    return derived + hand;
  });

  // ── Hiding models ─────────────────────────────────────────────────────────

  /** Whether a list should leave this model out: hidden, and not asked for. */
  function isHiddenHere(id) {
    return !filters.showHidden && hiddenModelIds.value.has(id);
  }

  /**
   * Hide or show models in this library, on the server.
   *
   * Never throws: a failure is reported and the previous answer stands.
   *
   * @param {Array<number>} ids - `model.id`s.
   * @param {boolean} hide - true hides, false shows again.
   * @returns {Promise<boolean>} false when the write did not land.
   */
  async function changeModelsHidden(ids, hide) {
    const sent = (modelHideSent += 1);
    modelHideEvents += 1;
    try {
      const hidden = await setModelsHidden(ids, hide);
      if (sent > modelHideApplied) {
        modelHideApplied = sent;
        modelHideEvents += 1;
        hiddenModelIds.value = new Set(hidden);
      }
    } catch (err) {
      useNoticeStore().push({
        level: "error",
        text:
          errorDetail(err) ||
          "Could not change which models this library hides.",
      });
      return false;
    }
    return true;
  }

  /**
   * Hide over a selection of models: the one rule the menus' row is worded by
   * (`hideModelsVerb`), so what it says is what runs. It hides the ones still
   * shown, and shows them again only when every one is already hidden.
   *
   * A hidden model leaves the screen and so leaves the selection, which is
   * read off the screen (`selectedRows`): no verb can reach a row nobody sees.
   *
   * @param {Array<Object>} models - rows, a stack already expanded to members.
   */
  async function toggleHiddenModels(models) {
    const verb = hideModelsVerb(
      models.map((model) => model.id),
      hiddenModelIds.value,
    );
    if (!verb) return;
    const acted = models.filter(
      (model) => hiddenModelIds.value.has(model.id) !== verb.hide,
    );
    const ids = acted.map((model) => model.id);
    if (!(await changeModelsHidden(ids, verb.hide))) return;
    // A model that left the screen leaves the selection, as a hidden set's
    // head does (`changeHidden`): otherwise Undo or *Hidden models* would
    // bring it back lit, with the pill armed by no gesture.
    if (verb.hide && !filters.showHidden) {
      const gone = new Set(ids);
      selectedIds.value = new Set(
        [...selectedIds.value].filter((id) => !gone.has(id)),
      );
    }
    const one = modelName(acted[0]).text || acted[0].filename || "the model";
    const what = ids.length === 1 ? `"${one}"` : `${ids.length} models`;
    useOperationStore().showLocalReceipt({
      summary: verb.hide
        ? `Hid ${what} in this library. No file was touched.`
        : `${what} ${ids.length === 1 ? "is" : "are"} shown again.`,
      icon: verb.icon,
      undo: () => changeModelsHidden(ids, !verb.hide),
      redo: () => changeModelsHidden(ids, verb.hide),
    });
  }

  // ── Hiding sets from pictures ─────────────────────────────────────────────
  //
  // A set from pictures is the library's own reading of its recipes, so there
  // is nothing to delete: the next read would draw it again. Hide is the verb,
  // remembered by group key (the base model's id, or a missing one's name).
  //
  // The answer is per library and lives on the server (`workflow_set_hidden`,
  // #1869), served with the set payload under `hiddenSets`: a set hidden in one
  // library is still drawn in another, and it survives a browser or a machine
  // change. Hand-made sets hide the same way, under their own `hand:<id>` keys.

  /** The keys the active library hides, as the last read or write left them. */
  const hiddenSetKeys = computed(() => new Set(workflowSets.value.hiddenSets));

  /** Draw the hidden sets too, dimmed, so one can be shown again. */
  const showHiddenSets = ref(false);

  /**
   * Hide or show sets, on the server, and close what the hide took away.
   *
   * Never throws: a failure is reported and the previous answer stands, so a
   * fire-and-forget caller (a card's eye button, the verb bar) needs no catch.
   *
   * @param {Array<string>} keys - the sets' own keys.
   * @param {boolean} hide - true hides, false shows again.
   * @returns {Promise<boolean>} false when the write did not land, so a caller
   *   whose own work depends on it (the twin swap) can fail rather than report
   *   a state the server never took.
   */
  async function changeHidden(keys, hide) {
    const notices = useNoticeStore();
    const sent = (hideSent += 1);
    hideEvents += 1;
    try {
      const hiddenSets = await setWorkflowSetsHidden(keys, hide);
      if (sent > hideApplied) {
        hideApplied = sent;
        hideEvents += 1;
        workflowSets.value = { ...workflowSets.value, hiddenSets };
      }
    } catch (err) {
      notices.push({
        level: "error",
        text: errorDetail(err) || "Could not change what this library hides.",
      });
      return false;
    }
    // Only when the card actually leaves the screen: with "Show them" on it is
    // drawn dimmed, and dropping the selection under a visible card would be a
    // change the reader did not ask for.
    if (!hide || showHiddenSets.value) return true;
    // A hidden card leaves the screen, so it leaves the selection and the open
    // panel with it: otherwise Undo or "Show them" would bring it back lit, with
    // the file pill armed by no gesture.
    if (keys.includes(openSetKey.value)) openSetKey.value = "";
    const gone = new Set(
      evidenceGroups.value
        .filter((group) => keys.includes(group.key))
        .map((group) => group.head?.id),
    );
    if ([...selectedIds.value].some((id) => gone.has(id))) {
      selectedIds.value = new Set(
        [...selectedIds.value].filter((id) => !gone.has(id)),
      );
    }
    const goneSets = new Set(
      keys
        .filter((key) => key.startsWith("hand:"))
        .map((key) => Number(key.slice(5))),
    );
    if ([...selectedSetIds.value].some((id) => goneSets.has(id))) {
      selectedSetIds.value = new Set(
        [...selectedSetIds.value].filter((id) => !goneSets.has(id)),
      );
    }
    return true;
  }

  /**
   * Hide sets, with a receipt whose Undo shows them again.
   *
   * @param {Array<Object>} groups - entries of `setGroups` or `handMadeGroups`.
   */
  async function hideSets(groups) {
    const fresh = groups.filter((group) => !hiddenSetKeys.value.has(group.key));
    if (!fresh.length) return;
    const keys = fresh.map((group) => group.key);
    const wasOpen = keys.includes(openSetKey.value) ? openSetKey.value : "";
    // The receipt claims the hide happened, so it waits for the write to land:
    // a failed PUT is already noticed, and raising Undo over it would offer to
    // undo a change the server never took.
    if (!(await changeHidden(keys, true))) return;
    raiseSetReceipt(
      fresh.length === 1
        ? `Hid the set "${fresh[0].card.name}". No file was touched.`
        : `Hid ${fresh.length} sets. No file was touched.`,
      "hide",
      async () => {
        if (!(await changeHidden(keys, false))) return false;
        // Undo puts back the tray the hide closed, unless another has opened.
        if (wasOpen && !openSetKey.value) openSetKey.value = wasOpen;
        return true;
      },
      async () => changeHidden(keys, true),
    );
  }

  /**
   * Show hidden sets again, with a receipt whose Undo hides them.
   *
   * @param {Array<Object>} groups - entries of `setGroups` or `handMadeGroups`.
   */
  async function unhideSets(groups) {
    const keys = groups
      .map((group) => group.key)
      .filter((key) => hiddenSetKeys.value.has(key));
    if (!keys.length) return;
    if (!(await changeHidden(keys, false))) return;
    raiseSetReceipt(
      keys.length === 1
        ? `"${groups.find((g) => g.key === keys[0]).card.name}" is shown again.`
        : `${keys.length} sets are shown again.`,
      "unhide",
      async () => changeHidden(keys, true),
      async () => changeHidden(keys, false),
    );
  }

  /**
   * Hide over a selection of sets: the one rule the menus' row is worded by
   * (`hideSetsVerb`), so what it says is what runs.
   *
   * @param {Array<Object>} groups - entries of `setGroups` or `handMadeGroups`.
   */
  function toggleHiddenSets(groups) {
    if (hideSetsVerb(groups)?.hide) hideSets(groups);
    else unhideSets(groups);
  }

  /**
   * The owner's own sets (#1520), newest first, each shaped as the grid draws
   * it. Not narrowed by `Show`: the owner made them, and a kind checkbox hiding
   * one would read as the set having gone. `models` is the ON-SHELF members, the
   * ones a tray row can select; the slots draw every member from `set`.
   */
  const handMadeSets = computed(() =>
    (workflowSets.value.handMade ?? []).map(withShelfNames),
  );

  /**
   * A set with every member called what the shelf calls it (#1520 feedback).
   *
   * The server names a member by its stored display name or its FILENAME, so a
   * set named after its checkpoint read "realvisXL_v5.safetensors" while the
   * shelf row beside it read "RealVis XL v5". On the shelf, a member takes the
   * row's own `modelName`; off it, the label it was kept under, with a filename
   * run through the same `deriveModelName` the shelf uses. Every set this store
   * hands out or names in a receipt goes through here, so one name is shown
   * everywhere.
   *
   * `modelName` drops the precision from a filename, so each member and each
   * removed model also carries the row's `quant`: a set holding the BF16 file
   * with the FP8 one removed otherwise shows two tiles reading the same name.
   */
  function withShelfNames(set) {
    if (!set) return set;
    const byId = new Map(rows.value.map((row) => [row.id, row]));
    const shelfName = (model) => {
      const row = byId.get(model.id);
      return (row && modelName(row).text) || model.name;
    };
    // An offer is a list to pick from, so a model this library hides is not
    // in it, and an offer of nothing else is no offer. A template offer's
    // downloads (#1999) are files the shelf lacks, so none of them is hidden.
    const offered = (set.offer?.models ?? []).filter(
      (model) => !isHiddenHere(model.id),
    );
    return {
      ...set,
      // A template offer's models are always on the shelf.
      offer:
        offered.length || set.offer?.downloads?.length
          ? {
              ...set.offer,
              head_name: shelfName({
                id: set.offer.head_id,
                name: set.offer.head_name,
              }),
              models: offered.map((model) => ({
                ...model,
                name: shelfName(model),
                quant: byId.get(model.id)?.quant ?? null,
              })),
            }
          : null,
      // A removed model is always on the shelf: the pictures brought it in.
      // One this library hides is not drawn, as it is drawn in no tray.
      removed: (set.removed ?? [])
        .filter((model) => !isHiddenHere(model.id))
        .map((model) => ({
          ...model,
          name: shelfName(model),
          quant: byId.get(model.id)?.quant ?? null,
        })),
      members: (set.members ?? []).map((member) => {
        const row = member.id != null ? byId.get(member.id) : null;
        const kept = member.label || member.name || "";
        // Only a filename is rewritten; a label kept verbatim keeps its quant.
        const isFile = /\.[a-z0-9]{2,12}$/i.test(kept);
        const name = row
          ? modelName(row).text || member.name
          : (isFile && deriveModelName(kept)) || kept;
        const quant = isFile ? quantFromFilename(kept) : null;
        return {
          ...member,
          name: name || member.name,
          quant: row ? (row.quant ?? null) : quant,
        };
      }),
    };
  }

  /** What a set is called, in the shelf's names - for receipts. */
  function setLabel(set) {
    return handMadeName(withShelfNames(set));
  }
  /** Every hand-made set as a card, before the name filter. */
  const allHandMadeGroups = computed(() => {
    const identical = identicalSets(handMadeSets.value);
    return (
      handMadeSets.value
        .map((set) => {
          const models = (set.members ?? []).filter(
            (m) => m.on_shelf && m.id != null,
          );
          const check = checkOf(models);
          const hidden = hiddenSetKeys.value.has(`hand:${set.id}`);
          return {
            key: `hand:${set.id}`,
            set,
            head: null,
            models,
            check,
            hidden,
            card: {
              ...handMadeCard(set, identical.get(set.id) ?? 0),
              verdict: check?.verdict ?? null,
              hidden,
            },
          };
        })
        // A hand-made set hides the same way a derived one does (#1869): the
        // owner's own grouping, still theirs, just out of the way until shown.
        .filter((group) => showHiddenSets.value || !group.hidden)
    );
  });

  /**
   * The hand-made cards the set grid draws: narrowed by the name filter alone,
   * to the sets whose own name or one of whose models' names matches. The
   * other `Show` filters leave these cards alone, as they always have; the name
   * does not, or typing one would narrow every card on the grid but these.
   */
  const namedHandMadeGroups = computed(() => {
    const needle = filters.name.trim().toLowerCase();
    if (!needle) return allHandMadeGroups.value;
    const named = new Set(
      rows.value.filter((row) => rowMatches(row, needle)).map((row) => row.id),
    );
    // A loaded row also matches by filename, but a row is only here when its
    // block was fetched, so the name the member's card shows (and its label)
    // count too: a set must not drop out because its kind was never fetched.
    const hit = (text) => (text ?? "").toLowerCase().includes(needle);
    return allHandMadeGroups.value.filter(
      (group) =>
        hit(setLabel(group.set)) ||
        (group.set.members ?? []).some(
          (member) =>
            named.has(member.id) || hit(member.name) || hit(member.label),
        ),
    );
  });

  /**
   * Favourite-only narrowing and favourites-first for a list of set cards. The
   * groups keep their order; only the cards inside one move.
   */
  function arrangeSets(groups, isFav) {
    const kept = filters.favouritesOnly ? groups.filter(isFav) : groups;
    return leadFavourites(kept, isFav);
  }
  const isFavouriteSet = (group) => favouritesStore.isFavourite("set", group.key);

  /** The hand-made cards the set grid draws, arranged for favourites. */
  const handMadeGroups = computed(() =>
    arrangeSets(sortSets(namedHandMadeGroups.value), isFavouriteSet),
  );

  /**
   * The set grid's cards in drawn order: `lead`, the owner's own sets that
   * come first (newest first), then `sets`, the sets from pictures by their
   * evidence.
   *
   * **A set made by Edit set keeps its card's place** rather than jumping to
   * the front as a new set: `cloned`, or `replaces` naming the card. It sorts
   * among the sets from pictures by that card's evidence while the card is
   * still read (a missing-base card, hidden behind its copy), else by its own,
   * which for a set on the card's checkpoint is the same pictures.
   */
  const setGridCards = computed(() => {
    const inPlace = (group) => group.set.cloned || Boolean(group.set.replaces);
    const cards = new Map(evidenceGroups.value.map((g) => [g.key, g]));
    const weighed = (group) => {
      if (!group.set) return { ...group, group };
      const card = cards.get(group.set.replaces);
      return {
        key: group.key,
        pictures: card ? card.pictures : group.set.picture_count,
        recipes: card ? card.recipes : group.set.recipes,
        historyRuns: card ? card.historyRuns : group.set.history_runs,
        group,
      };
    };
    const placed = byEvidence(
      [...setGroupList.value, ...handMadeGroups.value.filter(inPlace)].map(
        weighed,
      ),
    ).map((entry) => entry.group);
    return {
      lead: handMadeGroups.value.filter((group) => !inPlace(group)),
      sets: arrangeSets(placed, isFavouriteSet),
    };
  });

  /**
   * The hand-made sets a surface other than the grid offers or names (the
   * rail, the set chooser). Hidden is a filter on the library (#1869), so a
   * set hidden here is left out of those too, until "Show them" draws it. The
   * name filter is not: it narrows the grid, not what a chooser offers.
   */
  const shownHandMadeSets = computed(() =>
    allHandMadeGroups.value.map((group) => group.set),
  );

  /**
   * Every model the set grid can show in an OPEN tray, as well as its card heads.
   *
   * **Not the same set as `shownModelIds`, which is why it exists.** A
   * combination survives the `Show` narrowing when ANY of its members is visible
   * and is then drawn WHOLE, so a tray routinely holds files the row list is
   * hiding - untick Adapters and a checkpoint's OPEN card still lists the
   * LoRAs that ran with it. Those are on screen, the reader can point at them,
   * and without this the verb bar would take the click and then show nothing,
   * because `selectedRows` is built from `visibleRows`.
   *
   * Intersected with `rows` because a verb writes a SHELF ROW: a combination can
   * name a model from a block this session has never fetched, and there is
   * nothing to rename, move or delete for one of those.
   */
  const setGridModelIds = computed(() => {
    const known = new Set(rows.value.map((row) => row.id));
    const ids = new Set();
    const hand = handMadeGroups.value.find((g) => g.key === openSetKey.value);
    for (const model of hand?.models ?? []) {
      if (known.has(model.id)) ids.add(model.id);
    }
    for (const group of setGroupList.value) {
      // A closed tray is not on screen. Keeping all its members here made
      // Select all and the verb bar reach files with no selected representation.
      if (group.key !== openSetKey.value) {
        if (known.has(group.head?.id)) ids.add(group.head.id);
        continue;
      }
      for (const model of group.models ?? []) {
        if (known.has(model.id)) ids.add(model.id);
      }
    }
    return ids;
  });

  /**
   * The rows the set grid draws, folded exactly as the row list folds its own.
   *
   * **This is the grid's `visibleRows`, and it exists so there is one shape of
   * "the screen" rather than two.** `selectedRows`, `selectVisible` and
   * `modelsBehind` all read whichever of the two the active axis names, so every
   * rule they encode - a verb may only act on what the reader can see, a range is
   * measured over drawn rows, a run is atomic - holds on both screens from one
   * piece of code instead of one screen's worth of special cases.
   *
   * **Runs are NOT folded here, and that is the difference from `visibleRows`.**
   * A card is one model and stands for that model alone. An earlier draft pulled
   * a whole run in whenever any step of it was on a card, on the reasoning that
   * a run is atomic - and on this screen the effect was that clicking one card
   * lit up every other card built on the same run, and a verb aimed at the set
   * in front of you reached files in sets you were not looking at. That is the
   * wrong shape for the grid: the question it answers is *what is in THIS
   * workflow set*, and a card names exactly one file in it.
   *
   * The atomic gesture still exists where the reader can see the run: the row
   * list draws it as one row and takes it whole. Picking one file out of a run
   * is the shelf's own documented exception, and a card is that gesture - it
   * names the one file a recipe recorded.
   */
  const setGridRows = computed(() => {
    const drawn = setGridModelIds.value;
    if (!drawn.size) return [];
    return rows.value.filter((row) => drawn.has(row.id)).map(displayRow);
  });

  /**
   * The rows the SCREEN the reader is on draws, whichever screen that is.
   *
   * The one place the two views are told apart. Everything that asks "what is on
   * screen" asks this, so neither view can grow a rule the other does not have.
   */
  const screenRows = computed(() =>
    view.groupBy === GRID_GROUP_BY ? setGridRows.value : visibleRows.value,
  );

  /** Open or close one group's tray. One at a time, like the workflows grid's. */
  function toggleSet(key) {
    openSetKey.value = openSetKey.value === key ? "" : key;
  }

  /**
   * Forget an open stack that no longer exists.
   *
   * **A key is not a group.** A `Show` tick that hides a group's every member
   * takes the card away and leaves the key behind, and the key then survives a
   * `groupBy` switch and a post-scan refetch, silently reopening the moment some
   * later payload happens to mint it again (#1479 review). Reconciled here rather
   * than in the grid because the key lives here and the grid is not the only
   * thing that can change what it names.
   */
  watch([setGroupList, handMadeGroups], ([groups, hand]) => {
    if (!openSetKey.value) return;
    if (![...groups, ...hand].some((group) => group.key === openSetKey.value)) {
      openSetKey.value = "";
    }
  });

  // ── Hand-made sets: selection and verbs (#1520) ───────────────────────────
  //
  // **Sets are selected as sets, in a selection of their own.** A hand-made
  // card stands for the SET, whose verbs (Rename, Delete set) touch no file; a
  // model card or tray member stands for one file, whose verbs are the shelf's.
  // The two kinds can be held together - Ctrl+click adds either kind, and
  // select-all takes both - and each keeps its own pill, so a file Delete and
  // a set Delete are never behind one button. A replacing gesture (a plain
  // click, a Shift-range) drops the other kind, as it drops everything else.

  /** Selected hand-made set ids. */
  const selectedSetIds = ref(new Set());

  /**
   * A checkpoint just put into a set, `{setId, modelId}`, or null.
   *
   * The design offers to set a checkpoint's base model ONCE, at the moment it
   * goes in, because the slot suggestions follow it. Recorded here, by every
   * write that can put one in (the slot popup, New workflow set with this
   * checkpoint), so the tray can ask whichever gesture it came from.
   */
  const checkpointAdded = ref(null);

  /**
   * Record a checkpoint that went in, read off the SERVER's answer - the
   * members it actually stored - never the request: a member added without a
   * slot is placed by the server, and a refused one never went in at all.
   *
   * @param {number} setId
   * @param {Array<Object>} members - the stored members that were just added.
   */
  function noteCheckpoint(setId, members) {
    const checkpoint = members.find(
      (m) => m.slot === "checkpoint" && m.on_shelf && m.id != null,
    );
    if (checkpoint) {
      checkpointAdded.value = { setId, modelId: checkpoint.id };
    }
  }
  /** The set last clicked: a range's anchor, and the one a merge keeps. */
  const setAnchor = ref(null);

  const selectedSets = computed(() =>
    handMadeSets.value.filter((set) => selectedSetIds.value.has(set.id)),
  );

  /**
   * The selected set a merge keeps (#1972): the one last clicked, which is
   * the one the menu was opened on, else the first.
   */
  const mergeTarget = computed(
    () =>
      selectedSets.value.find((set) => set.id === setAnchor.value) ??
      selectedSets.value[0] ??
      null,
  );

  /**
   * Click, Ctrl+click, Shift+click on a hand-made card.
   *
   * @param {number} id
   * @param {{ctrl?: boolean, shift?: boolean}} mods
   * @param {Array<number>} ordered - the set ids in drawn order, for a range.
   */
  function selectSet(id, { ctrl = false, shift = false } = {}, ordered = []) {
    if (!ctrl) {
      clearSelection();
      clearMissingSelection();
    }
    if (shift && setAnchor.value != null) {
      const from = ordered.indexOf(setAnchor.value);
      const to = ordered.indexOf(id);
      if (from >= 0 && to >= 0) {
        const [a, b] = from < to ? [from, to] : [to, from];
        selectedSetIds.value = new Set(ordered.slice(a, b + 1));
        return;
      }
    }
    const next = ctrl ? new Set(selectedSetIds.value) : new Set();
    if (ctrl && next.has(id)) next.delete(id);
    else next.add(id);
    selectedSetIds.value = next;
    setAnchor.value = id;
  }

  function clearSetSelection() {
    if (selectedSetIds.value.size) selectedSetIds.value = new Set();
  }

  // ── Sets named after a missing base model: selection ────────────────────
  //
  // A third kind, beside models and hand-made sets: such a card has no shelf
  // row behind it, so no file verb can touch it, but its missing file can be
  // replaced in every workflow that loads it, several sets at a time. Held
  // and cleared by the same rules as the hand-made sets.

  /** Selected missing-base cards, by group key (`missing:<name>`). */
  const selectedMissingKeys = ref(new Set());
  let missingAnchor = null;

  /** The selected missing-base cards' groups, in drawn order: what Hide takes. */
  const selectedMissingGroups = computed(() =>
    setGroupList.value.filter((group) =>
      selectedMissingKeys.value.has(group.key),
    ),
  );

  /** The selected missing heads, in drawn order: `{name, names, workflowsByName, …}`. */
  const selectedMissing = computed(() =>
    selectedMissingGroups.value.map((group) => group.head),
  );

  /**
   * Click, Ctrl+click, Shift+click on a card named after a missing file.
   *
   * @param {string} key
   * @param {{ctrl?: boolean, shift?: boolean}} mods
   * @param {Array<string>} ordered - the missing keys in drawn order.
   */
  function selectMissing(
    key,
    { ctrl = false, shift = false } = {},
    ordered = [],
  ) {
    if (!ctrl) {
      clearSelection();
      clearSetSelection();
    }
    if (shift && missingAnchor != null) {
      const from = ordered.indexOf(missingAnchor);
      const to = ordered.indexOf(key);
      if (from >= 0 && to >= 0) {
        const [a, b] = from < to ? [from, to] : [to, from];
        selectedMissingKeys.value = new Set(ordered.slice(a, b + 1));
        return;
      }
    }
    const next = ctrl ? new Set(selectedMissingKeys.value) : new Set();
    if (ctrl && next.has(key)) next.delete(key);
    else next.add(key);
    selectedMissingKeys.value = next;
    missingAnchor = key;
  }

  function clearMissingSelection() {
    if (selectedMissingKeys.value.size) selectedMissingKeys.value = new Set();
    missingAnchor = null;
  }

  /** Every drawn card named after a missing base model, by key. */
  const missingSetKeys = computed(() =>
    setGroupList.value
      .filter((group) => group.head?.missing)
      .map((group) => group.key),
  );

  /**
   * The set grid's "N sets are missing their checkpoint · Select them": a
   * selection shortcut, not a second verb. It REPLACES the selection, as a
   * plain click does, so the pill that comes up acts on exactly these.
   */
  function selectAllMissing() {
    clearSelection();
    clearSetSelection();
    selectedMissingKeys.value = new Set(missingSetKeys.value);
    missingAnchor = missingSetKeys.value[0] ?? null;
  }

  // A card that is no longer drawn (its file was replaced) cannot stay selected.
  watch(setGroupList, (groups) => {
    const live = new Set(
      groups.filter((group) => group.head?.missing).map((group) => group.key),
    );
    const kept = [...selectedMissingKeys.value].filter((key) => live.has(key));
    if (kept.length !== selectedMissingKeys.value.size) {
      selectedMissingKeys.value = new Set(kept);
    }
  });

  // A set that is gone cannot stay selected.
  watch(handMadeSets, (sets) => {
    const live = new Set(sets.map((set) => set.id));
    const kept = [...selectedSetIds.value].filter((id) => live.has(id));
    if (kept.length !== selectedSetIds.value.size) {
      selectedSetIds.value = new Set(kept);
    }
  });

  /**
   * Run one set write, refetch, and show its receipt with Undo.
   *
   * The receipt is the grid's own pill (`ActionReceipt`, raised through
   * `showLocalReceipt`), because sets are not in the operation log but a
   * receipt must read the same everywhere: one at a time, a draining countdown,
   * Undo flipping to Redo. Each write replaces the pill, so its Undo is always
   * the latest write's, as on the grid. An undo that could itself lose
   * work - undoing a create after the set has been filled - goes through the
   * delete verb, so it gets a receipt and an Undo of its own; a failed undo says
   * so. The refetch is the whole payload because coverage moves with
   * membership: adding one LoRA can pull a combination off the evidence cards
   * and onto this one.
   *
   * @param {Function} write - the call.
   * @param {Object} options
   * @param {string|Function} options.receipt - the sentence, or one from the
   *   result.
   * @param {Function} options.undo - reverses the result; may resolve a value
   *   `redo` needs.
   * @param {Function} [options.redo] - `(undoResult) => Promise`, for a write
   *   that cannot simply run again (a restored set has a new id). Defaults to
   *   running `write` again.
   * @param {Function} [options.hasUndo] - `(result) => boolean`; false narrates
   *   in a plain notice, for a write that changed nothing.
   * @param {string} options.verb - a `SET_RECEIPT_ICONS` key.
   * @param {string} options.failure - the sentence when the write fails.
   * @param {boolean} [options.quiet] - no receipt: the caller narrates it, as
   *   the set picker does while it is open (#1574). A failure still says so.
   * @returns {Promise<*>} what `write` resolved to, or null when it failed.
   */
  async function setWrite(write, options) {
    const { receipt, undo, redo, hasUndo, verb, failure, quiet } = options;
    const notices = useNoticeStore();
    let result;
    let call;
    try {
      call = write();
      setWritesInFlight.add(call);
      result = await call;
    } catch (err) {
      notices.push({
        level: "error",
        text: errorDetail(err) || failure,
      });
      return null;
    } finally {
      if (call) setWritesInFlight.delete(call);
    }
    await loadWorkflowSets({ force: true });
    if (quiet) return result;
    const text = typeof receipt === "function" ? receipt(result) : receipt;
    if (!text) return result;
    if (hasUndo && !hasUndo(result)) {
      notices.push({ level: "info", text });
      return result;
    }
    raiseSetReceipt(
      text,
      verb,
      () => undo(result),
      (undone) => (redo ? redo(undone) : setWrite(write, options)),
    );
    return result;
  }

  /**
   * The grid's pill for one set write, with Undo and Redo.
   *
   * @param {string} text - the sentence.
   * @param {string} verb - a `SET_RECEIPT_ICONS` key.
   * @param {Function} undo - `() => Promise`; resolves `false` for an undo that
   *   failed through a verb which already said so, else what `redo` needs.
   * @param {Function} redo - `(undoResult) => Promise`.
   */
  function raiseSetReceipt(text, verb, undo, redo) {
    const notices = useNoticeStore();
    let undone;
    useOperationStore().showLocalReceipt({
      summary: text,
      icon: SET_RECEIPT_ICONS[verb],
      undo: async () => {
        try {
          // `false` is an undo that failed through a verb which already said
          // so (undoing a create runs the delete verb, which never throws).
          const out = await undo();
          if (out === false) return false;
          undone = out;
          return true;
        } catch (err) {
          console.warn("[ModelShelf] a set undo failed", { err });
          notices.push({
            level: "error",
            // `err.message` too: an undo that partly failed says how much
            // itself, and that sentence is not a server detail.
            text:
              errorDetail(err) || err?.message || "That could not be undone.",
          });
          return false;
        } finally {
          await loadWorkflowSets({ force: true });
        }
      },
      redo: () => redo(undone),
    });
  }

  /** Every set write on the wire, which a reconciliation waits out. */
  const setWritesInFlight = new Set();

  /**
   * Closing a hand-made set's tray - or opening another - is the owner having
   * seen what the pictures brought into it (#1972): its New marks go. Drawn
   * while the tray is open, so the owner sees what joined before it clears.
   */
  watch(openSetKey, async (_, left) => {
    if (!left?.startsWith("hand:")) return;
    // A write still on the wire when the tray closes lands after it (a
    // Restore brings a model back unseen): wait it out and read again, so the
    // mark covers what the tray ended up holding.
    while (setWritesInFlight.size) {
      await Promise.allSettled([...setWritesInFlight]);
      await loadWorkflowSets({ force: true });
    }
    const set = handMadeSets.value.find((s) => `hand:${s.id}` === left);
    const fresh = (set?.members ?? []).filter((m) => m.new);
    if (!fresh.length) return;
    markWorkflowSetSeen(
      set.id,
      fresh.map((m) => m.sha256),
    )
      .then(() => loadWorkflowSets({ force: true }))
      .catch((err) => {
        console.warn("[ModelShelf] marking a set's new models seen failed", {
          setId: set.id,
          err,
        });
      });
  });

  /** A removed or deleted member, as the create and add routes take it back. */
  function memberBack(member) {
    return { sha256: member.sha256, slot: member.slot, label: member.label };
  }

  /**
   * Put a deleted or merged set back from its snapshot: its members and what
   * the owner had removed from it, in one create, and its hide here when it
   * was hidden. It comes back with a new id, its new models still new.
   *
   * @param {Object} snapshot - a delete's `deleted` or a merge's `merged` entry.
   * @returns {Promise<Object>} the restored set.
   */
  async function recreateSet(snapshot) {
    const restored = await createWorkflowSet({
      name: snapshot.name ?? null,
      members: (snapshot.members ?? []).map(memberBack),
      ...clonedBack(snapshot),
      ...(snapshot.template ? { template: snapshot.template } : {}),
      ...(snapshot.replaces ? { replaces: snapshot.replaces } : {}),
      ...(snapshot.declined?.length ? { declined: snapshot.declined } : {}),
    });
    if (snapshot.hidden) {
      await setWorkflowSetsHidden([`hand:${restored.id}`], true);
    }
    // Or every model the owner had already seen in it reads New again.
    if (snapshot.seen?.length) {
      await markWorkflowSetSeen(restored.id, snapshot.seen);
    }
    return restored;
  }

  /**
   * Make a set, optionally with members, and open its tray.
   *
   * @param {{name?: string|null, members?: Array<Object>}} [body]
   * @param {{hides?: string}} [options] - `hides` is the key of a set from
   *   pictures the new set stands in for: it is hidden once the set is made,
   *   and shown again by the receipt's Undo.
   * @returns {Promise<Object|null>} the new set.
   */
  async function createHandMadeSet(body = {}, { hides = "" } = {}) {
    const created = await setWrite(async () => {
      // The old card goes first: a set made beside a card that will not hide
      // reads as a duplicate, not an edit. `changeHidden` has said why.
      if (hides && !(await changeHidden([hides], true))) {
        throw new Error("The set could not be edited.");
      }
      try {
        return await createWorkflowSet(body);
      } catch (err) {
        if (hides) await changeHidden([hides], false);
        throw err;
      }
    }, {
      receipt: (set) =>
        `Made "${setLabel(set)}" with ${(set.members ?? []).length} ${
          (set.members ?? []).length === 1 ? "model" : "models"
        }.`,
      // Through the delete verb, not a bare call: this receipt can still be up
      // while the set is filled, and undoing it then would take every model added
      // since with no way back. The delete's own receipt offers that way back.
      undo: async (set) => {
        const deleted = await deleteHandMadeSets([set]);
        if (deleted && hides) await changeHidden([hides], false);
        return deleted ?? false;
      },
      verb: "create",
      failure: "The set could not be made.",
    });
    if (created) {
      clearSelection();
      // The card it replaces is out of the grid; it must not stay picked.
      if (hides) clearMissingSelection();
      openSetKey.value = `hand:${created.id}`;
      noteCheckpoint(created.id, created.members ?? []);
    }
    return created;
  }

  /**
   * A set of the owner's on a set from pictures, so it can be edited (#1972):
   * its checkpoint, and the pictures on it bring in the rest, so it reads
   * Automatic until the owner changes it. The card it was made from leaves the
   * grid, since the set is on its checkpoint; deleting the set brings it back.
   *
   * **A set whose base model is off the shelf** has no checkpoint for its copy
   * to follow, so the copy holds the members that are on the shelf, under the
   * card's name, with its checkpoint slot empty for a replacement. The card
   * itself is hidden rather than left beside it: it is kept, since the
   * pictures still say what they ran with, but to the owner the set was edited.
   *
   * @param {Object} group - an entry of `setGroups`.
   * @returns {Promise<Object|null>} the new set.
   */
  async function cloneSetFromPictures(group) {
    if (!group?.head || cloning.has(group.key)) return null;
    // One per card: a second press while the first is on the wire would make
    // two identical sets.
    cloning.add(group.key);
    try {
      if (group.head.missing) {
        return await createHandMadeSet(
          {
            name: group.card?.name || group.head.name,
            seen: true,
            replaces: group.key,
            // Hidden members too: the copy stands in for the whole set.
            members: (group.allModels ?? group.models ?? [])
              .filter((model) => model.id != null)
              .map((model) => ({
                model_id: model.id,
                slot: defaultSlot(model.kind),
              })),
          },
          { hides: group.key },
        );
      }
      return await createHandMadeSet({
        cloned: true,
        // Made from the card the owner is looking at: nothing in it is new.
        seen: true,
        // Drawn in the card's place, not first (`setGridCards`).
        replaces: group.key,
        members: [{ model_id: group.head.id, slot: "checkpoint" }],
      });
    } finally {
      cloning.delete(group.key);
    }
  }

  /** The keys of the sets from pictures a clone is being made of. */
  const cloning = new Set();

  /** The `cloned` mark as a create body carries it: only when it is set. */
  function clonedBack(set) {
    return set?.cloned ? { cloned: true } : {};
  }

  /**
   * Make a copy of a set with its lists (#1972): the members the owner stored,
   * in the same slots and by hash, so a member off the shelf is copied too,
   * and the models they removed. The pictures bring in the rest, as they do
   * for the original.
   *
   * @param {Object} set - a set from `handMadeSets`.
   * @returns {Promise<Object|null>} the new set.
   */
  function duplicateHandMadeSet(set) {
    return createHandMadeSet({
      // Cut to the server's limit, in code points as it counts them, keeping
      // " copy" so a long name's copy is neither a 422 nor indistinguishable.
      name: `${Array.from(setLabel(set))
        .slice(0, MAX_SET_NAME_LENGTH - " copy".length)
        .join("")} copy`,
      members: storedMembers(set).map(memberBack),
      ...clonedBack(set),
      ...(set.declined?.length ? { declined: set.declined } : {}),
    });
  }

  /** The members a set's own rows hold: what a copy or an undo re-posts. */
  function storedMembers(set) {
    return (set?.members ?? []).filter((m) => m.stored !== false);
  }

  /** Rename one set; an empty name goes back to the checkpoint's. */
  function renameHandMadeSet(set, name) {
    const before = set.name ?? null;
    const next = String(name ?? "").trim() || null;
    if (next === before) return Promise.resolve(set);
    return setWrite(() => renameWorkflowSet(set.id, next), {
      receipt: (renamed) => `Renamed the set "${setLabel(renamed)}".`,
      undo: () => renameWorkflowSet(set.id, before),
      verb: "rename",
      failure: "The set could not be renamed.",
    });
  }

  /**
   * Delete sets. Files are never touched, so there is no confirm: the receipt's
   * Undo recreates each set from the snapshot the server returned.
   */
  async function deleteHandMadeSets(sets) {
    if (!sets.length) return null;
    return setWrite(
      // Settled one by one: a set another tab already deleted must not cost
      // the receipt - and so the Undo - of the ones this call did delete.
      async () => {
        const settled = await Promise.allSettled(
          sets.map((set) => deleteWorkflowSet(set.id)),
        );
        const deleted = settled
          .filter((r) => r.status === "fulfilled")
          .map((r) => r.value.deleted);
        const failed = settled.filter((r) => r.status === "rejected");
        if (!deleted.length) throw failed[0].reason;
        return { deleted, failed: failed.length };
      },
      {
        receipt: ({ deleted, failed }) =>
          (deleted.length === 1
            ? `Deleted the set "${setLabel(deleted[0])}". No file was touched.`
            : `Deleted ${deleted.length} sets. No file was touched.`) +
          (failed
            ? ` ${failed} could not be deleted and ${failed === 1 ? "is" : "are"} still there.`
            : ""),
        // Settled one by one, like the delete: one set that cannot come back
        // must not hide the ones that did, and the failure says how many. A
        // partial restore still counts as undone, so Redo can delete the sets
        // that did come back.
        undo: async ({ deleted }) => {
          const settled = await Promise.allSettled(
            deleted.map((snapshot) => recreateSet(snapshot)),
          );
          const failed = settled.filter((r) => r.status === "rejected");
          if (failed.length === deleted.length) throw failed[0].reason;
          if (failed.length) {
            console.warn("[ModelShelf] a set restore failed", {
              reasons: failed.map((r) => r.reason),
            });
            useNoticeStore().push({
              level: "error",
              text: `${failed.length} of ${deleted.length} sets could not be restored.`,
            });
          }
          return settled
            .filter((r) => r.status === "fulfilled")
            .map((r) => r.value);
        },
        // The restored sets have new ids, so Redo deletes those.
        redo: (restored) => deleteHandMadeSets(restored),
        verb: "delete",
        failure: "The set could not be deleted.",
      },
    );
  }

  /**
   * Add shelf models to a set, each in its own slot unless one is given. A
   * model the owner had removed comes back, and Undo takes it out again.
   *
   * @param {Object} set
   * @param {Array<{model_id: number, slot?: string}>} members
   * @param {{quiet?: boolean}} [options] - `quiet` raises no receipt (see
   *   `announceAdded`).
   */
  async function addToHandMadeSet(set, members, { quiet = false } = {}) {
    if (!members.length) return null;
    const result = await setWrite(
      () => addWorkflowSetMembers(set.id, members),
      {
        receipt: ({ added, undeclined = [] }) => {
          const n = new Set([...added, ...undeclined]).size;
          if (!n) {
            return `Nothing added: "${setLabel(set)}" already holds ${
              members.length === 1 ? "it" : "them"
            }.`;
          }
          return `Added ${n} ${n === 1 ? "model" : "models"} to "${setLabel(set)}".`;
        },
        undo: async ({ added, undeclined = [] }) => {
          if (added.length) await removeWorkflowSetMembers(set.id, added);
          // A model the owner had removed came back with the add: out again.
          if (undeclined.length) {
            await changeDeclines(set.id, { add: undeclined });
          }
        },
        hasUndo: ({ added, undeclined = [] }) =>
          added.length + undeclined.length > 0,
        verb: "add",
        failure: "Those models could not be added to the set.",
        quiet,
      },
    );
    if (result?.set) latestDeclines.set(set.id, result.set.declined ?? []);
    if (result?.added?.length) {
      const added = new Set(result.added);
      noteCheckpoint(
        set.id,
        (result.set?.members ?? []).filter((m) => added.has(m.sha256)),
      );
    }
    return result;
  }

  /**
   * Ask before a set gets a second checkpoint. Nothing does that silently: a
   * two-model workflow wants one, but a mis-drop of a checkpoint onto a set
   * looks exactly like it.
   *
   * @param {Object} set
   * @param {Array<{model_id: number, slot: string}>} members - slots resolved.
   * @returns {Promise<boolean>} whether to go ahead.
   */
  async function confirmSecondCheckpoint(set, members) {
    const current = setCheckpoint(withShelfNames(set));
    const incoming = members.filter((m) => m.slot === "checkpoint");
    if (!current || !incoming.length) return true;
    const byId = new Map(rows.value.map((row) => [row.id, row]));
    const names = incoming.map(
      (m) => modelName(byId.get(m.model_id) ?? {}).text || "this checkpoint",
    );
    return useConfirm().confirm({
      title: `Add a second checkpoint to "${setLabel(set)}"?`,
      message: `It already has ${current.name}. ${names.join(", ")} would go in beside it, as a two-model workflow does.`,
      confirmLabel: "Add as 2nd",
    });
  }

  /**
   * Why a hand-made set will not take these shelf rows, or "" when it will:
   * it holds them all already, or any one it would add is on another base
   * model. The rail's *Add to set…* fades a set by it. A model with no known
   * base model is not a conflict.
   *
   * @param {Object} set
   * @param {Array<Object>} models - shelf rows.
   */
  function setAddRefusal(set, models) {
    const held = new Set((set.members ?? []).map((member) => member.sha256));
    const fresh = models.filter((row) => !held.has(row.sha256));
    if (models.length && !fresh.length) return "Already in it";
    const base = handMadeBase(set);
    const other = fresh.map(rowBaseModel).find((b) => b && b !== base);
    return base && other ? `${base}, not ${other}` : "";
  }

  /**
   * Shelf rows into a set, from a rail drop: each to `slotId`, or to the slot
   * its kind goes to. One write and one receipt with Undo, the ＋ chooser's own.
   *
   * @param {Object} set
   * @param {Array<Object>} models - shelf rows.
   * @param {string} [slotId]
   */
  async function addRowsToHandMadeSet(set, models, slotId = "") {
    // What the set already holds is not written again, so a held checkpoint in
    // the selection cannot ask about a second one.
    const held = new Set((set.members ?? []).map((member) => member.sha256));
    const members = models
      .filter((row) => row.sha256 && !held.has(row.sha256))
      .map((row) => ({
        model_id: row.id,
        slot: slotId || defaultSlot(row.file_kind),
      }));
    if (!members.length) return null;
    // The card already refused this during the drag; this is the same rule
    // stated where the write happens.
    if (setAddRefusal(set, models)) return null;
    if (!(await confirmSecondCheckpoint(set, members))) return null;
    return addToHandMadeSet(set, members);
  }

  /** A new set holding these shelf rows, each in its kind's slot. */
  function createSetFromRows(models) {
    const members = models
      .filter((row) => row.sha256)
      .map((row) => ({ model_id: row.id, slot: defaultSlot(row.file_kind) }));
    if (!members.length) return Promise.resolve(null);
    return createHandMadeSet({ members });
  }

  /**
   * One receipt for the models a set picker added while it was open (#1574).
   *
   * The picker adds quietly and ticks each add in place, so five LoRAs picked
   * one by one are one pill when it closes, not five that replace each other.
   * Undo takes all of them back out.
   *
   * @param {Object} set
   * @param {Array<{model_id: ?number, slot: string, sha256: string, name: string}>}
   *   added - in the order they went in; `model_id` null for a model still
   *   downloading, which goes back in by its digest.
   * @param {string} noun - the slot's plural, e.g. "LoRAs".
   */
  function announceAdded(set, added, noun) {
    if (!added.length) return;
    const what =
      added.length === 1 ? `"${added[0].name}"` : `${added.length} ${noun}`;
    raiseSetReceipt(
      `Added ${what} to "${setLabel(set)}".`,
      "add",
      () =>
        removeWorkflowSetMembers(
          set.id,
          added.map((m) => m.sha256),
        ),
      () =>
        addToHandMadeSet(
          set,
          // One still downloading has no shelf id yet: by its digest.
          added.map(({ model_id, slot, sha256, name }) =>
            model_id == null
              ? { sha256, slot, label: name }
              : { model_id, slot },
          ),
        ),
    );
  }

  /**
   * Take members off a set, by hash. The files stay on the shelf.
   *
   * A model only the owner added is taken out; one the pictures brought in
   * goes on the set's removed list, so it stays out however often the
   * pictures go on using it (#1972). One write per kind, one receipt, and
   * Undo puts both back.
   */
  function removeFromHandMadeSet(set, sha256s, { quiet = false } = {}) {
    if (!sha256s.length) return Promise.resolve(null);
    // The set as the last read left it: a caller may hold one from before an
    // add it is now taking back, which would not list that member yet.
    const live = handMadeSets.value.find((s) => s.id === set.id) ?? set;
    const fromPictures = new Set(
      (live.members ?? [])
        .filter((m) => m.origin === "pictures")
        .map((m) => m.sha256),
    );
    // A model the pictures brought in is kept out; anything else is a member
    // row the owner put there, taken out.
    const kept = sha256s.filter((sha) => fromPictures.has(sha));
    const rows = sha256s.filter((sha) => !fromPictures.has(sha));
    const count = sha256s.length;
    return setWrite(
      async () => {
        const out = { removed: [], kept };
        if (kept.length) await changeDeclines(set.id, { add: kept });
        try {
          if (rows.length) {
            out.removed = (await removeWorkflowSetMembers(set.id, rows)).removed;
          }
        } catch (err) {
          // The second write failed, so no receipt will carry an Undo for the
          // first: take it back, or the set keeps a removal nobody can undo.
          if (kept.length) await changeDeclines(set.id, { remove: kept });
          throw err;
        }
        return out;
      },
      {
        quiet,
        receipt: () =>
          `Took ${count} ${count === 1 ? "model" : "models"} off "${setLabel(set)}". The ${
            count === 1 ? "file stays" : "files stay"
          } on the shelf.`,
        undo: async ({ removed, kept: out }) => {
          if (removed.length) {
            await addWorkflowSetMembers(set.id, removed.map(memberBack));
          }
          if (out.length) await changeDeclines(set.id, { remove: out });
        },
        verb: "remove",
        failure: "Those models could not be taken off the set.",
      },
    );
  }

  /** Put models the owner removed back in a set: the ghost's Restore. */
  function restoreToHandMadeSet(set, sha256s) {
    if (!sha256s.length) return Promise.resolve(null);
    const names = (set.removed ?? [])
      .filter((m) => sha256s.includes(m.sha256))
      .map((m) => `"${m.name}"`);
    return setWrite(() => changeDeclines(set.id, { remove: sha256s }), {
      receipt: `Restored ${names.join(", ") || "the model"} to "${setLabel(set)}".`,
      undo: () => changeDeclines(set.id, { add: sha256s }),
      verb: "restore",
      failure: "That model could not be restored to the set.",
    });
  }

  /**
   * Keep a template offer's files out of a set (#1999): all of them ("Stop
   * asking"), or one ghost. They go on the set's removed list, which the
   * offer reads; a file off the shelf by the key the offer gave it.
   *
   * @param {Object} set - a set from `handMadeSets`, carrying its `offer`.
   * @param {Array<Object>} [models] - offered models; all of it if omitted.
   */
  function keepOutOfHandMadeSet(set, models) {
    const offer = set.offer;
    // A template offer's downloads are kept out by the key it gave each one.
    const out = (
      models ?? [...(offer?.models ?? []), ...(offer?.downloads ?? [])]
    ).map((m) => m.sha256);
    if (!out.length) return Promise.resolve(null);
    const receipt = models
      ? `Kept ${models.map((m) => m.name).join(", ")} out of "${setLabel(set)}".`
      : `Kept "${setLabel(set)}" separate from the ${offer.template.title} template.`;
    return setWrite(() => changeDeclines(set.id, { add: out }), {
      receipt,
      undo: () => changeDeclines(set.id, { remove: out }),
      verb: "keep-out",
      failure: "The set could not be kept separate.",
    });
  }

  /**
   * Reset to automatic: take out every model only the owner added and restore
   * every one they removed, so the set holds exactly what its pictures ran
   * with. Its name stays. Undo puts both lists back.
   */
  function resetHandMadeSet(set) {
    // The set as the last read left it, as `removeFromHandMadeSet` reads it:
    // a caller may hold a copy from before a write that has since landed.
    const live = handMadeSets.value.find((s) => s.id === set.id) ?? set;
    // The set's own checkpoints are never "added": they are what it follows.
    const added = (live.members ?? [])
      .filter((m) => m.origin === "added")
      .map((m) => m.sha256);
    return setWrite(
      async () => {
        const { previous } = await changeDeclines(set.id, { clear: true });
        try {
          const removed = added.length
            ? (await removeWorkflowSetMembers(set.id, added)).removed
            : [];
          return { previous, removed };
        } catch (err) {
          // As in a removal: a failed second write leaves the set as it was,
          // never with its removed list wiped and no Undo for it.
          await changeDeclines(set.id, { add: previous });
          throw err;
        }
      },
      {
        receipt: `"${setLabel(set)}" is automatic again: it holds what its pictures ran with.`,
        undo: async ({ previous, removed }) => {
          if (removed.length) {
            await addWorkflowSetMembers(set.id, removed.map(memberBack));
          }
          await changeDeclines(set.id, { add: previous });
        },
        verb: "reset",
        failure: "The set could not be reset to automatic.",
      },
    );
  }

  /**
   * Merge sets on one checkpoint into `into`, which keeps its name (#1972).
   * One server write; no confirm, since no file is touched. Undo takes back
   * what went into `into` and puts every merged set back (with new ids).
   *
   * @param {Object} into - the set that stays.
   * @param {Array<Object>} others - the sets merged into it.
   */
  async function mergeHandMadeSets(into, others) {
    if (!others.length) return null;
    const ids = others.map((set) => set.id);
    const result = await setWrite(() => mergeWorkflowSets(into.id, ids), {
      receipt: ({ merged }) =>
        `Merged ${merged.length === 1 ? `"${setLabel(merged[0])}"` : `${merged.length} sets`} into "${setLabel(into)}". No file was touched.`,
      // The merged sets come back first: until they do, the kept set is the
      // only place their members are, so nothing is taken out of it before.
      undo: async ({ added, previous_declined, was_hidden, merged }) => {
        const settled = await Promise.allSettled(
          merged.map((snapshot) => recreateSet(snapshot)),
        );
        const restored = settled
          .filter((r) => r.status === "fulfilled")
          .map((r) => r.value);
        const failed = settled.filter((r) => r.status === "rejected");
        if (failed.length) {
          console.warn("[ModelShelf] a merged set could not be restored", {
            reasons: failed.map((r) => r.reason),
          });
          // The kept set still holds their members; leave it as it is.
          if (!restored.length) throw failed[0].reason;
          useNoticeStore().push({
            level: "error",
            text: `${failed.length} of ${merged.length} sets could not be restored; "${setLabel(into)}" still holds what they had.`,
          });
          return restored;
        }
        if (added.length) await removeWorkflowSetMembers(into.id, added);
        await changeDeclines(into.id, { clear: true, add: previous_declined });
        if (was_hidden) await setWorkflowSetsHidden([`hand:${into.id}`], true);
        return restored;
      },
      // The merged sets came back with new ids, so Redo merges those.
      redo: (restored) => mergeHandMadeSets(into, restored),
      verb: "merge",
      failure: "The sets could not be merged.",
    });
    if (result?.set) latestDeclines.set(into.id, result.set.declined ?? []);
    if (result) clearSetSelection();
    return result;
  }

  let declineQueue = Promise.resolve();

  /**
   * One change to a set's removed list, queued behind any still in flight and
   * computed from the list the last write returned. The server stores the
   * list whole, so every write is a DELTA applied to the latest list when it
   * runs: two quick removals both land, and undoing an older one takes out
   * only what it added. `clear` empties the list first, then `add` applies.
   */
  function changeDeclines(setId, { add = [], remove = [], clear = false }) {
    const run = async () => {
      const current =
        latestDeclines.get(setId) ??
        handMadeSets.value.find((s) => s.id === setId)?.declined ??
        [];
      const gone = new Set(remove);
      const next = [
        ...new Set([
          ...(clear ? [] : current.filter((sha) => !gone.has(sha))),
          ...add,
        ]),
      ];
      const result = await setWorkflowSetDeclines(setId, next);
      latestDeclines.set(setId, result?.set?.declined ?? next);
      return result;
    };
    const queued = declineQueue.then(run, run);
    declineQueue = queued.catch(() => null);
    return queued;
  }

  // What each set's list was after this session's last write to it, as the
  // server answered it. Kept across refetches: one that left before the last
  // write landed would otherwise hand the next write a stale list. Dropped
  // only for a set that is gone.
  const latestDeclines = new Map();
  watch(handMadeSets, (sets) => {
    const live = new Set(sets.map((set) => set.id));
    for (const id of [...latestDeclines.keys()]) {
      if (!live.has(id)) latestDeclines.delete(id);
    }
  });

  /** The hand-made sets holding any of these model ids, for the delete warning. */
  function handMadeSetsHolding(ids) {
    const wanted = new Set(ids);
    return handMadeSets.value.filter((set) =>
      (set.members ?? []).some((m) => m.on_shelf && wanted.has(m.id)),
    );
  }

  /**
   * What one model has been seen beside, ranked by the recipes and ComfyUI
   * runs backing each.
   *
   * Read from the whole payload rather than from `visibleCombinations`: the
   * question is what this file has run with, and a `Show` checkbox is about what
   * the grid draws. Hiding a companion because its kind is unticked would turn a
   * view setting into a claim about the evidence.
   *
   * @param {number} modelId
   */
  function worksWithModel(modelId) {
    return worksWith(workflowSets.value.combinations, modelId);
  }

  const offlineMounts = computed(() => offlineFolders(rows.value));

  /**
   * How many rows the list actually draws.
   *
   * Higher than `visibleRows.length` under the feature axis, because a model
   * serving two features is drawn under both.
   */
  const renderedCount = computed(() =>
    groups.value.reduce((total, group) => total + group.rows.length, 0),
  );

  /** True when this group is collapsed on the axis currently in use. */
  function isCollapsed(key) {
    return collapsed.value[groupAxis.value]?.has(key) ?? false;
  }

  /**
   * Collapse or expand one group on the current axis.
   *
   * Namespaced by axis: collapsing `Not set` under `Base model` must not also
   * collapse a folder of the same name, and switching axis and back restores
   * what was there.
   */
  function toggleGroup(key) {
    const axis = groupAxis.value;
    const next = new Set(collapsed.value[axis] || []);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    collapsed.value = { ...collapsed.value, [axis]: next };
    rememberView();
  }

  /**
   * Change the grouping or the sort.
   *
   * Never refetches: every field the sort keys read is already on the list
   * payload, so a direction flip is a resort of what is in hand.
   *
   * @param {Object} patch - any of `groupBy`, `listGroupBy`, `sortKey`,
   *   `sortDirection`, `favouritesFirst`, `trayView`.
   */
  function setView(patch) {
    // A NEW sort key arrives at its own end unless the caller named one. Here
    // rather than in the caller, because there are two writers of `sortKey` -
    // the column headings and the Sort panel - and putting it in one of them
    // is how the two came to disagree: the panel carried "Newest first" over
    // onto Name and handed back Z to A, which is exactly what
    // `defaultSortDirection` exists to stop.
    if (
      patch.sortKey !== undefined &&
      patch.sortKey !== view.sortKey &&
      patch.sortDirection === undefined
    ) {
      patch = { ...patch, sortDirection: defaultSortDirection(patch.sortKey) };
    }
    if (
      SET_SORT_KEYS.includes(patch.setSortKey) &&
      patch.setSortKey !== view.setSortKey &&
      patch.setSortDirection === undefined
    ) {
      patch = {
        ...patch,
        setSortDirection: SET_SORT_LABELS[patch.setSortKey].natural,
      };
    }
    Object.assign(view, patch);
    // The grid IS the Sets place (#2168): a `groupBy` written without going
    // through `setPlace` must not leave the sidebar describing another view.
    if (view.groupBy === GRID_GROUP_BY && place.value !== "sets") {
      place.value = "sets";
      folderScope.value = null;
    } else if (view.groupBy !== GRID_GROUP_BY && place.value === "sets") {
      place.value = "all";
    }
    rememberView();
  }

  /**
   * Resize one data column, in pixels.
   *
   * `persist` is off for the frames of a drag and on for the end of it: a
   * `pointermove` arrives every frame, and `rememberView` rebuilds the whole
   * blob, walks four collapsed sets and does a synchronous `setItem`, so
   * writing per move is ~120 storage writes a second on the main thread for a
   * value that only matters once the pointer is up. A press of the arrow keys
   * IS the end of its own gesture and persists.
   *
   * Persisting is not conditional on the width having changed: the last frame
   * of a drag usually sets the same pixel the frame before did, and skipping
   * the write there would throw the whole drag away.
   *
   * @param {string} key - one of {@link COLUMN_KEYS}.
   * @param {number} px - the requested width, clamped to the bounds.
   * @param {boolean} [persist=true] - whether to write the view blob.
   */
  function setColumnWidth(key, px, persist = true) {
    if (!COLUMN_KEYS.includes(key)) return;
    const width = clampColumnWidth(key, px);
    if (width === null) return;
    if (width !== view.columnWidths[key]) {
      view.columnWidths = { ...view.columnWidths, [key]: width };
    }
    if (persist) rememberView();
  }

  /**
   * Active filters, counted by section rather than by box.
   *
   * A section contributes 1 when it deviates from its default, however many
   * boxes are ticked inside it. Counting boxes would report "9" for a mild
   * narrowing and the number would stop meaning anything.
   */
  const activeCount = computed(() => {
    // Every block defaults to ON, so the departure is turning one OFF - and
    // read off {@link BLOCKS} rather than named one by one, which is how
    // `engines` came to be uncounted: a shelf showing engines alone reported
    // "3 filters active" while the fourth block was the only one showing
    // anything.
    let n = BLOCKS.filter((block) => !filters[block]).length;
    // The nested kinds are part of the Adapters section, so they add nothing
    // when that block is already counted.
    if (filters.adapters && filters.adapterKinds.length) n += 1;
    if (filters.baseModels.length) n += 1;
    if (filters.capabilities.length) n += 1;
    if (filters.duplicatesOnly) n += 1;
    if (filters.showHidden) n += 1;
    if (filters.favouritesOnly) n += 1;
    if (filters.name.trim()) n += 1;
    return n;
  });

  /**
   * True when the selection asks for no rows at all - a distinct empty state.
   *
   * Read off {@link BLOCKS} rather than named block by block, which is how
   * `engines` came to be left out of it: a shelf showing engines alone asks
   * for plenty of rows, fetched them, and then drew "Nothing is selected in
   * Show" over the top of them.
   *
   * This and `activeCount` now derive; `defaultFilters`, `storedFilters`,
   * `blockOf` and `fetchRows` still spell the blocks out, because each says
   * something different about each one. A fifth block is four deliberate
   * edits, not five - the two that could silently disagree with the fetch are
   * the two that no longer can.
   */
  const nothingSelected = computed(
    () => !BLOCKS.some((block) => filters[block]),
  );

  /**
   * Drop everything the previous credential could see.
   *
   * The model rows themselves are hub-side facts about this machine, but every
   * row carries the characters and sets in the ACTIVE LIBRARY that use it, so
   * a library or credential change makes the whole page stale. The `Show`
   * selection survives: it is the user's own preference, holds no ids, and is
   * the same reasoning that exempts `useUserPrefsStore`.
   */
  // ── The Models workspace sidebar (#2168) ────────────────────────────────

  /**
   * The set grid's picked evidence cards, by key, mirrored here by
   * `ModelShelf` from the grid (which alone can tell a card picked from its
   * head picked in an open tray), so the rail can describe one set.
   */
  const pickedCardKeys = ref([]);

  /**
   * A dialog the Models sidebar asks the shelf to open: `{what, el, at}`, with
   * `what` one of `add-folder`, `add-file`, `manage-folders`, `set-source` or
   * `new-set` (the Sets grid's template picker, which hands focus to the grid's
   * New tile or the set it makes rather than to `el`: the view is Sets now),
   * and `el` the control focus returns to. The sidebar is not the shelf's
   * child, and the dialogs and their confirmations live in `ModelShelf`, so it
   * asks here the way the rail asks for a verb (`requestVerb`). `at` makes a
   * second ask for the same dialog a change the shelf's watcher sees.
   */
  const shellRequest = ref(null);
  let shellAsks = 0;

  /**
   * @param {string} what - see {@link shellRequest}.
   * @param {HTMLElement|null} [el]
   */
  function requestShell(what, el = null) {
    shellRequest.value = { what, el, at: (shellAsks += 1) };
  }

  // ── Moving: cut, paste and drag (#2204) ──────────────────────────────────

  /**
   * The copies `Ctrl X` holds, as {@link movableCopies} gives them, plus
   * `ids`, the model ids whose rows draw dimmed. Null when nothing is cut.
   */
  const cutCopies = shallowRef(null);
  /** The copies being dragged off the rows, or null: what a drop target asks. */
  const dragCopies = shallowRef(null);
  /** The tip under the pointer while a drag is over a folder: `{x, y, text}`. */
  const dropTip = shallowRef(null);
  /**
   * A move a drop or a paste asked for, `{copies, destination, at}`. The
   * Folders tree is in the sidebar and the move (or its dialog) in
   * `ModelShelf`, so a drop asks here the way the sidebar asks for a dialog
   * (`requestShell`).
   */
  const moveRequest = shallowRef(null);
  let moveAsks = 0;
  /**
   * The folder being dragged in the Folders tree, `{folderId, path, name}`, or
   * null. Held here because a drop target cannot read `dataTransfer` data
   * before the drop, the same reason `dragCopies` is held.
   */
  const dragFolder = shallowRef(null);
  /**
   * A folder move the tree or its menu asked for: `{source, destination, plan,
   * at}`. `destination` and `plan` are null for *Move folder to…*, which opens
   * the dialog on the pick step; a drop that needs confirming carries both.
   * `ModelShelf` owns the dialog, as it owns the file move's.
   */
  const folderMoveRequest = shallowRef(null);
  let folderMoveAsks = 0;
  /**
   * A folder removal that needs the dialog (#2207): `{source, plan, remaining,
   * at}`, the plan being the dry run already read and `remaining` how many
   * picked folders wait behind this one. An empty folder never gets here; it
   * goes at once. `ModelShelf` owns the dialog.
   */
  const folderRemoveRequest = shallowRef(null);
  let folderRemoveAsks = 0;
  /** Answers the open request's promise: true once its folder is removed. */
  let folderRemoveSettle = null;

  /**
   * The selection's copies that can move. In a folder view, only the copy in
   * the open folder: that is the file the reader is looking at.
   *
   * @param {Map<number, Object>|null} foldersById - for the locked folders.
   */
  function movableSelection(foldersById = null) {
    return movableCopies(
      selectedRows.value,
      foldersById,
      place.value === "folder" ? folderScope.value : null,
    );
  }

  /**
   * `Ctrl X`: hold the selection's movable copies for a paste.
   *
   * @param {Map<number, Object>|null} foldersById
   * @returns {boolean} whether anything was cut.
   */
  function cutSelection(foldersById = null) {
    const copies = movableSelection(foldersById);
    if (!copies.items.length) {
      cutCopies.value = null;
      return false;
    }
    const ids = new Set();
    for (const row of selectedRows.value) {
      ids.add(row.id);
      for (const id of row.memberIds ?? []) ids.add(id);
    }
    cutCopies.value = { ...copies, ids };
    return true;
  }

  function clearCut() {
    cutCopies.value = null;
  }

  /**
   * The cut as it stands now: only the copies still `present` at the key they
   * were cut at, on a model that was cut. A copy moved or deleted since drops
   * out, and so does a different file that has since taken its path.
   *
   * @returns {{items: Array, totalBytes: number,
   *   bytesByFolderId: Map<number, number>}|null}
   */
  function liveCut() {
    const cut = cutCopies.value;
    if (!cut) return null;
    const key = (loc) => `${Number(loc.folder_id)}\u0000${loc.relpath}`;
    const wanted = new Set(cut.items.map(key));
    const items = [];
    const bytesByFolderId = new Map();
    let totalBytes = 0;
    for (const row of rows.value) {
      if (!cut.ids.has(row.id)) continue;
      for (const loc of row.locations ?? []) {
        if (loc?.state !== "present" || !wanted.delete(key(loc))) continue;
        const bytes = Number(row.file_size) || 0;
        const folderId = Number(loc.folder_id);
        items.push({ folder_id: loc.folder_id, relpath: loc.relpath });
        bytesByFolderId.set(folderId, (bytesByFolderId.get(folderId) || 0) + bytes);
        totalBytes += bytes;
      }
    }
    return { items, totalBytes, bytesByFolderId };
  }

  /** Whether a model's row draws as cut. */
  function isCut(id) {
    return cutCopies.value?.ids.has(id) ?? false;
  }

  /**
   * @param {Object} copies - from {@link movableCopies}.
   * @param {{folderId: number, path: string}} destination
   * @param {boolean} [fromCut] - a paste: the cut is spent once it starts.
   */
  function requestMove(copies, destination, fromCut = false) {
    moveRequest.value = { copies, destination, fromCut, at: (moveAsks += 1) };
  }

  /**
   * Paste the cut into a folder: a move to it, as a drop asks for. One rule
   * for every way in - `Ctrl V` and *Paste* in the row menu (the open folder),
   * and *Paste here* or `Ctrl V` on a folder row - so each refuses the same
   * way: a locked folder, a cut that has since moved or gone, and a folder
   * every cut file is already in.
   *
   * @param {{folderId: number, path?: string, locked?: boolean}} destination
   * @returns {boolean} whether the dialog was asked for.
   */
  function pasteCut(destination) {
    const notices = useNoticeStore();
    if (destination.locked) {
      notices.push({
        level: "info",
        text: "That folder is locked, so nothing can be moved into it.",
      });
      return false;
    }
    const copies = liveCut();
    if (!copies?.items.length) {
      clearCut();
      notices.push({
        level: "info",
        text: "What you cut has moved or gone since, so there is nothing to paste.",
      });
      return false;
    }
    const target = {
      folderId: Number(destination.folderId),
      path: destination.path ?? "",
    };
    if (allAlreadyIn(copies.items, target)) {
      notices.push({
        level: "info",
        text: "What you cut is already in that folder.",
      });
      return false;
    }
    requestMove(copies, target, true);
    return true;
  }

  /**
   * @param {{folderId: number, path: string, name: string}} source
   * @param {{folderId: number, path: string}|null} [destination]
   * @param {Object|null} [plan] - the dry run's facts, when already read.
   */
  function requestFolderMove(source, destination = null, plan = null) {
    folderMoveRequest.value = {
      source,
      destination,
      plan,
      at: (folderMoveAsks += 1),
    };
  }

  /**
   * @param {{folderId: number, path: string, name: string}} source
   * @param {Object} plan - the removal's dry run.
   * @param {{remaining?: number}} [options]
   * @returns {Promise<boolean>} true once the dialog removed the folder, false
   *   when it closed without (or was replaced or reset before it did).
   */
  function requestFolderRemove(source, plan, { remaining = 0 } = {}) {
    settleFolderRemove(false);
    return new Promise((resolve) => {
      folderRemoveSettle = resolve;
      folderRemoveRequest.value = {
        source,
        plan,
        remaining,
        at: (folderRemoveAsks += 1),
      };
    });
  }

  /** The removal dialog closed: `removed` is whether its folder went. */
  function settleFolderRemove(removed) {
    const settle = folderRemoveSettle;
    folderRemoveSettle = null;
    settle?.(Boolean(removed));
  }

  /** True once the sets are read, so "in no set" is an answer, not a guess. */
  const setsKnown = computed(() => setsLoaded.value && !setsError.value);

  /**
   * Every set each model is in: model id → `[{key, name, hidden}]`.
   *
   * Built from the whole payload, not from what `Show` leaves on the grid,
   * because the list's Sets column, *In no set yet* and the rail's *In sets*
   * are facts about the model rather than about a checkbox. One of the
   * owner's own sets counts even while hidden in this library: hiding is a
   * view choice, and a model in a hidden set of theirs is not "in no set
   * yet". An evidence card the owner hid is not a set here, nor is a
   * combination one of their own sets already covers (that set stands for it).
   */
  const setMembership = computed(() => {
    const byId = new Map();
    const add = (id, entry) => {
      if (id == null) return;
      const list = byId.get(id);
      if (!list) byId.set(id, [entry]);
      else if (!list.some((one) => one.key === entry.key)) list.push(entry);
    };
    const evidence = workflowSets.value.combinations.filter(
      (combination) =>
        !combination.covered_by?.length &&
        !isHiddenHere(headModel(combination)?.id),
    );
    for (const group of setGroups(evidence)) {
      if (hiddenSetKeys.value.has(group.key)) continue;
      const entry = { key: group.key, name: headName(group.head) };
      for (const model of group.models ?? []) add(model.id, entry);
    }
    for (const set of handMadeSets.value) {
      const key = `hand:${set.id}`;
      const entry = {
        key,
        name: handMadeName(set),
        hidden: hiddenSetKeys.value.has(key),
      };
      for (const member of set.members ?? []) {
        if (member.on_shelf) add(member.id, entry);
      }
    }
    return byId;
  });

  /** The cards the grid draws, by the membership above: the Sets place's count. */
  const setCardCount = computed(
    () =>
      new Set(
        [...setMembership.value.values()]
          .flat()
          .filter((entry) => !entry.hidden)
          .map((entry) => entry.key),
      ).size,
  );

  /** Added within {@link RECENT_DAYS}, by when a scan first saw the file. */
  function isRecentRow(row) {
    const at = Date.parse(row?.added_at ?? "");
    return Number.isFinite(at) && Date.now() - at <= RECENT_DAYS * 86400000;
  }

  /**
   * In the open folder: a copy directly in it, or anywhere under a locked one.
   * A relpath is stored with the host's separator, so it is read as POSIX.
   *
   * A model whose file is present somewhere counts only where it is present.
   * The copy a moved file left behind stays on record as `missing` (detection
   * proposes, it never deletes), and listing the model by that record put it
   * in a folder it had left. A model with no present copy still lists where
   * its copies were, so a missing or offline one is not lost from view.
   */
  function inFolderScope(row) {
    const scope = folderScope.value;
    if (scope == null) return true;
    const locations = row.locations ?? [];
    const present = locations.some((loc) => loc?.state === "present");
    return locations.some(
      (loc) =>
        (!present || loc?.state === "present") && inFolderScopeOf(loc, scope),
    );
  }

  /**
   * The open place's own narrowing, per file. Favourites is not here: a run is
   * a favourite by its cover, so `visibleRows` asks it of the folded row.
   * *In no set yet* lists nothing until the sets are read, rather than
   * calling every model loose.
   */
  function inPlace(row) {
    if (place.value === "recent") return isRecentRow(row);
    if (place.value === "loose") {
      return setsKnown.value && !setMembership.value.has(row.id);
    }
    return true;
  }

  /** Is this row in the sidebar's view: place and folder. */
  function inSidebarView(row) {
    return inFolderScope(row) && inPlace(row);
  }

  /** Rows matching `keep`, folded as the list folds them. */
  function scopedCount(keep = () => true) {
    return collapseStacks(offeredRows.value.filter((row) => keep(row)));
  }

  /**
   * The sidebar's place counts, over the whole shelf: a folder is a place of
   * its own now, not a scope over the others. Sets counts the cards. `loose`
   * is null until the sets are read.
   */
  const placeCounts = computed(() => {
    const all = scopedCount();
    return {
      sets: setCardCount.value,
      all: all.length,
      favourites: all.filter(isFavouriteRow).length,
      recent: scopedCount(isRecentRow).length,
      loose: setsKnown.value
        ? scopedCount((row) => !setMembership.value.has(row.id)).length
        : null,
    };
  });

  /** Moving through the sidebar starts a new look: nothing stays selected. */
  function clearEverySelection() {
    clearSelection();
    clearSetSelection();
    clearMissingSelection();
  }

  /**
   * Open a place. Sets takes the grid; every other place takes the list under
   * its own remembered grouping. A place clears the open folder, as the
   * sidebar lights one row at a time: picking All models is how a folder is
   * left.
   *
   * @param {string} next - one of {@link SHELF_PLACES}, bar `folder`, which
   *   {@link setFolderScope} opens.
   */
  function setPlace(next) {
    if (!SHELF_PLACES.includes(next) || next === "folder") return;
    place.value = next;
    folderScope.value = null;
    clearEverySelection();
    const axis = next === "sets" ? GRID_GROUP_BY : view.listGroupBy;
    if (view.groupBy !== axis) setView({ groupBy: axis });
  }

  /**
   * Open one folder of the Folders tree, or leave it for All models with null.
   *
   * @param {{folderId: number, path?: string, locked?: boolean}|null} scope
   */
  function setFolderScope(scope) {
    if (scope == null) {
      if (place.value === "folder") setPlace("all");
      return;
    }
    const next = {
      folderId: Number(scope.folderId),
      path: scope.path ?? "",
      locked: Boolean(scope.locked),
    };
    const open = folderScope.value;
    if (
      place.value === "folder" &&
      open?.folderId === next.folderId &&
      open?.path === next.path
    ) {
      return;
    }
    place.value = "folder";
    folderScope.value = next;
    clearEverySelection();
    if (view.groupBy !== view.listGroupBy) setView({ groupBy: view.listGroupBy });
  }

  // ── Selection and the verbs (F3) ────────────────────────────────────────

  /**
   * The models the verbs will act on, by hub `model.id`.
   *
   * By MODEL, not by rendered row. Under the feature axis one model can be
   * drawn under two headers, and the verbs write the model: a per-row selection
   * would let the same model be "half selected" and would ask the reader to
   * understand a distinction the data does not have.
   *
   * Not persisted, and dropped by a session reset with the rows: a selection is
   * a gesture made against a list that is on screen, not a preference.
   */
  const selectedIds = ref(new Set());

  /**
   * A shelf verb asked for from outside the shelf's own bar, as `{verb,
   * args}`. The Models rail asks (its Rename pencil); `ModelShelf.vue` owns every
   * confirmation and runs it against the selection, as it does for its bar.
   */
  const verbRequest = shallowRef(null);

  function requestVerb(verb, ...args) {
    verbRequest.value = { verb, args };
  }

  /**
   * The selected models as rows, in the order the list draws them.
   *
   * Derived from `screenRows` and NOT from `rows`, which is load-bearing: a
   * verb may only ever act on something the reader can see. Narrowing the
   * `Show` selection therefore drops rows out of the selection, and an
   * unclassified file has to have its box ticked before it can be corrected at
   * all. With no undo behind any of this, "you cannot act on what is off
   * screen" is the safer half of the trade.
   *
   * **`screenRows` and not `visibleRows`, because the shelf has two screens.**
   * On the set grid the row list is not drawn at all, so reading it there would
   * arm the bar over models that screen shows nowhere - a selection carried in
   * from the list, or a model in no set, with Delete live over a
   * grid that cannot show the reader what it would take. It cuts the other way
   * too: a combination is drawn WHOLE, so a tray lists files the row list is
   * hiding, and those are on screen and must be actionable. Switching axis moves
   * the selection between the two answers, which is the invariant holding rather
   * than bending.
   */
  /**
   * A run counts as one row while the whole of it is selected; the moment part
   * of it is, the parts count for themselves. `visibleRows` holds one row per
   * stack, so a member picked out of an expanded strip is not in it and has to
   * be contributed from `members` - otherwise selecting a step gives the bar an
   * empty selection and every verb a phantom to gate on.
   */
  const selectedRows = computed(() => {
    const chosen = selectedIds.value;
    const out = [];
    for (const row of screenRows.value) {
      if (!row.members || row.members.length < 2) {
        if (chosen.has(row.id)) out.push(row);
        continue;
      }
      if (row.memberIds.every((id) => chosen.has(id))) {
        out.push(row);
        continue;
      }
      // Part of a run: the members stand on their own, cover included. A verb
      // then writes the files that are actually ticked rather than the run
      // they happen to belong to, which is the whole point of being able to
      // pick one out of the strip.
      for (const member of row.members) {
        if (chosen.has(member.id)) out.push(member);
      }
    }
    return out;
  });

  /**
   * Every selected model, stack members included.
   *
   * `selectedRows` is one row per *shown* row, so a collapsed stack appears
   * once - right for counting and for what the bar says, wrong for what a verb
   * writes. A verb must act on the whole run or a Forget would destroy a run's
   * cover and leave its five steps on the shelf, which is precisely the partial
   * state `services/stack_membership` exists to forbid.
   *
   * A member picked out of an expanded strip is its own row and carries no
   * `memberIds`, so it expands to itself. That is the deliberate exception: the
   * reader opened the run and pointed at one file inside it, which is a
   * different gesture from selecting the run.
   */
  const selectedModelIds = computed(() =>
    selectedRows.value.flatMap((row) => row.memberIds ?? [row.id]),
  );

  /**
   * The selected models as rows, a ticked stack expanded into its members.
   *
   * {@link selectedModelIds} for a verb that needs more than the id: Assign
   * addresses each model by its own `sha256` and unions its own `attachments`,
   * and a stack row carries only the cover's.
   */
  const selectedModels = computed(() =>
    selectedRows.value.flatMap((row) => row.members ?? [row]),
  );

  /**
   * What a favourite verb or H acts on: one group per kind. The named sets (a
   * hand-made or missing-base card selected, or one the caller holds from the
   * grid) and the selected models by hash - a run by its cover, which is the
   * row the selection holds. Unhashed models have no key and are left out, and
   * a kind with nothing keyed is dropped, so `[]` means nothing to favourite.
   *
   * @param {Array<string>} [cardKeys] - evidence cards the grid says are picked.
   * @returns {Array<{kind: "set"|"model", keys: Array<string>}>}
   */
  function favouriteTargets(cardKeys = []) {
    const sets = [
      ...new Set([
        ...selectedSets.value.map((set) => `hand:${set.id}`),
        ...selectedMissingKeys.value,
        ...cardKeys,
      ]),
    ];
    const models = [
      ...new Set(selectedRows.value.map((row) => row.sha256).filter(Boolean)),
    ];
    return [
      { kind: "set", keys: sets },
      { kind: "model", keys: models },
    ].filter((group) => group.keys.length);
  }

  /** True when there is something keyed and every one is already a favourite. */
  function allFavouriteTargets(targets) {
    const groups = [targets].flat();
    return (
      groups.length > 0 &&
      groups.every((group) => favouritesStore.allFavourite(group.kind, group.keys))
    );
  }

  /**
   * Favourite the targets, or unfavourite them when every one already is. One
   * group (`{kind, keys}`) or several; a mixed selection is decided as one.
   */
  function toggleFavourites(targets) {
    const groups = [targets].flat().filter((group) => group.keys.length);
    if (!groups.length) return Promise.resolve();
    const on = !allFavouriteTargets(groups);
    return Promise.all(
      groups.map((group) =>
        favouritesStore.setFavourite(group.kind, group.keys, on),
      ),
    );
  }

  /**
   * The model a Shift-range measures from: the last one picked deliberately.
   *
   * Held apart from the selection itself, exactly as `lastSelectedImageId` is
   * in `useMultiSelect`: a range replaces the selection, so the anchor cannot
   * be recovered from what is selected afterwards.
   */
  const anchorId = ref(null);
  // A set-grid head occurs once as a card and once in its open tray. Its model
  // id alone cannot say which occurrence established a range anchor.
  const anchorOccurrence = ref(null);

  function isSelected(id) {
    return selectedIds.value.has(id);
  }

  /**
   * Add or remove one model, and make it the anchor.
   *
   * A new Set rather than a mutation: Vue does not track `Set.add`, so the
   * bar's count and every row's mark would go stale until something else
   * happened to re-render.
   */
  function toggleSelected(id) {
    const next = new Set(selectedIds.value);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    selectedIds.value = next;
    anchorId.value = id;
    anchorOccurrence.value = id;
  }

  /**
   * Select from a click, the way a file manager does.
   *
   * The same three gestures `ImageGrid.handleImageCardClick` already teaches,
   * and deliberately the same rules rather than a shelf dialect: a plain click
   * REPLACES the selection with the row clicked, Ctrl/Cmd+click toggles one
   * without disturbing the rest, and Shift+click takes the contiguous run from
   * the anchor to the row clicked and replaces the selection with it (it does
   * not merge, which is what makes a mis-aimed range one click to correct).
   *
   * @param {number} id - the model clicked.
   * @param {Object} [modifiers] - `ctrl` and `shift` off the event.
   * @param {Array<number>} [order] - model ids in the order the list DRAWS
   *   them, which is the caller's business: banding re-orders groups, so the
   *   store's own `groups` order is not what the reader sees. Omitted, a range
   *   falls back to selecting the one row, which is what a range with nothing
   *   to measure against means.
   */
  /**
   * Every model one clicked row stands for.
   *
   * A collapsed stack stands for its whole run, and stacks are **atomic** here
   * exactly as they are for pictures: `services/stack_membership` applies a
   * grouping mutation to every member "so state can never go partial". Selecting
   * the cover alone would let Move take one step of six and leave the rest, and
   * Forget destroy a run's cover while its steps stayed on the shelf.
   *
   * A **member** of an expanded strip stands for itself: it is not in
   * `visibleRows`, so the lookup misses and the id comes back alone. That is
   * the intent rather than a gap - opening a run and pointing at one file
   * inside it is how that file is taken out of the run, or made its cover.
   *
   * **A card on the set grid is the same gesture**, reached differently: that
   * card names the one file a recipe recorded, `setGridRows` does not fold runs,
   * so the lookup finds a row standing for itself and the id comes back alone.
   * Folding them was tried and is wrong here - it lit up every other card built
   * on the same run and pointed a verb at sets the reader was not looking at.
   */
  function modelsBehind(id) {
    const row = screenRows.value.find((candidate) => candidate.id === id);
    return row?.memberIds?.length ? row.memberIds : [id];
  }

  function selectFromClick(
    id,
    { ctrl = false, shift = false } = {},
    order,
    occurrence = id,
  ) {
    const behind = modelsBehind(id);
    if (ctrl) {
      // Toggled as a unit: a run is in the selection or it is not.
      const next = new Set(selectedIds.value);
      const present = behind.every((member) => next.has(member));
      for (const member of behind) {
        if (present) next.delete(member);
        else next.add(member);
      }
      selectedIds.value = next;
      anchorId.value = id;
      anchorOccurrence.value = occurrence;
      return;
    }
    // A plain click or a range REPLACES the selection, selected sets included;
    // only Ctrl adds a model beside them.
    clearSetSelection();
    clearMissingSelection();
    const sequence = Array.isArray(order) ? order : [];
    const idOf = (item) => (typeof item === "object" ? item.id : item);
    const occurrenceOf = (item) =>
      typeof item === "object" ? item.occurrence : item;
    const from = sequence.findIndex(
      (item) => occurrenceOf(item) === anchorOccurrence.value,
    );
    const to = sequence.findIndex((item) => occurrenceOf(item) === occurrence);
    if (shift && from >= 0 && to >= 0) {
      const [start, end] = from <= to ? [from, to] : [to, from];
      // An OPEN run is in the sequence member by member, so its cover must
      // stand for itself inside a range or the range reaches past the row the
      // reader aimed at: ending on a run's second file would otherwise pull in
      // its third, through the cover. A CLOSED run has only its cover in the
      // sequence and still expands to the whole thing, which is what makes a
      // range over collapsed rows take whole runs.
      const drawn = new Set(sequence.map(idOf));
      const withinRange = (rowId) => {
        const behind = modelsBehind(rowId);
        return behind.length > 1 &&
          behind.some((m) => m !== rowId && drawn.has(m))
          ? [rowId]
          : behind;
      };
      // The anchor stays where it was: dragging a range out and back with
      // repeated Shift+clicks has to measure from the same end each time.
      selectedIds.value = new Set(
        sequence
          .slice(start, end + 1)
          .map(idOf)
          .flatMap(withinRange),
      );
      return;
    }
    selectedIds.value = new Set(behind);
    anchorId.value = id;
    anchorOccurrence.value = occurrence;
  }

  /**
   * Select everything the screen shows: every model, ungrouped duplicates and
   * all, and on the set grid every set of the owner's as well.
   *
   * Two screens, two answers to "shown", one expression: `screenRows` is the
   * list the reader is looking at, runs taken whole either way. On the set grid
   * that differs from the row list in both directions - it leaves out a model no
   * recipe names, and it takes in one the `Show` narrowing hides from the list
   * while a card still lists it.
   *
   * Select-all means all of it, so both kinds are taken and both pills come up
   * together - but only what is drawn: a hand-made set that its own hide takes
   * off the grid (with "Show them" off) must not be selected, or Delete would
   * take it off screen unasked. `Show` never narrows a hand-made set, so the
   * set's own hide is the only thing that does.
   */
  function selectVisible() {
    const drawn = screenRows.value;
    if (view.groupBy === GRID_GROUP_BY && handMadeGroups.value.length) {
      selectedSetIds.value = new Set(
        handMadeGroups.value.map((group) => group.set.id),
      );
      setAnchor.value = handMadeGroups.value[0].set.id;
    }
    if (view.groupBy === GRID_GROUP_BY && missingSetKeys.value.length) {
      selectedMissingKeys.value = new Set(missingSetKeys.value);
      missingAnchor = missingSetKeys.value[0];
    }
    // **With nothing drawn the selection is left alone, and this is where that
    // is decided.** It used to be a guard at one caller, reading `visibleRows`;
    // on the set grid that is the wrong list, so the key said "select" and
    // silently replaced a selection the reader still held with an empty one -
    // no undo, and (the bar being gated on `selectedRows`) nothing on screen to
    // do it deliberately. The other caller, the pill's *Select all shown*, never
    // had the guard at all. One refusal here answers for both.
    selectRows(drawn);
  }

  /**
   * Select exactly these rows, a stack's members with it, in place of the
   * selection. Nothing to select leaves the selection alone.
   *
   * @param {Array<Object>} drawn - rows as the list draws them.
   */
  function selectRows(drawn) {
    if (!drawn.length) return;
    selectedIds.value = new Set(
      drawn.flatMap((row) => row.memberIds ?? [row.id]),
    );
    anchorId.value = drawn[0].id;
    anchorOccurrence.value = anchorId.value;
  }

  function clearSelection() {
    if (selectedIds.value.size) selectedIds.value = new Set();
    anchorId.value = null;
    anchorOccurrence.value = null;
  }

  // Sets are selected on the set grid only; leaving it must not leave a
  // selection behind that Delete could act on unseen.
  watch(
    () => view.groupBy,
    (axis) => {
      if (axis !== GRID_GROUP_BY) {
        clearSetSelection();
        clearMissingSelection();
      }
    },
  );

  /**
   * Drop ids the shelf no longer holds.
   *
   * Run after every fetch. Without it a forgotten model stays in the selection
   * for the life of the tab, so the bar counts rows that are not on screen and
   * the next verb posts an id the server has to refuse.
   */
  function pruneSelection() {
    if (!selectedIds.value.size) return;
    const known = new Set(rows.value.map((row) => row.id));
    const kept = [...selectedIds.value].filter((id) => known.has(id));
    if (kept.length !== selectedIds.value.size) {
      selectedIds.value = new Set(kept);
    }
  }

  /**
   * Write curated columns onto the selection, then say what happened.
   *
   * The caller owns the confirmation: a bulk base-model overwrite is one of the
   * shelf's two prompts and this is not the layer that knows the selection was
   * made deliberately.
   *
   * @param {Object} changes - any of `display_name`, `base_model`, `kind`,
   *   `file_kind`. Only the keys present are sent.
   * @returns {Promise<boolean>} true when the write landed.
   */
  async function editSelected(changes) {
    return editModelIds(selectedModelIds.value, changes);
  }

  /**
   * The same write, against ids the caller names rather than the selection.
   *
   * The row's inline rename needs it: naming a model is a gesture on ONE row
   * and must not disturb, or depend on, whatever is selected elsewhere.
   *
   * @param {number[]} ids - model ids. A stack cover passes its members.
   * @param {Object} changes - as {@link editSelected}.
   * @param {Object} [receipt] - the success notice's `text` and `action`, for
   *   a caller that can say more than which columns it wrote.
   * @returns {Promise<boolean>} true when the write landed.
   */
  async function editModelIds(ids, changes, receipt = null) {
    const notices = useNoticeStore();
    if (!ids.length) return false;
    try {
      const body = await editModels(ids, changes);
      // A base model the server had never seen is a completion target the
      // moment it is stored, so the list it came from is now one entry short.
      if ("base_model" in changes) invalidateBaseModelCompletions();
      await fetchRows();
      notices.push({
        level: "success",
        text: editReceipt(body?.updated?.length ?? ids.length, changes),
        ...receipt,
      });
      return true;
    } catch (err) {
      notices.push({
        level: "error",
        text: errorDetail(err) || "Could not write that change.",
      });
      return false;
    }
  }

  /**
   * Forget the selection, then say what was forgotten and what was kept.
   *
   * The refusals are the interesting half of the receipt: the server gates on
   * each row's state, so "3 forgotten, 2 still on disk" is the normal outcome
   * of a selection made a minute ago, not an error.
   *
   * @returns {Promise<boolean>} true when the call was made at all.
   */
  async function forgetSelected() {
    const notices = useNoticeStore();
    const ids = selectedModelIds.value;
    if (!ids.length) return false;
    try {
      const body = await forgetModels(ids);
      clearSelection();
      await fetchRows();
      const refused = body?.refused ?? [];
      const gone = body?.forgotten?.length ?? 0;
      // The refusal reasons are different news and must not be conflated:
      // `still_has_a_copy` means the file turned up, `no_such_model` means the
      // row was already gone (another tab forgot it, or this list is stale),
      // `is_a_builtin_engine` means it is ours and the owner has nothing to do.
      // Anything the server may add later counts as "kept", which is the
      // conservative reading - not forgotten, and possibly still there.
      const count = (reason) =>
        refused.filter((r) => r.reason === reason).length;
      const vanished = count("no_such_model");
      const engines = count("is_a_builtin_engine");
      const kept = refused.length - vanished - engines;
      notices.push({
        level: gone ? "success" : "info",
        text: forgetReceipt(gone, kept, vanished, engines),
      });
      return true;
    } catch (err) {
      notices.push({
        level: "error",
        text: errorDetail(err) || "Could not forget those models.",
      });
      return false;
    }
  }

  /** True while a Civitai lookup is in flight; the verb waits for it. */
  const lookupBusy = ref(false);

  /**
   * Ask Civitai for the base models of *ids*, then say what it filled.
   *
   * The caller owns the confirmation: this is the one shelf call that leaves
   * the machine, and the prompt is what says so.
   *
   * @param {number[]} ids - the eligible models (`lookupEligible`).
   * @returns {Promise<boolean>} true when the call was made at all.
   */
  async function lookupBaseModels(ids) {
    const notices = useNoticeStore();
    // One at a time: a second press would queue up to 100 more requests.
    if (!ids.length || lookupBusy.value) return false;
    lookupBusy.value = true;
    notices.push({
      level: "info",
      text: `Looking up ${ids.length === 1 ? "1 base model" : `${ids.length} base models`} on Civitai…`,
    });
    try {
      const body = await lookupBaseModelsOnline(ids);
      if (body?.filled?.length) invalidateBaseModelCompletions();
      await fetchRows();
      notices.push({
        level: body?.not_asked?.length
          ? "warning"
          : body?.filled?.length
            ? "success"
            : "info",
        text: lookupReceipt(body),
      });
      return true;
    } catch (err) {
      notices.push({
        level: "error",
        text: errorDetail(err) || "Could not look those base models up.",
      });
      return false;
    } finally {
      lookupBusy.value = false;
    }
  }

  /**
   * Delete the selection from disk, then say what went and what did not.
   *
   * The shelf's only destructive verb. The confirmation is the view's - this
   * runs after it - and both of the things that decide what is destroyed come
   * from the gesture rather than from anything this store remembers: `permanent`
   * from the press's own Shift, and `ids` from the list the prompt counted, so
   * the reader can never agree to one number and have another one deleted.
   *
   * What the trash did not take is offered again as a permanent delete, after
   * the receipt of the rest.
   *
   * @param {Object} [options]
   * @param {boolean} [options.permanent=false] - Shift+Delete: unlink rather
   *   than trash.
   * @param {number[]} [options.ids] - the models to delete. Defaults to the
   *   whole selection, stacks expanded; the view narrows it to the subset the
   *   route will accept.
   * @returns {Promise<boolean>} true when the call was made at all.
   */
  async function deleteSelected({ permanent = false, ids } = {}) {
    const notices = useNoticeStore();
    const targets = ids?.length ? ids : selectedModelIds.value;
    if (!targets.length) return false;
    let body;
    try {
      body = await deleteModels(targets, { permanent });
      clearSelection();
      await fetchRows();
    } catch (err) {
      notices.push({
        level: "error",
        text: errorDetail(err) || "Could not delete those models.",
      });
      return false;
    }
    const gone = body?.deleted?.length ?? 0;
    const { noTrash, others } = splitTrashRefusals(body?.refused);
    // The server's word for its own trash, because the server is the machine
    // the files were on. `trashName()` is the browser's guess and stands in
    // only for an older backend.
    const trash = body?.trash_name || trashName();
    if (gone || others.length || !noTrash.length) {
      const text = deleteReceipt(
        gone,
        others,
        Boolean(body?.permanent),
        trash,
        body?.files_removed ?? 0,
      );
      const token = body?.undo_token;
      if (!token) {
        notices.push({ level: gone ? "success" : "info", text });
      } else {
        // A trash delete: Undo takes the files back out of the trash, and Redo
        // deletes what came back, which kept its ids.
        let restored = [];
        useOperationStore().showLocalReceipt({
          summary: text,
          icon: "mdi-trash-can-outline",
          undo: async () => {
            restored = await undoDelete(token);
            return restored.length > 0;
          },
          redo: () => deleteSelected({ ids: restored }),
        });
      }
    }
    if (
      noTrash.length &&
      (await confirmPermanentDelete({
        what: namedOrCounted(noTrash),
        count: noTrash.length,
        label:
          noTrash.length === 1 ? "model and its file" : "models and their files",
        trash,
      }))
    ) {
      return deleteSelected({ permanent: true, ids: noTrash });
    }
    return true;
  }

  /** `"Workhorse"` for one model on the shelf, else `3 models`. */
  function namedOrCounted(ids) {
    const row =
      ids.length === 1 && rows.value.find((candidate) => candidate.id === ids[0]);
    return row ? `"${modelName(row).text}"` : modelCount(ids.length);
  }

  /**
   * Undo a trash delete, re-read the shelf, and say what stayed deleted.
   *
   * @param {string} token - the delete's `undo_token`.
   * @returns {Promise<number[]>} the ids that came back.
   */
  async function undoDelete(token) {
    const notices = useNoticeStore();
    try {
      const body = await undoDeleteModels(token);
      await fetchRows();
      const kept = body?.refused?.length ?? 0;
      const partly = body?.partly_restored?.length ?? 0;
      if (partly) {
        notices.push({
          level: "info",
          text: `${modelCount(partly)} came back without some of ${partly === 1 ? "its" : "their"} copies; the shelf shows those as missing after its next scan.`,
        });
      }
      if (kept) {
        notices.push({
          level: body?.restored?.length ? "info" : "error",
          text: `${modelCount(kept)} could not be put back: ${kept === 1 ? "its files are" : "their files are"} no longer in the ${trashName()}, or something is in their place.`,
        });
      }
      return body?.restored ?? [];
    } catch (err) {
      notices.push({
        level: "error",
        text: errorDetail(err) || "That delete could not be undone.",
      });
      return [];
    }
  }

  /**
   * Keep one copy of a model and remove the rest, then say what survived.
   *
   * The keeper comes from the gesture - the dialog's own radio - and is passed
   * straight through, so what the reader chose is what is kept. The model is NOT
   * removed from the shelf and the removed copy's row is not dropped either, so
   * the list is re-read rather than the row taken out of it: the row is still
   * there, with one fewer copy.
   *
   * @param {Array<{model_id: number, folder_id: number, relpath: string}>} keep -
   *   one entry per model: the copy that stays.
   * @param {Object} [options]
   * @param {boolean} [options.permanent=false] - unlink rather than trash.
   * @returns {Promise<boolean>} true when the call was made at all.
   */
  async function mergeCopies(keep, { permanent = false } = {}) {
    const notices = useNoticeStore();
    if (!keep?.length) return false;
    let body;
    try {
      body = await mergeModelCopies(keep, { permanent });
      await fetchRows();
    } catch (err) {
      notices.push({
        level: "error",
        text: errorDetail(err) || "Could not remove those copies.",
      });
      return false;
    }
    const gone = body?.merged?.length ?? 0;
    const { noTrash, others } = splitTrashRefusals(body?.refused);
    const trash = body?.trash_name || trashName();
    if (gone || others.length || !noTrash.length) {
      notices.push({
        level: gone ? "success" : "info",
        text: mergeReceipt(
          gone,
          others,
          Boolean(body?.permanent),
          trash,
          body?.files_removed ?? 0,
        ),
      });
    }
    const again = keep.filter((copy) => noTrash.includes(copy.model_id));
    if (
      again.length &&
      (await confirmPermanentDelete({
        what: `the spare copies of ${namedOrCounted(noTrash)}`,
        count: again.length,
        many: true,
        label:
          again.length === 1 ? "model's spare copies" : "models' spare copies",
        stays: "The copy you chose to keep stays.",
        trash,
      }))
    ) {
      return mergeCopies(again, { permanent: true });
    }
    return true;
  }

  /**
   * Attach or detach one character/set across the selected adapters.
   *
   * `PUT /adapters/{sha256}/attachments` REPLACES one adapter's whole set, so
   * this is N calls with the union computed here - never one call, and never a
   * blind write of just the new entity, which would silently detach every other
   * character already using the model.
   *
   * The rows are re-read from `selectedModels` rather than trusted from the
   * payload: the picker emits ids it was handed, and between the menu opening
   * and the click landing the selection may have moved. Anything no longer
   * selected, or without a hash to address, is dropped rather than written.
   *
   * No confirmation, deliberately, though the shelf has no undo: an assignment
   * is fully reconstructable from what is on screen, so the prompt would cost a
   * click on every use and prevent nothing. The receipt is the record.
   *
   * @param {Object} payload - as emitted by `AddToEntityControl`.
   * @param {string} payload.entityType - `character` or `set`.
   * @param {number} payload.entityId
   * @param {string} [payload.entityName] - for the receipt.
   * @param {Array<string|number>} payload.subjectIds - hub `model.id` values.
   * @param {boolean} [payload.attach=true] - false detaches.
   * @returns {Promise<boolean>} true when at least one write landed.
   */
  async function setAttachment({
    entityType,
    entityId,
    entityName = "",
    subjectIds = [],
    attach = true,
  }) {
    const notices = useNoticeStore();
    const wanted = new Set(subjectIds.map((id) => String(id)));
    // Off `selectedModels`, not `selectedRows`: a ticked stack is one row with
    // the cover's id and hash, and assigning it has to reach every member.
    const targets = selectedModels.value.filter(
      (row) => wanted.has(String(row.id)) && row.sha256,
    );
    if (!targets.length) return false;

    const results = await Promise.allSettled(
      targets.map((row) => {
        // Drop any existing entry for this entity first, so an attach cannot
        // duplicate one and a detach removes it however it was recorded.
        const rest = (row.attachments ?? []).filter(
          (att) =>
            !(att.entity_type === entityType && att.entity_id === entityId),
        );
        const next = attach
          ? [...rest, { entity_type: entityType, entity_id: entityId }]
          : rest;
        return setAdapterAttachments(row.sha256, next);
      }),
    );

    const failures = results.filter((r) => r.status === "rejected");
    const done = results.length - failures.length;
    if (failures.length) {
      // Logged as well as counted: the receipt says how many failed, and this
      // says why, which is the only place the reason survives.
      console.warn(
        `[modelShelf] ${failures.length} attachment write(s) failed:`,
        failures.map((f) => errorDetail(f.reason) || f.reason),
      );
    }
    await fetchRows();
    notices.push({
      level: done ? "success" : "error",
      text: assignReceipt(done, failures.length, entityName, attach),
    });
    return done > 0;
  }

  /**
   * Give every selected model the same icon.
   *
   * Addressed off `selectedModelIds`, never `selectedRows`: a fully-ticked
   * stack is ONE row whose `id` is the cover's, so iterating rows would mark
   * the cover and silently skip the other eleven versions. This is the same
   * expansion `clearIconsOnSelected` uses, and set and clear have to agree
   * about what a selection is.
   *
   * One upload per model rather than one bulk route: the icon store is
   * content-addressed, so identical bytes collapse to one file on disk however
   * many times they are posted, and this reuses the write path all three ways
   * of choosing an icon already share. Windowed rather than fired all at once,
   * for the socket reason above.
   *
   * The caller confirms a bulk set that would REPLACE existing marks; this
   * writes.
   *
   * @param {File|Blob} file
   * @returns {Promise<boolean>} true when at least one icon landed.
   */
  async function setIconOnSelected(file) {
    const notices = useNoticeStore();
    const ids = selectedModelIds.value;
    if (!ids.length || !file) return false;
    if (ids.length > MAX_MODELS_PER_ICON_SET) {
      notices.push({
        level: "error",
        text: `At most ${MAX_MODELS_PER_ICON_SET} models in one thumbnail set.`,
      });
      return false;
    }

    // Captured before the writes: `fetchRows()` below replaces the rows, and
    // the receipt names the model the reader pointed at.
    const only = ids.length === 1 ? selectedRows.value[0] : null;

    const failed = [];
    let done = 0;
    for (let i = 0; i < ids.length; i += ICON_SET_CONCURRENCY) {
      const batch = ids.slice(i, i + ICON_SET_CONCURRENCY);
      const results = await Promise.allSettled(
        batch.map((id) => setModelIcon(id, file)),
      );
      results.forEach((result, offset) => {
        if (result.status === "rejected") {
          failed.push([batch[offset], result.reason]);
        } else {
          done += 1;
        }
      });
    }

    if (failed.length) {
      // The ids as well as the reasons: the receipt can only say how many
      // failed, and without this there is nothing anywhere saying WHICH - and
      // the only recourse is otherwise to redo the whole selection.
      console.warn(
        `[modelShelf] ${failed.length} thumbnail write(s) failed:`,
        failed.map(([id, reason]) => `${id}: ${errorDetail(reason) || reason}`),
      );
    }
    await fetchRows();
    if (!done) {
      notices.push({
        level: "error",
        text: errorDetail(failed[0]?.[1]) || "Could not set that thumbnail.",
      });
      return false;
    }
    const notes = failed.length
      ? ` ${modelCount(failed.length)} could not be written.`
      : "";
    notices.push({
      level: failed.length ? "warning" : "success",
      // A row in the `needs-a-name` state has no name to say, by design - its
      // `text` is empty so the shelf can draw it as a field. The receipt still
      // has to name something the reader can recognise. Named only when the
      // selection was one model: which of a partly failed batch landed is not
      // known here.
      text: only
        ? `Set the thumbnail on ${only.name?.text || only.filename || "the model"}.${notes}`
        : `Set the thumbnail on ${modelCount(done)}.${notes}`,
    });
    return true;
  }

  /**
   * Clear the icon on the selection.
   *
   * The caller confirms a BULK clear: one row is reconstructable by setting it
   * again, and a selection is not - the same test the bulk base-model overwrite
   * falls on. The server reports which rows actually had one, so the receipt
   * says what changed rather than how many ids were sent.
   *
   * @returns {Promise<boolean>} true when the clear landed. False covers both
   *   "nothing was selected" and a failed request - the receipt says which,
   *   and no caller currently branches on the difference.
   */
  async function clearIconsOnSelected() {
    const notices = useNoticeStore();
    const ids = selectedModelIds.value;
    if (!ids.length) return false;
    try {
      const body = await clearModelIcons(ids);
      await fetchRows();
      const cleared = body?.cleared?.length ?? 0;
      notices.push({
        level: cleared ? "success" : "info",
        text: cleared
          ? `Cleared the thumbnail on ${modelCount(cleared)}.`
          : "None of those had a thumbnail.",
      });
      return true;
    } catch (err) {
      notices.push({
        level: "error",
        text: errorDetail(err) || "Could not clear those thumbnails.",
      });
      return false;
    }
  }

  /**
   * The server moved models in from the Downloads folder (`models_arrived`).
   *
   * Re-read with `markNew` only when the shelf has been read: the badge is a
   * diff against the last fetch, and against no fetch every row would be new.
   *
   * @param {number[]} [modelIds] - the `model.id`s that arrived.
   * @param {{fromDownloads?: boolean}} [options] - true when the Downloads
   *   intake moved them, so they keep their badge until the shelf is left.
   */
  function onModelsArrived(modelIds = [], { fromDownloads = false } = {}) {
    unseenArrivals.value = true;
    if (fromDownloads && modelIds.length) {
      arrivedIds.value = new Set([...arrivedIds.value, ...modelIds]);
    }
    if (loaded.value) fetchRows({ markNew: true });
    if (modelIds.length) announceReadyTemplates(modelIds);
  }

  /**
   * Read the templates, for the picker. A read that a newer one overtook, or
   * that a session reset outlived, is dropped.
   */
  async function loadWorkflowTemplates() {
    const startedAt = (templatesEpoch += 1);
    templatesLoading.value = true;
    templatesError.value = "";
    try {
      const body = await fetchWorkflowTemplates();
      if (startedAt !== templatesEpoch) return;
      workflowTemplates.value = body;
    } catch (err) {
      if (startedAt !== templatesEpoch) return;
      templatesError.value =
        errorDetail(err) || "The workflow templates could not be read.";
    } finally {
      if (startedAt === templatesEpoch) templatesLoading.value = false;
    }
  }

  /**
   * The notice that an arrival completed a template (#2001): one per template
   * row whose head just arrived, every file is on the shelf, no set covers it,
   * and one of its files is among *modelIds*. Its one button makes the set.
   * Sticky, as any notice with an action is; nothing is made without a press.
   */
  async function announceReadyTemplates(modelIds) {
    const arrived = new Set(modelIds);
    // Its own read, outside the picker's epoch: taking a number from it would
    // drop a picker read already on the wire and leave the picker loading.
    const epochAtStart = templatesEpoch;
    let body;
    try {
      body = await fetchWorkflowTemplates();
    } catch (err) {
      console.warn("[ModelShelf] could not check arrivals against templates", {
        modelIds,
        err,
      });
      return;
    }
    // Fresher than what the picker holds, unless a picker read is out (it
    // brings its own) or a session reset came in between.
    if (epochAtStart === templatesEpoch && !templatesLoading.value) {
      workflowTemplates.value = body;
    }
    const notices = useNoticeStore();
    for (const row of body.rows) {
      const variant = row.variants?.[0];
      if (!variant?.new) continue;
      if (!variant.files.some((file) => arrived.has(file.model_id))) continue;
      const count = variant.files.length;
      notices.push({
        level: "info",
        key: `template-ready:${row.key}`,
        text: `All ${count} ${count === 1 ? "file" : "files"} for ${templateName(variant)} are here.`,
        action: {
          label: "Make workflow set",
          handler: () => {
            makeAnnouncedTemplate(variant);
          },
        },
      });
    }
  }

  /**
   * The notice's button, which can be pressed long after the notice was
   * raised: read the template again first, and open the set a press in the
   * meantime made rather than make a second one.
   */
  async function makeAnnouncedTemplate(variant) {
    await loadWorkflowTemplates();
    // Unchecked is not "not covered": making it anyway is the second set the
    // re-read is here to prevent.
    if (templatesError.value) {
      useNoticeStore().push({
        level: "error",
        text: `Could not check whether ${templateName(variant)} is already in a set. Try again from New workflow set.`,
      });
      return null;
    }
    const now = workflowTemplates.value.rows
      .flatMap((row) => row.variants)
      .find((candidate) => candidate.name === variant.name);
    // Gone from the list since the notice: what it saved is no basis for a set.
    if (!now) {
      useNoticeStore().push({
        level: "error",
        text: `${templateName(variant)} is no longer in the template list. Try again from New workflow set.`,
      });
      return null;
    }
    const covered = now.covered_by;
    if (covered) {
      if (openSetKey.value !== `hand:${covered.id}`) {
        toggleSet(`hand:${covered.id}`);
      }
      useNoticeStore().push({
        level: "info",
        text: `${templateName(variant)} is already in ${covered.name || "a set"}.`,
      });
      return null;
    }
    // A file forgotten since the notice: its "all here" no longer holds.
    if (!now.complete) {
      useNoticeStore().push({
        level: "error",
        text: `Not every file for ${templateName(variant)} is on the shelf any more. Try again from New workflow set.`,
      });
      return null;
    }
    return createSetFromTemplate(now);
  }

  /**
   * Make a set from a template: its files the shelf has, each in the slot the
   * server worked out, named after the model and remembering the template so
   * it covers it from now on. Undo is the create's own (the set delete).
   *
   * @param {Object} variant - one `GET /models/workflow-templates` variant.
   * @returns {Promise<Object|null>} the new set.
   */
  function createSetFromTemplate(variant) {
    const seen = new Set();
    const members = [];
    for (const file of variant.files ?? []) {
      if (!file.on_shelf || file.model_id == null || seen.has(file.model_id)) {
        continue;
      }
      seen.add(file.model_id);
      members.push({ model_id: file.model_id, slot: file.slot });
    }
    return createHandMadeSet({
      name: templateName(variant),
      template: variant.name,
      members,
    });
  }

  function resetForSession() {
    epoch += 1;
    rows.value = [];
    newIds.value = new Set();
    arrivedIds.value = new Set();
    unseenArrivals.value = false;
    selectedIds.value = new Set();
    verbRequest.value = null;
    cutCopies.value = null;
    dragCopies.value = null;
    dropTip.value = null;
    moveRequest.value = null;
    dragFolder.value = null;
    folderMoveRequest.value = null;
    settleFolderRemove(false);
    folderRemoveRequest.value = null;
    anchorId.value = null;
    anchorOccurrence.value = null;
    loaded.value = false;
    error.value = "";
    loading.value = false;
    // The completion list goes with the rows. It is derived from this machine's
    // `model` rows, the credential that could read them has just changed, and
    // the stamp beside it would otherwise say "already fetched" forever.
    fetchedCompletions.value = [];
    invalidateBaseModelCompletions();
    // The sets go with the rows, for the reason the completions do: they are
    // derived from this machine's models and this library's pictures, and the
    // credential that could read both has just changed.
    setsEpoch += 1;
    // A hide still on the wire answers into the session it was sent in: drop it.
    hideApplied = hideSent;
    modelHideApplied = modelHideSent;
    // Another library, another list: nothing it hides is known yet.
    hiddenModelIds.value = new Set();
    workflowSets.value = {
      combinations: [],
      handMade: [],
      setChecks: [],
      hiddenSets: [],
    };
    setsLoaded.value = false;
    setsLoading.value = false;
    templatesEpoch += 1;
    workflowTemplates.value = { version: null, comfyuiVersion: null, rows: [] };
    templatesLoading.value = false;
    templatesError.value = "";
    templatesNewReady.value = 0;
    setsError.value = "";
    openSetKey.value = "";
    railDrag.value = null;
    railOver.value = "";
    railFitsSetId.value = null;
    selectedSetIds.value = new Set();
    clearMissingSelection();
    checkpointAdded.value = null;
  }

  const unsubscribeSessionReset = onSessionReset(resetForSession);
  onScopeDispose(() => unsubscribeSessionReset());

  function resetFilters() {
    Object.assign(filters, defaultFilters());
    remember();
    return fetchRows();
  }

  /**
   * Apply a change to the `Show` selection.
   *
   * @param {Object} patch - the filter keys to change.
   * @param {Object} [options]
   * @param {boolean} [options.refetch=false] - true when the change alters
   *   which blocks are fetched rather than only which rows are shown.
   */
  function setFilters(patch, { refetch = false } = {}) {
    Object.assign(filters, patch);
    // The name text is never stored, so a keystroke in the name field writes
    // nothing.
    if (Object.keys(patch).some((key) => key !== "name")) remember();
    return refetch ? fetchRows() : Promise.resolve();
  }

  return {
    filters,
    view,
    collapsed,
    selectedIds,
    selectedRows,
    verbRequest,
    requestVerb,
    anchorId,
    anchorOccurrence,
    isSelected,
    toggleSelected,
    selectFromClick,
    selectVisible,
    selectRows,
    clearSelection,
    editSelected,
    editModelIds,
    forgetSelected,
    lookupBaseModels,
    lookupBusy,
    deleteSelected,
    mergeCopies,
    setIconOnSelected,
    clearIconsOnSelected,
    selectedModelIds,
    selectedModels,
    setAttachment,
    rows,
    loading,
    loaded,
    error,
    fetchRows,
    unseenArrivals,
    arrivedIds,
    onModelsArrived,
    workflowTemplates,
    templatesLoading,
    templatesError,
    templatesNewReady,
    loadWorkflowTemplates,
    createSetFromTemplate,
    adapterKindOptions,
    capabilityOptions,
    baseModelOptions,
    favouriteModelCount,
    isFavouriteRow,
    favouriteTargets,
    allFavouriteTargets,
    toggleFavourites,
    baseModelCompletions,
    loadBaseModelCompletions,
    visibleRows,
    groups,
    workflowSets,
    answerSetVerdict,
    answerMemberVerdict,
    setsLoading,
    setsError,
    setsLoaded,
    loadWorkflowSets,
    setRailMounted,
    railRows,
    railDrag,
    railOver,
    railDragWhat,
    railFitsSetId,
    railShelfRequest,
    addRowsToHandMadeSet,
    createSetFromRows,
    shownModelIds,
    visibleCombinations,
    setGroups: setGroupList,
    hiddenSetCount,
    showHiddenSets,
    hiddenModelIds,
    offeredRows,
    toggleHiddenModels,
    hideSets,
    unhideSets,
    toggleHiddenSets,
    setGridModelIds,
    setGridRows,
    screenRows,
    openSetKey,
    toggleSet,
    handMadeSets,
    handMadeGroups,
    setGridCards,
    shownHandMadeSets,
    selectedSetIds,
    selectedMissingKeys,
    selectedMissingGroups,
    selectedMissing,
    selectMissing,
    clearMissingSelection,
    missingSetKeys,
    selectAllMissing,
    selectedSets,
    mergeTarget,
    selectSet,
    clearSetSelection,
    createHandMadeSet,
    duplicateHandMadeSet,
    renameHandMadeSet,
    deleteHandMadeSets,
    addToHandMadeSet,
    setAddRefusal,
    cloneSetFromPictures,
    confirmSecondCheckpoint,
    pickOrder,
    setPickOrder,
    announceAdded,
    removeFromHandMadeSet,
    keepOutOfHandMadeSet,
    restoreToHandMadeSet,
    resetHandMadeSet,
    mergeHandMadeSets,
    handMadeSetsHolding,
    checkpointAdded,
    worksWithModel,
    offlineMounts,
    renderedCount,
    activeCount,
    nothingSelected,
    isCollapsed,
    groupAxis,
    toggleGroup,
    resetFilters,
    resetForSession,
    setFilters,
    setView,
    setColumnWidth,
    place,
    folderScope,
    setPlace,
    setFolderScope,
    placeCounts,
    setMembership,
    setsKnown,
    isRecentRow,
    pickedCardKeys,
    shellRequest,
    requestShell,
    cutCopies,
    dragCopies,
    dropTip,
    moveRequest,
    dragFolder,
    folderMoveRequest,
    requestFolderMove,
    folderRemoveRequest,
    requestFolderRemove,
    settleFolderRemove,
    movableSelection,
    cutSelection,
    clearCut,
    liveCut,
    isCut,
    requestMove,
    pasteCut,
  };
});
