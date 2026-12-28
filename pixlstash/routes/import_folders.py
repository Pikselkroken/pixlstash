"""Import folder CRUD API for automatic watch-folder imports."""

import functools
import os
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func
from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.db_models.import_folder import ImportFolder
from pixlstash.db_models.picture import Picture
from pixlstash.event_types import EventType
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.missing_watch_folder_import_finder import (
    other_libraries_reference_folders,
    watch_folder_missing,
    watch_folder_overlap_roots,
    watch_folder_refusal,
)
from pixlstash.utils.host_path_utils import is_absolute_host_path, normalize_host_path
from pixlstash.utils.library_roots import (
    holding_folder_overlap_lock,
    refuse_overlapping_folder,
)
from pixlstash.utils.reference_folder_validator import (
    data_folder_conflict_detail,
    validate_reference_folder_path,
)

logger = get_logger(__name__)


class ImportFolderCreateRequest(BaseModel):
    folder: str
    label: Optional[str] = None
    host_path: Optional[str] = None
    delete_after_import: bool = False


class ImportFolderUpdateRequest(BaseModel):
    label: Optional[str] = None
    host_path: Optional[str] = None
    delete_after_import: Optional[bool] = None


class ImportFolderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    folder: str
    host_path: Optional[str]
    label: str
    delete_after_import: bool
    last_checked: Optional[float]
    picture_count: int = 0
    # When the newest picture it brought in arrived, or None before the first.
    last_imported_at: Optional[datetime] = None
    # The folder is not on disk (unplugged drive, renamed, deleted).
    missing: bool = False
    # Set by the list only: why the scan skips this folder although it is on
    # disk, or None.
    refused: Optional[str] = None


class ImportFoldersListResponse(BaseModel):
    folders: list[ImportFolderResponse]


class ImportFolderDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    id: int


def create_router(server) -> APIRouter:
    """Create the import-folders API router.

    Args:
        server: The Server instance providing vault/db/auth access.

    Returns:
        Configured APIRouter with import-folder endpoints.
    """

    router = APIRouter()

    def _normalize_optional_host_path(value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        host_path = str(value).strip()
        if not host_path:
            return None
        normalized = normalize_host_path(host_path)
        if not is_absolute_host_path(normalized):
            raise HTTPException(
                status_code=400,
                detail="Host path must be an absolute path.",
            )
        return normalized

    def _to_response(
        folder: ImportFolder,
        picture_count: int = 0,
        last_imported_at: Optional[datetime] = None,
    ) -> ImportFolderResponse:
        return ImportFolderResponse(
            id=folder.id,
            folder=folder.folder,
            host_path=folder.host_path,
            label=folder.label,
            delete_after_import=folder.delete_after_import,
            last_checked=folder.last_checked,
            picture_count=picture_count,
            last_imported_at=last_imported_at,
            missing=watch_folder_missing(folder.folder),
        )

    def _notify_changed(request: Request) -> None:
        server.vault.notify(
            EventType.CHANGED_PICTURES,
            {
                "source": "ui",
                "origin_client_id": getattr(request.state, "origin_client_id", None),
                "change_kind": "updated",
            },
        )

    @router.get(
        "/import-folders",
        summary="List import folders",
        description="Returns all folders used by the automatic import watcher.",
        response_model=ImportFoldersListResponse,
        tags=["folders"],
    )
    def list_import_folders(request: Request):
        server.auth.require_user_id(request)
        if getattr(request.state, "token_scope", None) is not None:
            return ImportFoldersListResponse(folders=[])

        def fetch(session: Session):
            folders = session.exec(select(ImportFolder).order_by(ImportFolder.id)).all()
            count_rows = session.exec(
                select(
                    Picture.import_source_folder,
                    func.count(Picture.id),
                    func.max(Picture.imported_at),
                )
                .where(
                    Picture.import_source_folder.is_not(None),
                    Picture.deleted.is_(False),
                )
                .group_by(Picture.import_source_folder)
            ).all()
            stats_by_folder = {
                str(path): (int(count), latest) for path, count, latest in count_rows
            }
            return folders, stats_by_folder

        folders, stats_by_folder = server.vault.db.run_immediate_read_task(fetch)
        overlap_roots = functools.cache(
            functools.partial(watch_folder_overlap_roots, server.vault)
        )
        others_reference_folders = functools.cache(
            functools.partial(other_libraries_reference_folders, server.vault)
        )
        responses = []
        for folder in folders:
            count, latest = stats_by_folder.get(folder.folder, (0, None))
            response = _to_response(
                folder, picture_count=count, last_imported_at=latest
            )
            if not response.missing:
                _, response.refused = watch_folder_refusal(
                    folder, folders, overlap_roots, others_reference_folders
                )
            responses.append(response)
        return ImportFoldersListResponse(folders=responses)

    @router.post(
        "/import-folders",
        summary="Add an import folder",
        description="Adds a folder watched for automatic imports.",
        response_model=ImportFolderResponse,
        tags=["folders"],
    )
    @holding_folder_overlap_lock
    def create_import_folder(
        request: Request,
        payload: ImportFolderCreateRequest = Body(...),
    ):

        folder = os.path.normpath(payload.folder)
        host_path = _normalize_optional_host_path(payload.host_path)
        error = validate_reference_folder_path(folder)
        if error:
            raise HTTPException(status_code=400, detail=error)

        if server.running_in_docker() and host_path is None:
            raise HTTPException(
                status_code=400,
                detail="Host path is required in Docker mode.",
            )

        # A watch folder may not overlap a library's folder, a reference
        # folder or another watch folder, in either direction: it would import,
        # and with `delete_after_import` unlink, pictures another root owns
        # (#1223).
        #
        # Outside the DB task on purpose: this reads the registry and a read
        # nested inside `run_task` would be a session inside a session.
        refuse_overlapping_folder(folder, server, server.vault)

        label = payload.label if payload.label is not None else os.path.basename(folder)

        def insert(session: Session):
            existing = session.exec(
                select(ImportFolder).where(ImportFolder.folder == folder)
            ).first()
            if existing is not None:
                raise HTTPException(
                    status_code=409,
                    detail="An import folder with this path already exists.",
                )
            image_root = os.path.normpath(getattr(server.vault, "image_root", "") or "")
            if image_root:
                detail = data_folder_conflict_detail(
                    image_root,
                    inside=folder == image_root
                    or folder.startswith(image_root + os.sep),
                    contains=folder == image_root
                    or image_root.startswith(folder + os.sep),
                )
                if detail:
                    raise HTTPException(status_code=409, detail=detail)

            import_folder = ImportFolder(
                folder=folder,
                host_path=host_path,
                label=label,
                delete_after_import=bool(payload.delete_after_import),
            )
            session.add(import_folder)
            session.commit()
            session.refresh(import_folder)
            return import_folder

        import_folder = server.vault.db.run_task(insert, priority=DBPriority.IMMEDIATE)

        _notify_changed(request)
        return _to_response(import_folder)

    @router.patch(
        "/import-folders/{folder_id}",
        summary="Update an import folder",
        description="Updates label and import behavior for an import folder.",
        response_model=ImportFolderResponse,
        tags=["folders"],
    )
    def update_import_folder(
        folder_id: int,
        request: Request,
        payload: ImportFolderUpdateRequest = Body(...),
    ):

        def update(session: Session):
            folder = session.get(ImportFolder, folder_id)
            if folder is None:
                raise HTTPException(status_code=404, detail="Import folder not found.")
            if payload.label is not None:
                folder.label = payload.label
            if "host_path" in payload.model_fields_set:
                folder.host_path = _normalize_optional_host_path(payload.host_path)
            if payload.delete_after_import is not None:
                folder.delete_after_import = payload.delete_after_import
            session.add(folder)
            session.commit()
            session.refresh(folder)
            return folder

        folder = server.vault.db.run_task(update, priority=DBPriority.IMMEDIATE)

        _notify_changed(request)
        return _to_response(folder)

    @router.delete(
        "/import-folders/{folder_id}",
        summary="Remove an import folder",
        description="Removes an import folder from automatic monitoring.",
        tags=["folders"],
        response_model=ImportFolderDeleteResponse,
    )
    def delete_import_folder(folder_id: int, request: Request):

        def remove(session: Session):
            folder = session.get(ImportFolder, folder_id)
            if folder is None:
                raise HTTPException(status_code=404, detail="Import folder not found.")
            session.delete(folder)
            session.commit()
            return folder.folder

        deleted_path = server.vault.db.run_task(remove, priority=DBPriority.IMMEDIATE)
        logger.info("Import folder removed: %s", deleted_path)

        _notify_changed(request)
        return {"status": "success", "id": folder_id}

    return router
