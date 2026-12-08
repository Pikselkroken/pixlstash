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

beforeEach(() => {
  channels = [];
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
    expect(channels[0].posted).toEqual([{ type: "ping" }]);

    expect(store.detach(LOCATION, HREF, { tab: "edit" })).toBe(true);
    expect(open).toHaveBeenCalledWith(HREF, "pixlstash-lightbox", expect.any(String));
    expect(store.detached).toBe(true);
    // For this session only: nothing is kept for the next start.
    expect(window.localStorage.length).toBe(0);

    store.receive({ type: "here", id: 12 });
    expect(store.live).toBe(true);
    expect(store.shownId).toBe(12);
    expect(channels[0].posted.at(-1)).toEqual({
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
    store.receive({ type: "here", id: 5 });
    expect(store.show(LOCATION, HREF)).toBe(true);
    expect(open).not.toHaveBeenCalled();
    expect(channels[0].posted.at(-1)).toEqual({
      type: "show",
      location: LOCATION,
      href: HREF,
    });
    expect(store.shownId).toBe("12");
  });

  it("starts docked, and learns it is detached when a Lightbox window answers", () => {
    const store = useLightboxWindowStore();
    store.connect();
    expect(store.detached).toBe(false);
    store.receive({ type: "here", id: 5 });
    expect(store.detached).toBe(true);
  });

  it("brings the window forward only while one is up", () => {
    const store = useLightboxWindowStore();
    store.connect();
    store.focus();
    expect(channels[0].posted).toEqual([{ type: "ping" }]);
    store.receive({ type: "here", id: 5 });
    store.focus();
    expect(channels[0].posted.at(-1)).toEqual({ type: "focus" });
  });

  it("docks again on an Attach from the other window, and keeps it for a grid that is not up", () => {
    const store = useLightboxWindowStore();
    store.connect();
    store.receive({ type: "here", id: 5 });
    store.receive({ type: "attach", state: { id: 5, tab: "recipe" } });
    expect(store.detached).toBe(false);
    expect(store.live).toBe(false);

    const handler = vi.fn();
    store.setHandler(handler);
    expect(handler).toHaveBeenCalledWith({
      type: "attach",
      state: { id: 5, tab: "recipe" },
    });
  });

  it("forgets the window when it goes", () => {
    const store = useLightboxWindowStore();
    store.connect();
    store.receive({ type: "here", id: 5 });
    store.receive({ type: "gone" });
    expect(store.live).toBe(false);
    expect(store.shownId).toBe(null);
  });
});

describe("the detached window", () => {
  beforeEach(() => {
    window.history.replaceState(null, "", "/?overlay=7&window=lightbox");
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
    expect(channels[0].posted).toEqual([
      { type: "navigate", to: "/workflows?workflow=4" },
    ]);
  });

  it("answers a ping with the picture it shows, and says when it goes", () => {
    const store = useLightboxWindowStore();
    store.connect();
    expect(channels[0].posted).toEqual([]);
    store.announce(7);
    store.receive({ type: "ping" });
    expect(channels[0].posted).toEqual([
      { type: "here", id: 7 },
      { type: "here", id: 7 },
    ]);
    window.dispatchEvent(new Event("pagehide"));
    expect(channels[0].posted.at(-1)).toEqual({ type: "gone" });
  });
});

describe("whether the main window moved to another view", () => {
  it("ignores the lightbox's own keys", () => {
    expect(viewQuery({ overlay: "1", from: "/x", window: "lightbox", q: "a" })).toEqual({
      q: "a",
    });
    expect(sameView({ overlay: "1", q: "a" }, { overlay: "2", window: "lightbox", q: "a" })).toBe(
      true,
    );
  });

  it("sees a changed or added filter", () => {
    expect(sameView({ q: "a" }, { q: "b" })).toBe(false);
    expect(sameView({ q: "a" }, { q: "a", sort: "date" })).toBe(false);
  });
});
