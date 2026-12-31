import json
import os
import sys
from typing import Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field as PydanticField
from sqlalchemy.orm import selectinload
from sqlmodel import Session, select
from sqlalchemy import desc, exists, func, nullslast, update
from PIL import Image, ImageDraw, ImageFilter, ImageOps

from pixlstash.authz.membership import (
    enforce_project_path_scope,
    enforce_set_scope,
)
from pixlstash.database import DBPriority
from pixlstash.db_models import (
    Character,
    Picture,
    PictureProjectMember,
    Project,
    PictureSet,
    PictureSetMember,
    PictureSetProjectMember,
    SortMechanism,
    Tag,
    picture_set_in_no_project,
    picture_set_in_project,
)
from pixlstash.event_types import EventType
from pixlstash.services import operation_log_service
from pixlstash.services.comfyui_service import cancel_runs
from pixlstash.services.layout_move_service import rename_entity_folders
from pixlstash.services.picture_set_tree import lift_children, validate_parent
from pixlstash.services.project_membership_service import (
    picture_set_project_ids,
    reconcile_entity_projects_change,
    set_picture_set_projects,
)
from pixlstash.services.set_lock_service import (
    enforce_set_not_locked,
)
from pixlstash.services.smart_sets import (
    SmartFilterError,
    claim_rows_in_session,
    custom_smart_set_ids_in_session,
    new_smart,
    record_hand_edit,
    reset_to_automatic_in_session,
)
from pixlstash.services.stack_membership import expand_picture_ids_to_stacks
from pixlstash.routes._helpers import open_picture_for, picture_path_for
from pixlstash.routes.pictures import select_pictures_for_listing
from pixlstash.routes.pictures._helpers import (
    _enrich_stack_counts,
    _get_hidden_tags_from_request,
    _narrow_stack_fields,
    _token_scope_clause,
)
from pixlstash.utils.library_layout import Facet
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.service.filter_helpers import (
    fetch_scope_allowed_picture_ids,
    fetch_scope_allowed_set_ids,
    filter_visible_project_ids,
    narrow_cross_object_ids,
    narrow_picture_project_ids,
    narrow_project_fields,
    visible_project_ids,
)
from pixlstash.utils.field_allowlist import (
    CHARACTER_CROSS_OBJECT_FIELDS,
    PICTURE_SET_CROSS_OBJECT_FIELDS,
)
from pixlstash.scoring import (
    find_pictures_by_character_likeness,
    find_pictures_by_smart_score,
    get_smart_score_penalised_tags_from_request,
)
from pixlstash.utils.http_cache import conditional_file_response
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.image_processing.transparency import opaque_rgb
from pixlstash.utils.service.scope_table import scope_id_subquery
from pixlstash.utils.service.smart_set_refresher import (
    refresh_smart_sets,
    refusal_reason,
)
from pixlstash.utils.path_utils import resolve_path_within
from pixlstash.utils.serialization_utils import safe_model_dict
from pixlstash.utils.stack.stack_utils import deduplicate_by_stack
from pixlstash.utils.query.predicate_filter import (
    _SQLITE_MAX_INT,
    PredicateFilter,
    json_id,
    numeric_id,
)

logger = get_logger(__name__)

_UNSET = object()

# The most a training set's ``building`` state may hold, serialised: the build
# screen's form, a few sheet runs and the picker's choices fit in a few KB.
MAX_BUILDING_BYTES = 256 * 1024


class PictureSetResponse(BaseModel):
    """Picture set metadata as returned by set listing and lookup endpoints."""

    model_config = ConfigDict(extra="allow")

    id: Optional[int] = None
    name: Optional[str] = None
    description: Optional[str] = None
    project_id: Optional[int] = PydanticField(
        default=None,
        description=(
            "The set's primary project - the lowest id in ``project_ids``, or null "
            "when it belongs to no project. Kept for backwards compatibility; "
            "prefer ``project_ids``, which lists every project."
        ),
    )
    project_ids: list[int] = PydanticField(
        default_factory=list,
        description=(
            "Every project this picture set belongs to, lowest id first. A set may "
            "be shared across several projects."
        ),
    )
    set_icon: Optional[str] = None
    set_color: Optional[str] = None
    locked: bool = False
    parent_set_id: Optional[int] = PydanticField(
        default=None, description="The set this one sits under, if any."
    )
    parent_character_id: Optional[int] = PydanticField(
        default=None, description="The person this set sits under, if any."
    )
    building: Optional[dict] = PydanticField(
        default=None,
        description=(
            "A training set still being built: what its build screen holds. "
            "Null once the set is finished, and for every other set."
        ),
    )
    smart: Optional[dict] = PydanticField(
        default=None,
        description=(
            "A smart set's rule: ``filter`` (the ``GET /pictures`` query string "
            "its members come from), ``summary`` (that filter in words), "
            "``removed`` (pictures the owner took out, "
            "which the filter does not put back) and, on the set list, "
            "``custom`` (the owner has edited its members by hand) and "
            "``refused`` (why the listing refused its filter on the last "
            "refresh, so the set no longer changes; null otherwise). Null for "
            "an ordinary set, and for a scoped caller."
        ),
    )
    picture_count: Optional[int] = None
    top_picture_ids: Optional[list[int]] = None
    thumbnail_url: Optional[str] = None


class PictureSetCreateResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    picture_set: dict


class PictureSetPicturesResponse(BaseModel):
    """Set contents response.

    Covers both shapes returned by ``get_picture_set``: the ``info=true`` path
    returns picture set metadata (id/name/.../picture_count), while the default
    path returns ``{"pictures": [...], "set": {...}}``. All fields are optional
    so neither shape drops data, and ``extra="allow"`` keeps anything else.
    """

    model_config = ConfigDict(extra="allow")

    pictures: Optional[list[dict]] = None
    set: Optional[PictureSetResponse] = None
    id: Optional[int] = None
    name: Optional[str] = None
    description: Optional[str] = None
    project_id: Optional[int] = None
    project_ids: list[int] = PydanticField(
        default_factory=list,
        description="Every project this picture set belongs to, lowest id first.",
    )
    set_icon: Optional[str] = None
    set_color: Optional[str] = None
    locked: bool = False
    picture_count: Optional[int] = None


class PictureSetUpdateResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str


class PictureSetDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    deleted_id: int
    stopped_runs: int = 0


class PictureSetMembersResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    picture_ids: list[int]


class PictureSetAddPictureResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str


class PictureSetRemovePictureResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str


class PictureSetBulkAddResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    added: int


class PictureSetBulkReplaceResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    members: int
    removed: int


class LockedSetSummary(BaseModel):
    """One locked set and the ids of the pictures it currently freezes."""

    model_config = ConfigDict(extra="allow")

    id: int
    name: str
    picture_ids: list[int] = []


class LockedSetMembersResponse(BaseModel):
    """All locked sets visible to the caller, with their frozen member ids.

    Lets the frontend learn which pictures are read-only (and by which set) in one
    round-trip, for grid badges, overlay reasons, and context-menu tooltips.
    """

    model_config = ConfigDict(extra="allow")

    sets: list[LockedSetSummary] = []


def _building_from(payload: dict):
    """The ``building`` a create or update sends: a JSON object, null, or
    ``_UNSET`` when the key is absent. Anything else, or an object past
    ``MAX_BUILDING_BYTES``, is refused with 400."""
    if "building" not in payload:
        return _UNSET
    building = payload["building"]
    if building is None:
        return None
    if not isinstance(building, dict):
        raise HTTPException(
            status_code=400, detail="building must be an object or null"
        )
    if len(json.dumps(building)) > MAX_BUILDING_BYTES:
        raise HTTPException(status_code=400, detail="building is too large")
    return building


def _building_run_keys(building) -> list[str]:
    """The sheet runs a set's build names in ``run_keys``: what a delete stops."""
    keys = (building or {}).get("run_keys") if isinstance(building, dict) else None
    return (
        [str(k) for k in keys if isinstance(k, str) and k]
        if isinstance(keys, list)
        else []
    )


def _in_scope_stack_mates(
    session: Session,
    ids: list[int],
    scope_allowed: set[int] | None,
    *,
    include_deleted: bool = False,
    member_filter=None,
) -> set[int]:
    """The members of the stacks that the live pictures in *ids* belong to.

    A member outside *scope_allowed*, the token's picture scope (``None`` for
    the owner), is left out, so a stack cannot widen a share link past its
    grant. *member_filter*, when given, narrows both *ids* and the members.
    """
    seed_query = select(Picture.stack_id).where(
        Picture.id.in_(
            scope_id_subquery(session, ids, name="_pixlstash_stack_mate_seed_ids")
        ),
        Picture.deleted.is_(False),
        Picture.stack_id.is_not(None),
    )
    if member_filter is not None:
        seed_query = seed_query.where(member_filter)
    stack_ids = list(set(session.exec(seed_query).all()))
    if not stack_ids:
        return set()
    member_query = select(Picture.id).where(
        Picture.stack_id.in_(
            scope_id_subquery(
                session, stack_ids, name="_pixlstash_stack_mate_stack_ids"
            )
        )
    )
    if not include_deleted:
        member_query = member_query.where(Picture.deleted.is_(False))
    if member_filter is not None:
        member_query = member_query.where(member_filter)
    members = set(session.exec(member_query).all())
    if scope_allowed is not None:
        members &= scope_allowed
    return members


def _membership_summary(verb: str, preposition: str, set_name: list[str]):
    """The undo line of a set change: ``Added 1 picture to Calendar 2027``.

    *set_name* is filled by the change itself, the one place that reads the set
    row. A person's own reference set is named for nobody, so it stays "a set".
    """

    def summary(_before: dict, after: dict) -> Optional[str]:
        n = len(after)
        if not n:
            return None
        name = set_name[0] if set_name else None
        if not name or name == "reference_pictures":
            name = "a set"
        return f"{verb} {n} picture{'' if n == 1 else 's'} {preposition} {name}"

    return summary


def create_router(server) -> APIRouter:
    router = APIRouter()

    def _announce_set_ids(picture_ids, origin_client_id) -> None:
        """Name the pictures whose sets changed.

        A card's set tabs read ``set_ids``, a listing-only value that the
        blanket ``updated`` event does not lead the grid to re-read.
        """
        if not picture_ids:
            return
        server.vault.notify(
            EventType.CHANGED_PICTURES,
            {
                "picture_ids": list(picture_ids),
                "source": "ui",
                "origin_client_id": origin_client_id,
                "change_kind": "updated",
                "fields": ["set_ids"],
            },
        )

    def _ensure_unique_set_name(session, name: str, project_ids, exclude_set_id=None):
        """Raises 409 if a set with the same name (case-insensitive) already
        exists in **any** of the given projects.  Unscoped sets (no projects) are
        exempt - they have no uniqueness requirement.

        Since issue #125 a set can be in several projects at once, so the clash
        check spans every project it is joining, not just its primary one.
        """
        wanted = sorted({int(pid) for pid in (project_ids or []) if pid is not None})
        if not wanted:
            return
        stmt = (
            select(PictureSet.id)
            .join(
                PictureSetProjectMember,
                PictureSetProjectMember.set_id == PictureSet.id,
            )
            .where(
                PictureSetProjectMember.project_id.in_(wanted),
                func.lower(PictureSet.name) == name.lower(),
            )
        )
        if exclude_set_id is not None:
            stmt = stmt.where(PictureSet.id != exclude_set_id)
        if session.exec(stmt).first():
            raise HTTPException(
                status_code=409,
                detail=f"A picture set named '{name}' already exists in this project.",
            )

    def _resolve_target_project_ids(payload: dict, current: list[int] | None):
        """Resolve the requested project membership set from a request payload.

        Accepts the multi-project ``project_ids`` list (issue #125) and the legacy
        single ``project_id`` scalar, in that precedence order.

        Args:
            payload: The parsed request body.
            current: The set's existing project ids, returned unchanged when the
                payload mentions neither key. ``None`` for a create.

        Returns:
            ``(target_project_ids, provided)`` - the full target membership set,
            and whether the payload asked for a project change at all.

        Raises:
            HTTPException: ``400`` when either key is not an integer / list of
                integers.
        """
        if "project_ids" in payload:
            raw_ids = payload.get("project_ids")
            if raw_ids is None:
                return [], True
            if not isinstance(raw_ids, (list, tuple, set)):
                raise HTTPException(
                    status_code=400, detail="project_ids must be a list"
                )
            try:
                project_ids = sorted({int(v) for v in raw_ids if v is not None})
                if any(abs(v) > _SQLITE_MAX_INT for v in project_ids):
                    raise OverflowError
            except (TypeError, ValueError, OverflowError) as exc:
                raise HTTPException(
                    status_code=400, detail="Invalid project_id"
                ) from exc
            return project_ids, True
        if "project_id" in payload:
            raw = payload.get("project_id")
            if raw is None:
                return [], True
            try:
                project_id = int(raw)
                if abs(project_id) > _SQLITE_MAX_INT:
                    raise OverflowError
            except (TypeError, ValueError, OverflowError) as exc:
                raise HTTPException(
                    status_code=400, detail="Invalid project_id"
                ) from exc
            return [project_id], True
        return (list(current) if current is not None else []), False

    def _project_membership_exists(project_id_value: int):
        return exists(
            select(PictureProjectMember.picture_id).where(
                PictureProjectMember.picture_id == Picture.id,
                PictureProjectMember.project_id == project_id_value,
            )
        )

    def _project_membership_unassigned():
        return ~exists(
            select(PictureProjectMember.picture_id).where(
                PictureProjectMember.picture_id == Picture.id
            )
        )

    def _hidden_tag_condition(hidden_tags: list[str]):
        """SQL predicate: the correlated ``Picture`` carries no hidden tag.

        The in-SQL counterpart of ``_filter_hidden_picture_ids``, for query
        paths that must not read a picture id list into Python first (issue
        #651). Same matching rule: a picture is hidden when it has ANY tag whose
        lowercased value is in ``hidden_tags``.

        Args:
            hidden_tags: Tag names to hide, matched case-insensitively.

        Returns:
            A correlated ``NOT EXISTS`` expression, or ``None`` when there is
            nothing to hide and the caller should add no condition at all.
        """
        hidden_tag_set = {str(tag).strip().lower() for tag in hidden_tags or [] if tag}
        if not hidden_tag_set:
            return None
        return ~exists(
            select(Tag.picture_id).where(
                Tag.picture_id == Picture.id,
                Tag.tag.is_not(None),
                func.lower(Tag.tag).in_(hidden_tag_set),
            )
        )

    def _filter_hidden_picture_ids(
        session, picture_ids: list[int], hidden_tags: list[str]
    ) -> list[int]:
        if not picture_ids or not hidden_tags:
            return picture_ids
        hidden_tag_set = {str(tag).strip().lower() for tag in hidden_tags if tag}
        id_scope = scope_id_subquery(
            session, picture_ids, name="_pixlstash_set_hidden_check_ids"
        )
        rows = session.exec(
            select(Tag.picture_id).where(
                Tag.picture_id.in_(id_scope),
                Tag.tag.is_not(None),
                func.lower(Tag.tag).in_(hidden_tag_set),
            )
        ).all()
        hidden_ids = {row for row in rows if row is not None}
        return [pic_id for pic_id in picture_ids if pic_id not in hidden_ids]

    def _find_reference_character_id_for_set(picture_set_id):
        # Find reference_character_id if this is a reference set
        def find_reference_character(session, picture_set_id):
            character = Character.find(
                session,
                select_fields=["reference_picture_set_id"],
                reference_picture_set_id=picture_set_id,
            )
            logger.debug(
                f"Found reference character for set {picture_set_id}: {character}"
            )
            return character[0].id if character else None

        return server.vault.db.run_immediate_read_task(
            find_reference_character, picture_set_id
        )

    def _require_scope_allows_picture_set(request: Request, set_id: int):
        """Raise 403 if the token scope does not cover the requested picture set.

        Thin delegation to the single membership implementation in
        ``pixlstash/authz/membership.py`` (backend refactor plan §3.7, Step 4).
        The authz gate calls the same function directly for SET_SCOPED routes;
        Step 5 removes this shim.
        """
        enforce_set_scope(server, request, set_id)

    @router.get(
        "/picture_sets",
        summary="List picture sets",
        description="Returns picture sets with visible member counts, top pictures, and thumbnail URLs.",
        response_model=list[PictureSetResponse],
    )
    def get_picture_sets(request: Request, project_id: str | None = Query(None)):
        # Restrict listing to the token's resource when a scoped READ token is used
        token_scope = getattr(request.state, "token_scope", None)
        scope_set_id_filter = None
        if token_scope is not None and token_scope.resource_type == "picture_set":
            scope_set_id_filter = token_scope.resource_id
        elif token_scope is not None and token_scope.resource_type == "project":
            # Restrict to sets belonging to the authorised project
            project_id = str(token_scope.resource_id)
        elif token_scope is not None and token_scope.resource_type is not None:
            # Any other scoped token (e.g. character) has no access to picture sets
            return []
        # A scoped token may read the set but must not learn which *other*
        # projects it belongs to (issue #125 / R1).
        visible_projects = visible_project_ids(server, request)
        hidden_tags = _get_hidden_tags_from_request(server, request)

        project_filter = None
        set_project_id_filter = None  # filters which sets are returned
        if project_id is not None:
            if project_id == "UNASSIGNED":
                project_filter = _project_membership_unassigned()
                set_project_id_filter = picture_set_in_no_project()
            else:
                try:
                    _pid_int = int(project_id)
                    project_filter = _project_membership_exists(_pid_int)
                    set_project_id_filter = picture_set_in_project(_pid_int)
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail="Invalid project_id")

        def fetch_sets(session):
            sets_query = (
                select(PictureSet)
                .options(selectinload(PictureSet.reference_character))
                .order_by(func.lower(PictureSet.name))
            )
            if set_project_id_filter is not None:
                sets_query = sets_query.where(set_project_id_filter)
            if scope_set_id_filter is not None:
                sets_query = sets_query.where(PictureSet.id == scope_set_id_filter)
            sets = session.exec(sets_query).all()
            # One query for every listed set's project membership, so the
            # multi-project set is exposed without an N+1 (issue #125).
            listed_ids = [int(s.id) for s in sets if s.id is not None]
            project_ids_by_set: dict[int, list[int]] = {}
            if listed_ids:
                for sid, pid in session.exec(
                    select(
                        PictureSetProjectMember.set_id,
                        PictureSetProjectMember.project_id,
                    ).where(PictureSetProjectMember.set_id.in_(listed_ids))
                ).all():
                    project_ids_by_set.setdefault(int(sid), []).append(int(pid))
            # Counts and previews for EVERY listed set in two queries, not two
            # per set (issue #651). The previous shape read the complete member
            # id list of every set into Python, passed it back as an `IN` bind
            # list to filter hidden tags, counted it with `len(set(...))`, and
            # passed it back a third time to pick the top 3. On a large library
            # that is the dominant cost of the sidebar's set list, and the bind
            # list is unbounded: past SQLITE_LIMIT_VARIABLE_NUMBER (a
            # compile-time constant, 250k on the build this was measured on,
            # but as low as 32766 elsewhere) the endpoint fails outright.
            #
            # Nothing here materialises a member id in Python any more, so the
            # only `IN` list left is over the LISTED SETS, which is bounded by
            # what the sidebar can show.
            counts_by_set: dict[int, int] = {}
            top_ids_by_set: dict[int, list[int]] = {}
            if listed_ids:
                member_conditions = [
                    PictureSetMember.set_id.in_(listed_ids),
                    Picture.deleted.is_(False),
                ]
                if project_filter is not None:
                    member_conditions.append(project_filter)
                hidden_condition = _hidden_tag_condition(hidden_tags)
                if hidden_condition is not None:
                    member_conditions.append(hidden_condition)

                # DISTINCT in its own subquery, not on the ranked select: a
                # window function is evaluated BEFORE DISTINCT, so duplicate
                # member rows would each receive a different row_number and
                # survive the de-duplication. The old code de-duplicated
                # implicitly (`len(set(...))`, and `IN` collapsing repeats), so
                # this preserves the counts it produced.
                visible_members = (
                    select(
                        PictureSetMember.set_id.label("set_id"),
                        PictureSetMember.picture_id.label("picture_id"),
                    )
                    .join(Picture, Picture.id == PictureSetMember.picture_id)
                    .where(*member_conditions)
                    .distinct()
                    .subquery()
                )

                for set_id, member_count in session.exec(
                    select(visible_members.c.set_id, func.count())
                    .select_from(visible_members)
                    .group_by(visible_members.c.set_id)
                ).all():
                    counts_by_set[int(set_id)] = int(member_count)

                ranked_members = (
                    select(
                        visible_members.c.set_id,
                        visible_members.c.picture_id,
                        func.row_number()
                        .over(
                            partition_by=visible_members.c.set_id,
                            order_by=(
                                nullslast(desc(Picture.score)),
                                nullslast(desc(Picture.aesthetic_score)),
                                nullslast(desc(Picture.imported_at)),
                                desc(Picture.id),
                            ),
                        )
                        .label("rank"),
                    )
                    .select_from(visible_members)
                    .join(Picture, Picture.id == visible_members.c.picture_id)
                    .subquery()
                )

                for set_id, picture_id in session.exec(
                    select(ranked_members.c.set_id, ranked_members.c.picture_id)
                    .where(ranked_members.c.rank <= 3)
                    .order_by(ranked_members.c.set_id, ranked_members.c.rank)
                ).all():
                    if picture_id is None:
                        continue
                    top_ids_by_set.setdefault(int(set_id), []).append(int(picture_id))

            custom_ids = custom_smart_set_ids_in_session(
                session, [int(s.id) for s in sets if s.smart]
            )
            result = []
            for s in sets:
                set_dict = safe_model_dict(s)
                if s.smart:
                    # Custom: the owner's own rows or removals (#2148).
                    set_dict["smart"] = {
                        **s.smart,
                        "custom": s.id in custom_ids,
                        # A rule saved before a check was added (#3190,
                        # #3240) fails every refresh: the owner sees why.
                        "refused": refusal_reason(
                            server.vault.library_uuid, int(s.id), s.smart.get("filter")
                        ),
                    }
                narrow_project_fields(
                    set_dict, project_ids_by_set.get(int(s.id), []), visible_projects
                )
                set_dict["picture_count"] = counts_by_set.get(int(s.id), 0)
                set_dict["top_picture_ids"] = top_ids_by_set.get(int(s.id), [])
                set_dict["thumbnail_url"] = f"/picture_sets/{s.id}/thumbnail"
                result.append(set_dict)
            return result

        result = safe_model_dict(server.vault.db.run_immediate_read_task(fetch_sets))
        # The reference character rides along whole: a scoped token sees it only
        # when the character is in its scope, and then narrowed like any
        # character payload.
        narrow_cross_object_ids(
            server, request, result, PICTURE_SET_CROSS_OBJECT_FIELDS
        )
        nested = [row.get("reference_character") for row in result]
        nested = [character for character in nested if character]
        narrow_cross_object_ids(server, request, nested, CHARACTER_CROSS_OBJECT_FIELDS)
        if visible_projects is not None:
            for character in nested:
                primary = character.get("project_id")
                narrow_project_fields(
                    character, [primary] if primary else [], visible_projects
                )
        logger.debug(f"Fetched picture set {result}")
        return result

    @router.get(
        "/picture_sets/locked-members",
        summary="List locked sets and their frozen pictures",
        description=(
            "Returns every locked picture set the caller may see, each with the ids "
            "of its non-deleted member pictures. Read-only, cheap (touches only "
            "locked sets), and the single source the frontend uses to badge locked "
            "pictures. Registered before /picture_sets/{id} so the literal segment "
            "is not captured by the numeric id path parameter."
        ),
        response_model=LockedSetMembersResponse,
    )
    def get_locked_set_members(request: Request):
        # Scope: owner/unscoped sees all locked sets; a picture_set-scoped token
        # sees only its own set; a project-scoped token only that project's sets;
        # any other scoped token has no visibility into sets.
        token_scope = getattr(request.state, "token_scope", None)
        scope_set_id = None
        scope_project_id = None
        if token_scope is not None and token_scope.resource_type == "picture_set":
            scope_set_id = token_scope.resource_id
        elif token_scope is not None and token_scope.resource_type == "project":
            scope_project_id = token_scope.resource_id
        elif token_scope is not None and token_scope.resource_type is not None:
            return {"sets": []}

        def fetch_locked(session):
            sets_query = select(PictureSet).where(PictureSet.locked.is_(True))
            if scope_set_id is not None:
                sets_query = sets_query.where(PictureSet.id == scope_set_id)
            if scope_project_id is not None:
                sets_query = sets_query.where(picture_set_in_project(scope_project_id))
            locked_sets = session.exec(
                sets_query.order_by(func.lower(PictureSet.name))
            ).all()
            scope_clause = _token_scope_clause(request)
            payload = []
            for s in locked_sets:
                member_query = (
                    select(PictureSetMember.picture_id)
                    .join(Picture, Picture.id == PictureSetMember.picture_id)
                    .where(
                        PictureSetMember.set_id == s.id,
                        Picture.deleted.is_(False),
                    )
                )
                if scope_clause is not None:
                    member_query = member_query.where(scope_clause)
                member_ids = [
                    int(m) for m in session.exec(member_query).all() if m is not None
                ]
                payload.append(
                    {
                        "id": int(s.id),
                        "name": s.name,
                        "picture_ids": sorted(set(member_ids)),
                    }
                )
            return payload

        sets = server.vault.db.run_immediate_read_task(fetch_locked)
        return {"sets": sets}

    @router.get(
        "/projects/{project_name}/picture_sets/{picture_set_name}",
        summary="Get picture set by project name and set name",
        description="Returns picture set metadata for a named set within a named project.",
        response_model=PictureSetResponse,
    )
    def get_picture_set_by_name(
        request: Request, project_name: str, picture_set_name: str
    ):
        visible_projects = visible_project_ids(server, request)

        def fetch(session):
            project = session.exec(
                select(Project).where(func.lower(Project.name) == project_name.lower())
            ).first()
            # Scope guard on the PROJECT half of the path, before the membership
            # query below can answer from it (#708 condition 2). Without it the
            # three outcomes - set in this project (200), project exists but does
            # not hold it (404 "Picture set not found"), project does not exist
            # (404 "Project not found") - told a set-scoped token which projects
            # exist and which hold its set. A token that may not see the project
            # now gets the same 403 in all three cases; an owner is unaffected
            # and still gets the 404s below.
            enforce_project_path_scope(
                server, request, int(project.id) if project is not None else None
            )
            if project is None:
                raise HTTPException(status_code=404, detail="Project not found")
            picture_set = session.exec(
                select(PictureSet).where(
                    picture_set_in_project(project.id),
                    func.lower(PictureSet.name) == picture_set_name.lower(),
                )
            ).first()
            if picture_set is None:
                raise HTTPException(status_code=404, detail="Picture set not found")
            payload = safe_model_dict(picture_set)
            narrow_project_fields(
                payload,
                picture_set_project_ids(session, int(picture_set.id)),
                visible_projects,
            )
            return payload

        result = server.vault.db.run_immediate_read_task(fetch)
        # Scope guard (BOLA): a resource-scoped token may only read its own set -
        # the id-based twin (get_picture_set) already does this.
        _require_scope_allows_picture_set(request, int(result["id"]))
        return result

    # Palette and icon list kept in sync with the frontend constants.
    _SET_COLORS = [
        "#e53935",
        "#00acc1",
        "#f4511e",
        "#039be5",
        "#ff7043",
        "#546e7a",
        "#fb8c00",
        "#1e88e5",
        "#fdd835",
        "#3949ab",
        "#c0ca33",
        "#9c27b0",
        "#7cb342",
        "#8e24aa",
        "#43a047",
        "#d81b60",
        "#00897b",
        "#f06292",
        "#00bfa5",
        "#6d4c41",
        "#ff5252",
        "#00e5ff",
        "#ff6d00",
        "#2979ff",
        "#ffd740",
        "#651fff",
        "#64dd17",
        "#e040fb",
        "#1de9b6",
        "#f50057",
        "#b71c1c",
        "#006064",
        "#e65100",
        "#0d47a1",
        "#827717",
        "#4a148c",
        "#1b5e20",
        "#880e4f",
        "#004d40",
        "#37474f",
        "#ce93d8",
        "#ef9a9a",
        "#81d4fa",
        "#ff8a65",
        "#ffb300",
        "#80cbc4",
        "#a1887f",
        "#76ff03",
    ]
    # Same order as SET_ICONS in frontend/src/utils/setAppearance.js, so a set
    # created through the API rotates through the palette the UI shows.
    _SET_ICONS = [
        "mdi-camera",
        "mdi-image-multiple",
        "mdi-image-album",
        "mdi-bookmark",
        "mdi-folder-image",
        "mdi-camera-iris",
        "mdi-film",
        "mdi-image-frame",
        "mdi-star",
        "mdi-heart",
        "mdi-crown",
        "mdi-trophy",
        "mdi-flag",
        "mdi-alert",
        "mdi-fire",
        "mdi-diamond-stone",
        "mdi-account-group",
        "mdi-human-male-female-child",
        "mdi-baby-face-outline",
        "mdi-human-child",
        "mdi-dog",
        "mdi-cat",
        "mdi-baby-carriage",
        "mdi-home-heart",
        "mdi-hanger",
        "mdi-tshirt-crew",
        "mdi-shoe-heel",
        "mdi-sunglasses",
        "mdi-hat-fedora",
        "mdi-bag-personal",
        "mdi-watch",
        "mdi-tie",
        "mdi-home",
        "mdi-bed",
        "mdi-sofa",
        "mdi-music",
        "mdi-television",
        "mdi-shower",
        "mdi-desk-lamp",
        "mdi-fireplace",
        "mdi-silverware-fork-knife",
        "mdi-cup",
        "mdi-glass-cocktail",
        "mdi-food-apple",
        "mdi-cake-variant",
        "mdi-coffee",
        "mdi-pizza",
        "mdi-beer",
        "mdi-airplane",
        "mdi-beach",
        "mdi-hiking",
        "mdi-city-variant",
        "mdi-pine-tree",
        "mdi-flower",
        "mdi-map-marker",
        "mdi-tent",
        "mdi-car",
        "mdi-bike",
        "mdi-run",
        "mdi-bus",
        "mdi-train",
        "mdi-motorbike",
        "mdi-walk",
        "mdi-tram",
        "mdi-basketball",
        "mdi-football",
        "mdi-weight-lifter",
        "mdi-swim",
        "mdi-table-tennis",
        "mdi-ski",
        "mdi-bowling",
        "mdi-golf",
        "mdi-briefcase",
        "mdi-gamepad-variant",
        "mdi-monitor",
        "mdi-school",
        "mdi-code-braces",
        "mdi-chart-bar",
        "mdi-stethoscope",
        "mdi-flask",
    ]

    def _next_from_palette(palette, last_value, used):
        """The palette entry after ``last_value``, skipping anything in ``used``.

        A ``last_value`` that is not in the palette (None, the ``cards``
        sentinel, a value from an older palette) starts the scan at the head.
        """
        start = palette.index(last_value) + 1 if last_value in palette else 0
        for offset in range(len(palette)):
            candidate = palette[(start + offset) % len(palette)]
            if candidate not in used:
                return candidate
        return palette[start % len(palette)]

    def _auto_assign_icon_color(session, project_ids):
        """Return the (icon, color) a new set defaults to (#457).

        Rotates on from the newest set that carries a palette icon/colour, so
        consecutive sets differ. Taking the first *unused* entry instead handed
        out ``mdi-camera``/red again for every set created in a fresh project,
        and again whenever an earlier default had been replaced by hand.

        Args:
            session: A pre-opened session.
            project_ids: The projects the new set is joining. Siblings - whose
                icons and colours are skipped so they stay distinguishable in
                one list - are the sets sharing any of them; with no projects,
                every set is a sibling (the pre-#125 unscoped behaviour).
        """
        wanted = sorted({int(pid) for pid in (project_ids or []) if pid is not None})
        siblings = session.exec(
            select(PictureSet.set_icon, PictureSet.set_color)
            .join(
                PictureSetProjectMember,
                PictureSetProjectMember.set_id == PictureSet.id,
            )
            .where(PictureSetProjectMember.project_id.in_(wanted))
            .distinct()
            if wanted
            else select(PictureSet.set_icon, PictureSet.set_color)
        ).all()
        # Newest set holding a palette value - reference sets and sets left on
        # the card-stack default carry none, so they are skipped by the filter.
        last_icon = session.exec(
            select(PictureSet.set_icon)
            .where(PictureSet.set_icon.in_(_SET_ICONS))
            .order_by(PictureSet.id.desc())
            .limit(1)
        ).first()
        last_color = session.exec(
            select(PictureSet.set_color)
            .where(PictureSet.set_color.in_(_SET_COLORS))
            .order_by(PictureSet.id.desc())
            .limit(1)
        ).first()
        icon = _next_from_palette(
            _SET_ICONS, last_icon, {row[0] for row in siblings if row[0]}
        )
        color = _next_from_palette(
            _SET_COLORS, last_color, {row[1] for row in siblings if row[1]}
        )
        return icon, color

    @router.post(
        "/picture_sets",
        summary="Create picture set",
        description=(
            "Creates a new picture set with name and optional description. Accepts "
            "``project_ids`` (a list of projects the set joins) or the legacy "
            "single ``project_id``, and at most one of ``parent_set_id`` and "
            "``parent_character_id`` to create it as a child set. ``building`` "
            "creates it as a training set still being built. ``smart_filter`` "
            "(a ``GET /pictures`` query string) creates a smart set, whose "
            "members come from that filter and follow the library; "
            "``smart_summary`` is that filter in words, for display."
        ),
        response_model=PictureSetCreateResponse,
    )
    def create_picture_set(request: Request, payload: dict = Body(...)):
        name = payload.get("name")
        description = payload.get("description", "")
        project_ids, _provided = _resolve_target_project_ids(payload, None)
        set_icon = payload.get("set_icon", _UNSET)
        set_color = payload.get("set_color", _UNSET)
        parent_set_id = payload.get("parent_set_id")
        parent_character_id = payload.get("parent_character_id")
        building = _building_from(payload)
        if not name:
            raise HTTPException(status_code=400, detail="name is required")
        smart = None
        if payload.get("smart_filter") is not None:
            try:
                smart = new_smart(payload["smart_filter"], payload.get("smart_summary"))
            except SmartFilterError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

        def create_set(session, name, description, project_ids, set_icon, set_color):
            _ensure_unique_set_name(session, name, project_ids)
            validate_parent(session, None, parent_set_id, parent_character_id)
            auto_icon, auto_color = _auto_assign_icon_color(session, project_ids)
            picture_set = PictureSet(
                name=name,
                description=description,
                set_icon=set_icon if set_icon is not _UNSET else auto_icon,
                set_color=set_color if set_color is not _UNSET else auto_color,
                parent_set_id=parent_set_id,
                parent_character_id=parent_character_id,
                building=None if building is _UNSET else building,
                smart=smart,
            )
            session.add(picture_set)
            session.commit()
            session.refresh(picture_set)
            if project_ids:
                # Single write path for the join rows and the primary-project FK.
                set_picture_set_projects(session, picture_set, project_ids)
                session.commit()
                session.refresh(picture_set)
            created = picture_set.dict()
            created["project_ids"] = picture_set_project_ids(
                session, int(picture_set.id)
            )
            return created

        set_dict = server.vault.db.run_task(
            create_set,
            name,
            description,
            project_ids,
            set_icon,
            set_color,
            priority=DBPriority.IMMEDIATE,
        )
        if smart is not None:
            refresh_smart_sets(
                server,
                [set_dict["id"]],
                getattr(request.state, "origin_client_id", None),
            )
        return {"status": "success", "picture_set": set_dict}

    @router.post(
        "/picture_sets/membership",
        summary="Batch set membership lookup",
        description=(
            "Given a list of picture IDs, returns a map of set_id → [picture_ids] "
            "for every set the caller can see that contains at least one of the "
            "requested pictures. "
            "Also expands stack siblings so all stack members are considered. "
            "Used by the AddToSet menu to load membership in a single request."
        ),
        response_model=dict,
    )
    def get_batch_membership(
        request: Request,
        picture_ids: list[int] = Body(default=[]),
        include_deleted: bool = Body(False),
    ):
        if not picture_ids:
            return {}

        # Scope guard (BOLA): restrict a READ-scoped share token to picture ids
        # within its granted resource.  None == owner / unscoped == no filter.
        scope_allowed = fetch_scope_allowed_picture_ids(server, request)
        if scope_allowed is not None:
            picture_ids = [pid for pid in picture_ids if pid in scope_allowed]
            if not picture_ids:
                return {}
        visible_set_ids = fetch_scope_allowed_set_ids(server, request)

        def fetch_membership(session, ids: list[int], include_deleted: bool):
            # Expand stacks: include all stack siblings of requested pictures.
            expanded_ids = set(ids) | _in_scope_stack_mates(
                session, ids, scope_allowed, include_deleted=include_deleted
            )

            # Find all set memberships for the expanded id set.
            filters = [
                PictureSetMember.picture_id.in_(
                    scope_id_subquery(
                        session, expanded_ids, name="_pixlstash_membership_ids"
                    )
                )
            ]
            if not include_deleted:
                filters.append(Picture.deleted.is_(False))
            rows = session.exec(
                select(PictureSetMember.set_id, PictureSetMember.picture_id)
                .join(Picture, Picture.id == PictureSetMember.picture_id)
                .where(*filters)
            ).all()

            result: dict[int, list[int]] = {}
            for set_id, pid in rows:
                if visible_set_ids is not None and int(set_id) not in visible_set_ids:
                    continue
                result.setdefault(int(set_id), []).append(int(pid))
            return result

        return server.vault.db.run_immediate_read_task(
            fetch_membership, picture_ids, include_deleted
        )

    @router.get(
        "/picture_sets/{id}/thumbnail",
        summary="Get picture set thumbnail",
        description="Returns or generates a cached composite thumbnail representing top-scoring pictures in a set.",
        response_class=Response,
        responses={200: {"content": {"image/png": {}}}},
    )
    def get_picture_set_thumbnail(id: int, request: Request):
        # 25: the collage records its members' files and their modification
        # times. (24 laid a transparent picture over white; 22 is the 16-bit
        # grey fix's, #3924, and 23 the CMYK fix's, #4252; 20 left a picture
        # whose links lead outside the library out of a share link's collage.)
        thumbnail_cache_version = 25
        cache_dir = os.path.join(server.vault.image_root, "tmp", "set_thumbnails")
        os.makedirs(cache_dir, exist_ok=True)
        hidden_tags = _get_hidden_tags_from_request(server, request)
        hidden_key = "|".join(sorted(tag for tag in hidden_tags if tag))
        scope_clause = _token_scope_clause(request)
        # The file is streamed after this handler returns, so a share link
        # caches its collage apart from the owner's: a render landing on a
        # shared file in between would be sent in place of the link's own.
        cache_name = f"picture_set_{id}"
        if scope_clause is not None:
            token_scope = request.state.token_scope
            cache_name += f"_{token_scope.resource_type}_{token_scope.resource_id}"
        cache_path = resolve_path_within(cache_dir, f"{cache_name}.png")
        meta_path = resolve_path_within(cache_dir, f"{cache_name}.json")

        def fetch_top_picture_ids(
            session: Session,
            set_id: int,
            active_hidden_tags: list[str],
        ):
            # One query, and no member id list in Python. The list endpoint's
            # per-set scan was the same shape and had the same unbounded `IN`
            # (issue #651); this is that fix applied to the single-set path,
            # picking the same top 3 by the same ordering.
            conditions = [
                PictureSetMember.set_id == set_id,
                Picture.deleted.is_(False),
            ]
            hidden_condition = _hidden_tag_condition(active_hidden_tags)
            if hidden_condition is not None:
                conditions.append(hidden_condition)
            if scope_clause is not None:
                conditions.append(scope_clause)
            rows = session.exec(
                select(Picture.id)
                .join(PictureSetMember, PictureSetMember.picture_id == Picture.id)
                .where(*conditions)
                .distinct()
                .order_by(
                    nullslast(desc(Picture.score)),
                    nullslast(desc(Picture.aesthetic_score)),
                    nullslast(desc(Picture.imported_at)),
                    desc(Picture.id),
                )
                .limit(3)
            ).all()
            return [row for row in rows if row is not None]

        top_ids = server.vault.db.run_immediate_read_task(
            fetch_top_picture_ids,
            set_id=id,
            active_hidden_tags=hidden_tags,
        )
        if not top_ids:
            raise HTTPException(status_code=404, detail="No pictures found for set")

        def fetch_picture_paths(session: Session, picture_ids: list[int]):
            rows = session.exec(
                select(Picture.id, Picture.file_path).where(Picture.id.in_(picture_ids))
            ).all()
            return {int(row[0]): row[1] for row in rows if row and row[0] is not None}

        path_map = server.vault.db.run_immediate_read_task(
            fetch_picture_paths, picture_ids=top_ids
        )
        resolved_paths = {
            picture_id: picture_path_for(server.vault, request, file_path)
            for picture_id, file_path in path_map.items()
            if file_path
        }

        if os.path.exists(cache_path) and os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as handle:
                    meta = json.load(handle)
                if (
                    meta.get("version") == thumbnail_cache_version
                    and meta.get("picture_ids") == top_ids
                    and meta.get("hidden_key") == hidden_key
                    # A recorded file is one a member still lives at (a layout
                    # move repoints the row); a rotate rewrites it in place, and
                    # one that cannot be reached (an offline drive) keeps the cover.
                    and all(
                        path in resolved_paths.values()
                        and (
                            not os.path.exists(path)
                            or os.stat(path).st_mtime_ns == mtime_ns
                        )
                        for path, mtime_ns in meta["sources"]
                    )
                ):
                    return conditional_file_response(request, cache_path)
            except Exception as exc:
                logger.debug("Failed to read picture set thumbnail cache: %s", exc)

        # 256, not the 64 this fan was authored at: consumers outside the app
        # render it far larger than the in-app card. Every pixel constant below
        # is written as a multiple of `scale`, so the composite is *rendered*
        # bigger rather than upscaled -- the old code fitted a ~90 px fan into
        # 64 px, and simply raising the output size alone would have blown that
        # up instead. `target_size` is derived from `scale` rather than the
        # reverse because only whole multiples of the authored 64 reproduce the
        # geometry. Bump `thumbnail_cache_version` above when this changes.
        scale = 4
        target_size = 64 * scale
        work_size = 256 * scale
        card_height = int(target_size * 0.75)
        card_width = max(1, int(card_height * 0.7))
        card_size = (card_width, card_height)
        angles = [20, 5, -20]
        offsets = [(0, 0), (0, 0), (0, -4 * scale)]
        base = Image.new("RGBA", (work_size, work_size), (0, 0, 0, 0))
        pivot_x = work_size // 2
        pivot_y = work_size // 2

        def build_card(image: Image.Image | None):
            if image is None:
                card = Image.new("RGBA", card_size, (255, 255, 255, 255))
            else:
                card = ImageOps.fit(image, card_size, Image.LANCZOS)
                if card.mode != "RGBA":
                    card = card.convert("RGBA")
            mask = Image.new("L", card_size, 0)
            draw = ImageDraw.Draw(mask)
            draw.rounded_rectangle(
                (0, 0, card_size[0], card_size[1]), radius=6 * scale, fill=255
            )
            card.putalpha(mask)
            draw = ImageDraw.Draw(card)
            draw.rounded_rectangle(
                (-2 * scale, -2 * scale, card_size[0] + scale, card_size[1] + scale),
                radius=7 * scale,
                outline=(170, 170, 170, 255),
                width=2 * scale,
            )
            return card

        cards = []
        sources = []
        for picture_id in top_ids:
            file_path = path_map.get(picture_id)
            try:
                with open_picture_for(server.vault, request, file_path) as picture_file:
                    mtime_ns = os.fstat(picture_file.fileno()).st_mtime_ns
                    sources.append((resolved_paths.get(picture_id), mtime_ns))
                    img = opaque_rgb(
                        exif_transposed(Image.open(picture_file)), source=file_path
                    )
            except Exception as exc:
                logger.warning(
                    "Set cover: picture id=%s (%s) could not be read: %s",
                    picture_id,
                    file_path,
                    exc,
                )
                img = None
            cards.append(build_card(img))

        while len(cards) < 3:
            cards.append(build_card(None))

        # Map highest score to right/front, then middle, then left/back
        right_card = cards[0]
        middle_card = cards[1]
        left_card = cards[2]
        cards = [left_card, middle_card, right_card]

        # Layering: left (bottom), middle, right (top)
        layer_order = [0, 1, 2]

        for layer_index, card_index in enumerate(layer_order):
            card = cards[card_index]
            angle = angles[card_index]
            offset = offsets[card_index]
            layer = Image.new("RGBA", (work_size, work_size), (0, 0, 0, 0))
            paste_x = pivot_x + offset[0]
            paste_y = pivot_y - card_size[1] + offset[1]
            layer.paste(card, (paste_x, paste_y), card)
            rotated_layer = layer.rotate(
                angle,
                resample=Image.BICUBIC,
                expand=False,
                center=(pivot_x, pivot_y),
                fillcolor=(0, 0, 0, 0),
            )
            base.alpha_composite(rotated_layer)

        alpha = base.split()[-1]
        bbox = alpha.getbbox()
        if bbox:
            pad = 0
            left = max(0, bbox[0] - pad)
            top = max(0, bbox[1] - pad)
            right = min(work_size, bbox[2] + pad)
            bottom = min(work_size, bbox[3] + pad)
            base = base.crop((left, top, right, bottom))

        # Add a subtle drop shadow behind the whole fan
        shadow_layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
        shadow_alpha = base.split()[-1]
        shadow_layer.putalpha(shadow_alpha)
        shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=4 * scale))
        shadow_tint = Image.new("RGBA", base.size, (0, 0, 0, 90))
        shadow = Image.composite(
            shadow_tint,
            Image.new("RGBA", base.size, (0, 0, 0, 0)),
            shadow_layer.split()[-1],
        )
        fan_with_shadow = Image.new("RGBA", base.size, (0, 0, 0, 0))
        fan_with_shadow.alpha_composite(shadow, (2 * scale, 3 * scale))
        fan_with_shadow.alpha_composite(base, (0, 0))
        base = fan_with_shadow

        shadow_alpha = base.split()[-1]
        shadow_bbox = shadow_alpha.getbbox()
        if shadow_bbox:
            shadow_pad = 0
            left = max(0, shadow_bbox[0] - shadow_pad)
            top = max(0, shadow_bbox[1] - shadow_pad)
            right = min(base.width, shadow_bbox[2] + shadow_pad)
            bottom = min(base.height, shadow_bbox[3] + shadow_pad)
            base = base.crop((left, top, right, bottom))

        final_img = ImageOps.fit(
            base,
            (target_size, target_size),
            Image.LANCZOS,
            centering=(0.5, 0.5),
        )

        try:
            final_img.save(cache_path, format="PNG")
            try:
                with open(meta_path, "w", encoding="utf-8") as handle:
                    json.dump(
                        {
                            "version": thumbnail_cache_version,
                            "picture_ids": top_ids,
                            "hidden_key": hidden_key,
                            "sources": sources,
                        },
                        handle,
                    )
            except Exception as exc:
                logger.debug("Failed to write picture set thumbnail metadata: %s", exc)
            return conditional_file_response(request, cache_path)
        except Exception:
            from io import BytesIO

            buf = BytesIO()
            final_img.save(buf, format="PNG")
            return Response(
                content=buf.getvalue(),
                media_type="image/png",
                headers={"X-Content-Type-Options": "nosniff"},
            )

    @router.get(
        "/picture_sets/{id}",
        summary="Get picture set",
        description=(
            "Returns set metadata or member pictures with optional sort, format, and "
            "character-likeness/smart-score modes. By default only the stack leader "
            "picture is returned for each stack. Pass expand_stacks=true to receive "
            "every picture in every stack."
        ),
        response_model=PictureSetPicturesResponse,
    )
    def get_picture_set(
        request: Request,
        id: int,
        info: bool = Query(False),
        sort: str = Query(None),
        descending: bool = Query(True),
        format: list[str] = Query(None),
        character_id: str | None = Query(None),
        reference_character_id: str | None = Query(None),
        project_id: str | None = Query(None),
        fields: str = Query(None),
        min_score: int | None = Query(None),
        max_score: int | None = Query(None),
        smart_score_bucket: str | None = Query(None),
        resolution_bucket: str | None = Query(None),
        expand_stacks: bool = Query(False),
    ):
        # Intrinsic tag/confidence query params are parsed by the shared parser; the
        # remaining filters (format/scores/buckets) arrive as typed Query args above.
        _predicate_filter = PredicateFilter.from_query_params(request)
        unscored = _predicate_filter.unscored
        favourite_only = _predicate_filter.favourite_only
        colour_filter = _predicate_filter.colour_filter
        created_from = _predicate_filter.created_from
        created_before = _predicate_filter.created_before
        tags_filter = _predicate_filter.tags_filter
        tags_rejected_filter = _predicate_filter.tags_rejected_filter
        tags_confidence_above_filter = _predicate_filter.tags_confidence_above_filter
        tags_confidence_below_filter = _predicate_filter.tags_confidence_below_filter
        try:
            id = int(id)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Picture set names are not globally unique, so '{id}' "
                    "cannot be used to identify a set unambiguously. "
                    "Use the numeric set ID instead, or look up the set via "
                    "/api/v1/projects/{project_id_or_name}/picture_sets/{name}."
                ),
            )

        sort_mech = None
        if sort:
            try:
                sort_mech = SortMechanism.from_string(sort, descending=descending)
            except ValueError as ve:
                logger.error("Invalid sort mechanism: %s - %s", sort, ve)
                raise HTTPException(status_code=400, detail=str(ve))

        project_filter = None
        if project_id is not None:
            if project_id == "UNASSIGNED":
                project_filter = _project_membership_unassigned()
            else:
                try:
                    project_filter = _project_membership_exists(int(project_id))
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail="Invalid project_id")

        # A scoped token may read the set but must not learn which *other*
        # projects it belongs to (issue #125 / R1). Both serialisation sites
        # below reuse the narrowed list returned here.
        visible_projects = visible_project_ids(server, request)
        # A set filed under a share link's project can still hold pictures that
        # have left the project.
        scope_clause = _token_scope_clause(request)

        def fetch_set(session, id):
            picture_set = session.get(PictureSet, id)
            if not picture_set:
                return None, None, []
            members_query = (
                select(PictureSetMember.picture_id)
                .join(Picture, Picture.id == PictureSetMember.picture_id)
                .where(
                    PictureSetMember.set_id == id,
                    Picture.deleted.is_(False),
                )
            )
            if project_filter is not None:
                members_query = members_query.where(project_filter)
            if scope_clause is not None:
                members_query = members_query.where(scope_clause)
            members = session.exec(members_query).all()
            seen = set()
            picture_ids = []
            for pic_id in members:
                if pic_id is None:
                    continue
                if pic_id in seen:
                    continue
                seen.add(pic_id)
                picture_ids.append(pic_id)
            return (
                picture_set,
                picture_ids,
                filter_visible_project_ids(
                    picture_set_project_ids(session, id), visible_projects
                ),
            )

        picture_set, picture_ids, set_project_ids = (
            server.vault.db.run_immediate_read_task(fetch_set, id)
        )
        if not picture_set:
            raise HTTPException(status_code=404, detail="Picture set not found")
        hidden_tags = _get_hidden_tags_from_request(server, request)

        def filter_hidden_ids(session, ids):
            return _filter_hidden_picture_ids(session, ids, hidden_tags)

        picture_ids = server.vault.db.run_immediate_read_task(
            filter_hidden_ids, picture_ids
        )

        # Determine whether to collapse stacks to their leaders.
        # expand_stacks=true opt-in from the caller overrides the default.
        # The legacy fields=grid query param also triggers deduplication.
        deduplicate_stacks = not expand_stacks and fields != "full"

        # A stack sibling can fall outside a share token's grant.
        scope_allowed = fetch_scope_allowed_picture_ids(server, request)
        stack_scope = _token_scope_clause(request)

        # If any picture in the set belongs to a stack, treat the entire stack
        # as part of the set - mirroring how stacks work in the regular view.
        def expand_with_stack_members(session, ids):
            if not ids:
                return ids
            mates = _in_scope_stack_mates(
                session, ids, scope_allowed, member_filter=project_filter
            )
            return list(set(ids) | mates) if mates else ids

        picture_ids = server.vault.db.run_immediate_read_task(
            expand_with_stack_members, picture_ids
        )

        # The grid's filters are the listing's: keep what it lists for the same
        # query. The set is the path's and ``character_id`` is the likeness
        # sort's subject, so the listing skips them. Collapsed, it picks each
        # stack's leader as the grid does, inside ``project_id``; that filter
        # alone is applied above, so a read with nothing else skips the listing,
        # and so does one whose other keys filter nothing (a cache-buster): the
        # key check names those, and refuses with 400 a key the listing refuses.
        not_filters = {
            "info",
            "sort",
            "descending",
            "fields",
            "expand_stacks",
            "reference_character_id",
            "set_id",
            "set_ids",
            "set_mode",
            "base_set_id",
            "character_id",
        }
        listing_args = dict(
            server=server,
            request=request,
            sort=None,
            descending=descending,
            offset=0,
            limit=sys.maxsize,
            metadata_fields=["id"],
            exclude_query_params=not_filters,
            stack_leaders_only=deduplicate_stacks,
        )
        filter_keys = request.query_params.keys() - not_filters - {"project_id"}
        if filter_keys and filter_keys - select_pictures_for_listing(
            **listing_args, check_only=True
        ):
            listed_ids = set(
                select_pictures_for_listing(**listing_args, return_ids_only=True)
            )
            picture_ids = [pid for pid in picture_ids if pid in listed_ids]

        if info:
            set_dict = picture_set.dict()
            narrow_project_fields(set_dict, set_project_ids, visible_projects)
            set_dict["picture_count"] = len(picture_ids)
            return set_dict

        if sort_mech and sort_mech.key == SortMechanism.Keys.SMART_SCORE:
            penalised_tags = get_smart_score_penalised_tags_from_request(
                server, request
            )
            pictures = find_pictures_by_smart_score(
                server,
                format,
                0,
                sys.maxsize,
                descending,
                candidate_ids=picture_ids,
                penalised_tags=penalised_tags,
            )
            if deduplicate_stacks:
                pictures = deduplicate_by_stack(pictures)
            pictures = _enrich_stack_counts(server, request, pictures)
            narrow_picture_project_ids(server, request, pictures)
            _narrow_stack_fields(server, request, pictures)
            return {
                "pictures": pictures,
                "set": narrow_project_fields(
                    safe_model_dict(picture_set), set_project_ids, visible_projects
                ),
            }

        if sort_mech and sort_mech.key == SortMechanism.Keys.CHARACTER_LIKENESS:
            if not reference_character_id:
                raise HTTPException(
                    status_code=400,
                    detail="reference_character_id is required for CHARACTER_LIKENESS sort",
                )
            reference_id = numeric_id(reference_character_id)
            if not reference_id:
                raise HTTPException(
                    status_code=400,
                    detail="reference_character_id must be a person's id",
                )
            pictures = find_pictures_by_character_likeness(
                server,
                character_id,
                reference_id,
                0,
                sys.maxsize,
                descending,
                candidate_ids=picture_ids,
            )
            if deduplicate_stacks:
                pictures = deduplicate_by_stack(pictures)
            pictures = _enrich_stack_counts(server, request, pictures)
            narrow_picture_project_ids(server, request, pictures)
            _narrow_stack_fields(server, request, pictures)
            return {
                "pictures": pictures,
                "set": narrow_project_fields(
                    safe_model_dict(picture_set), set_project_ids, visible_projects
                ),
            }

        def fetch_pics(session, picture_ids):
            pics = Picture.find(
                session,
                id=picture_ids,
                sort_mech=sort_mech,
                select_fields=Picture.metadata_fields(),
                format=format,
                include_unimported=True,
                stack_leaders_only=deduplicate_stacks,
                min_score=min_score,
                max_score=max_score,
                unscored=unscored,
                favourite_only=favourite_only,
                colour_filter=colour_filter,
                created_from=created_from,
                created_before=created_before,
                smart_score_bucket=smart_score_bucket,
                resolution_bucket=resolution_bucket,
                tags_filter=tags_filter,
                tags_rejected_filter=tags_rejected_filter,
                tags_confidence_above_filter=tags_confidence_above_filter,
                tags_confidence_below_filter=tags_confidence_below_filter,
                stack_scope=stack_scope,
            )
            return [
                pic.dict(
                    exclude={
                        "file_path",
                        "thumbnail",
                        "text_embedding",
                        "image_embedding",
                    }
                )
                for pic in pics
            ]

        pictures = server.vault.db.run_immediate_read_task(fetch_pics, picture_ids)
        pictures = _enrich_stack_counts(server, request, pictures)
        # The set's own scalar is narrowed just below; the member rows carry the
        # raw `Picture.project_id` from `metadata_fields()` and need the same
        # treatment, one payload shape at a time (issue #719, §16.6).
        narrow_picture_project_ids(server, request, pictures)
        _narrow_stack_fields(server, request, pictures)
        set_payload = safe_model_dict(picture_set)
        narrow_project_fields(set_payload, set_project_ids, visible_projects)
        return {"pictures": pictures, "set": set_payload}

    @router.patch(
        "/picture_sets/{id}",
        summary="Update picture set",
        description=(
            "Updates picture set name and/or description.\n\n"
            "**Project membership.** Send ``project_ids`` (a list) to set the full "
            "set of projects the picture set belongs to - a set may be in several "
            "at once. The legacy single ``project_id`` is still accepted and means "
            "the same as a one-element ``project_ids``; ``null`` on either key "
            "removes the set from every project. ``project_ids`` wins when both "
            "are present. Member pictures follow: they join every project the set "
            "joins, and leave a project it leaves unless another character or "
            "picture set still anchors them there. Re-sending the set's existing "
            "projects is an idempotent repair that heals missing membership rows. "
            "Returns 409 on a name clash inside any target project and 404 for an "
            "unknown project id.\n\n"
            "**Parent.** Sending either ``parent_set_id`` or ``parent_character_id`` "
            "replaces the set's parent with the pair given (a missing key is null), "
            "so both null moves it to the top level. A set cannot sit under itself "
            "or one of its own child sets (400).\n\n"
            "**Building.** ``building`` replaces a training set's build state (a "
            "JSON object, at most 256 KB); ``null`` marks the set finished.\n\n"
            "**Smart sets.** ``smart_reset: true`` forgets the owner's own "
            "additions and removals on a smart set (Reset to automatic); a locked "
            "set refuses it (423). A smart set's members are brought up to date "
            "after every update, so an unlock or a project change shows at once."
        ),
        response_model=PictureSetUpdateResponse,
    )
    def update_picture_set(id: int, request: Request, payload: dict = Body(...)):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        name = payload.get("name")
        description = payload.get("description")
        set_icon = payload.get("set_icon", _UNSET)
        set_color = payload.get("set_color", _UNSET)
        locked_param = payload.get("locked", _UNSET)
        if locked_param is not _UNSET:
            locked_param = bool(locked_param)
        parent_provided = "parent_set_id" in payload or "parent_character_id" in payload
        parent_set_id = payload.get("parent_set_id")
        parent_character_id = payload.get("parent_character_id")
        building = _building_from(payload)
        smart_reset = payload.get("smart_reset") is True

        def update_set(session, id, name, description, set_icon, set_color, locked):
            picture_set = session.get(PictureSet, id)
            if not picture_set:
                return False, False, False, []

            # Capture the projects the set is in before we mutate it, so we can
            # disassociate its member pictures from the ones it leaves.
            old_project_ids = picture_set_project_ids(session, id)
            target_project_ids, project_provided = _resolve_target_project_ids(
                payload, old_project_ids
            )

            # Lock rule: while a set is locked the only accepted PATCH is one that
            # changes nothing but `locked` (i.e. an unlock). Compare each field to
            # its CURRENT value - not mere key presence - so the frontend echoing
            # unchanged fields back is a no-op, not a rejection.
            description_changing = (
                description is not None and description != picture_set.description
            )
            icon_changing = set_icon is not _UNSET and set_icon != picture_set.set_icon
            color_changing = (
                set_color is not _UNSET and set_color != picture_set.set_color
            )
            parent_changing = parent_provided and (
                parent_set_id != picture_set.parent_set_id
                or parent_character_id != picture_set.parent_character_id
            )
            building_changing = (
                building is not _UNSET and building != picture_set.building
            )
            reset_changing = smart_reset and id in custom_smart_set_ids_in_session(
                session, [id]
            )
            name_effective_change = name is not None and name != picture_set.name
            project_effective_change = project_provided and sorted(
                target_project_ids
            ) != sorted(old_project_ids)
            other_effective_change = (
                name_effective_change
                or description_changing
                or project_effective_change
                or icon_changing
                or color_changing
                or parent_changing
                or building_changing
                or reset_changing
            )
            if other_effective_change:
                # Raises 423 iff the set is currently locked; passes through for an
                # unlocked set. A pure unlock (only `locked` differs) is allowed.
                enforce_set_not_locked(session, picture_set, "edit a locked set")

            locked_changed = locked is not _UNSET and bool(locked) != picture_set.locked

            # Resolve the final (name, projects) that would result from this
            # update and check uniqueness before touching anything.
            final_name = name if name is not None else picture_set.name
            name_changing = name is not None and name != picture_set.name
            project_changing = project_effective_change
            if name_changing or project_changing:
                _ensure_unique_set_name(
                    session, final_name, target_project_ids, exclude_set_id=id
                )

            project_assignment_requested = project_provided and bool(target_project_ids)
            pictures_changed = False
            previous_name = picture_set.name
            if name is not None:
                picture_set.name = name
            if description is not None:
                picture_set.description = description

            # Single write path for both the join rows and the primary-project FK;
            # raises 404 for an unknown project id.
            project_change = None
            if project_provided:
                project_change = set_picture_set_projects(
                    session, picture_set, target_project_ids
                )
            if set_icon is not _UNSET:
                picture_set.set_icon = set_icon
            if set_color is not _UNSET:
                picture_set.set_color = set_color
            if building_changing:
                picture_set.building = building
            if reset_changing:
                reset_to_automatic_in_session(session, picture_set)
            if parent_changing:
                validate_parent(session, id, parent_set_id, parent_character_id)
                picture_set.parent_set_id = parent_set_id
                picture_set.parent_character_id = parent_character_id

            # Reconcile member-picture project membership when this update sets
            # or changes the projects. A same-project re-assign (projects provided
            # but unchanged) is the idempotent-repair path that heals historical
            # drift where members are missing membership rows; leaving a project
            # also removes members from it (reference-aware). Shared with
            # character updates via project_membership_service.
            project_id_changed = bool(project_change and project_change.changed)
            if project_assignment_requested or project_id_changed:
                member_ids = [
                    pic_id
                    for pic_id in session.exec(
                        select(PictureSetMember.picture_id).where(
                            PictureSetMember.set_id == id
                        )
                    ).all()
                    if pic_id is not None
                ]
                reconcile_result = reconcile_entity_projects_change(
                    session,
                    picture_ids=member_ids,
                    ensure_project_ids=target_project_ids,
                    remove_project_ids=(
                        project_change.removed if project_change else []
                    ),
                    exclude_set_id=id,
                )
                pictures_changed = reconcile_result.changed

            # Apply the lock toggle last (after the read-only guard above) and
            # collect the member ids so a lock/unlock can refresh their badges.
            locked_member_ids: list[int] = []
            if locked_changed:
                picture_set.locked = bool(locked)
                locked_member_ids = [
                    int(m)
                    for m in session.exec(
                        select(PictureSetMember.picture_id).where(
                            PictureSetMember.set_id == id
                        )
                    ).all()
                    if m is not None
                ]

            if name_changing:
                # **Renaming a set renames its FOLDER; it moves no files**
                # (v1.11 §4). Required, not cosmetic: a folder still carrying
                # the old name names nothing the library knows, so the layout
                # can no longer read it and its pictures fall out of the rule.
                #
                # BEFORE the commit, as its docstring requires: the renames and
                # the ``file_path`` rewrites describing them have to land
                # together, or a failed commit leaves every picture under a
                # renamed folder naming a path that no longer exists. It commits
                # for itself when it renamed anything; the commit below is the
                # fallback for when it did not.
                rename_entity_folders(
                    session,
                    Facet.SET,
                    previous_name,
                    picture_set.name,
                    entity_id=id,
                    image_root=server.vault.image_root,
                )
            session.commit()
            return (
                True,
                project_id_changed or pictures_changed,
                locked_changed,
                locked_member_ids,
            )

        success, project_changed, locked_changed, locked_member_ids = (
            server.vault.db.run_task(
                update_set,
                id,
                name,
                description,
                set_icon,
                set_color,
                locked_param,
                priority=DBPriority.IMMEDIATE,
            )
        )
        if not success:
            raise HTTPException(status_code=404, detail="Picture set not found")
        # A smart set's members follow its rule, edits, lock and projects; an
        # ordinary set is not selected, so this is one cheap read for it.
        refresh_smart_sets(server, [id], origin_client_id)
        if project_changed:
            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "source": "ui",
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )
        if locked_changed:
            # Refresh every member's card so lock badges appear/clear across tabs.
            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": locked_member_ids,
                    "source": "ui",
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )
        return {"status": "success"}

    @router.delete(
        "/picture_sets/{id}",
        summary="Delete picture set",
        description=(
            "Deletes a picture set and all its membership links. Its child sets "
            "move to the top level with their pictures. A training set still "
            "being built also stops the sheet runs its ``building.run_keys`` "
            "names; ``stopped_runs`` says how many were still going."
        ),
        response_model=PictureSetDeleteResponse,
    )
    def delete_picture_set(id: int, request: Request):
        origin_client_id = getattr(request.state, "origin_client_id", None)

        def delete_set(session, id):
            picture_set = session.get(PictureSet, id)
            if not picture_set:
                return None
            # A locked set must be unlocked before it can be deleted (deliberate
            # friction so a misclick can't destroy a frozen eval set).
            enforce_set_not_locked(session, picture_set, "delete a locked set")
            run_keys = _building_run_keys(picture_set.building)
            member_ids = session.exec(
                select(PictureSetMember.picture_id).where(PictureSetMember.set_id == id)
            ).all()
            lift_children(session, set_id=id)
            session.exec(
                update(Picture)
                .where(
                    Picture.id.in_(
                        select(PictureSetMember.picture_id).where(
                            PictureSetMember.set_id == id
                        )
                    )
                )
                .values(metadata_hash=None)
            )
            session.delete(picture_set)
            session.commit()
            return run_keys, member_ids

        deleted = server.vault.db.run_task(
            delete_set, id, priority=DBPriority.IMMEDIATE
        )
        if deleted is None:
            raise HTTPException(status_code=404, detail="Picture set not found")
        run_keys, member_ids = deleted
        _announce_set_ids(member_ids, origin_client_id)
        server.vault.revoke_share_links("picture_set", [id])
        # A training set still being built takes its sheet runs with it. The
        # sheets they already drew stay in the Scrapheap, where they were filed.
        stopped = cancel_runs(run_keys) if run_keys else 0
        if stopped:
            logger.info("Deleting set %s stopped %d sheet runs", id, stopped)
        return {"status": "success", "deleted_id": id, "stopped_runs": stopped}

    @router.get(
        "/picture_sets/{id}/members",
        summary="List picture set members",
        description=(
            "Returns unique picture ids that belong to a set, with optional deleted inclusion. "
            "By default only explicitly stored members are returned. "
            "Pass expand_stacks=true to also include all stack siblings of any member, "
            "which is useful for checking whether a stack is part of the set."
        ),
        response_model=PictureSetMembersResponse,
    )
    def get_picture_set_pictures(
        id: int,
        request: Request,
        include_deleted: bool = Query(False),
        expand_stacks: bool = Query(False),
    ):
        # A stack sibling can fall outside a share token's grant.
        scope_allowed = fetch_scope_allowed_picture_ids(server, request)
        scope_clause = _token_scope_clause(request)

        def fetch_members(session, id, include_deleted, expand_stacks):
            picture_set = session.get(PictureSet, id)
            if not picture_set:
                return None
            filters = [
                PictureSetMember.set_id == id,
            ]
            if not include_deleted:
                filters.append(Picture.deleted.is_(False))
            if scope_clause is not None:
                filters.append(scope_clause)
            members = session.exec(
                select(PictureSetMember.picture_id)
                .join(Picture, Picture.id == PictureSetMember.picture_id)
                .where(*filters)
            ).all()
            picture_ids = list({m for m in members if m is not None})

            if not expand_stacks or not picture_ids:
                return picture_ids

            # Expand stacks: if any member of a stack is in the set, include
            # the other members of that stack so the stack leader is
            # recognised as a set member in the frontend.
            return list(
                set(picture_ids)
                | _in_scope_stack_mates(
                    session, picture_ids, scope_allowed, include_deleted=include_deleted
                )
            )

        picture_ids = server.vault.db.run_immediate_read_task(
            fetch_members, id, include_deleted, expand_stacks
        )
        if picture_ids is None:
            raise HTTPException(status_code=404, detail="Picture set not found")
        return {"picture_ids": picture_ids}

    @router.post(
        "/picture_sets/{id}/members/{picture_id}",
        summary="Add picture to set",
        description="Adds one picture to a set when the set and picture are valid and membership does not already exist.",
        response_model=PictureSetAddPictureResponse,
    )
    def add_picture_to_set(id: int, picture_id: int, request: Request):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        reference_character_id = _find_reference_character_id_for_set(id)

        set_name: list[str] = []

        def add_member(session, id, picture_id, reference_character_id=None):
            picture_set = session.get(PictureSet, id)
            if not picture_set:
                return False
            set_name.append(picture_set.name)
            # Membership of a locked set is frozen - no additions until unlocked.
            enforce_set_not_locked(session, picture_set, "add pictures to a locked set")
            # Sets are atomic for stacks: adding any stacked picture adds every
            # member of its stack.
            target_ids = expand_picture_ids_to_stacks(session, [picture_id])
            pictures = session.exec(
                select(Picture).where(
                    Picture.id.in_(target_ids),
                    Picture.deleted.is_(False),
                )
            ).all()
            if not pictures:
                return False
            added_any = False
            for picture in pictures:
                exists = session.exec(
                    select(PictureSetMember).where(
                        PictureSetMember.set_id == id,
                        PictureSetMember.picture_id == picture.id,
                    )
                ).first()
                if exists is None:
                    session.add(PictureSetMember(set_id=id, picture_id=picture.id))
                    added_any = True
            # A smart set keeps the owner's add over its filter (#2148).
            record_hand_edit(picture_set, added=[picture.id for picture in pictures])
            claim_rows_in_session(
                session, picture_set, [picture.id for picture in pictures]
            )
            # Issue #125: the set may belong to several projects, so the picture
            # joins *all* of them. Reading the primary FK here would leave the
            # picture out of every secondary project the set is shared with.
            reconcile_entity_projects_change(
                session,
                picture_ids=[picture.id for picture in pictures],
                ensure_project_ids=picture_set_project_ids(session, id),
                remove_project_ids=[],
            )
            session.add(picture_set)
            session.flush()
            return added_any

        # Set membership is stack-atomic, so the snapshot expands to the whole
        # stack - otherwise undo would leave the stack siblings in the set.
        success, operation = operation_log_service.run_recorded_metadata_task(
            server.vault,
            add_member,
            id,
            picture_id,
            reference_character_id=reference_character_id,
            op_type="picture_sets.members.add",
            picture_ids=[picture_id],
            expand_stacks=True,
            summary=_membership_summary("Added", "to", set_name),
            **operation_log_service.request_context(request),
        )
        if success:
            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": [picture_id],
                    "source": "ui",
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )
            if operation is not None:
                _announce_set_ids(operation["target_ids"], origin_client_id)
            if reference_character_id is not None:
                server.vault.notify(
                    EventType.CHANGED_CHARACTERS,
                    {
                        "source": "ui",
                        "origin_client_id": origin_client_id,
                    },
                )
        else:
            raise HTTPException(
                status_code=400,
                detail="Failed to add picture to set (set may not exist or picture already in set)",
            )
        return {"status": "success"}

    @router.delete(
        "/picture_sets/{id}/members/{picture_id}",
        summary="Remove picture from set",
        description="Removes one picture membership from a picture set.",
        response_model=PictureSetRemovePictureResponse,
    )
    def remove_picture_from_set(id: int, picture_id: int, request: Request):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        reference_character_id = _find_reference_character_id_for_set(id)

        set_name: list[str] = []

        def remove_member(session, id, picture_id, reference_character_id=None):
            # Membership of a locked set is frozen - no removals until unlocked.
            picture_set = session.get(PictureSet, id)
            if picture_set is not None:
                set_name.append(picture_set.name)
                enforce_set_not_locked(
                    session, picture_set, "remove pictures from a locked set"
                )
            # Sets are atomic for stacks: removing any stacked picture removes
            # every member of its stack from the set. This also covers the case
            # where the requested id is a collapsed-stack leader shown because a
            # different member of its stack is the one actually in the set.
            target_ids = expand_picture_ids_to_stacks(session, [picture_id])
            members = session.exec(
                select(PictureSetMember).where(
                    PictureSetMember.set_id == id,
                    PictureSetMember.picture_id.in_(target_ids),
                )
            ).all()
            if not members:
                return False
            for m in members:
                session.delete(m)
            if picture_set is not None:
                # A smart set keeps the owner's removal over its filter (#2148).
                record_hand_edit(picture_set, removed=[m.picture_id for m in members])
                session.add(picture_set)
            session.flush()
            return True

        # Stack-atomic like the add above: the removal takes the whole stack out,
        # so the snapshot has to cover the whole stack too.
        success, operation = operation_log_service.run_recorded_metadata_task(
            server.vault,
            remove_member,
            id,
            picture_id,
            reference_character_id=reference_character_id,
            op_type="picture_sets.members.remove",
            picture_ids=[picture_id],
            expand_stacks=True,
            summary=_membership_summary("Removed", "from", set_name),
            **operation_log_service.request_context(request),
        )
        if success:
            if operation is not None:
                _announce_set_ids(operation["target_ids"], origin_client_id)
            if reference_character_id is not None:
                server.vault.notify(
                    EventType.CHANGED_CHARACTERS,
                    {
                        "source": "ui",
                        "origin_client_id": origin_client_id,
                    },
                )
        else:
            raise HTTPException(status_code=404, detail="Picture not in set")
        return {"status": "success"}

    @router.post(
        "/picture_sets/{id}/members",
        summary="Bulk add pictures to set",
        description="Adds a batch of pictures to a set (non-destructive). Skips pictures already in the set.",
        response_model=PictureSetBulkAddResponse,
    )
    def bulk_add_pictures_to_set(id: int, request: Request, payload: dict = Body(...)):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        raw_ids = payload.get("picture_ids", [])
        if not isinstance(raw_ids, list):
            raise HTTPException(status_code=400, detail="picture_ids must be a list")
        try:
            picture_ids = [json_id(i) for i in raw_ids]
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400, detail="All picture ids must be integers"
            )
        if not picture_ids:
            return {"status": "success", "added": 0}

        set_name: list[str] = []

        def bulk_add(session, set_id, picture_ids):
            picture_set = session.get(PictureSet, set_id)
            if not picture_set:
                return None
            set_name.append(picture_set.name)
            # Membership of a locked set is frozen - no additions until unlocked.
            enforce_set_not_locked(session, picture_set, "add pictures to a locked set")
            # Sets are atomic for stacks: pull in every member of any stack.
            picture_ids = expand_picture_ids_to_stacks(session, picture_ids)
            existing = set(
                session.exec(
                    select(PictureSetMember.picture_id).where(
                        PictureSetMember.set_id == set_id
                    )
                ).all()
            )
            added = 0
            added_ids: list[int] = []
            for pic_id in picture_ids:
                if pic_id in existing:
                    continue
                pic = session.get(Picture, pic_id)
                if not pic or pic.deleted:
                    continue
                session.add(PictureSetMember(set_id=set_id, picture_id=pic_id))
                added_ids.append(pic_id)
                existing.add(pic_id)
                added += 1
            # A smart set keeps the owner's adds over its filter (#2148),
            # also of pictures its filter had already put in.
            record_hand_edit(picture_set, added=added_ids)
            claim_rows_in_session(session, picture_set, picture_ids)
            session.add(picture_set)
            # Issue #125: propagate to every project the set belongs to, not just
            # the primary FK.
            reconcile_entity_projects_change(
                session,
                picture_ids=added_ids,
                ensure_project_ids=picture_set_project_ids(session, set_id),
                remove_project_ids=[],
            )
            session.flush()
            return added

        added, operation = operation_log_service.run_recorded_metadata_task(
            server.vault,
            bulk_add,
            id,
            picture_ids,
            op_type="picture_sets.members.add",
            picture_ids=picture_ids,
            expand_stacks=True,
            summary=_membership_summary("Added", "to", set_name),
            **operation_log_service.request_context(request),
        )
        if added is None:
            raise HTTPException(status_code=404, detail="Picture set not found")
        if added > 0:
            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": picture_ids,
                    "source": "ui",
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )
            if operation is not None:
                _announce_set_ids(operation["target_ids"], origin_client_id)
            # Same as the single-picture add: a character's reference set
            # changing changes that character.
            if _find_reference_character_id_for_set(id) is not None:
                server.vault.notify(
                    EventType.CHANGED_CHARACTERS,
                    {"source": "ui", "origin_client_id": origin_client_id},
                )
        return {"status": "success", "added": added}

    @router.put(
        "/picture_sets/{id}/members",
        summary="Bulk replace picture set members",
        description=(
            "Atomically replaces the entire member list of a set: every existing "
            "member not named in `picture_ids` is removed. This is the destructive "
            "twin of `POST /picture_sets/{id}/members`, which appends. A request "
            "that would leave the set empty (an empty or missing `picture_ids`, or "
            "ids that are all unknown or deleted) is refused with a 400 unless "
            "`allow_empty` is true. The response reports the members remaining "
            "and how many were removed. To remove single pictures use "
            "`DELETE /picture_sets/{id}/members/{picture_id}`."
        ),
        response_model=PictureSetBulkReplaceResponse,
    )
    def bulk_replace_pictures_in_set(
        id: int, request: Request, payload: dict = Body(...)
    ):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        raw_ids = payload.get("picture_ids", [])
        if not isinstance(raw_ids, list):
            raise HTTPException(status_code=400, detail="picture_ids must be a list")
        try:
            picture_ids = [json_id(i) for i in raw_ids]
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400, detail="All picture ids must be integers"
            )
        allow_empty = payload.get("allow_empty", False) is True

        def bulk_replace(session, set_id, picture_ids):
            picture_set = session.get(PictureSet, set_id)
            if not picture_set:
                return None
            # Membership of a locked set is frozen - no replacement until unlocked.
            enforce_set_not_locked(
                session, picture_set, "replace the members of a locked set"
            )
            # Sets are atomic for stacks: keep every member of any stack together.
            picture_ids = expand_picture_ids_to_stacks(session, picture_ids)
            member_ids: list[int] = []
            for pic_id in dict.fromkeys(picture_ids):
                pic = session.get(Picture, pic_id)
                if pic and not pic.deleted:
                    member_ids.append(pic_id)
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

        def _current_members(session):
            # A replace-all also EVICTS members the request never named. They must
            # be in the snapshot or undo would re-add the new members and never
            # restore the evicted ones - a half-reversible operation.
            return session.exec(
                select(PictureSetMember.picture_id).where(PictureSetMember.set_id == id)
            ).all()

        result, operation = operation_log_service.run_recorded_metadata_task(
            server.vault,
            bulk_replace,
            id,
            picture_ids,
            op_type="picture_sets.members.replace",
            picture_ids=picture_ids,
            resolve_picture_ids=_current_members,
            expand_stacks=True,
            summary=f"Replaced a set's members with {len(picture_ids)} picture(s)",
            **operation_log_service.request_context(request),
        )
        if result is None:
            raise HTTPException(status_code=404, detail="Picture set not found")
        server.vault.notify(
            EventType.CHANGED_PICTURES,
            {
                "picture_ids": picture_ids,
                "source": "ui",
                "origin_client_id": origin_client_id,
                "change_kind": "updated",
            },
        )
        if operation is not None:
            _announce_set_ids(operation["target_ids"], origin_client_id)
        return {"status": "success", **result}

    return router
