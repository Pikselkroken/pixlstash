"""Public share endpoint - serves a picture by an embedded share token.

Route: GET /share/{token_slug}

The *token_slug* is the raw token value with the picture's file extension
appended (e.g. ``abc123xyz.jpg``).  This produces an embeddable, camera-roll-
friendly URL that looks like a normal image link.  No session cookie or
``?token=`` query parameter is required - the token IS the authentication.
"""

import logging
import os
from io import BytesIO

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from pixlstash.routes.pictures import MEDIA_TYPE_BY_FORMAT
from pixlstash.routes.pictures._serving import (
    BROWSER_ORIENTED_FORMATS,
    STRIPPED_ETAG_SUFFIX,
    strip_shared_metadata,
)
from pixlstash.services import share_service
from pixlstash.utils.image_processing.orientation import (
    exif_transposed,
    png_text_after_turn,
)
from pixlstash.utils.watermark import VIDEO_WATERMARK_REFUSAL, apply_watermark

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
        if not pic:
            return _not_found
        fmt_lower = (
            pic.format or os.path.splitext(pic.file_path)[1].lstrip(".")
        ).lower()

        if fmt_lower != ext:
            return _not_found

        # Contained like every other read of a stored original: a row naming a
        # file outside the library and its reference folders is not served.
        file_path = server.vault.library_picture_path(pic.file_path)
        if not file_path or not os.path.isfile(file_path):
            return _not_found

        apply_wm = bool(getattr(matched_token, "watermark", False))
        if apply_wm and pic.is_video:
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
            return HTMLResponse(content="503 Service Unavailable", status_code=503)
        # The owner's choice for this link (#3143), applied as the last step
        # of both branches below, as on the picture route.
        strip = bool(getattr(matched_token, "strip_metadata", False))
        what = f"shared picture id={pic_id}"

        # The browser applies the EXIF orientation of a JPEG and of no other
        # format, and a re-encode drops the tag, so a picture stored on its side
        # is turned here unless its bytes go out as stored and are a JPEG.
        is_heic = fmt_lower in ("heic", "heif")
        orientation = int(getattr(pic, "orientation", None) or 1)
        needs_transpose = orientation != 1 and (
            is_heic or apply_wm or fmt_lower not in BROWSER_ORIENTED_FORMATS
        )

        # Transcode HEIC/HEIF to JPEG - browsers cannot display these natively.
        # For watermarked images, re-encode in the original format so the URL
        # extension and Content-Type remain consistent.
        if is_heic or apply_wm or needs_transpose:
            try:
                with Image.open(file_path) as pil_img:
                    pil_img.load()
                    source_info = pil_img.info
                    source_text = getattr(pil_img, "text", None) or {}
                    # Turned first, so the watermark lands the right way up.
                    if needs_transpose:
                        pil_img = exif_transposed(pil_img)
                    # A re-save drops a PNG's text chunks (ComfyUI's workflow
                    # among them), so they are carried across.
                    png_text = png_text_after_turn(source_info, pil_img.info)
                    # Pillow hands a tEXt chunk keyed ``exif`` over as bytes,
                    # which png_text_after_turn leaves out. An ``eXIf`` chunk
                    # fills the same ``info`` key but has no ``text`` entry.
                    # Carried as an ``eXIf`` chunk instead, through
                    # ``save(exif=...)``: PngInfo cannot write one.
                    png_exif = None
                    if isinstance(pil_img.info.get("exif"), bytes):
                        if "exif" in source_text:
                            png_text["exif"] = pil_img.info["exif"]
                        else:
                            png_exif = pil_img.info["exif"]
                    if apply_wm:
                        pil_img = apply_watermark(pil_img, wm_bytes)

                    # Determine output format: HEIC/HEIF → JPEG (browser compat);
                    # other formats → preserve original so content-type matches URL.
                    if is_heic:
                        out_fmt = "JPEG"
                        out_mime = "image/jpeg"
                        save_kwargs = {"quality": 92}
                        pil_img = pil_img.convert("RGB")
                    else:
                        out_fmt = pil_img.format or fmt_lower.upper()
                        if out_fmt.upper() in ("JPG", "JPEG"):
                            out_fmt = "JPEG"
                            pil_img = pil_img.convert("RGB")
                            save_kwargs = {"quality": 92}
                        else:
                            save_kwargs = {}
                            if out_fmt.upper() == "PNG" and png_text:
                                png_info = PngInfo()
                                for text_key, text_value in png_text.items():
                                    png_info.add_text(text_key, text_value)
                                save_kwargs["pnginfo"] = png_info
                            if out_fmt.upper() == "PNG" and png_exif:
                                save_kwargs["exif"] = png_exif
                        out_mime = MEDIA_TYPE_BY_FORMAT.get(
                            fmt_lower, "application/octet-stream"
                        )

                    buf = BytesIO()
                    pil_img.save(buf, format=out_fmt, **save_kwargs)
                    content = buf.getvalue()
                    if strip:
                        # A ValueError (a file that cannot be walked) falls to
                        # this block's ``except Exception``: logged with the
                        # picture id and answered 500, never sent unstripped.
                        content = strip_shared_metadata(content, what)
                    return Response(
                        content=content,
                        media_type=out_mime,
                        headers={"Cache-Control": "no-cache, must-revalidate"},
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

        from email.utils import formatdate

        media_type = MEDIA_TYPE_BY_FORMAT.get(fmt_lower, "application/octet-stream")
        if strip:
            try:
                # Answered before the read, as the picture route does: the
                # file is read and stripped again only when it changed.
                stat = os.stat(file_path)
                etag = f'W/"{stat.st_size}-{int(stat.st_mtime)}{STRIPPED_ETAG_SUFFIX}"'
                if request.headers.get("if-none-match") == etag:
                    return Response(
                        status_code=304,
                        headers={
                            "ETag": etag,
                            "Cache-Control": "no-cache, must-revalidate",
                        },
                    )
                with open(file_path, "rb") as fh:
                    content = strip_shared_metadata(fh.read(), what)
            except (OSError, ValueError) as exc:
                logger.error(
                    "Refused shared picture id=%s: its metadata could not be "
                    "removed: %s",
                    pic_id,
                    exc,
                )
                return HTMLResponse(
                    content="500 Internal Server Error", status_code=500
                )
            response = Response(content=content, media_type=media_type)
        else:
            response = FileResponse(file_path, media_type=media_type)
        response.headers["X-Content-Type-Options"] = "nosniff"
        try:
            stat = os.stat(file_path)
            etag = f'W/"{stat.st_size}-{int(stat.st_mtime)}'
            etag += f'{STRIPPED_ETAG_SUFFIX}"' if strip else '"'
            response.headers["ETag"] = etag
            response.headers["Last-Modified"] = formatdate(stat.st_mtime, usegmt=True)
            # Use no-cache so that token revocation takes effect on the next request.
            # The ETag/Last-Modified headers still allow conditional GETs (304) so
            # bandwidth is not wasted for unchanged files.
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        except OSError:
            response.headers["Cache-Control"] = "no-cache"
        return response

    return router
