"""Empty the recorded states of operations that are past the undo limit."""

from datetime import datetime, timezone
from typing import TYPE_CHECKING

from pixlstash.database import DBPriority
from pixlstash.pixl_logging import get_logger
from pixlstash.services.operation_log_service import (
    UNDO_LIMIT_DAYS,
    expire_undo_in_session,
)
from pixlstash.tasks.base_task import BaseTask, TaskPriority

if TYPE_CHECKING:
    from pixlstash.database import VaultDatabase

logger = get_logger(__name__)


class UndoExpiryTask(BaseTask):
    """Drain every operation past the undo limit, one short write at a time.

    Created by :class:`~pixlstash.tasks.undo_expiry_finder.UndoExpiryFinder`.
    LOW priority: an old step that stays undoable for another hour costs nobody
    anything. The first run on a library with years of history has the most to
    do, so each chunk is its own transaction and other writes get in between.
    """

    def __init__(self, database: "VaultDatabase") -> None:
        """Initialise the task.

        Args:
            database: The vault database whose operation log is drained.
        """
        super().__init__(task_type="UndoExpiryTask")
        self._db = database

    @property
    def priority(self) -> TaskPriority:
        return TaskPriority.LOW

    def _run_task(self):
        expired = 0
        while not self._cancel_event.is_set():
            chunk = self._db.run_task(
                expire_undo_in_session,
                datetime.now(timezone.utc),
                priority=DBPriority.LOW,
            )
            if not chunk:
                break
            expired += chunk
        if expired:
            logger.info(
                "UndoExpiryTask: %d operation(s) older than %d days can no longer "
                "be undone; their rows stay in the history",
                expired,
                UNDO_LIMIT_DAYS,
            )
        return {"expired": expired}
