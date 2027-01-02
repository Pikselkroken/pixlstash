import { computed, onScopeDispose, ref, watch } from "vue";
import { defineStore } from "pinia";

import { listRuns, trashRun } from "../api/modelImports";
import {
  cancelTrainingJob,
  createTrainingJob,
  deleteTrainingJob,
  getTrainingJob,
  listTrainingJobs,
} from "../api/training";
import {
  confirmPermanentDelete,
  trashRefused,
} from "../composables/confirmPermanentDelete";
import { onSessionReset } from "../utils/apiClient";
import { errorDetail } from "../utils/apiError";
import { isBusyJob } from "../utils/trainingRuns.js";
import { useModelFoldersStore } from "./useModelFoldersStore";
import { useNoticeStore } from "./useNoticeStore";

/** A job that ended in one of these may have ended before it was started. */
const ENDED_EARLY = ["error", "stopped"];

/**
 * The Models workspace's training runs (#2169): the runs in the ai-toolkit
 * output root, the runs PixlStash trains, and which of them are picked.
 *
 * A store because three surfaces read one list: the runs grid draws and picks
 * them, the rail describes what is picked, and the sidebar counts them and
 * lights the amber dot while one trains. Held per component they disagreed.
 *
 * Listing a run costs nothing and changes nothing (`api/modelImports.js`), so
 * the list is read whenever it is looked at again; every read is checked
 * against the generation before it writes, because mount, a folder change, a
 * visibility change and a window focus each start one and none cancels the
 * last.
 */
export const useTrainingRunsStore = defineStore("trainingRuns", () => {
  const folders = useModelFoldersStore();

  const runs = ref([]);
  const loading = ref(false);
  const error = ref("");
  /** True once a listing has been asked for, so the sidebar asks only once. */
  const asked = ref(false);

  const jobs = ref([]);
  const jobsLoaded = ref(false);
  /** The job list could not be read, so "not in this library" is not known. */
  const jobsFailed = ref(false);

  /**
   * Card KEYS, not indices: a reload reorders, keys survive it. A run with a
   * folder is keyed by its name whether or not its job has been read, so a
   * tick survives the job list landing or failing; a queued job with no folder
   * yet is keyed by its job, and `reconcile` carries that tick over to its
   * folder card when the folder appears.
   */
  const chosen = ref([]);
  const chosenSteps = ref([]);
  /** The card a Shift+click range runs from: the last plain or Ctrl click. */
  const anchor = ref("");

  /** The registered ai-toolkit output root. One, by the folders store's rule. */
  const source = computed(() => folders.sourceFolder);

  /**
   * A live job selects alone and is never importable: that includes one
   * still drawing its previews or being imported, whose folder the worker
   * is still reading.
   */
  const isLive = isBusyJob;

  /**
   * One card per run: every folder run, plus each job that has no folder - a
   * live one not there yet (queued, setting up), and one that failed or was
   * stopped before ai-toolkit made it one, which would otherwise vanish the
   * moment it ended (#2293). Live runs first, then the newest.
   */
  const cards = computed(() => {
    // Jobs arrive newest first; on a shared run name the newest one names it.
    const byRunName = new Map();
    for (const job of jobs.value) {
      if (job.run_name && !byRunName.has(job.run_name)) {
        byRunName.set(job.run_name, job);
      }
    }
    const names = new Set(runs.value.map((run) => run.name));
    const fromFolder = runs.value.map((run) => {
      const job = byRunName.get(run.name) ?? null;
      return {
        key: `run:${run.name}`,
        // The job's name, not its folder's, which carries the id's suffix.
        name: job?.name || run.name,
        run,
        job,
        live: isLive(job),
      };
    });
    // A job is given its folder in the same write that sets `started_at`, so
    // one that ended without a start never had a folder. Not `run_name`: that
    // is also null for a run under an output root since moved, which would
    // bring an imported-away run back as a card.
    const folderless = (job) =>
      isLive(job)
        ? !names.has(job.run_name)
        : !job.started_at && ENDED_EARLY.includes(job.status);
    const pending = jobs.value.filter(folderless).map((job) => ({
      key: `job:${job.uuid}`,
      name: job.name,
      run: null,
      job,
      live: isLive(job),
    }));
    const when = (card) =>
      card.run?.modified_at ??
      (Date.parse(card.job?.created_at ?? "") / 1000 || 0);
    // Stable: runs with no date keep the listing's name order.
    return [...pending, ...fromFolder].sort(
      (a, b) => Number(b.live) - Number(a.live) || when(b) - when(a),
    );
  });

  const liveCount = computed(() => cards.value.filter((c) => c.live).length);

  /** How many runs, for the sidebar and the toolbar; null while unknown. */
  const count = computed(() => {
    if (error.value) return null;
    if (!source.value && !cards.value.length) return null;
    return cards.value.length;
  });

  const chosenCards = computed(() =>
    cards.value.filter((card) => chosen.value.includes(card.key)),
  );

  /**
   * Whether every card's live state is known. Until the job list is read, or
   * when it could not be, a run still training reads as finished, and
   * importing it (with a folder set to delete what it imports) would take the
   * folder out from under the trainer.
   */
  const liveKnown = computed(() => jobsLoaded.value && !jobsFailed.value);

  /** The picked runs an import can take: finished, with a folder. */
  const importable = computed(() =>
    liveKnown.value
      ? chosenCards.value.filter((card) => !card.live && card.run)
      : [],
  );

  /**
   * The picked runs a delete can take: every one that is not training. Gated
   * on `liveKnown` like the import, so a run still training never reads as
   * finished here.
   */
  const deletable = computed(() =>
    liveKnown.value ? chosenCards.value.filter((card) => !card.live) : [],
  );

  /** The one importable run, or null: what gates the per-step picker. */
  const single = computed(() =>
    importable.value.length === 1 ? importable.value[0].run : null,
  );

  function isChosen(card) {
    return chosen.value.includes(card.key);
  }

  /**
   * Pick or unpick a card. Finished runs gather into a batch; a live run is
   * picked on its own, because there is nothing to import from it yet and its
   * rail is the one with a Stop.
   */
  function toggle(card) {
    if (isChosen(card)) {
      chosen.value = chosen.value.filter((key) => key !== card.key);
      return;
    }
    if (card.live) {
      chosen.value = [card.key];
      return;
    }
    const live = new Set(cards.value.filter((c) => c.live).map((c) => c.key));
    chosen.value = [...chosen.value.filter((key) => !live.has(key)), card.key];
  }

  /**
   * A click, as everywhere else in the app: a plain click selects the card
   * alone, Ctrl (or Cmd) adds or removes it, and Shift takes every card from
   * the last one clicked. A range skips live runs, which select alone.
   */
  function pick(card, { ctrl = false, shift = false } = {}) {
    const from = cards.value.findIndex((c) => c.key === anchor.value);
    const to = cards.value.indexOf(card);
    if (ctrl) {
      toggle(card);
    } else if (shift && from >= 0 && to >= 0 && !card.live) {
      const [start, end] = from <= to ? [from, to] : [to, from];
      chosen.value = cards.value
        .slice(start, end + 1)
        .filter((c) => !c.live)
        .map((c) => c.key);
      return;
    } else {
      chosen.value = [card.key];
    }
    anchor.value = card.key;
  }

  /** "Select all shown": every finished run there is something to import of. */
  function selectAll() {
    chosen.value = cards.value
      .filter((card) => !card.live && card.run)
      .map((card) => card.key);
  }

  function clearSelection() {
    chosen.value = [];
    anchor.value = "";
  }

  // Whenever the importable selection narrows to exactly one run, the step
  // list starts filled with all of its checkpoints, because importing part of
  // a run is the exception: the steps become one stack.
  //
  // Keyed on the run's NAME and not on the computed's identity: `single`
  // recomputes whenever `runs` is replaced, which a reload does on every
  // window focus, and refilling there would silently re-tick a checkpoint the
  // reader had just excluded.
  let stepsFilledFor = "";
  watch(single, (run) => {
    const name = run?.name || "";
    if (name === stepsFilledFor) return;
    stepsFilledFor = name;
    chosenSteps.value = run
      ? (run.checkpoints || []).map((cp) => cp.step ?? null)
      : [];
  });

  /**
   * Re-read the runs under the output root.
   *
   * Keeps the reader's place: every still-present card keeps its tick, and the
   * ticked checkpoints of a single run survive (the `single` watcher above
   * fills them once per run name, so a read leaves them as they are when it
   * lands, including a tick changed while it was out). Cards that have
   * VANISHED drop out of the selection rather than leaving it pointing at
   * nothing. The folder id is captured and the request made against THAT, so
   * a read is always asking about the folder it was started for.
   */
  let generation = 0;
  async function loadRuns() {
    asked.value = true;
    const sourceId = source.value?.id ?? null;
    const gen = ++generation;
    const current = () => gen === generation;
    if (sourceId == null) {
      runs.value = [];
      // A failure was about the root that is gone.
      error.value = "";
      // This read is over, and it owns the flag as much as any other: an
      // in-flight one is now stale and will decline to clear it.
      loading.value = false;
      return;
    }
    loading.value = true;
    error.value = "";
    try {
      const found = await listRuns(sourceId);
      if (!current()) return;
      runs.value = found;
      reconcile();
    } catch (err) {
      if (!current()) return;
      error.value = errorDetail(err) || "Could not read that folder.";
      runs.value = [];
      clearSelection();
    } finally {
      // Only the current read owns the spinner: an older one clearing it would
      // report the newer, still-running read as finished.
      if (current()) loading.value = false;
    }
  }

  /**
   * Keep each tick on its run: a queued job's `job:<uuid>` moves to the folder
   * card that job now names, and ticks on cards no longer listed are dropped.
   */
  function reconcile() {
    const keys = new Set(cards.value.map((card) => card.key));
    const byJob = new Map(
      cards.value.filter((card) => card.job).map((card) => [`job:${card.job.uuid}`, card.key]),
    );
    chosen.value = [
      ...new Set(chosen.value.map((key) => byJob.get(key) ?? key)),
    ].filter((key) => keys.has(key));
    anchor.value = byJob.get(anchor.value) ?? anchor.value;
  }

  let jobsGeneration = 0;
  async function loadJobs() {
    const gen = ++jobsGeneration;
    try {
      const found = await listTrainingJobs();
      if (gen !== jobsGeneration) return;
      jobs.value = Array.isArray(found) ? found : [];
      jobsFailed.value = false;
    } catch (err) {
      if (gen !== jobsGeneration) return;
      // The grid still lists the folder's runs; only the live pages are lost.
      console.warn("Could not list the training jobs:", err);
      jobs.value = [];
      jobsFailed.value = true;
    } finally {
      if (gen === jobsGeneration) jobsLoaded.value = true;
    }
    reconcile();
  }

  function reload() {
    return Promise.all([loadRuns(), loadJobs()]);
  }

  /**
   * Stop a live job, or skip a trained one's remaining previews.
   *
   * The same confirmation as Settings' Cancel: a stopped run cannot resume.
   * Skip previews (a `completed` job) keeps the model, so it does not ask.
   *
   * @returns {Promise<boolean>} whether the job was asked to stop.
   */
  async function stopJob(job, name) {
    if (
      job.status !== "completed" &&
      !window.confirm(
        `Stop training "${name}"? The checkpoints it saved are kept.`,
      )
    ) {
      return false;
    }
    try {
      await cancelTrainingJob(job.id);
      await loadJobs();
      return true;
    } catch (err) {
      useNoticeStore().push({
        level: "error",
        text: errorDetail(err) || "Could not stop the run.",
      });
      return false;
    }
  }

  /**
   * Queue a failed job again with the same settings, in its place.
   *
   * The new job is created from what the failed one recorded (its scope,
   * trigger word, recipe, choices and Advanced pins), then the failed job is
   * deleted, so its card is replaced rather than joined by a second one. A
   * failed job that had already made a folder keeps that folder, as Delete
   * does: it may hold checkpoints. The new job is picked.
   *
   * @returns {Promise<object|null>} the new job, or null when it was refused.
   */
  async function retryJob(job) {
    let created;
    try {
      const detail = await getTrainingJob(job.id);
      const profile = detail.resolved_profile || {};
      // Recorded as `id@version`; the recipe is asked for by id.
      const ref = detail.preset || profile.preset || "";
      const at = ref.lastIndexOf("@");
      const body = {
        name: detail.name,
        set_id: detail.set_id,
        character_id: detail.character_id,
        trigger_word: detail.trigger_word,
        subject: profile.subject,
        effort: profile.effort,
        fit: profile.fit,
        captions: profile.captions,
        pins: detail.advanced_pins || null,
      };
      if (ref) body.preset = at > 0 ? ref.slice(0, at) : ref;
      for (const key of Object.keys(body)) {
        if (body[key] == null) delete body[key];
      }
      created = await createTrainingJob(body);
    } catch (err) {
      useNoticeStore().push({
        level: "error",
        // A run that fits nowhere answers { message, budget, need_mb, free_mb }.
        text:
          errorDetail(err) ||
          err?.response?.data?.detail?.message ||
          "Could not queue the run again.",
      });
      return null;
    }
    try {
      await deleteTrainingJob(job.id);
    } catch (err) {
      // The retry is queued; only the failed card stays beside it, and a
      // second Retry on it would queue the run twice, so say so.
      console.warn(`Could not delete the failed training job ${job.id}:`, err);
      useNoticeStore().push({
        level: "warning",
        text: `Queued "${created.name}" again, but could not remove the failed run: ${
          errorDetail(err) || "delete it by hand"
        }.`,
      });
    }
    await loadJobs();
    const card = cards.value.find((c) => c.job?.uuid === created.uuid);
    if (card) pick(card);
    return created;
  }

  /**
   * Clear runs, one after another: a run's folder goes to the OS trash, and
   * the job PixlStash trained it with goes too (its record, work folder and
   * dataset). A job that never made a folder is only its record.
   *
   * Sequential because the trash takes the shelf's one job slot, as an import
   * does. Each run is caught on its own, so the receipt names what was left.
   * Runs the trash did not take are offered for a permanent delete, once for
   * all of them.
   *
   * @param {Array<Object>} list - cards, as `deletable` holds them.
   */
  async function deleteRuns(list) {
    const sourceId = source.value?.id ?? null;
    const cleared = [];
    const failed = [];
    const noTrash = [];
    const clear = async (card, permanent) => {
      try {
        if (card.run) {
          if (sourceId == null) throw new Error("no training folder is set");
          await trashRun(sourceId, card.run.name, { permanent });
        }
      } catch (err) {
        if (trashRefused(err) && !permanent) noTrash.push(card);
        else
          failed.push(
            `${card.name} (${errorDetail(err) || err.message || "refused"})`,
          );
        return;
      }
      if (card.job) {
        try {
          await deleteTrainingJob(card.job.id);
        } catch (err) {
          // With its folder gone the run is cleared from the grid all the same;
          // what is left is a job record that names nothing.
          if (!card.run) {
            failed.push(`${card.name} (${errorDetail(err) || "refused"})`);
            return;
          }
          console.warn(
            `Cleared run "${card.run.name}" but could not delete its training job ${card.job.id}:`,
            err,
          );
        }
      }
      cleared.push(card.name);
    };
    for (const card of list) await clear(card, false);
    if (noTrash.length) {
      const one = noTrash.length === 1;
      const agreed = await confirmPermanentDelete({
        what: one ? `"${noTrash[0].name}"` : `${noTrash.length} training runs`,
        count: noTrash.length,
        label: one
          ? "training run, with its checkpoints and previews"
          : "training runs, with their checkpoints and previews",
        stays: "Checkpoints already imported stay on the shelf.",
      });
      if (agreed) for (const card of noTrash) await clear(card, true);
    }
    const ok = cleared.length
      ? `Cleared ${cleared.length} ${cleared.length === 1 ? "run" : "runs"}`
      : "Cleared nothing";
    // Nothing to say when every run was offered and kept: the reader chose it.
    if (cleared.length || failed.length) {
      useNoticeStore().push({
        level: failed.length ? "warning" : "success",
        text: failed.length
          ? `${ok}. Could not clear ${failed.join(", ")}.`
          : `${ok}.`,
      });
    }
    await reload();
  }

  /** Read once, for a surface that only counts (the sidebar). */
  function ensureLoaded() {
    if (!asked.value) reload();
  }

  /**
   * Read the runs whenever the output root changes - including from nothing.
   *
   * The old root's rows and its selection are dropped FIRST, before the new
   * read is even started: a run name means nothing outside the root it was
   * read under, so a tick surviving the walk would send the new root's id with
   * the old root's run name (#1019).
   */
  watch(
    () => source.value?.id,
    () => {
      runs.value = [];
      clearSelection();
      // Explicitly, not left to the `single` watcher: a run of the same name
      // under the new root must start with every checkpoint, not the old
      // run's picks.
      chosenSteps.value = [];
      stepsFilledFor = "";
      if (asked.value) loadRuns();
    },
  );

  function reset() {
    generation += 1;
    jobsGeneration += 1;
    runs.value = [];
    jobs.value = [];
    error.value = "";
    loading.value = false;
    asked.value = false;
    jobsLoaded.value = false;
    jobsFailed.value = false;
    chosen.value = [];
    chosenSteps.value = [];
    anchor.value = "";
    // Explicitly, as the source watcher does: left to the `single` watcher,
    // a run of the same name picked before it runs would keep empty steps.
    stepsFilledFor = "";
  }

  // Owner-only host data read under one credential: a change of credential
  // empties it.
  const unsubscribeSessionReset = onSessionReset(reset);
  onScopeDispose(() => unsubscribeSessionReset());

  return {
    runs,
    loading,
    error,
    jobs,
    jobsLoaded,
    jobsFailed,
    chosen,
    chosenSteps,
    source,
    cards,
    liveCount,
    liveKnown,
    count,
    chosenCards,
    importable,
    deletable,
    single,
    isLive,
    isChosen,
    toggle,
    pick,
    selectAll,
    clearSelection,
    loadRuns,
    loadJobs,
    reload,
    stopJob,
    retryJob,
    deleteRuns,
    ensureLoaded,
  };
});
