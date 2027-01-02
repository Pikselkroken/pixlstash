import { computed, nextTick } from "vue";
import { isReadOnly, newOperationBatchId } from "../utils/apiClient";
import {
  applyScores,
  getGuestScores,
  listPicturesByIds,
  setPicturesFavourite,
  submitGuestScores,
} from "../api/pictures";
import { setStackMemberPosition } from "../api/stacks";
import { getPictureId } from "../utils/media.js";
import { toggleScore } from "../utils/utils.js";
import { useSortStore } from "../stores/useSortStore";
import { useFilterStore } from "../stores/useFilterStore";
import { useNoticeStore } from "../stores/useNoticeStore";
import { errorDetail } from "../utils/apiError";
import { reducedMotion } from "../utils/reducedMotion.js";

// The most new pictures one insert reads by id. Every id goes into one query
// string, which the server refuses above about 64 KiB and the dev proxy above
// 16 KB; 1000 ids of up to 8 digits come to about 12 KB.
const MAX_INSERT_IDS = 1000;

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
  // Picture id -> { token, saved }: the latest score press on it still waiting
  // for the server, and the score last known to be stored, which a refusal
  // puts back.
  const pendingScorePress = new Map();

  // SCORING
  // ============================================================
  async function setScore(img, n) {
    if (isReadOnly.value) {
      setGuestScore(img, n);
      return;
    }
    const newScore = toggleScore(img.score, n);
    applyScore(img, newScore);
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

  function repositionImageByScore(imageId, newScore) {
    const items = allGridImages.value.slice();
    const dId = getPictureId(imageId);
    const currentIndex = items.findIndex(
      (item) => getPictureId(item?.id) === dId,
    );
    if (currentIndex === -1) return;

    const target = items[currentIndex];
    target.score = newScore;
    const targetScore = newScore ?? 0;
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

  async function applyScoresByEntries(entries, options = {}) {
    const { updateSort = true, emitRefreshSidebar = true } = options;
    if (!Array.isArray(entries) || !entries.length) return;

    // Score updates are applied locally below (including score-sort reordering),
    // so the immediate WS gridVersion refresh would be redundant and can clear
    // current multi-selection in some paths. Skip that next WS refresh.
    skipNextWsRefresh.value = true;

    const scoresPayload = {};
    for (const [id, score] of entries) {
      scoresPayload[String(id)] = Number(score);
    }

    const scoreMap = new Map(
      entries.map(([id, score]) => [String(id), Number(score)]),
    );

    // valueOf(key, img) gives the score a listed picture's row should hold.
    const withScores = (images, valueOf) =>
      images.map((img) => {
        if (!img || img.id == null) return img;
        const key = String(img.id);
        if (!scoreMap.has(key)) return img;
        const score = valueOf(key, img);
        return score === img.score ? img : { ...img, score };
      });

    // The fetched rows too, not only the cards: expanding or collapsing stacks
    // and a stack-count refresh rebuild the cards from these, and the WS echo
    // that would correct a stale value is skipped above. Without this a rating
    // made while the grid was still settling came back as the old score.
    const mark = (valueOf) => {
      if (Array.isArray(lastFetchedGridImages.value)) {
        lastFetchedGridImages.value = withScores(
          lastFetchedGridImages.value,
          valueOf,
        );
      }
      allGridImages.value = withScores(allGridImages.value, valueOf);
    };

    // Drawn before the server answers, as a heart is, so a second press on a
    // slow link toggles from the stars on screen. Each picture remembers its
    // latest press: only that one's answer writes or puts back its stars, so
    // an earlier answer that comes back late changes nothing. What a refusal
    // puts back is the last stored score, not an earlier press still waiting.
    const token = {};
    const before = new Map();
    for (const img of [
      ...(lastFetchedGridImages.value || []),
      ...allGridImages.value,
    ]) {
      if (img?.id != null && scoreMap.has(String(img.id))) {
        before.set(String(img.id), img.score);
      }
    }
    for (const key of scoreMap.keys()) {
      const waiting = pendingScorePress.get(key);
      pendingScorePress.set(key, {
        token,
        saved: waiting ? waiting.saved : before.get(key),
      });
    }
    const owns = (key) => pendingScorePress.get(key)?.token === token;
    const ownRows = (valueOf) => (key, img) =>
      owns(key) ? valueOf(key) : img.score;
    const release = () => {
      for (const key of scoreMap.keys()) {
        if (owns(key)) pendingScorePress.delete(key);
      }
    };
    mark((key) => scoreMap.get(key));

    try {
      await applyScores(scoresPayload);
    } catch (e) {
      mark(ownRows((key) => pendingScorePress.get(key).saved));
      release();
      throw e;
    }
    // Stored now, so a later press that is refused comes back to this score.
    for (const key of scoreMap.keys()) {
      const waiting = pendingScorePress.get(key);
      if (waiting) waiting.saved = scoreMap.get(key);
    }
    const latest = [...scoreMap.keys()].every(owns);
    // Again after the wait: a refetch that landed meanwhile may hold the old
    // score.
    mark(ownRows((key) => scoreMap.get(key)));
    release();

    let updatedImages = allGridImages.value;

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
    return latest;
  }

  // Resolves false when the score was not stored, so a caller holding its own
  // copy (the lightbox) can put it back, as setFavourite does.
  async function applyScore(img, newScore) {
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
      // Suppress the WS-driven gridVersion reload that the score apply triggers;
      // the score update is already applied locally by applyScoresByEntries.
      skipNextWsRefresh.value = true;
      // False when a later press is still waiting: that one moves the card.
      const latest = await applyScoresByEntries([[String(imageId), newScore]], {
        updateSort: false,
        emitRefreshSidebar: false,
      });

      if (latest && isScoreSortActive()) {
        if (lightboxOpen.value) {
          // Reordering the grid while the lightbox is open would break the
          // filmstrip. Defer the reposition until the lightbox closes.
          pendingLightboxGridRefresh.value = true;
        } else {
          repositionImageByScore(imageId, newScore);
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

    const entries = [];
    for (const id of ids) {
      const key = String(id);
      const img = gridById.get(key);
      if (!img) continue;
      const current = Number(img.score || 0);
      const nextScore = toggleScore(current, targetScore);
      entries.push([key, nextScore]);
    }

    if (!entries.length) return;

    await applyScoresByEntries(entries, {
      updateSort: true,
      emitRefreshSidebar: true,
    });
  }

  // FAVOURITES
  // ============================================================
  // Drawn at once and put back with a notice if the server refuses. The WS
  // echo is skipped like a score's: the change is already on the cards.
  // Resolves false when nothing was stored, so a caller holding its own copy
  // (the lightbox) can put its heart back too.
  async function setFavourite(imageIds, on) {
    const keys = new Set(
      (imageIds ?? []).map((id) => getPictureId(id)).filter((id) => id !== null),
    );
    if (!keys.size || isReadOnly.value) return false;
    const before = new Map();
    for (const img of allGridImages.value) {
      const key = getPictureId(img?.id);
      if (keys.has(key)) before.set(key, Boolean(img.favourite));
    }
    const mark = (valueOf) => {
      const apply = (images) =>
        images.map((img) => {
          const key = getPictureId(img?.id);
          return keys.has(key) ? { ...img, favourite: valueOf(key) } : img;
        });
      if (Array.isArray(lastFetchedGridImages.value)) {
        lastFetchedGridImages.value = apply(lastFetchedGridImages.value);
      }
      allGridImages.value = apply(allGridImages.value);
    };
    mark(() => on);
    skipNextWsRefresh.value = true;
    try {
      const body = await setPicturesFavourite([...keys].map(Number), on);
      // Nothing changed (already so, or in the Scrapheap): no WS echo comes
      // back to consume the skip, and it would eat the next real refresh.
      if (!body?.updated_ids?.length) skipNextWsRefresh.value = false;
      reportCoverChanges(body?.covers_changed);
    } catch (e) {
      console.error("Failed to set favourite", [...keys], on, e);
      skipNextWsRefresh.value = false;
      mark((key) => before.get(key) ?? !on);
      noticeStore.error(
        `Couldn't ${on ? "favourite" : "unfavourite"} that. ${errorDetail(e)}`,
        { key: "favourite-set" },
      );
      return false;
    }
    // "Favourites only" is the one view an unfavourite throws a picture out of.
    if (!on && filterStore.favouriteOnlyFilter && removeImagesById) {
      removeImagesById([...keys]);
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
