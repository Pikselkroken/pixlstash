"""Replacing a picture set's members, the one way every caller does it.

``PUT /picture_sets/{id}/members`` and a person's picked face cluster (kept as
a set under the person, ``services/face_clusters.py``) both replace through
:func:`replace_members`, so a locked set refuses, stacks stay whole, a smart
set keeps the owner's edits, and the set's projects follow, whichever asked.
"""

from __future__ import annotations

from fastapi import HTTPException
from sqlmodel import Session, select

from pixlstash.db_models import Picture, PictureSet, PictureSetMember
from pixlstash.services.project_membership_service import (
    picture_set_project_ids,
    reconcile_entity_projects_change,
)
from pixlstash.services.set_lock_service import enforce_set_not_locked
from pixlstash.services.smart_sets import record_hand_edit
from pixlstash.services.stack_membership import expand_picture_ids_to_stacks
from pixlstash.utils.service.scope_table import scope_id_subquery


def live_picture_ids(session: Session, picture_ids: list[int]) -> set[int]:
    """The ids in *picture_ids* of pictures that exist and are not in the
    Scrapheap, in one read whatever the list's length."""
    return set(
        session.exec(
            select(Picture.id).where(
                Picture.id.in_(scope_id_subquery(session, picture_ids)),
                Picture.deleted.is_(False),
            )
        ).all()
    )


def replace_members(
    session: Session, set_id: int, picture_ids: list[int], allow_empty: bool = False
) -> dict | None:
    """Make *picture_ids* the set's whole membership; None for no such set.

    Answers ``{"members", "removed"}``.

    Raises:
        HTTPException: 423 for a locked set; 400 for a replacement that would
            empty a set that has members, unless *allow_empty*.
    """
    picture_set = session.get(PictureSet, set_id)
    if not picture_set:
        return None
    # Membership of a locked set is frozen - no replacement until unlocked.
    enforce_set_not_locked(session, picture_set, "replace the members of a locked set")
    # Sets are atomic for stacks: keep every member of any stack together.
    picture_ids = expand_picture_ids_to_stacks(session, picture_ids)
    live = live_picture_ids(session, picture_ids)
    member_ids = [pic_id for pic_id in dict.fromkeys(picture_ids) if pic_id in live]
    existing_members = session.exec(
        select(PictureSetMember).where(PictureSetMember.set_id == set_id)
    ).all()
    # Issue #1580: an empty replacement silently wiped a live set. Refuse
    # before touching anything unless the caller asked for it by name.
    if not member_ids and existing_members and not allow_empty:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Refusing to remove all {len(existing_members)} member(s): "
                "PUT replaces the whole set and no valid picture id was "
                "given. Pass allow_empty=true to empty the set, or use "
                "DELETE /picture_sets/{id}/members/{picture_id} to remove "
                "single pictures."
            ),
        )
    # A smart set's rule rows that stay keep their flag (#2148): a
    # replace that keeps a picture does not make it the owner's.
    rule_rows = {m.picture_id for m in existing_members if m.smart_auto}
    for m in existing_members:
        session.delete(m)
    for pic_id in member_ids:
        session.add(
            PictureSetMember(
                set_id=set_id,
                picture_id=pic_id,
                smart_auto=pic_id in rule_rows,
            )
        )
    old_ids = {m.picture_id for m in existing_members}
    removed = len(old_ids - set(member_ids))
    # A smart set keeps the owner's edits over its filter (#2148).
    record_hand_edit(
        picture_set,
        added=set(member_ids) - old_ids,
        removed=old_ids - set(member_ids),
    )
    session.add(picture_set)
    # Issue #125: propagate to every project the set belongs to, not just
    # the primary FK.
    reconcile_entity_projects_change(
        session,
        picture_ids=member_ids,
        ensure_project_ids=picture_set_project_ids(session, set_id),
        remove_project_ids=[],
    )
    session.flush()
    return {"members": len(member_ids), "removed": removed}
