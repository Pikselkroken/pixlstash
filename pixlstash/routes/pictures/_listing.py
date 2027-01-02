import inspect
import re
import sys
from datetime import datetime, timezone
from typing import Literal

from fastapi import (
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (
    or_,
)
from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.hub import workflow_cards
from pixlstash.hub.workflow_card_reads import (
    run_filed_workflow_ids,
    variants_in_workflows,
)
from pixlstash.db_models import (
    Face,
    Picture,
    PictureProjectMember,
    SortMechanism,
)
from pixlstash.db_models.guest_score import GuestScore
from pixlstash.db_models.picture import AssignmentScope
from pixlstash.db_models.user_token import UserToken
from pixlstash.pixl_logging import get_logger
from pixlstash.scoring import (
    character_likeness_ranking,
    count_pictures_by_character_likeness,
    find_pictures_by_character_likeness_sql,
)
from pixlstash.utils.serialization_utils import safe_model_dict
from pixlstash.utils.field_allowlist import PICTURE_CROSS_OBJECT_FIELDS
from pixlstash.utils.service.scope_table import scope_id_subquery
from pixlstash.utils.service.filter_helpers import (
    attach_picture_set_ids,
    collect_set_filter_ids,
    fetch_assignment_scope,
    fetch_scope_allowed_picture_ids,
    fetch_set_candidate_ids,
    narrow_cross_object_ids,
    normalize_set_mode,
    project_membership_exists_clause,
    project_unassigned_clause,
    redact_generation_fields,
)
from pixlstash.utils.query.predicate_filter import (
    NOT_MADE_BY,
    ONLY_MADE_BY,
    RUN_VARIANT,
    PredicateFilter,
    inbox_character_id,
    inbox_cutoff,
    is_truthy_flag,
    numeric_id,
    parse_colour_entry,
    parse_instant,
)

from ._helpers import (
    MAX_LISTING_PAGINATION,
    _enrich_scrapheap_retention,
    _enrich_stack_counts,
    _face_cluster_ids,
    _narrow_stack_fields,
    _get_hidden_tags_from_request,
    _token_scope_clause,
)


logger = get_logger(__name__)

# What may reach ``Picture.find(**query_params)`` from the leftovers of a
# listing request: the column filters ``PictureListFilters`` declares, and the
# names the listing's own parsing puts there, which a URL may not name itself.
# ``find`` filters on any other Picture attribute (``column == value``) and
# reads its own keyword arguments from the same splat, so every other key it
# would act on is refused (#3038).
_URL_FILTER_KEYS = frozenset(
    {"id", "project_id", "reference_folder_id", "import_source_folder"}
)
_PARSED_FILTER_KEYS = frozenset(
    {
        "workflow_structural_hashes",
        "tags_filter",
        "tags_rejected_filter",
        "tags_confidence_above_filter",
        "tags_confidence_below_filter",
        "comfyui_models_filter",
        "comfyui_loras_filter",
    }
)
_FIND_ARGUMENTS = frozenset(
    name
    for name, parameter in inspect.signature(Picture.find).parameters.items()
    if parameter.kind is not inspect.Parameter.VAR_KEYWORD
)


class GridPicture(BaseModel):
    """A single picture row as returned by the grid listing endpoints.

    Fields are the projection used when ``fields=grid``; all are optional
    because the exact set returned depends on the requested ``fields`` and on
    server-side enrichment (stack counts, guest-score overlay, thumbnail/face
    data added by ``POST /pictures/thumbnails``).

    **This model is enforced, not just documented.** It is the declared
    ``response_model`` of the grid listing routes, so FastAPI validates every row
    against it and - since the config does not set ``extra="allow"`` - **drops any
    key not declared here**. That is load-bearing beyond tidiness: ``fields=full``
    selects ``Picture.metadata_fields()``, which includes ``project_id``, and the
    only reason those rows do not leak a project id to a token that cannot see it
    is that this model has no ``project_id`` field to serialise it into (§16.6).
    Adding a field here widens what the route returns; removing one silently
    stops returning it.
    """

    model_config = ConfigDict(
        from_attributes=True,
        json_schema_extra={
            "example": {
                "id": 12345,
                "width": 1024,
                "height": 1536,
                "format": "PNG",
                "score": 4,
                "smart_score": 3.87,
                "created_at": "2026-01-14T09:30:00",
                "imported_at": "2026-01-15T18:02:11",
                "stack_id": 87,
                "stack_position": 0,
                "stack_count": 5,
                "file_path": "01a43b7e-dda4-45bb-a912-2ed4b786260d.png",
            }
        },
    )

    id: int | None = Field(None, description="Picture id (primary key).")
    width: int | None = Field(None, description="Image width in pixels.")
    height: int | None = Field(None, description="Image height in pixels.")
    format: str | None = Field(None, description="File format, e.g. PNG, JPEG, MP4.")
    score: int | None = Field(None, description="Manual star rating (0-5).")
    favourite: bool | None = Field(
        None, description="The owner has hearted this picture."
    )
    smart_score: float | None = Field(
        None, description="Model-predicted aesthetic score."
    )
    smartScore: float | None = Field(
        None, description="camelCase alias of smart_score (legacy clients)."
    )
    created_at: datetime | None = Field(
        None, description="When the source file was created."
    )
    imported_at: datetime | None = Field(
        None, description="When the picture was imported into the vault."
    )
    stack_id: int | None = Field(
        None, description="Id of the stack this picture belongs to, if any."
    )
    stack_position: int | None = Field(
        None, description="Position within its stack; 0 is the stack leader."
    )
    stack_count: int | None = Field(
        None,
        description="Number of pictures in the stack (only set on stack leaders "
        "when stack_leaders_only is used).",
    )
    tag_uncertainty: float | None = Field(
        None, description="Aggregate tag-prediction uncertainty."
    )
    anomaly_tag_uncertainty: float | None = Field(
        None, description="Uncertainty restricted to anomaly/problem tags."
    )
    text_score: float | None = Field(
        None, description="Relevance score for the active text search, if any."
    )
    reference_folder_id: int | None = Field(
        None, description="Source reference-folder id for externally-referenced files."
    )
    orientation: int | None = Field(
        None,
        description=(
            "Stored EXIF orientation, 1-8, or null when it has not been read "
            "yet. Carried in the grid projection because it is the cache-buster "
            "for the full-size media URL: an in-place rotate changes nothing "
            "else about the picture."
        ),
    )
    file_path: str | None = Field(
        None,
        description="Path relative to the image root (omitted when grid_lite=true).",
    )
    set_ids: list[int] | None = Field(
        None,
        description=(
            "Ids of the picture sets the picture is in, with fields=grid. "
            "Null for a resource-scoped token."
        ),
    )
    # Not in the grid projection: returned only to a caller that names them in
    # `fields` (the stats rail's Properties for several pictures, #2161). Both
    # are what `GET /pictures/{id}/metadata` already returns for each picture.
    size_bytes: int | None = Field(
        None, description="The file's size in bytes (only when asked for in fields)."
    )
    comfyui_models: str | None = Field(
        None,
        description="JSON list of the checkpoint / UNET names the picture was "
        "generated with; '[]' when it was checked and has none (only when asked "
        "for in fields).",
    )
    purge_at: str | None = Field(
        None,
        description=(
            "Scrapheap view only (`only_deleted=true`). ISO 8601 UTC instant at "
            "which this picture will be permanently deleted by the retention "
            "auto-purge, already including the grace floor that a retention "
            "reduction puts under every deadline. `null` means it will never "
            "be auto-purged - because retention is set to Never, because the "
            "picture is `auto_purge_exempt`, or because it carries no "
            "soft-delete timestamp. Render the countdown from this value; do "
            "not recompute it client-side."
        ),
        examples=["2026-08-21T09:15:00+00:00"],
    )
    auto_purge_exempt: bool | None = Field(
        None,
        description=(
            "Scrapheap view only (`only_deleted=true`). True when the retention "
            "sweep will never destroy this picture, so `purge_at` is null. Show "
            "an exemption badge instead of a countdown; see "
            "`auto_purge_exempt_reason` for which badge."
        ),
        examples=[False],
    )
    auto_purge_exempt_reason: str | None = Field(
        None,
        description=(
            "Scrapheap view only (`only_deleted=true`). Why the picture is "
            "exempt, or null when it is not:\n\n"
            "- `protected` - a reference-folder original with "
            "`allow_delete_file=false`. Permanent and intrinsic; only the "
            "manual, consent-gated delete-forever can destroy it.\n"
            "- `locked` - frozen by a locked picture-set (directly, or via a "
            "stack sibling). Clearable: unlock the set and the picture rejoins "
            "the normal retention schedule.\n\n"
            "When both apply, `protected` wins - it is the stronger reason, and "
            "labelling such a picture merely 'locked' would understate why it "
            "is being kept."
        ),
        examples=["locked"],
    )
    character_likeness: float | None = Field(
        None,
        description=(
            "`sort=CHARACTER_LIKENESS` only. Softmax-weighted cosine similarity "
            "of the picture's best face to `reference_character_id`'s reference "
            "faces, 0.0-1.0, the value the rows are ordered by. `null` for "
            "every other sort."
        ),
        examples=[0.83],
    )


class StreamPicturesResponse(BaseModel):
    """One batch of the streaming listing plus pagination state."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "pictures": [GridPicture.model_config["json_schema_extra"]["example"]],
                "done": False,
                "next_offset": 1000,
            }
        }
    )

    pictures: list[GridPicture] = Field(
        description="Pictures in this batch, in sort order."
    )
    done: bool = Field(
        description="True when the underlying SQL row count for this batch was "
        "<= batch_limit, i.e. there are no further rows to fetch.",
    )
    next_offset: int = Field(
        description="Offset to pass on the next request to continue paginating.",
    )


class PictureCountResponse(BaseModel):
    """Total number of pictures matching the listing filters.

    ``count`` is an integer for every sort (including CHARACTER_LIKENESS,
    which counts via its candidate/character filter); ``null`` is reserved
    for a future sort whose total genuinely cannot be computed cheaply."""

    model_config = ConfigDict(json_schema_extra={"example": {"count": 28259}})

    count: int | None = Field(
        None,
        description="Total matching pictures, or null when not cheaply computable.",
    )


class PictureListFilters:
    """Shared query-param filters for the picture listing endpoints.

    These were previously parsed directly out of ``request.query_params`` and so
    were invisible in the OpenAPI schema. Declaring them here as a ``Depends``
    dependency surfaces them in the generated docs (and validates the typed
    ones) without changing behaviour: the handlers still read the raw values
    from ``request.query_params``.
    """

    def __init__(
        self,
        character_id: str | None = Query(
            None,
            description="Character filter: a character id, or 'UNASSIGNED'.",
            examples=["42"],
        ),
        unassigned_by: Literal["character", "set"] | None = Query(
            None,
            description=(
                "With character_id=UNASSIGNED, narrow 'unassigned' to one half: "
                "'character' (no named face, sets ignored) or 'set' (in no "
                "set, faces ignored). Omitted keeps both."
            ),
        ),
        character_ids: list[str] = Query(
            default=[], description="Multi-character filter (repeatable)."
        ),
        character_mode: str | None = Query(
            None, description="union | intersection | difference | xor"
        ),
        set_id: str | None = Query(None, description="Single picture-set filter."),
        set_ids: list[str] = Query(
            default=[], description="Multi-set filter (repeatable)."
        ),
        set_mode: str | None = Query(
            None, description="union | intersection | difference"
        ),
        base_set_id: str | None = Query(
            None, description="Base set for set_mode=difference."
        ),
        reference_character_id: str | None = Query(
            None, description="Required reference for sort=CHARACTER_LIKENESS."
        ),
        sort_seed: int | None = Query(
            None,
            description=(
                "Seed for sort=RANDOM. The same seed gives the same order on "
                "every page; omitted means seed 0."
            ),
        ),
        min_score: int | None = Query(
            None, description="Minimum star score.", examples=[3]
        ),
        max_score: int | None = Query(
            None, description="Maximum star score.", examples=[5]
        ),
        unscored: bool = Query(
            False,
            description=(
                "Pictures the user never rated: score IS NULL or score = 0. "
                "With min_score/max_score, added to that range rather than "
                "intersected with it, so a range spanning every rating "
                "(min_score=0 or max_score=5) plus unscored is every picture."
            ),
        ),
        favourite: bool = Query(
            False, description="Only the owner's favourite pictures."
        ),
        colour: list[str] = Query(
            [],
            description=(
                "Repeatable colour filter, ANDed: <swatch>:<min_percent>, e.g. "
                "blue:10 keeps pictures at least 10% blue. Swatches: red, orange, "
                "yellow, green, teal, blue, purple, pink, brown, white, grey, black. "
                "Pictures with no colour summary yet never match."
            ),
            examples=["blue:10"],
        ),
        smart_score_bucket: str | None = Query(
            None, description="unscored | 1-2 | 2-3 | 3-4 | 4-5"
        ),
        resolution_bucket: str | None = Query(
            None,
            description="unknown | lt1mp | 1-4mp | 4-8mp | 8-16mp | 16plus",
        ),
        file_path_prefix: str | None = Query(
            None,
            description=(
                "Restrict to the pictures directly in this folder; a folder "
                "ending in `/**` takes its sub-folders too."
            ),
        ),
        face_filter: str | None = Query(
            None, description="with_face | without_face", examples=["with_face"]
        ),
        stack_state: str | None = Query(
            None,
            description=(
                "stacked | unstacked | unresolved. Omit for every picture. "
                "'unresolved' means the picture is in a duplicate group that "
                "carries no verdict yet."
            ),
            examples=["stacked"],
        ),
        shared_only: bool = Query(
            False, description="Only pictures shared with the current user."
        ),
        apply_tag_filter: bool = Query(
            False, description="Apply the user's hidden-tag filter."
        ),
        format: list[str] = Query(
            default=[], description="Filter by file format (repeatable)."
        ),
        tag: list[str] = Query(
            default=[],
            description="Require these tags (repeatable).",
            examples=["sunset"],
        ),
        rejected_tag: list[str] = Query(
            default=[], description="Exclude these tags (repeatable)."
        ),
        tag_confidence_above: list[str] = Query(
            default=[], description="'tag:threshold' prediction filter (repeatable)."
        ),
        tag_confidence_below: list[str] = Query(
            default=[], description="'tag:threshold' prediction filter (repeatable)."
        ),
        comfyui_model: list[str] = Query(
            default=[], description="Filter by ComfyUI model (repeatable)."
        ),
        comfyui_lora: list[str] = Query(
            default=[], description="Filter by ComfyUI LoRA (repeatable)."
        ),
        workflow: list[str] = Query(
            default=[],
            description=(
                "Only pictures made by any of these workflows (repeatable, "
                "OR'd), each named by its id (`auto:<core and families "
                "digest>` or a manual group's id). Resolved to the workflows' "
                "variants; an unknown id matches nothing."
            ),
        ),
        workflow_lora: str | None = Query(
            None,
            description=(
                "Only pictures whose workflow loaded this LoRA file, named by "
                "its stored reference (`asset:<sha256>`, as "
                "`GET /workflows/{workflow_id}/lora-summary` serves it). "
                "Narrows `workflow`, and only exactly one; alone, beside "
                "several workflows, or malformed, it matches nothing."
            ),
        ),
        reference_folder_id: str | None = Query(
            None, description="Filter by reference-folder id."
        ),
        import_source_folder: str | None = Query(
            None, description="Filter by import source folder."
        ),
        created_from: str | None = Query(
            None,
            description=(
                "Only pictures created at or after this ISO 8601 date or time "
                "(a bare date or naive time is UTC). Pictures with no creation "
                "date never match."
            ),
            examples=["2026-01-01T00:00:00Z"],
        ),
        created_before: str | None = Query(
            None,
            description=(
                "Only pictures created strictly before this ISO 8601 date or "
                "time. With created_from, the range between them."
            ),
            examples=["2026-02-01T00:00:00Z"],
        ),
        inbox: Literal["24h", "7d", "14d", "30d", "90d", "all"] | None = Query(
            None,
            description=(
                "Only the Inbox: pictures added (imported) within this period "
                "that have no person and no set. Implies "
                "character_id=UNASSIGNED with both halves; `all` has no "
                "cutoff."
            ),
        ),
        id: list[str] = Query(
            default=[], description="Restrict to specific picture ids (repeatable)."
        ),
        face_cluster: int | None = Query(
            None,
            ge=1,
            description=(
                "With one character_id: only the person's 'Cluster N', "
                "numbered as `GET /face-clusters` lists them (reference "
                "cluster first, then largest first). Recomputed per request."
            ),
        ),
        face_cluster_threshold: float | None = Query(
            None,
            ge=0.05,
            le=0.95,
            description="The face_cluster strictness, as `/face-clusters` takes it.",
        ),
    ):
        # Values are intentionally not stored: the handlers read them from
        # request.query_params. This dependency exists purely to document and
        # validate the query surface in OpenAPI.
        pass


_ASSET_RE = re.compile(r"^asset:[0-9a-f]{64}$")


def _resolve_workflow_filter(server, query_params: dict) -> list[str] | None:
    """``workflow`` / ``workflow_lora`` as variants, or ``None``.

    The workflows are in the hub and the pictures are in the vault, so there is
    no join to write: the workflows are resolved to their variants here and the
    listing matches ``picture.workflow_structural_hash`` against them, the way
    the ComfyUI LoRA filter matches a name against the picture's own column.

    ``workflow`` is repeatable and the workflows are OR'd, like
    ``comfyui_model``: the keys are the union of each one's. That union is
    exact because every automatic workflow's variants leave out the same
    thing (the runs of every workflow whose runs file on it: the live manual
    ones and the automatic ones the owner saved over,
    ``run_filed_workflow_ids``), and such a workflow's own runs arrive by its
    id, past that exclusion.

    **An empty list is a filter, not the absence of one.** A workflow with no
    filed variant - or a workflow the pictures of this library never ran - matches no
    picture, and returning ``None`` for it would widen the grid to the whole
    library instead. Given both, the two narrow each other, as every other pair
    of filters on this route does. ``workflow_lora`` narrows exactly one
    workflow; beside several it matches nothing, like a malformed one.

    Args:
        server: The running server, for the hub.
        query_params: The parsed query params; every key is popped, so an
            unresolved one cannot reach ``Picture.find(**query_params)``.
            ``workflow`` is a list of ids, or one id as a string.

    Returns:
        The keys to match (``predicate_filter.workflow_keys_predicate``: the
        ids of the named workflows whose runs file on them, and automatic
        ones' variants with the run-filed ids whose runs the variants leave
        out; narrowed by a LoRA, the variants that load it, a run-filed
        workflow's own runs standing in as their variants held to its runs),
        or ``None`` when neither param is set.
    """
    # Presence, not truthiness: `?workflow=` names no workflow, and dropping
    # the filter for it would answer a request for one workflow with the whole
    # library - the exact "no results means the filter was ignored" reading the
    # contract tells clients is wrong. An empty value matches nothing, like any
    # other workflow no picture was made with.
    # Popped whatever happens: `Picture.find` now declares this name, so a
    # client sending `?workflow_structural_hashes=abc` would otherwise reach
    # `PredicateFilter` as a bare string and 500 on its `List[str]`. It could
    # never widen anything - it only adds an IN, and the resolution below
    # overwrites it whenever a real filter resolves - but a reachable 500 is
    # its own bug. (Four sibling filters here are unpopped in the same way and
    # are the same class; this closes the one the change adds.)
    query_params.pop("workflow_structural_hashes", None)
    raw = query_params.pop("workflow", None)
    # Deduplicated, in order: a repeated id names the same workflow once.
    workflow_ids = (
        None
        if raw is None
        else list(dict.fromkeys([raw] if isinstance(raw, str) else raw))
    )
    lora = query_params.pop("workflow_lora", None)
    if workflow_ids is None and lora is None:
        return None
    # The one workflow a LoRA may narrow, else None.
    workflow_id = workflow_ids[0] if workflow_ids and len(workflow_ids) == 1 else None
    hub = getattr(server, "hub", None)
    live: list[str] = []
    # The named workflows whose own runs are wanted (by ``run_workflow_id``),
    # the variants wanted in every picture no run-filed workflow made, and the
    # variants wanted only in one workflow's runs.
    own: set[str] = set()
    variants: set[str] = set()
    held: set[str] = set()
    try:
        if hub is None:
            raise LookupError("no hub is attached to this server")
        if workflow_ids is not None:
            live = run_filed_workflow_ids(hub)
            # A manual workflow's pictures are its runs' (it is on no
            # topology, so it has no variant); an automatic one's are its
            # variants', less every run-filed workflow's runs, and - once the
            # owner has saved over it - its own runs' as well.
            own = {wid for wid in workflow_ids if wid in live}
            variants = variants_in_workflows(hub, workflow_ids)
        if lora is not None:
            # Only ever a narrowing of one workflow, and only of a well-formed
            # reference: alone it would parse every stored graph on the hub
            # per request, and this route is open to scoped tokens.
            if workflow_id is not None and _ASSET_RE.match(lora):
                if workflow_id in own:
                    # Its id is every run of it, not a variant: narrow the
                    # variants its own runs made, and keep those to its runs.
                    held = set(
                        workflow_cards.variants_loading(
                            hub, lora, _variants_run_by(server, workflow_id)
                        )
                    )
                    own = set()
                variants = set(
                    workflow_cards.variants_loading(hub, lora, sorted(variants))
                )
            else:
                own, variants = set(), set()
    except Exception as exc:
        # Fail closed, both for a hub that is absent and for one that will not
        # answer: a filter that cannot be resolved must not silently widen the
        # grid to every picture in the library, and it must not 500 a listing
        # the rest of which is perfectly answerable from the vault.
        logger.warning(
            "Could not resolve the workflow filter (workflow=%r, lora=%r): "
            "%s; listing no pictures rather than every picture.",
            workflow_ids,
            lora,
            exc,
        )
        return []
    keys = sorted(own | variants)
    if held:
        keys += [RUN_VARIANT + variant for variant in sorted(held)]
        keys += [ONLY_MADE_BY + workflow_id]
    if variants:
        keys += [NOT_MADE_BY + wid for wid in live]
    return keys


def _variants_run_by(server, workflow_id: str) -> list[str]:
    """The variants a run-filed workflow's own runs made, sorted."""
    return server.vault.db.run_immediate_read_task(
        lambda session: sorted(
            session.exec(
                select(Picture.workflow_structural_hash)
                .where(Picture.run_workflow_id == workflow_id)
                .where(Picture.workflow_structural_hash.is_not(None))
                .distinct()
            ).all()
        )
    )


def _picture_ids_for_characters(
    session: Session, ids: list[int], mode: str
) -> list[int]:
    """The pictures of several people, combined by *mode* (union, intersection, ...)."""
    # Fetch picture_ids keyed by character for all chars
    rows = session.exec(
        select(Face.character_id, Face.picture_id).where(Face.character_id.in_(ids))
    ).all()
    members_by_char: dict[int, set[int]] = {cid: set() for cid in ids}
    for cid, pid in rows:
        members_by_char.setdefault(int(cid), set()).add(int(pid))
    if mode == "intersection":
        result: set[int] | None = None
        for cid in ids:
            current = members_by_char.get(cid, set())
            result = set(current) if result is None else result & current
        return list(result or set())
    if mode == "difference":
        first = members_by_char.get(ids[0], set())
        rest: set[int] = set()
        for cid in ids[1:]:
            rest |= members_by_char.get(cid, set())
        return list(first - rest)
    if mode == "xor":
        xor_u: set[int] = set()
        for cid in ids:
            xor_u |= members_by_char.get(cid, set())
        xor_i: set[int] | None = None
        for cid in ids:
            cur = members_by_char.get(cid, set())
            xor_i = set(cur) if xor_i is None else xor_i & cur
        return list(xor_u - (xor_i or set()))
    # union
    union: set[int] = set()
    for cid in ids:
        union |= members_by_char.get(cid, set())
    return list(union)


def select_pictures_for_listing(
    *,
    server,
    request: Request,
    sort,
    descending,
    offset,
    limit,
    metadata_fields,
    return_ids_only: bool = False,
    exclude_query_params: set[str] | None = None,
    stack_leaders_only: bool = False,
    project_id: int | None = None,
    scope_set_id: int | None = None,
    scope_character_id: int | None = None,
    scope_picture_id: int | None = None,
    stream_state: dict | None = None,
    count_only: bool = False,
    only_deleted: bool = False,
    check_only: bool = False,
):
    """List pictures for a request.

    With `check_only`, it returns right after the key check, which raises 400
    for a key that may not reach ``Picture.find``. It returns the request's keys
    that filter nothing, which ``Picture.find`` ignores (a cache-buster, a typo),
    so a caller can tell whether the request filters at all.

    When `stream_state` is a dict, the function operates in streaming mode:
    it over-fetches by one row at the SQL layer and records the pre-post-filter
    row count in `stream_state["sql_count"]`. This lets the caller decide
    completion (`done = sql_count <= limit`) without relying on the post-filter
    row count, which the historical implementation incorrectly conflated with
    end-of-stream. CHARACTER_LIKENESS now uses a registered SQLite scalar
    function (character_face_likeness) so sorting and pagination happen fully
    at the SQL layer, meaning the standard over-fetch probe applies.
    """
    effective_limit = limit + 1 if stream_state is not None else limit

    def _record_sql_count(pics):
        if stream_state is not None:
            stream_state["sql_count"] = len(pics)
            if len(pics) > limit:
                return pics[:limit]
        return pics

    def _empty_result():
        # An empty-result early-return is always end-of-stream for a streaming
        # caller: any subsequent fetch with a larger offset would yield the
        # same empty set.
        if stream_state is not None:
            stream_state["sql_count"] = 0
            stream_state["oneshot"] = True
        return 0 if count_only else []

    def serialize_metadata(pictures):
        result = []
        for pic in pictures:
            pic_d = safe_model_dict(pic)
            d = {
                field: pic_d.get(field) for field in metadata_fields if field != "tags"
            }
            if "tags" in metadata_fields:
                d["tags"] = [t.tag for t in getattr(pic, "tags", [])]
            if "smart_score" in d:
                d["smartScore"] = d["smart_score"]
            result.append(d)
        # A share link that removes metadata gets no generation data (#3143).
        redact_generation_fields(request, result)
        return result

    def parse_request_params():
        query_params = {}
        format = None
        if request.query_params:
            format = request.query_params.getlist("format")
            query_params = dict(request.query_params)
            query_params.pop("format", None)
            picture_ids = request.query_params.getlist("id")
            if picture_ids:
                # Read once, here: every scope below compares and converts
                # these as ASCII digit strings. An id such as "³" passes
                # ``isdigit()`` but not ``int()``, and names no picture.
                query_params["id"] = [
                    str(n)
                    for n in (numeric_id(i) for i in picture_ids)
                    if n is not None
                ]
            workflows = request.query_params.getlist("workflow")
            if workflows:
                query_params["workflow"] = workflows
            comfyui_models = request.query_params.getlist("comfyui_model")
            if comfyui_models:
                query_params["comfyui_models_filter"] = comfyui_models
            query_params.pop("comfyui_model", None)
            comfyui_loras = request.query_params.getlist("comfyui_lora")
            if comfyui_loras:
                query_params["comfyui_loras_filter"] = comfyui_loras
            query_params.pop("comfyui_lora", None)
            tags = request.query_params.getlist("tag")
            if tags:
                query_params["tags_filter"] = tags
            query_params.pop("tag", None)
            rejected_tags = request.query_params.getlist("rejected_tag")
            if rejected_tags:
                query_params["tags_rejected_filter"] = rejected_tags
            query_params.pop("rejected_tag", None)
            confidence_above = request.query_params.getlist("tag_confidence_above")
            if confidence_above:
                query_params["tags_confidence_above_filter"] = confidence_above
            query_params.pop("tag_confidence_above", None)
            confidence_below = request.query_params.getlist("tag_confidence_below")
            if confidence_below:
                query_params["tags_confidence_below_filter"] = confidence_below
            query_params.pop("tag_confidence_below", None)
            set_ids = request.query_params.getlist("set_ids")
            if set_ids:
                query_params["set_ids"] = set_ids
            character_ids_raw = request.query_params.getlist("character_ids")
            if character_ids_raw:
                query_params["character_ids"] = character_ids_raw
            face_filter_param = request.query_params.get("face_filter")
            if face_filter_param in ("with_face", "without_face"):
                query_params["face_filter"] = face_filter_param
            stack_state_param = request.query_params.get("stack_state")
            if stack_state_param in ("stacked", "unstacked", "unresolved"):
                query_params["stack_state"] = stack_state_param
            else:
                # An unrecognised value must not survive into ``query_params``: it
                # would be splatted into ``Picture.find(**query_params)``, where the
                # ``hasattr`` fallthrough drops any key that is not a column and the
                # filter silently does nothing.
                query_params.pop("stack_state", None)
            impossible_sources_param = request.query_params.getlist(
                "impossible_tag_source"
            )
            if impossible_sources_param:
                query_params["impossible_sources"] = impossible_sources_param
            # After the ``getlist`` reads, which put a repeated parameter back.
            if exclude_query_params:
                for key in exclude_query_params:
                    query_params.pop(key, None)
        return format, query_params

    def _character_id(value):
        if value == "ALL":
            return None
        # Anything that is not a person's id ("UNASSIGNED", or a stray value
        # such as "³") stays a string and matches no face.
        person_id = numeric_id(value) if isinstance(value, str) else None
        return value if person_id is None else person_id

    format, query_params = parse_request_params()
    if project_id is not None:
        query_params["project_id"] = project_id
    sort = query_params.pop("sort", sort)
    descending = is_truthy_flag(query_params.pop("descending", descending))
    # The random order's seed: the client picks one when Random is turned on
    # and sends it with every page, so the order holds across pages.
    sort_seed_raw = query_params.pop("sort_seed", None)
    try:
        sort_seed = int(sort_seed_raw) if sort_seed_raw is not None else 0
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Invalid sort_seed: must be an integer"
        ) from exc
    # Popped so they never reach ``Picture.find(**query_params)`` as filters,
    # and discarded: the caller's typed, validated ``offset``/``limit`` are the
    # ones used. Re-reading them raw here let a URL override what the route
    # parsed (an export's ``?limit=5`` cut it to five pictures).
    query_params.pop("offset", None)
    query_params.pop("limit", None)
    character_id = _character_id(query_params.pop("character_id", None))
    unassigned_by = query_params.pop("unassigned_by", None)
    # The Inbox is the unassigned view (no person and no set, both halves)
    # narrowed to what was added within its period. A local, not a
    # ``query_params`` entry: ``Picture.find(**query_params)`` would drop a key
    # that is not a column without a word.
    inbox_period = query_params.pop("inbox", None)
    imported_since = inbox_cutoff(inbox_period)
    character_id = inbox_character_id(inbox_period, character_id)
    if inbox_period is not None:
        unassigned_by = None
    _character_ids_raw = query_params.pop("character_ids", None)
    character_id_list: list[int] = []
    if _character_ids_raw:
        for _v in (
            _character_ids_raw
            if isinstance(_character_ids_raw, list)
            else [_character_ids_raw]
        ):
            _cid = numeric_id(_v)
            if _cid:
                character_id_list.append(_cid)
            else:
                logger.warning(
                    "Ignoring invalid character_ids value %r in /pictures request",
                    _v,
                )
        character_id_list = sorted(set(character_id_list))
    character_mode_raw = query_params.pop("character_mode", "union")
    character_mode = (character_mode_raw or "union").strip().lower()
    if character_mode not in {"union", "intersection", "difference", "xor"}:
        character_mode = "union"
    set_id_raw = query_params.pop("set_id", None)
    set_ids_raw = query_params.pop("set_ids", None)
    set_mode_raw = query_params.pop("set_mode", "union")
    base_set_id_raw = query_params.pop("base_set_id", None)
    reference_character_id = query_params.pop("reference_character_id", None)
    # The routes' typed int accepts text such as "1.0", which int() refuses.
    min_score_raw = query_params.pop("min_score", None)
    try:
        min_score = int(min_score_raw) if min_score_raw is not None else None
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Invalid min_score: must be an integer"
        ) from exc
    max_score_raw = query_params.pop("max_score", None)
    try:
        max_score = int(max_score_raw) if max_score_raw is not None else None
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Invalid max_score: must be an integer"
        ) from exc
    # Popped, not left in ``query_params``: the leftovers are splatted into
    # ``Picture.find(**search)``, whose ``hasattr`` fallthrough silently drops any
    # key that is not a Picture column, so the filter would do nothing at all.
    unscored = is_truthy_flag(query_params.pop("unscored", None))
    favourite_only = is_truthy_flag(query_params.pop("favourite", None))
    # Repeatable ``colour=<swatch>:<min_percent>``; read with getlist because
    # ``dict(request.query_params)`` keeps only the last value of a repeated key.
    # Validated here so a malformed entry is a 422 from the route itself.
    colour_filter = request.query_params.getlist("colour") or None
    query_params.pop("colour", None)
    for _colour_entry in colour_filter or []:
        parse_colour_entry(_colour_entry)
    # The date filter's bounds, popped for the same reason as ``unscored``.
    created_from = parse_instant("created_from", query_params.pop("created_from", None))
    created_before = parse_instant(
        "created_before", query_params.pop("created_before", None)
    )
    smart_score_bucket = query_params.pop("smart_score_bucket", None) or None
    resolution_bucket = query_params.pop("resolution_bucket", None) or None
    project_id_raw = query_params.pop("project_id", None)
    file_path_prefix = query_params.pop("file_path_prefix", None) or None
    face_filter = query_params.pop("face_filter", None)
    stack_state = query_params.pop("stack_state", None)
    stack_scope = _token_scope_clause(request)
    impossible_sources = query_params.pop("impossible_sources", None)
    workflow_structural_hashes = _resolve_workflow_filter(server, query_params)
    if workflow_structural_hashes is not None:
        # Back into ``query_params`` under the name ``Picture.find`` declares,
        # so every ``**query_params`` site gets it; the branches that name each
        # filter instead pass it explicitly.
        query_params["workflow_structural_hashes"] = workflow_structural_hashes
    shared_only = is_truthy_flag(query_params.pop("shared_only", None))
    query_params.pop(
        "guest_session_id", None
    )  # handled separately; must not leak into **query_params
    query_params.pop(
        "stack_leaders_only", None
    )  # already consumed as an explicit kwarg; must not leak into **query_params
    query_params.pop("stack_scope", None)  # server-side kwarg; must not leak either
    # The routes parse it as the boolean they declare and pass it in.
    query_params.pop("only_deleted", None)
    # Read from the request by ``_get_hidden_tags_from_request``.
    query_params.pop("apply_tag_filter", None)
    # Read further down, once the scopes have settled the person; popped here so
    # the key check sees them as read.
    face_cluster_raw = query_params.pop("face_cluster", None)
    face_cluster_threshold_raw = query_params.pop("face_cluster_threshold", None)
    # What is left reaches ``Picture.find``. Only the filters it is meant to get
    # pass: any other column would let a request filter its rows on a value
    # they do not show (``full_sha``, ``ocr_text``, the stored stack fields a
    # share link sees narrowed; #3038), a relationship (``tags``, a natural
    # typo for ``tag``) makes SQLAlchemy raise, a 500 (#3034), and one of
    # ``find``'s own arguments would set it from the URL. Keys ``find`` ignores
    # stay ignored.
    ignored_keys = set()
    for key in query_params:
        allowed = key in _URL_FILTER_KEYS or (
            key in _PARSED_FILTER_KEYS and key not in request.query_params
        )
        if not allowed and (hasattr(Picture, key) or key in _FIND_ARGUMENTS):
            hint = " (use the repeatable 'tag' parameter)" if key == "tags" else ""
            raise HTTPException(
                status_code=400,
                detail=f"Cannot filter pictures by '{key}'{hint}",
            )
        if not allowed:
            ignored_keys.add(key)
    if check_only:
        return frozenset(ignored_keys)
    set_mode = normalize_set_mode(set_mode_raw)
    set_filter_ids = collect_set_filter_ids(
        set_id_value=set_id_raw,
        set_ids_values=set_ids_raw if isinstance(set_ids_raw, list) else None,
    )
    if set_mode == "difference" and base_set_id_raw is not None:
        try:
            _base_id = int(base_set_id_raw)
            if _base_id in set_filter_ids:
                set_filter_ids = [_base_id] + [
                    s for s in set_filter_ids if s != _base_id
                ]
        except (TypeError, ValueError):
            logger.warning(
                "Ignoring invalid base_set_id value %r in /pictures request",
                base_set_id_raw,
            )

    # Token scope enforcement: if a picture_set token is active, restrict to that set.
    if scope_set_id is not None:
        set_filter_ids = [scope_set_id]
        set_mode = "union"

    # Token scope enforcement: if a character token is active, restrict to that character.
    if scope_character_id is not None:
        character_id = scope_character_id
        character_id_list = [scope_character_id]
        character_mode = "union"

    # Token scope enforcement: a single-picture share token may only ever
    # resolve that one picture id.  Intersect with any caller-supplied ids so
    # a `picture`-scoped token cannot widen the result to the whole vault.
    if scope_picture_id is not None:
        existing_ids = query_params.get("id")
        if existing_ids:
            query_params["id"] = [
                i for i in existing_ids if str(i) == str(scope_picture_id)
            ]
        else:
            query_params["id"] = [str(scope_picture_id)]

    # One of the person's face clusters, numbered as the cluster view numbers
    # them ("Cluster N" at a threshold). Narrows through ``query_params["id"]``
    # like the scopes above.
    face_cluster_ids = _face_cluster_ids(
        server,
        request,
        character_id,
        face_cluster_raw,
        face_cluster_threshold_raw,
    )
    if face_cluster_ids is not None:
        existing_ids = query_params.get("id")
        query_params["id"] = [
            str(i)
            for i in sorted(face_cluster_ids)
            if existing_ids is None or str(i) in {str(e) for e in existing_ids}
        ]

    # Shared-only filter: restrict to pictures that have an active READ token for the current user.
    # What the owner has shared is not a token's to learn. ``token_scope`` is
    # set for a library-wide READ token as well as a share link, and the
    # shared-ids lookups refuse both, so under any token the filter matches
    # nothing.
    if shared_only and getattr(request.state, "token_scope", None) is not None:
        query_params["id"] = []
    elif shared_only:
        auth_user_id = getattr(request.state, "auth_user_id", None)
        if auth_user_id is not None:

            def _fetch_shared_ids(session: Session, uid: int) -> list[int]:
                now = datetime.now(timezone.utc)
                return list(
                    session.exec(
                        select(UserToken.resource_id).where(
                            UserToken.user_id == uid,
                            UserToken.resource_type == "picture",
                            UserToken.scope == "READ",
                            UserToken.resource_id.is_not(None),
                            or_(
                                UserToken.expires_at.is_(None),
                                UserToken.expires_at > now,
                            ),
                        )
                    ).all()
                )

            # Tokens live in the hub, so the "what has this owner shared"
            # lookup runs there. Reading it from the vault would silently return
            # nothing rather than failing, which is the worse shape.
            shared_ids = server.hub_engine.run_task(
                _fetch_shared_ids, auth_user_id, priority=DBPriority.IMMEDIATE
            )
            shared_id_set = set(shared_ids)
            existing_ids = query_params.get("id")
            # `existing_ids` may already be `[]` -- a real "nothing matches"
            # result from scope_picture_id's own narrowing above -- which is
            # falsy but distinct from "no id filter was ever set" (None).
            # Checking `is not None` preserves that distinction; a plain
            # truthiness check would treat an already-narrowed-to-empty scope
            # as unset and hand back every shared picture, discarding the
            # narrowing.
            if existing_ids is not None:
                query_params["id"] = [
                    i for i in existing_ids if int(i) in shared_id_set
                ]
            else:
                query_params["id"] = [str(i) for i in shared_id_set]

    def _set_candidate_ids_for_session(session: Session):
        return fetch_set_candidate_ids(
            session,
            set_ids=set_filter_ids,
            set_mode=set_mode,
            deleted_only=only_deleted,
        )

    try:
        sort_mech = (
            SortMechanism.from_string(sort, descending=descending, seed=sort_seed)
            if sort
            else None
        )
    except ValueError as ve:
        logger.error(f"Invalid sort mechanism: {sort} - {ve}")
        raise HTTPException(status_code=400, detail=str(ve))

    guest_session_id = getattr(request.state, "guest_session_id", None)
    guest_token_public_id = (
        getattr(request.state, "token_public_id", None) if guest_session_id else None
    )
    # Fallback: rejected-consent guests have no HttpOnly cookie, but may pass
    # the in-memory session ID as a query param so scores are overlaid for the
    # current page session.  Only honoured for READ-scoped tokens.
    if not guest_session_id:
        token_scope = getattr(request.state, "token_scope", None)
        if token_scope is not None and token_scope.scope == "READ":
            qp_sid = request.query_params.get("guest_session_id", "")
            if qp_sid and re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", qp_sid):
                guest_session_id = qp_sid
                guest_token_public_id = getattr(request.state, "token_public_id", None)

    hidden_tags = _get_hidden_tags_from_request(server, request) or None

    pics = []
    if character_id == "SCRAPHEAP":
        logger.warning(
            "character_id=SCRAPHEAP is deprecated; use only_deleted=true instead"
        )
        only_deleted = True
        character_id = None

    # The scrapheap (deleted) view never collapses stacks: every deleted picture
    # is listed individually. A soft-deleted stack member (e.g. a former leader,
    # which normalize_stack_positions sorts behind its live siblings) is therefore
    # always visible and restorable, instead of being hidden because it is no
    # longer at stack_position == 0.
    if only_deleted:
        stack_leaders_only = False
    # Random shows every picture on its own, stack members too (#3822): a
    # shuffled grid is for looking through the whole library, and a stack
    # folded behind its cover would hide most of it.
    if sort_mech and sort_mech.key == SortMechanism.Keys.RANDOM:
        stack_leaders_only = False

    def fetch_smart_score_candidate_ids(
        session: Session,
        character_id_value,
        deleted_only: bool,
        formats: list[str] | None,
        project_id_value: str | None,
        min_score_value: int | None = None,
        max_score_value: int | None = None,
        unscored_value: bool = False,
        favourite_only_value: bool = False,
        colour_filter_value: list[str] | None = None,
        created_from_value: datetime | None = None,
        created_before_value: datetime | None = None,
        smart_score_bucket_value: str | None = None,
        resolution_bucket_value: str | None = None,
        tags_filter_value: list[str] | None = None,
        tags_rejected_filter_value: list[str] | None = None,
        tags_confidence_above_filter_value: list[str] | None = None,
        tags_confidence_below_filter_value: list[str] | None = None,
        hidden_tags_filter_value: list[str] | None = None,
        comfyui_models_filter_value: list[str] | None = None,
        comfyui_loras_filter_value: list[str] | None = None,
        workflow_structural_hashes_value: list[str] | None = None,
        face_filter_value: str | None = None,
        stack_state_value: str | None = None,
        impossible_sources_value: list[str] | None = None,
        import_source_folder_value: str | None = None,
        imported_since_value: datetime | None = None,
        file_path_prefix_value: str | None = None,
        reference_folder_id_value: str | None = None,
        assignment_scope_value: AssignmentScope | None = None,
    ):
        if deleted_only:
            query = select(Picture.id).where(
                Picture.deleted.is_(True),
            )
        elif character_id_value == "UNASSIGNED":
            assignment_project_id = None
            assignment_unassigned_project = False
            if project_id_value == "UNASSIGNED":
                assignment_unassigned_project = True
            elif project_id_value is not None:
                try:
                    assignment_project_id = int(project_id_value)
                except (TypeError, ValueError):
                    logger.warning(
                        "Invalid project_id_raw value %r for UNASSIGNED assignment scope; treating as global scope",
                        project_id_value,
                    )
            unassigned_conditions = Picture.build_unassigned_conditions(
                enforce_stack_assignment=True,
                assignment_project_id=assignment_project_id,
                assignment_unassigned_project=assignment_unassigned_project,
                unassigned_by=unassigned_by,
                session=session,
                assignment_scope=assignment_scope_value,
            )
            query = select(Picture.id).where(
                *unassigned_conditions,
                Picture.deleted.is_(False),
            )
        elif character_id_value is None or character_id_value == "":
            if (
                project_id_value is None
                and not formats
                and min_score_value is None
                and max_score_value is None
                and not unscored_value
                and not favourite_only_value
                and not colour_filter_value
                and created_from_value is None
                and created_before_value is None
                and smart_score_bucket_value is None
                and resolution_bucket_value is None
                and not tags_filter_value
                and not tags_rejected_filter_value
                and not tags_confidence_above_filter_value
                and not tags_confidence_below_filter_value
                and not hidden_tags_filter_value
                and not comfyui_models_filter_value
                and not comfyui_loras_filter_value
                # ``is None``, not falsiness: an empty list is a workflow
                # filter that matches nothing, and treating it as "no filter"
                # would widen this branch to every candidate picture.
                and workflow_structural_hashes_value is None
                and not face_filter_value
                and not stack_state_value
                and not impossible_sources_value
                and not import_source_folder_value
                and imported_since_value is None
                and file_path_prefix_value is None
                and reference_folder_id_value is None
            ):
                return None
            query = select(Picture.id).where(
                Picture.deleted.is_(False),
            )
        elif isinstance(character_id_value, int):
            query = (
                select(Picture.id)
                .join(Face, Face.picture_id == Picture.id)
                .where(
                    Face.character_id == character_id_value,
                    Picture.deleted.is_(False),
                )
            )
        else:
            return None

        if project_id_value == "UNASSIGNED":
            query = query.where(project_unassigned_clause(Picture))
        elif project_id_value is not None:
            try:
                query = query.where(
                    project_membership_exists_clause(int(project_id_value), Picture)
                )
            except (TypeError, ValueError):
                logger.warning(
                    "Invalid project_id_raw value %r for SMART_SCORE candidate filtering; skipping project filter",
                    project_id_value,
                )

        # Intrinsic-attribute predicates via the shared compiler.  Deleted / project
        # / character scoping is handled above (woven into the candidate branches),
        # so the filter applies no lifecycle clauses here.
        query = PredicateFilter(
            format=formats,
            min_score=min_score_value,
            max_score=max_score_value,
            unscored=unscored_value,
            favourite_only=favourite_only_value,
            colour_filter=colour_filter_value,
            created_from=created_from_value,
            created_before=created_before_value,
            smart_score_bucket=smart_score_bucket_value,
            resolution_bucket=resolution_bucket_value,
            tags_filter=tags_filter_value,
            tags_rejected_filter=tags_rejected_filter_value,
            hidden_tags_filter=hidden_tags_filter_value,
            tags_confidence_above_filter=tags_confidence_above_filter_value,
            tags_confidence_below_filter=tags_confidence_below_filter_value,
            comfyui_models_filter=comfyui_models_filter_value,
            comfyui_loras_filter=comfyui_loras_filter_value,
            workflow_structural_hashes=workflow_structural_hashes_value,
            face_filter=face_filter_value,
            stack_state=stack_state_value,
            impossible_sources=impossible_sources_value,
            import_source_folder=import_source_folder_value,
            imported_since=imported_since_value,
            file_path_prefix=file_path_prefix_value,
            apply_deleted_filter=False,
        ).apply(query, stack_scope)
        if reference_folder_id_value is not None:
            query = query.where(
                Picture.reference_folder_id == reference_folder_id_value
            )

        return list(session.exec(query).all())

    logger.info("Getting pictures with project id = %s", project_id_raw)

    # The token's scope, read once for whichever branch below needs it.
    # fetch_scope_allowed_picture_ids returns None for an owner/unscoped token
    # and the allowed id set otherwise; the assignment scope is what the
    # unassigned rule may count for that token (None for the owner).
    scope_allowed_ids = None
    assignment_scope = None
    if character_id == "UNASSIGNED" or only_deleted:
        scope_allowed_ids = fetch_scope_allowed_picture_ids(server, request)
    if character_id == "UNASSIGNED":
        assignment_scope = fetch_assignment_scope(server, request, scope_allowed_ids)

    if sort_mech and sort_mech.key == SortMechanism.Keys.CHARACTER_LIKENESS:
        # Counting does not need the likeness reference (it only counts the
        # candidate/character filter), so the reference is required for the
        # listing path only.
        if not reference_character_id and not count_only:
            raise HTTPException(
                status_code=400,
                detail="reference_character_id is required for CHARACTER_LIKENESS sort",
            )
        if reference_character_id:
            reference_character_id = numeric_id(reference_character_id)
            # No person has id 0, and 0 would read as no reference below.
            if not reference_character_id:
                raise HTTPException(
                    status_code=400,
                    detail="reference_character_id must be a person's id",
                )
        # A person id that names no one ("nobody", "³") matches no face, as in
        # the listing without this sort.
        if isinstance(character_id, str) and character_id not in ("", "UNASSIGNED"):
            return _empty_result()
        candidate_ids = server.vault.db.run_immediate_read_task(
            fetch_smart_score_candidate_ids,
            character_id,
            only_deleted,
            format,
            project_id_raw,
            min_score_value=min_score,
            max_score_value=max_score,
            unscored_value=unscored,
            favourite_only_value=favourite_only,
            colour_filter_value=colour_filter,
            created_from_value=created_from,
            created_before_value=created_before,
            smart_score_bucket_value=smart_score_bucket,
            resolution_bucket_value=resolution_bucket,
            tags_filter_value=query_params.get("tags_filter"),
            tags_rejected_filter_value=query_params.get("tags_rejected_filter"),
            tags_confidence_above_filter_value=query_params.get(
                "tags_confidence_above_filter"
            ),
            tags_confidence_below_filter_value=query_params.get(
                "tags_confidence_below_filter"
            ),
            hidden_tags_filter_value=hidden_tags,
            comfyui_models_filter_value=query_params.get("comfyui_models_filter"),
            comfyui_loras_filter_value=query_params.get("comfyui_loras_filter"),
            workflow_structural_hashes_value=workflow_structural_hashes,
            face_filter_value=face_filter,
            stack_state_value=stack_state,
            impossible_sources_value=impossible_sources,
            import_source_folder_value=query_params.get("import_source_folder"),
            imported_since_value=imported_since,
            file_path_prefix_value=file_path_prefix,
            reference_folder_id_value=query_params.get("reference_folder_id"),
            assignment_scope_value=assignment_scope,
        )
        # As in the listing without this sort: the scrapheap reads no people.
        if character_id_list and character_id in (None, "") and not only_deleted:
            people_ids = set(
                server.vault.db.run_immediate_read_task(
                    _picture_ids_for_characters, character_id_list, character_mode
                )
            )
            candidate_ids = (
                people_ids if candidate_ids is None else people_ids & set(candidate_ids)
            )
        if set_filter_ids:
            set_candidate_ids = server.vault.db.run_immediate_read_task(
                _set_candidate_ids_for_session
            )
            candidate_ids = (
                set_candidate_ids
                if candidate_ids is None
                else set(candidate_ids) & set_candidate_ids
            )
        # The id scopes (``id``, a picture share token, a face cluster,
        # "Shared only") all narrow ``query_params["id"]`` above: None is no
        # scope, ``[]`` an empty one.
        if query_params.get("id") is not None:
            scope_ids = {int(i) for i in query_params["id"] if str(i).isdigit()}
            candidate_ids = (
                scope_ids if candidate_ids is None else set(candidate_ids) & scope_ids
            )
        if candidate_ids is not None and not candidate_ids:
            return _empty_result()
        candidate_list = list(candidate_ids) if candidate_ids is not None else None
        if count_only:
            if reference_character_id:
                # The count ranks once and warms the cache, so the pages
                # that follow it are slices of the same list (#2870).
                return len(
                    character_likeness_ranking(
                        server,
                        character_id,
                        reference_character_id,
                        descending,
                        candidate_ids=candidate_list,
                        deleted_only=only_deleted,
                        stack_leaders_only=stack_leaders_only,
                    )
                )
            return count_pictures_by_character_likeness(
                server,
                character_id,
                candidate_ids=candidate_list,
                deleted_only=only_deleted,
                stack_leaders_only=stack_leaders_only,
            )
        pics = find_pictures_by_character_likeness_sql(
            server,
            character_id,
            reference_character_id,
            offset,
            effective_limit,
            descending,
            candidate_ids=candidate_list,
            deleted_only=only_deleted,
            stack_leaders_only=stack_leaders_only,
            use_cache=True,
        )
        pics = _record_sql_count(pics)
        if return_ids_only:
            return [pic.get("id") for pic in pics if pic.get("id") is not None]
        if stack_leaders_only:
            pics = _enrich_stack_counts(server, request, pics)
        if only_deleted:
            pics = _enrich_scrapheap_retention(server, pics)
        return pics
    if character_id == "UNASSIGNED" or only_deleted:
        # Token scope enforcement (BOLA): the UNASSIGNED and Scrapheap branches
        # below bypass the set/character/project scope filters applied to the
        # main query path, so constrain them explicitly with the scope read
        # above; fail closed when nothing is in scope rather than falling
        # through to an unfiltered query.
        if scope_allowed_ids is not None:
            requested = query_params.get("id")
            # `requested` may be `[]` -- already narrowed to "nothing matches"
            # by scope_picture_id/shared_only/split above -- which is falsy
            # but distinct from "no id filter was ever set" (None). Checking
            # `is not None` preserves that distinction instead of treating an
            # already-empty scope intersection as unset.
            if requested is not None:
                allowed = [
                    str(i)
                    for i in requested
                    if str(i).isdigit() and int(i) in scope_allowed_ids
                ]
            else:
                allowed = [str(i) for i in scope_allowed_ids]
            if not allowed:
                return _empty_result()
            query_params["id"] = allowed
    if set_filter_ids:
        set_candidate_ids = server.vault.db.run_immediate_read_task(
            _set_candidate_ids_for_session
        )
        if not set_candidate_ids:
            return _empty_result()
        existing_ids = query_params.get("id")
        # `existing_ids` may already be `[]` -- a real "nothing matches
        # this token's scope" result computed by scope_picture_id/
        # shared_only/split above -- which is falsy but distinct from "no
        # id filter was ever set" (None). `is not None` preserves that
        # distinction; a plain truthiness check would treat the
        # already-empty scope intersection as unset and hand back every
        # picture in the set, discarding the scope narrowing.
        if existing_ids is not None:
            # existing_ids may be a list of strings (query params, or ids
            # populated by an earlier filter such as scope_picture_id,
            # shared_only, or split -- all of which stringify their ids),
            # while set_candidate_ids is always set[int]. Intersecting the
            # two directly with mismatched types silently yields an empty
            # set every time, which is why a scoped token's ?split= query
            # came back empty instead of narrowed. Normalize to int first.
            existing_id_set = {int(i) for i in existing_ids if str(i).isdigit()}
            query_params["id"] = list(existing_id_set & set_candidate_ids)
        else:
            query_params["id"] = list(set_candidate_ids)

    if character_id == "UNASSIGNED":
        unassigned_project_id = None
        unassigned_project_only = False
        if project_id_raw == "UNASSIGNED":
            unassigned_project_only = True
        elif project_id_raw is not None:
            try:
                unassigned_project_id = int(project_id_raw)
            except (TypeError, ValueError):
                logger.warning(
                    "Invalid project_id_raw value %r for UNASSIGNED query; skipping project filter",
                    project_id_raw,
                )
        if count_only:
            return server.vault.db.run_immediate_read_task(
                Picture.find_unassigned,
                count_only=True,
                stack_leaders_only=stack_leaders_only,
                project_id=unassigned_project_id,
                only_unassigned_project=unassigned_project_only,
                unassigned_by=unassigned_by,
                format=format,
                min_score=min_score,
                max_score=max_score,
                unscored=unscored,
                favourite_only=favourite_only,
                colour_filter=colour_filter,
                created_from=created_from,
                created_before=created_before,
                smart_score_bucket=smart_score_bucket,
                resolution_bucket=resolution_bucket,
                face_filter=face_filter,
                stack_state=stack_state,
                stack_scope=stack_scope,
                impossible_sources=impossible_sources,
                file_path_prefix=file_path_prefix,
                import_source_folder=query_params.get("import_source_folder"),
                imported_since=imported_since,
                tags_filter=query_params.get("tags_filter") or None,
                tags_rejected_filter=query_params.get("tags_rejected_filter") or None,
                tags_confidence_above_filter=query_params.get(
                    "tags_confidence_above_filter"
                )
                or None,
                tags_confidence_below_filter=query_params.get(
                    "tags_confidence_below_filter"
                )
                or None,
                hidden_tags_filter=hidden_tags,
                comfyui_models_filter=query_params.get("comfyui_models_filter"),
                comfyui_loras_filter=query_params.get("comfyui_loras_filter"),
                workflow_structural_hashes=workflow_structural_hashes,
                picture_ids=(
                    [int(i) for i in query_params["id"] if str(i).isdigit()]
                    if query_params.get("id") is not None
                    else None
                ),
                assignment_scope=assignment_scope,
            )
        pics = server.vault.db.run_immediate_read_task(
            Picture.find_unassigned,
            sort_mech=sort_mech,
            offset=offset,
            limit=effective_limit,
            format=format,
            metadata_fields=metadata_fields,
            stack_leaders_only=stack_leaders_only,
            min_score=min_score,
            max_score=max_score,
            unscored=unscored,
            favourite_only=favourite_only,
            colour_filter=colour_filter,
            created_from=created_from,
            created_before=created_before,
            smart_score_bucket=smart_score_bucket,
            resolution_bucket=resolution_bucket,
            project_id=unassigned_project_id,
            only_unassigned_project=unassigned_project_only,
            unassigned_by=unassigned_by,
            tags_filter=query_params.get("tags_filter") or None,
            tags_rejected_filter=query_params.get("tags_rejected_filter") or None,
            tags_confidence_above_filter=query_params.get(
                "tags_confidence_above_filter"
            )
            or None,
            tags_confidence_below_filter=query_params.get(
                "tags_confidence_below_filter"
            )
            or None,
            hidden_tags_filter=hidden_tags,
            face_filter=face_filter,
            stack_state=stack_state,
            stack_scope=stack_scope,
            impossible_sources=impossible_sources,
            file_path_prefix=file_path_prefix,
            import_source_folder=query_params.get("import_source_folder"),
            imported_since=imported_since,
            comfyui_models_filter=query_params.get("comfyui_models_filter"),
            comfyui_loras_filter=query_params.get("comfyui_loras_filter"),
            workflow_structural_hashes=workflow_structural_hashes,
            picture_ids=(
                [int(i) for i in query_params["id"] if str(i).isdigit()]
                if query_params.get("id") is not None
                else None
            ),
            assignment_scope=assignment_scope,
            guest_session_id=guest_session_id,
            guest_token_public_id=guest_token_public_id,
        )
        pics = _record_sql_count(pics)
    elif only_deleted:
        if count_only:
            return server.vault.db.run_immediate_read_task(
                Picture.find,
                count_only=True,
                only_deleted=True,
                include_unimported=True,
                stack_leaders_only=stack_leaders_only,
                format=format,
                min_score=min_score,
                max_score=max_score,
                unscored=unscored,
                favourite_only=favourite_only,
                colour_filter=colour_filter,
                created_from=created_from,
                created_before=created_before,
                smart_score_bucket=smart_score_bucket,
                resolution_bucket=resolution_bucket,
                face_filter=face_filter,
                stack_state=stack_state,
                stack_scope=stack_scope,
                impossible_sources=impossible_sources,
                hidden_tags_filter=hidden_tags,
                guest_session_id=guest_session_id,
                guest_token_public_id=guest_token_public_id,
                **query_params,
            )
        pics = server.vault.db.run_immediate_read_task(
            Picture.find,
            sort_mech=sort_mech,
            offset=offset,
            limit=effective_limit,
            select_fields=metadata_fields,
            format=format,
            only_deleted=True,
            include_unimported=True,
            stack_leaders_only=stack_leaders_only,
            min_score=min_score,
            max_score=max_score,
            unscored=unscored,
            favourite_only=favourite_only,
            colour_filter=colour_filter,
            created_from=created_from,
            created_before=created_before,
            smart_score_bucket=smart_score_bucket,
            resolution_bucket=resolution_bucket,
            face_filter=face_filter,
            stack_state=stack_state,
            stack_scope=stack_scope,
            impossible_sources=impossible_sources,
            hidden_tags_filter=hidden_tags,
            guest_session_id=guest_session_id,
            guest_token_public_id=guest_token_public_id,
            **query_params,
        )
        pics = _record_sql_count(pics)
    else:
        if character_id is not None and character_id != "":

            def get_picture_ids_for_character(session, character_id):
                faces = session.exec(
                    select(Face).where(Face.character_id == character_id)
                ).all()
                return list({face.picture_id for face in faces})

            picture_ids = server.vault.db.run_immediate_read_task(
                get_picture_ids_for_character, character_id
            )
            if not picture_ids:
                return _empty_result()

            # When a project filter is also present, restrict to pictures that
            # are members of that project so pictures removed from a project no
            # longer appear in its character grid view.
            if project_id_raw is not None:
                if project_id_raw == "UNASSIGNED":

                    def _get_project_unassigned_ids(session, ids):
                        rows = session.exec(
                            select(Picture.id).where(
                                Picture.id.in_(
                                    scope_id_subquery(
                                        session,
                                        ids,
                                        name="_pixlstash_person_project_ids",
                                    )
                                ),
                                project_unassigned_clause(Picture),
                            )
                        ).all()
                        return list(rows)

                    picture_ids = server.vault.db.run_immediate_read_task(
                        _get_project_unassigned_ids, picture_ids
                    )
                else:
                    try:
                        proj_id_int = int(project_id_raw)
                    except (TypeError, ValueError):
                        proj_id_int = None
                    if proj_id_int is not None:

                        def _get_project_member_ids(session, ids, pid):
                            rows = session.exec(
                                select(PictureProjectMember.picture_id).where(
                                    PictureProjectMember.picture_id.in_(
                                        scope_id_subquery(
                                            session,
                                            ids,
                                            name="_pixlstash_person_project_ids",
                                        )
                                    ),
                                    PictureProjectMember.project_id == pid,
                                )
                            ).all()
                            return list(rows)

                        picture_ids = server.vault.db.run_immediate_read_task(
                            _get_project_member_ids, picture_ids, proj_id_int
                        )

            if not picture_ids:
                return _empty_result()
            existing_ids = query_params.get("id")
            # `existing_ids` may already be `[]` -- a real "nothing matches
            # this token's scope" result from scope_picture_id/shared_only/
            # split above -- which is falsy but distinct from "no id filter
            # was ever set" (None). `is not None` preserves that distinction;
            # a plain truthiness check would treat the already-empty scope
            # intersection as unset and hand back every picture for this
            # character, discarding the scope narrowing.
            if existing_ids is not None:
                existing_id_set = {int(i) for i in existing_ids if str(i).isdigit()}
                picture_ids = [i for i in picture_ids if int(i) in existing_id_set]
                if not picture_ids:
                    return _empty_result()
            query_params["id"] = picture_ids
        elif character_id_list:
            picture_ids = server.vault.db.run_immediate_read_task(
                _picture_ids_for_characters, character_id_list, character_mode
            )
            if not picture_ids:
                return _empty_result()

            if project_id_raw is not None:
                if project_id_raw == "UNASSIGNED":

                    def _get_project_unassigned_ids_multi(session, ids):
                        rows = session.exec(
                            select(Picture.id).where(
                                Picture.id.in_(
                                    scope_id_subquery(
                                        session,
                                        ids,
                                        name="_pixlstash_person_project_ids",
                                    )
                                ),
                                project_unassigned_clause(Picture),
                            )
                        ).all()
                        return list(rows)

                    picture_ids = server.vault.db.run_immediate_read_task(
                        _get_project_unassigned_ids_multi, picture_ids
                    )
                else:
                    try:
                        proj_id_int = int(project_id_raw)
                    except (TypeError, ValueError):
                        proj_id_int = None
                    if proj_id_int is not None:

                        def _get_project_member_ids_multi(session, ids, pid):
                            rows = session.exec(
                                select(PictureProjectMember.picture_id).where(
                                    PictureProjectMember.picture_id.in_(
                                        scope_id_subquery(
                                            session,
                                            ids,
                                            name="_pixlstash_person_project_ids",
                                        )
                                    ),
                                    PictureProjectMember.project_id == pid,
                                )
                            ).all()
                            return list(rows)

                        picture_ids = server.vault.db.run_immediate_read_task(
                            _get_project_member_ids_multi, picture_ids, proj_id_int
                        )

            if not picture_ids:
                return _empty_result()
            existing_ids = query_params.get("id")
            # See the comment on the analogous check in the character_id
            # branch above: `existing_ids` may already be `[]` (a real
            # "nothing matches this token's scope" result), which is falsy
            # but distinct from "no id filter was ever set" (None).
            if existing_ids is not None:
                existing_id_set = {int(i) for i in existing_ids if str(i).isdigit()}
                picture_ids = [i for i in picture_ids if int(i) in existing_id_set]
                if not picture_ids:
                    return _empty_result()
            query_params["id"] = picture_ids
        elif project_id_raw is not None:
            # Project filter only applies when not already filtering by character/set.
            # "UNASSIGNED" means pictures with no project (project_id IS NULL).
            # A numeric value filters to that specific project.
            if project_id_raw == "UNASSIGNED":

                def get_unassigned_project_ids(session):
                    from pixlstash.db_models.picture import Picture as Pic

                    rows = session.exec(
                        select(Pic.id).where(
                            project_unassigned_clause(Pic),
                            Pic.deleted.is_(False),
                        )
                    ).all()
                    return list(rows)

                project_pic_ids = server.vault.db.run_immediate_read_task(
                    get_unassigned_project_ids
                )
                if not project_pic_ids:
                    return _empty_result()
                existing_ids = query_params.get("id")
                # See the comment on the analogous check in the set_filter_ids
                # branch above: `existing_ids` may already be `[]` (a real
                # "nothing matches this token's scope" result), which is
                # falsy but distinct from "no id filter was ever set" (None).
                if existing_ids is not None:
                    # existing_ids may be a list of strings (query params, or
                    # ids populated by an earlier filter such as
                    # scope_picture_id, shared_only, or split -- all of which
                    # stringify their ids), while project_pic_ids is always
                    # list[int] (from select(Pic.id)). Intersecting the two
                    # directly with mismatched types silently yields an empty
                    # set every time, so `?id=5&project_id=UNASSIGNED` returned
                    # nothing instead of the matching picture. Normalize to int
                    # first, mirroring the set_filter_ids / character branches.
                    existing_id_set = {int(i) for i in existing_ids if str(i).isdigit()}
                    query_params["id"] = list(existing_id_set & set(project_pic_ids))
                else:
                    query_params["id"] = project_pic_ids
            else:
                try:
                    query_params["project_id"] = int(project_id_raw)
                except (TypeError, ValueError):
                    # If project_id_raw is not a valid integer, skip applying a project filter.
                    logger.warning(
                        "Invalid project_id_raw value %r; skipping project filter",
                        project_id_raw,
                    )

        if count_only:
            return server.vault.db.run_immediate_read_task(
                Picture.find,
                count_only=True,
                stack_leaders_only=stack_leaders_only,
                format=format,
                include_unimported=True,
                min_score=min_score,
                max_score=max_score,
                unscored=unscored,
                favourite_only=favourite_only,
                colour_filter=colour_filter,
                created_from=created_from,
                created_before=created_before,
                smart_score_bucket=smart_score_bucket,
                resolution_bucket=resolution_bucket,
                file_path_prefix=file_path_prefix,
                face_filter=face_filter,
                stack_state=stack_state,
                stack_scope=stack_scope,
                impossible_sources=impossible_sources,
                hidden_tags_filter=hidden_tags,
                **query_params,
            )
        pics = server.vault.db.run_immediate_read_task(
            Picture.find,
            sort_mech=sort_mech,
            offset=offset,
            limit=effective_limit,
            select_fields=metadata_fields,
            format=format,
            include_unimported=True,
            stack_leaders_only=stack_leaders_only,
            min_score=min_score,
            max_score=max_score,
            unscored=unscored,
            favourite_only=favourite_only,
            colour_filter=colour_filter,
            created_from=created_from,
            created_before=created_before,
            smart_score_bucket=smart_score_bucket,
            resolution_bucket=resolution_bucket,
            file_path_prefix=file_path_prefix,
            face_filter=face_filter,
            stack_state=stack_state,
            stack_scope=stack_scope,
            impossible_sources=impossible_sources,
            hidden_tags_filter=hidden_tags,
            guest_session_id=guest_session_id,
            guest_token_public_id=guest_token_public_id,
            **query_params,
        )
        pics = _record_sql_count(pics)
    if return_ids_only:
        return [pic.id for pic in pics]
    result = serialize_metadata(pics)
    if sort_mech and sort_mech.key == SortMechanism.Keys.TEXT_CONTENT and result:
        for d in result:
            ts = d.get("text_score")
            d["text_score"] = round(ts, 3) if ts is not None and ts >= 0 else None
    if stack_leaders_only:
        result = _enrich_stack_counts(server, request, result)
    if only_deleted:
        # Scrapheap view: hand the client a server-computed deadline and the
        # protected-exempt flag so the countdown and the badge never re-derive
        # the retention grace maths client-side.
        result = _enrich_scrapheap_retention(server, result)

    if guest_session_id and result:
        picture_ids_set = {d["id"] for d in result if "id" in d}

        def fetch_guest_scores(session: Session) -> dict[int, int]:
            # Fetch all scores for this session; filter to the current page in
            # Python.  Avoids .in_() on sa_column-defined fields which can
            # silently produce no rows in SQLModel.
            stmt = select(GuestScore).where(GuestScore.session_id == guest_session_id)
            if guest_token_public_id is not None:
                stmt = stmt.where(GuestScore.token_public_id == guest_token_public_id)
            rows = session.exec(stmt).all()
            return {row.picture_id: row.score for row in rows}

        try:
            guest_scores: dict[int, int] = server.vault.db.run_immediate_read_task(
                fetch_guest_scores
            )
        except Exception:
            logger.exception("[guest-scores] Failed to fetch guest scores for overlay")
            guest_scores = {}

        if guest_scores:
            for d in result:
                pic_id = d.get("id")
                if pic_id in guest_scores and pic_id in picture_ids_set:
                    d["score"] = guest_scores[pic_id]
    return result


# The response header that says which library a listing's picture ids are of
# (#1912). An id means nothing in another library, so what keeps one where it
# may be read back somewhere else keeps this beside it: the ComfyUI-PixlStash
# picture picker lists through this route and writes it into its loader.
LIBRARY_HEADER = "X-PixlStash-Library"


def register_routes(router, server):
    @router.get(
        "/pictures",
        summary="List pictures",
        description=(
            "Lists pictures with filtering, sort, pagination, and optional grid "
            "field projection. For the owner, the `X-PixlStash-Library` "
            "response header names the library the ids are of."
        ),
        response_model=list[GridPicture],
        responses={400: {"description": "Invalid sort mechanism."}},
    )
    def list_pictures(
        request: Request,
        response: Response,
        sort: str = Query(
            None,
            description="Sort mechanism. One of: DATE, IMPORTED_AT, SCORE, "
            "SMART_SCORE, IMAGE_SIZE, TEXT_CONTENT, CHARACTER_LIKENESS, RANDOM "
            "(with sort_seed; lists stack members too). "
            "Omit for natural (id) order.",
            examples=["DATE"],
        ),
        descending: bool = Query(
            True, description="Sort direction; true = newest/highest first."
        ),
        offset: int = Query(
            0,
            ge=0,
            le=MAX_LISTING_PAGINATION,
            description="Number of rows to skip (pagination).",
        ),
        limit: int = Query(
            sys.maxsize,
            ge=0,
            le=MAX_LISTING_PAGINATION,
            description="Maximum rows to return.",
            examples=[200],
        ),
        fields: str = Query(
            None,
            description="Field projection: 'grid' for the minimal grid set, a "
            "comma-separated field list, or omit for full metadata.",
            examples=["grid"],
        ),
        project_id: str | None = Query(
            None,
            description="Filter by project id or 'UNASSIGNED'",
            examples=["UNASSIGNED"],
        ),
        only_deleted: bool = Query(
            False,
            description="Return only deleted (scrapheap) pictures. "
            "Replaces the deprecated character_id=SCRAPHEAP.",
        ),
        filters: PictureListFilters = Depends(),
    ):
        # The owner only (ComfyUI's link key is the owner here): a share link
        # has no use for it, and two links are not told they are one library.
        library_uuid = getattr(server.vault, "library_uuid", None)
        if library_uuid and server.auth.is_unscoped_owner_request(request):
            response.headers[LIBRARY_HEADER] = library_uuid
        if fields == "grid":
            metadata_fields = list(Picture.grid_fields())
        elif fields:
            metadata_fields = [f.strip() for f in fields.split(",") if f.strip()]
        else:
            metadata_fields = Picture.metadata_fields()
        token_scope = getattr(request.state, "token_scope", None)
        scope_set_id = (
            token_scope.resource_id
            if token_scope is not None and token_scope.resource_type == "picture_set"
            else None
        )
        # For project-scoped tokens, force the project filter regardless of what
        # the caller passes.  For character-scoped tokens, force the character
        # filter by injecting it as a query-param override via project_id /
        # character_id below.
        if token_scope is not None and token_scope.resource_type == "project":
            project_id = str(token_scope.resource_id)
        scope_character_id = (
            token_scope.resource_id
            if token_scope is not None and token_scope.resource_type == "character"
            else None
        )
        scope_picture_id = (
            token_scope.resource_id
            if token_scope is not None and token_scope.resource_type == "picture"
            else None
        )
        pictures = select_pictures_for_listing(
            server=server,
            request=request,
            sort=sort,
            descending=descending,
            offset=offset,
            limit=limit,
            only_deleted=only_deleted,
            metadata_fields=metadata_fields,
            return_ids_only=False,
            stack_leaders_only=(fields == "grid"),
            project_id=project_id,
            scope_set_id=scope_set_id,
            scope_character_id=scope_character_id,
            scope_picture_id=scope_picture_id,
        )
        _narrow_stack_fields(server, request, pictures)
        narrow_cross_object_ids(server, request, pictures, PICTURE_CROSS_OBJECT_FIELDS)
        if fields == "grid":
            attach_picture_set_ids(server, request, pictures)
        return pictures

    @router.get(
        "/pictures/stream",
        summary="Stream pictures in batches",
        description=(
            "Fetches a single batch of pictures and reports completion via an "
            "explicit `done` flag derived from the underlying SQL row count "
            "(not the post-filter row count). Callers paginate by passing the "
            "returned `next_offset` until `done` is true."
        ),
        response_model=StreamPicturesResponse,
        responses={
            400: {"description": "Invalid sort mechanism."},
        },
    )
    def stream_pictures(
        request: Request,
        sort: str = Query(
            None,
            description="Sort mechanism (see /pictures). Omit for natural order.",
            examples=["DATE"],
        ),
        descending: bool = Query(
            True, description="Sort direction; true = newest/highest first."
        ),
        offset: int = Query(
            0,
            ge=0,
            le=MAX_LISTING_PAGINATION,
            description="Row offset for this batch (use next_offset).",
        ),
        batch_limit: int = Query(
            1000,
            ge=1,
            le=5000,
            description="Rows per batch (1-5000).",
            examples=[1000],
        ),
        limit: int | None = Query(
            None,
            ge=0,
            le=MAX_LISTING_PAGINATION,
            description="Unused; the batch size is batch_limit.",
        ),
        fields: str = Query(
            None,
            description="Field projection: 'grid', a comma list, or omit.",
            examples=["grid"],
        ),
        grid_lite: bool = Query(
            False,
            description=(
                "When `fields=grid`, omit high-cardinality string fields "
                "such as `file_path` to reduce payload size for streaming."
            ),
        ),
        stack_leaders_only: bool = Query(
            False, description="Collapse stacks to their leader only."
        ),
        project_id: str | None = Query(
            None,
            description="Filter by project id or 'UNASSIGNED'",
            examples=["UNASSIGNED"],
        ),
        only_deleted: bool = Query(
            False,
            description="Return only deleted (scrapheap) pictures. "
            "Replaces the deprecated character_id=SCRAPHEAP.",
        ),
        filters: PictureListFilters = Depends(),
    ):
        if fields == "grid":
            metadata_fields = list(Picture.grid_fields())
            if grid_lite:
                metadata_fields = [f for f in metadata_fields if f != "file_path"]
        elif fields:
            metadata_fields = [f.strip() for f in fields.split(",") if f.strip()]
        else:
            metadata_fields = Picture.metadata_fields()
        token_scope = getattr(request.state, "token_scope", None)
        scope_set_id = (
            token_scope.resource_id
            if token_scope is not None and token_scope.resource_type == "picture_set"
            else None
        )
        if token_scope is not None and token_scope.resource_type == "project":
            project_id = str(token_scope.resource_id)
        scope_character_id = (
            token_scope.resource_id
            if token_scope is not None and token_scope.resource_type == "character"
            else None
        )
        scope_picture_id = (
            token_scope.resource_id
            if token_scope is not None and token_scope.resource_type == "picture"
            else None
        )
        # Mirror the /pictures endpoint: fields=grid implies stack_leaders_only.
        effective_stack_leaders_only = stack_leaders_only or (fields == "grid")
        stream_state: dict = {}
        pictures = select_pictures_for_listing(
            server=server,
            request=request,
            sort=sort,
            descending=descending,
            offset=offset,
            limit=batch_limit,
            only_deleted=only_deleted,
            metadata_fields=metadata_fields,
            return_ids_only=False,
            stack_leaders_only=effective_stack_leaders_only,
            project_id=project_id,
            scope_set_id=scope_set_id,
            scope_character_id=scope_character_id,
            scope_picture_id=scope_picture_id,
            stream_state=stream_state,
        )
        _narrow_stack_fields(server, request, pictures)
        narrow_cross_object_ids(server, request, pictures, PICTURE_CROSS_OBJECT_FIELDS)
        if fields == "grid":
            attach_picture_set_ids(server, request, pictures)
        sql_count = int(stream_state.get("sql_count", 0))
        oneshot = bool(stream_state.get("oneshot", False))
        # `done` is decided purely on the pre-post-filter SQL row count. This
        # is the crucial property that prevents the historical bug where
        # post-filter shrinkage (hidden tags, stack dedup) was misread as
        # end-of-stream.
        done = oneshot or sql_count <= batch_limit
        next_offset = offset + min(batch_limit, sql_count)
        return {
            "pictures": pictures,
            "done": done,
            "next_offset": next_offset,
        }

    @router.get(
        "/pictures/count",
        summary="Total picture count for a listing filter",
        description=(
            "Returns the total number of pictures matching the same filter "
            "set used by `/pictures` and `/pictures/stream`."
        ),
        response_model=PictureCountResponse,
    )
    def count_pictures(
        request: Request,
        sort: str = Query(
            None,
            description="Sort mechanism; accepted for parity with /pictures. "
            "CHARACTER_LIKENESS counts via its candidate/character filter "
            "(no reference required).",
            examples=["DATE"],
        ),
        descending: bool = Query(
            True, description="Unused for counting; accepted for parity with /pictures."
        ),
        fields: str = Query(
            None, description="Unused for counting; accepted for parity."
        ),
        offset: int | None = Query(
            None,
            ge=0,
            le=MAX_LISTING_PAGINATION,
            description="Unused for counting; accepted for parity.",
        ),
        limit: int | None = Query(
            None,
            ge=0,
            le=MAX_LISTING_PAGINATION,
            description="Unused for counting; accepted for parity.",
        ),
        stack_leaders_only: bool = Query(
            False, description="Count stacks as one (their leader)."
        ),
        project_id: str | None = Query(
            None,
            description="Filter by project id or 'UNASSIGNED'",
            examples=["UNASSIGNED"],
        ),
        only_deleted: bool = Query(
            False,
            description="Return only deleted (scrapheap) pictures. "
            "Replaces the deprecated character_id=SCRAPHEAP.",
        ),
        filters: PictureListFilters = Depends(),
    ):
        token_scope = getattr(request.state, "token_scope", None)
        scope_set_id = (
            token_scope.resource_id
            if token_scope is not None and token_scope.resource_type == "picture_set"
            else None
        )
        if token_scope is not None and token_scope.resource_type == "project":
            project_id = str(token_scope.resource_id)
        scope_character_id = (
            token_scope.resource_id
            if token_scope is not None and token_scope.resource_type == "character"
            else None
        )
        scope_picture_id = (
            token_scope.resource_id
            if token_scope is not None and token_scope.resource_type == "picture"
            else None
        )
        # Use count_only=True to run a fast SELECT COUNT(*) rather than fetching all rows.
        # The count may be a small over-estimate for deployments with hidden-tag post-filtering,
        count = select_pictures_for_listing(
            server=server,
            request=request,
            sort=sort,
            descending=descending,
            offset=0,
            limit=sys.maxsize,
            only_deleted=only_deleted,
            metadata_fields=[],
            count_only=True,
            stack_leaders_only=stack_leaders_only,
            project_id=project_id,
            scope_set_id=scope_set_id,
            scope_character_id=scope_character_id,
            scope_picture_id=scope_picture_id,
        )
        return {"count": count}
