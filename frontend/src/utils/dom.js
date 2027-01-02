import { nextTick, unref, watch } from "vue";

/**
 * Whether an element is a text-entry target that owns its own keystrokes.
 *
 * The predicate every global key handler needs before claiming a bare letter:
 * typing "s" in a tag field must not also open Add to set.
 *
 * `SELECT` counts because its type-ahead consumes letters the same way a text
 * field does, and `role="textbox"` catches the ARIA widgets that are not native
 * inputs.
 *
 * @param {EventTarget|null} el
 * @returns {boolean}
 */
export function isEditableElement(el) {
  return (
    el instanceof HTMLElement &&
    (el.isContentEditable ||
      ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName) ||
      el.getAttribute("role") === "textbox")
  );
}

/**
 * Whether a key event should be left to a text-entry target.
 *
 * Checks the event target AND `document.activeElement`, because a keydown can
 * be delivered to an ancestor (or to `body`) while focus genuinely sits in a
 * field - a handler that only inspected the target would steal those keys.
 *
 * Two call sites deliberately do NOT use this and keep their own predicate:
 * `useDedupQueueKeyboard` also treats a Vuetify slider/spinner thumb as owning
 * its arrows, and `ReviewSessionsOverlay` deliberately excludes `SELECT` so a
 * focused select cannot swallow decision keys into its type-ahead.
 *
 * @param {EventTarget|null} target - usually `event.target`.
 * @returns {boolean}
 */
export function isTypingTarget(target) {
  const active = typeof document === "undefined" ? null : document.activeElement;
  return [target, active].some(isEditableElement);
}

/** The keys that press a focused button, link, checkbox or menu item. */
const ACTIVATION_KEYS = new Set(["Enter", " ", "Spacebar"]);

/** The keys a text field edits with, and that no button acts on. */
const ERASE_KEYS = new Set(["Delete", "Backspace"]);

/**
 * Elements that take Enter or Space themselves: a native control, or an ARIA
 * widget role that promises the key. `row` and `grid` are not here, so a grid
 * tile and the grid itself stay with the grid's own handler.
 */
const CONTROL_SELECTOR = [
  "button",
  "a[href]",
  "input",
  "select",
  "textarea",
  "summary",
  '[contenteditable]:not([contenteditable="false"])',
  ...[
    "button",
    "link",
    "checkbox",
    "switch",
    "radio",
    "menuitem",
    "menuitemcheckbox",
    "menuitemradio",
    "tab",
    "option",
    "treeitem",
    "combobox",
    "slider",
    "spinbutton",
  ].map((role) => `[role="${role}"]`),
].join(", ");

/**
 * Whether a key belongs to the focused element rather than a page shortcut.
 *
 * A global handler on `window` sees every key pressed on any control. Enter
 * and Space press a focused button, link, checkbox or menu item, and a handler
 * that takes them stops the control working from the keyboard. Delete and
 * Backspace do nothing on a button, so they stay the page's there; they
 * belong only to a text field, or to a widget that already acted on them
 * (`defaultPrevented`, as a folder row's own Delete does). A key delivered to
 * `window` or `body` returns false, so the shortcut still works with focus on
 * the page.
 *
 * @param {KeyboardEvent} event
 * @returns {boolean}
 */
export function focusedControlOwnsKey(event) {
  const target = event.target;
  if (ACTIVATION_KEYS.has(event.key)) {
    return target instanceof Element && target.closest(CONTROL_SELECTOR) != null;
  }
  if (ERASE_KEYS.has(event.key)) {
    return event.defaultPrevented || isEditableElement(target);
  }
  return false;
}

/**
 * Does a copy keystroke here belong to the browser rather than the app?
 *
 * Inside a text field, or with text selected on the page, Ctrl+C copies what
 * the reader chose. Both the event target and `document.activeElement` count
 * (`isTypingTarget`): a Vuetify combobox moves focus around, so the two do not
 * always agree.
 *
 * @param {EventTarget|null} target - the keydown target.
 * @returns {boolean}
 */
export function hasNativeCopyContext(target) {
  if (isTypingTarget(target)) return true;
  const selection =
    typeof window === "undefined" ? null : window.getSelection?.();
  return Boolean(selection && !selection.isCollapsed && selection.toString());
}

/**
 * A duration custom property, in milliseconds.
 *
 * The production CSS minifier rewrites `700ms` as `.7s`, so a bare
 * `parseFloat` reads 0.7 and a 700 ms delay becomes no delay at all; the unit
 * has to be read. Unset or unparseable gives `fallback`.
 *
 * @param {CSSStyleDeclaration} style - usually of `document.documentElement`.
 * @param {string} name - e.g. `--tooltip-delay`.
 * @param {number} [fallback=0]
 * @returns {number}
 */
export function cssDurationMs(style, name, fallback = 0) {
  const value = style.getPropertyValue(name).trim();
  const n = parseFloat(value);
  if (Number.isNaN(n)) return fallback;
  return value.endsWith("s") && !value.endsWith("ms") ? n * 1000 : n;
}

/**
 * A length custom property, in px, as the browser resolves it.
 *
 * The spacing and control-height tokens are rem snapped with `round()` so they
 * follow the Font size setting, and `getPropertyValue` gives them as written
 * (`round(2rem, 4px)`), which no `parseFloat` can read. So this measures a
 * hidden probe sized by the token instead. No layout (jsdom), or an unset
 * token, gives `fallback`.
 *
 * @param {string} name - e.g. `--control-h-bar`.
 * @param {number} [fallback=0]
 * @returns {number}
 */
export function cssLengthPx(name, fallback = 0) {
  const probe = document.createElement("div");
  probe.style.cssText = `position:absolute;visibility:hidden;width:var(${name})`;
  document.body.appendChild(probe);
  const px = probe.getBoundingClientRect().width;
  probe.remove();
  return px > 0 ? px : fallback;
}

/**
 * The entity pickers' width (`--filter-menu-w`), in px (#3342).
 *
 * The Set / Person / Project flyouts take it, and the menus that host them
 * flip their sub-menus on it, so all of them read it here rather than repeat
 * the number. 320 is the token's value, for when no stylesheet is loaded
 * (jsdom).
 *
 * @returns {number}
 */
export function entityMenuWidth() {
  const value = getComputedStyle(document.documentElement).getPropertyValue(
    "--filter-menu-w",
  );
  return parseFloat(value) || 320;
}

/**
 * Focus the first match of *selector* once Vue has re-rendered.
 *
 * @param {string} selector
 * @param {ParentNode|import("vue").Ref<?ParentNode>} [root=document] - a ref
 *   is read after the render, so it may still be empty when this is called.
 * @returns {Promise<void>}
 */
export async function focusLater(selector, root = document) {
  await nextTick();
  unref(root)?.querySelector(selector)?.focus?.();
}

/**
 * Focus a dropdown menu's body: its checked radio, else its first enabled
 * field or button. Never the header's Clear, which sits above the body.
 *
 * @param {?ParentNode} menu - a `.tbm` panel.
 */
export function focusMenuBody(menu) {
  const body = menu?.querySelector(".tbm-section");
  const target =
    body?.querySelector('[role="radio"][tabindex="0"]') ??
    body?.querySelector("input:not([disabled]), button:not([disabled])");
  target?.focus();
}

/**
 * Keep focus in a menu after its header's Clear empties it.
 *
 * Clear disables itself once there is nothing left to clear, and a disabled
 * button cannot hold focus, so the browser drops focus to <body> and a
 * keyboard user is thrown out of the open menu. Focus moves to the menu's
 * body instead, where the menu puts it when it opens.
 *
 * @param {HTMLElement} button - the Clear, usually `event.currentTarget`.
 * @returns {Promise<void>}
 */
export async function keepFocusAfterClear(button) {
  if (button !== document.activeElement) return;
  await nextTick();
  if (button.disabled) focusMenuBody(button.closest(".tbm"));
}

/**
 * Give focus back to a button when its `loading` settles, if it had focus when
 * the load began. Call from `setup`.
 *
 * A natively-disabled button cannot hold focus, so the browser drops focus to
 * <body>, stranding a keyboard user who would have to tab all the way back to
 * where they were once the request settles.
 *
 * @param {() => boolean} loading
 * @param {import("vue").Ref<?HTMLElement>} el
 */
export function useRefocusAfterLoading(loading, el) {
  let refocusWhenDone = false;
  watch(loading, (isLoading) => {
    if (isLoading) {
      refocusWhenDone = el.value === document.activeElement;
      return;
    }
    if (!refocusWhenDone) return;
    refocusWhenDone = false;
    nextTick(() => el.value?.focus());
  });
}

/**
 * The element App.vue draws over the centre column and the right rail, which
 * Lightbox teleports into so a picture opens inside the frame (#2163).
 */
export const LIGHTBOX_HOST_ID = "lightbox-host";
