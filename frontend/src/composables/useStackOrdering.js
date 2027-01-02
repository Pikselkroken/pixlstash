import { ref, computed, toRaw, watch } from "vue";
import {
  applyStackOrderToList,
  buildStackLeaderMap,
  buildStackReorderedMembers,
  getStackBadgeCount,
  getPictureStackId,
  indexCardsById,
  moveStackMemberInOrder,
  normalizeStackIdValue,
  rawRows,
  sortStackMembers,
} from "../utils/stack.js";
import { useNoticeStore } from "../stores/useNoticeStore";
import {
  arraysEqualByString,
  getStackColor,
  getStackColorIndexFromId,
  getStackHue,
  shiftRangesForDelta,
} from "../utils/utils.js";
import {
  dropEffectFor,
  getPictureId,
  readInternalDragPayload,
} from "../utils/media.js";
import { firstTileForCursor } from "../utils/gridAccessibility.js";
import {
  isLockedRefusal,
  lockedSetsSentence,
  lockedSets,
} from "../utils/dedup.js";
import {
  getStack,
  listStackPictures,
  createStack,
  setStackMemberPosition,
  removeStackMembers,
} from "../api/stacks";
import { useGridStore } from "../stores/useGridStore";
import { useSortStore } from "../stores/useSortStore";
import { errorDetail } from "../utils/apiError";
import { isReadOnly } from "../utils/apiClient";

const LIKENESS_GROUPS_SORT_KEY = "LIKENESS_GROUPS";

/**
 * Manages stack expand/collapse state, stack visual styling, stack reorder
 * drag, and high-level stack CRUD operations (create, dissolve, reorder).
 *
 * @param {Object} deps - Reactive refs from other composables / ImageGrid
 * @param {Object} props - Component props
 * @param {Function} emit - Component emit function
 * @param {Object} callbacks - Functions provided by ImageGrid
 */
export function useStackOrdering(
  {
    allGridImages,
    lastFetchedGridImages,
    loadedRanges,
    visibleStart,
    visibleEnd,
    renderBuffer,
    divisibleViewWindow,
    stackReorderDrag,
    stackReorderHoverId,
    stackReorderHoverSide,
    setStackReorderHoverId,
    setStackReorderHoverSide,
    selectedImageIds,
    preserveScrollOnNextFetch,
    loadFoldsStacks,
    imagesLoading = ref(false),
    dragSourceImageIds = ref(new Set()),
    cursorIdx = ref(null),
    // Index-based: true for a deleted tile that waits out its undo.
    isGhosted = () => false,
  },
  props,
  emit,
  {
    invalidateVisibleThumbnailRanges,
    updateVisibleThumbnails,
    debouncedFetchAllGridImages,
    fetchThumbnailsForRangeNow,
    maybeRefreshThumbnailsForRange,
    markVisibleFetchSuppressedForExpand,
    clearSelection,
    getPendingRanges,
    setPendingRanges,
    keepViewAnchored = async (change) => change(),
  },
) {
  const sortStore = useSortStore();
  const gridStore = useGridStore();
  // Stack-ordering failures report through the notice surface rather than a
  // blocking native alert() (docs/design/notice-surface.md §1). Called during
  // the host component's setup, so Pinia is active.
  const noticeStore = useNoticeStore();

  // ── Stack expand/collapse state ───────────────────────────────────────────
  const expandedStackIds = ref(new Set());
  const expandedStackMembers = ref(new Map());
  const expandedStackLoading = ref(new Set());
  const expandedStackLoadPromises = new Map();

  // ── Stack visual order map ────────────────────────────────────────────────
  // Stacked cards read this while they render. Reading each row through
  // the reactive proxy made it depend on two things per picture, so on a large
  // library a re-render after a size change spent tens of seconds re-checking
  // and re-running it (#3662). `map` tracks the array once, and fires on any
  // row replaced by index; rows are read raw. Rows are only ever replaced, never
  // given a new stack id in place, so nothing is missed.
  const stackVisualOrderMap = computed(() => {
    const stackIds = (allGridImages.value ?? []).map((img) =>
      getPictureStackId(toRaw(img)),
    );
    const cols = Math.max(1, gridStore.columns || 1);
    const result = new Map();
    let stackAppearanceIndex = 0;
    for (let i = 0; i < stackIds.length; i++) {
      const sid = stackIds[i];
      if (sid != null && !result.has(sid)) {
        const row = Math.floor(i / cols);
        const col = i % cols;
        result.set(sid, { index: stackAppearanceIndex, row, col });
        stackAppearanceIndex++;
      }
    }
    return result;
  });

  // ── Private helpers ───────────────────────────────────────────────────────
  function setGridIndices(items) {
    for (let i = 0; i < items.length; i += 1) {
      items[i].idx = i;
    }
  }

  function hydrateGridImage(img, idx, existingById) {
    const existing = img?.id ? existingById.get(getPictureId(img.id)) : null;
    return {
      ...img,
      idx,
      thumbnail: existing?.thumbnail ?? null,
      penalised_tags: Array.isArray(existing?.penalised_tags)
        ? existing.penalised_tags
        : [],
      faces: Array.isArray(existing?.faces) ? existing.faces : [],
      thumbnail_width: existing?.thumbnail_width ?? img?.thumbnail_width,
      thumbnail_height: existing?.thumbnail_height ?? img?.thumbnail_height,
      square_crop_x: existing?.square_crop_x ?? img?.square_crop_x,
      square_crop_y: existing?.square_crop_y ?? img?.square_crop_y,
      square_crop_side: existing?.square_crop_side ?? img?.square_crop_side,
    };
  }

  function adjustScrollWindowForDelta(changeIndex, delta, totalLength) {
    if (!Number.isFinite(delta) || delta === 0) return;
    if (changeIndex < visibleStart.value) {
      visibleStart.value = Math.max(0, visibleStart.value + delta);
    }
    if (changeIndex < visibleEnd.value) {
      visibleEnd.value = Math.max(0, visibleEnd.value + delta);
    }
    const maxEnd = Math.max(0, totalLength);
    if (visibleEnd.value > maxEnd) visibleEnd.value = maxEnd;
    if (visibleStart.value > visibleEnd.value) {
      visibleStart.value = Math.max(0, visibleEnd.value - 1);
    }
  }

  // ── Grid data mapping (used by stack expand/collapse) ─────────────────────
  // Folds each stack to one card unless the load kept every row (the
  // Scrapheap), so a rebuild from the fetched rows shows what the load did.
  function collapseStackImages(images) {
    if (!Array.isArray(images) || images.length === 0) return [];
    if (!loadFoldsStacks.value) return images;
    const counts = new Map();
    for (const img of images) {
      const stackId = getPictureStackId(img);
      if (!stackId) continue;
      counts.set(stackId, (counts.get(stackId) || 0) + 1);
    }
    if (!counts.size) return images;
    const leaders = buildStackLeaderMap(images);
    const seen = new Set();
    const collapsed = [];
    for (const img of images) {
      const stackId = getPictureStackId(img);
      if (!stackId) {
        collapsed.push(img);
        continue;
      }
      const leaderId = leaders.get(stackId);
      if (leaderId && img?.id != null && String(img.id) !== leaderId) {
        continue;
      }
      if (seen.has(stackId)) continue;
      seen.add(stackId);
      const localCount = counts.get(stackId) || 1;
      const serverCount = Number(img?.stack_count ?? img?.stackCount ?? 0);
      const stackCount = Math.max(localCount, serverCount) || 1;
      if (expandedStackIds.value.has(stackId)) {
        const expanded = buildExpandedStackImages(stackId, img, stackCount);
        if (expanded.length) {
          collapsed.push(...expanded);
          continue;
        }
      }
      collapsed.push({
        ...img,
        stackCount,
      });
    }
    return collapsed;
  }

  function mapGridImages(images) {
    const existingById = new Map(
      rawRows(allGridImages.value)
        .filter((img) => img && img.id != null)
        .map((img) => [getPictureId(img.id), img]),
    );
    const uniqueImages = Array.isArray(images)
      ? (() => {
          const seen = new Set();
          return images.filter((img) => {
            const id = getPictureId(img?.id);
            if (id == null) return true;
            if (seen.has(id)) return false;
            seen.add(id);
            return true;
          });
        })()
      : [];
    return uniqueImages.map((img, i) => {
      return hydrateGridImage(img, i, existingById);
    });
  }

  // ── Stack visual helpers ──────────────────────────────────────────────────
  function getStackCardColor(img) {
    if (!img) return null;
    if (typeof img.stackColor === "string" && img.stackColor) {
      return img.stackColor;
    }
    const stackIndex =
      typeof img.stackIndex === "number"
        ? img.stackIndex
        : typeof img.stack_index === "number"
          ? img.stack_index
          : null;
    if (typeof stackIndex === "number") {
      return getStackColor(stackIndex);
    }
    const stackId = getPictureStackId(img);
    if (stackId == null) return null;
    const visualEntry = stackVisualOrderMap.value.get(stackId);
    if (visualEntry != null) {
      return getStackColor(visualEntry.index);
    }
    const index = getStackColorIndexFromId(stackId);
    if (index === null) return null;
    return getStackColor(index);
  }

  function isStackExpandedForImage(img) {
    const stackId = getPictureStackId(img);
    if (!stackId) return false;
    return expandedStackIds.value.has(stackId);
  }

  // ── Expand/collapse helpers ───────────────────────────────────────────────
  function getRenderedStackMemberIds(stackId) {
    if (!stackId) return [];
    return allGridImages.value
      .filter((item) => getPictureStackId(item) === stackId && item?.id != null)
      .map((item) => String(item.id));
  }

  function getLocalStackMembers(stackId, rows = lastFetchedGridImages.value) {
    if (!stackId) return [];
    const source = Array.isArray(rows) ? rows : [];
    if (!source.length) return [];
    // An open stack is laid out in its own order, cover first, under any sort:
    // the sort places the stack, the stack orders its members. That is the
    // order the lightbox's filmstrip draws and the place chips number.
    return sortStackMembers(
      source.filter((img) => getPictureStackId(img) === stackId),
    );
  }

  function cacheExpandedStackMembers(stackId, members) {
    if (!stackId || !Array.isArray(members) || members.length === 0)
      return false;
    const ordered = sortStackMembers(members)
      .filter((img) => img && img.id != null)
      .map((img) =>
        img.stack_id !== undefined || img.stackId !== undefined
          ? img
          : { ...img, stack_id: normalizeStackIdValue(stackId) },
      );
    if (!ordered.length) return false;
    const nextMembers = new Map(expandedStackMembers.value);
    nextMembers.set(stackId, {
      ids: ordered.map((img) => String(img.id)),
      images: ordered,
    });
    expandedStackMembers.value = nextMembers;
    return true;
  }

  function getExpandedStackCount(stackId, fallbackCount) {
    const entry = expandedStackMembers.value.get(stackId);
    const ids = Array.isArray(entry?.ids) ? entry.ids : [];
    if (ids.length) return ids.length;
    const images = Array.isArray(entry?.images) ? entry.images : [];
    if (images.length) return images.length;
    const fallback = Number(fallbackCount ?? 0);
    return Number.isFinite(fallback) && fallback > 0 ? fallback : 1;
  }

  function buildExpandedStackImages(stackId, fallbackImg, stackCount) {
    const entry = expandedStackMembers.value.get(stackId);
    const ids = Array.isArray(entry?.ids) ? entry.ids : [];
    const images = Array.isArray(entry?.images) ? entry.images : [];
    const sourceImages = ids.length ? images : sortStackMembers(images);
    const imageById = new Map(
      sourceImages
        .filter((img) => img && img.id != null)
        .map((img) => [String(img.id), img]),
    );
    const ordered = [];
    const seen = new Set();
    const stackValue = normalizeStackIdValue(stackId);
    const addImage = (img) => {
      if (!img || img.id == null) return;
      const key = String(img.id);
      if (seen.has(key)) return;
      seen.add(key);
      const withStack =
        img.stack_id !== undefined || img.stackId !== undefined
          ? img
          : { ...img, stack_id: stackValue };
      ordered.push(withStack);
    };

    if (ids.length) {
      for (const id of ids) {
        addImage(imageById.get(String(id)));
      }
    } else {
      for (const img of sourceImages) {
        addImage(img);
      }
    }

    if (fallbackImg?.id != null && !seen.has(String(fallbackImg.id))) {
      addImage(fallbackImg);
    }

    return withBadgeOnFirst(ordered, stackCount);
  }

  // The badge rides on a stack's first tile, the one a collapse keeps.
  function withBadgeOnFirst(members, stackCount) {
    return members.map((img, idx) => {
      if (idx === 0) return { ...img, stackCount };
      if (img.stackCount === undefined && img.stack_count === undefined) {
        return img;
      }
      const next = { ...img };
      delete next.stackCount;
      delete next.stack_count;
      return next;
    });
  }

  function insertExpandedStackMembers(stackId, fallbackCount) {
    if (!stackId) return 0;
    const items = allGridImages.value.slice();
    if (!items.length) return 0;
    const headerIndex = items.findIndex(
      (item) => getPictureStackId(item) === stackId,
    );
    if (headerIndex === -1) return 0;
    const header = items[headerIndex];
    const stackCount = getExpandedStackCount(
      stackId,
      fallbackCount ?? header?.stackCount,
    );
    const expanded = buildExpandedStackImages(stackId, header, stackCount);
    if (!expanded.length) return 0;
    const headerId = header?.id != null ? String(header.id) : null;
    const filtered = items.filter((item) => {
      if (getPictureStackId(item) !== stackId) return true;
      if (headerId && item?.id != null) {
        return String(item.id) === headerId;
      }
      return false;
    });
    const filteredHeaderIndex = filtered.findIndex(
      (item) => getPictureStackId(item) === stackId,
    );
    if (filteredHeaderIndex === -1) return 0;
    const existingById = new Map(
      allGridImages.value
        .filter((img) => img && img.id != null)
        .map((img) => [getPictureId(img.id), img]),
    );
    // The whole stack takes the tile's place in its own order, so a tile that
    // was not the cover (a stale row, or a leader picked off a sorted list)
    // does not stay in front of it. The members list is fresher than the tile
    // about the tile's place in the stack.
    const merged = expanded
      .filter((img) => img && img.id != null)
      .map((img) =>
        String(img.id) === headerId
          ? {
              ...img,
              ...header,
              stack_position: img.stack_position ?? header.stack_position,
            }
          : img,
      );
    const stackItems = withBadgeOnFirst(merged, stackCount).map((img) =>
      hydrateGridImage(img, 0, existingById),
    );
    const insertIndex = filteredHeaderIndex + 1;
    const before = filtered.slice(0, filteredHeaderIndex);
    const after = filtered.slice(filteredHeaderIndex + 1);
    const result = [...before, ...stackItems, ...after];
    setGridIndices(result);
    allGridImages.value = result;
    const insertCount = stackItems.length - 1;
    const removedExistingCount = items.length - filtered.length;
    const netDelta = insertCount - removedExistingCount;
    const affectedEnd =
      insertIndex + Math.max(insertCount, removedExistingCount);
    if (netDelta !== 0 || removedExistingCount > 0) {
      loadedRanges.value = shiftRangesForDelta(
        loadedRanges.value,
        insertIndex,
        netDelta,
        affectedEnd,
      );
      setPendingRanges(
        shiftRangesForDelta(
          getPendingRanges(),
          insertIndex,
          netDelta,
          affectedEnd,
        ),
      );
      adjustScrollWindowForDelta(insertIndex, netDelta, result.length);
    }
    if (insertCount > 0) {
      // From the stack's first tile: the one the tile stood on may have moved.
      markVisibleFetchSuppressedForExpand(
        filteredHeaderIndex,
        insertIndex + insertCount + 1,
      );
      fetchThumbnailsForRangeNow(
        filteredHeaderIndex,
        insertIndex + insertCount + 1,
        "stack-expand-insert",
      );
    } else {
      maybeRefreshThumbnailsForRange(insertIndex, insertIndex + 1);
    }
    return insertCount;
  }

  function removeExpandedStackMembers(stackId) {
    if (!stackId) return;
    const items = allGridImages.value.slice();
    if (!items.length) return;
    const headerIndex = items.findIndex(
      (item) => getPictureStackId(item) === stackId,
    );
    if (headerIndex === -1) return;
    let removedCount = 0;
    let keptHeader = false;
    const filtered = items.filter((item) => {
      if (getPictureStackId(item) !== stackId) return true;
      if (!keptHeader) {
        keptHeader = true;
        return true;
      }
      removedCount += 1;
      return false;
    });
    if (filtered.length === items.length) return;
    setGridIndices(filtered);
    allGridImages.value = filtered;
    if (removedCount > 0) {
      const removeStart = headerIndex + 1;
      const removeEnd = headerIndex + 1 + removedCount;
      loadedRanges.value = shiftRangesForDelta(
        loadedRanges.value,
        removeStart,
        -removedCount,
        removeEnd,
      );
      setPendingRanges(
        shiftRangesForDelta(
          getPendingRanges(),
          removeStart,
          -removedCount,
          removeEnd,
        ),
      );
      adjustScrollWindowForDelta(removeStart, -removedCount, filtered.length);
      maybeRefreshThumbnailsForRange(removeStart, removeStart + 1);
    }
  }

  function collectExpandableStackIds(images) {
    if (!Array.isArray(images) || images.length === 0) return [];
    const counts = new Map();
    for (const img of images) {
      const stackId = getPictureStackId(img);
      if (!stackId) continue;
      counts.set(stackId, (counts.get(stackId) || 0) + 1);
    }
    const expandable = new Set();
    for (const img of images) {
      const stackId = getPictureStackId(img);
      if (!stackId) continue;
      const countFromImage = Number(img?.stackCount ?? img?.stack_count ?? 0);
      const countFromPresence = counts.get(stackId) || 0;
      if (countFromImage > 1 || countFromPresence > 1) {
        expandable.add(stackId);
      }
    }
    return Array.from(expandable);
  }

  function emitStackStats() {
    const expandable = collectExpandableStackIds(
      rawRows(lastFetchedGridImages.value),
    );
    const expandableSet = new Set(expandable);
    let expanded = 0;
    for (const stackId of expandedStackIds.value || []) {
      if (expandableSet.has(stackId)) {
        expanded += 1;
      }
    }
    emit("update:stack-stats", {
      expanded,
      total: expandable.length,
    });
  }

  function syncExpandAllStacksFromFetchedImages() {
    const autoIds = collectExpandableStackIds(
      rawRows(lastFetchedGridImages.value),
    );
    const autoIdSet = new Set(autoIds);
    const currentIds = Array.from(expandedStackIds.value || []);
    const nextIds = new Set(currentIds.filter((id) => autoIdSet.has(id)));
    let changed = false;
    for (const stackId of currentIds) {
      if (!nextIds.has(stackId)) {
        changed = true;
        break;
      }
    }
    if (changed) {
      expandedStackIds.value = nextIds;
    }
  }

  /**
   * The list a rebuild starts from: the fetched rows, plus the placeholders a
   * stream has not filled yet, each kept after the row it followed (#3417).
   *
   * While a large grid streams in, `lastFetchedGridImages` holds only the rows
   * loaded so far. Rebuilding from that alone dropped every placeholder, and
   * the stream writes each batch at its server offset and ignores offsets past
   * the end, so the grid stopped at that point with rows in the wrong places.
   *
   * @returns {Array<Object>}
   */
  function rebuildSource() {
    const fetched = rawRows(lastFetchedGridImages.value);
    const grid = rawRows(allGridImages.value);
    if (!grid.some((img) => img?.id == null)) return fetched;
    const fetchedIds = new Set(fetched.map((img) => getPictureId(img?.id)));
    // Placeholders by the last still-fetched picture before them (null: none).
    const placeholdersAfter = new Map();
    let anchor = null;
    for (const img of grid) {
      const id = getPictureId(img?.id);
      if (id === null) {
        if (!placeholdersAfter.has(anchor)) placeholdersAfter.set(anchor, []);
        placeholdersAfter.get(anchor).push(img);
      } else if (fetchedIds.has(id)) {
        anchor = id;
      }
    }
    const source = [...(placeholdersAfter.get(null) || [])];
    for (const img of fetched) {
      source.push(img);
      const id = getPictureId(img?.id);
      const after = id === null ? null : placeholdersAfter.get(id);
      if (after) {
        source.push(...after);
        placeholdersAfter.delete(id);
      }
    }
    return source;
  }

  // A member of an OPEN stack that the cursor was on while its members were
  // out of the grid for a moment: a rebuild or a refresh takes them out and
  // puts them back. The cursor waits on the stack's card and then goes back to
  // the member, unless the reader moved it. Sync, so a step away and back
  // counts as a move too.
  let cursorWaitingMember = null;
  watch(
    cursorIdx,
    () => {
      cursorWaitingMember = null;
    },
    { flush: "sync" },
  );

  /**
   * The picture under the keyboard cursor, read before the grid changes.
   *
   * The cursor is a grid index, so a change that moves tiles would leave it on
   * another picture. Read it here, then hand it to `keepCursorOn` once the new
   * grid is in place.
   *
   * @param {(img: Object) => boolean} isLeaving - The pictures the change takes
   *   out. From one of them the cursor goes on to the next card that stays.
   * @returns {Object|null} The card the cursor is on, or null.
   */
  function cursorCard(isLeaving) {
    if (cursorWaitingMember) return cursorWaitingMember;
    if (cursorIdx.value == null) return null;
    const grid = allGridImages.value || [];
    let idx = cursorIdx.value;
    while (grid[idx] && isLeaving(grid[idx])) idx += 1;
    return grid[idx]?.id == null ? null : grid[idx];
  }

  /**
   * Puts the keyboard cursor back on the picture it was on. A picture that
   * folded into a stack is shown by its stack's card, so the cursor goes
   * there. A picture that left the grid leaves the cursor where it was. On an
   * undo ghost, such as a stack's deleted cover, the cursor goes on to the next
   * picture, else back to the one before.
   *
   * @param {Object|null} card - The card `cursorCard` returned.
   */
  function keepCursorOn(card) {
    cursorWaitingMember = null;
    if (!card) return;
    const grid = allGridImages.value || [];
    const id = getPictureId(card.id);
    let idx = grid.findIndex((img) => getPictureId(img?.id) === id);
    let waiting = null;
    if (idx < 0) {
      const row = (lastFetchedGridImages.value || []).find(
        (img) => getPictureId(img?.id) === id,
      );
      const stackId = getPictureStackId(row ?? card);
      if (stackId) {
        idx = grid.findIndex((img) => getPictureStackId(img) === stackId);
      }
      // Its stack is still open, so its members are coming back.
      if (idx >= 0 && expandedStackIds.value.has(stackId)) waiting = card;
    }
    if (idx >= 0) {
      cursorIdx.value =
        firstTileForCursor(idx, 1, grid.length, isGhosted) ??
        firstTileForCursor(idx, -1, grid.length, isGhosted);
    }
    // After the write above, which clears it.
    cursorWaitingMember = waiting;
  }

  /**
   * Runs a change to the grid's tiles and keeps the keyboard cursor on its
   * picture.
   *
   * @param {Function} change - Changes `allGridImages` synchronously.
   * @param {(img: Object) => boolean} [isLeaving] - The pictures it takes out.
   * @returns {*} What `change` returns.
   */
  function keepingCursor(change, isLeaving = () => false) {
    const card = cursorCard(isLeaving);
    const result = change();
    keepCursorOn(card);
    return result;
  }

  function rebuildGridImagesFromLastFetch() {
    const source = rebuildSource();
    syncExpandAllStacksFromFetchedImages();
    const collapsed = collapseStackImages(source);
    const newImages = mapGridImages(collapsed);
    keepingCursor(() => {
      allGridImages.value = newImages;
    });
    if (visibleStart.value >= newImages.length) {
      const cols = Math.max(1, gridStore.columns || 1);
      const windowCount = Math.max(cols, divisibleViewWindow.value || cols);
      visibleStart.value = 0;
      visibleEnd.value = Math.min(newImages.length, windowCount);
    } else if (visibleEnd.value > newImages.length) {
      visibleEnd.value = newImages.length;
    }
    invalidateVisibleThumbnailRanges();
    updateVisibleThumbnails();
  }

  /**
   * @param {string} stackId
   * @param {number|null} [expectedCount] - the stack's size, when known.
   * @param {Object} [options]
   * @param {Array<Object>} [options.freshRows] - the rows a grid read has just
   *   brought. Members held from before it are out of date, so they are taken
   *   from these rows, or read again when the rows do not hold them all.
   */
  async function ensureStackMembersLoaded(
    stackId,
    expectedCount = null,
    { freshRows = null } = {},
  ) {
    if (!stackId) return false;
    const expected = Number(expectedCount ?? 0);
    const minExpected =
      Number.isFinite(expected) && expected > 0 ? expected : 0;
    const localMembers = getLocalStackMembers(stackId, freshRows ?? undefined);
    if (
      localMembers.length &&
      (minExpected <= 0 || localMembers.length >= minExpected)
    ) {
      cacheExpandedStackMembers(stackId, localMembers);
      return true;
    }
    const existing = freshRows ? null : expandedStackMembers.value.get(stackId);
    if (existing && Array.isArray(existing.images) && existing.images.length) {
      if (minExpected <= 0 || existing.images.length >= minExpected) {
        return true;
      }
    }
    const inFlight = freshRows ? null : expandedStackLoadPromises.get(stackId);
    if (inFlight) {
      await inFlight;
      const afterWait = expandedStackMembers.value.get(stackId);
      return !!(
        afterWait &&
        Array.isArray(afterWait.images) &&
        afterWait.images.length
      );
    }

    const loadPromise = (async () => {
      const nextLoading = new Set(expandedStackLoading.value);
      nextLoading.add(stackId);
      expandedStackLoading.value = nextLoading;
      try {
        // A read made while a move is being saved can miss that move: wait for
        // the save, and read again when another started meanwhile.
        let picsData;
        let save;
        do {
          save = latestOrderSave.get(stackId);
          await save;
          picsData = await listStackPictures(stackId);
        } while (latestOrderSave.get(stackId) !== save);
        // A newer read of the same stack writes the list, not this one.
        if (expandedStackLoadPromises.get(stackId) !== loadPromise) {
          return await expandedStackLoadPromises.get(stackId);
        }
        const pics = Array.isArray(picsData) ? picsData : [];
        const ordered = sortStackMembers(pics)
          .filter((img) => img && img.id != null)
          .map((img) =>
            img.stack_id !== undefined || img.stackId !== undefined
              ? img
              : { ...img, stack_id: normalizeStackIdValue(stackId) },
          );
        const pictureIds = ordered.map((img) => String(img.id));
        const nextMembers = new Map(expandedStackMembers.value);
        nextMembers.set(stackId, {
          ids: pictureIds,
          images: ordered,
        });
        expandedStackMembers.value = nextMembers;
        return true;
      } catch (e) {
        console.error("Failed to load stack members:", e);
        return false;
      } finally {
        if (expandedStackLoadPromises.get(stackId) === loadPromise) {
          const cleared = new Set(expandedStackLoading.value);
          cleared.delete(stackId);
          expandedStackLoading.value = cleared;
          expandedStackLoadPromises.delete(stackId);
        }
      }
    })();

    expandedStackLoadPromises.set(stackId, loadPromise);
    return await loadPromise;
  }

  /**
   * Replace the member lists held from before a grid read (#4015). Runs before
   * the new rows go on screen, so they are laid out once, in the new order.
   *
   * Only the open stacks on screen are read now. Every other list is dropped: a
   * stack is read again when it is scrolled to or opened.
   *
   * @param {Array<Object>} freshRows - the rows the read brought.
   */
  async function reloadStackMembers(freshRows) {
    const stillThere = new Set((freshRows ?? []).map(getPictureStackId));
    const onScreen = new Map();
    for (const img of allGridImages.value.slice(
      visibleStart.value,
      visibleEnd.value,
    )) {
      const stackId = getPictureStackId(img);
      if (expandedStackIds.value.has(stackId) && stillThere.has(stackId)) {
        onScreen.set(
          stackId,
          Math.max(onScreen.get(stackId) || 0, getStackBadgeCount(img)),
        );
      }
    }
    expandedStackMembers.value = new Map(
      [...expandedStackMembers.value].filter(([id]) => onScreen.has(id)),
    );
    await Promise.all(
      [...onScreen].map(([stackId, count]) =>
        ensureStackMembersLoaded(stackId, count, { freshRows }),
      ),
    );
  }

  /**
   * Read again the held member lists of the stacks these rows belong to. A
   * cover that an undo brings back is missing from the list its stack was left
   * with, and the rebuild would lay it out behind the others.
   *
   * @param {Array<Object>} rows - the rows about to join the grid.
   */
  async function rereadHeldStacks(rows) {
    const held = new Set(
      rows
        .map(getPictureStackId)
        .filter((stackId) => expandedStackMembers.value.has(stackId)),
    );
    await Promise.all(
      [...held].map((stackId) =>
        ensureStackMembersLoaded(stackId, null, { freshRows: [] }),
      ),
    );
  }

  async function refreshExpandedStacksAfterFetch() {
    // Every mutation of expandedStackIds assigns a fresh Set, so identity is
    // enough to tell whether an expand/collapse landed during the await below.
    const startIds = expandedStackIds.value;
    const expanded = Array.from(startIds || []);
    if (!expanded.length) return;
    const fetchStart = visibleStart.value;
    const fetchEnd = visibleEnd.value;
    const nextExpanded = new Set(expandedStackIds.value);

    keepingCursor(() => {
      for (const stackId of expanded) {
        removeExpandedStackMembers(stackId);
      }
    });

    const toLoad = [];
    for (const stackId of expanded) {
      const headerIndex = allGridImages.value.findIndex(
        (item) => getPictureStackId(item) === stackId,
      );
      if (headerIndex === -1) {
        nextExpanded.delete(stackId);
        continue;
      }
      if (headerIndex < fetchStart || headerIndex >= fetchEnd) {
        continue;
      }
      const header = allGridImages.value[headerIndex];
      const fallbackCount = header?.stackCount ?? header?.stack_count ?? null;
      toLoad.push({ stackId, fallbackCount });
    }

    const fetchResults = await Promise.all(
      toLoad.map(({ stackId, fallbackCount }) =>
        ensureStackMembersLoaded(stackId, fallbackCount).then((loaded) => ({
          stackId,
          fallbackCount,
          loaded,
        })),
      ),
    );

    if (expandedStackIds.value !== startIds) {
      // A collapse (or another expand) superseded this refresh while the
      // members were loading; writing nextExpanded back would re-expand
      // stacks the user just collapsed.
      return;
    }

    keepingCursor(() => {
      for (const { stackId, fallbackCount, loaded } of fetchResults) {
        if (loaded !== false) {
          const insertedCount = insertExpandedStackMembers(
            stackId,
            fallbackCount,
          );
          if (insertedCount <= 0) {
            nextExpanded.delete(stackId);
          }
        } else {
          nextExpanded.delete(stackId);
        }
      }
    });

    if (nextExpanded.size !== expandedStackIds.value.size) {
      expandedStackIds.value = nextExpanded;
    }
  }

  async function loadExpandedStacksInView() {
    if (!expandedStackIds.value.size) return;
    const start = Math.max(0, visibleStart.value - renderBuffer.value);
    const end = Math.min(
      allGridImages.value.length,
      visibleEnd.value + renderBuffer.value,
    );
    const slice = allGridImages.value.slice(start, end);
    const seen = new Set();
    const pending = [];
    for (const img of slice) {
      const stackId = getPictureStackId(img);
      if (!stackId || seen.has(stackId)) continue;
      seen.add(stackId);
      if (!expandedStackIds.value.has(stackId)) continue;
      const entry = expandedStackMembers.value.get(stackId);
      if (entry && Array.isArray(entry.images) && entry.images.length > 0)
        continue;
      pending.push(stackId);
    }
    if (!pending.length) return;
    for (const stackId of pending) {
      if (!expandedStackIds.value.has(stackId)) continue;
      const headerIndex = allGridImages.value.findIndex(
        (item) => getPictureStackId(item) === stackId,
      );
      if (headerIndex === -1) continue;
      const header = allGridImages.value[headerIndex];
      const fallbackCount = header?.stackCount ?? header?.stack_count ?? null;
      const loaded = await ensureStackMembersLoaded(stackId, fallbackCount);
      if (loaded !== false && expandedStackIds.value.has(stackId)) {
        const insertedCount = keepingCursor(() => {
          removeExpandedStackMembers(stackId);
          return insertExpandedStackMembers(stackId, fallbackCount);
        });
        if (insertedCount <= 0) {
          const nextExpanded = new Set(expandedStackIds.value);
          nextExpanded.delete(stackId);
          expandedStackIds.value = nextExpanded;
        }
      }
    }
  }

  async function expandAllStacks() {
    const autoIds = collectExpandableStackIds(lastFetchedGridImages.value);
    expandedStackIds.value = new Set(autoIds);
    rebuildGridImagesFromLastFetch();
    await refreshExpandedStacksAfterFetch();
  }

  /**
   * Run *close*, then deselect the pictures it took off the grid, so an action
   * on the selection never reaches a picture the user cannot see.
   */
  function closeAndDeselectHidden(close) {
    const gridIds = () =>
      new Set(allGridImages.value.map((img) => String(img?.id)));
    const before = gridIds();
    close();
    const after = gridIds();
    const kept = selectedImageIds.value.filter(
      (id) => after.has(String(id)) || !before.has(String(id)),
    );
    if (kept.length !== selectedImageIds.value.length) {
      selectedImageIds.value = kept;
    }
  }

  async function collapseAllStacks() {
    expandedStackIds.value = new Set();
    closeAndDeselectHidden(rebuildGridImagesFromLastFetch);
    await refreshExpandedStacksAfterFetch();
  }

  async function toggleStackExpand(img) {
    const stackId = getPictureStackId(img);
    if (!stackId) return;
    if (expandedStackIds.value.has(stackId)) {
      const nextIds = new Set(expandedStackIds.value);
      nextIds.delete(stackId);
      expandedStackIds.value = nextIds;
      closeAndDeselectHidden(() =>
        keepingCursor(() => removeExpandedStackMembers(stackId)),
      );
      return;
    }
    const nextIds = new Set(expandedStackIds.value);
    nextIds.add(stackId);
    expandedStackIds.value = nextIds;
    const stackCount = getStackBadgeCount(img);
    let insertedCount = 0;
    const localMembers = getLocalStackMembers(stackId);
    if (localMembers.length > 1) {
      cacheExpandedStackMembers(stackId, localMembers);
      insertedCount = keepingCursor(() =>
        insertExpandedStackMembers(stackId, stackCount),
      );
    }

    const loaded = await ensureStackMembersLoaded(stackId, stackCount);
    if (!expandedStackIds.value.has(stackId)) {
      return;
    }
    if (loaded !== false) {
      const renderedIds = getRenderedStackMemberIds(stackId);
      const latestEntry = expandedStackMembers.value.get(stackId);
      const latestIds = Array.isArray(latestEntry?.ids) ? latestEntry.ids : [];
      if (
        insertedCount > 0 &&
        latestIds.length &&
        arraysEqualByString(renderedIds, latestIds)
      ) {
        return;
      }
      keepingCursor(() => {
        removeExpandedStackMembers(stackId);
        insertedCount = insertExpandedStackMembers(stackId, stackCount);
        if (insertedCount <= 0) {
          const resetExpanded = new Set(expandedStackIds.value);
          resetExpanded.delete(stackId);
          expandedStackIds.value = resetExpanded;
          removeExpandedStackMembers(stackId);
        }
      });
      return;
    }

    if (insertedCount <= 0) {
      const resetExpanded = new Set(expandedStackIds.value);
      resetExpanded.delete(stackId);
      expandedStackIds.value = resetExpanded;
      keepingCursor(() => removeExpandedStackMembers(stackId));
    }
  }

  function prefetchStackMembers(img) {
    const stackId = getPictureStackId(img);
    if (!stackId) return;
    void ensureStackMembersLoaded(stackId, getStackBadgeCount(img));
  }

  // ── Stack visual functions ────────────────────────────────────────────────
  // The stack's hue, which the grid draws its mat, its cover tab and a closed
  // stack's deck edges from, at the theme's `--stack-mat-*` lightness. Null when
  // the tile has no `hsl()` stack colour, which draws the untinted badge.
  function getStackMatHue(img) {
    return getStackHue(getStackCardColor(img));
  }

  /**
   * The open-stack mat for one tile: a solid surface in the stack's hue that
   * fills only the gap round the picture, never the picture itself. The theme
   * sets the lightness, so no row can turn it white.
   *
   * In the square grid every member takes half the gutter, which the CSS does
   * alone. In the justified grid a member takes the whole 2px seam, except
   * beside a member of another open stack, where each takes 1px and neither
   * covers the other. Two members of one stack both take the whole seam: the
   * overlap is one colour, and two halves that meet mid-pixel at a fractional
   * display scale leave a dark anti-aliased line between them. The caller passes no neighbour across
   * a row break, so a row end counts as an end of the run.
   *
   * @param {Object} img
   * @param {Object} [prev] the tile just before it on the same row, if any.
   * @param {Object} [next] the tile just after it on the same row, if any.
   * @returns {{class: Object, style: Object}|null} the mat element's
   *   attributes, or null when the tile is not in an open stack.
   */
  function getStackRunMark(img, prev, next) {
    if (!img || !isStackExpandedForImage(img)) return null;
    const hue = getStackMatHue(img);
    if (hue === null) return null;
    const stackId = getPictureStackId(img);
    const sharesSeam = (other) =>
      !!other &&
      isStackExpandedForImage(other) &&
      getPictureStackId(other) !== stackId;
    return {
      class: {
        "stack-run-mark--start": getPictureStackId(prev) !== stackId,
        "stack-run-mark--end": getPictureStackId(next) !== stackId,
        "stack-run-mark--share-start": sharesSeam(prev),
        "stack-run-mark--share-end": sharesSeam(next),
      },
      style: { "--stack-hue": hue },
    };
  }

  // ── Stack reorder drag ────────────────────────────────────────────────────
  function getStackReorderCount(stackId, fallbackCount) {
    if (!stackId) return 0;
    const entry = expandedStackMembers.value.get(stackId);
    const ids = Array.isArray(entry?.ids) ? entry.ids : [];
    if (ids.length) return ids.length;
    const images = Array.isArray(entry?.images) ? entry.images : [];
    if (images.length) return images.length;
    const fallback = Number(fallbackCount ?? 0);
    return Number.isFinite(fallback) ? fallback : 0;
  }

  function getDragImageIdFromEvent(event) {
    const payload = readInternalDragPayload(event?.dataTransfer);
    if (payload?.type !== "image-ids") return null;
    const ids = Array.isArray(payload.imageIds) ? payload.imageIds : [];
    return ids.length === 1 ? String(ids[0]) : null;
  }

  function buildStackReorderDragState(sourceId) {
    if (!sourceId) return null;
    const source = allGridImages.value.find(
      (item) => item?.id != null && String(item.id) === String(sourceId),
    );
    if (!source) return null;
    const stackId = getPictureStackId(source);
    if (!stackId || !expandedStackIds.value.has(stackId)) return null;
    const count = getStackReorderCount(stackId, getStackBadgeCount(source));
    if (count <= 1) return null;
    return { stackId, imageId: String(sourceId) };
  }

  // ── Drop pictures onto a stack (#3324) ────────────────────────────────────
  // The tile a drag would add its pictures to; drawn as a drop ring.
  const stackAddHoverId = ref(null);
  // Built once per grid change, not on every dragover event.
  const gridImageById = computed(
    () =>
      new Map(
        allGridImages.value
          .filter((item) => item?.id != null)
          .map((item) => [String(item.id), item]),
      ),
  );
  // A drag cancelled over a tile ends without a dragleave in some browsers.
  watch(dragSourceImageIds, (ids) => {
    if (!ids?.size) stackAddHoverId.value = null;
  });

  /**
   * The pictures a drag would add to `img`'s stack, or null when the drop is
   * not an add: `img` is loose, every dragged picture is already in the stack
   * (that is a reorder), or one of them is a member of another OPEN stack. The
   * server stacks a picture's whole stack with it, so dragging one member out
   * of an open stack would pull all its siblings along; a collapsed tile stands
   * for its whole stack, so dragging one merges the two stacks, as Stack does.
   *
   * @param {Object} img - the tile under the pointer.
   * @param {Array<string|number>} ids - the dragged pictures.
   * @returns {Array<string>|null}
   */
  function getStackAddIds(img, ids) {
    if (isReadOnly.value || img?.id == null) return null;
    const stackId = getPictureStackId(img);
    if (!stackId || !ids?.length) return null;
    const byId = gridImageById.value;
    const adding = [];
    for (const id of ids) {
      const source = byId.get(String(id));
      // Not on screen: which stack it is in is unknown, and it may be one
      // whose siblings the server would pull along. Refuse.
      if (!source) return null;
      const sourceStackId = getPictureStackId(source);
      if (sourceStackId === stackId) continue;
      if (sourceStackId && expandedStackIds.value.has(sourceStackId)) {
        return null;
      }
      adding.push(String(id));
    }
    return adding.length ? adding : null;
  }

  function getDragIdsFromEvent(event) {
    const payload = readInternalDragPayload(event?.dataTransfer);
    if (payload?.type === "image-ids" && Array.isArray(payload.imageIds)) {
      return payload.imageIds;
    }
    // During dragover the JSON body is protected; the grid's own drag says
    // which pictures it carries.
    return [...dragSourceImageIds.value];
  }

  async function addPicturesToStack(img, adding) {
    try {
      // The target leads, so the server keeps its stack when it merges.
      await createStack([img.id, ...adding].map(Number));
      const selected = new Set((selectedImageIds.value || []).map(String));
      if (adding.some((id) => selected.has(id))) clearSelection();
    } catch (err) {
      console.error("Failed to add pictures to a stack", {
        targetId: img.id,
        pictureIds: adding,
        err,
      });
      noticeStore.error(
        isLockedRefusal(err) && lockedSetsSentence(lockedSets(err))
          ? `Couldn't add to the stack: ${lockedSetsSentence(lockedSets(err))}`
          : `Couldn't add to the stack. ${errorDetail(err) || err?.message || ""}`.trim(),
        { key: "stack-add" },
      );
    }
    preserveScrollOnNextFetch.value = true;
    debouncedFetchAllGridImages();
  }

  function handleStackReorderDragOver(img, event) {
    let drag = stackReorderDrag.value;
    if (!drag) {
      const sourceId = getDragImageIdFromEvent(event);
      drag = buildStackReorderDragState(sourceId);
      if (drag) {
        stackReorderDrag.value = drag;
      }
    }
    if (!img?.id) return;
    const stackId = getPictureStackId(img);
    if (!drag || !stackId || stackId !== drag.stackId) {
      if (!getStackAddIds(img, getDragIdsFromEvent(event))) {
        stackAddHoverId.value = null;
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      stackAddHoverId.value = String(img.id);
      if (event?.dataTransfer) {
        event.dataTransfer.dropEffect = dropEffectFor(event.dataTransfer);
      }
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    setStackReorderHoverId(img.id);
    const bounds = event?.currentTarget?.getBoundingClientRect?.();
    if (
      bounds &&
      Number.isFinite(bounds.left) &&
      Number.isFinite(bounds.width)
    ) {
      const mid = bounds.left + bounds.width / 2;
      const side = event.clientX <= mid ? "left" : "right";
      setStackReorderHoverSide(side);
    }
    if (event?.dataTransfer) {
      event.dataTransfer.dropEffect = dropEffectFor(event.dataTransfer);
    }
  }

  function handleStackReorderDragLeave(img, event) {
    if (
      img?.id != null &&
      stackAddHoverId.value === String(img.id) &&
      !event?.currentTarget?.contains?.(event?.relatedTarget)
    ) {
      stackAddHoverId.value = null;
    }
    if (!stackReorderHoverId.value || !img?.id) return;
    if (String(img.id) !== stackReorderHoverId.value) return;
    const nextTarget = event?.relatedTarget;
    if (nextTarget && event?.currentTarget?.contains?.(nextTarget)) return;
    setStackReorderHoverId(null);
    setStackReorderHoverSide(null);
  }

  function applyStackOrderLocal(stackId, orderedIds) {
    const items = allGridImages.value.slice();
    const stackItems = items.filter(
      (item) => getPictureStackId(item) === stackId && item?.id != null,
    );
    if (stackItems.length <= 1) return;
    const stackCount = getStackReorderCount(
      stackId,
      getStackBadgeCount(stackItems[0]),
    );
    const orderedMembers = buildStackReorderedMembers(
      stackItems,
      orderedIds,
      stackCount,
    );
    if (!orderedMembers.length) return;
    const nextGrid = applyStackOrderToList(items, stackId, orderedMembers);
    keepingCursor(() => {
      setGridIndices(nextGrid);
      allGridImages.value = nextGrid;
    });

    const nextMembers = new Map(expandedStackMembers.value);
    nextMembers.set(stackId, {
      ids: orderedMembers.map((item) => String(item.id)),
      images: orderedMembers,
    });
    expandedStackMembers.value = nextMembers;

    const nextFetched = applyStackOrderToList(
      Array.isArray(lastFetchedGridImages.value)
        ? lastFetchedGridImages.value.slice()
        : [],
      stackId,
      orderedMembers,
    );
    lastFetchedGridImages.value = nextFetched;
  }

  // The latest save per stack, as its promise. A failed save only puts its
  // previous order back when nothing newer was sent: a later move was made on
  // top of this one, and its own save is what decides the stack's order now.
  const latestOrderSave = new Map();

  /**
   * Save one picture's new place. Only that picture is sent, so a screen that
   * shows an old order cannot write the rest of it back (#4015). The answer is
   * the order the server holds: when it is not the one on screen, the screen
   * was out of date and the grid is read again.
   */
  function persistStackMove(stackId, pictureId, orderedIds, previousIds) {
    const isLatest = () => latestOrderSave.get(stackId) === save;
    const save = saveStackMove(
      stackId,
      pictureId,
      orderedIds,
      previousIds,
      isLatest,
    );
    latestOrderSave.set(stackId, save);
  }

  async function saveStackMove(
    stackId,
    pictureId,
    orderedIds,
    previousIds,
    isLatest,
  ) {
    try {
      const saved = await setStackMemberPosition(
        stackId,
        Number(pictureId),
        orderedIds.indexOf(String(pictureId)),
      );
      const savedIds = saved?.picture_ids;
      if (
        isLatest() &&
        Array.isArray(savedIds) &&
        // Scrapheap members follow the live ones.
        !arraysEqualByString(savedIds.slice(0, orderedIds.length), orderedIds)
      ) {
        refetchAfterStackWrite();
      }
    } catch (err) {
      console.error(`Failed to save the order of stack ${stackId}`, err);
      noticeStore.error(
        `Couldn't save the stack order. ${errorDetail(err) || err?.message || "The previous order was restored."}`,
        { key: "stack-order-save" },
      );
      if (isLatest()) applyStackOrderLocal(stackId, previousIds);
    }
  }

  function handleStackReorderDrop(img, event) {
    let drag = stackReorderDrag.value;
    stackReorderDrag.value = null;
    const hoverSide = stackReorderHoverSide.value;
    setStackReorderHoverId(null);
    setStackReorderHoverSide(null);
    stackAddHoverId.value = null;
    if (!drag) {
      const sourceId = getDragImageIdFromEvent(event);
      drag = buildStackReorderDragState(sourceId);
    }
    if (!img?.id) return;
    const stackId = getPictureStackId(img);
    if (!drag || !stackId || stackId !== drag.stackId) {
      const adding = getStackAddIds(img, getDragIdsFromEvent(event));
      if (!adding) return;
      event.preventDefault();
      event.stopPropagation();
      void addPicturesToStack(img, adding);
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    const sourceId = String(drag.imageId);
    const targetId = String(img.id);
    if (sourceId === targetId) return;

    const stackItems = allGridImages.value.filter(
      (item) => getPictureStackId(item) === stackId && item?.id != null,
    );
    const currentIds = stackItems.map((item) => String(item.id));
    const fromIndex = currentIds.indexOf(sourceId);
    const toIndex = currentIds.indexOf(targetId);
    if (fromIndex === -1 || toIndex === -1 || fromIndex === toIndex) return;

    const nextIds = currentIds.slice();
    const [moved] = nextIds.splice(fromIndex, 1);
    const targetIndex = nextIds.indexOf(targetId);
    let insertIndex = targetIndex;
    if (hoverSide === "right") {
      insertIndex = targetIndex + 1;
    }
    if (insertIndex < 0) insertIndex = 0;
    if (insertIndex > nextIds.length) insertIndex = nextIds.length;
    nextIds.splice(insertIndex, 0, moved);

    applyStackOrderLocal(stackId, nextIds);
    persistStackMove(stackId, sourceId, nextIds, currentIds);
  }

  // ── Make cover / Move earlier / Move later ────────────────────────────────
  // The order of every OPEN stack, cover first, keyed by stack id. Sorted on
  // the stored position rather than read off the screen, so the numbers on the
  // tiles agree with the Cover flag under any sort; a move then lays the stack
  // out in that order (`applyStackOrderLocal`), as a drag does.
  const openStackOrder = computed(() => {
    const result = new Map();
    if (!expandedStackIds.value.size) return result;
    const byStack = new Map();
    for (const img of allGridImages.value) {
      const stackId = getPictureStackId(img);
      if (!stackId || img?.id == null) continue;
      if (!expandedStackIds.value.has(stackId)) continue;
      if (!byStack.has(stackId)) byStack.set(stackId, []);
      byStack.get(stackId).push(img);
    }
    for (const [stackId, members] of byStack) {
      if (members.length < 2) continue;
      // The order route needs every member, so a stack only partly on screen
      // has no order to offer: a move from it would be refused. The size comes
      // from the members list fetched on expand as well as the badge, and a
      // stack whose size nobody knows (stale rows carrying no count) offers no
      // order either, rather than trusting what happens to be on screen.
      const expected = Math.max(
        expandedStackMembers.value.get(stackId)?.ids?.length || 0,
        ...members.map(getStackBadgeCount),
      );
      if (expected < 2 || members.length < expected) continue;
      result.set(
        stackId,
        sortStackMembers(members).map((img) => String(img.id)),
      );
    }
    return result;
  });

  /**
   * Where a picture sits in its open stack, or null when its stack is not open.
   *
   * @param {Object} img
   * @returns {{stackId: string, position: number, count: number}|null}
   *   `position` is 0 for the cover.
   */
  function getOpenStackPlace(img) {
    const stackId = getPictureStackId(img);
    if (!stackId || img?.id == null) return null;
    const ids = openStackOrder.value.get(stackId);
    const position = ids ? ids.indexOf(String(img.id)) : -1;
    if (position === -1) return null;
    return { stackId, position, count: ids.length };
  }

  /**
   * One step of reordering an open stack, saved straight away.
   *
   * @param {string|number} pictureId
   * @param {"cover"|"earlier"|"later"} where
   * @returns {boolean} whether anything moved.
   */
  function moveStackMember(pictureId, where) {
    const img = allGridImages.value.find(
      (item) => item?.id != null && String(item.id) === String(pictureId),
    );
    const place = getOpenStackPlace(img);
    if (!place) return false;
    const currentIds = openStackOrder.value.get(place.stackId);
    const nextIds = moveStackMemberInOrder(currentIds, pictureId, where);
    if (!nextIds) return false;
    applyStackOrderLocal(place.stackId, nextIds);
    persistStackMove(place.stackId, pictureId, nextIds, currentIds);
    return true;
  }

  // ── Stack CRUD actions ────────────────────────────────────────────────────
  /**
   * Re-read the grid after a stack write, keeping the person's place.
   *
   * Forced (#3417): the server changed, so a read already under way is stale.
   * Unforced, the fetch is dropped while that read runs or just after it, and
   * the grid keeps showing the pictures as they were before this stack.
   */
  function refetchAfterStackWrite() {
    preserveScrollOnNextFetch.value = true;
    // Passed as well: the flag alone is cleared by a live update that lands
    // in the debounce window, and the refetch then blanks the grid (#3417).
    debouncedFetchAllGridImages({ force: true, preserveScroll: true });
  }

  function getLikenessGroupId(img) {
    if (!img) return null;
    const raw = img.stackIndex ?? img.stack_index ?? null;
    if (raw === null || raw === undefined) return null;
    const value = Number(raw);
    return Number.isFinite(value) ? value : null;
  }

  /**
   * Fold just-created stacks in the grid straight away.
   *
   * A refetch reads the whole list before it shows anything, which takes a
   * while on a large library. Folding here means the person sees the stack at
   * once (#3337), with the server's cover on it: `picture_ids` comes back in
   * stack order and the fold shows position 0 (#3709).
   *
   * The fold is the whole answer when the grid already held every member and
   * nothing else about the grid moved. Then a refetch would only re-read the
   * same picture, so the caller skips it. Otherwise it still runs:
   * - a member is not in the grid (a merged stack's hidden members, perhaps
   *   its cover, or Scrapheap members that change the badge);
   * - a member was already in a stack: an append or a merge, where an open
   *   stack's member strip was read before the write;
   * - a grid read is under way or the grid is still streaming in, so its rows
   *   are from before the write and would undo the fold (#3417);
   * - the sort is by stack time or likeness, which the write reorders.
   *
   * @param {Array<Object>} stacks - `POST /stacks` responses.
   * @returns {Promise<boolean>} true when the grid now matches the server and
   *   no refetch is needed.
   */
  async function foldNewStacksLocally(stacks) {
    if (!loadFoldsStacks.value) return false;
    const placeById = new Map();
    for (const stack of stacks) {
      const memberIds = Array.isArray(stack?.picture_ids)
        ? stack.picture_ids
        : [];
      if (stack?.id == null || memberIds.length < 2) continue;
      memberIds.forEach((id, position) => {
        placeById.set(getPictureId(id), {
          stack_id: stack.id,
          stack_position: position,
          stack_count: memberIds.length,
        });
      });
    }
    if (!placeById.size) return false;
    let folded = 0;
    let restacked = false;
    try {
      await keepViewAnchored(() => {
        lastFetchedGridImages.value = (lastFetchedGridImages.value || []).map(
          (img) => {
            const place = placeById.get(getPictureId(img?.id));
            if (!place) return img;
            folded += 1;
            if (getPictureStackId(img)) restacked = true;
            return { ...img, ...place };
          },
        );
        rebuildGridImagesFromLastFetch();
      });
    } catch (e) {
      // The stacks exist on the server; the refetch after this shows them.
      console.error(
        "Stacks were created but could not be folded in the grid:",
        stacks.map((stack) => stack?.id),
        e,
      );
      return false;
    }
    const streaming =
      imagesLoading.value ||
      (allGridImages.value || []).some((img) => img?.id == null);
    const sort = String(sortStore.selectedSort || "").toUpperCase();
    return (
      folded === placeById.size &&
      !restacked &&
      !streaming &&
      sort !== "STACK_UPDATED_AT" &&
      sort !== LIKENESS_GROUPS_SORT_KEY
    );
  }

  async function createStackFromSelection() {
    const ids = Array.isArray(selectedImageIds.value)
      ? selectedImageIds.value
      : [];
    if (!ids.length) return;
    const gridImages = Array.isArray(allGridImages.value)
      ? allGridImages.value
      : [];
    const gridIndexById = new Map(
      gridImages.map((img, i) => [String(img?.id), i]),
    );
    const sortedIds = ids.slice().sort((a, b) => {
      const ia = gridIndexById.get(String(a)) ?? Infinity;
      const ib = gridIndexById.get(String(b)) ?? Infinity;
      return ia - ib;
    });
    try {
      const stack = await createStack(sortedIds);
      clearSelection();
      if (!(await foldNewStacksLocally([stack]))) refetchAfterStackWrite();
    } catch (e) {
      console.error("Failed to create stack from selection:", e);
    }
  }

  async function dissolveSelectedStacks() {
    const stackIds = selectedMultipleStackIds.value;
    if (!stackIds.length) return;
    try {
      await Promise.all(
        stackIds.map(async (stackId) => {
          let idsToRemove;
          try {
            const stack = await getStack(stackId);
            idsToRemove = stack?.picture_ids;
          } catch (e) {
            console.error(
              `Failed to read the members of stack ${stackId}; skipping it`,
              e,
            );
            idsToRemove = null;
          }
          if (!Array.isArray(idsToRemove) || !idsToRemove.length) return;
          await removeStackMembers(stackId, idsToRemove);
          const removed = new Set(idsToRemove.map((id) => getPictureId(id)));
          allGridImages.value = allGridImages.value.map((img) => {
            if (!img || !removed.has(getPictureId(img.id))) return img;
            return {
              ...img,
              stack_id: null,
              stackId: null,
              stack_index: null,
              stackIndex: null,
              stack_position: null,
              stackPosition: null,
              stack_count: null,
              stackCount: null,
            };
          });
          const nextMembers = new Map(expandedStackMembers.value);
          nextMembers.delete(stackId);
          expandedStackMembers.value = nextMembers;
          const nextExpanded = new Set(expandedStackIds.value);
          if (nextExpanded.delete(stackId))
            expandedStackIds.value = nextExpanded;
        }),
      );
      clearSelection();
      refetchAfterStackWrite();
    } catch (e) {
      console.error("Failed to dissolve selected stacks:", e);
      reportStackDetachRefusal(e, "unstack");
    }
  }

  /**
   * Say why a detach was refused, and put the grid back where the server is.
   *
   * `DELETE /stacks/{id}/members` gained a 423 when a locked set freezes any
   * member of the stack. It could not answer that before, so every call site
   * here only logged. Two things follow from a refusal and neither is optional:
   * a locked set is the one refusal a user cannot diagnose without being told
   * which set, and a mixed selection may already have written its unlocked
   * stacks optimistically before the rejection skipped the corrective refetch,
   * which would leave the grid claiming pictures left stacks they are still in.
   *
   * @param {*} err - the rejection.
   * @param {string} action - verb for the message, e.g. "unstack".
   */
  function reportStackDetachRefusal(err, action) {
    if (isLockedRefusal(err)) {
      const sets = lockedSetsSentence(lockedSets(err));
      noticeStore.error(
        sets
          ? `Could not ${action}: ${sets}`
          : `Could not ${action}: a locked set freezes this stack.`,
      );
    }
    // The optimistic writes above landed for whichever stacks succeeded, and
    // the refetch that would have corrected them was skipped by the throw.
    refetchAfterStackWrite();
  }

  async function removeSelectedFromStack() {
    const stackId = selectedStackId.value;
    const ids = Array.isArray(selectedImageIds.value)
      ? selectedImageIds.value
      : [];
    if (!stackId || !ids.length) return;

    let idsToRemove = ids;
    if (!expandedStackIds.value.has(stackId)) {
      try {
        const stack = await getStack(stackId);
        const allMemberIds = stack?.picture_ids;
        if (Array.isArray(allMemberIds) && allMemberIds.length) {
          idsToRemove = allMemberIds;
        }
      } catch (e) {
        console.error(
          "Failed to fetch all stack members for dissolve, falling back to selected ids:",
          e,
        );
      }
    }

    try {
      await removeStackMembers(stackId, idsToRemove);
      const removed = new Set(idsToRemove.map((id) => getPictureId(id)));
      allGridImages.value = allGridImages.value.map((img) => {
        if (!img || !removed.has(getPictureId(img.id))) {
          return img;
        }
        return {
          ...img,
          stack_id: null,
          stackId: null,
          stack_index: null,
          stackIndex: null,
          stack_position: null,
          stackPosition: null,
          stack_count: null,
          stackCount: null,
        };
      });
      const nextMembers = new Map(expandedStackMembers.value);
      const entry = nextMembers.get(stackId);
      if (entry) {
        const nextIds = Array.isArray(entry.ids)
          ? entry.ids.filter((id) => !removed.has(getPictureId(id)))
          : [];
        const nextImages = Array.isArray(entry.images)
          ? entry.images.filter((img) => !removed.has(getPictureId(img?.id)))
          : [];
        if (nextIds.length || nextImages.length) {
          nextMembers.set(stackId, { ids: nextIds, images: nextImages });
        } else {
          nextMembers.delete(stackId);
          const nextExpanded = new Set(expandedStackIds.value);
          if (nextExpanded.delete(stackId)) {
            expandedStackIds.value = nextExpanded;
          }
        }
        expandedStackMembers.value = nextMembers;
      }
      clearSelection();
      refetchAfterStackWrite();
    } catch (e) {
      console.error("Failed to remove selected images from stack:", e);
      reportStackDetachRefusal(e, "remove these from the stack");
    }
  }

  async function createStacksFromSelectedGroups() {
    if (sortStore.selectedSort !== LIKENESS_GROUPS_SORT_KEY) return;
    const ids = Array.isArray(selectedImageIds.value)
      ? selectedImageIds.value
      : [];
    if (!ids.length) return;

    const source = Array.isArray(lastFetchedGridImages.value)
      ? lastFetchedGridImages.value
      : allGridImages.value;
    const images = Array.isArray(source) ? source : [];
    const imageById = new Map(
      images
        .filter((img) => img && img.id != null)
        .map((img) => [String(img.id), img]),
    );

    const groupIds = new Set();
    for (const id of ids) {
      const img = imageById.get(String(id));
      const groupId = getLikenessGroupId(img);
      if (groupId != null) {
        groupIds.add(groupId);
      }
    }

    if (!groupIds.size) return;

    const groupsToStack = [];
    const skippedGroups = [];
    for (const groupId of groupIds) {
      const members = images.filter(
        (img) => getLikenessGroupId(img) === groupId && img?.id != null,
      );
      const memberIds = Array.from(
        new Set(members.map((img) => Number(img.id)).filter(Number.isFinite)),
      );
      if (memberIds.length < 2) continue;
      const membersByStack = new Map();
      for (const member of members) {
        const sId = getPictureStackId(member);
        if (!sId) continue;
        if (!membersByStack.has(sId)) {
          membersByStack.set(sId, []);
        }
        membersByStack.get(sId).push(member);
      }
      if (membersByStack.size > 1) {
        skippedGroups.push(groupId);
        continue;
      }
      if (membersByStack.size === 1) {
        const [, stackedMembers] = Array.from(membersByStack.entries())[0];
        const stackedAnchorId = stackedMembers?.[0]?.id;
        const unstackedIds = memberIds.filter(
          (id) => !getPictureStackId(imageById.get(String(id))),
        );
        if (!unstackedIds.length) continue;
        const payloadIds = [stackedAnchorId, ...unstackedIds]
          .filter((id) => id != null)
          .map((id) => Number(id))
          .filter(Number.isFinite);
        if (payloadIds.length < 2) continue;
        groupsToStack.push(payloadIds);
        continue;
      }
      groupsToStack.push(memberIds);
    }

    if (!groupsToStack.length) return;

    try {
      const stacks = [];
      for (const memberIds of groupsToStack) {
        stacks.push(await createStack(memberIds));
      }
      if (skippedGroups.length) {
        // Partial outcome: the rest succeeded, so this is a warning, not an error.
        noticeStore.warning(
          `Skipped ${skippedGroups.length} group${skippedGroups.length === 1 ? "" : "s"} that already contain multiple stacks.`,
          { key: "stacks-from-groups-skipped" },
        );
      }
      clearSelection();
      if (!(await foldNewStacksLocally(stacks))) refetchAfterStackWrite();
    } catch (e) {
      console.error("Failed to create stacks from groups:", e);
    }
  }

  // Computed helpers (need selectedImageIds + allGridImages) ─────────────────

  // The grid's cards by String(id). It rebuilds only when the grid does, so a
  // selection change costs one lookup per selected id. A computed that reads the
  // selection must not walk allGridImages: that array is a deep ref, and a
  // 40k-card walk per click is what made switching the selection take seconds
  // in a large library (#3336). ImageGrid keeps its own copy of this index for
  // its own computeds.
  const gridCardById = computed(() =>
    indexCardsById(rawRows(allGridImages.value)),
  );

  const selectedStackId = computed(() => {
    const ids = Array.isArray(selectedImageIds.value)
      ? selectedImageIds.value
      : [];
    if (!ids.length) return null;
    const imageById = gridCardById.value;
    if (!imageById.size) return null;
    let stackId = null;
    for (const id of ids) {
      const img = imageById.get(String(id));
      const currentStackId = getPictureStackId(img);
      if (!currentStackId) return null;
      if (stackId === null) {
        stackId = currentStackId;
        continue;
      }
      if (stackId !== currentStackId) return null;
    }
    return stackId;
  });

  const selectedMultipleStackIds = computed(() => {
    const ids = Array.isArray(selectedImageIds.value)
      ? selectedImageIds.value
      : [];
    if (!ids.length) return [];
    const imageById = gridCardById.value;
    const stackIds = new Set();
    for (const id of ids) {
      const img = imageById.get(String(id));
      const sId = getPictureStackId(img);
      if (sId) stackIds.add(sId);
    }
    return [...stackIds];
  });

  const showRemoveFromStack = computed(() => selectedStackId.value !== null);

  return {
    // State
    expandedStackIds,
    expandedStackMembers,
    expandedStackLoading,
    stackVisualOrderMap,
    // Computeds re-exported for ImageGrid template
    selectedStackId,
    selectedMultipleStackIds,
    showRemoveFromStack,
    // Data helpers (used by useGridFetch and elsewhere)
    collapseStackImages,
    getLocalStackMembers,
    ensureStackMembersLoaded,
    mapGridImages,
    setGridIndices,
    hydrateGridImage,
    // Stack visual
    getStackCardColor,
    getStackMatHue,
    getStackRunMark,
    isStackExpandedForImage,
    // Stack expand / collapse
    keepingCursor,
    rebuildGridImagesFromLastFetch,
    reloadStackMembers,
    rereadHeldStacks,
    refreshExpandedStacksAfterFetch,
    loadExpandedStacksInView,
    expandAllStacks,
    collapseAllStacks,
    toggleStackExpand,
    prefetchStackMembers,
    emitStackStats,
    syncExpandAllStacksFromFetchedImages,
    collectExpandableStackIds,
    // Stack reorder drag, and dropping pictures onto a stack
    stackAddHoverId,
    handleStackReorderDragOver,
    handleStackReorderDragLeave,
    handleStackReorderDrop,
    // Make cover / Move earlier / Move later
    getOpenStackPlace,
    moveStackMember,
    // Stack CRUD
    createStackFromSelection,
    dissolveSelectedStacks,
    removeSelectedFromStack,
    getLikenessGroupId,
    createStacksFromSelectedGroups,
  };
}
