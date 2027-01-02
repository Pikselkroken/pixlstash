"""Character-likeness scoring: face↔reference similarity via InsightFace embeddings.

Split out of the former ``pixlstash.picture_scoring`` module (Backend Refactor
Phase 2 §4.6). Smart-score computation lives in the sibling
:mod:`pixlstash.scoring.smart_score`. Import the public names from
:mod:`pixlstash.scoring`.
"""

import struct
import time
from collections import defaultdict
from datetime import datetime, timezone

import numpy as np
from sqlalchemy import Select, asc, desc, exists, func, text
from sqlalchemy.orm import aliased
from sqlmodel import Session, case, or_, select

from pixlstash.db_models import (
    DEFAULT_SMART_SCORE_PENALIZED_TAGS,
    DEFAULT_SMART_SCORE_PENALIZED_TAG_WEIGHT,
    Face,
    Picture,
    PictureSetMember,
    Tag,
)
from pixlstash.db_models.picture import AssignmentScope
from pixlstash.services.face_clusters import (
    comparable_faces,
    model_pack_of,
    reference_cluster_faces,
)
from pixlstash.utils.quality.smart_score_utils import smart_score_penalised_tags
from pixlstash.utils.query.predicate_filter import numeric_id
from pixlstash.utils.service.filter_helpers import combine_likeness_scores
from pixlstash.utils.service.scope_table import scope_id_subquery
from pixlstash.utils.serialization_utils import safe_model_dict
from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)


def select_reference_faces_for_character(
    session: Session,
    character_id: int,
    max_refs: int = 10,
    model_pack: str | None = None,
) -> list[Face]:
    """Select reference faces for a character using simple, deterministic rules.

    With a reference cluster (``services/face_clusters.py``) the references
    are the person's faces on it, most central first, and none while all of
    them are of another pack than *model_pack*. Without one: 5-star
    pictures, then 4-star, then the rest, oldest first.

    Args:
        session: Database session to query faces and pictures.
        character_id: Character id to select reference faces for.
        max_refs: Maximum number of reference faces to return.
        model_pack: The active InsightFace pack. Faces of another pack are left
            out before the limits apply, so they take no reference's place;
            faces that record no pack stay only while none of the person's
            faces records one, as in ``comparable_faces``.

    Returns:
        A list of Face objects to use as reference faces.
    """

    chosen = reference_cluster_faces(session, character_id, max_refs, model_pack)
    if chosen:
        return chosen
    if model_pack and reference_cluster_faces(session, character_id, max_refs):
        # The face refresh has not reached the cluster yet; faces outside it
        # may be another identity, so they do not stand in for it.
        return []

    min_refs = min(5, max_refs)

    base_query = (
        select(Face, Picture)
        .join(Picture, Face.picture_id == Picture.id)
        .where(
            Face.character_id == character_id,
            Face.features.is_not(None),
            Picture.deleted.is_(False),
        )
    )
    if (
        model_pack
        and session.exec(
            base_query.where(Face.model_pack.is_not(None)).limit(1)
        ).first()
    ):
        base_query = base_query.where(Face.model_pack == model_pack)

    rows = session.exec(
        base_query.where(Picture.score >= 5)
        .order_by(Picture.created_at.asc(), Picture.id.asc())
        .limit(max_refs)
    ).all()

    logger.debug(
        "[reference_faces] character_id=%s target_count=%s five_star_rows=%s",
        character_id,
        max_refs,
        len(rows),
    )

    representatives = [face for face, _ in rows]
    if len(representatives) >= max_refs:
        return representatives

    selected_face_ids = {face.id for face in representatives if face is not None}
    selected_picture_ids = {
        face.picture_id for face in representatives if face is not None
    }

    remaining_rows = session.exec(
        base_query.where(Picture.score >= 4)
        .where(~Picture.id.in_(selected_picture_ids))
        .order_by(Picture.created_at.asc(), Picture.id.asc())
        .limit(max_refs - len(representatives))
    ).all()
    logger.debug(
        "[reference_faces] character_id=%s four_five_rows=%s selected_pictures=%s",
        character_id,
        len(remaining_rows),
        len(selected_picture_ids),
    )
    if remaining_rows:
        for face, _ in remaining_rows:
            if len(representatives) >= max_refs:
                break
            if face.id in selected_face_ids:
                continue
            selected_face_ids.add(face.id)
            representatives.append(face)

    if len(representatives) >= min_refs:
        return representatives

    remaining_rows = session.exec(
        base_query.where(~Picture.id.in_(selected_picture_ids))
    ).all()
    logger.debug(
        "[reference_faces] character_id=%s remaining_rows=%s selected_pictures=%s",
        character_id,
        len(remaining_rows),
        len(selected_picture_ids),
    )
    if remaining_rows:
        penalised_tags = smart_score_penalised_tags(
            None,
            DEFAULT_SMART_SCORE_PENALIZED_TAGS,
            default_weight=DEFAULT_SMART_SCORE_PENALIZED_TAG_WEIGHT,
        )
        penalised_tag_set = {
            str(tag).strip().lower() for tag in penalised_tags.keys() if tag
        }
        tag_weights = defaultdict(float)
        if penalised_tag_set:
            tag_rows = session.exec(
                select(Tag.picture_id, Tag.tag)
                .where(
                    Tag.picture_id.in_(
                        select(Face.picture_id).where(Face.character_id == character_id)
                    )
                )
                .where(Tag.tag.is_not(None))
                .where(func.lower(Tag.tag).in_(penalised_tag_set))
            ).all()
            for pic_id, tag in tag_rows or []:
                if not tag:
                    continue
                tag_weights[pic_id] += penalised_tags.get(tag.strip().lower(), 0.0)

        remaining_rows.sort(
            key=lambda row: (
                tag_weights.get(row[1].id, 0.0),
                row[1].created_at or datetime.max.replace(tzinfo=timezone.utc),
                row[1].id,
                row[0].id or 0,
            )
        )
        logger.debug(
            "[reference_faces] character_id=%s penalised_tags=%s",
            character_id,
            len(tag_weights),
        )
        for face, _ in remaining_rows:
            if len(representatives) >= min_refs:
                break
            if face.id in selected_face_ids:
                continue
            selected_face_ids.add(face.id)
            representatives.append(face)

    if len(representatives) >= min_refs:
        return representatives

    fallback_row = session.exec(
        base_query.order_by(
            desc(Picture.score), Picture.created_at.asc(), Picture.id
        ).limit(1)
    ).first()
    if fallback_row:
        fallback_face = fallback_row[0]
        if fallback_face and fallback_face.id not in selected_face_ids:
            representatives.append(fallback_face)

    logger.debug(
        "[reference_faces] character_id=%s final_faces=%s",
        character_id,
        len(representatives),
    )

    return representatives


def compute_character_likeness_for_faces(
    reference_faces: list[Face],
    candidate_faces: list[Face],
    combine: str = "softmax",
) -> dict[int, float]:
    """Compute likeness scores for candidate faces against reference faces.

    Args:
        reference_faces: Reference faces to compare against.
        candidate_faces: Candidate faces to score.
        combine: How to aggregate each candidate face's cosine similarity
            across the character's multiple reference faces.

            - ``"softmax"`` (default): the legacy softmax-weighted average
              (alpha=5), which leans toward the best-matching reference faces.
              This is the behaviour every existing caller relied on, so it stays
              the default and their scores are unchanged.
            - ``"mean"`` / ``"max"`` / ``"min"`` / ``"harmonic_mean"`` /
              ``"geometric_mean"``: reduce across reference faces via
              :func:`combine_likeness_scores`. ``"max"`` scores a face on its
              single best-matching reference (lenient), ``"min"`` requires
              matching every reference (strict), ``"mean"`` is the plain average.

    Returns:
        A mapping of face_id to likeness score.
    """

    if not reference_faces or not candidate_faces:
        return {}

    ref_arrs = []
    for ref_face in reference_faces:
        if ref_face.features is None:
            continue
        ref_arr = np.frombuffer(ref_face.features, dtype=np.float32)
        if ref_arr.size == 0:
            continue
        ref_arrs.append(ref_arr)

    if not ref_arrs:
        return {}

    face_vectors = []
    face_ids = []
    for face in candidate_faces:
        if face.features is None:
            continue
        arr_face = np.frombuffer(face.features, dtype=np.float32)
        if arr_face.size == 0:
            continue
        face_vectors.append(arr_face)
        face_ids.append(face.id)

    if not face_vectors:
        return {}

    cand = np.stack(face_vectors)
    ref = np.stack(ref_arrs)
    cand_norm = cand / np.maximum(np.linalg.norm(cand, axis=1, keepdims=True), 1e-8)
    ref_norm = ref / np.maximum(np.linalg.norm(ref, axis=1, keepdims=True), 1e-8)
    # (N_cand, N_ref) per-candidate, per-reference cosine similarity.
    sims = np.clip(cand_norm @ ref_norm.T, -1.0, 1.0)

    if combine == "softmax":
        alpha = 5.0
        weights = np.exp(alpha * sims)
        denom = np.sum(weights, axis=1, keepdims=True)
        denom = np.where(denom == 0, 1.0, denom)
        per_candidate = np.sum(weights * sims, axis=1) / denom.squeeze(1)
    else:
        # combine_likeness_scores reduces across axis 0; we want to reduce across
        # reference faces (axis 1), so transpose to (N_ref, N_cand) and it
        # returns one score per candidate face.
        per_candidate = combine_likeness_scores(sims.T, combine)

    return {
        face_id: float(likeness)
        for face_id, likeness in zip(face_ids, per_candidate, strict=False)
    }


def match_faces_to_characters(
    session: Session,
    faces: list[Face],
    character_ids: list[int],
) -> dict[int, int]:
    """Say which of one picture's *faces* is which of *character_ids*.

    Liberal on purpose: the run loaded these people, so they are in it. Each
    person is scored against every face that names nobody yet, by likeness to
    their reference faces of that face's model pack (embeddings of two packs
    are not comparable), and the strongest pair is taken first, then the
    strongest of what is left, and so on: the obvious face settles its person
    and the less obvious ones take what remains. A person gets at most one
    face, a face at most one person, and a person some face already names is
    left out.

    Whoever is still without a face (no reference faces of a face's pack to
    score, or no face with features left) takes the largest face nobody took,
    in turn, until the people or the faces run out.

    Args:
        session: Database session to read reference faces with.
        faces: The picture's real faces (no ``face_index == -1`` sentinel).
        character_ids: The people the picture is of.

    Returns:
        face id -> character id, for the faces to assign.
    """
    named = {face.character_id for face in faces if face.character_id is not None}
    people = [cid for cid in dict.fromkeys(character_ids) if cid not in named]
    free = [face for face in faces if face.character_id is None]
    candidates = [face for face in free if face.features]
    scored = []
    for character_id in people:
        for pack in {face.model_pack for face in candidates}:
            likeness = compute_character_likeness_for_faces(
                comparable_faces(
                    select_reference_faces_for_character(
                        session, character_id, model_pack=pack
                    ),
                    pack,
                ),
                [face for face in candidates if face.model_pack == pack],
            )
            scored.extend(
                (score, character_id, face_id) for face_id, score in likeness.items()
            )

    pairs: dict[int, int] = {}
    for _score, character_id, face_id in sorted(scored, reverse=True):
        if face_id not in pairs and character_id not in pairs.values():
            pairs[face_id] = character_id

    left_people = [cid for cid in people if cid not in pairs.values()]
    left_faces = sorted(
        (face for face in free if face.id not in pairs),
        key=lambda face: (face.width or 0) * (face.height or 0),
        reverse=True,
    )
    for character_id, face in zip(left_people, left_faces):
        pairs[face.id] = character_id
    return pairs


def find_pictures_by_character_likeness(
    server,
    character_id,
    reference_character_id,
    offset,
    limit,
    descending,
    candidate_ids=None,
):
    """List pictures by likeness to a character.

    Args:
        server: The server object.
        character_id: Character id to filter pictures by (or "ALL" or "UNASSIGNED").
        reference_character_id: Character id to use as reference for likeness scoring.
        offset: The number of items to skip before starting to collect the result set.
        limit: The maximum number of items to return.
        descending: Whether to sort in descending order.
        candidate_ids: Optional list of candidate picture ids to filter by.
    """
    reference_character_id = int(reference_character_id)

    timing_start = time.perf_counter()

    active_pack = model_pack_of(server.vault)
    reference_faces = comparable_faces(
        server.vault.db.run_immediate_read_task(
            select_reference_faces_for_character,
            reference_character_id,
            10,
            model_pack=active_pack,
        ),
        active_pack,
    )
    timing_after_refs = time.perf_counter()

    if not reference_faces:
        logger.warning("No reference faces found for character id=%s", character_id)
        return []

    def get_all_faces(session, character_id, candidate_ids=None):
        query = select(Face).join(Picture, Face.picture_id == Picture.id)
        if character_id == "ALL" or character_id is None:
            pass
        elif character_id == "UNASSIGNED":
            query = query.where(Face.character_id.is_(None))
        else:
            person_id = numeric_id(character_id)
            if person_id is None:
                return []
            query = query.where(Face.character_id == person_id)
        if candidate_ids is not None:
            if not candidate_ids:
                return []
            query = query.where(
                Face.picture_id.in_(
                    scope_id_subquery(
                        session, candidate_ids, name="_pixlstash_likeness_candidate_ids"
                    )
                )
            )
        return session.exec(query).all()

    candidate_faces = server.vault.db.run_immediate_read_task(
        get_all_faces, character_id, candidate_ids
    )
    timing_after_candidates = time.perf_counter()
    if not candidate_faces:
        logger.warning("No unassigned faces found")
        return []

    character_likeness_map = compute_character_likeness_for_faces(
        reference_faces,
        [
            face
            for face in candidate_faces
            if face.model_pack in (reference_faces[0].model_pack, active_pack)
        ],
    )
    timing_after_likeness = time.perf_counter()

    picture_likeness_map = {}
    for face in candidate_faces:
        pic_id = face.picture_id
        likeness = character_likeness_map.get(face.id, 0.0)
        if pic_id not in picture_likeness_map:
            picture_likeness_map[pic_id] = likeness
        else:
            picture_likeness_map[pic_id] = max(picture_likeness_map[pic_id], likeness)

    sorted_ids = sorted(
        picture_likeness_map.items(),
        key=lambda item: item[1],
        reverse=descending,
    )
    sorted_ids = [pid for pid, _ in sorted_ids]

    if character_id == "UNASSIGNED" and sorted_ids:

        def filter_unassigned_ids(session: Session, picture_ids: list[int]):
            if not picture_ids:
                return []
            assigned_faces = exists(
                select(Face.id).where(
                    Face.picture_id == Picture.id,
                    Face.character_id.is_not(None),
                )
            )
            in_set = exists(
                select(PictureSetMember.picture_id).where(
                    PictureSetMember.picture_id == Picture.id
                )
            )
            rows = session.exec(
                select(Picture.id)
                .where(
                    Picture.id.in_(
                        scope_id_subquery(
                            session,
                            picture_ids,
                            name="_pixlstash_likeness_unassigned_ids",
                        )
                    )
                )
                .where(~assigned_faces)
                .where(~in_set)
                .where(Picture.deleted.is_(False))
            ).all()
            return [row for row in rows]

        eligible_ids = set(
            server.vault.db.run_immediate_read_task(filter_unassigned_ids, sorted_ids)
        )
        sorted_ids = [pid for pid in sorted_ids if pid in eligible_ids]

    selected_ids = sorted_ids[offset : offset + limit]
    if not selected_ids:
        return []

    candidate_pics = server.vault.db.run_immediate_read_task(
        Picture.find,
        id=selected_ids,
        select_fields=Picture.metadata_fields(),
    )
    timing_after_fetch = time.perf_counter()

    logger.debug(
        "[LIKELINESS TIMING] refs=%.3fms candidates=%.3fms likeness=%.3fms fetch=%.3fms total=%.3fms",
        (timing_after_refs - timing_start) * 1000.0,
        (timing_after_candidates - timing_after_refs) * 1000.0,
        (timing_after_likeness - timing_after_candidates) * 1000.0,
        (timing_after_fetch - timing_after_likeness) * 1000.0,
        (timing_after_fetch - timing_start) * 1000.0,
    )

    pic_map = {pic.id: pic for pic in candidate_pics}
    results = []
    for pic_id in selected_ids:
        pic = pic_map.get(pic_id)
        if not pic:
            continue
        pic_dict = safe_model_dict(pic)
        pic_dict["character_likeness"] = max(0.0, picture_likeness_map.get(pic_id, 0.0))
        results.append(pic_dict)

    return results


def pack_reference_blobs(reference_faces: list) -> bytes | None:
    """Pack reference face feature vectors into a binary blob for the character_face_likeness SQL function.

    Args:
        reference_faces: List of Face objects whose features will be packed.

    Returns:
        Bytes object with header (n_refs, vec_size as little-endian int32) followed by
        pre-normalised float32 vectors concatenated, or None if no valid features found.
    """
    vecs = []
    for face in reference_faces:
        if face.features is None:
            continue
        arr = np.frombuffer(face.features, dtype=np.float32)
        if arr.size == 0:
            continue
        vecs.append(arr)
    if not vecs:
        return None
    vec_size = vecs[0].size
    vecs = [v for v in vecs if v.size == vec_size]
    if not vecs:
        return None
    matrix = np.stack(vecs).astype(np.float32)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms = np.where(norms < 1e-8, 1.0, norms)
    matrix_norm = (matrix / norms).astype(np.float32)
    header = struct.pack("<ii", len(vecs), vec_size)
    return header + matrix_norm.tobytes()


def _scoped_stack_leader_clause(
    character_id, candidate_scope: Select | None, visible_characters=None
):
    """Build the scoped-leader stack-collapse clause for CHARACTER_LIKENESS queries.

    A stack is represented by its best-ranked live member *inside the filtered
    scope*, not dropped when its global position-0 leader is out of scope (e.g.
    the leader has no face for the viewed character while a child does). Shared
    by the list and count queries so the two can never drift.

    Delegates to ``Picture.stack_leader_filter``, the single implementation of
    that rule. This used to be a private correlated sibling ``EXISTS``, and with
    a candidate list that shape walked the whole ``IN`` list once per face row:
    4.96 s for the Unassigned count on a 12k-picture library, 0.01 s here
    (#2869).

    The scope is: has a Face row satisfying the same character filter the outer
    query applies, and (when ``candidate_scope`` is given) is in the candidate
    set - the candidate list carries token-scope narrowing, so omitting it
    would let a share-scoped stack be represented by an out-of-scope sibling.

    Args:
        character_id: Character filter (int, None/""/"ALL", or "UNASSIGNED").
        candidate_scope: Optional picture-id restriction (token scope /
            filters), as a SELECT of ids.
        visible_characters: From :func:`_visible_characters`: for "UNASSIGNED",
            the characters whose faces count as named; None counts every one.

    Returns:
        A SQLAlchemy boolean clause to apply with ``.where()``.
    """
    # Fresh aliases: a bare ``Face`` would correlate to the outer
    # ``FROM face JOIN picture`` instead of the member being ranked.
    member_face = aliased(Face)
    if character_id == "UNASSIGNED":
        named_face = aliased(Face)
        named_face_query = select(named_face.id).where(
            named_face.picture_id == Picture.id,
            named_face.character_id.is_not(None),
        )
        if visible_characters is not None:
            named_face_query = named_face_query.where(
                named_face.character_id.in_(visible_characters)
            )
        scope = [
            exists(
                select(member_face.id).where(
                    member_face.picture_id == Picture.id,
                    member_face.character_id.is_(None),
                )
            ),
            ~exists(named_face_query),
        ]
    elif character_id is not None and character_id != "" and character_id != "ALL":
        scope = [
            exists(
                select(member_face.id).where(
                    member_face.picture_id == Picture.id,
                    member_face.character_id == int(character_id),
                )
            )
        ]
    else:
        scope = [
            exists(select(member_face.id).where(member_face.picture_id == Picture.id))
        ]
    if candidate_scope is not None:
        scope.append(Picture.id.in_(candidate_scope))
    return Picture.stack_leader_filter(scope)


def _visible_characters(session: Session, assignment_scope: AssignmentScope | None):
    """Return the characters whose faces make a picture assigned, for ``.in_()``.

    ``None`` for the owner and a whole-library token: every named face counts.
    For a scoped token only the faces of characters it can see count, as in
    ``Picture.build_unassigned_conditions``, so the likeness sort's No
    character view lists what the default sort lists for that token.
    """
    if assignment_scope is None:
        return None
    return scope_id_subquery(
        session,
        assignment_scope.character_ids,
        name="_pixlstash_visible_character_ids",
    )


def find_pictures_by_character_likeness_sql(
    server,
    character_id,
    reference_character_id,
    offset: int,
    limit: int,
    descending: bool,
    candidate_ids: list[int] | None = None,
    deleted_only: bool = False,
    stack_leaders_only: bool = False,
    use_cache: bool = False,
    return_ranking: bool = False,
    assignment_scope: AssignmentScope | None = None,
) -> list:
    """List pictures by character likeness using SQL ORDER BY with LIMIT/OFFSET.

    Uses the character_face_likeness SQLite scalar function so sorting and pagination
    happen entirely at the SQL layer, enabling the fast grid streaming path.

    Args:
        server: The server object.
        character_id: Character id to filter candidate faces by (int, None/"ALL", or "UNASSIGNED").
        reference_character_id: Character whose reference faces define the likeness target.
        offset: Number of rows to skip.
        limit: Maximum number of rows to return.
        descending: If True, highest-likeness pictures come first.
        candidate_ids: Optional list of picture ids to restrict the search to.
        deleted_only: If True, restrict to deleted (scrapheap) pictures only.
        stack_leaders_only: If True, collapse each stack to one representative
            using scoped-leader semantics (see _scoped_stack_leader_clause).
        use_cache: If True, rank the whole candidate set once through the
            vault's ``likeness_rankings`` cache and slice the page out of it,
            so the pages and count of one grid load share one ranking (#2870).
        return_ranking: With ``use_cache``, return the whole cached
            ``[(picture_id, likeness), ...]`` list instead of a page; see
            :func:`character_likeness_ranking`.
        assignment_scope: For "UNASSIGNED", what a scoped token can see (see
            :func:`_visible_characters`); None for the owner.

    Returns:
        List of picture metadata dicts with a "character_likeness" field added,
        or the ranking list when ``return_ranking`` is set.
    """
    reference_character_id = int(reference_character_id)
    timing_start = time.perf_counter()

    active_pack = model_pack_of(server.vault)
    reference_faces = comparable_faces(
        server.vault.db.run_immediate_read_task(
            select_reference_faces_for_character,
            reference_character_id,
            10,
            model_pack=active_pack,
        ),
        active_pack,
    )
    if not reference_faces:
        logger.warning(
            "No reference faces found for character id=%s", reference_character_id
        )
        return []

    refs_blob = pack_reference_blobs(reference_faces)
    if refs_blob is None:
        logger.warning(
            "No valid reference face features for character id=%s",
            reference_character_id,
        )
        return []

    timing_after_refs = time.perf_counter()

    # A face of another pack scores as a face without features does:
    # embeddings of two packs are not comparable. References that record
    # no pack are compared with faces of the active pack too.
    features = case(
        (
            or_(
                Face.model_pack == reference_faces[0].model_pack,
                Face.model_pack == active_pack,
            ),
            Face.features,
        )
    )

    def run_query(session: Session):
        visible_characters = _visible_characters(session, assignment_scope)
        candidate_scope = (
            None
            if candidate_ids is None
            else scope_id_subquery(
                session, candidate_ids, name="_pixlstash_likeness_candidate_ids"
            )
        )
        max_likeness = func.max(
            func.character_face_likeness(features, refs_blob)
        ).label("likeness_score")
        order_expr = (
            desc(text("likeness_score")) if descending else asc(text("likeness_score"))
        )
        deleted_filter = (
            Picture.deleted.is_(True) if deleted_only else Picture.deleted.is_(False)
        )
        query = (
            select(Face.picture_id, max_likeness)
            .join(Picture, Face.picture_id == Picture.id)
            .where(deleted_filter)
            .group_by(Face.picture_id)
            # Picture id breaks ties, so pages of one ranking agree on order.
            .order_by(order_expr, asc(Face.picture_id))
        )
        if not use_cache:
            query = query.limit(limit).offset(offset)
        if stack_leaders_only:
            query = query.where(
                _scoped_stack_leader_clause(
                    character_id, candidate_scope, visible_characters
                )
            )
        if character_id == "UNASSIGNED":
            other_face = aliased(Face)
            named_face_query = select(other_face.id).where(
                other_face.picture_id == Face.picture_id,
                other_face.character_id.is_not(None),
            )
            if visible_characters is not None:
                named_face_query = named_face_query.where(
                    other_face.character_id.in_(visible_characters)
                )
            query = query.where(Face.character_id.is_(None))
            query = query.where(~exists(named_face_query.correlate(Face)))
        elif character_id is not None and character_id != "" and character_id != "ALL":
            query = query.where(Face.character_id == int(character_id))
        if candidate_scope is not None:
            query = query.where(Face.picture_id.in_(candidate_scope))
        return session.exec(query).all()

    if use_cache:
        # Keyed on every ranking input; the reference blob stands in for the
        # reference faces, so a changed reference set is a different key.
        # Their pack and the active pack decide which faces run_query scores.
        key = (
            refs_blob,
            reference_faces[0].model_pack,
            active_pack,
            character_id,
            bool(descending),
            bool(deleted_only),
            bool(stack_leaders_only),
            frozenset(candidate_ids) if candidate_ids is not None else None,
            assignment_scope.character_ids if assignment_scope is not None else None,
        )
        ranking = server.vault.likeness_rankings.get_or_compute(
            key,
            lambda: [
                (int(row[0]), float(row[1]))
                for row in server.vault.db.run_immediate_read_task(run_query)
            ],
        )
        if return_ranking:
            return ranking
        rows = ranking[offset : offset + limit]
    else:
        rows = server.vault.db.run_immediate_read_task(run_query)
    timing_after_query = time.perf_counter()

    if not rows:
        return []

    selected_ids = [row[0] for row in rows]
    likeness_by_pic = {row[0]: float(row[1]) for row in rows}

    candidate_pics = server.vault.db.run_immediate_read_task(
        Picture.find,
        id=selected_ids,
        select_fields=Picture.metadata_fields(),
        only_deleted=deleted_only,
    )
    timing_after_fetch = time.perf_counter()

    logger.debug(
        "[LIKENESS SQL TIMING] refs=%.3fms query=%.3fms fetch=%.3fms total=%.3fms",
        (timing_after_refs - timing_start) * 1000.0,
        (timing_after_query - timing_after_refs) * 1000.0,
        (timing_after_fetch - timing_after_query) * 1000.0,
        (timing_after_fetch - timing_start) * 1000.0,
    )

    pic_map = {pic.id: pic for pic in candidate_pics}
    results = []
    for pic_id in selected_ids:
        pic = pic_map.get(pic_id)
        if not pic:
            continue
        pic_dict = safe_model_dict(pic)
        pic_dict["character_likeness"] = max(0.0, likeness_by_pic.get(pic_id, 0.0))
        results.append(pic_dict)

    return results


def character_likeness_ranking(
    server,
    character_id,
    reference_character_id,
    descending: bool,
    candidate_ids: list[int] | None = None,
    deleted_only: bool = False,
    stack_leaders_only: bool = False,
    assignment_scope: AssignmentScope | None = None,
) -> list[tuple[int, float]]:
    """Return the whole cached likeness ranking the stream pages slice.

    Same arguments as :func:`find_pictures_by_character_likeness_sql`.

    Returns:
        ``(picture_id, likeness)`` pairs in ranking order; empty when the
        reference character has no usable reference faces. Do not mutate it.
    """
    return find_pictures_by_character_likeness_sql(
        server,
        character_id,
        reference_character_id,
        0,
        0,
        descending,
        candidate_ids=candidate_ids,
        deleted_only=deleted_only,
        stack_leaders_only=stack_leaders_only,
        use_cache=True,
        return_ranking=True,
        assignment_scope=assignment_scope,
    )


def count_pictures_by_character_likeness(
    server,
    character_id,
    candidate_ids: list[int] | None = None,
    deleted_only: bool = False,
    stack_leaders_only: bool = False,
    assignment_scope: AssignmentScope | None = None,
) -> int:
    """Count pictures that would be returned by a CHARACTER_LIKENESS sort query.

    Does not require the reference character or likeness scoring - it simply counts
    distinct picture_ids matching the character and candidate filters.

    Args:
        server: The server object.
        character_id: Character id filter (int, None/"ALL", or "UNASSIGNED").
        candidate_ids: Optional list of picture ids to restrict the count to.
        deleted_only: If True, restrict to deleted (scrapheap) pictures only.
        stack_leaders_only: If True, collapse each stack to one representative
            using scoped-leader semantics (see _scoped_stack_leader_clause), so
            the count matches what find_pictures_by_character_likeness_sql yields.
        assignment_scope: For "UNASSIGNED", what a scoped token can see (see
            :func:`_visible_characters`); None for the owner.

    Returns:
        Total number of distinct matching pictures.
    """

    def run_count(session: Session) -> int:
        visible_characters = _visible_characters(session, assignment_scope)
        candidate_scope = (
            None
            if candidate_ids is None
            else scope_id_subquery(
                session, candidate_ids, name="_pixlstash_likeness_candidate_ids"
            )
        )
        deleted_filter = (
            Picture.deleted.is_(True) if deleted_only else Picture.deleted.is_(False)
        )
        query = (
            select(func.count(func.distinct(Face.picture_id)))
            .join(Picture, Face.picture_id == Picture.id)
            .where(deleted_filter)
        )
        if stack_leaders_only:
            query = query.where(
                _scoped_stack_leader_clause(
                    character_id, candidate_scope, visible_characters
                )
            )
        if character_id == "UNASSIGNED":
            inner_face = aliased(Face)
            named_face_query = select(inner_face.id).where(
                inner_face.picture_id == Face.picture_id,
                inner_face.character_id.is_not(None),
            )
            if visible_characters is not None:
                named_face_query = named_face_query.where(
                    inner_face.character_id.in_(visible_characters)
                )
            query = query.where(Face.character_id.is_(None))
            query = query.where(~exists(named_face_query.correlate(Face)))
        elif character_id is not None and character_id != "" and character_id != "ALL":
            query = query.where(Face.character_id == int(character_id))
        if candidate_scope is not None:
            query = query.where(Face.picture_id.in_(candidate_scope))
        result = session.exec(query).first()
        return int(result) if result is not None else 0

    return server.vault.db.run_immediate_read_task(run_count)
