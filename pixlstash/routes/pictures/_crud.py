import base64
import os
from contextlib import nullcontext
from datetime import datetime, timezone

from fastapi import (
    BackgroundTasks,
    Body,
    HTTPException,
    Query,
    Request,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (
    delete,
    update,
)
from sqlmodel import Session, select
from typing import Optional

from pixlstash.db_models import (
    Detection,
    Picture,
    PictureProjectMember,
    Project,
    Tag,
    is_tag_sentinel,
    TAG_SOURCE_HUMAN,
)
from pixlstash.db_models.tag import description_caption_content
from pixlstash.event_types import EventType
from pixlstash.pixl_logging import get_logger
from pixlstash.scoring.prompt_match import looks_like_prompt
from pixlstash.services import operation_log_service, scrapheap_service
from pixlstash.services.set_lock_service import (
    enforce_pictures_not_locked,
    locked_by_sets_for_picture,
    locked_picture_ids,
)
from pixlstash.services.stack_membership import expand_picture_ids_to_stacks
from pixlstash.services.tag_group_defaults import normalise_tag
from pixlstash.stacking import move_to_stack_front, normalize_stack_positions
from pixlstash.tasks.face_model_refresh_task import FaceModelRefreshTask
from pixlstash.tasks.orientation_task import store_first_orientation
from pixlstash.utils.field_allowlist import (
    PICTURE_CROSS_OBJECT_FIELDS,
    PICTURE_EXTRA_SERVABLE_FIELDS,
    require_servable_field,
)
from pixlstash.utils.image_processing.colour_shares import shares_from_column
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.orientation import (
    ROTATE_180,
    ROTATE_CCW,
    ROTATE_CW,
    ROTATE_DIRECTIONS,
    read_orientation,
    rotate_orientation,
    supports_in_place_rotation,
)
from pixlstash.utils.path_utils import LibraryRootsUnavailable, lexically_within
from pixlstash.utils.query.predicate_filter import json_id
from pixlstash.utils.service.caption_utils import (
    read_in_outside_description,
    serialize_tag_objects,
    sync_picture_sidecar,
)
from pixlstash.utils.service.filter_helpers import (
    fetch_scope_allowed_picture_ids,
    GENERATION_DATA_FIELDS,
    GENERATION_DATA_REFUSAL,
    fetch_scope_allowed_set_ids,
    narrow_cross_object_ids,
    narrow_picture_project_ids,
)
from pixlstash.utils.watermark import request_requires_metadata_strip
from pixlstash.routes._helpers import open_picture_for
from pixlstash.utils.query.predicate_filter import _SQLITE_MAX_INT
from pixlstash.utils.service.scope_table import scope_id_subquery
from pixlstash.utils.service.smart_score_invalidation import (
    invalidate_on_anchor_change,
    invalidate_on_anomaly_change,
)
from pixlstash.utils.serialization_utils import safe_model_dict

from ._helpers import _narrow_stack_fields


logger = get_logger(__name__)


# Upper bound on picture_ids per detection request. Each id becomes a unit of
# GPU work in a single HIGH-priority DetectionTask, so an unbounded list lets a
# caller enqueue detection over an entire library in one request. Mirrors the
# batch-likeness cap above (reject over the limit rather than truncate).
DETECT_MAX_IDS = 1000


# Upper bound on picture_ids per bulk soft-delete request. A scoped token runs one
# per-id scope DB read, and the delete pass one row fetch per id, so an unbounded
# list would serialise that much work on the DB queue from a single request.
# Mirrors the caps above; the frontend chunks larger selections into multiple calls.
BULK_DELETE_MAX_IDS = 1000


# Upper bound on picture_ids per in-place rotate. Lower than the caps above on
# purpose: each id costs two EXIF reads, a whole-container splice, an fsync and a
# re-hash, all of it on the single DB writer thread, so this is the cap where the
# per-id work is file I/O rather than a row fetch.
ROTATE_MAX_IDS = 200


# picture belongs to a locked set. Organisation fields (e.g. project_id) are not
# listed - they stay editable per the lock semantics.
_LOCK_SENSITIVE_PATCH_FIELDS = frozenset({"description", "score"})


class SetProjectForPicturesResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    project_id: Optional[int] = None
    mode: str
    updated_ids: list[int] = []
    updated_count: int
    missing_ids: list[int] = []


class ApplyScoresResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    only_unscored: bool
    updated_ids: list[int] = []
    updated_count: int
    skipped_ids: list[int] = []
    skipped_count: int
    missing_ids: list[int] = []
    missing_count: int
    reset_triggered: bool


class StackCoverChange(BaseModel):
    stack_id: int
    picture_id: int
    previous_cover_id: int


class SetFavouriteResponse(BaseModel):
    status: str
    favourite: bool
    updated_ids: list[int] = []
    updated_count: int
    covers_changed: list[StackCoverChange] = Field(
        default_factory=list,
        description=(
            "Stacks whose cover moved because a member was hearted: hearting a "
            "stacked picture makes it the cover. Unhearting moves nothing."
        ),
    )


class PictureFullMetadataResponse(BaseModel):
    """Single picture's full metadata, tags, optional smart score, and any
    embedded file metadata. The picture model is large/dynamic so common
    fields are enumerated and ``extra="allow"`` preserves the rest."""

    model_config = ConfigDict(extra="allow")

    id: Optional[int] = None
    format: Optional[str] = None
    score: Optional[int] = None
    tags: Optional[list] = None
    smartScore: Optional[float] = None
    metadata: Optional[dict] = None
    frame_count: Optional[int] = Field(
        default=None,
        description=(
            "Frames in the file: 1 for a still image, more for a video or an "
            "animated GIF/WebP/PNG. Null when the file cannot be read."
        ),
    )
    duration_seconds: Optional[float] = Field(
        default=None,
        description=(
            "A video's length in seconds: its frame count over its frame rate, "
            "the length its storyboard's tiles are spaced over. Null for a "
            "still, an animated image, or a video that reports no frame rate."
        ),
    )
    locked: bool = Field(
        default=False,
        description=(
            "True when a locked picture set freezes this picture's label data "
            "(directly, or through a stack sibling). This is the authoritative "
            "'is it frozen' signal and is always accurate, even for a share token "
            "that may not see the locking set - use it to disable editing "
            "controls. ``locked_by_sets`` may be empty while this is true."
        ),
    )
    locked_by_sets: list[dict] = Field(
        default=[],
        description=(
            "The locked sets freezing this picture, as ``{id, name}``, restricted "
            "to the sets the caller's token may see (owner/unscoped sees all). A "
            "resource-scoped share token is not told the id or the user-authored "
            "name of a locked set outside its grant, so this list can be empty "
            "while ``locked`` is true - render the 'Locked by <names>' detail only "
            "when it is non-empty, and never derive locked-ness from its length."
        ),
    )
    prompt_match: Optional[float] = Field(
        default=None,
        description=(
            "Whether the picture looks like its prompt at all, 0 to 1: the "
            "share of a fixed bank of unrelated texts that CLIP finds less like "
            "the picture than its own prompt. A sanity check for total failures "
            "(noise, a blank frame, an unrelated picture), not a quality score. "
            "Null without a prompt or before it is scored, -1 when scoring failed."
        ),
    )
    colour_shares: Optional[list[float]] = Field(
        default=None,
        description=(
            "The colour summary: twelve percentages that add to 100, one per "
            "swatch in the fixed order red, orange, yellow, green, teal, blue, "
            "purple, pink, brown, white, grey, black. Null when not computed yet "
            "or when the thumbnail could not be read."
        ),
    )
    looks_like_prompt: Optional[bool] = Field(
        default=None,
        description=(
            "``prompt_match`` against its threshold. False means the picture "
            "does not resemble its prompt at all; true means only that it does "
            "not fail that check, never that it is good. Null when there is no "
            "usable score."
        ),
    )


class PictureDetectionResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: Optional[int] = None
    picture_id: Optional[int] = None
    frame_index: Optional[int] = None
    detection_index: Optional[int] = None
    label: Optional[str] = None
    bbox: Optional[list] = None
    score: Optional[float] = None
    source: Optional[str] = None


class DetectPicturesResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    task_id: Optional[str] = None
    picture_ids: list[int] = []
    prompt: str = ""
    target: str = "objects"
    sensitive: bool = False


class PicturePatchResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    picture: dict


class ScrapheapRestoreResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    restored_count: int


class ScrapheapDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    deleted_count: int
    # Protected reference-folder originals left intact this call because
    # ``include_protected`` was false (rows kept, files untouched, still in the
    # scrapheap). 0 when ``include_protected`` is true or nothing was protected.
    skipped_count: int = 0
    # Ids left intact because a locked picture-set freezes them. A lock binds on
    # EVERY path - including ``include_protected=true`` - so these are never
    # destroyed by this endpoint at any flag value. Unlock the set to delete them.
    skipped_locked: list[int] = []
    # Ids left intact because they had LEFT the scrapheap by the time the rows
    # were deleted - a restore that landed mid-purge. Their rows, files and
    # permanent-deletion ledger entries are untouched; nothing is lost.
    skipped_restored: list[int] = []
    # Echoes the effective ``include_protected`` flag for this call.
    include_protected: bool = False
    # The hub reach (§B4). Picture ghosts — a destroyed picture's thumbnail AND
    # prompt — this purge RETAINED under the ghost-retention setting, and the
    # ones it destroyed because the last picture covering their instance hash
    # has just gone. Reported rather than only logged: the plan's stated failure
    # mode for the cascade is "nothing on screen says it happened". Both 0 for a
    # vault with no hub attached.
    ghosts_kept: int = 0
    ghosts_cascaded: int = 0
    # Snapshots that still contain metadata for the just-purged pictures, each
    # ``{id, kind, label, created_at, matched_count}``. The archives are not
    # scrubbed; the user can delete these snapshots to erase that metadata.
    snapshots_with_deleted: Optional[list] = None


class ScrapheapProtectedItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    # Absolute on-disk path of the protected reference-folder original that an
    # ``include_protected`` delete-forever would ``os.remove``.
    file_path: str


class ScrapheapDeletePreviewResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    # Authoritative counts over the FULL delete set (never a virtualized/grid
    # subset), so the confirmation names every protected original at risk.
    #
    # The three counts are DISJOINT and sum to total_count, keyed on which action
    # destroys the row rather than on which properties it has, so no count can
    # overstate destruction:
    #   locked_count      -> destroyed by NEITHER button (a lock overrides
    #                        include_protected, so a locked+protected row counts
    #                        here, not under protected_count);
    #   protected_count   -> destroyed only by "Delete all" (include_protected=true);
    #   unprotected_count -> destroyed by both buttons.
    total_count: int
    protected_count: int
    locked_count: int = 0
    unprotected_count: int
    protected: list[ScrapheapProtectedItem]
    # Ids frozen by a locked picture-set, so the dialog can name them.
    locked: list[int] = []
    # Single-use, short-lived proof that these counts were actually fetched.
    # ``DELETE /pictures/scrapheap`` refuses without it, so the irreversible
    # endpoint cannot be driven blind from another origin. Bound to THIS
    # selection and spent by the first delete that presents it; re-run the
    # preview to get another.
    confirm_token: str = ""


# What the undo toast says. The direction is a property of the *request*, not of
# the recorded state (the log stores the resulting orientation absolutely), so it
# is closed over here rather than read back out of the diff. The count IS read
# from the diff, like every other summary: a rotate that skipped a picture must
# not claim it turned one.
_ROTATE_SUMMARY_SUFFIX = {
    ROTATE_CW: "right",
    ROTATE_CCW: "left",
    ROTATE_180: "180°",
}


def _rotate_summary(direction: str):
    """Build the ``(before_delta, after_delta) -> str`` summary for a rotate."""
    suffix = _ROTATE_SUMMARY_SUFFIX.get(direction, "right")

    def build(before_delta, after_delta):
        count = len(after_delta or {})
        if not count:
            return None
        noun = "picture" if count == 1 else "pictures"
        return f"Rotated {count} {noun} {suffix}"

    return build


def _parse_scrapheap_ids(payload: dict | None) -> list[int] | None:
    """Parse the scrapheap id selection from a request body.

    Accepts either ``ids`` (the delete-preview field) or ``picture_ids`` (the
    delete field); ``None``/absent means "the entire scrapheap". A present but
    empty or non-integer list is a 400.
    """
    if not isinstance(payload, dict):
        return None
    maybe_ids = payload.get("ids")
    if maybe_ids is None:
        maybe_ids = payload.get("picture_ids")
    if maybe_ids is None:
        return None
    if not isinstance(maybe_ids, list) or not maybe_ids:
        raise HTTPException(status_code=400, detail="ids must be a non-empty list")
    try:
        return [json_id(pid) for pid in maybe_ids]
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="ids must contain valid integers")


class PictureDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    message: str


class BulkPictureDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    # Number of pictures newly soft-deleted by this request (already-deleted or
    # missing ids are skipped and not counted).
    deleted_count: int
    # Picture ids skipped because a locked set freezes them (not deleted); unlock
    # the set to delete them.
    skipped_locked: list[int] = []


class PictureRotateResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    # Pictures whose file now carries a new EXIF orientation. Disjoint from the
    # two lists below, and the three together account for every requested id -
    # the buckets are counted where they happen, never by subtraction.
    rotated_picture_ids: list[int] = []
    # Pictures that cannot be rotated in place and need the copy-producing rotate
    # plugin instead: a reference-folder original, or a container with no
    # orientation tag we can splice (anything but JPEG and PNG).
    unsupported_picture_ids: list[int] = []
    # Pictures that were addressed but had nothing to rotate: no row, already in
    # the Scrapheap, no file on disk, or a file the write failed on.
    skipped_picture_ids: list[int] = []
    # The operation-log batch this rotate was recorded under, so the client can
    # offer one Undo for the whole gesture. Null when nothing changed.
    batch_id: Optional[str] = None


class _DescriptionChanged(HTTPException):
    """Refuses a description edit started from text that is no longer stored.

    The database logs the ``detail`` of a refused task. The stored text stays
    out of it, and the route adds it to the answer.
    """

    def __init__(self, stored: str | None):
        super().__init__(
            status_code=409,
            detail={
                "code": "description_changed",
                "message": "This description changed after you started editing.",
            },
        )
        self.stored = stored


def scrapheap_pictures(server, request: Request, pic_ids: list[int]):
    """Move *pic_ids* to the Scrapheap as one undoable operation.

    The body of ``DELETE /pictures``, shared with the move to another library,
    whose last step is this same soft delete.

    Returns:
        ``(deleted_ids, skipped_locked)``: the pictures that were moved, and
        the ones left alone because a locked set freezes them.
    """
    vault = server.vault

    def delete_pics(session, ids):
        # Pictures frozen by a locked set are read-only: skip them (reporting
        # which) rather than failing the whole batch, so the rest still delete.
        locked = locked_picture_ids(session, ids)
        newly_deleted: list[int] = []
        affected_stacks: set = set()
        deleted_at = datetime.now(timezone.utc)
        for pid in ids:
            if pid in locked:
                continue
            pic = session.get(Picture, pid)
            if not pic or pic.deleted:
                continue
            pic.deleted = True
            # Same retention clock as the single-picture soft delete; stamped
            # only on the False -> True transition (already-deleted rows are
            # skipped by the guard above).
            pic.deleted_at = deleted_at
            session.add(pic)
            # Soft-deleting a stack member must not strand stack_position 0 (the
            # whole stack would vanish from the grid). Collect the affected stacks
            # and normalise each once after every selected member is marked deleted,
            # so a still-live member is promoted to leader.
            if pic.stack_id is not None:
                affected_stacks.add(pic.stack_id)
            newly_deleted.append(pid)
        for stack_id in affected_stacks:
            normalize_stack_positions(session, stack_id)
        session.flush()
        return newly_deleted, sorted(locked)

    # One bulk action, one operation row, one batch id - so the client can
    # offer a single "Undo" for the whole move, by batch id or by simply
    # popping the newest operation.
    (deleted_ids, skipped_locked), _ = operation_log_service.run_recorded_metadata_task(
        vault,
        delete_pics,
        pic_ids,
        op_type=operation_log_service.OP_SCRAPHEAP_MOVE,
        picture_ids=pic_ids,
        # Expand only the undo snapshot, not delete_pics' pic_ids argument:
        # normalising positions can change siblings that remain live.
        expand_stacks=True,
        expand_stacks_include_deleted=True,
        summary=operation_log_service.scrapheap_move_summary,
        # Always batched: the caller's gesture id when it sent one, a
        # server-minted ``srv-…`` otherwise.
        **operation_log_service.request_context(
            request, fallback_batch_id=operation_log_service.new_batch_id()
        ),
    )
    # Soft-delete removes the cards from active grid views. Broadcast a single
    # ``removed`` event so other tabs drop the stale cards in one update.
    if deleted_ids:
        vault.notify(
            EventType.CHANGED_PICTURES,
            {
                "picture_ids": deleted_ids,
                "origin_client_id": getattr(request.state, "origin_client_id", None),
                "change_kind": "removed",
            },
        )
    return deleted_ids, skipped_locked


def register_routes(router, server):
    # Per-server store of unspent delete-forever confirmations. Scoped to this
    # router (i.e. to this Server) rather than module-global so two servers in
    # one process - the test suite - cannot spend each other's confirmations.
    scrapheap_confirmations = scrapheap_service.ScrapheapDeleteConfirmations()

    @router.patch(
        "/pictures/project",
        summary="Set project for pictures",
        description="Assigns, removes, or clears project association for a batch of pictures.",
        response_model=SetProjectForPicturesResponse,
    )
    def set_project_for_pictures(request: Request, payload: dict = Body(...)):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        picture_ids_raw = payload.get("picture_ids")
        if not isinstance(picture_ids_raw, list):
            raise HTTPException(status_code=400, detail="picture_ids must be a list")

        try:
            picture_ids = sorted(
                {
                    json_id(pid)
                    for pid in picture_ids_raw
                    if pid is not None and json_id(pid) > 0
                }
            )
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail="picture_ids must contain valid positive integers",
            ) from exc

        if not picture_ids:
            raise HTTPException(
                status_code=400,
                detail="At least one valid picture id is required",
            )

        # Scope guard (BOLA): a write-capable resource-scoped token may only set
        # project membership for pictures within its granted resource. None ==
        # owner / unscoped == no filter; an empty/disjoint set denies all.
        scope_allowed = fetch_scope_allowed_picture_ids(server, request)
        if scope_allowed is not None:
            picture_ids = [pid for pid in picture_ids if pid in scope_allowed]
            if not picture_ids:
                raise HTTPException(
                    status_code=403,
                    detail="Token is not authorised to access these pictures",
                )

        project_id_raw = payload.get("project_id", None)
        if project_id_raw is None:
            project_id_value = None
        else:
            try:
                project_id_value = int(project_id_raw)
                if abs(project_id_value) > _SQLITE_MAX_INT:
                    raise OverflowError
            except Exception as exc:
                raise HTTPException(
                    status_code=400,
                    detail="project_id must be an integer or null",
                ) from exc

        mode_raw = payload.get("mode", "set")
        mode = str(mode_raw).strip().lower()
        if mode not in {"set", "add", "remove"}:
            raise HTTPException(
                status_code=400,
                detail="mode must be one of: set, add, remove",
            )
        if mode in {"add", "remove"} and project_id_value is None:
            raise HTTPException(
                status_code=400,
                detail="project_id is required when mode is add or remove",
            )

        def update_picture_projects(
            session: Session,
            ids: list[int],
            project_id_target: int | None,
            update_mode: str,
        ):
            if project_id_target is not None:
                project = session.get(Project, project_id_target)
                if project is None:
                    raise HTTPException(status_code=404, detail="Project not found")

            # Stacks are atomic for project membership: applying a change to any
            # stacked picture applies it to every member of its stack.
            target_ids = expand_picture_ids_to_stacks(session, ids)
            target_scope = scope_id_subquery(
                session, target_ids, name="_pixlstash_project_picture_ids"
            )

            pics = session.exec(
                select(Picture)
                .where(Picture.id.in_(target_scope))
                .where(Picture.deleted.is_(False))
            ).all()
            updated_ids: list[int] = []
            found_ids: set[int] = set()
            for pic in pics:
                if pic.id is None:
                    continue
                found_ids.add(int(pic.id))
                changed = False
                if update_mode == "set" and project_id_target is None:
                    existing_memberships = session.exec(
                        select(PictureProjectMember).where(
                            PictureProjectMember.picture_id == int(pic.id)
                        )
                    ).all()
                    if existing_memberships:
                        for membership in existing_memberships:
                            session.delete(membership)
                        changed = True
                    if pic.project_id is not None:
                        pic.project_id = None
                        session.add(pic)
                        changed = True
                elif update_mode == "remove" and project_id_target is not None:
                    existing_memberships = session.exec(
                        select(PictureProjectMember).where(
                            PictureProjectMember.picture_id == int(pic.id),
                            PictureProjectMember.project_id == project_id_target,
                        )
                    ).all()
                    if existing_memberships:
                        for membership in existing_memberships:
                            session.delete(membership)
                        changed = True
                    if pic.project_id == project_id_target:
                        fallback_project_id = session.exec(
                            select(PictureProjectMember.project_id)
                            .where(
                                PictureProjectMember.picture_id == int(pic.id),
                                PictureProjectMember.project_id != project_id_target,
                            )
                            .order_by(PictureProjectMember.project_id.asc())
                            .limit(1)
                        ).first()
                        pic.project_id = (
                            int(fallback_project_id)
                            if fallback_project_id is not None
                            else None
                        )
                        session.add(pic)
                        changed = True
                else:
                    member = session.exec(
                        select(PictureProjectMember).where(
                            PictureProjectMember.picture_id == int(pic.id),
                            PictureProjectMember.project_id == project_id_target,
                        )
                    ).first()
                    if member is None:
                        session.add(
                            PictureProjectMember(
                                picture_id=int(pic.id),
                                project_id=project_id_target,
                            )
                        )
                        changed = True
                    if pic.project_id != project_id_target:
                        pic.project_id = project_id_target
                        session.add(pic)
                        changed = True

                if changed:
                    updated_ids.append(int(pic.id))
            if updated_ids:
                session.flush()
            missing_ids = [pid for pid in ids if pid not in found_ids]
            return updated_ids, missing_ids

        # Project membership is stack-atomic, so the snapshot expands to whole
        # stacks - otherwise undo would restore the clicked picture and leave its
        # stack siblings on the new project.
        (updated_ids, missing_ids), _ = (
            operation_log_service.run_recorded_metadata_task(
                server.vault,
                update_picture_projects,
                picture_ids,
                project_id_value,
                mode,
                op_type="pictures.project",
                picture_ids=picture_ids,
                expand_stacks=True,
                summary=f"Changed project membership ({mode}) "
                f"for {len(picture_ids)} picture(s)",
                **operation_log_service.request_context(request),
            )
        )

        if updated_ids:
            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": updated_ids,
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )

        return {
            "status": "success",
            "project_id": project_id_value,
            "mode": mode,
            "updated_ids": updated_ids,
            "updated_count": len(updated_ids),
            "missing_ids": missing_ids,
        }

    @router.post(
        "/pictures/apply-scores",
        summary="Batch apply manual scores",
        description="Applies 0-5 manual scores to multiple pictures in one request while optionally enforcing only-unscored updates.",
        response_model=ApplyScoresResponse,
    )
    def apply_scores_for_pictures(request: Request, payload: dict = Body(...)):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        scores_payload = payload.get("scores")
        if not isinstance(scores_payload, dict) or not scores_payload:
            raise HTTPException(
                status_code=400,
                detail="scores must be a non-empty object mapping picture ids to integer scores",
            )

        only_unscored_raw = payload.get("only_unscored", True)
        if not isinstance(only_unscored_raw, bool):
            raise HTTPException(
                status_code=400,
                detail="only_unscored must be a boolean",
            )
        only_unscored = bool(only_unscored_raw)

        parsed_scores: dict[int, int] = {}
        for raw_picture_id, raw_score in scores_payload.items():
            try:
                picture_id = int(raw_picture_id)
            except Exception as exc:
                raise HTTPException(
                    status_code=400,
                    detail="scores keys must be valid positive integer picture ids",
                ) from exc
            if not 0 < picture_id <= _SQLITE_MAX_INT:
                raise HTTPException(
                    status_code=400,
                    detail="scores keys must be valid positive integer picture ids",
                )

            try:
                score_value = int(raw_score)
            except Exception as exc:
                raise HTTPException(
                    status_code=400,
                    detail="scores values must be integers in range 0..5",
                ) from exc
            if score_value < 0 or score_value > 5:
                raise HTTPException(
                    status_code=400,
                    detail="scores values must be integers in range 0..5",
                )

            parsed_scores[picture_id] = score_value

        ordered_picture_ids = sorted(parsed_scores.keys())

        # Scope guard (BOLA): a write-capable resource-scoped token may only
        # score pictures within its granted resource. None == owner / unscoped
        # == no filter; an empty/disjoint set denies all.
        scope_allowed = fetch_scope_allowed_picture_ids(server, request)
        if scope_allowed is not None:
            parsed_scores = {
                pid: score
                for pid, score in parsed_scores.items()
                if pid in scope_allowed
            }
            ordered_picture_ids = sorted(parsed_scores.keys())
            if not ordered_picture_ids:
                raise HTTPException(
                    status_code=403,
                    detail="Token is not authorised to access these pictures",
                )

        def _apply_scores_batch(
            session: Session,
            picture_ids: list[int],
            picture_scores: dict[int, int],
            apply_only_unscored: bool,
        ):
            # Read only id+score to avoid loading heavy blob columns on Picture.
            # Loading full ORM rows here can be very expensive for large batches.
            score_rows = session.exec(
                select(Picture.id, Picture.score)
                .where(Picture.id.in_(scope_id_subquery(session, picture_ids)))
                .where(Picture.deleted.is_(False))
            ).all()

            found_ids: set[int] = set()
            updated_ids: list[int] = []
            skipped_ids: list[int] = []
            # The new rating, then the pictures that take it.
            score_updates: dict[int, list[int]] = {}

            for row in score_rows:
                pic_id_raw, old_score = row
                if pic_id_raw is None:
                    continue
                pic_id = int(pic_id_raw)
                found_ids.add(pic_id)

                if apply_only_unscored and old_score is not None:
                    skipped_ids.append(pic_id)
                    continue

                new_score = picture_scores[pic_id]
                if old_score == new_score:
                    continue

                score_updates.setdefault(new_score, []).append(pic_id)
                updated_ids.append(pic_id)

            missing_ids = [pid for pid in picture_ids if pid not in found_ids]

            reset_triggered = False
            if score_updates:
                # Smart scores are reset only when the rating moved the anchor
                # lists the scorer learns from (#2875).
                with invalidate_on_anchor_change(
                    session, context="rating pictures"
                ) as anchors:
                    for new_score, rated_ids in score_updates.items():
                        session.exec(
                            update(Picture)
                            .where(
                                Picture.id.in_(scope_id_subquery(session, rated_ids))
                            )
                            .values(score=new_score, metadata_hash=None)
                        )
                reset_triggered = anchors["reset"]

            return (
                sorted(updated_ids),
                sorted(skipped_ids),
                sorted(missing_ids),
                reset_triggered,
            )

        # Recorded as ONE operation so Ctrl+Z reverts the whole batch of ratings
        # rather than one picture at a time.
        (
            (updated_ids, skipped_ids, missing_ids, reset_triggered),
            _,
        ) = operation_log_service.run_recorded_metadata_task(
            server.vault,
            _apply_scores_batch,
            ordered_picture_ids,
            parsed_scores,
            only_unscored,
            op_type="pictures.score",
            picture_ids=ordered_picture_ids,
            summary=f"Rated {len(ordered_picture_ids)} picture(s)",
            **operation_log_service.request_context(request),
        )

        if updated_ids or reset_triggered:
            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": updated_ids,
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )

        return {
            "status": "success",
            "only_unscored": only_unscored,
            "updated_ids": updated_ids,
            "updated_count": len(updated_ids),
            "skipped_ids": skipped_ids,
            "skipped_count": len(skipped_ids),
            "missing_ids": missing_ids,
            "missing_count": len(missing_ids),
            "reset_triggered": bool(reset_triggered),
        }

    @router.post(
        "/pictures/favourite",
        summary="Mark or unmark favourite pictures",
        description=(
            "Sets `favourite` on every live picture named in `picture_ids`. "
            "Hearting a stacked picture also makes it the cover of its stack; "
            "`covers_changed` lists every stack whose cover moved. Recorded as "
            "one operation, so one undo reverts the batch, covers included."
        ),
        response_model=SetFavouriteResponse,
    )
    def set_favourite_pictures(request: Request, payload: dict = Body(...)):
        raw_ids = payload.get("picture_ids")
        favourite = payload.get("favourite")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise HTTPException(
                status_code=400, detail="picture_ids must be a non-empty list"
            )
        if not isinstance(favourite, bool):
            raise HTTPException(status_code=400, detail="favourite must be a boolean")
        # Strict: int() would read `true` and `1.9` as picture 1.
        if not all(type(pid) is int and abs(pid) <= _SQLITE_MAX_INT for pid in raw_ids):
            raise HTTPException(
                status_code=400, detail="picture_ids must be integer picture ids"
            )
        picture_ids = sorted(set(raw_ids))

        def _set_favourite(
            session: Session, ids: list[int], on: bool
        ) -> tuple[list[int], list[dict]]:
            scope = scope_id_subquery(session, ids, name="_pixlstash_favourite_ids")
            changed = session.exec(
                select(Picture.id).where(
                    Picture.id.in_(scope),
                    Picture.deleted.is_(False),
                    Picture.favourite.is_not(on),
                )
            ).all()
            if changed:
                session.exec(
                    update(Picture)
                    .where(Picture.id.in_(scope_id_subquery(session, changed)))
                    .values(favourite=on, metadata_hash=None)
                )
                session.flush()
            # The heart is the cover gesture (#3318): a newly hearted stack
            # member leads its stack. Unhearting says nothing about the cover.
            covers = move_to_stack_front(session, changed) if on else []
            return sorted(int(pid) for pid in changed), covers

        verb = "Favourited" if favourite else "Unfavourited"
        (updated_ids, covers_changed), _ = (
            operation_log_service.run_recorded_metadata_task(
                server.vault,
                _set_favourite,
                picture_ids,
                favourite,
                op_type="pictures.favourite",
                picture_ids=picture_ids,
                # A heart can reorder its stack, so undo must put the order back.
                expand_stacks=favourite,
                # Deleted members are renumbered too.
                expand_stacks_include_deleted=favourite,
                summary=f"{verb} {len(picture_ids)} picture(s)",
                **operation_log_service.request_context(request),
            )
        )

        if updated_ids:
            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": sorted(
                        set(updated_ids)
                        | {c["previous_cover_id"] for c in covers_changed}
                    ),
                    "origin_client_id": getattr(
                        request.state, "origin_client_id", None
                    ),
                    "change_kind": "updated",
                },
            )
        if covers_changed:
            # The stacks' order moved too. The new cover may not be on a tab's
            # grid at all, so the refresh of single cards above cannot show it.
            context = operation_log_service.request_context(request)
            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": sorted(
                        c[key]
                        for c in covers_changed
                        for key in ("picture_id", "previous_cover_id")
                    ),
                    "origin_client_id": context["origin_client_id"],
                    "change_kind": "updated",
                    "fields": ["stack_position"],
                    "source": context["source"],
                },
            )

        return {
            "status": "success",
            "favourite": favourite,
            "updated_ids": updated_ids,
            "updated_count": len(updated_ids),
            "covers_changed": covers_changed,
        }

    @router.post(
        "/pictures/detect",
        summary="Detect objects in pictures",
        description=(
            "Queues a user-triggered Florence-2 object-detection pass over a "
            "batch of pictures. With an empty `prompt` it runs dense `<OD>` "
            "detection; with a non-empty `prompt` it runs open-vocabulary "
            "phrase grounding for that phrase. Detected labelled boxes are "
            "stored per picture (replacing any previous detections) and "
            "progress surfaces in the task manager.\n\n"
            'With `target: "faces"` it detects faces again instead (`prompt` '
            "is ignored): a face that matches a stored one (by place or by "
            "likeness) takes the fresh box and embedding and keeps its person, "
            "a new face is added, a hand-drawn box is left alone, and a stored "
            "face naming a person that matches nothing is kept as it was. "
            "`sensitive: true` runs that detection at a lower confidence "
            "threshold. The completion event reports `new_faces`."
        ),
        response_model=DetectPicturesResponse,
    )
    def detect_pictures(request: Request, payload: dict = Body(...)):
        # Capture the originating tab's client id so the detection-complete
        # event is attributed to this user's own action - the SPA suppresses the
        # "view changed externally" pill for its own origin.
        origin_client_id = getattr(request.state, "origin_client_id", None)
        raw_ids = payload.get("picture_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise HTTPException(
                status_code=400, detail="picture_ids must be a non-empty list"
            )
        if len(raw_ids) > DETECT_MAX_IDS:
            raise HTTPException(
                status_code=422,
                detail=f"picture_ids exceeds the maximum of {DETECT_MAX_IDS} ids per request",
            )
        try:
            picture_ids = sorted(
                {
                    json_id(pid)
                    for pid in raw_ids
                    if pid is not None and json_id(pid) > 0
                }
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=400,
                detail="picture_ids must contain valid positive integers",
            ) from exc
        if not picture_ids:
            raise HTTPException(
                status_code=400, detail="At least one valid picture id is required"
            )

        target = payload.get("target") or "objects"
        if target not in ("objects", "faces"):
            raise HTTPException(
                status_code=400, detail='target must be "objects" or "faces"'
            )
        prompt = payload.get("prompt") or ""
        if not isinstance(prompt, str):
            prompt = str(prompt)
        prompt = "" if target == "faces" else prompt.strip()
        sensitive = payload.get("sensitive") is True

        # Scope guard (BOLA): a scoped token may only run detection on pictures
        # within its granted resource. None == owner / unscoped == no filter; an
        # empty/disjoint set denies all (mirrors set_project_for_pictures).
        scope_allowed = fetch_scope_allowed_picture_ids(server, request)
        if scope_allowed is not None:
            picture_ids = [pid for pid in picture_ids if pid in scope_allowed]
            if not picture_ids:
                raise HTTPException(
                    status_code=403,
                    detail="Token is not authorised to access these pictures",
                )

        engine = getattr(server.vault, "_engine", None)
        if engine is None:
            raise HTTPException(
                status_code=503, detail="Inference engine not available."
            )

        def fetch_pictures(session: Session, ids: list[int]):
            return session.exec(
                select(Picture).where(
                    Picture.id.in_(ids),
                    Picture.deleted.is_(False),
                )
            ).all()

        pics = server.vault.db.run_immediate_read_task(fetch_pictures, picture_ids)
        if not pics:
            raise HTTPException(status_code=404, detail="No pictures found")

        if target == "faces":
            task = FaceModelRefreshTask(
                server.vault.db,
                engine,
                list(pics),
                redetect=True,
                origin_client_id=origin_client_id,
                sensitive=sensitive,
            )
        else:
            from pixlstash.tasks.detection_task import DetectionTask

            task = DetectionTask(
                server.vault.db,
                engine,
                list(pics),
                prompt=prompt or None,
                origin_client_id=origin_client_id,
            )
        task_id = server.vault.submit_task(task)
        if task_id is None:
            raise HTTPException(status_code=503, detail="Task runner not available.")

        return {
            "status": "queued",
            "task_id": task_id,
            "picture_ids": [pic.id for pic in pics],
            "prompt": prompt,
            "target": target,
            "sensitive": sensitive and target == "faces",
        }

    @router.get(
        "/pictures/{id}/metadata",
        summary="Get picture metadata",
        description="Returns metadata, tags, and optional smart score for a single picture, including embedded file metadata when available.",
        response_model=PictureFullMetadataResponse,
    )
    def get_picture_metadata(
        request: Request,
        id: str,
        smart_score: bool = Query(False),
    ):
        # colour_shares is outside metadata_fields (a raw JSON string there), but
        # this route serves it shaped, so it is loaded explicitly.
        metadata_fields = Picture.metadata_fields() | {"colour_shares"}
        pics = server.vault.db.run_immediate_read_task(
            Picture.find, id=id, select_fields=metadata_fields, include_deleted=True
        )
        if not pics:
            logger.error(f"Picture not found for id={id}")
            raise HTTPException(status_code=404, detail="Picture not found")
        pic = pics[0]

        def fetch_image_only_tags(session: Session, pic_id: int):
            return session.exec(select(Tag).where(Tag.picture_id == pic_id)).all()

        pic_tags = server.vault.db.run_immediate_read_task(
            fetch_image_only_tags, pic.id
        )
        pic_dict = safe_model_dict(pic)
        # `metadata_fields()` is every scalar column minus the blobs, so the raw
        # `Picture.project_id` rides along; re-derive it from the narrowed
        # membership before it is serialised (issue #719, §16.6).
        narrow_picture_project_ids(server, request, [pic_dict])
        _narrow_stack_fields(server, request, [pic_dict])
        pic_dict["tags"] = serialize_tag_objects(pic_tags)
        # Locked sets freezing this picture, so the overlay can show the reason
        # without a second request.
        #
        # The authz gate authorizes the *picture* before the handler runs; it says nothing
        # about the related entities named in its payload. A set-scoped token may
        # legitimately read a picture that is also a member of some other, private
        # locked set, and that set's user-authored name (which routinely carries a
        # client / project / subject identifier) is not obtainable from
        # `GET /picture_sets`. So the *fact* of the freeze is disclosed -
        # `locked` is what the UI needs to disable the right controls - while the
        # names are filtered down to the sets this token may actually see.
        locked_sets = server.vault.db.run_immediate_read_task(
            locked_by_sets_for_picture, pic.id
        )
        pic_dict["locked"] = bool(locked_sets)
        visible_set_ids = fetch_scope_allowed_set_ids(server, request)
        if visible_set_ids is not None:
            locked_sets = [s for s in locked_sets if s["id"] in visible_set_ids]
        pic_dict["locked_by_sets"] = locked_sets

        if smart_score:
            pic_dict["smartScore"] = pic.smart_score  # already stored in DB
        pic_dict["looks_like_prompt"] = looks_like_prompt(pic.prompt_match)
        pic_dict["colour_shares"] = shares_from_column(pic.colour_shares, pic.id)

        embedded_metadata = {}
        pic_dict["frame_count"] = None
        pic_dict["duration_seconds"] = None
        # A share link that removes metadata (#3143) is not handed the file's
        # EXIF and generation text here either.
        strip = request_requires_metadata_strip(request)
        file_path = pic.file_path
        try:
            with open_picture_for(server.vault, request, file_path) as picture_file:
                if not strip:
                    logger.debug(
                        "[metadata] Extracting embedded metadata for id=%s path=%s",
                        pic.id,
                        file_path,
                    )
                    embedded_metadata = ImageUtils.extract_embedded_metadata(
                        file_path, picture_file
                    )
                pic_dict["frame_count"] = ImageUtils.frame_count(
                    file_path, picture_file
                )
                pic_dict["duration_seconds"] = ImageUtils.video_duration(
                    file_path, picture_file
                )
        except Exception as exc:
            logger.warning(
                "Failed to read embedded metadata for picture id=%s: %s",
                pic.id,
                exc,
            )

        if embedded_metadata:
            pic_dict["metadata"] = embedded_metadata

        if embedded_metadata:
            logger.debug(
                "[metadata] id=%s embedded_top_keys=%s",
                pic.id,
                list(embedded_metadata.keys()),
            )

        logger.debug("Returning dict: " + str(pic_dict))
        return pic_dict

    @router.get(
        "/pictures/{id}/detections",
        summary="Get picture detections",
        description=(
            "Returns the stored object-detection bounding boxes for a picture, "
            "as produced by the Segment action. Boxes are pixel `xyxy` in the "
            "original picture's coordinate space."
        ),
        response_model=list[PictureDetectionResponse],
    )
    def get_picture_detections(request: Request, id: str):
        try:
            pic_id = int(id)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Invalid picture id") from exc

        def fetch_detections(session: Session):
            return Detection.find(session, picture_id=pic_id)

        rows = server.vault.db.run_immediate_read_task(fetch_detections)
        return [
            {
                "id": det.id,
                "picture_id": det.picture_id,
                "frame_index": det.frame_index,
                "detection_index": det.detection_index,
                "label": det.label,
                "bbox": det.bbox,
                "score": det.score,
                "source": det.source,
            }
            for det in rows
        ]

    @router.get(
        "/pictures/{id}/{field}",
        include_in_schema=False,
        summary="Get raw picture field",
        description="Returns a single picture field value; large binary fields are base64 encoded and thumbnail returns image bytes.",
        responses={
            200: {
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "additionalProperties": True}
                    },
                    "image/png": {},
                }
            }
        },
    )
    def get_picture_field(request: Request, id: str, field: str):
        # Deny-by-default: only the picture's own column namespace (plus the
        # declared exceptions) is servable. This runs BEFORE the lookup so the
        # refusal cannot depend on whether the picture exists. Object
        # authorization is not this check's job and must not be added here --
        # the AuthzGate has already run (issue #721, §16.6).
        require_servable_field(Picture, field, PICTURE_EXTRA_SERVABLE_FIELDS)
        if field in GENERATION_DATA_FIELDS and request_requires_metadata_strip(request):
            raise HTTPException(status_code=403, detail=GENERATION_DATA_REFUSAL)

        pics = server.vault.db.run_immediate_read_task(
            lambda session: Picture.find(
                session,
                id=id,
                select_fields=[field],
                include_deleted=True,
            )
        )
        if not pics:
            logger.error(f"Picture not found for id={id}")
            raise HTTPException(status_code=404, detail="Picture not found")
        pic = pics[0]

        # NOTE: there is deliberately no `field == "thumbnail"` branch here.
        # `Picture` has no `thumbnail` attribute (thumbnails are files, served by
        # `GET /pictures/thumbnails/{id}.webp`), so the branch that used to sit
        # here raised `AttributeError` -> 500 on every call. The allowlist now
        # answers that name with the same 400 as any other non-column.
        if field in Picture.large_binary_fields():
            return {field: base64.b64encode(getattr(pic, field)).decode("utf-8")}
        if field == "project_id":
            # This route hands back any column by name, so it reaches the raw
            # scalar without going through the metadata payload. Same narrowing,
            # same reason (issue #719, §16.6), and the same shape the character
            # twin `GET /characters/{id}/{field}` already uses.
            payload = {"id": int(pic.id), "project_id": pic.project_id}
            narrow_picture_project_ids(server, request, [payload])
            return {"project_id": payload["project_id"]}
        if field in ("stack_id", "stack_position"):
            payload = {"id": int(pic.id), field: getattr(pic, field)}
            _narrow_stack_fields(server, request, [payload])
            return {field: payload[field]}
        if field in PICTURE_CROSS_OBJECT_FIELDS:
            # The value names another object, shown only if it is in scope.
            payload = {field: getattr(pic, field)}
            narrow_cross_object_ids(
                server, request, [payload], PICTURE_CROSS_OBJECT_FIELDS
            )
            return payload
        return {field: safe_model_dict(getattr(pic, field))}

    @router.patch(
        "/pictures/{id}",
        summary="Patch picture fields",
        description=(
            "Updates mutable picture fields from query/body parameters, including "
            "tag replacement when provided. When the request sets `description` "
            "and the picture's description file was changed outside PixlStash "
            "since it was last read, the file's text is read in and stored, and "
            "the whole request is refused with 409 before any field it carries "
            "is changed: send it again to apply it. A request that also sends "
            "`base_description`, the description the editor started from, is "
            'refused with 409 and detail `{code: "description_changed", '
            "message, description}` when the stored description is no longer "
            "that one, compared in the transaction that writes it; NULL, an "
            "empty string and a pending caption all count as no description. "
            "A field that already holds the sent value is not written: a "
            "description that already has the sent text answers 200 with no "
            "change, whatever the base, even on a locked picture."
        ),
        response_model=PicturePatchResponse,
    )
    async def patch_picture(id: str, request: Request):
        params = dict(request.query_params)

        logger.debug("Got a PATCH request for picture id={}".format(id))

        content_type = request.headers.get("content-type", "")

        json_body = None
        if "application/json" in content_type:
            # Only a malformed body reads as none: the size limit's 413 must
            # end the request before the query string is applied.
            try:
                json_body = await request.json()
            except (ValueError, RecursionError):
                json_body = None

        def _read_picture() -> Picture:
            try:
                pic_list = server.vault.db.run_task(
                    lambda session: Picture.find(session, id=id, include_deleted=True)
                )
            except KeyError:
                raise HTTPException(status_code=404, detail="Picture not found")
            if not pic_list:
                raise HTTPException(status_code=404, detail="Picture not found")
            return pic_list[0]

        pic = _read_picture()
        picture_id = pic.id
        logger.debug(f"Updating picture id={id}")
        if json_body and isinstance(json_body, dict):
            params.update(json_body)

        announcement = {
            "picture_ids": [picture_id],
            "origin_client_id": getattr(request.state, "origin_client_id", None),
            "change_kind": "updated",
        }
        # Not a picture field: the description the editor started from.
        has_base = "base_description" in params
        base_description = params.pop("base_description", None)
        if base_description is not None and not isinstance(base_description, str):
            raise HTTPException(
                status_code=400, detail="base_description must be a string or null"
            )
        read_in = "description" in params and read_in_outside_description(
            server, picture_id
        )
        if read_in:
            server.vault.notify(EventType.CHANGED_PICTURES, announcement)
            # The grid's rail holds the description apart from the card and
            # re-reads it on a description event, not on pictures_changed.
            server.vault.notify(EventType.CHANGED_DESCRIPTIONS, dict(announcement))
        # A base is compared in the write's own transaction, with the text
        # just read in too, so a client that sends one gets one 409 for it.
        check_base = has_base and "description" in params
        if read_in and check_base:
            # The fields below are compared with the picture as read in.
            pic = _read_picture()
        if read_in and not check_base:
            raise HTTPException(
                status_code=409,
                detail=(
                    "The picture's description file was changed outside "
                    "PixlStash and has been read in. Save again to replace it "
                    "with your text."
                ),
            )

        # Names only: a value can be the owner's description text.
        logger.debug("Updating picture id=%s, fields: %s", id, sorted(params))
        updated = False
        edited_tags: set[str] = set()
        picture: dict | None = None
        updated_fields = {}
        new_tag_values: list[str] | None = None
        for key, value in params.items():
            # Validate the key against the mapped CLASS, not the instance:
            # hasattr(pic, "tags") lazy-loads the tags relationship, which raises
            # DetachedInstanceError (a 500) when pic is detached from its session.
            # The class exposes the same mapped attributes without a DB access.
            if not hasattr(type(pic), key):
                logger.warning(
                    f"Picture does not have key '{key}' in PATCH request. Ignoring."
                )
                continue
            if key == "tags":
                if value is None:
                    continue
                if not isinstance(value, list):
                    raise HTTPException(
                        status_code=400,
                        detail="tags must be a list",
                    )
                if not value:
                    continue
                # Each tag in the normal form a typed tag has (see
                # normalise_tag), so spellings that read the same become one
                # tag. A value that is empty once normalised is dropped. The
                # pending-retag sentinel is bookkeeping and keeps its spelling.
                raw_values = [
                    tag if isinstance(tag, str) else str(tag)
                    for tag in value
                    if tag is not None
                ]
                tag_values = list(
                    dict.fromkeys(
                        tag
                        for tag in (
                            raw if is_tag_sentinel(raw) else normalise_tag(raw)
                            for raw in raw_values
                        )
                        if tag
                    )
                )
                if tag_values:
                    # Written with the fields, so a refused base leaves them too.
                    new_tag_values = tag_values
                    updated = True
                continue
            if key == "score":
                try:
                    value = int(value)
                except Exception:
                    value = None
            # A field that already holds its value is not written, with or
            # without a base: the change has already been made (RFC 9110
            # §13.1.1), so a lock does not refuse it and nothing is announced.
            if getattr(pic, key) != value:
                updated_fields[key] = value
                updated = True

        if updated:

            def apply_picture_updates(
                session: Session,
                picture_id: int,
                fields: dict,
                check_base: bool,
                new_tags: list[str] | None,
            ) -> tuple[dict, list[str]]:
                pic_db = session.get(Picture, picture_id)
                if pic_db is None:
                    raise KeyError("Picture not found")
                # description and score are label/curation data - frozen on a
                # picture in a locked set. Project assignment and other org fields
                # remain editable, so only guard when a locked-sensitive field is
                # actually being written. Tags are label data too.
                if any(f in _LOCK_SENSITIVE_PATCH_FIELDS for f in fields):
                    enforce_pictures_not_locked(
                        session, [picture_id], "edit a locked picture"
                    )
                elif new_tags is not None:
                    enforce_pictures_not_locked(
                        session, [picture_id], "replace tags on a locked picture"
                    )
                # A description that became this text meanwhile is no
                # conflict either.
                if (
                    "description" in fields
                    and check_base
                    and pic_db.description != fields["description"]
                    and description_caption_content(pic_db.description)
                    != description_caption_content(base_description)
                ):
                    # Lengths only: a description is the owner's own text,
                    # and a log is what gets pasted into a bug report.
                    logger.info(
                        "Picture %s: refused a description edit started from "
                        "%d characters; the description now has %d",
                        picture_id,
                        len(description_caption_content(base_description)),
                        len(description_caption_content(pic_db.description)),
                    )
                    raise _DescriptionChanged(pic_db.description)
                # A rating resets smart scores, in this transaction, only when
                # it moved the scorer's anchor lists (#2875).
                with (
                    invalidate_on_anchor_change(session, context="rating a picture")
                    if "score" in fields
                    else nullcontext()
                ):
                    for field_name, field_value in fields.items():
                        setattr(pic_db, field_name, field_value)
                    session.add(pic_db)
                session.flush()
                old_sources: dict[str, str | None] = {}
                if new_tags is not None:
                    old_sources = dict(
                        session.exec(
                            select(Tag.tag, Tag.source).where(
                                Tag.picture_id == picture_id
                            )
                        ).all()
                    )
                    with invalidate_on_anomaly_change(
                        session, [picture_id], context="replace picture tags"
                    ):
                        session.exec(delete(Tag).where(Tag.picture_id == picture_id))
                        # A tag the list keeps keeps its source, also when it
                        # was stored in an older spelling. A new one is the
                        # person's.
                        kept_sources = {
                            tag if is_tag_sentinel(tag) else normalise_tag(tag): source
                            for tag, source in old_sources.items()
                        }
                        session.add_all(
                            [
                                Tag(
                                    picture_id=picture_id,
                                    tag=t,
                                    source=kept_sources.get(t, TAG_SOURCE_HUMAN),
                                )
                                for t in new_tags
                            ]
                        )
                        session.flush()
                session.refresh(pic_db)
                # Read here: the commit after this task expires the row, and
                # an expired row reads as an empty picture.
                return safe_model_dict(pic_db), list(old_sources)

            # One request is one transaction and one undo step: the fields
            # and the tags are written and recorded together.
            if updated_fields:
                op_type = "pictures.fields"
                edited = sorted(
                    [*updated_fields, *(["tags"] if new_tag_values else [])]
                )
                summary = "Edited " + ", ".join(edited) + " on the picture"
            else:
                op_type = "pictures.tags.replace"
                summary = "Replaced the picture's tags"
            try:
                (picture, old_tags), _operation = (
                    operation_log_service.run_recorded_metadata_task(
                        server.vault,
                        apply_picture_updates,
                        picture_id,
                        updated_fields,
                        check_base,
                        new_tag_values,
                        op_type=op_type,
                        picture_ids=[picture_id],
                        summary=summary,
                        **operation_log_service.request_context(request),
                    )
                )
            except KeyError:
                raise HTTPException(status_code=404, detail="Picture not found")
            except _DescriptionChanged as exc:
                raise HTTPException(
                    status_code=exc.status_code,
                    detail={**exc.detail, "description": exc.stored},
                ) from exc
            if new_tag_values is not None:
                edited_tags = set(old_tags) ^ set(new_tag_values)
            server.vault.notify(EventType.CHANGED_PICTURES, announcement)
            if "description" in updated_fields:
                server.vault.notify(EventType.CHANGED_DESCRIPTIONS, dict(announcement))

        # Write back description to caption sidecar when enabled.
        sync_picture_sidecar(server, picture_id, edited_tags=edited_tags)

        if picture is None:
            picture = safe_model_dict(pic)
        return {"status": "success", "picture": picture}

    @router.post(
        "/pictures/scrapheap/restore",
        summary="Restore deleted pictures",
        description=(
            "Restores deleted pictures from scrapheap, either all deleted "
            "pictures or a provided picture id subset.\n\n"
            "Recorded in the operation log as a single "
            "`pictures.scrapheap.restore` operation with a `batch_id`, and it is "
            "the symmetric partner of `pictures.scrapheap.move`: undoing a "
            "restore puts the pictures back in the Scrapheap with the retention "
            "stamp they had, so the history stack stays coherent in both "
            "directions."
        ),
        response_model=ScrapheapRestoreResponse,
    )
    def restore_scrapheap(request: Request, payload: dict | None = Body(None)):
        picture_ids = None
        if payload:
            ids = payload.get("picture_ids")
            if ids is not None:
                if not isinstance(ids, list) or not ids:
                    raise HTTPException(
                        status_code=400,
                        detail="picture_ids must be a non-empty list",
                    )
                try:
                    picture_ids = [json_id(pid) for pid in ids]
                except (TypeError, ValueError):
                    raise HTTPException(
                        status_code=400,
                        detail="picture_ids must contain valid integers",
                    )

        restored_count = len(
            scrapheap_service.restore_pictures(
                server.vault,
                picture_ids,
                **operation_log_service.request_context(request),
            )
        )
        return {"status": "success", "restored_count": restored_count}

    @router.post(
        "/pictures/scrapheap/delete-preview",
        summary="Preview a scrapheap delete-forever",
        description=(
            "Authoritative preview of a scrapheap delete-forever, computed over "
            "ALL matching scrapheap rows - never a virtualized/grid subset - so "
            "the confirmation can name each file at risk. Body "
            "{ids: int[] | null}; null/omitted = the entire scrapheap.\n\n"
            "`total_count` splits into three DISJOINT counts that sum to it, "
            "keyed on which action destroys the row so no count overstates "
            "destruction:\n\n"
            "- `locked_count` - frozen by a locked picture set; destroyed by "
            "NEITHER option. A lock overrides `include_protected`, so a row that "
            "is locked AND protected counts here, not under `protected_count`.\n"
            "- `protected_count` - protected reference-folder originals "
            "(`allow_delete_file=false`) that are not locked; destroyed only by "
            "`include_protected=true`. `protected` lists each one's absolute "
            "on-disk path.\n"
            "- `unprotected_count` - neither; destroyed by both options.\n\n"
            'So "Delete unprotected only" destroys exactly `unprotected_count` '
            'and "Delete all" destroys exactly '
            "`unprotected_count + protected_count`."
        ),
        response_model=ScrapheapDeletePreviewResponse,
    )
    def preview_scrapheap_delete(request: Request, payload: dict | None = Body(None)):
        lease = request.state.library_lease
        ids = _parse_scrapheap_ids(payload)
        rows = scrapheap_service.fetch_scrapheap_rows(server.vault, ids)
        if not rows:
            return {
                "total_count": 0,
                "protected_count": 0,
                "locked_count": 0,
                "unprotected_count": 0,
                "protected": [],
                "locked": [],
                "confirm_token": scrapheap_confirmations.issue(
                    ids,
                    0,
                    picture_ids=[],
                    library_uuid=lease.library_uuid,
                    generation=lease.generation,
                ),
            }
        no_delete_folder_ids = scrapheap_service.fetch_no_delete_folder_ids(
            server.vault
        )
        row_ids = [row.id for row in rows if row.id is not None]
        # Same shared lock lookup the purge and the listing use, so the preview
        # cannot promise a deletion the delete endpoint will then refuse.
        locked_ids = scrapheap_service.locked_scrapheap_picture_ids(
            server.vault, row_ids
        )
        preview = scrapheap_service.classify_delete_preview(
            rows, no_delete_folder_ids, locked_ids
        )
        # Resolve the at-risk originals to absolute on-disk paths so the confirm
        # dialog can name each file "Delete all" would os.remove.
        image_root = server.vault.image_root
        for item in preview["protected"]:
            item["file_path"] = (
                ImageUtils.resolve_picture_path(image_root, item["file_path"])
                or item["file_path"]
            )
        # The confirmation the destructive call must echo back. Minted here, and
        # only here, so a delete can never run without these counts having been
        # computed for exactly this selection first.
        preview["confirm_token"] = scrapheap_confirmations.issue(
            ids,
            preview["total_count"],
            picture_ids=row_ids,
            library_uuid=lease.library_uuid,
            generation=lease.generation,
        )
        return preview

    @router.delete(
        "/pictures/scrapheap",
        summary="Permanently delete scrapheap pictures",
        description=(
            "Permanently removes deleted pictures from database and disk for the "
            "provided ids (or all scrapheap items when omitted). Body may carry "
            "include_protected (default false): when false, protected "
            "reference-folder originals in the selection are SKIPPED ENTIRELY "
            "(row kept, file untouched, still in the scrapheap) and only "
            "unprotected pictures are purged; when true, protected originals are "
            "destroyed too.\n\n"
            "Pictures frozen by a LOCKED picture set (directly or via a stack "
            "sibling) are never destroyed here, at EITHER include_protected "
            "value - a locked set is a hard whole-set freeze, and this is the "
            "one irreversible path, so it must not be the one that ignores it. "
            "They are skipped and returned in `skipped_locked` rather than "
            "failing the request; unlock the set to delete them.\n\n"
            "**A `confirm_token` is REQUIRED.** Call "
            "`POST /pictures/scrapheap/delete-preview` first - it reports "
            "exactly what each option will destroy and mints the token - then "
            "send that token back here. It is single-use, expires after five "
            "minutes, and is bound to the previewed selection, so this "
            "irreversible endpoint cannot be driven without the destruction "
            "preview having been fetched for exactly these pictures. A missing "
            "token is a 400; an unknown, spent, expired or wrong-selection "
            "token is a 409 and destroys nothing."
        ),
        response_model=ScrapheapDeleteResponse,
        responses={
            400: {"description": "confirm_token missing."},
            409: {
                "description": (
                    "confirm_token is unknown, already spent, expired, or was "
                    "minted for a different selection. Nothing was destroyed."
                )
            },
        },
    )
    def delete_scrapheap_selection(
        request: Request,
        background_tasks: BackgroundTasks,
        payload: dict | None = Body(None),
    ):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        ids = _parse_scrapheap_ids(payload)
        # Server-side intent check, NOT an authorization check (the AuthzGate
        # owns authorization: OWNER_ONLY in authz/registry.py). The type-to-
        # confirm dialog lives entirely in the client, so without this the one
        # irreversible endpoint in the product accepted a bare, bodyless DELETE.
        confirmed, reason = scrapheap_confirmations.redeem(
            payload.get("confirm_token") if isinstance(payload, dict) else None,
            ids,
            library_uuid=request.state.library_lease.library_uuid,
            generation=request.state.library_lease.generation,
        )
        if not confirmed:
            if reason == scrapheap_service.CONFIRM_MISSING:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "confirm_token is required. Call POST "
                        "/pictures/scrapheap/delete-preview and send back the "
                        "confirm_token it returns; nothing was deleted."
                    ),
                )
            raise HTTPException(
                status_code=409,
                detail=(
                    "This delete confirmation is no longer valid (already used, "
                    "expired, or for a different selection). Nothing was "
                    "deleted - re-check what would be destroyed and try again."
                ),
            )
        # Default false: absent body (delete-all) never destroys protected
        # originals - that requires an explicit include_protected=true.
        include_protected = bool(
            payload.get("include_protected", False)
            if isinstance(payload, dict)
            else False
        )

        outcome = scrapheap_service.purge_scrapheap_pictures(
            server.vault,
            list(confirmed.picture_ids),
            include_protected,
            # Files are removed after the response is sent so a large purge never
            # blocks the request; the DB rows + ledger are already committed.
            schedule_file_removal=background_tasks.add_task,
        )
        picture_ids = outcome.purged_ids
        if picture_ids:
            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": list(picture_ids),
                    "origin_client_id": origin_client_id,
                    "change_kind": "removed",
                },
            )

        # Tell the caller which snapshots still hold metadata for the pictures
        # just purged. Snapshot archives are not scrubbed, so the user may want
        # to delete those snapshots if the deletion was for privacy. Discovery
        # reads only the JSON manifests (no snapshot DB is opened).
        snapshots_with_deleted = (
            server.vault.snapshot_service.snapshots_containing(picture_ids)
            if picture_ids
            else []
        )
        return {
            "status": "success",
            "deleted_count": outcome.deleted_count,
            "skipped_count": outcome.skipped_count,
            "skipped_locked": outcome.skipped_locked,
            "skipped_restored": outcome.skipped_restored,
            "include_protected": include_protected,
            "ghosts_kept": outcome.ghosts_kept,
            "ghosts_cascaded": outcome.ghosts_cascaded,
            "snapshots_with_deleted": snapshots_with_deleted,
        }

    @router.delete(
        "/pictures/{id}",
        summary="Move picture to scrapheap",
        description=(
            "Soft-deletes a picture by marking it deleted, making it appear in "
            "scrapheap views. Recorded in the operation log as "
            "`pictures.scrapheap.move` and **undoable**: undo restores the "
            "picture, redo moves it back. (A *permanent* delete - "
            "`DELETE /pictures/scrapheap` - is not recorded and cannot be undone.)"
        ),
        response_model=PictureDeleteResponse,
    )
    def delete_picture(request: Request, id: str):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        # Validate the id shape (owner path returns 400 on a malformed id; the
        # authz gate independently 403s a scoped token that cannot reach it).
        try:
            int(id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid picture id")

        def delete_pic(session, id):
            pic = session.get(Picture, id)
            if not pic:
                return False
            # Soft-deleting a member would silently mutate a frozen set - refuse.
            enforce_pictures_not_locked(session, [pic.id], "delete a locked picture")
            if pic.deleted:
                return True
            pic.deleted = True
            # Start (or restart) the scrapheap retention clock on the
            # False -> True transition only, so re-issuing DELETE on an
            # already-scrapheaped picture cannot silently extend its window.
            pic.deleted_at = datetime.now(timezone.utc)
            session.add(pic)
            # Promote a live member to the leader slot: a soft-deleted picture
            # must not keep stack_position 0, or the whole stack disappears from
            # the grid (no-op when the picture is not stacked).
            normalize_stack_positions(session, pic.stack_id)
            session.flush()
            return True

        # The soft-delete is a recorded, reversible operation: the `deleted`
        # facet carries the flag and the retention stamp, so undo puts the
        # picture back with the purge deadline it had. The snapshot expands to
        # the whole stack INCLUDING its scrapheaped members, because
        # normalize_stack_positions renumbers every member and an unsnapshotted
        # renumber is a change undo could not reverse.
        success, _operation = operation_log_service.run_recorded_metadata_task(
            server.vault,
            delete_pic,
            id,
            op_type=operation_log_service.OP_SCRAPHEAP_MOVE,
            picture_ids=[id],
            expand_stacks=True,
            expand_stacks_include_deleted=True,
            summary=operation_log_service.scrapheap_move_summary,
            **operation_log_service.request_context(request),
        )
        if not success:
            raise HTTPException(status_code=404, detail="Picture not found")
        # Soft-delete removes the card from active grid views. Broadcast a
        # ``removed`` event so other tabs drop the stale card (and never leave a
        # 404-clickable thumbnail behind).
        try:
            removed_id = int(id)
            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": [removed_id],
                    "origin_client_id": origin_client_id,
                    "change_kind": "removed",
                },
            )
        except (TypeError, ValueError):
            logger.warning(
                "delete_picture: could not coerce id=%r to int for WS notify; "
                "skipping the removed broadcast",
                id,
            )
        return JSONResponse(
            content={"status": "success", "message": f"Picture id={id} deleted."}
        )

    @router.delete(
        "/pictures",
        summary="Bulk move pictures to scrapheap",
        description=(
            "Soft-deletes multiple pictures in one request by marking them deleted "
            '(they appear in scrapheap views). Body: {"picture_ids": [int, ...]}. '
            "Single-round-trip replacement for issuing one DELETE /pictures/{id} per "
            "id, which floods the client connection pool on large selections.\n\n"
            "Recorded in the operation log as a single `pictures.scrapheap.move` "
            "operation carrying a `batch_id`, so the whole bulk move is **one** "
            "undo: `POST /operations/undo` or "
            "`POST /operations/batches/{batch_id}/undo` restores every picture it "
            "moved. Pictures skipped for a locked set are not in the recorded "
            "change and are unaffected by the undo."
        ),
        response_model=BulkPictureDeleteResponse,
    )
    def delete_pictures_bulk(request: Request, payload: dict = Body(...)):
        maybe_ids = payload.get("picture_ids") if isinstance(payload, dict) else None
        if not isinstance(maybe_ids, list) or not maybe_ids:
            raise HTTPException(
                status_code=400, detail="picture_ids must be a non-empty list"
            )
        # Cap the id count so one request can't serialise unbounded per-id scope
        # reads + row fetches on the DB queue (mirrors DETECT_MAX_IDS et al.).
        if len(maybe_ids) > BULK_DELETE_MAX_IDS:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"picture_ids exceeds the maximum of {BULK_DELETE_MAX_IDS} "
                    "ids per request"
                ),
            )
        try:
            pic_ids = [json_id(pid) for pid in maybe_ids]
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400, detail="picture_ids must contain valid integers"
            )

        deleted_ids, skipped_locked = scrapheap_pictures(server, request, pic_ids)
        return {
            "status": "success",
            "deleted_count": len(deleted_ids),
            "skipped_locked": skipped_locked,
        }

    @router.post(
        "/pictures/rotate",
        summary="Rotate pictures in place",
        description=(
            "Turns pictures by rewriting **only** their EXIF orientation tag. Not "
            "one pixel byte is re-encoded, so a JPEG takes no generational loss "
            "and a PNG keeps its ComfyUI workflow/prompt chunks. Body: "
            '{"picture_ids": [int, ...], "direction": "cw"|"ccw"|"180"}.\n\n'
            "Three disjoint result buckets that together account for every id "
            "sent: `rotated_picture_ids`, `unsupported_picture_ids` (a "
            "reference-folder original, or a container with no orientation tag "
            "this server can splice - use the `rotate` image plugin, which "
            "produces a rotated *copy*) and `skipped_picture_ids` (no row, "
            "already in the Scrapheap, or the write failed).\n\n"
            "Recorded as a single `pictures.rotate` operation carrying a "
            "`batch_id`, so the whole gesture is **one** undo. Undo is exact: the "
            "log stores the orientation the file had, not the turn that was "
            "applied, so undoing twice is the same as undoing once."
        ),
        response_model=PictureRotateResponse,
    )
    def rotate_pictures(request: Request, payload: dict = Body(...)):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        maybe_ids = payload.get("picture_ids") if isinstance(payload, dict) else None
        if not isinstance(maybe_ids, list) or not maybe_ids:
            raise HTTPException(
                status_code=400, detail="picture_ids must be a non-empty list"
            )
        if len(maybe_ids) > ROTATE_MAX_IDS:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"picture_ids exceeds the maximum of {ROTATE_MAX_IDS} ids "
                    "per request"
                ),
            )
        try:
            pic_ids = [json_id(pid) for pid in maybe_ids]
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400, detail="picture_ids must contain valid integers"
            )
        direction = str((payload or {}).get("direction") or "").strip().lower()
        if direction not in ROTATE_DIRECTIONS:
            raise HTTPException(
                status_code=400,
                detail=f"direction must be one of {list(ROTATE_DIRECTIONS)}",
            )

        image_root = server.vault.image_root
        # Read once, here: the reference-folder list is itself a database read,
        # and the two sessions below run on the database writer.
        try:
            library_roots = server.vault.library_picture_roots()
        except LibraryRootsUnavailable as exc:
            logger.warning(
                "Refusing to rotate: the library's folders could not be listed: %s",
                exc,
            )
            raise HTTPException(
                status_code=503, detail="The library's folders could not be checked."
            ) from exc

        def library_file(stored_path):
            """``Vault.library_picture_path``, against the roots read above."""
            joined = ImageUtils.resolve_picture_path(image_root, stored_path)
            path = os.path.normpath(joined) if joined else None
            if path and not lexically_within(path, library_roots):
                logger.error(
                    "rotate_pictures: refusing %s: it resolves outside the "
                    "library and its reference folders",
                    stored_path,
                )
                return None
            return path

        def prime_orientation(session, ids):
            """Fill the orientation mirror of any target that has none yet.

            ``capture_state_in_session`` reads the mirror, and it runs *before*
            the mutation - so a target still NULL here would record
            ``before_state {"orientation": null}`` and its undo would have
            nothing to write back. Every row predating the column is NULL, and
            ``MissingOrientationFinder`` may not have reached this one yet.

            Its own DB task, ahead of the recorded one, and it writes only where
            the column is NULL. A rotate that lands in between therefore cannot
            be clobbered: it leaves the column non-NULL, so this skips the row.

            The lock check is repeated here, ahead of ``rotate_pics``'s own, so a
            request that is going to be refused with 423 does not first open up
            to ``ROTATE_MAX_IDS`` files on the DB writer thread and write to rows
            the caller is not allowed to touch.
            """
            enforce_pictures_not_locked(session, ids, "rotate")
            for pid in ids:
                pic = session.get(Picture, pid)
                if pic is None or pic.orientation is not None or not pic.file_path:
                    continue
                path = library_file(pic.file_path)
                # A file that is not there reads as 1, and a picture on an
                # unplugged drive would keep that once the drive is back.
                if not path or not os.path.exists(path):
                    continue
                store_first_orientation(session, pic, read_orientation(path))
            session.commit()

        server.vault.db.run_task(prime_orientation, pic_ids)

        def rotate_pics(session, ids, direction):
            # A hard refusal, not a skip: a rotate rewrites the user's original
            # file, and quietly turning some of a frozen selection is worse than
            # turning none of it.
            enforce_pictures_not_locked(session, ids, "rotate")
            rotated: list[int] = []
            unsupported: list[int] = []
            skipped: list[int] = []
            for pid in ids:
                pic = session.get(Picture, pid)
                if pic is None or pic.deleted or not pic.file_path:
                    skipped.append(pid)
                    continue
                # A reference-folder picture is the user's own file, managed
                # outside the library: the mount may be read-only, and the
                # changed mtime reads as a source swap to the next scan.
                if pic.reference_folder_id is not None:
                    unsupported.append(pid)
                    continue
                path = library_file(pic.file_path)
                if not path:
                    # A file problem, not a format one - so `skipped`, beside the
                    # other "there is nothing on disk to turn" cases above. The
                    # two buckets are advice, not bookkeeping: the client answers
                    # `unsupported` with "use Filters > Rotate to make a rotated
                    # copy", which is the wrong thing to tell someone whose file
                    # cannot be located.
                    skipped.append(pid)
                    continue
                if not supports_in_place_rotation(path):
                    unsupported.append(pid)
                    continue
                # Priming found no file, so the recorded state holds no
                # orientation for an undo to write back.
                if pic.orientation is None:
                    skipped.append(pid)
                    continue
                # Read INSIDE the DB task, never in the handler: two concurrent
                # rotates reading in their handlers would both see 1, both write
                # 6, and one turn would be silently lost.
                try:
                    target = rotate_orientation(read_orientation(path), direction)
                    turned = operation_log_service.apply_orientation(
                        session, pid, target, image_root=image_root
                    )
                except (OSError, ValueError) as exc:
                    logger.warning(
                        "rotate_pictures: could not turn picture_id=%s path=%s "
                        "%s (%s); it is reported as skipped and its file is "
                        "unchanged",
                        pid,
                        path,
                        direction,
                        exc,
                    )
                    skipped.append(pid)
                    continue
                (rotated if turned else skipped).append(pid)
            session.flush()
            return rotated, unsupported, skipped

        # Always batched, so one Undo reverses the whole gesture: the caller's
        # gesture id when it sent one, a server-minted ``srv-…`` otherwise.
        context = operation_log_service.request_context(
            request, fallback_batch_id=operation_log_service.new_batch_id()
        )
        (rotated_ids, unsupported_ids, skipped_ids), _ = (
            operation_log_service.run_recorded_metadata_task(
                server.vault,
                rotate_pics,
                pic_ids,
                direction,
                op_type=operation_log_service.OP_PICTURES_ROTATE,
                picture_ids=pic_ids,
                summary=_rotate_summary(direction),
                **context,
            )
        )
        if rotated_ids:
            # The card keeps its place and its id; its bitmap and its aspect
            # ratio changed. ``updated`` is the kind for that.
            #
            # ``pixels`` names WHICH facet changed, exactly as the undo of this
            # operation already does (``operation_log_service._emit``). Without
            # it the event is a bare ``updated``, so a receiving client re-reads
            # metadata it already has and goes on painting the pre-rotate
            # bitmap - the thumbnail URL comes from the batch-thumbnail
            # endpoint, not from ``GET /pictures/{id}/metadata``. Naming the
            # field is what tells the client a metadata refresh is not enough.
            #
            # This was the one producer of a byte rewrite that did not name it;
            # the restore above, ``ThumbnailGenerationTask`` and the layout move
            # (route and task) all did.
            #
            # ``orientation`` says it was a TURN, which ``pixels`` alone does
            # not: the thumbnail task and the layout move rewrite bytes without
            # turning anything, and only a turn invalidates what is drawn in the
            # file's own coordinate space (the face and object boxes, the text)
            # or moves the ``?v=o<n>`` the lightbox builds its <img> from.
            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": rotated_ids,
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                    "fields": ["orientation", "pixels"],
                },
            )
        return {
            "status": "success",
            "rotated_picture_ids": rotated_ids,
            "unsupported_picture_ids": unsupported_ids,
            "skipped_picture_ids": skipped_ids,
            "batch_id": context.get("batch_id") if rotated_ids else None,
        }
