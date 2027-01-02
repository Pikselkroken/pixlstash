import { nextTick, onMounted, onUnmounted, watch } from "vue";
import { useFilterStore } from "../stores/useFilterStore";
import { useLightboxWindowStore } from "../stores/useLightboxWindowStore";
import { useSearchStore } from "../stores/useSearchStore";
import { useSortStore } from "../stores/useSortStore";
import { COLOUR_AMOUNT_DEFAULT } from "../utils/colourSwatches";

// Query keys about the lightbox rather than the view under it.
const LIGHTBOX_ONLY_QUERY = ["overlay", "from", "window", "pair"];
// Detached window: the Lightbox's tab and Edit instruction over a reload.
const RELOAD_HANDOFF_KEY = "pixlstash:lightboxReloadHandoff";

// The grid's listing state that no route holds: the filter menu, the text and
// picture searches and the sort, as `[store, key, default]`. The detached
// window starts with none of it, so it travels on that window's URL as
// `?listing=` (#3886), each key still at its default left out. Applied in this
// order: a new query resets `textMatchesOnly`, and a new person clears
// `faceClusterFilter`, so both come after what resets them. The Random sort's
// seed is not here: see `listingQuery`.
const LISTING_STATE = [
  ["search", "searchQuery", ""],
  ["search", "textMatchesOnly", false],
  ["search", "imageSearchPictureIds", []],
  ["search", "faceSearchFaceId", null],
  ["search", "suggestPerson", null],
  ["search", "suggestSet", null],
  ["sort", "selectedSort", ""],
  ["sort", "selectedDescending", true],
  ["sort", "selectedSimilarityCharacter", null],
  ["sort", "stackThreshold", null],
  ["filter", "mediaTypeFilter", "all"],
  ["filter", "minScoreFilter", null],
  ["filter", "maxScoreFilter", null],
  ["filter", "unscoredOnlyFilter", false],
  ["filter", "favouriteOnlyFilter", false],
  ["filter", "smartScoreBucketFilter", null],
  ["filter", "resolutionBucketFilter", null],
  ["filter", "tagFilter", []],
  ["filter", "tagRejectedFilter", []],
  ["filter", "tagConfidenceAboveFilter", []],
  ["filter", "tagConfidenceBelowFilter", []],
  ["filter", "colourFilter", []],
  ["filter", "colourAmountFilter", COLOUR_AMOUNT_DEFAULT],
  ["filter", "dateFromFilter", ""],
  ["filter", "dateToFilter", ""],
  ["filter", "faceBboxFilter", null],
  ["filter", "sharedOnlyFilter", false],
  ["filter", "importedFromFilter", null],
  ["filter", "noCharacterFilter", false],
  ["filter", "noSetFilter", false],
  ["filter", "comfyuiModelFilter", []],
  ["filter", "comfyuiLoraFilter", []],
  ["filter", "impossibleSources", []],
  ["filter", "stackStateFilter", "all"],
  ["filter", "workflowFilter", []],
  ["filter", "faceClusterFilter", null],
];

function listingStores() {
  return {
    filter: useFilterStore(),
    search: useSearchStore(),
    sort: useSortStore(),
  };
}

/**
 * The grid's listing state as a `?listing=` value, or null when every key is
 * at its default.
 */
export function listingQuery(stores = listingStores()) {
  const state = {};
  for (const [name, key, fallback] of LISTING_STATE) {
    const value = stores[name][key];
    if (JSON.stringify(value) !== JSON.stringify(fallback)) state[key] = value;
  }
  // The Random sort's order is its seed. It has no default, and under another
  // sort it orders nothing, so it goes only with Random. Shuffle changes only
  // the seed, and so reaches display 2 too.
  if (stores.sort.selectedSort === "RANDOM") {
    state.randomSeed = stores.sort.randomSeed;
  }
  return Object.keys(state).length ? JSON.stringify(state) : null;
}

/** Write a `?listing=` value into the stores: the keys it leaves out reset. */
export function applyListingQuery(raw, stores = listingStores()) {
  let state = {};
  if (raw) {
    try {
      state = JSON.parse(raw);
    } catch (err) {
      console.warn(
        "[lightbox-window] could not read ?listing=; the filmstrip shows the view unfiltered",
        raw,
        err,
      );
    }
    if (state === null || typeof state !== "object") {
      console.warn(
        "[lightbox-window] ?listing= is not an object; the filmstrip shows the view unfiltered",
        raw,
      );
      state = {};
    }
  }
  for (const [name, key, fallback] of LISTING_STATE) {
    stores[name][key] = Object.hasOwn(state, key)
      ? state[key]
      : structuredClone(fallback);
  }
  // After `selectedSort`: its change to Random drew a seed of this window's
  // own, which the main window's replaces.
  if (Number.isInteger(state.randomSeed)) {
    stores.sort.randomSeed = state.randomSeed;
  } else if (stores.sort.selectedSort === "RANDOM") {
    console.warn(
      "[lightbox-window] ?listing= has the Random sort but no seed; the filmstrip's order differs from the grid's",
      raw,
    );
  }
}

/** A route query without its lightbox keys: the view the grid shows. */
export function viewQuery(query) {
  const rest = { ...(query || {}) };
  for (const key of LIGHTBOX_ONLY_QUERY) delete rest[key];
  return rest;
}

/** Whether two route queries name the same view, lightbox keys aside. */
export function sameView(a, b) {
  const left = viewQuery(a);
  const right = viewQuery(b);
  const keys = Object.keys(left);
  if (keys.length !== Object.keys(right).length) return false;
  return keys.every(
    (key) => JSON.stringify(left[key]) === JSON.stringify(right[key]),
  );
}

/**
 * The grid's side of the detached Lightbox (#3331). Both windows run a grid;
 * this wires it to the other window through `useLightboxWindowStore`.
 *
 * Main window: opening a picture shows it on display 2, a single selection
 * follows into it, and display 2's picture is selected here (one cursor).
 * Detached window: it says which picture it shows, follows the main window,
 * and closes when its Lightbox does.
 *
 * @param {object} deps - the grid's own state and paths.
 */
export function useDetachedLightbox({
  route,
  router,
  lightboxOpen,
  lightboxRef,
  selectedImageIds,
  sidebarStore,
  noticeStore,
  openLightbox,
  closeLightbox,
  selectAndRevealPicture,
  runGridAction,
}) {
  const store = useLightboxWindowStore();
  store.connect();
  // Main window: the selection a display-2 cursor move made, which must not
  // be sent back as a new picture to show (a stack member selects its cover).
  let selectedByCursor = null;

  /** Where a picture opens on display 2, and that window's URL for it. */
  function display2Location(id) {
    const query = { ...viewQuery(route.query), overlay: String(id) };
    const listing = listingQuery();
    if (listing) query.listing = listing;
    store.sentListing = listing;
    const location = { path: route.path, query };
    const href = router.resolve({
      ...location,
      query: { ...location.query, window: "lightbox", pair: store.pairId },
    }).href;
    return { location, href };
  }

  function refused() {
    console.warn(
      "[lightbox-window] the browser refused to open the Lightbox window",
    );
    noticeStore.error(
      "The browser blocked the Lightbox window. Allow pop-ups for PixlStash and try again.",
      { key: "lightbox-window-blocked" },
    );
  }

  /**
   * Main window, while detached: show `id` on display 2 instead of opening
   * the Lightbox here. False when this is not the main window detached, or
   * the window was refused (the caller then opens it here, as before).
   */
  function openOnDisplay2(id) {
    if (store.isLightboxWindow || !store.detached) return false;
    const { location, href } = display2Location(id);
    if (store.show(location, href)) return true;
    refused();
    return false;
  }

  /** Title bar: the open picture, its tab and edit move to display 2. */
  function detach() {
    if (store.isLightboxWindow || !lightboxOpen.value) return;
    const picture = lightboxRef.value?.currentPicture?.();
    if (picture?.id == null) return;
    const state = {
      ...lightboxRef.value?.handoffState?.(),
      railOpen: sidebarStore.lightboxRailOpen,
    };
    const { location, href } = display2Location(picture.id);
    if (!store.detach(location, href, state)) {
      refused();
      return;
    }
    closeLightbox(false);
    selectAndRevealPicture(picture);
  }

  /** Detached window: go back into the main window with what is open. */
  function attachToMain() {
    const picture = lightboxRef.value?.currentPicture?.();
    store.sendAttach({
      id: picture?.id ?? route.query.overlay ?? null,
      railOpen: sidebarStore.lightboxRailOpen,
      ...lightboxRef.value?.handoffState?.(),
    });
    window.close();
  }

  async function restore(state) {
    if (!state) return;
    if (typeof state.railOpen === "boolean") {
      sidebarStore.lightboxRailOpen = state.railOpen;
    }
    await nextTick();
    lightboxRef.value?.restoreHandoff?.(state);
  }

  /**
   * Detached window: keep the Lightbox's tab and Edit instruction over a
   * reload onto the same picture (a new listing), as Detach hands them over,
   * and the Edit work not yet applied (a selection, a crop frame), which the
   * reload would otherwise throw away.
   */
  function keepForReload(id) {
    const picture = lightboxRef.value?.currentPicture?.();
    if (picture?.id == null || String(picture.id) !== String(id)) return;
    const state = {
      ...lightboxRef.value?.handoffState?.(),
      editDraft: lightboxRef.value?.editDraft?.() ?? null,
      railOpen: sidebarStore.lightboxRailOpen,
      id: String(picture.id),
    };
    try {
      window.sessionStorage.setItem(RELOAD_HANDOFF_KEY, JSON.stringify(state));
    } catch (err) {
      console.warn(
        "[lightbox-window] could not keep the Lightbox's tab and Edit work; they reset on the new listing",
        err,
      );
    }
  }

  /** Detached window: what `keepForReload` kept before this load, once. */
  function takeKeptState() {
    try {
      const raw = window.sessionStorage.getItem(RELOAD_HANDOFF_KEY);
      window.sessionStorage.removeItem(RELOAD_HANDOFF_KEY);
      return raw ? JSON.parse(raw) : null;
    } catch (err) {
      console.warn(
        "[lightbox-window] could not read the Lightbox's kept tab and Edit instruction; they reset",
        err,
      );
      return null;
    }
  }

  /** Detached window: show what the main window asked for. */
  function follow({ location, href }) {
    const id = location?.query?.overlay;
    if (id == null) return;
    if (
      location.path !== route.path ||
      !sameView(location.query, route.query)
    ) {
      // Another view: its grid is the filmstrip, so load the window on it.
      keepForReload(id);
      store.reloadTo(href);
      return;
    }
    if (lightboxOpen.value) lightboxRef.value?.showPicture?.(id);
    else openLightbox({ id });
  }

  function handle(message) {
    if (store.isLightboxWindow) {
      if (message.type === "show") follow(message);
      else if (message.type === "handoff") void restore(message.state);
      else if (message.type === "attach") attachToMain();
      return;
    }
    if (message.type === "here" && message.id != null) {
      // A filter, search or sort change made while display 2 loaded found no
      // window to send to: it goes now, on the picture display 2 answered on.
      if (store.detached && listingQuery() !== store.sentListing) {
        openOnDisplay2(message.id);
      }
      const ids = selectedImageIds.value || [];
      if (ids.length === 1 && String(ids[0]) === String(message.id)) return;
      // The selection the reveal made (a stack member selects its cover),
      // read back: it is assigned synchronously. Only a reveal that selected
      // something is recorded, so a picture not in this grid swallows nothing.
      const before = selectedImageIds.value;
      selectAndRevealPicture({ id: message.id });
      selectedByCursor =
        selectedImageIds.value !== before
          ? ((selectedImageIds.value || [])[0] ?? null)
          : null;
    } else if (message.type === "attach" && message.state?.id != null) {
      openLightbox({ id: message.state.id });
      void restore(message.state);
    } else if (message.type === "grid") {
      runGridAction(message.action, message.id);
    } else if (message.type === "navigate" && message.to) {
      router.push(message.to).catch((err) => {
        console.error("[lightbox-window] could not go to", message.to, err);
      });
    }
  }

  // Detached window: anywhere off the Lightbox (a Recipe link to Workflows or
  // Models) is the main window's to go to. Followed here, this window would
  // lose its grid and with it the Lightbox, Attach and every message.
  let removeGuard = null;
  onMounted(() => {
    store.setHandler(handle);
    if (!store.isLightboxWindow) {
      // Models and Workflows set filters while no grid is up to send them.
      if (
        store.live &&
        store.shownId != null &&
        listingQuery() !== store.sentListing
      ) {
        openOnDisplay2(store.shownId);
      }
      return;
    }
    removeGuard = router.beforeEach((to) => {
      if (to.query?.window === "lightbox") return true;
      store.sendNavigate(to.fullPath);
      return false;
    });
  });
  onUnmounted(() => {
    store.setHandler(null);
    removeGuard?.();
  });

  if (store.isLightboxWindow) {
    // The main grid's filters, search and sort, before this grid's first
    // load: the Lightbox freezes its filmstrip on that load and never closes,
    // so a later change could not reach it (#3886). After App.vue's route
    // sync, so the person a face cluster belongs to is already set.
    applyListingQuery(
      new URLSearchParams(window.location.search).get("listing"),
    );
    // The shared cursor: every picture shown here, filmstrip steps included.
    // The first one gets back what a reload onto it kept.
    let kept = takeKeptState();
    watch(
      () => lightboxRef.value?.currentPicture?.()?.id,
      (id) => {
        if (id == null) return;
        store.announce(id);
        if (!kept) return;
        const state = kept;
        kept = null;
        if (String(id) === state.id) void restore(state);
      },
    );
    // The window is the Lightbox: when it closes (the back button, the last
    // picture deleted), so does the window.
    watch(lightboxOpen, (open) => {
      if (!open) window.close();
    });
  } else {
    if (!store.detached) store.sentListing = listingQuery();
    // A single selection in the grid follows onto display 2 while it is up.
    watch(selectedImageIds, (ids) => {
      if (!store.detached || !store.live || ids?.length !== 1) return;
      const id = ids[0];
      // The cursor's own selection is skipped once; a later click on the
      // same card (a stack's cover) is the reader's and goes through.
      const fromCursor = String(id) === String(selectedByCursor);
      selectedByCursor = null;
      if (fromCursor || String(id) === String(store.shownId)) return;
      openOnDisplay2(id);
    });
    // A filter, search or sort change here changes display 2's filmstrip too:
    // the picture on display 2 is sent again with it, and that window loads
    // on the new listing. A search changes on Enter, not per keystroke.
    watch(
      () => listingQuery(),
      () => {
        if (!store.detached || !store.live || store.shownId == null) return;
        openOnDisplay2(store.shownId);
      },
    );
  }

  return { store, openOnDisplay2, detach, attachToMain };
}
