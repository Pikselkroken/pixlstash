import time
from datetime import datetime, timezone

from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.db_models import (
    Tag,
    TAG_SENTINEL_LIKE_PATTERN,
    TAG_SENTINEL_ESCAPE_CHAR,
)
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.inference.workflows.tagging import TaggingWorkflow, tagger_items
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import BaseTask, QueueType, TaskPriority
from pixlstash.tasks.tag_task import TagTask
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.unprocessable_image_registry import read_error_is_transient


logger = get_logger(__name__)

# How many backfills in a row may leave one decodable picture unscored before
# it gets zero-confidence rows, as a file that does not decode does. Until then
# each such backfill fails, and the finder hands the picture out again first.
TAGGER_FAILURE_LIMIT = 3


class TagPredictionBackfillTask(BaseTask):
    """Generate TagPrediction rows for pictures that have tags but no predictions.

    Pictures tagged before inline prediction-writing existed (or by a different
    engine at the time) keep their confirmed ``Tag`` rows but have zero
    ``tag_prediction`` rows, and the normal pipeline never revisits them
    (``MissingTagFinder`` only re-tags pictures carrying a retag sentinel). This
    task runs the PixlStash tagger purely to recover the raw confidence scores,
    then writes predictions from those scores against the picture's *existing*
    applied tags. It never adds, removes, or rewrites a ``Tag`` row, so a
    curated tag set is left untouched.

    Scoped to the PixlStash tagger: only it produces the raw per-label sigmoid
    scores predictions are built from. The finder gates on that, but the task
    re-checks defensively.

    Note: this uses the full-image scoring pass only. The live ``TagTask`` also
    boosts a small whitelist of quality tags via face-crop inference; that
    refinement is intentionally omitted here to keep the backfill a single
    inference pass. Every applied tag still gets a prediction row (at worst with
    ``confidence=0.0``), so the review UI has a row for every tag.
    """

    def __init__(
        self,
        database,
        tagging_workflow: TaggingWorkflow,
        pictures: list,
        resolve_source,
        reset_generation: int | None = None,
        tagger_failures: dict[int, int] | None = None,
    ):
        picture_ids = [pic.id for pic in (pictures or []) if getattr(pic, "id", None)]
        super().__init__(
            task_type="TagPredictionBackfillTask",
            params={
                "picture_ids": picture_ids,
                "batch_size": len(picture_ids),
            },
        )
        self._db = database
        self._resolve_source = resolve_source
        self._tagging_workflow = tagging_workflow
        self._pictures = pictures or []
        # `database.tag_resets.current()` read BEFORE the pictures were, as for
        # `TagTask`: a picture retagged after it gets no rows from this pass
        # (#1367). The registry is optional on the database object.
        self._tag_resets = getattr(database, "tag_resets", None)
        if reset_generation is None and self._tag_resets is not None:
            reset_generation = self._tag_resets.current()
        self._reset_generation = reset_generation
        # Picture id -> backfills in a row that left it unscored although it
        # decodes. The finder passes the same dict to each of its tasks.
        self._tagger_failures = {} if tagger_failures is None else tagger_failures

    @property
    def priority(self) -> TaskPriority:
        # Lowest priority: this is catch-up work for already-processed pictures.
        return TaskPriority.LOW

    @property
    def queue_type(self) -> QueueType:
        # Runs the tagger, so it belongs on the serialised GPU queue.
        return QueueType.GPU

    def _run_task(self) -> dict:
        workflow = self._tagging_workflow
        n_pictures = len(self._pictures)
        if not workflow.is_pixlstash_tagger_enabled:
            logger.info(
                "PixlStash tagger not active; skipping prediction backfill for "
                "%d picture(s).",
                n_pictures,
            )
            return {"backfilled": 0, "pictures": 0}

        pic_by_path: dict[str, object] = {}
        image_paths: list[str] = []
        attempted_pic_ids: list[int] = []
        for pic in self._pictures:
            if not getattr(pic, "file_path", None) or pic.id is None:
                continue
            path = self._resolve_source(pic.file_path, raise_if_unknown=True)
            if path is None:
                self._db.unprocessable_images.mark_outside_library(
                    pic.id,
                    ImageUtils.resolve_picture_path(self._db.image_root, pic.file_path),
                )
                continue
            image_paths.append(path)
            pic_by_path[path] = pic
            attempted_pic_ids.append(pic.id)
        if not image_paths:
            return {"backfilled": 0, "pictures": 0}

        # Make sure the tagger model is loaded before inference. The override
        # is explicit so the backfill stays PixlStash-tagger-only even if the
        # enabled flag and active_tag_plugin ever drift apart.
        workflow.ensure_active_plugin_ready(engine_override="pixlstash_tagger")

        # Single inference pass: we only want the raw scores, not the tags the
        # model would apply (the picture already has its tags).
        full_scores_by_path: dict = {}
        inference_start = time.perf_counter()
        workflow.tag_images(
            image_paths,
            out_raw_scores=full_scores_by_path,
            engine_override="pixlstash_tagger",
        )
        inference_s = time.perf_counter() - inference_start

        label_scores_by_pic_id: dict[int, dict] = {}
        for path, scores in full_scores_by_path.items():
            pic = pic_by_path.get(path)
            if pic is not None and scores:
                label_scores_by_pic_id[pic.id] = scores

        # A picture on an unplugged drive is held, not written: zero rows would
        # keep it out of the finder after the drive is back. Another stage may
        # have held it first.
        held = {
            pic.id
            for path, pic in pic_by_path.items()
            if pic.id not in label_scores_by_pic_id
            and self._db.unprocessable_images.hold_if_unreachable(pic.id, path)
        }
        # A picture the tagger decoded and did not answer was never scored
        # (inference failed partway), so it gets no rows and stays due, and the
        # task fails below, until the limit gives it zero rows. One that cannot
        # be read for now (a network drive failing for a moment, say) gets no
        # rows either and is read again, a few times at most, then held until
        # its file changes or the server restarts. Held pictures are left out:
        # their files are not opened while the drive is away.
        never_scored: set[int] = set()
        read_again: set[int] = set()
        for path, pic in pic_by_path.items():
            if pic.id in held or path in full_scores_by_path:
                continue
            try:
                if tagger_items(path):
                    never_scored.add(pic.id)
            except Exception as exc:
                registry = self._db.unprocessable_images
                if registry.retry_after_read_error(pic.id, path, exc):
                    read_again.add(pic.id)
                elif read_error_is_transient(exc):
                    registry.mark_unprocessable(
                        pic.id, path, reason="the file cannot be read", error=exc
                    )
                    held.add(pic.id)
                else:
                    logger.debug("%s does not decode for the tagger: %s", path, exc)
        for pid in label_scores_by_pic_id.keys() | never_scored:
            self._db.unprocessable_images.read_succeeded(pid)
        given_up = self._count_tagger_failures(never_scored, label_scores_by_pic_id)
        if given_up:
            logger.error(
                "The PixlStash tagger has failed %d times on picture(s) %s; writing "
                "zero-confidence rows for them. Its log names each error by path.",
                TAGGER_FAILURE_LIMIT,
                {
                    pic.id: path
                    for path, pic in pic_by_path.items()
                    if pic.id in given_up
                },
            )
            never_scored -= given_up
        attempted_pic_ids = [
            pid
            for pid in attempted_pic_ids
            if pid not in held and pid not in never_scored and pid not in read_again
        ]
        unscored = [
            pid for pid in attempted_pic_ids if pid not in label_scores_by_pic_id
        ]
        if unscored:
            # A picture can come back without scores if its file failed to load /
            # decode. Log it (don't swallow), and let the DB write put a
            # confidence=0.0 row on its existing tags so it drops out of the
            # "missing predictions" query instead of being reprocessed forever.
            logger.warning(
                "PixlStash tagger produced no scores for %d/%d picture(s) "
                "(ids=%s); writing zero-confidence rows so they are not retried.",
                len(unscored),
                len(attempted_pic_ids),
                unscored,
            )

        model_version = workflow.active_model_version(
            engine_override="pixlstash_tagger"
        )
        written = self._db.run_task(
            self._backfill_predictions_unless_reset,
            label_scores_by_pic_id,
            attempted_pic_ids,
            model_version,
            priority=DBPriority.LOW,
        )
        logger.info(
            "[TAG_PRED_BACKFILL] task_id=%s pictures=%d scored=%d rows_written=%d "
            "model_version=%s inference_s=%.3f",
            self.id,
            len(attempted_pic_ids),
            len(label_scores_by_pic_id),
            int(written or 0),
            model_version,
            inference_s,
        )
        if never_scored:
            raise RuntimeError(
                f"The PixlStash tagger did not score {len(never_scored)} "
                "picture(s) it could decode"
            )
        return {
            "backfilled": int(written or 0),
            "pictures": len(attempted_pic_ids),
        }

    def _count_tagger_failures(
        self, never_scored: set[int], scored: dict[int, dict]
    ) -> set[int]:
        """Count a failure for each of *never_scored*; return those at the limit.

        A failed inference stops the tagger for the rest of the batch, so a
        pass that scored nothing cannot tell which of several unanswered
        pictures is at fault. It counts only the lowest id, which the finder
        hands out first again: a fault in the tagger gives one picture, not
        the batch, the zero rows per TAGGER_FAILURE_LIMIT backfills, and a run
        of pictures the tagger can never prepare still leaves the head of the
        queue. Each pass keeps a count only for the pictures it counts, so a
        picture scored now, returned here, or not handed out this time
        (deleted, held or retagged) leaves it.
        """
        if not scored and never_scored:
            never_scored = {min(never_scored)}
        failures = {pid: self._tagger_failures.get(pid, 0) + 1 for pid in never_scored}
        self._tagger_failures.clear()
        self._tagger_failures.update(
            {pid: n for pid, n in failures.items() if n < TAGGER_FAILURE_LIMIT}
        )
        return {pid for pid, n in failures.items() if n >= TAGGER_FAILURE_LIMIT}

    def _backfill_predictions_unless_reset(
        self,
        session: Session,
        label_scores_by_pic_id: dict,
        attempted_picture_ids: list,
        model_version: str,
    ) -> int:
        """``_backfill_predictions`` minus pictures retagged since the read (#1367).

        Their scores were taken against the replaced tags, and a retag by a
        plugin tagger never deletes built-in rows, so they would outlive it.
        Must run on the writer thread, where the resets also run.
        """
        if self._tag_resets is not None:
            stale = self._tag_resets.reset_since(
                attempted_picture_ids, self._reset_generation
            )
            if stale:
                logger.info(
                    "TagPredictionBackfillTask %s: dropping %d picture(s) retagged "
                    "since it read them: %s",
                    self.id,
                    len(stale),
                    sorted(stale),
                )
                label_scores_by_pic_id = {
                    p: v for p, v in label_scores_by_pic_id.items() if p not in stale
                }
                attempted_picture_ids = [
                    p for p in attempted_picture_ids if p not in stale
                ]
        return self._backfill_predictions(
            session, label_scores_by_pic_id, attempted_picture_ids, model_version
        )

    @staticmethod
    def _backfill_predictions(
        session: Session,
        label_scores_by_pic_id: dict,
        attempted_picture_ids: list,
        model_version: str,
    ) -> int:
        """Fetch each picture's applied tags and write predictions from scores.

        Reuses ``TagTask._write_predictions_from_tags`` for the scored pictures
        so prediction status (CONFIRMED / REJECTED), the FK-safety filtering,
        and the uncertainty side-effects match the live tagging path exactly.
        For pictures the model returned no scores for (decode failure), it writes
        a ``confidence=0.0`` row per existing tag so they drop out of the
        "missing predictions" query rather than being reprocessed forever. The
        Tag table is read only, never written.
        """
        has_sentinel = Tag.tag.like(
            TAG_SENTINEL_LIKE_PATTERN, escape=TAG_SENTINEL_ESCAPE_CHAR
        )
        tag_rows = session.exec(
            select(Tag.picture_id, Tag.tag).where(
                Tag.picture_id.in_(attempted_picture_ids),
                Tag.tag.is_not(None),
                ~has_sentinel,
            )
        ).all()
        tags_by_pic_id: dict[int, set] = {}
        for pid, tag in tag_rows:
            tags_by_pic_id.setdefault(pid, set()).add(tag)

        written = TagTask._write_predictions_from_tags(
            session,
            label_scores_by_pic_id,
            tags_by_pic_id,
            model_version,
        )

        # Mark attempted-but-unscored pictures so they leave the missing query.
        # _write_predictions_from_tags committed already; do these in a second
        # commit. Existing rows (the picture already has a prediction) are left
        # alone, so this is a no-op on anything already handled above.
        unscored_ids = [
            pid for pid in attempted_picture_ids if not label_scores_by_pic_id.get(pid)
        ]
        if not unscored_ids:
            return written

        now = datetime.now(timezone.utc)
        existing_pairs = {
            (row.picture_id, row.tag)
            for row in session.exec(
                select(TagPrediction).where(TagPrediction.picture_id.in_(unscored_ids))
            ).all()
        }
        for pid in unscored_ids:
            for tag in tags_by_pic_id.get(pid, set()):
                if (pid, tag) in existing_pairs:
                    continue
                session.add(
                    TagPrediction(
                        picture_id=pid,
                        tag=tag,
                        confidence=0.0,
                        model_version=model_version,
                        status="CONFIRMED",
                        predicted_at=now,
                    )
                )
                written += 1
        session.commit()
        return written
