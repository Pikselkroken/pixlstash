"""Undo for a picked reference cluster (``services/face_clusters.py``).

The pick changes a set's members, which the operation log records per picture,
and the person's link and picked rows, which are no picture facet. This module
records those as a second operation in the same batch and restores them. It is
apart from ``face_clusters`` because the operation log's imports lead there.
"""

from __future__ import annotations

import json

from sqlmodel import Session, delete, select

from pixlstash.db_models import Character, CharacterReferenceMember, Picture
from pixlstash.db_models.operation import TARGET_CHARACTER
from pixlstash.pixl_logging import get_logger
from pixlstash.services import face_clusters, operation_log_service

logger = get_logger(__name__)

OP_TYPE_REFERENCE = "characters.reference"


def _reference_state(session: Session, character: Character) -> dict:
    """The person's link and picked rows, as an undo step keeps them."""
    session.flush()
    rows = session.exec(
        select(CharacterReferenceMember.picture_id, CharacterReferenceMember.is_centre)
        .where(CharacterReferenceMember.character_id == character.id)
        .order_by(CharacterReferenceMember.picture_id)
    ).all()
    return {
        "character_id": character.id,
        "set_id": character.reference_set_link_id,
        "picture_ids": [pid for pid, _ in rows],
        "centre": next((pid for pid, is_centre in rows if is_centre), None),
    }


def restore_reference_in_session(
    session: Session, operations: list, direction: str
) -> None:
    """Post-restore hook for :data:`OP_TYPE_REFERENCE`: write the link and the
    picked rows back. The set's members are the picture operation's of the same
    batch. A reference changed since the pick is kept. Does not commit.
    """
    undo = direction == operation_log_service.RESTORE_UNDO
    for operation in sorted(operations, key=lambda op: op.id or 0, reverse=undo):
        before, after = (
            json.loads(operation.before_state),
            json.loads(operation.after_state),
        )
        wanted, expected = (before, after) if undo else (after, before)
        character_id = wanted["character_id"]
        character = session.get(Character, character_id)
        if character is None or character.reference_set_link_id != expected["set_id"]:
            logger.warning(
                "Operation %s: the reference of character %s is left as it is; "
                "the person is gone or got another reference since",
                operation.id,
                character_id,
            )
            continue
        character.reference_set_link_id = wanted["set_id"]
        session.add(character)
        session.exec(
            delete(CharacterReferenceMember).where(
                CharacterReferenceMember.character_id == character_id
            )
        )
        for pid in wanted["picture_ids"]:
            # A picture purged since the pick stays out.
            if session.get(Picture, pid) is not None:
                session.add(
                    CharacterReferenceMember(
                        character_id=character_id,
                        picture_id=pid,
                        is_centre=pid == wanted["centre"],
                    )
                )
        session.flush()


operation_log_service.register_post_restore_hook(
    OP_TYPE_REFERENCE, restore_reference_in_session
)


def pick_cluster_in_session(
    session: Session,
    character_id: int,
    picture_ids: list[int],
    centre: int | None,
    undo_step: dict,
) -> tuple[list[int], int | None] | face_clusters.NotThePersonsFace | None:
    """:func:`face_clusters.pick_cluster_in_session`, with its link and rows
    recorded for undo. Same answers and errors; commits nothing.

    *undo_step* is the ``summary`` and ``request_context`` of the recorded task
    this runs in. Sharing its ``batch_id`` makes the two operations one step.
    """
    character = session.get(Character, character_id)
    if character is None:
        return None
    before = _reference_state(session, character)
    result = face_clusters.pick_cluster_in_session(
        session, character_id, picture_ids, centre
    )
    after = _reference_state(session, character)
    if after != before:
        operation_log_service.record_payload_operation_in_session(
            session,
            op_type=OP_TYPE_REFERENCE,
            target_type=TARGET_CHARACTER,
            before=before,
            after=after,
            **undo_step,
        )
    return result
