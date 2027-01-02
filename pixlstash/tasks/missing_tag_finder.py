import time
from collections.abc import Iterable
from typing import Callable

from sqlmodel import Session, select
from sqlalchemy import or_
from sqlalchemy.orm import selectinload

from pixlstash.db_models import (
    Picture,
    Tag,
    TAG_PENDING_SENTINEL,
    is_tag_sentinel,
    make_tag_sentinel,
    parse_tag_engine_from_sentinel,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.services.set_lock_service import locked_picture_id_subquery
from pixlstash.tasks.base_task import TaskCancelledError
from pixlstash.utils.vram_utils import is_vram_oom
from pixlstash.utils.service.scope_table import scope_id_subquery, without_ids
from pixlstash.worker_config import IMAGE_TASK_PIXEL_BUDGET, TAGGER_MAX_INFLIGHT
from .base_task_finder import BaseTaskFinder
from .tag_task import TagTask, taggable_picture_clauses

# Every sentinel value starts with TAG_PENDING_SENTINEL (``__tag`` or
# ``__tag:<engine>``), so the half-open range [``__tag``, ``__tah``) is the
# sentinel set. Written as a range rather than the LIKE pattern because SQLite
# cannot serve LIKE ... ESCAPE from an index: this form walks ``ix_tag_tag``.
_SENTINEL_RANGE_END = TAG_PENDING_SENTINEL[:-1] + chr(ord(TAG_PENDING_SENTINEL[-1]) + 1)

logger = get_logger(__name__)


def pending_tag_picture_ids():
    """A ``SELECT`` of the ids of the pictures that still wait for tags.

    For ``Picture.id.in_(...)``: SQLite reads it once from the index, where
    ``Picture.tags.any(...)`` reads every tag of every picture.
    """
    return select(Tag.picture_id).where(
        Tag.tag >= TAG_PENDING_SENTINEL, Tag.tag < _SENTINEL_RANGE_END
    )


# How long a failed task (most likely a tagger that cannot load) pauses the
# work of its tagger, so the load is not tried again on every planner sweep.
RETRY_AFTER_FAILURE_S = 600.0


class MissingTagFinder(BaseTaskFinder):
    """Find a batch of pictures with a pending-retag sentinel and create a TagTask."""

    def __init__(
        self,
        database,
        engine_getter: Callable,
    ):
        super().__init__()
        self._db = database
        self._engine_getter = engine_getter
        # Per tagger name: a tagger that fails says nothing about the others, so
        # the next one the user picks or asks a retag of starts at once.
        self._paused_until: dict[str, float] = {}
        # Per tagger name: the pictures it failed on, left out of its work until
        # it is resumed, or each is tried again on every sweep.
        self._deferred: dict[str, frozenset[int]] = {}
        # The taggers whose last task was one picture, and failed on it.
        self._failed_alone: set[str] = set()

    def finder_name(self) -> str:
        return "MissingTagFinder"

    def max_inflight_tasks(self) -> int:
        return TAGGER_MAX_INFLIGHT

    # No `on_all_tasks_complete`: the drain used to tear the WD14 session down,
    # and with per-row dependencies a finder drains and refills many times per
    # pass, so that was a reload storm. The session is bounded by its own
    # `gpu_mem_limit` now, and `Vault._maybe_aggressive_unload` frees it once
    # every worker has been idle - only under `keep_models_in_memory=False`.

    def resume(self, tagger: str | None = None) -> None:
        """End a pause before its timer: the tagger may load now.

        The pictures it failed on are tried again too.

        Args:
            tagger: The tagger whose pause ends, or None for every tagger.
        """

        def others(per_tagger: dict) -> dict:
            if tagger is None:
                return {}
            return {k: v for k, v in per_tagger.items() if k != tagger}

        # The lock keeps a task that ends now from writing back what this drops.
        with self._claim_lock:
            # Bound whole, never changed in place: a sweep may be reading them.
            self._paused_until = others(self._paused_until)
            self._deferred = others(self._deferred)
            # One of those failing again is a first failure, not a second in a row.
            self._failed_alone = (
                set() if tagger is None else self._failed_alone - {tagger}
            )

    def _pause(self, tagger: str, reason: object) -> None:
        """Pause *tagger*'s work. The caller holds the claim lock."""
        # Bound whole, never changed in place: a sweep may be reading it.
        self._paused_until = {
            **self._paused_until,
            tagger: time.monotonic() + RETRY_AFTER_FAILURE_S,
        }
        logger.warning(
            "Tagging with %s failed (%s); pausing it for %d s.",
            tagger,
            reason,
            RETRY_AFTER_FAILURE_S,
        )

    def _defer(self, task) -> None:
        """Leave out the pictures *task*'s tagger failed on.

        The caller holds the claim lock.

        One picture says nothing about the tagger. Two tasks of one picture
        that fail in a row do, and pause it: a tagger that takes one picture
        at a time would otherwise fail its way through the whole library.
        """
        failed = (getattr(task, "result", None) or {}).get("deferred", [])
        alone = bool(failed) and len(failed) == len(task.params["picture_ids"])
        if failed:
            # Bound whole, never changed in place: a sweep may be reading it.
            self._deferred = {
                **self._deferred,
                task.tagger: self._deferred.get(task.tagger, frozenset()).union(failed),
            }
        if alone and task.tagger in self._failed_alone:
            self._pause(task.tagger, "it failed on two pictures in a row")
        if alone:
            self._failed_alone.add(task.tagger)
        else:
            self._failed_alone.discard(task.tagger)

    def on_task_complete(self, task, error) -> None:
        # A stop to make room on the GPU, or a GPU that was briefly full, says
        # nothing about the tagger.
        if (
            error is not None
            and not isinstance(error, TaskCancelledError)
            and not is_vram_oom(error)
        ):
            with self._claim_lock:
                self._pause(task.tagger, error)
        elif error is None:
            # Before the claims are released: the planner may run `find_task`
            # in between and would hand the pictures straight back.
            with self._claim_lock:
                self._defer(task)
        super().on_task_complete(task, error)

    def find_task(self):
        engine = self._engine_getter()
        if engine is None:
            return None
        # Only queue tagging when an active tag plugin is configured.
        tagger_settings = getattr(engine, "tagger_settings", None)
        active_tag_plugin = (tagger_settings or {}).get("active_tag_plugin")
        if not active_tag_plugin:
            return None
        # Built with the settings just read and handed to the task: a tagger
        # saved during the read below must not run under the old one's name.
        tagging_workflow = engine.tagging_workflow
        now = time.monotonic()
        paused = {name for name, until in self._paused_until.items() if until > now}

        batch_limit = max(
            1,
            int(tagging_workflow.suggested_task_size()),
        )
        # Fetch enough candidates that _filter_and_claim can always fill one
        # additional task even when all max_inflight slots are already in-flight.
        max_inflight = max(1, self.max_inflight_tasks())
        # Exclude undecodable pictures at the query, as the face, thumbnail and
        # embedding finders already do. `_filter_and_claim` drops them anyway,
        # but only after they have taken up room in the candidate window - and
        # an undecodable picture keeps its pending-tag sentinel for ever
        # (TagTask marks it unprocessable and writes nothing, so nothing
        # clears the sentinel). They therefore accumulate permanently, and
        # this window is ordered by `Picture.id`: once as few as
        # `batch_limit * (max_inflight + 1)` of them sit below the pictures
        # that still need tagging, every sweep reads the same corrupt rows,
        # claims none of them and returns None - which the planner reads as
        # "no work" and answers with a growing backoff. That is tagging
        # starving library-wide on a handful of bad files, the same shape
        # `MissingFaceExtractionFinder` documents on its own query.
        suppressed_ids = self._db.unprocessable_images.active_suppressed_ids()
        # Before the read: a reset landing between the two must make the task
        # older than the reset, never newer (#1361).
        reset_generation = self._db.tag_resets.current()
        pictures = self._db.run_immediate_read_task(
            lambda session: self.fetch_missing_tags(
                session,
                batch_limit * (max_inflight + 1),
                suppressed_ids,
                paused,
                active_tag_plugin,
                self._deferred,
            )
        )
        if not pictures:
            return None

        # Group pictures by their requested engine (None = use active_tag_plugin).
        groups: dict[str | None, list] = {}
        for pic in pictures:
            sentinel_tag = next(
                (t.tag for t in pic.tags if is_tag_sentinel(t.tag)),
                None,
            )
            engine_name = parse_tag_engine_from_sentinel(sentinel_tag)
            # Asked again: a batch can have failed during the read above.
            if self._paused_until.get(engine_name or active_tag_plugin, 0.0) <= now:
                groups.setdefault(engine_name, []).append(pic)
        if not groups:
            return None

        # Process the first group only (subsequent calls will handle the rest).
        first_engine, first_pics = next(iter(groups.items()))
        selected = self._filter_and_claim(
            first_pics, batch_limit, pixel_budget=IMAGE_TASK_PIXEL_BUDGET
        )
        # A task that ended during the read may have deferred some of these and
        # released them before the claim just taken.
        deferred = self._deferred.get(first_engine or active_tag_plugin, frozenset())
        late = {pic.id for pic in selected if pic.id in deferred}
        if late:
            with self._claim_lock:
                self._claimed_picture_ids -= late
            selected = [pic for pic in selected if pic.id not in late]
        if not selected:
            return None

        return TagTask(
            database=self._db,
            tagging_workflow=tagging_workflow,
            pictures=selected,
            engine_override=first_engine,
            tagger=first_engine or active_tag_plugin,
            reset_generation=reset_generation,
        )

    @staticmethod
    def fetch_missing_tags(
        session: Session,
        limit: int,
        suppressed_ids: set[int] | None = None,
        paused: set[str] | None = None,
        active_plugin: str | None = None,
        deferred: dict[str, frozenset[int]] | None = None,
    ):
        """Up to *limit* pictures awaiting tags whose faces are known, by id, none of *suppressed_ids*.

        Pictures that wait for a *paused* tagger are left out: the ones that
        name it and, while it is the active one, the ones that name none. So
        is a picture that waits for a tagger that has it in *deferred*.
        """

        def waits_for(taggers: Iterable[str]) -> list[str]:
            sentinels = [make_tag_sentinel(name) for name in taggers]
            if active_plugin in taggers:
                sentinels.append(TAG_PENDING_SENTINEL)
            return sentinels

        pending = pending_tag_picture_ids()
        if paused:
            pending = pending.where(Tag.tag.not_in(waits_for(paused)))
        for index, (name, picture_ids) in enumerate((deferred or {}).items()):
            # A table each: every one of them is read by the one query.
            left_out = scope_id_subquery(
                session, picture_ids, name=f"_pixlstash_deferred_{index}"
            )
            pending = pending.where(
                or_(Tag.tag.not_in(waits_for([name])), Tag.picture_id.not_in(left_out))
            )
        # Per-row stage dependency: tag a picture once ITS faces are known, not
        # once the whole face stage has drained. Face extraction always writes
        # at least one Face row (a ``face_index=-1`` sentinel when there is no
        # face), so ``faces.any()`` is exactly "face extraction has run". The
        # quality crop in TagTask only *prefers* a face (it centre-crops
        # without one), but cropping on the face is the shipped behaviour, so
        # the picture waits for it.
        #
        # The wait is bounded because `MissingFaceExtractionFinder` selects on
        # the exact complement, `~Picture.faces.any()`: a picture with no row
        # is by definition still face-stage work, so a cancelled or failed
        # batch is re-offered rather than stranded. The one predicate the two
        # finders did not share was the suppressed set, which is why it is
        # applied above.
        faces_known = Picture.faces.any()
        # A picture frozen by a locked set keeps its confirmed tags: never re-queue
        # it for tagging (the write-side skip in TagTask is the belt; this is the
        # braces, and it avoids re-queuing a locked picture that still carries a
        # stray retag sentinel on every finder pass).
        #
        # Must be the shared set_lock_service predicate, not a local
        # PictureSetMember join. The local join had no stack arm, while TagTask's
        # write guard (`locked_picture_ids`) does: a picture merely *sharing a
        # stack* with a locked-set member was therefore selected here, ran full
        # GPU tagging, had its write skipped, kept its retag sentinel, and was
        # selected again on the very next sweep - an unbounded inference loop.
        # One definition on both sides is what closes it.
        locked_member = ~Picture.id.in_(locked_picture_id_subquery())
        # `taggable_picture_clauses` is the predicate `TagTask.count_missing_tags`
        # applies, imported rather than repeated: the two disagreed (#1206 item
        # 3), so the "awaiting tagging" number excluded scrapheaped pictures
        # while this query kept selecting them and spending the GPU on them.
        stmt = select(Picture).where(
            Picture.id.in_(pending),
            faces_known,
            locked_member,
            *taggable_picture_clauses(),
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        return session.exec(
            stmt.options(
                selectinload(Picture.tags),
            )
            .order_by(Picture.id)
            .limit(limit)
        ).all()
