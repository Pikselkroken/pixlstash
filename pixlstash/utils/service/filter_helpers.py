"""Shared filter helpers for picture query construction."""

from typing import Iterable, Mapping

from fastapi import HTTPException
from sqlalchemy import exists, select
from sqlalchemy.orm import aliased
from sqlmodel import Session
import numpy as np

from pixlstash.database import OCR_TEXT_MATCH_WEIGHT, SEARCH_MATCH_FLOORS
from pixlstash.db_models import (
    CharacterProjectMember,
    Face,
    Picture,
    PictureProjectMember,
    PictureSetMember,
    PictureSetProjectMember,
)
from pixlstash.db_models.picture import AssignmentScope
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.field_allowlist import PICTURE_CROSS_OBJECT_FIELDS
from pixlstash.utils.service.scope_table import scope_id_subquery
from pixlstash.utils.watermark import request_requires_metadata_strip

logger = get_logger(__name__)

VALID_COMBINE_MODES: frozenset[str] = frozenset(
    {"mean", "max", "min", "harmonic_mean", "geometric_mean"}
)


def combine_likeness_scores(scores: np.ndarray, combine: str) -> np.ndarray:
    """Combine per-query similarity scores across multiple query images.

    Args:
        scores: Shape ``(Q, N)`` - Q query images, N candidates.  For a
            single query pass shape ``(1, N)``; the result is still ``(N,)``.
        combine: One of ``"mean"``, ``"max"``, ``"min"``,
            ``"harmonic_mean"``, or ``"geometric_mean"``.

    Returns:
        Shape ``(N,)`` combined scores in the same range as the input.
    """
    if scores.shape[0] == 1:
        return scores[0]

    if combine == "max":
        return scores.max(axis=0)
    if combine == "min":
        return scores.min(axis=0)

    # For harmonic and geometric mean, shift to (0, 1] to ensure positivity.
    # Cosine similarities are in [-1, 1]; (x + 1) / 2 maps them to [0, 1].
    if combine in ("harmonic_mean", "geometric_mean"):
        shifted = (scores + 1.0) / 2.0  # (Q, N) in [0, 1]
        shifted = np.maximum(shifted, 1e-10)
        if combine == "geometric_mean":
            combined_shifted = np.exp(np.log(shifted).mean(axis=0))
        else:  # harmonic_mean
            combined_shifted = 1.0 / (1.0 / shifted).mean(axis=0)
        return combined_shifted * 2.0 - 1.0  # unshift back to [-1, 1]

    # Default: arithmetic mean
    return scores.mean(axis=0)


def text_search_arguments(vault, request, query: str) -> dict:
    """The ``Picture.semantic_search`` arguments that decide which pictures
    answer *query*: both query embeddings, the read-text weight and the match
    floors.

    ``/pictures/search`` and the export of a search both pass these, so an
    export of a search holds the same pictures the search answers. The encodes
    run on the caller's thread; see ``Picture.semantic_search`` for why never
    in a database task.

    A token that must not receive the picture's metadata, or is tied to one
    object, searches without the text embedding. It is made from the prompt, the
    models, the LoRAs and the names of the people on the picture as well as the
    description: a match alone would confirm a guessed name. Tags, the picture
    itself and the text read in it still answer.

    Raises:
        CpuQueryEncodersNotReadyError: The query encoders failed to load.
    """
    query_embedding = None
    if not (
        request_requires_metadata_strip(request) or is_resource_scoped_request(request)
    ):
        query_embedding = vault.generate_text_embedding(query)
        if query_embedding is None:
            # Without the query: the search text has no business in the log.
            logger.warning(
                "Text search: the query got no text embedding; searching without it."
            )
    return {
        "query_embedding": query_embedding,
        "clip_query_embedding": vault.generate_clip_text_embedding(query),
        "text_match_weight": OCR_TEXT_MATCH_WEIGHT,
        "match_floors": SEARCH_MATCH_FLOORS,
    }


def normalize_set_mode(value: str | None) -> str:
    """Normalise a raw set_mode query parameter to a canonical string.

    Args:
        value: The raw string from the request, or None.

    Returns:
        One of ``"union"``, ``"intersection"``, ``"difference"``, or ``"xor"``.

    Raises:
        HTTPException: 400 if the value is not one of the accepted modes.
    """
    mode = (value or "union").strip().lower()
    if mode not in {"union", "intersection", "difference", "xor"}:
        raise HTTPException(status_code=400, detail="Invalid set_mode")
    return mode


def collect_set_filter_ids(
    *,
    set_id_value: int | str | None,
    set_ids_values: list[int | str] | None,
) -> list[int]:
    """Merge the singular ``set_id`` and plural ``set_ids`` query params.

    Args:
        set_id_value: Optional single set id.
        set_ids_values: Optional list of set ids.

    Returns:
        Deduplicated, ordered list of positive integer set ids.
    """
    raw_values: list[int | str] = []
    if set_id_value is not None and str(set_id_value).strip() != "":
        raw_values.append(set_id_value)
    if set_ids_values:
        raw_values.extend(set_ids_values)

    normalized: list[int] = []
    seen: set[int] = set()
    for raw in raw_values:
        try:
            parsed = int(raw)
        except (TypeError, ValueError):
            continue
        if parsed <= 0 or parsed in seen:
            continue
        seen.add(parsed)
        normalized.append(parsed)
    return normalized


def fetch_set_candidate_ids(
    session: Session,
    *,
    set_ids: list[int],
    set_mode: str,
    deleted_only: bool,
) -> set[int]:
    """Return picture ids matching *set_ids* under *set_mode*.

    Args:
        session: Active database session.
        set_ids: Non-empty list of set ids to filter by.
        set_mode: One of ``"union"``, ``"intersection"``, ``"difference"``,
            or ``"xor"``.
        deleted_only: When ``True`` consider only soft-deleted pictures.

    Returns:
        Set of picture ids that satisfy the filter.
    """
    if not set_ids:
        return set()

    rows = session.exec(
        select(PictureSetMember.set_id, PictureSetMember.picture_id)
        .join(Picture, Picture.id == PictureSetMember.picture_id)
        .where(PictureSetMember.set_id.in_(set_ids))
        .where(
            Picture.deleted.is_(True) if deleted_only else Picture.deleted.is_(False)
        )
    ).all()

    members_by_set: dict[int, set[int]] = {sid: set() for sid in set_ids}
    for set_id_row, picture_id_row in rows:
        if picture_id_row is None:
            continue
        members_by_set.setdefault(int(set_id_row), set()).add(int(picture_id_row))

    if set_mode == "intersection":
        intersection: set[int] | None = None
        for sid in set_ids:
            current = members_by_set.get(sid, set())
            if intersection is None:
                intersection = set(current)
            else:
                intersection &= current
        return intersection or set()

    if set_mode == "difference":
        if not set_ids:
            return set()
        first_set = members_by_set.get(set_ids[0], set())
        rest: set[int] = set()
        for sid in set_ids[1:]:
            rest |= members_by_set.get(sid, set())
        return first_set - rest

    if set_mode == "xor":
        xor_union: set[int] = set()
        for sid in set_ids:
            xor_union |= members_by_set.get(sid, set())
        xor_intersection: set[int] | None = None
        for sid in set_ids:
            cur = members_by_set.get(sid, set())
            xor_intersection = (
                set(cur) if xor_intersection is None else xor_intersection & cur
            )
        return xor_union - (xor_intersection or set())

    union_ids: set[int] = set()
    for sid in set_ids:
        union_ids |= members_by_set.get(sid, set())
    return union_ids


def project_membership_exists_clause(project_id: int, picture_model=Picture):
    """Return a SQLAlchemy EXISTS clause matching pictures in *project_id*.

    Args:
        project_id: The project to check membership for.
        picture_model: SQLModel class to compare against (defaults to
            ``Picture``).

    Returns:
        A SQLAlchemy ``exists()`` expression.
    """
    return exists(
        select(PictureProjectMember.picture_id).where(
            PictureProjectMember.picture_id == picture_model.id,
            PictureProjectMember.project_id == project_id,
        )
    )


def project_unassigned_clause(picture_model=Picture):
    """Return a SQLAlchemy NOT-EXISTS clause for pictures with no project.

    Args:
        picture_model: SQLModel class to compare against (defaults to
            ``Picture``).

    Returns:
        A negated SQLAlchemy ``exists()`` expression.
    """
    return ~exists(
        select(PictureProjectMember.picture_id).where(
            PictureProjectMember.picture_id == picture_model.id
        )
    )


def fetch_scope_allowed_picture_ids(server, request) -> set[int] | None:
    """Return picture IDs accessible to the current token scope.

    Args:
        server: The server instance.
        request: The current FastAPI request.

    Returns:
        ``None`` when the token has unrestricted access (no scope set).
        A ``set[int]`` of allowed picture IDs for scoped tokens.
        An empty ``set`` when the scope resource type is unrecognised
        (fail-safe: grants no access rather than full access).
    """
    token_scope = getattr(request.state, "token_scope", None)
    if token_scope is None or token_scope.resource_type is None:
        return None

    resource_id = token_scope.resource_id

    if token_scope.resource_type == "picture_set":

        def _fetch_set(session: Session, set_id: int) -> set[int]:
            return {
                int(r[0])
                for r in session.exec(
                    select(PictureSetMember.picture_id).where(
                        PictureSetMember.set_id == set_id
                    )
                ).all()
            }

        return server.vault.db.run_immediate_read_task(_fetch_set, resource_id)

    if token_scope.resource_type == "character":

        def _fetch_char(session: Session, character_id: int) -> set[int]:
            return {
                int(r[0])
                for r in session.exec(
                    select(Face.picture_id).where(Face.character_id == character_id)
                ).all()
            }

        return server.vault.db.run_immediate_read_task(_fetch_char, resource_id)

    if token_scope.resource_type == "project":

        def _fetch_project(session: Session, project_id: int) -> set[int]:
            return {
                int(r[0])
                for r in session.exec(
                    select(PictureProjectMember.picture_id).where(
                        PictureProjectMember.project_id == project_id
                    )
                ).all()
            }

        return server.vault.db.run_immediate_read_task(_fetch_project, resource_id)

    if token_scope.resource_type == "picture":
        # Single-picture share token: only that specific picture is allowed.
        return {int(resource_id)}

    logger.warning(
        "fetch_scope_allowed_picture_ids: unrecognised token_scope resource_type %r;"
        " returning empty set (no access)",
        token_scope.resource_type,
    )
    return set()


def fetch_scope_allowed_set_ids(server, request) -> set[int] | None:
    """Return picture-set IDs the current token scope may *learn about*.

    Object-level scope authorizes a *picture*; it says nothing about the related
    entities named in that picture's payload. A picture-set-scoped token can
    legitimately read a picture that also belongs to some other, private set -
    and without this helper the response would hand over that set's id and
    user-authored name, which the token cannot obtain from ``GET /picture_sets``.
    Any handler that embeds set identity in a picture-derived payload must filter
    it through this function first.

    The policy mirrors, and is the single source of truth for, the set-visibility
    ladder already implemented by ``GET /picture_sets`` and
    ``GET /picture_sets/locked-members`` in :mod:`pixlstash.routes.picture_sets`:
    a ``picture_set`` token sees exactly its own set, a ``project`` token sees
    that project's sets, and every other scoped token sees no sets at all.

    Args:
        server: The server instance.
        request: The current FastAPI request.

    Returns:
        ``None`` when the token is unscoped / owner (no restriction - the caller
        must not filter). A ``set[int]`` of visible set IDs for a scoped token,
        which may be empty. An empty ``set`` for a ``character``, ``picture``, or
        unrecognised ``resource_type`` (fail-closed: no set is disclosed).
    """
    token_scope = getattr(request.state, "token_scope", None)
    if token_scope is None or token_scope.resource_type is None:
        return None

    resource_id = token_scope.resource_id

    if token_scope.resource_type == "picture_set":
        return {int(resource_id)}

    if token_scope.resource_type == "project":

        def _fetch_project_sets(session: Session, project_id: int) -> set[int]:
            # Issue #125: a set may be in several projects, so membership comes
            # from the join table, not the primary-project FK.
            return {
                int(r[0])
                for r in session.exec(
                    select(PictureSetProjectMember.set_id).where(
                        PictureSetProjectMember.project_id == project_id
                    )
                ).all()
            }

        return server.vault.db.run_immediate_read_task(_fetch_project_sets, resource_id)

    # character / picture / anything unrecognised: no set visibility at all.
    # Deliberately fail-closed rather than defaulting to disclosure.
    logger.debug(
        "fetch_scope_allowed_set_ids: token_scope resource_type %r has no picture-set"
        " visibility; returning empty set",
        token_scope.resource_type,
    )
    return set()


def fetch_scope_allowed_character_ids(server, request) -> set[int] | None:
    """Return character IDs accessible to the current token scope.

    Args:
        server: The server instance.
        request: The current FastAPI request.

    Returns:
        ``None`` when the token has unrestricted access (no scope set).
        A ``set[int]`` of allowed character IDs for scoped tokens.
        An empty ``set`` when the scope resource type is unrecognised
        (fail-safe: grants no access rather than full access).
    """
    token_scope = getattr(request.state, "token_scope", None)
    if token_scope is None or token_scope.resource_type is None:
        return None

    resource_id = token_scope.resource_id

    if token_scope.resource_type == "character":
        return {int(resource_id)}

    if token_scope.resource_type == "project":

        def _fetch_project_chars(session: Session, project_id: int) -> set[int]:
            # Issue #125: a character may be in several projects, so membership
            # comes from the join table, not the primary-project FK.
            return {
                int(r[0])
                for r in session.exec(
                    select(CharacterProjectMember.character_id).where(
                        CharacterProjectMember.project_id == project_id
                    )
                ).all()
            }

        return server.vault.db.run_immediate_read_task(
            _fetch_project_chars, resource_id
        )

    if token_scope.resource_type == "picture_set":

        def _fetch_set_chars(session: Session, set_id: int) -> set[int]:
            return {
                int(r[0])
                for r in session.exec(
                    select(Face.character_id)
                    .join(
                        PictureSetMember, Face.picture_id == PictureSetMember.picture_id
                    )
                    .where(
                        PictureSetMember.set_id == set_id,
                        Face.character_id.is_not(None),
                    )
                    .distinct()
                ).all()
            }

        return server.vault.db.run_immediate_read_task(_fetch_set_chars, resource_id)

    if token_scope.resource_type == "picture":

        def _fetch_picture_chars(session: Session, picture_id: int) -> set[int]:
            return {
                int(r[0])
                for r in session.exec(
                    select(Face.character_id).where(
                        Face.picture_id == picture_id,
                        Face.character_id.is_not(None),
                    )
                ).all()
            }

        return server.vault.db.run_immediate_read_task(
            _fetch_picture_chars, resource_id
        )

    logger.warning(
        "fetch_scope_allowed_character_ids: unrecognised token_scope resource_type %r;"
        " returning empty set (no access)",
        token_scope.resource_type,
    )
    return set()


# The scope reads behind ``narrow_cross_object_ids``, by the kind of object an
# id names.
_SCOPE_VISIBLE_IDS = {
    "picture": fetch_scope_allowed_picture_ids,
    "set": fetch_scope_allowed_set_ids,
    "character": fetch_scope_allowed_character_ids,
}


def fetch_assignment_scope(
    server, request, picture_ids: set[int] | None = None
) -> AssignmentScope | None:
    """Return what the current token can see of picture assignments.

    The No character, In no set and Inbox views decide whether a picture is
    assigned from its named faces, its set memberships and its stack mates'.
    A resource-scoped token must be judged only on the ones it can see, or the
    view answers "is my picture in a set I cannot see" (see
    :class:`~pixlstash.db_models.picture.AssignmentScope`). Pass the result to
    ``Picture.build_unassigned_conditions`` / ``Picture.find_unassigned``.

    Args:
        server: The server instance.
        request: The current FastAPI request.
        picture_ids: The token's pictures when the caller has already read
            them with :func:`fetch_scope_allowed_picture_ids`, so they are not
            read twice. Read here when omitted.

    Returns:
        ``None`` for the owner and a whole-library token (no restriction).
        Otherwise the token's pictures, the sets it can see
        (:func:`fetch_scope_allowed_set_ids`) and the characters it can see
        (:func:`fetch_scope_allowed_character_ids`); any of them may be empty.
    """
    token_scope = getattr(request.state, "token_scope", None)
    if token_scope is None or token_scope.resource_type is None:
        return None
    if picture_ids is None:
        picture_ids = fetch_scope_allowed_picture_ids(server, request)
    return AssignmentScope(
        picture_ids=frozenset(picture_ids),
        set_ids=frozenset(fetch_scope_allowed_set_ids(server, request)),
        character_ids=frozenset(fetch_scope_allowed_character_ids(server, request)),
    )


def visible_project_ids(server, request) -> set[int] | None:
    """Return project IDs the current token scope may *learn about*.

    A character or picture set may belong to several projects (issue #125) and
    every serialisation of one carries a ``project_ids`` list. That list is
    *membership metadata about other projects*, not part of the object the token
    was granted: a token scoped to one character legitimately reads that
    character, but the complete membership list tells it how many other projects
    the character is filed under and what their ids are - facts it can obtain
    from no endpoint it is allowed to call (``GET /projects/{other_id}`` is
    project-scoped and 403s). Any handler that serialises ``project_ids`` must
    intersect it with this function's result first.

    The ladder mirrors :func:`fetch_scope_allowed_set_ids`: a ``project`` token
    sees exactly its own project, and every other scoped token sees no projects
    at all.

    Args:
        server: The server instance (unused; kept for signature symmetry with the
            other scope helpers, which need it to run a read task).
        request: The current FastAPI request.

    Returns:
        ``None`` when the token is unscoped / owner (no restriction - the caller
        must not filter). ``{project_id}`` for a ``project``-scoped token. An
        empty ``set`` for a ``character``, ``picture_set``, ``picture``, or
        unrecognised ``resource_type`` (fail-closed: no project id is disclosed).
    """
    token_scope = getattr(request.state, "token_scope", None)
    if token_scope is None or token_scope.resource_type is None:
        return None

    if token_scope.resource_type == "project":
        return {int(token_scope.resource_id)}

    # character / picture_set / picture / anything unrecognised: no project
    # visibility at all. Deliberately fail-closed rather than defaulting to
    # disclosure.
    logger.debug(
        "visible_project_ids: token_scope resource_type %r has no project"
        " visibility; returning empty set",
        token_scope.resource_type,
    )
    return set()


def filter_visible_project_ids(
    project_ids: Iterable[int] | None, visible: set[int] | None
) -> list[int]:
    """Narrow an entity's ``project_ids`` to what the caller may see.

    Args:
        project_ids: The entity's full project membership, from the join table.
        visible: The result of :func:`visible_project_ids` - ``None`` for an
            owner / unscoped token (no narrowing), otherwise the set of project
            ids the token may learn about.

    Returns:
        A sorted list of project ids: the full membership for an owner, the
        intersection with ``visible`` for a scoped token.
    """
    ids = sorted({int(pid) for pid in (project_ids or []) if pid is not None})
    if visible is None:
        return ids
    return [pid for pid in ids if pid in visible]


def narrow_project_fields(
    payload: dict, project_ids: Iterable[int] | None, visible: set[int] | None
) -> dict:
    """Set scope-narrowed ``project_ids`` *and* ``project_id`` on *payload*.

    The legacy scalar ``project_id`` must be derived from the narrowed list,
    never serialised straight off the model: the stored scalar names the
    entity's *primary* project, which a token scoped to a secondary project
    (or to the entity itself) has no grant to learn (issue #125 / R1b).

    Args:
        payload: The response dict being built; mutated in place.
        project_ids: The entity's full project membership, from the join table.
        visible: The result of :func:`visible_project_ids`.

    Returns:
        The same *payload*, with ``project_ids`` narrowed and ``project_id``
        set to the first narrowed id (the primary project when the caller may
        see it) or ``None`` when none are visible. A scoped caller also loses a
        picture set's parent ids: the parent can lie outside the grant (#2124);
        a training set's ``building`` state, which names pictures and runs
        outside the set; and a smart set's rule, which names other sets,
        people and tags.
    """
    narrowed = filter_visible_project_ids(project_ids, visible)
    payload["project_ids"] = narrowed
    payload["project_id"] = narrowed[0] if narrowed else None
    if visible is not None:
        for key in ("parent_set_id", "parent_character_id", "building", "smart"):
            if key in payload:
                payload[key] = None
    return payload


def narrow_set_fields(
    request,
    payload: dict,
    project_ids: Iterable[int] | None,
    visible: set[int] | None,
) -> dict:
    """:func:`narrow_project_fields` for a picture set's payload.

    A token that must not receive the picture's metadata also loses a smart
    set's rule, even when it reads the whole library: the rule can name the
    model, the LoRA or the workflow its pictures were made with.
    """
    narrow_project_fields(payload, project_ids, visible)
    if "smart" in payload and request_requires_metadata_strip(request):
        payload["smart"] = None
    return payload


def picture_project_ids_map(
    session: Session, picture_ids: Iterable[int]
) -> dict[int, list[int]]:
    """Return every project each of *picture_ids* belongs to, lowest id first.

    The picture twin of ``character_project_ids`` / ``picture_set_project_ids``
    in ``project_membership_service``, batched: one query for a whole page of
    rows rather than one per row. The id scope goes through
    :func:`scope_id_subquery` because a page can be a whole picture set, which
    would otherwise bind one SQL variable per member.

    Args:
        session: Active database session.
        picture_ids: The pictures to look up.

    Returns:
        ``picture_id -> [project_id, ...]``. A picture with no membership is
        absent from the mapping.
    """
    ids = {int(pid) for pid in picture_ids if pid is not None}
    if not ids:
        return {}
    scope = scope_id_subquery(session, ids, name="_pixlstash_picture_project_ids")
    rows = session.exec(
        select(PictureProjectMember.picture_id, PictureProjectMember.project_id).where(
            PictureProjectMember.picture_id.in_(scope)
        )
    ).all()
    grouped: dict[int, list[int]] = {}
    for picture_id, project_id in rows:
        if picture_id is None or project_id is None:
            continue
        grouped.setdefault(int(picture_id), []).append(int(project_id))
    for project_list in grouped.values():
        project_list.sort()
    return grouped


def is_resource_scoped_request(request) -> bool:
    """Return True for a resource-scoped token, the only caller that is narrowed.

    The owner and an unscoped READ token are unrestricted. This is the same
    test the authz gate applies before any object check.
    """
    token_scope = getattr(request.state, "token_scope", None)
    return token_scope is not None and token_scope.resource_type is not None


def narrow_cross_object_ids(
    server, request, payloads: Iterable[dict], fields: Mapping[str, str | None]
) -> None:
    """Withhold from a scoped token every id that names an object outside it.

    A payload about an in-scope object can carry the id of another one (a
    picture's ``source_picture_id``, a character's ``thumbnail_picture_id``).
    The token sees that id only when the object it names is in its own scope,
    by the same visibility the list routes use; otherwise it reads ``null``.
    Owners and unscoped tokens return on the first line, with no query.

    Args:
        server: The server instance, used for the scope reads.
        request: The current FastAPI request.
        payloads: Serialised rows, mutated in place.
        fields: Payload key -> the kind of object it names (``"picture"``,
            ``"set"``, ``"character"``), or ``None`` for a kind no scoped token
            can see. ``PICTURE_CROSS_OBJECT_FIELDS`` and
            ``CHARACTER_CROSS_OBJECT_FIELDS`` in ``utils/field_allowlist.py``.
            The value is an id, or a nested object whose ``id`` is checked and
            which is withheld whole.
    """
    if not is_resource_scoped_request(request):
        return
    visible: dict[str, set[int] | None] = {}
    for row in payloads:
        for field, kind in fields.items():
            value = row.get(field)
            if value is None:
                continue
            if kind is None:
                row[field] = None
                continue
            if kind not in visible:
                visible[kind] = _SCOPE_VISIBLE_IDS[kind](server, request)
                if visible[kind] is None:
                    # The scope reads answer None only for an unscoped request,
                    # which returned above. Refuse rather than disclose.
                    logger.error(
                        "narrow_cross_object_ids: the %s scope read answered None "
                        "for a scoped token; withholding every %s id it names",
                        kind,
                        kind,
                    )
            allowed = visible[kind]
            ident = value.get("id") if isinstance(value, dict) else value
            if allowed is None or ident is None or int(ident) not in allowed:
                row[field] = None


def attach_picture_set_ids(server, request, payloads: Iterable[dict]) -> None:
    """Add ``set_ids``, the sets each picture is in, to grid rows in place.

    The grid draws a tab per set on each card (#3320). One query covers a
    whole page of rows.

    A resource-scoped token gets nothing: a picture's other sets are objects
    outside its grant, and their ids are facts it may not learn (§16.6). The
    key stays absent, which the routes' ``GridPicture`` model serialises as
    ``null``. The owner and unscoped tokens see every set.

    Args:
        server: The server instance, used to run the membership read.
        request: The current FastAPI request.
        payloads: Serialised picture rows, mutated in place. A row without an
            ``id`` is left alone.
    """
    if is_resource_scoped_request(request):
        return
    rows = [row for row in payloads if isinstance(row, dict) and row.get("id")]
    if not rows:
        return
    picture_ids = {int(row["id"]) for row in rows}

    def read_memberships(session: Session) -> dict[int, list[int]]:
        scope = scope_id_subquery(session, picture_ids, name="_pixlstash_grid_set_ids")
        grouped: dict[int, list[int]] = {}
        for picture_id, set_id in session.exec(
            select(PictureSetMember.picture_id, PictureSetMember.set_id).where(
                PictureSetMember.picture_id.in_(scope)
            )
        ).all():
            grouped.setdefault(int(picture_id), []).append(int(set_id))
        return grouped

    membership = server.vault.db.run_immediate_read_task(read_memberships)
    for row in rows:
        row["set_ids"] = sorted(membership.get(int(row["id"]), []))


#: Picture columns read out of the file's generation data, or made from it
#: (#3143): what a share link that removes that data must not hand over as JSON
#: either. The workflow keys say which pictures share a workflow and confirm a
#: guessed model name; the text embedding is made from the prompt too, the prompt
#: score compares it with the picture, and the metadata hash covers all of them.
GENERATION_DATA_FIELDS = (
    "comfyui_positive_prompt",
    "comfyui_models",
    "comfyui_loras",
    "workflow_topology_hash",
    "workflow_structural_hash",
    "workflow_instance_hash",
    "run_workflow_id",
    "run_workflow_version",
    "text_embedding",
    "prompt_match",
    "metadata_hash",
)

#: Why such a link is refused one of those fields, or the picture's graph.
GENERATION_DATA_REFUSAL = "This link does not share the picture's generation data."


def redact_generation_fields(request, payloads: Iterable[dict]) -> None:
    """Blank :data:`GENERATION_DATA_FIELDS` on picture rows, in place, for a
    token that must not receive the picture's metadata. Anyone else is left
    alone."""
    if not request_requires_metadata_strip(request):
        return
    for row in payloads:
        for field in GENERATION_DATA_FIELDS:
            if field in row:
                row[field] = None


def narrow_picture_project_ids(server, request, payloads: Iterable[dict]) -> None:
    """Narrow the scalar ``project_id`` on serialised picture rows, in place.

    The picture-row twin of :func:`narrow_project_fields`, minus the
    ``project_ids`` list a picture payload does not carry. ``Picture.project_id``
    is a real column and rides in ``Picture.metadata_fields()``, so every payload
    built from that projection serialises the picture's *primary* project id
    straight off the model. That is a fact a token scoped to the picture, to a
    set, or to a *secondary* project has no grant to learn, and cannot obtain
    from ``GET /projects/{id}``, which 403s it (issue #719, backend architecture
    §16.6).

    Owners and unscoped tokens return on the first line: their payload is
    untouched and no membership query runs, so neither the response nor the cost
    of their request changes.

    Args:
        server: The server instance, used to run the membership read.
        request: The current FastAPI request.
        payloads: Serialised picture rows, mutated in place. A row without a
            ``project_id`` key is left alone; a row that has one must also carry
            its ``id``, or the scalar is cleared rather than guessed.
    """
    payloads = [row for row in payloads if isinstance(row, dict)]
    # Every serialised picture row passes through here, so the row's other
    # cross-object ids are narrowed with its project.
    narrow_cross_object_ids(server, request, payloads, PICTURE_CROSS_OBJECT_FIELDS)
    # And the generation data, for a share link that removes it.
    redact_generation_fields(request, payloads)
    visible = visible_project_ids(server, request)
    if visible is None:
        return
    rows = [row for row in payloads if "project_id" in row]
    if not rows:
        return
    picture_ids = {int(row["id"]) for row in rows if row.get("id") is not None}
    membership = (
        server.vault.db.run_immediate_read_task(picture_project_ids_map, picture_ids)
        if picture_ids
        else {}
    )
    for row in rows:
        row_id = row.get("id")
        if row_id is None:
            logger.warning(
                "narrow_picture_project_ids: picture row carries project_id but no"
                " id; clearing the scalar rather than disclosing it unnarrowed"
            )
            row["project_id"] = None
            continue
        narrowed = filter_visible_project_ids(membership.get(int(row_id), []), visible)
        row["project_id"] = narrowed[0] if narrowed else None


def narrow_project_assignments(
    assignments: dict[int, list[int]], visible: set[int] | None
) -> dict[int, list[int]]:
    """Drop the project keys a caller may not see from a membership mapping.

    The sibling of :func:`narrow_project_fields` for the one payload shape that
    is *keyed* by project id rather than carrying a ``project_ids`` list:
    ``POST /projects/membership`` answers "which of these pictures belong to
    which project". Every key is a project id, so an unnarrowed mapping tells a
    ``picture_set``- or ``picture``-scoped token which projects exist and which
    of its pictures are filed under them - the facts
    :func:`visible_project_ids` exists to withhold (issue #125 / R1b, #708 F1).

    Args:
        assignments: ``project_id -> [picture_id, ...]``, straight from the join
            table.
        visible: The result of :func:`visible_project_ids` - ``None`` for an
            owner / unscoped token (no narrowing).

    Returns:
        A new mapping containing only the visible projects, each with its picture
        ids sorted. The owner's mapping is returned whole.
    """
    return {
        int(project_id): sorted({int(pid) for pid in picture_ids})
        for project_id, picture_ids in assignments.items()
        if visible is None or int(project_id) in visible
    }


def _project_scope_picture_ids(session: Session, project_id: int) -> set[int]:
    """Picture ids that are members of *project_id* (excluding soft-deleted)."""
    rows = session.exec(
        select(Picture.id)
        .where(project_membership_exists_clause(project_id, Picture))
        .where(Picture.deleted.is_(False))
    ).all()
    return {int(r[0]) for r in rows if r[0] is not None}


def _set_scope_picture_ids(session: Session, set_id: int) -> set[int]:
    """Picture ids that are members of *set_id* (excluding soft-deleted)."""
    rows = session.exec(
        select(PictureSetMember.picture_id)
        .join(Picture, Picture.id == PictureSetMember.picture_id)
        .where(PictureSetMember.set_id == set_id)
        .where(Picture.deleted.is_(False))
    ).all()
    return {int(r[0]) for r in rows if r[0] is not None}


def _character_scope_picture_ids(session: Session, character_id: str) -> set[int]:
    """Picture ids matching a character filter (excluding soft-deleted).

    ``"UNASSIGNED"`` means a picture that has at least one face whose
    ``character_id`` is NULL and *no* face assigned to any character - the same
    EXISTS/NOT-EXISTS clause used by the picture-scoring queries (see
    ``pixlstash.scoring``). A numeric id matches pictures having a Face
    with that ``character_id``. Any other value names no one and matches
    nothing.
    """
    base = (
        select(Face.picture_id)
        .join(Picture, Picture.id == Face.picture_id)
        .where(Picture.deleted.is_(False))
    )
    if character_id == "UNASSIGNED":
        other_face = aliased(Face)
        query = base.where(Face.character_id.is_(None)).where(
            ~exists(
                select(other_face.id)
                .where(
                    other_face.picture_id == Face.picture_id,
                    other_face.character_id.is_not(None),
                )
                .correlate(Face)
            )
        )
    else:
        # Imported here: predicate_filter imports pixlstash.utils.service,
        # whose __init__ imports this module.
        from pixlstash.utils.query.predicate_filter import numeric_id

        person_id = numeric_id(character_id)
        if person_id is None:
            return set()
        query = base.where(Face.character_id == person_id)
    rows = session.exec(query).all()
    return {int(r[0]) for r in rows if r[0] is not None}


def fetch_tag_review_scope_picture_ids(
    session: Session,
    *,
    project_id: int | None = None,
    set_id: int | None = None,
    character_id: str | None = None,
) -> set[int] | None:
    """Resolve the tag-review scope filters to an intersection of picture ids.

    Each provided dimension (project / picture-set / character) is resolved to the
    set of picture ids it matches, and the dimensions are AND-ed together by
    intersection. This is the central builder for narrowing the tag-suggestion
    review queue to a project, a set, and/or a character.

    Args:
        session: Active database session.
        project_id: Optional project id; pictures that are members of the project.
        set_id: Optional picture-set id; pictures that are members of the set.
        character_id: Optional character id as a string, or the literal
            ``"UNASSIGNED"``. A numeric id matches pictures with a Face for that
            character; ``"UNASSIGNED"`` matches pictures with an unassigned face
            and no assigned face.

    Returns:
        ``None`` when no dimension is provided (no scope - caller should not
        filter). Otherwise the intersection of the provided dimensions' picture
        ids; an empty set is a valid result (e.g. an empty set, an unknown id, or
        dimensions that do not overlap) and means "no in-scope pictures".

    Notes:
        All dimensions exclude soft-deleted pictures (``Picture.deleted == False``),
        consistent with the other helpers in this module.
    """
    result: set[int] | None = None

    if project_id is not None:
        result = _project_scope_picture_ids(session, project_id)

    if set_id is not None:
        set_ids = _set_scope_picture_ids(session, set_id)
        result = set_ids if result is None else (result & set_ids)

    if character_id is not None and character_id != "":
        char_ids = _character_scope_picture_ids(session, character_id)
        result = char_ids if result is None else (result & char_ids)

    return result
