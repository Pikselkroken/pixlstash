import { bulkAddTag, bulkFetchTags, bulkRemoveTag } from "../api/tags";
import { newOperationBatchId } from "../utils/apiClient";
import { errorDetail } from "../utils/apiError";
import { LOCKED_SKIP_NOTICE_KEY, lockedSkipSentence } from "../utils/dedup";
import { normaliseTag } from "../utils/tags";
import { useNoticeStore } from "../stores/useNoticeStore";

/**
 * The lightbox's Q and R (#3898): put one tag on one picture, or take it off.
 *
 * It acts on the picture it is handed, never on the one on screen when a
 * request lands: somebody pressing D, Q, D is already a picture further. For
 * the same reason it asks the server what that picture carries instead of
 * reading the panel. Presses run one after another, or a quick Q, Q would
 * read "not there" twice; one that fails does not stop the next.
 *
 * @param {Object} [options]
 * @param {(change: Object) => void} [options.onApplied] - told after a change:
 *   `{ tag, pictureIds, action: "add" | "remove" }`.
 * @returns {{ toggle: (pictureId: number|string, tag: string,
 *   options?: { addOnly?: boolean }) => Promise<void> }}
 */
export function useTagShortcuts({ onApplied = () => {} } = {}) {
  let queue = Promise.resolve();

  async function run(pictureId, tag, addOnly) {
    const rows = await bulkFetchTags([pictureId]);
    if (!rows?.[0]) throw new Error("The picture is not in the library.");
    // Every spelling of it, in the form the server stores a tag: a key set
    // to "long_hair" put "long hair" there, and an older "Hair" left beside
    // a removed "hair" would still read as tagged.
    const wanted = normaliseTag(tag);
    const stored = (rows[0].tags || [])
      .map((t) => (typeof t === "string" ? t : t?.tag))
      .filter((name) => normaliseTag(name) === wanted);
    if (stored.length && addOnly) return;

    const batchId = newOperationBatchId();
    const results = [];
    if (stored.length) {
      for (const name of stored) {
        results.push(await bulkRemoveTag([pictureId], name, { batchId }));
      }
    } else {
      results.push(await bulkAddTag([pictureId], tag, { batchId }));
    }
    if (results.some((r) => r?.skipped_locked?.length)) {
      useNoticeStore().warning(
        lockedSkipSentence(stored.length ? "Untagged" : "Tagged", 0, 1),
        { key: LOCKED_SKIP_NOTICE_KEY },
      );
    }
    if (results.some((r) => r?.picture_ids?.length)) {
      onApplied({
        tag,
        pictureIds: [pictureId],
        action: stored.length ? "remove" : "add",
      });
    }
  }

  /** Switch `tag` on the picture; with `addOnly`, put it there and leave it. */
  function toggle(pictureId, tag, { addOnly = false } = {}) {
    const turn = queue.then(() => run(Number(pictureId), tag, addOnly));
    queue = turn.catch((e) => {
      console.error(`Couldn't switch the tag ${tag} on picture ${pictureId}`, e);
      useNoticeStore().push({
        level: "error",
        text: `Couldn't change the tag ${tag}: ${errorDetail(e) || e?.message || e}`,
        key: "tag-shortcut-failed",
      });
    });
    return queue;
  }

  return { toggle };
}
