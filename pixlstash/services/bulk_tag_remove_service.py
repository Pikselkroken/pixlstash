"""Remove or add one tag over a selection of any size, and count a selection's tags.

The tag panel's × on a chip used to fan out one request per picture and only
reached the first 100 pictures it had read (#3323). These helpers do the same
gesture in one statement set: every selected picture that carries the tag loses
it, and a human NEG is recorded for each, so a later re-tag does not bring the
tag back. That NEG is recorded unconditionally, as the panel's remove-then-reject
pair always did (see ``reject_tag_prediction_in_session``).

No helper here commits: the route runs the removal inside
``operation_log_service.run_recorded_metadata_task``, which owns the transaction.
"""

from collections import Counter
from typing import Iterable

from sqlalchemy import func
from sqlmodel import Session, delete, select, update

from pixlstash.db_models import (
    TAG_SENTINEL_ESCAPE_CHAR,
    TAG_SENTINEL_LIKE_PATTERN,
    TAG_SOURCE_HUMAN,
    Picture,
    Tag,
)
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.pixl_logging import get_logger
from pixlstash.services.set_lock_service import locked_picture_ids
from pixlstash.utils.service.label_ledger import (
    NEG,
    POS,
    is_anomaly_label,
    record_human_labels,
)
from pixlstash.utils.service.scope_table import scope_id_subquery
from pixlstash.utils.service.smart_score_invalidation import (
    invalidate_on_anomaly_change,
)
from pixlstash.utils.service.tag_prediction_utils import (
    PENALISED_TAG_SET,
    recompute_anomaly_tag_uncertainty,
)

logger = get_logger(__name__)


def pictures_carrying(
    session: Session, picture_ids: Iterable[int], tag: str
) -> list[int]:
    """The ids among *picture_ids* that carry *tag*, locked ones included."""
    scope = scope_id_subquery(session, picture_ids, name="_pixlstash_bulk_tag_ids")
    return sorted(
        {
            int(pid)
            for pid in session.exec(
                select(Tag.picture_id).where(Tag.picture_id.in_(scope), Tag.tag == tag)
            ).all()
        }
    )


def remove_tag_in_session(
    session: Session,
    picture_ids: Iterable[int],
    tag: str,
    *,
    registry=None,
    origin_client_id: str | None = None,
) -> tuple[list[int], list[int]]:
    """Remove *tag* from every picture in *picture_ids* that carries it. No commit.

    Pictures a locked set freezes are left alone and reported. Each picture that
    loses the tag gets a human NEG for it.

    Args:
        session: Active DB session; the caller commits.
        picture_ids: The selection. Pictures without the tag are not touched.
        tag: The exact tag value to remove.
        registry: The vault's interactive rescore registry, for an
            interactive edit (see ``invalidate_on_anomaly_change``).
        origin_client_id: The originating tab's ``X-Client-Id``.

    Returns:
        ``(touched, skipped_locked)``: the ids that lost the tag, and the ids
        that carry it but sit in a locked set, both sorted.
    """
    carrying = pictures_carrying(session, picture_ids, tag)
    if not carrying:
        return [], []
    locked = locked_picture_ids(session, carrying)
    if locked:
        logger.info(
            "Bulk tag remove '%s': skipping %d locked picture(s)", tag, len(locked)
        )
    touched = [pid for pid in carrying if pid not in locked]
    if not touched:
        return [], sorted(locked)

    # One snapshot/compare over the whole selection, so stale cached smart
    # scores are cleared in one bulk UPDATE rather than one write per picture.
    with invalidate_on_anomaly_change(
        session,
        touched,
        context="bulk tag remove",
        registry=registry,
        origin_client_id=origin_client_id,
    ):
        # The NEG goes in before the delete, so the reviewed negative outlives
        # the Tag row it is about.
        record_human_labels(session, [(pid, tag) for pid in touched], NEG)
        scope = scope_id_subquery(session, touched, name="_pixlstash_bulk_tag_ids")
        session.exec(delete(Tag).where(Tag.picture_id.in_(scope), Tag.tag == tag))
        session.exec(
            update(Picture).where(Picture.id.in_(scope)).values(metadata_hash=None)
        )
        session.flush()
        # The uncertainty reads only penalised tags, so any other tag leaves it
        # as it was and the per-picture recompute can be skipped.
        if tag.strip().lower() in PENALISED_TAG_SET:
            for pid in touched:
                recompute_anomaly_tag_uncertainty(session, pid)
    logger.info("Bulk tag remove '%s': removed from %d picture(s)", tag, len(touched))
    return touched, sorted(locked)


def pictures_lacking(
    session: Session, picture_ids: Iterable[int], tag: str
) -> list[int]:
    """The ids among *picture_ids* of pictures that exist and lack *tag*, locked ones included."""
    scope = scope_id_subquery(session, picture_ids, name="_pixlstash_bulk_tag_ids")
    carrying = select(Tag.picture_id).where(Tag.picture_id.in_(scope), Tag.tag == tag)
    return sorted(
        int(pid)
        for pid in session.exec(
            select(Picture.id).where(Picture.id.in_(scope), Picture.id.not_in(carrying))
        ).all()
    )


def _not_the_persons(
    session: Session, picture_ids: Iterable[int], tag: str
) -> list[int]:
    """The unlocked pictures whose *tag* the tagger gave, or whose origin is unknown."""
    scope = scope_id_subquery(session, picture_ids, name="_pixlstash_bulk_tag_ids")
    carrying = session.exec(
        select(Tag.picture_id).where(
            Tag.picture_id.in_(scope),
            Tag.tag == tag,
            Tag.source.is_(None) | (Tag.source != TAG_SOURCE_HUMAN),
        )
    ).all()
    return sorted(
        {int(pid) for pid in carrying} - locked_picture_ids(session, carrying)
    )


def pictures_an_add_changes(
    session: Session, picture_ids: Iterable[int], tag: str
) -> list[int]:
    """The ids one undo step of adding *tag* covers.

    The pictures that lack the tag, and the ones where it stops being the
    tagger's. None when no picture gains the tag (each has it already, or sits
    in a locked set): nothing a person can see changes then, so there is no
    step to undo.
    """
    lacking = pictures_lacking(session, picture_ids, tag)
    if not set(lacking) - locked_picture_ids(session, lacking):
        return []
    return sorted({*lacking, *_not_the_persons(session, picture_ids, tag)})


def claim_tag_in_session(
    session: Session, picture_ids: Iterable[int], tag: str
) -> None:
    """Make *tag* the person's wherever the tagger gave it. No commit.

    Someone who adds a tag wants the picture to keep it. A retag removes the
    tagger's own tags, so the row must say a person added it, as confirming a
    prediction does. Pictures a locked set freezes are left alone.
    """
    claimed = _not_the_persons(session, picture_ids, tag)
    if not claimed:
        return
    scope = scope_id_subquery(session, claimed, name="_pixlstash_bulk_tag_ids")
    session.exec(
        update(Tag)
        .where(Tag.picture_id.in_(scope), Tag.tag == tag)
        .values(source=TAG_SOURCE_HUMAN)
    )


def add_tag_in_session(
    session: Session,
    picture_ids: Iterable[int],
    tag: str,
    *,
    registry=None,
    origin_client_id: str | None = None,
) -> tuple[list[int], list[int]]:
    """Add *tag* to every picture in *picture_ids* that lacks it. No commit.

    The single-picture add's steps, over the whole selection: each picture that
    gains the tag loses its pending-retag sentinel, and gets a human POS when the
    tag is in the tagger's label space (``record_human_label_if_relevant``).
    Pictures a locked set freezes are left alone and reported.

    Where the tagger gave the tag already, it becomes the person's
    (``claim_tag_in_session``), so a retag keeps it on the whole selection.

    Args:
        session: Active DB session; the caller commits.
        picture_ids: The selection. Ids with no picture are not touched.
        tag: The exact tag value to add.
        registry: The vault's interactive rescore registry, for an
            interactive edit (see ``invalidate_on_anomaly_change``).
        origin_client_id: The originating tab's ``X-Client-Id``.

    Returns:
        ``(touched, skipped_locked)``: the ids that gained the tag, and the ids
        that lack it but sit in a locked set, both sorted.
    """
    claim_tag_in_session(session, picture_ids, tag)
    lacking = pictures_lacking(session, picture_ids, tag)
    if not lacking:
        return [], []
    locked = locked_picture_ids(session, lacking)
    if locked:
        logger.info(
            "Bulk tag add '%s': skipping %d locked picture(s)", tag, len(locked)
        )
    touched = [pid for pid in lacking if pid not in locked]
    if not touched:
        return [], sorted(locked)

    with invalidate_on_anomaly_change(
        session,
        touched,
        context="bulk tag add",
        registry=registry,
        origin_client_id=origin_client_id,
    ):
        scope = scope_id_subquery(session, touched, name="_pixlstash_bulk_tag_ids")
        session.exec(
            delete(Tag).where(
                Tag.picture_id.in_(scope),
                Tag.tag.like(
                    TAG_SENTINEL_LIKE_PATTERN, escape=TAG_SENTINEL_ESCAPE_CHAR
                ),
            )
        )
        session.add_all(
            Tag(picture_id=pid, tag=tag, source=TAG_SOURCE_HUMAN) for pid in touched
        )
        # A content tag is labelled only where the tagger already predicted it.
        if is_anomaly_label(tag):
            labelled = touched
        else:
            labelled = session.exec(
                select(TagPrediction.picture_id).where(
                    TagPrediction.picture_id.in_(scope), TagPrediction.tag == tag
                )
            ).all()
        record_human_labels(session, [(pid, tag) for pid in labelled], POS)
        session.flush()
        if tag.strip().lower() in PENALISED_TAG_SET:
            for pid in touched:
                recompute_anomaly_tag_uncertainty(session, pid)
    logger.info("Bulk tag add '%s': added to %d picture(s)", tag, len(touched))
    return touched, sorted(locked)


def summarise_tags(session: Session, picture_ids: Iterable[int]) -> list[dict]:
    """Count how many of *picture_ids* carry each tag. Read only.

    Returns:
        ``[{"tag", "count", "locked"}]``, most common first. ``locked`` is how
        many of those pictures a locked set freezes, so a removal can say how
        many it will leave alone before it runs.
    """
    ids = list(picture_ids)
    counts = _count_tags(session, ids)
    if not counts:
        return []
    locked = Counter(_count_tags(session, locked_picture_ids(session, ids)))
    return [
        {"tag": tag, "count": count, "locked": locked[tag]}
        for tag, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def _count_tags(session: Session, picture_ids: Iterable[int]) -> dict[str, int]:
    """``{tag: pictures carrying it}`` over *picture_ids*, sentinels excluded."""
    ids = list(picture_ids)
    if not ids:
        return {}
    scope = scope_id_subquery(session, ids, name="_pixlstash_tag_summary_ids")
    rows = session.exec(
        select(Tag.tag, func.count(Tag.id))
        .where(
            Tag.picture_id.in_(scope),
            Tag.tag.is_not(None),
            ~Tag.tag.like(TAG_SENTINEL_LIKE_PATTERN, escape=TAG_SENTINEL_ESCAPE_CHAR),
        )
        .group_by(Tag.tag)
    ).all()
    return {tag: int(count) for tag, count in rows if tag}
