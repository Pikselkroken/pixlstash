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
    is_tag_sentinel,
)
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.pixl_logging import get_logger
from pixlstash.services.set_lock_service import locked_picture_ids
from pixlstash.services.tag_group_defaults import normalise_tag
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
from pixlstash.utils.sql_chunking import chunked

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


def _spellings(session: Session, model, scope, tag: str) -> set[str]:
    """*tag* and each spelling of it that *model*'s rows hold for the scoped pictures."""
    wanted = normalise_tag(tag)
    return {tag} | {
        stored
        for stored in session.exec(
            select(model.tag).where(model.picture_id.in_(scope)).distinct()
        ).all()
        if not is_tag_sentinel(stored) and normalise_tag(stored) == wanted
    }


def pictures_lacking(
    session: Session, picture_ids: Iterable[int], tag: str
) -> list[int]:
    """The ids among *picture_ids* of pictures that exist and lack *tag*, locked ones included.

    A picture has the tag when it holds any spelling that normalises to the same
    tag, such as "UPPERx" stored before typed tags were normalised.
    """
    scope = scope_id_subquery(session, picture_ids, name="_pixlstash_bulk_tag_ids")
    carrying = select(Tag.picture_id).where(
        Tag.picture_id.in_(scope), Tag.tag.in_(_spellings(session, Tag, scope, tag))
    )
    return sorted(
        int(pid)
        for pid in session.exec(
            select(Picture.id).where(Picture.id.in_(scope), Picture.id.not_in(carrying))
        ).all()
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

    Args:
        session: Active DB session; the caller commits.
        picture_ids: The selection. Pictures that carry the tag, and ids with
            no picture, are not touched.
        tag: The exact tag value to add.
        registry: The vault's interactive rescore registry, for an
            interactive edit (see ``invalidate_on_anomaly_change``).
        origin_client_id: The originating tab's ``X-Client-Id``.

    Returns:
        ``(touched, skipped_locked)``: the ids that gained the tag, and the ids
        that lack it but sit in a locked set, both sorted.
    """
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
                    TagPrediction.picture_id.in_(scope),
                    TagPrediction.tag.in_(
                        _spellings(session, TagPrediction, scope, tag)
                    ),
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
        ``[{"tag", "count", "locked", "any_spelling", "any_spelling_locked"}]``,
        one entry per stored spelling, most common first. ``locked`` is how
        many of those pictures a locked set freezes, so a removal can say how
        many it will leave alone before it runs. The ``any_spelling`` pair
        counts the pictures that carry the tag in any spelling that normalises
        to the same tag, each picture once.
    """
    ids = list(picture_ids)
    counts = _count_tags(session, ids)
    if not counts:
        return []
    locked_ids = locked_picture_ids(session, ids)
    locked = Counter(_count_tags(session, locked_ids))
    merged = _pictures_by_shared_tag(session, ids, counts)
    summary = []
    for tag, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        carrying = merged.get(normalise_tag(tag))
        summary.append(
            {
                "tag": tag,
                "count": count,
                "locked": locked[tag],
                "any_spelling": count if carrying is None else len(carrying),
                "any_spelling_locked": (
                    locked[tag] if carrying is None else len(carrying & locked_ids)
                ),
            }
        )
    return summary


def _pictures_by_shared_tag(
    session: Session, picture_ids: list[int], tags: Iterable[str]
) -> dict[str, set[int]]:
    """``{normal form: pictures carrying it}``, for tags stored in several spellings.

    A tag with one spelling is left out: its own count is already the answer.
    """
    spellings: dict[str, list[str]] = {}
    for tag in tags:
        spellings.setdefault(normalise_tag(tag), []).append(tag)
    shared = [tag for group in spellings.values() if len(group) > 1 for tag in group]
    merged: dict[str, set[int]] = {}
    if not shared:
        return merged
    scope = scope_id_subquery(session, picture_ids, name="_pixlstash_tag_summary_ids")
    for chunk in chunked(shared):
        for picture_id, tag in session.exec(
            select(Tag.picture_id, Tag.tag).where(
                Tag.picture_id.in_(scope), Tag.tag.in_(list(chunk))
            )
        ).all():
            merged.setdefault(normalise_tag(tag), set()).add(int(picture_id))
    return merged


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
