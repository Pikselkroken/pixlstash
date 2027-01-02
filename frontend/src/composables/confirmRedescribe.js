import { confirmUnlessHidden } from "./confirmRetag";

const HIDE_KEY = "pixlstash:hideRedescribeWarning";

/**
 * Ask before a reset that replaces the descriptions of `count` pictures. The
 * reset records no operation, so Undo cannot bring the text back.
 * @param {number} count
 * @returns {Promise<boolean>} true when the reset should go ahead.
 */
export function confirmRedescribe(count) {
  const many = count !== 1;
  return confirmUnlessHidden(HIDE_KEY, {
    title: many
      ? `Generate descriptions for ${count} pictures?`
      : "Generate a new description?",
    message: many
      ? "Descriptions these pictures already have are replaced. Undo does not bring them back."
      : "A description this picture already has is replaced. Undo does not bring it back.",
    confirmLabel: "Generate",
  });
}
