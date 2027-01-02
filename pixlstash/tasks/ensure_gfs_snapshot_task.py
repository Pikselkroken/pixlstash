"""One-shot task that takes a GFS snapshot of the given tier."""

from datetime import datetime, timezone
from typing import TYPE_CHECKING

from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import BaseTask, TaskPriority

if TYPE_CHECKING:
    from pixlstash.vault import Vault

logger = get_logger(__name__)

# Longest failure reason kept for the owner's warning, which is one sentence
# with room for about this much after the date.
_FAILURE_REASON_MAX = 60


def _short_reason(exc: Exception) -> str:
    """The error text the owner is shown for a failed snapshot.

    An ``OSError`` gives its bare OS text ("No space left on device"), not
    its message, which also names the file.
    """
    if isinstance(exc, OSError) and exc.strerror:
        reason = exc.strerror
    else:
        reason = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
    if len(reason) > _FAILURE_REASON_MAX:
        reason = reason[: _FAILURE_REASON_MAX - 1] + "…"
    return reason


class EnsureGfsSnapshotTask(BaseTask):
    """Create a DAILY / WEEKLY / MONTHLY snapshot for the current period.

    Created by ``EnsureGfsSnapshotFinder``, which decides the tier. Runs at
    LOW priority so it does not starve other background work.

    Attributes:
        _vault: The owning Vault, used to access SnapshotService.
        _kind: The snapshot tier to create (``DAILY`` / ``WEEKLY`` /
            ``MONTHLY``).
    """

    def __init__(self, vault: "Vault", kind: str = "DAILY") -> None:
        """Initialise the task.

        Args:
            vault: The owning Vault, used to access SnapshotService.
            kind: The snapshot tier to create.
        """
        super().__init__(task_type="EnsureGfsSnapshotTask")
        self._vault = vault
        self._kind = kind

    @property
    def priority(self) -> TaskPriority:
        return TaskPriority.LOW

    def _run_task(self):
        try:
            cp = self._vault.snapshot_service.create_snapshot(self._kind)
            self._vault.snapshot_service.last_automatic_failure = None
            logger.info(
                "EnsureGfsSnapshotTask: %s snapshot id=%d created", self._kind, cp.id
            )
            return {"snapshot_id": cp.id, "kind": self._kind}
        except Exception as exc:
            logger.error(
                "EnsureGfsSnapshotTask: failed to create %s snapshot: %s",
                self._kind,
                exc,
                exc_info=True,
            )
            self._vault.snapshot_service.last_automatic_failure = {
                "at": datetime.now(timezone.utc).isoformat(),
                "reason": _short_reason(exc),
            }
            raise
