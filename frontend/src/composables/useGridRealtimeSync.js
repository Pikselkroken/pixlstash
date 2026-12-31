// useGridRealtimeSync - owns the WebSocket → grid update decision table.
//
// App.vue keeps only the socket lifecycle (connect / reconnect / close /
// set_filters). Every incoming message is handed to `handleMessage(payload)`
// here, which decides between:
//   - suppressing an echo of this tab's own optimistic op,
//   - a targeted in-place op (insert / refresh / reposition / remove),
//   - raising one of the two pills (new pictures / sort changed externally),
//   - or, rarely, a logged full reload.
//
// The DECISION is synchronous and returns a `{ action, reason }` descriptor.
// The grid SIDE-EFFECTS it implies (insert / per-id refresh / remove / pill)
// are not applied inline: they are accumulated into per-category buffers and
// flushed once per short coalescing window (see the coalescer below). A burst
// of N foreign events therefore collapses into one batched insert, one batched
// per-id refresh pass, and one batched remove - not N fetch+rebuild cycles.
//
// All dependencies (stores, grid imperative API, predicates, scheduler, logger)
// are injected so the decision table can be unit-tested without a real grid or a
// live Pinia instance. The default `schedule` flushes synchronously so unit
// tests see side-effects immediately; App.vue passes a real debounce.

const TARGETED = "targeted";
const PILL = "pill";
const SUPPRESSED = "suppressed";
const RELOAD = "reload";
const DEFERRED = "deferred";
const IGNORED = "ignored";

// Above this many ids, the per-id targeted-update loop (one /metadata +
// thumbnail fetch each) becomes a fetch storm. A foreign-tab "set project on
// 400 pictures" or "apply scores" lands here; doing one reload (or deferring it
// under an open lightbox) is cheaper than hundreds of single-card refreshes.
// Applied to the COALESCED batch, not to a single event - a window that
// accumulates >50 distinct ids escalates to one reload.
const MAX_TARGETED_UPDATE = 50;

// Server-computed sort fields whose value the originating tab can only guess
// optimistically; even an own-origin echo for these needs a single-card
// reconcile under the matching sort so the optimistic guess can't diverge from
// server truth.
const SERVER_COMPUTED_SORT_FIELDS = new Set([
  "smart_score",
  "character_likeness",
]);

// "Card-content" fields change how a card *renders* (its overlays / icons) but
// never its sort or filter position - by construction they are not
// view-affecting, so they must never reshuffle the grid or raise a pill. The
// card still needs a targeted in-place metadata refresh so the new content shows
// without a full reload. `detections` is the canonical case: the grid draws
// object boxes from `img.detections` (ImageGrid.getDetectionBboxOverlays, gated
// on the `showDetections` prop), and a user-triggered Segment completes the same
// way for every tab regardless of who started it.
// `pixels` belongs here for the same reason: an in-place rotate (or the undo of
// one) rewrites the file and therefore the card's thumbnail, while its sort and
// filter position are untouched - a turned photo does not move in the grid. It
// needs one thing `detections` does not, handled at the branch below: the
// thumbnail URL lives on the batch-thumbnail endpoint, not on /metadata, so a
// card refresh alone repaints the pre-rotate bitmap.
// `faces` (Detect faces again) is the same case for the face boxes.
const CARD_CONTENT_FIELDS = new Set([
  "detections",
  "faces",
  "pixels",
  "orientation",
]);

// Stack membership. `stack_count` is the number of LIVE members a card's stack
// badge renders, and it is the one facet neither of the branches above can
// repair: it is derived per stack by the listing endpoint rather than stored on
// the picture, so it is absent from the `/pictures/{id}/metadata` read that
// `refreshGridImage` performs. A "Keep cover only" that moves four of five
// members changes exactly this and nothing else about the cover, which is how a
// collapsed stack kept rendering "5" around a picture that was on its own.
//
// Normally it is not a sort field, so it gets a targeted facet refresh for
// every origin. The one exception is STACK_UPDATED_AT: the membership edit that
// produced this event also advanced the stack timestamp, so that active sort
// requires a grid reorder rather than a badge-only refresh.
//
// `stack_id` rides with it when the membership itself moved: pictures were
// stacked, merged or unstacked by the stacks routes. A badge patch cannot show
// that, because cards have to fold away or appear. The acting tab refetches
// its own grid after the write, so only the other tabs re-read theirs. An undo
// or redo sends it with no origin: no tab's grid holds what it put back, the
// one that pressed it included (#4015).
//
// `stack_position` is a reorder: the same re-read for the other tabs, since the
// cover may have changed, and nothing at all for the tab that made the move.
const STACK_FACET_FIELDS = new Set([
  "stack_count",
  "stack_id",
  "stack_position",
]);

// `set_ids` is the other listing-only card value: the sets a card draws as
// tabs. They get one batched re-read for every origin, the own tab's undo
// included. `project_ids` says that pictures joined or left a project, and
// `character_ids` that they were given to or taken from a person; no card draws
// those. A view that picks its pictures by one of them can gain and lose cards,
// so there another window's change re-reads the view and an external one offers
// a refresh.
const MEMBERSHIP_FIELDS = new Set(["set_ids", "project_ids", "character_ids"]);

function isStackUpdatedSortValue(value) {
  return String(value || "").toUpperCase() === "STACK_UPDATED_AT";
}

function asPictureIds(payload) {
  return Array.isArray(payload?.picture_ids) ? payload.picture_ids : [];
}

function normaliseSource(payload) {
  // `picture_imported`'s source migrates from "user" to "ui"; accept both.
  const source = payload?.source;
  if (source === "ui" || source === "user") return "ui";
  if (source === "external") return "external";
  // No source → treat as external (the conservative default for unattributed
  // background work).
  return "external";
}

// The wire values for `change_kind`, mirroring the backend's
// `WsBroadcasterMixin.CHANGE_KINDS` allowlist. The two are ONE contract: the
// backend silently drops a kind missing from its tuple, and this function
// silently degrades a kind missing from this set to "updated" - which for a
// lifecycle change leaves a stale, 404-clickable card behind. Never add a value
// on one side only.
//
// `restored` is a scrapheap comeback (undo of a move-to-Scrapheap, or
// POST /pictures/scrapheap/restore). It is deliberately NOT `added`: both put a
// card back, but only `added` means "new to the vault", and the sidebar reads
// that difference - it raises its NEW marker for an import and must not for a
// picture that has been in the library all along.
const CHANGE_KINDS = new Set(["added", "updated", "removed", "restored"]);

function resolveChangeKind(payload) {
  const kind = payload?.change_kind;
  if (CHANGE_KINDS.has(kind)) return kind;
  // `picture_imported` is implicitly an addition.
  if (payload?.type === "picture_imported") return "added";
  return "updated";
}

// Default scheduler: run the flush synchronously. Keeps the composable's
// side-effects observable in the same tick for unit tests; App.vue overrides
// this with a real debounce so production coalesces across a window.
function createSyncScheduler() {
  return {
    schedule(flush) {
      flush();
    },
    cancel() {},
  };
}

/**
 * @param {Object} deps
 * @param {() => string|null} deps.getMyClientId   Active tab's client id.
 * @param {Object} deps.grid                        Imperative grid API (the ImageGrid template-ref's exposed methods, or spies in tests). Expected: insertGridImagesById, refreshGridImage, refreshSmartScoreForImage, refreshStackFacets, refreshSetIds, applyRotatedCards, refetchInPlace, removeImagesById, isImagesLoading, isSearchResultsActive, hasPendingGridImages, isLightboxOpen, markLightboxDeferredRefresh, leaveDeletedLightboxPictures, isScrapheapView.
 * @param {Object} deps.wsStore                     useWsStore instance (pill ids + setters).
 * @param {(fields: string[]) => boolean} deps.pictureChangeAffectsView
 * @param {() => boolean} deps.viewReadsRatingOrFaces
 * @param {(fields: string[]) => boolean} deps.viewSelectsOnMembership
 * @param {() => string} deps.getSelectedSort       Active sort key (e.g. "SMART_SCORE", "DATE_TAKEN").
 * @param {Object} [deps.logger]                    console-like; defaults to console.
 * @param {() => void} [deps.reload]                Full-reload fallback.
 * @param {() => void} [deps.refreshSidebar]        Sidebar picture-count refresh.
 * @param {{schedule: (flush: () => void) => void, cancel: () => void}} [deps.scheduler]  Coalescing scheduler; defaults to synchronous flush (unit tests). App.vue passes a debounce.
 */
export function useGridRealtimeSync(deps) {
  const {
    getMyClientId,
    grid,
    wsStore,
    pictureChangeAffectsView,
    viewReadsRatingOrFaces,
    viewSelectsOnMembership,
    getSelectedSort,
    logger = console,
    reload = () => {},
    refreshSidebar = () => {},
    scheduler = createSyncScheduler(),
  } = deps;

  // --- Coalescing buffers -------------------------------------------------
  // Accumulated across one window, then applied once per category on flush.
  // Ordering correctness: a remove supersedes a prior add/update of the same id
  // (and vice-versa) by mutating these buffers at enqueue time, so an add→remove
  // of the same id inside the window nets out to a remove (and remove→add to an
  // add), never both.
  let addedIds = new Set();
  let restoredIds = new Set(); // scrapheap comebacks - inserted without the flash
  let updatedFields = new Map(); // id -> Set<field>
  let removedIds = new Set();
  let arrivedIds = new Set(); // Scrapheap view only - re-read after the removal
  // Ids whose removal or pill comes from reading a `restored` (or a pending
  // arrival) from the Scrapheap view's side. They apply only if the grid still
  // shows that view at flush: after a switch to the library, a restored
  // picture belongs on screen. A plain removal stays right in any view. One
  // set per effect, so a later library pill for the same id is not dropped
  // with the obsolete Scrapheap removal.
  let scrapheapRemovedIds = new Set();
  let scrapheapPillIds = new Set();
  let sawRemove = false; // a removal event arrived this window (even empty-id)
  let addPillIds = new Set(); // → "New pictures" pill
  let sortPillIds = new Set(); // → "View changed externally" pill
  let flushScheduled = false;

  function resetBuffers() {
    addedIds = new Set();
    restoredIds = new Set();
    updatedFields = new Map();
    removedIds = new Set();
    arrivedIds = new Set();
    scrapheapRemovedIds = new Set();
    scrapheapPillIds = new Set();
    sawRemove = false;
    addPillIds = new Set();
    sortPillIds = new Set();
  }

  function ensureFlushScheduled() {
    if (flushScheduled) return;
    flushScheduled = true;
    scheduler.schedule(flushCoalesced);
  }

  function enqueueAdded(ids) {
    for (const id of ids) {
      removedIds.delete(id);
      restoredIds.delete(id);
      addedIds.add(id);
    }
    ensureFlushScheduled();
  }

  // A comeback, not an arrival. Buffered apart from `addedIds` for exactly one
  // reason: the insert must not fire the grid's new-picture highlight. That
  // flash means "this was not here before", and strobing a 40-picture undo with
  // it tells the user the wrong story about pictures they just asked to have
  // back. The confirmation is the receipt, which has already flipped to
  // "Undone: …" with a Redo.
  function enqueueRestored(ids) {
    for (const id of ids) {
      removedIds.delete(id);
      if (addedIds.has(id)) continue; // a genuine add in the same window wins
      restoredIds.add(id);
    }
    ensureFlushScheduled();
  }

  function enqueueUpdated(ids, fields) {
    for (const id of ids) {
      if (removedIds.has(id)) continue; // a pending remove wins
      let set = updatedFields.get(id);
      if (!set) {
        set = new Set();
        updatedFields.set(id, set);
      }
      for (const f of fields) set.add(f);
    }
    ensureFlushScheduled();
  }

  function enqueueRemoved(ids, { scrapheapView = false } = {}) {
    sawRemove = true;
    for (const id of ids) {
      addedIds.delete(id);
      restoredIds.delete(id);
      updatedFields.delete(id);
      arrivedIds.delete(id);
      removedIds.add(id);
      if (scrapheapView) scrapheapRemovedIds.add(id);
      else scrapheapRemovedIds.delete(id);
    }
    ensureFlushScheduled();
  }

  // A picture that went INTO the Scrapheap, seen from the Scrapheap view - or
  // one that left it for good, because `removed` announces a permanent delete
  // too. Both start as a removal; the flush then asks the view's own listing
  // for the ids, which returns a picture in the Scrapheap and not a purged one.
  function enqueueScrapheapArrival(ids) {
    sawRemove = true;
    for (const id of ids) {
      addedIds.delete(id);
      restoredIds.delete(id);
      updatedFields.delete(id);
      removedIds.add(id);
      scrapheapRemovedIds.delete(id);
      arrivedIds.add(id);
    }
    ensureFlushScheduled();
  }

  function enqueueAddPill(ids) {
    for (const id of ids) addPillIds.add(id);
    ensureFlushScheduled();
  }

  function enqueueSortPill(ids, { scrapheapView = false } = {}) {
    for (const id of ids) {
      sortPillIds.add(id);
      if (scrapheapView) scrapheapPillIds.add(id);
      else scrapheapPillIds.delete(id);
    }
    ensureFlushScheduled();
  }

  // Apply one window's worth of accumulated intents. Removes run first so a
  // late add/update for an id that was also removed can't resurrect a card the
  // server deleted; the enqueue-time bookkeeping above already keeps the three
  // buffers disjoint, this is just defensive ordering.
  function flushCoalesced() {
    flushScheduled = false;
    // A Scrapheap-view decision queued before the user left that view no
    // longer describes the grid on screen; the new view's own fetch already
    // shows the right state. A re-read would insert a Scrapheap picture there.
    const leftScrapheap =
      (scrapheapRemovedIds.size > 0 ||
        scrapheapPillIds.size > 0 ||
        arrivedIds.size > 0) &&
      grid.isScrapheapView?.() !== true;
    const keepIn = (scoped) => (id) => !leftScrapheap || !scoped.has(id);
    const removed = [...removedIds].filter(keepIn(scrapheapRemovedIds));
    const arrived = leftScrapheap ? [] : [...arrivedIds];
    const hadRemove = sawRemove;
    const added = [...addedIds];
    const restored = [...restoredIds];
    const updated = [...updatedFields.entries()];
    const addPill = [...addPillIds];
    const sortPill = [...sortPillIds].filter(keepIn(scrapheapPillIds));
    resetBuffers();

    // Apply removals whenever a removal event arrived, even with no ids: an
    // empty-id removal still signals the grid (matching the un-coalesced
    // contract) and the call is a harmless no-op there.
    if (hadRemove) {
      grid.removeImagesById?.(removed);
      // The lightbox navigates its own frozen sequence, so a picture removed
      // elsewhere stayed on screen as if it were still in the library, and
      // took ratings, tags and descriptions without a word. Step past it the
      // way a delete made in the lightbox does.
      if (removed.length && isLightboxOpen()) {
        grid.leaveDeletedLightboxPictures?.(removed);
      }
    }
    if (added.length) {
      grid.insertGridImagesById?.(added);
    }
    if (restored.length) {
      // Idempotent: ids still mounted as ghosts are already in the grid's base
      // list, so this is a no-op for them and only the ghost flag clears.
      grid.insertGridImagesById?.(restored, { highlight: false });
    }
    if (arrived.length) {
      // After the removal above, so a purged card is gone and a moved one is
      // read back in.
      grid.insertGridImagesById?.(arrived, { highlight: false });
    }
    // The MAX_TARGETED_UPDATE escalation applies to the COALESCED batch: a
    // window that accreted >50 distinct per-id refreshes is a fetch storm, so
    // collapse it into one reload (or defer under an open lightbox) instead of
    // the per-id loop.
    if (updated.length > MAX_TARGETED_UPDATE) {
      reloadOrDefer("coalesced-updated-too-large");
    } else {
      for (const [id, fields] of updated) {
        applyTargetedUpdate(id, [...fields]);
      }
    }
    if (addPill.length) {
      wsStore.addPendingExternalImportIds?.(addPill);
    }
    if (sortPill.length) {
      wsStore.addSortChangedExternalIds?.(sortPill);
    }
  }

  function isLightboxOpen() {
    return grid.isLightboxOpen?.() === true;
  }

  // While the lightbox is open the grid sequence is frozen for
  // navigation (see Lightbox's frozen filmstrip). A pill would either flash
  // a "sort order changed" / "new pictures" prompt for the user's own in-lightbox
  // edits or reshuffle the grid under them. Instead, flag a deferred in-place
  // reconcile that ImageGrid.closeLightbox() runs on close (refetch → re-filter +
  // re-sort), and raise no pill. Returns true when the change was deferred.
  function deferWhileLightboxOpen() {
    if (!isLightboxOpen()) return false;
    grid.markLightboxDeferredRefresh?.();
    return true;
  }

  // A change we can't (or shouldn't) apply with a targeted op: an untargetable
  // empty-id add/update, or a batch too large for the per-id loop. Reload the
  // grid, or defer that reload to lightbox close so we never reshuffle the grid
  // under the lightbox. Returns a `{ action, reason }` descriptor.
  function reloadOrDefer(reason) {
    if (deferWhileLightboxOpen()) {
      logger.warn?.(
        `useGridRealtimeSync: deferring grid reload under open lightbox (${reason})`,
      );
      return { action: DEFERRED, reason: `${reason}-lightbox-deferred` };
    }
    logger.warn?.(`useGridRealtimeSync: full grid reload (${reason})`);
    reload();
    return { action: RELOAD, reason };
  }

  function isSmartScoreSort() {
    return String(getSelectedSort() || "").includes("SMART_SCORE");
  }

  function isLikenessSort() {
    const sort = String(getSelectedSort() || "");
    return sort.includes("CHARACTER_LIKENESS") || sort.includes("LIKENESS");
  }

  // True when one of the changed fields is a server-computed sort field that is
  // also the active sort - the only case where an own-origin echo still needs a
  // single-card reconcile.
  function fieldsAreActiveServerSort(fields) {
    if (!Array.isArray(fields) || !fields.length) return false;
    return fields.some((field) => {
      if (!SERVER_COMPUTED_SORT_FIELDS.has(field)) return false;
      if (field === "smart_score") return isSmartScoreSort();
      if (field === "character_likeness") return isLikenessSort();
      return false;
    });
  }

  // True when every changed field is a card-content-only field (and there is at
  // least one). The CARD_CONTENT_FIELDS are, by construction, not
  // view-affecting, so this can be handled uniformly for all origins with a
  // targeted in-place refresh.
  //
  // `file_path` joins them only beside `pixels`, and only where the view does
  // not select on it (anywhere but a folder view): a layout move is the same
  // card with a new thumbnail URL, which only the `pixels` branch re-reads. In
  // a folder view the move can take the card out of the view, so it keeps the
  // ordinary dispatch.
  function fieldsAreCardContentOnly(fields) {
    if (!Array.isArray(fields) || !fields.length) return false;
    const movedFileRepaints =
      fields.includes("pixels") && !pictureChangeAffectsView(["file_path"]);
    return fields.every(
      (field) =>
        CARD_CONTENT_FIELDS.has(field) ||
        (field === "file_path" && movedFileRepaints),
    );
  }

  // True when every changed field is a stack facet (and there is at least one).
  // Mixed fields deliberately fall through to the ordinary dispatch: a cover
  // that also gained a score needs the sort treatment its own announcement
  // carries, which is why the backend emits the stack change as an event of its
  // own rather than widening the metadata one.
  function fieldsAreStackFacetsOnly(fields) {
    if (!Array.isArray(fields) || !fields.length) return false;
    return fields.every((field) => STACK_FACET_FIELDS.has(field));
  }

  // Reconcile a single card under the active sort. The WS event never carries
  // the new server-computed value, so for smart-score we fetch-then-reposition
  // (refreshSmartScoreForImage does both with the true value); otherwise we
  // just refresh the card's metadata in place.
  function reconcileServerSortField(id, fields) {
    if (fields.includes("smart_score") && isSmartScoreSort()) {
      grid.refreshSmartScoreForImage?.(id);
      return;
    }
    grid.refreshGridImage?.(id);
  }

  function applyTargetedUpdate(id, fields) {
    if (fields.includes("smart_score") && isSmartScoreSort()) {
      // Fetch the true smart_score and reposition off it.
      grid.refreshSmartScoreForImage?.(id);
      return;
    }
    // The picture's own BYTES changed - an in-place rotate, or an undo/redo of
    // one arriving over the socket. The card is the same card, but its thumbnail
    // URL has to be re-read, and `refreshGridImage` cannot do it: the metadata
    // endpoint carries no thumbnail URL, so on its own it repaints the
    // pre-rotate bitmap. Same reasoning as `stack_count` - a listing-only value
    // a per-card metadata read cannot repair.
    if (fields.includes("pixels")) {
      void grid.applyRotatedCards?.([id]);
      return;
    }
    // Any other change (incl. a score change): refresh the card's metadata in
    // place. refreshGridImage re-fetches so the new value is reflected.
    grid.refreshGridImage?.(id);
  }

  // --- Scrapheap comeback (any origin) ------------------------------------
  // A `restored` event puts cards BACK. The insert is idempotent by
  // construction: `insertGridImagesById` skips ids already in
  // `lastFetchedGridImages`, so a tile still mounted as a ghost (its undo
  // receipt was live when the undo landed) is left exactly where it is and only
  // the ghost flag clears, while a tile whose ghost window had already elapsed -
  // or that was never ghosted, because the undo came from the toolbar, the
  // lightbox or Ctrl+Z long after the fact - is fetched and re-inserted at its
  // sorted position. One path, both cases, no refetch flash for the live one.
  /**
   * Put newly-imported pictures into the grid, for own-origin and foreign-ui
   * alike. Shared because an own-origin `added` is NOT a true echo: see
   * `handleOwnOrigin`.
   */
  function applyAdded(originLabel, pictureIds) {
    if (deferWhileLightboxOpen()) {
      return {
        action: TARGETED,
        reason: `${originLabel}-added-lightbox-deferred`,
      };
    }
    if (grid.isImagesLoading?.()) {
      // Streaming fetch owns allGridImages; defer to the pill.
      enqueueAddPill(pictureIds);
      return { action: PILL, reason: `${originLabel}-added-during-load` };
    }
    if (grid.isSearchResultsActive?.()) {
      // Search results hold only the matches, in the search's order, which an
      // insert cannot tell: the pill's click runs the search again.
      enqueueAddPill(pictureIds);
      return { action: PILL, reason: `${originLabel}-added-during-search` };
    }
    enqueueAdded(pictureIds);
    return { action: TARGETED, reason: `${originLabel}-added` };
  }

  function applyRestored(originLabel, pictureIds) {
    if (!pictureIds.length) {
      // "Restore everything" broadcasts no ids (see the restore endpoint), so
      // there is nothing to target; the per-id ops below would be silent no-ops
      // and the comeback would never show.
      return reloadOrDefer(`${originLabel}-restored-untargetable-empty-ids`);
    }
    if (deferWhileLightboxOpen()) {
      // Same contract as an add (§9.1): never restructure the grid under the
      // frozen filmstrip. closeLightbox() reconciles.
      return {
        action: TARGETED,
        reason: `${originLabel}-restored-lightbox-deferred`,
      };
    }
    if (grid.isImagesLoading?.()) {
      // A streaming fetch owns `allGridImages` wholesale and an insert into it
      // would be clobbered. Raise the "view changed" pill rather than dropping
      // the comeback - deliberately NOT the "new pictures" pill, whose copy
      // would call a restored picture new.
      enqueueSortPill(pictureIds);
      return { action: PILL, reason: `${originLabel}-restored-during-load` };
    }
    enqueueRestored(pictureIds);
    return { action: TARGETED, reason: `${originLabel}-restored` };
  }

  // --- A lifecycle change seen from the Scrapheap view --------------------
  // The Scrapheap view lists what the rest of the app has lost, so the two
  // lifecycle kinds point the other way there: `restored` takes a card OUT of
  // this view, and `removed` brings one IN (a move to the Scrapheap, its redo,
  // the undo of a restore) or takes it out for good (a permanent delete). The
  // per-origin handlers below read both kinds from the library's side, which
  // left a restored picture on screen here and never showed a returning one.
  // An external `removed` keeps the plain removal: the retention purge is its
  // common case, and the external contract never inserts under the user.
  function handleScrapheapView(changeKind, pictureIds, fromUi) {
    if (changeKind === "restored") {
      if (!pictureIds.length) {
        // A restore-all names no ids.
        return reloadOrDefer("scrapheap-view-restored-untargetable-empty-ids");
      }
      enqueueRemoved(pictureIds, { scrapheapView: true });
      if (grid.isImagesLoading?.()) {
        // A streaming fetch owns `allGridImages` and may still hand back the
        // card the removal above took out, so raise the pill as well.
        enqueueSortPill(pictureIds, { scrapheapView: true });
        return { action: PILL, reason: "scrapheap-view-restored-during-load" };
      }
      return { action: TARGETED, reason: "scrapheap-view-restored" };
    }
    if (!fromUi || !pictureIds.length) {
      enqueueRemoved(pictureIds);
      return { action: TARGETED, reason: "scrapheap-view-removed" };
    }
    if (deferWhileLightboxOpen()) {
      // A purged card still goes; closeLightbox() refetches the rest (§9.1).
      enqueueRemoved(pictureIds);
      return {
        action: TARGETED,
        reason: "scrapheap-view-arrived-lightbox-deferred",
      };
    }
    if (grid.isImagesLoading?.()) {
      // A streaming fetch owns `allGridImages`, as for a restore elsewhere.
      enqueueRemoved(pictureIds);
      enqueueSortPill(pictureIds, { scrapheapView: true });
      return { action: PILL, reason: "scrapheap-view-arrived-during-load" };
    }
    enqueueScrapheapArrival(pictureIds);
    return { action: TARGETED, reason: "scrapheap-view-arrived" };
  }

  // --- Echo of this tab's own optimistic op -------------------------------
  function handleOwnOrigin(payload, changeKind, fields, pictureIds) {
    // The one own-origin echo that must NOT be suppressed. Suppression assumes
    // an optimistic local op already applied the change, and for a scrapheap
    // undo there may be none: the tiles may have collapsed when the receipt
    // expired, or the undo may have come from the toolbar / Ctrl+Z / the
    // lightbox with no grid op at all. Suppressing it is what left the grid
    // showing the pre-undo state after an undo (the reported bug).
    if (changeKind === "restored") {
      return applyRestored("own-origin", pictureIds);
    }
    if (changeKind === "updated" && fieldsAreActiveServerSort(fields)) {
      // Optimistic guess for a server-computed sort field can diverge from
      // server truth - reconcile each card, never reload. Cap the per-id
      // fetch loop: a large own-origin batch reconcile becomes a fetch storm.
      // (Reconcile is its own immediate per-id pass, not the coalesced updated
      // buffer, because it dispatches refreshSmartScoreForImage rather than the
      // generic per-id refresh.)
      if (pictureIds.length > MAX_TARGETED_UPDATE) {
        return reloadOrDefer("own-origin-server-sort-reconcile-too-large");
      }
      for (const id of pictureIds) reconcileServerSortField(id, fields);
      return { action: TARGETED, reason: "own-origin-server-sort-reconcile" };
    }
    // The second own-origin echo that must NOT be suppressed, and for the same
    // reason as `restored` above: suppression assumes an optimistic local op
    // already applied the change, and for an add there cannot have been one.
    // The grid cannot insert a picture whose id the *server* assigns on commit.
    // A paste, or a drop outside the grid, goes through the sidebar importer,
    // which deliberately reports no per-file results because "the grid
    // refreshes off the WS broadcast" (ImageImporter.vue). Suppressing that
    // broadcast is exactly what left a pasted picture invisible until the view
    // was switched away and back.
    if (changeKind === "added") {
      return applyAdded("own-origin", pictureIds);
    }
    return { action: SUPPRESSED, reason: "own-origin-echo" };
  }

  // --- Owner UI change from a different tab -------------------------------
  function handleForeignUi(payload, changeKind, fields, pictureIds) {
    if (changeKind === "removed") {
      enqueueRemoved(pictureIds);
      return { action: TARGETED, reason: "foreign-ui-removed" };
    }
    // Another owner tab undid a scrapheap move (or hit Restore). Targeted, like
    // its `added` sibling - but never the "new pictures" pill, whose copy would
    // call a picture that has been here all along new.
    if (changeKind === "restored") {
      return applyRestored("foreign-ui", pictureIds);
    }
    // An empty-id add/update can't be targeted (e.g. restore-all broadcasts
    // change_kind:"added" with picture_ids:[]). The per-id ops below would be
    // silent no-ops, so other owner tabs would never reflect the change. Reload
    // (or defer under an open lightbox) rather than no-op.
    if (!pictureIds.length) {
      return reloadOrDefer("foreign-ui-untargetable-empty-ids");
    }
    if (changeKind === "added") {
      return applyAdded("foreign-ui", pictureIds);
    }
    // updated
    if (!pictureChangeAffectsView(fields)) {
      return { action: IGNORED, reason: "foreign-ui-updated-irrelevant" };
    }
    // A single event already over the cap is a fetch storm on its own (foreign
    // apply-scores / set-project on hundreds of pictures): escalate immediately
    // to one reload rather than queuing hundreds of per-id refreshes.
    if (pictureIds.length > MAX_TARGETED_UPDATE) {
      return reloadOrDefer("foreign-ui-updated-too-large");
    }
    // Otherwise queue the per-id refreshes. Each id becomes one /metadata +
    // thumbnail fetch on flush; the COALESCED batch is also capped at
    // MAX_TARGETED_UPDATE (see flushCoalesced), so many sub-cap events whose
    // distinct ids sum past 50 still escalate to a single reload there.
    enqueueUpdated(pictureIds, fields);
    // The refresh above leaves every card where it is. Where the view reads
    // what a rating or a face edit changes, offer the reload as well.
    if (
      !fields.length &&
      viewReadsRatingOrFaces() &&
      !deferWhileLightboxOpen()
    ) {
      enqueueSortPill(pictureIds);
    }
    return { action: TARGETED, reason: "foreign-ui-updated" };
  }

  // --- Change from outside the UI -----------------------------------------
  function handleExternal(payload, changeKind, fields, pictureIds) {
    if (changeKind === "removed") {
      // Never leave a stale 404-clickable card; remove silently.
      enqueueRemoved(pictureIds);
      return { action: TARGETED, reason: "external-removed" };
    }
    // A restore from outside this UI never auto-inserts under the user - the
    // external contract. It takes the "View changed externally" pill and NOT
    // the "New pictures" one: the pictures are coming back, not arriving, and
    // that pill's own copy would say otherwise.
    if (changeKind === "restored") {
      if (!pictureIds.length) {
        return reloadOrDefer("external-restored-untargetable-empty-ids");
      }
      if (deferWhileLightboxOpen()) {
        return {
          action: TARGETED,
          reason: "external-restored-lightbox-deferred",
        };
      }
      enqueueSortPill(pictureIds);
      return { action: PILL, reason: "external-restored" };
    }
    // An empty-id add/update can't be targeted (e.g. a restore-all broadcast, or
    // an unattributed bulk change with no ids). The pill / per-id branches below
    // would no-op on [], so the change would be lost. Reload (or defer under an
    // open overlay) rather than silently drop it.
    if (!pictureIds.length) {
      return reloadOrDefer("external-untargetable-empty-ids");
    }
    if (changeKind === "added") {
      if (deferWhileLightboxOpen()) {
        return { action: TARGETED, reason: "external-added-lightbox-deferred" };
      }
      enqueueAddPill(pictureIds);
      return { action: PILL, reason: "external-added" };
    }
    // updated
    if (pictureChangeAffectsView(fields)) {
      if (deferWhileLightboxOpen()) {
        // The classic case: the user's own tag edit kicks off a background
        // smart_score recompute that arrives origin-less (external) and would
        // raise the "sort order changed" pill. Defer it to lightbox close.
        return {
          action: TARGETED,
          reason: "external-updated-sort-affecting-lightbox-deferred",
        };
      }
      // Would reshuffle the grid - raise the pill instead of moving cards under
      // the user.
      enqueueSortPill(pictureIds);
      return { action: PILL, reason: "external-updated-sort-affecting" };
    }
    // The changed fields are known and invisible to the current sort/filter
    // (the only way to reach here - empty/unknown fields make affectsView true).
    // The classic case is a background `smart_score` recompute under a date
    // sort. Skip entirely, exactly as the old App.vue handler did: a per-id
    // refresh would fire a /metadata + thumbnail fetch for every affected card
    // in the view (a fetch storm on a full-library recompute) to update a value
    // that isn't even displayed under the current sort/filter.
    return { action: IGNORED, reason: "external-updated-invisible-field" };
  }

  /**
   * Apply a single picture-mutation event. Returns a `{ action, reason }`
   * descriptor (used by tests; App.vue ignores the return). The descriptor
   * reflects the DECISION; the implied grid side-effect is queued into the
   * coalescer and applied on the next window flush.
   */
  function handlePictureEvent(payload) {
    const pictureIds = asPictureIds(payload);
    if (!pictureIds.length && payload?.type !== "pictures_changed") {
      return { action: IGNORED, reason: "no-picture-ids" };
    }
    const myClientId = getMyClientId();
    const originClientId = payload?.origin_client_id ?? null;
    const source = normaliseSource(payload);
    const changeKind = resolveChangeKind(payload);
    const fields = Array.isArray(payload?.fields) ? payload.fields : [];

    // Card-content-only update (e.g. detections): the card's rendered content
    // changed but not its sort/filter position, so refresh each affected card in
    // place for ALL origins (own-origin echo, foreign UI, external) uniformly -
    // detection completion looks the same regardless of who triggered it. Never
    // a pill, never a reshuffle. Cap the per-id fetch loop and defer under an
    // open lightbox, like the other targeted branches.
    if (
      changeKind === "updated" &&
      fieldsAreCardContentOnly(fields) &&
      pictureIds.length
    ) {
      // A `pixels` change rewrote the FILE, so the card's shape and its bitmap
      // both move - from two different reads, which have to land together or the
      // tile turns twice on screen. `applyRotatedCards` owns both, so it
      // REPLACES the metadata refresh below rather than following it.
      //
      // NO `MAX_TARGETED_UPDATE` ESCALATION on this path. That cap is written
      // for the per-id `refreshGridImage` loop below - "one /metadata +
      // thumbnail fetch each" - and the applier is not that shape: one batched
      // `POST /pictures/thumbnails` for the whole set. Escalating it sent the
      // tab that ISSUED a 51-200 picture rotate (ROTATE_MAX_IDS is 200) into a
      // whole-library reload of a change it had already applied optimistically,
      // where before this branch existed its own echo was simply suppressed.
      if (fields.includes("pixels")) {
        // A TURN specifically - `orientation` rides with `pixels` only for a
        // rotate or its undo/redo. It runs under an open lightbox rather than
        // deferring: the applier is FIELDS-ONLY (see
        // ImageGrid.applyRotatedCards), nothing is inserted, removed or
        // reordered because a turned photo does not move in the grid, so there
        // is no restructuring to keep off the frozen filmstrip - and deferring
        // it queued a WHOLE-GRID refetch for `closeLightbox`, so every lightbox
        // session containing a rotate paid one.
        //
        // The other three producers of `pixels` (the thumbnail regeneration
        // task, the layout move route and its task) rewrite bytes without
        // turning anything. They are background work, not a gesture waiting to
        // land, and during an import they arrive in a steady stream - so they
        // keep the ordinary deferral rather than running the applier's forced
        // re-read and blocking decode under the open lightbox, once per batch.
        if (fields.includes("orientation")) {
          // ...unless a grid snapshot is already waiting for close. That branch
          // of `closeLightbox` assigns `pendingGridImages` wholesale and clears
          // the deferral flags, so it would discard this write and queue
          // nothing to repair it. Mark the deferral too and let close refetch.
          if (isLightboxOpen() && grid.hasPendingGridImages?.() === true) {
            grid.markLightboxDeferredRefresh?.();
            return {
              action: TARGETED,
              reason: "card-content-rotate-pending-snapshot-deferred",
            };
          }
          void grid.applyRotatedCards?.(pictureIds);
          return { action: TARGETED, reason: "card-content-rotate" };
        }
        if (deferWhileLightboxOpen()) {
          return {
            action: TARGETED,
            reason: "card-content-bytes-lightbox-deferred",
          };
        }
        void grid.applyRotatedCards?.(pictureIds);
        return { action: TARGETED, reason: "card-content-bytes" };
      }
      if (pictureIds.length > MAX_TARGETED_UPDATE) {
        return reloadOrDefer("card-content-refresh-too-large");
      }
      if (deferWhileLightboxOpen()) {
        // Only the GRID card refresh is deferred here. The open lightbox keeps
        // itself current off App.vue's `wsDetectionUpdate` signal, which it uses
        // to re-read /pictures/{id}/detections.
        return {
          action: TARGETED,
          reason: "card-content-refresh-lightbox-deferred",
        };
      }
      // `detections` leaves the file alone and takes the plain refresh.
      for (const id of pictureIds) grid.refreshGridImage?.(id);
      return { action: TARGETED, reason: "card-content-refresh" };
    }

    // Stack-membership-only update (a collapse, or the undo/redo of one): the
    // named pictures' cards render a new live member count and nothing else
    // moves. One batched read repairs every mounted member of the affected
    // stacks, so there is no per-id fetch loop to cap here. Uniform across
    // origins, never a pill, never a reshuffle.
    if (
      changeKind === "updated" &&
      fieldsAreStackFacetsOnly(fields) &&
      pictureIds.length
    ) {
      const ownOrigin =
        originClientId && myClientId && originClientId === myClientId;
      const membershipMoved =
        fields.includes("stack_id") || fields.includes("stack_position");
      if (ownOrigin && !fields.some((field) => field !== "stack_position")) {
        return { action: SUPPRESSED, reason: "own-origin-stack-order" };
      }
      // In place, never `reload()`: that one empties the grid, and skips a
      // second change that follows within its throttle (#4015).
      if (membershipMoved && !ownOrigin && source === "ui") {
        if (deferWhileLightboxOpen()) {
          return {
            action: DEFERRED,
            reason: "foreign-ui-stack-membership-lightbox-deferred",
          };
        }
        grid.refetchInPlace?.();
        return { action: RELOAD, reason: "foreign-ui-stack-membership" };
      }
      // Membership edits advance PictureStack.updated_at. Under the special
      // stack-time sort that changes the order of the whole deck list, so a
      // badge-only refresh would leave the rows in the old order. Re-read the
      // collapsed grid (or defer it under the frozen lightbox) instead. Not
      // for the acting tab's own membership edit: it refetches after the
      // write, in the new order, and a second reload would race that refetch.
      if (
        isStackUpdatedSortValue(getSelectedSort()) &&
        !(membershipMoved && ownOrigin)
      ) {
        return reloadOrDefer("stack-time-sort-changed");
      }
      if (membershipMoved && !ownOrigin) {
        // From outside the UI: never reshuffle under the user, as for any
        // other external change that moves cards.
        if (deferWhileLightboxOpen()) {
          return {
            action: TARGETED,
            reason: "external-stack-membership-lightbox-deferred",
          };
        }
        enqueueSortPill(pictureIds);
        return { action: PILL, reason: "external-stack-membership" };
      }
      if (deferWhileLightboxOpen()) {
        // §9.1: nothing mutates the grid under the frozen filmstrip.
        // closeLightbox() reconciles.
        return {
          action: TARGETED,
          reason: "stack-facet-refresh-lightbox-deferred",
        };
      }
      grid.refreshStackFacets?.(pictureIds);
      return { action: TARGETED, reason: "stack-facet-refresh" };
    }

    const ownOrigin =
      Boolean(originClientId && myClientId) && originClientId === myClientId;

    // Pictures joined or left a set, a project or a person.
    if (
      changeKind === "updated" &&
      fields.length &&
      fields.every((field) => MEMBERSHIP_FIELDS.has(field)) &&
      pictureIds.length
    ) {
      // The acting window updates its own view.
      const selects = !ownOrigin && viewSelectsOnMembership(fields);
      if (selects && deferWhileLightboxOpen()) {
        return { action: DEFERRED, reason: "membership-lightbox-deferred" };
      }
      if (selects && source === "ui") {
        grid.refetchInPlace?.();
        return { action: RELOAD, reason: "foreign-ui-membership" };
      }
      // Elsewhere only the cards' tabs change, which an open lightbox's frozen
      // filmstrip does not draw, so nothing is deferred.
      if (fields.includes("set_ids")) void grid.refreshSetIds?.(pictureIds);
      if (selects) {
        enqueueSortPill(pictureIds);
        return { action: PILL, reason: "external-membership" };
      }
      return { action: TARGETED, reason: "set-facet-refresh" };
    }

    if (
      (changeKind === "removed" || changeKind === "restored") &&
      grid.isScrapheapView?.() === true
    ) {
      return handleScrapheapView(
        changeKind,
        pictureIds,
        ownOrigin || source === "ui",
      );
    }
    if (ownOrigin) {
      return handleOwnOrigin(payload, changeKind, fields, pictureIds);
    }
    if (source === "ui") {
      return handleForeignUi(payload, changeKind, fields, pictureIds);
    }
    if (source === "external") {
      return handleExternal(payload, changeKind, fields, pictureIds);
    }

    // Unrecognised shape (e.g. bulk sort/filter-defining change) → rare,
    // logged full reload.
    logger.warn?.(
      "useGridRealtimeSync: falling back to full reload for unrecognised event",
      { type: payload?.type, source, changeKind },
    );
    reload();
    return { action: RELOAD, reason: "fallback" };
  }

  /**
   * Entry point for any /ws/updates message that concerns the picture grid.
   * App.vue routes the picture-change message types here and handles the
   * remaining (tags / descriptions / characters / snapshots / plugin) branches.
   */
  function handleMessage(payload) {
    const type = payload?.type;
    const isPictureChange =
      type === "pictures_changed" || type === "picture_imported";
    if (!isPictureChange) {
      return { action: IGNORED, reason: "not-a-picture-event" };
    }

    const affectsView = pictureChangeAffectsView(payload?.fields);

    // The sidebar picture-count only changes for adds/removes or changes that
    // affect the view; skip the churn for pure background recomputes that the
    // current sort/filter ignore (preserves the smart-score-under-date-sort
    // optimisation for the sidebar). refreshSidebar is itself debounced in
    // App.vue, so a burst already collapses to one count refresh.
    //
    // The boolean is the sidebar's FLASH (its NEW marker), which the sidebar
    // raises on any count that grew since the last fetch. A `restored` event
    // grows "All Pictures" exactly like an import does, so it must refresh the
    // counts but must NOT flash: the NEW marker means "this arrived while you
    // were not looking", and a picture you just pulled back out of the
    // Scrapheap yourself is neither new nor unseen. That mislabelling is the
    // reported bug, and it is why `restored` is a kind of its own rather than
    // the `added` the undo path used to send.
    const changeKind = resolveChangeKind(payload);
    // A moved file changes the sidebar's Folders counts, which are read from
    // the stored paths, even where it changes nothing in the grid.
    const touchesSidebar =
      affectsView ||
      (Array.isArray(payload?.fields) && payload.fields.includes("file_path")) ||
      changeKind === "added" ||
      changeKind === "removed" ||
      changeKind === "restored";
    if (!wsStore.isUploadInProgress && touchesSidebar) {
      refreshSidebar(changeKind !== "restored");
    }

    return handlePictureEvent(payload);
  }

  return {
    handleMessage,
    // Exposed for finer-grained tests and reuse.
    handlePictureEvent,
    // Force any pending coalesced side-effects to apply now (e.g. on unmount).
    flushNow: flushCoalesced,
  };
}
