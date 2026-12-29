"""Find out whether the text index is behind the library."""

from typing import TYPE_CHECKING

from pixlstash.pixl_logging import get_logger
from pixlstash.search import text_index
from pixlstash.search.settings import search_settings
from pixlstash.tasks.base_task_finder import BaseTaskFinder
from pixlstash.tasks.text_index_task import TextIndexTask

if TYPE_CHECKING:
    from pixlstash.vault import Vault

logger = get_logger(__name__)

# A search reads the pictures that changed since, so being behind costs time
# and never a result. Tagging changes pictures all the time.
_CHECK_INTERVAL_S: float = 15.0


class TextIndexFinder(BaseTaskFinder):
    """Queue a task when the index is behind, missing, or no longer wanted.

    Attributes:
        _vault: The owning Vault.
        _checked: Whether a task of this run has looked for damage.
        _warned: Whether the log says that no index can be kept.
    """

    def __init__(self, vault: "Vault") -> None:
        """Initialise the finder.

        Args:
            vault: The owning Vault, used to reach the database and build tasks.
        """
        super().__init__()
        self._vault = vault
        self._checked = False
        self._warned = False

    def finder_name(self) -> str:
        return "TextIndexFinder"

    def find_task(self):
        if not self._due(_CHECK_INTERVAL_S):
            return None
        read = self._vault.db.run_immediate_read_task
        if not search_settings().keeps_text_index:
            exists = read(text_index.exists)
            return TextIndexTask(self._vault, wanted=False) if exists else None
        if not read(text_index.possible):
            if not self._warned:
                logger.warning(
                    "A text index is asked for and cannot be kept: this SQLite has"
                    " no FTS5, or the library does not record its changes"
                )
            self._warned = True
            return None
        check = not self._checked and read(text_index.exists)
        if not check and read(text_index.up_to_date):
            return None
        self._checked = True
        return TextIndexTask(self._vault, wanted=True, check=check)
