import asyncio
import functools
import lzma
import os
import posixpath
import shutil
import threading
import time
import uuid
import zipfile
import zlib
from collections import defaultdict
from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import (
    Body,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from sqlalchemy import (
    delete,
    update,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import select, Session
from typing import Literal, Optional

from pixlstash.database import DBPriority

from pixlstash.db_models import (
    Picture,
    PictureProjectMember,
    Tag,
)
from pixlstash.event_types import EventType
from pixlstash.pixl_logging import get_logger
from pixlstash.startup_permissions import makedirs_private
from pixlstash.services import (
    import_dedup_service,
    operation_log_service,
    scrapheap_service,
)
from pixlstash.tasks import TaskType
from pixlstash.tasks.picture_import_task import (
    IMPORT_YIELD_LEASE_S,
    PictureImportTask,
)
from pixlstash.db_models.tag import (
    TAG_PENDING_SENTINEL,
    TAG_SOURCE_HUMAN,
    is_tag_sentinel,
    TAG_SENTINEL_LIKE_PATTERN,
    TAG_SENTINEL_ESCAPE_CHAR,
)

from pixlstash.db_models.character import Character
from pixlstash.db_models.picture_set import PictureSet
from pixlstash.db_models.project import Project
from pixlstash.services.set_lock_service import locked_picture_ids, locked_set_ids
from pixlstash.services.library_settings_service import caption_read_plan
from pixlstash.utils.caption_file_utils import _decode_caption
from pixlstash.utils.media_files import SUPPORTED_MEDIA_EXTS
from pixlstash.utils.service.caption_utils import replace_tags_from_caption_file
from pixlstash.utils.service.smart_score_invalidation import (
    invalidate_on_anomaly_change,
)

from ._helpers import (
    _create_picture_imports,
    _match_sidecar_tags,
    _normalise_sidecar_stem,
)


logger = get_logger(__name__)

# Media extensions accepted by both the one-shot upload import and the async
# streaming-staging import (#459). Kept module-level so both paths agree.
STAGING_ALLOWED_MEDIA_EXTS = SUPPORTED_MEDIA_EXTS

# Caption sidecar extension (mirrors the one-shot import's allowed_caption_exts).
STAGING_ALLOWED_CAPTION_EXTS = {".txt"}

# Bounds for a single staging session, mirroring the one-shot import limits.
_STAGING_MAX_FILES = 50_000
_STAGING_MAX_FILE_BYTES = 20 * 1024**3  # 20 GB per streamed file / zip
_STAGING_MAX_ZIP_ENTRIES = 50_000  # max files inside a single zip
_STAGING_MAX_ZIP_DECOMPRESSED_BYTES = 50 * 1024**3  # 50 GB total decompressed

# A ``relpath`` form field longer than this is refused. It only names the
# folder a dropped file sat in, and a browser path is far shorter.
_RELPATH_MAX_LEN = 4096

# Why the one-shot import left a file out, chosen by what the file raised: the
# reader raises ``ValueError`` for content it cannot decode as a picture or a
# video, and a failed write or read raises ``OSError``. The exception's own
# text can name a server path, so it goes to the server log instead.
FILE_UNREADABLE_REASON = "Not a picture or video this library can read."
FILE_NOT_WRITTEN_REASON = "The file could not be written to the library."


# Bytes asked for per read while a zip member is decompressed, so the budget is
# checked as the bytes arrive rather than after the whole member is in memory.
_ZIP_READ_CHUNK_BYTES = 1024 * 1024


# What reading a zip or one member of it raises when the file, not the request, is
# at fault: a bad checksum, damaged compressed data, a member cut short, a name
# that is not the UTF-8 it claims to be, or a member that needs a password or a
# compression method Python lacks (``RuntimeError`` and its subclass
# ``NotImplementedError``).
_ZIP_MEMBER_ERRORS = (
    zipfile.BadZipFile,
    zlib.error,
    lzma.LZMAError,
    EOFError,
    OSError,
    RuntimeError,
    UnicodeDecodeError,
)


class _ZipReadBudget:
    """Byte budget for the members of one zip, counted as they decompress.

    A member's declared ``file_size`` is written by whoever made the archive, so
    the declared-size checks only refuse early. This one counts what the stream
    yields, which is what the memory is spent on.
    """

    def __init__(self, zip_name: str, *, total_bytes: int, per_member_bytes: int):
        self._zip_name = zip_name
        self._remaining = total_bytes
        self._per_member_bytes = per_member_bytes

    def read_member(self, zip_file: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
        """Return the member's bytes, refusing with 413 once they exceed the budget."""
        limit = min(self._remaining, self._per_member_bytes)
        chunks: list[bytes] = []
        size = 0
        with zip_file.open(info) as handle:
            while True:
                chunk = handle.read(_ZIP_READ_CHUNK_BYTES)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"Zip '{self._zip_name}' holds more data than its "
                            f"declared sizes say: '{info.filename}' decompresses "
                            f"past the {limit // 1024**2} MB this import allows."
                        ),
                    )
                chunks.append(chunk)
        self._remaining -= size
        return b"".join(chunks)


def _zip_files(zip_file: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """Return the zip's files, without the ``__MACOSX`` ones Finder adds.

    Those are named like the pictures beside them but hold only file metadata.
    """
    return [
        info
        for info in zip_file.infolist()
        if not info.is_dir() and not info.filename.startswith("__MACOSX/")
    ]


# Reaper bounds. An opened-but-never-committed session leaks its .staging/ dir
# and memory; a finished session is never popped otherwise. The reaper (run
# opportunistically from the staging routes) evicts both.
_STAGING_SESSION_TTL_S = 3600  # evict a session with no activity for this long
# Keep a finished session, or a finished one-shot import's task, briefly for a
# last poll.
_STAGING_TERMINAL_GRACE_S = 300


def _reap_staging_sessions(server, now_ms: Optional[int] = None) -> None:
    """Evict stale/finished staging sessions and remove their staging dirs.

    * A session whose background import is still running is never touched.
    * A finished (completed/failed/cancelled) session is popped once it has been
      idle past ``_STAGING_TERMINAL_GRACE_S`` (leaving a window for a final
      status poll).
    * Any other session (e.g. opened but never committed) is popped once idle
      past ``_STAGING_SESSION_TTL_S``.

    Called opportunistically from the staging routes, so no background thread is
    needed. Safe to call frequently - it only touches disk when it evicts.
    """
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    for staging_id, session in list(server.staging_sessions.items()):
        task = session.get("task")
        status_value = (
            getattr(getattr(task, "status", None), "value", None)
            if task is not None
            else None
        )
        if status_value in ("pending", "running"):
            # Active import - never reap it out from under the running task.
            continue
        idle_ms = now_ms - int(session.get("last_update_epoch_ms") or 0)
        terminal = status_value in ("completed", "failed", "cancelled")
        if terminal and idle_ms > _STAGING_TERMINAL_GRACE_S * 1000:
            reason = f"finished import (status={status_value})"
        elif idle_ms > _STAGING_SESSION_TTL_S * 1000:
            reason = "idle TTL exceeded"
        else:
            continue
        staging_dir = session.get("staging_dir")
        if staging_dir and os.path.isdir(staging_dir):
            try:
                shutil.rmtree(staging_dir)
            except OSError as exc:
                logger.warning(
                    "Staging reaper: failed to remove dir %s for session %s: %s",
                    staging_dir,
                    staging_id,
                    exc,
                )
        server.staging_sessions.pop(staging_id, None)
        logger.info(
            "Staging reaper: evicted session %s (%s, idle=%.0fs)",
            staging_id,
            reason,
            idle_ms / 1000.0,
        )


def _file_failure_reason(exc: OSError | ValueError) -> str:
    """The sentence an import status gives for a file that raised *exc*."""
    if isinstance(exc, ValueError):
        return FILE_UNREADABLE_REASON
    return FILE_NOT_WRITTEN_REASON


def _relpath_folder(raw: str) -> str:
    """The folder a dropped file sat in, read from its ``relpath`` form field.

    ``relpath`` is the dropped entry's path as the browser reports it
    (``/holiday/beach/x.png``). The caller controls it, so it is only ever a
    label that groups a caption with the media beside it: it is never joined
    to a filesystem path, opened or stored. A value that climbs (a ``..``
    segment), carries a NUL or is overlong is refused rather than tidied,
    because a browser never sends one. A backslash is not a separator, so
    ``a\\b\\x.png`` is a file name at the top of the drop.

    Returns:
        The folder as a ``/``-joined label with no leading ``/``, or ``""``
        for a file at the top of the drop or one sent without a path.

    Raises:
        HTTPException: 400 ``invalid_relpath`` for a refused value.
    """
    if "\x00" in raw or len(raw) > _RELPATH_MAX_LEN or ".." in raw.split("/"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_relpath",
                "message": (
                    "Each relpath must be a path inside the drop of at most "
                    f"{_RELPATH_MAX_LEN} characters, with no '..' segment or "
                    "NUL character."
                ),
            },
        )
    return posixpath.dirname(posixpath.normpath(raw.lstrip("/") or "."))


def _zip_member_folder(upload_folder: str, member_name: str) -> str:
    """The folder label of a zip member: the zip's own folder in the drop,
    then the member's folder inside the archive.

    Like ``_relpath_folder`` this only groups captions with media and is
    never used as a path, so an odd member name is not refused here.
    """
    inner = posixpath.dirname(posixpath.normpath(member_name.lstrip("/") or "."))
    return posixpath.join(upload_folder, inner) if inner else upload_folder


class StagingOpenRequest(BaseModel):
    """Body for opening an async-import staging session."""

    model_config = ConfigDict(extra="allow")

    project_id: Optional[int] = None
    """Optional project every imported picture is added to on commit."""

    set_id: Optional[int] = None
    """Optional picture set every imported picture is added to on commit
    (a drop-to-set target). Independent of ``character_id``."""

    character_id: Optional[int] = None
    """Optional character every imported picture is associated with on commit
    (a drop-to-character target; deferred via ``pending_character_id`` until face
    extraction runs). Independent of ``set_id``."""

    total_files: Optional[int] = Field(None, ge=0)
    """Client-declared count of the media files and archives it will stream,
    caption ``.txt`` files not counted. Over ``_STAGING_MAX_FILES`` the open is
    refused (413); otherwise a hint for the progress UI / safe threshold, and
    the actual import uses whatever was streamed before commit."""


class StagingOpenResponse(BaseModel):
    """Response for a newly-opened staging session."""

    model_config = ConfigDict(extra="allow")

    staging_id: str
    """Opaque id for the staging session; used on every subsequent call."""

    safe_threshold: int
    """The declared file count at which the client may hand off to the safe
    (background) window; ``0`` when the client did not declare a total."""


class StagingRefusal(BaseModel):
    """Why staging refused one file."""

    name: str
    key: Optional[str]
    """The ``key`` form field sent with the file, or ``None``."""
    reason: Literal["unsupported", "empty", "unreadable", "cancelled"]
    """``unsupported``: not a picture, video, caption or zip, or a zip with no
    picture or video in it. ``empty``: the file has no bytes. ``unreadable``:
    the server could not read or store it, such as a damaged zip or a zip none
    of whose pictures or videos could be staged. ``cancelled``: the session
    stopped while a zip was being unpacked."""


class StagingFilesResponse(BaseModel):
    """Response after streaming one batch of files into a staging session."""

    model_config = ConfigDict(extra="allow")

    staging_id: str
    staged: int
    """Total files staged in this session so far. Counts a zip's files that could
    not be read, which the import then reports as failed."""

    received: list[str]
    """Original filenames accepted in this request (media files staged, zips
    extracted, and caption sidecars stored)."""

    skipped: list[str]
    """Filenames rejected in this request (unsupported extension / empty /
    unreadable)."""

    refused: list[StagingRefusal] = []
    """The same files as ``skipped``, in order, each with its ``key`` and why it
    was refused."""

    sidecars: int
    """Total ``.txt`` caption sidecars stored in this session so far."""


class StagingCommitResponse(BaseModel):
    """Response for the safe handoff to the background import task."""

    model_config = ConfigDict(extra="allow")

    staging_id: str
    task_id: str
    """Id of the background ``PictureImportTask`` finishing the import."""

    staged_count: int


class StagingOutcome(BaseModel):
    """What the import decided for one staged file (#2512)."""

    key: Optional[str] = None
    """The ``key`` form field the file was streamed with, or ``None``."""

    outcome: Literal["new", "duplicate", "scrapheaped", "failed"]

    picture_id: Optional[int] = None
    """The picture a duplicate or scrapheaped file matched, when known. A
    scrapheaped match is restored by the import."""


class StagingStatusResponse(BaseModel):
    """Progress/status for a staging session and its background import."""

    model_config = ConfigDict(extra="allow")

    staging_id: str
    stage: str
    """One of ``staging`` / ``committing`` / ``importing`` / ``completed`` /
    ``failed`` / ``cancelled``."""

    staged: int
    total: int
    processed: int
    task_id: Optional[str] = None
    imported_count: Optional[int] = None
    """Staged files that became new pictures."""

    duplicate_count: Optional[int] = None
    """Staged files whose content is already in the vault as a LIVE picture
    (including a second copy inside this same batch)."""

    scrapheaped_count: Optional[int] = None
    """Staged files whose content matched a picture in the Scrapheap.

    Not imported again: the import restores the picture instead, so a re-import
    brings it back rather than writing a second copy. Counted per FILE, so
    ``imported + duplicate + scrapheaped + failed + cancelled == total``.
    """

    scrapheaped_picture_ids: Optional[list[int]] = None
    """Distinct pictures behind ``scrapheaped_count`` that the import restored
    from the Scrapheap, per PICTURE, so several incoming copies of one content
    name its id once."""

    failed_count: Optional[int] = None
    """Staged files that could not be hashed or ingested."""

    cancelled_count: Optional[int] = None
    """Staged files never reached because the import was cancelled. Present so
    the buckets still sum to ``total`` on a cancelled run."""

    error: Optional[str] = None

    outcomes: list[StagingOutcome] = []
    """Per-file outcomes the import has decided so far, in the order it decided
    them, starting at the ``outcomes_from`` the caller asked for. Each is
    ``{"key", "outcome", "picture_id"}``: ``key`` is the ``key`` form field the
    file was streamed with (``None`` when the client sent none; every entry
    extracted from one zip shares the zip's key), ``outcome`` is one of
    ``new`` (imported when the run commits), ``duplicate``, ``scrapheaped`` or
    ``failed``, and ``picture_id`` names the picture a duplicate or scrapheaped
    file matched (``None`` for a repeat inside the same batch, whose twin is
    not inserted yet). Files a cancelled run never reached have no entry. This
    is what lets the grid mark each arriving tile as it is checked instead of
    reporting one total at the end (#2512)."""


class ImportStartResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    task_id: str


class ImportResultEntry(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    """``success`` (a new picture), ``duplicate`` (content already live in the
    vault), ``scrapheaped`` (content matched a picture in the Scrapheap: not
    imported again, the picture is restored instead), or ``failed`` (the file
    could not be imported and was left out; the rest of the upload imports)."""

    picture_id: Optional[int] = None
    file: Optional[str] = None
    """The picture's stored path, or for a ``failed`` entry the uploaded file
    name."""

    error: Optional[str] = None
    """Why a ``failed`` file could not be imported."""


class ImportStatusResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    stage: str
    total: int
    processed: int
    progress: float
    results: Optional[list[ImportResultEntry]] = None
    imported_count: Optional[int] = None
    """Files that became new pictures. Set once the import completes."""

    duplicate_count: Optional[int] = None
    """Files whose content is already in the vault as a LIVE picture."""

    scrapheaped_count: Optional[int] = None
    """Files whose content matched a picture in the Scrapheap.

    Counted per FILE, so ``imported_count + duplicate_count +
    scrapheaped_count + failed_count == total``. These files were not imported
    again (that would double the bytes on disk and refill the duplicate queue);
    the import restored the matching picture instead.
    """

    failed_count: Optional[int] = None
    """Files left out because they could not be imported, each with a
    ``failed`` entry in ``results``. When every file fails, the import's
    ``status`` is ``failed`` instead."""

    scrapheaped_picture_ids: Optional[list[int]] = None
    """Distinct pictures behind ``scrapheaped_count`` that the import restored.

    Per PICTURE, not per file: several incoming copies of the same content name
    one id once.
    """

    error: Optional[str] = None


def register_routes(router, server):
    @router.post(
        "/pictures/import",
        summary="Import media files",
        description="Starts an asynchronous import of uploaded image/video files (or zip contents) and returns a task id.",
        response_model=ImportStartResponse,
    )
    async def import_pictures(
        request: Request,
        file: list[UploadFile] = File(None),
        project_id: int | None = Form(None),
    ):
        # Capture the originating tab's client id synchronously, at request
        # entry. The import runs on a detached executor thread where the origin
        # contextvar is dead, so we stash this on the task record and carry it
        # explicitly into the PICTURE_IMPORTED event below.
        origin_client_id = getattr(request.state, "origin_client_id", None)
        # Who is importing, for the operation-log entry of any Scrapheap match
        # this import restores. Read here for the same reason as above.
        restore_context = operation_log_service.request_context(request)
        _MAX_UPLOAD_BYTES = 20 * 1024**3  # 20 GB per uploaded file / zip
        _MAX_ZIP_ENTRIES = 50_000  # max files inside a zip
        _MAX_ZIP_DECOMPRESSED_BYTES = 50 * 1024**3  # 50 GB total decompressed

        face_worker_problem = server.vault.worker_unavailable_reason(
            TaskType.FACE_EXTRACTION
        )
        if face_worker_problem:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot import: {face_worker_problem}.",
            )

        # The same fail-fast the staging path runs. Without it a project id that
        # does not exist here reaches the membership INSERT *after* every file
        # has been imported and committed, where it surfaces as a raw SQLite
        # FOREIGN KEY error and the caller is told the whole import failed while
        # the pictures are in fact already in the vault. Ids go stale for real:
        # a ComfyUI graph stores the project as "<name> #<id>", so a replayed
        # workflow carries whatever id was current when it was authored.
        _validate_association_targets(None, None, project_id)

        dest_folder = server.vault.image_root
        logger.debug("Importing pictures to folder: " + str(dest_folder))
        os.makedirs(dest_folder, exist_ok=True)
        uploaded_files = []
        # Captions and media are paired by ``(folder, stem)``: a caption only
        # tags media with its stem in the same folder. A plain upload has no
        # folder; a zip member's folder is its directory inside the archive.
        uploaded_file_keys: list[tuple[str, str]] = []
        sidecar_text_by_key: dict[tuple[str, str], str] = {}
        allowed_caption_exts = {".txt"}
        if file is not None:
            for upload in file:
                if not upload.filename:
                    continue
                ext = os.path.splitext(upload.filename)[1].lower()
                if ext == ".zip":
                    # Work directly from the spooled temp file to avoid loading
                    # the entire archive as a bytes object in memory (which would
                    # require as much RAM as the zip is large, e.g. 16+ GB).
                    upload_file = upload.file
                    upload_file.seek(0, 2)
                    upload_size = upload_file.tell()
                    upload_file.seek(0)
                    if upload_size == 0:
                        continue
                    if upload_size > _MAX_UPLOAD_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail=(
                                f"Uploaded file '{upload.filename}' exceeds the "
                                f"{_MAX_UPLOAD_BYTES // 1024**3} GB limit."
                            ),
                        )
                    try:
                        with zipfile.ZipFile(upload_file) as zip_file:
                            entries = _zip_files(zip_file)
                            if len(entries) > _MAX_ZIP_ENTRIES:
                                raise HTTPException(
                                    status_code=413,
                                    detail=f"Zip '{upload.filename}' contains too many files (max {_MAX_ZIP_ENTRIES:,}).",
                                )
                            total_decompressed = sum(i.file_size for i in entries)
                            budget = _ZipReadBudget(
                                upload.filename or "upload",
                                total_bytes=_MAX_ZIP_DECOMPRESSED_BYTES,
                                per_member_bytes=_MAX_UPLOAD_BYTES,
                            )
                            if total_decompressed > _MAX_ZIP_DECOMPRESSED_BYTES:
                                raise HTTPException(
                                    status_code=413,
                                    detail=(
                                        f"Zip '{upload.filename}' decompressed size exceeds the "
                                        f"{_MAX_ZIP_DECOMPRESSED_BYTES // 1024**3} GB limit."
                                    ),
                                )
                            added = 0
                            for info in entries:
                                inner_ext = os.path.splitext(info.filename)[1].lower()
                                if (
                                    inner_ext not in STAGING_ALLOWED_MEDIA_EXTS
                                    and inner_ext not in allowed_caption_exts
                                ):
                                    continue
                                data = budget.read_member(zip_file, info)
                                if not data:
                                    continue
                                base_name = os.path.basename(info.filename)
                                sidecar_key = (
                                    _zip_member_folder("", info.filename),
                                    _normalise_sidecar_stem(base_name),
                                )
                                if inner_ext in allowed_caption_exts:
                                    sidecar_text_by_key.setdefault(
                                        sidecar_key,
                                        _decode_caption(data, info.filename),
                                    )
                                    continue
                                uploaded_files.append((data, inner_ext, base_name))
                                uploaded_file_keys.append(sidecar_key)
                                added += 1
                            if added == 0:
                                logger.warning(
                                    "No valid media files found in zip: %s",
                                    upload.filename,
                                )
                    except _ZIP_MEMBER_ERRORS as exc:
                        logger.error(
                            "Could not read zip file: %s: %s", upload.filename, exc
                        )
                        raise HTTPException(
                            status_code=400,
                            detail="Could not read the zip file",
                        ) from exc
                else:
                    # Non-zip files are typically small; buffer normally.
                    contents = await upload.read()
                    if not contents:
                        continue
                    if len(contents) > _MAX_UPLOAD_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail=(
                                f"Uploaded file '{upload.filename}' exceeds the "
                                f"{_MAX_UPLOAD_BYTES // 1024**3} GB limit."
                            ),
                        )
                    if ext in allowed_caption_exts:
                        sidecar_text_by_key.setdefault(
                            ("", _normalise_sidecar_stem(upload.filename)),
                            _decode_caption(contents, upload.filename),
                        )
                        continue
                    if ext not in STAGING_ALLOWED_MEDIA_EXTS:
                        logger.warning(
                            "Skipping file with unsupported extension: %s",
                            upload.filename,
                        )
                        continue
                    uploaded_files.append((contents, ext, upload.filename))
                    uploaded_file_keys.append(
                        ("", _normalise_sidecar_stem(upload.filename))
                    )
        else:
            logger.error("No files provided for import")
            raise HTTPException(status_code=400, detail="No image provided")

        if not uploaded_files:
            logger.error("No valid media files found for import")
            raise HTTPException(
                status_code=400,
                detail="No valid media files found for import",
            )

        total_import_bytes_log = sum(len(data) for data, *_ in uploaded_files)
        logger.info(
            "Import request received: files=%d, sidecar_txt=%d, project_id=%s, total_bytes=%d",
            len(uploaded_files),
            len(sidecar_text_by_key),
            project_id,
            total_import_bytes_log,
        )

        # Caption files are read only while the library's tags switch is on
        # (Settings, Libraries, Caption files): a ComfyUI save node writes its
        # prompt to a ``.txt`` beside the picture, and that is not a caption.
        caption_plan = caption_read_plan(server.vault.db)
        sidecar_tags_by_key: dict[tuple[str, str], list[str]] = {}
        if sidecar_text_by_key and not caption_plan.reads_tags:
            logger.info(
                "Import: %d caption file(s) not read; the library's caption "
                "tags switch is off",
                len(sidecar_text_by_key),
            )
        elif sidecar_text_by_key:
            # Only caption files named for a media file in the same folder are
            # read, by the library's tag suffix as on every other path.
            sidecar_tags_by_key, _ = _match_sidecar_tags(
                set(uploaded_file_keys),
                sidecar_text_by_key,
                caption_plan.tags_suffixes,
            )

        total_import_bytes = sum(len(data) for data, *_ in uploaded_files)
        free_bytes = shutil.disk_usage(dest_folder).free
        required_bytes = int(total_import_bytes * 1.1)  # 10% headroom
        if required_bytes > free_bytes:
            free_gb = free_bytes / 1024**3
            needed_gb = required_bytes / 1024**3
            raise HTTPException(
                status_code=507,
                detail=(
                    f"Not enough disk space. "
                    f"Import needs {needed_gb:.2f} GB (including 10% headroom) "
                    f"but only {free_gb:.2f} GB is available."
                ),
            )

        task_id = str(uuid.uuid4())
        now_ms = int(time.time() * 1000)
        # This route is the only one that adds tasks, so it drops the finished
        # ones once their client has had the grace to poll a last time.
        for old_id, old_task in list(server.import_tasks.items()):
            if (
                old_task["status"] != "in_progress"
                and now_ms - old_task["last_update_epoch_ms"]
                > _STAGING_TERMINAL_GRACE_S * 1000
            ):
                del server.import_tasks[old_id]
        server.import_tasks[task_id] = {
            "status": "in_progress",
            "stage": "queued",
            "total": len(uploaded_files),
            "processed": 0,
            "results": None,
            "error": None,
            "created_epoch_ms": now_ms,
            "last_update_epoch_ms": now_ms,
            "last_poll_log_epoch_ms": 0,
        }

        logger.info(
            "Import task queued: task_id=%s total=%d project_id=%s",
            task_id,
            len(uploaded_files),
            project_id,
        )

        def run_import_task(server, vault, background_lease):
            # Background lanes yield the CPU to the import while it runs
            # (#2842); see IMPORT_YIELD_LEASE_S.
            planner = getattr(vault, "_work_planner", None)
            yield_owner = f"import:{task_id}"
            try:
                if planner is not None:
                    planner.hold(yield_owner, IMPORT_YIELD_LEASE_S)
                    logger.info(
                        "import yield: holding background work (owner=%s task_id=%s)",
                        yield_owner,
                        task_id,
                    )
                task = server.import_tasks[task_id]

                def _mark_stage(stage: str, **extra):
                    task["stage"] = stage
                    task["last_update_epoch_ms"] = int(time.time() * 1000)
                    task.update(extra)
                    logger.info(
                        "Import task stage: task_id=%s stage=%s processed=%d/%d",
                        task_id,
                        stage,
                        int(task.get("processed") or 0),
                        int(task.get("total") or 0),
                    )

                _mark_stage("hash_and_write")

                def _on_picture_written():
                    task["processed"] = task.get("processed", 0) + 1
                    task["last_update_epoch_ms"] = int(time.time() * 1000)
                    if planner is not None:
                        planner.hold(yield_owner, IMPORT_YIELD_LEASE_S)

                # Upload index -> why that file could not be imported. The
                # other files of the upload still import.
                failed_errors: dict[int, str] = {}

                def _on_file_failed(index: int, exc: Exception):
                    failed_errors[index] = _file_failure_reason(exc)

                fingerprints, existing_map, scrapheaped_map, new_picture_map = (
                    _create_picture_imports(
                        SimpleNamespace(vault=vault),
                        uploaded_files,
                        dest_folder,
                        progress_callback=_on_picture_written,
                        on_file_failed=_on_file_failed,
                    )
                )
                if len(failed_errors) == len(uploaded_files):
                    # Nothing came in, so the import failed, and a caller that
                    # sends one file per import is told why.
                    reasons = "; ".join(
                        f"{uploaded_files[index][2]}: {reason}"
                        for index, reason in list(failed_errors.items())[:5]
                    )
                    raise RuntimeError(
                        f"None of the {len(uploaded_files)} file(s) could be "
                        f"imported: {reasons}"
                    )

                # Duplicates are instantly "processed" - credit them now so that
                # the progress bar stays accurate even when most files are dupes.
                # Scrapheap matches are equally instant and are counted in their
                # OWN bucket: they are neither imported nor ordinary duplicates.
                # Both are counted directly (one pass over fingerprints), never derived
                # by subtracting from the total.
                fresh_seen = set()
                duplicate_count_initial = 0
                for index, fingerprint in enumerate(fingerprints):
                    if index in failed_errors:
                        continue
                    if fingerprint in existing_map or fingerprint in fresh_seen:
                        duplicate_count_initial += 1
                    elif fingerprint not in scrapheaped_map:
                        fresh_seen.add(fingerprint)
                scrapheaped_count_initial = sum(
                    1 for fingerprint in fingerprints if fingerprint in scrapheaped_map
                )
                new_pictures = list(new_picture_map.values())
                task["processed"] = (
                    len(new_pictures)
                    + duplicate_count_initial
                    + scrapheaped_count_initial
                    + len(failed_errors)
                )
                task["last_update_epoch_ms"] = int(time.time() * 1000)

                _mark_stage(
                    "deduplicated",
                    duplicate_count_initial=duplicate_count_initial,
                    scrapheaped_count_initial=scrapheaped_count_initial,
                    new_count=len(new_pictures),
                )

                logger.debug(
                    f"Importing {len(new_pictures)} new pictures out of {len(uploaded_files)} uploaded."
                )

                if new_pictures:
                    _mark_stage("persisting_new_pictures")

                    def import_task(session):
                        # A file the library scan indexed while this import
                        # was still writing keeps the scan's row (§10).
                        fresh = import_dedup_service.insert_or_adopt_in_session(
                            session, new_pictures
                        )
                        for pic in fresh:
                            session.add(
                                Tag(tag=TAG_PENDING_SENTINEL, picture_id=pic.id)
                            )
                        session.commit()
                        for pic in fresh:
                            session.refresh(pic)
                        return new_pictures

                    new_pictures = vault.db.run_task(import_task)
                    logger.debug(
                        f"Queuing likeness calculation for {len(new_pictures)} new pictures."
                    )
                else:
                    logger.warning(
                        "No new pictures to import; every file already matches a "
                        "live or scrapheaped picture."
                    )
                    new_pictures = []

                _mark_stage("building_results")
                results = []
                imported_count = 0
                duplicate_count = 0
                scrapheaped_count = 0
                failed_count = 0
                picture_id_sidecar_tags: dict[int, set[str]] = defaultdict(set)
                duplicate_picture_id_set: set[int] = set()
                # Distinct scrapheaped pictures this import restores. Several
                # incoming files can match the SAME scrapheaped picture: the
                # count is per FILE (so the buckets sum to the file total) while
                # this list is per PICTURE (how many rows come back).
                scrapheaped_picture_ids: list[int] = []
                seen_scrapheaped_ids: set[int] = set()
                seen_new_fingerprints = set()
                index = -1
                for sidecar_key, _, fingerprint in zip(
                    uploaded_file_keys, uploaded_files, fingerprints
                ):
                    index += 1
                    # Four disjoint outcomes per uploaded file. `existing_map`
                    # and `scrapheaped_map` are disjoint by construction (a live
                    # row outranks a soft-deleted one for the same hash), and a
                    # failed file is in neither, so the branches below cannot
                    # double-count.
                    if index in failed_errors:
                        results.append(
                            {
                                "status": "failed",
                                "picture_id": None,
                                "file": uploaded_files[index][2],
                                "error": failed_errors[index],
                            }
                        )
                        failed_count += 1
                        continue
                    if fingerprint in existing_map:
                        pic = existing_map[fingerprint]
                        results.append(
                            {
                                "status": "duplicate",
                                "picture_id": pic.id,
                                "file": pic.file_path,
                            }
                        )
                        duplicate_count += 1
                        if pic.id is not None:
                            duplicate_picture_id_set.add(pic.id)
                    elif fingerprint in scrapheaped_map:
                        pic = scrapheaped_map[fingerprint]
                        results.append(
                            {
                                "status": "scrapheaped",
                                "picture_id": pic.id,
                                "file": pic.file_path,
                            }
                        )
                        scrapheaped_count += 1
                        if pic.id is not None and pic.id not in seen_scrapheaped_ids:
                            seen_scrapheaped_ids.add(pic.id)
                            scrapheaped_picture_ids.append(pic.id)
                    elif fingerprint not in seen_new_fingerprints:
                        pic = new_picture_map[fingerprint]
                        results.append(
                            {
                                "status": "success",
                                "picture_id": pic.id,
                                "file": pic.file_path,
                            }
                        )
                        imported_count += 1
                        seen_new_fingerprints.add(fingerprint)
                    else:
                        # A byte-identical repeat inside this upload maps to the
                        # one row created for its first occurrence.
                        pic = new_picture_map[fingerprint]
                        results.append(
                            {
                                "status": "duplicate",
                                "picture_id": pic.id,
                                "file": pic.file_path,
                            }
                        )
                        duplicate_count += 1
                        if pic.id is not None:
                            duplicate_picture_id_set.add(pic.id)

                    if (
                        pic.id is not None
                        and sidecar_tags_by_key.get(sidecar_key)
                        # A restored match comes back as it was: its tags are
                        # not replaced (it may sit in a locked set).
                        and fingerprint not in scrapheaped_map
                    ):
                        picture_id_sidecar_tags[pic.id].update(
                            sidecar_tags_by_key[sidecar_key]
                        )

                if duplicate_count:
                    logger.warning(
                        "Import completed with %d duplicate(s) out of %d file(s).",
                        duplicate_count,
                        len(uploaded_files),
                    )
                if scrapheaped_picture_ids:
                    matched_ids = scrapheaped_picture_ids
                    # Report what was restored, not what matched: a match the
                    # retention sweep purged meanwhile did not come back.
                    scrapheaped_picture_ids = scrapheap_service.restore_pictures(
                        vault, matched_ids, **restore_context
                    )
                    logger.info(
                        "Import task %s: %d file(s) out of %d matched "
                        "scrapheaped picture(s) %s; restored %s instead of "
                        "importing a second copy.",
                        task_id,
                        scrapheaped_count,
                        len(uploaded_files),
                        matched_ids,
                        scrapheaped_picture_ids,
                    )
                if failed_count:
                    logger.warning(
                        "Import task %s left out %d file(s) out of %d that could "
                        "not be imported.",
                        task_id,
                        failed_count,
                        len(uploaded_files),
                    )
                bucket_total = (
                    imported_count + duplicate_count + scrapheaped_count + failed_count
                )
                if bucket_total != len(uploaded_files):
                    # The four buckets are the whole story of this import; a
                    # mismatch means the summary the user reads is wrong, so say
                    # so loudly rather than let a silently-lossy count ship.
                    logger.error(
                        "Import task %s bucket arithmetic is inconsistent: "
                        "imported=%d + duplicate=%d + scrapheaped=%d + failed=%d "
                        "= %d, but %d file(s) were uploaded.",
                        task_id,
                        imported_count,
                        duplicate_count,
                        scrapheaped_count,
                        failed_count,
                        bucket_total,
                        len(uploaded_files),
                    )
                server.import_tasks[task_id]["results"] = results
                server.import_tasks[task_id]["processed"] = len(uploaded_files)
                server.import_tasks[task_id]["imported_count"] = imported_count
                server.import_tasks[task_id]["duplicate_count"] = duplicate_count
                server.import_tasks[task_id]["scrapheaped_count"] = scrapheaped_count
                server.import_tasks[task_id]["failed_count"] = failed_count
                server.import_tasks[task_id]["scrapheaped_picture_ids"] = (
                    scrapheaped_picture_ids
                )
                server.import_tasks[task_id]["last_update_epoch_ms"] = int(
                    time.time() * 1000
                )
                # Only apply import context to pictures that were actually
                # touched by this request (one results row per uploaded file).
                # Restored Scrapheap matches come back as they were, as on the
                # staging path: no new project, no "added" announcement.
                all_imported_ids = list(
                    dict.fromkeys(
                        entry.get("picture_id")
                        for entry in results
                        if entry.get("picture_id") is not None
                        and entry.get("status") != "scrapheaped"
                    )
                )

                if picture_id_sidecar_tags:
                    _mark_stage("applying_sidecar_tags")

                    def apply_sidecar_tags(
                        session,
                        mapping: dict[int, set[str]],
                        replace_ids: set[int],
                    ):
                        if not mapping:
                            return []
                        # A picture in a locked set keeps its tags.
                        locked = locked_picture_ids(session, mapping.keys())
                        pics = session.exec(
                            select(Picture)
                            .where(Picture.id.in_(list(mapping.keys() - locked)))
                            .where(Picture.deleted.is_(False))
                        ).all()
                        changed_ids = []
                        replaced_ids = []
                        with invalidate_on_anomaly_change(
                            session,
                            [pic.id for pic in pics],
                            context="upload sidecar tags",
                        ):
                            for pic in pics:
                                tag_values = mapping.get(pic.id) or set()
                                if not tag_values:
                                    continue
                                existing_values = {
                                    (row[0] if isinstance(row, tuple) else row or "")
                                    .strip()
                                    .lower()
                                    for row in session.exec(
                                        select(Tag.tag).where(Tag.picture_id == pic.id)
                                    ).all()
                                }
                                changed = False
                                if pic.id in replace_ids:
                                    # For duplicate imports with sidecar captions,
                                    # replace old tags with sidecar-provided tags.
                                    replace_tags_from_caption_file(
                                        session,
                                        pic.id,
                                        sorted(tag_values),
                                        keep_pending=caption_plan.tagger_adds_to_captions,
                                    )
                                    replaced_ids.append(pic.id)
                                    changed = True
                                else:
                                    # The tagger also runs on a captioned
                                    # picture when the library says so: its
                                    # pending sentinel stays.
                                    if not caption_plan.tagger_adds_to_captions and any(
                                        is_tag_sentinel(v) for v in existing_values
                                    ):
                                        session.exec(
                                            delete(Tag).where(
                                                Tag.picture_id == pic.id,
                                                Tag.tag.like(
                                                    TAG_SENTINEL_LIKE_PATTERN,
                                                    escape=TAG_SENTINEL_ESCAPE_CHAR,
                                                ),
                                            )
                                        )
                                        # The flush hook does not see a Core
                                        # delete, and a picture that already
                                        # has every caption tag gets none added.
                                        session.exec(
                                            update(Picture)
                                            .where(Picture.id == pic.id)
                                            .values(metadata_hash=None)
                                        )
                                        changed = True
                                    for tag_value in sorted(tag_values):
                                        if tag_value in existing_values:
                                            continue
                                        session.add(
                                            Tag(
                                                tag=tag_value,
                                                picture_id=pic.id,
                                                source=TAG_SOURCE_HUMAN,
                                            )
                                        )
                                        changed = True
                                if changed:
                                    changed_ids.append(pic.id)
                        session.commit()
                        vault.db.tag_resets.mark_reset(replaced_ids)
                        return changed_ids

                    tagged_ids = vault.db.run_task(
                        apply_sidecar_tags,
                        picture_id_sidecar_tags,
                        duplicate_picture_id_set,
                    )
                    if tagged_ids:
                        vault.notify(EventType.CHANGED_TAGS, tagged_ids)

                if all_imported_ids:
                    _mark_stage("finalizing_import_context")
                    # The workers find the new pictures themselves. A vault can
                    # lack an engine (a library switch whose build failed keeps
                    # the library open), and its model workers stay idle until
                    # one is built, so an import that brought pictures in
                    # builds it.
                    if new_pictures:
                        vault.ensure_ready()

                    def apply_import_context(
                        session,
                        ids: list[int],
                        project_id_value: int | None,
                    ):
                        if not ids:
                            return []
                        now = datetime.now(timezone.utc)
                        pics = session.exec(
                            select(Picture).where(Picture.id.in_(ids))
                        ).all()
                        updated = []
                        for pic in pics:
                            if pic.imported_at is None:
                                pic.imported_at = now
                            if project_id_value is not None:
                                member = session.exec(
                                    select(PictureProjectMember).where(
                                        PictureProjectMember.picture_id == pic.id,
                                        PictureProjectMember.project_id
                                        == project_id_value,
                                    )
                                ).first()
                                if member is None:
                                    session.add(
                                        PictureProjectMember(
                                            picture_id=pic.id,
                                            project_id=project_id_value,
                                        )
                                    )
                                pic.project_id = project_id_value
                            session.add(pic)
                            updated.append(pic.id)
                        session.commit()
                        return updated

                    imported_ids = vault.db.run_task(
                        apply_import_context,
                        all_imported_ids,
                        project_id,
                    )
                    vault.notify(
                        EventType.CHANGED_PICTURES,
                        {
                            "picture_ids": imported_ids or [],
                            "source": "ui" if origin_client_id else "external",
                            "origin_client_id": origin_client_id,
                            "change_kind": "added",
                        },
                    )
                    if imported_ids:
                        # A genuine PixlStash tab attaches X-Client-Id (captured
                        # as origin_client_id); an external API client - e.g. a
                        # ComfyUI node POSTing generated output to
                        # /pictures/import - does not. Tag the former "ui" (slick
                        # in-place insert) and the latter "external" so an
                        # outside push raises the New-pictures pill instead of
                        # auto-inserting cards under the user.
                        import_source = "ui" if origin_client_id else "external"
                        vault.notify(
                            EventType.PICTURE_IMPORTED,
                            {
                                "ids": imported_ids,
                                "source": import_source,
                                "origin_client_id": origin_client_id,
                                "change_kind": "added",
                            },
                        )
                else:
                    vault.notify(
                        EventType.CHANGED_PICTURES,
                        {
                            "source": "ui" if origin_client_id else "external",
                            "origin_client_id": origin_client_id,
                            "change_kind": "updated",
                        },
                    )
                # Completed only after the announcements: a caller that polls
                # until then may watch for events of its own next. The
                # timestamp goes first: the next import drops a task that is no
                # longer in progress once it is past the grace.
                server.import_tasks[task_id]["last_update_epoch_ms"] = int(
                    time.time() * 1000
                )
                server.import_tasks[task_id]["status"] = "completed"
                server.import_tasks[task_id]["stage"] = "completed"
                logger.info("Import task completed: task_id=%s", task_id)
            except Exception as exc:
                server.import_tasks[task_id]["last_update_epoch_ms"] = int(
                    time.time() * 1000
                )
                server.import_tasks[task_id]["status"] = "failed"
                server.import_tasks[task_id]["stage"] = "failed"
                server.import_tasks[task_id]["error"] = str(exc)
                logger.error(f"Import task {task_id} failed: {exc}")
            finally:
                if planner is not None:
                    planner.release(yield_owner)
                    logger.info("import yield: released (owner=%s)", yield_owner)
                server.library_coordinator.release_read(background_lease)

        # Schedule independently from the ASGI/event-loop lifecycle. Using
        # BackgroundTasks would tie the work to the response and a default
        # executor Future can be cancelled while its thread keeps running at
        # event-loop shutdown. The worker itself owns and finally releases the
        # extra library lease, so a switch cannot retire its vault underneath
        # it.
        background_lease = server.library_coordinator.acquire_read()
        if background_lease is None:
            server.import_tasks[task_id]["status"] = "failed"
            server.import_tasks[task_id]["stage"] = "failed"
            server.import_tasks[task_id]["error"] = "Library is unavailable."
            raise HTTPException(
                status_code=503,
                detail="Library is switching or unavailable. Try again.",
            )
        server.import_tasks[task_id]["library_uuid"] = background_lease.library_uuid
        server.import_tasks[task_id]["generation"] = background_lease.generation
        try:
            worker = threading.Thread(
                target=run_import_task,
                args=(server, background_lease.vault, background_lease),
                daemon=True,
            )
            worker.start()
        except Exception as exc:
            server.library_coordinator.release_read(background_lease)
            server.import_tasks[task_id]["status"] = "failed"
            server.import_tasks[task_id]["stage"] = "failed"
            server.import_tasks[task_id]["error"] = str(exc)
            logger.error(
                "Import task %s could not start its worker: %s",
                task_id,
                exc,
                exc_info=True,
            )
            raise
        return {"task_id": task_id}

    @router.get(
        "/pictures/import/status",
        summary="Get import job status",
        description="Returns progress and result information for a previously started import task.",
        response_model=ImportStatusResponse,
    )
    def import_status(request: Request, task_id: str):
        task = server.import_tasks.get(task_id)
        lease = getattr(request.state, "library_lease", None)
        if (
            not task
            or lease is None
            or task.get("library_uuid") != lease.library_uuid
            or task.get("generation") != lease.generation
        ):
            raise HTTPException(status_code=404, detail="Task not found")

        now_ms = int(time.time() * 1000)
        last_poll_log_epoch_ms = int(task.get("last_poll_log_epoch_ms") or 0)
        if (
            task.get("status") == "in_progress"
            and now_ms - last_poll_log_epoch_ms >= 10_000
        ):
            task["last_poll_log_epoch_ms"] = now_ms
            created_ms = int(task.get("created_epoch_ms") or now_ms)
            elapsed_s = max(0.0, (now_ms - created_ms) / 1000.0)
            logger.info(
                "Import task heartbeat: task_id=%s stage=%s processed=%d/%d elapsed=%.1fs",
                task_id,
                task.get("stage", "unknown"),
                int(task.get("processed") or 0),
                int(task.get("total") or 0),
                elapsed_s,
            )

        total = task.get("total") or 0
        processed = task.get("processed") or 0
        progress = (processed / total * 100.0) if total else 0.0

        payload = {
            "status": task["status"],
            "stage": task.get("stage", "unknown"),
            "total": total,
            "processed": processed,
            "progress": progress,
        }
        if task["status"] == "completed":
            payload["results"] = task.get("results") or []
            # The four disjoint buckets, each counted directly while the results
            # were built: never derived from the total by subtraction.
            payload["imported_count"] = task.get("imported_count")
            payload["duplicate_count"] = task.get("duplicate_count")
            payload["scrapheaped_count"] = task.get("scrapheaped_count")
            payload["failed_count"] = task.get("failed_count")
            payload["scrapheaped_picture_ids"] = (
                task.get("scrapheaped_picture_ids") or []
            )
        if task["status"] == "failed":
            payload["error"] = task.get("error")
        return payload

    # ------------------------------------------------------------------ #
    # Async streaming-staging import (#459)                               #
    #                                                                     #
    # Phase A (unsafe, tab must stay open): open a staging session, then  #
    # stream files into it. Phase B (safe, tab may close): commit hands   #
    # off to a background PictureImportTask on the shared TaskRunner,      #
    # whose progress surfaces in the task manager. All four mutating      #
    # routes are OWNER_ONLY (streaming client-provided bytes into the      #
    # vault - NOT a host-filesystem read), mirroring POST /pictures/import.#
    # ------------------------------------------------------------------ #

    def _staging_base_dir() -> str:
        path = os.path.join(server.vault.image_root, ".staging")
        if os.path.lexists(path) and (os.path.islink(path) or not os.path.isdir(path)):
            raise HTTPException(
                status_code=500,
                detail="The library staging path is not a trusted directory.",
            )
        makedirs_private(path)
        os.chmod(path, 0o700)
        return path

    def _get_session_or_404(request: Request, staging_id: str) -> dict:
        session = server.staging_sessions.get(staging_id)
        lease = getattr(request.state, "library_lease", None)
        if (
            session is None
            or lease is None
            or session.get("library_uuid") != lease.library_uuid
            or session.get("generation") != lease.generation
        ):
            raise HTTPException(status_code=404, detail="Staging session not found")
        return session

    def _validate_association_targets(set_id, character_id, project_id) -> None:
        """Fail fast if a drop-to-set / -character / -project target is invalid.

        A nonexistent set/character/project must error rather than silently
        no-op (or fail downstream after pictures are already imported), and a
        locked set must refuse new members (the same lock rule the add-to-set
        route enforces). Runs at open (on the drop) and again at commit.
        """

        def _check(session: Session):
            if set_id is not None:
                picture_set = session.get(PictureSet, set_id)
                if picture_set is None:
                    return ("set_missing", None)
                if set_id in locked_set_ids(session, [set_id]):
                    return ("set_locked", picture_set.name)
            if character_id is not None:
                if session.get(Character, character_id) is None:
                    return ("character_missing", None)
            if project_id is not None:
                if session.get(Project, project_id) is None:
                    return ("project_missing", None)
            return None

        outcome = server.vault.db.run_task(_check, priority=DBPriority.IMMEDIATE)
        if outcome is None:
            return
        kind, name = outcome
        if kind == "set_missing":
            raise HTTPException(
                status_code=404, detail=f"Picture set {set_id} not found"
            )
        if kind == "set_locked":
            raise HTTPException(
                status_code=409,
                detail=f"Picture set '{name}' is locked and cannot take new members",
            )
        if kind == "character_missing":
            raise HTTPException(
                status_code=404, detail=f"Character {character_id} not found"
            )
        if kind == "project_missing":
            raise HTTPException(
                status_code=404, detail=f"Project {project_id} not found"
            )

    @router.post(
        "/pictures/import/staging",
        summary="Open an async import staging session",
        description=(
            "Opens a staging session for the async streaming import (#459). "
            "Stream files into it with POST "
            "/pictures/import/staging/{staging_id}/files while the tab stays "
            "open, then hand off to the background import with "
            "POST /pictures/import/staging/{staging_id}/commit."
        ),
        response_model=StagingOpenResponse,
    )
    def open_staging_session(
        request: Request,
        payload: StagingOpenRequest = Body(default_factory=StagingOpenRequest),
    ):
        origin_client_id = getattr(request.state, "origin_client_id", None)
        lease = request.state.library_lease
        # Opportunistically evict stale/finished sessions before opening a new
        # one, so abandoned staging dirs never accumulate.
        _reap_staging_sessions(server)
        # Reject an invalid drop target up front (on the drop), before any files
        # are streamed - a nonexistent set/character/project must not silently
        # no-op or fail downstream after import.
        _validate_association_targets(
            payload.set_id, payload.character_id, payload.project_id
        )
        if (payload.total_files or 0) > _STAGING_MAX_FILES:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"An import of {payload.total_files:,} files exceeds the "
                    f"maximum of {_STAGING_MAX_FILES:,} files"
                ),
            )

        staging_id = str(uuid.uuid4())
        staging_dir = os.path.join(_staging_base_dir(), staging_id)
        try:
            os.makedirs(staging_dir, exist_ok=True)
        except OSError as exc:
            logger.error("Failed to create staging dir %s: %s", staging_dir, exc)
            raise HTTPException(
                status_code=500, detail="Could not create staging directory"
            ) from exc

        declared_total = int(payload.total_files or 0)
        now_ms = int(time.time() * 1000)
        server.staging_sessions[staging_id] = {
            "staging_id": staging_id,
            "stage": "staging",
            "staging_dir": staging_dir,
            "project_id": payload.project_id,
            "set_id": payload.set_id,
            "character_id": payload.character_id,
            "declared_total": declared_total,
            "staged_files": [],
            # (folder, stem) -> raw sidecar text, from .txt uploads and zip
            # .txt entries. The folder is a label from the upload's relpath
            # and the zip member's directory, never a filesystem path.
            "sidecar_text_by_key": {},
            "task": None,
            "task_id": None,
            "origin_client_id": origin_client_id,
            "library_uuid": lease.library_uuid,
            "generation": lease.generation,
            "error": None,
            "created_epoch_ms": now_ms,
            "last_update_epoch_ms": now_ms,
        }
        logger.info(
            "Staging session opened: staging_id=%s declared_total=%d project_id=%s "
            "set_id=%s character_id=%s",
            staging_id,
            declared_total,
            payload.project_id,
            payload.set_id,
            payload.character_id,
        )
        return {"staging_id": staging_id, "safe_threshold": declared_total}

    @router.post(
        "/pictures/import/staging/{staging_id}/files",
        summary="Stream files into a staging session",
        description=(
            "Streams one batch of media files into an open staging session. "
            "May be called repeatedly during the unsafe (tab-open) window. "
            "Unsupported or empty files are skipped and named in `skipped`; "
            "`refused` gives each one's `key` and why it was refused.\n\n"
            "Folders: send one optional `relpath` field per `file`, in the "
            "same order, with the path the file had in the drop "
            "(`/holiday/x.png`). It only pairs a `.txt` caption with the media "
            "of the same name in the same folder; the staged file is still "
            "named by the server. Without it every file counts as the top of "
            "the drop. A relpath with a `..` segment, a NUL or over 4096 "
            "characters gets 400 `invalid_relpath` and stages nothing."
        ),
        response_model=StagingFilesResponse,
    )
    async def stage_files(
        request: Request,
        staging_id: str,
        file: list[UploadFile] = File(None),
        key: list[str] = Form(None),
        relpath: list[str] = Form(None),
    ):
        session = _get_session_or_404(request, staging_id)
        if session["stage"] != "staging":
            raise HTTPException(
                status_code=409,
                detail=(
                    "Staging session is no longer accepting files "
                    f"(stage={session['stage']})"
                ),
            )
        if not file:
            raise HTTPException(status_code=400, detail="No files provided")

        staging_dir = session["staging_dir"]
        staged_files: list[dict] = session["staged_files"]
        sidecar_text_by_key: dict[tuple[str, str], str] = session["sidecar_text_by_key"]
        received: list[str] = []
        skipped: list[str] = []
        refused: list[dict] = []
        # The client's own handle for each file, sent as one ``key`` field per
        # ``file`` in the same order. Carried onto the staged entry so the
        # import can say which file each outcome belongs to (#2512). Optional:
        # a caller that sends none gets ``None`` keys.
        keys: list[str] = list(key or [])
        current_key: Optional[str] = None
        # The folder each file sat in, from one ``relpath`` field per ``file``
        # in the same order; a file without one is at the top of the drop.
        # Every value is checked before anything is written.
        folders = [_relpath_folder(value) for value in relpath or []]
        folders += [""] * (len(file) - len(folders))
        current_folder = ""

        def _refuse(name: str, reason: str) -> None:
            """Name a refused file in ``skipped``, and why in ``refused``."""
            skipped.append(name)
            refused.append({"name": name, "key": current_key, "reason": reason})

        def _check_file_limit(adding: int = 1) -> None:
            """Refuse more staged files than one session may hold."""
            if len(staged_files) + adding > _STAGING_MAX_FILES:
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"Staging session exceeds the maximum of "
                        f"{_STAGING_MAX_FILES:,} files"
                    ),
                )

        def _stage_media_bytes(data: bytes, ext: str, original_name: str) -> bool:
            """Write already-read media bytes into the staging dir (zip entries)."""
            if not data:
                return False
            _check_file_limit()
            dest_path = os.path.join(staging_dir, f"{uuid.uuid4()}{ext}")
            try:
                with open(dest_path, "wb") as out:
                    out.write(data)
            except OSError as exc:
                logger.error(
                    "Staging %s: failed to write extracted file %s: %s",
                    staging_id,
                    original_name,
                    exc,
                )
                return False
            staged_files.append(
                {
                    "file_path": dest_path,
                    "original_file_name": os.path.basename(original_name),
                    "client_key": current_key,
                    "sidecar_folder": _zip_member_folder(current_folder, original_name),
                }
            )
            return True

        def _stage_zip_entries(upload_file, zip_name: str) -> Optional[str]:
            """Extract a zip's media and sidecar entries into the staging dir.

            Runs on a worker thread. Stops early when the session is cancelled
            meanwhile, and removes the staging dir itself: the cancel's own
            rmtree can lose the race with a file written as it ran.

            An entry that cannot be read or written does not stop the others. It
            is staged without a file, which the import counts as failed.

            Returns:
                ``None`` when at least one media entry was staged, else why
                the zip is refused: ``cancelled``, ``unsupported`` when it
                holds no picture or video, or ``unreadable`` when none of the
                ones it holds could be staged.
            """
            with zipfile.ZipFile(upload_file) as zip_file:
                entries = _zip_files(zip_file)
                if len(entries) > _STAGING_MAX_ZIP_ENTRIES:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"Zip '{zip_name}' contains too many "
                            f"files (max {_STAGING_MAX_ZIP_ENTRIES:,})."
                        ),
                    )
                if (
                    sum(i.file_size for i in entries)
                    > _STAGING_MAX_ZIP_DECOMPRESSED_BYTES
                ):
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"Zip '{zip_name}' decompressed size "
                            f"exceeds the "
                            f"{_STAGING_MAX_ZIP_DECOMPRESSED_BYTES // 1024**3}"
                            " GB limit."
                        ),
                    )
                budget = _ZipReadBudget(
                    zip_name,
                    total_bytes=_STAGING_MAX_ZIP_DECOMPRESSED_BYTES,
                    per_member_bytes=_STAGING_MAX_FILE_BYTES,
                )
                added = 0
                unreadable: list[str] = []
                for info in entries:
                    if session["stage"] != "staging":
                        logger.info(
                            "Staging %s: stopped extracting %s after %d entries "
                            "(stage=%s)",
                            staging_id,
                            zip_name,
                            added,
                            session["stage"],
                        )
                        if os.path.isdir(staging_dir):
                            try:
                                shutil.rmtree(staging_dir)
                            except OSError as exc:
                                logger.warning(
                                    "Staging %s: failed to remove %s after the "
                                    "session stopped; its files stay on disk: %s",
                                    staging_id,
                                    staging_dir,
                                    exc,
                                )
                        return "cancelled"
                    # Still busy: an hour-long unpack must not read as idle to
                    # the reaper.
                    session["last_update_epoch_ms"] = int(time.time() * 1000)
                    inner_ext = os.path.splitext(info.filename)[1].lower()
                    base_name = os.path.basename(info.filename)
                    is_caption = inner_ext in STAGING_ALLOWED_CAPTION_EXTS
                    if not is_caption and inner_ext not in STAGING_ALLOWED_MEDIA_EXTS:
                        continue
                    try:
                        data = budget.read_member(zip_file, info)
                    except _ZIP_MEMBER_ERRORS as exc:
                        logger.error(
                            "Staging %s: could not read %s in zip %s: %s",
                            staging_id,
                            info.filename,
                            zip_name,
                            exc,
                        )
                        unreadable.append(info.filename)
                        continue
                    if is_caption:
                        if data:
                            sidecar_text_by_key.setdefault(
                                (
                                    _zip_member_folder(current_folder, info.filename),
                                    _normalise_sidecar_stem(base_name),
                                ),
                                _decode_caption(data, info.filename),
                            )
                        continue
                    if _stage_media_bytes(data, inner_ext, info.filename):
                        added += 1
                    else:
                        unreadable.append(info.filename)
            if not added:
                logger.warning(
                    "Staging %s: no valid media in zip %s (%d unreadable entries)",
                    staging_id,
                    zip_name,
                    len(unreadable),
                )
                return "unreadable" if unreadable else "unsupported"
            _check_file_limit(len(unreadable))
            staged_files.extend(
                {
                    "file_path": None,
                    "original_file_name": os.path.basename(name),
                    "client_key": current_key,
                    "sidecar_folder": _zip_member_folder(current_folder, name),
                }
                for name in unreadable
            )
            return None

        for upload_index, upload in enumerate(file):
            if session["stage"] != "staging":
                # Cancelled meanwhile (a zip's unpack noticed and removed the
                # dir): the rest of this request has nowhere to go.
                logger.info(
                    "Staging %s: session stopped (stage=%s); skipping the "
                    "request's remaining %d upload(s)",
                    staging_id,
                    session["stage"],
                    len(file) - upload_index,
                )
                break
            current_key = keys[upload_index] if upload_index < len(keys) else None
            current_folder = folders[upload_index]
            if not upload.filename:
                continue
            ext = os.path.splitext(upload.filename)[1].lower()

            # --- Caption sidecar (.txt): stored by folder and stem, matched to
            # an image at commit; mirrors the one-shot import's
            # sidecar_text_by_key. ---
            if ext in STAGING_ALLOWED_CAPTION_EXTS:
                try:
                    await upload.seek(0)
                    raw = await upload.read()
                    sidecar_text_by_key.setdefault(
                        (current_folder, _normalise_sidecar_stem(upload.filename)),
                        _decode_caption(raw, upload.filename),
                    )
                    received.append(upload.filename)
                except Exception as exc:
                    logger.warning(
                        "Staging %s: failed to read sidecar %s: %s",
                        staging_id,
                        upload.filename,
                        exc,
                    )
                    _refuse(upload.filename, "unreadable")
                continue

            # --- Zip archive: extract server-side into the staging area,
            # mirroring the one-shot import's zip handling (media entries staged,
            # .txt entries stored as sidecars, same entry/size guards). ---
            if ext == ".zip":
                try:
                    await upload.seek(0)
                    upload_file = upload.file
                    upload_file.seek(0, 2)
                    upload_size = upload_file.tell()
                    upload_file.seek(0)
                    if upload_size == 0:
                        _refuse(upload.filename, "empty")
                        continue
                    if upload_size > _STAGING_MAX_FILE_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail=(
                                f"Zip '{upload.filename}' exceeds the "
                                f"{_STAGING_MAX_FILE_BYTES // 1024**3} GB limit"
                            ),
                        )
                    # Unpacking a multi-GB archive takes minutes. Run it off the
                    # event loop, or every other request (the grid, the status
                    # poll, the WebSocket) freezes until it is done.
                    reason = await asyncio.to_thread(
                        _stage_zip_entries, upload_file, upload.filename
                    )
                    if reason is None:
                        received.append(upload.filename)
                    else:
                        _refuse(upload.filename, reason)
                except HTTPException:
                    raise
                except _ZIP_MEMBER_ERRORS as exc:
                    logger.error(
                        "Staging %s: could not read zip file %s: %s",
                        staging_id,
                        upload.filename,
                        exc,
                    )
                    _refuse(upload.filename, "unreadable")
                continue

            # --- Plain media: stream to disk to avoid buffering a large file. ---
            if ext not in STAGING_ALLOWED_MEDIA_EXTS:
                logger.warning(
                    "Staging %s: skipping unsupported file %s",
                    staging_id,
                    upload.filename,
                )
                _refuse(upload.filename, "unsupported")
                continue
            _check_file_limit()
            dest_name = f"{uuid.uuid4()}{ext}"
            dest_path = os.path.join(staging_dir, dest_name)
            written = 0
            try:
                await upload.seek(0)
                with open(dest_path, "wb") as out:
                    while True:
                        chunk = await upload.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > _STAGING_MAX_FILE_BYTES:
                            raise HTTPException(
                                status_code=413,
                                detail=(
                                    f"File '{upload.filename}' exceeds the "
                                    f"{_STAGING_MAX_FILE_BYTES // 1024**3} GB limit"
                                ),
                            )
                        out.write(chunk)
            except HTTPException:
                if os.path.isfile(dest_path):
                    try:
                        os.remove(dest_path)
                    except OSError as exc:
                        logger.warning(
                            "Staging %s: failed to clean up rejected file %s: %s",
                            staging_id,
                            dest_path,
                            exc,
                        )
                raise
            except Exception as exc:
                logger.error(
                    "Staging %s: failed to write %s to %s: %s",
                    staging_id,
                    upload.filename,
                    dest_path,
                    exc,
                )
                _refuse(upload.filename, "unreadable")
                if os.path.isfile(dest_path):
                    try:
                        os.remove(dest_path)
                    except OSError as cleanup_exc:
                        logger.warning(
                            "Staging %s: failed to clean up partial file %s: %s",
                            staging_id,
                            dest_path,
                            cleanup_exc,
                        )
                continue
            if written == 0:
                _refuse(upload.filename, "empty")
                if os.path.isfile(dest_path):
                    try:
                        os.remove(dest_path)
                    except OSError as exc:
                        logger.warning(
                            "Staging %s: failed to remove empty file %s: %s",
                            staging_id,
                            dest_path,
                            exc,
                        )
                continue
            staged_files.append(
                {
                    "file_path": dest_path,
                    "original_file_name": os.path.basename(upload.filename),
                    "client_key": current_key,
                    "sidecar_folder": current_folder,
                }
            )
            received.append(upload.filename)

        session["last_update_epoch_ms"] = int(time.time() * 1000)
        logger.debug(
            "Staging %s: received %d, skipped %d, total staged %d, sidecars %d",
            staging_id,
            len(received),
            len(skipped),
            len(staged_files),
            len(sidecar_text_by_key),
        )
        return {
            "staging_id": staging_id,
            "staged": len(staged_files),
            "received": received,
            "skipped": skipped,
            "refused": refused,
            "sidecars": len(sidecar_text_by_key),
        }

    @router.post(
        "/pictures/import/staging/{staging_id}/commit",
        summary="Hand off a staging session to the background import",
        description=(
            "Closes the unsafe window and hands the staged files off to a "
            "background PictureImportTask on the shared task runner. The import "
            "completes server-side (the safe window); the tab may now close. "
            "Progress is reported via GET "
            "/pictures/import/staging/{staging_id}/status and the task manager."
        ),
        response_model=StagingCommitResponse,
    )
    def commit_staging_session(request: Request, staging_id: str):
        session = _get_session_or_404(request, staging_id)
        if session["stage"] != "staging":
            raise HTTPException(
                status_code=409,
                detail=f"Staging session already handed off (stage={session['stage']})",
            )
        # The checks below can outlast a proxy's or the client's timeout. A
        # poll meanwhile reads "committing", so a client whose commit got no
        # answer waits instead of taking it for one that never started and
        # discarding the files it hands off. A refused commit is put back, and
        # the status gives its reason to a client that never got the answer.
        session["stage"] = "committing"
        session.pop("error", None)
        try:
            return _hand_off_staging_session(request, session, staging_id)
        except HTTPException as exc:
            session["error"] = exc.detail
            raise
        finally:
            if session["stage"] == "committing":
                session["stage"] = "staging"

    def _hand_off_staging_session(request: Request, session: dict, staging_id: str):
        staged_files: list[dict] = session["staged_files"]
        if not staged_files:
            raise HTTPException(status_code=400, detail="No staged files to import")
        face_worker_problem = server.vault.worker_unavailable_reason(
            TaskType.FACE_EXTRACTION
        )
        if face_worker_problem:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot import: {face_worker_problem}.",
            )

        # Re-validate the drop target at handoff (it may have been deleted/locked
        # since open); still fail loudly rather than silently skip association.
        _validate_association_targets(
            session["set_id"], session["character_id"], session["project_id"]
        )

        # Resolve caption sidecars to their images by folder and basename stem,
        # parsing each via the one-shot import's tag rule (comma-separated tag
        # lists). A caption only matches an image in its own folder; one at the
        # top of the drop only matches an image there. Orphan sidecars (no
        # matching staged image) are logged and skipped, not applied.
        # Read only while the library's caption tags switch is on, as in the
        # one-shot import.
        sidecar_text_by_key: dict[tuple[str, str], str] = session["sidecar_text_by_key"]
        caption_plan = caption_read_plan(server.vault.db)
        sidecar_tags_by_key: dict[tuple[str, str], list[str]] = {}
        if sidecar_text_by_key and not caption_plan.reads_tags:
            logger.info(
                "Staging %s: %d caption file(s) not read; the library's "
                "caption tags switch is off",
                staging_id,
                len(sidecar_text_by_key),
            )
        elif sidecar_text_by_key:
            media_keys = {
                (
                    entry["sidecar_folder"],
                    _normalise_sidecar_stem(entry.get("original_file_name") or ""),
                )
                for entry in staged_files
            }
            sidecar_tags_by_key, read_keys = _match_sidecar_tags(
                media_keys, sidecar_text_by_key, caption_plan.tags_suffixes
            )
            for sidecar_key in sidecar_text_by_key.keys() - read_keys:
                logger.info(
                    "Staging %s: caption sidecar %r in folder %r has no "
                    "matching image under the library's tag suffix; skipping",
                    staging_id,
                    sidecar_key[1],
                    sidecar_key[0],
                )

        # Guard against committing more than the vault can hold. The background
        # import moves each staged file into the library, so the files need no
        # more room than they take already; the 10% is headroom for thumbnails
        # and the database.
        try:
            staged_bytes = sum(
                os.path.getsize(entry["file_path"])
                for entry in staged_files
                if entry.get("file_path") and os.path.isfile(entry["file_path"])
            )
            free_bytes = shutil.disk_usage(server.vault.image_root).free
            if int(staged_bytes * 0.1) > free_bytes:
                raise HTTPException(
                    status_code=507,
                    detail=(
                        "Not enough disk space to finish the import "
                        f"({staged_bytes / 1024**3:.2f} GB staged, "
                        f"{free_bytes / 1024**3:.2f} GB free)."
                    ),
                )
        except HTTPException:
            raise
        except OSError as exc:
            logger.warning(
                "Staging %s: disk-space check failed (proceeding): %s",
                staging_id,
                exc,
            )

        # The import holds the library until it settles, like the one-shot
        # import: a switch would otherwise stop it half way and delete the
        # staged files it had not reached.
        lease = server.library_coordinator.acquire_read()
        if lease is None:
            raise HTTPException(
                status_code=503,
                detail="Library is switching or unavailable. Try again.",
            )
        task = PictureImportTask(
            server.vault,
            list(staged_files),
            project_id=session["project_id"],
            set_id=session["set_id"],
            character_id=session["character_id"],
            sidecar_tags_by_key=sidecar_tags_by_key,
            tagger_adds_to_captions=caption_plan.tagger_adds_to_captions,
            staging_id=staging_id,
            staging_dir=session["staging_dir"],
            origin_client_id=session["origin_client_id"],
            restore_context=operation_log_service.request_context(request),
            library_lease_release=functools.partial(
                server.library_coordinator.release_read, lease
            ),
        )
        # Handed off before the submit: a cancel landing meanwhile must stop
        # this task, not discard the staging dir it is about to read.
        session["task"] = task
        session["stage"] = "importing"
        try:
            task_id = server.vault.submit_task(task)
        except Exception:
            # Never submitted: put the session back, or it reads as importing
            # for ever and a cancel stops a task nobody runs.
            session["task"] = None
            session["stage"] = "staging"
            task.release_library_lease()
            logger.exception("Staging %s: submitting the import failed", staging_id)
            raise
        if task_id is None:
            session["task"] = None
            session["stage"] = "staging"
            task.release_library_lease()
            raise HTTPException(status_code=503, detail="Task runner is not available")
        session["task_id"] = task_id
        session["last_update_epoch_ms"] = int(time.time() * 1000)
        logger.info(
            "Staging session committed: staging_id=%s task_id=%s staged_count=%d",
            staging_id,
            task_id,
            len(staged_files),
        )
        return {
            "staging_id": staging_id,
            "task_id": task_id,
            "staged_count": len(staged_files),
        }

    @router.delete(
        "/pictures/import/staging/{staging_id}",
        summary="Cancel a staging session",
        description=(
            "Before commit, discards the session and its streamed files. After "
            "commit, stops the background import at the next file: the pictures "
            "it already brought in are kept, the rest are dropped with the "
            "staging dir, and the import completes with them in "
            "``cancelled_count``. Poll the status for the outcome."
        ),
        response_model=StagingStatusResponse,
    )
    def cancel_staging_session(request: Request, staging_id: str):
        session = _get_session_or_404(request, staging_id)
        task = session.get("task")
        task_status = getattr(getattr(task, "status", None), "value", None)
        # A task that already ended has nothing to stop, polled or not.
        if (
            session["stage"] == "importing"
            and task is not None
            and task_status not in ("completed", "failed", "cancelled")
        ):
            # The task checks this between files and still inserts what it had
            # already copied in, so the import ends as ``completed``.
            task.on_cancel()
            session["last_update_epoch_ms"] = int(time.time() * 1000)
            logger.info(
                "Staging session import stopping: staging_id=%s task_id=%s",
                staging_id,
                session.get("task_id"),
            )
            return {
                "staging_id": staging_id,
                "stage": "importing",
                "staged": len(session.get("staged_files") or []),
                "total": int(getattr(task, "_total_count", 0) or 0),
                "processed": int(getattr(task, "_processed_count", 0) or 0),
                "task_id": session.get("task_id"),
            }
        if session["stage"] not in ("staging",):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot cancel a finished staging session "
                    f"(stage={session['stage']})"
                ),
            )
        staging_dir = session.get("staging_dir")
        if staging_dir and os.path.isdir(staging_dir):
            try:
                shutil.rmtree(staging_dir)
            except OSError as exc:
                logger.warning(
                    "Staging %s: failed to remove staging dir %s on cancel: %s",
                    staging_id,
                    staging_dir,
                    exc,
                )
        session["stage"] = "cancelled"
        session["last_update_epoch_ms"] = int(time.time() * 1000)
        server.staging_sessions.pop(staging_id, None)
        logger.info("Staging session cancelled: staging_id=%s", staging_id)
        return {
            "staging_id": staging_id,
            "stage": "cancelled",
            "staged": len(session.get("staged_files") or []),
            "total": len(session.get("staged_files") or []),
            "processed": 0,
        }

    @router.get(
        "/pictures/import/staging/{staging_id}/status",
        summary="Get async import staging status",
        description=(
            "Returns the stage and live progress of a staging session and its "
            "background import task."
        ),
        response_model=StagingStatusResponse,
    )
    def staging_status(request: Request, staging_id: str, outcomes_from: int = 0):
        session = _get_session_or_404(request, staging_id)
        staged_files: list[dict] = session.get("staged_files") or []
        task = session.get("task")
        stage = session["stage"]
        processed = 0
        total = len(staged_files)
        imported_count = duplicate_count = failed_count = None
        scrapheaped_count = cancelled_count = None
        scrapheaped_picture_ids: list[int] = []
        outcomes: list[dict] = []
        error = session.get("error")

        if task is not None:
            total = int(getattr(task, "_total_count", total) or total)
            processed = int(getattr(task, "_processed_count", 0) or 0)
            # Only the tail the caller has not seen: a 2,000-file import is
            # polled every second, and the whole list each time grows with it.
            outcomes = list(task.outcomes[max(0, outcomes_from) :])
            status = getattr(task, "status", None)
            status_value = getattr(status, "value", status)
            if status_value == "completed" and not task.announced.is_set():
                # Done, but its pictures are not announced yet. A caller that
                # polls until "completed" may watch for events of its own next.
                status_value = "running"
            if status_value == "completed":
                stage = "completed"
                result = task.result if isinstance(task.result, dict) else {}
                imported_count = result.get("imported_count")
                duplicate_count = result.get("duplicate_count")
                scrapheaped_count = result.get("scrapheaped_count")
                scrapheaped_picture_ids = result.get("scrapheaped_picture_ids") or []
                failed_count = result.get("failed_count")
                cancelled_count = result.get("cancelled_count")
                # Terminal: drop the retained task/dir reference so the session
                # record no longer pins the finished task object.
                session["stage"] = "completed"
            elif status_value == "failed":
                stage = "failed"
                error = str(getattr(task, "error", None) or "Import failed")
                session["stage"] = "failed"
                session["error"] = error
            elif status_value == "cancelled":
                stage = "cancelled"
                session["stage"] = "cancelled"
            else:
                stage = "importing"
            if status_value in ("completed", "failed", "cancelled"):
                # Keep the reaper's terminal grace window counting from the last
                # poll, so an actively-polled finished session survives and a
                # forgotten one ages out.
                session["last_update_epoch_ms"] = int(time.time() * 1000)

        return {
            "staging_id": staging_id,
            "stage": stage,
            "staged": len(staged_files),
            "total": total,
            "processed": processed,
            "task_id": session.get("task_id"),
            "imported_count": imported_count,
            "duplicate_count": duplicate_count,
            "scrapheaped_count": scrapheaped_count,
            "scrapheaped_picture_ids": scrapheaped_picture_ids,
            "failed_count": failed_count,
            "cancelled_count": cancelled_count,
            "error": error,
            "outcomes": outcomes,
        }
