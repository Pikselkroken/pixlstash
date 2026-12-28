"""Service layer for tag prediction operations.

Extracted from pixlstash/routes/tag_predictions.py to keep route handlers thin.
Provides vault-level functions so route handlers need not call vault.db directly.
"""

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import delete, func
from sqlmodel import Session, select

from pixlstash.db_models import Face, Picture, Tag
from pixlstash.db_models.tag import (
    TAG_SENTINEL_ESCAPE_CHAR,
    TAG_SENTINEL_LIKE_PATTERN,
    TAG_SOURCE_HUMAN,
    TAG_SOURCE_MODEL,
    is_tag_sentinel,
    make_tag_sentinel,
)
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.pixl_logging import get_logger
from pixlstash.services.set_lock_service import (
    enforce_pictures_not_locked,
    locked_picture_ids,
)
from pixlstash.tagger_plugins.pixlstash_tagger import QUALITY_CROP_TAG_WHITELIST
from pixlstash.utils.sql_chunking import chunked
from pixlstash.utils.service.label_ledger import (
    HUMAN,
    NEG,
    POS,
    not_human_labeled,
    record_human_label,
)
from pixlstash.utils.service.smart_score_invalidation import (
    InteractiveRescoreRegistry,
    invalidate_on_anomaly_change,
)
from pixlstash.utils.service.tag_prediction_utils import (
    recompute_anomaly_tag_uncertainty,
)

if TYPE_CHECKING:
    from pixlstash.vault import Vault

logger = get_logger(__name__)

# What a retag does with the tags a picture has: "replace" drops the ones the
# tagger gave it, "add" keeps every tag, "untagged" passes over a picture that
# has any tag.
RetagMode = Literal["replace", "add", "untagged"]


def get_predictions(
    vault: "Vault", pic_id: int, status: str | None = None
) -> list[TagPrediction]:
    """Return tag predictions for a picture, ordered by confidence descending.

    Args:
        vault: Application vault, used for DB task dispatch.
        pic_id: Picture ID to fetch predictions for.
        status: Optional status filter (``PENDING``, ``CONFIRMED``, ``REJECTED``).

    Returns:
        List of TagPrediction instances.
    """

    def _fetch(session: Session) -> list[TagPrediction]:
        q = select(TagPrediction).where(TagPrediction.picture_id == pic_id)
        if status:
            q = q.where(TagPrediction.status == status.upper())
        q = q.order_by(TagPrediction.confidence.desc())
        return list(session.exec(q).all())

    return vault.db.run_immediate_read_task(_fetch)


def list_labels(
    vault: "Vault",
    *,
    tag: str | None = None,
    label_source: str = HUMAN,
    label_state: str | None = None,
    labeled_since: datetime | None = None,
    offset: int = 0,
    limit: int = 1000,
) -> dict[str, Any]:
    """Return one page of the label ledger across the whole library.

    Only real verdicts are returned (``label_state`` POS or NEG), and only for
    pictures that are not on the Scrapheap. Rows are ordered by prediction id,
    so re-recording a verdict does not move it; a verdict cleared between two
    page reads does shift the rows after it by one.

    Args:
        vault: Application vault, used for DB task dispatch.
        tag: Exact tag name to keep, or ``None`` for every tag.
        label_source: ``human``, ``propagated`` or ``model``.
        label_state: ``POS`` or ``NEG``, or ``None`` for both.
        labeled_since: Keep verdicts recorded at or after this time. A naive
            value is read as UTC, which is how ``labeled_at`` is stored.
        offset: Rows to skip.
        limit: Page size.

    Returns:
        ``{"total": int, "labels": [row, ...]}`` where ``total`` counts every
        match, not the page.

    Raises:
        OverflowError: ``labeled_since`` has no UTC equivalent.
    """
    conditions = [
        Picture.deleted.is_(False),
        TagPrediction.label_source == label_source,
        TagPrediction.label_state.in_([label_state] if label_state else [POS, NEG]),
    ]
    if tag is not None:
        conditions.append(TagPrediction.tag == tag)
    if labeled_since is not None:
        # Bound as aware UTC: that is the instant stored, whichever way the
        # column type writes it.
        if labeled_since.tzinfo is None:
            labeled_since = labeled_since.replace(tzinfo=timezone.utc)
        labeled_since = labeled_since.astimezone(timezone.utc)
        conditions.append(TagPrediction.labeled_at >= labeled_since)

    def _fetch(session: Session) -> dict[str, Any]:
        total = session.exec(
            select(func.count(TagPrediction.id))
            .join(Picture, Picture.id == TagPrediction.picture_id)
            .where(*conditions)
        ).one()
        rows = session.exec(
            select(TagPrediction)
            .join(Picture, Picture.id == TagPrediction.picture_id)
            .where(*conditions)
            .order_by(TagPrediction.id)
            .offset(offset)
            .limit(limit)
        ).all()
        return {
            "total": total,
            "labels": [
                {
                    "picture_id": p.picture_id,
                    "tag": p.tag,
                    "label_state": p.label_state,
                    "label_source": p.label_source,
                    "labeled_at": _utc_iso(p.labeled_at),
                    "label_model_version": p.label_model_version,
                    "label_confidence": p.label_confidence,
                }
                for p in rows
            ],
        }

    return vault.db.run_immediate_read_task(_fetch)


def _utc_iso(value: datetime | None) -> str | None:
    """ISO 8601 with an explicit UTC offset; SQLite hands the value back naive."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def confirm_tag_prediction_in_session(
    session: Session,
    pic_id: int,
    tag: str,
    registry: "InteractiveRescoreRegistry | None" = None,
    origin_client_id: str | None = None,
    *,
    commit: bool = True,
) -> None:
    """Mark a prediction as CONFIRMED and ensure the Tag row exists.

    Session-level so the route can hand it to
    :func:`~pixlstash.services.operation_log_service.run_recorded_metadata_task`,
    which snapshots the picture's facets on either side of this call inside the
    same queued DB task (§21.2). The lock guard runs *here*, before anything is
    written, so a refused confirm records no operation.

    Args:
        session: Active DB session.
        pic_id: Picture ID owning the prediction.
        tag: Tag value to confirm.
        registry: The vault's interactive rescore registry (see :func:`confirm_tag_prediction`).
        origin_client_id: The originating tab's ``X-Client-Id``.
        commit: Commit before returning. The operation-log wrapper passes
            ``False`` so it owns the mutation and receipt transaction.

    Raises:
        KeyError: If no prediction with the given tag exists for the picture.
    """
    # Confirming promotes a prediction to a Tag and writes a human POS - label
    # data frozen when the picture is in a locked set.
    enforce_pictures_not_locked(session, [pic_id], "confirm a tag on a locked picture")
    prediction = session.exec(
        select(TagPrediction).where(
            TagPrediction.picture_id == pic_id,
            TagPrediction.tag == tag,
        )
    ).first()
    if prediction is None:
        raise KeyError(f"Prediction not found: picture_id={pic_id} tag={tag!r}")

    # Confirming an anomaly tag folds its probability to 1.0 in the scorer's
    # inputs, so the cached smart score must be dropped for recompute.
    with invalidate_on_anomaly_change(
        session,
        [pic_id],
        context="confirm tag prediction",
        registry=registry,
        origin_client_id=origin_client_id,
    ):
        # Record the human acceptance, snapshotting the tagger version/confidence the
        # reviewer agreed with (frozen in label_model_version/label_confidence).
        record_human_label(session, pic_id, tag, POS)

        existing_tag = session.exec(
            select(Tag).where(Tag.picture_id == pic_id, Tag.tag == tag)
        ).first()
        if existing_tag is None:
            session.add(Tag(picture_id=pic_id, tag=tag, source=TAG_SOURCE_HUMAN))
        else:
            # The tagger may have written the row already; once confirmed it
            # is the person's tag, and Reset keeps it.
            existing_tag.source = TAG_SOURCE_HUMAN
            session.add(existing_tag)

        session.flush()
        recompute_anomaly_tag_uncertainty(session, pic_id)
    if commit:
        session.commit()
    else:
        session.flush()


def confirm_tag_prediction(
    vault: "Vault", pic_id: int, tag: str, origin_client_id: str | None = None
) -> None:
    """Mark a prediction as CONFIRMED and ensure the Tag row exists.

    The vault-level wrapper, for callers that are not recording an operation. The
    HTTP route records one, so it calls :func:`confirm_tag_prediction_in_session`
    through the operation log instead.

    Args:
        vault: Application vault, used for DB task dispatch.
        pic_id: Picture ID owning the prediction.
        tag: Tag value to confirm.
        origin_client_id: The originating tab's ``X-Client-Id``. When confirming an
            anomaly tag moves the scorer's inputs, the invalidated id is recorded in the
            vault's interactive rescore registry so the background recompute emits an
            immediate, origin-stamped ``smart_score`` grid refresh for that card - the
            user's primary "confirm-driven" workflow, where the visible score must drop in
            place rather than routing to the deferred "view changed" pill.

    Raises:
        KeyError: If no prediction with the given tag exists for the picture.
    """
    vault.db.run_task(
        confirm_tag_prediction_in_session,
        pic_id,
        tag,
        vault.interactive_rescore_registry,
        origin_client_id,
    )


def reject_tag_prediction_in_session(
    session: Session,
    pic_id: int,
    tag: str,
    registry: "InteractiveRescoreRegistry | None" = None,
    origin_client_id: str | None = None,
    *,
    commit: bool = True,
) -> None:
    """Mark a prediction as REJECTED (or create a synthetic REJECTED row).

    Session-level for the same reason as
    :func:`confirm_tag_prediction_in_session`: the route wraps it in a recorded
    operation so the rejection is undoable, and the lock guard runs here so a
    refused reject records nothing.

    Args:
        session: Active DB session.
        pic_id: Picture ID owning the prediction.
        tag: Tag value to reject.
        registry: The vault's interactive rescore registry (see :func:`reject_tag_prediction`).
        origin_client_id: The originating tab's ``X-Client-Id``.
        commit: Commit before returning. The operation-log wrapper passes
            ``False`` so it owns the mutation and receipt transaction.
    """
    # Rejecting writes a human NEG onto the picture - label data frozen when
    # the picture is in a locked set.
    enforce_pictures_not_locked(session, [pic_id], "reject a tag on a locked picture")
    # Rejecting an anomaly tag folds its probability to 0.0 in the scorer's
    # inputs, so the cached smart score must be dropped for recompute.
    with invalidate_on_anomaly_change(
        session,
        [pic_id],
        context="reject tag prediction",
        registry=registry,
        origin_client_id=origin_client_id,
    ):
        # Record the human rejection as durable NEG supervision (snapshotting the
        # tagger version/confidence overruled). Creates a synthetic 'manual' row if
        # the tag was added manually, so the reject persists through fetches.
        record_human_label(session, pic_id, tag, NEG)
        session.flush()
        recompute_anomaly_tag_uncertainty(session, pic_id)
    if commit:
        session.commit()
    else:
        session.flush()


def reject_tag_prediction(
    vault: "Vault", pic_id: int, tag: str, origin_client_id: str | None = None
) -> None:
    """Mark a prediction as REJECTED (or create a synthetic REJECTED row).

    The vault-level wrapper, for callers that are not recording an operation. The
    HTTP route records one, so it calls :func:`reject_tag_prediction_in_session`
    through the operation log instead.

    Args:
        vault: Application vault, used for DB task dispatch.
        pic_id: Picture ID owning the prediction.
        tag: Tag value to reject.
        origin_client_id: The originating tab's ``X-Client-Id``. When rejecting an anomaly
            tag moves the scorer's inputs, the invalidated id is recorded in the vault's
            interactive rescore registry so the background recompute emits an immediate,
            origin-stamped ``smart_score`` grid refresh for that card instead of the
            deferred bulk-drain path.
    """
    vault.db.run_task(
        reject_tag_prediction_in_session,
        pic_id,
        tag,
        vault.interactive_rescore_registry,
        origin_client_id,
    )


def delete_tag_predictions(
    vault: "Vault", pic_id: int, origin_client_id: str | None = None
) -> int:
    """Delete all non-manual TagPrediction rows for the picture.

    Uses a direct bulk DELETE to avoid ORM cascade side-effects.

    Dropping the model's anomaly prediction rows removes their probabilities from the
    scorer's inputs (:func:`pixlstash.scoring.smart_score.fetch_anomaly_confidences` reads
    ``TagPrediction`` rows in the anomaly vocabulary), so the cached ``Picture.smart_score``
    goes stale and must be NULLed for the background ``SmartScoreTask`` to recompute it.
    Wrapping the delete in :func:`invalidate_on_anomaly_change` mirrors the sibling
    :func:`reset_picture_tags` path - without it, deleting a ``malformed nipples`` /
    ``watermark`` prediction leaves the stored score frozen with the old penalty baked in.

    Args:
        vault: Application vault, used for DB task dispatch.
        pic_id: Picture ID whose predictions are to be deleted.
        origin_client_id: The originating tab's ``X-Client-Id``. When the delete moves the
            anomaly signature, the invalidated id is recorded in the vault's interactive
            rescore registry so the background recompute emits an immediate, origin-stamped
            grid refresh for that card instead of waiting for the whole backfill to drain.

    Returns:
        Number of rows deleted.
    """

    def _delete(session: Session) -> int:
        with invalidate_on_anomaly_change(
            session,
            [pic_id],
            context="delete tag predictions",
            registry=vault.interactive_rescore_registry,
            origin_client_id=origin_client_id,
        ):
            stmt = (
                delete(TagPrediction)
                .where(TagPrediction.picture_id == pic_id)
                .where(not_human_labeled())
            )
            result = session.exec(stmt)
            rowcount = result.rowcount
        session.commit()
        return rowcount

    return vault.db.run_task(_delete)


def reset_picture_tags(
    vault: "Vault",
    pic_id: int,
    engine_name: str | None = None,
    origin_client_id: str | None = None,
    mode: RetagMode = "replace",
) -> bool:
    """Single-picture form of :func:`reset_pictures_tags`.

    Returns:
        Whether the picture now waits for the tagger.
    """
    return bool(
        reset_pictures_tags(
            vault,
            [pic_id],
            engine_name=engine_name,
            origin_client_id=origin_client_id,
            mode=mode,
        )
    )


def reset_pictures_tags(
    vault: "Vault",
    pic_ids: list[int],
    engine_name: str | None = None,
    origin_client_id: str | None = None,
    mode: RetagMode = "replace",
) -> list[int]:
    """Atomically delete all non-manual predictions and tags, then restore the sentinel.

    The tags that go are the tagger's and those of unknown origin (``Tag.source``
    NULL: older rows, sidecar tags). A tag a person added or confirmed stays.
    ``mode`` can ask for less: ``"add"`` deletes no tag and no prediction, and
    the tagger adds what it finds; ``"untagged"`` leaves a picture that has any
    tag alone.

    One transaction for the whole list: a bulk retag used to be one request
    and one urgent single-picture task per picture (#1162). Ids that name no
    picture are skipped rather than failing the batch on the sentinel's
    foreign key.

    Args:
        vault: Application vault, used for DB task dispatch.
        pic_ids: Picture IDs to reset.
        engine_name: Optional engine/plugin name to embed in the sentinel so the
            background tagger uses that specific engine for this picture.  Pass
            ``None`` to use the default ``active_tag_plugin`` setting.
        origin_client_id: The originating tab's ``X-Client-Id``. When dropping the
            picture's prediction rows moves the scorer's inputs, the invalidated id is
            recorded in the vault's interactive rescore registry so the background
            recompute emits an immediate, origin-stamped ``smart_score`` grid refresh for
            that card instead of the deferred bulk-drain path.
        mode: What happens to the tags the pictures have.

    Returns:
        The picture ids that now wait for the tagger.
    """

    ids = sorted({int(pid) for pid in pic_ids})
    if not ids:
        return []
    sentinel = make_tag_sentinel(engine_name)
    is_sentinel = Tag.tag.like(
        TAG_SENTINEL_LIKE_PATTERN, escape=TAG_SENTINEL_ESCAPE_CHAR
    )

    def _reset(session: Session) -> list[int]:
        reset_ids: list[int] = []
        # Chunked: a whole-library selection can exceed SQLite's parameter cap.
        for chunk in chunked(ids):
            if mode == "untagged":
                tagged = set(
                    session.exec(
                        select(Tag.picture_id).where(
                            Tag.picture_id.in_(chunk),
                            Tag.tag.is_not(None),
                            ~is_sentinel,
                        )
                    ).all()
                )
                chunk = [pic_id for pic_id in chunk if pic_id not in tagged]
            # Reset deletes the tagger's Tag rows and drops a retag sentinel -
            # a destructive rewrite of frozen label data. Refuse on a locked
            # picture.
            enforce_pictures_not_locked(
                session, chunk, "reset tags on a locked picture"
            )
            present = list(
                session.exec(select(Picture.id).where(Picture.id.in_(chunk))).all()
            )
            if not present:
                continue
            if mode == "add":
                # A picture already waiting has a sentinel, and a second one
                # breaks the (picture_id, tag) unique constraint.
                session.exec(
                    delete(Tag).where(Tag.picture_id.in_(present), is_sentinel)
                )
                for pic_id in present:
                    session.add(Tag(tag=sentinel, picture_id=pic_id))
                reset_ids.extend(present)
                continue
            # Dropping the model's prediction rows removes their anomaly
            # probabilities from the scorer's inputs, so the cached smart score
            # goes stale.
            with invalidate_on_anomaly_change(
                session,
                present,
                context="reset picture tags",
                registry=vault.interactive_rescore_registry,
                origin_client_id=origin_client_id,
            ):
                session.exec(
                    delete(TagPrediction)
                    .where(TagPrediction.picture_id.in_(present))
                    .where(not_human_labeled())
                )
                # A tag a person added stays. NULL is a row from before
                # Tag.source existed, and goes as it always did.
                session.exec(
                    delete(Tag).where(
                        Tag.picture_id.in_(present),
                        Tag.source.is_(None) | (Tag.source == TAG_SOURCE_MODEL),
                    )
                )
                for pic_id in present:
                    session.add(Tag(tag=sentinel, picture_id=pic_id))
            reset_ids.extend(present)
        session.commit()
        # After the commit, so a task that read the old tags is never judged
        # newer than the reset (see TagResetRegistry).
        vault.db.tag_resets.mark_reset(reset_ids)
        return reset_ids

    return vault.db.run_task(_reset)


def retag_face_crops(vault: "Vault", dry_run: bool = False) -> list[int]:
    """Re-run the quality-crop pass on every picture with a face.

    For the `whole_face_crop` setting (#1662): switching it changes how a face
    is cropped, so the library's existing crop tags were judged the old way.
    Narrower than :func:`reset_pictures_tags` on purpose: that deletes every
    Tag row of unknown origin, and a tag added by hand before ``Tag.source``
    existed has no ledger row to bring it back, so a library-wide reset would
    lose them. Here
    only the crop-owned tags (and their non-human predictions) go, and a crop
    tag a human confirmed stays. The tagger never deletes a tag it did not
    write, so everything else survives and the retag sentinel makes the
    background tagger add what the crop now finds.

    Skips soft-deleted pictures and pictures frozen by a locked set. Commits
    per chunk so a large library does not hold the writer for the whole run.

    Args:
        vault: Application vault, used for DB task dispatch.
        dry_run: Count the pictures only; change nothing.

    Returns:
        The picture ids that were (or, on a dry run, would be) queued.
    """
    sentinel = make_tag_sentinel(None)
    crop_tags = sorted(QUALITY_CROP_TAG_WHITELIST)

    def _candidates(session: Session) -> list[int]:
        # Same faces the crop pass uses: a box, a real face, frame 0.
        ids = list(
            session.exec(
                select(Face.picture_id)
                .join(Picture, Picture.id == Face.picture_id)
                .where(
                    Face.frame_index == 0,
                    Face.face_index >= 0,
                    Face.bbox_.is_not(None),
                    Picture.deleted.is_(False),
                )
                .distinct()
            ).all()
        )
        locked = locked_picture_ids(session, ids) if ids else set()
        return sorted(set(ids) - locked)

    def _retag_chunk(session: Session, chunk: list[int]) -> None:
        pending = {
            pid
            for pid, tag in session.exec(
                select(Tag.picture_id, Tag.tag).where(Tag.picture_id.in_(chunk))
            ).all()
            if is_tag_sentinel(tag)
        }
        human_pos = set(
            session.exec(
                select(TagPrediction.picture_id, TagPrediction.tag).where(
                    TagPrediction.picture_id.in_(chunk),
                    TagPrediction.tag.in_(crop_tags),
                    TagPrediction.label_source == HUMAN,
                    TagPrediction.label_state == POS,
                )
            ).all()
        )
        # Background work: no interactive rescore registry (see its docstring).
        with invalidate_on_anomaly_change(session, chunk, context="retag face crops"):
            session.exec(
                delete(TagPrediction)
                .where(TagPrediction.picture_id.in_(chunk))
                .where(TagPrediction.tag.in_(crop_tags))
                .where(not_human_labeled())
            )
            for row in session.exec(
                select(Tag).where(Tag.picture_id.in_(chunk), Tag.tag.in_(crop_tags))
            ).all():
                if (row.picture_id, row.tag) not in human_pos:
                    session.delete(row)
            # A picture already waiting on the tagger keeps its sentinel (and
            # the engine it names); a second one would break the
            # (picture_id, tag) unique constraint.
            for pic_id in chunk:
                if pic_id not in pending:
                    session.add(Tag(tag=sentinel, picture_id=pic_id))
        session.commit()

    if dry_run:
        return vault.db.run_immediate_read_task(_candidates)
    ids = vault.db.run_task(_candidates)
    for chunk in chunked(ids):
        vault.db.run_task(_retag_chunk, list(chunk))
        # After the commit, so a task that read the old tags is never judged
        # newer than the reset (see TagResetRegistry).
        vault.db.tag_resets.mark_reset(list(chunk))
    logger.info("Queued %d picture(s) with faces for a quality-crop retag", len(ids))
    return ids
