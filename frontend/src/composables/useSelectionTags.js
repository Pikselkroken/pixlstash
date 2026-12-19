import { computed, onScopeDispose, ref } from "vue";
import { newOperationBatchId } from "../utils/apiClient";
import {
  bulkAddTag,
  bulkFetchTags,
  bulkRemoveTag,
  confirmTagPrediction,
  fetchTagSummary,
  listTagPredictions,
} from "../api/tags";
import { errorDetail } from "../utils/apiError";
import {
  isLockedRefusal,
  LOCKED_SKIP_NOTICE_KEY,
  lockedSkipSentence,
} from "../utils/dedup";
import { normaliseTag } from "../utils/tags";
import { useNoticeStore } from "../stores/useNoticeStore";

/**
 * How many pictures' tags a selection reads one by one. Past it, coverage
 * comes from the summary read, which counts over the whole selection.
 */
export const MAX_TAG_FETCH = 100;

/**
 * The tags of a multi-picture selection, and the gestures on them.
 *
 * Coverage (a tag on all of them, or on some), the rejected predictions summed
 * across them, and the gestures that remove a tag from all, add it to the rest
 * or confirm a rejected one on all. Read by `RailTags`, the tag field and chips
 * of the grid's rail and of a review card, so every place that tags a
 * selection reads and writes its tags the same way. One picture is a
 * selection of one: its applied tags also carry the tagger's confidence
 * (`confidenceByTag`).
 *
 * Nothing is read until the host calls `fetchSelectedImageTags` and
 * `fetchSelectedImagePredictions`; each gesture re-reads what it changed.
 *
 * @param {() => Array<number|string>} selectedIds - the selection, read on use.
 * @param {Object} [options]
 * @param {(payload: Object) => void} [options.onApplied] - told after a
 *   gesture changed tags (`{ tag, pictureIds, action }`), so the host can
 *   refresh what shows them.
 */
export function useSelectionTags(selectedIds, { onApplied = () => {} } = {}) {
  const fetchedTagData = ref([]);
  const tagReadOut = ref(false);
  // The pictures `fetchedTagData` was read for. Rows of another selection
  // are not this one's tags, so until they are replaced they read as loading.
  const tagDataReadFor = ref("");
  // A failed read is not "no tags": it says so instead of showing an empty list.
  const tagReadFailed = ref(false);
  // Likewise for the rejected tags: set when any picture's read failed.
  const predictionReadFailed = ref(false);
  const tagDataCapped = ref(false);
  // Past the cap: `{ total, tags: [{ tag, count, locked }] }` over the whole
  // selection, so coverage is true however many are selected. Null under it.
  const tagSummary = ref(null);
  const fetchedPredictionData = ref([]);
  const predictionLoading = ref(false);
  const predictionAcceptanceThreshold = ref(0.95);
  const labelThresholds = ref({});
  // One picture's applied tags, lowercased, to the tagger's confidence in
  // each. Empty for several: coverage is their measure instead.
  const confidenceByTag = ref(new Map());
  const tagActionLoading = ref([]);
  const tagError = ref("");
  // The newest read of each kind wins: an answer for a selection the user has
  // since changed is dropped rather than shown under the new one, and its
  // request is aborted, so stepping through pictures leaves none running.
  let tagRead = null;
  let predictionRead = null;
  let confidenceFor = null;
  onScopeDispose(() => {
    tagRead?.abort();
    predictionRead?.abort();
  });

  function pictureIds() {
    return (Array.isArray(selectedIds()) ? selectedIds() : [])
      .map((id) => Number(id))
      .filter((id) => Number.isFinite(id) && id > 0);
  }

  const tagDataLoading = computed(
    () =>
      tagReadOut.value ||
      tagDataReadFor.value !== pictureIds().slice(0, MAX_TAG_FETCH).join(","),
  );

  async function fetchSelectedImageTags() {
    const ids = pictureIds();
    tagDataCapped.value = ids.length > MAX_TAG_FETCH;
    const toFetch = ids.slice(0, MAX_TAG_FETCH);
    const readFor = toFetch.join(",");
    tagReadFailed.value = false;
    tagRead?.abort();
    const mine = (tagRead = new AbortController());
    if (!toFetch.length) {
      fetchedTagData.value = [];
      tagSummary.value = null;
      tagDataReadFor.value = readFor;
      tagReadOut.value = false;
      return;
    }
    // A re-read of the same pictures (after a gesture) keeps its rows on
    // screen; another selection's rows go.
    if (tagDataReadFor.value !== readFor) {
      fetchedTagData.value = [];
      tagSummary.value = null;
    }
    if (!fetchedTagData.value.length) tagReadOut.value = true;
    try {
      // The first pictures' own tags (their tag ids, for the add-to-rest
      // gesture), and past the cap the counts over all of them.
      const [rows, summary] = await Promise.all([
        bulkFetchTags(toFetch, { signal: mine.signal }),
        tagDataCapped.value
          ? fetchTagSummary(ids, { signal: mine.signal })
          : null,
      ]);
      if (mine !== tagRead) return;
      fetchedTagData.value = Array.isArray(rows) ? rows : [];
      tagSummary.value = summary;
    } catch (e) {
      if (mine.signal.aborted) return;
      console.warn("Couldn't read the selected pictures' tags", e);
      if (mine === tagRead) {
        fetchedTagData.value = [];
        tagSummary.value = null;
        tagReadFailed.value = true;
      }
    } finally {
      if (mine === tagRead) {
        tagDataReadFor.value = readFor;
        tagReadOut.value = false;
      }
    }
  }

  async function fetchSelectedImagePredictions() {
    const ids = pictureIds().slice(0, MAX_TAG_FETCH);
    predictionRead?.abort();
    const mine = (predictionRead = new AbortController());
    // One picture reads every status: its accepted predictions are the
    // confidence its chips are tinted by. Several read only the rejected.
    const one = ids.length === 1;
    // Another picture's confidences go now, not when this read lands: a read
    // that fails must leave none rather than the last picture's. A re-read
    // of the same picture keeps its tint on screen meanwhile.
    if (!one || confidenceFor !== ids[0]) confidenceByTag.value = new Map();
    confidenceFor = one ? ids[0] : null;
    if (!ids.length) {
      fetchedPredictionData.value = [];
      predictionReadFailed.value = false;
      predictionLoading.value = false;
      return;
    }
    predictionLoading.value = true;
    let failed = false;
    try {
      const results = await Promise.all(
        ids.map((id) =>
          listTagPredictions(id, {
            ...(one ? {} : { status: "REJECTED" }),
            signal: mine.signal,
          })
            .then((payload) => {
              const rows = Array.isArray(payload)
                ? payload
                : Array.isArray(payload?.tag_predictions)
                  ? payload.tag_predictions
                  : [];
              const predictions = one
                ? rows.filter((p) => p.status === "REJECTED")
                : rows;
              if (one && mine === predictionRead) {
                // A `manual` row is the human-label ledger's placeholder, not
                // a tagger's confidence (see aggregatedPredictions).
                confidenceByTag.value = new Map(
                  rows
                    .filter(
                      (p) =>
                        p.status !== "REJECTED" &&
                        p.model_version !== "manual" &&
                        typeof p.confidence === "number",
                    )
                    .map((p) => [p.tag.trim().toLowerCase(), p.confidence]),
                );
              }
              const threshold = Number(payload?.meta?.acceptance_threshold);
              if (mine === predictionRead) {
                if (
                  Number.isFinite(threshold) &&
                  threshold > 0 &&
                  threshold <= 1
                ) {
                  predictionAcceptanceThreshold.value = threshold;
                }
                labelThresholds.value = payload?.meta?.label_thresholds || {};
              }
              return { id, predictions };
            })
            .catch((e) => {
              if (!mine.signal.aborted) {
                console.warn(`Couldn't read picture ${id}'s rejected tags`, e);
              }
              failed = true;
              return { id, predictions: [] };
            }),
        ),
      );
      if (mine !== predictionRead) return;
      fetchedPredictionData.value = results;
      predictionReadFailed.value = failed;
    } catch (e) {
      console.warn("Couldn't read the selected pictures' rejected tags", e);
      if (mine === predictionRead) {
        fetchedPredictionData.value = [];
        predictionReadFailed.value = true;
      }
    } finally {
      if (mine === predictionRead) predictionLoading.value = false;
    }
  }

  // A tag edit moves rejections too: adding a tag the tagger had rejected
  // confirms it, and removing one records the reject (label_ledger), so every
  // gesture re-reads both lists.
  function refreshSelectionTags() {
    return Promise.all([
      fetchSelectedImageTags(),
      fetchSelectedImagePredictions(),
    ]);
  }

  const totalWithTagData = computed(() =>
    tagSummary.value
      ? Number(tagSummary.value.total) || 0
      : fetchedTagData.value.length,
  );

  // One entry per tag as the server compares tags: a legacy "Cat" and a newer
  // "cat" are one chip. `names` keeps every stored spelling, because a removal
  // matches the stored text exactly.
  const tagFrequency = computed(() => {
    const freq = new Map();
    const summary = tagSummary.value;
    const entryFor = (name, fields) => {
      const key = normaliseTag(name);
      let entry = freq.get(key);
      if (!entry) {
        entry = { name, names: [], tagsByImageId: new Map(), ...fields };
        freq.set(key, entry);
      }
      if (!entry.names.includes(name)) entry.names.push(name);
      if (name === key) entry.name = name;
      return entry;
    };
    // Past the cap the counts are the summary's, over every selected picture;
    // `tagsByImageId` still holds only the pictures read one by one. A picture
    // that holds two spellings is counted twice there, so the sum is capped.
    for (const { tag, count, locked } of summary?.tags || []) {
      const entry = entryFor(tag, { count: 0, locked: 0 });
      entry.count = Math.min(
        entry.count + (Number(count) || 0),
        Number(summary.total) || 0,
      );
      entry.locked = Math.min(entry.locked + (Number(locked) || 0), entry.count);
    }
    for (const img of fetchedTagData.value) {
      const id = Number(img.id);
      for (const t of img.tags || []) {
        const name = typeof t === "string" ? t : t.tag;
        const tagId = typeof t === "string" ? null : t.id;
        if (!name) continue;
        // Not in the summary (added between the two reads): counted here
        // from the pictures read one by one, so it can still be removed.
        const entry = entryFor(name, { count: 0, locked: 0, fromRows: true });
        if (entry.tagsByImageId.has(id)) continue;
        if (!summary || entry.fromRows) entry.count++;
        entry.tagsByImageId.set(id, tagId);
      }
    }
    return freq;
  });

  const coverageRow = (v) => ({
    name: v.name,
    names: v.names,
    count: v.count,
    locked: v.locked,
    tagsByImageId: v.tagsByImageId,
  });

  const tagsOnAll = computed(() => {
    if (!totalWithTagData.value) return [];
    return [...tagFrequency.value.values()]
      .filter((v) => v.count === totalWithTagData.value)
      .map(coverageRow)
      .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name));
  });

  const tagsOnSome = computed(() => {
    if (!totalWithTagData.value) return [];
    return [...tagFrequency.value.values()]
      .filter((v) => v.count > 0 && v.count < totalWithTagData.value)
      .map(coverageRow)
      .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name));
  });

  const aggregatedPredictions = computed(() => {
    if (!fetchedPredictionData.value.length) return [];
    const confirmedAll = new Set(
      tagsOnAll.value.map((t) => t.name.toLowerCase()),
    );
    const freq = new Map();
    for (const { id, predictions } of fetchedPredictionData.value) {
      for (const p of predictions) {
        const key = p.tag.toLowerCase();
        if (confirmedAll.has(key)) continue;
        // Skip synthetic `manual` rows: these are human-label ledger entries with a
        // placeholder confidence (1.0/0.0), not tagger predictions. A manually
        // removed tag would otherwise resurface here as a high-confidence "suggested
        // tag to confirm" (see backend label_ledger.record_human_label).
        if (p.model_version === "manual") continue;
        if (!freq.has(key))
          freq.set(key, { tag: p.tag, count: 0, totalConf: 0, ids: [] });
        const e = freq.get(key);
        e.count++;
        e.totalConf += p.confidence;
        e.ids.push(id);
      }
    }
    return [...freq.values()]
      .map((e) => {
        const avgConf = e.totalConf / e.count;
        const perLabel = labelThresholds.value[e.tag];
        const threshold =
          typeof perLabel === "number" && Number.isFinite(perLabel)
            ? perLabel
            : Number(predictionAcceptanceThreshold.value) || 0.95;
        const avgNeeded = Math.max(0, threshold - avgConf);
        return { ...e, avgConf, avgNeeded };
      })
      .sort((a, b) => b.count - a.count || b.avgConf - a.avgConf);
  });

  const predActionLoading = ref([]);

  /**
   * Run one request per picture and keep going past a failure.
   *
   * With `Promise.all` one refused picture skipped the notice and the re-read
   * for the others that did change, leaving the panel showing tags that were
   * no longer true.
   *
   * A picture a locked set freezes (423) is skipped, not failed: the gesture
   * did what it could, so it says so in a transient warning and `tagError`
   * stays for real failures, where the request itself went wrong.
   *
   * @param {Array<number>} ids - one request per picture id.
   * @param {(id: number) => Promise} call
   * @param {Object} [options]
   * @param {string|null} [options.verb] - past tense of the gesture for the
   *   locked-set warning ("Tagged"); null when an earlier step of the same
   *   gesture already reported those pictures.
   * @returns {Promise<{done: Array<number>, failed: number}>} the pictures
   *   whose request succeeded, and how many failed for a reason other than a
   *   lock.
   */
  async function fanOut(ids, call, { verb = "Tagged" } = {}) {
    const results = await Promise.allSettled(ids.map((id) => call(id)));
    const done = ids.filter((_, i) => results[i].status === "fulfilled");
    const skippedIds = ids.filter(
      (_, i) =>
        results[i].status === "rejected" && isLockedRefusal(results[i].reason),
    );
    const failed = results.filter(
      (r) => r.status === "rejected" && !isLockedRefusal(r.reason),
    );
    const skipped = skippedIds.length;
    if (skipped) {
      // The refusal itself names the locked sets; kept as an object so the
      // console can expand it, as with a failure below.
      const lockReason = results.find(
        (r) => r.status === "rejected" && isLockedRefusal(r.reason),
      ).reason;
      console.warn(
        `${skipped} picture(s) skipped: a locked set freezes them`,
        skippedIds,
        lockReason,
      );
      if (verb) {
        useNoticeStore().warning(
          lockedSkipSentence(verb, done.length, skipped),
          { key: LOCKED_SKIP_NOTICE_KEY },
        );
      }
    }
    if (failed.length) {
      const reason = failed[0].reason;
      console.warn(`${failed.length} of ${ids.length} tag changes failed`, reason);
      tagError.value = `${failed.length} of ${ids.length} pictures were not changed: ${
        errorDetail(reason) || reason?.message || String(reason)
      }`;
    }
    return { done, failed: failed.length };
  }

  /**
   * Confirm one predicted tag on every picture that carries the prediction.
   *
   * The fan-out records one operation per picture; they share a gesture batch id
   * so the whole confirm is one history step (the receipt shows it as one entry
   * with its `+N` count) and one Ctrl+Z walks all of it back.
   *
   * @param {Object} predEntry - the aggregated prediction row (`tag`, `ids`).
   * @param {Object} [options]
   * @param {string} [options.batchId] - an id from a caller that is already part
   *   of a larger gesture; a fresh one is minted otherwise.
   */
  async function confirmPredictionOnAll(
    predEntry,
    { batchId = newOperationBatchId() } = {},
  ) {
    if (predActionLoading.value.includes(predEntry.tag)) return;
    predActionLoading.value = [...predActionLoading.value, predEntry.tag];
    tagError.value = "";
    try {
      const { done } = await fanOut(predEntry.ids, (id) =>
        confirmTagPrediction(id, predEntry.tag, { batchId }),
      );
      if (done.length) {
        onApplied({ tag: predEntry.tag, pictureIds: done, action: "add" });
      }
      await refreshSelectionTags();
    } finally {
      predActionLoading.value = predActionLoading.value.filter(
        (n) => n !== predEntry.tag,
      );
    }
  }

  /**
   * Remove one tag from every selected picture that carries it, however many
   * are selected, in one request per stored spelling. The server also records
   * the reject, so the tagger does not add the tag back (#3323).
   *
   * @param {Object} tagEntry - the aggregated tag row (`name`, and `names`,
   *   every stored spelling; each one is removed).
   * @param {Object} [options]
   * @param {string} [options.batchId] - gesture batch id; removing several
   *   chips at once shares one, so the whole gesture is one Ctrl+Z.
   */
  async function removeTagFromAll(
    tagEntry,
    { batchId = newOperationBatchId() } = {},
  ) {
    const ids = pictureIds();
    if (!ids.length || tagActionLoading.value.includes(tagEntry.name)) return;
    tagActionLoading.value = [...tagActionLoading.value, tagEntry.name];
    tagError.value = "";
    try {
      // Each stored spelling of the chip, under the one batch id.
      const done = new Set();
      const lockedIds = new Set();
      for (const name of tagEntry.names || [tagEntry.name]) {
        try {
          const result = await bulkRemoveTag(ids, name, { batchId });
          for (const id of result?.picture_ids || []) done.add(id);
          for (const id of result?.skipped_locked || []) lockedIds.add(id);
        } catch (e) {
          console.warn(`Couldn't remove ${name} from the selection`, e);
          tagError.value = `${tagEntry.name} was not removed: ${
            errorDetail(e) || e?.message || String(e)
          }`;
        }
      }
      const skipped = lockedIds.size;
      if (skipped) {
        useNoticeStore().warning(
          lockedSkipSentence("Untagged", done.size, skipped),
          { key: LOCKED_SKIP_NOTICE_KEY },
        );
      }
      if (done.size) {
        onApplied({ tag: tagEntry.name, pictureIds: [...done], action: "remove" });
      }
      await refreshSelectionTags();
    } finally {
      tagActionLoading.value = tagActionLoading.value.filter(
        (n) => n !== tagEntry.name,
      );
    }
  }

  /**
   * Add each tag to every listed picture that lacks it: one request per tag,
   * all sharing one batch id, so the gesture is one undo step.
   *
   * A picture a locked set freezes is skipped, not failed, and said so in a
   * transient warning, as the bulk remove does.
   *
   * @param {Array<number>} ids
   * @param {Array<string>} tags
   * @returns {Promise<number>} how many tags were not added; `tagError` says
   *   why.
   */
  async function addTags(ids, tags) {
    const batchId = newOperationBatchId();
    const results = await Promise.allSettled(
      tags.map((tag) => bulkAddTag(ids, tag, { batchId })),
    );
    const answers = results
      .filter((r) => r.status === "fulfilled")
      .map((r) => r.value);
    // A picture that took one tag of several still changed.
    const changed = new Set(answers.flatMap((a) => a?.picture_ids || []));
    const skipped = new Set(answers.flatMap((a) => a?.skipped_locked || []));
    if (skipped.size) {
      useNoticeStore().warning(
        lockedSkipSentence("Tagged", changed.size, skipped.size),
        { key: LOCKED_SKIP_NOTICE_KEY },
      );
    }
    const failedTags = tags.filter((_, i) => results[i].status === "rejected");
    if (failedTags.length) {
      const reason = results.find((r) => r.status === "rejected").reason;
      console.warn(`Couldn't add ${failedTags.join(", ")} to the selection`, reason);
      tagError.value = `${failedTags.join(", ")} ${
        failedTags.length === 1 ? "was" : "were"
      } not added: ${errorDetail(reason) || reason?.message || String(reason)}`;
    }
    if (changed.size) {
      onApplied({ tag: tags.join(", "), pictureIds: [...changed], action: "add" });
    }
    await refreshSelectionTags();
    return failedTags.length;
  }

  async function addTagToRemaining(tagEntry) {
    if (tagActionLoading.value.includes(tagEntry.name)) return;
    tagActionLoading.value = [...tagActionLoading.value, tagEntry.name];
    tagError.value = "";
    // Past the read cap the tags of the rest are unknown, so "the rest" is
    // every selected picture not known to have it; the server leaves a
    // picture that already has it alone.
    const candidates = tagDataCapped.value
      ? pictureIds()
      : fetchedTagData.value.map((img) => Number(img.id));
    const missingIds = candidates.filter(
      (id) => !tagEntry.tagsByImageId.has(id),
    );
    try {
      await addTags(missingIds, [tagEntry.name]);
    } finally {
      tagActionLoading.value = tagActionLoading.value.filter(
        (n) => n !== tagEntry.name,
      );
    }
  }

  /**
   * Add these tags to every selected picture.
   *
   * @param {Array<string>} tags
   * @returns {Promise<boolean>} whether nothing failed: every picture took
   *   them or was skipped for a locked set (which a warning reports);
   *   `tagError` says why not.
   */
  async function addTagsToAll(tags) {
    const ids = pictureIds();
    // An Enter pressed while the same add is still out would send it again.
    const key = tags.join(", ");
    if (!ids.length || !tags.length || tagActionLoading.value.includes(key)) {
      return false;
    }
    tagActionLoading.value = [...tagActionLoading.value, key];
    tagError.value = "";
    try {
      return (await addTags(ids, tags)) === 0;
    } finally {
      tagActionLoading.value = tagActionLoading.value.filter((n) => n !== key);
    }
  }

  return {
    fetchedTagData,
    tagDataLoading,
    tagReadFailed,
    tagDataCapped,
    fetchedPredictionData,
    predictionReadFailed,
    predictionLoading,
    predictionAcceptanceThreshold,
    labelThresholds,
    confidenceByTag,
    tagActionLoading,
    predActionLoading,
    tagError,
    totalWithTagData,
    tagsOnAll,
    tagsOnSome,
    aggregatedPredictions,
    fetchSelectedImageTags,
    fetchSelectedImagePredictions,
    refreshSelectionTags,
    removeTagFromAll,
    addTagToRemaining,
    addTagsToAll,
    confirmPredictionOnAll,
  };
}
