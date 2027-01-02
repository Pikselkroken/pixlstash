import { bulkAddTag, bulkFetchTags, bulkRemoveTag } from "../api/tags";
import { newOperationBatchId } from "../utils/apiClient";
import { errorDetail } from "../utils/apiError";
import { LOCKED_SKIP_NOTICE_KEY, lockedSkipSentence } from "../utils/dedup";
import { normaliseTag } from "../utils/tags";
import { useNoticeStore } from "../stores/useNoticeStore";

/**
 * The lightbox's Q and R (#3898): put a key's tags on one picture, or take
 * them off. A key can hold several tags: when the picture has them all, they
 * all come off; otherwise the missing ones go on. Either way, one undo step.
 *
 * It acts on the picture it is handed, never on the one on screen when a
 * request lands: somebody pressing D, Q, D is already a picture further. For
 * the same reason it asks the server what that picture carries instead of
 * reading the panel. Presses run one after another, or a quick Q, Q would
 * read "not there" twice; one that fails does not stop the next.
 *
 * @param {Object} [options]
 * @param {(change: Object) => void} [options.onApplied] - told after a change:
 *   `{ tag, tags, pictureIds, action: "add" | "remove" }`, `tag` being the
 *   tags joined with ", ".
 * @returns {{ toggle: (pictureId: number|string, tags: string|string[],
 *   options?: { addOnly?: boolean }) => Promise<void> }}
 */
export function useTagShortcuts({ onApplied = () => {} } = {}) {
  let queue = Promise.resolve();

  async function run(pictureId, tags, addOnly) {
    const rows = await bulkFetchTags([pictureId]);
    if (!rows?.[0]) throw new Error("The picture is not in the library.");
    const names = (rows[0].tags || []).map((t) => (typeof t === "string" ? t : t?.tag));
    // Every spelling of each, in the form the server stores a tag: a key set
    // to "long_hair" put "long hair" there, and an older "Hair" left beside a
    // removed "hair" would still read as tagged.
    const storedOf = (tag) =>
      names.filter((name) => normaliseTag(name) === normaliseTag(tag));
    const missing = tags.filter((tag) => !storedOf(tag).length);
    const remove = !missing.length;
    if (remove && addOnly) return;

    const batchId = newOperationBatchId();
    const results = [];
    // The tags the server changed, told even when a later request fails, so
    // the panel and the grid never miss the ones that did land.
    const changed = [];
    try {
      for (const tag of remove ? tags : missing) {
        for (const name of remove ? storedOf(tag) : [tag]) {
          const send = remove ? bulkRemoveTag : bulkAddTag;
          const result = await send([pictureId], name, { batchId });
          results.push(result);
          if (result?.picture_ids?.length && !changed.includes(tag)) changed.push(tag);
        }
      }
    } finally {
      if (results.some((r) => r?.skipped_locked?.length)) {
        useNoticeStore().warning(
          lockedSkipSentence(remove ? "Untagged" : "Tagged", 0, 1),
          { key: LOCKED_SKIP_NOTICE_KEY },
        );
      }
      if (changed.length) {
        onApplied({
          tag: changed.join(", "),
          tags: changed,
          pictureIds: [pictureId],
          action: remove ? "remove" : "add",
        });
      }
    }
  }

  /** Switch `tags` on the picture; with `addOnly`, put them there and leave them. */
  function toggle(pictureId, tags, { addOnly = false } = {}) {
    const list = [tags].flat();
    const named = `${list.length > 1 ? "tags" : "tag"} ${list.join(", ")}`;
    const turn = queue.then(() => run(Number(pictureId), list, addOnly));
    queue = turn.catch((e) => {
      console.error(`Couldn't switch the ${named} on picture ${pictureId}`, e);
      useNoticeStore().push({
        level: "error",
        text: `Couldn't change the ${named}: ${errorDetail(e) || e?.message || e}`,
        key: "tag-shortcut-failed",
      });
    });
    return queue;
  }

  return { toggle };
}
