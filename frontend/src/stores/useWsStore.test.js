import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { useWsStore } from "./useWsStore";

// The detached Lightbox window is opened with `window.open`, which hands it a
// copy of the main window's sessionStorage. With the client id in that copy
// both windows were one client: each skipped the other's changes as its own
// echo, so a stack made in one never reached the other (#3773).
describe("the client id", () => {
  const openPages = [];

  beforeEach(() => {
    window.sessionStorage.clear();
    window.history.replaceState(null, "", "/");
  });

  afterEach(() => {
    while (openPages.length) openPages.pop().$dispose();
  });

  /** A page that loads in this window while the pages before it stay open. */
  const openPage = () => {
    setActivePinia(createPinia());
    const store = useWsStore();
    openPages.push(store);
    return store;
  };

  /** The client id a fresh page load in this window would get. */
  const loadClientId = () => {
    while (openPages.length) openPages.pop().$dispose();
    return openPage().clientId;
  };

  /** Let the pages' BroadcastChannel messages arrive. */
  const settle = () => new Promise((resolve) => setTimeout(resolve, 50));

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

  // "Duplicate tab" starts the new tab with a copy of sessionStorage, so it
  // loaded with the id of a tab that was still open. Each tab then skipped the
  // other's changes as its own echo, and its Undo called the other tab's step
  // its own.
  it("is a new one in a duplicated tab while the original tab is open", async () => {
    const original = openPage();
    const kept = original.clientId;
    const duplicate = openPage();
    await settle();
    expect(original.clientId).toBe(kept);
    expect(duplicate.clientId).toBeTruthy();
    expect(duplicate.clientId).not.toBe(kept);
  });
});
