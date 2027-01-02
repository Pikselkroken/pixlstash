import hashlib
import json
import os
from collections import defaultdict, deque
from datetime import datetime

from fastapi import (
    Body,
    HTTPException,
    Query,
    Request,
)
from sqlalchemy import text
from pydantic import BaseModel, ConfigDict
from sqlmodel import Session, select
from typing import Literal, Optional

from pixlstash.db_models import (
    Face,
    Picture,
    PictureLikeness,
    SortMechanism,
)
from pixlstash.hub.workflow_card_reads import (
    run_filed_workflow_ids,
    variant_workflows,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.scoring import (
    fetch_smart_score_data,
    get_smart_score_penalised_tags_from_request,
    prepare_smart_score_inputs,
)
from pixlstash.services.comfyui_recipe_service import read_lora_chain_untyped
from pixlstash.services.edit_copies import create_session, edit_copies_root
from pixlstash.utils import open_with
from pixlstash.utils.comfyui_utilities import find_comfy_api_prompt
from pixlstash.utils.host_open import open_in_file_manager, show_in_file_manager
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.library_roots import refuse_path_inside_a_library
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.quality.smart_score_utils import SmartScoreUtils
from pixlstash.utils.serialization_utils import safe_model_dict
from pixlstash.utils.service.scope_table import scope_id_subquery
from pixlstash.utils.sql_chunking import chunked
from pixlstash.services import plugin_service
from pixlstash.services import skin_detail_service
from pixlstash.services.model_shelf_service import recipe_asset_index
from pixlstash.services.workflow_hash import normalized_filename
from pixlstash.utils.service.picture_stats import (
    PictureStatsParams,
    get_cached_picture_stats,
)
from pixlstash.utils.service.filter_helpers import (
    collect_set_filter_ids,
    fetch_assignment_scope,
    fetch_scope_allowed_picture_ids,
    fetch_set_candidate_ids,
    narrow_picture_project_ids,
    normalize_set_mode,
    project_membership_exists_clause,
    project_unassigned_clause,
)
from pixlstash.utils.query.predicate_filter import (
    PredicateFilter,
    inbox_character_id,
    is_truthy_flag,
    json_id,
    numeric_id,
)

from pixlstash.routes._helpers import open_picture_for
from ._helpers import (
    _face_cluster_ids,
    _fetch_hidden_picture_ids,
    _get_hidden_tags_from_request,
    _narrow_stack_fields,
)
from ._listing import _resolve_workflow_filter


logger = get_logger(__name__)


class SortMechanismResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    key: str
    field: Optional[str] = None
    description: Optional[str] = None


class ImagePluginListResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    plugins: list = []


class PicturePluginRunResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str


class LikenessGroupResponse(BaseModel):
    """A picture row belonging to a computed likeness group.

    Picture metadata is large and dynamic; common fields are enumerated and
    ``extra="allow"`` preserves the rest (including the ``stack_index`` and
    ``smartScore`` overlays added by the handler)."""

    model_config = ConfigDict(extra="allow")

    id: Optional[int] = None
    score: Optional[int] = None
    stack_index: Optional[int] = None
    smartScore: Optional[float] = None


class PictureStatsResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    total: Optional[int] = None
    total_tags: Optional[int] = None
    tagged: Optional[int] = None
    untagged: Optional[int] = None
    avg_tags_per_image: Optional[float] = None
    top_tags: Optional[list] = None
    top_cooccurrences: Optional[list] = None
    confidence_histogram: Optional[list] = None
    regular_tags: Optional[list] = None
    score_distribution: Optional[list] = None
    smart_score_distribution: Optional[list] = None
    resolution_distribution: Optional[list] = None
    score_agreement: Optional[dict] = None


class ComfyUIModelOption(BaseModel):
    """One checkpoint or LoRA a picture records, for the filter menu.

    ``value`` is what the picture filter matches on, verbatim. ``name`` is the
    name the owner gave the one shelf model a file of that name is, else
    ``None``. A fact about the library rather than about any picture, so it is
    only ever filled for the unscoped owner: a READ token with no resource
    restriction sees every picture's vocabulary, but is refused the shelf
    itself, and must not read the shelf's names through here.
    """

    value: str
    name: Optional[str] = None


def _with_shelf_names(server, values: list[str], owner: bool) -> list[dict]:
    """Pair each recorded model name with the shelf's name for it.

    A name two shelf rows share resolves to neither, the same rule the recipe
    panel's chips follow. The hub is a separate database from the vault, so
    this is a lookup over the shelf's own index rather than a SQL join.
    """
    names: dict[str, str] = {}
    hub = getattr(server, "hub", None)
    if owner and hub is not None and values:
        try:
            by_name, _by_digest, _filenames, shelf_names = recipe_asset_index(hub)
        except Exception:
            logger.warning(
                "Could not index the model shelf for the filter menu's model "
                "names; the %d option(s) are listed by filename only.",
                len(values),
                exc_info=True,
            )
        else:
            for value in values:
                ids = by_name.get(normalized_filename(value), set())
                if len(ids) == 1:
                    name = shelf_names.get(next(iter(ids)))
                    if name:
                        names[value] = name
    return [{"value": value, "name": names.get(value)} for value in values]


class PictureWorkflowLora(BaseModel):
    node_id: str
    name: Optional[str] = None


class PictureWorkflowVariant(BaseModel):
    picture_count: int
    example_picture_id: int
    # None when the picture carries no ComfyUI `prompt` chunk to read.
    loras: Optional[list[PictureWorkflowLora]] = None


class PictureWorkflowResponse(BaseModel):
    workflow_id: str
    picture_count: int
    variants: list[PictureWorkflowVariant]


def _embedded_loras(server, request: Request, pic_id: int) -> list[dict] | None:
    """The LoRA loaders in *pic_id*'s own ``prompt`` chunk, along the model path.

    The API chunk only: rebuilding an editor graph needs ComfyUI's node
    definitions, and this read never asks ComfyUI. ``None`` when the file has
    no such chunk or cannot be read.
    """
    pics = server.vault.db.run_immediate_read_task(
        Picture.find, id=pic_id, select_fields=["id", "file_path"]
    )
    if not pics:
        return None
    path = pics[0].file_path
    try:
        with open_picture_for(server.vault, request, path) as picture_file:
            metadata = ImageUtils.extract_embedded_metadata(path, picture_file)
        graph = find_comfy_api_prompt(metadata)
    except Exception as exc:
        logger.warning(
            "Could not read the embedded workflow of picture id=%s (%s): %s; "
            "listing its workflow without LoRAs.",
            pic_id,
            path,
            exc,
        )
        return None
    if not graph:
        return None
    return [
        {"node_id": str(slot["node_id"]), "name": slot["name"]}
        for slot in read_lora_chain_untyped(graph)["loaders"]
    ]


class OpenLocationResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str


class OpenWithApp(BaseModel):
    id: str
    name: str
    default: bool = False
    editor: bool = True


class OpenWithListResponse(BaseModel):
    apps: list[OpenWithApp]
    other: bool


class OpenWithRequest(BaseModel):
    """An app from ``GET /open-with``, or the OS's chooser."""

    model_config = ConfigDict(extra="forbid")

    picture_id: int
    app_id: Optional[str] = None
    other: bool = False


class OpenWithResponse(BaseModel):
    session: str
    app_name: Optional[str] = None


def register_routes(router, server):
    @router.get(
        "/sort_mechanisms",
        summary="List picture sort mechanisms",
        description="Returns all available sorting keys and direction semantics supported by picture listing and search endpoints.",
        response_model=list[SortMechanismResponse],
    )
    def get_pictures_sort_mechanisms():
        """Return available sorting mechanisms for pictures."""
        result = SortMechanism.all()
        logger.debug("Returning sort mechanisms: {}".format(result))
        return result

    @router.get(
        "/pictures/plugins",
        include_in_schema=False,
        summary="List image plugins",
        description="Lists available image plugins and their parameter schemas.",
        response_model=ImagePluginListResponse,
    )
    def list_picture_plugins():
        return plugin_service.list_plugins(server.vault)

    @router.post(
        "/pictures/plugins/{name}",
        include_in_schema=False,
        summary="Run image plugin",
        description="Runs a named image plugin on selected pictures and imports the outputs. By default each output is placed in its source picture's stack; pass stack=false to skip stacking while still inheriting the source's set/project/face associations.",
        response_model=PicturePluginRunResponse,
    )
    async def run_picture_plugin(
        request: Request, name: str, payload: dict = Body(...)
    ):
        # Capture the originating tab's client id at request entry; the plugin
        # output import echoes it so that tab can do a targeted grid insert.
        origin_client_id = getattr(request.state, "origin_client_id", None)
        raw_picture_ids = payload.get("picture_ids")
        if not isinstance(raw_picture_ids, list) or not raw_picture_ids:
            raise HTTPException(
                status_code=400, detail="picture_ids must be a non-empty list"
            )

        try:
            picture_ids = [
                json_id(pic_id) for pic_id in raw_picture_ids if pic_id is not None
            ]
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400, detail="picture_ids must contain integers"
            )

        if not picture_ids:
            raise HTTPException(
                status_code=400, detail="picture_ids must contain integers"
            )

        # Skin detail always draws on the original: a result picked here stands
        # for the picture it was drawn from. Swapped before the scope guard, so
        # the guard checks the picture that is read.
        if name == skin_detail_service.PLUGIN_NAME:
            picture_ids = skin_detail_service.originals_of(server, picture_ids)

        # Scope guard (BOLA): a write-capable resource-scoped token may only run
        # plugins on pictures within its granted resource. None == owner /
        # unscoped == no filter. This is all-or-nothing (403 if *any* requested
        # id is out of scope) rather than a silent partial drop, because the
        # optional positional `captions` array below is aligned 1:1 to
        # picture_ids - dropping ids here would misalign captions to the wrong
        # pictures.
        scope_allowed = fetch_scope_allowed_picture_ids(server, request)
        if scope_allowed is not None and any(
            pid not in scope_allowed for pid in picture_ids
        ):
            raise HTTPException(
                status_code=403,
                detail="Token is not authorised to access these pictures",
            )

        parameters = payload.get("parameters") or {}
        if not isinstance(parameters, dict):
            raise HTTPException(status_code=400, detail="parameters must be an object")

        # Optional physical stacking of plugin outputs. Default true preserves
        # the historical behaviour; when false, outputs skip the stack but still
        # inherit the source's set/project/face associations.
        stack = bool(payload.get("stack", True))
        if name == skin_detail_service.PLUGIN_NAME:
            people = parameters.get("people")
            if not isinstance(people, str):
                # The object form is measured as the text it is kept as.
                try:
                    people = json.dumps(people) if people is not None else ""
                except (TypeError, ValueError, RecursionError) as exc:
                    raise HTTPException(
                        status_code=422, detail="The people setting is not valid JSON."
                    ) from exc
            if len(people) > skin_detail_service.MAX_PEOPLE_TEXT:
                raise HTTPException(
                    status_code=422,
                    detail="The people setting is too long to draw.",
                )

        raw_captions = payload.get("captions")
        captions: list[str] | None = None
        if isinstance(raw_captions, list):
            if len(raw_captions) != len(picture_ids):
                raise HTTPException(
                    status_code=400,
                    detail="captions length must match picture_ids length",
                )
            captions = [str(c or "") for c in raw_captions]

        try:
            result = await plugin_service.run_plugin_on_pictures(
                server,
                name,
                picture_ids,
                parameters,
                captions,
                origin_client_id=origin_client_id,
                stack=stack,
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=f"Plugin failed: {exc}")
        if name == skin_detail_service.PLUGIN_NAME:
            skin_detail_service.record_renders(
                server,
                picture_ids,
                result.get("output_picture_ids") or [],
                result.get("created_picture_ids") or [],
                people=skin_detail_service.people_text(parameters.get("people")),
            )
        return result

    @router.get(
        "/pictures/comfyui_models",
        include_in_schema=False,
        summary="List distinct ComfyUI model names",
        response_model=list[ComfyUIModelOption],
    )
    def get_comfyui_models(request: Request):
        # Scope guard (BOLA): a READ-scoped share token may only see the model
        # vocabulary drawn from pictures within its granted resource. None ==
        # owner / unscoped == no filter (full list). An empty set means the
        # scope matched nothing, so return nothing rather than the full list.
        allowed = fetch_scope_allowed_picture_ids(server, request)
        if allowed is not None and not allowed:
            return []
        allowed_ids = list(allowed) if allowed is not None else None

        def fetch(session):
            sql = (
                "SELECT DISTINCT j.value FROM picture p, json_each(p.comfyui_models) j "
                "WHERE p.comfyui_models IS NOT NULL AND p.comfyui_models != '[]' "
                "AND p.deleted = 0"
            )
            if allowed_ids is not None:
                sql += " AND p.id IN (SELECT value FROM json_each(:allowed_ids))"
            sql += " ORDER BY j.value"
            stmt = text(sql)
            if allowed_ids is not None:
                stmt = stmt.bindparams(allowed_ids=json.dumps(allowed_ids))
            rows = session.execute(stmt).all()
            return [r[0] for r in rows if r and r[0]]

        values = server.vault.db.run_immediate_read_task(fetch)
        return _with_shelf_names(
            server, values, owner=server.auth.is_unscoped_owner_request(request)
        )

    @router.get(
        "/pictures/comfyui_loras",
        include_in_schema=False,
        summary="List distinct ComfyUI LoRA names",
        response_model=list[ComfyUIModelOption],
    )
    def get_comfyui_loras(request: Request):
        # Scope guard (BOLA): a READ-scoped share token may only see the LoRA
        # vocabulary drawn from pictures within its granted resource. None ==
        # owner / unscoped == no filter (full list). An empty set means the
        # scope matched nothing, so return nothing rather than the full list.
        allowed = fetch_scope_allowed_picture_ids(server, request)
        if allowed is not None and not allowed:
            return []
        allowed_ids = list(allowed) if allowed is not None else None

        def fetch(session):
            sql = (
                "SELECT DISTINCT j.value FROM picture p, json_each(p.comfyui_loras) j "
                "WHERE p.comfyui_loras IS NOT NULL AND p.comfyui_loras != '[]' "
                "AND p.deleted = 0"
            )
            if allowed_ids is not None:
                sql += " AND p.id IN (SELECT value FROM json_each(:allowed_ids))"
            sql += " ORDER BY j.value"
            stmt = text(sql)
            if allowed_ids is not None:
                stmt = stmt.bindparams(allowed_ids=json.dumps(allowed_ids))
            rows = session.execute(stmt).all()
            return [r[0] for r in rows if r and r[0]]

        values = server.vault.db.run_immediate_read_task(fetch)
        return _with_shelf_names(
            server, values, owner=server.auth.is_unscoped_owner_request(request)
        )

    @router.get(
        "/pictures/workflows",
        include_in_schema=False,
        summary="List the workflows the visible pictures were made with",
        response_model=list[PictureWorkflowResponse],
    )
    def get_picture_workflows(request: Request):
        """The workflows behind the pictures this token can see, with counts.

        The read-only token's answer to "what workflows do I have" (#1616):
        the owner-only ``/workflows`` routes also disclose card names, notes,
        model fixes and covers no picture carries, so this groups only the
        pictures in scope, by the ``workflow_id`` ``get_recipe`` reports for
        each. Every variant's LoRAs are read off one in-scope picture's own
        embedded ``prompt`` chunk, untyped: ComfyUI is never asked, so a fork
        into sampler passes is not told apart here (``get_recipe`` on
        ``example_picture_id`` reads it typed).
        """
        allowed = fetch_scope_allowed_picture_ids(server, request)
        hub = getattr(server, "hub", None)
        if hub is None or (allowed is not None and not allowed):
            return []

        def fetch(session: Session):
            stmt = select(
                Picture.id,
                Picture.workflow_structural_hash,
                Picture.run_workflow_id,
            ).where(Picture.deleted.is_(False))
            if allowed is None:
                return session.exec(stmt).all()
            # The scope narrows in SQL, chunked under SQLite's bound-parameter
            # limit: a project scope can hold more pictures than one IN takes.
            return [
                row
                for ids in chunked(sorted(allowed))
                for row in session.exec(stmt.where(Picture.id.in_(ids))).all()
            ]

        rows = server.vault.db.run_immediate_read_task(fetch)
        live = set(run_filed_workflow_ids(hub))
        placed = variant_workflows(hub)
        # {workflow_id: {variant: [picture ids]}}, the resolution
        # `routes/comfyui._picture_workflow` makes for one picture.
        groups: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
        for pic_id, variant, made_by in rows:
            workflow_id = made_by if made_by in live else placed.get(variant)
            if workflow_id:
                groups[workflow_id][variant or ""].append(pic_id)

        result = []
        # ponytail: one metadata read per variant per call (the extractor's
        # own LRU aside); store the LoRA list on the variant if a large
        # library makes this slow.
        for workflow_id, variants in groups.items():
            entries = [
                {
                    "picture_count": len(ids),
                    "example_picture_id": max(ids),
                    "loras": _embedded_loras(server, request, max(ids)),
                }
                for ids in variants.values()
            ]
            entries.sort(key=lambda e: (-e["picture_count"], e["example_picture_id"]))
            result.append(
                {
                    "workflow_id": workflow_id,
                    "picture_count": sum(e["picture_count"] for e in entries),
                    "variants": entries,
                }
            )
        result.sort(key=lambda w: (-w["picture_count"], w["workflow_id"]))
        return result

    @router.get(
        "/pictures/likeness-groups",
        include_in_schema=False,
        summary="List computed likeness groups",
        description="Builds groups from likeness edges using filtering options such as character, set, format, and threshold.",
        response_model=list[LikenessGroupResponse],
    )
    def get_likeness_groups(
        request: Request,
        threshold: float = 0.0,
        min_group_size: int = 2,
        set_id: int = Query(None),
        set_ids: list[int] = Query(None),
        set_mode: str = Query("union"),
        character_id: str = Query(None),
        unassigned_by: Literal["character", "set"] | None = Query(None),
        project_id: str = Query(None),
        format: list[str] = Query(None),
        tag: list[str] = Query(None),
        rejected_tag: list[str] = Query(None),
        tag_confidence_above: list[str] = Query(None),
        tag_confidence_below: list[str] = Query(None),
        comfyui_model: list[str] = Query(None),
        comfyui_lora: list[str] = Query(None),
        min_score: int = Query(None),
        max_score: int = Query(None),
        unscored: bool = Query(False),
        favourite: bool = Query(False),
    ):
        candidate_ids = None
        only_deleted = (
            is_truthy_flag(request.query_params.get("only_deleted"))
            or character_id == "SCRAPHEAP"
        )
        set_filter_ids = collect_set_filter_ids(
            set_id_value=set_id,
            set_ids_values=set_ids,
        )
        normalized_set_mode = normalize_set_mode(set_mode)

        scope_allowed = fetch_scope_allowed_picture_ids(server, request)
        if set_filter_ids:
            candidate_ids = server.vault.db.run_immediate_read_task(
                fetch_set_candidate_ids,
                set_ids=set_filter_ids,
                set_mode=normalized_set_mode,
                deleted_only=only_deleted,
            )
        elif character_id is not None:
            if character_id == "UNASSIGNED":
                assignment_scope = fetch_assignment_scope(
                    server, request, scope_allowed
                )

                def fetch_unassigned_ids(session):
                    query = select(Picture.id)
                    assignment_project_id = None
                    assignment_unassigned_project = False
                    if project_id == "UNASSIGNED":
                        assignment_unassigned_project = True
                    elif project_id is not None:
                        try:
                            assignment_project_id = int(project_id)
                        except (TypeError, ValueError):
                            logger.warning(
                                "Invalid project_id %r for UNASSIGNED stack assignment scope; treating as global scope",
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
                    query = query.where(
                        *unassigned_conditions,
                        Picture.deleted.is_(False),
                    )
                    return list(session.exec(query).all())

                candidate_ids = set(
                    server.vault.db.run_immediate_read_task(fetch_unassigned_ids)
                )
            elif character_id == "ALL" or character_id == "":
                candidate_ids = None
            elif character_id == "SCRAPHEAP":

                def fetch_deleted_ids(session):
                    rows = session.exec(
                        select(Picture.id).where(
                            Picture.deleted.is_(True),
                        )
                    ).all()
                    return list(rows)

                candidate_ids = set(
                    server.vault.db.run_immediate_read_task(fetch_deleted_ids)
                )
            elif (person_id := numeric_id(character_id)) is not None:

                def fetch_character_ids(session, character_id):
                    rows = session.exec(
                        select(Picture.id).where(
                            Picture.id.in_(
                                select(Face.picture_id).where(
                                    Face.character_id == character_id
                                )
                            ),
                            Picture.deleted.is_(False),
                        )
                    ).all()
                    return list(rows)

                candidate_ids = set(
                    server.vault.db.run_immediate_read_task(
                        fetch_character_ids, person_id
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
                query = select(Picture.id)
                if project_id_value == "UNASSIGNED":
                    query = query.where(project_unassigned_clause(Picture))
                else:
                    try:
                        parsed_project_id = int(project_id_value)
                    except (TypeError, ValueError):
                        raise HTTPException(
                            status_code=400,
                            detail="Invalid project_id",
                        )
                    query = query.where(
                        project_membership_exists_clause(parsed_project_id, Picture)
                    )
                if deleted_only:
                    query = query.where(Picture.deleted.is_(True))
                else:
                    query = query.where(Picture.deleted.is_(False))
                rows = session.exec(query).all()
                return list(rows)

            project_ids = set(
                server.vault.db.run_immediate_read_task(
                    fetch_project_ids,
                    project_id,
                    only_deleted,
                )
            )
            candidate_ids = (
                project_ids if candidate_ids is None else candidate_ids & project_ids
            )

        if format:

            def fetch_format_ids(session, format, deleted_only: bool):
                query = select(Picture.id).where(
                    Picture.format.in_(format),
                )
                if deleted_only:
                    query = query.where(Picture.deleted.is_(True))
                else:
                    query = query.where(Picture.deleted.is_(False))
                rows = session.exec(query).all()
                return list(rows)

            format_ids = set(
                server.vault.db.run_immediate_read_task(
                    fetch_format_ids, format, only_deleted
                )
            )
            candidate_ids = (
                format_ids if candidate_ids is None else candidate_ids & format_ids
            )

        if candidate_ids is None:
            if only_deleted:

                def fetch_deleted_ids(session):
                    rows = session.exec(
                        select(Picture.id).where(
                            Picture.deleted.is_(True),
                        )
                    ).all()
                    return list(rows)

                candidate_ids = set(
                    server.vault.db.run_immediate_read_task(fetch_deleted_ids)
                )
            else:

                def fetch_active_ids(session):
                    rows = session.exec(
                        select(Picture.id).where(
                            Picture.deleted.is_(False),
                        )
                    ).all()
                    return list(rows)

                candidate_ids = set(
                    server.vault.db.run_immediate_read_task(fetch_active_ids)
                )

        # Enforce token scope: scoped tokens must not see pictures outside
        # their authorised resource (picture_set, character, project).
        if scope_allowed is not None:
            candidate_ids = candidate_ids & scope_allowed

        def fetch_likeness(session):
            rows = session.exec(
                select(PictureLikeness).where(PictureLikeness.likeness >= threshold)
            ).all()
            logger.debug(
                "Fetched %d picture likeness rows above threshold=%s",
                len(rows),
                threshold,
            )
            return rows

        rows = server.vault.db.run_immediate_read_task(fetch_likeness)

        neighbors = defaultdict(set)
        for row in rows:
            if candidate_ids is not None:
                if (
                    row.picture_id_a not in candidate_ids
                    or row.picture_id_b not in candidate_ids
                ):
                    continue
            neighbors[row.picture_id_a].add(row.picture_id_b)
            neighbors[row.picture_id_b].add(row.picture_id_a)

        visited = set()
        groups = []
        for node in neighbors:
            if node in visited:
                continue
            stack = set()
            queue = deque([node])
            while queue:
                n = queue.popleft()
                if n in visited:
                    continue
                visited.add(n)
                stack.add(n)
                for nbr in neighbors[n]:
                    if nbr not in visited:
                        queue.append(nbr)
            if len(stack) >= min_group_size:
                groups.append(list(stack))

        groups = sorted(groups, key=min)
        stack_index_map = {}
        ordered_ids = []
        assigned_ids = set()

        if groups:

            def fetch_stack_map(session, ids, deleted_only: bool):
                id_scope = scope_id_subquery(
                    session, ids, name="_pixlstash_likeness_group_ids"
                )
                query = select(Picture.id, Picture.stack_id).where(
                    Picture.id.in_(id_scope),
                )
                if deleted_only:
                    query = query.where(Picture.deleted.is_(True))
                else:
                    query = query.where(Picture.deleted.is_(False))
                return list(session.exec(query).all())

            group_ids = [pic_id for group in groups for pic_id in group]
            stack_rows = server.vault.db.run_immediate_read_task(
                fetch_stack_map,
                group_ids,
                only_deleted,
            )
            stack_map = {row[0]: row[1] for row in stack_rows}
            stack_ids = {stack_id for stack_id in stack_map.values() if stack_id}

            def fetch_stack_members(session, stack_ids, deleted_only: bool):
                if not stack_ids:
                    return []
                stack_scope = scope_id_subquery(
                    session, stack_ids, name="_pixlstash_likeness_group_stack_ids"
                )
                query = select(Picture.id, Picture.stack_id).where(
                    Picture.stack_id.in_(stack_scope),
                )
                if deleted_only:
                    query = query.where(Picture.deleted.is_(True))
                else:
                    query = query.where(Picture.deleted.is_(False))
                return list(session.exec(query).all())

            stack_member_rows = server.vault.db.run_immediate_read_task(
                fetch_stack_members,
                list(stack_ids),
                only_deleted,
            )
            stack_members_map = {}
            for pic_id, stack_id in stack_member_rows:
                if not stack_id:
                    continue
                if scope_allowed is not None and pic_id not in scope_allowed:
                    continue
                stack_members_map.setdefault(stack_id, set()).add(pic_id)
            if scope_allowed is not None:
                # To a token, a stack it holds one member of is no stack.
                stack_map = {
                    pic_id: stack_id
                    if len(stack_members_map.get(stack_id, ())) > 1
                    else None
                    for pic_id, stack_id in stack_map.items()
                }

            group_index = 0
            for group in groups:
                has_unstacked = any(stack_map.get(pic_id) is None for pic_id in group)
                if not has_unstacked:
                    continue
                expanded = set(group)
                for pic_id in group:
                    stack_id = stack_map.get(pic_id)
                    if stack_id:
                        expanded.update(stack_members_map.get(stack_id, set()))
                stack_ids_in_group = {
                    stack_map.get(pic_id)
                    for pic_id in expanded
                    if stack_map.get(pic_id)
                }
                if len(stack_ids_in_group) == 1:
                    stack_id = next(iter(stack_ids_in_group))
                    stack_members = stack_members_map.get(stack_id, set())
                    if expanded.issubset(stack_members):
                        continue
                next_ids = [
                    pic_id for pic_id in sorted(expanded) if pic_id not in assigned_ids
                ]
                if not next_ids:
                    continue
                for pic_id in next_ids:
                    stack_index_map[pic_id] = group_index
                    ordered_ids.append(pic_id)
                    assigned_ids.add(pic_id)
                group_index += 1

        if not ordered_ids:
            return []

        # Post-group filter: if tag/score/comfyui filters are active, keep only
        # groups where at least one member satisfies all the criteria. The full
        # group is still returned - the filter just decides whether the group is
        # shown at all.
        _group_filter = PredicateFilter.from_query_params(request)
        colour_filter = _group_filter.colour_filter
        created_from = _group_filter.created_from
        created_before = _group_filter.created_before
        has_extra_filters = any(
            [
                min_score is not None,
                max_score is not None,
                unscored,
                favourite,
                colour_filter,
                created_from is not None,
                created_before is not None,
                tag,
                rejected_tag,
                tag_confidence_above,
                tag_confidence_below,
                comfyui_model,
                comfyui_lora,
            ]
        )
        if has_extra_filters:

            def fetch_extra_filtered_ids(
                session,
                candidate_ids_list,
                deleted_only: bool,
                min_score_value,
                max_score_value,
                unscored_value,
                tags_filter_value,
                tags_rejected_filter_value,
                tags_confidence_above_filter_value,
                tags_confidence_below_filter_value,
                comfyui_models_filter_value,
                comfyui_loras_filter_value,
                favourite_only_value=False,
                colour_filter_value=None,
                created_from_value=None,
                created_before_value=None,
            ):
                id_scope = scope_id_subquery(
                    session,
                    candidate_ids_list,
                    name="_pixlstash_likeness_group_filter_ids",
                )
                query = select(Picture.id).where(Picture.id.in_(id_scope))
                # This post-filter narrows an already-id-bounded set; only the
                # deleted lifecycle clause plus score/comfyui/tag predicates apply
                # (no format/buckets/face - those were handled when the candidate
                # set was built).  All compiled by the shared PredicateFilter.
                query = PredicateFilter(
                    min_score=min_score_value,
                    max_score=max_score_value,
                    unscored=unscored_value,
                    favourite_only=favourite_only_value,
                    colour_filter=colour_filter_value,
                    created_from=created_from_value,
                    created_before=created_before_value,
                    comfyui_models_filter=comfyui_models_filter_value,
                    comfyui_loras_filter=comfyui_loras_filter_value,
                    tags_filter=tags_filter_value,
                    tags_rejected_filter=tags_rejected_filter_value,
                    tags_confidence_above_filter=tags_confidence_above_filter_value,
                    tags_confidence_below_filter=tags_confidence_below_filter_value,
                    only_deleted=deleted_only,
                ).apply(query)
                return set(session.exec(query).all())

            matching_ids = server.vault.db.run_immediate_read_task(
                fetch_extra_filtered_ids,
                ordered_ids,
                only_deleted,
                min_score,
                max_score,
                unscored,
                tag or None,
                rejected_tag or None,
                tag_confidence_above or None,
                tag_confidence_below or None,
                comfyui_model or None,
                comfyui_lora or None,
                favourite_only_value=favourite,
                colour_filter_value=colour_filter,
                created_from_value=created_from,
                created_before_value=created_before,
            )
            # Determine which group indices have at least one matching picture.
            matching_group_indices = {
                stack_index_map[pid] for pid in matching_ids if pid in stack_index_map
            }
            # Keep all pictures that belong to a kept group.
            ordered_ids = [
                pid
                for pid in ordered_ids
                if stack_index_map.get(pid) in matching_group_indices
            ]
            if not ordered_ids:
                return []

        hidden_ids = _fetch_hidden_picture_ids(server, request, ordered_ids)
        if hidden_ids:
            ordered_ids = [pid for pid in ordered_ids if pid not in hidden_ids]
            if not ordered_ids:
                return []

        def fetch_pictures(session, ids, deleted_only: bool):
            return Picture.find(
                session,
                id=ids,
                select_fields=Picture.metadata_fields(),
                only_deleted=deleted_only,
            )

        ordered_pics = server.vault.db.run_immediate_read_task(
            fetch_pictures, ordered_ids, only_deleted
        )
        pics_by_id = {pic.id: pic for pic in ordered_pics}
        ordered_pics = [pics_by_id.get(pid) for pid in ordered_ids]
        ordered_pics = [pic for pic in ordered_pics if pic is not None]

        smart_score_by_id = {}
        if ordered_pics:
            try:
                penalised_tags = get_smart_score_penalised_tags_from_request(
                    server, request
                )
                good_anchors, bad_anchors, candidates, tag_precisions = (
                    fetch_smart_score_data(
                        server,
                        None,
                        candidate_ids=ordered_ids,
                        penalised_tags=penalised_tags,
                    )
                )
                if candidates:
                    good_list, bad_list, cand_list, cand_ids = (
                        prepare_smart_score_inputs(
                            good_anchors, bad_anchors, candidates
                        )
                    )
                    if cand_list:
                        scores = SmartScoreUtils.calculate_smart_score_batch_numpy(
                            cand_list,
                            good_list,
                            bad_list,
                            config={"tag_precisions": tag_precisions},
                        )
                        smart_score_by_id = {
                            int(pid): float(score)
                            for pid, score in zip(cand_ids, scores)
                            if score is not None
                        }
            except Exception as exc:
                logger.warning(
                    "[stacks] Failed to compute smart scores: %s",
                    exc,
                )

        stacks_by_index = defaultdict(list)
        for pic in ordered_pics:
            pic_dict = safe_model_dict(pic)
            pic_dict["stack_index"] = stack_index_map.get(pic.id)
            if pic.id in smart_score_by_id:
                pic_dict["smartScore"] = smart_score_by_id[pic.id]
            stacks_by_index[pic_dict["stack_index"]].append(pic_dict)

        response = []
        for stack_idx in sorted(stacks_by_index.keys()):
            stack_items = stacks_by_index[stack_idx]
            stack_items.sort(
                key=lambda item: (
                    -(item.get("score") or 0),
                    -(item.get("smartScore") or 0),
                    -(
                        item.get("created_at").timestamp()
                        if isinstance(item.get("created_at"), datetime)
                        else 0.0
                    ),
                    int(item.get("id") or 0),
                )
            )
            response.extend(stack_items)

        # Group rows are built from `metadata_fields()` and returned through a
        # response model with `extra="allow"`, so the raw `Picture.project_id`
        # survives to the wire unless it is narrowed here (issue #719, §16.6).
        narrow_picture_project_ids(server, request, response)
        _narrow_stack_fields(server, request, response)
        return response

    @router.post(
        "/pictures/{id}/open-location",
        include_in_schema=False,
        summary="Open picture location",
        description=(
            "Opens the containing folder of a picture in the OS file manager, "
            "the file selected where the file manager can."
        ),
        response_model=OpenLocationResponse,
    )
    def open_picture_location(id: str):
        try:
            pic_id = int(id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid picture id")

        def get_path(session: Session):
            pic = session.get(Picture, pic_id)
            return pic.file_path if pic else None

        file_path = server.vault.db.run_immediate_read_task(get_path)
        if not file_path:
            raise HTTPException(status_code=404, detail="Picture not found")

        # A library picture's path is relative to the library; a reference
        # picture's is already absolute.
        path = ImageUtils.resolve_picture_path(server.vault.image_root, file_path)
        folder = os.path.dirname(path)
        if not os.path.isdir(folder):
            raise HTTPException(status_code=404, detail="Location not found on disk")

        # The shared opener reads xdg-open's exit status, so a host with no
        # desktop is a refusal rather than an "ok" that opened nothing. A file
        # gone from a folder still there opens the folder, as it always did.
        opened = (
            show_in_file_manager(path)
            if os.path.isfile(path)
            else open_in_file_manager(folder)
        )
        if not opened:
            raise HTTPException(status_code=500, detail="Failed to open location")

        return {"status": "ok"}

    def _open_with_picture(request: Request, pic_id: int) -> tuple[dict, str]:
        """The picture's copy fields and its file on disk; 404 when either is gone."""
        vault = request.state.library_lease.vault

        def fetch(session: Session):
            pic = session.get(Picture, pic_id)
            if pic is None or pic.deleted:
                return None
            return {
                "id": pic.id,
                "file_path": pic.file_path,
                "original_file_name": pic.original_file_name,
                "created_at": pic.created_at,
            }

        picture = vault.db.run_immediate_read_task(fetch)
        if picture is None or not picture["file_path"]:
            raise HTTPException(status_code=404, detail="Picture not found")
        source = vault.library_picture_path(picture["file_path"])
        if not source or not os.path.isfile(source):
            raise HTTPException(status_code=404, detail="Picture file not found")
        return picture, source

    # Not under /pictures/{id}/: the listing is owner data about the host, so
    # the GET has to sit on the READ-token belt (auth.READ_BLOCKED_GET_PATHS),
    # which matches exact paths and prefixes and so cannot single out one
    # route under a path share tokens also read.
    @router.get(
        "/open-with",
        include_in_schema=False,
        summary="List the apps that can open a picture",
        description=(
            "The applications the operating system of the machine running "
            "PixlStash offers for this picture's file type, editors first. "
            "Videos answer an empty list."
        ),
        response_model=OpenWithListResponse,
    )
    def list_open_with_apps(request: Request, picture_id: int):
        _picture, source = _open_with_picture(request, picture_id)
        if VideoUtils.is_video_file(source):
            return {"apps": [], "other": False}
        return {
            "apps": [app.public() for app in open_with.list_apps(source)],
            "other": open_with.has_other_chooser(),
        }

    @router.post(
        "/open-with",
        include_in_schema=False,
        summary="Open a picture in another app",
        description=(
            "Copies the picture into an edit folder on the machine running "
            "PixlStash and opens the copy in an app from GET /open-with "
            "(app_id), or in the OS's own chooser "
            "(other). Saving the copy imports the edit stacked on the original."
        ),
        response_model=OpenWithResponse,
    )
    def open_picture_with(request: Request, payload: OpenWithRequest):
        picture, source = _open_with_picture(request, payload.picture_id)
        if VideoUtils.is_video_file(source):
            raise HTTPException(status_code=415, detail="Videos cannot be opened with")
        app = None
        if payload.other:
            if not open_with.has_other_chooser():
                raise HTTPException(
                    status_code=400, detail="This system has no app chooser"
                )
        else:
            # The id must be one the OS lists for this type right now; nothing
            # the request names is ever executed.
            app = open_with.find_app(source, payload.app_id or "")
            if app is None:
                raise HTTPException(status_code=400, detail="Unknown app")
        lease = request.state.library_lease
        root = edit_copies_root(os.path.dirname(server.server_config_path))
        # Copies written where a library reads would come straight back as
        # pictures, before the edit does.
        refuse_path_inside_a_library(os.path.realpath(root), server, lease.vault)
        try:
            session = create_session(
                picture,
                lease.vault.image_root,
                root,
                library_uuid=lease.library_uuid,
                app_name=app.name if app else None,
                resolve_source=lease.vault.library_picture_path,
            )
        except FileNotFoundError as exc:
            logger.warning(
                "Open with: no edit copy of picture %s: %s", payload.picture_id, exc
            )
            raise HTTPException(status_code=404, detail="Picture file not found")
        try:
            if app is None:
                open_with.launch_other(session["path"])
            else:
                open_with.launch(app, session["path"])
        except OSError as exc:
            logger.error(
                "Open with: could not start %s on %s: %s",
                app.name if app else "the app chooser",
                session["path"],
                exc,
            )
            raise HTTPException(
                status_code=500,
                detail=f"Could not start {app.name if app else 'the app chooser'}",
            )
        return {"session": session["session"], "app_name": app.name if app else None}

    @router.get(
        "/pictures/stats",
        include_in_schema=False,
        summary="Get picture statistics",
        description="Returns tag statistics for the current view filter, cached for 60 seconds.",
        response_model=PictureStatsResponse,
    )
    def get_picture_stats(request: Request):
        cache_key = str(sorted(request.query_params.multi_items()))

        # Include scope identity in the cache key to prevent cross-token cache
        # poisoning when different scoped tokens share the same query params.
        token_scope = getattr(request.state, "token_scope", None)
        if token_scope is not None and token_scope.resource_type is not None:
            cache_key += f"|scope:{token_scope.resource_type}:{token_scope.resource_id}"

        only_penalised_raw = request.query_params.get("only_penalised") or ""
        only_penalised = only_penalised_raw in ("1", "true", "one", "both")
        penalised_cooc_both = only_penalised_raw == "both"
        penalised_tag_set: set[str] | None = None
        if only_penalised:
            raw_penalised = get_smart_score_penalised_tags_from_request(server, request)
            penalised_tag_set = {
                str(t).strip().lower() for t in (raw_penalised or {}).keys() if t
            } or None

        character_id_raw = request.query_params.get("character_id")
        character_ids_raw = request.query_params.getlist("character_ids")
        character_id_list: list[int] = []
        for _v in character_ids_raw:
            _cid = numeric_id(_v)
            if _cid:
                character_id_list.append(_cid)
        character_id_list = sorted(set(character_id_list))
        character_mode_raw = request.query_params.get("character_mode", "union")
        character_mode = (character_mode_raw or "union").strip().lower()
        if character_mode not in {"union", "intersection", "difference", "xor"}:
            character_mode = "union"
        set_id_raw = request.query_params.get("set_id")
        set_ids_raw = request.query_params.getlist("set_ids")
        set_mode_raw = request.query_params.get("set_mode", "union")
        project_id_raw = request.query_params.get("project_id")
        # Intrinsic-attribute query params via the shared parser.  Membership / scope
        # params keep their bespoke handling, and min/max score keep their dedicated
        # HTTPException-on-invalid coercion below.
        _predicate_filter = PredicateFilter.from_query_params(request)
        tags_filter = _predicate_filter.tags_filter or []
        rejected_tags = _predicate_filter.tags_rejected_filter or []
        format_filter = _predicate_filter.format or []
        min_score_raw = request.query_params.get("min_score")
        max_score_raw = request.query_params.get("max_score")
        smart_score_bucket = _predicate_filter.smart_score_bucket
        resolution_bucket = _predicate_filter.resolution_bucket
        file_path_prefix = _predicate_filter.file_path_prefix
        import_source_folder = _predicate_filter.import_source_folder
        face_filter = _predicate_filter.face_filter
        stack_state = _predicate_filter.stack_state
        confidence_tag = request.query_params.get("confidence_tag") or None
        confidence_above = _predicate_filter.tags_confidence_above_filter or []
        confidence_below = _predicate_filter.tags_confidence_below_filter or []
        include = set(request.query_params.getlist("include"))

        only_deleted = (
            is_truthy_flag(request.query_params.get("only_deleted"))
            or character_id_raw == "SCRAPHEAP"
        )
        if character_id_raw == "SCRAPHEAP":
            character_id_raw = None
        character_id_raw = inbox_character_id(
            request.query_params.get("inbox"), character_id_raw
        )
        set_mode = normalize_set_mode(set_mode_raw)
        set_filter_ids = collect_set_filter_ids(
            set_id_value=set_id_raw,
            set_ids_values=set_ids_raw or None,
        )
        try:
            min_score = int(min_score_raw) if min_score_raw is not None else None
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="Invalid min_score: must be an integer",
            ) from exc

        try:
            max_score = int(max_score_raw) if max_score_raw is not None else None
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="Invalid max_score: must be an integer",
            ) from exc

        # Enforce token scope: compute allowed picture IDs for scoped tokens so
        # that stats are restricted to the authorised resource only.
        scope_allowed = fetch_scope_allowed_picture_ids(server, request)
        scoped_picture_ids = list(scope_allowed) if scope_allowed is not None else None
        face_cluster_ids = _face_cluster_ids(
            server,
            request,
            character_id_raw,
            request.query_params.get("face_cluster"),
            request.query_params.get("face_cluster_threshold"),
        )
        shared_picture_ids: set[int] | None = None
        if is_truthy_flag(request.query_params.get("shared_only")):
            # What the owner has shared is not a token's to learn, so under any
            # token the filter matches nothing, as in the grid.
            shared_picture_ids = (
                set(server.auth.get_shared_resource_ids(request, "picture")["ids"])
                if token_scope is None
                else set()
            )
        # A reference change renumbers the clusters, and sharing a picture
        # changes what is shared; neither clears the stats cache. So the key
        # names the pictures: a digest of their ids, as there can be thousands.
        for name, picture_ids in (
            ("face_cluster", face_cluster_ids),
            ("shared", shared_picture_ids),
        ):
            if picture_ids is not None:
                ids_digest = hashlib.sha256(str(sorted(picture_ids)).encode())
                cache_key += f"|{name}:{ids_digest.hexdigest()}"
        hidden_tags = _get_hidden_tags_from_request(server, request)
        if hidden_tags:
            cache_key += f"|hidden_tags:{sorted(hidden_tags)}"
        assignment_scope = (
            fetch_assignment_scope(server, request, scope_allowed)
            if character_id_raw == "UNASSIGNED"
            else None
        )

        params = PictureStatsParams(
            only_deleted=only_deleted,
            set_filter_ids=set_filter_ids,
            set_mode=set_mode,
            character_id_list=character_id_list,
            character_mode=character_mode,
            character_id_raw=character_id_raw,
            project_id_raw=project_id_raw,
            format_filter=format_filter,
            min_score=min_score,
            max_score=max_score,
            unscored=_predicate_filter.unscored,
            favourite_only=_predicate_filter.favourite_only,
            colour_filter=_predicate_filter.colour_filter,
            created_from=_predicate_filter.created_from,
            created_before=_predicate_filter.created_before,
            smart_score_bucket=smart_score_bucket,
            resolution_bucket=resolution_bucket,
            file_path_prefix=file_path_prefix,
            import_source_folder=import_source_folder,
            imported_since=_predicate_filter.imported_since,
            tags_filter=tags_filter,
            rejected_tags=rejected_tags,
            face_filter=face_filter,
            stack_state=stack_state,
            comfyui_models_filter=_predicate_filter.comfyui_models_filter,
            comfyui_loras_filter=_predicate_filter.comfyui_loras_filter,
            impossible_sources=_predicate_filter.impossible_sources,
            workflow_structural_hashes=_resolve_workflow_filter(
                server,
                {
                    "workflow": request.query_params.getlist("workflow") or None,
                    "workflow_lora": request.query_params.get("workflow_lora"),
                },
            ),
            confidence_tag=confidence_tag,
            confidence_above=confidence_above,
            confidence_below=confidence_below,
            include=include,
            penalised_tag_set=penalised_tag_set,
            penalised_cooc_both=penalised_cooc_both,
            scoped_picture_ids=scoped_picture_ids,
            face_cluster_ids=face_cluster_ids,
            shared_picture_ids=shared_picture_ids,
            hidden_tags=hidden_tags,
            assignment_scope=assignment_scope,
        )
        return get_cached_picture_stats(server.vault, params, cache_key)
