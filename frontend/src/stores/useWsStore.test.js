import { beforeEach, describe, expect, it } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { useWsStore } from "./useWsStore";

// The detached Lightbox window is opened with `window.open`, which hands it a
// copy of the main window's sessionStorage. With the client id in that copy
// both windows were one client: each skipped the other's changes as its own
// echo, so a stack made in one never reached the other (#3773).
describe("the client id", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.history.replaceState(null, "", "/");
  });

  /** The client id a fresh page load in this window would get. */
  const loadClientId = () => {
    setActivePinia(createPinia());
    return useWsStore().clientId;
  };

  it("is kept through a reload of the main window", () => {
    const first = loadClientId();
    expect(first).toBeTruthy();
    expect(loadClientId()).toBe(first);
  });

  it("is a new one in the Lightbox window, which copied the main window's storage", () => {
    const main = loadClientId();
    window.history.replaceState(null, "", "/?overlay=7&window=lightbox&pair=p");
    const detached = loadClientId();
    expect(detached).toBeTruthy();
    expect(detached).not.toBe(main);
    // Its own, through a reload, and the main window's is left as it was.
    expect(loadClientId()).toBe(detached);
    window.history.replaceState(null, "", "/");
    expect(loadClientId()).toBe(main);
  });
});
