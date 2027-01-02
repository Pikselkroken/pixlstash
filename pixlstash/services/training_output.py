"""Where trained LoRAs go: the model shelf's training-output folder (#4581).

One ``source`` folder on the shelf takes every run, trained on this computer
or rented; the oldest such row is the one used. It no longer comes from an
ai-toolkit checkout. With none chosen, the first run registers PixlStash's own
folder (:func:`own_folder`). Choosing another keeps the old one on the shelf as
an ordinary model folder, so its LoRAs stay listed.
"""

from __future__ import annotations

import os
import re

from pixlstash.pixl_logging import get_logger
from pixlstash.services.model_folder_scanner import SOURCE_FOLDER_KIND
from pixlstash.utils.reference_folder_validator import validate_reference_folder_path

logger = get_logger(__name__)

DEFAULT_DIRNAME = "trained-loras"

# Any non-empty string with no NUL or newline, fullmatched after realpath: the
# repository's CodeQL-recognised path-injection barrier (routes/filesystem.py).
_SAFE_RESOLVED_PATH_RE = re.compile(r"[^\x00\n]+")


def in_use(hub, path: str) -> bool:
    """Whether the shelf uses *path* as an ordinary folder runs cannot go to.

    A training folder is never scanned in place and never written into by
    downloads, so a folder that holds models or is marked as a destination
    cannot become one.
    """
    found = hub.fetchone(
        "SELECT 1 FROM model_folder WHERE path = ? AND kind = 'user' AND "
        "(is_default = 1 OR is_download_target = 1 OR EXISTS "
        "(SELECT 1 FROM model_file WHERE model_folder_id = model_folder.id))",
        (os.path.realpath(path),),
    )
    return found is not None


def own_folder(hub, config_dir: str) -> str:
    """PixlStash's own folder for trained LoRAs, beside the hub.

    Numbered when the shelf uses the first as an ordinary folder: runs went
    there before another was chosen, and its LoRAs stay listed in place.
    """
    first = os.path.join(config_dir, DEFAULT_DIRNAME)
    folder, number = first, 1
    while in_use(hub, folder):
        number += 1
        folder = f"{first}-{number}"
    return folder


def current(hub) -> dict | None:
    """The folder runs go to now (the oldest ``source`` row), or None."""
    row = hub.fetchone(
        "SELECT id, path FROM model_folder WHERE kind = ? ORDER BY id LIMIT 1",
        (SOURCE_FOLDER_KIND,),
    )
    return dict(row) if row is not None else None


def safe_folder_path(path: str) -> str:
    """*path* checked against the path rules and resolved, as a clean string.

    Who may name a host folder is the authz gate's (the route is local-owner
    only); this makes the string itself well-formed before any file call.

    Raises:
        ValueError: the path rules refuse it, or it is not a usable path.
    """
    refusal = validate_reference_folder_path(path)
    if refusal:
        raise ValueError(f"This folder can't be used on this computer: {refusal}.")
    matched = _SAFE_RESOLVED_PATH_RE.fullmatch(os.path.realpath(os.path.normpath(path)))
    if not matched:
        raise ValueError("That is not a usable folder path.")
    return matched.group(0)


def unusable_because(path: str) -> str | None:
    """Why runs cannot go to *path* on this computer, or None when they can."""
    try:
        # Checked and resolved before any file call (the CodeQL barrier).
        path = safe_folder_path(path)
    except ValueError as exc:
        return str(exc)
    if os.path.isdir(path):
        if not os.access(path, os.W_OK):
            return "PixlStash cannot write to this folder."
        return None
    if os.path.exists(path):
        return "This is a file, not a folder."
    parent = os.path.dirname(os.path.abspath(path))
    if os.path.isdir(parent) and os.access(parent, os.W_OK):
        return None  # made when the first run lands
    return "This folder does not exist on this computer."


#: In Docker a shelf folder needs its host path, which only Model folders asks.
DOCKER_PROBLEM = (
    "In Docker, add the folder in Settings › Model folders as an ai-toolkit "
    "output folder, with its host path."
)


def status(hub, config_dir: str, in_docker: bool = False) -> dict:
    """The setting as the Training pane shows it."""
    found = current(hub)
    default = own_folder(hub, config_dir)
    path = found["path"] if found else default
    problem = unusable_because(path)
    if found is None and in_docker:
        problem = DOCKER_PROBLEM
    return {
        "path": path,
        "chosen": found is not None,
        # Resolved: the shelf stores a folder through its symlinks.
        "is_default": os.path.realpath(path) == os.path.realpath(default),
        "default_path": default,
        "problem": problem,
    }


def demote_others(
    hub, keep_id: int, user_kind: tuple[str, str | None]
) -> list[tuple[int, str]]:
    """Make every other ``source`` folder an ordinary one; answer them.

    *user_kind* is ``(movable, owner)`` as a ``user`` folder is registered.
    """
    movable, owner = user_kind
    others = hub.fetchall(
        "SELECT id, path FROM model_folder WHERE kind = ? AND id != ?",
        (SOURCE_FOLDER_KIND, keep_id),
    )
    with hub.transaction() as conn:
        conn.execute(
            "UPDATE model_folder SET kind = 'user', movable = ?, owner = ?, "
            "delete_after_import = 0 WHERE kind = ? AND id != ?",
            (movable, owner, SOURCE_FOLDER_KIND, keep_id),
        )
    demoted = [(int(row["id"]), row["path"]) for row in others]
    if demoted:
        logger.info(
            "Trained LoRAs no longer go to %s; it stays on the shelf.",
            [path for _, path in demoted],
        )
    return demoted
