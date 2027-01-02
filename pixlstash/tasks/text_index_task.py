"""Bring the text index of the library up to date, or take it away."""

from typing import TYPE_CHECKING

from sqlalchemy.exc import DatabaseError, OperationalError

from pixlstash.database import DBPriority
from pixlstash.pixl_logging import get_logger
from pixlstash.search import text_index
from pixlstash.tasks.base_task import BaseTask, TaskPriority

if TYPE_CHECKING:
    from pixlstash.vault import Vault

logger = get_logger(__name__)


class TextIndexTask(BaseTask):
    """Write the words of changed pictures to the text index, a batch at a time.

    Every batch is a transaction of its own behind all other writes, so nothing
    waits for more than one, and a stopped task loses only the batch at hand.
    """

    def __init__(self, vault: "Vault", *, wanted: bool, check: bool = False) -> None:
        """Initialise the task.

        Args:
            vault: The owning Vault.
            wanted: Whether the index is to be there. If not, it is dropped.
            check: Look for damage first, and start again if there is any.
        """
        super().__init__(
            task_type="TextIndexTask", params={"wanted": wanted, "check": check}
        )
        self._vault = vault

    @property
    def priority(self) -> TaskPriority:
        return TaskPriority.LOW

    def _run_task(self):
        if not self.params["wanted"]:
            self._write(text_index.drop)
            logger.info("The text index is switched off and was removed")
            return {"batches": 0}
        if self.params["check"] and not self._write(text_index.is_sound):
            self._write(text_index.drop)
        batches = 1
        try:
            while self._write(text_index.update) and not self._cancel_event.is_set():
                batches += 1
        except DatabaseError as exc:
            # Not the whole error: it quotes the texts. The finder starts again.
            logger.warning("The text index could not be written: %s", exc.orig)
            # A lock or a full disk is no damage.
            if not isinstance(exc, OperationalError):
                self._write(text_index.drop)
        logger.debug("Text index: %d batches written", batches)
        return {"batches": batches}

    def _write(self, step):
        return self._vault.db.run_task(step, priority=DBPriority.LOW)
