import { computed, nextTick } from "vue";
import {
  isReadOnly,
  newOperationBatchId,
  onSessionReset,
} from "../utils/apiClient";
import {
  applyScores,
  getGuestScores,
  listPicturesByIds,
  setPicturesFavourite,
  submitGuestScores,
} from "../api/pictures";
import { setStackMemberPosition } from "../api/stacks";
import { getPictureId } from "../utils/media.js";
import { getPictureStackId, indexCardsById, rawRows } from "../utils/stack.js";
import { toggleScore } from "../utils/utils.js";
import { useSortStore } from "../stores/useSortStore";
import { useFilterStore } from "../stores/useFilterStore";
import { useNoticeStore } from "../stores/useNoticeStore";
import { useOperationStore } from "../stores/useOperationStore";
import { errorDetail } from "../utils/apiError";
import { reducedMotion } from "../utils/reducedMotion.js";

// The most new pictures one insert reads by id. Every id goes into one query
// string, which the server refuses above about 64 KiB and the dev proxy above
// 16 KB; 1000 ids of up to 8 digits come to about 12 KB.
const MAX_INSERT_IDS = 1000;

// The most pictures one rating or hearting request names, as for a delete. The
// server writes one request at a time, so a whole library in one request would
// hold up every other write until all of it was stored.
const BULK_WRITE_CHUNK = 1000;

/**
 * Cut a selection into parts of at most BULK_WRITE_CHUNK. The members of one
 * stack stay in one part, also when that makes it longer: the server picks the
 * new cover of a stack from the pictures of one request.
 *
 * @param {string[]} keys - picture ids.
 * @param {Map<string, Object>} cards - the cards, which know their stack.
 * @returns {string[][]}
 */
function cutIntoParts(keys, cards) {
  if (keys.length <= BULK_WRITE_CHUNK) return [keys];
  const groups = new Map();
  for (const key of keys) {
    const stackId = getPictureStackId(cards.get(key));
    const name = stackId == null ? key : `stack ${stackId}`;
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push(key);
  }
  const parts = [];
  let part = [];
  for (const group of groups.values()) {
    if (part.length && part.length + group.length > BULK_WRITE_CHUNK) {
      parts.push(part);
      part = [];
    }
    // One by one: a stack can hold more than one call takes as arguments.
    for (const key of group) part.push(key);
  }
  parts.push(part);
  return parts;
}

/**
 * Make the function that sends one field (stars or hearts) of a selection in
 * parts, which share one batch id and so are one undo. When another change was
 * saved in between, the rest is an undo of its own. It stops at the first
 * request that fails.
 *
 * A card has to end on what the server holds. So every picture with a change
 * under way has an entry here: the value the server holds (`held`), the one it
 * held before all of this (`was`), and the gestures not yet stored or refused
 * for it, oldest first (`open`). A gesture is its own `wanted` map.
 *
 * The server can store two requests in either order. So a part waits while an
 * older request with one of its pictures is under way (`sending`).
 *
 * A part leaves out the pictures a newer gesture wants. If the newer one is
 * refused before the older one comes to that part, the older one sends the
 * picture after all.
 *
 * It also stops when the session ends, as the next request would go out under
 * the next login. The entries end with it, so the next login waits for none of
 * them. It does not stop when the grid closes: opening another view
 * closes the grid, and the rest of the selection still has to be saved. An
 * undo waits until the last part has its answer.
 *
 * @returns {(wanted: Map<string, *>, options: Object) => Promise<{stored:
 *   number, refused: Map<string, *>, changed: string[], error: *, cancelled:
 *   boolean}>} `wanted` is picture id to value. `refused` holds the pictures
 *   that were not stored and that no newer gesture wants, with the value to
 *   show instead: an older gesture's while one is open, else the stored one.
 *   `changed` names those of them that are done and have another stored value
 *   than before. `error` is what stopped the rest, or null. `cancelled` says
 *   that the session ended. The caller then leaves everything as it is.
 *   Options: `rows` are the cards, where a later row of a picture wins.
 *   `heldBy(card)` is what the server holds before this, where `card` is
 *   undefined for a picture without one. `send(part, batchId)` makes one
 *   request. `onStored(part, isOpen)` gets its pictures. `isOpen(key)` says
 *   whether a newer gesture still wants one of them.
 */
function createPartSender() {
  let ofSession = new Map();

  async function sendInParts(wanted, { rows, heldBy, send, onStored }) {
    const pictures = ofSession;
    const cards = indexCardsById(rows);
    for (const key of wanted.keys()) {
      if (!pictures.has(key)) {
        const held = heldBy(cards.get(key));
        pictures.set(key, { held, was: held, open: [], sending: null });
      }
      pictures.get(key).open.push(wanted);
    }
    const isNewest = (key) => pictures.get(key)?.open.at(-1) === wanted;
    const placeOf = (key) => pictures.get(key)?.open.indexOf(wanted) ?? -1;
    const close = (key, from, count) => {
      const { open } = pictures.get(key);
      open.splice(from, count);
      if (!open.length) pictures.delete(key);
    };

    let batchId = newOperationBatchId();
    let stored = 0;
    let error = null;
    let cancelled = false;
    const unregister = onSessionReset(() => {
      cancelled = true;
      ofSession = new Map();
    });
    try {
      for (const whole of cutIntoParts([...wanted.keys()], cards)) {
        const isBusy = (key) => pictures.get(key).sending;
        let part = whole.filter(isNewest);
        while (part.some(isBusy)) {
          await isBusy(part.find(isBusy));
          part = whole.filter(isNewest);
        }
        if (cancelled) break;
        // This change is over for the pictures left out.
        for (const key of whole) {
          const place = placeOf(key);
          if (place !== -1 && !isNewest(key)) close(key, place, 1);
        }
        if (!part.length) continue;
        let done;
        const sending = new Promise((resolve) => (done = resolve));
        for (const key of part) pictures.get(key).sending = sending;
        try {
          await send(part, batchId).catch((e) => {
            // 409: another change was saved meanwhile, and a batch takes no
            // more rows below it. The rest becomes an undo step of its own.
            if (cancelled || !stored || e?.response?.status !== 409) throw e;
            batchId = newOperationBatchId();
            return send(part, batchId);
          });
        } finally {
          for (const key of part) pictures.get(key).sending = null;
          done();
        }
        if (cancelled) break;
        stored += part.length;
        for (const key of part) {
          pictures.get(key).held = wanted.get(key);
          close(key, 0, placeOf(key) + 1);
        }
        onStored(part, (key) => pictures.has(key));
      }
    } catch (e) {
      error = e;
      if (cancelled) {
        // Without the error itself, which holds the old request's headers.
        console.warn("A rating or heart failed after session reset", {
          pictures: wanted.size,
          error: e?.code ?? e?.name,
          status: e?.response?.status,
        });
      }
    } finally {
      unregister();
    }
    const refused = new Map();
    const changed = [];
    for (const key of wanted.keys()) {
      const place = placeOf(key);
      if (place === -1) continue;
      const { held, was, open } = pictures.get(key);
      if (isNewest(key)) {
        refused.set(key, place ? open[place - 1].get(key) : held);
        if (!place && held !== was) changed.push(key);
      }
      close(key, place, 1);
    }
    return { stored, refused, changed, error, cancelled };
  }

  return (wanted, options) => {
    const sending = sendInParts(wanted, options);
    useOperationStore().holdUndoFor(sending);
    return sending;
  };
}

// One for all grids: a new grid can open while the old one still sends.
const sendScores = createPartSender();
const sendHearts = createPartSender();

/** "1,000 of 2,500 pictures", for a selection that was stored in part. */
const shareOf = (stored, total) =>
  `${stored.toLocaleString()} of ${total.toLocaleString()} pictures`;

/**
 * Scoring, and everything the grid has to do about it.
 *
 * Setting a score is only half the job: when the grid is sorted by score or by
 * smart score, the picture that just changed is in the wrong row, so these
 * functions also move it - splicing it to its new position rather than
 * refetching, which is what keeps a rating pass from flickering.
 *
 * Read-only sessions score into a guest session instead, held server-side
 * against a generated id, so a visitor can rate without an account.
 *
 * @param {Object} deps - Grid state and callbacks, same shape as useGridFetch's.
 */
export function useGridScoring({
  allGridImages,
  lastFetchedGridImages,
  loadedRanges,
  visibleStart,
  visibleEnd,
  renderBuffer,
  imagesLoading,
  lightboxOpen,
  pendingLightboxGridRefresh,
  preserveScrollOnNextFetch,
  skipNextWsRefresh,
  gridContainer,
  guestSessionId,
  guestConsentState,
  guestScoreMap,
  guestConsentBannerVisible,
  pendingGuestScoreIntent,
  emit,
  debouncedFetchAllGridImages,
  fetchImageInfo,
  rebuildGridImagesFromLastFetch,
  rereadHeldStacks,
  triggerNewImageHighlight,
  updateVisibleThumbnails,
  removeImagesById,
  searchResultsActive,
  gridLoadEpoch,
  buildPictureIdsQueryParams,
}) {
  const sortStore = useSortStore();
  const filterStore = useFilterStore();
  const noticeStore = useNoticeStore();
  // The fetched rows too: they hold the members of a closed stack.
  const rows = () => [
    ...rawRows(lastFetchedGridImages.value),
    ...rawRows(allGridImages.value),
  ];

  // SCORING
  // ============================================================
  async function setScore(img, n) {
    if (isReadOnly.value) {
      setGuestScore(img, n);
      return;
    }
    const newScore = toggleScore(img.score, n);
    await applyScore(img, newScore);
  }

  // ---- Guest scoring helpers ----

  function _generateGuestSessionId() {
    if (typeof crypto !== "undefined" && crypto.randomUUID) {
      return crypto.randomUUID();
    }
    // Fallback for older browsers - use cryptographically secure random bytes
    const bytes = new Uint8Array(16);
    crypto.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40; // version 4
    bytes[8] = (bytes[8] & 0x3f) | 0x80; // variant bits
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0"));
    return [
      hex.slice(0, 4).join(""),
      hex.slice(4, 6).join(""),
      hex.slice(6, 8).join(""),
      hex.slice(8, 10).join(""),
      hex.slice(10, 16).join(""),
    ].join("-");
  }

  function _getOrCreateGuestSessionId() {
    if (guestSessionId.value) return guestSessionId.value;
    const id = _generateGuestSessionId();
    guestSessionId.value = id;
    return id;
  }

  async function _submitGuestScores(scores, setCookie) {
    const sid = _getOrCreateGuestSessionId();
    const payload = { session_id: sid, set_cookie: setCookie, scores };
    await submitGuestScores(payload);
  }

  function setGuestScore(img, n) {
    const currentScore = guestScoreMap.value.get(img.id) ?? null;
    const newScore = toggleScore(currentScore, n);

    if (guestConsentState.value === null) {
      // Show consent banner; queue the intent
      pendingGuestScoreIntent.value = { img, newScore };
      guestConsentBannerVisible.value = true;
      return;
    }

    // Optimistic local update
    const updated = new Map(guestScoreMap.value);
    updated.set(img.id, newScore);
    guestScoreMap.value = updated;

    const setCookie = guestConsentState.value === "accepted";
    _submitGuestScores({ [String(img.id)]: newScore }, setCookie)
      .then(() => {
        if (isScoreSortActive()) {
          debouncedFetchAllGridImages({ force: true });
        }
      })
      .catch((err) => {
        console.error("Failed to submit guest score:", err);
      });
  }

  async function handleGuestConsentAccepted() {
    guestConsentState.value = "accepted";
    guestConsentBannerVisible.value = false;
    // Do not persist the guest session identifier in localStorage.
    // The server-managed HttpOnly cookie handles durable session continuity;
    // keeping the session_id only in memory is sufficient for the current visit.
    const intent = pendingGuestScoreIntent.value;
    pendingGuestScoreIntent.value = null;
    if (intent) {
      const updated = new Map(guestScoreMap.value);
      updated.set(intent.img.id, intent.newScore);
      guestScoreMap.value = updated;
      await _submitGuestScores(
        { [String(intent.img.id)]: intent.newScore },
        true,
      )
        .then(() => {
          if (isScoreSortActive()) debouncedFetchAllGridImages({ force: true });
        })
        .catch((err) => console.error("Failed to submit guest score:", err));
    }
  }

  function handleGuestConsentRejected() {
    guestConsentState.value = "rejected";
    guestConsentBannerVisible.value = false;
    // Do NOT persist the session ID anywhere - if the user reloads they get a
    // brand-new session with no connection to these scores.
    const intent = pendingGuestScoreIntent.value;
    pendingGuestScoreIntent.value = null;
    if (intent) {
      const updated = new Map(guestScoreMap.value);
      updated.set(intent.img.id, intent.newScore);
      guestScoreMap.value = updated;
      _submitGuestScores({ [String(intent.img.id)]: intent.newScore }, false)
        .then(() => {
          if (isScoreSortActive()) debouncedFetchAllGridImages({ force: true });
        })
        .catch((err) => console.error("Failed to submit guest score:", err));
    }
  }

  async function fetchGuestScores() {
    // Kept only as a fallback / explicit refresh. The main listing
    // (GET /pictures) now overlays guest scores onto img.score server-side.
    try {
      const resp = await getGuestScores();
      const scores = resp?.scores ?? {};
      const map = new Map();
      for (const [k, v] of Object.entries(scores)) {
        map.set(Number(k), v);
      }
      guestScoreMap.value = map;
    } catch (err) {
      console.error("[guest-scores] Failed to fetch guest scores:", err);
    }
  }

  function initGuestSession() {
    const readOnly = isReadOnly.value;
    const cookies = document.cookie;
    const ls = localStorage.getItem("guest_session_id");
    if (!readOnly) return;
    // A non-HttpOnly sentinel cookie is set alongside the HttpOnly guest_session
    // cookie when the user accepted persistent storage.
    const hasCookieConsent = cookies
      .split(";")
      .some((c) => c.trim().startsWith("guest_session_active=1"));
    if (hasCookieConsent) {
      guestConsentState.value = "accepted";
      // Restore the session ID from localStorage so POST bodies stay in sync
      // with the HttpOnly cookie the server already knows about.
      if (ls) {
        guestSessionId.value = ls;
      }
      // Scores are now overlaid by the backend in GET /pictures, so
      // fetchAllGridImages() will include them in img.score directly.
      // fetchGuestScores() is only needed to pre-populate guestScoreMap
      // for optimistic-update display before the grid loads.
      fetchGuestScores();
      return;
    }
    // No cookie consent - fresh start.  The banner will appear on first score.
    // (Rejected users are intentionally not remembered across page loads.)
  }

  function isScoreSortActive() {
    return typeof sortStore.selectedSort === "string"
      ? sortStore.selectedSort.toUpperCase() === "SCORE"
      : false;
  }

  function isCharacterLikenessSortActive() {
    return typeof sortStore.selectedSort === "string"
      ? sortStore.selectedSort.toUpperCase() === "CHARACTER_LIKENESS"
      : false;
  }

  function isSmartScoreSortActive() {
    return typeof sortStore.selectedSort === "string"
      ? sortStore.selectedSort.toUpperCase().includes("SMART_SCORE")
      : false;
  }

  // Single source of truth for grid sort direction. ALL client-side ordering -
  // score/smart-score repositions, the apply-scores re-sort, and incremental
  // inserts - must use the SAME rule, or a card lands in a different spot than the
  // array it is spliced into. Nullish selectedDescending → ascending (the store
  // defaults it to a real `true`). Keep this as one computed: a lone inlined
  // `!== false` previously drifted here and mispositioned inserted cards.
  const gridSortDescending = computed(
    () => sortStore.selectedDescending === true,
  );

  function getGridSmartScoreValue(img) {
    if (!img) return null;
    const raw =
      typeof img.smartScore === "number"
        ? img.smartScore
        : typeof img.smart_score === "number"
          ? img.smart_score
          : null;
    return Number.isFinite(raw) ? raw : null;
  }

  // The ONE null-ordering rule shared by every client-side smart-score sort path
  // (fresh insert AND reposition). SQLite ranks NULL below every real value, and
  // the backend sorts the smart_score column with a plain .asc()/.desc() and no
  // NULLS clause (pixlstash/db_models/picture.py), so NULLs sort FIRST on ascending
  // and LAST on descending. Map a null/absent score to -Infinity so the shared
  // comparator (which flips on `descending`) lands a null-scored card exactly where
  // the server put it, in BOTH directions. A 0 sentinel is wrong: it collides with
  // a genuine zero and, now that smart scores can be negative and null (tag edits
  // invalidate them), it mis-orders nulls relative to real scores. Route EVERY path
  // through this helper - never an inline ternary or `?? 0` - so the insert and
  // reposition paths cannot drift (the failure the gridSortDescending comment warns
  // of). This is only an ordering key; it must never be written back as a card's
  // displayed smart score, or a null-scored card would render a fake 0.
  function smartScoreSortKey(smartScore) {
    return Number.isFinite(smartScore) ? smartScore : -Infinity;
  }

  function invalidateVisibleThumbnailRanges() {
    const start = Math.max(0, visibleStart.value - renderBuffer.value);
    const end = Math.min(
      allGridImages.value.length,
      visibleEnd.value + renderBuffer.value,
    );
    loadedRanges.value = loadedRanges.value.filter(
      ([rangeStart, rangeEnd]) => rangeEnd <= start || rangeStart >= end,
    );
    updateVisibleThumbnails();
  }

  function _spliceAndReinsert(
    items,
    currentIndex,
    target,
    targetScore,
    getScore,
    descending,
  ) {
    items.splice(currentIndex, 1);
    let insertIndex = items.findIndex((item) => {
      const score = getScore(item);
      return descending ? score < targetScore : score > targetScore;
    });
    if (insertIndex === -1) insertIndex = items.length;
    if (insertIndex === currentIndex) {
      const updated = allGridImages.value.slice();
      updated[currentIndex] = { ...target, idx: currentIndex };
      allGridImages.value = updated;
      // Still invalidate: we are only here because the card's score changed, and the
      // batch-sourced fields that change with it (penalised_tags - the problem
      // indicator - plus faces/detections) are refreshed ONLY by a thumbnail batch.
      // Without this, loadedRanges still covers the window, updateVisibleThumbnails
      // no-ops, and a card whose position happens not to move keeps its stale
      // indicator. Adding a penalised tag to an already low-scoring card lands
      // exactly here, since it is already at the bottom of a descending sort.
      invalidateVisibleThumbnailRanges();
      return null;
    }
    items.splice(insertIndex, 0, target);
    for (let i = 0; i < items.length; i += 1) {
      items[i].idx = i;
    }
    allGridImages.value = items;
    invalidateVisibleThumbnailRanges();
    return insertIndex;
  }

  function repositionImageByScore(imageId) {
    const items = allGridImages.value.slice();
    const dId = getPictureId(imageId);
    const currentIndex = items.findIndex(
      (item) => getPictureId(item?.id) === dId,
    );
    if (currentIndex === -1) return;

    const target = items[currentIndex];
    const targetScore = target.score ?? 0;
    const descending = gridSortDescending.value;
    const insertIndex = _spliceAndReinsert(
      items,
      currentIndex,
      target,
      targetScore,
      (item) => item.score ?? 0,
      descending,
    );
    if (insertIndex !== null) {
      nextTick(() => {
        const grid = gridContainer.value;
        if (!grid) return;
        const card = grid.querySelectorAll(".image-card")[insertIndex];
        if (card && card.scrollIntoView) {
          card.scrollIntoView({
            behavior: reducedMotion.value ? "auto" : "smooth",
            block: "center",
          });
        }
      });
    }
  }

  let smartScoreRepositioning = false;

  function repositionImageBySmartScore(imageId, smartScore, latestInfo = null) {
    if (smartScoreRepositioning) return;
    smartScoreRepositioning = true;
    try {
      const items = allGridImages.value.slice();
      const currentIndex = items.findIndex((item) => item.id === imageId);
      if (currentIndex === -1) return;

      // Keep the ordering key separate from the displayed value. The card must
      // store the TRUE smart score (a real number or null → "no score"); only the
      // sort key collapses null to the SQLite sentinel via smartScoreSortKey.
      // Writing the sentinel onto `smartScore` would make a null-scored card render
      // a fake 0.
      const normalisedScore = Number.isFinite(smartScore) ? smartScore : null;
      const targetKey = smartScoreSortKey(normalisedScore);
      // Write the TRUE score to BOTH the camelCase and snake_case keys.
      // getGridSmartScoreValue reads `smartScore` then falls back to `smart_score`
      // (grid cards / metadata responses carry both), so setting only one key would
      // let a stale value leak through the fallback and render a wrong (or fake 0)
      // score. Both must hold the normalised value - null for "no score".
      const target = {
        ...items[currentIndex],
        ...(latestInfo && typeof latestInfo === "object" ? latestInfo : {}),
        smartScore: normalisedScore,
        smart_score: normalisedScore,
        thumbnail:
          items[currentIndex]?.thumbnail ?? latestInfo?.thumbnail ?? null,
      };
      const descending = gridSortDescending.value;
      _spliceAndReinsert(
        items,
        currentIndex,
        target,
        targetKey,
        (item) => smartScoreSortKey(getGridSmartScoreValue(item)),
        descending,
      );
    } finally {
      smartScoreRepositioning = false;
    }
  }

  // Numeric sort key for a freshly-fetched grid item under the active sort,
  // mirroring the fields the grid already displays/sorts on (see
  // getCompactGroupLabel / sort-overlay logic). Returns a finite number used to
  // find the insert index; `id` is the implicit tiebreaker.
  function gridImageSortKey(img) {
    const sort =
      typeof sortStore.selectedSort === "string" ? sortStore.selectedSort : "";
    if (sort === "IMPORTED_AT" && img?.imported_at) {
      return Date.parse(img.imported_at) || 0;
    }
    if (sort.includes("DATE") && img?.created_at) {
      return Date.parse(img.created_at) || 0;
    }
    if (sort.includes("SMART_SCORE")) {
      // Match the server's ORDER BY exactly via the shared null rule (see
      // smartScoreSortKey). The reposition path uses the same helper, so the two
      // ordering paths cannot drift.
      return smartScoreSortKey(getGridSmartScoreValue(img));
    }
    if (
      sort.includes("CHARACTER_LIKENESS") &&
      typeof img?.character_likeness === "number"
    ) {
      return img.character_likeness;
    }
    if (sort === "TEXT_CONTENT" && typeof img?.text_score === "number") {
      return img.text_score;
    }
    if (typeof img?.score === "number") return img.score;
    // Unknown / id-ordered sort → fall back to the picture id.
    return Number(getPictureId(img?.id)) || 0;
  }

  // A full refetch places every picture the view should show; under an open
  // lightbox it waits for the close (the lightbox-open deferral contract, §9.1)
  // so the filmstrip is never restructured mid-view. It is forced: the view's
  // key is unchanged, so the duplicate-fetch skip would drop it.
  function refetchOrDeferToLightboxClose() {
    if (lightboxOpen.value) {
      pendingLightboxGridRefresh.value = true;
      return;
    }
    preserveScrollOnNextFetch.value = true;
    debouncedFetchAllGridImages({ force: true });
  }

  // Each insert's row read in flight, with the ids a removal took out of the
  // grid while it ran. A removal that lands during the read (a delete, a
  // restore seen from the Scrapheap view) is newer than the row, so the row
  // must not put the card back. ImageGrid's removeImagesById reports here.
  const insertReadsInFlight = new Set();

  function noteImagesRemoved(ids) {
    for (const read of insertReadsInFlight) {
      for (const id of ids) {
        if (read.ids.has(id)) read.removed.add(id);
      }
    }
  }

  // Insert newly-added pictures into the grid at their sorted position without a
  // full reload. Always mutates lastFetchedGridImages then rebuilds, because the
  // v-for key embeds img.idx - splicing allGridImages directly would corrupt the
  // virtual-scroll window. Deferred to the pill while a streaming fetch is in
  // flight (that fetch writes allGridImages wholesale from a sized placeholder).
  // `options.highlight` (default true) drives the new-picture flash. A scrapheap
  // comeback passes false: the flash means "this was not here before", which is
  // the wrong story for a picture the user just undid the removal of.
  async function insertGridImagesById(ids, options = {}) {
    const highlight = options?.highlight !== false;
    const wanted = (Array.isArray(ids) ? ids : [])
      .map((id) => getPictureId(id))
      .filter((id) => id !== null);
    if (!wanted.length) return;

    // Character-likeness sort can't be positioned incrementally. The likeness
    // value is computed by a backend SQL function relative to the currently
    // selected similarity character (find_pictures_by_character_likeness_sql),
    // not stored on the picture, so it is NOT in the `fields=grid` projection
    // (the backend has no character context to compute it there). gridImageSortKey
    // therefore falls through to `score` and would splice the card at the wrong
    // position. Fall back to a full refetch, which DOES recompute likeness.
    if (isCharacterLikenessSortActive()) {
      refetchOrDeferToLightboxClose();
      return;
    }

    if (imagesLoading.value) {
      // A streaming fetch owns allGridImages wholesale; inserting now would be
      // clobbered. The caller (useGridRealtimeSync) routes these to the pill
      // instead while loading, so just bail.
      console.warn(
        "insertGridImagesById: skipped during in-flight grid fetch",
        wanted,
      );
      return;
    }

    const existing = new Set(
      (Array.isArray(lastFetchedGridImages.value)
        ? lastFetchedGridImages.value
        : []
      ).map((img) => getPictureId(img?.id)),
    );
    const toFetch = wanted.filter((id) => !existing.has(id));
    if (!toFetch.length) return;
    // Search results hold only the matches, in the search's order, and the id
    // read can check neither: run the search again.
    if (searchResultsActive.value) {
      refetchOrDeferToLightboxClose();
      return;
    }
    if (toFetch.length > MAX_INSERT_IDS) {
      refetchOrDeferToLightboxClose();
      return;
    }

    const loadEpoch = gridLoadEpoch.value;
    // Read through the view's own listing, so a picture the view does not
    // show (another person, a set it is not in, a filter it fails) is not
    // returned and so not inserted. The listing applies `id=` alongside
    // every filter it takes.
    const viewQuery = buildPictureIdsQueryParams();
    const read = { ids: new Set(toFetch), removed: new Set() };
    insertReadsInFlight.add(read);
    let fetched;
    try {
      const rows = await listPicturesByIds(toFetch, {
        fields: "grid",
        viewQuery,
      });
      fetched = Array.isArray(rows) ? rows : [];
      await rereadHeldStacks(fetched);
    } catch (e) {
      console.error("insertGridImagesById: grid metadata fetch failed", {
        ids: toFetch,
        error: e,
      });
      return;
    } finally {
      insertReadsInFlight.delete(read);
    }
    // A grid fetch started during the read (a search submitted, another view
    // picked, a reload) owns the rows now; these were read for the view before.
    if (gridLoadEpoch.value !== loadEpoch) return;
    if (!fetched.length) return;

    const descending = gridSortDescending.value;
    const isAfter = (a, b) => (descending ? a < b : a > b);
    const current = Array.isArray(lastFetchedGridImages.value)
      ? lastFetchedGridImages.value
      : [];
    const seen = new Set(current.map((img) => getPictureId(img?.id)));
    const arrivals = [];
    const inserted = [];
    for (const pic of fetched) {
      const picId = getPictureId(pic?.id);
      if (picId === null || seen.has(picId) || read.removed.has(picId)) {
        continue;
      }
      seen.add(picId);
      arrivals.push({ pic, key: gridImageSortKey(pic) });
      inserted.push(picId);
    }
    if (!inserted.length) return;

    // One stable sort and one merge give the order that inserting each arrival
    // before the first row sorting after it would, even when the rows on screen
    // are no longer in order: that first-row position only moves forward as the
    // key moves along the sort, so ties keep their reply order behind the rows
    // already there.
    arrivals.sort((x, y) =>
      isAfter(x.key, y.key) ? 1 : isAfter(y.key, x.key) ? -1 : 0,
    );
    const base = [];
    let next = 0;
    for (const img of current) {
      const key = gridImageSortKey(img);
      while (next < arrivals.length && isAfter(key, arrivals[next].key)) {
        base.push(arrivals[next].pic);
        next += 1;
      }
      base.push(img);
    }
    for (; next < arrivals.length; next += 1) base.push(arrivals[next].pic);

    lastFetchedGridImages.value = base;
    rebuildGridImagesFromLastFetch();
    if (highlight) triggerNewImageHighlight(inserted);
  }

  async function refreshSmartScoreForImage(imageId) {
    if (!imageId || !isSmartScoreSortActive()) return;
    const latestInfo = await fetchImageInfo(imageId, { smartScore: true });
    if (!latestInfo || Array.isArray(latestInfo)) return;

    const idx = allGridImages.value.findIndex((img) => img?.id === imageId);
    if (idx !== -1) {
      const current = allGridImages.value[idx] || {};
      const smartScore =
        typeof latestInfo.smartScore === "number"
          ? latestInfo.smartScore
          : null;
      if (current.smartScore === smartScore) {
        return;
      }
      await nextTick();
      await new Promise((resolve) => requestAnimationFrame(resolve));
      // Pass the TRUE smart score (number or null). repositionImageBySmartScore
      // derives its ordering key from the null rule and preserves null as the
      // card's displayed value - collapsing to 0 here would both mis-order the
      // card and show a fake 0.
      repositionImageBySmartScore(imageId, smartScore, latestInfo);
    }
  }

  // `previous` is the stored score where the caller knows it better than the
  // cards, which an undo under an open lightbox leaves as they were. `onRefused`
  // gets the scores to show instead, by picture id, where no newer one waits.
  async function applyScoresByEntries(entries, options = {}) {
    const { previous, onRefused, ...drawing } = options;
    if (!Array.isArray(entries) || !entries.length) return;

    const scores = new Map(
      entries.map(([id, score]) => [String(id), Number(score)]),
    );
    const entriesOf = (part) => part.map((key) => [key, scores.get(key)]);
    const { refused, error, cancelled } = await sendScores(scores, {
      rows: rows(),
      heldBy: (card) => (previous === undefined ? card?.score : previous),
      send: async (part) => {
        // Score updates are applied locally below (including score-sort
        // reordering), so the immediate WS gridVersion refresh would be
        // redundant and can clear current multi-selection in some paths. Skip
        // that next WS refresh. Only now: a rating that is never sent, as a
        // newer one replaced it, has no echo.
        skipNextWsRefresh.value = true;
        dropSkipIfUnchanged(
          await applyScores(Object.fromEntries(entriesOf(part))),
        );
      },
      onStored: (part) => drawScores(entriesOf(part), drawing),
    });
    if (cancelled) return false;
    if (refused.size) onRefused?.(refused);
    if (error) throw error;
    return true;
  }

  // A write that changed nothing (already so, or in the Scrapheap) sends no WS
  // echo to consume the skip, and it would eat the next real refresh.
  function dropSkipIfUnchanged(body) {
    if (!body?.updated_ids?.length) skipNextWsRefresh.value = false;
  }

  /** Put stored scores on the cards, and the cards where they now belong. */
  function drawScores(entries, options = {}) {
    const { updateSort = true, emitRefreshSidebar = true } = options;
    const scoreMap = new Map(
      entries.map(([id, score]) => [String(id), Number(score)]),
    );

    // The plain rows: this runs over the whole grid for every request of a
    // large selection.
    const withScores = (images) =>
      rawRows(images).map((img) => {
        if (!img || img.id == null) return img;
        const key = String(img.id);
        if (!scoreMap.has(key)) return img;
        return { ...img, score: scoreMap.get(key) };
      });

    // The fetched rows too, not only the cards: expanding or collapsing stacks
    // and a stack-count refresh rebuild the cards from these, and the WS echo
    // that would correct a stale value is skipped above. Without this a rating
    // made while the grid was still settling came back as the old score.
    if (Array.isArray(lastFetchedGridImages.value)) {
      lastFetchedGridImages.value = withScores(lastFetchedGridImages.value);
    }

    let updatedImages = withScores(allGridImages.value);

    if (updateSort && isScoreSortActive()) {
      const descending = gridSortDescending.value;
      updatedImages = updatedImages
        .slice()
        .sort((a, b) => {
          const aScore = a?.score ?? 0;
          const bScore = b?.score ?? 0;
          if (aScore === bScore) {
            const aIdx = a?.idx ?? 0;
            const bIdx = b?.idx ?? 0;
            return aIdx - bIdx;
          }
          return descending ? bScore - aScore : aScore - bScore;
        })
        .map((img, idx) => (img ? { ...img, idx } : img));
      allGridImages.value = updatedImages;
      invalidateVisibleThumbnailRanges();
    } else {
      allGridImages.value = updatedImages;
    }

    if (updateSort && isCharacterLikenessSortActive()) {
      preserveScrollOnNextFetch.value = true;
      debouncedFetchAllGridImages();
    }

    if (updateSort && isSmartScoreSortActive()) {
      preserveScrollOnNextFetch.value = true;
      debouncedFetchAllGridImages();
    }

    // The unscored filter is the one view a score can throw a picture out of.
    // Drop it here rather than refetching: scoring straight through a backlog
    // is the workflow this filter exists for, and a refetch per keystroke would
    // be both janky and needless. A score of 0 is still unscored (the filter is
    // `score IS NULL OR score = 0`), so only 1-5 leaves. With a score range
    // beside it the filter is "range or unscored", so a score inside the range
    // stays.
    if (filterStore.unscoredOnlyFilter && removeImagesById) {
      const min = filterStore.minScoreFilter;
      const max = filterStore.maxScoreFilter;
      const hasRange = min != null || max != null;
      const scoredIds = entries
        .filter(([, score]) => {
          const n = Number(score);
          if (n <= 0) return false;
          if (!hasRange) return true;
          return (min != null && n < min) || (max != null && n > max);
        })
        .map(([id]) => id);
      if (scoredIds.length) removeImagesById(scoredIds);
    }

    if (emitRefreshSidebar) {
      emit("refresh-sidebar");
    }
  }

  // Resolves false when the score was not stored or the session ended. A caller
  // holding its own copy (the lightbox) puts it back in `onRefused`, as for
  // setFavourite.
  async function applyScore(img, newScore, { previous, onRefused } = {}) {
    const imageId = img?.id;
    if (!imageId) {
      noticeStore.error(
        "Couldn't set that score - the picture id is missing.",
        {
          key: "score-missing-id",
        },
      );
      return false;
    }
    try {
      const sent = await applyScoresByEntries([[String(imageId), newScore]], {
        updateSort: false,
        emitRefreshSidebar: false,
        previous,
        onRefused,
      });
      if (!sent) return false;

      if (isScoreSortActive()) {
        if (lightboxOpen.value) {
          // Reordering the grid while the lightbox is open would break the
          // filmstrip. Defer the reposition until the lightbox closes.
          pendingLightboxGridRefresh.value = true;
        } else {
          repositionImageByScore(imageId);
        }
      }
      if (isCharacterLikenessSortActive()) {
        if (lightboxOpen.value) {
          pendingLightboxGridRefresh.value = true;
          return true;
        }
        preserveScrollOnNextFetch.value = true;
        debouncedFetchAllGridImages();
        return true;
      }
      if (isSmartScoreSortActive()) {
        if (lightboxOpen.value) {
          pendingLightboxGridRefresh.value = true;
          return true;
        }
        preserveScrollOnNextFetch.value = true;
        debouncedFetchAllGridImages();
        return true;
      }
    } catch (e) {
      console.error("Failed to set score", e);
      // Nothing was stored, so no WS echo comes to consume the skip, and it
      // would eat the next real refresh (as in setFavourite).
      skipNextWsRefresh.value = false;
      noticeStore.error(`Couldn't set that score. ${errorDetail(e)}`, {
        key: "score-set",
      });
      return false;
    }
    return true;
  }

  async function applyScoresForSelection(imageIds, targetScore) {
    const ids = Array.isArray(imageIds) ? imageIds.filter(Boolean) : [];
    if (!ids.length) return;
    if (!Number.isFinite(targetScore)) return;

    const gridById = new Map(
      allGridImages.value
        .filter((img) => img && img.id != null)
        .map((img) => [String(img.id), img]),
    );

    const scores = new Map();
    for (const id of ids) {
      const key = String(id);
      const img = gridById.get(key);
      if (!img) continue;
      const current = Number(img.score || 0);
      scores.set(key, toggleScore(current, targetScore));
    }

    if (!scores.size) return;

    const entriesOf = (part) => part.map((key) => [key, scores.get(key)]);
    const { stored, error, cancelled } = await sendScores(scores, {
      rows: rows(),
      heldBy: (card) => card?.score,
      send: async (part, batchId) => {
        // As in applyScoresByEntries: the scores are drawn here, not by a
        // refetch. Every request has its own echo to skip.
        skipNextWsRefresh.value = true;
        dropSkipIfUnchanged(
          await applyScores(Object.fromEntries(entriesOf(part)), { batchId }),
        );
      },
      // After every request, not after the last.
      onStored: (part) =>
        drawScores(entriesOf(part), {
          updateSort: false,
          emitRefreshSidebar: false,
        }),
    });
    if (cancelled) return;
    // The scores are on the cards. This moves the cards and refreshes the
    // sidebar, once for the whole selection.
    if (stored) drawScores([]);
    if (error) {
      console.error(
        `Failed to rate the selection: ${stored} of ${scores.size} stored`,
        error,
      );
      skipNextWsRefresh.value = false;
      noticeStore.error(
        `${
          stored
            ? `Rated only ${shareOf(stored, scores.size)}.`
            : "Couldn't set that score."
        } ${errorDetail(error)}`,
        { key: "score-set" },
      );
    }
  }

  // FAVOURITES
  // ============================================================
  // Drawn at once and put back with a notice if the server refuses. The WS
  // echo is skipped like a score's: the change is already on the cards.
  // Resolves false when nothing was stored or the session ended. A caller
  // holding its own copy (the lightbox) puts its heart back in `onRefused`.
  // Both options are as in applyScoresByEntries.
  async function setFavourite(imageIds, on, { previous, onRefused } = {}) {
    const keys = new Set(
      (imageIds ?? []).map((id) => getPictureId(id)).filter((id) => id !== null),
    );
    if (!keys.size || isReadOnly.value) return false;
    const mark = (values) => {
      const apply = (images) =>
        rawRows(images).map((img) => {
          const key = getPictureId(img?.id);
          return values.has(key)
            ? { ...img, favourite: values.get(key) }
            : img;
        });
      if (Array.isArray(lastFetchedGridImages.value)) {
        lastFetchedGridImages.value = apply(lastFetchedGridImages.value);
      }
      allGridImages.value = apply(allGridImages.value);
    };
    // "Favourites only" is the one view an unfavourite throws a picture out of.
    const dropUnhearted = (keysToDrop) => {
      if (filterStore.favouriteOnlyFilter) removeImagesById?.(keysToDrop);
    };
    const hearts = (part) => new Map(part.map((key) => [key, on]));
    const covers = [];
    const sending = sendHearts(hearts([...keys]), {
      rows: rows(),
      heldBy: (card) => previous ?? (card ? Boolean(card.favourite) : !on),
      send: async (part, batchId) => {
        skipNextWsRefresh.value = true;
        const body = await setPicturesFavourite(part.map(Number), on, {
          batchId,
        });
        dropSkipIfUnchanged(body);
        covers.push(...(body?.covers_changed ?? []));
      },
      // After every request, not after the last.
      onStored: (part, isOpen) => {
        const settled = part.filter((key) => !isOpen(key));
        // Again: the grid may have been fetched while the request waited.
        mark(hearts(settled));
        if (!on) dropUnhearted(settled);
      },
    });
    // Only now: sendHearts has read the stored hearts off the cards.
    mark(hearts([...keys]));
    const { stored, refused, changed, error, cancelled } = await sending;
    if (cancelled) return false;
    reportCoverChanges(covers);
    if (refused.size) {
      mark(refused);
      // An unheart stored while this heart waited had left them in view.
      dropUnhearted(changed.filter((key) => !refused.get(key)));
      onRefused?.(refused);
    }
    if (error) {
      console.error(
        `Failed to set favourite: ${stored} of ${keys.size} stored`,
        on,
        error,
      );
      skipNextWsRefresh.value = false;
      noticeStore.error(
        `${
          stored
            ? `${on ? "Favourited" : "Unfavourited"} only ${shareOf(stored, keys.size)}.`
            : `Couldn't ${on ? "favourite" : "unfavourite"} that.`
        } ${errorDetail(error)}`,
        { key: "favourite-set" },
      );
      if (!stored) return false;
    }
    // The sidebar's Favourites row carries a count, as a score's rows do.
    emit("refresh-sidebar");
    return true;
  }

  // Hearting a stacked picture makes it the cover (#3318). The cards in the
  // grid are the old leaders, so it refetches in place, and the receipt says
  // so with a way back. The WS echo is still skipped: this is the refresh.
  function refreshCovers() {
    preserveScrollOnNextFetch.value = true;
    debouncedFetchAllGridImages({ force: true });
  }

  function reportCoverChanges(changes) {
    if (!Array.isArray(changes) || !changes.length) return;
    refreshCovers();
    const many = changes.length > 1;
    noticeStore.push({
      level: "success",
      text: many
        ? `Favourited. It is now the cover of ${changes.length} stacks.`
        : "Favourited. It is now the cover of this stack.",
      key: "favourite-cover",
      action: {
        label: many ? "Keep the old covers" : "Keep the old cover",
        handler: () => restoreCovers(changes),
      },
    });
  }

  async function restoreCovers(changes) {
    // One press, one undo, however many stacks it covers.
    const batchId = newOperationBatchId();
    const results = await Promise.allSettled(
      changes.map((c) =>
        setStackMemberPosition(c.stack_id, c.previous_cover_id, 0, { batchId }),
      ),
    );
    const failed = results.filter((r) => r.status === "rejected");
    if (failed.length) {
      console.error("Failed to restore stack covers", changes, failed);
      noticeStore.error(
        `Couldn't put back ${failed.length} of ${changes.length} old cover${
          changes.length > 1 ? "s" : ""
        }. ${errorDetail(failed[0].reason)}`,
        { key: "favourite-cover-restore" },
      );
    }
    refreshCovers();
  }

  /** Favourite a mixed selection, unfavourite one that is all favourites. */
  function toggleFavourite(imageIds) {
    const keys = new Set((imageIds ?? []).map((id) => getPictureId(id)));
    const rows = allGridImages.value.filter((img) =>
      keys.has(getPictureId(img?.id)),
    );
    const allFavourite = rows.length > 0 && rows.every((img) => img.favourite);
    return setFavourite(imageIds, !allFavourite);
  }

  // ============================================================

  return {
    setScore,
    setFavourite,
    toggleFavourite,
    setGuestScore,
    handleGuestConsentAccepted,
    handleGuestConsentRejected,
    fetchGuestScores,
    initGuestSession,
    isScoreSortActive,
    isCharacterLikenessSortActive,
    isSmartScoreSortActive,
    gridSortDescending,
    getGridSmartScoreValue,
    smartScoreSortKey,
    invalidateVisibleThumbnailRanges,
    gridImageSortKey,
    insertGridImagesById,
    noteImagesRemoved,
    refreshSmartScoreForImage,
    applyScoresByEntries,
    applyScore,
    applyScoresForSelection,
  };
}
