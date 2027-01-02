"""Files onto the shelf (shelf plan F6, ``Add file``) and off it again (#933).

``POST /model-files`` is the way in and ``POST /model-files/delete`` is the way
out. They are one module because they are one authority - a file in a registered
folder, written or unlinked - and because the second is the only shelf route
that destroys the owner's own bytes, which is worth reading beside the one that
insists it never touches them.

``POST /model-files`` is the path for a single adapter or checkpoint that is
**not** part of a training
run and does not deserve a whole registered folder of its own: a file downloaded
into ``~/Downloads`` an hour ago. It is copied into the default folder - the
one the owner marked default in the Model folders dialog, else the managed store
PixlStash owns - and registered there, so it appears on the shelf without the owner having to
rescan anything.

**It is a copy, never a move.** The source is the owner's own file in the owner's
own directory, which PixlStash did not put there and has no business unlinking;
``delete_after_import`` exists precisely because deleting a source is a decision,
and it is a decision about a *registered* folder rather than about an arbitrary
path. So the ordering here is the move's with the last step removed: **copy →
verify by SHA-256 → register the row and commit.** An interruption leaves either
nothing or an unregistered file in the store, never a row naming a file that is
not there.

**This is the one shelf route that takes a host path**, which the import block
beside it deliberately does not (a run is named, and the server joins the name to
a registered root). It cannot be otherwise: the whole point is a file in a place
nobody has registered. What is contained is the *write*, not the read - the
destination is resolved with ``resolve_path_within`` against the registered
destination folder - and the read is bounded by refusing anything that is not a
regular ``.safetensors`` file. Authorization is therefore ``LOCAL_OWNER_ONLY``
(declared in ``pixlstash/authz/registry.py``): it takes a caller-supplied host
path like ``POST /model-folders`` and writes into a registered folder like
``POST /model-moves``, and it is on that tier for both halves.

**A file already inside a registered folder is refused.** Copying it would put a
second copy of a file the shelf already catalogues into the store, under the same
name, forever; a rescan of the folder it is already in is what the owner wants
and the refusal says so.

``POST /model-files/delete`` is the shelf's destructive verb, and it is
deliberately narrow. It acts only on the folders whose contents are the owner's:
``user``, and the managed store PixlStash keeps for files it was *given*.
Everything else the shelf lists is refused whole - the engines PixlStash
downloads for itself, the InsightFace packs, the HuggingFace cache shared with
every other tool on the machine - and so is a model with an ``unreachable``
copy, because an unplugged drive is not a deletion and must never be read as
one. The default is the OS trash (``send2trash``), which is the undo;
``permanent=true`` unlinks, and that one has none.

**A copy's training previews go with it.** An imported checkpoint carries a
``<stem>_samples/`` directory beside it (``services/run_importer.py``), and the
delete closes the lifecycle the import opens and a move carries: skipping it
would leave a directory no route lists and no rescan registers, and one that then
refuses the owner's *whole* re-import of that run - with the remedy only
available outside the app. Unlike the file, it is **non-fatal**: the weights are
what was asked for, and previews that will not go are a warning and some occupied
disk rather than a failed deletion.

**Bytes first, rows second, and per model.** Every copy of a model is removed
before its hub rows are, so an interruption leaves a row naming a file that is
not there - which the next scan turns into ``missing`` - rather than a file
nothing on the shelf can see. A model whose unlink fails keeps its rows and is
reported as refused, so one bad file cannot take the rest of the batch with it.
The whole call holds the same machine-wide ``SHELF_IO_LOCK`` slot an add, a move
and an import take, so nothing can be copying into a folder this is emptying.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from typing import Optional, Union

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from send2trash import TrashPermissionError, send2trash

from pixlstash.pixl_logging import get_logger
from pixlstash.services.comfyui_recipe_service import (
    advertised_model_names,
    fetch_object_info,
)
from pixlstash.services.managed_model_store import (
    deletes_unclaimed_files,
    find_default_folder,
    refused_by_path_rules,
)
from pixlstash.services.model_dir_mover import (
    model_folder_row,
    rows_under,
    subpath_prefix,
)
from pixlstash.services.model_folder_scanner import (
    DOWNLOADS_FOLDER_KIND,
    SHELF_MODEL_SUFFIXES,
    STATE_PRESENT,
    STATE_REMOVED,
    STATE_UNREACHABLE,
    TAKEN_FROM_KINDS,
    ModelFolderScanner,
)
from pixlstash.services.model_mover import (
    PARTIAL_SUFFIX,
    SHELF_IO_LOCK,
    MoveRefused,
    copy_and_digest,
    discard_partial,
    file_digest,
    publish_no_clobber,
    require_space,
    resolve_subfolder,
    samples_relpath,
)
from pixlstash.services.model_shelf_service import (
    MAX_MODELS_PER_EDIT,
    folder_removal_consequences,
    purge_deleted_models,
)
from pixlstash.services.stack_detector import repair_stacks
from pixlstash.services.trash_undo import (
    KIND_MODELS,
    insert_rows,
    remember,
    snapshot_rows,
    take,
)
from pixlstash.utils.adapter_header import FILE_ENGINE
from pixlstash.utils.training_run_folder import is_sample_filename
from pixlstash.utils.path_utils import (
    is_junction,
    path_is_within,
    resolve_path_within,
)
from pixlstash.utils.system_utils import TRASH_NAME
from pixlstash.utils.trash_restore import NotInTrash, fingerprint, restore_from_trash

logger = get_logger(__name__)

# Which folders the shelf may unlink from is `deletes_unclaimed_files`, in
# `managed_model_store` - that is where "which declared root is which" is already
# decided, and by path, because the columns cannot tell PixlStash's download
# folder from the HuggingFace cache. `GET /model-folders` reports the same answer
# as `deletable`, so the client never offers a delete this route would refuse.
# It is the same line `model_mover._plan_one` draws for a move, drawn by `kind`
# rather than by `movable` because the managed store is `root_only` (the FOLDER
# moves as a unit) while the files in it are individually the owner's.

# `STATE_UNREACHABLE` - a copy the scan could not look at, on a drive that is not
# plugged in - is the one state that must never be treated as a deletion: the
# bytes are out there, and dropping the row would leave them orphaned with
# nothing on the shelf naming them. Imported from the scanner that writes them
# rather than re-spelled here, so a rename cannot quietly turn this gate into a
# no-op.


class AddModelFileRequest(BaseModel):
    """Body of ``POST /model-files``."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        description=(
            "The file on this machine, as an absolute path. It is copied, not "
            "moved: the original stays where it is."
        )
    )
    destination_folder_id: Optional[int] = Field(
        default=None,
        description=(
            "A registered folder the shelf catalogues. Omit for the default "
            "folder: the one marked default, else the managed store. Never a "
            "`source` or `downloads` one."
        ),
    )


class AddModelFileResponse(BaseModel):
    """Body of ``POST /model-files``."""

    model_config = ConfigDict(extra="allow")

    model_id: int = Field(description="The hub `model.id` the file landed on.")
    filename: str = Field(description="The name it now carries in the folder.")
    folder_id: int = Field(description="The registered folder it was copied into.")
    folder_path: str = Field(description="That folder's path on this machine.")


class DeleteModelsRequest(BaseModel):
    """Body of ``POST /model-files/delete``."""

    model_config = ConfigDict(extra="forbid")

    ids: list[int] = Field(
        min_length=1,
        max_length=MAX_MODELS_PER_EDIT,
        description="The models to delete, by hub `model.id`. Every copy goes.",
    )
    permanent: bool = Field(
        default=False,
        description=(
            "False (the default) moves the files to this machine's trash, which "
            "is the undo. True unlinks them, and nothing gets them back. The "
            "shelf sends true only for Shift+Delete, the file-manager gesture."
        ),
    )


class UndoDeleteModelsRequest(BaseModel):
    """Body of ``POST /model-files/delete/undo``."""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(
        max_length=64,
        description="The `undo_token` a trash delete answered with. Spent by this call.",
    )


class UndoDeleteModelsResponse(BaseModel):
    """Body of ``POST /model-files/delete/undo``."""

    model_config = ConfigDict(extra="allow")

    restored: list[int] = Field(
        description="Models back on the shelf under the ids they had, ascending."
    )
    partly_restored: list[int] = Field(
        default_factory=list,
        description=(
            "Of `restored`, the models some of whose copies could not be put "
            "back; the shelf marks those copies missing at its next scan."
        ),
    )
    refused: list[DeleteRefusal] = Field(
        description=(
            "Models that are not back on the shelf: `not_in_trash` (the trash "
            "no longer holds their files, or this machine's trash cannot be "
            "read), `path_taken` (something is at the file's path again), "
            "`restore_failed` (the move back failed; the server log says why) "
            "or `already_on_shelf` (the files are back, but the shelf took "
            "those bytes onto another row meanwhile, which keeps them)."
        )
    )


class KeepModelCopy(BaseModel):
    """The one copy of a model to keep, addressed the way the shelf lists it."""

    model_config = ConfigDict(extra="forbid")

    model_id: int = Field(description="Hub `model.id` the copies belong to.")
    folder_id: int = Field(description="`model_folder.id` of the copy to KEEP.")
    relpath: str = Field(
        description="That copy's path relative to its folder, as the shelf reports it."
    )


class MergeCopiesRequest(BaseModel):
    """Body of ``POST /model-files/merge``."""

    model_config = ConfigDict(extra="forbid")

    keep: list[KeepModelCopy] = Field(
        min_length=1,
        max_length=MAX_MODELS_PER_EDIT,
        description=(
            "One entry per model: the copy that stays. Every OTHER copy of that "
            "model that is on the disk is removed. The keeper is named rather "
            "than the copies to remove, so no request can empty a model."
        ),
    )
    permanent: bool = Field(
        default=False,
        description=(
            "False (the default) moves the redundant copies to this machine's "
            "trash, which is the undo. True unlinks them."
        ),
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "Plan it and remove nothing. The same planner and the same refusals "
            "as the real call, which is what lets the client show them before "
            "the owner agrees - `comfyui_reads` in particular, which is the one "
            "warning that has to arrive before the files go."
        ),
    )


class ComfyUIReadsCopy(BaseModel):
    """A copy about to go that a configured ComfyUI says it can load."""

    model_config = ConfigDict(extra="allow")

    model_id: int
    folder_id: int
    relpath: str = Field(description="The copy being removed.")
    keeper_relpath: str = Field(description="The copy being kept.")
    keeper_advertised: bool = Field(
        description=(
            "Whether that ComfyUI also lists the keeper. True and a graph run "
            "**through PixlStash** is substituted onto it at submit; false and "
            "nothing can be substituted, so every graph naming this file breaks "
            "on that install. Either way a graph opened in ComfyUI and queued "
            "there still names the file that went."
        )
    )


class DeleteRefusal(BaseModel):
    """One id the delete declined, and why."""

    model_config = ConfigDict(extra="allow")

    id: int
    reason: str = Field(
        description=(
            "`no_such_model` (the id names no row), `is_a_builtin_engine` "
            "(PixlStash downloaded it for itself), `not_a_user_folder` (a copy "
            "sits in a folder PixlStash will not unlink from - read `deletable` "
            "on `GET /model-folders` for which those are; the InsightFace packs "
            "and the shared HuggingFace cache are the two on a stock machine, "
            "and its own download folder is NOT one of them: the leftovers "
            "there are yours), "
            "`keeper_not_present` and `keeper_is_that_copy` (`/model-files/merge` "
            "only: the copy named as the keeper is not on the disk, or it is the "
            "same file as one this would remove - a symlink or a hard link), "
            "`changed_since_scan` (`/model-files/merge` only: a copy is no longer "
            "the file the last scan read, so the two may be different models), "
            "`no_such_copy`, `not_a_duplicate`, "
            "`unreachable_copy` (a copy is on a drive that is not plugged in, "
            "which is not a deletion), `escapes_its_folder` (the row names a "
            "path outside the folder it is registered in, which is a broken "
            "row), `trash_unavailable` (this machine has no trash we can reach; "
            "a permanent delete would still work), `partly_deleted` (some "
            "copies went and one failed, so the rows were kept - the only "
            "refusal that has already destroyed something) or `delete_failed` "
            "(nothing was removed and the server log says why)."
        )
    )


class DeleteModelsResponse(BaseModel):
    """Body of ``POST /model-files/delete``: the receipt the shelf shows."""

    model_config = ConfigDict(extra="allow")

    deleted: list[int] = Field(
        description="Ids whose files are gone and whose rows went with them, ascending."
    )
    files_removed: int = Field(
        description="How many files were actually unlinked or trashed."
    )
    permanent: bool = Field(
        description="What was done, echoed: trashed (false) or unlinked (true)."
    )
    trash_name: str = Field(
        default=TRASH_NAME,
        description=(
            "What THIS machine calls the place the files went - `Trash`, or "
            "`Recycle Bin` on Windows. On the receipt because where the bytes "
            "are is the difference between recoverable and not, and the server "
            "is the machine they are on: a shelf opened from a laptop deletes "
            "files wherever PixlStash is running."
        ),
    )
    refused: list[DeleteRefusal] = Field(
        description=(
            "Ids that were left alone, each with a reason. Reported rather than "
            "raised: a selection is made against a list that may be seconds old, "
            "and failing the whole call because one model moved would be the "
            "wrong answer to good news."
        )
    )
    undo_token: Optional[str] = Field(
        default=None,
        description=(
            "Hand to `POST /model-files/delete/undo` to take the files back out "
            "of the trash and the models back onto the shelf. Null for a "
            "permanent delete or when nothing went to the trash. Kept in memory "
            "only: a restart forgets it."
        ),
    )


class MergeCopiesResponse(BaseModel):
    """Body of ``POST /model-files/merge``: what was removed, and what was kept."""

    model_config = ConfigDict(extra="allow")

    merged: list[int] = Field(
        description=(
            "Models now down to one copy, ascending. **The shelf row survives** "
            "with its name, base model, kind, triggers and attachments intact; "
            "so does every removed copy's `model_file` row, at "
            "`state = 'removed'`, which is what keeps a recipe naming that "
            "filename resolving to this model afterwards."
        )
    )
    files_removed: int = Field(description="How many files were unlinked or trashed.")
    permanent: bool = Field(description="What was done, echoed.")
    dry_run: bool = Field(description="Whether anything was actually removed.")
    trash_name: str = Field(
        default=TRASH_NAME,
        description="What THIS machine calls the place the files went.",
    )
    comfyui_reads: list[ComfyUIReadsCopy] = Field(
        default_factory=list,
        description=(
            "Copies a configured ComfyUI advertises, so the owner is told before "
            "the bytes go. Empty when no ComfyUI URL is set or it cannot be "
            "asked - the absence of a warning is not a promise."
        ),
    )
    refused: list[DeleteRefusal] = Field(
        description="Models left alone, each with a reason. Same vocabulary as the delete."
    )


class RemoveFolderRequest(BaseModel):
    """Body of ``POST /model-folders/{folder_id}/dirs/remove``."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        description=(
            "The directory to remove, POSIX and relative to the folder "
            "(`loras/old`). Empty, the registered folder itself, is a 400."
        )
    )
    permanent: bool = Field(
        default=False,
        description=(
            "False (the default) moves the directory to this machine's trash as "
            "one entry, which restores whole. True deletes it, with no undo."
        ),
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "Read only: answer every file it holds, the models among them, what "
            "breaks outside it and a `fingerprint`, and remove nothing."
        ),
    )
    expect: Optional[str] = Field(
        default=None,
        description=(
            "The dry run's `fingerprint`. Required to remove: when the directory "
            "no longer matches it the answer is 409 and nothing is removed, so "
            "nothing goes that the owner was not shown."
        ),
    )


class RemoveFolderFile(BaseModel):
    """One entry the removal takes."""

    model_config = ConfigDict(extra="allow")

    relpath: str = Field(description="POSIX, relative to the directory removed.")
    size: int = Field(description="Bytes on disk; a link's own size, not its target's.")
    model_id: Optional[int] = Field(
        description="The model this file is a present copy of; null when the shelf does not list it."
    )
    link: bool = Field(
        description=(
            "A symbolic link (or junction). The link goes; what it points at stays."
        )
    )


class RemoveFolderPlanResponse(BaseModel):
    """What removing a directory would take and break: the answer to ``dry_run``."""

    model_config = ConfigDict(extra="allow")

    dry_run: bool = True
    folder_id: int
    path: str
    name: str
    file_count: int
    bytes: int
    files: list[RemoveFolderFile] = Field(
        description="Every file under it, largest first, links included and never followed."
    )
    models: list[dict] = Field(
        description=(
            "Every model with a row under it, whatever the row's state: `id`, "
            "`name`, and `elsewhere`, true when a present copy outside keeps it "
            "on the shelf. One whose only row here is `missing` leaves the shelf "
            "too, so it is listed and weighed."
        )
    )
    breaks: dict = Field(
        description=(
            "`people`, `sets` (picture sets) and `workflows` that lose a model "
            "with no present copy outside the directory, each `{id, name, "
            "models}`. Empty lists when nothing outside it breaks."
        )
    )
    pictures: int = Field(
        description="Kept pictures in this library made with one of those models."
    )
    copies: list[dict] = Field(
        description=(
            "The present copies under it as `POST /model-moves` takes them: "
            "`folder_id`, `relpath` (as `locations[].relpath`), `model_id` and "
            "`size`. What *Move the models out first* moves."
        )
    )
    fingerprint: str = Field(
        description=(
            "Over every file's (relpath, size, mtime) and every shelf row's "
            "(relpath, model_id, state) under it. Send it back as `expect`."
        )
    )
    trash_name: str = Field(default=TRASH_NAME)


class RemoveFolderResponse(BaseModel):
    """Body of a completed folder removal."""

    model_config = ConfigDict(extra="allow")

    dry_run: bool = False
    folder_id: int
    path: str
    files_removed: int
    removed_models: list[int] = Field(
        description="Models whose last copy went, so they left the shelf, ascending."
    )
    permanent: bool
    trash_name: str = Field(default=TRASH_NAME)


def _is_link(path: str) -> bool:
    """A symbolic link, or a Windows junction, which ``islink`` does not see.

    The junction test is what ``os.path.isjunction`` does on 3.12, spelled out
    so 3.11 gets it too: without it a junction is walked into, and one pointing
    at its own ancestor never ends. Only the junction tag counts, not every
    reparse point: a cloud placeholder directory is one too, and pruning it
    would hide files the removal still takes.

    Raises:
        OSError: *path* cannot be read, which the caller answers as a refusal.
    """
    return os.path.islink(path) or is_junction(path)


def _raise_walk_error(error: OSError) -> None:
    # ``os.walk`` skips an unreadable directory silently by default, and a
    # listing short by one directory would let the removal take files the
    # dialog never showed.
    raise error


def _folder_listing(path: str) -> list[tuple[str, int, int, bool]]:
    """``(posix relpath, size, mtime_ns, is_link)`` of every entry under *path*.

    **Links are never followed.** A link to a directory is listed as an entry of
    its own and pruned from the walk, so what it points at is neither listed nor
    fingerprinted; the trash and ``rmtree`` both remove the link and leave its
    target. Pruned by hand rather than left to ``followlinks=False`` because
    ``os.walk`` does not treat a Windows junction as a link.

    Raises:
        OSError: a directory under *path* could not be read.
    """
    entries: list[tuple[str, int, int, bool]] = []
    for root, dirs, names in os.walk(path, onerror=_raise_walk_error):
        links = [name for name in dirs if _is_link(os.path.join(root, name))]
        dirs[:] = [name for name in dirs if name not in links]
        for name in names + links:
            full = os.path.join(root, name)
            stat = os.lstat(full)
            entries.append(
                (
                    os.path.relpath(full, path).replace(os.sep, "/"),
                    int(stat.st_size),
                    int(stat.st_mtime_ns),
                    name in links or os.path.islink(full),
                )
            )
    return entries


def _fingerprint(listing: list[tuple[str, int, int, bool]], rows: list) -> str:
    """One digest over every entry's ``(relpath, size, mtime)`` and every shelf
    row under the directory's ``(relpath, model_id, state)``, order-free.

    The rows are in it because the removal purges by them: a scan that
    registers a file or changes a row's state since the dry run leaves the
    bytes alone, and the dialog would not have weighed that model.
    """
    digest = hashlib.sha256()
    for relpath, size, mtime, _link in sorted(listing):
        digest.update(
            f"{relpath}\0{size}\0{mtime}\n".encode("utf-8", "surrogateescape")
        )
    for relpath, model_id, state in sorted(
        (row["relpath"], int(row["model_id"]), row["state"]) for row in rows
    ):
        digest.update(
            f"row\0{relpath}\0{model_id}\0{state}\n".encode("utf-8", "surrogateescape")
        )
    return digest.hexdigest()


def _contained_path(folder_path: str, relpath: str) -> str:
    """Where one registered copy is, proven to be inside its own folder.

    **The link, never the link's target.** ``resolve_path_within`` returns a
    ``realpath``, and unlinking that would delete the file a symlinked model
    points AT while leaving the link - which is not what a file manager does,
    and which silently guts any other model row naming those bytes. A symlinked
    model is ordinary practice on this shelf (``model_shelf._present_copy``
    contains lexically for exactly that reason), so the containment here is
    lexical on the file itself and ``realpath`` on the DIRECTORY holding it:
    a ``..`` in the row cannot escape, a symlinked *directory* component cannot
    redirect the unlink out of the folder, and the thing removed is still the
    name the shelf catalogues.

    Raises:
        ValueError: when the row names something outside its registered folder.
    """
    lexical = os.path.normpath(os.path.join(folder_path, relpath))
    if not path_is_within(lexical, folder_path):
        raise ValueError(f"{relpath!r} is not inside {folder_path!r}")
    parent = os.path.realpath(os.path.dirname(lexical))
    if not path_is_within(parent, folder_path):
        raise ValueError(
            f"{relpath!r} sits in a directory that resolves outside {folder_path!r}"
        )
    return os.path.join(parent, os.path.basename(lexical))


def _plan_deletions(hub, ids: list[int]) -> tuple[dict[int, list[dict]], list[dict]]:
    """Split the requested ids into copies-to-remove and refusals.

    Every gate is per MODEL and refuses the whole of it: a model with one copy
    in a user folder and another in the HuggingFace cache is not half-deleted,
    because half of it would come straight back on the next scan and the row the
    owner wanted gone would still be there.

    **The reads share one transaction**, which is what
    :func:`~pixlstash.services.model_shelf_service.forget_models` learned to do
    and for the same reason: ``hub.fetchall`` takes and releases the hub lock per
    call, so two of them leave a window in which a background
    ``ModelFolderScanner`` can rewrite the very states being gated on. The
    unlink cannot run inside this block - a 24 GB file would hold the hub's
    write lock for the length of a disk copy - so the window against the FILES
    remains and is closed on the other side instead: the purge drops a ``model``
    row only when no location row for it survives (see
    :func:`~pixlstash.services.model_shelf_service.purge_deleted_models`).

    Args:
        hub: The open hub database.
        ids: ``model.id`` values, already de-duplicated.

    Returns:
        ``(deletable, refused)``. ``deletable`` maps a model id to one entry per
        registered copy - ``{"folder_id", "relpath", "path"}``, where ``path``
        is ``None`` for a ``missing`` copy, which has a row to drop and nothing
        to unlink. ``refused`` carries ``{"id", "reason"}``.
    """
    marks = ", ".join("?" for _ in ids)
    with hub.transaction() as conn:
        kinds = {
            int(row[0]): row[1]
            for row in conn.execute(
                f"SELECT id, file_kind FROM model WHERE id IN ({marks})", tuple(ids)
            ).fetchall()
        }
        copies: dict[int, list[dict]] = {}
        for row in conn.execute(
            "SELECT mf.model_id, mf.model_folder_id, mf.relpath, mf.state, "
            "f.path AS folder_path, f.kind AS folder_kind FROM model_file mf "
            f"JOIN model_folder f ON f.id = mf.model_folder_id "
            f"WHERE mf.model_id IN ({marks})",
            tuple(ids),
        ).fetchall():
            copies.setdefault(int(row["model_id"]), []).append(dict(row))

    deletable: dict[int, list[dict]] = {}
    refused: list[dict] = []
    for model_id in ids:
        rows = copies.get(model_id, [])
        if model_id not in kinds:
            refused.append({"id": model_id, "reason": "no_such_model"})
        elif kinds[model_id] == FILE_ENGINE:
            # Declared again on every start, so deleting one removes a file
            # PixlStash re-downloads the moment something needs it.
            refused.append({"id": model_id, "reason": "is_a_builtin_engine"})
        elif any(
            not deletes_unclaimed_files(row["folder_kind"], row["folder_path"])
            for row in rows
        ):
            refused.append({"id": model_id, "reason": "not_a_user_folder"})
        elif any(row["state"] == STATE_UNREACHABLE for row in rows):
            refused.append({"id": model_id, "reason": "unreachable_copy"})
        else:
            try:
                deletable[model_id] = [
                    {
                        "folder_id": int(row["model_folder_id"]),
                        "relpath": row["relpath"],
                        # The containment site. A relpath that escapes its
                        # folder is a broken row, not a request to unlink
                        # somebody's file outside the shelf.
                        "path": (
                            _contained_path(row["folder_path"], row["relpath"])
                            if row["state"] == STATE_PRESENT
                            else None
                        ),
                    }
                    for row in rows
                ]
            except ValueError as exc:
                logger.error(
                    "Refusing to delete model %s: a registered copy resolves "
                    "outside its folder (%s). The row is wrong; nothing was "
                    "touched.",
                    model_id,
                    exc,
                )
                refused.append({"id": model_id, "reason": "escapes_its_folder"})
    return deletable, refused


def _same_file(one: str, other: str) -> bool:
    """Whether two registered paths are ONE file on the disk.

    Asked before a merge removes anything, because the shelf's own identity
    cannot answer it: two `model_file` rows are one `model` row whenever the
    bytes match, and a symlink or a hard link makes them match *because they are
    the same file*. A symlinked model is ordinary practice here - `_present_copy`
    contains lexically for exactly that reason - so "the same bytes twice" and
    "one file under two names" look identical on the shelf and are opposites on
    the disk: removing one of the second kind destroys the copy being kept and
    leaves a dangling link the shelf still calls `present`.

    ``os.path.samefile`` and not a ``realpath`` comparison, because it compares
    ``st_dev``/``st_ino`` and therefore catches a hard link too, which resolves
    to itself. An unstattable path answers True: that is the reading that
    refuses the merge, and a path we cannot look at is not one to delete on the
    strength of a guess.
    """
    try:
        return os.path.samefile(one, other)
    except OSError as exc:
        logger.warning(
            "Could not tell whether %s and %s are the same file (%s), so the "
            "merge treats them as one and removes neither.",
            one,
            other,
            exc,
        )
        return True


def _changed_since_scan(
    path: str, size: Optional[int], mtime_ns: Optional[int]
) -> bool:
    """Whether the file at *path* is not the one the last scan read.

    Asked before a merge removes anything, because "these two are the same
    model" is only true of the bytes that scan hashed. A model trained again
    under the same name keeps its row, and its place among the copies, until the
    folder is read again. The same size-and-mtime test the scanner and
    :func:`~pixlstash.utils.path_utils.open_unchanged` use, so a refused copy is
    one the next scan reads again. An unstattable path answers True, for the
    reason :func:`_same_file` gives.
    """
    try:
        status = os.stat(path)
    except OSError as exc:
        logger.warning(
            "Could not tell whether %s changed since the last scan (%s), so the "
            "merge leaves that model alone.",
            path,
            exc,
        )
        return True
    return (status.st_size, status.st_mtime_ns) != (size, mtime_ns)


def _plan_merge(hub, keep: list[KeepModelCopy]) -> tuple[dict[int, dict], list[dict]]:
    """Split the requested keepers into copies-to-remove and refusals (#1439).

    **The caller names the copy that stays, never the ones that go.** That is
    what makes "keep one" structural rather than arithmetic: a request cannot
    empty a model, because the surviving copy is the thing being addressed, and
    it is refused unless the shelf says it is really on the disk.

    The gates are per MODEL and refuse the whole of it, as
    :func:`_plan_deletions`' do - but they are asked of the copies being
    **removed**, which is the one place the two differ. Keeping the copy in the
    HuggingFace cache and removing one from a user folder is a perfectly good
    merge; it is the unlink that has to be in a folder whose contents are the
    owner's.

    One transaction for the reads, for the reason :func:`_plan_deletions` gives:
    two ``hub.fetchall`` calls leave a window for a background
    ``ModelFolderScanner`` to rewrite the very states being gated on.

    Args:
        hub: The open hub database.
        keep: One keeper per model, already de-duplicated by ``model_id``.

    Returns:
        ``(plans, refused)``. ``plans`` maps a model id to
        ``{"keeper": relpath, "remove": [{"folder_id", "relpath", "path"}]}``,
        where every entry to remove is a ``present`` copy with a contained path.
        ``refused`` carries ``{"id", "reason"}``.
    """
    ids = [item.model_id for item in keep]
    marks = ", ".join("?" for _ in ids)
    with hub.transaction() as conn:
        kinds = {
            int(row[0]): row[1]
            for row in conn.execute(
                f"SELECT id, file_kind FROM model WHERE id IN ({marks})", tuple(ids)
            ).fetchall()
        }
        copies: dict[int, list[dict]] = {}
        for row in conn.execute(
            "SELECT mf.model_id, mf.model_folder_id, mf.relpath, mf.state, "
            "mf.file_mtime, m.file_size, "
            "f.path AS folder_path, f.kind AS folder_kind FROM model_file mf "
            "JOIN model m ON m.id = mf.model_id "
            f"JOIN model_folder f ON f.id = mf.model_folder_id "
            f"WHERE mf.model_id IN ({marks})",
            tuple(ids),
        ).fetchall():
            copies.setdefault(int(row["model_id"]), []).append(dict(row))

    plans: dict[int, dict] = {}
    refused: list[dict] = []
    for item in keep:
        model_id = item.model_id
        rows = copies.get(model_id, [])
        keeper = next(
            (
                row
                for row in rows
                if int(row["model_folder_id"]) == item.folder_id
                and row["relpath"] == item.relpath
            ),
            None,
        )
        # Present copies other than the keeper. `missing` and `not_downloaded`
        # rows are registrations rather than bytes, so there is nothing of theirs
        # to remove and they are left exactly as they are - a merge must not
        # rewrite a fact the scanner established.
        doomed = [
            row for row in rows if row["state"] == STATE_PRESENT and row is not keeper
        ]
        if model_id not in kinds:
            refused.append({"id": model_id, "reason": "no_such_model"})
        elif kinds[model_id] == FILE_ENGINE:
            refused.append({"id": model_id, "reason": "is_a_builtin_engine"})
        elif keeper is None:
            refused.append({"id": model_id, "reason": "no_such_copy"})
        elif keeper["state"] != STATE_PRESENT:
            # The one refusal with no counterpart on the whole-model delete, and
            # the reason this route is safe: removing every other copy on the
            # word of one the shelf cannot find would leave the owner with a
            # redownload.
            refused.append({"id": model_id, "reason": "keeper_not_present"})
        elif any(row["state"] == STATE_UNREACHABLE for row in rows):
            refused.append({"id": model_id, "reason": "unreachable_copy"})
        elif not doomed:
            refused.append({"id": model_id, "reason": "not_a_duplicate"})
        elif any(
            not deletes_unclaimed_files(row["folder_kind"], row["folder_path"])
            for row in doomed
        ):
            refused.append({"id": model_id, "reason": "not_a_user_folder"})
        else:
            try:
                kept_path = _contained_path(keeper["folder_path"], keeper["relpath"])
                removals = [
                    {
                        "model_id": model_id,
                        "folder_id": int(row["model_folder_id"]),
                        "relpath": row["relpath"],
                        "path": _contained_path(row["folder_path"], row["relpath"]),
                    }
                    for row in doomed
                ]
                if any(_same_file(copy["path"], kept_path) for copy in removals):
                    # The keeper and a doomed copy are ONE file on the disk, so
                    # removing that one takes the keeper's bytes with it and
                    # leaves a dangling link the shelf still calls `present`.
                    logger.error(
                        "Refusing to merge the copies of model %s: a copy this "
                        "would remove is the same file on the disk as the one it "
                        "would keep (%s). Nothing was touched.",
                        model_id,
                        kept_path,
                    )
                    refused.append({"id": model_id, "reason": "keeper_is_that_copy"})
                elif changed := [
                    path
                    for path, row in zip(
                        [kept_path, *(copy["path"] for copy in removals)],
                        [keeper, *doomed],
                    )
                    if _changed_since_scan(path, row["file_size"], row["file_mtime"])
                ]:
                    # Not the bytes the shelf calls one model, so each may be
                    # the only copy of something.
                    logger.warning(
                        "Refusing to merge the copies of model %s: %s changed "
                        "since the last scan. Nothing was touched.",
                        model_id,
                        ", ".join(changed),
                    )
                    refused.append({"id": model_id, "reason": "changed_since_scan"})
                else:
                    plans[model_id] = {"keeper": keeper["relpath"], "remove": removals}
            except ValueError as exc:
                logger.error(
                    "Refusing to merge the copies of model %s: a registered copy "
                    "resolves outside its folder (%s). The row is wrong; nothing "
                    "was touched.",
                    model_id,
                    exc,
                )
                refused.append({"id": model_id, "reason": "escapes_its_folder"})
    return plans, refused


def _warn_about_samples(model_path: str) -> None:
    """Say that a removed copy left a previews directory behind, and leave it.

    The merge deliberately does not take ``<stem>_samples/`` with the copy (see
    the removal loop). Logged rather than silent because the consequence is real
    and deferred: a re-import of that training run into this folder will be
    refused until the directory is removed by hand, which is the importer working
    as designed but is a sentence nobody can connect to a merge they did days
    ago without this line.
    """
    directory = samples_relpath(model_path)
    if os.path.isdir(directory) and not os.path.islink(directory):
        logger.info(
            "Left %s in place: %s was removed as a duplicate but the model is "
            "still on the shelf, so its training previews are still its own. "
            "Re-importing that run into this folder will be refused until they "
            "are removed by hand.",
            directory,
            os.path.basename(model_path),
        )


def _mark_removed(hub, copies: list[dict]) -> None:
    """Record that these copies were removed on purpose, keeping their rows.

    **The row is what the delete is for.** ``model_file`` is the record that
    these files were one model, and it is worth more than the row it costs: a
    recipe naming the copy that went still reaches this model through
    ``recipe_asset_index``, ``model_ghost_names`` still does not call that name a
    ghost, and a run through PixlStash is substituted onto the copy that stayed.
    Dropping the rows - which is what :func:`purge_deleted_models` does for the
    whole-model delete, correctly, because there the model is going too - would
    throw all three away for a few hundred bytes.

    ``state`` rather than a new column, because that column already carries
    exactly this kind of fact, and :data:`STATE_REMOVED` rather than ``missing``
    because the scanner will keep finding the file absent and ``missing`` is its
    word for "I looked and it was gone". ``seen_at`` and ``file_mtime`` are left
    alone: when we last saw the file is still true.

    **Scoped by ``model_id`` as well as by the row's primary key.** The unlink
    cannot run inside the planning transaction - a 24 GB file would hold the
    hub's write lock for the length of a disk operation - and the scanner does
    not take ``SHELF_IO_LOCK``, so in that window a scan can re-point this
    ``(folder_id, relpath)`` at a *different* model (``_upsert_model_file``
    writes ``model_id = excluded.model_id`` when the owner has replaced the
    file). Without the extra predicate this would stamp that model's row
    ``removed`` - a row saying the owner deleted a duplicate, over a file that
    was somebody else's only copy. With it the write simply matches nothing and
    the next scan is the authority, which is the same direction
    :func:`~pixlstash.services.model_shelf_service.purge_deleted_models` fails
    in.
    """
    with hub.transaction() as conn:
        for copy in copies:
            conn.execute(
                "UPDATE model_file SET state = ? "
                "WHERE model_folder_id = ? AND relpath = ? AND model_id = ?",
                (STATE_REMOVED, copy["folder_id"], copy["relpath"], copy["model_id"]),
            )


def _advertised_names(comfyui_url: Optional[str]) -> set[str]:
    """Every model filename the owner's configured ComfyUI says it can load.

    **Asked of ComfyUI, not of the filesystem.** PixlStash holds a URL and no
    path into that install's ``models/`` tree, and its combo lists are the truth
    anyway: they already account for ``extra_model_paths.yaml``, symlinks and
    whatever else put the file within its reach. This is the delete-time half of
    the rule the submit-time swap obeys - verify against what ComfyUI
    advertises, never against what PixlStash believes.

    Its own function so the **network call happens outside**
    ``SHELF_IO_LOCK``: it blocks for up to 15 s per phase, and inside the slot
    that is every move, import, add and delete on the machine refused for the
    duration with a sentence about a move that is not running.

    An unset URL or an unreachable ComfyUI answers "nothing", and the empty set
    is reported as exactly that by the client: the absence of a warning is not a
    promise that no ComfyUI reads the file.
    """
    if not comfyui_url:
        return set()
    try:
        return advertised_model_names(fetch_object_info(comfyui_url))
    except RuntimeError as exc:
        logger.info(
            "Could not ask ComfyUI at %s which models it reads, so the merge "
            "warns about none of them: %s",
            comfyui_url,
            exc,
        )
        return set()


def _comfyui_reads(advertised: set[str], plans: dict[int, dict]) -> list[dict]:
    """Which copies about to go that ComfyUI says it can load.

    *advertised* is :func:`_advertised_names`' answer, read before the lock; this
    half is pure matching and costs nothing, so a dry run and the real call agree
    by construction.
    """
    if not advertised:
        return []
    reads: list[dict] = []
    for model_id, plan in plans.items():
        keeper_advertised = _is_advertised(plan["keeper"], advertised)
        for copy in plan["remove"]:
            if not _is_advertised(copy["relpath"], advertised):
                continue
            reads.append(
                {
                    "model_id": model_id,
                    "folder_id": copy["folder_id"],
                    "relpath": copy["relpath"],
                    "keeper_relpath": plan["keeper"],
                    "keeper_advertised": keeper_advertised,
                }
            )
    return reads


def _is_advertised(relpath: str, advertised: set[str]) -> bool:
    """Whether ComfyUI lists this registered copy, by relpath or by basename.

    Both, because a combo entry is relative to one of ComfyUI's own model
    folders and a registered folder's relpath is relative to a root PixlStash
    was given: ``loras/x.safetensors`` here and ``x.safetensors`` there are
    routinely the same file.
    """
    normalized = relpath.replace("\\", "/")
    return normalized in advertised or normalized.rsplit("/", 1)[-1] in advertised


def _remove(path: str, *, permanent: bool) -> bool:
    """Trash or unlink one file, treating an already-gone one as done.

    Returns whether the file was there to remove.

    ``FileNotFoundError`` is success, not failure: the shelf is a catalogue of
    what a scan saw, the owner may have deleted the file themselves since, and
    the call asked for the file to not be there.
    """
    try:
        if permanent:
            os.remove(path)
        else:
            send2trash(path)
    except FileNotFoundError:
        logger.warning(
            "%s was already gone when the shelf went to delete it; the row is "
            "dropped anyway, which is what was asked for.",
            path,
        )
        return False
    return True


def _holds_only_samples(directory: str) -> bool:
    """Whether every entry is a preview the trainer wrote, and nothing else.

    **The question the removal turns on, asked of the directory rather than of
    the database.** ``<stem>_samples`` is derived by string manipulation and
    recorded nowhere, so its path alone is a guess about who created it. What
    settles the guess is the contents: ai-toolkit names every preview
    ``<timestamp>__<step>_<index>.<ext>``, so a directory holding only those is
    a directory of previews whoever put it there, and a single file that is not
    one - an owner's favourite render, a note, a subdirectory - means it is
    theirs and the model does not take it.

    Symlinks count as "not a sample" (``follow_symlinks=False``): a link is a
    reference to something outside this directory, and what it points at is not
    this folder's to delete.

    An empty directory passes. There is nothing in it to lose, and leaving
    empties behind is how the re-import refusal gets triggered for no reason.
    """
    try:
        entries = list(os.scandir(directory))
    except OSError as exc:
        logger.warning(
            "Could not read %s to decide whether it holds only previews: %s. "
            "Leaving it in place, which is the answer that cannot destroy "
            "anything.",
            directory,
            exc,
        )
        return False
    return all(
        entry.is_file(follow_symlinks=False) and is_sample_filename(entry.name)
        for entry in entries
    )


def _remove_samples(model_path: str, *, permanent: bool) -> bool:
    """Take the file's training previews with it - **if that is all they are**.

    Returns whether the previews directory was removed.

    An imported checkpoint's previews sit beside it in ``<stem>_samples/``
    (``services/run_importer.py``), and the lifecycle the import opens and a move
    carries has to close here: a delete that skipped it would leave a directory
    no route lists and no rescan registers, and one that then refuses the owner's
    *entire* re-import of that run, with the remedy only available outside the
    app.

    **What licenses the removal is the directory's contents**, checked by
    :func:`_holds_only_samples`. The model itself is a thing the caller named -
    they selected that row and a ``model_file`` records exactly which file it is
    - but this directory is only ever *inferred* from the model's name, so
    removing it on the strength of the name alone would destroy an owner's own
    folder of renders on a Shift+Delete they meant for a ``.safetensors``. A
    directory of nothing but ``<timestamp>__<step>_<index>`` images is the
    model's previews whoever wrote them; one holding anything else is theirs and
    stays, which is the same answer the importer gives when it refuses to merge
    into a directory that is already there.

    **Non-fatal, unlike the file itself.** The weights are what the caller asked
    to delete and their row is dropped on the strength of that; a previews
    directory that will not go is a warning and some occupied disk, and must not
    turn a completed deletion into a reported failure. It is removed *after* the
    file for the same reason - the file is the thing being deleted.
    """
    directory = samples_relpath(model_path)
    if not os.path.isdir(directory):
        return False
    if os.path.islink(directory):
        # ``isdir`` follows the link, so without this the removal is decided by
        # which branch runs: ``rmtree`` happens to refuse a symlinked root and
        # ``send2trash`` happens to move the link and spare its target. Neither
        # is a property either function promises, and a later
        # ``ignore_errors=True`` would silently turn the first into a deletion
        # somewhere else entirely. Refused here, where it is stated and tested.
        logger.warning(
            "Not removing the training previews of %s: %s is a symbolic link, "
            "and what it points at is not this folder's to delete.",
            os.path.basename(model_path),
            directory,
        )
        return False
    if not _holds_only_samples(directory):
        logger.info(
            "Left %s in place: it holds something other than this run's "
            "previews, so it is not %s's to remove.",
            directory,
            os.path.basename(model_path),
        )
        return False
    try:
        if permanent:
            shutil.rmtree(directory)
        else:
            send2trash(directory)
        return True
    except FileNotFoundError:
        logger.debug("No samples directory at %s to remove.", directory)
    except (TrashPermissionError, OSError) as exc:
        logger.warning(
            "Deleted %s but could not remove its training previews at %s: %s. "
            "They are occupying disk and nothing on the shelf names them; "
            "re-importing that run into this folder will be refused until they "
            "are removed by hand.",
            os.path.basename(model_path),
            directory,
            exc,
        )
    return False


# What a model delete drops, by the column naming the model: `_purge`'s tables.
_MODEL_TABLES = (
    ("model", "id"),
    ("model_file", "model_id"),
    ("model_capability", "model_id"),
    ("model_hidden", "model_id"),
)


def _snapshot_model(hub, model_id: int) -> dict[str, list[dict]]:
    """The hub rows a delete of *model_id* drops, for its undo."""
    with hub.transaction() as conn:
        return {
            table: snapshot_rows(conn, table, column, model_id)
            for table, column in _MODEL_TABLES
        }


def _restore_model_rows(hub, rows: dict[str, list[dict]]) -> None:
    """Put one deleted model's rows back, under the id it had.

    A stack it was in that dissolved meanwhile does not come back: the model
    returns unstacked. One that is still there gets it back and is renumbered.
    """
    model = dict(rows["model"][0])
    with hub.transaction() as conn:
        stack_id = model.get("stack_id")
        if (
            stack_id is not None
            and conn.execute(
                "SELECT 1 FROM adapter_stack WHERE id = ?", (stack_id,)
            ).fetchone()
            is None
        ):
            model["stack_id"] = model["stack_position"] = None
        insert_rows(conn, "model", [model])
        for table, _column in _MODEL_TABLES[1:]:
            insert_rows(conn, table, rows[table])
        repair_stacks(conn, [model["stack_id"]])


def create_router(server) -> APIRouter:
    """Create the loose-file router.

    Args:
        server: The Server instance, for ``hub`` (the shelf tables) and ``auth``.

    Returns:
        The configured router.
    """
    router = APIRouter()

    def _source_file(raw_path: str) -> str:
        """Resolve and vet the file the caller named.

        ``realpath`` first, because everything after it - the suffix, the
        registered-folder check, the copy - has to reason about the file that
        will actually be read rather than about a symlink standing in for it.
        """
        # realpath raises on a NUL byte, and no file name holds one, so that
        # path names no file.
        resolved = ""
        if "\x00" not in raw_path:
            resolved = os.path.realpath(os.path.normpath(raw_path))
        if not os.path.isabs(resolved) or not os.path.isfile(resolved):
            raise HTTPException(
                status_code=404, detail=f"No file at {raw_path!r} on this machine."
            )
        if not resolved.lower().endswith(SHELF_MODEL_SUFFIXES):
            raise HTTPException(
                status_code=400,
                detail=(
                    "The shelf catalogues "
                    f"{' and '.join(SHELF_MODEL_SUFFIXES)} files. "
                    f"{os.path.basename(resolved)} is not one."
                ),
            )
        # The Downloads folder is the one registered folder a file may be added
        # FROM: nothing there is catalogued, so a rescan would not list it.
        for row in server.hub.fetchall(
            "SELECT id, path, kind FROM model_folder WHERE kind <> ?",
            (DOWNLOADS_FOLDER_KIND,),
        ):
            # normcase: on Windows the folder may be registered in another case.
            if path_is_within(resolved, row["path"]):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"That file is already inside {row['path']}, a folder "
                        "PixlStash scans by itself, so it is on the shelf (or "
                        "will be in a moment) without a second copy."
                    ),
                )
        return resolved

    def _destination_folder(folder_id: Optional[int]) -> dict:
        if folder_id is None:
            # The folder the owner marked as default, else the managed store.
            row = find_default_folder(server.hub)
            if row is None:
                # First-run creation failed, i.e. the store's directory could not
                # be made. Naming that beats a bare 404 on a folder the caller
                # never chose.
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "The managed model store is not registered, so there is "
                        "no default destination. Add a model folder and name it."
                    ),
                )
            refusal = refused_by_path_rules(row)
            if refusal is not None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"{row['path']} is not allowed now ({refusal}), so "
                        "nothing was added."
                    ),
                )
        else:
            row = server.hub.fetchone(
                "SELECT id, path, kind FROM model_folder WHERE id = ?", (folder_id,)
            )
            if row is None:
                raise HTTPException(
                    status_code=404, detail="No such destination folder."
                )
            if row["kind"] in TAKEN_FROM_KINDS:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "That folder is taken from, never a place to put a file: "
                        "an ai-toolkit output root or the Downloads folder."
                    ),
                )
        if not os.path.isdir(row["path"]):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{row['path']} is not a readable directory right now, so "
                    "nothing was added."
                ),
            )
        return dict(row)

    @router.post(
        "/model-files",
        summary="Add one model file to the shelf",
        description=(
            "Copies a single `.safetensors` file from anywhere on this machine "
            "into a folder the shelf catalogues - the default folder unless "
            "another is named - and registers it, so it appears without a "
            "rescan. The order is copy, verify by SHA-256, then register and "
            "commit; **the original is never removed**. A file that already sits "
            "inside a registered folder is refused: a rescan of that folder is "
            "what puts it on the shelf."
        ),
        tags=["model_shelf"],
        response_model=AddModelFileResponse,
    )
    def add_model_file(request: Request, payload: AddModelFileRequest = Body(...)):
        server.auth.ensure_secure_when_required(request)
        source = _source_file(payload.path)
        folder = _destination_folder(payload.destination_folder_id)

        relpath = os.path.basename(source)
        try:
            # The write is contained even though the name is a basename: a
            # symlink standing at the destination filename resolves out of the
            # folder, and this is what refuses it (a dangling one is refused
            # *only* here - ``os.path.exists`` is False for it).
            target = resolve_path_within(folder["path"], relpath)
        except ValueError as exc:
            logger.error(
                "Refusing to add %s to folder %s: %r resolves outside %s (%s).",
                source,
                folder["id"],
                relpath,
                folder["path"],
                exc,
            )
            raise HTTPException(
                status_code=400,
                detail=f"{relpath!r} would be written outside the destination folder.",
            ) from exc
        if os.path.lexists(target):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{relpath} already exists in {folder['path']}. Nothing was added."
                ),
            )
        if server.hub.fetchone(
            "SELECT 1 FROM model_file WHERE model_folder_id = ? AND relpath = ?",
            (folder["id"], relpath),
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{relpath} is already registered in that folder. Try "
                    "again once its next scan has caught up."
                ),
            )

        # The *same* slot a move and an import take: two writers that each found
        # one destination filename free would otherwise race for it.
        if not SHELF_IO_LOCK.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail=(
                    "A move or an import is already running. Two at once would "
                    "race for the free space and the filenames each of them "
                    "checked before starting."
                ),
            )
        try:
            try:
                require_space(folder["path"], os.path.getsize(source))
            except MoveRefused as exc:
                raise HTTPException(
                    status_code=exc.status_code, detail=str(exc)
                ) from exc

            partial = target + PARTIAL_SUFFIX
            try:
                written = copy_and_digest(source, partial)
                if file_digest(partial) != written:
                    raise OSError(
                        f"The copy of {source} did not verify; it was discarded "
                        "and the original is untouched."
                    )
                # Published rather than replaced, for the same reason the mover
                # publishes: the owner, ComfyUI or a trainer is under no lock of
                # ours, and a check followed by ``os.replace`` still has a gap
                # between them to lose a file in (#1012).
                publish_no_clobber(partial, target)
            except OSError as exc:
                discard_partial(partial)
                logger.error(
                    "Adding %s to %s failed: %s. The original file is untouched.",
                    source,
                    target,
                    exc,
                    exc_info=True,
                )
                raise HTTPException(status_code=500, detail=str(exc)) from exc

            # The digest goes with it: `copy_and_digest` hashed these bytes on
            # the way in and `file_digest` proved the copy matches, so the
            # scanner reading the whole file a third time would only add to the
            # wait before the row appears.
            model_id = ModelFolderScanner(server.hub).register_file(
                folder["id"], target, relpath, sha256=written
            )
            if model_id is None:
                # The header would not parse, so the scanner would not have
                # registered it either. Our copy is unambiguously ours - the
                # target was proven free above - so it goes rather than sitting
                # in the store as a file the shelf never lists.
                discard_partial(target)
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"{relpath} could not be read as a model file, so nothing "
                        "was added. The server log says why."
                    ),
                )
        finally:
            SHELF_IO_LOCK.release()

        logger.info(
            "Added %s to model folder %s (id=%s) as model %s.",
            source,
            folder["path"],
            folder["id"],
            model_id,
        )
        return AddModelFileResponse(
            model_id=model_id,
            filename=relpath,
            folder_id=int(folder["id"]),
            folder_path=folder["path"],
        )

    @router.post(
        "/model-files/delete",
        summary="Delete models from disk",
        description=(
            "Removes every registered copy of the named models and then their "
            "shelf rows. A model **imported from a training run** also loses "
            "the `<stem>_samples/` directory of previews the import wrote "
            "beside it; a directory beside a model PixlStash did not import is "
            "left alone, because it is not ours to have made. "
            "`permanent=false` (the default) moves the files to "
            f"this machine's {TRASH_NAME.lower()}, which is the undo; "
            "`permanent=true` unlinks them and there is none. Only the folders "
            "whose contents are yours are touched - the ones you registered and "
            "the store PixlStash keeps for files it was given. A model with a "
            "copy anywhere else, a copy on a drive that is not plugged in, or "
            "one of PixlStash's own engines is refused with a reason rather "
            "than half-deleted."
        ),
        tags=["model_shelf"],
        response_model=DeleteModelsResponse,
    )
    def delete_model_files(request: Request, payload: DeleteModelsRequest = Body(...)):
        server.auth.ensure_secure_when_required(request)
        # Order preserved so the receipt reads in the order asked; duplicates
        # dropped so one id cannot be planned, deleted and then planned again.
        ids = list(dict.fromkeys(payload.ids))

        # The *same* slot a move, an import and an add take. A move copying a
        # file into the folder this is emptying, or out of it, would otherwise
        # race the unlink for the row it is repointing.
        if not SHELF_IO_LOCK.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail=(
                    "A move or an import is already running. Deleting files out "
                    "from under it would leave rows naming files neither of us "
                    "put there."
                ),
            )
        try:
            deletable, refused = _plan_deletions(server.hub, ids)
            deleted: list[int] = []
            emptied: dict[int, list[tuple[int, str]]] = {}
            files_removed = 0
            undo: dict[int, dict] = {}
            for model_id, copies in deletable.items():
                paths = [copy["path"] for copy in copies if copy["path"]]
                done = 0
                # (path, fingerprint): the fingerprint picks this delete's own
                # entry when a later delete trashes another file from the path.
                trashed: list[tuple[str, tuple[int, int] | None]] = []
                if not payload.permanent:
                    undo[model_id] = {
                        "rows": _snapshot_model(server.hub, model_id),
                        "trashed": trashed,
                    }
                try:
                    for path in paths:
                        stamp = fingerprint(path)
                        if _remove(path, permanent=payload.permanent):
                            trashed.append((path, stamp))
                        done += 1
                        # After the file, and never allowed to fail it.
                        if _remove_samples(path, permanent=payload.permanent):
                            trashed.append((samples_relpath(path), None))
                except (TrashPermissionError, OSError) as exc:
                    # `done` files of this model are already gone. Its rows stay
                    # so the shelf keeps naming the copies that did not go, and
                    # the refusal says which of the two happened - "could not be
                    # deleted" over a model that lost half its copies is the one
                    # sentence a reader must not be given.
                    partly = done > 0
                    reason = (
                        "partly_deleted"
                        if partly
                        else (
                            "trash_unavailable"
                            if isinstance(exc, TrashPermissionError)
                            else "delete_failed"
                        )
                    )
                    logger.error(
                        "Could not delete %s (%s). Model %s keeps its rows; %d "
                        "of its %d copies were already removed, and a rescan of "
                        "that folder will mark those missing.",
                        paths[done],
                        exc,
                        model_id,
                        done,
                        len(paths),
                        exc_info=not isinstance(exc, TrashPermissionError),
                    )
                    refused.append({"id": model_id, "reason": reason})
                else:
                    deleted.append(model_id)
                    emptied[model_id] = [
                        (copy["folder_id"], copy["relpath"]) for copy in copies
                    ]
                finally:
                    files_removed += done
            # One transaction for every model that came through, after the last
            # unlink rather than per model. It drops the location rows this call
            # emptied and then the models left with none - so a copy a scan
            # registered while the files were going keeps its model alive rather
            # than being purged out from under a file that is still there.
            purged = purge_deleted_models(server.hub, emptied)
            if len(purged) != len(deleted):
                logger.warning(
                    "Deleted the files of %d model(s) but %d row(s) survived: a "
                    "scan registered a copy while this ran. The shelf will show "
                    "them as missing until it next walks that folder.",
                    len(deleted),
                    len(deleted) - len(purged),
                )
            # Only what is gone and left something in the trash to bring back.
            undo = {
                model_id: entry
                for model_id, entry in undo.items()
                if model_id in purged and entry["trashed"]
            }
        finally:
            SHELF_IO_LOCK.release()

        logger.info(
            "Deleted %d model(s) from the shelf (%d file(s) %s), %d refused.",
            len(deleted),
            files_removed,
            "unlinked" if payload.permanent else "trashed",
            len(refused),
        )
        return DeleteModelsResponse(
            deleted=sorted(deleted),
            files_removed=files_removed,
            permanent=payload.permanent,
            refused=[DeleteRefusal(**item) for item in refused],
            undo_token=remember(KIND_MODELS, undo) if undo else None,
        )

    @router.post(
        "/model-files/delete/undo",
        summary="Undo a delete that went to the trash",
        description=(
            "Takes the files a `POST /model-files/delete` sent to this machine's "
            f"{TRASH_NAME.lower()} back to where they were, and puts the models "
            "back on the shelf under the ids, names and settings they had, so "
            "deleting the same ids again is the redo. The `token` is the one the "
            "delete answered with, and is spent here. A model whose file is no "
            "longer in the trash stays deleted and is reported, not raised. "
            "The macOS Trash cannot be read, so there every model is refused."
        ),
        tags=["model_shelf"],
        response_model=UndoDeleteModelsResponse,
        responses={
            404: {
                "description": "The token is unknown: spent, pushed out by later deletes, or from before a restart."
            }
        },
    )
    def undo_delete_model_files(
        request: Request, payload: UndoDeleteModelsRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        if not SHELF_IO_LOCK.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail="A move or an import is already running. Try again when it ends.",
            )
        try:
            undo = take(KIND_MODELS, payload.token)
            if undo is None:
                raise HTTPException(
                    status_code=404,
                    detail="There is nothing to undo: that delete was already undone, or PixlStash has restarted since.",
                )
            restored: list[int] = []
            partly: list[int] = []
            refused: list[dict] = []
            for model_id, entry in undo.items():
                back = 0
                reason = "not_in_trash"
                # Copies first, then previews, and previews only beside a copy
                # that came back: a refused model must not leave them orphaned.
                files = [item for item in entry["trashed"] if item[1]]
                previews = [item for item in entry["trashed"] if not item[1]]
                files_back = 0
                for path, stamp in files + previews:
                    if not stamp and files and not files_back:
                        break
                    try:
                        restore_from_trash(path, stamp)
                        back += 1
                        files_back += bool(stamp)
                    except FileExistsError:
                        # The first decisive reason stands.
                        if reason == "not_in_trash":
                            reason = "path_taken"
                        logger.warning(
                            "Not putting %s back from the trash: something is there again.",
                            path,
                        )
                    except NotInTrash as exc:
                        logger.warning("Model %s: %s", model_id, exc)
                    except OSError as exc:
                        if reason == "not_in_trash":
                            reason = "restore_failed"
                        logger.error(
                            "Could not put %s back from the trash: %s",
                            path,
                            exc,
                            exc_info=True,
                        )
                # A copy must come back. A model whose file was already gone
                # when it was deleted had only its row (and previews) to lose,
                # so that row coming back is it as it was.
                if not (files_back if files else back):
                    refused.append({"id": model_id, "reason": reason})
                    continue
                try:
                    _restore_model_rows(server.hub, entry["rows"])
                except sqlite3.IntegrityError as exc:
                    # ponytail: a scan registered the same bytes since the
                    # delete; its row stands and the next walk adds this copy.
                    logger.warning(
                        "Put model %s's files back but not its row: %s. The "
                        "shelf already holds those bytes under another row.",
                        model_id,
                        exc,
                    )
                    refused.append({"id": model_id, "reason": "already_on_shelf"})
                    continue
                restored.append(model_id)
                # The model's copies, not its previews directory.
                if files_back < len(files):
                    partly.append(model_id)
        finally:
            SHELF_IO_LOCK.release()
        logger.info(
            "Undid the delete of %d model(s), %d stayed deleted.",
            len(restored),
            len(refused),
        )
        return UndoDeleteModelsResponse(
            restored=sorted(restored),
            partly_restored=sorted(partly),
            refused=[DeleteRefusal(**item) for item in refused],
        )

    @router.post(
        "/model-files/merge",
        summary="Keep one copy of a model and remove the rest",
        description=(
            "For a model the shelf holds several copies of - the same bytes "
            "under one name or two - keeps the copy named in `keep` and removes "
            "every other copy that is on the disk. `permanent=false` (the "
            "default) moves them to this machine's "
            f"{TRASH_NAME.lower()}; `permanent=true` unlinks them. "
            "`dry_run=true` plans it and removes nothing, which is how a client "
            "shows the refusals and `comfyui_reads` before the owner agrees.\n\n"
            "**The shelf row survives, and so does every removed copy's row**, "
            "at `state = 'removed'`: the record of which files were the same "
            "model outlives the files, so a recipe naming the copy that went "
            "still resolves to this model on screen, and a run through "
            "PixlStash is substituted onto the copy that is left - verified "
            "against what that ComfyUI advertises, never assumed. The stored "
            "workflow is left byte-identical; nothing is rewritten at delete "
            "time. A graph opened in ComfyUI and queued there is the honest "
            "limit, which is what `comfyui_reads` warns about.\n\n"
            "The keeper is what the request names, so no body can empty a "
            "model, and it is refused unless the shelf has it as `present`. "
            "Only the copies being REMOVED must sit in a folder whose contents "
            "are yours, so keeping the one in the shared HuggingFace cache and "
            "removing a user-folder copy is a legitimate merge."
        ),
        tags=["model_shelf"],
        response_model=MergeCopiesResponse,
    )
    def merge_model_copies(request: Request, payload: MergeCopiesRequest = Body(...)):
        server.auth.ensure_secure_when_required(request)
        # One keeper per model, and two entries for one model is refused rather
        # than picked from: planning it twice would remove its copies and then
        # plan it again against rows that had just gone, and silently keeping the
        # first would make a destructive choice on a confused client's behalf and
        # report nothing.
        keep: dict[int, KeepModelCopy] = {}
        for item in payload.keep:
            if item.model_id in keep:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Model {item.model_id} is named twice with different "
                        "copies to keep. One keeper per model."
                    ),
                )
            keep[item.model_id] = item
        user = server.auth.get_user_for_request(request)
        comfyui_url = (getattr(user, "comfyui_url", None) or "").rstrip("/")
        # **Asked BEFORE the lock.** `fetch_object_info` is a blocking HTTP call
        # with a 15 s per-phase timeout, and inside the slot an unreachable
        # ComfyUI would 409 every move, import, add and delete for the length of
        # it - with "a move or an import is already running", which is not what
        # happened. The run pre-flight asks the same question without any lock.
        # The cost of hoisting it is one wasted GET when every model turns out to
        # be refused; the cost of not hoisting it is the whole shelf.
        advertised = _advertised_names(comfyui_url)

        # The *same* slot a move, an import, an add and the delete take.
        if not SHELF_IO_LOCK.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail=(
                    "A move or an import is already running. Removing copies "
                    "out from under it would leave rows naming files neither of "
                    "us put there."
                ),
            )
        try:
            plans, refused = _plan_merge(server.hub, list(keep.values()))
            # Matched before anything is removed, so a dry run and the real call
            # report the same warning about the same files.
            reads = _comfyui_reads(advertised, plans)
            merged: list[int] = []
            files_removed = 0
            if not payload.dry_run:
                for model_id, plan in plans.items():
                    done = 0
                    paths = [copy["path"] for copy in plan["remove"]]
                    try:
                        for path in paths:
                            _remove(path, permanent=payload.permanent)
                            done += 1
                            # **No `_remove_samples` here**, unlike the delete.
                            # That call is licensed by the model going with its
                            # previews: the directory is then an orphan no route
                            # lists, and one that refuses the owner's whole
                            # re-import of that run. Here the model SURVIVES, so
                            # a run's previews are still the previews of a model
                            # on the shelf - and the copy that carries them is
                            # usually the imported one, which is exactly the copy
                            # somebody merging toward a tidier folder is likely to
                            # remove. Destroying them would be a loss the gesture
                            # never asked for, and `permanent=true` would `rmtree`
                            # them. The cost is the re-import refusal the delete
                            # avoids, which is recoverable and visible; this is
                            # not.
                            _warn_about_samples(path)
                    except (TrashPermissionError, OSError) as exc:
                        reason = (
                            "partly_deleted"
                            if done
                            else (
                                "trash_unavailable"
                                if isinstance(exc, TrashPermissionError)
                                else "delete_failed"
                            )
                        )
                        logger.error(
                            "Could not remove %s (%s). Model %s keeps every copy "
                            "it still has; the %d of its %d redundant copies that "
                            "did go are recorded as removed.",
                            paths[done],
                            exc,
                            model_id,
                            done,
                            len(paths),
                            exc_info=not isinstance(exc, TrashPermissionError),
                        )
                        # The copies that went are recorded even though the model
                        # is refused. They are gone either way, and leaving them
                        # `present` would draw the owner a broken row for a file
                        # they successfully removed - and lose, for exactly those
                        # copies, the record the whole design rests on.
                        _mark_removed(server.hub, plan["remove"][:done])
                        refused.append({"id": model_id, "reason": reason})
                    else:
                        merged.append(model_id)
                        _mark_removed(server.hub, plan["remove"])
                    finally:
                        files_removed += done
        finally:
            SHELF_IO_LOCK.release()

        logger.info(
            "Merged the copies of %d model(s) (%d file(s) %s), %d refused; "
            "%d of the removed copies were advertised by ComfyUI.",
            len(merged),
            files_removed,
            "unlinked" if payload.permanent else "trashed",
            len(refused),
            len(reads),
        )
        return MergeCopiesResponse(
            merged=sorted(merged),
            files_removed=files_removed,
            permanent=payload.permanent,
            dry_run=payload.dry_run,
            comfyui_reads=[ComfyUIReadsCopy(**item) for item in reads],
            refused=[DeleteRefusal(**item) for item in refused],
        )

    def _removal_target(folder_id: int, path: str) -> tuple[dict, str, str]:
        """``(folder, subpath, absolute path)`` of a directory that may go.

        The folder move's refusals, plus the delete's: a locked folder, the
        registered root, a link or dot-name on the way, and a registered folder
        inside it, and a folder whose files the shelf does not unlink.
        """
        try:
            folder = model_folder_row(server.hub, folder_id, "model")
            if not deletes_unclaimed_files(folder["kind"], folder["path"]):
                raise MoveRefused(
                    "PixlStash does not delete files from that folder.",
                    status_code=409,
                )
            subpath, target = resolve_subfolder(folder["path"], path)
        except MoveRefused as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        if not subpath:
            raise HTTPException(
                status_code=400,
                detail=(
                    "That is the registered folder itself. Stop watching it from "
                    "Manage model folders instead."
                ),
            )
        if not os.path.isdir(target):
            raise HTTPException(
                status_code=404,
                detail=f"There is no folder {subpath!r} in that model folder.",
            )
        for row in server.hub.fetchall("SELECT id, path FROM model_folder"):
            if path_is_within(row["path"], target):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"{row['path']} is a registered model folder inside "
                        f"{subpath!r}. Stop watching it first."
                    ),
                )
        return folder, subpath, target

    def _read_folder(target: str, subpath: str) -> list[tuple[str, int, int, bool]]:
        try:
            return _folder_listing(target)
        except OSError as exc:
            logger.error(
                "Could not read every file in %s before removing it: %s", target, exc
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Could not read everything in {subpath!r} "
                    f"({exc.strerror or exc}), so nothing was removed."
                ),
            ) from exc

    @router.post(
        "/model-folders/{folder_id}/dirs/remove",
        summary="Remove a directory inside a model folder",
        description=(
            "Moves a directory inside a registered folder to this machine's "
            f"{TRASH_NAME.lower()} as one entry, or deletes it with "
            "`permanent=true`, then drops the shelf rows under it and the models "
            "left with no copy. `dry_run=true` reads only: every file under it "
            "(largest first, with `model_id` null for files the shelf does not "
            "list), its models, what `breaks` outside it (people, picture sets and "
            "workflows losing a model with no present copy elsewhere), the "
            "`pictures` made with those models and a `fingerprint`. The removal "
            "takes that fingerprint as `expect` and answers 409 when the "
            "directory changed since. Links inside are removed as links; what "
            "they point at is never touched. Refused for the registered folder "
            "itself (400), a locked folder or one PixlStash does not delete from, "
            "or a registered folder inside it (409)."
        ),
        tags=["model_shelf"],
        # Both answers are a 200, so the schema names both: the plan for
        # `dry_run`, the receipt otherwise.
        response_model=Union[RemoveFolderResponse, RemoveFolderPlanResponse],
    )
    def remove_model_folder_dir(
        folder_id: int, request: Request, payload: RemoveFolderRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        if payload.dry_run:
            folder, subpath, target = _removal_target(folder_id, payload.path)
            listing = _read_folder(target, subpath)
            rows = rows_under(server.hub.fetchall, folder_id, subpath)
            prefix = len(subpath_prefix(subpath))
            copies: dict[str, int] = {}
            present: list[dict] = []
            inside: dict[int, set[tuple[int, str]]] = {}
            for row in rows:
                # Every row under it, whatever its state, is what the removal
                # drops: a model whose only row here is `missing` leaves the
                # shelf too, so it is weighed for what it breaks.
                inside.setdefault(int(row["model_id"]), set()).add(
                    (folder_id, row["relpath"])
                )
                if row["state"] != STATE_PRESENT:
                    continue
                copies[row["relpath"][prefix:].replace(os.sep, "/")] = int(
                    row["model_id"]
                )
                present.append(
                    {
                        "folder_id": folder_id,
                        "relpath": row["relpath"],
                        "model_id": int(row["model_id"]),
                        "size": int(row["file_size"]),
                    }
                )
            consequences = folder_removal_consequences(server.hub, server.vault, inside)
            files = sorted(
                (
                    RemoveFolderFile(
                        relpath=relpath,
                        size=size,
                        model_id=copies.get(relpath),
                        link=link,
                    )
                    for relpath, size, _mtime, link in listing
                ),
                key=lambda entry: (-entry.size, entry.relpath),
            )
            return JSONResponse(
                status_code=200,
                content=RemoveFolderPlanResponse(
                    folder_id=folder_id,
                    path=subpath,
                    name=subpath.rsplit("/", 1)[-1],
                    file_count=len(listing),
                    bytes=sum(size for _relpath, size, _mtime, _link in listing),
                    files=files,
                    models=consequences["models"],
                    breaks=consequences["breaks"],
                    pictures=consequences["pictures"],
                    copies=present,
                    fingerprint=_fingerprint(listing, rows),
                ).model_dump(),
            )

        if not payload.expect:
            raise HTTPException(
                status_code=400,
                detail="Read the folder with dry_run first and send its fingerprint as expect.",
            )
        # The slot a move, an import, an add and a file delete take: a move
        # copying into this directory, or out of it, would race the removal.
        if not SHELF_IO_LOCK.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail=(
                    "A move or an import is already running. Removing a folder "
                    "out from under it would leave rows naming files neither of "
                    "us put there."
                ),
            )
        try:
            _folder, subpath, target = _removal_target(folder_id, payload.path)
            listing = _read_folder(target, subpath)
            rows = rows_under(server.hub.fetchall, folder_id, subpath)
            if _fingerprint(listing, rows) != payload.expect:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"{subpath!r} changed since it was read, so nothing was "
                        "removed. Look at it again."
                    ),
                )
            try:
                if payload.permanent:
                    # ``rmtree`` unlinks a link inside rather than descending
                    # into it, and ``resolve_subfolder`` has refused a link as
                    # the target itself.
                    shutil.rmtree(target)
                else:
                    # The directory whole: one trash entry, which restores whole.
                    send2trash(target)
            except TrashPermissionError as exc:
                logger.error("Could not move %s to the %s: %s", target, TRASH_NAME, exc)
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"This drive has no {TRASH_NAME} PixlStash can use, so "
                        "nothing was removed. Hold Shift to delete it permanently."
                    ),
                ) from exc
            except OSError as exc:
                logger.error(
                    "Removing %s (permanent=%s) failed: %s. Whatever went is "
                    "marked missing by the folder's next scan.",
                    target,
                    payload.permanent,
                    exc,
                    exc_info=True,
                )
                raise HTTPException(
                    status_code=500,
                    detail=f"Could not remove {subpath!r}: {exc.strerror or exc}",
                ) from exc
            # Re-read after the bytes went, so a row a scan added meanwhile goes
            # too rather than naming a file that is not there.
            emptied: dict[int, list[tuple[int, str]]] = {}
            for row in rows_under(server.hub.fetchall, folder_id, subpath):
                emptied.setdefault(int(row["model_id"]), []).append(
                    (folder_id, row["relpath"])
                )
            purged = purge_deleted_models(server.hub, emptied)
        finally:
            SHELF_IO_LOCK.release()

        logger.info(
            "Removed %s from model folder %s (%d file(s) %s, %d model(s) left the "
            "shelf).",
            subpath,
            folder_id,
            len(listing),
            "deleted" if payload.permanent else "trashed",
            len(purged),
        )
        return RemoveFolderResponse(
            folder_id=folder_id,
            path=subpath,
            files_removed=len(listing),
            removed_models=purged,
            permanent=payload.permanent,
        )

    return router
