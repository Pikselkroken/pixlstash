"""Whether a model's files changed since it failed to load."""

import os
import time
from collections.abc import Callable

from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)

# How long the files must stay the same before the model is tried again, so a
# half-copied model is not.
SETTLE_S = 10.0


def _listing(path: str) -> tuple:
    """*path* and, sorted, the name, size and time of each file in it or of it."""
    try:
        if os.path.isdir(path):
            with os.scandir(path) as entries:
                files = [(entry.name, entry.stat()) for entry in entries]
        else:
            files = [("", os.stat(path))]
    except FileNotFoundError:
        files = []
    except OSError as exc:
        logger.warning(
            "Could not look at the model files in %s (%s); a model that failed "
            "to load from there waits out its pause.",
            path,
            exc,
        )
        files = []
    return path, tuple(
        sorted((name, stat.st_size, stat.st_mtime_ns) for name, stat in files)
    )


class ModelFileWatch:
    """Tells a finder that paused on a failed load when to try the model early.

    Nothing reports that a face model arrived: a face task downloads it itself,
    the user may copy it in by hand, and its folder can be moved.
    """

    def __init__(self, model_path: Callable[[], str]):
        """
        Args:
            model_path: The model's file or folder, asked again on each look.
        """
        self._model_path = model_path
        self._failed_on: tuple | None = None
        self._seen: tuple | None = None
        self._seen_at = 0.0

    def note_failure(self) -> None:
        """Remember the files the model just failed to load from."""
        self._failed_on = self._seen = _listing(self._model_path())

    def changed(self) -> bool:
        """Whether the files differ from the ones it failed on, and are settled."""
        now = time.monotonic()
        files = _listing(self._model_path())
        if files != self._seen:
            self._seen, self._seen_at = files, now
        return files != self._failed_on and now - self._seen_at >= SETTLE_S
