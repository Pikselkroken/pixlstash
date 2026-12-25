/** The part of a `BrowserWindow` that loading a page needs. */
export interface PageWindow {
  loadURL(url: string): Promise<void>;
}

/**
 * Load the running backend's page into the window.
 *
 * The page of the previous backend is still open during a restart. It reloads
 * itself when its socket reaches the new backend, and Electron then rejects our
 * own load with ERR_ABORTED although the window ends up on the same page. That
 * says nothing about the backend, so it must not count as a failed start: a
 * failed start with a GPU overlay active turns the overlay off.
 */
export async function loadBackendPage(win: PageWindow, url: string): Promise<void> {
  try {
    await win.loadURL(url);
  } catch (e) {
    if ((e as { code?: unknown }).code !== 'ERR_ABORTED') throw e;
    console.warn(`[page-load] the load of ${url} was replaced by the page's own reload`);
  }
}
