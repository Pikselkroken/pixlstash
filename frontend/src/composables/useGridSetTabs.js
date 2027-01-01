// The grid's side of set tabs (#3320): which tabs each card draws, opening a
// set from one, and dropping a dragged set onto a card to add the picture.
//
// The tabs themselves are components/widgets/SetTabs.vue; the drag state and
// the rules are utils/setDrag.js.

import { computed, onUnmounted, ref, watch } from "vue";
import {
  bulkAddPicturesToSet,
  getPictureSetMembership,
} from "../api/pictureSets.js";
import { useEntityListsStore } from "../stores/useEntityListsStore";
import { useGridStore } from "../stores/useGridStore";
import { useNoticeStore } from "../stores/useNoticeStore";
import { errorDetail } from "../utils/apiError";
import {
  activeSetDrag,
  cardSets,
  isSetDrag,
  onSetMembershipChange,
  setDropRefusal,
} from "../utils/setDrag.js";

/**
 * @param {Object} deps
 * @param {import("vue").Ref<Array<Object>>} deps.allGridImages
 * @param {import("vue").Ref<Array<Object>>} deps.lastFetchedGridImages
 * @param {import("vue").Ref<Array<Object>|null>} deps.pendingGridImages - the
 *   list a fetch parked while the lightbox was open; closing it installs that.
 * @param {import("vue").Ref<Array>} deps.selectedImageIds
 * @param {import("vue").Ref<Array<number>>} deps.viewedSetIds - the sets the
 *   grid is showing, whose tabs would say nothing.
 * @param {import("vue").Ref<boolean>} deps.isReadOnly
 * @param {(set: Object) => void} deps.openSet - navigate to a set.
 */
export function useGridSetTabs({
  allGridImages,
  lastFetchedGridImages,
  pendingGridImages,
  selectedImageIds,
  viewedSetIds,
  isReadOnly,
  openSet,
}) {
  const entityLists = useEntityListsStore();
  const gridStore = useGridStore();
  const noticeStore = useNoticeStore();

  const setsById = computed(
    () => new Map((entityLists.pictureSets || []).map((s) => [Number(s.id), s])),
  );

  /** The set rows a card draws as tabs. */
  function cardSetTabs(img) {
    if (isReadOnly.value || !gridStore.showSetTabs || !img?.id) return [];
    return cardSets(img.set_ids, setsById.value, viewedSetIds.value);
  }

  function openSetFromTab(set) {
    if (set?.id != null) openSet(set);
  }

  // ── Dropping a set on a card ─────────────────────────────────────────────
  // The card under a set drag: `{ id, refusal, count }`.
  const setDropHover = ref(null);

  /** The pictures a drop on `img` adds: the selection when it is selected. */
  function dropTargets(img) {
    const selected = (selectedImageIds.value || []).map(String);
    if (!selected.includes(String(img.id))) return [img];
    const byId = new Map(
      (allGridImages.value || [])
        .filter((item) => item?.id != null)
        .map((item) => [String(item.id), item]),
    );
    return selected.map((id) => byId.get(id) || { id: Number(id) });
  }

  /** What a card shows while a set is dragged over it, or null. */
  function setDropFor(img) {
    const hover = setDropHover.value;
    const drag = activeSetDrag.value;
    if (!hover || !drag || img?.id == null) return null;
    if (String(hover.id) !== String(img.id)) return null;
    const label =
      hover.refusal ||
      (hover.count > 1
        ? `Add ${hover.count} selected to ${drag.name}`
        : `Add to ${drag.name}`);
    return { drag, refused: Boolean(hover.refusal), label };
  }

  /**
   * dragover on a card. Returns false when the drag is not a set, so the
   * caller hands it on (stack reorder).
   */
  function handleSetDragOver(img, event) {
    if (!isSetDrag(event?.dataTransfer)) return false;
    if (isReadOnly.value || img?.id == null) return true;
    const targets = dropTargets(img);
    const refusal = setDropRefusal(activeSetDrag.value, targets);
    const count = targets.filter(
      (t) =>
        !(t.set_ids || []).map(Number).includes(Number(activeSetDrag.value?.id)),
    ).length;
    setDropHover.value = { id: img.id, refusal, count };
    // A refused drop is not accepted, so the browser shows no-drop and sends
    // nothing.
    if (!refusal && activeSetDrag.value) {
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
    }
    return true;
  }

  function handleSetDragLeave(img, event) {
    if (!isSetDrag(event?.dataTransfer)) return false;
    const next = event?.relatedTarget;
    if (next && event?.currentTarget?.contains?.(next)) return true;
    if (setDropHover.value && String(setDropHover.value.id) === String(img?.id))
      setDropHover.value = null;
    return true;
  }

  /**
   * drop on a card. Synchronous on purpose: the template chains it with `||`
   * to the stack reorder drop, and an async function's Promise is always
   * truthy, which would swallow every reorder.
   */
  function handleSetDrop(img, event) {
    if (!isSetDrag(event?.dataTransfer)) return false;
    event.preventDefault();
    event.stopPropagation();
    const drag = activeSetDrag.value;
    setDropHover.value = null;
    if (!drag || isReadOnly.value || img?.id == null) return true;
    const targets = dropTargets(img);
    if (setDropRefusal(drag, targets)) return true;
    const ids = targets
      .filter((t) => !(t.set_ids || []).map(Number).includes(Number(drag.id)))
      .map((t) => Number(t.id));
    void addDroppedPictures(drag, ids);
    return true;
  }

  async function addDroppedPictures(drag, ids) {
    try {
      // The same bulk add the sidebar's picture drop uses: one undoable
      // operation, members already in the set skipped. The cards' tabs update
      // through the membership listener below.
      await bulkAddPicturesToSet(drag.id, ids);
      await entityLists.invalidate(["sets"]);
    } catch (err) {
      console.error("Could not add pictures to a set by drag", {
        setId: drag.id,
        pictureIds: ids,
        err,
      });
      noticeStore.error(
        `Couldn't add to ${drag.name}. ${errorDetail(err) || err?.message || ""}`.trim(),
        { key: "set-tab-drop" },
      );
    }
  }

  watch(activeSetDrag, (drag) => {
    if (!drag) setDropHover.value = null;
  });

  // ── Keeping the tabs current ─────────────────────────────────────────────
  function patchSetIds(list, change) {
    const ids = new Set(change.pictureIds.map(String));
    for (const item of list || []) {
      if (item?.id == null || !ids.has(String(item.id))) continue;
      const current = (item.set_ids || []).map(Number);
      const has = current.includes(change.setId);
      if (change.added && !has) {
        item.set_ids = [...current, change.setId].sort((a, b) => a - b);
      } else if (!change.added && has) {
        item.set_ids = current.filter((id) => id !== change.setId);
      }
    }
  }

  const stopListening = onSetMembershipChange((change) => {
    patchSetIds(allGridImages.value, change);
    if (lastFetchedGridImages?.value !== allGridImages.value)
      patchSetIds(lastFetchedGridImages?.value, change);
  });
  onUnmounted(stopListening);

  // Picture id -> the newest refreshSetIds read naming it. An undo's read and
  // its redo's can answer in either order; only the newer one may write.
  const newestSetIdsRead = new Map();

  /** Every row the grid shows or will show for the given picture ids. */
  function rowsFor(ids) {
    return [
      ...new Set([
        ...(allGridImages.value || []),
        ...(lastFetchedGridImages?.value || []),
        ...(pendingGridImages?.value || []),
      ]),
    ].filter((item) => item?.id != null && ids.has(String(item.id)));
  }

  /**
   * Re-read the sets of the named cards, for a `set_ids` event: an undo, a
   * redo or a change made in another window.
   *
   * @param {Array<number|string>} pictureIds
   */
  async function refreshSetIds(pictureIds) {
    if (isReadOnly.value) return;
    const rows = rowsFor(new Set((pictureIds || []).map(String)));
    if (!rows.length) return;
    const ids = [...new Set(rows.map((item) => Number(item.id)))];
    const read = {};
    for (const id of ids) newestSetIdsRead.set(String(id), read);
    let membership = null;
    try {
      // Deleted too: the listing's `set_ids` counts a binned picture's sets.
      membership = await getPictureSetMembership(ids, { includeDeleted: true });
    } catch (err) {
      console.error("Could not re-read set tabs", { pictureIds: ids, err });
    }
    const owned = new Set(
      ids.map(String).filter((id) => newestSetIdsRead.get(id) === read),
    );
    for (const id of owned) newestSetIdsRead.delete(id);
    if (membership === null) return;
    const setsOf = new Map();
    for (const [setId, memberIds] of Object.entries(membership || {})) {
      for (const memberId of memberIds) {
        const key = String(memberId);
        if (!setsOf.has(key)) setsOf.set(key, []);
        setsOf.get(key).push(Number(setId));
      }
    }
    // Looked up again: a card refresh may have replaced a row meanwhile.
    for (const item of rowsFor(owned)) {
      item.set_ids = [...(setsOf.get(String(item.id)) || [])].sort(
        (a, b) => a - b,
      );
    }
  }

  return {
    cardSetTabs,
    refreshSetIds,
    openSetFromTab,
    setDropFor,
    handleSetDragOver,
    handleSetDragLeave,
    handleSetDrop,
  };
}
