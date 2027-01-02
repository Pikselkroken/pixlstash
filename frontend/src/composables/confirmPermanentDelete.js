import { trashName } from "../utils/modelShelf";
import { useConfirm } from "./useConfirm";

/**
 * The server's word for "the trash did not take this, and it is still where it
 * was": the `code` of a 409, or the `reason` of one item in a batch.
 */
export const TRASH_UNAVAILABLE = "trash_unavailable";

/**
 * Whether a request failed because the trash did not take the item.
 *
 * @param {*} err - the rejection a catch block received.
 * @returns {boolean}
 */
export function trashRefused(err) {
  return err?.response?.data?.detail?.code === TRASH_UNAVAILABLE;
}

/**
 * Offer to delete for good what the trash did not take. It is asked after a
 * delete the reader already agreed to, so Cancel holds the focus: a second
 * press of Enter keeps the files.
 *
 * @param {Object} options
 * @param {string} options.what - what was to go: `"Workhorse"`, `3 models`.
 * @param {number} options.count
 * @param {string} options.label - what is lost, for the red block.
 * @param {boolean} [options.many] - whether `what` reads as more than one
 *   thing. Defaults to the count: one model can have several spare copies.
 * @param {string} [options.stays] - a sentence on what is not deleted.
 * @param {string} [options.trash] - what the server calls its trash.
 * @returns {Promise<boolean>} true when it should be deleted for good.
 */
export function confirmPermanentDelete({
  what,
  count,
  label,
  many = count !== 1,
  stays = "",
  trash = trashName(),
}) {
  return useConfirm().confirm({
    title: "Delete permanently?",
    message: [
      `PixlStash could not move ${what} to the ${trash}.`,
      trash === "Recycle Bin"
        ? "The drive has no Recycle Bin PixlStash can use, or a file is too big for it."
        : `The drive has no ${trash} PixlStash can use.`,
      `${many ? "They are" : "It is"} still on disk.`,
      stays,
      `Delete ${many ? "them" : "it"} permanently instead?`,
    ]
      .filter(Boolean)
      .join(" "),
    loss: { count, label },
    confirmLabel: "Delete permanently",
    cancelLabel: many ? "Keep them" : "Keep it",
    danger: true,
    enterConfirms: false,
  });
}
