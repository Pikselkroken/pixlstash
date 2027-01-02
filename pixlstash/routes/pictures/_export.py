import os
import shutil
import sys
import time
import uuid
from urllib.parse import urlencode

from fastapi import (
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
)
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import select
from typing import Literal, Optional

from pixlstash.db_models.picture import Picture, SortMechanism
from pixlstash.pixl_logging import get_logger
from pixlstash.services.edit_copies import PinnedVaultServer
from pixlstash.utils.library_roots import refuse_path_inside_a_library
from pixlstash.utils.query.predicate_filter import (
    PredicateFilter,
    inbox_character_id,
    is_truthy_flag,
)
from pixlstash.utils.service.export_utils import (
    EXPORT_CANCEL_LOCK,
    EXPORT_OPTION_PARAMS,
)
from pixlstash.utils.service.filter_helpers import normalize_set_mode
from pixlstash.utils.service.share_copies import (
    make_share_copies,
    share_copies_root,
    share_links_root,
    sweep_share_copies,
)
from pixlstash.utils.watermark import get_watermark_bytes
from pixlstash.utils.reference_folder_validator import (
    resolve_and_validate_folder_path,
)
from pixlstash.utils.sql_chunking import chunked

from ._helpers import MAX_LISTING_PAGINATION
from ._helpers import _face_cluster_ids
from ._listing import select_pictures_for_listing


logger = get_logger(__name__)

# An export that ended this long ago and was never collected (a ZIP not
# downloaded, a folder export's status not read, any failed one) is dropped
# with its files when the next export starts. The app downloads at once.
_UNCLAIMED_EXPORT_TTL_S = 3600


class ExportStartResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    task_id: str


class ExportStatusResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    total: int
    processed: int
    progress: float
    download_url: Optional[str] = None
    # No `destination`: this route is ANY_TOKEN, whose contract is that it
    # returns no owner data, and the folder export's destination is an
    # absolute host path. Its POST sibling is LOOPBACK_OWNER_ONLY, so the
    # only caller that can ever have a folder task is the one that named the
    # folder in the first place and has nothing to learn from it coming back.
    opened: Optional[bool] = None


class ExportCancelResponse(BaseModel):
    # The task's status when the cancel arrived. Same rule as the status
    # route: no host path, picture id or filename.
    status: str


class ExportSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # At least one: an export that names no picture exports the whole library.
    picture_ids: list[int] = Field(min_length=1)


def export_options(
    caption_mode: str = Query("description"),
    include_character_name: bool = Query(False),
    use_original_file_names: bool = Query(False),
    resolution: str = Query("original"),
    export_type: str = Query("full"),
    tag_format: str = Query("spaces"),
    bbox_mode: str = Query("none"),
    keep_generation_data: bool = Query(
        False,
        description=(
            "Leave the ComfyUI workflow, prompt and A1111 parameters in "
            "the exported images. Stripped by default."
        ),
    ),
    include_stack_members: bool = Query(
        False,
        description=(
            "Export every member of each stack. By default a stack "
            "exports its cover alone."
        ),
    ),
) -> dict:
    """The options of a selection export, read from the query string."""
    return {
        "caption_mode": caption_mode,
        "include_character_name": include_character_name,
        "use_original_file_names": use_original_file_names,
        "resolution": resolution,
        "export_type": export_type,
        "tag_format": tag_format,
        "bbox_mode": bbox_mode,
        "keep_generation_data": keep_generation_data,
        "include_stack_members": include_stack_members,
    }


class ShareCopiesRequest(BaseModel):
    # No cap: a drag or a copy of a whole view links the originals (#2420).
    picture_ids: list[int] = Field(min_length=1)
    keep_generation_data: bool = False
    # The longer side of each image, at most; None keeps the original size.
    max_long_edge: Optional[int] = Field(default=None, ge=64, le=16384)
    watermark: bool = False
    file_names: Literal["original", "pixlstash", "made"] = "original"
    # The originals themselves, hard-linked under the share names: a drag-out
    # (#2420) starts at once, generation data included. Overrides the rest.
    link_originals: bool = False


class ShareCopyFile(BaseModel):
    picture_id: int
    path: str
    name: str
    size: int
    # "removed", "kept", or "unchanged" for a format nothing is stripped from.
    metadata: str
    resized: bool
    watermarked: bool


class ShareCopySkipped(BaseModel):
    picture_id: int
    reason: str


class ShareCopiesResponse(BaseModel):
    batch: str
    directory: str
    files: list[ShareCopyFile]
    skipped: list[ShareCopySkipped]


def register_routes(router, server):
    def export_principal(request: Request) -> Optional[tuple[str, ...]]:
        """Who an export started by *request* belongs to.

        ``("owner",)`` for the owner (a cookie session or an unscoped ``ALL``
        token); ``("token", public_id)`` for a scoped token, keyed on the
        public id because the integer id is reissued after a deletion. ``None``
        when a scoped request names no token, which then owns nothing.
        """
        if server.auth.is_unscoped_owner_request(request):
            return ("owner",)
        public_id = getattr(request.state, "token_public_id", None)
        if public_id is None:
            logger.warning(
                "Scoped export request %s %s carries no token public id",
                request.method,
                request.url.path,
            )
            return None
        return ("token", public_id)

    def require_export_principal(request: Request) -> tuple[str, ...]:
        """The principal a new export records, refusing a request with none.

        An export recorded without a starter could never be polled or
        downloaded by anybody, its creator included, so its archive would sit
        on disk until a library switch discarded it. Refuse it up front.
        """
        principal = export_principal(request)
        if principal is None:
            raise HTTPException(
                status_code=403,
                detail="This credential cannot start an export",
            )
        return principal

    def owned_export(request: Request, task_id: str) -> Optional[dict]:
        """The export *task_id* when *request* started it, else ``None``.

        Unknown, from another library or generation, or started by another
        credential all read the same, so a refusal says nothing about whether
        the id exists.
        """
        task = server.export_tasks.get(task_id)
        lease = request.state.library_lease
        if (
            not task
            or task.get("library_uuid") != lease.library_uuid
            or task.get("generation") != lease.generation
        ):
            return None
        principal = export_principal(request)
        if principal is None or task.get("principal") != principal:
            logger.warning(
                "Refused export %s... to %s: started by %s",
                task_id[:8],
                principal,
                task.get("principal"),
            )
            return None
        return task

    def discard_export(task_id: str, task: dict) -> None:
        current = server.export_tasks.get(task_id)
        if current is task:
            server.export_tasks.pop(task_id, None)
        private_dir = task.get("private_dir")
        if not private_dir:
            return
        if not os.path.basename(private_dir).startswith("pixlstash_export_"):
            logger.warning("Refusing to remove unexpected export path %s", private_dir)
            return
        try:
            if os.path.islink(private_dir):
                os.unlink(private_dir)
            elif os.path.isdir(private_dir):
                shutil.rmtree(private_dir)
        except OSError as exc:
            logger.warning("Could not remove completed export %s: %s", private_dir, exc)

    def run_export(task: dict, generate, *args) -> None:
        try:
            generate(*args)
        finally:
            task["ended_epoch_ms"] = int(time.time() * 1000)

    def refuse_a_malformed_filter(request: Request) -> None:
        """Refuse a filter the export task would fail on, before it starts.

        The task reads the filter too late to answer. It reads only_deleted
        on every export. The PredicateFilter, set_mode, sort, descending,
        shared_only, apply_tag_filter, face_cluster and reference_character_id
        are the listing's, read when the export names no ``id``. A ``query``
        export reads the PredicateFilter, set_mode, sort, descending and
        face_cluster through the search; the rest are checked as for the
        listing, all but reference_character_id. The keys that may reach
        ``Picture.find`` are the listing's, since a search ranks only what the
        listing returns for the view.
        """
        params = request.query_params
        is_truthy_flag(params.get("only_deleted"))
        if params.getlist("id"):
            return
        PredicateFilter.from_query_params(request)
        normalize_set_mode(params.get("set_mode"))
        for flag in ("descending", "shared_only", "apply_tag_filter"):
            is_truthy_flag(params.get(flag))
        _face_cluster_ids(
            server,
            request,
            inbox_character_id(params.get("inbox"), params.get("character_id")),
            params.get("face_cluster"),
            params.get("face_cluster_threshold"),
        )
        sort = params.get("sort")
        if sort:
            try:
                mechanism = SortMechanism.from_string(sort)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if (
                mechanism.key == SortMechanism.Keys.CHARACTER_LIKENESS
                and not params.get("query")
                and not params.get("reference_character_id")
            ):
                raise HTTPException(
                    status_code=400,
                    detail="reference_character_id is required for CHARACTER_LIKENESS sort",
                )
        # The listing's own key check, on the request as the task lists it.
        select_pictures_for_listing(
            server=server,
            request=request,
            sort=None,
            descending=True,
            offset=0,
            limit=0,
            metadata_fields=[],
            exclude_query_params=EXPORT_OPTION_PARAMS,
            check_only=True,
        )

    def discard_unclaimed_exports() -> None:
        cutoff_ms = int((time.time() - _UNCLAIMED_EXPORT_TTL_S) * 1000)
        for task_id, task in list(server.export_tasks.items()):
            ended_ms = task.get("ended_epoch_ms")
            if ended_ms is not None and ended_ms <= cutoff_ms:
                discard_export(task_id, task)

    @router.get(
        "/pictures/export",
        summary="Start picture export job",
        description="Queues an asynchronous export task and returns a task id for polling status and downloading the generated archive.",
        response_model=ExportStartResponse,
    )
    def export_pictures_zip(
        request: Request,
        background_tasks: BackgroundTasks,
        query: str = Query(None),
        set_id: int = Query(None),
        threshold: float = Query(0.0),
        limit: int = Query(
            sys.maxsize,
            ge=0,
            le=MAX_LISTING_PAGINATION,
            description=(
                "With `query`, export at most this many matches, the first "
                "that `GET /pictures/search` returns for the same `limit`. "
                "Ignored when the export names pictures by `id` or has no "
                "`query`."
            ),
        ),
        caption_mode: str = Query("description"),
        include_character_name: bool = Query(False),
        use_original_file_names: bool = Query(False),
        resolution: str = Query("original"),
        export_type: str = Query("full"),
        tag_format: str = Query("spaces"),
        bbox_mode: str = Query("none"),
        keep_generation_data: bool = Query(
            False,
            description=(
                "Leave the ComfyUI workflow, prompt and A1111 parameters in "
                "the exported images. Stripped by default."
            ),
        ),
        include_stack_members: bool = Query(
            False,
            description=(
                "Export every member of each stack. By default a stack in "
                "the view exports its cover alone, and pictures named by "
                "`id` export as named."
            ),
        ),
    ):
        principal = require_export_principal(request)
        refuse_a_malformed_filter(request)
        discard_unclaimed_exports()
        task_id = str(uuid.uuid4())
        lease = request.state.library_lease
        server.export_tasks[task_id] = {
            "status": "in_progress",
            "file_path": None,
            "total": 0,
            "processed": 0,
            "filename": None,
            "library_uuid": lease.library_uuid,
            "generation": lease.generation,
            "principal": principal,
        }

        from pixlstash.utils.service.export_utils import (
            ExportUtils as PictureServiceUtils,
        )

        # Gather extra params for the export service
        background_data = {
            "query": query,
            "set_id": set_id,
            "threshold": threshold,
            "limit": limit,
            "caption_mode": caption_mode,
            "include_character_name": include_character_name,
            "use_original_file_names": use_original_file_names,
            "resolution": resolution,
            "export_type": export_type,
            "tag_format": tag_format,
            "bbox_mode": bbox_mode,
            "keep_generation_data": keep_generation_data,
            "include_stack_members": include_stack_members,
        }
        background_tasks.add_task(
            run_export,
            server.export_tasks[task_id],
            PictureServiceUtils.generate_zip,
            PinnedVaultServer(server, lease.vault),
            request,
            task_id,
            server.export_tasks,
            background_data,
        )
        return JSONResponse({"task_id": task_id})

    @router.post(
        "/pictures/export/folder",
        summary="Start picture export-to-folder job",
        description=(
            "Queues an asynchronous export task that writes pictures straight "
            "into a folder on the machine running PixlStash, then opens that "
            "folder in the host file manager. The destination must be a "
            "writable, existing directory outside every registered library, "
            "this library's reference folders and its import folders. It may "
            "already hold files, such as an earlier export: none of them is "
            "replaced, and new image_NNNNN names continue after the highest "
            "number in use. "
            "Local owner, on that machine, only - see POST /pictures/export "
            "for a ZIP you can download from anywhere instead."
        ),
        response_model=ExportStartResponse,
    )
    def export_pictures_folder(
        request: Request,
        background_tasks: BackgroundTasks,
        destination: str = Query(...),
        query: str = Query(None),
        set_id: int = Query(None),
        threshold: float = Query(0.0),
        limit: int = Query(
            sys.maxsize,
            ge=0,
            le=MAX_LISTING_PAGINATION,
            description=(
                "With `query`, export at most this many matches, the first "
                "that `GET /pictures/search` returns for the same `limit`. "
                "Ignored when the export names pictures by `id` or has no "
                "`query`."
            ),
        ),
        caption_mode: str = Query("description"),
        include_character_name: bool = Query(False),
        use_original_file_names: bool = Query(False),
        resolution: str = Query("original"),
        export_type: str = Query("full"),
        tag_format: str = Query("spaces"),
        bbox_mode: str = Query("none"),
        keep_generation_data: bool = Query(
            False,
            description=(
                "Leave the ComfyUI workflow, prompt and A1111 parameters in "
                "the exported images. Stripped by default."
            ),
        ),
        include_stack_members: bool = Query(
            False,
            description=(
                "Export every member of each stack. By default a stack in "
                "the view exports its cover alone, and pictures named by "
                "`id` export as named."
            ),
        ),
    ):
        if server.running_in_docker():
            raise HTTPException(
                status_code=403,
                detail="Export to folder is not available in Docker mode.",
            )
        # Resolve before validating: checking the blocklist against the raw
        # string first would let a symlink outside it (e.g. one that points at
        # /etc) pass the check and only get caught, incidentally, by the
        # writability test below - the same ordering bug the reference-folder
        # picker avoids in validate_reference_folder_accessible().
        # Resolved once and validated as resolved: checking the blocklist
        # against the raw string would let a symlink outside it (e.g. one that
        # points at /etc) pass.
        resolved_destination, validation_error = resolve_and_validate_folder_path(
            destination
        )
        if validation_error:
            raise HTTPException(status_code=400, detail=validation_error)
        if not os.path.isdir(resolved_destination):
            raise HTTPException(status_code=404, detail="Destination folder not found.")
        # Creating/replacing entries in a directory needs its execute (search)
        # bit as well as its write bit on POSIX - W_OK alone can pass here and
        # still fail on every actual write in the background task.
        if not os.access(resolved_destination, os.W_OK | os.X_OK):
            raise HTTPException(
                status_code=403, detail="Destination folder is not writable."
            )
        # A folder inside the library is a folder the library reads back:
        # image_root is the vault's own store and every reference folder is
        # scanned, so the copies this writes return as new pictures - and in a
        # reference folder as duplicates of the very pictures just exported.
        # An empty new subfolder of the library is the likeliest way in.
        #
        # An import (watch) folder is the same class and the worst member of
        # it: the watcher imports whatever appears there, a re-encoded export
        # (any reduced resolution, any face/hand crop) carries a new pixel_sha
        # so it is not deduplicated, and a folder carrying
        # `delete_after_import` then os.remove()s the file it has just
        # imported - so the export destroys its own output.
        #
        # The roots are the shared list in `utils.library_roots`, not a copy:
        # this route grew the complete one while `POST /import-folders` and the
        # reference-folder routes kept partial ones, which is what #1206 item 1
        # asked to be fixed by having one list.
        vault = request.state.library_lease.vault
        refuse_path_inside_a_library(
            resolved_destination,
            server,
            vault,
            # 400 since #1177; the sibling callers answer 409.
            status_code=400,
        )
        # The folder may already hold files, an earlier export or anything
        # else (#4574). The export picks names none of them uses and never
        # replaces a file: see _names_taken_in and _FolderSink(exclusive=True).

        principal = require_export_principal(request)
        refuse_a_malformed_filter(request)
        discard_unclaimed_exports()
        task_id = str(uuid.uuid4())
        lease = request.state.library_lease
        server.export_tasks[task_id] = {
            "status": "in_progress",
            "total": 0,
            "processed": 0,
            "mode": "folder",
            "library_uuid": lease.library_uuid,
            "generation": lease.generation,
            "principal": principal,
        }

        from pixlstash.utils.service.export_utils import (
            ExportUtils as PictureServiceUtils,
        )

        background_data = {
            "destination": resolved_destination,
            "query": query,
            "set_id": set_id,
            "threshold": threshold,
            "limit": limit,
            "caption_mode": caption_mode,
            "include_character_name": include_character_name,
            "use_original_file_names": use_original_file_names,
            "resolution": resolution,
            "export_type": export_type,
            "tag_format": tag_format,
            "bbox_mode": bbox_mode,
            "keep_generation_data": keep_generation_data,
            "include_stack_members": include_stack_members,
        }
        background_tasks.add_task(
            run_export,
            server.export_tasks[task_id],
            PictureServiceUtils.generate_folder_export,
            PinnedVaultServer(server, lease.vault),
            request,
            task_id,
            server.export_tasks,
            background_data,
        )
        return JSONResponse({"task_id": task_id})

    def naming_in_query(request: Request, picture_ids: list[int]) -> Request:
        """*request* with *picture_ids* added to its query string as ``id=``.

        The export task reads the pictures it names from the query string.
        The copy shares the request's state, so the token scope and the
        library lease stay the caller's.
        """
        query = [
            *request.query_params.multi_items(),
            *(("id", str(pid)) for pid in picture_ids),
        ]
        return Request(
            dict(request.scope, query_string=urlencode(query).encode()),
            request.receive,
        )

    @router.post(
        "/pictures/export",
        summary="Start picture export job for a selection",
        description=(
            "GET /pictures/export for the pictures named in the body, which "
            "a selection of any size fits in. The options are the GET's "
            "query parameters."
        ),
        response_model=ExportStartResponse,
    )
    def export_selection_zip(
        request: Request,
        background_tasks: BackgroundTasks,
        selection: ExportSelection,
        options: dict = Depends(export_options),
    ):
        return export_pictures_zip(
            naming_in_query(request, selection.picture_ids),
            background_tasks,
            query=None,
            set_id=None,
            threshold=0.0,
            **options,
        )

    @router.post(
        "/pictures/export/folder/selection",
        summary="Start picture export-to-folder job for a selection",
        description=(
            "POST /pictures/export/folder for the pictures named in the body, "
            "which a selection of any size fits in. The destination and the "
            "options are that route's query parameters, and its checks on "
            "the destination apply."
        ),
        response_model=ExportStartResponse,
    )
    def export_selection_folder(
        request: Request,
        background_tasks: BackgroundTasks,
        selection: ExportSelection,
        destination: str = Query(...),
        options: dict = Depends(export_options),
    ):
        return export_pictures_folder(
            naming_in_query(request, selection.picture_ids),
            background_tasks,
            destination=destination,
            query=None,
            set_id=None,
            threshold=0.0,
            **options,
        )

    @router.post(
        "/pictures/share-copies",
        summary="Make share-ready copies of pictures",
        description=(
            "Writes a copy of each picture into a new staging folder on the "
            "machine running PixlStash and returns the copies' paths, for the "
            "desktop app to hand to a drag, the clipboard or a folder. "
            "Generation data (ComfyUI prompt/workflow, A1111 parameters, "
            "EXIF/XMP) is removed unless keep_generation_data is set; videos "
            "and formats other than JPEG, PNG and WebP are copied unchanged "
            "and say so. Batches are removed after some hours. Local owner, "
            "on that machine, only - GET /pictures/export is the download "
            "for everyone else."
        ),
        response_model=ShareCopiesResponse,
    )
    def make_picture_share_copies(request: Request, payload: ShareCopiesRequest):
        vault = request.state.library_lease.vault
        root = share_copies_root(os.path.dirname(server.server_config_path))
        # The same class the folder export guards: copies written where the
        # library reads come straight back as pictures.
        refuse_path_inside_a_library(os.path.realpath(root), server, vault)
        sweep_share_copies(root)
        # Links go inside the library, on its originals' drive, in a dot-folder
        # no scan reads (share_copies.SHARE_LINKS_DIRNAME).
        link_root = (
            share_links_root(vault.image_root) if payload.link_originals else None
        )
        if link_root:
            sweep_share_copies(link_root)

        ids = list(dict.fromkeys(payload.picture_ids))

        def fetch(session):
            # Chunked: the id list has no cap, and SQLite's has one.
            rows = [
                row
                for chunk in chunked(ids)
                for row in session.exec(
                    select(
                        Picture.id,
                        Picture.file_path,
                        Picture.original_file_name,
                        Picture.created_at,
                    ).where(Picture.id.in_(chunk))
                ).all()
            ]
            return {
                row[0]: {
                    "id": row[0],
                    "file_path": row[1],
                    "original_file_name": row[2],
                    "created_at": row[3],
                }
                for row in rows
            }

        found = vault.db.run_immediate_read_task(fetch)
        watermark_bytes = None
        if payload.watermark:
            user = server.auth.get_user_for_request(request)
            watermark_bytes = get_watermark_bytes(
                getattr(user, "watermark_image", None)
            )
        result = make_share_copies(
            [found[i] for i in ids if i in found],
            vault.image_root,
            root,
            resolve_source=vault.library_picture_path,
            keep_generation_data=payload.keep_generation_data,
            max_long_edge=payload.max_long_edge,
            watermark_bytes=watermark_bytes,
            file_names=payload.file_names,
            link_originals=payload.link_originals,
            link_root=link_root,
        )
        result["skipped"] += [
            {"picture_id": i, "reason": "not_found"} for i in ids if i not in found
        ]
        return result

    @router.get(
        "/pictures/export/status",
        summary="Get export job status",
        description=(
            "Returns current progress for an export task id, including "
            "completion state and download URL when ready. Only the credential "
            "that started the export is answered; any other gets the 404 an "
            "unknown task id gets."
        ),
        response_model=ExportStatusResponse,
    )
    def export_status(request: Request, task_id: str):
        task = owned_export(request, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")

        total = task.get("total") or 0
        processed = task.get("processed") or 0
        progress = (processed / total * 100.0) if total else 0.0

        if task["status"] == "completed":
            if task.get("mode") == "folder":
                # No download step follows a folder export (the files are
                # already on disk and the folder is opened server-side), so
                # this is the one report the task gets - collect it now
                # rather than leaking it in export_tasks forever.
                opened = task.get("opened")
                server.export_tasks.pop(task_id, None)
                return {
                    "status": "completed",
                    "opened": opened,
                    "total": total,
                    "processed": processed,
                    "progress": progress,
                }
            return {
                "status": "completed",
                "download_url": f"/pictures/export/download/{task_id}",
                "total": total,
                "processed": processed,
                "progress": progress,
            }

        return {
            "status": task["status"],
            "total": total,
            "processed": processed,
            "progress": progress,
        }

    @router.get(
        "/pictures/export/download/{task_id}",
        summary="Download completed export",
        description=(
            "Downloads the generated export file for a completed task id. Only "
            "the credential that started the export may download it; any other "
            "gets the 404 an unknown task id gets."
        ),
        response_class=FileResponse,
        responses={200: {"content": {"application/zip": {}}}},
    )
    def download_export(request: Request, task_id: str):
        task = owned_export(request, task_id)
        if task is None or task["status"] != "completed":
            raise HTTPException(status_code=404, detail="File not ready")

        filename = task.get("filename") or os.path.basename(task["file_path"])
        return FileResponse(
            task["file_path"],
            filename=filename,
            headers={"X-Content-Type-Options": "nosniff"},
            background=BackgroundTask(discard_export, task_id, task),
        )

    @router.post(
        "/pictures/export/cancel/{task_id}",
        summary="Cancel export job",
        description=(
            "Stops a running export before its next picture. A ZIP export "
            "removes the part it built; a folder export keeps the files it "
            "already wrote and does not open the folder. An export that has "
            "already ended is dropped with its ZIP. A folder export that has "
            "written every picture is too late to stop and answers completed. "
            "Only the credential that "
            "started the export may cancel it; any other gets the 404 an "
            "unknown task id gets."
        ),
        response_model=ExportCancelResponse,
    )
    def cancel_export(request: Request, task_id: str):
        task = owned_export(request, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        with EXPORT_CANCEL_LOCK:
            status = task["status"]
            # A folder export past its last cancel check is opening the
            # folder. It runs on, and the status poll or the sweep collects it.
            too_late = status == "in_progress" and task.get("finishing")
            if too_late:
                status = "completed"
            else:
                task["cancel_requested"] = True
        if status != "in_progress" and not too_late:
            discard_export(task_id, task)
        logger.info("Export %s... cancel requested while %s", task_id[:8], status)
        return {"status": status}
