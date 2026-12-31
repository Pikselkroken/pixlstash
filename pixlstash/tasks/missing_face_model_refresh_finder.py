"""Finder that selects pictures whose faces were produced by a different pack.

When ``insightface_model_pack`` changes, existing :class:`Face` rows still carry
embeddings from the previous pack. This finder selects pictures that have at
least one face whose ``model_pack`` differs from the currently configured pack
and schedules a :class:`FaceModelRefreshTask` to refresh those embeddings IN
PLACE (preserving ``character_id``).

It declares ``depends_on=[FACE_EXTRACTION]`` so the refresh sweep yields to
initial face extraction: brand-new pictures (which have no faces yet) are always
processed first and never starved by a refresh.
"""

import time
from typing import Callable

from sqlalchemy import func, literal_column, union_all
from sqlmodel import Session, select
from sqlalchemy.orm import selectinload

from pixlstash.db_models import Picture
from pixlstash.db_models.face import Face
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.service.scope_table import without_ids
from pixlstash.utils.vram_utils import is_vram_oom

from .base_task import TaskCancelledError
from .base_task_finder import BaseTaskFinder
from .face_model_refresh_task import FaceModelRefreshTask
from .task_type import TaskType
from .missing_face_extraction_finder import (
    FACE_EXTRACTION_BATCH_LIMIT,
    RETRY_AFTER_FAILURE_S,
    face_model_watch,
)

logger = get_logger(__name__)


class MissingFaceModelRefreshFinder(BaseTaskFinder):
    """Find pictures with stale-pack faces and create a refresh task."""

    def __init__(self, database, engine_getter: Callable):
        super().__init__()
        self._db = database
        self._engine_getter = engine_getter
        self._paused_until = 0.0
        self._model_files = face_model_watch(engine_getter)

    def finder_name(self) -> str:
        return "MissingFaceModelRefreshFinder"

    def max_inflight_tasks(self) -> int:
        return 1

    def depends_on(self) -> "list[TaskType]":
        # Yield to initial face extraction so new pictures are never starved by a
        # pack-refresh sweep.
        return [TaskType.FACE_EXTRACTION]

    def find_task(self):
        engine = self._engine_getter()
        if engine is None:
            return None
        if time.monotonic() < self._paused_until and not self._model_files.changed():
            return None

        current_pack = getattr(engine, "insightface_model_pack", None)
        if not current_pack:
            return None

        suppressed_ids = self._db.unprocessable_images.active_suppressed_ids()
        pictures = self._db.run_immediate_read_task(
            lambda session: self._fetch_stale_pack_pictures(
                session, current_pack, suppressed_ids
            )
        )
        if not pictures:
            return None

        selected = self._filter_and_claim(pictures, FACE_EXTRACTION_BATCH_LIMIT)
        if not selected:
            return None

        return FaceModelRefreshTask(
            database=self._db,
            engine=engine,
            pictures=selected,
        )

    def on_task_complete(self, task, error) -> None:
        # The same rule as face extraction: a failure means the face model did
        # not load, so pause rather than hand the batch out again each sweep.
        if (
            error is not None
            and not isinstance(error, TaskCancelledError)
            and not is_vram_oom(error)
        ):
            self._model_files.note_failure()
            self._paused_until = time.monotonic() + RETRY_AFTER_FAILURE_S
            logger.warning(
                "Face model refresh failed (%s); pausing it for %d s.",
                error,
                RETRY_AFTER_FAILURE_S,
            )
        super().on_task_complete(task, error)

    @staticmethod
    def stale_pack_filter(current_pack: str) -> tuple:
        """The pictures owing a refresh to *current_pack*, as WHERE terms; the
        Tasks row counts the same ones."""
        # A picture is stale if any of its faces *carries an embedding* produced by
        # a different pack (or has no recorded pack - defensive; the 0053 migration
        # backfills pre-existing rows to buffalo_l so NULL should not normally
        # occur on embedded rows). The ``features IS NOT NULL`` guard is essential:
        # a manually-drawn face (a human bbox with no embedding) legitimately has
        # ``model_pack IS NULL`` because there is no embedding to attribute to a
        # pack. Without this guard the refresh sweep would select the picture and
        # FaceModelRefreshTask would re-detect and delete the manual annotation as
        # "no longer detected" - the box vanishes silently after being drawn.
        # The expression ``ix_face_model_pack`` is on; no recorded pack sorts first.
        # One SELECT per range of it: asked for with ``!=`` or in one OR, SQLite
        # steps over every face of the current pack as well.
        stored_pack = func.coalesce(Face.model_pack, literal_column("''"))
        stale_faces = union_all(
            *(
                select(Face.picture_id).where(Face.features.is_not(None), other_pack)
                for other_pack in (
                    stored_pack < current_pack,
                    stored_pack > current_pack,
                )
            )
        )
        return (Picture.id.in_(stale_faces),)

    @staticmethod
    def _fetch_stale_pack_pictures(
        session: Session, current_pack: str, suppressed_ids: set[int] | None = None
    ):
        stmt = select(Picture).where(
            *MissingFaceModelRefreshFinder.stale_pack_filter(current_pack)
        )
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        return session.exec(
            stmt.options(selectinload(Picture.faces))
            .order_by(Picture.id)
            .limit(FACE_EXTRACTION_BATCH_LIMIT)
        ).all()
