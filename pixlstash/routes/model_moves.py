"""Move model files between registered folders: start one, watch it, cancel it.

Three routes over one job, because a move is not a request-shaped operation. A
folder of 1,806 adapters is 438 GB, so the copying runs on a thread and the
client watches; the *validation* is not deferred, though. ``ModelMover.plan``
runs inside the POST and refuses the whole batch before the first byte if the
destination is unusable, an item names no row, a path escapes its folder, or the
copy would not fit - so a mistake is an immediate 4xx rather than a job that dies
on file 1,500 having already moved 1,499, which nothing can undo.

**One move at a time**, machine-wide. Two concurrent moves would race for the
same free space that both of them checked before either started, and a move is
I/O-bound on one disk regardless. A second POST while one runs is a 409.

**Cancel stops the queue and rolls nothing back.** The files already moved stay
moved. That is the ruling, and it is the only answer that does not need its own
crash-window argument for the undo.

**Relocating a folder PixlStash owns lives here too**, at
``POST /model-folders/{folder_id}/relocate``, despite the path - because a
relocation *is* a move, of everything one folder holds, and it runs the same
single job slot and the same job clients poll. Doing it any other way
would mean a second implementation of the ordering. Three folders qualify and
``managed_model_store.relocatable_identity`` is the one place that says which:
the managed store, the folder PixlStash downloads its own engines into (#905,
closing #112), and the InsightFace packs (#906).

**Two of the three are a batch of files and reuse ``ModelMover`` whole. The
InsightFace packs are not.** The shelf catalogues a *pack* - a directory - and
not the ``.onnx`` files inside it, so there is no per-file row to repoint and no
``sha256`` to verify a copy against; that one moves directories with
``model_mover.move_directory``. What all three share is :func:`_start_job` (the
job slot, the job clients poll, the cancel flag) and the ending below, so the
divergence is the work itself and nothing around it.

The managed store's relocation has one trick of its own: how it keeps "exactly
one ``managed`` folder" true throughout. The new location is registered as an
ordinary ``user`` folder first; every file is moved into it with its row repointed
individually, so the per-file invariant is untouched; and only when every file
has landed does **one** transaction promote the new row and drop the old one. A
crash at any point leaves exactly one managed row (the old, partly emptied
store) plus a ``user`` folder holding what already moved, with every row naming
a file that exists. Re-running the relocation resumes it.

The download folder adds two steps to that ending, both after the last file has
landed and before the hub is told: its **companion** files are carried across
(they are declared but have no ``model_file`` row, and an engine without its
label set is a broken engine), and the new location is **recorded**, so every
downloader follows the folder instead of re-fetching what was just moved.

The InsightFace packs add the second of those and not the first - a pack has no
companions, because the whole directory moves - and record their root the same
way, in a pointer file beside the download folder's. Their one difference from
both is what the owner names: ``payload.path`` is the InsightFace **root**, and
the packs land in ``<path>/models``, because that subdirectory is the library's
own layout rather than ours to choose.

**Moving or renaming a directory inside a folder lives here too** (#2206), at
``POST /model-folders/{folder_id}/dirs/move``, for the same reason: it is a move,
it takes the same slot and clients watch it on the same ``GET /model-moves``,
where ``kind: "folder"`` tells it apart. The work is
:mod:`pixlstash.services.model_dir_mover`; a rename is a move into the same
parent under ``new_name``.

Authorization: `LOCAL_OWNER_ONLY` on every route here, declared in
``pixlstash/authz/registry.py`` and never inline. See the §16.3 note on the
tier in ``docs/backend_architecture.md``; the reasoning per route is in
``docs/authz-coverage-matrix.md``.
"""

from __future__ import annotations

import os
import shutil
import threading
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from pixlstash.pixl_logging import get_logger
from pixlstash.routes.model_folders import _validate_folder_conflicts
from pixlstash.services.builtin_caches import (
    insightface_models_dir_under,
    is_insightface_models_dir,
)
from pixlstash.services.builtin_models import (
    is_builtin_model_dir,
    set_builtin_model_dir,
)
from pixlstash.services.managed_model_store import relocatable_identity
from pixlstash.services.model_dir_mover import (
    execute_directory_move,
    plan_directory_move,
)
from pixlstash.services.model_folder_scanner import STATE_PRESENT
from pixlstash.services.model_mover import (
    SHELF_IO_LOCK,
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_MOVED,
    ModelMover,
    MoveOutcome,
    MoveRefused,
    MoveReport,
    copy_flushed,
    discard_partial,
    make_folders,
    move_directory,
    require_as_planned,
    require_space,
    same_device,
)
from pixlstash.services.portable_identity import _fsync_directory
from pixlstash.utils.insightface_model_utils import set_insightface_root
from pixlstash.utils.path_utils import (
    LibraryRootsUnavailable,
    path_is_within,
    real_path,
    resolve_path_within,
)
from pixlstash.utils.reference_folder_validator import validate_reference_folder_path

logger = get_logger(__name__)

# The one in-flight move, machine-wide, plus the last finished one so a client
# that was not watching can still read the outcome. Guarded by ``_job_lock`` -
# the worker thread's writes included, through ``_record_result`` /
# ``_finish_job``, because ``_snapshot`` reads the dict in several steps and a
# write landing between them is a torn snapshot.
_job: Optional[dict] = None
_job_lock = threading.Lock()

STATUS_RUNNING = "running"
STATUS_FINISHED = "finished"


class MoveItem(BaseModel):
    """One registered copy to move, named by its ``model_file`` primary key."""

    model_config = ConfigDict(extra="forbid")

    folder_id: int = Field(
        description=(
            "`model_folder.id` the copy currently lives under. Comes straight "
            "from a shelf row's `locations[].folder_id`."
        )
    )
    relpath: str = Field(
        description=(
            "The copy's path relative to that folder, i.e. "
            "`locations[].relpath`. Together with `folder_id` this is the "
            "`model_file` primary key, so it names one copy and never a model "
            "that happens to have several."
        )
    )


class MoveRequest(BaseModel):
    """Body of ``POST /model-moves``."""

    model_config = ConfigDict(extra="forbid")

    destination_folder_id: int = Field(
        description=(
            "A registered folder the shelf catalogues. A `source` folder is "
            "refused: it is an ai-toolkit output root, taken from, never "
            "written into. A locked folder (anything not `movable: per_item`: "
            "the managed store, the HuggingFace cache, the InsightFace packs) "
            "is refused with 409."
        )
    )
    destination_subpath: str = Field(
        default="",
        description=(
            "The directory inside that folder to land in, POSIX and relative "
            "(`Lora`, `Lora/sdxl`); empty for the folder's root. It must "
            "already exist: a missing one is a 409, never created. One that "
            "escapes the folder - `..`, an absolute path, a symlink leading out "
            "- is a 400."
        ),
    )
    items: list[MoveItem] = Field(
        description=(
            "The copies to move. Files already directly in the destination "
            "directory are skipped rather than refused, so a mixed selection "
            "dropped onto a folder does the obvious thing; they come back in "
            "`results` with status `skipped`, so every item you send is "
            "accounted for. A file elsewhere in the same registered folder - "
            "its root, another subfolder - is moved. Filenames are flattened "
            "to the basename; a collision is refused before anything moves, "
            "never overwritten."
        )
    )


class RelocateRequest(BaseModel):
    """Body of ``POST /model-folders/{folder_id}/relocate``."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        description=(
            "Absolute host path to move the folder to. Created if it does not "
            "exist. For the managed store this is the store's new location; for "
            "the InsightFace packs it is the new InsightFace **root**, and the "
            "packs land in `<path>/models`, because that subdirectory is "
            "InsightFace's own layout rather than ours to name. Symlinks are "
            "resolved before the path is checked against the system-directory "
            "blocklist and before it is recorded, so the folder is registered at "
            "the location it really lands in - a link into `/usr` is refused "
            "rather than followed. Owner-chosen and therefore trusted, exactly "
            "as a reference folder is; the blocklist is there to catch the "
            "accident, not an attacker."
        )
    )


class FolderMoveRequest(BaseModel):
    """Body of ``POST /model-folders/{folder_id}/dirs/move``."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        description=(
            "The directory to move, POSIX and relative to the folder "
            "(`loras/sdxl`). Empty, the registered folder itself, is a 400."
        )
    )
    destination_folder_id: int = Field(
        description="The registered folder it moves into; the same one for a rename."
    )
    destination_path: str = Field(
        default="",
        description=(
            "The directory it moves into, POSIX and relative, empty for the "
            "folder's root. It must exist. For a rename, the current parent."
        ),
    )
    new_name: Optional[str] = Field(
        default=None,
        description=(
            "Its name at the destination; its current name when omitted. A name "
            "the drive cannot hold is a 400 with the reason, never rewritten."
        ),
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "Run every refusal and answer 200 with what the move would do - "
            "same drive or not, models, other files and bytes - touching nothing."
        ),
    )


class FolderMovePlanResponse(BaseModel):
    """What a folder move would do: the answer to ``dry_run: true``."""

    model_config = ConfigDict(extra="allow")

    dry_run: bool = True
    same_drive: bool = Field(
        description="True when the move is a rename and nothing is copied."
    )
    models: int = Field(description="Distinct models with a present copy under it.")
    files: int = Field(description="Regular files on disk under it, of every kind.")
    other_files: int = Field(
        description="Files the shelf does not list: previews, notes, sidecars."
    )
    bytes: int = Field(description="Bytes on disk under it; what another drive copies.")
    folder_id: int
    path: str
    destination_folder_id: int
    destination_path: str = Field(
        description="The directory's POSIX path after the move, relative to its folder."
    )
    name: str


class MoveItemResult(BaseModel):
    """What happened to one copy."""

    model_config = ConfigDict(extra="allow")

    folder_id: int = Field(description="The folder the copy started in.")
    relpath: str = Field(description="The copy's original path in that folder.")
    status: str = Field(
        description=(
            "`moved`, `copied`, `skipped`, `failed`, or `cancelled` for the "
            "queue behind a cancel. A `failed` item left its original untouched. "
            "`source_kept` was copied and registered at the destination, but "
            "its original changed or could not be removed and is still on disk."
        )
    )
    detail: Optional[str] = Field(
        default=None,
        description=(
            "Why, when the status is `failed` - and, on a file that moved, why "
            "its `<stem>_samples/` previews did not come with it. A failed "
            "samples carry is deliberately not a failed file: losing a preview "
            "must not cost the weights."
        ),
    )


class MoveStatusResponse(BaseModel):
    """Body of ``GET`` / ``POST`` / ``DELETE`` on ``/model-moves``."""

    model_config = ConfigDict(extra="allow")

    status: str = Field(
        description="`running`, `finished`, or `idle` when none has ever run."
    )
    kind: str = Field(
        default="files",
        description=(
            "`files` for a move of model copies, `folder` for a directory moved "
            "or renamed with `POST /model-folders/{folder_id}/dirs/move`. A "
            "folder job has one item, the directory, and also carries `name` and "
            "`files` (the catalogued copies it carried)."
        ),
    )
    destination_folder_id: Optional[int] = None
    destination_subpath: str = Field(
        default="",
        description="The directory inside that folder, as the request named it.",
    )
    total: int = Field(
        default=0,
        description=(
            "Items this move will decide - every one you sent, including the "
            "ones already in the destination folder."
        ),
    )
    done: int = Field(default=0, description="Items decided so far.")
    bytes_done: int = Field(
        default=0,
        description=(
            "Bytes read so far by the copies and by the read-back that verifies "
            "each model file, so it climbs towards twice `bytes_to_copy` while a "
            "large file is in flight - not all the way, since previews and other "
            "files are copied but not read back. Renames add nothing."
        ),
    )
    bytes_to_copy: int = Field(
        default=0,
        description=(
            "Total bytes that will actually be copied. Zero when every file is "
            "on the destination's own filesystem and the move is a rename."
        ),
    )
    cancel_requested: bool = Field(
        default=False,
        description=(
            "A cancel stops the queue between files. It never rolls back what "
            "has already moved."
        ),
    )
    results: list[MoveItemResult] = Field(default_factory=list)
    started_at: Optional[str] = None
    finished_at: Optional[str] = None


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _snapshot(job: Optional[dict]) -> MoveStatusResponse:
    if job is None:
        return MoveStatusResponse(status="idle")
    return MoveStatusResponse(
        **job.get("details", {}),
        status=job["status"],
        kind=job.get("kind", "files"),
        destination_folder_id=job["destination_folder_id"],
        destination_subpath=job.get("destination_subpath", ""),
        total=job["total"],
        done=len(job["results"]),
        bytes_done=job["bytes_done"],
        bytes_to_copy=job["bytes_to_copy"],
        cancel_requested=job["cancel"].is_set(),
        results=[MoveItemResult(**result) for result in job["results"]],
        started_at=job["started_at"],
        finished_at=job["finished_at"],
    )


def _record_result(job: dict, outcome: MoveOutcome) -> None:
    """Append one decided file to the job, under the lock the readers hold.

    The worker thread is the only writer and ``GET`` / ``DELETE`` are the only
    readers, but ``_snapshot`` reads ``job["results"]`` *twice* - once for
    ``done`` and once for the list itself - so an append landing between those
    two reads hands the client a snapshot whose ``done`` does not match its
    ``results``. Sharing ``_job_lock`` is what makes the module docstring's
    locking claim true rather than aspirational.
    """
    with _job_lock:
        job["results"].append(
            {
                "folder_id": outcome.source_folder_id,
                "relpath": outcome.source_relpath,
                "status": outcome.status,
                "detail": outcome.detail,
            }
        )


def _add_bytes(job: dict, count: int) -> None:
    """Count bytes the job's copy or verify read, under the readers' lock."""
    with _job_lock:
        job["bytes_done"] += count


def _done_count(job: dict) -> int:
    """How many files this job has decided. Same lock as every other reader."""
    with _job_lock:
        return len(job["results"])


def _finish_job(job: dict) -> None:
    """Mark the job finished, under the lock the readers hold.

    ``status`` and ``finished_at`` are read by ``_snapshot`` in the same pass as
    ``results``; setting them off-lock is the same torn read as the append.
    """
    with _job_lock:
        job["finished_at"] = _utcnow()
        job["status"] = STATUS_FINISHED


def _start_job(
    *,
    destination_folder_id: int,
    destination_subpath: str = "",
    total: int,
    bytes_to_copy: int,
    run,
    on_finished=None,
    kind: str = "files",
    details: Optional[dict] = None,
) -> dict:
    """Take the one job slot, run *run* on a thread, and return the job.

    One slot machine-wide, and it is ``model_mover.SHELF_IO_LOCK``, the *same*
    slot an ai-toolkit import takes: two file operations at once race for the
    free space each of them checked and for the destination names each of them
    found free. The loser is a 409 and never queues - see the lock's own note.

    The work itself is a callback rather than a ``MovePlan`` because the shelf
    has two shapes of relocation, and only one of them is a batch of files. An
    InsightFace pack is a *directory* the shelf catalogues as one row, so its
    relocation moves directories; everything around the work - the slot, the
    job dict clients poll, the cancel flag, the release-on-failure - is
    identical and is here rather than written twice.

    Args:
        destination_folder_id: What the client is watching this job move into.
        destination_subpath: The directory inside it, ``""`` for its root.
        total: Items this job will decide.
        bytes_to_copy: Bytes that will actually be copied; zero for a rename.
        run: Called on the worker thread with the job dict, returning a
            :class:`MoveReport`. It is responsible for recording each item's
            outcome with :func:`_record_result` as it is decided.
        on_finished: Called with that report, on the worker thread, only when
            ``run`` returned without raising. A relocation uses it to flip the
            folder rows.
        kind: ``files`` or ``folder``, echoed to the clients watching.
        details: Extra fields for the status response, fixed for the job.

    Returns:
        The job dict, already running.
    """
    global _job
    if not SHELF_IO_LOCK.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail=(
                "A move or an import is already running. Two at once would "
                "race for the free space and the filenames each of them "
                "checked before starting."
            ),
        )
    with _job_lock:
        job = {
            "status": STATUS_RUNNING,
            "kind": kind,
            "details": details or {},
            "destination_folder_id": destination_folder_id,
            "destination_subpath": destination_subpath,
            "total": total,
            "bytes_to_copy": bytes_to_copy,
            "bytes_done": 0,
            "results": [],
            "cancel": threading.Event(),
            "started_at": _utcnow(),
            "finished_at": None,
        }
        _job = job

    def _run() -> None:
        try:
            report = run(job)
            if on_finished is not None:
                on_finished(report)
        except Exception as exc:
            logger.error(
                "Move into folder %s failed after %d of %d item(s): %s",
                destination_folder_id,
                _done_count(job),
                total,
                exc,
                exc_info=True,
            )
        finally:
            _finish_job(job)
            # Released last, so a POST that wins the lock never observes a
            # job still marked running.
            SHELF_IO_LOCK.release()

    try:
        threading.Thread(target=_run, daemon=True, name="model-move").start()
    except BaseException:
        # The worker's ``finally`` is the only other release, so a thread
        # that never started would strand the lock and refuse every later
        # move and import for the life of the process.
        SHELF_IO_LOCK.release()
        _finish_job(job)
        logger.error(
            "Could not start the move worker for folder %s; the job slot has "
            "been released.",
            destination_folder_id,
            exc_info=True,
        )
        raise
    return job


def _register_or_reuse(hub, path: str) -> int:
    """Register the relocation target as an ordinary ``user`` folder.

    Ordinary on purpose: two ``managed`` rows must never exist, not even for the
    minutes a relocation takes, because the managed row is what "the default
    destination" resolves to. It is promoted in one transaction at the end.

    Reuses a row already at that path - a retry of an interrupted relocation
    lands here, and ``model_folder.path`` is UNIQUE.
    """
    existing = hub.fetchone("SELECT id FROM model_folder WHERE path = ?", (path,))
    if existing is not None:
        return int(existing["id"])
    with hub.transaction() as conn:
        return int(
            conn.execute(
                "INSERT INTO model_folder (path, kind, movable, created_at) "
                "VALUES (?, 'user', 'per_item', ?)",
                (path, _utcnow()),
            ).lastrowid
        )


def _finish_relocation(
    hub, old_folder_id: int, new_folder_id: int, identity: tuple[str, str, str]
) -> None:
    """Promote the new folder and retire the old one, in one transaction.

    Ordered so that at no instant are there two rows of the relocating folder's
    kind or none: the old row stops being it and the new one starts being it
    inside a single commit. That matters for the managed store, of which exactly
    one must exist, and costs nothing for the built-in download folder.

    The old folder's ``missing`` and ``unreachable`` rows are carried across
    rather than dropped. They are tombstones - a file the shelf once saw and can
    re-link by content - and the store moving is not news about whether those
    files came back. The exception is a name the new folder already has a row
    for: that row describes the file that is there, so the old one is dropped.

    The "downloads go here" mark follows the folder too.

    Args:
        identity: The ``(kind, owner, movable)`` the folder keeps at its new
            path, from :func:`relocatable_identity`.
    """
    kind, owner, movable = identity
    with hub.transaction() as conn:
        conn.execute(
            "DELETE FROM model_file WHERE model_folder_id = ? AND relpath IN "
            "(SELECT relpath FROM model_file WHERE model_folder_id = ?)",
            (old_folder_id, new_folder_id),
        )
        conn.execute(
            "UPDATE model_file SET model_folder_id = ? WHERE model_folder_id = ?",
            (new_folder_id, old_folder_id),
        )
        conn.execute(
            "UPDATE model_folder SET kind = ?, owner = ?, movable = ? WHERE id = ?",
            (kind, owner, movable, new_folder_id),
        )
        takes_downloads = conn.execute(
            "SELECT is_download_target FROM model_folder WHERE id = ?",
            (old_folder_id,),
        ).fetchone()
        conn.execute("DELETE FROM model_folder WHERE id = ?", (old_folder_id,))
        if takes_downloads is not None and takes_downloads["is_download_target"]:
            # After the DELETE: only one folder may hold the mark.
            conn.execute(
                "UPDATE model_folder SET is_download_target = 1 WHERE id = ?",
                (new_folder_id,),
            )


def _copy_leftover(origin: str, target: str) -> None:
    """``shutil.move``'s copy to another drive, after which it removes *origin*:
    on disk with its name when this returns, and gone when it could not be."""
    try:
        copy_flushed(origin, target)
        _fsync_directory(os.path.dirname(target))
    except OSError:
        discard_partial(target)
        raise


def _move_leftovers(source: str, destination: str) -> None:
    """Carry the files no ``model_file`` row names across with the folder.

    Only the built-in download folder needs this, and it needs it badly. The
    mover moves *catalogued* copies, and the declaration gives a row to the
    engine file alone: the tagger's label set, its revision sidecar and WD14's
    ``selected_tags.csv`` are declared as **companions** and have no row. Leaving
    them behind would move a tagger to a folder where it does not work, and the
    engine would then download the whole thing again - the exact failure #905 is
    about.

    The managed store deliberately does NOT do this: what the owner left in it is
    theirs and stays put. Here the folder is ours end to end, so everything in it
    is ours to move, including whatever a previous build downloaded.

    Failures are logged per file and never raised: every catalogued copy has
    already moved and been verified by the time this runs, so a companion that
    could not follow is worth a loud line and a re-download, not an exception
    thrown from a finished job.
    """
    destination = os.path.realpath(destination)
    for root, dirs, files in os.walk(source):
        # The new folder may be inside the old one, and what is in it already
        # arrived.
        dirs[:] = [
            name
            for name in dirs
            if os.path.realpath(os.path.join(root, name)) != destination
        ]
        for name in files:
            origin = os.path.join(root, name)
            target = os.path.join(destination, os.path.relpath(origin, source))
            if os.path.lexists(target):
                # ``shutil.move`` would overwrite it, and across drives that
                # is the registered copy: an original the mover kept because
                # it changed mid-move has the same name (#2932).
                logger.warning(
                    "Left %s in the old download folder: %s already exists.",
                    origin,
                    target,
                )
                continue
            try:
                make_folders(os.path.dirname(target), origin)
                shutil.move(origin, target, copy_function=_copy_leftover)
            except OSError as exc:
                logger.error(
                    "Could not move %s to %s while relocating PixlStash's "
                    "download folder: %s. The file stays where it is and will "
                    "be downloaded again at the new location if it is needed.",
                    origin,
                    target,
                    exc,
                )


def _remove_if_empty(path: str, keep: str) -> None:
    """Tidy the vacated directory, and never let tidying fail a relocation.

    Bottom-up, because a relocation preserves subdirectories: the files have
    moved out of ``runA/`` and ``runB/`` but the empty directories remain, and
    ``os.rmdir`` on the root would refuse while they do. Only *empty*
    directories are removed, so anything the owner left behind keeps the store
    directory alive and is never deleted.

    Args:
        path: The folder that was moved out of.
        keep: The new folder. It may be inside *path*, and is left as it is even
            when nothing was moved into it.
    """
    keep = os.path.realpath(keep)
    vacated = []
    for root, dirs, _files in os.walk(path):
        dirs[:] = [
            name for name in dirs if os.path.realpath(os.path.join(root, name)) != keep
        ]
        vacated.extend(os.path.join(root, name) for name in dirs)
    for child in reversed(vacated):
        try:
            os.rmdir(child)
        except OSError as exc:
            logger.debug("Left the vacated subdirectory %s in place: %s", child, exc)
    try:
        os.rmdir(path)
    except OSError as exc:
        logger.info(
            "Left %s in place after the managed store moved out of it: %s. "
            "Anything still in it is not the shelf's to remove.",
            path,
            exc,
        )


def _refuse_overlap_with_reference_folder(server, destination: str) -> None:
    """Refuse a model store destination that overlaps a reference folder.

    ``_validate_folder_conflicts`` checks the library folder and the registered
    model folders, not the reference folders. A store inside a reference folder
    would put the store's files under a root the library indexes and serves, so
    a link copied into the store with the rest of the tree would be served as a
    picture. The raw rows are checked: an invalid row is still a folder the store
    must not sit in.

    Raises:
        HTTPException: 409 on overlap, 503 when the reference folders cannot be
            listed, since "not known to overlap" is not an answer to give here.
    """
    try:
        roots = server.vault.reference_folder_roots(validated=False)
    except LibraryRootsUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="PixlStash could not list its reference folders, so it cannot "
            "confirm the model store is outside them. Try again in a moment.",
        ) from exc
    for root in roots:
        if path_is_within(destination, root) or path_is_within(root, destination):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"That folder overlaps a reference folder ({root}). A model "
                    "store cannot sit inside one or contain one."
                ),
            )


def create_router(server) -> APIRouter:
    """Create the model-move router.

    Args:
        server: The Server instance, for ``hub`` (the shelf tables) and ``auth``.

    Returns:
        The configured router.
    """
    router = APIRouter()

    def _launch(mover: ModelMover, plan, on_finished=None) -> dict:
        """Put one planned batch of *files* on the single move thread.

        Shared by the plain move and by the managed store's relocation, because
        that relocation *is* a move - of every file one folder holds. The
        InsightFace packs go through :func:`_start_job` directly instead: their
        registered rows are directories, so there is no ``MovePlan`` to execute.

        Args:
            mover: The mover bound to this server's hub.
            plan: A validated :class:`MovePlan`.
            on_finished: Called with the :class:`MoveReport` when every file has
                been decided, on the worker thread, only when the batch ran to
                completion. A relocation uses it to flip the folder rows.
        """

        def _run(job: dict) -> MoveReport:
            report = mover.execute(
                plan,
                should_cancel=job["cancel"].is_set,
                on_progress=lambda outcome: _record_result(job, outcome),
                on_bytes=lambda count: _add_bytes(job, count),
            )
            # The cancelled tail is decided in one go rather than reported
            # file by file, so append whatever `on_progress` did not see.
            for outcome in report.outcomes[_done_count(job) :]:
                _record_result(job, outcome)
            return report

        return _start_job(
            destination_folder_id=plan.destination_folder_id,
            destination_subpath=plan.destination_subpath,
            total=plan.total,
            bytes_to_copy=plan.bytes_to_copy,
            run=_run,
            on_finished=on_finished,
        )

    @router.post(
        "/model-moves",
        summary="Move model files into another registered folder",
        description=(
            "Validates the whole batch first - destination, every item, path "
            "containment and free space - and refuses it before writing a byte "
            "if anything is wrong. Then copies on a thread and returns 202. Per "
            "file the order is copy, verify by SHA-256, repoint the row and "
            "commit, and only then unlink, so an interruption leaves a "
            "duplicate and never a row naming a file that is gone. A move "
            "within one filesystem is a rename and copies nothing."
        ),
        status_code=202,
        tags=["model_shelf"],
        response_model=MoveStatusResponse,
    )
    def start_move(request: Request, payload: MoveRequest = Body(...)):
        server.auth.ensure_secure_when_required(request)

        mover = ModelMover(server.hub)
        try:
            plan = mover.plan(
                [(item.folder_id, item.relpath) for item in payload.items],
                payload.destination_folder_id,
                destination_subpath=payload.destination_subpath,
            )
        except MoveRefused as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        return _snapshot(_launch(mover, plan))

    @router.get(
        "/model-moves",
        summary="How the current or last model move is going",
        description=(
            "The in-flight move, or the last finished one so a client that was "
            "not watching can still read the outcome. `idle` when none has run."
        ),
        tags=["model_shelf"],
        response_model=MoveStatusResponse,
    )
    def get_move(request: Request):
        server.auth.ensure_secure_when_required(request)
        with _job_lock:
            return _snapshot(_job)

    @router.delete(
        "/model-moves",
        summary="Cancel the running model move",
        description=(
            "Stops the queue between files. It does **not** roll back what has "
            "already moved: those files are where the shelf says they are. The "
            "file being copied when the cancel arrives is finished first, "
            "because abandoning it mid-copy is the partial the verify step "
            "exists to prevent."
        ),
        tags=["model_shelf"],
        response_model=MoveStatusResponse,
    )
    def cancel_move(request: Request):
        server.auth.ensure_secure_when_required(request)
        with _job_lock:
            if _job is None or _job["status"] != STATUS_RUNNING:
                raise HTTPException(status_code=409, detail="No move is running.")
            _job["cancel"].set()
            logger.info(
                "Cancel requested for the move into folder %s after %d of %d "
                "file(s). Nothing already moved is rolled back.",
                _job["destination_folder_id"],
                len(_job["results"]),
                _job["total"],
            )
            return _snapshot(_job)

    def _validated_destination(payload: RelocateRequest) -> str:
        """Canonicalize the owner's chosen path and refuse a system directory.

        **Canonicalized before the blocklist runs, and the canonical form is
        what gets registered.** Two reviews disagreed about this. The security
        sign-off filed the lexical check under "explicitly not a finding" on
        the owner-trust ruling - an owner who may name any destination directly
        gains nothing by naming one through a symlink - and that is correct *as
        a statement about boundaries*. It is not what this check is. There is no
        non-owner principal to keep out, so the blocklist is not a boundary at
        all: it is the guard that stops the owner relocating their models onto
        ``/usr`` by accident, and the accident it has to catch is precisely the
        one the owner cannot see by reading the path they typed. ``/mnt/models``
        may be a symlink to ``/usr/share``; the owner named the former and this
        route would create directories in, move every file into, and ``rmdir``
        around the latter. A lexical check walks straight past that, which makes
        it false assurance, and false assurance is worse than no check.

        It also matches what the reference folders this route is modelled on
        already do: ``validate_reference_folder_accessible`` realpaths before
        validating. The precedent the sign-off cited points this way.

        ``payload.path`` is validated first because ``realpath`` makes a
        relative path absolute against the server's cwd, which would turn the
        "must be absolute" refusal into an accidental acceptance. The two checks
        are written as separate statements rather than as one ``or`` so that the
        order the paragraph above insists on is the order the code reads in;
        ``realpath`` is pure, so this is the same behaviour either way.
        """
        error = validate_reference_folder_path(payload.path)
        if error:
            raise HTTPException(status_code=400, detail=error)
        destination_path = os.path.realpath(payload.path)
        error = validate_reference_folder_path(destination_path)
        if error:
            raise HTTPException(status_code=400, detail=error)
        return destination_path

    def _refuse_overlap(destination: str, relocating_id: int) -> None:
        """Refuse a destination that overlaps the library or another folder.

        The checks a folder registered by hand goes through, run before the
        destination is created. The folder being relocated is left out: it is
        retired when the move ends, so moving into or out of itself leaves no
        nested pair. So is an ordinary ``user`` row already at the destination:
        that is what `_register_or_reuse` leaves when a relocation is
        interrupted, and the retry promotes it. A row of any other kind there
        is a different folder, which the promotion would overwrite.
        """
        existing = server.hub.fetchone(
            "SELECT id FROM model_folder WHERE path = ? "
            "AND kind = 'user' AND movable = 'per_item'",
            (destination,),
        )
        if existing is None:
            _validate_folder_conflicts(server, destination, exclude_id=relocating_id)
            _refuse_overlap_with_reference_folder(server, destination)

    def _relocate_insightface_packs(
        folder: dict, payload: RelocateRequest, identity: tuple[str, str, str]
    ) -> dict:
        """Move the InsightFace packs to a new root and point the pipeline at it.

        **The path names the InsightFace *root*, not the folder.** ``models`` is
        the library's own layout - ``FaceAnalysis`` joins it onto whatever root
        it is given - so the relocatable unit is the root and the shelf's folder
        follows it to ``<path>/models``. Naming the folder directly would mean
        accepting only paths whose last component is ``models``, which is a
        worse thing to ask of the owner than one documented sentence.

        **A pack is a directory**, not a file, so this does not go through
        ``ModelMover``: there is no per-file row to repoint and no ``sha256`` to
        verify against. :func:`~pixlstash.services.model_mover.move_directory`
        keeps the equivalent guarantee - a complete pack survives at one end or
        the other.

        **Everything else is the shared relocation.** The destination is
        registered as an ordinary ``user`` folder while the packs move and
        promoted to this folder's ``identity`` by :func:`_finish_relocation` once
        they have landed, so the pack rows - the ``missing`` ones included, which
        are tombstones - travel across exactly as the other two relocations move
        theirs. The recorded root is written first, for the reason
        ``set_builtin_model_dir`` is: a root recorded before the packs arrived
        would send the next download into an empty directory.

        Interrupted halfway, the packs that moved are at the new root, the rest
        are at the old one, and the recorded root still names the old one - so
        face extraction keeps working and re-running finishes the job.

        Args:
            folder: The InsightFace ``model_folder`` row.
            payload: The request, whose ``path`` is the new root.
            identity: The ``(kind, owner, movable)`` to restore at the new path,
                from :func:`relocatable_identity`.
        """
        new_root = _validated_destination(payload)
        destination_dir = insightface_models_dir_under(new_root)
        source_dir = folder["path"]
        if os.path.realpath(source_dir) == os.path.realpath(destination_dir):
            raise HTTPException(status_code=400, detail="The packs are already there.")
        _refuse_overlap(destination_dir, folder["id"])
        try:
            make_folders(destination_dir, source_dir)
        except OSError as exc:
            logger.error(
                "Could not create %s for the InsightFace relocation: %s",
                destination_dir,
                exc,
            )
            raise HTTPException(
                status_code=409, detail=f"Could not create {destination_dir}: {exc}"
            ) from exc

        # The same two-step ending the other two relocations use: the
        # destination is an ordinary ``user`` folder while the packs move, and
        # ``_finish_relocation`` promotes it to *this* folder's identity in one
        # transaction once they have all landed.
        destination_id = _register_or_reuse(server.hub, destination_dir)

        packs: list[tuple[str, str, str]] = []
        bytes_to_copy = 0
        for row in server.hub.fetchall(
            "SELECT mf.relpath AS relpath, m.file_size AS file_size "
            "FROM model_file mf JOIN model m ON m.id = mf.model_id "
            "WHERE mf.model_folder_id = ? AND mf.state = ? ORDER BY mf.relpath",
            (folder["id"], STATE_PRESENT),
        ):
            relpath = row["relpath"]
            try:
                # Containment, for the same reason the file mover contains its
                # own paths (#776): this removes the source tree, so a relpath a
                # faulty declaration put in the table must not be able to make it
                # delete a directory outside the registered folder.
                source = resolve_path_within(source_dir, relpath)
                destination = resolve_path_within(destination_dir, relpath)
            except ValueError as exc:
                logger.error(
                    "Refusing to relocate the InsightFace packs: %r resolves "
                    "outside %s (%s). The row is wrong; nothing was touched.",
                    relpath,
                    source_dir,
                    exc,
                )
                raise HTTPException(
                    status_code=400,
                    detail=f"{relpath!r} resolves outside its registered folder.",
                ) from exc
            if not os.path.isdir(source):
                # Either an earlier run already moved it, or it was deleted
                # outside PixlStash. Not an error and not something to move.
                logger.info(
                    "InsightFace pack %r is not at %s; skipping it in the "
                    "relocation. An interrupted earlier relocation that already "
                    "moved it is the usual reason.",
                    relpath,
                    source,
                )
                continue
            if os.path.exists(destination):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"{destination} already exists, so moving the pack there "
                        "would overwrite it. Nothing was moved."
                    ),
                )
            packs.append((relpath, source, destination))
            if not same_device(source, destination_dir):
                bytes_to_copy += int(row["file_size"] or 0)

        try:
            require_space(destination_dir, bytes_to_copy)
        except MoveRefused as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        def _run(job: dict) -> MoveReport:
            outcomes: list[MoveOutcome] = []
            for relpath, source, destination in packs:
                if job["cancel"].is_set():
                    outcome = MoveOutcome(
                        int(folder["id"]),
                        relpath,
                        STATUS_CANCELLED,
                        "Cancelled before this pack was moved.",
                    )
                else:
                    try:
                        # Each pack waits for the copies of those before it.
                        require_as_planned(source)
                        move_directory(source, destination)
                        outcome = MoveOutcome(int(folder["id"]), relpath, STATUS_MOVED)
                    except OSError as exc:
                        logger.error(
                            "Could not move InsightFace pack %r from %s to %s: "
                            "%s. The pack is left where it was.",
                            relpath,
                            source,
                            destination,
                            exc,
                            exc_info=True,
                        )
                        outcome = MoveOutcome(
                            int(folder["id"]), relpath, STATUS_FAILED, str(exc)
                        )
                outcomes.append(outcome)
                _record_result(job, outcome)
            return MoveReport(outcomes=outcomes, cancelled=job["cancel"].is_set())

        def _promote(report: MoveReport) -> None:
            failed = [o for o in report.outcomes if o.status != STATUS_MOVED]
            if failed or report.cancelled:
                logger.warning(
                    "InsightFace relocation to %s stopped with %d pack(s) not "
                    "moved. The recorded root is unchanged, so face extraction "
                    "keeps loading the packs still at %s; re-run to finish.",
                    new_root,
                    len(failed),
                    source_dir,
                )
                return
            # The pointer, then the hub - the download folder's order, and
            # correct here for the same reason: a root recorded before the packs
            # arrived would send the next download to an empty directory.
            try:
                set_insightface_root(new_root)
            except OSError as exc:
                # The packs ARE at the new root, so the hub is still told the
                # truth. What is lost is the memory of it: the next start
                # resolves the default root again, declares it, and downloads
                # there. Loud, because the fix is to write the pointer by hand
                # or re-run the relocation.
                logger.error(
                    "Moved the InsightFace packs to %s but could not record the "
                    "new root: %s. The shelf will show them there, but the next "
                    "start will resolve the default root again and download into "
                    "it. What failed is the write of the pointer file named in "
                    "that error - it lives in the platform user data directory, "
                    "NOT under %s - so make that file writable and re-run the "
                    "relocation.",
                    destination_dir,
                    exc,
                    destination_dir,
                )
            _finish_relocation(server.hub, int(folder["id"]), destination_id, identity)
            _remove_if_empty(source_dir, destination_dir)
            logger.info(
                "InsightFace packs relocated from %s to %s (%d pack(s)).",
                source_dir,
                destination_dir,
                len(packs),
            )

        return _start_job(
            destination_folder_id=destination_id,
            total=len(packs),
            bytes_to_copy=bytes_to_copy,
            run=_run,
            on_finished=_promote,
        )

    @router.post(
        "/model-folders/{folder_id}/relocate",
        summary="Move a folder PixlStash owns to another location",
        description=(
            "Moves everything the folder holds to a new host path and points the "
            "folder at it. For the managed store and PixlStash's download folder "
            "this is a model move like any other - copy, verify by SHA-256, "
            "repoint the row and commit, then unlink, per file - so an "
            "interruption leaves duplicates rather than rows naming files that "
            "are gone, and a move within one filesystem is a rename. "
            "Three folders can be relocated: the managed store; the folder "
            "PixlStash downloads its own engines into, whose new location is "
            "recorded so every downloader follows it; and the InsightFace packs. "
            "For the packs the path names the InsightFace **root**, and they "
            "land in `<path>/models`, which is the layout InsightFace itself "
            "requires; each pack is a directory, copied under a partial name and "
            "renamed into place so a complete pack always survives at one end or "
            "the other, and the new root is recorded so face extraction, pack "
            "downloads and the shelf all follow it without a restart. "
            "A folder you registered is one you moved yourself; register it "
            "again at its new path. The HuggingFace cache cannot be relocated at "
            "all - its location is `HF_HOME`, read at import by a library shared "
            "with your other tools."
        ),
        status_code=202,
        tags=["model_shelf"],
        response_model=MoveStatusResponse,
    )
    def relocate_model_folder(
        folder_id: int, request: Request, payload: RelocateRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        folder = server.hub.fetchone(
            "SELECT id, path, kind FROM model_folder WHERE id = ?", (folder_id,)
        )
        if folder is None:
            raise HTTPException(status_code=404, detail="Model folder not found.")
        identity = relocatable_identity(folder)
        if identity is None:
            # 409 for the same reason the managed store's DELETE is 409: the
            # caller is authorized and the request is well formed, and what
            # refuses it is what the target row is.
            raise HTTPException(
                status_code=409,
                detail=(
                    "This folder cannot be relocated. Only the managed store, "
                    "PixlStash's own download folder and the InsightFace packs "
                    "can be; a folder you registered is one you moved yourself, "
                    "so register it again at its new path."
                ),
            )
        # Read before anything moves: `relocatable_identity` recognises these two
        # by comparing them with `builtin_model_dir()` / `insightface_models_dir()`,
        # and this route is about to change what those return.
        is_download_folder = is_builtin_model_dir(folder["path"])
        if is_insightface_models_dir(folder["path"]):
            # The one relocation whose rows are directories, so it does not run
            # a `MovePlan` at all. Everything around the work - the job slot,
            # the destination validation, the ending - is still shared.
            return _snapshot(
                _relocate_insightface_packs(dict(folder), payload, identity)
            )

        destination_path = _validated_destination(payload)
        if os.path.realpath(folder["path"]) == destination_path:
            raise HTTPException(status_code=400, detail="The store is already there.")
        _refuse_overlap(destination_path, folder_id)
        try:
            make_folders(destination_path, folder["path"])
        except OSError as exc:
            logger.error(
                "Could not create %s for the managed store relocation: %s",
                destination_path,
                exc,
            )
            raise HTTPException(
                status_code=409, detail=f"Could not create {destination_path}: {exc}"
            ) from exc

        destination_id = _register_or_reuse(server.hub, destination_path)
        relpaths = [
            row["relpath"]
            for row in server.hub.fetchall(
                "SELECT relpath FROM model_file WHERE model_folder_id = ? "
                "AND state = ? ORDER BY relpath",
                (folder_id, "present"),
            )
        ]

        listed_folder = real_path(folder["path"])
        mover = ModelMover(server.hub)
        try:
            # ``flatten=False``: the store is ``movable='root_only'`` - it moves
            # as a unit - so its tree has to arrive as a tree. Flattening would
            # make ``runA/model.safetensors`` and ``runB/model.safetensors``
            # collide, refusing the relocation permanently with advice ("move
            # them separately") naming a verb the shelf does not have, and with
            # only one such file it would silently drop the subdirectory.
            # ``relocating=True``: the store is ``root_only``, which refuses a
            # per-item move out of it, and a relocation is the one case where
            # that is not what is happening - the folder is going with the
            # files. The route above has already refused every folder whose
            # ``kind`` is not ``managed``, so this cannot reach the engines,
            # the InsightFace packs or the HuggingFace cache.
            plan = mover.plan(
                [(folder_id, relpath) for relpath in relpaths],
                destination_id,
                flatten=False,
                relocating=True,
            )
        except MoveRefused as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        def _promote(report) -> None:
            # ``source_kept`` landed: the copy is registered at the new folder
            # and only its original stayed behind (#2932).
            failed = [
                o for o in report.outcomes if o.status not in ("moved", "source_kept")
            ]
            if failed or report.cancelled:
                logger.warning(
                    "Relocation of %s to %s stopped with %d file(s) not moved. "
                    "The folder stays where it is and the moved files are "
                    "catalogued under the new folder; re-run to finish.",
                    folder["path"],
                    destination_path,
                    len(failed),
                )
                return
            if real_path(folder["path"]) != listed_folder:
                # The leftovers and the tidy-up below go by name, after copies
                # that can take minutes.
                logger.error(
                    "Relocation of %s to %s stopped: the folder leads elsewhere "
                    "than when the relocation was asked for, so its remaining "
                    "files were not moved. The folder stays where it is and the "
                    "moved files are catalogued under the new folder.",
                    folder["path"],
                    destination_path,
                )
                return
            if is_download_folder:
                # Companions first, then the pointer, then the hub. Each step is
                # only correct once the one before it has happened: an engine
                # without its label set is broken, and a pointer written before
                # the files arrived would send the next download to an empty
                # folder.
                _move_leftovers(folder["path"], destination_path)
                try:
                    set_builtin_model_dir(destination_path)
                except OSError as exc:
                    # The files ARE at the new path, so the hub is still told the
                    # truth. What is lost is the memory of it: the next start
                    # resolves the default location again, declares it, and
                    # downloads there. Loud, because the fix is to write the
                    # pointer by hand or re-run the relocation.
                    logger.error(
                        "Moved PixlStash's downloads to %s but could not record "
                        "the new location: %s. The shelf will show them there, "
                        "but the next start will resolve the default folder "
                        "again and download into it. What failed is the write "
                        "of the pointer file named in that error - it lives in "
                        "the platform user data directory, NOT under %s - so "
                        "make that file writable and re-run the relocation.",
                        destination_path,
                        exc,
                        destination_path,
                    )
            _finish_relocation(server.hub, folder_id, destination_id, identity)
            _remove_if_empty(folder["path"], destination_path)
            logger.info(
                "Model folder relocated from %s to %s (%d file(s)).",
                folder["path"],
                destination_path,
                len(plan.moves),
            )

        return _snapshot(_launch(mover, plan, on_finished=_promote))

    @router.post(
        "/model-folders/{folder_id}/dirs/move",
        summary="Move or rename a directory inside a model folder",
        description=(
            "Moves a directory, with everything in it, into another directory of "
            "the same or another registered folder; a rename is a move into the "
            "same parent with `new_name`. Refused before anything is touched for "
            "the registered folder itself or a target inside the source (400), a "
            "locked folder, a taken name or a registered folder inside the source "
            "(409), and a copy that would not fit (507). Folders are never merged. "
            "On one drive it is a rename and one transaction repointing every row "
            "under it, undone if the repoint fails. Across drives the tree is "
            "copied under a partial name, every catalogued file is checked, and "
            "only then is it published, repointed and the source removed; a cancel "
            "removes the partial and repoints nothing. Runs on the one move slot "
            "and reports through `GET /model-moves` with `kind: folder`. "
            "`dry_run: true` answers 200 with what it would do instead."
        ),
        status_code=202,
        tags=["model_shelf"],
        response_model=MoveStatusResponse,
        responses={200: {"model": FolderMovePlanResponse}},
    )
    def move_model_folder_dir(
        folder_id: int, request: Request, payload: FolderMoveRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        try:
            plan = plan_directory_move(
                server.hub,
                folder_id,
                payload.path,
                payload.destination_folder_id,
                payload.destination_path,
                payload.new_name,
            )
        except MoveRefused as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        if payload.dry_run:
            return JSONResponse(
                status_code=200,
                content=FolderMovePlanResponse(
                    same_drive=plan.same_drive,
                    models=plan.models,
                    files=plan.files,
                    other_files=plan.other_files,
                    bytes=plan.bytes,
                    folder_id=plan.source_folder_id,
                    path=plan.source_subpath,
                    destination_folder_id=plan.destination_folder_id,
                    destination_path=plan.destination_subpath,
                    name=plan.name,
                ).model_dump(),
            )

        def _run(job: dict) -> MoveReport:
            outcome = execute_directory_move(
                server.hub,
                plan,
                should_cancel=job["cancel"].is_set,
                on_bytes=lambda count: _add_bytes(job, count),
            )
            _record_result(job, outcome)
            return MoveReport(
                outcomes=[outcome], cancelled=outcome.status == STATUS_CANCELLED
            )

        return _snapshot(
            _start_job(
                destination_folder_id=plan.destination_folder_id,
                destination_subpath=plan.destination_subpath,
                total=1,
                bytes_to_copy=plan.bytes_to_copy,
                run=_run,
                kind="folder",
                details={"name": plan.name, "files": len(plan.catalogued)},
            )
        )

    return router
