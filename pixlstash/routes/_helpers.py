"""Shared route helpers. Import these instead of duplicating an inline guard."""

from urllib.parse import quote

from fastapi import HTTPException, Request
from sqlmodel import Session, select

from pixlstash.db_models import (
    Character,
    CharacterProjectMember,
    Face,
    PictureSet,
    PictureSetMember,
    PictureSetProjectMember,
)


def picture_referenced_by_project(
    session: Session,
    picture_id: int,
    project_id: int,
    *,
    exclude_character_id: int | None = None,
    exclude_set_id: int | None = None,
) -> bool:
    """Return True if a character or picture set still assigned to ``project_id``
    references ``picture_id``.

    Used when a character or picture set is moved out of a project to decide
    whether the picture's membership in the old project must be retained
    (another entity still anchors it there) or can be removed.  The entity being
    moved is excluded from the check via ``exclude_character_id`` /
    ``exclude_set_id`` so it does not count as a reason to keep the picture.

    Since issue #125 an entity may belong to several projects, so "still assigned
    to ``project_id``" is read from the ``CharacterProjectMember`` /
    ``PictureSetProjectMember`` join tables rather than the scalar primary-project
    FK. Reading the FK here would drop a picture out of a project that one of its
    entities is still (secondarily) a member of.
    """
    char_query = (
        select(Character.id)
        .join(Face, Face.character_id == Character.id)
        .join(
            CharacterProjectMember,
            CharacterProjectMember.character_id == Character.id,
        )
        .where(
            Face.picture_id == picture_id,
            CharacterProjectMember.project_id == project_id,
        )
    )
    if exclude_character_id is not None:
        char_query = char_query.where(Character.id != exclude_character_id)
    if session.exec(char_query).first() is not None:
        return True

    set_query = (
        select(PictureSet.id)
        .join(PictureSetMember, PictureSetMember.set_id == PictureSet.id)
        .join(
            PictureSetProjectMember,
            PictureSetProjectMember.set_id == PictureSet.id,
        )
        .where(
            PictureSetMember.picture_id == picture_id,
            PictureSetProjectMember.project_id == project_id,
        )
    )
    if exclude_set_id is not None:
        set_query = set_query.where(PictureSet.id != exclude_set_id)
    if session.exec(set_query).first() is not None:
        return True

    return False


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


def content_disposition(disposition: str, filename: str) -> str:
    """A Content-Disposition value suggesting *filename* for a download.

    Header values are sent as Latin-1, so a name that URL quoting would change
    goes out percent-encoded as ``filename*``, as ``FileResponse`` does it.
    """
    quoted = quote(filename)
    if quoted != filename:
        return f"{disposition}; filename*=utf-8''{quoted}"
    return f'{disposition}; filename="{filename}"'
