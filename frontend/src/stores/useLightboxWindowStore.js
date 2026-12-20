import { ref } from "vue";
import { defineStore } from "pinia";

/**
 * The detached Lightbox (#3331): the Lightbox moved into a window of its own,
 * for a second display, while the grid stays up in the main window.
 *
 * The detached window is the same app on the same route, marked with
 * `?window=lightbox`. It runs its own grid (hidden) so the Lightbox keeps
 * every path it has today, and its own socket, so a change made in one window
 * reaches the other the way any other change does. The two windows only talk
 * about which picture is on display 2, over one BroadcastChannel. The main
 * grid's filters, search and sort travel on the detached window's URL
 * (`?listing=`, see `useDetachedLightbox`), so a `show` with another listing
 * reloads that window like one for another view:
 *
 * | message   | from     | means                                             |
 * |-----------|----------|---------------------------------------------------|
 * | `ping`    | main     | is a detached window up? It answers with `here`   |
 * | `here`    | detached | it shows picture `id`: the shared cursor          |
 * | `gone`    | detached | it closed: dock again (`reload`: it comes back)   |
 * | `show`    | main     | show `location` (a route with `?overlay=`)        |
 * | `handoff` | main     | the tab and any edit in progress, after Detach    |
 * | `attach`  | either   | from main: dock again. From detached: the state   |
 * | `focus`   | main     | come to the front                                 |
 * | `grid`    | detached | run a grid action in the main window              |
 * | `navigate`| detached | go to route `to` (a Recipe link): it belongs here |
 *
 * Every message carries `pair`, the id that binds one main window to the
 * Lightbox window it opened (`?pair=` on that window's URL). A second tab of
 * the app has its own, so it neither reacts to nor drives the other's window.
 * The main window keeps its id in sessionStorage: one per tab, and it lasts
 * through a reload, so a reloaded main window finds its window again.
 *
 * The store owns the channel, the preference and whether a detached window
 * answered. What a message does to the grid or the Lightbox is the grid's, via
 * `setHandler`.
 */

export const LIGHTBOX_WINDOW_NAME = "pixlstash-lightbox";
const CHANNEL_NAME = "pixlstash:lightbox-window";
const PAIR_KEY = "pixlstash:lightboxPair";

/** This main window's pair id: kept for the tab's life, reloads included. */
function mainPairId() {
  try {
    let id = window.sessionStorage?.getItem(PAIR_KEY);
    if (!id) {
      id = Math.random().toString(36).slice(2);
      window.sessionStorage?.setItem(PAIR_KEY, id);
    }
    return id;
  } catch (err) {
    console.warn(
      `[lightbox-window] could not keep ${PAIR_KEY}; a reload will not find the Lightbox window`,
      err,
    );
    return Math.random().toString(36).slice(2);
  }
}

/** Whether a route's query marks the detached Lightbox window. */
export function isLightboxWindowQuery(query) {
  return query?.window === "lightbox";
}

/**
 * Where a browser should put the new window: to the right of this one, as big
 * as this screen. A browser clamps it to a screen it may use; the desktop app
 * places it on another display itself.
 */
function popupFeatures() {
  // The desktop app places the window itself; a `left=` here would win over
  // that on one display and put the window past the screen's edge.
  if (window.pixlstashDesktop) return "popup";
  const screen = window.screen || {};
  const width = screen.availWidth || 1280;
  const height = screen.availHeight || 800;
  const left = (window.screenX || 0) + (window.outerWidth || 0);
  return `popup,left=${left},top=${screen.availTop || 0},width=${width},height=${height}`;
}

export const useLightboxWindowStore = defineStore("lightboxWindow", () => {
  /** This window IS the detached Lightbox. Fixed for the window's life. */
  const isLightboxWindow = ref(
    isLightboxWindowQuery(
      Object.fromEntries(new URLSearchParams(window.location.search)),
    ),
  );
  const params = new URLSearchParams(window.location.search);
  /** Binds this window to its partner; see the header. */
  const pairId = isLightboxWindow.value
    ? params.get("pair") || ""
    : mainPairId();
  /**
   * Main window: pictures open on display 2. Kept until Attach or the window
   * closes, for this session only: a window that went away with the app must
   * not come back the next day on an ordinary open.
   */
  const detached = ref(false);
  /** Main window: a detached window is up and has answered. */
  const live = ref(false);
  /** Main window: the picture the detached window shows. */
  const shownId = ref(null);
  /**
   * Main window: the `?listing=` display 2 was last sent. Kept here because
   * the grid, which sends it, is unmounted while another workspace is open.
   */
  const sentListing = ref(null);
  /**
   * Main window: counts each picture this window sends to display 2, so the
   * title bar's pill can flash. Steps taken on display 2 itself do not count.
   */
  const showCount = ref(0);

  let channel = null;
  let handler = null;
  let popup = null;
  // Main: the tab and edit to hand over once the new window answers.
  let pendingHandoff = null;
  // Main: an Attach that arrived while no grid was mounted to take it.
  let pendingAttach = null;
  // Main: Attach pressed before the new window answered; it is sent then.
  let attachOnAnswer = false;
  // Detached: what it shows, to answer a `ping` with.
  let announcedId = null;
  // Detached: it is loading another view, so its `gone` is not a close.
  let reloading = false;

  function post(message) {
    if (!channel) return;
    try {
      channel.postMessage({ ...message, pair: pairId });
    } catch (err) {
      console.error(
        "[lightbox-window] could not post",
        message?.type,
        "to the other window",
        err,
      );
    }
  }

  function setDetached(value) {
    detached.value = value;
  }

  function receive(message) {
    if (!message?.type || message.pair !== pairId) return;
    if (isLightboxWindow.value) {
      if (message.type === "ping") {
        // Even before a picture is up: the main window must learn it is here.
        post({ type: "here", id: announcedId });
        return;
      }
      if (message.type === "focus") {
        window.focus();
        return;
      }
    } else {
      if (message.type === "here" && attachOnAnswer) {
        // Attach was pressed while this window was still loading.
        attachOnAnswer = false;
        pendingHandoff = null;
        post({ type: "attach" });
        return;
      }
      if (message.type === "here") {
        // A main window reloaded while detached learns it from the answer.
        setDetached(true);
        live.value = true;
        shownId.value = message.id ?? null;
        if (pendingHandoff) {
          post({ type: "handoff", state: pendingHandoff });
          pendingHandoff = null;
        }
      } else if (message.type === "gone") {
        // Closing the Lightbox window docks it again; a reload answers `here`.
        if (!message.reload) setDetached(false);
        pendingHandoff = null;
        live.value = false;
        shownId.value = null;
      } else if (message.type === "attach") {
        live.value = false;
        shownId.value = null;
        setDetached(false);
        if (!handler) {
          pendingAttach = message;
          return;
        }
      }
    }
    if (handler) handler(message);
    else if (!["here", "gone", "ping"].includes(message.type)) {
      console.warn(
        "[lightbox-window] no grid is up to take",
        message.type,
        "from the other window; it is dropped",
      );
    }
  }

  /** Open the channel, once per window. */
  function connect() {
    if (channel) return;
    if (typeof BroadcastChannel === "undefined") {
      console.warn(
        "[lightbox-window] this browser has no BroadcastChannel; the Lightbox cannot be detached",
      );
      return;
    }
    channel = new BroadcastChannel(CHANNEL_NAME);
    channel.onmessage = (event) => receive(event.data);
    if (isLightboxWindow.value) {
      window.addEventListener("pagehide", () =>
        post(reloading ? { type: "gone", reload: true } : { type: "gone" }),
      );
    } else {
      post({ type: "ping" });
    }
  }

  /**
   * The grid's side of the messages. A pending Attach (sent while the main
   * window was on another workspace) is handed over at once.
   */
  function setHandler(fn) {
    handler = fn;
    if (fn && pendingAttach) {
      const message = pendingAttach;
      pendingAttach = null;
      fn(message);
    }
  }

  /**
   * Main window: show a picture on display 2, opening the window if none is
   * up. `href` is the detached window's URL for the same location.
   * @returns {boolean} false when the browser refused the window.
   */
  function show(location, href) {
    // A plain open hands nothing over: only Detach does, after this.
    pendingHandoff = null;
    attachOnAnswer = false;
    if (live.value) {
      shownId.value = location?.query?.overlay ?? null;
      post({ type: "show", location, href });
      showCount.value += 1;
      return true;
    }
    popup = window.open(href, LIGHTBOX_WINDOW_NAME, popupFeatures());
    if (popup) showCount.value += 1;
    return Boolean(popup);
  }

  /** Main window: move the open Lightbox to display 2 with its `state`. */
  function detach(location, href, state) {
    if (!show(location, href)) return false;
    pendingHandoff = state;
    setDetached(true);
    if (live.value && pendingHandoff) {
      post({ type: "handoff", state: pendingHandoff });
      pendingHandoff = null;
    }
    return true;
  }

  /** Main window: bring the detached window to the front, when one is up. */
  function focus() {
    if (!live.value) return;
    if (popup && !popup.closed) popup.focus();
    post({ type: "focus" });
  }

  /** Main window: dock the Lightbox again. */
  function attach() {
    if (live.value) {
      // The detached window answers with its state and closes; `receive`
      // clears the preference when that answer lands.
      post({ type: "attach" });
      return;
    }
    // A window opened but not yet answered is docked as soon as it does.
    attachOnAnswer = Boolean(popup && !popup.closed);
    pendingHandoff = null;
    setDetached(false);
  }

  /** Detached window: say which picture is on screen (the shared cursor). */
  function announce(id) {
    announcedId = id;
    post({ type: "here", id });
  }

  /** Detached window: dock back into the main window with `state`, and go. */
  function sendAttach(state) {
    post({ type: "attach", state });
  }

  /** Detached window: load `href` (another view), staying detached. */
  function reloadTo(href) {
    reloading = true;
    window.location.replace(href);
  }

  /** Detached window: send a navigation (a Recipe link) to the main window. */
  function sendNavigate(to) {
    post({ type: "navigate", to });
  }

  /** Detached window: hand a grid action (a search) to the main window. */
  function sendGridAction(action, id) {
    post({ type: "grid", action, id });
  }

  return {
    isLightboxWindow,
    pairId,
    detached,
    live,
    shownId,
    sentListing,
    showCount,
    connect,
    setHandler,
    show,
    detach,
    focus,
    attach,
    announce,
    sendAttach,
    sendGridAction,
    sendNavigate,
    reloadTo,
    // For tests: what a message from the other window does.
    receive,
  };
});
