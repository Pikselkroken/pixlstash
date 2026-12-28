"""Adding pictures to a picture set, the one way every caller does it.

``POST /picture_sets/{id}/members`` and a person's reference cluster (which
also fills their reference set) both add through :func:`add_members`, so a
locked set refuses, stacks come in whole, a smart set keeps the owner's
additions, and the set's projects follow, whichever asked.
"""

from __future__ import annotations

from sqlmodel import Session, select

from pixlstash.db_models import Picture, PictureSet, PictureSetMember
from pixlstash.services.project_membership_service import (
    picture_set_project_ids,
    reconcile_entity_projects_change,
)
from pixlstash.services.set_lock_service import enforce_set_not_locked
from pixlstash.services.smart_sets import claim_rows_in_session, record_hand_edit
from pixlstash.services.stack_membership import expand_picture_ids_to_stacks


def add_members(
    session: Session, set_id: int, picture_ids: list[int], set_name: list[str]
) -> int | None:
    """Add *picture_ids* to the set; answer how many were new, None for no set.

    *set_name* receives the set's name, for the change's undo line.

    Raises:
        HTTPException: 423 for a locked set (``enforce_set_not_locked``).
    """
    picture_set = session.get(PictureSet, set_id)
    if not picture_set:
        return None
    set_name.append(picture_set.name)
    # Membership of a locked set is frozen - no additions until unlocked.
    enforce_set_not_locked(session, picture_set, "add pictures to a locked set")
    # Sets are atomic for stacks: pull in every member of any stack.
    picture_ids = expand_picture_ids_to_stacks(session, picture_ids)
    existing = set(
        session.exec(
            select(PictureSetMember.picture_id).where(PictureSetMember.set_id == set_id)
        ).all()
    )
    added = 0
    added_ids: list[int] = []
    for pic_id in picture_ids:
        if pic_id in existing:
            continue
        pic = session.get(Picture, pic_id)
        if not pic or pic.deleted:
            continue
        session.add(PictureSetMember(set_id=set_id, picture_id=pic_id))
        added_ids.append(pic_id)
        existing.add(pic_id)
        added += 1
    # A smart set keeps the owner's adds over its filter (#2148),
    # also of pictures its filter had already put in.
    record_hand_edit(picture_set, added=added_ids)
    claim_rows_in_session(session, picture_set, picture_ids)
    session.add(picture_set)
    # Issue #125: propagate to every project the set belongs to, not just
    # the primary FK.
    reconcile_entity_projects_change(
        session,
        picture_ids=added_ids,
        ensure_project_ids=picture_set_project_ids(session, set_id),
        remove_project_ids=[],
    )
    session.flush()
    return added
