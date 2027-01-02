from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Body, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlmodel import Session, delete, select, update

from pixlstash.db_models import (
    Picture,
    Tag,
    TAG_SENTINEL_LIKE_PATTERN,
    TAG_SENTINEL_ESCAPE_CHAR,
    TAG_SOURCE_HUMAN,
    is_tag_sentinel,
)
from pixlstash.event_types import EventType
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.service.caption_utils import (
    serialize_tag_objects,
    sync_picture_sidecar,
)
from pixlstash.utils.service.label_ledger import (
    NEG,
    POS,
    record_human_label_if_relevant,
)
from pixlstash.utils.service.smart_score_invalidation import (
    invalidate_on_anomaly_change,
)
from pixlstash.utils.service.tag_prediction_utils import (
    recompute_anomaly_tag_uncertainty,
)
from pixlstash.utils.service.filter_helpers import fetch_scope_allowed_picture_ids
from pixlstash.utils.service.scope_table import scope_id_subquery
from pixlstash.services import operation_log_service
from pixlstash.services.set_lock_service import enforce_pictures_not_locked
from pixlstash.services.bulk_tag_remove_service import (
    add_tag_in_session,
    pictures_carrying,
    pictures_lacking,
    remove_tag_in_session,
    summarise_tags,
)
from pixlstash.services.impossible_tag_clear_service import (
    VALID_FILTERS,
    clear_impossible_tags,
    restore_cleared_tags,
)
from pixlstash.services.tag_group_defaults import normalise_tag
from pixlstash.services.tag_group_service import tag_picture_counts

logger = get_logger(__name__)


class TagItemResponse(BaseModel):
    """A single tag attached to a picture."""

    model_config = ConfigDict(extra="allow")

    id: Optional[int] = None
    tag: str


class PictureTagsResponse(BaseModel):
    """Result of mutating a picture's tags (add/remove/clear)."""

    model_config = ConfigDict(extra="allow")

    status: str
    tags: list[TagItemResponse] = []


class ListPictureTagsResponse(BaseModel):
    """Result of listing a single picture's tags."""

    model_config = ConfigDict(extra="allow")

    id: Optional[int] = None
    tags: list[TagItemResponse] = []


class TagCountResponse(BaseModel):
    """A unique tag value with its usage count."""

    model_config = ConfigDict(extra="allow")

    tag: str
    count: int


class BulkPictureTagsResponse(BaseModel):
    """Tags for a single picture in a bulk-fetch response."""

    model_config = ConfigDict(extra="allow")

    id: int
    tags: list[TagItemResponse] = []


class ClearedTagPair(BaseModel):
    """One removed ``(picture, tag)``, returned for the undo and echoed back to restore."""

    picture_id: int = Field(..., description="Picture the tag was removed from.")
    tag: str = Field(..., description="The removed tag value.")
    source: Optional[Literal["model", "human"]] = Field(
        None,
        description=(
            "Who added the removed tag (the tagger or a person). Restore puts it "
            "back with the same source; omitted means unknown."
        ),
    )


class ClearImpossibleTagsRequest(BaseModel):
    """Bulk-clear request: the selected pictures and the active grid filters to apply."""

    picture_ids: list[int] = Field(
        ..., description="Selected picture ids to clear wrong tags from."
    )
    filters: list[str] = Field(
        ...,
        description='Active Impossible-tags filter kinds: "no_face", "no_humans", and/or "object".',
    )


class ClearImpossibleTagsResponse(BaseModel):
    """Result of a bulk clear: how many tags were removed, and which (for undo)."""

    status: str
    count: int = Field(..., description="Number of (picture, tag) removals.")
    removed: list[ClearedTagPair] = Field(
        default=[], description="The removed pairs, to pass back to /restore for undo."
    )
    skipped_locked: list[int] = Field(
        default=[],
        description=(
            "Picture ids skipped because a locked set freezes their labels; "
            "unlock the set to clear them."
        ),
    )


class BulkRemoveTagRequest(BaseModel):
    """Remove one tag from every selected picture that carries it."""

    picture_ids: list[int] = Field(..., description="The selected picture ids.")
    tag: str = Field(..., min_length=1, description="The exact tag to remove.")


class BulkRemoveTagResponse(BaseModel):
    """Result of a bulk remove."""

    status: str
    count: int = Field(..., description="Pictures that lost the tag.")
    picture_ids: list[int] = Field(
        default=[], description="The pictures that lost the tag."
    )
    skipped_locked: list[int] = Field(
        default=[],
        description=(
            "Picture ids that carry the tag but sit in a locked set; "
            "unlock the set to remove it from them."
        ),
    )


class BulkAddTagRequest(BaseModel):
    """Add one tag to every selected picture that lacks it."""

    picture_ids: list[int] = Field(..., description="The selected picture ids.")
    tag: str = Field(
        ...,
        min_length=1,
        description="The tag to add. It is stored in the normal form of normalise_tag.",
    )

    @field_validator("tag")
    @classmethod
    def _normal_form(cls, value: str) -> str:
        # The handler refuses a sentinel by its raw spelling, so pass it through.
        if is_tag_sentinel(value):
            return value
        tag = normalise_tag(value)
        if not tag:
            raise ValueError("Tag is required")
        return tag


class BulkAddTagResponse(BaseModel):
    """Result of a bulk add."""

    status: str
    count: int = Field(..., description="Pictures that gained the tag.")
    picture_ids: list[int] = Field(
        default=[], description="The pictures that gained the tag."
    )
    skipped_locked: list[int] = Field(
        default=[],
        description=(
            "Picture ids that lack the tag but sit in a locked set; "
            "unlock the set to add it to them."
        ),
    )


class TagSummaryRequest(BaseModel):
    """The pictures to count tags over."""

    picture_ids: list[int] = []


class TagSummaryItem(BaseModel):
    """One tag and how many of the pictures carry it."""

    tag: str
    count: int
    locked: int = Field(0, description="How many of those a locked set freezes.")
    any_spelling: int = Field(
        ...,
        description=(
            "How many of the pictures carry this tag in any spelling that "
            "normalises to the same tag. A picture with two spellings counts once."
        ),
    )
    any_spelling_locked: int = Field(
        0, description="How many of the any_spelling pictures a locked set freezes."
    )


class TagSummaryResponse(BaseModel):
    """Tag counts over a selection of any size."""

    total: int = Field(..., description="Picture ids counted, after the scope filter.")
    tags: list[TagSummaryItem] = []


class RestoreClearedTagsRequest(BaseModel):
    """Undo request: re-add the pairs a previous clear removed."""

    pairs: list[ClearedTagPair] = Field(
        ..., description="The (picture, tag) pairs to re-add."
    )


class RestoreClearedTagsResponse(BaseModel):
    """Result of an undo."""

    status: str
    restored: int = Field(..., description="Number of pairs re-added.")
    skipped_locked: list[int] = Field(
        default=[],
        description=(
            "Picture ids skipped because a locked set freezes their labels; "
            "unlock the set to restore them."
        ),
    )


def _sync_sidecar(server, pic_id: int, edited_tags: list[str]) -> list[dict]:
    return sync_picture_sidecar(server, pic_id, edited_tags=edited_tags)


def _same_tag(stored: str, tag: str) -> bool:
    """Whether a stored tag is the normalised ``tag``, in any older spelling."""
    return not is_tag_sentinel(stored) and normalise_tag(stored) == tag


def _sync_sidecars(server, picture_ids: list[int], tag: str) -> None:
    """Write the sidecar of each picture a bulk add or remove changed; log, never raise."""
    for pid in picture_ids:
        try:
            _sync_sidecar(server, pid, [tag])
        except Exception as exc:
            logger.error(
                "Sidecar sync after a bulk change of '%s' failed for picture %s: %s",
                tag,
                pid,
                exc,
            )


def create_router(server) -> APIRouter:
    router = APIRouter()

    @router.post(
        "/pictures/{id}/tags",
        summary="Add tag to picture",
        description="Adds a tag to a picture and removes empty-tag sentinel when appropriate.",
        response_model=PictureTagsResponse,
    )
    def add_tag_to_picture(request: Request, id: str, payload: dict = Body(...)):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        try:
            try:
                pic_id = int(id)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="Invalid picture id")
            # A typed tag is stored in the form every other tag has, so two
            # tags that read the same are one tag (see normalise_tag).
            tag = normalise_tag(payload.get("tag"))
            if not tag:
                raise HTTPException(status_code=400, detail="Tag is required")

            pic_list = server.vault.db.run_task(
                lambda session: Picture.find(
                    session,
                    id=pic_id,
                    select_fields=["tags"],
                    include_deleted=True,
                    include_unimported=True,
                )
            )
            if not pic_list:
                raise HTTPException(status_code=404, detail="Picture not found")
            pic = pic_list[0]

            existing = next((t for t in pic.tags if _same_tag(t.tag, tag)), None)
            if existing is None:

                def update_picture(session, pic_id, tag):
                    # A picture frozen by a locked set has read-only label data.
                    enforce_pictures_not_locked(
                        session, [pic_id], "add a tag to a locked picture"
                    )
                    pic = Picture.find(
                        session,
                        id=pic_id,
                        select_fields=["tags"],
                        include_deleted=True,
                        include_unimported=True,
                    )[0]
                    sentinel = next(
                        (t for t in pic.tags if is_tag_sentinel(t.tag)),
                        None,
                    )
                    # Adding a penalised tag records a human POS, which the smart
                    # score's anomaly penalty reads - drop the cached score if so.
                    with invalidate_on_anomaly_change(
                        session,
                        [pic_id],
                        context="add tag to picture",
                        registry=server.vault.interactive_rescore_registry,
                        origin_client_id=origin_client_id,
                    ):
                        if sentinel is not None:
                            session.delete(sentinel)
                        if not any(_same_tag(t.tag, tag) for t in pic.tags):
                            pic.tags.append(
                                Tag(tag=tag, picture_id=pic_id, source=TAG_SOURCE_HUMAN)
                            )
                        session.add(pic)
                        # Manually applying an anomaly tag is a human POS decision.
                        record_human_label_if_relevant(session, pic_id, tag, POS)
                        session.flush()
                        recompute_anomaly_tag_uncertainty(session, pic_id)
                    session.flush()
                    session.refresh(pic)
                    return pic

                # Recorded in the operation log so Ctrl+Z can revert it: the
                # before/after tag state of this picture is captured inside the
                # same DB task as the write (see operation_log_service).
                operation_log_service.run_recorded_metadata_task(
                    server.vault,
                    update_picture,
                    pic.id,
                    tag,
                    op_type="pictures.tags.add",
                    picture_ids=[pic_id],
                    summary=f"Added tag '{tag}'",
                    **operation_log_service.request_context(request),
                )
                server.vault.notify(
                    EventType.CHANGED_TAGS,
                    {
                        "picture_ids": [pic_id],
                        "origin_client_id": origin_client_id,
                        "change_kind": "updated",
                    },
                )

            fresh_tags = _sync_sidecar(server, pic_id, [tag])

            return {"status": "success", "tags": fresh_tags}
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to add tag: {e}")
            raise HTTPException(status_code=500, detail="Failed to add tag")

    @router.get(
        "/pictures/{id}/tags",
        summary="List picture tags",
        description="Returns all tags currently attached to a picture.",
        response_model=ListPictureTagsResponse,
    )
    def list_picture_tags(request: Request, id: str):
        try:
            try:
                pic_id = int(id)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="Invalid picture id")
            pic_list = server.vault.db.run_immediate_read_task(
                lambda session: Picture.find(
                    session,
                    id=pic_id,
                    select_fields=["tags"],
                    include_deleted=True,
                    include_unimported=True,
                )
            )
            if not pic_list:
                raise HTTPException(status_code=404, detail="Picture not found")
            pic = pic_list[0]
            return {
                "id": getattr(pic, "id", None),
                "tags": serialize_tag_objects(pic.tags),
            }
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Failed to list tags for picture %s: %s", id, exc)
            raise HTTPException(
                status_code=500, detail="Failed to list tags for picture"
            )

    @router.delete(
        "/pictures/{id}/tags/{tag_id}",
        summary="Remove picture tag",
        description="Removes one tag from a picture by numeric tag id and restores empty-tag sentinel when needed.",
        response_model=PictureTagsResponse,
    )
    def remove_tag_from_picture(request: Request, id: str, tag_id: str):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        try:
            try:
                pic_id = int(id)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="Invalid picture id")
            if not tag_id.isdigit():
                raise HTTPException(status_code=400, detail="tag_id must be numeric")
            tag_id_int = int(tag_id)

            def update_picture(session, pic_id, tag_id_value):
                # A picture frozen by a locked set has read-only label data.
                enforce_pictures_not_locked(
                    session, [pic_id], "remove a tag from a locked picture"
                )
                pic = Picture.find(
                    session,
                    id=pic_id,
                    select_fields=["tags"],
                    include_deleted=True,
                    include_unimported=True,
                )[0]
                target = session.exec(
                    select(Tag).where(
                        Tag.picture_id == pic_id,
                        Tag.id == tag_id_value,
                    )
                ).first()
                if target is None:
                    raise HTTPException(
                        status_code=404, detail="Tag not found on picture"
                    )
                # Removing a penalised tag records a human NEG, which the smart
                # score's anomaly penalty reads - drop the cached score if so.
                with invalidate_on_anomaly_change(
                    session,
                    [pic_id],
                    context="remove tag from picture",
                    registry=server.vault.interactive_rescore_registry,
                    origin_client_id=origin_client_id,
                ):
                    # Manually removing an anomaly tag is a human NEG decision - record it
                    # before the delete so the reviewed negative survives the lost Tag row.
                    record_human_label_if_relevant(session, pic_id, target.tag, NEG)
                    removed = target.tag
                    session.delete(target)
                    session.flush()
                    recompute_anomaly_tag_uncertainty(session, pic_id)
                session.flush()
                session.refresh(pic)
                return removed

            removed, _ = operation_log_service.run_recorded_metadata_task(
                server.vault,
                update_picture,
                pic_id,
                tag_id_int,
                op_type="pictures.tags.remove",
                picture_ids=[pic_id],
                summary="Removed a tag",
                **operation_log_service.request_context(request),
            )
            server.vault.notify(
                EventType.CHANGED_TAGS,
                {
                    "picture_ids": [pic_id],
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )

            fresh_tags = _sync_sidecar(server, pic_id, [removed])

            return {"status": "success", "tags": fresh_tags}
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to remove tag: {e}")
            raise HTTPException(status_code=500, detail="Failed to remove tag")

    @router.post(
        "/pictures/{id}/tags/remove_all",
        summary="Remove tag everywhere on picture",
        description="Removes a tag value from the picture and its face/hand associations for that picture.",
        response_model=PictureTagsResponse,
    )
    def remove_tag_from_picture_everywhere(
        request: Request, id: str, payload: dict = Body(...)
    ):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        try:
            pic_id = int(id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid picture id")
        tag_value = (payload or {}).get("tag")
        if not tag_value:
            raise HTTPException(status_code=400, detail="Tag is required")

        def update_picture(session: Session, pic_id: str, tag_value: str):
            # A picture frozen by a locked set has read-only label data.
            enforce_pictures_not_locked(
                session, [pic_id], "remove a tag from a locked picture"
            )
            pic_list = Picture.find(
                session,
                id=pic_id,
                select_fields=["tags"],
                include_deleted=True,
                include_unimported=True,
            )
            if not pic_list:
                raise HTTPException(status_code=404, detail="Picture not found")
            pic = pic_list[0]
            tag_ids = [
                t.id for t in pic.tags if t.tag == tag_value and t.id is not None
            ]
            # Removing a penalised tag everywhere records a human NEG, which the
            # smart score's anomaly penalty reads - drop the cached score if so.
            with invalidate_on_anomaly_change(
                session,
                [pic_id],
                context="remove tag everywhere",
                registry=server.vault.interactive_rescore_registry,
                origin_client_id=origin_client_id,
            ):
                if tag_ids:
                    # Explicit single-tag removal is a human NEG decision; record it.
                    record_human_label_if_relevant(session, pic_id, tag_value, NEG)
                    session.exec(delete(Tag).where(Tag.id.in_(tag_ids)))
                    # The flush hook does not see a Core delete.
                    session.exec(
                        update(Picture)
                        .where(Picture.id == pic_id)
                        .values(metadata_hash=None)
                    )
                session.flush()
                recompute_anomaly_tag_uncertainty(session, pic_id)
            session.flush()
            session.refresh(pic)
            return pic

        operation_log_service.run_recorded_metadata_task(
            server.vault,
            update_picture,
            pic_id,
            tag_value,
            op_type="pictures.tags.remove_all",
            picture_ids=[pic_id],
            summary=f"Removed tag '{tag_value}' from the picture",
            **operation_log_service.request_context(request),
        )
        server.vault.notify(
            EventType.CHANGED_TAGS,
            {
                "picture_ids": [pic_id],
                "origin_client_id": origin_client_id,
                "change_kind": "updated",
            },
        )
        fresh_tags = _sync_sidecar(server, pic_id, [tag_value])
        return {"status": "success", "tags": fresh_tags}

    @router.post(
        "/pictures/tags/bulk_remove",
        summary="Remove a tag from many pictures",
        description=(
            "Removes one tag from every listed picture that carries it and records "
            "a human NEG for each, so a re-tag does not bring it back. One undo "
            "step. Pictures in a locked set are skipped and listed. No cap on "
            "the number of ids."
        ),
        response_model=BulkRemoveTagResponse,
    )
    def bulk_remove_tag(
        request: Request,
        payload: BulkRemoveTagRequest,
        background_tasks: BackgroundTasks,
    ):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        tag = payload.tag
        # The pending-retag sentinel is bookkeeping, not a tag: removing it in
        # bulk would drop pictures off the retag queue and record NEGs for it.
        if is_tag_sentinel(tag):
            raise HTTPException(status_code=400, detail="Not a removable tag")
        picture_ids = sorted({int(p) for p in payload.picture_ids})
        if not picture_ids:
            return {"status": "success", "count": 0}

        def summary(_before: dict, after: dict) -> Optional[str]:
            n = len(after)
            if not n:
                return None
            return f"Removed tag '{tag}' from {n} picture{'' if n == 1 else 's'}"

        def remove(session: Session):
            return remove_tag_in_session(
                session,
                picture_ids,
                tag,
                registry=server.vault.interactive_rescore_registry,
                origin_client_id=origin_client_id,
            )

        try:
            (touched, skipped_locked), _ = (
                operation_log_service.run_recorded_metadata_task(
                    server.vault,
                    remove,
                    op_type="pictures.tags.bulk_remove",
                    # Snapshot only the pictures that carry the tag: on a large
                    # selection the rest would be captured twice for nothing.
                    picture_ids=[],
                    resolve_picture_ids=lambda session: pictures_carrying(
                        session, picture_ids, tag
                    ),
                    summary=summary,
                    **operation_log_service.request_context(request),
                )
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception(
                "Failed to remove tag '%s' from %d pictures: %s",
                tag,
                len(picture_ids),
                exc,
            )
            raise HTTPException(status_code=500, detail="Failed to remove tag")
        if touched:
            server.vault.notify(
                EventType.CHANGED_TAGS,
                {
                    "picture_ids": touched,
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )
            # One writer task per picture: after the response, so a large
            # removal does not outlast the client's timeout after it committed.
            background_tasks.add_task(_sync_sidecars, server, touched, tag)
        return {
            "status": "success",
            "count": len(touched),
            "picture_ids": touched,
            "skipped_locked": skipped_locked,
        }

    @router.post(
        "/pictures/tags/bulk_add",
        summary="Add a tag to many pictures",
        description=(
            "Adds one tag to every listed picture that lacks it, as the "
            "single-picture add does: the pending-retag sentinel goes, and a "
            "human POS is recorded where the tag is in the tagger's label space. "
            "One undo step. Pictures in a locked set are skipped and listed. No "
            "cap on the number of ids."
        ),
        response_model=BulkAddTagResponse,
    )
    def bulk_add_tag(
        request: Request,
        payload: BulkAddTagRequest,
        background_tasks: BackgroundTasks,
    ):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        tag = payload.tag
        # The pending-retag sentinel is bookkeeping, not a tag: adding it in
        # bulk would queue every listed picture for a retag.
        if is_tag_sentinel(tag):
            raise HTTPException(status_code=400, detail="Not an addable tag")
        picture_ids = sorted({int(p) for p in payload.picture_ids})
        if not picture_ids:
            return {"status": "success", "count": 0}

        def summary(_before: dict, after: dict) -> Optional[str]:
            n = len(after)
            if not n:
                return None
            return f"Added tag '{tag}' to {n} picture{'' if n == 1 else 's'}"

        def add(session: Session):
            return add_tag_in_session(
                session,
                picture_ids,
                tag,
                registry=server.vault.interactive_rescore_registry,
                origin_client_id=origin_client_id,
            )

        try:
            (touched, skipped_locked), _ = (
                operation_log_service.run_recorded_metadata_task(
                    server.vault,
                    add,
                    op_type="pictures.tags.bulk_add",
                    # Snapshot only the pictures that lack the tag, which are
                    # the only ones the add can change.
                    picture_ids=[],
                    resolve_picture_ids=lambda session: pictures_lacking(
                        session, picture_ids, tag
                    ),
                    summary=summary,
                    **operation_log_service.request_context(request),
                )
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception(
                "Failed to add tag '%s' to %d pictures: %s",
                tag,
                len(picture_ids),
                exc,
            )
            raise HTTPException(status_code=500, detail="Failed to add tag")
        if touched:
            server.vault.notify(
                EventType.CHANGED_TAGS,
                {
                    "picture_ids": touched,
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )
            background_tasks.add_task(_sync_sidecars, server, touched, tag)
        return {
            "status": "success",
            "count": len(touched),
            "picture_ids": touched,
            "skipped_locked": skipped_locked,
        }

    @router.post(
        "/pictures/tags/summary",
        summary="Count tags over many pictures",
        description=(
            "For each tag, how many of the listed pictures carry it, and how many "
            "of those a locked set freezes. No cap on the number of ids."
        ),
        response_model=TagSummaryResponse,
    )
    def tag_summary(request: Request, payload: TagSummaryRequest):
        ids = list({int(p) for p in payload.picture_ids})
        # Scope guard (BOLA): a READ-scoped share token counts only pictures in
        # its grant. None == owner / unscoped == no filter. Mirrors bulk_fetch.
        scope_allowed = fetch_scope_allowed_picture_ids(server, request)
        if scope_allowed is not None:
            ids = [pid for pid in ids if pid in scope_allowed]
        if not ids:
            return {"total": 0, "tags": []}
        try:
            tags = server.vault.db.run_immediate_read_task(summarise_tags, ids)
        except Exception as exc:
            logger.exception(
                "Failed to summarise tags over %d pictures: %s", len(ids), exc
            )
            raise HTTPException(status_code=500, detail="Failed to summarise tags")
        return {"total": len(ids), "tags": tags}

    @router.delete(
        "/pictures/{id}/tags",
        summary="Clear all tags on picture",
        description="Removes all tags from a picture in a single operation and restores the empty-tag sentinel.",
        response_model=PictureTagsResponse,
    )
    def clear_all_tags_on_picture(request: Request, id: str):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        try:
            pic_id = int(id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid picture id")

        def do_clear(session: Session, pic_id: int):
            # A picture frozen by a locked set has read-only label data.
            enforce_pictures_not_locked(
                session, [pic_id], "clear tags on a locked picture"
            )
            pic_list = Picture.find(
                session,
                id=pic_id,
                select_fields=["tags"],
                include_deleted=True,
                include_unimported=True,
            )
            if not pic_list:
                raise HTTPException(status_code=404, detail="Picture not found")
            pic = pic_list[0]
            cleared = [t.tag for t in pic.tags]
            # Clearing tags leaves the prediction ledger intact, but an applied Tag row
            # is itself an input to the anomaly penalty (a model prediction is only
            # charged when the defect is visible in the tag list), so dropping an anomaly
            # tag here does move the scorer's inputs. The guard still no-ops for a picture
            # that carried no anomaly tag.
            with invalidate_on_anomaly_change(
                session,
                [pic_id],
                context="clear all tags on picture",
                registry=server.vault.interactive_rescore_registry,
                origin_client_id=origin_client_id,
            ):
                session.exec(delete(Tag).where(Tag.picture_id == pic_id))
                # The flush hook does not see a Core delete.
                session.exec(
                    update(Picture)
                    .where(Picture.id == pic_id)
                    .values(metadata_hash=None)
                )
                session.flush()
                recompute_anomaly_tag_uncertainty(session, pic_id)
            session.flush()
            session.refresh(pic)
            return cleared

        cleared, _ = operation_log_service.run_recorded_metadata_task(
            server.vault,
            do_clear,
            pic_id,
            op_type="pictures.tags.clear",
            picture_ids=[pic_id],
            summary="Cleared all tags on the picture",
            **operation_log_service.request_context(request),
        )
        server.vault.notify(
            EventType.CHANGED_TAGS,
            {
                "picture_ids": [pic_id],
                "origin_client_id": origin_client_id,
                "change_kind": "updated",
            },
        )
        fresh_tags = _sync_sidecar(server, pic_id, cleared)
        return {"status": "success", "tags": fresh_tags}

    @router.post(
        "/pictures/impossible-tags/clear",
        summary="Bulk-clear impossible tags",
        description=(
            "Remove the wrong tags surfaced by the live Impossible-tags grid filters "
            "from the selected pictures, recording a human NEG per removed tag so the "
            "cleanup is durable training signal. Owner-only; returns the removed "
            "(picture, tag) pairs for an undo."
        ),
        response_model=ClearImpossibleTagsResponse,
    )
    def clear_impossible_tags_endpoint(
        request: Request, payload: ClearImpossibleTagsRequest
    ):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        filters = [f for f in payload.filters if f in VALID_FILTERS]
        if not filters:
            raise HTTPException(
                status_code=400,
                detail=f"filters must be a non-empty subset of {list(VALID_FILTERS)}",
            )
        picture_ids = [int(p) for p in payload.picture_ids]
        # Defense in depth: a scoped token cannot reach this POST (owner-only by the
        # middleware gate), but if a scoped picture set is ever active, never act on a
        # picture outside it.
        allowed = fetch_scope_allowed_picture_ids(server, request)
        if allowed is not None:
            picture_ids = [p for p in picture_ids if p in allowed]
        if not picture_ids:
            return {"status": "success", "count": 0, "removed": []}

        result = clear_impossible_tags(server.vault, picture_ids, filters)
        touched = sorted({r["picture_id"] for r in result["removed"]})
        if touched:
            server.vault.notify(
                EventType.CHANGED_TAGS,
                {
                    "picture_ids": touched,
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )
            for pid in touched:
                _sync_sidecar(
                    server,
                    pid,
                    [r["tag"] for r in result["removed"] if r["picture_id"] == pid],
                )
        return {"status": "success", **result}

    @router.post(
        "/pictures/impossible-tags/restore",
        summary="Undo a bulk impossible-tags clear",
        description=(
            "Re-add tags removed by a previous /clear and reset their human-label "
            "ledger entries. Owner-only."
        ),
        response_model=RestoreClearedTagsResponse,
    )
    def restore_impossible_tags_endpoint(
        request: Request, payload: RestoreClearedTagsRequest
    ):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        pairs = [(int(p.picture_id), p.tag, p.source) for p in payload.pairs]
        allowed = fetch_scope_allowed_picture_ids(server, request)
        if allowed is not None:
            pairs = [row for row in pairs if row[0] in allowed]
        if not pairs:
            return {"status": "success", "restored": 0}

        result = restore_cleared_tags(server.vault, pairs)
        touched = result.get("picture_ids") or []
        if touched:
            server.vault.notify(
                EventType.CHANGED_TAGS,
                {
                    "picture_ids": touched,
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )
            for pid in touched:
                _sync_sidecar(server, pid, [t for p, t, _s in pairs if p == pid])
        return {"status": "success", "restored": result["restored"]}

    @router.get(
        "/tags",
        summary="List all tags",
        description="Returns all unique tag values with their usage count, sorted by count descending then alphabetically.",
        response_model=list[TagCountResponse],
    )
    def list_all_tags(request: Request):
        try:
            # Scope guard (BOLA): a READ-scoped share token may only see the tag
            # vocabulary (and counts) drawn from pictures within its granted
            # resource. None == owner / unscoped == no filter (full list). An
            # empty set means the scope matched nothing, so return nothing
            # rather than the full list. Mirrors bulk_fetch_tags below.
            scope_allowed = fetch_scope_allowed_picture_ids(server, request)
            if scope_allowed is not None and not scope_allowed:
                return []
            allowed_ids = list(scope_allowed) if scope_allowed is not None else None

            def fetch(session: Session):
                scope = None
                if allowed_ids is not None:
                    scope = scope_id_subquery(
                        session, allowed_ids, name="_pixlstash_tag_list_scope_ids"
                    )
                counts = tag_picture_counts(pictures=scope)
                rows = session.exec(
                    select(counts.c.tag, counts.c.pictures).order_by(
                        counts.c.pictures.desc(), counts.c.tag
                    )
                ).all()
                return [{"tag": tag, "count": count} for tag, count in rows if tag]

            return server.vault.db.run_immediate_read_task(fetch)
        except Exception as exc:
            logger.error("Failed to list all tags: %s", exc)
            raise HTTPException(status_code=500, detail="Failed to list tags")

    class BulkFetchTagsRequest(BaseModel):
        picture_ids: list[int] = []

    @router.post(
        "/pictures/tags/bulk_fetch",
        summary="Fetch tags for multiple pictures",
        description="Returns tags for each requested picture id. At most 200 ids accepted per call.",
        response_model=list[BulkPictureTagsResponse],
    )
    def bulk_fetch_tags(request: Request, payload: BulkFetchTagsRequest):
        try:
            ids = payload.picture_ids[:200]
            if not ids:
                return []

            # Scope guard (BOLA): a READ-scoped share token may only read tags
            # for pictures within its granted resource.  None == owner /
            # unscoped == no filter.
            scope_allowed = fetch_scope_allowed_picture_ids(server, request)
            if scope_allowed is not None:
                ids = [pic_id for pic_id in ids if pic_id in scope_allowed]
                if not ids:
                    return []

            def fetch(session: Session, ids: list):
                rows = session.exec(
                    select(Tag.picture_id, Tag.id, Tag.tag).where(
                        Tag.picture_id.in_(ids),
                        Tag.tag.is_not(None),
                        ~Tag.tag.like(
                            TAG_SENTINEL_LIKE_PATTERN, escape=TAG_SENTINEL_ESCAPE_CHAR
                        ),
                    )
                ).all()
                by_pic: dict = {i: [] for i in ids}
                for pic_id, tag_id, tag_val in rows:
                    if tag_val and pic_id in by_pic:
                        by_pic[pic_id].append({"id": tag_id, "tag": tag_val})
                return [
                    {
                        "id": pic_id,
                        "tags": by_pic[pic_id],
                    }
                    for pic_id in ids
                ]

            return server.vault.db.run_immediate_read_task(fetch, ids)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Failed to bulk fetch tags: %s", exc)
            raise HTTPException(status_code=500, detail="Failed to bulk fetch tags")

    return router
