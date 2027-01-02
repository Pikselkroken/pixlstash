import { vi } from "vitest";

/**
 * Drop `focus()` on a hidden element, as a browser does and jsdom does not.
 *
 * Vuetify's menu transition keeps the content hidden for its first frames, so
 * a menu that focuses its content too early fails only in a browser without
 * this. Restore the returned spy when the test ends.
 */
export function dropFocusWhileHidden() {
  const focus = HTMLElement.prototype.focus;
  return vi
    .spyOn(HTMLElement.prototype, "focus")
    .mockImplementation(function (...args) {
      if (getComputedStyle(this).visibility === "hidden") return;
      focus.apply(this, args);
    });
}
