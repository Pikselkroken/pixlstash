import { nextTick, onMounted, onUnmounted, watch } from "vue";
import { useLightboxWindowStore } from "../stores/useLightboxWindowStore";

// Query keys about the lightbox rather than the view under it.
const LIGHTBOX_ONLY_QUERY = ["overlay", "from", "window", "pair"];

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
    const location = {
      path: route.path,
      query: { ...viewQuery(route.query), overlay: String(id) },
    };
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

  /** Detached window: show what the main window asked for. */
  function follow({ location, href }) {
    const id = location?.query?.overlay;
    if (id == null) return;
    if (
      location.path !== route.path ||
      !sameView(location.query, route.query)
    ) {
      // Another view: its grid is the filmstrip, so load the window on it.
      window.location.replace(href);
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
    if (!store.isLightboxWindow) return;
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
    // The shared cursor: every picture shown here, filmstrip steps included.
    watch(
      () => lightboxRef.value?.currentPicture?.()?.id,
      (id) => {
        if (id != null) store.announce(id);
      },
    );
    // The window is the Lightbox: when it closes (the back button, the last
    // picture deleted), so does the window.
    watch(lightboxOpen, (open) => {
      if (!open) window.close();
    });
  } else {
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
  }

  return { store, openOnDisplay2, detach, attachToMain };
}
