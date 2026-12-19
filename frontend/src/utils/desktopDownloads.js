// Say where a desktop download went.
//
// The desktop shell saves every plain download straight into the person's
// Downloads folder, with no dialog and no download bar (`registerDownloadHandling`
// in `electron/src/main.ts`). So a ZIP export ended with its card closing and
// no word of the file. Main tells the window that started a download how it
// ended, and this puts up the notice. A browser shows its own download bar, so
// nothing here runs there.

/**
 * Put up the notice for one finished desktop download.
 *
 * @param {{success: Function, error: Function}} notices - the notice store.
 * @param {{state?: string, filename?: string}} outcome - what main sent: the
 *   state (`completed` or `failed`) and the saved file's name, never its path.
 */
export function noticeDownloadOutcome(notices, outcome) {
  const name =
    typeof outcome?.filename === "string" ? outcome.filename.trim() : "";
  const file = name || "the file";
  if (outcome?.state === "completed") {
    notices.success(`Saved ${file} to Downloads.`, {
      key: "desktop-download-saved",
    });
    return;
  }
  notices.error(
    `Could not save ${file} to Downloads. The download stopped before it finished.`,
    { key: "desktop-download-failed" },
  );
}

function desktopBridge() {
  const desktop =
    typeof window !== "undefined" ? window.pixlstashDesktop : null;
  return typeof desktop?.onDownloadDone === "function" ? desktop : null;
}

/**
 * Whether the desktop shell will say where a plain download went.
 *
 * A caller that starts a download leaves out its own "Download started"
 * notice when this is true, so one save shows one notice.
 *
 * @returns {boolean} true inside the desktop shell, false in a browser.
 */
export function desktopConfirmsDownloads() {
  return desktopBridge() !== null;
}

/**
 * Show a notice for every download the desktop shell finishes.
 *
 * @param {{success: Function, error: Function}} notices - the notice store.
 * @returns {Function|null} the unsubscribe, or null outside the desktop shell.
 */
export function watchDesktopDownloads(notices) {
  const desktop = desktopBridge();
  if (!desktop) return null;
  return desktop.onDownloadDone((outcome) =>
    noticeDownloadOutcome(notices, outcome),
  );
}
