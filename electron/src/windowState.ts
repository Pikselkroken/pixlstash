export interface WindowSize {
  width: number;
  height: number;
  maximized: boolean;
}

interface Size {
  width: number;
  height: number;
}

/**
 * The size to reopen the main window at, from what the last close saved.
 *
 * Anything unreadable falls back to `fallback`. Both are clamped to the current
 * screen's work area, so a size saved on a larger monitor does not open a window
 * bigger than the one it is shown on. The window's minimum wins over the screen.
 */
export function restoredWindowSize(
  saved: Record<string, unknown> | null,
  workArea: Size,
  min: Size,
  fallback: Size,
): WindowSize {
  const clamp = (value: unknown, lo: number, hi: number, dflt: number): number =>
    typeof value === 'number' && Number.isFinite(value)
      ? Math.round(Math.max(lo, Math.min(hi, value)))
      : Math.min(hi, dflt);
  return {
    width: clamp(saved?.width, min.width, workArea.width, fallback.width),
    height: clamp(saved?.height, min.height, workArea.height, fallback.height),
    maximized: saved?.maximized === true,
  };
}

interface Rect {
  x: number;
  y: number;
  width: number;
  height: number;
}

/**
 * Where the detached Lightbox window opens (#3331): the work area of the first
 * display other than the one the main window is on, so it lands on display 2.
 * With one display, the work area of the main window's own display. Left to
 * the OS, it opened at Electron's 800x600 default, under the Lightbox's narrow
 * breakpoint, which drops the inspector and its toggle.
 */
export function lightboxWindowBounds(
  displays: { id: number; workArea: Rect }[],
  mainDisplayId: number,
): Rect | null {
  const other = displays.find((display) => display.id !== mainDisplayId);
  const own = displays.find((display) => display.id === mainDisplayId);
  const target = other ?? own;
  return target ? { ...target.workArea } : null;
}
