"""The human-label ledger - one place that records human POS/NEG decisions.

Absence of a ``Tag`` row is overloaded: it means both "a human reviewed this and said
NO" and "nobody has looked." That ambiguity wrecks training for any tag whose negatives
are scarce (every new tag), because absence read as a negative teaches "this tag is
always absent." This module fixes it at the source: every human accept/reject on a
``(picture, tag)`` is recorded on the :class:`TagPrediction` row as an explicit
``label_state`` (POS/NEG) with ``label_source='human'`` - a real supervision signal that
survives tag edits, tagger re-runs, and scans.

Route every human decision through :func:`record_human_label` (or
:func:`record_human_label_if_relevant` for generic tag edits) so accept and reject are
provably symmetric and the hardest data - a human-reviewed negative - is never dropped.
Use :func:`not_human_labeled` as the single guard predicate so model/scan writes never
clobber a human label.
"""

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Iterable, Optional

from sqlalchemy import or_
from sqlmodel import select

from pixlstash.db_models.tag import (
    DEFAULT_SMART_SCORE_PENALIZED_TAGS,
    DEFAULT_TAG_MERGES,
)
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.services.tag_group_defaults import normalise_tag
from pixlstash.utils.sql_chunking import SQLITE_ID_CHUNK, chunked

if TYPE_CHECKING:
    from sqlmodel import Session

# label_state values.
POS = "POS"
NEG = "NEG"
UNKNOWN = "UNKNOWN"

# label_source values.
HUMAN = "human"
PROPAGATED = "propagated"
MODEL = "model"

# ``model_version`` of the synthetic row :func:`record_human_label` invents when a human
# decides about a tag the tagger never predicted. Named because two other modules have to
# recognise such a row: the tagger's bulk writes skip it, and the operation log may delete
# one on undo (it is the only prediction row a user action can create).
MANUAL_MODEL_VERSION = "manual"

# The tagger's anomaly vocabulary - the tags a human POS/NEG is worth recording for even
# when no prediction row exists yet. Generic content tags (character names, scenes) are
# outside the tagger's label space, so recording them would only pollute the prediction
# store and the review overlay. Mirrors the penalised-tag set plus the child tags that
# DEFAULT_TAG_MERGES folds into an anomaly parent.
ANOMALY_LABELS = {t.strip().lower() for t in DEFAULT_SMART_SCORE_PENALIZED_TAGS} | {
    c.strip().lower() for c in DEFAULT_TAG_MERGES
}


def is_anomaly_label(tag: str | None) -> bool:
    """Return True if *tag* is part of the tagger's anomaly vocabulary."""
    return bool(tag) and tag.strip().lower() in ANOMALY_LABELS


def not_human_labeled():
    """SQLAlchemy predicate: rows a model/scan write is allowed to delete/overwrite.

    The single source of truth for the human-protection invariant. Use it everywhere the
    tagger or a scan bulk-mutates predictions so a ``label_source='human'`` ledger entry
    is never clobbered - re-running the tagger is then a no-op over human rows by
    construction.
    """
    return or_(
        TagPrediction.label_source != HUMAN,
        TagPrediction.label_source.is_(None),
    )


def record_human_label(
    session: "Session", picture_id: int, tag: str, state: str
) -> TagPrediction:
    """Upsert the human supervision ledger for one ``(picture, tag)``. No commit.

    Snapshots the tagger version/confidence the human was adjudicating (``label_*``)
    from the live prediction row, then marks the row POS/NEG with ``source='human'``.
    Never overwrites the live ``model_version``/``confidence`` (those stay the tagger's).
    Creates a synthetic ``model_version='manual'`` row if none exists, so a removed tag's
    negative still has somewhere to live.

    Args:
        session: Active DB session (caller commits).
        picture_id: Picture the decision is about.
        tag: The label being accepted (POS) or rejected (NEG).
        state: :data:`POS` or :data:`NEG`.

    Returns:
        The (created or updated) :class:`TagPrediction` row.
    """
    if state not in (POS, NEG):
        raise ValueError(f"label state must be POS or NEG, got {state!r}")

    pred = session.exec(
        select(TagPrediction).where(
            TagPrediction.picture_id == picture_id,
            TagPrediction.tag == tag,
        )
    ).first()

    now = datetime.now(timezone.utc)
    if pred is None:
        pred = _manual_prediction(picture_id, tag, state, now)
        session.add(pred)
    _mark_human(pred, state, now)
    return pred


def _manual_prediction(
    picture_id: int, tag: str, state: str, now: datetime
) -> TagPrediction:
    """A synthetic prediction row for a tag the tagger never predicted.

    No prediction on file means a pure-manual decision with nothing to
    snapshot, so ``model_version`` records that this row is our own rather than
    a tagger's - which is what stops :func:`_mark_human` snapshotting it as if
    it were something a human adjudicated.
    """
    return TagPrediction(
        picture_id=picture_id,
        tag=tag,
        confidence=1.0 if state == POS else 0.0,
        model_version=MANUAL_MODEL_VERSION,
        predicted_at=now,
    )


def _mark_human(pred: TagPrediction, state: str, now: datetime) -> None:
    """Stamp the human decision on *pred*, in place and uncommitted."""
    # Snapshot what the human adjudicated, but only when it was a real tagger
    # prediction (not our own synthetic 'manual' row) so re-recording is stable.
    if pred.model_version and pred.model_version != MANUAL_MODEL_VERSION:
        pred.label_model_version = pred.model_version
        pred.label_confidence = pred.confidence
    pred.status = "CONFIRMED" if state == POS else "REJECTED"
    pred.label_state = state
    pred.label_source = HUMAN
    pred.labeled_at = now


def record_human_labels(
    session: "Session", pairs: Iterable[tuple[int, str]], state: str
) -> None:
    """:func:`record_human_label` over many pairs, in bounded statements. No commit.

    Identical ledger semantics per pair; only the probe differs. One indexed
    ``SELECT`` per ``(picture, tag)`` is one round trip per pair, and the caller
    this exists for - the folder-structure commit's tag assignment - has one
    pair per picture per tag-mapped folder, so on a fresh import that is a
    statement per picture. Here it is one ``SELECT`` per chunk of pictures
    instead, whatever the size of the import.

    Args:
        session: Active DB session (caller commits).
        pairs: ``(picture_id, tag)`` pairs; repeats collapse.
        state: :data:`POS` or :data:`NEG`, for every pair.
    """
    if state not in (POS, NEG):
        raise ValueError(f"label state must be POS or NEG, got {state!r}")
    wanted = {(int(picture_id), tag) for picture_id, tag in pairs}
    if not wanted:
        return
    tags = sorted({tag for _, tag in wanted})
    picture_ids = sorted({picture_id for picture_id, _ in wanted})

    # Both lists are bound parameters of the SAME statement, so neither can be
    # left whole: shrinking only the id chunk still overran the cap once there
    # were more distinct tags than the cap itself, however small that chunk got,
    # and a folder-structure commit's tags are one per tag-mapped folder - the
    # library decides how many there are, not this code. Tags take at most half
    # the budget so the ids always keep the other half; the two lists together
    # can never exceed SQLITE_ID_CHUNK.
    existing: dict[tuple[int, str], TagPrediction] = {}
    for tag_group in chunked(tags, max(1, SQLITE_ID_CHUNK // 2)):
        id_chunk = max(1, SQLITE_ID_CHUNK - len(tag_group))
        for picture_group in chunked(picture_ids, id_chunk):
            existing.update(
                ((pred.picture_id, pred.tag), pred)
                for pred in session.exec(
                    select(TagPrediction).where(
                        TagPrediction.picture_id.in_(list(picture_group)),
                        TagPrediction.tag.in_(list(tag_group)),
                    )
                ).all()
            )

    now = datetime.now(timezone.utc)
    for picture_id, tag in wanted:
        pred = existing.get((picture_id, tag))
        if pred is None:
            pred = _manual_prediction(picture_id, tag, state, now)
            session.add(pred)
        _mark_human(pred, state, now)


def record_human_label_if_relevant(
    session: "Session", picture_id: int, tag: str, state: str
) -> Optional[TagPrediction]:
    """Record a human label only when the tag is in the tagger's label space.

    For generic tag edits (the picture tag panel) where the tag may be arbitrary
    content. Records when *tag* is an anomaly label or already has a prediction row, in
    any spelling with the same normal form; otherwise no-ops so the prediction store
    isn't polluted with content tags.
    """
    if is_anomaly_label(tag):
        return record_human_label(session, picture_id, tag, state)
    wanted = normalise_tag(tag)
    predicted = session.exec(
        select(TagPrediction.tag).where(TagPrediction.picture_id == picture_id)
    ).all()
    if any(normalise_tag(stored) == wanted for stored in predicted):
        return record_human_label(session, picture_id, tag, state)
    return None


def clear_human_label(session: "Session", picture_id: int, tag: str) -> None:
    """Undo a human label (reopen/reverse): reset the ledger to UNKNOWN. No commit.

    Leaves the row and its live ``model_version``/``confidence`` intact - only the
    human supervision fields are cleared, so reopening a review is symmetric with
    recording it.
    """
    pred = session.exec(
        select(TagPrediction).where(
            TagPrediction.picture_id == picture_id,
            TagPrediction.tag == tag,
        )
    ).first()
    if pred is None:
        return
    pred.label_state = UNKNOWN
    pred.label_source = None
    pred.labeled_at = None
    pred.label_model_version = None
    pred.label_confidence = None
