"""Find operations that are past the undo limit."""

from datetime import datetime, timezone
from typing import TYPE_CHECKING

from pixlstash.services.operation_log_service import undo_expiry_boundary_in_session
from pixlstash.tasks.base_task_finder import BaseTaskFinder
from pixlstash.tasks.undo_expiry_task import UndoExpiryTask

if TYPE_CHECKING:
    from pixlstash.database import VaultDatabase

# How often to look. The limit is counted in days, so an hour late is on time.
_CHECK_INTERVAL_S: float = 3600.0


class UndoExpiryFinder(BaseTaskFinder):
    """Queue a drain whenever a step has passed the undo limit.

    Attributes:
        _db: The vault database whose operation log is checked.
    """

    def __init__(self, database: "VaultDatabase") -> None:
        """Initialise the finder.

        Args:
            database: The vault database whose operation log is checked.
        """
        super().__init__()
        self._db = database

    def finder_name(self) -> str:
        return "UndoExpiryFinder"

    def max_inflight_tasks(self) -> int:
        # One task drains the whole backlog; a second would only wait for it.
        return 1

    def find_task(self):
        if not self._due(_CHECK_INTERVAL_S):
            return None
        boundary = self._db.run_immediate_read_task(
            undo_expiry_boundary_in_session, datetime.now(timezone.utc)
        )
        return None if boundary is None else UndoExpiryTask(database=self._db)
