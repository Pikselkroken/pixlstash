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
 * about which picture is on display 2, over one BroadcastChannel:
 *
 * | message   | from     | means                                             |
 * |-----------|----------|---------------------------------------------------|
 * | `ping`    | main     | is a detached window up? It answers with `here`   |
 * | `here`    | detached | it shows picture `id`: the shared cursor          |
 * | `gone`    | detached | it closed                                         |
 * | `show`    | main     | show `location` (a route with `?overlay=`)        |
 * | `handoff` | main     | the tab and any edit in progress, after Detach    |
 * | `attach`  | either   | from main: dock again. From detached: the state   |
 * | `focus`   | main     | come to the front                                 |
 * | `grid`    | detached | run a grid action in the main window              |
 * | `navigate`| detached | go to route `to` (a Recipe link): it belongs here |
 *
 * The store owns the channel, the preference and whether a detached window
 * answered. What a message does to the grid or the Lightbox is the grid's, via
 * `setHandler`.
 */

export const LIGHTBOX_WINDOW_NAME = "pixlstash-lightbox";
const CHANNEL_NAME = "pixlstash:lightbox-window";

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
  /**
   * Main window: pictures open on display 2. Kept until Attach, for this
   * session only: a window that went away with the app must not come back
   * the next day on an ordinary open.
   */
  const detached = ref(false);
  /** Main window: a detached window is up and has answered. */
  const live = ref(false);
  /** Main window: the picture the detached window shows. */
  const shownId = ref(null);

  let channel = null;
  let handler = null;
  let popup = null;
  // Main: the tab and edit to hand over once the new window answers.
  let pendingHandoff = null;
  // Main: an Attach that arrived while no grid was mounted to take it.
  let pendingAttach = null;
  // Detached: what it shows, to answer a `ping` with.
  let announcedId = null;

  function post(message) {
    if (!channel) return;
    try {
      channel.postMessage(message);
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
    if (!message?.type) return;
    if (isLightboxWindow.value) {
      if (message.type === "ping" && announcedId != null) {
        post({ type: "here", id: announcedId });
        return;
      }
      if (message.type === "focus") {
        window.focus();
        return;
      }
    } else {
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
    else if (message.type !== "here" && message.type !== "gone") {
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
      window.addEventListener("pagehide", () => post({ type: "gone" }));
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
    if (live.value) {
      shownId.value = location?.query?.overlay ?? null;
      post({ type: "show", location, href });
      return true;
    }
    popup = window.open(href, LIGHTBOX_WINDOW_NAME, popupFeatures());
    return Boolean(popup);
  }

  /** Main window: move the open Lightbox to display 2 with its `state`. */
  function detach(location, href, state) {
    pendingHandoff = state;
    if (!show(location, href)) {
      pendingHandoff = null;
      return false;
    }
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
    detached,
    live,
    shownId,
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
    // For tests: what a message from the other window does.
    receive,
  };
});
