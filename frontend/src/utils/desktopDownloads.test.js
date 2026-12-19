// The desktop shell saves a download into Downloads without asking, so the
// app says where it went. A browser shows its own download bar instead.

import { afterEach, describe, expect, it, vi } from "vitest";

import { watchDesktopDownloads } from "./desktopDownloads";

function fakeNotices() {
  return { success: vi.fn(), error: vi.fn() };
}

/** A desktop bridge whose download events the test sends by hand. */
function fakeDesktop() {
  const listeners = new Set();
  window.pixlstashDesktop = {
    onDownloadDone: vi.fn((cb) => {
      listeners.add(cb);
      return () => listeners.delete(cb);
    }),
  };
  return (outcome) => listeners.forEach((cb) => cb(outcome));
}

describe("watchDesktopDownloads", () => {
  afterEach(() => {
    delete window.pixlstashDesktop;
  });

  it("names the file and Downloads when a download finishes", () => {
    const finish = fakeDesktop();
    const notices = fakeNotices();
    watchDesktopDownloads(notices);
    finish({ state: "completed", filename: "Holiday (1).zip" });
    expect(notices.success).toHaveBeenCalledWith(
      "Saved Holiday (1).zip to Downloads.",
      { key: "desktop-download-saved" },
    );
    expect(notices.error).not.toHaveBeenCalled();
  });

  it("shows an error when a download fails", () => {
    const finish = fakeDesktop();
    const notices = fakeNotices();
    watchDesktopDownloads(notices);
    finish({ state: "failed", filename: "Holiday.zip" });
    expect(notices.error).toHaveBeenCalledWith(
      "Could not save Holiday.zip to Downloads. The download stopped before it finished.",
      { key: "desktop-download-failed" },
    );
    expect(notices.success).not.toHaveBeenCalled();
  });

  it("stops listening when unsubscribed", () => {
    const finish = fakeDesktop();
    const notices = fakeNotices();
    const stop = watchDesktopDownloads(notices);
    stop();
    finish({ state: "completed", filename: "Holiday.zip" });
    expect(notices.success).not.toHaveBeenCalled();
  });

  it("adds nothing in a browser, which shows its own download bar", () => {
    const notices = fakeNotices();
    expect(watchDesktopDownloads(notices)).toBeNull();
  });
});
