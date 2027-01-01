"""What a permanent delete still has to remove from disk, kept until it is done.

A delete forever commits the removal of its rows first and removes the files
after that. When PixlStash stops in between, nothing names those files any more:
their rows are gone, and the ``deleted_file_log`` keeps only hashes of their
paths and already says they were destroyed. So the paths are written down before
the commit, and the next start finishes the job from them
(:func:`pixlstash.services.scrapheap_service.finish_interrupted_purges`).

The journal is a file below the library's ``tmp`` folder and not a table: scans,
snapshots and backups leave ``tmp`` out, so the paths of deleted pictures do not
live on in a copy of the library.
"""

import json
import os
from typing import Optional
from uuid import uuid4

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.atomic_write import write_json_atomic

logger = get_logger(__name__)

# ``(picture_id, stored path, was_reference_protected, pixel_sha)``, as in
# ``ScrapheapPurgePlan.removal_targets``.
RemovalTarget = tuple[Optional[int], str, bool, Optional[str]]


def _folder(image_root: str) -> str:
    return os.path.join(image_root, "tmp", "purges")


def write(image_root: str, targets: list[RemovalTarget]) -> Optional[str]:
    """Write down what a purge is about to remove.

    Args:
        image_root: The library folder.
        targets: The files the purge will remove.

    Returns:
        The path of the journal, for :func:`forget`. ``None`` when there is
        nothing to remove, or when it could not be written: a full disk is a
        reason to empty the Scrapheap, so that must not stop the delete.
    """
    if not targets:
        return None
    path = os.path.join(_folder(image_root), f"{uuid4().hex}.json")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json_atomic(path, targets, indent=None)
    except OSError as exc:
        logger.warning(
            "Delete-forever: could not write down the %d file(s) to remove in %s "
            "(%s). The delete goes on, but if PixlStash stops before it is done, "
            "the files that are left stay on disk.",
            len(targets),
            path,
            exc,
        )
        return None
    return path


def leftovers(image_root: str) -> list[str]:
    """The journals in this library of purges that were not finished."""
    folder = _folder(image_root)
    try:
        return sorted(entry.path for entry in os.scandir(folder) if entry.is_file())
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning(
            "Could not look for unfinished permanent deletes in %s: %s", folder, exc
        )
        return []


def read(path: str) -> list[RemovalTarget]:
    """The files named in the journal at ``path``.

    Empty when it is not complete. The purge then stopped while it wrote the
    journal, before it deleted anything.

    Raises:
        OSError: If the journal cannot be read now.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            return [
                (int(picture_id), str(stored), bool(protected), pixel_sha)
                for picture_id, stored, protected, pixel_sha in json.load(handle)
            ]
    except (TypeError, ValueError) as exc:
        logger.warning(
            "The journal of a permanent delete at %s is not complete (%s), so "
            "that delete had not started; nothing is removed for it.",
            path,
            exc,
        )
        return []


def forget(path: Optional[str]) -> None:
    """Remove the journal at ``path``: its files are dealt with."""
    if path is None:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        logger.debug("The journal of a permanent delete at %s is already gone", path)
    except OSError as exc:
        logger.warning(
            "Could not remove the journal of a finished permanent delete at %s "
            "(%s). The next start looks at it again and removes it then.",
            path,
            exc,
        )
