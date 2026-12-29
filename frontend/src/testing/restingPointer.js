import { vi } from "vitest";

/**
 * Rest the pointer on `el`. jsdom has no pointer, so `:hover` never matches.
 *
 * This does what Chromium and Firefox do: when an element is taken out of the
 * page, put back or not, it stops matching `:hover` at once and gets no event.
 * Undo it with `vi.restoreAllMocks()`.
 */
export function restPointerOn(el) {
  let target = el;
  const matches = Element.prototype.matches;
  vi.spyOn(Element.prototype, "matches").mockImplementation(function (rule) {
    if (rule === ":hover") return Boolean(target && this.contains(target));
    return matches.call(this, rule);
  });
  const insertBefore = Node.prototype.insertBefore;
  vi.spyOn(Node.prototype, "insertBefore").mockImplementation(
    function (node, before) {
      if (target && node.contains(target)) target = node.parentElement;
      return insertBefore.call(this, node, before);
    },
  );
  const removeChild = Node.prototype.removeChild;
  vi.spyOn(Node.prototype, "removeChild").mockImplementation(function (node) {
    if (target && node.contains(target)) target = this;
    return removeChild.call(this, node);
  });
  for (let at = el; at; at = at.parentElement) {
    at.dispatchEvent(new MouseEvent("mouseenter"));
  }
}
