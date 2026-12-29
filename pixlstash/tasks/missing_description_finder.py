import math
import time
from typing import Callable

from sqlmodel import Session, select
from sqlalchemy import and_, func, or_

from pixlstash.db_models import (
    Picture,
    DESCRIPTION_SENTINEL_LIKE_PATTERN,
    DESCRIPTION_SENTINEL_ESCAPE_CHAR,
    make_description_sentinel,
    parse_engine_from_description_sentinel,
    is_description_sentinel,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.services.set_lock_service import locked_picture_id_subquery
from pixlstash.utils.service.scope_table import scope_id_subquery, without_ids
from pixlstash.utils.vram_utils import is_vram_oom

from .base_task import TaskCancelledError
from .description_task import DescriptionTask
from .task_type import TaskType
from .base_task_finder import BaseTaskFinder

logger = get_logger(__name__)

# How long a failed task (most likely a captioner that cannot load) waits
# before it is tried again, so the load is not tried on every planner sweep.
RETRY_AFTER_FAILURE_S = 600.0
# Failed tasks in a row after which a captioner is not tried again until it is
# resumed or PixlStash restarts, so one that never loads is not retried for ever.
MAX_FAILED_TRIES = 3


class MissingDescriptionFinder(BaseTaskFinder):
    """Find a batch of pictures missing descriptions and create a DescriptionTask."""

    def __init__(
        self,
        database,
        engine_getter: Callable,
    ):
        super().__init__()
        self._db = database
        self._engine_getter = engine_getter
        # Per captioner name: failed tasks in a row, and until when its work
        # waits (for ever once it reaches MAX_FAILED_TRIES).
        self._failed_tries: dict[str | None, int] = {}
        self._waits_until: dict[str | None, float] = {}
        # Per captioner name: the pictures it failed on, left out of its work
        # until it is resumed or a person asks for them, or each is tried again
        # on every sweep.
        self._deferred: dict[str | None, frozenset[int]] = {}
        # The captioners whose last task was one picture, and failed on it.
        self._failed_alone: set[str | None] = set()

    def finder_name(self) -> str:
        return "MissingDescriptionFinder"

    def depends_on(self) -> list[TaskType]:
        return [TaskType.FACE_EXTRACTION, TaskType.TAGGER]

    def resume(self, captioner: str | None = None) -> None:
        """End a wait before its time: the captioner may load now.

        The pictures it failed on are tried again too.

        Args:
            captioner: The captioner whose wait ends, or None for every one.
        """
        with self._claim_lock:
            for kept in (self._failed_tries, self._waits_until):
                if captioner is None:
                    kept.clear()
                else:
                    kept.pop(captioner, None)
            # Bound whole, never changed in place: a sweep may be reading it.
            self._deferred = {
                name: ids
                for name, ids in self._deferred.items()
                if captioner is not None and name != captioner
            }
            # One of those failing again is a first failure, not a second in a row.
            if captioner is None:
                self._failed_alone.clear()
            else:
                self._failed_alone.discard(captioner)

    def try_again(self, picture_ids: list[int]) -> None:
        """Hand out pictures a captioner failed on once more, as a person asked.

        Args:
            picture_ids: The pictures a new description was asked for.
        """
        with self._claim_lock:
            # Bound whole, never changed in place: a sweep may be reading it.
            self._deferred = {
                name: ids.difference(picture_ids)
                for name, ids in self._deferred.items()
            }

    def find_task(self):
        engine = self._engine_getter()
        if engine is None:
            return None

        # Only queue description work when an active description plugin is configured.
        tagger_settings = getattr(engine, "tagger_settings", None)
        active_plugin = None
        if tagger_settings is not None:
            active_plugin = tagger_settings.get("active_description_plugin")
            if not active_plugin:
                return None
        # If no tagger_settings at all, fall through to the old behaviour
        # (Florence-2 always active).

        batch_limit = max(
            1,
            int(engine.description_batch_size()),
        )

        now = time.monotonic()
        # A task's completion callback can record a wait during a sweep, so
        # both sides take the claim lock.
        with self._claim_lock:
            waiting = frozenset(
                name for name, until in self._waits_until.items() if until > now
            )
        suppressed_ids = self._db.unprocessable_images.active_suppressed_ids()
        pictures = self._db.run_immediate_read_task(
            lambda session: self._fetch_missing_descriptions(
                session,
                batch_limit * 3,
                suppressed_ids,
                waiting,
                active_plugin,
                self._deferred,
            )
        )
        if not pictures:
            return None

        # A sentinel is a user's reset (#1162): those pictures come first, as
        # an urgent task, ahead of the NULL backlog the import left behind.
        # Group them by the engine embedded in the sentinel (None = use
        # active_description_plugin) and process one group per cycle.
        requested = [
            pic for pic in pictures if is_description_sentinel(pic.description)
        ]
        if requested:
            groups: dict[str | None, list] = {}
            for pic in requested:
                engine_name = parse_engine_from_description_sentinel(pic.description)
                groups.setdefault(engine_name, []).append(pic)
            first_engine = next((k for k in groups if k is not None), None)
            first_pics = groups[first_engine]
        else:
            first_engine = None
            first_pics = pictures
        selected = self._filter_and_claim(first_pics, batch_limit)
        if not selected:
            return None
        captioner = first_engine or active_plugin
        with self._claim_lock:
            # A batch that failed during this sweep's read frees its pictures
            # only after its wait is recorded, so a claim of them sees it here.
            if self._waits_until.get(captioner, 0.0) > now:
                self._claimed_picture_ids.difference_update(p.id for p in selected)
                return None
            # So does a picture that batch was deferred for.
            late = self._deferred.get(captioner, frozenset()).intersection(
                p.id for p in selected
            )
            self._claimed_picture_ids -= late
        selected = [pic for pic in selected if pic.id not in late]
        if not selected:
            return None

        return DescriptionTask(
            database=self._db,
            workflow=engine.description_workflow,
            pictures=selected,
            engine_override=first_engine,
            interactive=bool(requested),
            captioner=captioner,
        )

    def on_task_complete(self, task, error) -> None:
        captioner = task.captioner
        # A cancel (the GPU taken for ComfyUI) or a full GPU says nothing
        # about the captioner, so the next sweep may try again at once.
        failed = (
            error is not None
            and not isinstance(error, TaskCancelledError)
            and not is_vram_oom(error)
        )
        # Nor does one picture. Two that fail alone in a row do: a captioner
        # that gets one picture at a time would otherwise fail its way through
        # the whole library.
        alone = failed and len(task.deferred_ids) == 1
        # Before the claims are released, or a sweep in between would hand the
        # pictures straight back.
        with self._claim_lock:
            counts = failed and (not alone or captioner in self._failed_alone)
            if alone:
                self._failed_alone.add(captioner)
            elif failed or error is None:
                self._failed_alone.discard(captioner)
            if error is None:
                self._failed_tries.pop(captioner, None)
            tries = self._failed_tries.get(captioner, 0) + 1
            if counts:
                self._failed_tries[captioner] = tries
                wait = RETRY_AFTER_FAILURE_S if tries < MAX_FAILED_TRIES else math.inf
                self._waits_until[captioner] = time.monotonic() + wait
            # A whole batch it failed on is tried once more after the wait: the
            # captioner may work again by then. The second time the pictures
            # are left out, so that they do not use up the tries.
            if task.deferred_ids and (not failed or alone or tries > 1):
                # Bound whole, never changed in place: a sweep may be reading it.
                self._deferred = {
                    **self._deferred,
                    captioner: self._deferred.get(captioner, frozenset()).union(
                        task.deferred_ids
                    ),
                }
        if counts:
            if tries < MAX_FAILED_TRIES:
                then = f"tried again in {RETRY_AFTER_FAILURE_S:.0f} s"
            else:
                then = (
                    "not tried again until its settings are saved, its download "
                    "finishes or PixlStash restarts"
                )
            logger.warning(
                "Captioning with %s failed (%s), try %d of %d; it is %s.",
                captioner,
                error,
                tries,
                MAX_FAILED_TRIES,
                then,
            )
        super().on_task_complete(task, error)

    @staticmethod
    def _fetch_missing_descriptions(
        session: Session,
        limit: int,
        suppressed_ids: set[int] | None = None,
        waiting: frozenset[str | None] = frozenset(),
        active_plugin: str | None = None,
        deferred: dict[str | None, frozenset[int]] | None = None,
    ):
        # A picture frozen by a locked set has a read-only description (rule 3):
        # never re-queue it for machine (re)description. Parity with the tagger's
        # MissingTagFinder exclusion; the description_task write-side also skips
        # locked pics as defense in depth.
        #
        # Must be the shared set_lock_service predicate, not a local
        # PictureSetMember join. The local join had no stack arm, while
        # DescriptionTask's write guard (`locked_picture_ids`) does: a picture
        # merely *sharing a stack* with a locked-set member was selected here, ran
        # full captioning inference, had its write skipped, kept its NULL
        # description, and was selected again next sweep - an unbounded loop.
        not_locked = ~Picture.id.in_(locked_picture_id_subquery())
        requested = Picture.description.like(
            DESCRIPTION_SENTINEL_LIKE_PATTERN,
            escape=DESCRIPTION_SENTINEL_ESCAPE_CHAR,
        )
        # A waiting captioner's work is left out: the requests that name it
        # and, while it is the active one, the pictures never captioned and
        # the requests that name none. Asked of another captioner, the same
        # pictures are selected.
        skipped = [make_description_sentinel(name) for name in waiting if name]
        if active_plugin in waiting:
            skipped.append(make_description_sentinel(None))
        if skipped:
            requested = and_(requested, Picture.description.not_in(skipped))
        pending = [requested]
        if active_plugin not in waiting:
            pending.append(Picture.description.is_(None))
        stmt = select(Picture).where(or_(*pending), not_locked)
        # A picture is left out of the work of a captioner that failed on it.
        for index, (name, picture_ids) in enumerate((deferred or {}).items()):
            waits_for = [make_description_sentinel(name)]
            if name == active_plugin:
                # NULL (never captioned) reads as "" here.
                waits_for += [make_description_sentinel(None), ""]
            # A table each: every one of them is read by the one query.
            left_out = scope_id_subquery(
                session, picture_ids, name=f"_pixlstash_deferred_{index}"
            )
            stmt = stmt.where(
                or_(
                    func.coalesce(Picture.description, "").not_in(waits_for),
                    Picture.id.not_in(left_out),
                )
            )
        # A held picture (an unplugged drive) cannot be captioned until it is
        # back, so it must not fill the window ahead of ones that can.
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        return session.exec(
            # Sentinels (a reset) ahead of NULLs (never captioned), then by id,
            # so a request never waits behind the backlog.
            stmt.order_by(Picture.description.is_(None), Picture.id).limit(limit)
        ).all()
