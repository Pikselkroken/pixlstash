import type { RenderProcessGoneDetails, WebContents } from 'electron';
import { redactUrl } from './urlPolicy';

/** A page that crashes this often within {@link CRASH_WINDOW_MS} is not loaded again unasked. */
export const CRASH_LIMIT = 3;
export const CRASH_WINDOW_MS = 5 * 60_000;

/** The part of a window's page this needs. */
export type CrashablePage = Pick<
  WebContents,
  'getURL' | 'isCrashed' | 'isDestroyed' | 'isLoadingMainFrame' | 'reload'
>;

/** What the app does for {@link PageCrashes}. */
export interface PageCrashHost {
  quitting(): boolean;
  log(message: string): void;
  /** Ask about a page that keeps crashing: true loads it again, false quits. */
  askToReload(): Promise<boolean>;
  quit(): void;
}

/**
 * Loads a window's page again after its process died. Without this the window
 * stays open and empty, and on Windows and Linux it has no close button left,
 * because the page draws the title bar.
 */
export class PageCrashes {
  private readonly recent = new WeakMap<CrashablePage, number[]>();
  /** The pages the open question is about; empty while nothing is asked. */
  private readonly waiting = new Set<CrashablePage>();

  constructor(private readonly host: PageCrashHost) {}

  /** The handler of the app's `render-process-gone` event, for every window. */
  onGone(page: CrashablePage, details: RenderProcessGoneDetails, now = Date.now()): void {
    if (details.reason === 'clean-exit' || this.host.quitting()) return;
    this.host.log(
      `the page ${redactUrl(page.getURL())} crashed: ${details.reason}, exit code ${details.exitCode}`,
    );
    // Another page is on its way into the window. A reload would replace it with
    // the one that crashed.
    if (page.isLoadingMainFrame()) return;

    const times = (this.recent.get(page) ?? []).filter((at) => now - at < CRASH_WINDOW_MS);
    times.push(now);
    this.recent.set(page, times);
    if (times.length < CRASH_LIMIT) {
      page.reload();
      return;
    }
    // The main window and the Lightbox window share a process, so both crash at
    // once: one question covers them.
    const asking = this.waiting.size > 0;
    this.waiting.add(page);
    if (!asking) void this.ask();
  }

  private async ask(): Promise<void> {
    const again = await this.host.askToReload();
    const pages = [...this.waiting];
    this.waiting.clear();
    if (!again) {
      this.host.quit();
      return;
    }
    for (const page of pages) {
      this.recent.delete(page);
      // Meanwhile the window may be closed, or opened on a restarted server.
      if (!page.isDestroyed() && page.isCrashed()) page.reload();
    }
  }
}
