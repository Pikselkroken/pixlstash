import { computed, onScopeDispose, ref } from "vue";
import { defineStore } from "pinia";

import {
  deleteWorkflow,
  duplicateWorkflow,
  inpaintCopyWorkflow,
  outpaintCopyWorkflow,
  listWorkflowCards,
  patchWorkflowCard,
  restoreWorkflow,
  setWorkflowThumbnail,
} from "../api/workflows";
import {
  WORKFLOW_ORIGIN_LABELS,
  WORKFLOW_SOURCE_LABELS,
  workflowFilterChips,
} from "../utils/filterChips";
import {
  confirmPermanentDelete,
  trashRefused,
} from "../composables/confirmPermanentDelete";
import {
  baseModelOf,
  baseModels,
  markRow,
  modelDisplayName,
} from "../utils/workflowCard";
import { onSessionReset } from "../utils/apiClient";
import { errorDetail, errorMessage } from "../utils/apiError";
import { favouritesFirst, useFavouritesStore } from "./useFavouritesStore";
import { useNoticeStore } from "./useNoticeStore";
import { useOperationStore } from "./useOperationStore";
import { useWorkflowTemplatesStore } from "./useWorkflowTemplatesStore";

/**
 * The Workflows grid (v1.12 F1a) — the cards, the sort and the selection.
 *
 * **One card per workflow, keyed by its `id`** (#1623): `auto:<core and families digest>` or
 * a manual workflow's id. There are no stacks to open any more; a workflow that
 * holds several topologies is still one card. Which topologies an automatic
 * workflow holds is the core rule's, never the owner's: there is no merge or
 * split.
 */

/** The rail head's name for each place, when no facet is lit. */
const PLACE_LABELS = {
  all: "All workflows",
  favourites: "Favourites",
  recent: "Recently used",
};

export const SORT_KEYS = [
  "rating",
  "used",
  "changed",
  "created",
  "pictures",
  "name",
];

/**
 * Each key's name, the end it starts at (`natural`) and its two directions in
 * words, `[asc, desc]`: "Ascending" means nothing on a date or a rating.
 */
export const SORT_LABELS = {
  rating: {
    label: "Your ratings",
    natural: "desc",
    words: ["Lowest first", "Highest first"],
  },
  used: {
    label: "Recently used",
    natural: "desc",
    words: ["Oldest first", "Newest first"],
  },
  changed: {
    label: "Recently changed",
    natural: "desc",
    words: ["Oldest first", "Newest first"],
  },
  created: {
    label: "Recently created",
    natural: "desc",
    words: ["Oldest first", "Newest first"],
  },
  pictures: {
    label: "Picture count",
    natural: "desc",
    words: ["Fewest first", "Most first"],
  },
  name: { label: "Name", natural: "asc", words: ["A to Z", "Z to A"] },
};

/** The numeric sort keys, each as `(card) => number`, descending. */
const SORT_VALUES = {
  // `rank`, not `rating`: it is the same stars smoothed towards the library's
  // mean, which is what makes a 5.0 from one picture rank below a 4.8 from
  // ninety instead of above it. `rating` is what the card SHOWS; ordering by
  // it puts every one-picture fluke at the top of the screen.
  rating: (card) => card.rank ?? 0,
  // A card whose pictures are all binned has no last use. It sorts BELOW
  // every dated card rather than being read as a date of its own.
  used: (card) => (card.last_used ? Date.parse(card.last_used) : -Infinity),
  // The same rule for the two dates the server keeps of the workflow itself.
  changed: (card) => (card.changed_at ? Date.parse(card.changed_at) : -Infinity),
  created: (card) => (card.created_at ? Date.parse(card.created_at) : -Infinity),
  pictures: (card) => card.picture_count ?? 0,
};

/** The date keys' cards with no date: last in both directions. */
const UNDATED = {
  used: (card) => !card.last_used,
  changed: (card) => !card.changed_at,
  created: (card) => !card.created_at,
};

// Name is the one key that reads A to Z rather than highest first. Numeric so
// "v2" sorts before "v10"; the collator already keeps "flux" beside "Flux".
const nameCollator = new Intl.Collator(undefined, { numeric: true });
const byName = (a, b) => nameCollator.compare(a.name ?? "", b.name ?? "");

/**
 * How far back "Recently used" reaches: a card last used this long ago or later.
 * Client-side, read off `last_used`, so it never reads the server again.
 */
export const RECENT_DAYS = 30;
const RECENT_MS = RECENT_DAYS * 24 * 60 * 60 * 1000;

/**
 * What the Filters panel starts on (v1.12 F7).
 *
 * `hideOneOffs` is TRUE by default and `showHidden` FALSE, which is the grid
 * the server draws when it is asked nothing — so the default state of the
 * panel is no filter at all, and the filter button's count is 0.
 */
export const DEFAULT_FILTERS = Object.freeze({
  hideOneOffs: true,
  showHidden: false,
  // Only the cards the owner has favourited (#1578). Client-side: it only
  // removes a card, so it never reads the server again. The Favourites place
  // sets it; it is not a chip.
  favouritesOnly: false,
  // The Recently used place: cards used within RECENT_DAYS. Client-side, and
  // not a chip either.
  recent: false,
  // "Keeps something deleted": a picture ghost or the name of a model that is
  // not on the shelf. The card counts the two apart; this row asks for either.
  ghosts: false,
  type: null,
  checkpoint: null,
  // The sidebar's Base model facet: `baseModelOf` a card's base models, so
  // one row holds every fine-tune and variant of that base model.
  baseModel: null,
  // `imported` (a workflow file on this machine runs it) or `found` (it came
  // in with the pictures it made).
  source: null,
  // The server's `origin_category`: `comfyui`, `pictures` or `own`.
  origin: null,
  minRating: null,
  // Text the card's name must contain, ignoring case.
  name: "",
});

/** Was this card last used at or after `since` (epoch ms)? A card never used is not. */
function usedSince(card, since) {
  return card.last_used ? Date.parse(card.last_used) >= since : false;
}

/** Does this card keep something deleted? */
function keepsGhost(card) {
  return (card.ghosts ?? 0) + (card.model_ghosts ?? 0) > 0;
}

/**
 * *fresh*, with every card that reads exactly as before kept as its old object.
 *
 * So a re-read redraws only the cards that changed - the one a ComfyUI run
 * just gave a new cover - and Vue leaves the rest of the grid alone. Compared
 * whole rather than by id: filing a rated picture moves the library's mean
 * rating, and with it every card's `rank`.
 */
function keepUnchanged(previous, fresh) {
  const before = new Map(previous.map((card) => [card.id, card]));
  return fresh.map((card) => {
    const old = before.get(card.id);
    return old && JSON.stringify(old) === JSON.stringify(card) ? old : card;
  });
}

export const useWorkflowsStore = defineStore("workflows", () => {
  const cards = ref([]);
  const oneOffs = ref(0);
  const hidden = ref(0);
  const loading = ref(false);
  const loaded = ref(false);
  const error = ref("");

  const sortKey = ref("rating");
  // "asc" | "desc". A new key starts at its own end (`setSortKey`), never the
  // last key's: Name after "Highest first" would otherwise read Z to A.
  const sortDirection = ref(SORT_LABELS.rating.natural);
  // Favourites lead inside the grid's group, after the sort (#1578). On by
  // default; remembered for the session the way the sort is.
  const favouritesLead = ref(true);
  const filters = ref({ ...DEFAULT_FILTERS });
  const favourites = useFavouritesStore();
  // Read for `viewName` and the sidebar: the Templates place is the templates
  // store's `shown`, not a filter of this one.
  const templates = useWorkflowTemplatesStore();

  // A stamp, not a boolean: an in-flight fetch that resolves after a session
  // reset must not write its rows, or its cover thumbnail URLs, into the new
  // session's store.
  let epoch = 0;

  /** Selected workflow ids. */
  const selectedKeys = ref([]);

  /**
   * Where the reader was, for the one journey that leaves this screen and
   * comes back: a cover tile opening its picture (#1455).
   *
   * `App.vue` mounts the view under `v-else-if` with no `<KeepAlive>`, so the
   * return is a fresh mount — the scroller starts at 0 and the view's local
   * `cursorId` starts empty. The SELECTION is in this store and survives, so
   * without this the reader came back to a pill counting a card that is a
   * screen and a half up, with the cursor on the first row of the grid rather
   * than on the card whose picture they had just been looking at.
   *
   * Here rather than in the view for exactly that reason: it has to outlive
   * the component. `{cursorId, scrollTop}`, or null when nothing is parked.
   */
  const parkedPlace = ref(null);

  /** Remember where the reader is, on the way out to a picture. */
  function park(place) {
    parkedPlace.value = place;
  }

  /** Take back what was parked, once. A second read gets nothing. */
  function unpark() {
    const place = parkedPlace.value;
    parkedPlace.value = null;
    return place;
  }

  /**
   * The bulk verb that is running, or `""`.
   *
   * **One at a time, and the surfaces read it.** Every verb below writes once
   * per key and each write runs a whole `read_grid()` on the server, so a
   * selection of forty is forty serial round trips with nothing on screen
   * saying so — and a second press part-way through re-issues writes against
   * state the first press has already changed. That is not merely wasted: the
   * second pass 404s on a file already trashed,
   * and the refusal count then reports a FAILURE for an operation that
   * succeeded.
   *
   * Named rather than a boolean, so a surface can show the spinner on the
   * control that was actually pressed (`WorkflowTab` already does this with a
   * local `busy` of its own shape).
   */
  const verbBusy = ref("");
  /**
   * The cards the grid draws, after the four narrowing filters.
   *
   * **Hide one-offs and Show hidden are NOT here**: they are the server's,
   * decided per workflow when it reads the grid. The four below only ever
   * remove a card.
   */
  const filteredCards = computed(() => {
    const view = filters.value;
    const needle = view.name.trim().toLowerCase();
    const since = Date.now() - RECENT_MS;
    return cards.value.filter((card) => {
      if (needle && !(card.name ?? "").toLowerCase().includes(needle)) {
        return false;
      }
      if (view.favouritesOnly && !favourites.isFavourite("workflow", card.id)) {
        return false;
      }
      if (view.recent && !usedSince(card, since)) return false;
      if (view.ghosts && !keepsGhost(card)) return false;
      if (view.type != null && card.type !== view.type) return false;
      if (
        view.checkpoint != null &&
        !baseModels(card).some((model) => model.name === view.checkpoint)
      ) {
        return false;
      }
      if (
        view.baseModel != null &&
        !baseModels(card).some((model) => baseModelOf(model) === view.baseModel)
      ) {
        return false;
      }
      if (view.source != null) {
        const imported = view.source === "imported";
        if (Boolean(card.imported) !== imported) return false;
      }
      if (view.origin != null && card.origin_category !== view.origin) {
        return false;
      }
      if (view.minRating != null && (card.rating ?? 0) < view.minRating) {
        return false;
      }
      return true;
    });
  });

  const sortedCards = computed(() => {
    // A copy: `cards` is the fetch order and a sort in place would make the
    // next resort depend on the last one.
    let copy = [...filteredCards.value];
    if (sortKey.value === "name") copy.sort(byName);
    else {
      const value = SORT_VALUES[sortKey.value] ?? SORT_VALUES.rating;
      copy.sort((a, b) => value(b) - value(a));
    }
    // The flip reverses the dated cards only: an undated one stays below
    // every dated card in both directions, as it does unflipped.
    if (sortDirection.value !== SORT_LABELS[sortKey.value].natural) {
      const blank = UNDATED[sortKey.value] ?? (() => false);
      copy = [
        ...copy.filter((card) => !blank(card)).reverse(),
        ...copy.filter(blank),
      ];
    }
    // The grid is one group, so favourites lead the whole sorted list. The
    // sort still orders everything else (#1578).
    if (!favouritesLead.value) return copy;
    return favouritesFirst(copy, (card) =>
      favourites.isFavourite("workflow", card.id),
    );
  });

  /** How many of the cards read were used within RECENT_DAYS: the Recently used count. */
  const recentCount = computed(() => {
    const since = Date.now() - RECENT_MS;
    return cards.value.filter((card) => usedSince(card, since)).length;
  });

  /**
   * The place the rail lights: "all", "favourites" or "recent". Places are the
   * sidebar's, not filters in the toolbar, so they have no chip; this only
   * reads the two flags that carry them.
   */
  const place = computed(() => {
    if (filters.value.favouritesOnly) return "favourites";
    if (filters.value.recent) return "recent";
    return "all";
  });

  /**
   * The rail head's name for what the grid shows: the templates when that
   * place is on, else the lit facet, else the place.
   */
  const viewName = computed(() => {
    if (templates.shown) return "ComfyUI templates";
    const { type, checkpoint, baseModel } = filters.value;
    if (type != null) {
      return (
        cards.value.find((card) => card.type === type)?.type_label ?? type
      );
    }
    if (checkpoint != null) {
      return (
        filterOptions.value.checkpoints.find((model) => model.id === checkpoint)
          ?.label ?? checkpoint
      );
    }
    if (baseModel != null) {
      return (
        filterOptions.value.baseModels.find((base) => base.id === baseModel)
          ?.label ?? baseModel
      );
    }
    return PLACE_LABELS[place.value];
  });

  /** How many of the cards read are favourites: the Filters row's count. */
  const favouriteCount = computed(
    () =>
      cards.value.filter((card) => favourites.isFavourite("workflow", card.id))
        .length,
  );

  /**
   * Every filter that is not on its default, as the chips the strip draws.
   *
   * One list for both the strip and the filter button's badge, so the two
   * cannot disagree about how many filters are on — the same reason
   * `Toolbar.vue` counts `filterChips(filterStore)` rather than keeping a
   * tally of its own. The chips' WORDS are `utils/filterChips.js`'s, which is
   * the module that exists so one filter cannot be spelled two ways; this
   * store owns the state and the refetch decision, and nothing else.
   */
  const filterChips = computed(() =>
    workflowFilterChips(filters.value, cards.value, setFilters),
  );

  /**
   * "12 of 40" — what the grid is drawing of what the server sent.
   *
   * The one spelling of it, because the filter panel's header and the chip
   * strip's tail both show it and a second copy would drift. The server's two
   * flags are not in it: they change what `cards` IS, so there is no larger
   * number for the drawn one to be "of".
   */
  const filterOfLabel = computed(() => {
    const shown = filteredCards.value.length;
    const all = cards.value.length;
    return shown === all ? `${shown}` : `${shown} of ${all}`;
  });

  /**
   * What each pick-one row offers, counted.
   *
   * Over `cards` and not `filteredCards`: a count that narrowed as its
   * neighbours were picked would go to zero on the row you are reading and
   * read as "this library has none", which is the opposite of true.
   *
   * The Checkpoint list names each workflow's base card's checkpoint, which is
   * what `baseModels` reads off the card: each of them.
   */
  const filterOptions = computed(() => {
    const types = new Map();
    // file name → { count, label, mark }: filtered by file, shown by shelf
    // name, drawn by the first card's payload of it (the mark is the file's,
    // so any card's copy draws the same one).
    const checkpoints = new Map();
    // The same, one row per base model rather than per file.
    const bases = new Map();
    let imported = 0;
    let ghosts = 0;
    const origins = { comfyui: 0, pictures: 0, own: 0 };
    const ratings = [0, 0, 0, 0, 0];
    for (const card of cards.value) {
      if (card.type) {
        const seen = types.get(card.type) ?? {
          id: card.type,
          label: card.type_label ?? card.type,
          count: 0,
        };
        seen.count += 1;
        types.set(card.type, seen);
      }
      // Every base model: a Wan 2.2 workflow is listed under both its UNETs.
      for (const model of baseModels(card)) {
        const seen = checkpoints.get(model.name) ?? {
          count: 0,
          label: modelDisplayName(model),
          mark: markRow(model),
        };
        seen.count += 1;
        checkpoints.set(model.name, seen);
      }
      // A card counts once per base model, even with two of its files.
      const cardBases = new Map();
      for (const model of baseModels(card)) {
        const id = baseModelOf(model);
        if (!cardBases.has(id)) cardBases.set(id, model);
      }
      for (const [id, model] of cardBases) {
        const seen = bases.get(id) ?? {
          count: 0,
          // A model with no base model known is listed as itself.
          label: id === model.name ? modelDisplayName(model) : id,
          mark: markRow(model),
        };
        // The base model's own band tile, not a re-branded fine-tune's.
        if (!seen.mark.mark_band && model.mark_band) seen.mark = markRow(model);
        seen.count += 1;
        bases.set(id, seen);
      }
      if (card.imported) imported += 1;
      if (card.origin_category in origins) origins[card.origin_category] += 1;
      if (keepsGhost(card)) ghosts += 1;
      for (let star = 1; star <= 5; star += 1) {
        if ((card.rating ?? 0) >= star) ratings[star - 1] += 1;
      }
    }
    return {
      ghosts,
      types: [...types.values()].sort((a, b) => b.count - a.count),
      checkpoints: [...checkpoints.entries()]
        .map(([id, { count, label, mark }]) => ({ id, label, count, mark }))
        .sort((a, b) => b.count - a.count || a.id.localeCompare(b.id)),
      baseModels: [...bases.entries()]
        .map(([id, { count, label, mark }]) => ({ id, label, count, mark }))
        .sort((a, b) => b.count - a.count || a.id.localeCompare(b.id)),
      sources: [
        {
          id: "imported",
          label: WORKFLOW_SOURCE_LABELS.imported,
          count: imported,
        },
        {
          id: "found",
          label: WORKFLOW_SOURCE_LABELS.found,
          count: cards.value.length - imported,
        },
      ],
      origins: Object.entries(WORKFLOW_ORIGIN_LABELS).map(([id, label]) => ({
        id,
        label,
        count: origins[id],
      })),
      ratings: ratings.map((count, index) => ({
        id: index + 1,
        label: `${index + 1}★ and up`,
        count,
      })),
    };
  });

  async function fetchCards() {
    if (loading.value) return;
    loading.value = true;
    error.value = "";
    const mine = epoch;
    try {
      const body = await listWorkflowCards({
        includeHidden: filters.value.showHidden,
        includeOneOffs: !filters.value.hideOneOffs,
      });
      if (mine !== epoch) return;
      cards.value = keepUnchanged(cards.value, body.cards);
      // A regroup the socket missed (it was down) retired a selected id: the
      // selection follows it, as it follows a live `renamed` map.
      const successors = body.successors || {};
      if (Object.keys(successors).length && selectedKeys.value.length) {
        const followed = [
          ...new Set(selectedKeys.value.map((id) => followRenames(successors, id))),
        ];
        const was = selectedKeys.value;
        if (
          followed.length !== was.length ||
          followed.some((id, i) => id !== was[i])
        ) {
          selectedKeys.value = followed;
        }
      }
      oneOffs.value = body.one_offs;
      hidden.value = body.hidden;
      loaded.value = true;
    } catch (err) {
      console.warn("[workflows] could not read the cards", err);
      if (mine !== epoch) return;
      error.value = errorMessage(err, "Could not read the workflows.");
    } finally {
      if (mine === epoch) loading.value = false;
    }
  }

  /**
   * Read the grid again, dropping whatever read is still on the wire.
   *
   * The epoch bump is what stops an older read landing after this one, and
   * `loading` is cleared because the old epoch's `finally` will not clear it —
   * `fetchCards` early-returns to nothing while it is set.
   */
  function refetch() {
    epoch += 1;
    loading.value = false;
    return fetchCards();
  }

  /**
   * Forget what was read and read the grid again, after something OUTSIDE this
   * view changed what the cards say (a ghost purge in Settings › Recovery).
   *
   * **Only re-read when the grid has been read**, so a purge made by somebody
   * who has never opened Workflows fires no request.
   */
  function invalidate() {
    // Only a store that has been read: bumping the epoch under a first read
    // still on the wire would discard it with nothing to replace it.
    if (!loaded.value) return;
    epoch += 1;
    loading.value = false;
    fetchCards();
  }

  // ── The selection's own verbs (v1.12 F3, #1455) ───────────────────────
  //
  // The grid's selection bar and the rail's Workflow tab offer the same bulk
  // verbs, so they live here and not in either surface.
  //
  // Every one of them re-reads the grid: hiding and deleting both change what the cards SAY, and none of that can be
  // re-derived from a response that only names what was written.

  /** The selected cards; an id the grid no longer lists is dropped. */
  const selectedCards = computed(() =>
    selectedKeys.value
      .map((id) => cards.value.find((entry) => entry.id === id))
      .filter(Boolean),
  );

  /**
   * Run one write per id, then re-read the grid ONCE.
   *
   * **Every key is attempted and the count of refusals comes back.** A plain
   * loop that threw on the first refusal left the ones before it written on
   * the server, still drawn and still selected, under one sentence saying
   * none of it worked — `WorkflowTab.hideSelected` learned that first and this
   * is that lesson moved somewhere both surfaces reach.
   *
   * Serial, not `Promise.all`: each write runs a whole `read_grid()` on the
   * server, and the hub is single-writer.
   *
   * @returns {Promise<{done: number, refused: number, reason: string,
   *   written: string[]}>} `reason` is the server's sentence for the first
   *   refusal when it was a 409, a write it will not do; else "".
   */
  async function writeEach(verb, keys, write) {
    verbBusy.value = verb;
    let refused = 0;
    let firstError = null;
    const written = [];
    try {
      for (const key of keys) {
        try {
          await write(key);
          written.push(key);
        } catch (err) {
          refused += 1;
          firstError = firstError ?? err;
        }
      }
      if (firstError)
        console.warn("[workflows] some writes were refused", firstError);
      await refetch();
    } finally {
      // In a `finally`, so a throw from `fetchCards` cannot leave every verb
      // on this screen disabled for the rest of the session.
      verbBusy.value = "";
    }
    const reason =
      firstError?.response?.status === 409 ? errorDetail(firstError) : "";
    return { done: keys.length - refused, refused, reason, written };
  }

  /** Drop *keys* from the selection: the cards a partial write took away. */
  function deselect(keys) {
    selectedKeys.value = selectedKeys.value.filter((key) => !keys.includes(key));
  }

  /**
   * Hide, or unhide, every selected card.
   *
   * Both directions through one function because they are one route and one
   * gesture — the bar's button says which, from whether everything selected is
   * already hidden. Hiding takes the cards off the grid, so the selection goes
   * with them; unhiding leaves them there and the selection stands.
   */
  async function hideSelected(hidden = true) {
    const keys = [...selectedKeys.value];
    if (!keys.length || verbBusy.value) return { done: 0, refused: 0 };
    const result = await writeEach("hide", keys, (key) =>
      patchWorkflowCard(key, { hidden }),
    );
    if (hidden && !result.refused) clearSelection();
    else if (hidden) deselect(result.written);
    return result;
  }

  /** The card Run acts on: the one selected card, or null. */
  const runnableCard = computed(() =>
    selectedKeys.value.length === 1 ? (selectedCards.value[0] ?? null) : null,
  );

  /**
   * One single-card verb under `verbBusy`: `call`, then the grid re-read.
   * Answers what `call` did, or `null` - with the reason in `error` - when it
   * failed or another verb was already busy.
   */
  async function busyCall(verb, key, failText, call) {
    if (verbBusy.value) return null;
    verbBusy.value = verb;
    try {
      const answer = await call();
      await refetch();
      return answer;
    } catch (err) {
      console.warn(`[workflows] could not ${verb} ${key}`, err);
      error.value = errorMessage(err, failText);
      return null;
    } finally {
      verbBusy.value = "";
    }
  }

  /** Give one card a name of the owner's own. `null` clears it. */
  async function renameCard(key, name) {
    const done = await busyCall(
      "rename",
      key,
      "Could not rename that workflow.",
      async () => {
        await patchWorkflowCard(key, { name: name || null });
        return true;
      },
    );
    return Boolean(done);
  }

  /** Give one card a custom thumbnail from an image file; it is pinned. */
  async function setThumbnail(key, file) {
    const done = await busyCall(
      "thumbnail",
      key,
      "Could not set that workflow's thumbnail.",
      async () => {
        await setWorkflowThumbnail(key, file);
        return true;
      },
    );
    return Boolean(done);
  }

  /** Show one card's custom thumbnail over its pictures (`pinned`), or not. */
  async function pinThumbnail(key, pinned) {
    const done = await busyCall(
      "thumbnail",
      key,
      "Could not change that workflow's thumbnail.",
      async () => {
        await patchWorkflowCard(key, { thumbnail_pinned: pinned });
        return true;
      },
    );
    return Boolean(done);
  }

  /**
   * Copy one workflow as a new manual workflow.
   *
   * The copy is a card of its own, so the grid is re-read; the answer's
   * `workflow_id` is where it landed and is handed back to select it.
   * `version` copies that version of its graph instead of the current one.
   */
  function duplicateCard(key, version) {
    return busyCall(
      "duplicate",
      key,
      "Could not duplicate that workflow.",
      () =>
        version == null
          ? duplicateWorkflow(key)
          : duplicateWorkflow(key, version),
    );
  }

  /**
   * Store a Crop & Stitch inpaint workflow made from one workflow (#2446).
   *
   * Like `duplicateCard`: the grid is re-read and the answer's `workflow_id`
   * is handed back to select it. A refusal's reason lands in `error`.
   */
  function inpaintCopyCard(key) {
    return busyCall(
      "inpaint-copy",
      key,
      "Could not convert that workflow to inpainting.",
      () => inpaintCopyWorkflow(key),
    );
  }

  /** The same for an outpaint workflow, padded and redrawn round the picture. */
  function outpaintCopyCard(key) {
    return busyCall(
      "outpaint-copy",
      key,
      "Could not convert that workflow to outpainting.",
      () => outpaintCopyWorkflow(key),
    );
  }

  /**
   * Delete every selected MANUAL workflow.
   *
   * Their pictures stay, back on their automatic workflows. An automatic
   * workflow is not a record and the route 409s, which is why the bar offers
   * this only when every selected card is `manual`. The deleted workflows'
   * saved recipes become unfiled, so the recipe lists are told to re-read.
   */
  async function deleteSelected() {
    // Off `selectedCards`, not `selectedKeys`: those are the cards the bar's
    // `manual` gate actually vetted, and a key the grid can no longer
    // resolve was never in that check. The one destructive verb here acts on
    // exactly what was looked at.
    const keys = selectedCards.value.map((card) => card.id);
    if (!keys.length || verbBusy.value) return { done: 0, refused: 0, kept: 0 };
    const result = await deleteKeys(keys);
    // The deleted cards left the grid, and the selection goes with them.
    if (!result.refused && !result.kept) clearSelection();
    else deselect(result.written);
    return result;
  }

  /**
   * Delete *keys* and raise the receipt whose Undo takes them back out of the
   * trash. Redo is this again, on what the undo brought back: a restored
   * workflow keeps its id.
   *
   * What the trash did not take is offered for a permanent delete, once for
   * all of it. `kept` counts those the reader then chose to keep.
   */
  async function deleteKeys(keys) {
    const tokens = new Map();
    const names = [];
    const noTrash = [];
    const tried = await writeEach("delete", keys, async (key) => {
      try {
        const body = await deleteWorkflow(key);
        names.push(body?.deleted);
        if (body?.undo_token) tokens.set(key, body.undo_token);
      } catch (err) {
        if (!trashRefused(err)) throw err;
        noTrash.push(key);
      }
    });
    const result = {
      ...tried,
      done: tried.done - noTrash.length,
      written: tried.written.filter((key) => !noTrash.includes(key)),
      kept: 0,
    };
    if (result.done) notedRecipesChanged();
    if (tokens.size) {
      // What this receipt's own Undo brought back, which its Redo deletes.
      let back = [];
      useOperationStore().showLocalReceipt({
        summary:
          result.done === 1 && names[0]
            ? `Deleted “${names[0]}”`
            : `Deleted ${result.done} workflows`,
        icon: "mdi-trash-can-outline",
        undo: async () => {
          back = await undoDelete(tokens);
          return back.length > 0;
        },
        redo: async () => (await deleteKeys(back)).done > 0,
      });
    }
    if (!noTrash.length) return result;
    if (!(await agreedToDeleteForGood(noTrash))) {
      return { ...result, kept: noTrash.length };
    }
    const gone = await writeEach("delete", noTrash, (key) =>
      deleteWorkflow(key, { permanent: true }),
    );
    if (gone.done) notedRecipesChanged();
    return {
      done: result.done + gone.done,
      refused: result.refused + gone.refused,
      reason: result.reason || gone.reason,
      written: [...result.written, ...gone.written],
      kept: 0,
    };
  }

  /** Ask about the workflows the trash did not take. */
  function agreedToDeleteForGood(keys) {
    const name = cards.value.find((card) => card.id === keys[0])?.name;
    const one = keys.length === 1;
    return confirmPermanentDelete({
      what: one
        ? name
          ? `“${name}”`
          : "the workflow"
        : `${keys.length} workflows`,
      count: keys.length,
      label: one ? "workflow" : "workflows",
      stays: `The pictures ${one ? "it" : "they"} made stay.`,
    });
  }

  /** Undo a delete: the keys that came back, and says why when some did not. */
  async function undoDelete(tokens) {
    const result = await writeEach("restore", [...tokens.keys()], (key) =>
      restoreWorkflow(key, tokens.get(key)),
    );
    if (result.done) notedRecipesChanged();
    if (result.refused) {
      useNoticeStore().push({
        level: "error",
        text: result.done
          ? `${result.done} of ${tokens.size} workflows came back; the rest are no longer in the trash.`
          : "That could not be undone: the workflow is no longer in the trash.",
      });
    }
    return result.written;
  }

  /** Replace the selection, or toggle one id into it (Ctrl/Cmd). */
  function select(key, { additive = false } = {}) {
    if (!additive) {
      selectedKeys.value = [key];
      return;
    }
    selectedKeys.value = selectedKeys.value.includes(key)
      ? selectedKeys.value.filter((entry) => entry !== key)
      : [...selectedKeys.value, key];
  }

  /** Select a run of ids (Shift); the caller knows the drawn order. */
  function selectRange(keys) {
    selectedKeys.value = [...keys];
  }

  function clearSelection() {
    selectedKeys.value = [];
  }

  function setSortKey(key) {
    if (!SORT_KEYS.includes(key) || key === sortKey.value) return;
    sortKey.value = key;
    sortDirection.value = SORT_LABELS[key].natural;
  }

  function toggleSortDirection() {
    sortDirection.value = sortDirection.value === "asc" ? "desc" : "asc";
  }

  /**
   * Light one of the three places. Picking one clears the Type and Base model
   * facets, as the sidebar always has; the Templates place is the caller's.
   */
  function setPlace(next) {
    setFilters({
      favouritesOnly: next === "favourites",
      recent: next === "recent",
      type: null,
      checkpoint: null,
      baseModel: null,
    });
  }

  function setFavouritesLead(on) {
    favouritesLead.value = Boolean(on);
  }

  /**
   * Drop from the selection every card the grid no longer draws. Called by a
   * filter change, and by a favourite change under *Favourites only*, which
   * can take a selected card out of the grid.
   */
  function keepSelectionOnScreen() {
    if (!selectedKeys.value.length) return;
    const onScreen = new Set(filteredCards.value.map((card) => card.id));
    selectedKeys.value = selectedKeys.value.filter((key) => onScreen.has(key));
  }

  /**
   * Change some of the filters, re-reading the grid when the server's two move.
   *
   * A partial patch, like `setView` on the retired shelf: a filter row knows
   * its own key and nothing about its neighbours' current values.
   */
  function setFilters(changes) {
    const before = filters.value;
    const next = { ...before, ...changes };
    filters.value = next;
    // **The selection goes with what left the screen.** The selection bar and
    // the rail's bulk verbs act on `selectedKeys`, so a filter that takes a
    // card away would otherwise leave "3 workflows selected" over a grid
    // drawing one — and Hide or Delete would act on cards the reader cannot see.
    keepSelectionOnScreen();
    if (
      next.hideOneOffs !== before.hideOneOffs ||
      next.showHidden !== before.showHidden
    ) {
      refetch();
    }
  }

  function clearFilters() {
    setFilters({ ...DEFAULT_FILTERS });
  }

  function reset() {
    epoch += 1;
    filters.value = { ...DEFAULT_FILTERS };
    cards.value = [];
    oneOffs.value = 0;
    hidden.value = 0;
    loaded.value = false;
    // Cleared here too: the in-flight fetch's `finally` belongs to the old
    // epoch and will not clear it, and `fetchCards` refuses to start while it
    // is set — which would leave the new session looking at an empty grid.
    loading.value = false;
    error.value = "";
    selectedKeys.value = [];
    parkedPlace.value = null;
  }

  onScopeDispose(onSessionReset(reset));

  /**
   * Bumped whenever a saved recipe is written from anywhere (v1.12 F6).
   *
   * The Recipes tab watches the selected card, which is not enough: saving
   * from the Run popup opened *from that tab* changes the list behind a dialog
   * the selection never moved off, so the tab stayed stale until the owner
   * clicked away and back. The backend announces this as `workflows_changed`
   * with reason "recipes" (`onWorkflowsChanged`); this is the in-process half
   * of the same signal, for the tab that made the change.
   */
  const recipesEpoch = ref(0);

  /** Say a recipe was saved, renamed or deleted. */
  function notedRecipesChanged() {
    recipesEpoch.value += 1;
  }

  /** Where `id` ended up: a debounced burst can rename a → b, then b → c. */
  function followRenames(map, id) {
    const seen = new Set();
    while (map[id] && !seen.has(id)) {
      seen.add(id);
      id = map[id];
    }
    return id;
  }

  /**
   * React to the backend's `workflows_changed` (any tab, or a background pass).
   *
   * `renamed` maps a retired workflow id to the one that took its pictures
   * (reason "regrouped": the shelf identified an unknown base model). The
   * selection follows the rename, so the rail's open card does not 404; an id
   * the grid then does not list drops out of `selectedCards` on its own. The
   * grid is re-read only if it has been read (`invalidate`).
   */
  function onWorkflowsChanged({ reason, renamed } = {}) {
    const map = renamed && typeof renamed === "object" ? renamed : {};
    if (Object.keys(map).length && selectedKeys.value.length) {
      selectedKeys.value = [
        ...new Set(selectedKeys.value.map((id) => followRenames(map, id))),
      ];
    }
    if (reason === "recipes") notedRecipesChanged();
    invalidate();
  }

  /**
   * A picture the Recipes tab asked to open, or null.
   *
   * The tab is mounted by `App.vue` beside the grid, not inside
   * `WorkflowsView`, and only the view knows where the reader is - so the tab
   * asks here and the view opens it, parking its place as a cover click does.
   */
  const pictureToOpen = ref(null);

  /** Ask the Workflows view to open one picture in the lightbox. */
  function requestOpenPicture(pictureId) {
    pictureToOpen.value = pictureId;
  }

  /**
   * The workflow *Change model set…* is asked for from outside the Workflow tab, or "".
   *
   * The same shape as `pictureToOpen`, the other way round: the menu lives in
   * the Workflow tab's Models head, and the grid's own *Change model set…* row is in
   * `WorkflowsView`. The tab watches this, opens its menu on that workflow
   * and puts it back to "", so asking for the same workflow twice is two
   * requests.
   */
  const useSetKey = ref("");

  /**
   * Bumped by the sidebar's Add workflow button. WorkflowsView watches it and
   * opens its file picker, the way `useSetKey` asks the Workflow tab.
   */
  const addRequest = ref(0);

  /** Ask the Workflows view to open its add-a-workflow picker. */
  function requestAdd() {
    addRequest.value += 1;
  }

  /** Ask the Workflow tab to open *Change model set…* on one workflow. "" takes it back. */
  function requestUseSet(key) {
    useSetKey.value = key || "";
  }

  return {
    recipesEpoch,
    notedRecipesChanged,
    onWorkflowsChanged,
    pictureToOpen,
    requestOpenPicture,
    useSetKey,
    requestUseSet,
    cards,
    oneOffs,
    hidden,
    loading,
    loaded,
    error,
    sortKey,
    sortDirection,
    favouritesLead,
    setFavouritesLead,
    favouriteCount,
    keepSelectionOnScreen,
    filters,
    selectedKeys,
    filteredCards,
    sortedCards,
    filterChips,
    filterOfLabel,
    place,
    recentCount,
    viewName,
    setPlace,
    addRequest,
    requestAdd,
    filterOptions,
    selectedCards,
    runnableCard,
    parkedPlace,
    park,
    unpark,
    verbBusy,
    fetchCards,
    refetch,
    invalidate,
    hideSelected,
    renameCard,
    setThumbnail,
    pinThumbnail,
    duplicateCard,
    inpaintCopyCard,
    outpaintCopyCard,
    deleteSelected,
    select,
    selectRange,
    clearSelection,
    setSortKey,
    toggleSortDirection,
    setFilters,
    clearFilters,
    reset,
  };
});
