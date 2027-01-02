"""Reconciling moves made outside PixlStash (v1.11 Phase 5).

The mirror of ``layout_move_service``: that engine moves a file when an
assignment change makes its folder stop being true; this reads a file the
owner already moved in their file manager and decides whether an assignment
should change to match. See ``docs/plans/v1.11.0-existing-library.md`` §4
Phase 5 and ``docs/backend_architecture.md`` §24.4 "The move journal".

``ReferenceFolderScanTask`` writes an :class:`ExternalMoveReview` row for
every move it attributes to the owner (``record_pending_reviews``). Nothing
else happens automatically - every read here classifies each row LIVE against
the picture's current facets and the root's current layout
(:func:`pixlstash.utils.library_layout.reconcile_move`), never against a
snapshot taken when the row was written, so a picture whose memberships
changed since the move is judged on what is true now.

Applying a review only ever changes the three memberships this reconciles -
project, set and person. **Tag is deliberately not reconciled**: the default
layout never places by tag, Phase 4c (custom layouts) has not shipped, and a
tag-typed folder is therefore unreachable through the product today. A future
layout that uses ``Facet.TAG`` will still classify correctly (the pure
function does not know the applier's limits) but a move that changes a tag
is skipped whole and reported rather than guessed at.
ponytail: Facet.TAG membership mutation, add when Phase 4c ships a layout
builder that can actually select it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from typing import TYPE_CHECKING, Iterable, Optional

from sqlmodel import Session, select

from pixlstash.db_models.character import Character
from pixlstash.db_models.external_move_review import ExternalMoveReview
from pixlstash.db_models.face import Face
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.picture_move import RETENTION_S
from pixlstash.db_models.picture_project import PictureProjectMember
from pixlstash.db_models.picture_set import PictureSet, PictureSetMember
from pixlstash.db_models.project import Project
from pixlstash.pixl_logging import get_logger
from pixlstash.services import layout_move_service, operation_log_service
from pixlstash.services.set_lock_service import locked_set_ids
from pixlstash.utils.library_layout import (
    Facet,
    MoveOutcome,
    ReconciledMove,
    reconcile_move,
)
from pixlstash.utils.sql_chunking import chunked

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pixlstash.vault import Vault

logger = get_logger(__name__)

#: The operation type the frontend keys its undo affordance off.
OP_EXTERNAL_MOVE_RECONCILE = "pictures.external_move.reconcile"


# ---------------------------------------------------------------------------
# Recording - called from ReferenceFolderScanTask
# ---------------------------------------------------------------------------


def record_pending_reviews(
    session: Session, moves: Iterable[tuple[int, str, str]]
) -> list[int]:
    """Queue *moves* for reconciliation. ``(picture_id, old_path, new_path)`` each.

    Caller's job to have already decided the root has a layout - every move
    the reference-folder scan follows lands here regardless, but only a
    laid-out root has any assignment for a folder to contradict, so recording
    for the rest would grow the queue for nothing ever readable off it.

    Does not commit; the caller's transaction (the same one that already
    updated ``Picture.file_path`` for these moves) covers it.
    """
    picture_ids: list[int] = []
    for picture_id, old_path, new_path in moves:
        session.add(
            ExternalMoveReview(
                picture_id=int(picture_id), old_path=old_path, new_path=new_path
            )
        )
        picture_ids.append(int(picture_id))
    return picture_ids


def record_pending_reviews_in_laid_out_roots(
    session: Session,
    moves: Iterable[tuple[int, str, str]],
    image_root: Optional[str] = None,
) -> list[int]:
    """:func:`record_pending_reviews` for a caller that has not read the layout.

    The scan knows its root's layout already and applies the gate itself. The
    reference-folder scan is not the only thing that discovers an owner move,
    though: ``MissingFilePurgeTask`` reaches the same conclusion from the move
    journal when a file has come back to the path PixlStash took it from, and it
    has a picture id and two paths but no root. This looks the root up for it,
    so both discoverers queue the same fact and neither has to grow a layout
    query of its own.
    """
    pending = [(int(pid), old, new) for pid, old, new in moves]
    if not pending:
        return []
    roots = layout_move_service.layout_roots(session, image_root)
    if not roots:
        return []
    laid_out: set[int] = set()
    for chunk in chunked(sorted({pid for pid, _, _ in pending})):
        for picture in session.exec(select(Picture).where(Picture.id.in_(chunk))).all():
            if picture.id is not None and picture.reference_folder_id in roots:
                laid_out.add(int(picture.id))
    return record_pending_reviews(
        session, [move for move in pending if move[0] in laid_out]
    )


# ---------------------------------------------------------------------------
# Classification - live, every read
# ---------------------------------------------------------------------------


def _reconciliation_context(
    session: Session, picture_ids: Iterable[int], image_root: Optional[str] = None
) -> dict:
    """Return ``{picture_id: (root, vocabulary, facets)}`` for *picture_ids*.

    A picture is absent from the result when it no longer exists (deleted
    between the move and the review) or its reference folder no longer has a
    layout - both mean there is nothing left to classify.
    """
    ids = sorted({int(p) for p in picture_ids})
    if not ids:
        return {}
    # Chunked: reorganising a folder queues hundreds of reviews at once
    # (release plan §4 Phase 5), and this is the one query surface Phase 5
    # adds that can see the WHOLE queue in one call rather than layout_move_
    # service's own BATCH_SIZE=200-bounded caller. See sql_chunking.py.
    pictures: dict = {}
    for chunk in chunked(ids):
        for pic in session.exec(select(Picture).where(Picture.id.in_(chunk))).all():
            if pic.id is not None:
                pictures[int(pic.id)] = pic
    if not pictures:
        return {}
    # image_root keys the library's own root under None: the root scan queues
    # the owner's moves there exactly as a reference-folder scan does.
    roots = layout_move_service.layout_roots(session, image_root)
    vocabulary = (
        layout_move_service.library_vocabulary(
            session, [r.layout for r in roots.values()]
        )
        if roots
        else {}
    )
    facets_by_id: dict = {}
    for chunk in chunked(sorted(pictures.keys())):
        facets_by_id.update(layout_move_service.picture_facets(session, chunk))
    context: dict = {}
    for pic_id, picture in pictures.items():
        root = roots.get(picture.reference_folder_id)
        if root is None:
            continue
        context[pic_id] = (root, vocabulary, facets_by_id.get(pic_id, {}))
    return context


def _classify(
    session: Session,
    reviews: list[ExternalMoveReview],
    image_root: Optional[str] = None,
) -> dict[int, tuple[Optional[ReconciledMove], dict]]:
    """Return ``{review.id: (reconciled_or_None, current_facets)}``.

    ``reconciled`` is ``None`` when the picture or its layout is gone, when the
    file is back where it started, or when a later row replaces this one - the
    caller's cue to drop the row rather than show or act on it.

    A picture moved again before its first move was answered has a row per move.
    Judged one by one they would file it by a folder it has already left, so
    the newest row takes over the older one's ``old_path`` and is the only one
    left. It keeps its own ``old_path`` when the older move is already settled
    (nothing left to change), or when PixlStash moved the file in between.
    """
    context = _reconciliation_context(
        session, (r.picture_id for r in reviews), image_root
    )
    result: dict = {}
    latest: dict[int, ExternalMoveReview] = {}
    for review in sorted(reviews, key=lambda r: r.id):
        entry = context.get(review.picture_id)
        if entry is None:
            result[review.id] = (None, {})
            continue
        earlier = latest.get(review.picture_id)
        latest[review.picture_id] = review
        if earlier is not None:
            unanswered, _ = result[earlier.id]
            result[earlier.id] = (None, {})
            if (
                unanswered is not None
                and unanswered.outcome != MoveOutcome.NONE
                and earlier.new_path == review.old_path
            ):
                review.old_path = earlier.old_path
        if review.old_path == review.new_path:
            result[review.id] = (None, {})
            continue
        root, vocabulary, facets = entry
        # Review paths are in Picture.file_path's stored form: absolute for a
        # reference folder, root-relative for the library's own root.
        old_folder = layout_move_service.relative_folder(
            os.path.join(root.path, review.old_path), root
        )
        new_folder = layout_move_service.relative_folder(
            os.path.join(root.path, review.new_path), root
        )
        reconciled = reconcile_move(
            old_folder, new_folder, facets, root.layout, vocabulary
        )
        result[review.id] = (reconciled, facets)
    return result


def _serialize_pairs(pairs: tuple[tuple[Facet, str], ...]) -> list[dict]:
    return [{"facet": facet.value, "name": name} for facet, name in pairs]


def pending_summary_in_session(
    session: Session, image_root: Optional[str] = None
) -> dict:
    """Return the reconciliation queue, bucketed and ready for the review screen.

    Every row is reclassified against current state on every call - there is
    no cache to invalidate. Rows that no longer reconcile to anything
    (``MoveOutcome.NONE``, or the picture/layout is gone) are deleted here:
    that is not a side effect the caller has to know about, it is what "the
    queue holds exactly what is still pending" means.

    An ``off_layout`` row carries no decision - there is nothing for a reader
    to act on, ever - so unlike ``unambiguous``/``ambiguous`` it does not wait
    for a human. It is shown for :data:`RETENTION_S` (the same window the
    move journal keeps a claimed row for) and then pruned on its own, the same
    way a ``picture_move`` row ages out: kept long enough to be seen at least
    once, not kept forever just because nobody had a reason to clear it.
    """
    reviews = session.exec(select(ExternalMoveReview)).all()
    buckets: dict = {"unambiguous": [], "ambiguous": [], "off_layout": []}
    if not reviews:
        return buckets

    classified = _classify(session, reviews, image_root)
    off_layout_cutoff = datetime.now(timezone.utc) - timedelta(seconds=RETENTION_S)
    stale: list[ExternalMoveReview] = []
    for review in reviews:
        reconciled, facets = classified[review.id]
        if reconciled is None or reconciled.outcome == MoveOutcome.NONE:
            stale.append(review)
            continue
        if (
            reconciled.outcome == MoveOutcome.OFF_LAYOUT
            and review.detected_at < off_layout_cutoff
        ):
            stale.append(review)
            continue
        item = {
            "review_id": review.id,
            "picture_id": review.picture_id,
            "old_path": review.old_path,
            "new_path": review.new_path,
            "removals": _serialize_pairs(reconciled.removals),
            "additions": _serialize_pairs(reconciled.additions),
        }
        if reconciled.outcome == MoveOutcome.OFF_LAYOUT:
            buckets["off_layout"].append(item)
            continue
        if reconciled.outcome == MoveOutcome.AMBIGUOUS:
            item["current"] = {
                facet.value: list(facets.get(facet) or ())
                for facet, _ in reconciled.removals
            }
            buckets["ambiguous"].append(item)
            continue
        buckets["unambiguous"].append(item)

    if stale:
        for review in stale:
            session.delete(review)
        session.flush()
        session.commit()

    return buckets


def pending_moves(vault: "Vault") -> dict:
    """Vault wrapper for :func:`pending_summary_in_session`."""
    return vault.db.run_task(pending_summary_in_session, vault.image_root)


# ---------------------------------------------------------------------------
# Applying - one membership write per facet, reused from the picture routes'
# own mutation shape (routes/pictures/_crud.py: set_project_for_pictures)
# ---------------------------------------------------------------------------


#: The models a move can change a membership of. Tag is not one: see the
#: module docstring.
_FACET_MODELS = {
    Facet.PROJECT: Project,
    Facet.SET: PictureSet,
    Facet.PERSON: Character,
}

#: The reason a move of a picture in the Scrapheap changes nothing.
_IN_SCRAPHEAP = "Nothing was changed: the picture is in the Scrapheap."


def _resolve_entity_id(
    session: Session, facet: Facet, name: str
) -> tuple[Optional[int], Optional[str]]:
    """Return ``(id, None)`` for the one entity *name* names, else ``(None, why)``.

    Project names are unique; set and character names are not
    (``docs/backend_architecture.md`` §24.4, "Renaming an entity renames its
    folder"). A name matching more than one row is exactly the ambiguity that
    section declines to resolve for a rename, and the same refusal is correct
    here: guessing which one the folder meant risks reassigning the wrong
    entity's pictures, and leaving the move unapplied risks nothing.
    """
    model = _FACET_MODELS.get(facet)
    if model is None:
        return None, "a move does not change tags"
    rows = session.exec(select(model.id).where(model.name == name)).all()
    if len(rows) == 1:
        return int(rows[0]), None
    if not rows:
        return None, f"no {facet.value} has that name"
    logger.warning(
        "External-move reconciliation: %r names %d %s rows; the name "
        "is not unique, so the move is skipped.",
        name,
        len(rows),
        facet.value,
    )
    return None, f"more than one {facet.value} has that name"


def _remove_project(session: Session, picture: Picture, project_id: int) -> bool:
    changed = False
    for member in session.exec(
        select(PictureProjectMember).where(
            PictureProjectMember.picture_id == picture.id,
            PictureProjectMember.project_id == project_id,
        )
    ).all():
        session.delete(member)
        changed = True
    if picture.project_id == project_id:
        # Mirrors routes/pictures/_crud.py's own "remove" branch: fall back to
        # another membership rather than leaving a stale primary behind.
        fallback = session.exec(
            select(PictureProjectMember.project_id)
            .where(
                PictureProjectMember.picture_id == picture.id,
                PictureProjectMember.project_id != project_id,
            )
            .order_by(PictureProjectMember.project_id.asc())
            .limit(1)
        ).first()
        picture.project_id = int(fallback) if fallback is not None else None
        session.add(picture)
        changed = True
    return changed


def _add_project(session: Session, picture: Picture, project_id: int) -> bool:
    changed = False
    member = session.exec(
        select(PictureProjectMember).where(
            PictureProjectMember.picture_id == picture.id,
            PictureProjectMember.project_id == project_id,
        )
    ).first()
    if member is None:
        session.add(PictureProjectMember(picture_id=picture.id, project_id=project_id))
        changed = True
    if picture.project_id != project_id:
        picture.project_id = project_id
        session.add(picture)
        changed = True
    return changed


def _remove_set(session: Session, picture: Picture, set_id: int) -> bool:
    member = session.exec(
        select(PictureSetMember).where(
            PictureSetMember.picture_id == picture.id,
            PictureSetMember.set_id == set_id,
        )
    ).first()
    if member is None:
        return False
    session.delete(member)
    return True


def _add_set(session: Session, picture: Picture, set_id: int) -> bool:
    member = session.exec(
        select(PictureSetMember).where(
            PictureSetMember.picture_id == picture.id,
            PictureSetMember.set_id == set_id,
        )
    ).first()
    if member is not None:
        return False
    session.add(PictureSetMember(picture_id=picture.id, set_id=set_id))
    return True


def _remove_person(session: Session, picture: Picture, character_id: int) -> bool:
    changed = False
    for face in session.exec(
        select(Face).where(
            Face.picture_id == picture.id, Face.character_id == character_id
        )
    ).all():
        face.character_id = None
        session.add(face)
        changed = True
    if picture.pending_character_id == character_id:
        picture.pending_character_id = None
        session.add(picture)
        changed = True
    return changed


def add_person(
    session: Session,
    picture: Picture,
    character_id: int,
    *,
    faces: list[Face] | None = None,
) -> bool:
    """Assign *character_id* to the picture's largest UNASSIGNED real face.

    Mirrors the no-reference-faces fallback ``POST /characters/{id}/faces``
    already uses (``routes/characters_faces.py``): rank by area, no likeness
    comparison. A folder move is not the manual assignment UI, so the cheaper
    fallback is the right amount of machinery, not a shortcut.

    **Never reassigns a face that already names someone.** An addition is
    supposed to be the safe half of a reconciliation - it cannot make any
    existing folder untrue (``library_layout.reconcile_move``'s whole
    argument for treating it as automatically unambiguous) - and that
    guarantee only holds if it never costs another person their face. A group
    shot with Sara's face largest and Mira's smallest, moved into a folder
    that adds Mira, must gain Mira without losing Sara; stealing the largest
    face regardless of whose it already is would do exactly that, silently,
    inside the bulk "Apply all" action.
    ponytail: likeness-ranked selection among the unassigned faces, add if the
    largest-unassigned-face fallback turns out to pick the wrong person often
    enough to matter.

    *faces*, when given, is every ``Face`` row of the picture, the no-face
    sentinel included, so a caller adding one person to many pictures reads
    them in one query instead of one per picture.

    Returns ``True`` when the picture changed. A picture already waiting for
    this person is unchanged, so it returns ``False`` without a refusal. A
    refusal is logged here, once per picture; applying a move calls
    :func:`_add_person` instead, and :func:`apply_reviews` logs every refusal
    of the batch in one line.
    """
    changed, why = _add_person(session, picture, character_id, faces=faces)
    if why is not None:
        logger.info(
            "Picture %s: %s, so person %s is not added.",
            picture.id,
            why,
            character_id,
        )
    return changed


def _add_person(
    session: Session,
    picture: Picture,
    character_id: int,
    *,
    faces: list[Face] | None = None,
) -> tuple[bool, Optional[str]]:
    """:func:`add_person`, also returning why a person could not be added.

    Returns ``(changed, reason)``. *reason* is ``None`` unless the person was
    refused, so a picture already waiting for this person reads as done.
    """
    if faces is None:
        faces = session.exec(
            select(Face).where(Face.picture_id == picture.id).order_by(Face.id)
        ).all()
    real = [f for f in faces if f.face_index != -1]
    if real:
        unassigned = [f for f in real if f.character_id is None]
        if not unassigned:
            # Every real face already names someone. Nothing here is spare to
            # give to a new person, and an addition must not take one that is
            # already spoken for.
            return False, "every face in the picture already names someone"
        best = max(unassigned, key=lambda f: (f.width or 0) * (f.height or 0))
        best.character_id = character_id
        session.add(best)
        return True, None
    if faces:
        # Extraction ran and found no real face in this picture at all.
        return False, "no face was found in the picture"
    if picture.pending_character_id == character_id:
        # Already waiting for this person: the addition is already true.
        return False, None
    if picture.pending_character_id is not None:
        # The one face the pending id will name is already spoken for.
        return False, "the picture is waiting to be linked to another person"
    # Extraction has not run yet: defer, the same way a drop-to-person import
    # and POST /characters/{id}/faces already do (Picture.pending_character_id
    # docstring; vault._process_pending_character_assignments consumes it).
    picture.pending_character_id = character_id
    session.add(picture)
    return True, None


_REMOVERS = {
    Facet.PROJECT: _remove_project,
    Facet.SET: _remove_set,
    Facet.PERSON: _remove_person,
}
_ADDERS = {
    Facet.PROJECT: _add_project,
    Facet.SET: _add_set,
    Facet.PERSON: _add_person,
}


def _apply_one(
    session: Session,
    picture: Picture,
    removals: tuple[tuple[Facet, str], ...],
    additions: tuple[tuple[Facet, str], ...],
) -> tuple[bool, list[str]]:
    """Apply one move's changes, or none of them when it changes a locked set
    or names an entity :func:`_resolve_entity_id` refuses.

    A move out of one set's folder into another's is one change of place:
    applying only the half the lock or the names allow would leave the picture
    in both sets, or in neither.

    Returns:
        ``(changed, reasons)``: whether the picture changed, and one sentence
        for each change that was refused. A change that is already true is
        neither, so it is not reported.
    """
    reasons: list[str] = []
    steps = []
    for verb, handlers, changes in (
        ("removed", _REMOVERS, removals),
        ("added", _ADDERS, additions),
    ):
        for facet, name in changes:
            entity_id, why = _resolve_entity_id(session, facet, name)
            if entity_id is None:
                reasons.append(
                    f'Nothing was changed: {facet.value} "{name}" could not be '
                    f"{verb}, as {why}."
                )
                continue
            refused = f'{facet.value.capitalize()} "{name}" was not {verb}'
            steps.append((handlers[facet], facet, name, entity_id, refused))
    locked = locked_set_ids(
        session,
        [entity_id for _, facet, _, entity_id, _ in steps if facet == Facet.SET],
    )
    if locked:
        logger.warning(
            "External-move reconciliation: the move of picture %s changes "
            "locked set(s) %s, whose membership cannot change, so none of it "
            "is applied.",
            picture.id,
            sorted(locked),
        )
        locked_names = sorted(
            {
                name
                for _, facet, name, entity_id, _ in steps
                if facet == Facet.SET and entity_id in locked
            }
        )
        reasons.extend(
            f'Nothing was changed: set "{name}" is locked.' for name in locked_names
        )
    if reasons:
        return False, reasons
    changed = False
    for handler, _facet, _name, entity_id, refused in steps:
        if handler is _add_person:
            step_changed, why = _add_person(session, picture, entity_id)
        else:
            step_changed, why = handler(session, picture, entity_id), None
        changed = step_changed or changed
        if why is not None:
            reasons.append(f"{refused}: {why}.")
    return changed, reasons


def _resolve_review_picture_ids(session: Session, review_ids: list[int]) -> list[int]:
    ids: list[int] = []
    for chunk in chunked(review_ids):
        rows = session.exec(
            select(ExternalMoveReview.picture_id).where(
                ExternalMoveReview.id.in_(chunk)
            )
        ).all()
        ids.extend(int(pid) for pid in rows)
    return ids


def _apply_or_dismiss(
    session: Session,
    review_ids: list[int],
    apply_changes: bool,
    image_root: Optional[str] = None,
) -> tuple[list[int], list[dict]]:
    """The recorded work: reconcile fresh, optionally apply, always clear the rows.

    Returns:
        ``(changed_picture_ids, skipped)``. ``skipped`` holds one
        ``{"review_id", "reasons"}`` for each review with a change that was
        refused: by :func:`_resolve_entity_id` (a set or person name that is
        not unique, or a tag) or because the move changes a locked set, either
        of which refuses all of it, by :func:`_add_person` (no face left for
        the person), or because the picture is in the Scrapheap. A review that
        made its other changes is in both lists. The harmless
        ``NONE``/``OFF_LAYOUT`` case has nothing to apply and is never
        skipped. The row is cleared from the queue either way, because it was
        explicitly acted on by id; the caller reports the skip rather than
        letting an apply that did only part of a move, or none of it, look
        identical to one that worked.
    """
    reviews: list[ExternalMoveReview] = []
    for chunk in chunked(review_ids):
        reviews.extend(
            session.exec(
                select(ExternalMoveReview).where(ExternalMoveReview.id.in_(chunk))
            ).all()
        )
    changed_ids: list[int] = []
    skipped: list[dict] = []
    if apply_changes and reviews:
        classified = _classify(session, reviews, image_root)
        pictures: dict = {}
        for chunk in chunked(sorted({r.picture_id for r in reviews})):
            for pic in session.exec(select(Picture).where(Picture.id.in_(chunk))).all():
                if pic.id is not None:
                    pictures[int(pic.id)] = pic
        for review in reviews:
            reconciled, _facets = classified[review.id]
            if reconciled is None or not (reconciled.removals or reconciled.additions):
                continue
            # _classify read this picture, or *reconciled* would be None.
            picture = pictures[review.picture_id]
            if picture.deleted:
                skipped.append({"review_id": review.id, "reasons": [_IN_SCRAPHEAP]})
                continue
            changed, reasons = _apply_one(
                session, picture, reconciled.removals, reconciled.additions
            )
            if changed:
                changed_ids.append(int(picture.id))
            if reasons:
                skipped.append({"review_id": review.id, "reasons": reasons})
    for review in reviews:
        session.delete(review)
    if changed_ids or reviews:
        session.flush()
    return sorted(set(changed_ids)), skipped


def apply_reviews(vault: "Vault", review_ids: list[int], **request_context) -> dict:
    """Apply the given pending reviews and clear them from the queue.

    Reconciliation is recomputed fresh inside the same DB-queue slot as the
    mutation, never trusted from an earlier GET - a picture whose memberships
    changed in between is applied against what is true now.

    Returns ``applied_picture_ids``, ``skipped_moves`` (see
    :func:`_apply_or_dismiss`) and ``skipped_review_ids``, the review ids of
    ``skipped_moves``, kept for clients that read only the ids.
    """
    ids = sorted({int(r) for r in review_ids if r is not None})
    if not ids:
        return {
            "applied_picture_ids": [],
            "skipped_review_ids": [],
            "skipped_moves": [],
        }

    def work(session: Session) -> tuple[list[int], list[dict]]:
        return _apply_or_dismiss(
            session, ids, apply_changes=True, image_root=vault.image_root
        )

    (changed_ids, skipped), _ = operation_log_service.run_recorded_metadata_task(
        vault,
        work,
        op_type=OP_EXTERNAL_MOVE_RECONCILE,
        picture_ids=[],
        resolve_picture_ids=lambda session: _resolve_review_picture_ids(session, ids),
        summary=f"Reconciled {len(ids)} move(s) made outside PixlStash",
        **request_context,
    )
    if skipped:
        logger.warning(
            "External-move reconciliation: %d review(s) were cleared from the "
            "queue with changes not made, by review id: %s",
            len(skipped),
            {entry["review_id"]: entry["reasons"] for entry in skipped},
        )
    return {
        "applied_picture_ids": changed_ids,
        "skipped_review_ids": [entry["review_id"] for entry in skipped],
        "skipped_moves": skipped,
    }


def dismiss_reviews_in_session(session: Session, review_ids: list[int]) -> list[int]:
    """Drop the given pending reviews without changing any assignment."""
    ids = sorted({int(r) for r in review_ids if r is not None})
    if not ids:
        return []
    _apply_or_dismiss(session, ids, apply_changes=False)
    session.commit()
    return ids


def dismiss_reviews(vault: "Vault", review_ids: list[int]) -> dict:
    """Vault wrapper for :func:`dismiss_reviews_in_session`."""
    dismissed = vault.db.run_task(dismiss_reviews_in_session, review_ids)
    return {"dismissed_review_ids": dismissed or []}
