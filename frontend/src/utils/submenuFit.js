// Every `.ctx-submenu` is `position: fixed` (`styles/context-menu.css`), so a
// menu that scrolls on a short window does not clip it. `v-submenu-fit` on the
// submenu places it beside its row: on the right, or on the left under
// `.ctx-flip-sub`; hanging down from the row, or upwards, its bottom level
// with its row's, when it does not fit below; and when it fits neither way it
// is pushed back on screen from the top. Measured on mount, on every update
// (some fill in after they open: Open with's app list), and on window resize
// or any scroll while open (the menu's own scroll moves the row), since the
// menus holding them stay open.

const EDGE_PX = 8;

// Properties that make an element, not the window, the box its
// `position: fixed` descendants are placed against.
const FRAMING = ["transform", "translate", "rotate", "scale", "perspective", "filter", "backdropFilter"];

/**
 * The box a `position: fixed` element is placed against, in window
 * coordinates: the window, unless an ancestor's transform, filter or
 * containment takes that role. Vuetify's `.v-overlay__content` has
 * `contain: layout`, so a submenu in a `v-menu` is placed against the overlay.
 *
 * @param {HTMLElement} el the fixed element.
 * @returns {{left: number, top: number, right: number, bottom: number}}
 */
export function fixedFrame(el) {
  for (let node = el.parentElement; node && node !== document.documentElement; node = node.parentElement) {
    const style = getComputedStyle(node);
    const frames =
      FRAMING.some((prop) => style[prop] && style[prop] !== "none") ||
      /layout|paint|strict|content/.test(style.contain || "") ||
      /transform|perspective|filter/.test(style.willChange || "") ||
      /size/.test(style.containerType || "");
    if (frames) {
      const rect = node.getBoundingClientRect();
      const left = rect.left + node.clientLeft;
      const top = rect.top + node.clientTop;
      return { left, top, right: left + node.clientWidth, bottom: top + node.clientHeight };
    }
  }
  return { left: 0, top: 0, right: window.innerWidth, bottom: window.innerHeight };
}

function fit(el) {
  const wrap = el.parentElement;
  const row = wrap?.getBoundingClientRect();
  if (!row) return;
  const height = el.offsetHeight;
  const floor = window.innerHeight - EDGE_PX;
  let top = row.top;
  if (top + height > floor) top = row.bottom - height;
  top = Math.max(EDGE_PX, Math.min(top, floor - height));
  const left = wrap.closest(".ctx-flip-sub") ? row.left - el.offsetWidth : row.right;
  const frame = fixedFrame(el);
  el.style.left = `${left - frame.left}px`;
  el.style.top = `${top - frame.top}px`;
}

const refits = new WeakMap();

export const vSubmenuFit = {
  mounted(el) {
    fit(el);
    const refit = () => fit(el);
    refits.set(el, refit);
    window.addEventListener("resize", refit);
    window.addEventListener("scroll", refit, true);
  },
  updated: fit,
  unmounted(el) {
    const refit = refits.get(el);
    if (!refit) return;
    window.removeEventListener("resize", refit);
    window.removeEventListener("scroll", refit, true);
    refits.delete(el);
  },
};
