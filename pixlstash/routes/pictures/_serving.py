"""Original / watermarked picture file serving.

``GET /pictures/{id}.{ext}`` streams the original media file for a picture, with
on-the-fly transcoding of the formats browsers cannot draw (HEIC to JPEG, TIFF
to PNG) and optional watermark compositing (disk-cached) for watermark-scoped
tokens.

Object scope: this is a per-object data endpoint declared ``PICTURE_SCOPED``
(id_param ``id``) in ``pixlstash/authz/registry.py``; the centralised authz gate
runs ``enforce_picture_scope`` before the handler body, so no inline scope check
lives here.
"""

import hashlib
import os
import re
from contextlib import ExitStack
from email.utils import formatdate
from io import BytesIO
from typing import BinaryIO, Callable, Iterator

from fastapi import HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from pixlstash.db_models import Picture
from pixlstash.db_models.user import User
from pixlstash.pixl_logging import get_logger
from pixlstash.routes._helpers import content_disposition
from pixlstash.utils.http_cache import conditional_file_response
from pixlstash.utils.image_processing import image_utils
from pixlstash.utils.image_processing.colour_profile import convert_for_display
from pixlstash.utils.image_processing.generation_data import strip_generation_data
from pixlstash.utils.image_processing.image_utils import (
    ImageUtils,
    ORIENTED_CACHE_SUFFIX,
    WATERMARK_CACHE_SUFFIX,
)
from pixlstash.utils.image_processing.orientation import (
    exif_transposed,
    png_text_after_turn,
)
from pixlstash.utils.image_processing.transparency import opaque_rgb
from pixlstash.utils.path_utils import LibraryRootsUnavailable, lexically_within
from pixlstash.utils.service.filter_helpers import is_resource_scoped_request
from pixlstash.utils.watermark import (
    VIDEO_WATERMARK_REFUSAL,
    apply_watermark,
    get_watermark_bytes,
    request_requires_metadata_strip,
    request_requires_watermark,
)

from ._helpers import MEDIA_TYPE_BY_FORMAT


logger = get_logger(__name__)


# Formats whose EXIF orientation the BROWSER applies for us, so the raw bytes can
# be streamed through untouched. Everything else has to be transposed server-side
# before it is served - see the measurement in `get_picture` below, and the
# matching table in `utils/image_processing/orientation.py`.
BROWSER_ORIENTED_FORMATS = {"jpg", "jpeg"}

#: Formats no browser draws, and the format each is sent as instead. HEIC goes
#: as JPEG. TIFF goes as PNG, which keeps its transparency and 16-bit grey.
BROWSER_TRANSCODED_FORMATS = {
    "heic": "JPEG",
    "heif": "JPEG",
    "tiff": "PNG",
    "tif": "PNG",
}

#: Transcoded formats whose download (``original=1``) stays in the stored
#: format when it has to be encoded again for a watermark or a turn. Pillow
#: writes a TIFF, so the saved file matches its ``.tiff`` name. A HEIC
#: download keeps the JPEG render, as before TIFF was transcoded.
DOWNLOAD_KEEPS_FORMAT = {"tiff", "tif"}

#: Modes Pillow saves as PNG as they are. Any other (a CMYK or YCbCr TIFF, say)
#: is converted to RGB, or RGBA when it has alpha.
PNG_WRITABLE_MODES = {"1", "L", "LA", "I;16", "I;16B", "P", "RGB", "RGBA"}

#: Added to the ETag of a response sent without its metadata, so a browser that
#: holds the same file as stored cannot be told 304 when the owner changes the
#: link's setting.
STRIPPED_ETAG_SUFFIX = "-stripped"


def strip_shared_metadata(data: bytes, what: str) -> bytes:
    """*data* without its metadata, for a token that must not receive it.

    The last step of every path that serves a picture to such a token, after
    any watermark or turn, so a cached render and the stored file go through
    the same rule. A format :func:`strip_generation_data` does not handle (a
    video, a GIF) is sent as stored: the share dialog says so and greys the
    option for it (#3143). A TIFF reaches this step as the PNG it is sent as.

    Raises:
        ValueError: The file claims a handled format but cannot be walked, so
            it cannot be promised clean. The caller refuses it.
    """
    stripped = strip_generation_data(data)
    if stripped is None:
        logger.info("Sent %s as stored: its format has no metadata strip", what)
        return data
    return stripped


def derived_render(
    picture_file: BinaryIO,
    fmt_lower: str,
    *,
    turn: bool,
    watermark: bytes | None,
    cache_path: str | None,
    transcode: bool = True,
    source: str | None = None,
) -> tuple[bytes, str]:
    """The picture read from *picture_file* encoded again, turned upright if
    *turn* and with *watermark* drawn on it if given: the render both the
    picture route and a share link send in place of the stored file.

    *picture_file* comes from ``Vault.open_picture`` or
    ``Vault.open_contained_picture``, never the path by name, so a named pipe
    in the picture's place cannot hold the request.

    With *transcode*, a format in :data:`BROWSER_TRANSCODED_FORMATS` comes out
    in the format it maps to, which browsers can show; every other format, and
    every format without *transcode*, comes out as itself, so the content type
    matches the URL. Returns the bytes and their media
    type. Raises whatever Pillow raises for a file it
    cannot read or write; the caller answers 500.

    *source* is the stored picture's path, for the log: the open file does not
    always know it.

    With *cache_path* the bytes are also written there, for the next request
    to send as they are; a write that fails is logged and the render still
    returned.
    """
    transcode_to = BROWSER_TRANSCODED_FORMATS.get(fmt_lower) if transcode else None
    with Image.open(picture_file) as pil_img:
        # ComfyUI provenance rides in the PNG's text chunks
        # (`workflow` / `prompt`), and a PIL re-save drops every one
        # of them. This response is what "Save image as" hands the
        # user, so they are carried across explicitly - the stored
        # file is untouched either way, but a downloaded copy that
        # silently lost its graph would be a worse bug than the one
        # this branch exists to fix.
        pil_img.load()
        # Read before the turn and the watermark: each returns a new image
        # without a format, and the extension (``tif``) is no Pillow format.
        source_format = pil_img.format
        source_info = pil_img.info
        source_text = getattr(pil_img, "text", None) or {}
        # Turned FIRST, so anything composited below lands the right
        # way up. `exif_transposed` also drops the orientation tag it
        # has just applied, so the result cannot be turned twice.
        if turn:
            pil_img = exif_transposed(pil_img)
        # The text chunks are the str values of the image's info,
        # taken after the turn, which removes an orientation kept
        # in the XMP or a ``Raw profile type exif`` chunk.
        png_text = png_text_after_turn(source_info, pil_img.info)
        # Pillow hands a tEXt chunk keyed ``exif`` over as bytes,
        # which png_text_after_turn leaves out. An ``eXIf`` chunk
        # fills the same ``info`` key but has no ``text`` entry.
        # Carried as an ``eXIf`` chunk instead, through
        # ``save(exif=...)``: PngInfo cannot write one. Taken after
        # the turn, which has removed the orientation it applied.
        png_exif = None
        if isinstance(pil_img.info.get("exif"), bytes):
            if "exif" in source_text:
                png_text["exif"] = pil_img.info["exif"]
            else:
                png_exif = pil_img.info["exif"]
        if watermark:
            pil_img = apply_watermark(pil_img, watermark)
        # A format browsers cannot draw goes out as the one it maps to;
        # every other format keeps its own, so content-type matches URL.
        out_fmt = transcode_to or source_format or fmt_lower.upper()
        if out_fmt.upper() in ("JPG", "JPEG"):
            out_fmt = "JPEG"
            pil_img = opaque_rgb(pil_img, source=source)
            save_kwargs = {"quality": 92}
        else:
            save_kwargs = {}
            if out_fmt.upper() == "PNG" and pil_img.mode not in PNG_WRITABLE_MODES:
                has_alpha = "A" in pil_img.getbands()
                pil_img = convert_for_display(
                    pil_img,
                    "RGBA" if has_alpha else "RGB",
                    source=source,
                )
            if out_fmt.upper() == "PNG" and png_text:
                png_info = PngInfo()
                for text_key, text_value in png_text.items():
                    png_info.add_text(text_key, text_value)
                save_kwargs["pnginfo"] = png_info
            if out_fmt.upper() == "PNG" and png_exif:
                save_kwargs["exif"] = png_exif
        served_fmt = transcode_to.lower() if transcode_to else fmt_lower
        out_mime = MEDIA_TYPE_BY_FORMAT.get(served_fmt, "application/octet-stream")
        buf = BytesIO()
        pil_img.save(buf, format=out_fmt, **save_kwargs)
    encoded = buf.getvalue()
    # Its validity rule is mtime against the source, so the next rotate
    # (which rewrites the original) invalidates it by itself.
    # Through a temp file, never into the file in place: another request may
    # be sending it, or about to take it as fresh.
    if cache_path is not None:
        ImageUtils._write_atomic(cache_path, encoded)
    return encoded, out_mime


def _read_chunks(handle: BinaryIO, size: int) -> Iterator[bytes]:
    """At most *size* bytes of *handle*, a chunk at a time, closing it after."""
    with handle:
        while size > 0:
            chunk = handle.read(min(size, 1 << 20))
            if not chunk:
                return
            size -= len(chunk)
            yield chunk


# Twenty digits count past any file's size; ``int`` raises on a number of
# thousands of them.
_ONE_RANGE = re.compile(r"bytes=(\d{0,20})-(\d{0,20})")


def _requested_span(request: Request, size: int) -> tuple[int, int] | None:
    """The one byte span *request* asks for, end exclusive, or ``None`` for the
    whole file, which a server may always send instead: for several spans, a
    header it cannot read, or an ``If-Range`` (the ETag here is weak, so it
    never matches one). A span that starts at or past the end is returned as
    it is; the caller answers it 416.
    """
    match = _ONE_RANGE.fullmatch(request.headers.get("range", "").strip())
    if match is None or "if-range" in request.headers:
        return None
    first, last = match.groups()
    if not first:
        return (max(size - int(last), 0), size) if last else None
    if last and int(last) < int(first):
        return None
    return int(first), min(int(last) + 1, size) if last else size


def shared_file_response(
    handle: BinaryIO,
    media_type: str,
    request: Request,
    strip: Callable[[bytes], bytes] | None,
) -> Response:
    """The picture open as *handle*, sent to a share link's recipient.

    *handle* is from ``Vault.open_contained_picture``, and the response is read
    from it, not from the path opened again, so the file sent is the file that
    was checked. With *strip* the bytes are read whole and passed through it
    first; without, they are streamed, one byte range at most, which is what a
    video player seeks with. Takes the handle over and closes it.
    """
    with ExitStack() as cleanup:
        cleanup.enter_context(handle)
        status = os.fstat(handle.fileno())
        size, mtime = status.st_size, status.st_mtime
        etag = f'W/"{size}-{status.st_mtime_ns}'
        etag += f'{STRIPPED_ETAG_SUFFIX}"' if strip else '"'
        headers = {
            "ETag": etag,
            "Last-Modified": formatdate(mtime, usegmt=True),
            "Cache-Control": "no-cache, must-revalidate",
        }
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        if strip is not None:
            data = strip(handle.read())
            return Response(content=data, media_type=media_type, headers=headers)
        headers["Accept-Ranges"] = "bytes"
        span = _requested_span(request, size)
        if span is not None and span[0] >= size:
            headers["Content-Range"] = f"bytes */{size}"
            return Response(status_code=416, headers=headers)
        start, end = span or (0, size)
        handle.seek(start)
        cleanup.pop_all()
    if span is not None:
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
    headers["Content-Length"] = str(end - start)
    return StreamingResponse(
        _read_chunks(handle, end - start),
        status_code=200 if span is None else 206,
        media_type=media_type,
        headers=headers,
    )


def register_routes(router, server):
    @router.get(
        "/pictures/{id}.{ext}",
        summary="Get original picture file",
        description=(
            "Streams the media file for a picture id when the requested extension"
            " matches the stored format. A format no browser draws (HEIC, TIFF) is"
            " sent as a JPEG or PNG render. `original=1`, as a download asks, sends"
            " the stored bytes instead when the response needs no watermark, turn"
            " or metadata strip."
        ),
        response_class=FileResponse,
        responses={200: {"content": {"image/*": {}}}},
    )
    def get_picture(request: Request, id: str, ext: str, original: bool = False):
        if not isinstance(id, str):
            logger.error(f"Invalid id type: {type(id)} value: {id}")
            raise HTTPException(status_code=400, detail="Invalid picture id type")

        if not ext or not isinstance(ext, str):
            logger.error(f"Invalid extension type: {type(ext)} value: {ext}")
            raise HTTPException(status_code=400, detail="Invalid picture extension")
        id = int(id)

        pics = server.vault.db.run_immediate_read_task(
            lambda session: Picture.find(session, id=id, include_deleted=True)
        )
        if not pics:
            logger.error(f"Picture not found for id={id}")
            raise HTTPException(status_code=404, detail="Picture not found")
        pic = pics[0]

        # Normalised once, and that value is what is checked and what is opened
        # below. Checking the normalised form and opening the raw one lets a
        # `..` through an owner's symlink resolve by the kernel, outside the check.
        joined = ImageUtils.resolve_picture_path(server.vault.image_root, pic.file_path)
        file_path = os.path.normpath(joined) if joined else None
        if not file_path or not os.path.isfile(file_path):
            logger.error(
                f"File path missing or does not exist for picture id={pic.id}, file_path={pic.file_path}"
            )
            raise HTTPException(
                status_code=404, detail=f"File not found for picture id={pic.id}"
            )
        # A stored path is only ever a library picture or one under a reference
        # folder. Anything else is a row that did not come from this library's
        # own writes, so the file is refused rather than streamed.
        try:
            reference_folders = server.vault.reference_folder_roots()
            library_roots = (server.vault.image_root, *reference_folders)
            refusal = server.vault.picture_link_refusal(file_path, reference_folders)
        except LibraryRootsUnavailable as exc:
            logger.warning(
                "Refusing to serve picture id=%s: its folders could not be listed: %s",
                pic.id,
                exc,
            )
            raise HTTPException(
                status_code=503, detail="The library's folders could not be checked."
            ) from exc
        if not lexically_within(file_path, library_roots):
            logger.error(
                "Refusing to serve picture id=%s: stored path %s resolves outside the library and its reference folders",
                pic.id,
                pic.file_path,
            )
            raise HTTPException(
                status_code=404, detail=f"File not found for picture id={pic.id}"
            )
        if refusal is not None:
            logger.error("Refusing to serve picture id=%s: %s", pic.id, refusal)
            raise HTTPException(
                status_code=404, detail=f"File not found for picture id={pic.id}"
            )
        # A video row stored without a format keeps none until the quality
        # task fills it in from the extension.
        fmt_lower = (
            pic.format or os.path.splitext(pic.file_path)[1].lstrip(".")
        ).lower()
        if fmt_lower != ext.lower():
            logger.error(
                f"Requested extension '{ext}' does not match picture format '{fmt_lower}' for id={pic.id}"
            )
            raise HTTPException(
                status_code=400,
                detail="Requested extension does not match picture format",
            )

        # Determine whether the active token requires a watermark.
        apply_wm = request_requires_watermark(request)
        strip = request_requires_metadata_strip(request)
        if apply_wm and pic.is_video:
            # The watermark is drawn on still images only; a video would leave
            # here whole and unmarked.
            logger.info(
                "Refused video picture id=%s to watermark token %s",
                pic.id,
                getattr(request.state, "token_public_id", None),
            )
            raise HTTPException(status_code=403, detail=VIDEO_WATERMARK_REFUSAL)

        def _get_user_watermark_bytes() -> bytes | None:
            user_id = getattr(request.state, "auth_user_id", None)
            if not user_id:
                return None
            # The watermark is the owner's, not a library's, so it is in the hub.
            user = server.hub_engine.run_immediate_read_task(
                lambda session: session.get(User, user_id)
            )
            return get_watermark_bytes(
                getattr(user, "watermark_image", None) if user else None
            )

        def _stripped(data: bytes) -> bytes:
            try:
                return strip_shared_metadata(data, f"picture id={pic.id}")
            except ValueError as exc:
                # Fail closed: a file that cannot be walked is not sent at all.
                logger.error(
                    "Refused picture id=%s to token %s: its metadata could not "
                    "be removed: %s",
                    pic.id,
                    getattr(request.state, "token_public_id", None),
                    exc,
                )
                raise HTTPException(
                    status_code=500,
                    detail="The picture's metadata could not be removed",
                ) from exc

        def _stripped_file_response(path: str, media_type: str) -> Response:
            """*path* sent without its metadata, with its own ETag."""
            try:
                stat = os.stat(path)
                etag = f'W/"{stat.st_size}-{stat.st_mtime_ns}{STRIPPED_ETAG_SUFFIX}"'
                if request.headers.get("if-none-match") == etag:
                    return Response(
                        status_code=304,
                        headers={
                            "ETag": etag,
                            "Cache-Control": "no-cache, must-revalidate",
                        },
                    )
                with server.vault.open_picture(path) as fh:
                    data = _stripped(fh.read())
            except OSError as exc:
                logger.error(
                    "Could not read picture id=%s from %s to remove its metadata: %s",
                    pic.id,
                    path,
                    exc,
                )
                raise HTTPException(
                    status_code=500,
                    detail="The picture could not be read",
                ) from exc
            resp = Response(content=data, media_type=media_type)
            resp.headers["ETag"] = etag
            resp.headers["Last-Modified"] = formatdate(stat.st_mtime, usegmt=True)
            resp.headers["Cache-Control"] = "no-cache, must-revalidate"
            resp.headers["X-Content-Type-Options"] = "nosniff"
            return resp

        # Browsers (Chrome, Firefox) cannot display HEIC/HEIF or TIFF natively.
        # Transcode on-the-fly (BROWSER_TRANSCODED_FORMATS) so the overlay
        # image loads. Watermark compositing also requires PIL, so we share
        # this branch.
        #
        # Disk cache for watermarked images: stored as
        # {stem}{WATERMARK_CACHE_SUFFIX}{ext}
        # next to the original. Valid while the cached file is at least as new as
        # the source. Served directly via FileResponse so the browser can also
        # cache it by ETag.
        # Never disk-cached: the cache file keeps the original's extension,
        # and the media type of a cache hit is taken from it.
        # A download (`original=1`) gets the stored bytes only when they can go
        # out as stored. A watermark, a turn or a metadata strip needs a
        # re-encode. A TIFF download stays a TIFF through it (its strip is a
        # no-op, as the share dialog says). Pillow cannot strip a HEIC, so a
        # HEIC download that needs one keeps the JPEG browser render.
        orientation = int(getattr(pic, "orientation", None) or 1)
        as_stored = original and not (apply_wm or strip or orientation != 1)
        keeps_format = as_stored or (original and fmt_lower in DOWNLOAD_KEEPS_FORMAT)
        transcoded = fmt_lower in BROWSER_TRANSCODED_FORMATS and not keeps_format

        # Does this response have to arrive already turned?
        #
        # An in-place rotate writes the file's EXIF orientation tag and leaves
        # the pixels alone, which is correct only where the renderer applies the
        # tag. The backend always does (`exif_transpose` on every decode, which
        # is what the thumbnail is built from); the browser applies it for JPEG
        # and ONLY for JPEG. Measured 2026-08-18 against a real library file:
        #
        #     Chromium 148.0.7778.96 / Firefox 150.0.2
        #       40x20 JPEG, orientation 6  ->  naturalSize 20x40   (honoured)
        #       40x20 PNG,  orientation 6  ->  naturalSize 40x20   (ignored)
        #
        # A PNG's `eXIf` chunk is ignored by both engines exactly as WebP's is,
        # so a rotated PNG showed a turned thumbnail beside an unturned full
        # view. Turning it here is what lets the rotate stay instant, lossless
        # and undoable for the 5-in-6 of a ComfyUI library that is PNG.
        #
        # Re-encoding drops the EXIF block wholesale, so anything on the
        # transcode or watermark path has to be turned here too - including
        # JPEG, which would otherwise lose the tag on its way through PIL.
        reencoding = transcoded or apply_wm
        needs_transpose = orientation != 1 and (
            reencoding or fmt_lower not in BROWSER_ORIENTED_FORMATS
        )

        # Refused before the cache is even looked at, so no cached file can
        # stand in for a watermark this server cannot draw.
        wm_bytes = _get_user_watermark_bytes() if apply_wm else None
        if apply_wm and not wm_bytes:
            raise HTTPException(status_code=503, detail="No watermark is available")

        # A share link's recipient is sent a picture only when every link in
        # its path leads inside the library's folders (§13), checked here for
        # the render cache and again by each read below, whose bytes come from
        # the handle that check opened.
        shared = is_resource_scoped_request(request)

        def _open_shared() -> BinaryIO:
            try:
                return server.vault.open_contained_picture(pic.file_path)
            except OSError as exc:
                logger.warning(
                    "Refused picture id=%s to share token %s: %s",
                    pic.id,
                    getattr(request.state, "token_public_id", None),
                    exc,
                )
                raise HTTPException(
                    status_code=404, detail=f"File not found for picture id={pic.id}"
                ) from exc

        if shared:
            _open_shared().close()

        # None for a reference-folder picture, which renders per request.
        wm_cache_path = ImageUtils.render_cache_path(
            server.vault.image_root,
            pic.file_path,
            WATERMARK_CACHE_SUFFIX if apply_wm else ORIENTED_CACHE_SUFFIX,
        )
        if not transcoded and wm_cache_path and (apply_wm or needs_transpose):
            if os.path.isfile(wm_cache_path):
                try:
                    if os.path.getmtime(wm_cache_path) >= os.path.getmtime(file_path):
                        media_type = MEDIA_TYPE_BY_FORMAT.get(
                            fmt_lower, "application/octet-stream"
                        )
                        # The cache holds the render with its metadata; a
                        # token that must not receive it is stripped here,
                        # after the read, so the cache key stays one file.
                        if strip:
                            return _stripped_file_response(wm_cache_path, media_type)
                        stat = os.stat(wm_cache_path)
                        etag = f'W/"{stat.st_size}-{stat.st_mtime_ns}"'
                        if request.headers.get("if-none-match") == etag:
                            return Response(
                                status_code=304,
                                headers={
                                    "ETag": etag,
                                    "Cache-Control": "no-cache, must-revalidate",
                                },
                            )
                        resp = FileResponse(wm_cache_path, media_type=media_type)
                        resp.headers["ETag"] = etag
                        # Revalidate like every other branch of this route. The
                        # ETag makes the repeat cost a 304, while a max-age here
                        # would be the one media response that can serve stale
                        # pixels after an in-place edit: the client cannot know
                        # a picture was rewritten, so it must be allowed to ask.
                        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
                        resp.headers["X-Content-Type-Options"] = "nosniff"
                        return resp
                except OSError as exc:
                    logger.warning(
                        "Failed to access derived-render cache for id=%s: %s",
                        pic.id,
                        exc,
                    )
        else:
            wm_cache_path = None

        if transcoded or apply_wm or needs_transpose:
            # The render follows from the file, its recorded turn, the way this
            # version renders and the watermark, so its validator holds them all.
            headers = {"Cache-Control": "no-cache, must-revalidate"}
            opened = _open_shared() if shared else None
            try:
                with opened or server.vault.open_picture(file_path) as picture_file:
                    st = os.fstat(picture_file.fileno())
                    etag = f'W/"{st.st_size}-{st.st_mtime_ns}-{orientation}'
                    if wm_bytes:
                        etag += image_utils.WATERMARK_CACHE_SUFFIX
                        etag += f"-{hashlib.sha256(wm_bytes).hexdigest()[:16]}"
                    else:
                        etag += ORIENTED_CACHE_SUFFIX
                    etag += f'{STRIPPED_ETAG_SUFFIX}"' if strip else '"'
                    headers["ETag"] = etag
                    if request.headers.get("if-none-match") == etag:
                        return Response(status_code=304, headers=headers)
                    encoded_bytes, out_mime = derived_render(
                        picture_file,
                        fmt_lower,
                        turn=needs_transpose,
                        watermark=wm_bytes,
                        cache_path=wm_cache_path,
                        transcode=transcoded,
                        source=file_path,
                    )
            except Exception as exc:
                logger.error(
                    "Failed to process picture id=%s: %s",
                    pic.id,
                    exc,
                )
                raise HTTPException(
                    status_code=500,
                    detail="Failed to process image",
                )

            # After the cache write, so the cache holds one render for every
            # token and the strip is the same last step as on a cache hit.
            if strip:
                encoded_bytes = _stripped(encoded_bytes)
            response = Response(
                content=encoded_bytes,
                media_type=out_mime,
                headers=headers,
            )
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response

        media_type = MEDIA_TYPE_BY_FORMAT.get(fmt_lower, "application/octet-stream")
        if shared:
            response = shared_file_response(
                _open_shared(), media_type, request, _stripped if strip else None
            )
            if response.status_code == 304:
                return response
        elif strip:
            response = _stripped_file_response(file_path, media_type)
            if response.status_code == 304:
                return response
        else:
            response = conditional_file_response(
                request,
                file_path,
                media_type=media_type,
                cache_control="no-cache, must-revalidate",
            )
        response.headers["X-Content-Type-Options"] = "nosniff"
        if pic.original_file_name:
            # Suggest the original filename when using "Save image as" in the browser.
            # Using 'inline' keeps the image rendering in-page while still providing
            # the filename hint - no URL change needed.
            safe_name = pic.original_file_name.replace('"', "")
            response.headers["Content-Disposition"] = content_disposition(
                "inline", safe_name
            )
        origin = request.headers.get("origin")
        if origin and (
            origin in server.allow_origins
            or (
                server.allow_origin_regex
                and re.match(server.allow_origin_regex, origin)
            )
        ):
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
        return response
