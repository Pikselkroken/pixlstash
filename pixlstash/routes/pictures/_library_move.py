"""Move pictures and videos from the active library into another one.

A library is a folder with its own database, and the server has one open. So a
move is a copy into the other library followed by the ordinary soft delete
here, in that order: the picture is committed there before it is touched here,
and what happens here is the same undoable move to the Scrapheap that Delete
does. Source files remain on disk; a failed target import is cleaned up.

The other library is opened beside the active one, as a switch opens its
candidate, but with no workers and without being published
(:meth:`LibrarySwitchService.open_other_library`). What it could not compute
while closed - embeddings, faces, scores - its own finders pick up the next
time it is the active library.

**A picture leaves this library only when this move copied it there.** One the
other library already holds, live or in its Scrapheap, stays here and is
reported: its tags and score there may differ from the ones here, and choosing
between them is the owner's call, not a side effect of a move.

**What travels:** the file, its tags, score, heart, description and creation
date.
**What does not:** people, sets, projects and stacks, whose ids name different
things in the other library; reviews, guest scores and the link to the workflow
run that made the picture; and everything derived, which is computed again.
"""

import os
from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from pixlstash.auth import token_covers_library
from pixlstash.db_models import TAG_PENDING_SENTINEL, Picture, Tag
from pixlstash.db_models.tag import is_tag_sentinel
from pixlstash.hub.registry import LibraryError, LibraryNotFoundError
from pixlstash.pixl_logging import get_logger
from pixlstash.services import operation_log_service
from pixlstash.services.set_lock_service import locked_picture_ids
from pixlstash.utils.image_processing.image_utils import ImageUtils

from ._crud import BULK_DELETE_MAX_IDS, scrapheap_pictures
from ._helpers import _create_picture_imports

logger = get_logger(__name__)


class MoveToLibraryRequest(BaseModel):
    picture_ids: list[int] = Field(min_length=1, max_length=BULK_DELETE_MAX_IDS)
    # The library's stable identity, as `GET /libraries` lists it.
    library_uuid: str


class MoveToLibraryResponse(BaseModel):
    status: str
    library_name: str
    # Pictures that left this library: they are in the other one now, and in
    # this library's Scrapheap.
    moved_count: int
    # Their ids, so a client drops exactly these tiles rather than every id it
    # sent that is in none of the lists below.
    moved: list[int] = []
    # Left here because a locked set freezes them.
    skipped_locked: list[int] = []
    # Copied there, but kept here because a set became locked during copying.
    # Undo cannot remove the destination copy.
    copied_but_locked: list[int] = []
    # Copied there, but the source soft delete failed. Still in both libraries;
    # distinct from a lock and from a file that could not be copied at all.
    copied_but_not_moved: list[int] = []
    # Destination copies committed, but source state could not be re-read
    # after a Scrapheap error. Do not assume the delete committed or rolled back.
    copied_source_unknown: list[int] = []
    # Left here because the other library already holds the same file, byte
    # for byte, with whatever tags and score it has there.
    skipped_already_there: list[int] = []
    # Left here because the other library has the same file in its Scrapheap,
    # and restoring it there is that library's decision.
    skipped_scrapheaped: list[int] = []
    # Left here because the file could not be read or written.
    failed: list[int] = []


def _refuse_token_pinned_elsewhere(request: Request, library_uuid: str) -> None:
    """Refuse a credential that the library pin keeps out of *library_uuid*.

    The gate pins a token to the ACTIVE library; this route also writes into a
    second one, which the gate cannot see because it is named in the body. Same
    predicate, asked of the target, so a token good for this library alone
    cannot put pictures into another.
    """
    token = getattr(request.state, "matched_token", None)
    if token is not None:
        allowed = token_covers_library(token, library_uuid)
    else:
        # A password session follows the owner anywhere; one created from a
        # token inherits that token's pin.
        session_library = getattr(request.state, "session_library_uuid", None)
        allowed = session_library is None or session_library == library_uuid
    if not allowed:
        raise HTTPException(
            status_code=403,
            detail=(
                "This token belongs to one library and cannot move pictures "
                "into another. Let it cover every library under API Tokens in "
                "Settings, or sign in."
            ),
        )


def _read_source(session: Session, ids: list[int]):
    """The live pictures among *ids*, their tags, and which a locked set freezes."""
    pictures = {
        pic.id: pic
        for pic in session.exec(
            select(Picture).where(Picture.id.in_(ids), Picture.deleted.is_(False))
        ).all()
    }
    # Each tag with its source, so a tag a person added stays theirs there.
    tags: dict[int, list[tuple[str, str | None]]] = {}
    for picture_id, tag, source in session.exec(
        select(Tag.picture_id, Tag.tag, Tag.source).where(
            Tag.picture_id.in_(list(pictures))
        )
    ).all():
        if tag and not is_tag_sentinel(tag):
            tags.setdefault(picture_id, []).append((tag, source))
    rows = [
        SimpleNamespace(
            id=pic.id,
            file_path=pic.file_path,
            original_file_name=pic.original_file_name,
            score=pic.score,
            favourite=pic.favourite,
            description=pic.description,
            created_at=pic.created_at,
            tags=sorted(tags.get(pic.id, [])),
        )
        for pic in (pictures[i] for i in dict.fromkeys(ids) if i in pictures)
    ]
    return rows, locked_picture_ids(session, list(pictures))


def _copy_into(target, source, row) -> str:
    """Put one picture into *target*. Returns ``new``, ``duplicate`` or ``scrapheaped``."""
    source_path = source.library_picture_path(row.file_path)
    if source_path is None:
        raise FileNotFoundError(f"Picture {row.id} has no file in this library.")
    with open(source_path, "rb") as handle:
        data = handle.read()
    ext = os.path.splitext(row.file_path)[1].lower()
    # The helper checks known matches before creating any file or thumbnail;
    # only fingerprints in `created` have written artifacts to clean up.
    fingerprints, existing, scrapheaped, created = _create_picture_imports(
        SimpleNamespace(vault=target),
        [(data, ext, row.original_file_name)],
        target.image_root,
    )
    fingerprint = fingerprints[0]
    if fingerprint in existing:
        return "duplicate"
    if fingerprint in scrapheaped:
        return "scrapheaped"

    picture = created[fingerprint]
    # The file was just written, so anything derived from it would say "now".
    picture.created_at = row.created_at or picture.created_at
    picture.imported_at = datetime.now(timezone.utc)
    picture.score = row.score
    picture.favourite = row.favourite
    picture.description = row.description

    def persist(session: Session):
        session.add(picture)
        session.flush()
        # No tags of its own: leave the marker the tagger looks for, as every
        # other import does.
        for tag, source in row.tags or [(TAG_PENDING_SENTINEL, None)]:
            session.add(Tag(tag=tag, picture_id=picture.id, source=source))
        session.commit()

    try:
        target.db.run_task(persist)
    except Exception:
        # Import construction writes the file (and may write a thumbnail)
        # before the database row is committed. Do not leave either behind
        # when persisting the row fails.
        written = os.path.join(target.image_root, picture.file_path)
        try:
            os.remove(written)
        except OSError:
            logger.exception(
                "Could not remove orphan file %s after failed move of picture %s",
                written,
                row.id,
            )
        try:
            ImageUtils.remove_thumbnail(target.image_root, picture.file_path)
        except Exception:
            logger.exception(
                "Could not remove orphan thumbnail for %s after failed move of picture %s",
                picture.file_path,
                row.id,
            )
        raise
    return "new"


def register_routes(router, server):
    @router.post(
        "/pictures/move-to-library",
        summary="Move pictures to another library",
        description=(
            "Copies the named pictures and videos into another attached "
            "library, then moves them to this library's Scrapheap - one "
            "`pictures.scrapheap.move` operation, so one undo brings them back "
            "here. Tags, score, heart, description and creation date travel with "
            "the file; people, sets, projects and stacks do not. A file the other "
            "library already holds, live or in its Scrapheap, is left where it "
            "is in both and reported."
        ),
        response_model=MoveToLibraryResponse,
    )
    def move_pictures_to_library(request: Request, payload: MoveToLibraryRequest):
        _refuse_token_pinned_elsewhere(request, payload.library_uuid)
        outcomes: dict[int, str] = {}
        try:
            # ponytail: one synchronous request, one file in memory at a time.
            # A selection of long videos holds the connection for as long as
            # the copy takes; make it a background task with progress, like the
            # import, when that is felt.
            with server.library_switch.open_other_library(payload.library_uuid) as (
                library,
                target,
            ):
                # open_other_library holds the switch lock. Read the active
                # vault only after acquiring it, then keep the lock through
                # the source soft delete so a switch cannot retarget either
                # the copy's source files or the ids being moved to Scrapheap.
                source = server.vault
                # The Scrapheap step refuses to add to a batch another change
                # is newer than, which would leave the copies made by then.
                source.db.run_immediate_read_task(
                    operation_log_service.enforce_batch_is_latest,
                    operation_log_service.request_context(request)["batch_id"],
                )
                rows, locked = source.db.run_immediate_read_task(
                    _read_source, payload.picture_ids
                )
                for row in rows:
                    if row.id in locked:
                        continue
                    try:
                        outcomes[row.id] = _copy_into(target, source, row)
                    except FileNotFoundError as exc:
                        # Expected: the file is gone, or lies outside this
                        # library. The message names it; a traceback adds nothing.
                        logger.warning(
                            "Could not move picture %s (%s) to library %s: %s",
                            row.id,
                            row.file_path,
                            library.name,
                            exc,
                        )
                        outcomes[row.id] = "failed"
                    except Exception:
                        # Left where it is: nothing here is touched until the
                        # copy is committed there.
                        logger.exception(
                            "Could not move picture %s (%s) to library %s",
                            row.id,
                            row.file_path,
                            library.name,
                        )
                        outcomes[row.id] = "failed"
                arrived = [pid for pid, how in outcomes.items() if how == "new"]
                moved, copied_but_locked, copied_but_not_moved = [], [], []
                copied_source_unknown = []
                if arrived:
                    try:
                        moved, copied_but_locked = scrapheap_pictures(
                            server, request, arrived
                        )
                    except Exception:
                        logger.exception(
                            "Copied pictures %s to library %s but source "
                            "Scrapheap processing failed",
                            arrived,
                            library.name,
                        )

                        # The transaction rolls back on a database failure, but
                        # notification can fail AFTER commit. Re-read instead
                        # of claiming every source stayed live in either case.
                        def source_outcomes(session: Session):
                            deleted = set(
                                session.exec(
                                    select(Picture.id).where(
                                        Picture.id.in_(arrived),
                                        Picture.deleted.is_(True),
                                    )
                                ).all()
                            )
                            # Classify locks and deletions in the same read
                            # task. A lock never overrides a confirmed move.
                            return deleted, locked_picture_ids(session, arrived)

                        try:
                            deleted, locked_now = source.db.run_immediate_read_task(
                                source_outcomes
                            )
                        except Exception:
                            logger.exception(
                                "Could not re-read source state for copied pictures "
                                "%s in library %s after Scrapheap processing failed",
                                arrived,
                                library.name,
                            )
                            # The destination commit is certain, the source
                            # outcome is not. Report that uncertainty rather
                            # than a bare 500 or an invented 'still live'.
                            copied_source_unknown = arrived
                        else:
                            moved = [pid for pid in arrived if pid in deleted]
                            copied_but_locked = [
                                pid
                                for pid in arrived
                                if pid not in deleted and pid in locked_now
                            ]
                            copied_but_not_moved = [
                                pid
                                for pid in arrived
                                if pid not in deleted and pid not in locked_now
                            ]
        except LibraryNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LibraryError as exc:
            # The library could not be opened, or a switch or another move is
            # running. Nothing was copied and nothing here was touched.
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        logger.info(
            "Moved %d picture(s) to library %s: %s",
            len(moved),
            library.name,
            {how: list(outcomes.values()).count(how) for how in set(outcomes.values())},
        )
        return MoveToLibraryResponse(
            status="success",
            library_name=library.name,
            moved_count=len(moved),
            moved=moved,
            skipped_locked=sorted(locked),
            copied_but_locked=copied_but_locked,
            copied_but_not_moved=copied_but_not_moved,
            copied_source_unknown=copied_source_unknown,
            skipped_already_there=[
                pid for pid, how in outcomes.items() if how == "duplicate"
            ],
            skipped_scrapheaped=[
                pid for pid, how in outcomes.items() if how == "scrapheaped"
            ],
            failed=[pid for pid, how in outcomes.items() if how == "failed"],
        )
