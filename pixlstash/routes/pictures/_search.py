import re
import sys
import unicodedata

from fastapi import (
    HTTPException,
    Query,
    Request,
)
from pydantic import BaseModel, ConfigDict
from sqlmodel import select
from typing import Literal, Optional

from pixlstash.db_models import (
    Face,
    Picture,
    SortMechanism,
)
from pixlstash.inference.cpu_query_encoders import CpuQueryEncodersNotReadyError
from pixlstash.pixl_logging import get_logger
from pixlstash.search.engine import SearchRequest, search_page
from pixlstash.search.query import parse_query
from pixlstash.search.settings import search_settings
from pixlstash.utils.service.export_utils import EXPORT_OPTION_PARAMS
from pixlstash.utils.service.filter_helpers import (
    collect_set_filter_ids,
    fetch_assignment_scope,
    fetch_scope_allowed_picture_ids,
    fetch_set_candidate_ids,
    narrow_picture_project_ids,
    normalize_set_mode,
    project_membership_exists_clause,
    project_unassigned_clause,
    text_search_arguments,
)
from pixlstash.utils.query.predicate_filter import (
    PredicateFilter,
    inbox_character_id,
    is_truthy_flag,
    numeric_id,
)
from pixlstash.utils.service.scope_table import scope_id_subquery
from pixlstash.utils.watermark import request_requires_metadata_strip

from ._helpers import (
    MAX_LISTING_PAGINATION,
    _face_cluster_ids,
    _fetch_hidden_picture_ids,
    _get_hidden_tags_from_request,
    _narrow_stack_fields,
    _token_scope_clause,
)
from ._listing import select_pictures_for_listing


logger = get_logger(__name__)

# Keys of a search or a search export that are not the listing's filters.
_NOT_LISTING_FILTERS = EXPORT_OPTION_PARAMS | {
    "top_n",
    "offset",
    "limit",
    "sort",
    "descending",
    "fields",
    "apply_tag_filter",
    "reference_character_id",
    "guest_session_id",
}
# The selection the search reads into its own candidates; the listing reads
# it too when it runs, but alone it is no reason to run it.
_SEARCH_SCOPE_KEYS = {
    "set_id",
    "set_ids",
    "set_mode",
    "base_set_id",
    "character_id",
    "unassigned_by",
    "inbox",
    "project_id",
    "face_cluster",
    "face_cluster_threshold",
    "only_deleted",
}


class PictureMetadataResponse(BaseModel):
    """Serialized picture metadata as returned by search/CRUD endpoints.

    The full picture model is large and dynamic; common fields are enumerated
    here for documentation and ``extra="allow"`` preserves every other field
    (including the search-only ``likeness_score`` overlay)."""

    model_config = ConfigDict(extra="allow")

    id: Optional[int] = None
    format: Optional[str] = None
    score: Optional[int] = None
    likeness_score: Optional[float] = None
    text_match: bool = False


# What separates two words of a search query for the tag match: whitespace,
# and the commas, semicolons and slashes people type between words, in the
# forms other scripts and keyboards type them: the Arabic comma and semicolon,
# the ideographic comma, and the full-width, half-width and small forms.
_QUERY_WORD_SEPARATORS = re.compile(
    "[\\s,;/\u060c\u061b\u3001\ufe50\ufe51\ufe54\uff0c\uff0f\uff1b\uff64]+"
)


def _trim_punctuation(token: str) -> str:
    """Return ``token`` without the punctuation at its start and end.

    Punctuation inside the word ("x-ray", "it's") and symbols such as emoji
    stay, so the word still matches a tag written that way.
    """
    start, end = 0, len(token)
    while start < end and unicodedata.category(token[start]).startswith("P"):
        start += 1
    while end > start and unicodedata.category(token[end - 1]).startswith("P"):
        end -= 1
    return token[start:end]


def find_pictures_by_text(
    server,
    request: Request,
    query: str,
    *,
    offset: int = 0,
    limit: int = sys.maxsize,
    threshold: float = 0.0,
    unassigned_by: str | None = None,
    only_deleted: bool = False,
    select_fields=None,
):
    """Run a text search the way ``GET /pictures/search`` does.

    One path for the search route and a search view's export, so the export
    holds what the search returns: the same set, person and project
    candidates, face cluster, the filters the search applies, token scope and
    hidden tags (#3048).

    Args:
        server: The server (or a pinned vault server) to search.
        request: The request whose query parameters carry the view: set,
            person, project and filter params. The search ranks only the
            pictures the listing returns for them, so a key the listing
            refuses is refused here too.
        query: The text to search for; ``query`` in the params wins.
        offset: Results to skip.
        limit: Most results to return.
        threshold: Lowest semantic score to keep.
        unassigned_by: Narrow the unassigned view to "character" or "set".
        only_deleted: Search the Scrapheap instead of the live library.
        select_fields: Picture fields to load; ``Picture.metadata_fields()``
            by default.

    Returns:
        ``(picture, score)`` pairs in result order, hidden pictures removed.

    Raises:
        HTTPException: 400 for a missing query or a bad sort or project id,
            503 when the query encoders are not ready.
    """
    if select_fields is None:
        select_fields = Picture.metadata_fields()
    query_params = {}
    format = None
    character_id = None
    set_id = None
    set_ids = None
    set_mode = "union"
    project_id = None
    sort = None
    descending = True
    min_score_raw = None
    max_score = None
    smart_score_bucket = None
    resolution_bucket = None
    unscored = False
    favourite_only = False
    colour_filter = []
    created_from = None
    created_before = None
    comfyui_models = []
    comfyui_loras = []
    tags_filter = []
    tags_rejected_filter = []
    base_set_id_raw = None
    stack_state = None
    imported_since = None
    if request.query_params:
        query_params = dict(request.query_params)
        query = query_params.pop("query", query)
        query_params.pop("offset", None)
        query_params.pop("limit", None)
        character_id = query_params.pop("character_id", None)
        query_params.pop("unassigned_by", None)
        set_id = query_params.pop("set_id", None)
        set_ids = request.query_params.getlist("set_ids")
        set_mode = query_params.pop("set_mode", "union")
        base_set_id_raw = query_params.pop("base_set_id", None)
        project_id = query_params.pop("project_id", None)
        sort = query_params.pop("sort", None)
        descending = is_truthy_flag(query_params.pop("descending", descending))
        # Intrinsic list params are parsed by the shared parser; the membership
        # and pagination params keep their bespoke ``query_params`` pop handling.
        _predicate_filter = PredicateFilter.from_query_params(request)
        format = _predicate_filter.format or []
        min_score_raw = query_params.pop("min_score", None)
        max_score = _predicate_filter.max_score
        smart_score_bucket = _predicate_filter.smart_score_bucket
        resolution_bucket = _predicate_filter.resolution_bucket
        unscored = _predicate_filter.unscored
        favourite_only = _predicate_filter.favourite_only
        colour_filter = _predicate_filter.colour_filter or []
        created_from = _predicate_filter.created_from
        created_before = _predicate_filter.created_before
        comfyui_models = _predicate_filter.comfyui_models_filter or []
        comfyui_loras = _predicate_filter.comfyui_loras_filter or []
        tags_filter = _predicate_filter.tags_filter or []
        tags_rejected_filter = _predicate_filter.tags_rejected_filter or []
        stack_state = _predicate_filter.stack_state
        # A search in the Inbox searches the Inbox: the unassigned view
        # (both halves) added within its period, as the listing reads it.
        inbox = request.query_params.get("inbox")
        character_id = inbox_character_id(inbox, character_id)
        if inbox is not None:
            unassigned_by = None
            imported_since = _predicate_filter.imported_since
    min_score = int(min_score_raw) if min_score_raw is not None else None
    if not query:
        raise HTTPException(
            status_code=400, detail="Query parameter is required for search"
        )

    only_deleted = only_deleted or character_id == "SCRAPHEAP"
    candidate_ids = None
    sort_mech = None
    normalized_set_mode = normalize_set_mode(set_mode)
    set_filter_ids = collect_set_filter_ids(
        set_id_value=set_id,
        set_ids_values=set_ids,
    )
    if normalized_set_mode == "difference" and base_set_id_raw is not None:
        try:
            _base_id = int(base_set_id_raw)
            if _base_id in set_filter_ids:
                set_filter_ids = [_base_id] + [
                    s for s in set_filter_ids if s != _base_id
                ]
        except (TypeError, ValueError):
            logger.warning(
                "Ignoring invalid base_set_id value %r in /pictures/search request",
                base_set_id_raw,
            )

    if sort:
        try:
            sort_mech = SortMechanism.from_string(sort, descending=descending)
        except ValueError as ve:
            logger.error("Invalid sort mechanism for search: %s", ve)
            raise HTTPException(status_code=400, detail=str(ve))

    scope_allowed = fetch_scope_allowed_picture_ids(server, request)
    stack_scope = _token_scope_clause(request)
    if set_filter_ids:
        candidate_ids = server.vault.db.run_immediate_read_task(
            fetch_set_candidate_ids,
            set_ids=set_filter_ids,
            set_mode=normalized_set_mode,
            deleted_only=only_deleted,
        )
    elif character_id is not None:
        if character_id == "UNASSIGNED":
            assignment_scope = fetch_assignment_scope(server, request, scope_allowed)

            def fetch_unassigned_ids(session):
                assignment_project_id = None
                assignment_unassigned_project = False
                if project_id == "UNASSIGNED":
                    assignment_unassigned_project = True
                elif project_id is not None:
                    try:
                        assignment_project_id = int(project_id)
                    except (TypeError, ValueError):
                        logger.warning(
                            "Invalid project_id %r for UNASSIGNED search assignment scope; treating as global scope",
                            project_id,
                        )
                unassigned_conditions = Picture.build_unassigned_conditions(
                    enforce_stack_assignment=True,
                    assignment_project_id=assignment_project_id,
                    assignment_unassigned_project=assignment_unassigned_project,
                    unassigned_by=unassigned_by,
                    session=session,
                    assignment_scope=assignment_scope,
                )
                query_stmt = select(Picture.id).where(
                    *unassigned_conditions,
                    Picture.deleted.is_(False),
                )
                if imported_since is not None:
                    query_stmt = query_stmt.where(Picture.imported_at >= imported_since)
                return list(session.exec(query_stmt).all())

            candidate_ids = set(
                server.vault.db.run_immediate_read_task(fetch_unassigned_ids)
            )
        elif character_id in ("ALL", ""):
            candidate_ids = None
        elif character_id == "SCRAPHEAP":
            candidate_ids = None
        elif (person_id := numeric_id(str(character_id))) is not None:

            def fetch_character_ids(session, character_id_value):
                character_picture_ids = select(Face.picture_id).where(
                    Face.character_id == character_id_value
                )
                rows = session.exec(
                    select(Picture.id).where(
                        Picture.id.in_(character_picture_ids),
                        Picture.deleted.is_(False),
                    )
                ).all()
                return list(rows)

            candidate_ids = set(
                server.vault.db.run_immediate_read_task(fetch_character_ids, person_id)
            )
    else:
        search_character_ids_raw = request.query_params.getlist("character_ids")
        search_character_id_list = []
        for _v in search_character_ids_raw:
            _cid = numeric_id(_v)
            if _cid:
                search_character_id_list.append(_cid)
            else:
                logger.warning(
                    "Ignoring invalid character_ids value %r in /pictures/search request",
                    _v,
                )
        # In id order, as the listing reads them, so that a difference starts
        # from the same person in both.
        search_character_id_list = sorted(set(search_character_id_list))
        if search_character_id_list:
            search_character_mode_raw = query_params.get("character_mode", "union")
            search_character_mode = (
                (search_character_mode_raw or "union").strip().lower()
            )
            if search_character_mode not in {
                "union",
                "intersection",
                "difference",
                "xor",
            }:
                search_character_mode = "union"

            def fetch_character_ids_by_mode(session, ids, mode):
                rows = session.exec(
                    select(Face.character_id, Face.picture_id).where(
                        Face.character_id.in_(ids)
                    )
                ).all()
                members_by_char: dict[int, set[int]] = {cid: set() for cid in ids}
                for cid, pid in rows:
                    members_by_char.setdefault(int(cid), set()).add(int(pid))
                if mode == "intersection":
                    result: set[int] | None = None
                    for cid in ids:
                        current = members_by_char.get(cid, set())
                        result = set(current) if result is None else result & current
                    candidate_pids = list(result or set())
                elif mode == "difference":
                    first = members_by_char.get(ids[0], set())
                    rest_set: set[int] = set()
                    for cid in ids[1:]:
                        rest_set |= members_by_char.get(cid, set())
                    candidate_pids = list(first - rest_set)
                elif mode == "xor":
                    xor_u: set[int] = set()
                    for cid in ids:
                        xor_u |= members_by_char.get(cid, set())
                    xor_i: set[int] | None = None
                    for cid in ids:
                        cur = members_by_char.get(cid, set())
                        xor_i = set(cur) if xor_i is None else xor_i & cur
                    candidate_pids = list(xor_u - (xor_i or set()))
                else:
                    union_pids: set[int] = set()
                    for cid in ids:
                        union_pids |= members_by_char.get(cid, set())
                    candidate_pids = list(union_pids)
                if not candidate_pids:
                    return []
                candidate_scope = scope_id_subquery(
                    session, candidate_pids, name="_pixlstash_search_people_ids"
                )
                rows2 = session.exec(
                    select(Picture.id).where(
                        Picture.id.in_(candidate_scope),
                        Picture.deleted.is_(False),
                    )
                ).all()
                return list(rows2)

            candidate_ids = set(
                server.vault.db.run_immediate_read_task(
                    fetch_character_ids_by_mode,
                    search_character_id_list,
                    search_character_mode,
                )
            )

    # One of the person's face clusters (``face_cluster``), as the listing
    # takes it.
    face_cluster_ids = _face_cluster_ids(
        server,
        request,
        character_id,
        request.query_params.get("face_cluster"),
        request.query_params.get("face_cluster_threshold"),
    )
    if face_cluster_ids is not None:
        candidate_ids = (
            face_cluster_ids
            if candidate_ids is None
            else set(candidate_ids) & face_cluster_ids
        )

    if project_id is not None:

        def fetch_project_ids(
            session,
            project_id_value: str,
            deleted_only: bool,
        ):
            query_stmt = select(Picture.id)
            if project_id_value == "UNASSIGNED":
                query_stmt = query_stmt.where(project_unassigned_clause(Picture))
            else:
                try:
                    parsed_project_id = int(project_id_value)
                except (TypeError, ValueError):
                    raise HTTPException(
                        status_code=400,
                        detail="Invalid project_id",
                    )
                query_stmt = query_stmt.where(
                    project_membership_exists_clause(parsed_project_id, Picture)
                )
            if deleted_only:
                query_stmt = query_stmt.where(Picture.deleted.is_(True))
            else:
                query_stmt = query_stmt.where(Picture.deleted.is_(False))
            return list(session.exec(query_stmt).all())

        project_candidate_ids = set(
            server.vault.db.run_immediate_read_task(
                fetch_project_ids,
                project_id,
                only_deleted,
            )
        )
        candidate_ids = (
            project_candidate_ids
            if candidate_ids is None
            else candidate_ids & project_candidate_ids
        )

    # With a set, the branch above leaves the person out; the listing takes both.
    if (set_filter_ids and character_id is not None) or (
        request.query_params.keys() - _NOT_LISTING_FILTERS - _SEARCH_SCOPE_KEYS
    ):
        listed_ids = set(
            select_pictures_for_listing(
                server=server,
                request=request,
                sort=None,
                descending=True,
                offset=0,
                limit=sys.maxsize,
                metadata_fields=["id"],
                return_ids_only=True,
                exclude_query_params=_NOT_LISTING_FILTERS,
                only_deleted=only_deleted,
            )
        )
        candidate_ids = (
            listed_ids if candidate_ids is None else candidate_ids & listed_ids
        )

    # Token scope enforcement: restrict candidate_ids to the pictures
    # allowed by the token's resource scope.  This prevents a scoped
    # token (e.g. picture_set, project, character) from seeing pictures
    # outside its authorised scope by passing arbitrary filter params.
    if scope_allowed is not None:
        candidate_ids = (
            scope_allowed if candidate_ids is None else candidate_ids & scope_allowed
        )

    if candidate_ids is not None and not candidate_ids:
        return []

    settings = search_settings()
    parsed = parse_query(query) if settings.enabled and query.strip() else None
    read_prompts = not request_requires_metadata_strip(request)

    # Encoded here, never inside the database task: the DB writer is one
    # thread, and an encode there holds every write for a model call.
    try:
        if parsed is not None:
            # The stored SBERT vectors are made from the prompts too.
            sbert, clip = server.vault.query_vectors(
                parsed.text,
                sentence=read_prompts,
                link=getattr(request.state, "token_public_id", None),
            )
        else:
            search_arguments = text_search_arguments(server.vault, query)
    except CpuQueryEncodersNotReadyError as exc:
        # 503 rather than a 500: nothing is wrong with the request; the
        # CPU query encoders failed to load at start-up.
        logger.warning("Text search cannot encode its query: %s", exc)
        raise HTTPException(
            status_code=503,
            detail=str(exc),
        ) from exc

    if parsed is not None:
        return server.vault.db.run_immediate_read_task(
            search_page,
            SearchRequest(
                query=parsed,
                sbert=sbert,
                clip=clip,
                read_prompts=read_prompts,
                filters=PredicateFilter(
                    format=format,
                    min_score=min_score,
                    max_score=max_score,
                    unscored=unscored,
                    favourite_only=favourite_only,
                    colour_filter=colour_filter or None,
                    created_from=created_from,
                    created_before=created_before,
                    smart_score_bucket=smart_score_bucket,
                    resolution_bucket=resolution_bucket,
                    comfyui_models_filter=comfyui_models or None,
                    comfyui_loras_filter=comfyui_loras or None,
                    tags_filter=tags_filter or None,
                    tags_rejected_filter=tags_rejected_filter or None,
                    hidden_tags_filter=_get_hidden_tags_from_request(server, request),
                    stack_state=stack_state,
                    only_deleted=only_deleted,
                ),
                stack_scope=stack_scope,
                candidate_ids=candidate_ids,
                threshold=threshold,
                guard=settings.guard,
                counts=settings.counts,
                vector_cache=server.vault.vector_cache
                if settings.cache in ("vectors", "both")
                else None,
                cache_mb=settings.cache_mb,
                keep_words=settings.cache in ("words", "both"),
                index=settings.index,
            ),
            sort_mech=sort_mech,
            offset=offset,
            limit=limit,
            select_fields=select_fields,
        )

    def find_by_text(session, query, offset, limit):
        # Split on whitespace, as the tag match splits the tags, and on the
        # separators between words ("woman,beach"), then trim the punctuation
        # around each word. Split on all punctuation, "x-ray" and "it's" no
        # longer match their own tag and an emoji is no word at all; untrimmed,
        # "cat," no longer matches "cat".
        words = [
            word
            for word in (
                _trim_punctuation(token)
                for token in _QUERY_WORD_SEPARATORS.split(query.lower())
            )
            if word
        ]
        semantic_offset = 0 if sort_mech else offset
        semantic_limit = sys.maxsize if sort_mech else limit
        candidate_size = len(candidate_ids) if candidate_ids else None

        def log_semantic_results(label: str, rows):
            if rows is None:
                return
            if not rows:
                logger.debug(
                    "Semantic search %s: no results (query=%r, words=%s, threshold=%s, format=%s, only_deleted=%s, candidate_ids=%s)",
                    label,
                    query,
                    words,
                    threshold,
                    format,
                    only_deleted,
                    candidate_size,
                )
                return
            preview = [
                {
                    "id": getattr(pic, "id", None),
                    "score": round(float(score), 4),
                }
                for pic, score in rows[:10]
            ]
            logger.debug(
                "Semantic search %s: results=%d (query=%r, words=%s, threshold=%s, format=%s, only_deleted=%s, candidate_ids=%s) top=%s",
                label,
                len(rows),
                query,
                words,
                threshold,
                format,
                only_deleted,
                candidate_size,
                preview,
            )

        results = Picture.semantic_search(
            session,
            query,
            words,
            **search_arguments,
            match_prompts=read_prompts,
            offset=semantic_offset,
            limit=semantic_limit,
            threshold=threshold,
            format=format,
            select_fields=select_fields,
            only_deleted=only_deleted,
            candidate_ids=list(candidate_ids) if candidate_ids else None,
            min_score=min_score,
            max_score=max_score,
            smart_score_bucket=smart_score_bucket,
            resolution_bucket=resolution_bucket,
            unscored=unscored,
            favourite_only=favourite_only,
            colour_filter=colour_filter or None,
            created_from=created_from,
            created_before=created_before,
            comfyui_models_filter=comfyui_models or None,
            comfyui_loras_filter=comfyui_loras or None,
            tags_filter=tags_filter or None,
            tags_rejected_filter=tags_rejected_filter or None,
            stack_state=stack_state,
            stack_scope=stack_scope,
        )

        log_semantic_results("base", results)

        if not sort_mech:
            return results

        if not results:
            return []

        score_map = {
            pic.id: score
            for pic, score in results
            if pic is not None and getattr(pic, "id", None) is not None
        }
        if not score_map:
            return []

        sorted_pics = Picture.find(
            session,
            sort_mech=sort_mech,
            offset=offset,
            limit=limit,
            select_fields=select_fields,
            format=format,
            only_deleted=only_deleted,
            id=list(score_map.keys()),
            min_score=min_score,
            # Beside a range, unscored adds the unrated to it; alone it is the
            # unrated only, so dropping the range here would drop rated matches.
            max_score=max_score,
            unscored=unscored,
            favourite_only=favourite_only,
            colour_filter=colour_filter or None,
            created_from=created_from,
            created_before=created_before,
            comfyui_models_filter=comfyui_models or None,
            comfyui_loras_filter=comfyui_loras or None,
            tags_filter=tags_filter or None,
            tags_rejected_filter=tags_rejected_filter or None,
            stack_state=stack_state,
            stack_scope=stack_scope,
        )
        sorted_results = [(pic, score_map.get(pic.id, 0.0)) for pic in sorted_pics]
        log_semantic_results(f"sorted_{sort_mech.key.name}", sorted_results)
        return sorted_results

    results = server.vault.db.run_immediate_read_task(
        find_by_text, query, offset, limit
    )
    if results:
        hidden_ids = _fetch_hidden_picture_ids(
            server,
            request,
            [
                getattr(pic, "id", None)
                for pic, _score in results
                if pic is not None and getattr(pic, "id", None) is not None
            ],
        )
        if hidden_ids:
            results = [
                result
                for result in results
                if result[0] is not None
                and getattr(result[0], "id", None) not in hidden_ids
            ]

    return results


def register_routes(router, server):
    @router.get(
        "/pictures/search",
        summary="Search pictures by text",
        description="Performs semantic text search across pictures with optional sort, filtering, and candidate scoping.",
        response_model=list[PictureMetadataResponse],
    )
    def search_pictures(
        request: Request,
        query: str,
        offset: int = Query(0, ge=0, le=MAX_LISTING_PAGINATION),
        limit: int = Query(sys.maxsize, ge=0, le=MAX_LISTING_PAGINATION),
        threshold: float = Query(0.0),
        unassigned_by: Literal["character", "set"] | None = Query(None),
        only_deleted: bool = Query(
            False,
            description="Search only deleted (scrapheap) pictures. "
            "Replaces the deprecated character_id=SCRAPHEAP.",
        ),
    ):
        results = find_pictures_by_text(
            server,
            request,
            query,
            offset=offset,
            limit=limit,
            threshold=threshold,
            unassigned_by=unassigned_by,
            only_deleted=only_deleted,
        )
        rows = [Picture.serialize_with_likeness(r) for r in results]
        text = parse_query(query).text if search_settings().enabled else query
        # Per row, whether the picture's own text matched: the result pill counts
        # and narrows on this without a second search (#1197).
        text_matched_ids = (
            server.vault.db.run_immediate_read_task(
                Picture.ids_matching_text, text, [row.get("id") for row in rows]
            )
            if rows
            else set()
        )
        for row in rows:
            row["text_match"] = row.get("id") in text_matched_ids
        # Rows come from `metadata_fields()`, which carries the raw
        # `Picture.project_id`, and `PictureMetadataResponse` sets
        # `extra="allow"` so the response model filters nothing (issue #719,
        # §16.6).
        narrow_picture_project_ids(server, request, rows)
        _narrow_stack_fields(server, request, rows)
        return rows
