import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { useLightboxWindowStore } from "./useLightboxWindowStore";
import { sameView, viewQuery } from "../composables/useDetachedLightbox";

// Every BroadcastChannel built in a test, with what it posted.
let channels = [];
class FakeChannel {
  constructor(name) {
    this.name = name;
    this.posted = [];
    this.onmessage = null;
    channels.push(this);
  }
  postMessage(message) {
    this.posted.push(message);
  }
}

/** A message from this store's own partner window. */
const mine = (store, message) => ({ ...message, pair: store.pairId });
/** What a channel posted, without the pair id every message carries. */
const sent = (channel) =>
  channel.posted.map(({ pair: _pair, ...rest }) => rest);

beforeEach(() => {
  channels = [];
  window.sessionStorage.clear();
  vi.stubGlobal("BroadcastChannel", FakeChannel);
  window.localStorage.clear();
  window.history.replaceState(null, "", "/");
  setActivePinia(createPinia());
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const LOCATION = { path: "/set/3", query: { overlay: "12" } };
const HREF = "/set/3?overlay=12&window=lightbox";

describe("the main window", () => {
  it("opens the Lightbox window on Detach and hands over once it answers", () => {
    const open = vi.spyOn(window, "open").mockReturnValue({ closed: false });
    const store = useLightboxWindowStore();
    store.connect();
    expect(sent(channels[0])).toEqual([{ type: "ping" }]);

    expect(store.detach(LOCATION, HREF, { tab: "edit" })).toBe(true);
    expect(open).toHaveBeenCalledWith(
      HREF,
      "pixlstash-lightbox",
      expect.any(String),
    );
    expect(store.detached).toBe(true);
    // For this session only: nothing is kept for the next start.
    expect(window.localStorage.length).toBe(0);

    store.receive(mine(store, { type: "here", id: 12 }));
    expect(store.live).toBe(true);
    expect(store.shownId).toBe(12);
    expect(sent(channels[0]).at(-1)).toEqual({
      type: "handoff",
      state: { tab: "edit" },
    });
  });

  it("stays docked when the browser refuses the window", () => {
    vi.spyOn(window, "open").mockReturnValue(null);
    const store = useLightboxWindowStore();
    store.connect();
    expect(store.detach(LOCATION, HREF, {})).toBe(false);
    expect(store.detached).toBe(false);
  });

  it("sends a picture to a live window instead of opening another", () => {
    const open = vi.spyOn(window, "open");
    const store = useLightboxWindowStore();
    store.connect();
    store.receive(mine(store, { type: "here", id: 5 }));
    expect(store.show(LOCATION, HREF)).toBe(true);
    expect(open).not.toHaveBeenCalled();
    expect(sent(channels[0]).at(-1)).toEqual({
      type: "show",
      location: LOCATION,
      href: HREF,
    });
    expect(store.shownId).toBe("12");
  });

  it("counts each picture it sends, but not a step taken on display 2", () => {
    vi.spyOn(window, "open").mockReturnValue({ closed: false });
    const store = useLightboxWindowStore();
    store.connect();
    expect(store.showCount).toBe(0);
    // Opening the window is the first change: the pill flashes as it appears.
    store.show(LOCATION, HREF);
    expect(store.showCount).toBe(1);
    store.receive(mine(store, { type: "here", id: 12 }));
    store.show(LOCATION, HREF);
    expect(store.showCount).toBe(2);
    // The filmstrip on display 2 moved: that window is being looked at.
    store.receive(mine(store, { type: "here", id: 13 }));
    expect(store.showCount).toBe(2);
  });

  it("does not count a picture the browser refused to open a window for", () => {
    vi.spyOn(window, "open").mockReturnValue(null);
    const store = useLightboxWindowStore();
    store.connect();
    expect(store.show(LOCATION, HREF)).toBe(false);
    expect(store.showCount).toBe(0);
  });

  it("starts docked, and learns it is detached when a Lightbox window answers", () => {
    const store = useLightboxWindowStore();
    store.connect();
    expect(store.detached).toBe(false);
    store.receive(mine(store, { type: "here", id: 5 }));
    expect(store.detached).toBe(true);
  });

  it("brings the window forward only while one is up", () => {
    const store = useLightboxWindowStore();
    store.connect();
    store.focus();
    expect(sent(channels[0])).toEqual([{ type: "ping" }]);
    store.receive(mine(store, { type: "here", id: 5 }));
    store.focus();
    expect(sent(channels[0]).at(-1)).toEqual({ type: "focus" });
  });

  it("docks again on an Attach from the other window, and keeps it for a grid that is not up", () => {
    const store = useLightboxWindowStore();
    store.connect();
    store.receive(mine(store, { type: "here", id: 5 }));
    store.receive(
      mine(store, { type: "attach", state: { id: 5, tab: "recipe" } }),
    );
    expect(store.detached).toBe(false);
    expect(store.live).toBe(false);

    const handler = vi.fn();
    store.setHandler(handler);
    expect(handler).toHaveBeenCalledWith(
      expect.objectContaining({
        type: "attach",
        state: { id: 5, tab: "recipe" },
      }),
    );
  });

  it("forgets the window when it goes, and docks again", () => {
    const store = useLightboxWindowStore();
    store.connect();
    store.receive(mine(store, { type: "here", id: 5 }));
    store.receive(mine(store, { type: "gone" }));
    expect(store.live).toBe(false);
    expect(store.shownId).toBe(null);
    expect(store.detached).toBe(false);
  });

  it("stays detached while the window reloads onto another view", () => {
    const store = useLightboxWindowStore();
    store.connect();
    store.receive(mine(store, { type: "here", id: 5 }));
    store.receive(mine(store, { type: "gone", reload: true }));
    expect(store.live).toBe(false);
    expect(store.detached).toBe(true);
  });
});

describe("review fixes", () => {
  it("ignores another tab's Lightbox window", () => {
    const store = useLightboxWindowStore();
    store.connect();
    const handler = vi.fn();
    store.setHandler(handler);
    store.receive({ type: "here", id: 5, pair: "someone-else" });
    store.receive({ type: "attach", state: { id: 5 }, pair: "someone-else" });
    expect(store.live).toBe(false);
    expect(store.detached).toBe(false);
    expect(handler).not.toHaveBeenCalled();
  });

  it("keeps its pair id through a reload of the tab", () => {
    const first = useLightboxWindowStore().pairId;
    setActivePinia(createPinia());
    expect(useLightboxWindowStore().pairId).toBe(first);
    expect(first).toBeTruthy();
  });

  it("docks a window that answers after Attach was pressed", () => {
    vi.spyOn(window, "open").mockReturnValue({ closed: false });
    const store = useLightboxWindowStore();
    store.connect();
    store.detach(LOCATION, HREF, { tab: "edit" });
    store.attach();
    expect(store.detached).toBe(false);
    store.receive(mine(store, { type: "here", id: 12 }));
    expect(store.detached).toBe(false);
    expect(sent(channels[0]).at(-1)).toEqual({ type: "attach" });
    expect(sent(channels[0]).some((m) => m.type === "handoff")).toBe(false);
  });

  it("hands over nothing to a window opened by a plain show", () => {
    vi.spyOn(window, "open").mockReturnValue({ closed: false });
    const store = useLightboxWindowStore();
    store.connect();
    store.detach(LOCATION, HREF, { tab: "edit" });
    store.receive(mine(store, { type: "gone" }));
    store.show(LOCATION, HREF);
    store.receive(mine(store, { type: "here", id: 12 }));
    expect(sent(channels[0]).some((m) => m.type === "handoff")).toBe(false);
  });
});

describe("the detached window", () => {
  beforeEach(() => {
    window.history.replaceState(
      null,
      "",
      "/?overlay=7&window=lightbox&pair=p1",
    );
  });

  it("knows it is the Lightbox window", () => {
    const store = useLightboxWindowStore();
    expect(store.isLightboxWindow).toBe(true);
    expect(store.detached).toBe(false);
  });

  it("sends a navigation off the Lightbox to the main window", () => {
    const store = useLightboxWindowStore();
    store.connect();
    store.sendNavigate("/workflows?workflow=4");
    expect(sent(channels[0])).toEqual([
      { type: "navigate", to: "/workflows?workflow=4" },
    ]);
  });

  it("answers a ping with the picture it shows, and says when it goes", () => {
    const store = useLightboxWindowStore();
    store.connect();
    expect(store.pairId).toBe("p1");
    // Before a picture is up it still answers, so the main window knows.
    store.receive(mine(store, { type: "ping" }));
    store.announce(7);
    store.receive(mine(store, { type: "ping" }));
    expect(sent(channels[0])).toEqual([
      { type: "here", id: null },
      { type: "here", id: 7 },
      { type: "here", id: 7 },
    ]);
    expect(channels[0].posted.every((m) => m.pair === "p1")).toBe(true);
    window.dispatchEvent(new Event("pagehide"));
    expect(sent(channels[0]).at(-1)).toEqual({ type: "gone" });
  });

  it("says a reload onto another view is not a close", () => {
    const replace = vi.fn();
    vi.spyOn(window, "location", "get").mockReturnValue({
      ...window.location,
      search: "?overlay=7&window=lightbox&pair=p1",
      replace,
    });
    const store = useLightboxWindowStore();
    store.connect();
    store.reloadTo("/set/4?overlay=9&window=lightbox&pair=p1");
    expect(replace).toHaveBeenCalledWith(
      "/set/4?overlay=9&window=lightbox&pair=p1",
    );
    window.dispatchEvent(new Event("pagehide"));
    expect(sent(channels[0]).at(-1)).toEqual({ type: "gone", reload: true });
  });
});

describe("whether the main window moved to another view", () => {
  it("ignores the lightbox's own keys", () => {
    expect(
      viewQuery({ overlay: "1", from: "/x", window: "lightbox", q: "a" }),
    ).toEqual({
      q: "a",
    });
    expect(
      sameView(
        { overlay: "1", q: "a" },
        { overlay: "2", window: "lightbox", q: "a" },
      ),
    ).toBe(true);
  });

  it("sees a changed or added filter", () => {
    expect(sameView({ q: "a" }, { q: "b" })).toBe(false);
    expect(sameView({ q: "a" }, { q: "a", sort: "date" })).toBe(false);
  });
});
