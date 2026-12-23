"""The library root's caption-file sync settings.

The same four fields ``PATCH /reference-folders/{folder_id}`` carries for a
folder indexed in place, a toggle and a filename suffix per sidecar kind, for
the pictures in the library's own root. Turning a kind on asks for a root
rescan, the pass that reads existing sidecars in and writes the missing ones
out; from then on an edit in PixlStash is written back through
``caption_utils.sync_picture_sidecar`` as it is for a reference picture.
"""

from typing import Optional

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel, Field

from pixlstash.services.library_settings_service import (
    get_caption_sync,
    set_caption_sync,
)
from pixlstash.utils.caption_file_utils import (
    DEFAULT_DESCRIPTION_SUFFIX,
    DEFAULT_TAGS_SUFFIX,
    is_safe_sidecar_suffix,
)


class CaptionSyncResponse(BaseModel):
    sync_tags: bool = Field(
        description="Write tag edits to a sidecar beside each picture, and read "
        "a sidecar edited on disk back in on the next root scan."
    )
    sync_descriptions: bool = Field(description="The same for the description.")
    tags_suffix: Optional[str] = Field(
        description="What follows the picture's stem to name its tags file, "
        "e.g. `_tags.txt`. `null` until the owner confirms one or a root scan "
        "detects one; the default is then used for new files."
    )
    description_suffix: Optional[str] = Field(
        description="The same for the description file, e.g. `_caption.txt`."
    )
    tagger_adds_to_captions: bool = Field(
        description="Also run the tagger on a picture that got its tags from a "
        "caption file on import. Off keeps the caption the picture's only tags. "
        "With `sync_tags` on, the tags the tagger adds are written to the file."
    )
    default_tags_suffix: str = Field(description="Used when `tags_suffix` is null.")
    default_description_suffix: str = Field(
        description="Used when `description_suffix` is null."
    )


class CaptionSyncPatch(BaseModel):
    sync_tags: Optional[bool] = None
    sync_descriptions: Optional[bool] = None
    tags_suffix: Optional[str] = None
    description_suffix: Optional[str] = None
    tagger_adds_to_captions: Optional[bool] = None


def _response(stored: dict) -> CaptionSyncResponse:
    return CaptionSyncResponse(
        **stored,
        default_tags_suffix=DEFAULT_TAGS_SUFFIX,
        default_description_suffix=DEFAULT_DESCRIPTION_SUFFIX,
    )


def _suffix(value: Optional[str]) -> Optional[str]:
    """Blank clears the suffix; anything but a bare filename fragment is a 400,
    the rule ``PATCH /reference-folders/{folder_id}`` enforces for the same
    reason: the suffix is appended to a picture path to find the file."""
    value = (value or "").strip() or None
    if value is not None and not is_safe_sidecar_suffix(value):
        raise HTTPException(
            status_code=400,
            detail=(
                "Sidecar suffix may only contain letters, digits, '.', '_' and "
                "'-' (no path separators or '..'), and may not end in a picture "
                "or video extension."
            ),
        )
    return value


def create_router(server) -> APIRouter:
    router = APIRouter()

    @router.get(
        "/server-config/captions",
        summary="Get the library's caption-file sync settings",
        description=(
            "Whether tag and description edits are kept in sync with caption "
            "files beside the pictures in the library's own root, and the "
            "filename suffix each kind uses. Both are off until the owner turns "
            "them on. A kind that is off is also not read when pictures come "
            "into the library (upload, zip, watch folders, local import, the "
            "root scan), so a stray `.txt` beside a picture is not taken for "
            "its tags. `tagger_adds_to_captions` says whether the tagger still "
            "runs on a picture whose tags came from a caption file. A reference folder carries its own copy of these fields, "
            "on `PATCH /reference-folders/{folder_id}`."
        ),
        response_model=CaptionSyncResponse,
    )
    def read_caption_sync(request: Request):
        return _response(get_caption_sync(server.vault.db))

    @router.patch(
        "/server-config/captions",
        summary="Set the library's caption-file sync settings",
        description=(
            "A PATCH: a field not sent, or a toggle sent as `null`, keeps its "
            "value. Turning a kind on asks for a root rescan, which reads every "
            "existing sidecar of that kind in and writes one beside every "
            "picture that has content but no file yet; an empty file is never "
            "created. Turning a kind off leaves every file where it is.\n\n"
            "A suffix must be a bare filename fragment (letters, digits, `.`, "
            "`_`, `-`); anything else is 400. An empty or `null` suffix clears "
            "it, so the next scan detects the convention on disk again or the "
            "default is used. The two kinds may not end up with the same "
            "suffix, their own or the default: one file cannot hold both."
        ),
        response_model=CaptionSyncResponse,
        responses={
            400: {
                "description": (
                    "A suffix is not a bare filename fragment, or both kinds "
                    "would use the same one."
                )
            }
        },
    )
    def patch_caption_sync(request: Request, body: CaptionSyncPatch = Body(...)):
        fields: dict = {}
        if body.sync_tags is not None:
            fields["sync_tags"] = body.sync_tags
        if body.sync_descriptions is not None:
            fields["sync_descriptions"] = body.sync_descriptions
        if body.tagger_adds_to_captions is not None:
            fields["tagger_adds_to_captions"] = body.tagger_adds_to_captions
        if "tags_suffix" in body.model_fields_set:
            fields["tags_suffix"] = _suffix(body.tags_suffix)
        if "description_suffix" in body.model_fields_set:
            fields["description_suffix"] = _suffix(body.description_suffix)
        if not fields:
            return _response(get_caption_sync(server.vault.db))
        try:
            stored, due = set_caption_sync(server.vault.db, **fields)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if due:
            server.vault.rescan_library_root()
        return _response(stored)

    return router
