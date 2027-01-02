"""HTTP routes for snapshot creation, listing, deletion, and restore."""

from typing import Any, List, Optional

from fastapi import APIRouter, BackgroundTasks, Body, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from pixlstash.pixl_logging import get_logger
from pixlstash.services.restore import (
    MissingDependenciesError,
    RestoreInProgressError,
    ReusedIdError,
    SafetySnapshotFailedError,
    failure_detail,
)
from pixlstash.utils.service.caption_utils import (
    sync_library_sidecars,
    sync_picture_sidecars,
)

logger = get_logger(__name__)

# Maximum number of resources returned in preview responses.
_PREVIEW_RESOURCE_LIMIT = 200

# Maximum picture IDs accepted by POST /snapshots/{id}/hash-compare.
# The context menu fans out N pictures × ~5 recent snapshots; without a cap a
# 10k-image selection floods the writer queue with metadata-hash backfills.
_HASH_COMPARE_PICTURE_LIMIT = 1000

# ----------------------------------------------------------------------
# Response models (declared so Scalar renders real 200 bodies, not null)
# ----------------------------------------------------------------------


class SnapshotResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    kind: Optional[str] = None
    label: Optional[str] = None
    created_at: Optional[str] = None
    byte_size: Optional[int] = None
    picture_count: Optional[int] = None
    picture_set_count: Optional[int] = None
    project_count: Optional[int] = None
    character_count: Optional[int] = None
    schema_version: Optional[str] = None
    is_compatible: Optional[bool] = None


class SnapshotsStatusResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    active_job: Optional[Any] = None


class RestorePreviewSnapshot(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: Optional[int] = None
    kind: Optional[str] = None
    label: Optional[str] = None
    created_at: Optional[str] = None
    is_compatible: Optional[bool] = None


class RestorePreviewResource(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: Optional[str] = None
    id: Optional[int] = None
    exists_in_live: Optional[bool] = None
    exists_in_snapshot: Optional[bool] = None
    file_on_disk: Optional[bool] = None
    changed_fields: Optional[Any] = None
    dependent_counts: Optional[Any] = None


class RestorePreviewResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    snapshot: Optional[RestorePreviewSnapshot] = None
    resources: Optional[List[RestorePreviewResource]] = None
    summary: Optional[Any] = None
    warnings: Optional[Any] = None


class RestoreReportResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    snapshot_id: Optional[int] = None
    resource_type: Optional[str] = None
    resource_id: Optional[int] = None
    missing_files_count: Optional[int] = None
    permanently_deleted_count: Optional[int] = None
    upserted_count: Optional[int] = None
    errors: Optional[Any] = None
    dry_run: Optional[bool] = None


class HashCompareResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    identical_ids: Optional[List[int]] = None
    changed_ids: Optional[List[int]] = None


def _serialize_snapshot(cp, manifest: dict, live_schema: str) -> dict:
    """Serialize a Snapshot row, enriched with manifest counts and compat flag.

    Args:
        cp: Snapshot ORM row.
        manifest: Sidecar manifest dict (may be empty for old snapshots).
        live_schema: Current live-DB alembic schema version.

    Returns:
        JSON-serialisable dict.
    """
    is_compatible = True
    if cp.schema_version and live_schema:
        # Downgrade (snapshot is newer than live) is not supported.
        is_compatible = cp.schema_version <= live_schema
    return {
        "id": cp.id,
        "kind": cp.kind,
        "label": cp.label,
        "created_at": cp.created_at.isoformat(),
        "byte_size": cp.byte_size,
        "picture_count": cp.picture_count,
        "picture_set_count": manifest.get("picture_set_count", 0),
        "project_count": manifest.get("project_count", 0),
        "character_count": manifest.get("character_count", 0),
        "schema_version": cp.schema_version,
        "is_compatible": is_compatible,
    }


def _serialize_preview(preview, is_compatible: bool = True) -> dict:
    """Serialize a RestorePreview to a JSON-safe dict.

    Args:
        preview: RestorePreview dataclass instance.
        is_compatible: Whether the snapshot schema is compatible with the
            live DB (False when the snapshot is newer than the live DB).

    Returns:
        JSON-serialisable dict.
    """
    return {
        "snapshot": {
            "id": preview.snapshot_id,
            "kind": preview.snapshot_kind,
            "label": preview.snapshot_label,
            "created_at": preview.snapshot_created_at,
            "is_compatible": is_compatible,
        },
        "resources": [
            {
                "type": r.type,
                "id": r.id,
                "exists_in_live": r.exists_in_live,
                "exists_in_snapshot": r.exists_in_snapshot,
                "file_on_disk": r.file_on_disk,
                "changed_fields": r.changed_fields,
                "dependent_counts": r.dependent_counts,
            }
            for r in preview.resources[:_PREVIEW_RESOURCE_LIMIT]
        ],
        "summary": preview.summary,
        "warnings": preview.warnings,
    }


def create_router(server) -> APIRouter:
    """Create the snapshots APIRouter.

    Args:
        server: The Server instance providing ``vault`` and ``auth``.

    Returns:
        A fully configured ``APIRouter``.
    """
    router = APIRouter()

    # ------------------------------------------------------------------
    # GET /snapshots
    # ------------------------------------------------------------------

    @router.get("/snapshots", response_model=list[SnapshotResponse])
    def list_snapshots(request: Request):
        """Return all snapshots ordered by creation date (newest first).

        Each row is enriched with manifest resource counts and an
        ``is_compatible`` flag (``false`` when the snapshot schema version is
        newer than the live DB - restore would require a downgrade, which is
        unsupported).

        Requires owner-level (full, unscoped) access.
        """
        snapshots = server.vault.snapshot_service.list_snapshots()
        live_schema = server.vault.snapshot_service.get_live_schema_version()
        result = []
        for cp in snapshots:
            manifest = server.vault.snapshot_service.load_manifest(cp.id)
            result.append(_serialize_snapshot(cp, manifest, live_schema))
        return result

    # ------------------------------------------------------------------
    # GET /snapshots/status
    # ------------------------------------------------------------------

    @router.get("/snapshots/status", response_model=SnapshotsStatusResponse)
    def snapshots_status(request: Request):
        """Return the currently-running restore or snapshot job, if any.

        ``active_job`` is ``null`` when no job is in progress.

        Requires owner-level (full, unscoped) access.
        """
        return {"active_job": server.vault.restore_service.get_active_job()}

    # ------------------------------------------------------------------
    # POST /snapshots
    # ------------------------------------------------------------------

    @router.post("/snapshots", status_code=201, response_model=SnapshotResponse)
    def create_snapshot(
        request: Request,
        label: Optional[str] = Body(default=None, embed=True),
    ):
        """Create a manual snapshot snapshot.

        Authentication is required.  Returns the new snapshot record.
        """
        try:
            cp = server.vault.snapshot_service.create_snapshot(
                kind="MANUAL", label=label
            )
        except Exception as exc:
            logger.error("Failed to create snapshot: %s", exc, exc_info=True)
            raise HTTPException(status_code=500, detail=failure_detail(exc)) from exc
        manifest = server.vault.snapshot_service.load_manifest(cp.id)
        live_schema = server.vault.snapshot_service.get_live_schema_version()
        return _serialize_snapshot(cp, manifest, live_schema)

    # ------------------------------------------------------------------
    # PATCH /snapshots/{id}  - rename label
    # ------------------------------------------------------------------

    @router.patch("/snapshots/{snapshot_id}", response_model=SnapshotResponse)
    def rename_snapshot(
        snapshot_id: int,
        request: Request,
        label: Optional[str] = Body(default=None, embed=True),
    ):
        """Update the label of a snapshot.

        Authentication is required.  Works for all snapshot kinds.
        """
        cp = server.vault.snapshot_service.rename_snapshot(snapshot_id, label)
        if cp is None:
            raise HTTPException(status_code=404, detail="Snapshot not found.")
        manifest = server.vault.snapshot_service.load_manifest(cp.id)
        live_schema = server.vault.snapshot_service.get_live_schema_version()
        return _serialize_snapshot(cp, manifest, live_schema)

    # ------------------------------------------------------------------
    # DELETE /snapshots/{id}
    # ------------------------------------------------------------------

    @router.delete("/snapshots/{snapshot_id}", status_code=204)
    def delete_snapshot(snapshot_id: int, request: Request):
        """Delete a snapshot and its snapshot files.

        Any snapshot may be deleted, including the most recent DAILY / WEEKLY /
        MONTHLY one - the GFS scheduler will simply create a fresh snapshot for
        the current period on its next pass. While a full restore of the
        snapshot runs, the answer is 409 and nothing is deleted.

        Authentication is required.
        """
        cp = server.vault.snapshot_service.get_snapshot(snapshot_id)
        if cp is None:
            raise HTTPException(status_code=404, detail="Snapshot not found.")
        try:
            server.vault.snapshot_service.delete_snapshot(snapshot_id)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error(
                "Failed to delete snapshot %d: %s",
                snapshot_id,
                exc,
                exc_info=True,
            )
            raise HTTPException(status_code=500, detail=failure_detail(exc)) from exc

    # ------------------------------------------------------------------
    # GET /snapshots/{id}/restore/preview  (full-restore dry-run preview)
    # ------------------------------------------------------------------

    @router.get(
        "/snapshots/{snapshot_id}/restore/preview",
        response_model=RestorePreviewResponse,
    )
    def preview_full_restore(snapshot_id: int, request: Request):
        """Return a dry-run preview of a full restore.

        No data is written.  The response includes a summary of what would
        change and per-resource diff entries (capped at 200).

        Requires owner-level (full, unscoped) access.
        """
        try:
            preview = server.vault.restore_service.preview_full(snapshot_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            logger.error(
                "preview_full for snapshot %d failed: %s",
                snapshot_id,
                exc,
                exc_info=True,
            )
            raise HTTPException(status_code=500, detail=failure_detail(exc)) from exc
        cp = server.vault.snapshot_service.get_snapshot(snapshot_id)
        live_schema = server.vault.snapshot_service.get_live_schema_version()
        is_compatible = True
        if cp and cp.schema_version and live_schema:
            is_compatible = cp.schema_version <= live_schema
        return _serialize_preview(preview, is_compatible=is_compatible)

    # ------------------------------------------------------------------
    # GET /snapshots/{id}/restore/{resource_type}/{resource_id}/preview
    # ------------------------------------------------------------------

    @router.get(
        "/snapshots/{snapshot_id}/restore/{resource_type}/{resource_id}/preview",
        response_model=RestorePreviewResponse,
    )
    def preview_resource_restore(
        snapshot_id: int,
        resource_type: str,
        resource_id: int,
        request: Request,
    ):
        """Return a dry-run preview of a single-resource restore.

        Requires owner-level (full, unscoped) access.
        """
        try:
            preview = server.vault.restore_service.preview_resource(
                snapshot_id, resource_type, resource_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.error(
                "preview_resource for snapshot %d (%s/%s) failed: %s",
                snapshot_id,
                resource_type,
                resource_id,
                exc,
                exc_info=True,
            )
            raise HTTPException(status_code=500, detail=failure_detail(exc)) from exc
        cp = server.vault.snapshot_service.get_snapshot(snapshot_id)
        live_schema = server.vault.snapshot_service.get_live_schema_version()
        is_compatible = True
        if cp and cp.schema_version and live_schema:
            is_compatible = cp.schema_version <= live_schema
        return _serialize_preview(preview, is_compatible=is_compatible)

    # ------------------------------------------------------------------
    # POST /snapshots/{id}/restore/preview/batch
    # ------------------------------------------------------------------

    @router.post(
        "/snapshots/{snapshot_id}/restore/preview/batch",
        response_model=RestorePreviewResponse,
    )
    def preview_batch_restore(
        snapshot_id: int,
        request: Request,
        resources: List[dict] = Body(embed=True),
    ):
        """Return a dry-run preview for a batch of resources.

        Body: ``{"resources": [{"type": "picture", "id": 42}, …]}``

        Requires owner-level (full, unscoped) access.
        """
        try:
            preview = server.vault.restore_service.preview_batch(snapshot_id, resources)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            logger.error(
                "preview_batch for snapshot %d failed: %s",
                snapshot_id,
                exc,
                exc_info=True,
            )
            raise HTTPException(status_code=500, detail=failure_detail(exc)) from exc
        cp = server.vault.snapshot_service.get_snapshot(snapshot_id)
        live_schema = server.vault.snapshot_service.get_live_schema_version()
        is_compatible = True
        if cp and cp.schema_version and live_schema:
            is_compatible = cp.schema_version <= live_schema
        return _serialize_preview(preview, is_compatible=is_compatible)

    # ------------------------------------------------------------------
    # POST /snapshots/{id}/restore  (full restore)
    # ------------------------------------------------------------------

    @router.post(
        "/snapshots/{snapshot_id}/restore", response_model=RestoreReportResponse
    )
    def restore_snapshot(
        snapshot_id: int,
        request: Request,
        background_tasks: BackgroundTasks,
        dry_run: bool = Body(default=False, embed=True),
        allow_without_safety: bool = Body(default=False, embed=True),
    ):
        """Replace the live database with the given snapshot snapshot.

        Authentication is required.  Returns a summary of the restore.

        Body params:
            - ``dry_run``: skip the actual swap; return what the restore
              would do.
            - ``allow_without_safety``: proceed even if the pre-restore
              safety snapshot fails. The safety snapshot is the only
              rollback path; the default (False) refuses the restore with
              412 rather than silently leave the user with no recovery
              point.
        """
        try:
            report = server.vault.restore_service.restore_full(
                snapshot_id,
                dry_run=dry_run,
                allow_without_safety=allow_without_safety,
                restore_request_lease=getattr(
                    request.state, "restore_admission_lease", None
                ),
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RestoreInProgressError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SafetySnapshotFailedError as exc:
            raise HTTPException(status_code=412, detail=str(exc)) from exc
        except Exception as exc:
            logger.error(
                "Full restore of snapshot %d failed: %s",
                snapshot_id,
                exc,
                exc_info=True,
            )
            raise HTTPException(status_code=500, detail=failure_detail(exc)) from exc
        if not dry_run:
            background_tasks.add_task(sync_library_sidecars, server)
        return {
            "snapshot_id": report.snapshot_id,
            "resource_type": report.resource_type,
            "missing_files_count": report.missing_files_count,
            "permanently_deleted_count": report.permanently_deleted_count,
            "upserted_count": report.upserted_count,
            "errors": report.errors,
            "dry_run": dry_run,
        }

    # ------------------------------------------------------------------
    # POST /snapshots/{id}/restore/batch
    # ------------------------------------------------------------------

    @router.post(
        "/snapshots/{snapshot_id}/restore/batch", response_model=RestoreReportResponse
    )
    def restore_batch(
        snapshot_id: int,
        request: Request,
        background_tasks: BackgroundTasks,
        resources: List[dict] = Body(embed=True),
        confirm_restore_dependencies: bool = Body(default=False, embed=True),
    ):
        """Restore a batch of resources from a snapshot in one operation.

        Body: ``{"resources": [{"type": "picture", "id": 42}, …],
                  "confirm_restore_dependencies": false}``

        If any item references parents (Character / PictureSet / Project)
        that have since been deleted from live, the response is HTTP 409
        with body ``{"code": "missing_dependencies", "missing": {...}}``
        and nothing is written. Retry with
        ``confirm_restore_dependencies: true`` to also restore the missing
        parents from the snapshot first.

        Authentication is required.  Returns a combined RestoreReport.
        """
        try:
            report = server.vault.restore_service.restore_batch(
                snapshot_id,
                resources,
                confirm_restore_dependencies=confirm_restore_dependencies,
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RestoreInProgressError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except MissingDependenciesError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "missing_dependencies",
                    "message": str(exc),
                    "missing": exc.missing,
                },
            ) from exc
        except Exception as exc:
            logger.error(
                "Batch restore from snapshot %d failed: %s",
                snapshot_id,
                exc,
                exc_info=True,
            )
            raise HTTPException(status_code=500, detail=failure_detail(exc)) from exc
        background_tasks.add_task(
            sync_picture_sidecars, server, dict.fromkeys(report.picture_ids, ())
        )
        return {
            "snapshot_id": report.snapshot_id,
            "resource_type": report.resource_type,
            "missing_files_count": report.missing_files_count,
            "permanently_deleted_count": report.permanently_deleted_count,
            "upserted_count": report.upserted_count,
            "errors": report.errors,
        }

    # ------------------------------------------------------------------
    # POST /snapshots/{id}/hash-compare
    # ------------------------------------------------------------------

    @router.post(
        "/snapshots/{snapshot_id}/hash-compare", response_model=HashCompareResponse
    )
    def hash_compare(
        snapshot_id: int,
        request: Request,
        picture_ids: List[int] = Body(embed=True),
    ):
        """Compare live metadata_hash values against a snapshot snapshot.

        For each requested picture ID, compares the ``metadata_hash`` stored
        in the live DB against the value in the snapshot.  A NULL hash on
        either side means "potentially changed" (conservative).

        Body: ``{"picture_ids": [42, 43, …]}``

        Returns:
            ``{"identical_ids": [...], "changed_ids": [...]}``

        Requires owner-level (full, unscoped) access.
        """
        if len(picture_ids) > _HASH_COMPARE_PICTURE_LIMIT:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"picture_ids may contain at most "
                    f"{_HASH_COMPARE_PICTURE_LIMIT} entries "
                    f"(got {len(picture_ids)})."
                ),
            )
        try:
            result = server.vault.restore_service.compare_hashes(
                snapshot_id, picture_ids
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            logger.error(
                "hash-compare for snapshot %d failed: %s",
                snapshot_id,
                exc,
                exc_info=True,
            )
            raise HTTPException(status_code=500, detail=failure_detail(exc)) from exc
        return result

    # ------------------------------------------------------------------
    # POST /snapshots/{id}/restore/{resource_type}/{resource_id}
    # ------------------------------------------------------------------

    @router.post(
        "/snapshots/{snapshot_id}/restore/{resource_type}/{resource_id}",
        response_model=RestoreReportResponse,
    )
    def restore_resource(
        snapshot_id: int,
        resource_type: str,
        resource_id: int,
        request: Request,
        background_tasks: BackgroundTasks,
        confirm_restore_dependencies: bool = Body(default=False, embed=True),
    ):
        """Restore a single resource from a snapshot snapshot.

        ``resource_type`` must be one of ``picture``, ``picture_set``,
        ``project``, or ``character``.

        If the snapshot rows reference parents (Character / PictureSet /
        Project) that have since been deleted from live, the response
        is HTTP 409 with body ``{"code": "missing_dependencies",
        "missing": {...}}`` and nothing is written. Retry with
        ``confirm_restore_dependencies: true`` to also restore the missing
        parents from the snapshot first.

        If one of the snapshot's ids now belongs to a different live object
        (SQLite reuses a deleted row's id), the response is HTTP 409 with
        ``{"code": "id_reused", "reused": {...}}`` and nothing is written.

        If the restore would change a locked set's row, a picture a locked set
        holds, or a locked set's members, the response is HTTP 423 with code
        ``set_locked`` or ``pictures_locked`` and nothing is written.

        Authentication is required.
        """
        try:
            report = server.vault.restore_service.restore_resource(
                snapshot_id,
                resource_type,
                resource_id,
                confirm_restore_dependencies=confirm_restore_dependencies,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RestoreInProgressError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except MissingDependenciesError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "missing_dependencies",
                    "message": str(exc),
                    "missing": exc.missing,
                },
            ) from exc
        except ReusedIdError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "id_reused",
                    "message": str(exc),
                    "reused": exc.reused,
                },
            ) from exc
        except HTTPException:
            raise
        except Exception as exc:
            logger.error(
                "Per-resource restore of snapshot %d (%s/%s) failed: %s",
                snapshot_id,
                resource_type,
                resource_id,
                exc,
                exc_info=True,
            )
            raise HTTPException(status_code=500, detail=failure_detail(exc)) from exc
        background_tasks.add_task(
            sync_picture_sidecars, server, dict.fromkeys(report.picture_ids, ())
        )
        return {
            "snapshot_id": report.snapshot_id,
            "resource_type": report.resource_type,
            "resource_id": report.resource_id,
            "missing_files_count": report.missing_files_count,
            "permanently_deleted_count": report.permanently_deleted_count,
            "upserted_count": report.upserted_count,
            "errors": report.errors,
        }

    return router
