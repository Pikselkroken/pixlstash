import { onUnmounted, watch } from "vue";
import { isReadOnly } from "../utils/apiClient";
import { useDedupStore } from "../stores/useDedupStore";
import { useEntityListsStore } from "../stores/useEntityListsStore";
import { useLockedSetsStore } from "../stores/useLockedSetsStore";
import { useSidebarStore } from "../stores/useSidebarStore";

const SIDEBAR_REFRESH_DEBOUNCE_MS = 150;
const SIDEBAR_REFRESH_PICTURES_DEBOUNCE_MS = 800;

/**
 * Debounced sidebar refreshes.
 *
 * A burst of websocket events would otherwise refetch the sidebar's entity
 * lists once per event; these coalesce that into one refresh. The pictures
 * variant is debounced far longer because it is the expensive one, and it
 * carries a flash flag so the refresh that lands can highlight what changed.
 *
 * @param {object} deps
 * @param {import("vue").Ref} deps.sidebarRef - the sidebar's template ref.
 */
export function useSidebarRefresh({ sidebarRef }) {
  const dedupStore = useDedupStore();
  const entityListsStore = useEntityListsStore();
  const lockedSetsStore = useLockedSetsStore();
  const sidebarStore = useSidebarStore();

  let sidebarRefreshDebounceTimeout = null;
  let sidebarRefreshPicturesDebounceTimeout = null;
  let sidebarRefreshPicturesFlash = false;

  // A refresh asked for while the sidebar is not reachable yet is owed, not
  // dropped. `<v-app>` renders its content inside a Suspense boundary, so when
  // the first render holds an async component (the workflows, models,
  // duplicates, insights and moves views, or the review overlay on any route)
  // the sidebar's template ref is assigned only once that chunk has loaded -
  // after App.vue's mounted hook has already asked for the start-up refresh.
  // Nothing asks again until some later event happens to, so the sidebar kept
  // the names the shared lists gave it and never fetched its own thumbnails,
  // counts or share marks. A library switch reloads onto the route it was on,
  // which is how that became "thumbnails missing until restart".
  let owedSidebarRefresh = null;
  watch(sidebarRef, (sidebar) => {
    if (!sidebar || !owedSidebarRefresh) return;
    const options = owedSidebarRefresh;
    owedSidebarRefresh = null;
    sidebar.refreshSidebar(options);
  });

  function refreshSidebar(options = {}) {
    // The shared character/set/project lists ride the same triggers (this is what
    // `characters_changed` lands on). Refetch ONLY - a ws payload never writes
    // into the cache, since `origin_client_id` is echo-matching, not authority
    // (integration_architecture.md §8.1). A mounted sidebar invalidates all
    // three lists from its own readers, so a second invalidation here would
    // queue a trailing read of each behind them. Without a sidebar this is the
    // only refetch, for a context menu that is still reading the lists.
    if (sidebarRef.value) {
      sidebarRef.value.refreshSidebar(options);
    } else {
      owedSidebarRefresh = { ...owedSidebarRefresh, ...options };
      entityListsStore.invalidate();
    }
    // The locked-sets store shares the sidebar's refresh triggers (manual emits,
    // characters_changed, and pictures_changed via the debounced pictures path,
    // which also fires on a lock/unlock PATCH's CHANGED_PICTURES event). The store
    // coalesces overlapping fetches, so calling it here on every refresh is cheap.
    lockedSetsStore.fetch();
    // The duplicates badge rides the same triggers: an import, a stack or a
    // verdict all move the count, and every one of them already causes a sidebar
    // refresh. The per-scope cache goes with it, since a context menu opened
    // afterwards must not quote a pre-change number.
    if (!isReadOnly.value) {
      dedupStore.invalidateScopeCounts();
      dedupStore.refreshCounts();
    }
    // The grid's rail counts the view's pictures, which the same triggers
    // move (a delete, a restore, a set or person change). It reads again on
    // this while open.
    sidebarStore.noteCountsChanged();
  }

  function refreshSidebarDebounced() {
    if (sidebarRefreshDebounceTimeout) {
      clearTimeout(sidebarRefreshDebounceTimeout);
    }
    sidebarRefreshDebounceTimeout = setTimeout(() => {
      sidebarRefreshDebounceTimeout = null;
      refreshSidebar();
    }, SIDEBAR_REFRESH_DEBOUNCE_MS);
  }

  function refreshSidebarPicturesDebounced(flash) {
    if (flash) sidebarRefreshPicturesFlash = true;
    if (sidebarRefreshPicturesDebounceTimeout) {
      clearTimeout(sidebarRefreshPicturesDebounceTimeout);
    }
    sidebarRefreshPicturesDebounceTimeout = setTimeout(() => {
      sidebarRefreshPicturesDebounceTimeout = null;
      const doFlash = sidebarRefreshPicturesFlash;
      sidebarRefreshPicturesFlash = false;
      refreshSidebar(doFlash ? { flashCounts: true } : {});
    }, SIDEBAR_REFRESH_PICTURES_DEBOUNCE_MS);
  }

  onUnmounted(() => {
    if (sidebarRefreshDebounceTimeout) {
      clearTimeout(sidebarRefreshDebounceTimeout);
      sidebarRefreshDebounceTimeout = null;
    }
    if (sidebarRefreshPicturesDebounceTimeout) {
      clearTimeout(sidebarRefreshPicturesDebounceTimeout);
      sidebarRefreshPicturesDebounceTimeout = null;
    }
  });

  return {
    refreshSidebar,
    refreshSidebarDebounced,
    refreshSidebarPicturesDebounced,
  };
}
