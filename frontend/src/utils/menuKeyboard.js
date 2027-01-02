/* Roving focus for the shared menu surface (`styles/context-menu.css`).
 *
 * Vuetify's `VList` brought this for free; the one-menu cleanup replaced it
 * with a plain `.ctx-menu` div and the arrow keys went with it. Bind the
 * handler on the surface itself - `event.currentTarget` is the menu, so one
 * handler serves every row without per-row wiring.
 *
 * What is NOT lost, and so is not re-implemented here: a `v-menu`'s activator
 * already answers ArrowDown/ArrowUp by focusing the content's first focusable
 * child (`VMenu.onActivatorKeydown`). Rows must therefore be real `<button>`s -
 * focusability and Enter/Space activation are the browser's job, not a keydown
 * ladder's - and what was missing was only the movement BETWEEN rows once
 * focus is inside.
 *
 * A menu that is not a `v-menu` (a teleported div positioned by hand) gets no
 * such activator, so its opener focuses the surface itself: that is what the
 * `tabindex="-1"` on these surfaces is for. `focusableChildren` skips
 * `[tabindex="-1"]`, so it never steals a row's turn. */

import { isEditableElement } from "./dom";
import { isImeKey } from "./keyboard";

const NAV_KEYS = ["ArrowDown", "ArrowUp", "Home", "End"];

/** Every key a menu moves with: its rows, and into and out of a submenu. */
const MENU_KEYS = [...NAV_KEYS, "ArrowLeft", "ArrowRight"];
/** A menu, wherever it is drawn: not every one is in a Vuetify overlay. */
const MENU_SELECTOR = '[role="menu"], [role="menubar"]';
/** A button that opens a menu; `true` is ARIA's older spelling of `menu`. */
const MENU_TRIGGER_SELECTOR = '[aria-haspopup="menu"], [aria-haspopup="true"]';

/**
 * Whether a navigation key belongs to a menu rather than to the surface
 * behind it: the grid cursor, the grid's Home and End, the lightbox's step.
 *
 * Those surfaces listen on the window, so they also get a menu's keys. Inside
 * a menu every one of them is the menu's. On a closed trigger, Up and Down
 * open the menu (`VMenu`'s activator, which marks every activator
 * `aria-haspopup="menu"`). While the trigger's menu is open
 * (`aria-expanded="true"`, focus left on the trigger after Enter or a click),
 * none of them may move what is behind it.
 *
 * @param {KeyboardEvent} event a keydown seen on the window.
 * @returns {boolean}
 */
export function menuOwnsKey(event) {
  if (!MENU_KEYS.includes(event.key)) return false;
  const target = event.target;
  if (!(target instanceof Element)) return false;
  if (target.closest(MENU_SELECTOR)) return true;
  const trigger = target.closest(MENU_TRIGGER_SELECTOR);
  if (!trigger) return false;
  return (
    event.key === "ArrowDown" ||
    event.key === "ArrowUp" ||
    trigger.getAttribute("aria-expanded") === "true"
  );
}

/**
 * @param {KeyboardEvent} event keydown on the `.ctx-menu` surface.
 * @param {string} [rowSelector] the rows to move between, for a list that is
 *   not a `.ctx-menu` (the History popover's `.uc-row`s).
 * @returns {boolean} whether the key moved focus, so a caller with keys of its
 *   own (Escape, ArrowRight into a submenu) knows to stop.
 */
export function onMenuKeydown(event, rowSelector = ".ctx-item") {
  if (!NAV_KEYS.includes(event.key)) return false;
  // A menu's find field (the Studio scene's picker) sends its keys here too;
  // while an input method composes in it, they are the composition's.
  if (isImeKey(event)) return false;
  // In a text field Home and End move the caret, as in the WAI-ARIA combobox
  // pattern; ArrowDown/ArrowUp from it still move to the rows. A nested
  // flyout's search box (Assign to person or set) lets them bubble here.
  if (
    (event.key === "Home" || event.key === "End") &&
    isEditableElement(event.target)
  )
    return false;
  const menu = event.currentTarget;
  const rows = [...menu.querySelectorAll(rowSelector)].filter(
    (el) =>
      // A submenu owns its own rows; only this surface's are navigable here.
      // A list outside any `.ctx-menu` has no submenus to skip.
      (el.closest(".ctx-menu, .ctx-submenu") ?? menu) === menu &&
      !el.disabled &&
      !el.classList.contains("ctx-item--disabled"),
  );
  if (!rows.length) return false;
  event.preventDefault();
  const current = rows.indexOf(document.activeElement);
  const last = rows.length - 1;
  let next;
  if (event.key === "Home") next = 0;
  else if (event.key === "End") next = last;
  else if (event.key === "ArrowDown")
    next = current < 0 ? 0 : (current + 1) % rows.length;
  else next = current <= 0 ? last : current - 1;
  rows[next].focus();
  return true;
}

/**
 * Lets Enter press a focused button inside any `v-menu`.
 *
 * Vuetify's `VMenu` reads Enter in a menu with `close-on-content-click` off as
 * "next field", the way Tab works: it cancels the key's default, so the focused
 * button gets no click, and on the menu's last control it closes the menu and
 * sends focus back to the opener. So Enter did nothing on the export panel's
 * Export, and closed the panel from Export to Folder; Space still worked.
 *
 * Bound on the menu's content (`VMENU_DEFAULTS`), which sits below `VMenu`'s own
 * keydown on the overlay root. A button's own Enter binding has run by then,
 * and stopping the key here keeps it from Vuetify and from the window's
 * shortcuts. A text field and a checkbox keep Vuetify's next-field move, and
 * Ctrl, Alt or Meta with Enter is left to the shortcuts that use it.
 *
 * @param {KeyboardEvent} event keydown on a `v-menu`'s `.v-overlay__content`.
 */
export function keepEnterOnMenuButton(event) {
  if (event.key !== "Enter" || event.ctrlKey || event.altKey || event.metaKey)
    return;
  if (!(event.target instanceof HTMLButtonElement)) return;
  event.stopPropagation();
}

/** Vuetify defaults for every `v-menu`, given to `createVuetify` in main.js. */
export const VMENU_DEFAULTS = {
  contentProps: { onKeydown: keepEnterOnMenuButton },
};
