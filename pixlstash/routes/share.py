"""Public share endpoint - serves a picture by an embedded share token.

Route: GET /share/{token_slug}

The *token_slug* is the raw token value with the picture's file extension
appended (e.g. ``abc123xyz.jpg``).  This produces an embeddable, camera-roll-
friendly URL that looks like a normal image link.  No session cookie or
``?token=`` query parameter is required - the token IS the authentication.
"""

import logging
import os

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from pixlstash.routes.pictures import MEDIA_TYPE_BY_FORMAT
from pixlstash.routes.pictures._serving import (
    BROWSER_ORIENTED_FORMATS,
    BROWSER_TRANSCODED_FORMATS,
    derived_render,
    shared_file_response,
    strip_shared_metadata,
)
from pixlstash.services import share_service
from pixlstash.utils.image_processing.image_utils import (
    ORIENTED_CACHE_SUFFIX,
    ImageUtils,
)
from pixlstash.utils.watermark import VIDEO_WATERMARK_REFUSAL

logger = logging.getLogger(__name__)


def create_router(server) -> APIRouter:
    """Return an APIRouter with the public picture share endpoint."""

    router = APIRouter()
    _not_found = HTMLResponse(content="404 Not Found", status_code=404)

    @router.get(
        "/share/{token_slug}",
        summary="Serve a shared picture",
        description=(
            "Serves the original picture file for a picture-scoped READ share token. "
            "The token value is embedded in the filename portion of the URL."
        ),
        include_in_schema=False,
        responses={200: {"content": {"image/*": {}}}},
    )
    def serve_shared_picture(token_slug: str, request: Request):
        # Split off the extension to recover the raw token value.
        name, dot_ext = os.path.splitext(token_slug)
        if not name or not dot_ext:
            return _not_found
        ext = dot_ext.lstrip(".").lower()

        matched_token = share_service.validate_picture_share_token(server.auth, name)
        if matched_token is None:
            return _not_found

        # The library pin, applied here by hand because the gate cannot see this
        # route's token (see share_token_is_for_active_library). 404, like every
        # other refusal here: a link to a non-active library must be
        # indistinguishable from one that never existed.
        if not share_service.share_token_is_for_active_library(
            server.auth, matched_token
        ):
            logger.info(
                "Refusing a share link minted for library %s while %s is active",
                getattr(matched_token, "library_uuid", None),
                server.auth.active_library_uuid(),
            )
            return _not_found

        pic_id = matched_token.resource_id
        pic = share_service.get_shared_picture(server.vault, pic_id)
        if not pic or not pic.file_path:
            return _not_found
        fmt_lower = (
            pic.format or os.path.splitext(pic.file_path)[1].lstrip(".")
        ).lower()

        if fmt_lower != ext:
            return _not_found

        # Contained like every other read of a stored original, and through
        # every link in its path (§13): a file outside the library and its
        # reference folders is not served. Every read below is from this handle.
        try:
            handle = server.vault.open_contained_picture(pic.file_path)
        except OSError as exc:
            logger.info("Refusing shared picture id=%s: %s", pic_id, exc)
            return _not_found

        apply_wm = bool(getattr(matched_token, "watermark", False))
        if apply_wm and pic.is_video:
            handle.close()
            logger.info("Refused shared video id=%s to a watermark link", pic_id)
            return HTMLResponse(content=VIDEO_WATERMARK_REFUSAL, status_code=403)
        wm_bytes = (
            share_service.get_user_watermark_bytes(
                server.hub_engine, matched_token.user_id
            )
            if apply_wm
            else None
        )
        if apply_wm and not wm_bytes:
            handle.close()
            return HTMLResponse(content="503 Service Unavailable", status_code=503)
        # The owner's choice for this link (#3143), applied as the last step
        # of both branches below, as on the picture route.
        strip = bool(getattr(matched_token, "strip_metadata", False))
        what = f"shared picture id={pic_id}"

        # The browser applies the EXIF orientation of a JPEG and of no other
        # format, and a re-encode drops the tag, so a picture stored on its side
        # is turned here unless its bytes go out as stored and are a JPEG.
        transcoded = fmt_lower in BROWSER_TRANSCODED_FORMATS
        orientation = int(getattr(pic, "orientation", None) or 1)
        needs_transpose = orientation != 1 and (
            transcoded or apply_wm or fmt_lower not in BROWSER_ORIENTED_FORMATS
        )

        # Turned or transcoded with no watermark, the render is the same for
        # every link, so a plain link reads and fills the picture route's cache
        # of it, valid while at least as new as the picture. A watermarked link
        # renders every time and reads no cache. None for a turned
        # reference-folder picture, which renders per request.
        served_fmt = fmt_lower
        if transcoded:
            served_fmt = BROWSER_TRANSCODED_FORMATS[fmt_lower].lower()
        cache_path = None
        if transcoded and not apply_wm:
            cache_path = ImageUtils.derived_media_path(
                server.vault.image_root, pic.file_path, f"view_{served_fmt}"
            )
        elif needs_transpose and not apply_wm:
            cache_path = ImageUtils.render_cache_path(
                server.vault.image_root, pic.file_path, ORIENTED_CACHE_SUFFIX
            )
        if cache_path and os.path.isfile(cache_path):
            try:
                checked = os.fstat(handle.fileno())
                if os.path.getmtime(cache_path) >= checked.st_mtime:
                    # Sent below as a stored file is, stripped if the link
                    # says so.
                    cached = open(cache_path, "rb")
                    handle.close()
                    handle, needs_transpose, transcoded = cached, False, False
            except OSError as exc:
                logger.warning(
                    "Failed to access derived-render cache for shared picture "
                    "id=%s: %s",
                    pic_id,
                    exc,
                )

        # Transcode HEIC/HEIF to JPEG and TIFF to PNG - browsers cannot display
        # these natively. For watermarked images, re-encode in the original
        # format so the URL extension and Content-Type remain consistent.
        if transcoded or apply_wm or needs_transpose:
            try:
                with handle:
                    content, out_mime = derived_render(
                        handle,
                        fmt_lower,
                        turn=needs_transpose,
                        watermark=wm_bytes,
                        cache_path=cache_path,
                        source=pic.file_path,
                    )
                if strip:
                    # A ValueError (a file that cannot be walked) falls to
                    # this block's ``except Exception``: logged with the
                    # picture id and answered 500, never sent unstripped.
                    content = strip_shared_metadata(content, what)
                return Response(
                    content=content,
                    media_type=out_mime,
                    headers={
                        "Cache-Control": "no-cache, must-revalidate",
                        "X-Content-Type-Options": "nosniff",
                    },
                )
            except Exception as exc:
                logger.error(
                    "Failed to process shared picture id=%s: %s",
                    pic_id,
                    exc,
                )
                return HTMLResponse(
                    content="500 Internal Server Error", status_code=500
                )

        media_type = MEDIA_TYPE_BY_FORMAT.get(served_fmt, "application/octet-stream")
        try:
            response = shared_file_response(
                handle,
                media_type,
                request,
                (lambda data: strip_shared_metadata(data, what)) if strip else None,
            )
        except (OSError, ValueError) as exc:
            logger.error("Refused shared picture id=%s: %s", pic_id, exc)
            return HTMLResponse(content="500 Internal Server Error", status_code=500)
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    return router
