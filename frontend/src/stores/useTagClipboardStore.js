// Tag copy and paste (#2139).
//
// * Copy remembers the tags here and also puts them on the system clipboard as
//   comma-separated text for a prompt. Ctrl+V pastes what was remembered onto
//   pictures: it only adds what each picture is missing, as one undo step. The
//   copied tags are not stored on the server and last until the next copy or
//   until the app closes.

import { onScopeDispose, ref } from "vue";
import { defineStore } from "pinia";

import {
  isReadOnly,
  newOperationBatchId,
  onSessionReset,
} from "../utils/apiClient";
import { addPictureTag, bulkFetchTags } from "../api/tags";
import { errorDetail } from "../utils/apiError";
import { copyText } from "../utils/clipboard";
import {
  isLockedRefusal,
  LOCKED_SKIP_NOTICE_KEY,
  lockedSkipSentence,
} from "../utils/dedup";
import { useNoticeStore } from "./useNoticeStore";

/**
 * Split pasted text (a prompt, a comma list) into one tag per item.
 *
 * Prompt weighting is dropped: `(masterpiece:1.2)` is the tag `masterpiece`.
 *
 * @param {string} text
 * @returns {string[]} trimmed, de-duplicated case-insensitively, in order.
 */
export function splitTagText(text) {
  const seen = new Set();
  const out = [];
  for (const raw of String(text ?? "").split(/[,\n]/)) {
    const tag = raw
      .trim()
      .replace(/^[([{]+|[)\]}]+$/g, "")
      .replace(/:\s*-?\d+(?:\.\d+)?$/, "")
      .trim();
    const key = tag.toLowerCase();
    if (!tag || seen.has(key)) continue;
    seen.add(key);
    out.push(tag);
  }
  return out;
}

// POST /pictures/tags/bulk_fetch answers for at most this many ids.
const BULK_FETCH_LIMIT = 200;

/**
 * Copied tags as they are, trimmed and de-duplicated case-insensitively. Not
 * through splitTagText: that is for free text, and a real tag may hold a comma
 * or end in a bracket ("pikachu (pokemon)").
 */
function uniqueTags(tags) {
  const seen = new Set();
  const out = [];
  for (const raw of tags || []) {
    const tag = String(raw ?? "").trim();
    const key = tag.toLowerCase();
    if (!tag || seen.has(key)) continue;
    seen.add(key);
    out.push(tag);
  }
  return out;
}

function plural(n, word) {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

export const useTagClipboardStore = defineStore("tagClipboard", () => {
  const clipboardTags = ref([]);

  // The tags copied in one session are not the next credential's.
  const unsubscribeSessionReset = onSessionReset(() => {
    clipboardTags.value = [];
  });
  onScopeDispose(() => unsubscribeSessionReset());

  /**
   * Copy tags: remember them for Ctrl+V and put them on the system clipboard
   * as comma-separated text for a prompt. The notice says when the text did
   * not get there: Ctrl+V still pastes the tags here, except in a shared view.
   *
   * @param {string[]} tags
   * @returns {Promise<boolean>} whether the system clipboard has the text.
   */
  async function copyTags(tags) {
    const next = uniqueTags(tags);
    if (!next.length) return false;
    clipboardTags.value = next;
    const copied = await copyText(next.join(", "));
    const what = plural(next.length, "tag");
    const key = "tag-copy";
    if (copied) {
      useNoticeStore().success(`Copied ${what}`, { key });
    } else if (isReadOnly.value) {
      useNoticeStore().error(`Couldn't copy ${what}.`, { key });
    } else {
      useNoticeStore().warning(
        `Couldn't copy ${what} as text. Pasting onto pictures here still works.`,
        { key },
      );
    }
    return copied;
  }

  /**
   * Ctrl+V on pictures: add the copied tags each picture is missing.
   *
   * Never rejects: a failure is logged and reported in a notice.
   *
   * @param {Array<number>} pictureIds
   * @returns {Promise<{pictureIds: number[], failed: number}|null>} the
   *   pictures that changed, or null when nothing was pasted.
   */
  async function pasteClipboard(pictureIds) {
    const ids = (pictureIds || []).map(Number).filter((id) => id > 0);
    if (isReadOnly.value || !ids.length) return null;
    const notices = useNoticeStore();
    const tags = clipboardTags.value;
    if (!tags.length) {
      notices.push({
        level: "info",
        key: "tag-clipboard-empty",
        text: "Nothing to paste. Select tags on a picture and copy them first.",
      });
      return null;
    }
    try {
      const rows = [];
      for (let i = 0; i < ids.length; i += BULK_FETCH_LIMIT) {
        rows.push(
          ...((await bulkFetchTags(ids.slice(i, i + BULK_FETCH_LIMIT))) || []),
        );
      }
      const has = new Map(
        rows.map((row) => [
          Number(row.id),
          new Set(
            (row.tags || []).map((t) =>
              String(typeof t === "string" ? t : t.tag || "").toLowerCase(),
            ),
          ),
        ]),
      );
      const batchId = newOperationBatchId();
      const writes = [];
      const written = [];
      for (const id of ids) {
        for (const tag of tags) {
          if (has.get(id)?.has(tag.toLowerCase())) continue;
          written.push([id, tag]);
          writes.push(addPictureTag(id, tag, { batchId }));
        }
      }
      // One refused write (a locked set's picture answers 423) must not hide
      // the rest, so every write is waited for and the refusals counted.
      const results = await Promise.allSettled(writes);
      const ok = written.filter((_, i) => results[i].status === "fulfilled");
      const locked = written.filter(
        (_, i) =>
          results[i].status === "rejected" && isLockedRefusal(results[i].reason),
      );
      const failed = results.filter(
        (r) => r.status === "rejected" && !isLockedRefusal(r.reason),
      );
      if (locked.length || failed.length) {
        console.warn(
          `${locked.length + failed.length} of ${results.length} tag writes refused pasting`,
          tags,
          "on",
          ids,
          results.filter((r) => r.status === "rejected").map((r) => r.reason),
        );
      }
      const changed = new Set(ok.map(([id]) => id));
      // A picture a locked set freezes is skipped, not failed: a transient
      // warning in the reader's terms, collapsing with the rail's own.
      // Skipped: refused for a lock and took none of the tags.
      const skipped = new Set(
        locked.map(([id]) => id).filter((id) => !changed.has(id)),
      ).size;
      if (skipped) {
        notices.warning(lockedSkipSentence("Tagged", changed.size, skipped), {
          key: LOCKED_SKIP_NOTICE_KEY,
        });
      }
      if (failed.length) {
        const reason = failed[0].reason;
        const missed = new Set(
          written
            .filter(
              (_, i) =>
                results[i].status === "rejected" &&
                !isLockedRefusal(results[i].reason),
            )
            .map(([id]) => id),
        ).size;
        notices.error(
          `Couldn't tag ${plural(missed, "picture")}: ${
            errorDetail(reason) || reason?.message || String(reason)
          }`,
          { key: "tag-clipboard-paste" },
        );
      } else if (!locked.length) {
        // The tags that reached at least one picture, not every tag copied: a
        // picture that already had some of them got only the rest.
        const added = new Set(ok.map(([, tag]) => tag)).size;
        const where =
          ids.length === 1 ? "" : ` to ${plural(changed.size, "picture")}`;
        notices.push({
          level: "success",
          key: "tag-clipboard-paste",
          text: changed.size
            ? `Added ${plural(added, "tag")}${where}`
            : `Already ${ids.length === 1 ? "has" : "have"} ${tags.length === 1 ? "that tag" : "those tags"}`,
        });
      }
      const refused = locked.length + failed.length;
      if (refused && refused === results.length) return null;
      return { pictureIds: [...changed], failed: refused };
    } catch (e) {
      console.error("Pasting the copied tags failed on", ids, tags, e);
      notices.push({ level: "error", text: "Couldn't paste the tags." });
      return null;
    }
  }

  return {
    clipboardTags,
    copyTags,
    pasteClipboard,
  };
});
