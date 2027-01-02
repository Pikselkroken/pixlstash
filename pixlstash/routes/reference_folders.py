"""Reference folders CRUD API and server restart endpoint."""

import errno
import os
import pathlib
import shutil
import stat
import sys
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Optional

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError

from pixlstash.database import DBPriority
from pixlstash.db_models.tag import (
    Tag,
    description_caption_content,
    is_tag_sentinel,
)
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.picture_move import (
    REASON_FOLDER,
    RETENTION_S,
    PictureMove,
)
from pixlstash.db_models.reference_folder import ReferenceFolder, ReferenceFolderStatus
from pixlstash.pixl_logging import get_logger
from pixlstash.services.folder_structure_commit_service import (
    withdraw_deferred_claims,
)
from pixlstash.services.layout_move_service import (
    close_folder_moves,
    open_folder_moves,
    repoint_moved_pictures,
)
from pixlstash.services.model_mover import (
    discard_partial,
    file_signature,
    publish_no_clobber,
    unlink_source,
)
from pixlstash.services.portable_identity import (
    _fsync_directory,
    _fsync_file_and_parent,
)
from pixlstash.services.scrapheap_service import (
    file_is_the_row_picture,
    is_vanished,
)
from pixlstash.services.set_lock_service import (
    enforce_pictures_not_locked,
    locked_picture_ids,
)
from pixlstash.utils.caption_file_utils import (
    SIDECAR_TYPE_DESCRIPTION,
    SIDECAR_TYPE_TAGS,
    CaptionOwners,
    detect_folder_suffixes,
    get_sidecar_mtime,
    is_safe_sidecar_suffix,
    parse_caption_tags,
    read_caption_text,
    recorded_sidecar,
    resolve_typed_sidecar,
    suffixes_collide,
    write_sidecar,
    writeback_path,
)
from pixlstash.utils.host_open import open_in_file_manager
from pixlstash.utils.host_path_utils import is_absolute_host_path, normalize_host_path
from pixlstash.utils.library_roots import (
    holding_folder_overlap_lock,
    refuse_overlapping_folder,
)
from pixlstash.utils.library_layout import (
    DEFAULT_LAYOUT,
    folder_name,
    parse_layout,
)
from pixlstash.utils.reference_folder_validator import (
    NUL_PATH_ERROR,
    validate_reference_folder_conflicts,
    resolve_and_validate_folder_path,
    validate_reference_folder_path,
    validate_reference_folder_accessible,
    validate_reference_root,
)
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.path_utils import (
    path_is_within,
    real_path,
    resolve_path_within,
)
from pixlstash.utils.service.caption_utils import (
    caption_owners,
    deletion_times,
    replace_tags_from_caption_file,
)
from pixlstash.utils.service.smart_score_invalidation import (
    invalidate_on_anomaly_change,
)
from pixlstash.utils.service.source_links import clear_links_to_source_pictures
from sqlmodel import Session, select

logger = get_logger(__name__)


def _validate_suffix_pair(
    tags_suffix: Optional[str], description_suffix: Optional[str]
) -> None:
    """Refuse one suffix for both kinds: one file cannot hold both, and the
    two write-backs would overwrite each other (`suffixes_collide`)."""
    if suffixes_collide(tags_suffix, description_suffix):
        raise HTTPException(
            status_code=400,
            detail=(
                "Tags and descriptions cannot share a suffix; they would share "
                "one file and overwrite each other."
            ),
        )


def _validate_sidecar_suffix(suffix: str) -> None:
    """Reject a sidecar suffix that is not a bare filename fragment.

    This is the API trust boundary for the rule defined by
    ``caption_file_utils.is_safe_sidecar_suffix``; the folder scan and
    ``sidecar_path`` enforce the same rule on the other paths into the config.

    Args:
        suffix: The candidate sidecar suffix from the request.

    Raises:
        HTTPException: 400 when the suffix contains a path separator or "..".
    """
    if not is_safe_sidecar_suffix(suffix):
        raise HTTPException(
            status_code=400,
            detail=(
                "Sidecar suffix may only contain letters, digits, '.', '_' and "
                "'-' (no path separators or '..')."
            ),
        )


def _flush_copy(path: str) -> None:
    """Flush the copy at *path* and its folder to disk, as a move between
    drives must before it removes the source. The flush opens the copy for
    reading and writing, so the copy is made readable and writable by its
    owner for it."""
    if hasattr(os, "O_NOFOLLOW"):
        # Through a descriptor, so a link swapped in at the name never gets it.
        # O_NONBLOCK: a read-only open waits forever on a named pipe there.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            mode = os.fstat(fd).st_mode
            os.fchmod(fd, mode | stat.S_IREAD | stat.S_IWRITE)
            try:
                _fsync_file_and_parent(path)
            finally:
                os.fchmod(fd, mode)
        finally:
            os.close(fd)
        return
    # Windows has no O_NOFOLLOW; its chmod only sets the read-only attribute.
    mode = os.stat(path).st_mode
    os.chmod(path, mode | stat.S_IREAD | stat.S_IWRITE)
    try:
        _fsync_file_and_parent(path)
    finally:
        os.chmod(path, mode)


def _copy_and_flush(source: str, destination: str) -> None:
    """``shutil.move``'s copy between drives, after which it deletes the source,
    so the copy is flushed to disk first. ``copy2``, not ``copyfile``: on
    Windows it also copies the file's alternate data streams."""
    shutil.copy2(source, destination)
    _flush_copy(destination)


def _move_and_flush(source: str, destination: str) -> None:
    """``shutil.move``, with a folder's copy on another drive on disk before
    the folder goes. ``shutil.move`` removes the folder as soon as it is
    copied, and ``_copy_and_flush`` flushes each file and the folder holding
    it, but not the names of the folders themselves."""
    if os.path.islink(source) or not os.path.isdir(source):
        shutil.move(source, destination, copy_function=_copy_and_flush)
        return
    try:
        os.rename(source, destination)
        return
    except OSError as exc:
        logger.debug(
            "Could not rename %s to %s (%s); copying it instead.",
            source,
            destination,
            exc,
        )
    if path_is_within(destination, source):
        raise shutil.Error(
            "Cannot move a directory '%s' into itself '%s'." % (source, destination)
        )
    shutil.copytree(source, destination, symlinks=True, copy_function=_copy_and_flush)
    for folder, _subfolders, _files in os.walk(destination):
        _fsync_directory(folder)
    _fsync_directory(os.path.dirname(destination))
    shutil.rmtree(source)


def _roll_back_moves(
    rollback_moves: list[tuple[str, str]], move_back: Callable[[str, str], None]
) -> dict[str, bool]:
    """Move each ``(destination, source)`` back with *move_back*, last one first.

    One that fails is logged and does not stop the rest. Returns, by
    destination, whether that move was taken back.
    """
    put_back = {}
    for destination, source in reversed(rollback_moves):
        try:
            if os.path.lexists(source):
                raise FileExistsError(errno.EEXIST, "The old name is taken", source)
            move_back(destination, source)
            put_back[destination] = True
        except Exception as exc:
            logger.warning("Failed to roll back move %s: %s", destination, exc)
            put_back[destination] = False
    return put_back


def _rollback_relocation(
    rollback_moves: list[tuple[str, str]],
    destination_existed: bool,
    new_root: str,
) -> dict[str, bool]:
    """Undo the filesystem side of a failed reference-folder relocation.

    Moves every already-relocated entry back to its original path and, when the
    destination root was freshly created for this relocation, removes the now-empty
    root. Best-effort per entry: a move or rmdir that fails is logged with context
    rather than raised, so a single failure cannot abort the rest of the rollback.

    Args:
        rollback_moves: (destination, source) pairs recorded as each entry moved,
            replayed in reverse to walk entries back to their origin.
        destination_existed: Whether ``new_root`` predated this relocation. When
            False the empty root is removed as part of the rollback.
        new_root: The relocation destination root.

    Returns:
        What :func:`_roll_back_moves` returns.
    """
    put_back = _roll_back_moves(rollback_moves, _move_and_flush)
    if not destination_existed and os.path.isdir(new_root):
        try:
            os.rmdir(new_root)
        except OSError as exc:
            logger.debug(
                "Failed to remove destination root %s during relocation rollback: %s",
                new_root,
                exc,
            )
    return put_back


class ReferenceFolderCreateRequest(BaseModel):
    folder: str
    label: Optional[str] = None
    host_path: Optional[str] = None
    sync_descriptions: Optional[bool] = None
    sync_tags: Optional[bool] = None
    description_suffix: Optional[str] = None
    tags_suffix: Optional[str] = None


class ReferenceFolderUpdateRequest(BaseModel):
    folder: Optional[str] = None
    label: Optional[str] = None
    allow_delete_file: Optional[bool] = None
    sync_descriptions: Optional[bool] = None
    sync_tags: Optional[bool] = None
    description_suffix: Optional[str] = None
    tags_suffix: Optional[str] = None
    host_path: Optional[str] = None
    layout: Optional[str] = Field(
        default=None,
        description=(
            "Reserved. **A reference folder cannot be given a layout in this "
            "version**: any value other than `null` is refused with a 400. "
            "PixlStash never reorganises a folder you curate yourself, so "
            "without a layout it places nothing here and moves nothing here, "
            "whatever changes about the pictures. Layouts apply to the "
            "library's own root instead. `null`, the default, is accepted and "
            "leaves the folder alone."
        ),
    )
    layout_unfiled: Optional[str] = Field(
        default=None,
        description=(
            "The folder a picture with nothing to file it by is written to. "
            "One safe path component; `null` means `Unassigned`."
        ),
    )


class ReferenceFolderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    folder: str
    host_path: Optional[str]
    label: str
    allow_delete_file: bool
    sync_descriptions: bool
    sync_tags: bool
    description_suffix: Optional[str]
    tags_suffix: Optional[str]
    status: str
    last_scanned: Optional[float]
    layout: Optional[str] = None
    layout_unfiled: Optional[str] = None
    relocation: Optional[dict] = None


class MoveReferencePicturesRequest(BaseModel):
    picture_ids: list[int]
    destination_subpath: Optional[str] = None


class MoveReferencePicturesResponse(BaseModel):
    status: str
    moved_count: int
    moved_picture_ids: list[int]
    failures: list[dict] = Field(default_factory=list)


class RelocateReferenceFolderRequest(BaseModel):
    destination_folder: str


class RelocateReferenceFolderResponse(BaseModel):
    status: str
    id: int
    old_folder: str
    new_folder: str
    moved_entry_count: int
    rewritten_count: int
    moved_picture_ids: list[int]


class ReferenceFolderMetadataRequest(BaseModel):
    scope_path: Optional[str] = None
    types: list[str]


class ReferenceFolderMetadataResponse(BaseModel):
    status: str
    scope_path: str
    types: list[str]
    tags_count: int = 0
    descriptions_count: int = 0
    skipped_count: int = 0


class ReferenceFolderDetectResponse(BaseModel):
    """Sidecar naming convention detected inside a folder, used to prefill the
    Add-folder dialog."""

    tags_suffix: Optional[str]
    description_suffix: Optional[str]
    found_tags: bool
    found_descriptions: bool


class ReferenceFoldersListResponse(BaseModel):
    in_docker: bool
    has_pending: bool
    image_root: Optional[str]
    folders: list[ReferenceFolderResponse]


class ReferenceFolderDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    id: int


class ServerRestartResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str


class ReferenceFolderOpenResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str


def create_router(server) -> APIRouter:
    """Create the reference-folders API router.

    Args:
        server: The Server instance providing vault/db/auth access.

    Returns:
        Configured APIRouter with all reference-folder endpoints.
    """
    router = APIRouter()

    # Owner identity + locality for every reference-folder host operation
    # (LOCAL_OWNER_ONLY, and the LOOPBACK_OWNER_ONLY red-line routes /open and
    # /server/restart) are enforced by the centralised authz gate before the
    # handler runs - no inline owner check lives here (backend refactor plan Step 5).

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

    def _normalize_suffix(value: Optional[str]) -> Optional[str]:
        """Trim and validate a sidecar suffix; empty means "auto / not configured".

        The suffix is concatenated onto an image's path stem to locate and write
        its sidecar, so it must be a bare filename fragment with no path
        separators or ``..``; otherwise a crafted value would let the write-back
        escape the reference folder (path traversal to arbitrary file write).
        """
        if value is None:
            return None
        suffix = str(value).strip()
        if not suffix:
            return None
        _validate_sidecar_suffix(suffix)
        return suffix

    def _to_response(rf: ReferenceFolder) -> ReferenceFolderResponse:
        return ReferenceFolderResponse(
            id=rf.id,
            folder=rf.folder,
            host_path=rf.host_path,
            label=rf.label,
            allow_delete_file=rf.allow_delete_file,
            sync_descriptions=rf.sync_descriptions,
            sync_tags=rf.sync_tags,
            description_suffix=rf.description_suffix,
            tags_suffix=rf.tags_suffix,
            status=rf.status,
            last_scanned=rf.last_scanned,
            layout=rf.layout,
            layout_unfiled=rf.layout_unfiled,
        )

    def _is_within_path(path: str, root: str) -> bool:
        try:
            path_real = os.path.realpath(os.path.normpath(path))
            root_real = os.path.realpath(os.path.normpath(root))
            return os.path.commonpath([path_real, root_real]) == root_real
        except (OSError, ValueError):
            return False

    def _resolve_scope_path(root: str, scope_path: Optional[str]) -> str:
        root_real = os.path.realpath(os.path.normpath(root))
        raw_scope = str(scope_path).strip() if scope_path else ""
        if not raw_scope:
            return root_real
        if os.path.isabs(raw_scope):
            # Before realpath, which raises on a NUL byte.
            if "\x00" in raw_scope:
                raise HTTPException(status_code=400, detail=NUL_PATH_ERROR)
            # Under a path map the folder is saved by its host path, so a scope
            # under it may be named by its host path too. One already inside the
            # root is taken as given: a host prefix can cover the root itself.
            if not _is_within_path(raw_scope, root_real):
                raw_scope = server.path_mapper.resolve(raw_scope)
            # An absolute scope must already sit inside the root. Reduce it to
            # the relative remainder so the user-controlled value flows through
            # resolve_path_within - the traversal sanitizer the rest of this
            # module (and CodeQL's taint analysis) relies on - instead of a
            # bespoke containment check the analyser cannot see. os.path.relpath
            # is called only after confirming the same root, so it cannot raise
            # on a cross-drive path.
            abs_real = os.path.realpath(os.path.normpath(raw_scope))
            if not _is_within_path(abs_real, root_real):
                raise HTTPException(
                    status_code=400,
                    detail="Scope path is outside the reference folder.",
                )
            raw_scope = os.path.relpath(abs_real, root_real)
        try:
            return resolve_path_within(root_real, raw_scope)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="Scope path is outside the reference folder.",
            ) from exc

    def _validate_destination_dir(root: str, subpath: Optional[str]) -> str:
        destination = _resolve_scope_path(root, subpath)
        if not os.path.isdir(destination):
            raise HTTPException(
                status_code=404,
                detail="Destination folder not found on disk.",
            )
        return destination

    def _validate_reference_folder_conflicts(
        session: Session,
        folder: str,
        *,
        exclude_id: int | None = None,
    ) -> None:
        # The rule itself lives in `reference_folder_validator`, shared with the
        # folder-structure commit's own `register_reference_folder`: this route
        # is not the only thing that registers a root, and the two answering
        # differently is what let a commit accept a root containing image_root.
        error = validate_reference_folder_conflicts(
            session,
            folder,
            os.path.normpath(getattr(server.vault, "image_root", "") or ""),
            exclude_id=exclude_id,
        )
        if error:
            raise HTTPException(status_code=409, detail=error)

    def _sidecar_suffix_for_move(image_path: str, sidecar_path: str) -> str | None:
        if not sidecar_path:
            return None
        if os.path.normpath(os.path.dirname(image_path)) != os.path.normpath(
            os.path.dirname(sidecar_path)
        ):
            return None
        image_stem = os.path.splitext(image_path)[0]
        if not sidecar_path.startswith(image_stem):
            return None
        suffix = sidecar_path[len(image_stem) :]
        return suffix or None

    def _sidecar_sibling_path(base_path: str, suffix: str) -> str:
        """Build the sidecar path for *base_path* + *suffix*, kept beside it.

        The suffix is read off a filename on disk, so it is joined through
        ``resolve_path_within`` rather than concatenated: a suffix carrying a
        path separator must not relocate the sidecar out of the destination
        directory.

        Args:
            base_path: The moved image path the sidecar belongs to.
            suffix: The sidecar's trailing extension, e.g. ``.txt``.

        Returns:
            The resolved sidecar path inside ``dirname(base_path)``.

        Raises:
            HTTPException: If the suffix would escape the destination folder.
        """
        directory = os.path.dirname(base_path)
        stem = os.path.splitext(os.path.basename(base_path))[0]
        try:
            return resolve_path_within(directory, stem + suffix)
        except ValueError:
            logger.warning(
                "Rejected sidecar suffix %r escaping destination %s for %s",
                suffix,
                directory,
                base_path,
            )
            raise HTTPException(
                status_code=400,
                detail="Sidecar path would escape the destination folder.",
            )

    def _copy_beside(source: str, destination: str) -> tuple[str, tuple | None]:
        """Copy *source*, or make a symlink again, at an unused name beside
        *destination*, and flush the copy to disk. That name leaves out the
        picture's, so a long one still fits.

        Returns:
            The copy's path, and the file signature *source* had before the
            copy.
        """
        copied = file_signature(source)
        staged = os.path.join(
            os.path.dirname(destination),
            f".pixlstash-{uuid.uuid4().hex}.part",
        )
        try:
            if os.name == "nt" and sys.version_info >= (3, 12):
                # From Python 3.12, copy2 on Windows copies with CopyFile2,
                # which keeps the file's other streams, such as
                # Zone.Identifier; copyfile copies only the main one. Before
                # 3.12, copy2 is the two steps below.
                shutil.copy2(source, staged, follow_symlinks=False)
            else:
                # copy2's two steps apart: a source removed once the copy has
                # opened it is found gone only by copystat, and its copied
                # bytes are then the only ones left. The source's removal
                # once the copy is published reports it.
                shutil.copyfile(source, staged, follow_symlinks=False)
                try:
                    shutil.copystat(source, staged, follow_symlinks=False)
                except FileNotFoundError:
                    logger.info(
                        "%s was gone before its times could be copied; the copy"
                        " keeps its bytes without them.",
                        source,
                    )
        except Exception:
            discard_partial(staged)
            raise
        # A symlink is copied as the link, which cannot be opened to flush.
        if not os.path.islink(staged):
            try:
                _flush_copy(staged)
            except OSError:
                _discard_copy(source, staged, copied)
                raise
        return staged, copied

    def _discard_copy(source: str, staged: str, copied: tuple | None) -> None:
        """Remove *staged*, the copy of *source*, while *source* is still the
        file that was copied. Otherwise the copy holds the only bytes left of
        that file, so it stays."""
        if file_signature(source) == copied:
            discard_partial(staged)
            return
        logger.warning(
            "Kept %s, the only copy left of %s: that file was gone or replaced"
            " once it was copied.",
            staged,
            source,
        )

    def _move_file(
        source: str, destination: str, unpublished: list | None = None
    ) -> None:
        """Move *source* to *destination* without replacing anything there.

        Across devices the file is copied beside *destination* and published
        from there. The source goes last, once the copy holds the name and is
        on disk, and only while it is still the file that was copied; one that
        cannot be removed takes its copy away again, if the copy is still the
        file at that name. A source removed, or replaced by another file, once
        the copy has opened it counts as moved: the copy has all its bytes.

        A caller that tries another name when this one is taken passes
        *unpublished*: a copy the taken name refused then waits there, and the
        next call publishes that copy instead of copying *source* again, which
        may be gone or replaced by then. The caller removes a copy still
        waiting when it gives up, unless *source* is gone or replaced.

        Raises:
            FileExistsError: If *destination* is taken; nothing was moved.
        """
        if unpublished:
            staged, copied = unpublished.pop()
        else:
            try:
                publish_no_clobber(source, destination)
                return
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                logger.debug(
                    "Could not move %s to %s (%s); copying it instead.",
                    source,
                    destination,
                    exc,
                )
            staged, copied = _copy_beside(source, destination)
        # Read before publishing: once published, another program can save
        # over the copy, and the cleanup below must not take its file.
        published = file_signature(staged)
        try:
            publish_no_clobber(staged, destination)
        except FileExistsError:
            if unpublished is None:
                _discard_copy(source, staged, copied)
            else:
                unpublished.append((staged, copied))
            raise
        except Exception:
            _discard_copy(source, staged, copied)
            raise
        try:
            # The copy's name has to be on disk before the source goes: no
            # journal orders the writes of two drives.
            _fsync_directory(os.path.dirname(destination))
        except OSError:
            if file_signature(source) == copied:
                unlink_source(destination, published)
            else:
                logger.warning(
                    "Kept %s, the only copy left of %s: that file was gone or"
                    " replaced once it was copied.",
                    destination,
                    source,
                )
            raise
        if unlink_source(source, copied):
            return
        if file_signature(source) != copied:
            # Another program removed or replaced the source during the copy,
            # so the copy is the only one left of the picture.
            logger.warning(
                "%s was gone or replaced once it was copied to %s; the copy stays.",
                source,
                destination,
            )
            return
        if not unlink_source(destination, published):
            logger.warning(
                "Kept %s after a failed move of %s onto it: it no longer read as"
                " the copy (another file took its name, or on FAT or exFAT the"
                " rename that published it gave it a new file id), or it could"
                " not be removed.",
                destination,
                source,
            )
        raise OSError(f"Could not remove {source} once it was copied.")

    def _move_to_free_name(
        source_path: str,
        destination_dir: str,
        sidecar_suffixes: list[str],
        unpublished: list | None = None,
        before_move: Callable[[str], None] | None = None,
    ) -> str:
        """Move *source_path* to the first free name in *destination_dir*.

        A name counts as free only when no file named after it with one of
        *sidecar_suffixes* is there either. The next name is tried when
        another writer took one between the check and the move. A copy that
        a taken name refused, here or in the caller's *unpublished*, goes to
        the next name, and is removed if none takes it while *source_path* is
        still the file that was copied. *before_move* is called with each
        path just before the file is moved to it.

        Returns:
            The path the file now has.
        """
        if unpublished is None:
            unpublished = []
        base_name = os.path.basename(source_path)
        stem, ext = os.path.splitext(base_name)
        counter = 0
        try:
            while True:
                candidate_name = base_name if counter == 0 else f"{stem}_{counter}{ext}"
                try:
                    candidate = resolve_path_within(destination_dir, candidate_name)
                except ValueError:
                    raise HTTPException(
                        status_code=400,
                        detail="Destination path would escape the reference folder.",
                    )
                collisions = [candidate]
                collisions.extend(
                    _sidecar_sibling_path(candidate, suffix)
                    for suffix in sidecar_suffixes
                )
                if not any(os.path.exists(path) for path in collisions):
                    os.makedirs(os.path.dirname(candidate), exist_ok=True)
                    if before_move is not None:
                        before_move(candidate)
                    try:
                        _move_file(source_path, candidate, unpublished)
                        return candidate
                    except FileExistsError:
                        logger.info(
                            "%s was taken after it was checked; trying the next name.",
                            candidate,
                        )
                counter += 1
        finally:
            for staged, copied in unpublished:
                _discard_copy(source_path, staged, copied)

    def _close_failed_moves(
        opened: dict[int, tuple[str, str]],
        before: dict[str, tuple | None],
        put_back: dict[str, bool],
    ) -> None:
        """End the journalled moves of a failed request, each picture at its file.

        A file is back when the roll-back moved it, and never left when the one
        at its old path is still the one in *before*. Another file there says
        nothing. A file that stayed at its new path has its picture pointed
        there. Any other move stays open, for the next scan to look again.
        """
        # A next name is tried only when another file had the one before.
        last = {old_path: journal_id for journal_id, (old_path, _) in opened.items()}
        ended, stayed = [], {}
        for journal_id, (old_path, new_path) in opened.items():
            entries = (new_path, *map(str, pathlib.PurePath(new_path).parents))
            back = next((put_back[path] for path in entries if path in put_back), None)
            if back is None:
                if (
                    last[old_path] != journal_id
                    or file_signature(old_path) == before[old_path]
                ):
                    ended.append(journal_id)
            elif back:
                ended.append(journal_id)
            elif os.path.isfile(new_path):
                stayed[journal_id] = (old_path, new_path)

        def close(session: Session) -> list[tuple[str, str]]:
            taken_back = close_folder_moves(session, ended, server.path_mapper)
            close_folder_moves(session, list(stayed), server.path_mapper, stayed=True)
            session.commit()
            return taken_back

        try:
            taken_back = server.vault.db.run_task(close, priority=DBPriority.IMMEDIATE)
        except Exception as exc:
            logger.error(
                "Could not end %d journalled move(s) after a failed move (%s): a "
                "deletion of those files is not seen until the journal expires.",
                len(ended) + len(stayed),
                exc,
            )
        else:
            _carry_cached_files([*taken_back, *stayed.values()])

    def _carry_cached_files(pairs) -> None:
        """Carry each moved picture's thumbnail and derived files to its new
        stored path. Run after the rows are committed, so a rolled-back move
        leaves them where the rows still point."""
        image_root = getattr(server.vault, "image_root", None)
        for old_path, new_path in pairs:
            ImageUtils.carry_thumbnail(image_root, old_path, new_path)

    def _rewrite_path_under_root(path: str | None, old_root: str, new_root: str):
        if not path:
            return None, False
        if not _is_within_path(path, old_root):
            return path, False
        rel = os.path.relpath(os.path.realpath(os.path.normpath(path)), old_root)
        try:
            return resolve_path_within(new_root, rel), True
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Rewritten path would escape the reference folder.",
            )

    def _validate_relocation_destination(
        session: Session,
        folder_id: int,
        old_root: str,
        destination_folder: str,
    ) -> str:
        if server.running_in_docker():
            raise HTTPException(
                status_code=400,
                detail="Reference folder relocation is not available in Docker mode.",
            )
        new_root, error = resolve_and_validate_folder_path(destination_folder)
        if error:
            raise HTTPException(status_code=400, detail=error)
        if new_root == old_root:
            raise HTTPException(
                status_code=400,
                detail="Choose a different destination folder.",
            )
        if _is_within_path(new_root, old_root) or _is_within_path(old_root, new_root):
            raise HTTPException(
                status_code=409,
                detail="Destination folder must not be inside or contain the current reference folder.",
            )
        _validate_reference_folder_conflicts(session, new_root, exclude_id=folder_id)
        return new_root

    def _rewrite_reference_folder_picture_paths(
        session: Session,
        folder_id: int,
        old_root: str,
        new_root: str,
    ) -> tuple[int, list[int], list[tuple[str, str]]]:
        pictures = session.exec(
            select(Picture).where(Picture.reference_folder_id == folder_id)
        ).all()
        rewritten = 0
        moved_picture_ids: list[int] = []
        moved_paths: list[tuple[str, str]] = []
        for pic in pictures:
            path_rewritten = False
            new_path, path_rewritten = _rewrite_path_under_root(
                pic.file_path, old_root, new_root
            )
            new_tags, tags_rewritten = _rewrite_path_under_root(
                pic.tags_file, old_root, new_root
            )
            new_description, description_rewritten = _rewrite_path_under_root(
                pic.description_file, old_root, new_root
            )
            if path_rewritten:
                moved_paths.append((pic.file_path, new_path))
                pic.file_path = new_path
                pic.original_file_name = os.path.basename(new_path)
                rewritten += 1
                if pic.id is not None:
                    moved_picture_ids.append(pic.id)
            if tags_rewritten:
                pic.tags_file = new_tags
            if description_rewritten:
                pic.description_file = new_description
            if path_rewritten or tags_rewritten or description_rewritten:
                session.add(pic)
        return rewritten, moved_picture_ids, moved_paths

    def _metadata_types(types: list[str]) -> set[str]:
        allowed = {SIDECAR_TYPE_TAGS, SIDECAR_TYPE_DESCRIPTION, "descriptions"}
        requested = {str(t).strip().lower() for t in types or []}
        if not requested or not requested.issubset(allowed):
            raise HTTPException(
                status_code=400,
                detail="types must include tags and/or descriptions.",
            )
        if "descriptions" in requested:
            requested.remove("descriptions")
            requested.add(SIDECAR_TYPE_DESCRIPTION)
        return requested

    def _pictures_for_metadata_scope(
        session: Session,
        folder_id: int,
        root: str,
        scope_path: str,
    ) -> tuple[list[Picture], CaptionOwners]:
        pictures = session.exec(
            select(Picture).where(Picture.reference_folder_id == folder_id)
        ).all()
        scoped = []
        for pic in pictures:
            if not pic.file_path:
                continue
            if not _is_within_path(pic.file_path, root):
                continue
            if _is_within_path(pic.file_path, scope_path):
                scoped.append(pic)
        # Of the whole folder: a picture outside the scope can have the name.
        owners = CaptionOwners(
            {p.file_path: p for p in pictures if p.file_path},
            deletion_times(session),
        )
        return scoped, owners

    def _import_sidecar(
        owners: CaptionOwners,
        pic: Picture,
        sidecar_type: str,
        suffix: str | None,
        root: str,
    ) -> str | None:
        """The file a metadata import reads *sidecar_type* of *pic* from.

        Found by its name, as the folder is set up now; a picture that shares
        its name with another one keeps to the file it has recorded.
        """
        own, own_ext = owners.own_sidecar(pic, pic.file_path, sidecar_type, suffix)
        recorded = recorded_sidecar(pic.file_path, own) if own_ext else None
        return recorded or resolve_typed_sidecar(
            pic.file_path, sidecar_type, suffix, root, own_ext=own_ext
        )

    # -------------------------------------------------------------------------
    # CRUD
    # -------------------------------------------------------------------------

    @router.get(
        "/reference-folders",
        summary="List reference folders",
        description="Returns all reference folders and metadata about the current runtime mode.",
        response_model=ReferenceFoldersListResponse,
        tags=["folders"],
    )
    def list_reference_folders(request: Request):
        server.auth.require_user_id(request)
        if getattr(request.state, "token_scope", None) is not None:
            return ReferenceFoldersListResponse(
                in_docker=server.running_in_docker(),
                has_pending=False,
                image_root=None,
                folders=[],
            )

        def fetch(session: Session):
            return session.exec(
                select(ReferenceFolder).order_by(ReferenceFolder.id)
            ).all()

        folders = server.vault.db.run_immediate_read_task(fetch)
        has_pending = any(
            f.status == ReferenceFolderStatus.PENDING_MOUNT for f in folders
        )
        return ReferenceFoldersListResponse(
            in_docker=server.running_in_docker(),
            has_pending=has_pending,
            image_root=getattr(server.vault, "image_root", None),
            folders=[_to_response(f) for f in folders],
        )

    @router.get(
        "/reference-folders/detect-sidecars",
        summary="Detect sidecar naming convention in a folder",
        description=(
            "Scans a candidate folder for existing tags/description sidecar files "
            "and returns the most common filename suffix found for each type, so "
            "the Add-folder dialog can pre-fill sensible defaults. Returns empty "
            "results when the path is not yet accessible (e.g. an unmounted Docker "
            "volume)."
        ),
        response_model=ReferenceFolderDetectResponse,
        tags=["folders"],
    )
    def detect_reference_folder_sidecars(request: Request, path: str):
        folder = os.path.normpath(path)
        error = validate_reference_folder_path(folder)
        if error:
            raise HTTPException(status_code=400, detail=error)
        if not os.path.isdir(folder):
            # Path not reachable yet (e.g. Docker pending mount) - no detection.
            return ReferenceFolderDetectResponse(
                tags_suffix=None,
                description_suffix=None,
                found_tags=False,
                found_descriptions=False,
            )
        return ReferenceFolderDetectResponse(**detect_folder_suffixes(folder))

    @router.post(
        "/reference-folders",
        summary="Add a reference folder",
        description=(
            "Adds a new reference folder. The path must be absolute and must not "
            "point to a restricted system directory. In Docker mode the folder is "
            "created with status 'pending_mount' and requires a server restart to "
            "mount-verify the path. Outside Docker the path is verified immediately "
            "and the folder becomes 'active' (or 'mount_error') right away."
        ),
        response_model=ReferenceFolderResponse,
        tags=["folders"],
    )
    @holding_folder_overlap_lock
    def create_reference_folder(
        request: Request,
        payload: ReferenceFolderCreateRequest = Body(...),
    ):

        folder = os.path.normpath(payload.folder)
        host_path = _normalize_optional_host_path(payload.host_path)
        error = validate_reference_root(folder)
        if error:
            raise HTTPException(status_code=400, detail=error)
        # Stored resolved, because the check above resolves. Keeping the link's
        # own name would leave the row naming one directory and the scan walking
        # another, and repointing the link afterwards would silently move the
        # folder somewhere the blocklist never saw. `model_folders.py` already
        # does this and its comment says this route did too; it did not.
        folder = os.path.realpath(folder)
        # `_validate_reference_folder_conflicts` covers `image_root` and the
        # other reference-folder rows. Other registered libraries and the watch
        # folders are refused here, in either direction (#1223).
        #
        # Before the DB task, not inside it: a read nested in `run_task` would
        # be a session inside a session.
        refuse_overlapping_folder(folder, server, server.vault)

        label = payload.label if payload.label is not None else os.path.basename(folder)

        # Outside Docker we can check accessibility right now; inside Docker the
        # volume may not be mounted yet so we defer to the next server restart.
        in_docker = server.running_in_docker()
        if in_docker and host_path is None:
            raise HTTPException(
                status_code=400,
                detail="Host path is required in Docker mode.",
            )
        if not in_docker:
            access_error = validate_reference_folder_accessible(folder)
            initial_status = (
                ReferenceFolderStatus.ACTIVE
                if access_error is None
                else ReferenceFolderStatus.MOUNT_ERROR
            )
        else:
            initial_status = ReferenceFolderStatus.PENDING_MOUNT

        def insert(session: Session):
            existing = session.exec(
                select(ReferenceFolder).where(ReferenceFolder.folder == folder)
            ).first()
            if existing is not None:
                raise HTTPException(
                    status_code=409,
                    detail="A reference folder with this path already exists.",
                )
            _validate_reference_folder_conflicts(session, folder)
            tags_suffix = _normalize_suffix(payload.tags_suffix)
            description_suffix = _normalize_suffix(payload.description_suffix)
            _validate_suffix_pair(tags_suffix, description_suffix)
            rf = ReferenceFolder(
                folder=folder,
                host_path=host_path,
                label=label,
                allow_delete_file=False,
                sync_descriptions=bool(payload.sync_descriptions),
                sync_tags=bool(payload.sync_tags),
                description_suffix=description_suffix,
                tags_suffix=tags_suffix,
                status=initial_status,
                # This is the sole deliberate folder (re-)add path, so mark it
                # for an explicit re-import: the first scan to complete will
                # override the permanent-deletion ledger for files found on disk
                # (re-importing removed-but-kept files and clearing their
                # deleted_file_log rows) and then clear this flag. No routine
                # path (update/rename/relocate/mount-recovery/periodic re-scan)
                # sets it, so a routine scan can never trigger the override.
                pending_reimport=True,
            )
            session.add(rf)
            session.commit()
            session.refresh(rf)
            return rf

        rf = server.vault.db.run_task(insert, priority=DBPriority.IMMEDIATE)
        logger.info(
            "Reference folder added: %s (label=%r, status=%s)",
            folder,
            label,
            initial_status,
        )
        server.vault.watch_reference_folder(rf.id, rf.folder)
        # For non-Docker activations wake the work planner so the initial scan
        # starts promptly rather than waiting for the next scheduler tick.
        if not in_docker and initial_status == ReferenceFolderStatus.ACTIVE:
            from pixlstash.event_types import EventType

            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "source": "ui",
                    "origin_client_id": getattr(
                        request.state, "origin_client_id", None
                    ),
                    "change_kind": "updated",
                },
            )
        return _to_response(rf)

    @router.patch(
        "/reference-folders/{folder_id}",
        summary="Update a reference folder",
        description="Updates editable fields for a reference folder.",
        response_model=ReferenceFolderResponse,
        tags=["folders"],
    )
    @holding_folder_overlap_lock
    def update_reference_folder(
        folder_id: int,
        request: Request,
        payload: ReferenceFolderUpdateRequest = Body(...),
    ):
        # Repointing a row is a destination check like the create route's, and
        # for the same reason it runs before the DB task rather than inside it.
        if "folder" in payload.model_fields_set and payload.folder is not None:
            candidate, error = resolve_and_validate_folder_path(payload.folder)
            if error:
                raise HTTPException(status_code=400, detail=error)
            # This row is not a conflict with itself: a PATCH may repoint it, or
            # carry the folder unchanged beside another field, and `update`
            # below treats an unchanged path as a no-op. Read here rather than
            # in `update`, since the check cannot run inside that session; a
            # missing row is left to `update` to 404.
            current = server.vault.db.run_immediate_read_task(
                lambda session: getattr(
                    session.get(ReferenceFolder, folder_id), "folder", None
                )
            )
            refuse_overlapping_folder(candidate, server, server.vault, exclude=current)

        repointed_paths: list[tuple[str, str]] = []
        dropped_paths: list[str] = []

        def update(session: Session):
            rf = session.get(ReferenceFolder, folder_id)
            if rf is None:
                raise HTTPException(
                    status_code=404, detail="Reference folder not found."
                )
            relocation_report = None
            old_folder = os.path.normpath(rf.folder)
            if "folder" in payload.model_fields_set and payload.folder is not None:
                new_folder = os.path.normpath(payload.folder)
                error = validate_reference_root(new_folder)
                if error:
                    raise HTTPException(status_code=400, detail=error)
                # Resolved for the same reason the create route resolves: this
                # is where an existing folder is repointed, so a link accepted
                # here would name one directory in the row and walk another.
                new_folder = os.path.realpath(new_folder)
                _validate_reference_folder_conflicts(
                    session, new_folder, exclude_id=folder_id
                )
                if new_folder != old_folder:
                    missing: list[dict] = []
                    unmatched: list[dict] = []
                    rewritten = 0
                    # The row holds host paths and the pictures container
                    # paths, so the rewrite goes through the path map.
                    old_root = server.path_mapper.resolve(old_folder)
                    new_root = server.path_mapper.resolve(new_folder)
                    pictures = session.exec(
                        select(Picture).where(Picture.reference_folder_id == folder_id)
                    ).all()
                    for pic in pictures:
                        new_path, path_rewritten = _rewrite_path_under_root(
                            pic.file_path, old_root, new_root
                        )
                        new_tags, tags_rewritten = _rewrite_path_under_root(
                            pic.tags_file, old_root, new_root
                        )
                        new_description, description_rewritten = (
                            _rewrite_path_under_root(
                                pic.description_file, old_root, new_root
                            )
                        )
                        if path_rewritten:
                            old_path = pic.file_path
                            pic.file_path = new_path
                            pic.original_file_name = os.path.basename(new_path)
                            rewritten += 1
                            if os.path.isfile(new_path):
                                try:
                                    new_sha = ImageUtils.calculate_hash_from_file_path(
                                        new_path
                                    )
                                    if pic.pixel_sha and new_sha == pic.pixel_sha:
                                        repointed_paths.append((old_path, new_path))
                                        old_path = None
                                    if pic.pixel_sha and new_sha != pic.pixel_sha:
                                        unmatched.append(
                                            {
                                                "picture_id": pic.id,
                                                "path": new_path,
                                                "expected_pixel_sha": pic.pixel_sha,
                                                "actual_pixel_sha": new_sha,
                                            }
                                        )
                                    elif not pic.pixel_sha:
                                        pic.pixel_sha = new_sha
                                except Exception as exc:
                                    unmatched.append(
                                        {
                                            "picture_id": pic.id,
                                            "path": new_path,
                                            "error": str(exc),
                                        }
                                    )
                            else:
                                missing.append(
                                    {
                                        "picture_id": pic.id,
                                        "path": new_path,
                                    }
                                )
                            if old_path:
                                # Not the same picture there (or none): its
                                # cached files describe the old one.
                                dropped_paths.append(old_path)
                        if tags_rewritten:
                            pic.tags_file = new_tags
                        if description_rewritten:
                            pic.description_file = new_description
                        if path_rewritten or tags_rewritten or description_rewritten:
                            session.add(pic)

                    withdraw_deferred_claims(session, rf.folder)
                    rf.folder = new_folder
                    access_error = (
                        None
                        if server.running_in_docker()
                        else validate_reference_folder_accessible(new_folder)
                    )
                    rf.status = (
                        ReferenceFolderStatus.PENDING_MOUNT
                        if server.running_in_docker()
                        else (
                            ReferenceFolderStatus.ACTIVE
                            if access_error is None
                            else ReferenceFolderStatus.MOUNT_ERROR
                        )
                    )
                    rf.last_scanned = None
                    relocation_report = {
                        "old_folder": old_folder,
                        "new_folder": new_folder,
                        "rewritten_count": rewritten,
                        "missing_count": len(missing),
                        "unmatched_count": len(unmatched),
                        "missing": missing[:100],
                        "unmatched": unmatched[:100],
                    }
            if payload.label is not None:
                rf.label = payload.label
            if payload.allow_delete_file is not None:
                rf.allow_delete_file = payload.allow_delete_file

            # Turning a sync type on schedules a re-scan so existing pictures get
            # their sidecars exported to disk.
            newly_enabled = False
            if payload.sync_descriptions is not None:
                newly_enabled = newly_enabled or (
                    payload.sync_descriptions and not rf.sync_descriptions
                )
                rf.sync_descriptions = payload.sync_descriptions
            if payload.sync_tags is not None:
                newly_enabled = newly_enabled or (
                    payload.sync_tags and not rf.sync_tags
                )
                rf.sync_tags = payload.sync_tags

            if "description_suffix" in payload.model_fields_set:
                rf.description_suffix = _normalize_suffix(payload.description_suffix)
            if "tags_suffix" in payload.model_fields_set:
                rf.tags_suffix = _normalize_suffix(payload.tags_suffix)
            if {"description_suffix", "tags_suffix"} & payload.model_fields_set:
                _validate_suffix_pair(rf.tags_suffix, rf.description_suffix)
            if "host_path" in payload.model_fields_set:
                rf.host_path = _normalize_optional_host_path(payload.host_path)
            if {"layout", "layout_unfiled"} & payload.model_fields_set:
                # Validated here rather than stored and hoped for: an unparseable
                # layout would be dropped every time it was read, which reads as
                # "the layout is off" and is indistinguishable from having asked
                # for that. The unfiled name is checked on its own too, because
                # ``parse_layout`` short-circuits on an empty layout and would
                # otherwise never reach ``Layout``'s check on the one field that
                # reaches a path verbatim.
                layout = (
                    (payload.layout or None)
                    if "layout" in payload.model_fields_set
                    else rf.layout
                )
                unfiled = (
                    (payload.layout_unfiled or None)
                    if "layout_unfiled" in payload.model_fields_set
                    else rf.layout_unfiled
                )
                if (
                    "layout" in payload.model_fields_set
                    and (payload.layout or None) is not None
                ):
                    # v1.11 ships this field disarmed. Setting it arms the
                    # automatic mover inside a tree the owner curates by hand,
                    # and the Phase 5 machinery behind it still carries two
                    # faults: the scan can walk the tree before it reads the
                    # database and write `file_path` to a path the move has
                    # just vacated, and a dismissed reconciliation is reversed
                    # by the engine at the next membership edit. There is no
                    # UI, no preview and no migration route for it, so nothing
                    # shipping sets it - which is what makes refusing free and
                    # leaving it reachable not.
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "A reference folder cannot be given a layout in "
                            "this version: PixlStash does not reorganise a "
                            "folder you curate yourself. Layouts apply to the "
                            "library's own root."
                        ),
                    )
                if unfiled is not None and unfiled != folder_name(unfiled):
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "layout_unfiled must be a single safe path "
                            f"component, got {unfiled!r} (try "
                            f"{folder_name(unfiled)!r})"
                        ),
                    )
                try:
                    parse_layout(layout, unfiled or DEFAULT_LAYOUT.unfiled)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                rf.layout = layout
                rf.layout_unfiled = unfiled

            if newly_enabled:
                # The scan finder treats last_scanned=None as "scan now".
                rf.last_scanned = None
            session.add(rf)
            session.commit()
            session.refresh(rf)
            return rf, relocation_report

        rf, relocation_report = server.vault.db.run_task(
            update, priority=DBPriority.IMMEDIATE
        )
        _carry_cached_files(repointed_paths)
        for old_path in dropped_paths:
            ImageUtils.remove_thumbnail(
                getattr(server.vault, "image_root", None), old_path
            )
        if relocation_report is not None:
            server.vault.unwatch_reference_folder(folder_id)
            server.vault.watch_reference_folder(folder_id, rf.folder)
            from pixlstash.event_types import EventType

            server.vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "source": "ui",
                    "origin_client_id": getattr(
                        request.state, "origin_client_id", None
                    ),
                    "change_kind": "updated",
                },
            )
            response = _to_response(rf)
            response.relocation = relocation_report
            return response
        return _to_response(rf)

    @router.post(
        "/reference-folders/{folder_id}/relocate",
        summary="Relocate a reference folder",
        description=(
            "Moves the contents of a reference folder to a different empty "
            "folder and rewrites the existing Picture paths in place. Native "
            "installs only."
        ),
        response_model=RelocateReferenceFolderResponse,
        tags=["folders"],
    )
    @holding_folder_overlap_lock
    def relocate_reference_folder(
        folder_id: int,
        request: Request,
        payload: RelocateReferenceFolderRequest = Body(...),
    ):

        def fetch_and_validate(session: Session):
            rf = session.get(ReferenceFolder, folder_id)
            if rf is None:
                raise HTTPException(
                    status_code=404, detail="Reference folder not found."
                )
            old_root = os.path.realpath(os.path.normpath(rf.folder))
            new_root = _validate_relocation_destination(
                session,
                folder_id,
                old_root,
                payload.destination_folder,
            )
            picture_paths = session.exec(
                select(Picture.id, Picture.file_path).where(
                    Picture.reference_folder_id == folder_id
                )
            ).all()
            return old_root, new_root, picture_paths

        old_root, new_root, picture_paths = server.vault.db.run_task(
            fetch_and_validate, priority=DBPriority.IMMEDIATE
        )

        # This route physically `shutil.move`s every file below `old_root`, so
        # a destination inside another registered library moves the pictures
        # into a folder that library will index, and one inside a watch folder
        # feeds them to the importer. `_validate_relocation_destination` above
        # knows only `image_root` and the other reference-folder rows (#1206
        # item 1). Checked before the first move. No `exclude`: that validator
        # has already refused a destination equal to, inside or around
        # `old_root`, so this row cannot be the root that matches (#1223).
        refuse_overlapping_folder(new_root, server, server.vault)

        if not os.path.isdir(old_root):
            raise HTTPException(
                status_code=404,
                detail="Current reference folder was not found on disk.",
            )

        destination_existed = os.path.exists(new_root)
        if destination_existed:
            if not os.path.isdir(new_root):
                raise HTTPException(
                    status_code=400,
                    detail="Destination exists but is not a folder.",
                )
            if os.listdir(new_root):
                raise HTTPException(
                    status_code=409,
                    detail="Destination folder must be empty.",
                )
        else:
            try:
                os.makedirs(new_root, exist_ok=False)
                # Its name has to be on disk before any source goes.
                _fsync_directory(os.path.dirname(new_root))
            except Exception as exc:
                raise HTTPException(
                    status_code=500,
                    detail=f"Could not create destination folder: {exc}",
                )

        rollback_moves: list[tuple[str, str]] = []
        opened: dict[int, tuple[str, str]] = {}
        before: dict[str, tuple | None] = {}
        moved_entry_count = 0
        try:
            planned = []
            for pic_id, old_path in picture_paths:
                new_path, moves = _rewrite_path_under_root(old_path, old_root, new_root)
                if moves:
                    planned.append((pic_id, old_path, new_path))
                    before[old_path] = file_signature(old_path)
            # Before the first file goes, so that a scan or a purge sweep running
            # meanwhile does not take a picture for deleted.
            opened = server.vault.db.run_task(
                open_folder_moves, planned, priority=DBPriority.IMMEDIATE
            )
            for name in os.listdir(old_root):
                try:
                    source = resolve_path_within(old_root, name)
                    destination = resolve_path_within(new_root, name)
                except ValueError:
                    raise HTTPException(
                        status_code=400,
                        detail="Relocation path would escape the reference folder.",
                    )
                if os.path.exists(destination):
                    raise HTTPException(
                        status_code=409,
                        detail=f"Destination already contains: {name}",
                    )
                _move_and_flush(source, destination)
                rollback_moves.append((destination, source))
                moved_entry_count += 1

            def apply_relocation(session: Session):
                rf = session.get(ReferenceFolder, folder_id)
                if rf is None:
                    raise HTTPException(
                        status_code=404, detail="Reference folder not found."
                    )
                close_folder_moves(session, list(opened), server.path_mapper)
                rewritten, moved_ids, moved_paths = (
                    _rewrite_reference_folder_picture_paths(
                        session,
                        folder_id,
                        old_root,
                        new_root,
                    )
                )
                withdraw_deferred_claims(session, rf.folder)
                rf.folder = new_root
                rf.status = ReferenceFolderStatus.ACTIVE
                rf.last_scanned = None
                session.add(rf)
                session.commit()
                return rewritten, moved_ids, moved_paths

            rewritten_count, moved_picture_ids, moved_paths = server.vault.db.run_task(
                apply_relocation, priority=DBPriority.IMMEDIATE
            )
        except HTTPException:
            put_back = _rollback_relocation(
                rollback_moves, destination_existed, new_root
            )
            _close_failed_moves(opened, before, put_back)
            raise
        except Exception as exc:
            put_back = _rollback_relocation(
                rollback_moves, destination_existed, new_root
            )
            _close_failed_moves(opened, before, put_back)
            raise HTTPException(status_code=500, detail=f"Relocation failed: {exc}")

        # Cached files are keyed by the stored path, so they follow the rows.
        _carry_cached_files(moved_paths)

        try:
            os.rmdir(old_root)
        except OSError as exc:
            logger.warning(
                "Failed to remove old reference-folder root %s after relocation "
                "(leftover directory): %s",
                old_root,
                exc,
            )

        server.vault.unwatch_reference_folder(folder_id)
        server.vault.watch_reference_folder(folder_id, new_root)
        from pixlstash.event_types import EventType

        server.vault.notify(
            EventType.CHANGED_PICTURES,
            {
                "picture_ids": moved_picture_ids
                or [pic_id for pic_id, _ in picture_paths],
                "change_kind": "updated",
                "fields": ["file_path", "reference_folder_id"],
                "source": "ui",
                "origin_client_id": getattr(request.state, "origin_client_id", None),
            },
        )
        return RelocateReferenceFolderResponse(
            status="success",
            id=folder_id,
            old_folder=old_root,
            new_folder=new_root,
            moved_entry_count=moved_entry_count,
            rewritten_count=rewritten_count,
            moved_picture_ids=moved_picture_ids,
        )

    @router.post(
        "/reference-folders/{folder_id}/move-pictures",
        summary="Move reference-folder pictures",
        description=(
            "Moves existing reference-folder image files into this reference "
            "folder (or one of its subfolders) and updates the existing Picture "
            "rows in place."
        ),
        response_model=MoveReferencePicturesResponse,
        tags=["folders"],
    )
    def move_reference_folder_pictures(
        folder_id: int,
        request: Request,
        payload: MoveReferencePicturesRequest = Body(...),
    ):
        if not payload.picture_ids:
            raise HTTPException(
                status_code=400, detail="picture_ids must be a non-empty list."
            )

        def fetch_destination(session: Session):
            rf = session.get(ReferenceFolder, folder_id)
            if rf is None:
                raise HTTPException(
                    status_code=404, detail="Reference folder not found."
                )
            if rf.status != ReferenceFolderStatus.ACTIVE:
                raise HTTPException(
                    status_code=400,
                    detail="Destination reference folder is not active.",
                )
            # Under a path map the row holds the host path; the files are at
            # the container path.
            return server.path_mapper.resolve(rf.folder)

        destination_root = server.vault.db.run_task(
            fetch_destination, priority=DBPriority.IMMEDIATE
        )
        destination_dir = _validate_destination_dir(
            destination_root, payload.destination_subpath
        )

        def fetch_picture_records(session: Session):
            ids = [int(pid) for pid in payload.picture_ids]
            pictures = session.exec(select(Picture).where(Picture.id.in_(ids))).all()
            by_id = {pic.id: pic for pic in pictures}
            folders = {
                rf.id: rf
                for rf in session.exec(select(ReferenceFolder)).all()
                if rf.id is not None
            }
            failures = []
            records = []
            for pic_id in ids:
                pic = by_id.get(pic_id)
                if pic is None:
                    failures.append(
                        {"picture_id": pic_id, "reason": "picture_not_found"}
                    )
                    continue
                if not pic.reference_folder_id:
                    failures.append(
                        {"picture_id": pic_id, "reason": "not_reference_picture"}
                    )
                    continue
                source_folder = folders.get(pic.reference_folder_id)
                if source_folder is None:
                    failures.append(
                        {
                            "picture_id": pic_id,
                            "reason": "source_reference_folder_not_found",
                        }
                    )
                    continue
                if not pic.file_path or not os.path.isfile(pic.file_path):
                    failures.append(
                        {"picture_id": pic_id, "reason": "source_file_missing"}
                    )
                    continue
                # Pictures are stored by their container paths, so the folder's
                # host path is compared through the path map.
                source_root = server.path_mapper.resolve(source_folder.folder)
                if not _is_within_path(pic.file_path, source_root):
                    failures.append(
                        {"picture_id": pic_id, "reason": "source_path_outside_root"}
                    )
                    continue
                tags_file = description_file = None
                if pic.tags_file or pic.description_file:
                    owners = caption_owners(
                        session, server.vault.image_root, pic, pic.file_path
                    )
                    tags_file, _ = owners.own_sidecar(
                        pic, pic.file_path, SIDECAR_TYPE_TAGS, source_folder.tags_suffix
                    )
                    description_file, _ = owners.own_sidecar(
                        pic,
                        pic.file_path,
                        SIDECAR_TYPE_DESCRIPTION,
                        source_folder.description_suffix,
                    )
                records.append(
                    {
                        "picture_id": pic.id,
                        "source_path": pic.file_path,
                        "source_folder": source_root,
                        "tags_file": tags_file,
                        "description_file": description_file,
                    }
                )
            return records, failures

        records, failures = server.vault.db.run_task(
            fetch_picture_records, priority=DBPriority.IMMEDIATE
        )
        if failures:
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Some pictures cannot be moved.",
                    "failures": failures,
                },
            )

        moved: list[dict] = []
        rollback_moves: list[tuple[str, str]] = []
        opened: dict[int, tuple[str, str]] = {}
        before: dict[str, tuple | None] = {}

        def journal_move(picture_id: int, source: str, destination: str) -> None:
            # So that a scan or a purge sweep running meanwhile does not take
            # the picture for deleted.
            before[source] = file_signature(source)
            move = (picture_id, source, destination)
            opened.update(
                server.vault.db.run_task(
                    open_folder_moves, [move], priority=DBPriority.IMMEDIATE
                )
            )

        try:
            for record in records:
                source_path = record["source_path"]
                source_sidecars = []
                sidecar_suffixes = []
                for key in ("tags_file", "description_file"):
                    sidecar = record.get(key)
                    if not sidecar or not os.path.isfile(sidecar):
                        continue
                    if not _is_within_path(sidecar, record["source_folder"]):
                        continue
                    suffix = _sidecar_suffix_for_move(source_path, sidecar)
                    if not suffix:
                        continue
                    source_sidecars.append((key, sidecar, suffix))
                    sidecar_suffixes.append(suffix)

                destination_path = _move_to_free_name(
                    source_path,
                    destination_dir,
                    sidecar_suffixes,
                    before_move=partial(
                        journal_move, record["picture_id"], source_path
                    ),
                )
                rollback_moves.append((destination_path, source_path))

                moved_sidecars = {}
                for key, sidecar, suffix in source_sidecars:
                    destination_sidecar = _sidecar_sibling_path(
                        destination_path, suffix
                    )
                    unpublished = []
                    try:
                        _move_file(sidecar, destination_sidecar, unpublished)
                    except FileExistsError:
                        logger.info(
                            "%s is taken; the sidecar takes the next free name.",
                            destination_sidecar,
                        )
                        destination_sidecar = _move_to_free_name(
                            sidecar,
                            os.path.dirname(destination_path),
                            [],
                            unpublished,
                        )
                    rollback_moves.append((destination_sidecar, sidecar))
                    moved_sidecars[key] = destination_sidecar

                try:
                    pixel_sha = ImageUtils.calculate_hash_from_file_path(
                        destination_path
                    )
                except Exception:
                    pixel_sha = None
                moved.append(
                    {
                        "picture_id": record["picture_id"],
                        "file_path": destination_path,
                        "pixel_sha": pixel_sha,
                        "tags_file": moved_sidecars.get("tags_file"),
                        "description_file": moved_sidecars.get("description_file"),
                    }
                )

            def apply_moves(session: Session, move_records: list[dict]):
                destination_rf = session.get(ReferenceFolder, folder_id)
                if destination_rf is None:
                    raise HTTPException(
                        status_code=404, detail="Reference folder not found."
                    )
                close_folder_moves(session, list(opened), server.path_mapper)
                source_folder_ids = set()
                moved_ids = []
                for move in move_records:
                    pic = session.get(Picture, move["picture_id"])
                    if pic is None:
                        continue
                    if pic.reference_folder_id is not None:
                        source_folder_ids.add(pic.reference_folder_id)
                    if pic.pixel_sha and move.get("pixel_sha"):
                        if pic.pixel_sha != move["pixel_sha"]:
                            raise HTTPException(
                                status_code=409,
                                detail={
                                    "message": "Moved file hash did not match the picture identity.",
                                    "picture_id": pic.id,
                                },
                            )
                    elif move.get("pixel_sha"):
                        pic.pixel_sha = move["pixel_sha"]
                    pic.file_path = move["file_path"]
                    pic.reference_folder_id = folder_id
                    pic.original_file_name = os.path.basename(move["file_path"])
                    # A move keeps a file's mtime, so the recorded one still
                    # describes the content PixlStash read in.
                    pic.tags_file = move.get("tags_file")
                    if not pic.tags_file:
                        pic.tags_file_mtime = None
                    pic.description_file = move.get("description_file")
                    if not pic.description_file:
                        pic.description_file_mtime = None
                    session.add(pic)
                    moved_ids.append(pic.id)
                destination_rf.last_scanned = None
                session.add(destination_rf)
                for source_folder_id in source_folder_ids:
                    if source_folder_id == folder_id:
                        continue
                    source_rf = session.get(ReferenceFolder, source_folder_id)
                    if source_rf is not None:
                        source_rf.last_scanned = None
                        session.add(source_rf)
                session.commit()
                return moved_ids

            moved_ids = server.vault.db.run_task(
                apply_moves, moved, priority=DBPriority.IMMEDIATE
            )
            _carry_cached_files(
                (record["source_path"], move["file_path"])
                for record, move in zip(records, moved)
            )
        except HTTPException:
            put_back = _roll_back_moves(rollback_moves, _move_file)
            _close_failed_moves(opened, before, put_back)
            raise
        except Exception as exc:
            put_back = _roll_back_moves(rollback_moves, _move_file)
            _close_failed_moves(opened, before, put_back)
            raise HTTPException(status_code=500, detail=f"Move failed: {exc}")

        from pixlstash.event_types import EventType

        server.vault.notify(
            EventType.CHANGED_PICTURES,
            {
                "picture_ids": moved_ids,
                "change_kind": "updated",
                "fields": ["file_path", "reference_folder_id"],
                "source": "ui",
                "origin_client_id": getattr(request.state, "origin_client_id", None),
            },
        )
        return MoveReferencePicturesResponse(
            status="success",
            moved_count=len(moved_ids),
            moved_picture_ids=moved_ids,
            failures=[],
        )

    @router.post(
        "/reference-folders/{folder_id}/metadata/export",
        summary="Export reference folder TXT metadata",
        description="Writes tags and/or descriptions for indexed pictures to TXT sidecars.",
        response_model=ReferenceFolderMetadataResponse,
        tags=["folders"],
    )
    def export_reference_folder_metadata(
        folder_id: int,
        request: Request,
        payload: ReferenceFolderMetadataRequest = Body(...),
    ):
        requested_types = _metadata_types(payload.types)

        def export_metadata(session: Session):
            rf = session.get(ReferenceFolder, folder_id)
            if rf is None:
                raise HTTPException(
                    status_code=404, detail="Reference folder not found."
                )
            # Under a path map the folder is saved by its host path, its
            # pictures by their container paths.
            root = server.path_mapper.resolve(rf.folder)
            scope = _resolve_scope_path(root, payload.scope_path)
            pictures, owners = _pictures_for_metadata_scope(
                session, folder_id, root, scope
            )
            tag_rows = session.exec(
                select(Tag.picture_id, Tag.tag).where(
                    Tag.picture_id.in_([p.id for p in pictures if p.id is not None])
                )
            ).all()
            tags_by_picture: dict[int, list[str]] = {}
            for picture_id, tag in tag_rows:
                if tag and not is_tag_sentinel(tag):
                    tags_by_picture.setdefault(picture_id, []).append(tag)

            tags_count = 0
            descriptions_count = 0
            skipped_count = 0
            for pic in pictures:
                if not pic.file_path or not os.path.isfile(pic.file_path):
                    skipped_count += 1
                    continue
                dirty = False
                if SIDECAR_TYPE_TAGS in requested_types:
                    tags = tags_by_picture.get(pic.id, [])
                    own, own_ext = owners.own_sidecar(
                        pic, pic.file_path, SIDECAR_TYPE_TAGS, rf.tags_suffix
                    )
                    if tags or own:
                        target = writeback_path(
                            pic.file_path,
                            SIDECAR_TYPE_TAGS,
                            rf.tags_suffix,
                            own,
                            own_ext,
                        )
                        mtime = (
                            write_sidecar(target, ", ".join(tags), root)
                            if target is not None
                            else None
                        )
                        if mtime is not None:
                            pic.tags_file = target
                            pic.tags_file_mtime = mtime
                            tags_count += 1
                            dirty = True
                if SIDECAR_TYPE_DESCRIPTION in requested_types:
                    description = description_caption_content(pic.description)
                    own, own_ext = owners.own_sidecar(
                        pic,
                        pic.file_path,
                        SIDECAR_TYPE_DESCRIPTION,
                        rf.description_suffix,
                    )
                    if description or own:
                        target = writeback_path(
                            pic.file_path,
                            SIDECAR_TYPE_DESCRIPTION,
                            rf.description_suffix,
                            own,
                            own_ext,
                        )
                        mtime = (
                            write_sidecar(target, description, root)
                            if target is not None
                            else None
                        )
                        if mtime is not None:
                            pic.description_file = target
                            pic.description_file_mtime = mtime
                            descriptions_count += 1
                            dirty = True
                if dirty:
                    session.add(pic)
            session.commit()
            return scope, tags_count, descriptions_count, skipped_count

        scope, tags_count, descriptions_count, skipped_count = server.vault.db.run_task(
            export_metadata, priority=DBPriority.IMMEDIATE
        )
        return ReferenceFolderMetadataResponse(
            status="success",
            scope_path=scope,
            types=sorted(requested_types),
            tags_count=tags_count,
            descriptions_count=descriptions_count,
            skipped_count=skipped_count,
        )

    @router.post(
        "/reference-folders/{folder_id}/metadata/import",
        summary="Import reference folder TXT metadata",
        description="Reads tags and/or descriptions from TXT sidecars for indexed pictures.",
        response_model=ReferenceFolderMetadataResponse,
        tags=["folders"],
    )
    def import_reference_folder_metadata(
        folder_id: int,
        request: Request,
        payload: ReferenceFolderMetadataRequest = Body(...),
    ):
        requested_types = _metadata_types(payload.types)

        def import_metadata(session: Session):
            rf = session.get(ReferenceFolder, folder_id)
            if rf is None:
                raise HTTPException(
                    status_code=404, detail="Reference folder not found."
                )
            root = server.path_mapper.resolve(rf.folder)
            scope = _resolve_scope_path(root, payload.scope_path)
            pictures, owners = _pictures_for_metadata_scope(
                session, folder_id, root, scope
            )
            tags_count = 0
            described: list[int] = []
            skipped_count = 0
            retagged: list[int] = []
            # A sidecar import deletes+rewrites confirmed Tag rows and overwrites
            # the description on EXISTING pictures - frozen for anything in a
            # locked set. Skip those (counted as skipped) instead of overwriting.
            locked = locked_picture_ids(
                session, [pic.id for pic in pictures if pic.id is not None]
            )
            if locked:
                logger.info(
                    "Reference-folder metadata import: skipping %d locked "
                    "picture(s) %s",
                    len(locked),
                    sorted(locked),
                )
            with invalidate_on_anomaly_change(
                session,
                [pic.id for pic in pictures if pic.id is not None],
                context="reference folder metadata import",
            ):
                for pic in pictures:
                    if pic.id in locked:
                        skipped_count += 1
                        continue
                    if not pic.file_path or not os.path.isfile(pic.file_path):
                        skipped_count += 1
                        continue
                    dirty = False
                    if SIDECAR_TYPE_TAGS in requested_types:
                        tags_path = _import_sidecar(
                            owners, pic, SIDECAR_TYPE_TAGS, rf.tags_suffix, root
                        )
                        raw_tags = (
                            read_caption_text(tags_path, root) if tags_path else None
                        )
                        # Only after a successful read: the `[]` an unreadable file
                        # would parse to deletes the picture's tags.
                        if raw_tags is not None:
                            tags = parse_caption_tags(raw_tags)
                            replace_tags_from_caption_file(session, pic.id, tags)
                            pic.tags_file = tags_path
                            pic.tags_file_mtime = get_sidecar_mtime(tags_path)
                            tags_count += 1
                            retagged.append(pic.id)
                            dirty = True
                    if SIDECAR_TYPE_DESCRIPTION in requested_types:
                        description_path = _import_sidecar(
                            owners,
                            pic,
                            SIDECAR_TYPE_DESCRIPTION,
                            rf.description_suffix,
                            root,
                        )
                        raw_description = (
                            read_caption_text(description_path, root)
                            if description_path
                            else None
                        )
                        if raw_description is not None:
                            content = raw_description.strip()
                            # An empty file the picture tracks is a cleared
                            # description (a clear writes one), so it stays
                            # cleared rather than NULL, "caption it again".
                            tracked = pic.description_file == description_path
                            pic.description = content or ("" if tracked else None)
                            pic.description_file = description_path
                            pic.description_file_mtime = get_sidecar_mtime(
                                description_path
                            )
                            described.append(pic.id)
                            dirty = True
                    if dirty:
                        session.add(pic)
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise HTTPException(
                    status_code=409,
                    detail=f"Could not import metadata: {exc}",
                )
            server.vault.db.tag_resets.mark_reset(retagged)
            return scope, tags_count, described, skipped_count

        scope, tags_count, described, skipped_count = server.vault.db.run_task(
            import_metadata, priority=DBPriority.IMMEDIATE
        )
        from pixlstash.event_types import EventType

        origin_client_id = getattr(request.state, "origin_client_id", None)
        server.vault.notify(
            EventType.CHANGED_PICTURES,
            {
                "source": "ui",
                "origin_client_id": origin_client_id,
                "change_kind": "updated",
            },
        )
        if described:
            # The grid's rail and an open lightbox re-read a picture's
            # description on this event, not on the id-less one above.
            server.vault.notify(
                EventType.CHANGED_DESCRIPTIONS,
                {
                    "picture_ids": described,
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )
        return ReferenceFolderMetadataResponse(
            status="success",
            scope_path=scope,
            types=sorted(requested_types),
            tags_count=tags_count,
            descriptions_count=len(described),
            skipped_count=skipped_count,
        )

    @router.delete(
        "/reference-folders/{folder_id}",
        summary="Remove a reference folder",
        description=(
            "Removes a reference folder and every picture indexed from it. The "
            "pictures are deleted from the library for good, together with their "
            "tags, ratings, descriptions, faces and set, person and project "
            "memberships: they do not go to the Scrapheap and the removal cannot "
            "be undone. The original files on disk are left untouched; only the "
            "thumbnails PixlStash generated for them are removed. A move that "
            "failed or was interrupted can leave a picture's file outside the "
            "folder. If another reference folder holds the file, the picture is "
            "kept there. If none does, the removal is refused with 409 and "
            "nothing changes."
        ),
        tags=["folders"],
        response_model=ReferenceFolderDeleteResponse,
    )
    def delete_reference_folder(folder_id: int, request: Request):

        cutoff = datetime.now(timezone.utc) - timedelta(seconds=RETENTION_S)

        def open_moves(
            session: Session,
        ) -> dict[int, tuple[int, str, str, str | None]]:
            """The last move of each picture here that has not ended:
            ``(journal id, old path, new path, pixel_sha)`` by picture id."""
            rows = session.exec(
                select(
                    PictureMove.picture_id,
                    PictureMove.id,
                    PictureMove.old_path,
                    PictureMove.new_path,
                    Picture.pixel_sha,
                )
                .join(Picture, Picture.id == PictureMove.picture_id)
                .where(Picture.reference_folder_id == folder_id)
                .where(Picture.file_path == PictureMove.old_path)
                .where(PictureMove.reason == REASON_FOLDER)
                .where(PictureMove.moved_at >= cutoff)
                .order_by(PictureMove.id)
            ).all()
            return {picture_id: tuple(move) for picture_id, *move in rows}

        def is_still_here(old_path: str, new_path: str, pixel_sha: str | None) -> bool:
            if not os.path.isfile(old_path):
                return False
            # A move between two drives that was cut off leaves the picture here
            # and a part of it at the new path.
            return not os.path.isfile(new_path) or (
                file_is_the_row_picture(old_path, pixel_sha)
                and not file_is_the_row_picture(new_path, pixel_sha)
            )

        def slashed(path: str) -> str:
            # Either separator: a library can come from another system.
            return os.path.normcase(path).replace("\\", "/")

        def prefix(root: str) -> str:
            return slashed(root).rstrip("/") + "/"

        def read(session: Session):
            rf = session.get(ReferenceFolder, folder_id)
            paths = session.exec(
                select(Picture.file_path).where(
                    Picture.reference_folder_id == folder_id
                )
            ).all()
            return rf.folder if rf else "", paths, open_moves(session)

        # Read before the write: a look at a hung share inside it would hold up
        # every other write. The folder's own disk is only asked when a path is
        # outside it as it is spelled, so a folder on a dead share can go.
        folder, paths, moves = server.vault.db.run_immediate_read_task(read)
        root = server.path_mapper.resolve(folder)
        paths = [*paths, *(new_path for _, _, new_path, _ in moves.values())]
        if not all(slashed(path).startswith(prefix(root)) for path in paths if path):
            root = real_path(root)
        never_left = {
            move_id for move_id, *move in moves.values() if is_still_here(*move)
        }
        in_docker = server.running_in_docker()

        def remove(session: Session):
            rf = session.get(ReferenceFolder, folder_id)
            if rf is None:
                raise HTTPException(
                    status_code=404, detail="Reference folder not found."
                )
            folder_path = rf.folder
            # Delete all pictures that were indexed from this folder.
            pictures = session.exec(
                select(Picture).where(Picture.reference_folder_id == folder_id)
            ).all()
            # Except a picture whose file is not in it. A relocation that could
            # not be undone leaves files at its destination, and a move that a
            # crash or an unplugged drive left open may have done so.
            roots = (prefix(server.path_mapper.resolve(folder_path)), prefix(root))
            moving = {
                picture_id: new_path
                for picture_id, (move_id, _, new_path, _) in open_moves(session).items()
                if move_id not in never_left
            }
            # In Docker nothing is relocated, and a folder whose mount was taken
            # away is known by its host path only, so there a picture's own path
            # says nothing. A vanished picture's file is gone everywhere.
            elsewhere = [
                (pic, path)
                for pic in pictures
                if (path := moving.get(pic.id) or (not in_docker and pic.file_path))
                and not is_vanished(pic)
                and not slashed(path).startswith(roots)
            ]
            carried = [
                (pic.file_path, path)
                for pic, path in elsewhere
                if pic.file_path != path
            ]
            repoint_moved_pictures(session, elsewhere, server.path_mapper)
            stuck = [
                path for pic, path in elsewhere if pic.reference_folder_id == folder_id
            ]
            if stuck:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"{len(stuck)} picture(s) of this folder have their files "
                        f"outside it, for example {stuck[0]}. Removing the folder "
                        "would delete these pictures. Add the folder where their "
                        "files are as a reference folder first, or delete the "
                        "pictures and empty the Scrapheap. Then remove this folder."
                    ),
                )
            kept = {pic.id for pic, _ in elsewhere}
            pictures = [pic for pic in pictures if pic.id not in kept]
            file_paths = [p.file_path for p in pictures if p.file_path]
            picture_ids = [p.id for p in pictures]
            # The removal deletes these pictures for good, so it is refused
            # while a locked set holds any of them, as their soft delete is.
            enforce_pictures_not_locked(
                session, picture_ids, "remove a reference folder"
            )
            clear_links_to_source_pictures(session, picture_ids)
            for pic in pictures:
                session.delete(pic)
            withdraw_deferred_claims(session, rf.folder)
            session.delete(rf)
            session.commit()
            logger.info(
                "Reference folder removed: %s (%d pictures deleted, %d kept in "
                "the reference folder that holds their files)",
                folder_path,
                len(pictures),
                len(kept),
            )
            return folder_path, file_paths, picture_ids, carried

        folder_path, file_paths, picture_ids, carried = server.vault.db.run_task(
            remove, priority=DBPriority.IMMEDIATE
        )
        _carry_cached_files(carried)
        # The deleted pictures' faces leave the likeness rankings; no event
        # announces them.
        server.vault.likeness_rankings.clear()
        server.vault.revoke_share_links("picture", picture_ids)
        for picture_id in picture_ids:
            server.vault.db.unprocessable_images.discard(picture_id)
        logger.info("Reference folder removed: %s", folder_path)
        server.vault.unwatch_reference_folder(folder_id)

        # Remove orphaned thumbnails generated for this folder's pictures.
        image_root = getattr(server.vault, "image_root", None)
        if image_root:
            removed_thumbs = 0
            for rel_path in file_paths:
                removed_thumbs += ImageUtils.remove_thumbnail(image_root, rel_path)
            if removed_thumbs:
                logger.info(
                    "Removed %d orphan thumbnails for reference folder: %s",
                    removed_thumbs,
                    folder_path,
                )

        return {"status": "success", "id": folder_id}

    # -------------------------------------------------------------------------
    # Server restart
    # -------------------------------------------------------------------------

    @router.post(
        "/server/restart",
        summary="Restart the PixlStash server",
        description=(
            "Gracefully terminates the server process. The process manager "
            "(systemd, Docker, etc.) is expected to restart it automatically. "
            "Use this after adding reference folders to apply pending mount changes."
        ),
        tags=["server"],
        response_model=ServerRestartResponse,
    )
    def restart_server(request: Request):
        logger.info("Server restart requested via API.")
        # Re-exec this process with the same arguments.
        # Use os.execve to carry forward PYTHONPATH so the pixlstash package
        # is importable regardless of how the server was originally launched.
        import pixlstash as _pkg

        project_root = str(pathlib.Path(_pkg.__file__).parent.parent)
        env = os.environ.copy()
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = project_root + (os.pathsep + existing if existing else "")
        os.execve(sys.executable, [sys.executable] + sys.argv, env)
        return {"status": "restarting"}  # unreachable

    @router.post(
        "/reference-folders/{folder_id}/open",
        summary="Open reference folder in file manager",
        description=(
            "Opens the reference folder (or an optional subdirectory within it) "
            "in the OS file manager."
        ),
        tags=["folders"],
        response_model=ReferenceFolderOpenResponse,
    )
    def open_reference_folder(
        folder_id: int,
        request: Request,
        subpath: Optional[str] = None,
    ):

        def get_folder(session: Session):
            rf = session.get(ReferenceFolder, folder_id)
            return rf.folder if rf else None

        root = server.vault.db.run_immediate_read_task(get_folder)
        if not root:
            raise HTTPException(status_code=404, detail="Reference folder not found.")

        if subpath:
            # Resolve and validate that subpath is inside the reference folder.
            resolved_root = os.path.realpath(root)
            # Before realpath, which raises on a NUL byte.
            if "\x00" in subpath:
                raise HTTPException(status_code=400, detail=NUL_PATH_ERROR)
            resolved_sub = os.path.realpath(subpath)
            if not resolved_sub.startswith(resolved_root + os.sep):
                raise HTTPException(
                    status_code=400, detail="Subpath is outside the reference folder."
                )
            folder = resolved_sub
        else:
            folder = root

        if not os.path.isdir(folder):
            raise HTTPException(status_code=404, detail="Folder not found on disk.")

        if not open_in_file_manager(folder):
            raise HTTPException(status_code=500, detail="Failed to open folder.")

        return {"status": "ok"}

    return router
