"""When pictures last changed, for the sidebar's Recently changed order.

A change is an import or an edit somebody made: tags, caption, rating, people,
sets, projects, stacks, a rotate, the Scrapheap, or the undo of one. It is read
from what is already recorded, the operation log and the human label ledger (tag
reviews write only the latter), so nothing is stored or cached for it. What
PixlStash does by itself, such as tagging and captioning, is not a change.
"""

import json
import os
from typing import Optional

from sqlalchemy import func
from sqlmodel import Session, select

from pixlstash.db_models import (
    Face,
    Operation,
    Picture,
    PictureSetMember,
    TagPrediction,
)
from pixlstash.db_models.operation import TARGET_PICTURE
from pixlstash.services.layout_move_service import OP_LAYOUT_MOVE, filed_folders


def _unix(column):
    """A stored UTC datetime as Unix seconds, computed by SQLite."""
    return (func.julianday(column) - 2440587.5) * 86400


def _keep_newest(newest: dict, key, when: Optional[float]) -> None:
    if when is not None and when > newest.get(key, 0):
        newest[key] = when


def picture_changes(session: Session) -> dict[int, float]:
    """Unix seconds of each picture's last change, by picture id."""
    when = _unix(func.coalesce(Operation.undone_at, Operation.created_at))
    newest: dict[int, float] = {}
    # Oldest first, so the last write for a picture is its newest. A layout move
    # is PixlStash refiling: one migration would date the whole library.
    for target_ids, changed in session.exec(
        select(Operation.target_ids, when)
        .where(
            Operation.target_type == TARGET_PICTURE,
            Operation.op_type != OP_LAYOUT_MOVE,
        )
        .order_by(when)
    ):
        newest.update(dict.fromkeys(json.loads(target_ids), changed))
    for picture_id, changed in session.exec(
        select(TagPrediction.picture_id, func.max(_unix(TagPrediction.labeled_at)))
        .where(TagPrediction.label_source == "human")
        .group_by(TagPrediction.picture_id)
    ):
        _keep_newest(newest, picture_id, changed)
    for picture_id, changed in session.exec(
        select(Picture.id, _unix(Picture.imported_at))
    ):
        _keep_newest(newest, picture_id, changed)
    return newest


def entity_changes(session: Session) -> dict[str, dict[int, float]]:
    """The last change to a picture of each person and each set, by their ids."""
    changes = picture_changes(session)
    people: dict[int, float] = {}
    for character_id, picture_id in session.exec(
        select(Face.character_id, Face.picture_id).where(Face.character_id.is_not(None))
    ):
        _keep_newest(people, character_id, changes.get(picture_id))
    sets: dict[int, float] = {}
    for set_id, picture_id in session.exec(
        select(PictureSetMember.set_id, PictureSetMember.picture_id)
    ):
        _keep_newest(sets, set_id, changes.get(picture_id))
    return {"characters": people, "sets": sets}


def folder_changes(session: Session, image_root: str) -> dict[str, float]:
    """The last change to a picture in each folder of the Folders tree or below.

    Keyed by the ``path`` ``library_folder_tree`` gives. A picture in the
    Scrapheap counts: sending it there was a change to its folder.
    """
    changes = picture_changes(session)
    newest: dict[str, float] = {}
    for picture_id, path in filed_folders(
        session, os.path.abspath(image_root), with_deleted=True
    ):
        _keep_newest(newest, path, changes.get(picture_id))
    for path, when in list(newest.items()):
        while "/" in path:
            path = path.rpartition("/")[0]
            _keep_newest(newest, path, when)
    return newest


def library_changes(vault) -> dict[str, dict[int, float]]:
    """:func:`entity_changes` for the open library."""
    return vault.db.run_immediate_read_task(entity_changes)


def library_folder_changes(vault) -> dict[str, float]:
    """:func:`folder_changes` for the open library."""
    return vault.db.run_immediate_read_task(folder_changes, vault.image_root)
