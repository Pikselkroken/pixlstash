// "Detect faces again" (Analyse menu): queue the run, then, when this tab's run
// lands having added no face, offer one more at a lower detector threshold.
// The answer arrives on the faces `pictures_changed` event (`new_faces`), since
// the run is a background task with no result to poll.
import { watch } from "vue";

import { detectFaces } from "../api/pictures";
import { useNoticeStore } from "../stores/useNoticeStore";
import { useTasksStore } from "../stores/useTasksStore";
import { useWsStore } from "../stores/useWsStore";
import { errorDetail } from "../utils/apiError";
import { DETECT_MAX_IDS, requestChunks } from "../utils/requestChunks";

const NOTICE_KEY = "detect-faces";

// A run's answer is keyed by its pictures: a repeat on the same pictures
// folds onto its card, and a run on others gets its own, so one card's
// "Try more sensitive" never runs on another run's pictures.
function resultKey(ids) {
  return `${NOTICE_KEY}:${[...ids].sort((a, b) => a - b).join(",")}`;
}

export function useFaceRedetect() {
  const wsStore = useWsStore();
  const noticeStore = useNoticeStore();
  const tasksStore = useTasksStore();
  // The run this tab is waiting on: { ids, sensitive, waiting }. `waiting`
  // holds one Set of ids per request that has not landed yet, since a large
  // selection is several requests and each lands on its own event. One run at
  // a time; a newer click replaces it.
  let pending = null;

  async function detectFacesAgain(ids, { sensitive = false } = {}) {
    if (!ids.length) return;
    const chunks = requestChunks(ids, DETECT_MAX_IDS);
    // Set before the request: a tiny run can finish before the POST answers.
    const run = { ids, sensitive, waiting: chunks.map((c) => new Set(c)) };
    pending = run;
    let queued = 0;
    try {
      for (const chunk of chunks) {
        await detectFaces(chunk, { sensitive });
        queued += chunk.length;
      }
    } catch (err) {
      if (pending === run) pending = null;
      console.error(
        `Face detection request failed after ${queued} of ${ids.length} pictures:`,
        err,
      );
      const what = queued
        ? `Face detection started for only ${queued.toLocaleString()} of ` +
          `${ids.length.toLocaleString()} pictures.`
        : "Couldn't start face detection.";
      noticeStore.error(`${what} ${errorDetail(err)}`, { key: NOTICE_KEY });
    }
    if (queued) tasksStore.nudge();
  }

  watch(
    () => wsStore.wsFacesUpdate,
    (update) => {
      if (!pending || !update || update.newFaces === null) return;
      if (update.originClientId !== wsStore.clientId) return;
      const landed = pending.waiting.findIndex((chunk) =>
        update.pictureIds.some((id) => chunk.has(id)),
      );
      if (landed < 0) return;
      if (update.newFaces > 0) {
        pending = null;
        return;
      }
      pending.waiting.splice(landed, 1);
      if (pending.waiting.length) return;
      const { ids, sensitive } = pending;
      pending = null;
      const count = ids.length;
      const where =
        count === 1
          ? "this picture"
          : `these ${count.toLocaleString()} pictures`;
      if (sensitive) {
        noticeStore.info(
          `No new faces in ${where}, even on the more sensitive setting.`,
          { key: resultKey(ids) },
        );
        return;
      }
      noticeStore.info(`No new faces found in ${where}.`, {
        key: resultKey(ids),
        action: {
          label: "Try more sensitive",
          handler: () => {
            void detectFacesAgain(ids, { sensitive: true });
          },
        },
      });
    },
  );

  return { detectFacesAgain };
}
