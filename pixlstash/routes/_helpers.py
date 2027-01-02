"""Shared route helpers. Import these instead of duplicating an inline guard."""

from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from typing import BinaryIO, Callable, Sequence
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from PIL import Image
from sqlmodel import Session, select
from sqlmodel.sql.expression import SelectOfScalar
from starlette.datastructures import Headers
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.routing import compile_path
from starlette.types import ASGIApp, Receive, Scope, Send

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.image_processing.transparency import opaque_rgb
from pixlstash.utils.service.filter_helpers import is_resource_scoped_request
from pixlstash.db_models import (
    CharacterProjectMember,
    Face,
    Picture,
    PictureSetMember,
    PictureSetProjectMember,
)
from pixlstash.services.model_mover import SHELF_IO_LOCK
from pixlstash.utils.path_utils import LibraryRootsUnavailable


@contextmanager
def shelf_slot() -> Iterator[None]:
    """Hold the model shelf's one I/O slot while a stack may be deleted.

    A run import makes its stack first, or fills one that exists, and adds its
    files one by one. A stack deleted between two of them leaves the rest
    nothing to join.

    Raises:
        HTTPException: 409 when a move, an import or a delete holds the slot.
    """
    if not SHELF_IO_LOCK.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail=(
                "A move, an import or a delete is already running. Changing a "
                "stack or forgetting a model now could leave a running import "
                "without the stack it is filling. Try again when it has finished."
            ),
        )
    try:
        yield
    finally:
        SHELF_IO_LOCK.release()


def projects_referencing_pictures(
    session: Session,
    picture_ids: SelectOfScalar[int],
    *,
    exclude_character_id: int | None = None,
    exclude_set_id: int | None = None,
) -> set[int]:
    """The projects of every character and picture set that references one of
    ``picture_ids``, a ``SELECT`` of picture ids.

    Used when a character or picture set is moved out of a project to decide
    whether a picture's membership in the old project must be retained
    (another entity still anchors it there) or can be removed.  The entity being
    moved is excluded from the check via ``exclude_character_id`` /
    ``exclude_set_id`` so it does not count as a reason to keep the picture.

    Since issue #125 an entity may belong to several projects, so its projects
    are read from the ``CharacterProjectMember`` / ``PictureSetProjectMember``
    join tables rather than the scalar primary-project FK. Reading the FK here
    would drop a picture out of a project that one of its entities is still
    (secondarily) a member of.

    A person a picture still waits for (``pending_character_id``, until its
    faces are read) counts like one with a face in it.

    The ids stay in SQL, so a stack of any size binds no parameter per picture,
    and no project is named, so SQLite starts from the pictures' few people and
    sets and not from everyone in a project.
    """
    people = (
        select(Face.character_id)
        .where(Face.picture_id.in_(picture_ids))
        .union(select(Picture.pending_character_id).where(Picture.id.in_(picture_ids)))
    )
    of_people = select(CharacterProjectMember.project_id).where(
        CharacterProjectMember.character_id.in_(people)
    )
    if exclude_character_id is not None:
        of_people = of_people.where(
            CharacterProjectMember.character_id != exclude_character_id
        )

    of_sets = select(PictureSetProjectMember.project_id).where(
        PictureSetProjectMember.set_id.in_(
            select(PictureSetMember.set_id).where(
                PictureSetMember.picture_id.in_(picture_ids)
            )
        )
    )
    if exclude_set_id is not None:
        of_sets = of_sets.where(PictureSetProjectMember.set_id != exclude_set_id)

    return {
        *session.exec(of_people.distinct()).all(),
        *session.exec(of_sets.distinct()).all(),
    }


def require_hub(
    server,
    detail: str = "No hub is attached, so this machine has no workflow library.",
):
    """The server's hub, or a 503 saying *detail*.

    A vault opened without a hub has no workflow library at all: a
    configuration state rather than a fault, so it is said instead of raising
    an AttributeError out of a read.
    """
    hub = getattr(server, "hub", None)
    if hub is None:
        raise HTTPException(status_code=503, detail=detail)
    return hub


# Caps for the similarity-search routes that a READ share link may post to
# (face search, likeness search, character likeness search). Their uploads are
# held in memory whole, so the bound is per file and per request. Imports are
# not capped: they stream large files and are owner-only.
SEARCH_UPLOAD_MAX_FILES = 16
SEARCH_UPLOAD_MAX_BYTES = 20 * 1024 * 1024
# Decoded size, not file size: a small PNG can inflate to gigabytes. Detection
# holds every decoded image for the whole request, so the per-image and the
# per-request pixel totals bound that memory.
SEARCH_UPLOAD_MAX_PIXELS = 25_000_000
SEARCH_UPLOAD_MAX_TOTAL_PIXELS = 100_000_000

_search_logger = get_logger(__name__)


def check_search_upload_count(files: Sequence) -> None:
    """Refuse a similarity search that uploads more files than the cap."""
    if len(files) > SEARCH_UPLOAD_MAX_FILES:
        raise HTTPException(
            status_code=413,
            detail=f"At most {SEARCH_UPLOAD_MAX_FILES} files may be uploaded per search.",
        )


def open_search_image(
    raw_bytes: bytes, idx: int, pixels_used: int
) -> tuple[Image.Image, int]:
    """Decode one uploaded search image to upright RGB, after its pixel count is
    checked.

    The size is read from the header before any pixel is decoded, so an image
    over budget is refused without being inflated. The image is turned by its
    EXIF orientation, as the library's pictures are when they are embedded.
    Returns the RGB image and the request's running pixel total including this
    image.
    """
    try:
        probe = Image.open(BytesIO(raw_bytes))
        width, height = probe.size
    except Exception as exc:
        _search_logger.warning(
            "similarity search: could not open uploaded image %d (%s bytes): %s",
            idx + 1,
            len(raw_bytes),
            exc,
        )
        raise HTTPException(
            status_code=400,
            detail=f"File {idx + 1}: could not decode uploaded image.",
        ) from exc
    pixels = width * height
    if (
        pixels > SEARCH_UPLOAD_MAX_PIXELS
        or pixels_used + pixels > SEARCH_UPLOAD_MAX_TOTAL_PIXELS
    ):
        _search_logger.warning(
            "similarity search: uploaded image %d is %dx%d (%d px, %d px already in "
            "this request); refusing over the pixel budget",
            idx + 1,
            width,
            height,
            pixels,
            pixels_used,
        )
        raise HTTPException(
            status_code=413,
            detail=(
                f"File {idx + 1} is too large in pixels, or the search images "
                "together are too large."
            ),
        )
    try:
        rgb = opaque_rgb(probe)
    except Exception as exc:
        _search_logger.warning(
            "similarity search: could not decode uploaded image %d (%s bytes): %s",
            idx + 1,
            len(raw_bytes),
            exc,
        )
        raise HTTPException(
            status_code=400,
            detail=f"File {idx + 1}: could not decode uploaded image.",
        ) from exc
    # convert keeps the EXIF block, and Pillow turns a TIFF as it loads it.
    return exif_transposed(rgb), pixels_used + pixels


# The three search routes, by their path under the API prefix.
_SEARCH_UPLOAD_SUFFIXES = (
    "/pictures/face-search",
    "/pictures/likeness-search",
    "/characters/likeness-search",
)
# Allowance for multipart framing (boundaries and part headers) on top of the
# files themselves.
_MULTIPART_OVERHEAD_BYTES = 1024 * 1024


class SearchUploadLengthMiddleware:
    """Refuse an oversize similarity-search upload before its body is parsed.

    Starlette parses a multipart body before the handler runs, so the per-file
    caps only bound what the handler reads. This checks the declared
    ``Content-Length`` of the three search routes against the file count times
    the per-file cap, and refuses a POST to them that declares no length. A
    ``Transfer-Encoding`` counts as no length: the chunks frame the body, not a
    ``Content-Length`` sent beside them. Scoped to those routes on purpose:
    imports stream very large files.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or not _is_search_upload_path(scope["path"])
        ):
            await self.app(scope, receive, send)
            return
        declared = next(
            (value for name, value in scope["headers"] if name == b"content-length"),
            None,
        )
        chunked = any(name == b"transfer-encoding" for name, _ in scope["headers"])
        if declared is None or chunked:
            response = JSONResponse(
                {"detail": "A Content-Length is required for this upload."},
                status_code=411,
            )
        else:
            try:
                length = int(declared)
            except ValueError:
                response = JSONResponse(
                    {"detail": "Content-Length must be a number."}, status_code=400
                )
            else:
                limit = (
                    SEARCH_UPLOAD_MAX_FILES * SEARCH_UPLOAD_MAX_BYTES
                    + _MULTIPART_OVERHEAD_BYTES
                )
                if length <= limit:
                    await self.app(scope, receive, send)
                    return
                response = JSONResponse(
                    {"detail": "The search upload is larger than allowed."},
                    status_code=413,
                )
        await response(scope, receive, send)


def _is_search_upload_path(path: str) -> bool:
    """Return True for the three similarity-search routes, with or without the API prefix."""
    stripped = path.removeprefix("/api/v1").rstrip("/")
    return stripped in _SEARCH_UPLOAD_SUFFIXES


# The largest request body the server reads. Above the largest bodies the app
# sends: a ComfyUI workflow import or convert carries two documents of up to
# 32 MiB each, and the membership and thumbnail reads post a whole selection's
# ids (about 10 bytes an id).
REQUEST_BODY_MAX_BYTES = 128 * 1024 * 1024

# The two import routes are owner-only uploads of files up to 20 GB each, so
# they are left out of the limit.
_BODY_LIMIT_EXEMPT_PATHS = tuple(
    compile_path(template)[0]
    for template in (
        "/api/v1/pictures/import",
        "/api/v1/pictures/import/staging/{staging_id}/files",
    )
)
_ATTACHMENT_UPLOAD_PATH, _, _ = compile_path(
    "/api/v1/projects/{project_id:int}/attachments"
)


class RequestBodyLimit:
    """Refuse a request body over ``REQUEST_BODY_MAX_BYTES`` with 413.

    A request that declares a longer ``Content-Length`` is answered here and
    never reaches its route. Otherwise Starlette's
    ``RequestBodyLimitMiddleware`` counts the bytes as the route reads them, so
    a body with no ``Content-Length`` is stopped too. It holds
    ``/login`` and the read-safe POSTs a share link may make. The import routes
    and the three search uploads are left out (``_body_limit_exempt``). A
    project attachment may be as large as ``attachment_bytes()`` allows, plus
    the multipart framing, when that is more.
    """

    def __init__(self, app: ASGIApp, attachment_bytes: Callable[[], int]) -> None:
        self.app = app
        self.attachment_bytes = attachment_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or _body_limit_exempt(scope):
            await self.app(scope, receive, send)
            return
        limit = REQUEST_BODY_MAX_BYTES
        if scope["method"] == "POST" and _ATTACHMENT_UPLOAD_PATH.fullmatch(
            scope["path"]
        ):
            limit = max(limit, self.attachment_bytes() + _MULTIPART_OVERHEAD_BYTES)
        try:
            declared = int(Headers(scope=scope).get("content-length", ""))
        except ValueError:
            declared = None
        if declared is not None and declared > limit:
            # Starlette's middleware would still run the route and only replace
            # its answer, so a route that goes on past a failed read could
            # write first.
            response = PlainTextResponse("Content Too Large", status_code=413)
            await response(scope, receive, send)
            return
        limited = RequestBodyLimitMiddleware(self.app, limit)
        await limited(scope, receive, send)


def _body_limit_exempt(scope: Scope) -> bool:
    """Return True for a POST to a route that bounds its own body."""
    path = scope["path"]
    return scope["method"] == "POST" and (
        _is_search_upload_path(path)
        or any(shape.fullmatch(path) for shape in _BODY_LIMIT_EXEMPT_PATHS)
    )


def check_search_upload_bytes(raw_bytes: bytes, idx: int) -> bytes:
    """Refuse one uploaded file over the byte cap.

    Callers read at most ``SEARCH_UPLOAD_MAX_BYTES + 1`` bytes, so an oversize
    file costs one byte past the cap, never the whole upload.
    """
    if len(raw_bytes) > SEARCH_UPLOAD_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"File {idx + 1} is larger than "
                f"{SEARCH_UPLOAD_MAX_BYTES // (1024 * 1024)} MB."
            ),
        )
    return raw_bytes


async def read_json_object(request: Request) -> dict:
    """The request body as a JSON object, or a 422 saying why it is not one.

    For a handler that reads its body itself instead of declaring a model.
    ``json.loads`` refuses a body nested too deep with RecursionError, and an
    integer longer than Python's 4300-digit limit with a plain ValueError.
    """
    try:
        body = await request.json()
    except (ValueError, RecursionError) as exc:
        raise HTTPException(
            status_code=422, detail="The request body could not be read as JSON."
        ) from exc
    if not isinstance(body, dict):
        raise HTTPException(
            status_code=422, detail="The request body must be a JSON object."
        )
    return body


def picture_path_for(vault, request: Request, stored_path: str | None) -> str | None:
    """The path of a stored picture that *request* may read, or ``None``.

    The owner reads through links (:meth:`Vault.library_picture_path`); a share
    link's recipient only when every link in the path stays inside the library
    (:meth:`Vault.contained_picture_path`). To read the file, use
    :func:`open_picture_for`: a file can be replaced after its path was checked.
    """
    if is_resource_scoped_request(request):
        return vault.contained_picture_path(stored_path)
    return vault.library_picture_path(stored_path)


def open_picture_for(
    vault, request: Request | None, stored_path: str | None
) -> BinaryIO:
    """Open a stored picture for *request*, under the same rule as
    :func:`picture_path_for`; ``None`` is one of the owner's own reads.

    The file is checked as it is opened. Everything the route reads from the
    picture comes from this handle: a path opened again may lead to another file.

    Raises:
        OSError: The picture is refused, is not a regular file or cannot be
            opened.
    """
    try:
        if request is not None and is_resource_scoped_request(request):
            return vault.open_contained_picture(stored_path)
        path = vault.library_picture_path(stored_path)
        if path is None:
            raise FileNotFoundError(f"{stored_path} is not a picture of this library")
        return vault.open_picture(path)
    except LibraryRootsUnavailable as exc:
        raise OSError(f"the library's folders could not be listed: {exc}") from exc


def content_disposition(disposition: str, filename: str) -> str:
    """A Content-Disposition value suggesting *filename* for a download.

    Header values are sent as Latin-1, so a name that URL quoting would change
    goes out percent-encoded as ``filename*``, as ``FileResponse`` does it.
    """
    quoted = quote(filename)
    if quoted != filename:
        return f"{disposition}; filename*=utf-8''{quoted}"
    return f'{disposition}; filename="{filename}"'
