import errno
import functools
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from collections import Counter
from copy import deepcopy

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from send2trash import TrashPermissionError, send2trash

from typing import Literal, Optional

from pixlstash.db_models import (
    Picture,
    User,
)
from pixlstash.hub import (
    workflow_cards,
    workflow_origin,
    workflow_thumbnails,
    workflow_versions,
)
from pixlstash.hub.workflow_card_reads import (
    find_workflow,
    manual_documents_holding,
    manual_workflow_running,
    run_filed_workflow_ids,
    workflow_of_variant,
)
from pixlstash.hub.workflow_group_writes import (
    create_manual_workflow,
    set_group_attributes,
    set_manual_api_document,
)
from pixlstash.hub.workflows import (
    forget_input_modes,
    input_modes_by_workflow,
    replace_parameter_pins,
)
from pixlstash.routes._helpers import (
    open_picture_for,
    picture_path_for,
    require_hub,
)
from pixlstash.utils.adapter_header import FILE_ADAPTER, FILE_UNKNOWN
from pixlstash.utils.comfyui_utilities import (
    collect_seed_inputs,
    extract_comfy_workflow_info,
    extract_generation_info,
    extract_recipe_extras,
    NotAWorkflowError,
    check_comfy_workflow,
    find_comfy_api_prompt,
    find_comfy_workflow,
    summarize_comfy_workflow,
)
from pixlstash.services.a1111_recipe import (
    A1111Recipe,
    readable_prompt,
    reduce_a1111,
)
from pixlstash.services.comfyui_recipe_service import (
    collect_node_classes,
    detect_lora_targets,
    detect_seed_targets,
    fetch_object_info,
    plan_lora_insertion,
    preflight_prompt,
    read_lora_chain,
    sanitize_prompt_graph,
    unchecked_preflight,
)
from pixlstash.services.comfyui_ui_graph import (
    NO_OBJECT_INFO,
    convert_ui_graph_to_api,
    is_ui_graph,
)
from pixlstash.services.model_shelf_service import (
    adapter_digest_index,
    fetch_character_names,
    fetch_locations,
    fetch_model_by_hash,
    lora_owners,
    shelf_uuid,
)
from pixlstash.services.picture_recipe_service import (
    describe_recipe,
    resolution_lock_in_session,
)
from pixlstash.services.workflow_inputs import (
    SELECTION,
    resolve_input_modes,
)
from pixlstash.services import (
    comfy_cloud,
    comfy_cloud_uploads,
    workflow_bindings,
    workflow_inbox,
    workflow_parameters,
)
from pixlstash.services.workflow_events import announce_changed_workflows
from pixlstash.services.workflow_declared_parameters import seed_declared_parameters
from pixlstash.services.workflow_inbox import workflow_user_dir
from pixlstash.services.trash_undo import snapshot_rows
from pixlstash.services.workflow_hash import (
    WorkflowGraphError,
    normalized_filename,
    topology_hash as api_topology_hash,
    ui_topology_hash,
)
from pixlstash.services.workflow_run_service import (
    take_out_empty_adapter_loaders,
    take_out_person_loras,
)
from pixlstash.services.workflow_io import (
    api_graph,
    detect_workflow_io,
    with_converted_graph,
)
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.path_utils import require_regular_file, resolve_path_within
from pixlstash.utils.trash_restore import NotInTrash, restore_from_trash
from pixlstash.services.model_mover import publish_no_clobber
from pixlstash.utils.service.filter_helpers import GENERATION_DATA_REFUSAL
from pixlstash.utils.watermark import request_requires_metadata_strip
from pixlstash.utils.workflow_ids import MANUAL_PREFIX

# ComfyUI workflow-execution orchestration and the output-import pipeline live in
# the service layer (backend refactor Phase 2 §4.5); the route handlers below
# stay thin and delegate to it. See pixlstash/services/comfyui_service.py.
from pixlstash.services.comfyui_service import (
    _comfyui_abort,
    PACK_OPENS_RUNS,
    PACK_OPENS_WORKFLOWS,
    PACK_SAVES_BACK,
    PIXLSTASH_CHECKPOINT_LOADER,
    comfyui_can_open_workflows,
    comfyui_pixlstash_scripts,
    comfyui_shelf_loader_current,
    OTHER_COMPUTER_DETAIL,
    library_ids_named,
    on_another_computer,
    probe_comfyui,
    require_this_computer,
    pixlstash_node_refusals,
    swap_pixlstash_savers,
)
from pixlstash.services import (
    comfyui_connections,
    comfyui_link_service,
    comfyui_pack_service,
    comfyui_templates,
    node_pack_install_service,
)
from pixlstash.services.model_downloads import download_source, trusted_live_link
from pixlstash.services.model_icons import IconRefused, store_icon
from pixlstash.services.workflow_library_service import read_library_ids

from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)

PLACEHOLDER_IMAGE = "{{image_path}}"
PLACEHOLDER_CAPTION = "{{caption}}"
DEFAULT_COMFYUI_URL = "http://127.0.0.1:8188/"


WORKFLOW_BUILTIN_DIR = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__), "..", "data", "comfyui-workflows", "built-in"
    )
)

# Built-ins a release renamed, old file name to new. A built-in is keyed by its
# file name, so a plain rename would file a second copy for each owner who has
# the old one; :func:`_migrate_builtin_names` moves the record instead.
BUILTIN_RENAMES: dict[str, str] = {
    "Flux2-Klein-t2i.json": "FLUX.2 Klein 9B T2I.json",
    "Flux2-Klein-Image-Edit.json": "FLUX.2 Klein 9B Edit.json",
    "Inpaint-Flux2-Klein-9B.json": "FLUX.2 Klein 9B Inpaint.json",
    "Sheet-Flux2-Klein-9B.json": "FLUX.2 Klein 9B Sheet.json",
    "Sheet-Flux2-Klein-9B-Reference.json": "FLUX.2 Klein 9B Sheet from Reference.json",
    "Inpaint-Qwen-Image-2.1.json": "Qwen-Image 2.1 Inpaint.json",
    "Inpaint-Qwen-Image-Edit-2511.json": "Qwen-Image-Edit 2511 Inpaint.json",
    "Sheet-Qwen-Image-2.1.json": "Qwen-Image 2.1 Sheet.json",
    "Sheet-Qwen-Image-2.1-Reference.json": "Qwen-Image 2.1 Sheet from Reference.json",
    "MiniMax-H3-Image-t2i.json": "MiniMax H3 Image T2I (PixlStash).json",
    "Inpaint-MiniMax-H3-Image.json": "MiniMax H3 Image Inpaint (PixlStash).json",
    "Sheet-MiniMax-H3-Image-Reference.json": (
        "MiniMax H3 Image Sheet from Reference (PixlStash).json"
    ),
}
# Built-ins a release took out. A live copy the owner did not edit is hidden;
# one they edited is left on the Workflows page.
BUILTIN_RETIRED: frozenset[str] = frozenset(
    {
        "MiniMax-H3-Image-Edit.json",
        # The NVFP4 text-encoder twins: every MiniMax H3 Image built-in now
        # loads the template's int8 encoder.
        "MiniMax-H3-Image-Edit-nvfp4-TE.json",
        "MiniMax-H3-Image-t2i-nvfp4-TE.json",
        "Inpaint-MiniMax-H3-Image-nvfp4-TE.json",
        "Sheet-MiniMax-H3-Image-nvfp4-TE.json",
        "Sheet-MiniMax-H3-Image-Reference-nvfp4-TE.json",
        # 30 steps on the MiniMax H3 video model: the MiniMax H3 Image
        # reference sheet draws the same sheet at 6.
        "Sheet-MiniMax-H3-Reference.json",
        # Upscale... on a picture, and the upscale a Run popup adds, do the
        # same at the factor and with the model chosen. Under both names it
        # shipped with.
        "Upscale-2x-RealESRGAN.json",
        "RealESRGAN Upscale 2x.json",
        # The T2I with a sheet's size and prompt: the sheet step sets both on
        # every run, and lists the T2I for MiniMax H3 Image. Under both names
        # it shipped with.
        "Sheet-MiniMax-H3-Image.json",
        "MiniMax H3 Image Sheet (PixlStash).json",
    }
)
# Prefix on a retired built-in's origin row once it has been handled, so the
# hide happens once and an owner who shows it again is not overruled.
_RETIRED_PREFIX = "retired-everywhere:"
# A row under this older prefix had its copy hidden only in the library open
# at start-up; it is retired once more, so every library hides it.
_RETIRED_IN_ONE_LIBRARY_PREFIX = "retired:"


def _workflow_dirs() -> list[tuple[str, str]]:
    return [
        ("user", workflow_user_dir()),
        ("built-in", WORKFLOW_BUILTIN_DIR),
    ]


def _resolve_workflow_path(name: str) -> tuple[str | None, str | None]:
    normalized = _normalize_workflow_name(name)
    if not normalized:
        return None, None
    for source, folder in _workflow_dirs():
        try:
            path = resolve_path_within(folder, normalized)
        except ValueError:
            return None, None
        if os.path.isfile(path):
            return path, source
    return None, None


def _normalize_workflow_name(name: str) -> str:
    safe = os.path.basename(name or "").strip()
    if not safe:
        return ""
    if not safe.lower().endswith(".json"):
        safe = f"{safe}.json"
    return safe


# The largest workflow document this process will parse.
#
# On the LOADER rather than on one caller, because all ten call sites read the
# same watched-folder files: the grid's per-card read, the workflow list, the
# menu, import, the inbox. A cap on one of them is a cap on one screen (#1483).
# Measured off the open handle so the size that is checked is the size that is
# read - a stat before the open races a rewrite.
MAX_WORKFLOW_FILE_BYTES = 32 * 1024 * 1024


class WorkflowFileTooLarge(ValueError):
    """*path* is past :data:`MAX_WORKFLOW_FILE_BYTES`, so it was not parsed.

    A ``ValueError`` because every caller already handles one from
    ``json.load`` and treats it the same way - the document did not read.
    """


class WorkflowChanged(Exception):
    """A workflow got a newer version than the one an edit of it was made on."""


def _load_workflow_json(path: str) -> dict:
    require_regular_file(path)
    with open(path, "r", encoding="utf-8") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size > MAX_WORKFLOW_FILE_BYTES:
            raise WorkflowFileTooLarge(
                f"{size} bytes, past the {MAX_WORKFLOW_FILE_BYTES} this reads"
            )
        return json.load(handle)


# The API graph ComfyUI converted an editor-format file into (#1530), kept
# BESIDE the file rather than over it: the file stays byte-identical to what
# ComfyUI holds, so it still re-opens there and still deduplicates against a
# second hand-over. Not ``.json``, so the folder listing never reads it as a workflow.
CONVERTED_SUFFIX = ".api"

# A stored file on its way to the trash: not ``.json``, so it no longer lists.
DELETING_SUFFIX = ".deleting"


def _editor_digest(workflow: dict) -> str:
    """Which version of an editor file a converted graph was made from."""
    return hashlib.sha256(
        workflow_bindings.canonical(workflow).encode("utf-8")
    ).hexdigest()


def converted_graph(path: str, workflow: dict) -> dict | None:
    """The API graph stored beside the editor file at *path*, or ``None``.

    ``None`` too when it will not read, or when it was converted from another
    version of the file: a file overwritten since is a different workflow, and
    running the old conversion would run the wrong graph.
    """
    sidecar = f"{path}{CONVERTED_SUFFIX}"
    if not os.path.isfile(sidecar):
        return None
    try:
        stored = _load_workflow_json(sidecar)
    except (OSError, ValueError, RecursionError) as exc:
        logger.warning(
            "Converted graph %s will not load, so %s runs as an editor file: %s",
            sidecar,
            path,
            exc,
        )
        return None
    if not isinstance(stored, dict):
        logger.warning("Converted graph %s is not a JSON object; ignored.", sidecar)
        return None
    if stored.get("converted_from") != _editor_digest(workflow):
        logger.info(
            "Converted graph %s was made from another version of %s; ignored "
            "until the file is converted again.",
            sidecar,
            path,
        )
        return None
    return api_graph(stored)


def runnable_document(path: str, workflow: dict) -> dict:
    """*workflow*, or the graph it was converted into if it is an editor file.

    What every reader that runs or parameterises a stored file goes through,
    so a converted editor file reads as the API graph it now has. PixlStash's
    own keys (bindings, output choice) are the file's and carry over.
    """
    if api_graph(workflow) is not None:
        return workflow
    return with_converted_graph(workflow, converted_graph(path, workflow))


def _converted_mtime_ns(path: str) -> int:
    """The converted graph's mtime beside *path*, 0 when there is none."""
    try:
        return os.stat(f"{path}{CONVERTED_SUFFIX}").st_mtime_ns
    except FileNotFoundError:
        return 0
    except OSError as exc:
        logger.warning("Could not stat the converted graph of %s: %s", path, exc)
        return 0


def _stem(name: str) -> str:
    """What a workflow called *name* (``flow.json``) is called: ``flow``."""
    return os.path.splitext(_normalize_workflow_name(name))[0] or "workflow"


def store_manual_workflow(
    hub,
    name: str,
    workflow: dict,
    origin: str,
    *,
    from_workflow_id: str | None = None,
    from_name: str | None = None,
    api_document: dict | None = None,
    record: tuple[str, str, int | None, str | None] | None = None,
) -> str:
    """Store *workflow* as a new manual workflow called *name*; return its id.

    What every way a workflow arrives goes through - an import, the watched
    inbox, a built-in, a duplicate, a fixed copy, a clone, a LoRA
    edit, an extract - so each stores the same kind of record. Always a new
    record, even for a copy of one already stored: refusing a copy is the
    import route's decision (``manual_workflow_running``), since a duplicate
    or a clone is a copy on purpose. No file is written.

    **The shape check and the placeholder migration are not skipped**: a
    workflow stored with placeholder tokens is one that will not run.

    Raises:
        NotAWorkflowError: *workflow* is not shaped like a ComfyUI workflow.
        RecursionError: The document nests too deeply to read.
        WorkflowFileTooLarge: It is past :data:`MAX_WORKFLOW_FILE_BYTES`.
    """
    check_comfy_workflow(workflow)
    workflow, _migrated = workflow_bindings.migrate_placeholders(workflow)
    _within_the_cap(workflow)
    if api_document is not None:
        _within_the_cap(api_document)
    return create_manual_workflow(
        hub,
        name,
        workflow,
        origin,
        from_workflow_id=from_workflow_id,
        from_name=from_name,
        api_document=api_document,
        record=record,
    )


def keep_template_thumbnail(
    hub, comfyui_url: Optional[str], template, workflow_id: str
) -> None:
    """Make *template*'s picture the new workflow's thumbnail, unpinned.

    Unpinned, so the workflow's own pictures replace it once there are any. A
    template with no picture, or one the icon store will not take (a GIF, one
    past its size cap), is stored without one: the workflow is what was asked
    for, and its card falls back to the empty cover.
    """
    try:
        content, _media_type = comfyui_templates.fetch_thumbnail(comfyui_url, template)
        digest = store_icon(hub.path, content)
        workflow_thumbnails.set_thumbnail(hub, workflow_id, digest, pinned=False)
    except (LookupError, IconRefused, OSError, sqlite3.Error) as exc:
        logger.info(
            "Template %s is stored as workflow %s without a thumbnail: %s",
            template.key,
            workflow_id,
            exc,
        )


def store_over_workflow(
    hub,
    workflow_id: str,
    workflow: dict,
    source: str,
    *,
    expected_version: int | None = None,
    original: dict | None = None,
    also=None,
) -> int:
    """Store *workflow* as the next version of the existing workflow *workflow_id*.

    The other half of :func:`store_manual_workflow`: the same checks, and no
    new record. Every overwrite is a version (``workflow_version``, *source*
    its ``source``), so what it replaced is kept and the workflow's graph is
    its newest. A manual workflow already has its document as version 1. An
    automatic one holds no document, so the first overwrite stores *original*,
    the graph read off its pictures, as version 1 beside the edit as version 2.
    Name, notes, defaults, pins and pictures stay where they are.

    *expected_version* is the version the edit was made on, checked inside the
    write transaction: a version made in between (another tab's
    overwrite) is not buried under an edit of the older graph. A manual
    workflow is not written without it; for an automatic one ``None`` says
    the edit was made on its pictures' graph, before any version.

    *also* is called with the connection and the version's number once the
    version is written, inside the same transaction: what a save changes
    beside the graph (default rows, the changes that waited) lands with the
    version or not at all.

    Returns:
        The number of the version written.

    Raises:
        WorkflowChanged: The workflow is not at *expected_version*.
        NotAWorkflowError: *workflow* is not shaped like a ComfyUI workflow.
        RecursionError: The document nests too deeply to read.
        WorkflowFileTooLarge: It, or *original*, is past
            :data:`MAX_WORKFLOW_FILE_BYTES`.
        LookupError: No manual workflow *workflow_id*, or an automatic one's
            first overwrite came without *original*.
    """
    check_comfy_workflow(workflow)
    workflow, _migrated = workflow_bindings.migrate_placeholders(workflow)
    _within_the_cap(workflow)
    if original is not None:
        _within_the_cap(original)
    manual = workflow_id.startswith(MANUAL_PREFIX)
    with hub.transaction() as conn:
        current = conn.execute(
            "SELECT MAX(version) FROM workflow_version WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()[0]
        if manual and current is None:
            # Made by a build before versions: its document is version 1.
            current = 1
        # A manual `None` is refused too: an unguarded write is the one that
        # could bury a version made since.
        if current != expected_version:
            raise WorkflowChanged(
                f"{workflow_id} is at version {current}, and the edit was "
                f"made on version {expected_version}"
            )
        version = workflow_versions.append_version(
            conn,
            workflow_id,
            workflow,
            source=source,
            first=None if manual else original,
        )
        if also is not None:
            also(conn, version)
        return version


def _within_the_cap(document: dict) -> None:
    """Refuse a document past :data:`MAX_WORKFLOW_FILE_BYTES` serialised.

    The file loader's cap, held for a stored row too: a hub row is read on the
    grid and every run as a file was.

    Raises:
        WorkflowFileTooLarge: It is.
    """
    size = len(json.dumps(document))
    if size > MAX_WORKFLOW_FILE_BYTES:
        raise WorkflowFileTooLarge(
            f"{size} bytes, past the {MAX_WORKFLOW_FILE_BYTES} a workflow may be"
        )


def store_inbox_workflow(hub, name: str, workflow: dict) -> dict:
    """Store one inbox file as a manual workflow, once per content.

    **The caller holds ``workflow_inbox.INBOX_LOCK``** (the reconcile does).
    Deduplicated on ``workflow_origin`` alone: a content the inbox, a
    built-in or an earlier pull already stored as a live workflow is matched,
    so a restart,
    which reads every inbox file again, re-imports nothing. A new one is
    recorded under the ``inbox`` origin keyed by its content hash; deleting
    the workflow removes that row, so restoring the file from the trash
    imports it again.
    """
    digest = workflow_inbox.content_hash(workflow)
    stored = workflow_origin.stored_as(hub, digest)
    if stored is not None:
        return {"name": _stem(name), "matched": True, "workflow_id": stored}
    workflow_id = store_manual_workflow(
        hub,
        _stem(name),
        workflow,
        "inbox",
        record=(workflow_origin.INBOX_ORIGIN, digest, None, digest),
    )
    return {"name": _stem(name), "matched": False, "workflow_id": workflow_id}


def _trash_stored_workflow(path: str, name: str, sweep: bool = True) -> list[str]:
    """Move a stored workflow to the system trash by way of the inbox.

    Returns what :func:`workflow_inbox.trash_workflow` trashed, or the file
    itself when it is not a readable workflow.

    The trash copy comes first and the stored file goes only once it is there,
    so a failed trash never loses the workflow. The file is first renamed out
    of the listing: a file Windows will not let go of fails that rename before
    any copy is made, and once the trash is done the workflow is deleted even
    if the renamed file cannot be removed (#1989).
    """
    try:
        workflow = _load_workflow_json(path)
        if not isinstance(workflow, dict):
            raise ValueError("not a JSON object")
    except (ValueError, RecursionError) as exc:
        # Nothing to write back that the inbox could import; the file itself
        # is what goes to the trash.
        logger.warning(
            "Workflow %s is not a readable workflow, trashing the file as it is: %s",
            name,
            exc,
        )
        send2trash(path)
        return [path]
    # The file's own spelling, so a put-back never renames it; a unique name,
    # so it never lands over an earlier leftover.
    # ponytail: a crash before the put-back leaves the only copy as the
    # leftover, which nothing lists; recover it by hand from the log.
    disk = os.path.join(os.path.dirname(path), _on_disk_name(path))
    aside = f"{disk}.{uuid.uuid4().hex[:8]}{DELETING_SUFFIX}"
    os.replace(disk, aside)
    try:
        trashed = workflow_inbox.trash_workflow(
            workflow_inbox.workflow_inbox_dir(), name, workflow, sweep=sweep
        )
    except Exception as exc:
        try:
            os.replace(aside, disk)
        except OSError as put_back:
            logger.error(
                "Workflow %s was not trashed (%s) and could not be put back "
                "from %s to %s: %s",
                name,
                exc,
                aside,
                disk,
                put_back,
            )
        raise
    try:
        os.remove(aside)
    except OSError as exc:
        logger.warning(
            "Workflow %s is in the trash but its file %s could not be removed: %s",
            name,
            aside,
            exc,
        )
    return trashed


def user_workflow_exists(workflow_name: str) -> bool:
    """Whether the user folder still holds a workflow file called *workflow_name*."""
    try:
        path = resolve_path_within(
            workflow_user_dir(), _normalize_workflow_name(workflow_name)
        )
    except ValueError:
        logger.warning("Workflow file %r is not inside the user folder.", workflow_name)
        return False
    return os.path.isfile(path)


# The rows keyed by a workflow FILE's name that deleting the file forgets.
FILE_KEYED_TABLES = (
    "workflow_picture_input",
    "workflow_parameter_pins",
    "workflow_file",
)


def trash_user_workflow(
    hub, workflow_name: str, *, sweep: bool = True, undo: dict | None = None
) -> str:
    """Send one stored workflow to the trash and forget its rows.

    Shared with ``DELETE /workflows/{key}``, so the card route and the file
    route delete a workflow the same way: through the inbox, with the
    migration backup, the input modes, the pins and the place on its card
    each forgotten on its own. Only the **user** folder resolves here, so a
    built-in is a 404 rather than a deletion nobody can undo.

    Args:
        hub: The hub, or ``None``. The file goes either way; the rows it
            leaves behind are forgotten only if there is somewhere to forget
            them. Takes the hub rather than the whole server so it needs no
            server to test.
        workflow_name: The stored file to delete.
        sweep: Also trash every inbox file holding the same workflow.
        undo: Filled, when given, with what an undo puts back: ``file`` (the
            path it was at), ``trashed`` (what went to the trash, the copy of
            it first) and ``rows`` (its file-keyed rows, by table).

    Returns:
        The normalized name that was deleted.
    """
    normalized = _normalize_workflow_name(workflow_name)
    if not normalized:
        raise HTTPException(status_code=400, detail="workflow_name is required")
    workflow_dir = workflow_user_dir()
    try:
        path = resolve_path_within(workflow_dir, normalized)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid workflow name")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Workflow not found in user")
    stored_name = _on_disk_name(path)
    if undo is not None and hub is not None:
        with hub.transaction() as conn:
            undo["rows"] = {
                table: snapshot_rows(conn, table, "workflow_name", stored_name)
                for table in FILE_KEYED_TABLES
            }
        undo["file"] = os.path.join(os.path.dirname(path), stored_name)
    try:
        with workflow_inbox.INBOX_LOCK:
            trashed = _trash_stored_workflow(path, normalized, sweep)
            if undo is not None:
                undo["trashed"] = trashed
    except (TrashPermissionError, OSError, RecursionError, ValueError) as exc:
        logger.warning("Failed to delete workflow %s: %s", normalized, exc)
        raise HTTPException(status_code=500, detail="Failed to delete workflow")
    # The placeholder migration's backup and the converted graph go with the
    # workflow they were made from.
    for what, extra in (
        ("migration backup", f"{path}{workflow_bindings.BACKUP_SUFFIX}"),
        ("converted graph", f"{path}{CONVERTED_SUFFIX}"),
    ):
        if not os.path.exists(extra):
            continue
        try:
            os.remove(extra)
        except OSError as exc:
            logger.warning(
                "Deleted workflow %s but not its %s %s: %s",
                normalized,
                what,
                extra,
                exc,
            )
    if hub is not None:
        # The file is already gone, so its rows describe nothing; they would
        # only come back into force if a file of the same name is imported
        # later. Each is updated on its own, so one failing keeps the others.
        for what, forget in (
            ("picture-input modes", lambda: forget_input_modes(hub, stored_name)),
            (
                "parameter pins",
                lambda: replace_parameter_pins(hub, stored_name, None),
            ),
            (
                "place on its workflow card",
                lambda: workflow_cards.forget_file(hub, stored_name),
            ),
        ):
            try:
                forget()
            except Exception as exc:
                logger.warning(
                    "Deleted workflow %s but could not update its %s: %s",
                    normalized,
                    what,
                    exc,
                )
    return normalized


def put_back_trashed_workflow(file: str | None, trashed: list[str]) -> list[str]:
    """Take a deleted workflow's files back out of the trash, for its undo.

    Call holding :data:`workflow_inbox.INBOX_LOCK`, and restore the rows before
    releasing it, or the inbox could import a put-back file as a new workflow.

    Args:
        file: Where the workflow's file was in the user folder, or ``None`` for
            a workflow that was only a stored document. Its copy is the first
            of *trashed* and goes back there; nothing else can bring it back,
            so this raises before anything moves when it cannot.
        trashed: What the delete sent to the trash, its own copy first. For a
            stored document that copy is only a copy - the rows are the
            workflow - so it is taken out and removed when it can be found.
            The rest were inbox files holding the same workflow and go back to
            the inbox.

    Returns:
        The paths now back on disk, so a caller that cannot finish can send
        them to the trash again.

    Raises:
        NotInTrash, FileExistsError, OSError: *file*'s copy could not be put
            back; nothing was moved.
    """
    first, rest = trashed[0], trashed[1:]
    back = []
    if file is not None:
        if os.path.lexists(file):
            raise FileExistsError(errno.EEXIST, "Something is already there", file)
        restore_from_trash(first)
        if first != file:
            try:
                publish_no_clobber(first, file)
            except OSError:
                send2trash(first)
                raise
        back.append(file)
    else:
        try:
            restore_from_trash(first)
            os.remove(first)
        except (NotInTrash, OSError) as exc:
            logger.info("Left the trash copy %s of a restored workflow: %s", first, exc)
    for path in rest:
        try:
            restore_from_trash(path)
            back.append(path)
        except (NotInTrash, OSError) as exc:
            logger.warning(
                "Restored a workflow but not its inbox file %s: %s", path, exc
            )
    return back


def trash_again(paths: list[str]) -> None:
    """Send what :func:`put_back_trashed_workflow` put back to the trash again."""
    for path in paths:
        try:
            send2trash(path)
        except (OSError, TrashPermissionError) as exc:
            logger.error(
                "Could not send %s back to the trash after a failed restore; it "
                "may be imported as a new workflow: %s",
                path,
                exc,
            )


def _builtin_path(name: str) -> str | None:
    """The built-in workflow file called *name*, or ``None``. Never a user file."""
    normalized = _normalize_workflow_name(name)
    for source, folder in _workflow_dirs():
        if source != "built-in" or not normalized:
            continue
        try:
            path = resolve_path_within(folder, normalized)
        except ValueError:
            return None
        if os.path.isfile(path):
            return path
    return None


def store_builtin_workflow(hub, name: str, path: str) -> str:
    """Store the built-in file at *path* as a manual workflow; return its id.

    The file as stored, not its runnable reading: the conversion rides along
    as the row's API document. Its origin row is written in the same
    transaction, with the content hash, so the inbox dedupes against it too.
    Callers hold ``workflow_inbox.INBOX_LOCK``.

    Raises:
        NotAWorkflowError: The file is not shaped like a ComfyUI workflow.
        RecursionError: The document nests too deeply to read.
        ValueError: It will not read as JSON, or is past the size cap.
    """
    stored = _load_workflow_json(path)
    workflow_id = store_manual_workflow(
        hub,
        _stem(name),
        stored,
        "builtin",
        api_document=converted_graph(path, stored),
        record=(
            workflow_origin.BUILTIN_ORIGIN,
            name,
            None,
            workflow_inbox.content_hash(stored),
        ),
    )
    _keep_builtin_thumbnail(hub, path, workflow_id)
    # The Run-form rows the file declares (`pixlstash_parameters`). The
    # workflow is stored by now, so a bad declaration costs only its rows.
    try:
        seed_declared_parameters(hub, workflow_id, stored)
    except ValueError as exc:
        logger.warning(
            "Built-in workflow %s (%s) is listed without its Run-form rows: %s",
            name,
            path,
            exc,
        )
    return workflow_id


def _keep_builtin_thumbnail(hub, path: str, workflow_id: str) -> None:
    """Make the ``.webp`` shipped beside built-in *path* its thumbnail, unpinned.

    Unpinned, like a template's picture, so the workflow's own pictures take
    over once there are any. A built-in shipped without one keeps the empty
    cover.
    """
    picture = os.path.splitext(path)[0] + ".webp"
    if not os.path.isfile(picture):
        return
    try:
        with open(picture, "rb") as handle:
            digest = store_icon(hub.path, handle.read())
        workflow_thumbnails.set_thumbnail(hub, workflow_id, digest, pinned=False)
    except (IconRefused, OSError, sqlite3.Error) as exc:
        logger.warning(
            "Built-in workflow %s is listed without its thumbnail %s: %s",
            workflow_id,
            picture,
            exc,
        )


def refresh_builtin_workflow(hub, name: str, path: str) -> Optional[int]:
    """Store the shipped built-in at *path* over its stored copy, if untouched.

    The origin row's hash is the file as last filed. One a release changed is
    stored as the workflow's next version (``release``), so the graph it
    replaces stays restorable and name, defaults, pins, recipes and pictures
    stay where they are, **only when the current version is still the one
    filed**. A copy the owner saved over is theirs: it is left alone and
    logged at every start until they take the new file (remove the workflow
    and add the built-in back) or go back to the version filed. A copy that
    already holds the new file just records it. Callers hold
    ``workflow_inbox.INBOX_LOCK``.

    The hash leaves out PixlStash's own top-level keys
    (``workflow_bindings.canonical``), so a release that changes only those
    (a face detailer's ``pixlstash_workflow_type``) is found by comparing
    them with the copy's. It is stored only while the copy's keys are still
    those of the version start-up last wrote (:func:`_keys_start_up_wrote`):
    an owner's save may change those keys and keep the hash, and going back
    to that version makes the copy untouched again.

    Returns:
        The version written, or ``None`` when none was.

    Raises:
        NotAWorkflowError: The file is not shaped like a ComfyUI workflow.
        RecursionError: The document nests too deeply to read.
        ValueError: It will not read as JSON, or is past the size cap.
    """
    stored = workflow_origin.stored_with_hash(hub, workflow_origin.BUILTIN_ORIGIN, name)
    if stored is None:
        return None  # removed by the owner
    workflow_id, filed = stored
    # The version before anything else is read: a save after this read fails
    # the store's check, so nothing read below can be out of date.
    version = workflow_versions.current_version(hub, workflow_id)
    shipped = _load_workflow_json(path)
    shipped_hash = workflow_inbox.content_hash(shipped)
    if shipped_hash == filed:
        keys = _stored_own_keys(hub, workflow_id)
        written = _keys_start_up_wrote(hub, workflow_id)
        if keys == _own_keys(shipped) or written is None or keys != written:
            return None

    def record(conn, _version=None):
        workflow_origin.upsert(
            conn,
            workflow_origin.BUILTIN_ORIGIN,
            name,
            workflow_id,
            None,
            shipped_hash,
        )

    current = workflow_versions.current_content_hash(hub, workflow_id)
    if current == shipped_hash and shipped_hash != filed:
        with hub.transaction() as conn:
            record(conn)
        return None
    if filed is None or current != filed:
        logger.info(
            "Built-in workflow %s changed in this release, but its copy %s was "
            "edited since it was filed, so it keeps the owner's graph.",
            name,
            workflow_id,
        )
        return None
    try:
        written = store_over_workflow(
            hub,
            workflow_id,
            shipped,
            workflow_versions.FROM_RELEASE,
            expected_version=version,
            also=record,
        )
    except WorkflowChanged as exc:
        logger.info("Built-in workflow %s is not updated: %s", name, exc)
        return None
    logger.info(
        "Updated built-in workflow %s (%s) to the graph this release ships, "
        "as version %d.",
        name,
        workflow_id,
        written,
    )
    return written


def _own_keys(document: dict) -> dict:
    """*document*'s top-level ``pixlstash_`` keys, as a store keeps them:
    after ``migrate_placeholders``, which may add its bindings."""
    migrated, _changed = workflow_bindings.migrate_placeholders(document)
    return {k: v for k, v in migrated.items() if str(k).startswith("pixlstash_")}


def _stored_own_keys(hub, workflow_id: str) -> Optional[dict]:
    """:func:`_own_keys` of *workflow_id*'s current document; ``None`` for no
    document, or one that is not a JSON object.

    Raises:
        ValueError: It will not read as JSON.
    """
    return _keys_of_row(
        hub.fetchone(
            "SELECT document FROM workflow_document WHERE workflow_id = ?",
            (workflow_id,),
        )
    )


def _keys_start_up_wrote(hub, workflow_id: str) -> Optional[dict]:
    """:func:`_own_keys` of the newest version start-up wrote (the built-in
    as filed, or a release stored over it); ``None`` for none, as for a
    workflow an older build made, which has no versions: left alone.

    Raises:
        ValueError: It will not read as JSON.
    """
    return _keys_of_row(
        hub.fetchone(
            "SELECT document FROM workflow_version WHERE workflow_id = ? "
            "AND source IN (?, ?) ORDER BY version DESC LIMIT 1",
            (workflow_id, "builtin", workflow_versions.FROM_RELEASE),
        )
    )


def _keys_of_row(row) -> Optional[dict]:
    """:func:`_own_keys` of a row's ``document``; ``None`` for no row, or a
    document that is not a JSON object.

    Raises:
        ValueError: It will not read as JSON.
    """
    document = json.loads(row[0]) if row is not None else None
    return _own_keys(document) if isinstance(document, dict) else None


def _rename_builtin(hub, old: str, new: str) -> None:
    """Move *old*'s origin row to *new*, and a live copy's name with it.

    The copy's name changes only while it still says the old file's stem; a
    name the owner chose stays. Callers hold ``workflow_inbox.INBOX_LOCK``.
    """
    if not workflow_origin.ever_stored(hub, workflow_origin.BUILTIN_ORIGIN, old):
        return
    if workflow_origin.ever_stored(hub, workflow_origin.BUILTIN_ORIGIN, new):
        logger.warning(
            "Built-in workflow %s was renamed to %s, but %s already has a record, "
            "so the old record is left as it is.",
            old,
            new,
            new,
        )
        return
    stored = workflow_origin.stored_with_hash(hub, workflow_origin.BUILTIN_ORIGIN, old)
    if stored is not None:
        workflow_id, _filed = stored
        row = hub.fetchone(
            "SELECT name FROM workflow_group_attr WHERE workflow_id = ?",
            (workflow_id,),
        )
        if row is not None and row["name"] == _stem(old):
            set_group_attributes(hub, workflow_id, name=_stem(new))
            logger.info(
                "Renamed built-in workflow %s (%s) to %s.",
                old,
                workflow_id,
                _stem(new),
            )
    with hub.transaction() as conn:
        workflow_origin.move(conn, workflow_origin.BUILTIN_ORIGIN, old, new)
    logger.info("Built-in workflow record %s is now %s.", old, new)


def _retire_builtin(hub, key: str, name: str) -> None:
    """Hide retired built-in *name*'s live copy, filed under *key*, unless the
    owner edited it.

    The hide is the machine-wide one: the release retires the built-in for
    every library on the hub, and a library where the owner shows it again
    keeps its own answer. The origin row is re-keyed afterwards so this runs
    once. Callers hold ``workflow_inbox.INBOX_LOCK``.
    """
    stored = workflow_origin.stored_with_hash(hub, workflow_origin.BUILTIN_ORIGIN, key)
    if stored is None:
        return  # never listed, or already removed by the owner
    workflow_id, filed = stored
    current = workflow_versions.current_content_hash(hub, workflow_id)
    if filed is not None and current == filed:
        set_group_attributes(hub, workflow_id, hidden=True)
        logger.info(
            "Hid built-in workflow %s (%s): PixlStash no longer ships it.",
            name,
            workflow_id,
        )
    else:
        logger.info(
            "Built-in workflow %s (%s) was retired, but its copy was edited since "
            "it was filed, so it is left on the Workflows page.",
            name,
            workflow_id,
        )
    with hub.transaction() as conn:
        workflow_origin.move(
            conn,
            workflow_origin.BUILTIN_ORIGIN,
            key,
            f"{_RETIRED_PREFIX}{name}",
        )


def _migrate_builtin_names(hub) -> None:
    """Carry the records of built-ins a release renamed or retired over.

    Without this, a renamed built-in is filed a second time under its new name
    and a retired one that was never removed is left on the page. Idempotent:
    a renamed row is found under its new name, and a retired one is re-keyed.
    Callers hold ``workflow_inbox.INBOX_LOCK``.
    """
    # Each is guarded on its own, as the store and the refresh are: a hub write
    # that fails must not end the start-up pass for every built-in after it.
    # Both are idempotent, so the next start tries again.
    for old, new in BUILTIN_RENAMES.items():
        try:
            _rename_builtin(hub, old, new)
        except sqlite3.Error as exc:
            logger.warning(
                "Built-in workflow %s could not be renamed to %s; the next "
                "start tries again: %s",
                old,
                new,
                exc,
            )
    for name in sorted(BUILTIN_RETIRED):
        try:
            _retire_builtin(hub, name, name)
            _retire_builtin(hub, f"{_RETIRED_IN_ONE_LIBRARY_PREFIX}{name}", name)
        except sqlite3.Error as exc:
            logger.warning(
                "Built-in workflow %s could not be retired; the next start "
                "tries again: %s",
                name,
                exc,
            )


def list_builtin_workflows(hub) -> list[str]:
    """Put every built-in never listed before on the Workflows page; return the ids.

    A built-in is the owner's by default until they remove or hide it. One
    with any ``builtin`` origin row was listed already: it is live, hidden, or
    removed (deleting keeps the row, dismissed, as the record that the owner
    took it off), and none of those is filed again. So this lists what a
    release adds, once, and brings a live one a release changed up to date
    (:func:`refresh_builtin_workflow`). Records of built-ins a release renamed
    or retired are carried over first (:func:`_migrate_builtin_names`). A file
    that will not store is logged and skipped.
    """
    filed = []
    with workflow_inbox.INBOX_LOCK:
        _migrate_builtin_names(hub)
        if not os.path.isdir(WORKFLOW_BUILTIN_DIR):
            return []
        for entry in sorted(os.listdir(WORKFLOW_BUILTIN_DIR)):
            path = _builtin_path(entry) if entry.lower().endswith(".json") else None
            if path is None:
                continue
            if workflow_origin.ever_stored(hub, workflow_origin.BUILTIN_ORIGIN, entry):
                try:
                    refresh_builtin_workflow(hub, entry, path)
                except (
                    NotAWorkflowError,
                    RecursionError,
                    ValueError,
                    OSError,
                    sqlite3.Error,
                ) as exc:
                    logger.warning(
                        "Built-in workflow %s will not read, so its stored "
                        "copy is not updated: %s",
                        entry,
                        exc,
                    )
                continue
            try:
                filed.append(store_builtin_workflow(hub, entry, path))
            except (
                NotAWorkflowError,
                RecursionError,
                ValueError,
                OSError,
                sqlite3.Error,
            ) as exc:
                logger.warning(
                    "Built-in workflow %s cannot be a manual workflow, so it "
                    "is not listed on the Workflows page: %s",
                    entry,
                    exc,
                )
    if filed:
        logger.info("Listed %d built-in workflow(s) on the Workflows page.", len(filed))
    return filed


# ponytail: one request submits its runs one after another, uploads included;
# a queue of its own (and a higher cap) if large batches become routine.
MAX_RUNS_PER_REQUEST = 200
# Templates one Add stores at once: a selection, not the catalogue.
MAX_TEMPLATES_PER_ADD = 50

# What a LoRA slot may be given: an adapter, or a file the header reader could
# not place, which on this shelf is usually an adapter in a format it has not
# been taught. Everything else it holds is refused by name (#1310).
LOADABLE_ADAPTER_FILE_KINDS = frozenset({FILE_ADAPTER, FILE_UNKNOWN})


def slot_digests(slots: list[dict], shelf_index) -> dict:
    """``{(node_id, field): sha256 or None}``: which shelf LoRA each slot loads.

    A digest slot names its LoRA exactly, and counts when the shelf holds
    that digest. A filename slot is matched on its case-folded basename,
    and a name two shelf LoRAs share names neither - the rule
    ``resolveRecipeLoras`` and ``_resolve_against_shelf`` already apply.
    """
    by_name, digests = shelf_index or ({}, set())
    answer: dict[tuple[str, str], str | None] = {}
    for slot in slots:
        value = str(slot.get("value") or "")
        if slot.get("by") == "digest":
            digest = value.strip().lower()
            found = digest if digest in digests else None
        else:
            matched = by_name.get(normalized_filename(value.strip()), set())
            found = next(iter(matched)) if len(matched) == 1 else None
        answer[(str(slot.get("node_id")), str(slot.get("field")))] = found
    return answer


def people_loras_in(hub, vault, graph: dict) -> list[dict]:
    """Every LoRA slot of an API *graph* holding a LoRA attached to a person.

    Rule 4 of #1846's one question, for a graph that is being stored or
    exported: ``[{node_id, class_type, field, sha256, character_ids, lora,
    people}]``,
    ``lora`` and ``people`` being names for the sentence that says a LoRA was
    left out (the shelf's name for it, else its file's). A digest row names
    its LoRA whether or not the shelf still lists it: an attachment outlives
    a shelf row.
    """
    owners = lora_owners(vault)
    if not owners:
        return []
    targets = detect_lora_targets(graph)
    digests = slot_digests(targets, adapter_digest_index(hub))
    # (digest, the file the slot names when it names one)
    held: dict[tuple[str, str], tuple[str, str]] = {}
    for target in targets:
        slot = (str(target["node_id"]), str(target["field"]))
        value = str(target.get("value") or "")
        by_digest = target.get("by") == "digest"
        digest = digests.get(slot) or (value.strip().lower() if by_digest else None)
        if digest in owners:
            held[slot] = (digest, "" if by_digest else value)
    if not held:
        return []
    wanted = sorted({digest for digest, _ in held.values()})
    shelf = {
        str(row["sha256"]).lower(): row
        for row in hub.fetchall(
            "SELECT sha256, filename, display_name FROM model WHERE "
            f"lower(sha256) IN ({','.join('?' * len(wanted))})",
            tuple(wanted),
        )
    }
    names = fetch_character_names(vault)
    found = []
    for (node_id, slot_field), (digest, named) in sorted(held.items()):
        row = shelf.get(digest)
        file = (row["filename"] if row else None) or named
        found.append(
            {
                "node_id": node_id,
                "class_type": (graph.get(node_id) or {}).get("class_type"),
                "field": slot_field,
                "sha256": digest,
                "character_ids": sorted(owners[digest]),
                "lora": (row["display_name"] if row else None)
                or os.path.splitext(os.path.basename(file))[0]
                or digest[:12],
                "people": [
                    names[cid] for cid in sorted(owners[digest]) if names.get(cid)
                ],
            }
        )
    return found


def without_peoples_picks(
    editor: dict, people: set[str], *, filenames: set[str] | None = None
) -> dict:
    """An editor document with no person's LoRA named in it by digest.

    *people* is every digest attached to a person. An editor document names
    its widgets by position, so this goes by value: a digest is blanked
    wherever the document holds it (a row of a loader, a note quoting it), and
    the entry a PixlStash loader records beside a pick
    (``properties.pixlstash_models``: the digest with its file and display
    name) goes whole. Nodes the graph does not run (bypassed, muted) are in
    the document like any other, so they are covered. A copy; *editor* is not
    changed. A person's LoRA named by FILE has no empty value: that is the
    caller's to refuse. When *filenames* is supplied, widgets naming one
    of those case-folded basenames refuse the export, including bypassed nodes.
    """
    if not people:
        return editor

    def clean(value, key=None):
        if key == "widgets_values" and filenames:
            widgets = value.values() if isinstance(value, dict) else value
            if isinstance(widgets, (list, tuple)) or isinstance(value, dict):
                if any(
                    isinstance(widget, str)
                    and normalized_filename(widget.strip()) in filenames
                    for widget in widgets
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="The editor names a person's LoRA by file name; "
                        "remove it before exporting the workflow.",
                    )
        if isinstance(value, str):
            return "" if value.strip().lower() in people else value
        if isinstance(value, list):
            if key == "pixlstash_models":
                value = [
                    entry
                    for entry in value
                    if not (
                        isinstance(entry, dict)
                        and str(entry.get("sha256") or "").strip().lower() in people
                    )
                ]
            return [clean(item) for item in value]
        if isinstance(value, dict):
            return {name: clean(item, name) for name, item in value.items()}
        return value

    return clean(editor)


def _shelf_adapter(hub, sha256) -> dict:
    """The shelf model *sha256* names, as the names a LoRA slot can be given.

    Both names are collected because the two sides count from different roots:
    ComfyUI lists a file relative to its own ``loras`` folder and the shelf
    knows it relative to the folder PixlStash scanned, so the copy's ``relpath``
    is the one that matches an install sharing that tree and ``filename`` the
    one that matches anything else.

    What may be loaded is an **allow-list**: an adapter, or a file the shelf has
    not classified yet, which is first-class there and is usually an adapter the
    header reader could not place. Everything else the shelf holds - a
    checkpoint, a VAE, a text encoder, one of PixlStash's own engines - is
    refused by name, because writing any of them into ``lora_name`` produces a
    run that fails somewhere further in.

    Raises:
        HTTPException: 400 when *sha256* is not a string or names something no
            LoRA loader can load, 404 when the shelf does not have it, 503 when
            no hub is attached to ask.
    """
    if not isinstance(sha256, str) or not sha256.strip():
        raise HTTPException(
            status_code=400, detail="adapter_sha256 must be a model's SHA-256"
        )
    if hub is None:
        # Not a 404: the model may be perfectly well on the shelf, and saying it
        # is not would send the owner looking for a file that is right there.
        raise HTTPException(
            status_code=503,
            detail="No hub is attached, so PixlStash cannot look up that LoRA.",
        )
    digest = sha256.strip().lower()
    row = fetch_model_by_hash(hub, digest)
    if row is None:
        raise HTTPException(
            status_code=404, detail="That LoRA is not on this PixlStash's shelf."
        )
    if row["file_kind"] not in LOADABLE_ADAPTER_FILE_KINDS:
        logger.warning(
            "Refused a %s (model %s) for a LoRA slot", row["file_kind"], row["id"]
        )
        raise HTTPException(
            status_code=400,
            detail=(
                f"That hash is a {row['file_kind']}, which no LoRA loader can load."
            ),
        )
    model_id = int(row["id"])
    copies = fetch_locations(hub, model_id).get(model_id, [])
    return {
        "sha256": digest,
        "filenames": [
            name
            for name in [
                *(copy["relpath"] for copy in copies if copy.get("relpath")),
                row["filename"],
            ]
            if name
        ],
    }


def _describe_lora_insertion(
    graph: dict | None,
    object_info: dict | None,
    error: str | None,
) -> dict | None:
    """Where a LoRA loader would go, for the owner to see before a run (#1376).

    Args:
        graph: The API-format graph, or ``None`` for a UI-format file.
        object_info: The map already read for this request, or ``None``.
        error: Why ComfyUI could not be asked, when it could not.

    Returns:
        ``None`` when the graph already has a LoRA loader, else
        ``{"plan", "reason"}``: the plan from :func:`plan_lora_insertion`, or
        ``None`` and the reason no loader can be added.
    """
    if graph is None:
        return {
            "plan": None,
            "reason": (
                "This workflow is saved in ComfyUI's UI format, so PixlStash "
                "cannot add a LoRA loader to it."
            ),
        }
    if detect_lora_targets(graph):
        return None
    if object_info is None:
        return {
            "plan": None,
            "reason": f"PixlStash could not ask ComfyUI where a loader would go: {error}",
        }
    try:
        plan = plan_lora_insertion(graph, object_info)
        return {"plan": plan, "reason": None}
    except LookupError as exc:
        logger.info("No LoRA loader can be added to this graph: %s", exc)
        return {"plan": None, "reason": str(exc)}


def _describe_lora_chain(
    graph: dict, object_info: dict | None, error: str | None
) -> dict:
    """Which LoRAs feed which sampler pass, as Edit LoRAs reads the chain.

    ``lora_slots`` is a flat list, so a reader of the recipe alone cannot tell
    a two-pass graph from a straight one, nor which pass a LoRA applies to.
    This is :func:`read_lora_chain`'s answer, cut down to names: the ``trunk``
    every pass reads and one entry per pass where the model forks.

    Args:
        graph: The API-format graph.
        object_info: The map already read for this request, or ``None``.
        error: Why ComfyUI could not be asked, when it could not.

    Returns:
        ``{"branches", "trunk", "passes", "note", "refusal"}``. ``branches``
        is ``None`` when the chain could not be read, and ``refusal`` says why.
    """
    unread = {"branches": None, "trunk": [], "passes": [], "note": None}
    if object_info is None:
        return {
            **unread,
            "refusal": (
                "PixlStash could not ask ComfyUI how this graph's LoRAs are "
                f"wired: {error}"
            ),
        }
    try:
        chain = read_lora_chain(graph, object_info)
    except LookupError as exc:
        logger.info("This graph's LoRA chain cannot be read: %s", exc)
        return {**unread, "refusal": str(exc)}

    def loras(loaders: list[dict]) -> list[dict]:
        return [
            {"node_id": str(loader["node_id"]), "name": loader["name"]}
            for loader in loaders
        ]

    return {
        "branches": bool(chain["lanes"]),
        "trunk": loras(chain["loaders"]),
        "passes": [
            {
                "node_id": str(lane["pass"]["node_id"]),
                "class_type": lane["pass"].get("class_type"),
                "title": lane["pass"].get("title"),
                "loras": loras(lane["loaders"]),
            }
            for lane in chain["lanes"]
        ],
        "note": chain.get("branch_note"),
        "refusal": None,
    }


def _missing_placeholders(payload: dict, detected=None) -> list[str]:
    """What a run of *payload* cannot fill, under the names the menus know.

    No file carries a token any more; the names are kept so the ComfyUI menus
    keep choosing workflows by what the run routes accept. A role is missing
    when neither a binding nor detection gives it a target
    (``services/workflow_bindings.py``).
    """
    targets = workflow_bindings.run_targets(payload, detected)
    return [
        placeholder
        for placeholder, role in (
            (PLACEHOLDER_IMAGE, workflow_bindings.IMAGE),
            (PLACEHOLDER_CAPTION, workflow_bindings.CAPTION),
        )
        if not targets[role]
    ]


# ponytail: one entry per file version; stale versions age out of the LRU.
@functools.lru_cache(maxsize=512)
def _describe_workflow(
    path: str, source: str, mtime_ns: int, size: int, converted_mtime_ns: int = 0
) -> dict:
    """List metadata for one workflow file, recomputed only when the file changes.

    Keyed on mtime and size so detection runs once per file version, and a file
    that stays broken is logged once rather than on every menu open. The
    converted graph's mtime is in the key too, so converting a file (#1530)
    makes it runnable on the next list rather than on its next edit.
    """
    try:
        payload = runnable_document(path, _load_workflow_json(path))
    except Exception as exc:
        logger.warning("Failed to read %s workflow %s: %s", source, path, exc)
        return {
            "valid": False,
            "missing_placeholders": [PLACEHOLDER_IMAGE, PLACEHOLDER_CAPTION],
            "workflow_type": "t2i",
            "flagged": False,
        }
    try:
        detected = detect_workflow_io(payload)
    except Exception as exc:
        logger.warning(
            "Failed to detect inputs of %s workflow %s, listing it invalid: %s",
            source,
            path,
            exc,
        )
        return {
            "valid": False,
            "missing_placeholders": _missing_placeholders(payload),
            "workflow_type": "t2i",
            "flagged": workflow_bindings.is_flagged(payload),
        }
    return {
        "valid": detected.valid,
        "missing_placeholders": _missing_placeholders(payload, detected),
        "workflow_type": detected.workflow_type,
        "picture_inputs": _picture_input_classes(detected),
        "flagged": workflow_bindings.is_flagged(payload),
        # The run route submits API format only; a UI-format file lists but
        # cannot run.
        "runnable": detected.valid
        and workflow_parameters.api_graph(payload) is not None,
        # Every LoRA a run can swap (#1310), on the list because every menu
        # that runs a workflow reads this and would otherwise need its own
        # request per workflow to know whether to offer the shelf. WITHOUT the
        # value each slot holds: this route is open to share-link tokens, and a
        # slot's value is a LoRA's filename or digest - the owner's model
        # inventory, which /models/ and /adapters/ keep from those tokens. The
        # owner-only card detail read carries the values.
        "lora_slots": [
            {key: slot[key] for key in ("node_id", "class_type", "field", "by")}
            for slot in detect_lora_targets(workflow_parameters.api_graph(payload))
        ],
    }


def _comfyui_url(user) -> str:
    """The ComfyUI base URL a user has set, without a trailing slash."""
    url = getattr(user, "comfyui_url", None) if user else None
    return (url or DEFAULT_COMFYUI_URL).rstrip("/")


def _on_disk_name(path: str) -> str:
    """The file's own spelling of its name, which keys its stored modes.

    A client's spelling can differ in case, and on a case-insensitive
    filesystem it still opens the file; keying on it would split one file's
    setup between two names.
    """
    folder, base = os.path.split(path)
    try:
        entries = os.listdir(folder)
    except OSError as exc:
        logger.warning("Could not list %s to spell workflow %s: %s", folder, base, exc)
        return base
    if base in entries:
        return base
    return next((entry for entry in entries if entry.lower() == base.lower()), base)


def _picture_input_classes(detected) -> dict[str, str]:
    """Detected picture inputs as ``node_id -> class_type``, in detection order."""
    return dict(zip(detected.picture_inputs, detected.picture_input_classes))


def _stored_input_modes(server, workflow_name: str | None = None):
    """This library's stored picture-input modes, all of them or one file's.

    Empty without a hub or an attached library, or when the hub cannot be read,
    so every input takes its default and a listing still answers.
    """
    hub = getattr(server, "hub", None)
    library_uuid = getattr(server.vault, "library_uuid", None)
    if hub is None or not library_uuid:
        return {} if workflow_name is None else []
    try:
        stored = input_modes_by_workflow(hub, library_uuid)
    except Exception as exc:
        logger.warning(
            "Could not read the picture-input modes of library %s, using the "
            "defaults for workflow %s: %s",
            library_uuid,
            workflow_name or "(all)",
            exc,
        )
        stored = {}
    return stored if workflow_name is None else stored.get(workflow_name, [])


def _offered_on_selection(picture_inputs: dict, stored, missing: list) -> bool:
    """Whether the selection path may offer this workflow.

    It needs a Selection input, which the run route fills by mode (#1307). A
    workflow whose binding sits on a loader detection does not recognise has no
    detected input, and is offered while that binding gives the selection
    somewhere to go (``missing`` names ``{{image_path}}`` when it does not).
    ``POST /workflows/run`` still fills only that one target, and checks
    it itself.
    """
    if not picture_inputs:
        return PLACEHOLDER_IMAGE not in missing
    # No document: it only decides WHICH input defaults to Selection, never
    # whether one does, and that is all this asks.
    return any(
        item.mode == SELECTION
        for item in resolve_input_modes({}, picture_inputs, stored)
    )


def _resolve_picture_file(server, pic_id: int, request: Request | None) -> str:
    """Return the stored path of *pic_id*, or raise the matching HTTP error.

    *request* is the route's, read by ``picture_path_for``; ``None`` for the
    owner's own reads (the workflow card run), which follow links.
    """
    pics = server.vault.db.run_immediate_read_task(
        Picture.find, id=pic_id, select_fields=["id", "file_path"]
    )
    if not pics:
        raise HTTPException(status_code=404, detail="Picture not found")
    stored = pics[0].file_path
    allowed = (
        server.vault.library_picture_path(stored)
        if request is None
        else picture_path_for(server.vault, request, stored)
    )
    if not allowed:
        raise HTTPException(
            status_code=404, detail="Picture file path could not be resolved"
        )
    return stored


def _picture_source_origin(server, pic_id: int) -> tuple[bool, str | None]:
    """Classify how *pic_id*'s file entered the vault.

    A replayed recipe is file metadata, so it is only as trustworthy as the file
    is. There is no dedicated provenance column, so this reads the three fields
    that are only ever written on an *inbound* path and are left NULL by
    PixlStash's own ComfyUI import (``_import_comfyui_outputs`` calls
    ``create_picture_from_bytes`` without any of them):

    - ``reference_folder_id`` - the reference folder the file is tracked in.
    - ``import_source_folder`` - the watch-folder root that produced the file.
    - ``original_file_name`` - stamped by the upload and staged-import paths and
      by the reference-folder scan, i.e. every file that arrived with a name of
      its own.

    Read in that order because it runs most-specific first: a reference-folder
    picture also carries an ``original_file_name``, and naming the folder it
    came from is the more useful answer.

    The label names the *route in*, never the path itself: a watch-folder root
    is a filesystem path on the owner's machine and the dialog does not need it
    to make its point.

    Deliberately fails toward "not imported": an unreadable picture row is
    reported as not-imported rather than raising, because this drives an
    advisory banner and must never be the thing that breaks the dialog. The
    control that actually gates a run is the unchecked-pre-flight refusal, which
    fails closed.

    Args:
        server: The running server, for vault DB access.
        pic_id: The picture whose origin to classify.

    Returns:
        ``(came_from_outside, label)``; the label is None when it did not.
    """
    try:
        pics = server.vault.db.run_immediate_read_task(
            Picture.find,
            id=pic_id,
            select_fields=[
                "id",
                "original_file_name",
                "import_source_folder",
                "reference_folder_id",
            ],
        )
    except Exception as exc:
        logger.warning(
            "[comfyui] Could not read the origin fields for picture id=%s (%s); "
            "reporting the recipe source as not-imported, so the dialog will "
            "show no external-workflow warning for it.",
            pic_id,
            exc,
        )
        return False, None
    if not pics:
        return False, None
    pic = pics[0]
    if getattr(pic, "reference_folder_id", None):
        return True, "Reference folder"
    if getattr(pic, "import_source_folder", None):
        return True, "Watched folder"
    if getattr(pic, "original_file_name", None):
        return True, "Imported file"
    return False, None


def _read_embedded_metadata(
    server, pic_id: int, request: Request | None = None
) -> dict:
    """The picture file's embedded metadata, read as :func:`_resolve_picture_file`.

    Raises:
        HTTPException: 404 when the picture or its file cannot be resolved,
            500 when the file exists but its metadata cannot be read.
    """
    file_path = _resolve_picture_file(server, pic_id, request)
    try:
        with open_picture_for(server.vault, request, file_path) as picture_file:
            return ImageUtils.extract_embedded_metadata(file_path, picture_file)
    except OSError as exc:
        # Gone (an offline drive) or refused: read as a file that carries nothing.
        logger.warning(
            "[comfyui] Could not open picture id=%s (%s): %s", pic_id, file_path, exc
        )
        return {}
    except Exception as exc:
        logger.warning(
            "[comfyui] Failed to read embedded metadata for picture id=%s (%s): %s",
            pic_id,
            file_path,
            exc,
        )
        raise HTTPException(
            status_code=500, detail="Failed to read embedded metadata"
        ) from exc


def _load_embedded_api_prompt(
    server, pic_id: int, object_info: dict | None = None
) -> tuple[dict | None, list[str]]:
    """The graph a replay of *pic_id* would submit, and why there is none.

    The embedded API-format ``prompt`` chunk when the file has one, and
    otherwise the editor ``workflow`` chunk rebuilt into one against
    *object_info*.

    **The rebuild lives here rather than in a handler on purpose.** Every route
    that runs a picture's own graph comes through this function. It was written
    that way while ``POST /comfyui/run_recipe`` still existed and could have
    held it; #1410 has since retired that route, and the card run's
    embedded-picture tier in ``routes/workflows.py`` is now the only caller -
    so a rebuild written into the handler would have been deleted along with
    it, and the offer the Recipe tab makes would have quietly stopped meaning
    anything.

    ``object_info`` of ``None`` is "ComfyUI was not asked", which is a refusal
    and not a licence to guess: reading a positional widget array at all needs
    ComfyUI's own node definitions.

    Returns:
        ``(graph, [])`` when there is something to submit, ``(None, problems)``
        otherwise. **The two "no"s are different and the caller picks.** An
        empty ``problems`` means the picture carries no workflow - A1111, a
        stripped PNG, a photo - and the resolver moves on to the next candidate
        without a word. A non-empty one means this picture HAS a workflow that
        would not rebuild, which is worth saying: the resolver logs it against
        that candidate, and the recipe read hands the same sentences to the
        Recipe tab as ``conversion_problems``.

    Raises:
        HTTPException: 404 when the picture or its file cannot be resolved,
            500 when the file exists but its metadata cannot be read.
    """
    metadata = _read_embedded_metadata(server, pic_id)
    prompt_graph = find_comfy_api_prompt(metadata)
    if prompt_graph:
        return prompt_graph, []
    editor_graph = find_comfy_workflow(metadata)
    if not is_ui_graph(editor_graph):
        return None, []
    return convert_ui_graph_to_api(editor_graph, object_info)


def _picture_workflow_key(server, pic_id: int) -> str | None:
    """The workflow card this picture's variant is on, or ``None``.

    Two reads and no derivation: the picture names its variant
    (``workflow_structural_hash``) and the hub says which card that variant is
    on. A picture whose graph has not been filed yet, or whose card has not
    been derived yet, honestly has no key - deriving one here would report a
    card the hub does not hold and cannot be asked about.

    Never raises: this is one field of an advisory dialog, and a hub that
    cannot be read must not be what breaks the recipe read.
    """
    hub = getattr(server, "hub", None)
    if hub is None:
        return None
    try:
        pics = server.vault.db.run_immediate_read_task(
            Picture.find,
            id=pic_id,
            select_fields=["id", "workflow_structural_hash"],
        )
        structural_hash = (
            getattr(pics[0], "workflow_structural_hash", None) if pics else None
        )
        if not structural_hash:
            return None
        return workflow_cards.key_of_variant(hub, structural_hash)
    except Exception as exc:
        logger.warning(
            "[comfyui] Could not read the workflow card for picture id=%s: %s; "
            "reporting the recipe without a workflow_key.",
            pic_id,
            exc,
        )
        return None


def _picture_workflow(server, pic_id: int) -> dict:
    """``{workflow_id, workflow_version}`` of a picture; never raises.

    ``workflow_id`` is the workflow the hub files the variant in
    (``workflow_of_variant``): the same resolution ``GET /pictures?workflow=``
    makes the other way, so a link built from this id lists this picture.
    ``None`` for a variant not filed at the current key version, or a topology
    in no workflow yet. A picture made by a run of a workflow whose runs file
    on it (a live manual workflow, or an automatic one the owner saved over:
    ``run_filed_workflow_ids``) is filed on that workflow, and
    ``workflow_version`` is the version of it that made the picture
    (``picture.run_workflow_version``): null when that is not known, and
    always null for an automatic workflow never saved over, which has no
    versions.
    """
    found = {"workflow_id": None, "workflow_version": None}
    hub = getattr(server, "hub", None)
    if hub is None:
        return found
    try:
        pics = server.vault.db.run_immediate_read_task(
            Picture.find,
            id=pic_id,
            select_fields=[
                "id",
                "workflow_structural_hash",
                "run_workflow_id",
                "run_workflow_version",
            ],
        )
        made_by = getattr(pics[0], "run_workflow_id", None) if pics else None
        if made_by and made_by in run_filed_workflow_ids(hub):
            # Filed on the workflow whose run made it, while that lives.
            return {
                "workflow_id": made_by,
                "workflow_version": getattr(pics[0], "run_workflow_version", None),
            }
        structural_hash = (
            getattr(pics[0], "workflow_structural_hash", None) if pics else None
        )
        if structural_hash:
            found["workflow_id"] = workflow_of_variant(hub, structural_hash)
        return found
    except Exception as exc:
        logger.warning(
            "[comfyui] Could not read the workflow for picture id=%s: %s; "
            "reporting the recipe without a workflow_id.",
            pic_id,
            exc,
        )
        return {"workflow_id": None, "workflow_version": None}


def _a1111_strengths(value) -> dict:
    """An A1111 LoRA weight as ``{"model": float}``, or ``{}`` if it is not one.

    A1111 writes the weight as text, so it is parsed here to keep ``strengths``
    ONE type across both branches of this route - a client formatting a number
    must not have to find out that this branch hands it a string. The same LoRA
    named more than once, which ``services/a1111_recipe.py`` records as every
    weight joined by a comma, gives its weight when they all agree: a
    ``Hires prompt`` or an ``ADetailer prompt`` field repeats the prompt's tags.

    Two cases give nothing rather than something of another shape: weights that
    differ (reporting either alone would be a claim about which applied), and a
    non-finite value, which cannot be rendered at all (``allow_nan=False``) and
    would turn this read into a 500.
    """
    try:
        weights = {float(part) for part in str(value).split(",")}
    except (TypeError, ValueError) as exc:
        # Debug, not a warning: an absent weight, a bare `<lora:name>` and the
        # mix of both are all ordinary A1111 input, so this fires on the common
        # case and says nothing is wrong. Logged all the same, because a
        # silently dropped field is how a parsing change hides.
        logger.debug("No A1111 LoRA strength from %r: %s", value, exc)
        return {}
    weight = weights.pop()
    return {"model": weight} if not weights and math.isfinite(weight) else {}


def _a1111_setting(value: str):
    """An A1111 field value, as a number where it is wholly one.

    A1111 writes every field as text, so ``Steps: 20`` would arrive as
    ``"20"`` while the ComfyUI branch reports ``20`` - and ``steps`` is a key
    both branches carry, so that is precisely where a client reaches for a
    number and finds a string. Coerced here rather than left to the client.

    Only a value that is *entirely* a number is converted: ``512x768`` and
    ``Euler a`` stay the text they are, which is why the contract describes
    this block as name/value pairs and not as a typed shape.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    if not math.isfinite(number):
        return value
    return int(number) if number.is_integer() and "." not in str(value) else number


def _int_or_none(value) -> int | None:
    """*value* as an ``int``, or ``None`` where it is not one."""
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        logger.warning(
            "[comfyui] Reporting no seed for an A1111 picture: %r is not an "
            "integer (%s). The reduction should already have refused it, so "
            "this means the two disagree.",
            value,
            exc,
        )
        return None


def _a1111_recipe_payload(recipe: A1111Recipe) -> dict:
    """The recipe an A1111 picture can answer with, from its reduced graph.

    Read off :func:`reduce_a1111`'s nodes rather than re-parsing the infotext,
    so this endpoint and the hub agree about what the picture's recipe is: the
    node names here are that function's own (``checkpoint``, ``positive``,
    ``negative``, ``sampler``, ``lora_N``).

    ``node_count`` and ``node_classes`` are deliberately left at their defaults.
    They exist for the consent decision - what would execute on the owner's
    ComfyUI - and an A1111 picture executes nothing, so a count of the reduction
    the hub happens to build would be a number about PixlStash, not about the
    picture.
    """
    widgets = {
        node_id: dict(node.instance_widgets) for node_id, node in recipe.nodes.items()
    }
    sampler = widgets.get("sampler", {})
    loras = [
        (node_id, w)
        for node_id, w in sorted(widgets.items())
        if node_id.startswith("lora_") and w.get("lora_name")
    ]
    checkpoint = widgets.get("checkpoint", {}).get("ckpt_name")
    seed = _int_or_none(recipe.seed)
    return {
        "available": False,
        # Not ``no_prompt_chunk``: there IS a recipe here, it is simply not a
        # graph any ComfyUI could be handed. A client that does not know the
        # value still falls through to "nothing to replay", which is true.
        "reason": "a1111",
        "source": "a1111",
        "summary": "A1111 parameters",
        # Tidied like the stored column, so a recipe saved from the Recipe tab
        # matches the picture it came from.
        "positive_prompt": readable_prompt(widgets.get("positive", {}).get("text")),
        "negative_prompt": readable_prompt(widgets.get("negative", {}).get("text")),
        # `_integer_text` has already refused anything `int()` would, so this
        # cannot raise; belt and braces so the two cannot drift apart, since
        # the version of this that trusted `str.isdigit()` was a 500 on a
        # crafted `parameters` chunk.
        "seed": seed,
        # The Recipe tab reads the seed from here, as on the ComfyUI branches.
        "seed_text": None if seed is None else str(seed),
        "models": [checkpoint] if checkpoint else [],
        "loras": [w["lora_name"] for _, w in loras],
        "settings": {k: _a1111_setting(v) for k, v in sampler.items() if v is not None},
        # The same shape the ComfyUI branch reports, with no node named: the
        # reduction's own ids ("lora_0") are not in any graph, and `node_id` is
        # what a client sends back as `lora_node_id` to swap a slot in a
        # replay. There is no replay here, so there is no node to name.
        "lora_slots": [
            {
                "node_id": None,
                "class_type": None,
                "field": "lora_name",
                "value": w["lora_name"],
                "by": "filename",
                "strengths": _a1111_strengths(w.get("strength")),
            }
            for _node_id, w in loras
        ],
    }


def _editor_graph_recipe_payload(workflow: dict, problems: list[str]) -> dict:
    """The recipe an editor graph answers with when it would not convert.

    The picture WAS made in ComfyUI and its graph is right there, so the Recipe
    tab fills in - the prompt, the models, the seed - and only the offer to run
    it again is withheld, with the reason named. That is the difference this
    payload exists to draw: "nothing was made in ComfyUI here" and "this is a
    ComfyUI picture PixlStash cannot hand back to ComfyUI" are two answers, and
    a UI-only picture used to get the first one.

    ``settings`` and ``negative_prompt`` stay empty: both are read off the
    resolved API graph, and reading them off the editor's positional widget
    array is the guessing this whole path refuses to do.
    """
    gen_info = extract_generation_info(workflow)
    stats = summarize_comfy_workflow(workflow)
    summary_parts = [f"Editor Workflow · {stats['node_count']} nodes"]
    if stats["link_count"] is not None:
        summary_parts.append(f"{stats['link_count']} links")
    return {
        "available": False,
        # **Two different "no", because they send the reader to two different
        # places.** A graph this ComfyUI cannot be asked about is a machine
        # that is switched off, which the reader fixes by starting it; a graph
        # that would not rebuild is a fact about the file. Collapsing them told
        # somebody with no ComfyUI running that their workflow was unrebuildable.
        "reason": (
            "comfyui_unreachable" if problems == [NO_OBJECT_INFO] else "editor_graph"
        ),
        "source": "comfyui",
        "summary": " · ".join(summary_parts),
        "positive_prompt": gen_info["positive_prompt"],
        "negative_prompt": None,
        "settings": {},
        "seed": gen_info["seed"],
        "seed_text": None if gen_info["seed"] is None else str(gen_info["seed"]),
        "models": gen_info["models"],
        "loras": gen_info["loras"],
        "node_count": stats["node_count"],
        # One sentence per thing that could not be read, so the tab can say why
        # rather than "it did not work".
        "conversion_problems": problems,
    }


def _editor_graph_topology(rebuilt: dict | None, editor_graph: dict) -> str | None:
    """The topology of the graph the Recipe tab is actually showing.

    **Deliberately NOT the picture's stored ``workflow_topology_hash``.** That
    column is written by the extraction pass, which reads the API ``prompt``
    chunk or A1111 infotext and nothing else - neither of which this answer
    came from. So on a picture carrying an editor graph *and* A1111 text the
    column names a different reading of the same file, and the Recipe tab's
    Open sends the reader to a workflow they were never shown; on a picture
    carrying only an editor graph it is NULL, and Open is not offered at all.
    Reporting the stored value either way is how Open came to open nothing.

    A rebuilt graph is keyed by the ordinary API path, so it agrees exactly
    with the same workflow saved in API format and Open reaches the card those
    siblings are on. Without a rebuild the editor serialisation is keyed
    directly - which is what :func:`ui_topology_hash` is for - and that agrees
    with the API twin for most graphs but not all, so it is the fallback and
    not the rule.

    Never raises: this is one link in an advisory panel, and a graph the hash
    layer will not reduce must not be what breaks the whole recipe read.
    """
    try:
        if rebuilt is not None:
            return api_topology_hash(rebuilt)
        return ui_topology_hash(editor_graph)
    except WorkflowGraphError as exc:
        logger.info(
            "[comfyui] Editor graph will not reduce, so the recipe reports no "
            "topology to open: %s",
            exc,
        )
        return None
    except Exception as exc:
        logger.warning("[comfyui] Could not key this editor graph's topology: %s", exc)
        return None


# How long a fetched `/object_info` map may be reused, and by whom. It is
# several megabytes on an install with a few node packs, so the callers that
# ask as fast as a person presses an arrow key - converting the editor graph
# of each picture the lightbox steps onto, drawing each workflow the inspector
# selects - cannot fetch it per step. A minute is short enough that a node or
# model installed while the app is open shows up on the next look rather than
# after a restart.
OBJECT_INFO_CACHE_TTL_S = 60.0
# `{url: (read_at, object_info, error)}`. A FAILURE is cached too: the read this
# serves is fired per arrow-key, `OBJECT_INFO_TIMEOUT_S` is 15 seconds, and the
# route is synchronous - so a ComfyUI that is merely not running would otherwise
# hold one worker thread per keypress for 15 seconds each and take the rest of
# the API down with it. A ComfyUI that comes back is picked up within the
# minute.
_object_info_cache: dict[str, tuple[float, dict | None, str | None]] = {}
# One cold read at a time: selecting a workflow asks several routes at once,
# and `fetch_object_info` shares the GET between them but hands each its own
# parse of the megabytes. Held, the rest wait for the first and take the one
# map it cached. The map is shared, so a cached reader must not edit it.
# ponytail: one lock for every ComfyUI URL; per-URL locks if a hub ever serves
# several ComfyUIs at once.
_object_info_reading = threading.Lock()


def _forget_cached_object_info() -> None:
    """Drop the cached maps: Comfy Cloud has a model it lacked, or a test
    changed what ComfyUI answers."""
    _object_info_cache.clear()


def _read_object_info(
    comfyui_url: str, *, cached: bool = False
) -> tuple[dict | None, str | None]:
    """Return ``(object_info, error)``; ``(None, why)`` when ComfyUI cannot be asked.

    Kept apart from :func:`_inspect_graph` so one fetch can serve both the
    pre-flight and a LoRA swap or insertion on the same run, and so the swap
    can be applied *before* the graph is judged.

    ``cached`` reuses the last minute's answer - the map OR the failure; see
    the cache's own note for why a failure counts. **Only for drawing**: an
    editor graph, which needs the map to be readable at all, and what the
    inspector shows of a workflow. Never for deciding whether a graph may run,
    where the question is what ComfyUI has now. The cached map is one object
    handed to every such reader, so none of them may edit it; a read without
    ``cached`` is the caller's own copy.
    """
    if cached:
        with _object_info_reading:
            return _read_cached_object_info(comfyui_url)
    return _fetch_object_info(comfyui_url)


def _fetch_object_info(comfyui_url: str) -> tuple[dict | None, str | None]:
    """Ask ComfyUI now: ``(object_info, None)`` or ``(None, why)``."""
    try:
        return fetch_object_info(comfyui_url), None
    except RuntimeError as exc:
        logger.info(
            "[comfyui] Recipe pre-flight skipped, ComfyUI not reachable at %s: %s",
            comfyui_url,
            exc,
        )
        return None, str(exc)


def _read_cached_object_info(comfyui_url: str) -> tuple[dict | None, str | None]:
    """The last minute's answer for *comfyui_url*, fetched when there is none."""
    now = time.monotonic()
    entry = _object_info_cache.get(comfyui_url)
    if entry is not None and (now - entry[0]) < OBJECT_INFO_CACHE_TTL_S:
        return entry[1], entry[2]
    result = _fetch_object_info(comfyui_url)
    # Pruned on write rather than on a timer: these maps are megabytes, the
    # keys are ComfyUI URLs, and one the owner has changed away from must not
    # be pinned for the life of the process.
    for url, entry in list(_object_info_cache.items()):
        if (now - entry[0]) >= OBJECT_INFO_CACHE_TTL_S:
            del _object_info_cache[url]
    # Stamped when the answer ARRIVED, not when the request left: a fetch can
    # take `OBJECT_INFO_TIMEOUT_S`, and stamping it `now` would file an entry
    # a quarter of its own lifetime old.
    _object_info_cache[comfyui_url] = (time.monotonic(), result[0], result[1])
    return result


def _inspect_graph(
    prompt_graph: dict, object_info: dict | None, error: str | None
) -> tuple[dict, list[dict]]:
    """Return ``(preflight, seed_targets)`` for a graph and an already-read map.

    ``object_info`` of ``None`` is "ComfyUI could not be asked": the pre-flight
    degrades to *unchecked* (not *failed*) and seed detection falls back to the
    static class list, which covers the core samplers but not custom packs.
    """
    if object_info is None:
        return unchecked_preflight(error or "ComfyUI unreachable"), collect_seed_inputs(
            prompt_graph
        )
    return (
        preflight_prompt(prompt_graph, object_info),
        detect_seed_targets(prompt_graph, object_info),
    )


class ComfyUIWorkflowItemResponse(BaseModel):
    """A single discovered ComfyUI workflow. ``valid`` and ``workflow_type`` are detected from the graph."""

    model_config = ConfigDict(extra="allow")

    name: str
    display_name: Optional[str] = None
    valid: bool = False
    missing_placeholders: list[str] = []
    source: Optional[str] = None
    workflow_type: Optional[str] = None
    # False when no picture input is filled by the selection, so the selection
    # pill leaves it out and only the toolbar offers it.
    has_selection_input: bool = False
    # A placeholder migration could not restore a value a token replaced.
    flagged: bool = False
    # The run route can submit it: a save node, in API format.
    runnable: bool = False


class ComfyUILoraInsertionResponse(BaseModel):
    """Where a LoRA loader would go in a graph that has none (#1376).

    ``plan`` names the model source (and CLIP source, ``None`` for a model-only
    loader) the loader would take, and every input it would rewire; it is
    ``None`` when no loader can be added, and ``reason`` says why.
    """

    plan: Optional[dict] = None
    reason: Optional[str] = None


class ComfyUIWorkflowCardResponse(BaseModel):
    """The workflow a stored workflow file runs as."""

    name: str
    workflow_id: str


class ComfyUIWorkflowListResponse(BaseModel):
    """List of ComfyUI workflows, by name.

    The directories they were discovered in are deliberately absent: they are
    host paths under the owner's home directory and this route is ANY_TOKEN, so
    a share-link holder was reading them. Nothing consumed them (§16.3,
    2026-08-15 - the same sweep that moved the tagger folders).
    """

    model_config = ConfigDict(extra="allow")

    workflows: list[ComfyUIWorkflowItemResponse] = []


class ComfyUIWorkflowDeleteResponse(BaseModel):
    """Result of deleting a user workflow."""

    model_config = ConfigDict(extra="allow")

    status: str
    name: str


class ComfyUIPixlstashNodeResponse(BaseModel):
    """Whether the owner's ComfyUI can open a PixlStash workflow link."""

    can_open_workflows: Optional[bool] = None
    # Whether a workflow opened there saves back to PixlStash (#1852): the
    # pack's `save_workflow.js` is loaded. False for an older pack, which
    # opens a copy; null when ComfyUI cannot be asked.
    saves_back: Optional[bool] = None
    # Whether it can open a run from the Run popup, which it saves as a new
    # workflow: the pack's `open_run.js` is loaded. False for an older pack.
    opens_runs: Optional[bool] = None
    # Whether its checkpoint loader loads every shelf checkpoint a run swaps
    # it in for (`shelf` and `weight_dtype`): what an update of an outdated
    # pack waits for (`pack_outdated`). False for an older pack.
    shelf_loader_current: Optional[bool] = None


class ComfyUIProbeRequest(BaseModel):
    """An address to try ComfyUI at."""

    url: str


class ComfyUIProbeResponse(BaseModel):
    """Whether ComfyUI answered at an address, asked from this server."""

    reachable: bool
    url: str
    version: Optional[str] = None
    detail: Optional[str] = None
    # Whether ComfyUI's --listen lets other computers reach it; None unknown.
    listens_on_network: Optional[bool] = None
    # The card ComfyUI runs on ("NVIDIA GeForce RTX 4090", "CPU") and its
    # memory in MB; None unknown.
    gpu: Optional[str] = None
    vram_mb: Optional[int] = None
    # Whether the ComfyUI-PixlStash nodes can open a workflow there; None when
    # ComfyUI did not answer or did not list its extensions.
    can_open_workflows: Optional[bool] = None


class ComfyUILinkStatus(BaseModel):
    """A connection's live ComfyUI link, if any."""

    linked: bool
    comfyui_url: Optional[str] = None
    pixlstash_url: Optional[str] = None
    where: Optional[str] = None
    linked_at: Optional[str] = None
    # The address the link token works from (None: a link made before #1810,
    # whose token works from anywhere), and the last other address it was
    # refused from since start-up.
    bound_address: Optional[str] = None
    refused_from: Optional[str] = None
    # "listening" or None: see comfyui_link_service.exposure.
    exposure: Optional[str] = None
    # The key's row in the token list, and whether it works in every library
    # or only one: `PUT /users/me/token/{token_id}/libraries` changes that.
    token_id: Optional[int] = None
    all_libraries: bool = False


class ComfyUIConnection(BaseModel):
    """One ComfyUI the owner can run on, with what its newest probe said."""

    id: str
    name: str
    url: str
    status: Optional[Literal["connected", "offline"]] = Field(
        None, description="The newest probe's answer; null when never asked."
    )
    gpu: Optional[str] = None
    vram_mb: Optional[int] = None
    nodes: Optional[bool] = Field(
        None,
        description=(
            "Whether the newest probe found the ComfyUI-PixlStash nodes able to "
            "open a workflow; null when not known."
        ),
    )
    cloud: bool = Field(
        False,
        description=(
            "Comfy Cloud: it has no link key and no address to edit, and "
            "`POST /comfyui/connections/cloud` replaces its API key."
        ),
    )
    link: ComfyUILinkStatus = Field(
        default_factory=lambda: ComfyUILinkStatus(linked=False),
        description="This connection's own link key, if it is linked.",
    )
    unsupported: Optional[str] = Field(
        None,
        description=(
            "Why PixlStash no longer works with this connection: it is on "
            "another computer, kept from an older version. Runs on it are "
            "refused, and it can only be removed. Null otherwise."
        ),
    )


class ComfyUIConnectionList(BaseModel):
    """``GET /comfyui/connections``: every connection, and which runs go to."""

    connections: list[ComfyUIConnection]
    current: Optional[str] = Field(
        None,
        description="The id of the connection at `comfyui_url`; null with none saved.",
    )


class ComfyUIConnectionCreate(BaseModel):
    """A ComfyUI to add; the name defaults to "This PC" or the host."""

    url: str = Field(min_length=1, max_length=2048)
    name: Optional[str] = Field(None, max_length=120)


class ComfyCloudLora(BaseModel):
    """Body of ``POST /comfyui/connections/cloud/loras``."""

    model_config = ConfigDict(extra="forbid")

    sha256: str = Field(
        pattern=r"^[0-9a-fA-F]{64}$",
        description="The shelf LoRA's SHA-256 (`upload_sha256` on a pre-flight).",
    )


class ComfyCloudUpload(BaseModel):
    """One upload, as ``GET /workers/progress`` lists it under ``uploads``."""

    id: str
    file: str
    sha256: str
    status: str = Field(description="`running`, `done`, `failed` or `cancelled`.")
    sent: int = 0
    total: int = 0
    percent: float = 0
    error: str | None = None


class ComfyCloudCredits(BaseModel):
    """``GET /comfyui/connections/cloud/credits``."""

    connected: bool = Field(description="Whether Comfy Cloud is connected.")
    credits: int | None = Field(
        None, description="Null when not connected, or Comfy Cloud did not say."
    )


class ComfyCloudUploadCancelled(BaseModel):
    """Body of the cancel's answer."""

    cancelled: bool


class ComfyCloudConnect(BaseModel):
    """The owner's Comfy Cloud API key. Never answered back."""

    api_key: SecretStr


class ComfyUIConnectionUpdate(BaseModel):
    """A new name or address for a connection; either may be left out."""

    name: Optional[str] = Field(None, min_length=1, max_length=120)
    url: Optional[str] = Field(None, min_length=1, max_length=2048)


class ComfyUILinkStep(BaseModel):
    """One row of the connect checklist."""

    id: str
    state: str
    detail: Optional[str] = None
    reason: Optional[str] = None


class ComfyUILinkResponse(BaseModel):
    """How far linking got: ``linked`` only when every step is done."""

    linked: bool
    link: ComfyUILinkStatus
    steps: list[ComfyUILinkStep]
    can_install_pack: bool = False
    exposure: Optional[str] = None


class ComfyUIPackInstallResponse(BaseModel):
    """Where the nodes went, what they replaced and how ComfyUI restarts."""

    installed_to: str
    version: Optional[str] = None
    replaced: list[str]
    restart: str
    detail: Optional[str] = None


class ComfyUINodePackInstallResponse(BaseModel):
    """Which pack ComfyUI-Manager installed, and how ComfyUI restarts."""

    pack: str
    version: str
    manager: str
    restart: str
    detail: Optional[str] = None


class ComfyUINodePackResponse(BaseModel):
    """Whether ComfyUI offers every node of a known pack."""

    loaded: bool


class ComfyUIAbortResponse(BaseModel):
    """Result of aborting the active ComfyUI run."""

    model_config = ConfigDict(extra="allow")

    status: str
    interrupted: bool = False
    queue_cleared: bool = False


class ComfyUIWorkflowImportResponse(BaseModel):
    """Result of importing/saving a user workflow."""

    model_config = ConfigDict(extra="allow")

    status: str
    # What the new manual workflow is called.
    name: str
    # Always False: an import is a new workflow, and a copy of one already
    # stored is refused with 409 rather than matched.
    matched: bool = False
    # The manual workflow it is now.
    workflow_id: Optional[str] = None


class ComfyUIWorkflowConvertResponse(BaseModel):
    """An editor workflow with the API graph ComfyUI converted it into (#1530)."""

    # The manual workflow that holds the conversion now.
    name: str
    # True when a manual workflow already held that editor document (every
    # such copy took the conversion); False when this stored it.
    matched: bool
    # That manual workflow (the first, where several matched).
    workflow_id: Optional[str] = None
    # LoRAs attached to a person that the graph loads (rule 4 of #1846): each
    # `{node_id, class_type, field, sha256, character_ids, lora, people}`.
    # They are stored
    # in the document as sent and left out of every read of the workflow, so
    # Run, Open in ComfyUI and Export go without them; the node says so.
    left_out: list[dict] = Field(default_factory=list)


class ComfyUITemplateFile(BaseModel):
    """One file a template's loaders name (its graph's ``properties.models``)."""

    name: str
    directory: Optional[str] = Field(
        None, description="ComfyUI's model folder for it: `vae`, `loras`, ..."
    )
    url: Optional[str] = Field(None, description="Where the template says to get it.")
    present: bool = Field(
        description=(
            "The shelf holds a present copy of a file of this name (folded, "
            "folders aside): templates carry no hashes, so a renamed copy "
            "does not count."
        )
    )
    downloadable: bool = Field(
        False,
        description=(
            "`POST /model-downloads` can fetch it by this name: the committed "
            "template list links a file of the name. A pack's own file may "
            "have a `url` and still not be downloadable."
        ),
    )


class ComfyUITemplate(BaseModel):
    """One workflow template the owner's ComfyUI serves (#2000)."""

    key: str = Field(description="`<module>/<name>`, unique in the list.")
    module: str = Field(
        description="`default` for ComfyUI's own, else the custom-node pack's folder."
    )
    name: str
    source: Literal["builtin", "pack", "partner"] = Field(
        description=(
            "`builtin` is ComfyUI's own, `pack` a custom-node pack's, "
            "`partner` one of ComfyUI's that runs on Comfy's paid API nodes "
            "and downloads nothing."
        )
    )
    pack_loaded: Optional[bool] = Field(
        None,
        description=(
            "For a pack's template, whether ComfyUI loaded any node from that "
            "pack. Null for the others, and when ComfyUI's node list could "
            "not be read."
        ),
    )
    title: str
    description: Optional[str] = None
    category: Optional[str] = None
    categories: list[str] = Field(
        default_factory=list,
        description=(
            "Every category ComfyUI's `index.json` files it under, `category` "
            "first; empty for a pack's template."
        ),
    )
    media_type: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    model_names: list[str] = Field(
        default_factory=list, description="The models it names, as ComfyUI lists them."
    )
    date: Optional[str] = None
    usage: Optional[int] = Field(None, description="ComfyUI's own popularity count.")
    providers: list[str] = Field(
        default_factory=list,
        description=(
            "Who a partner template's API nodes call (Google, Topaz, ...), as "
            "ComfyUI's template logos name them."
        ),
    )
    size: Optional[int] = Field(
        None, description="What all its files download, in bytes, as ComfyUI says."
    )
    tutorial_url: Optional[str] = None
    thumbnail: bool = Field(
        description="Whether `GET /comfyui/templates/thumbnail` may have a picture."
    )
    files: list[ComfyUITemplateFile] = Field(default_factory=list)


class ComfyUITemplateList(BaseModel):
    """``GET /comfyui/templates``: what the owner's ComfyUI serves, or why not."""

    comfyui_url: str = Field(description="The ComfyUI that was asked.")
    reachable: bool
    detail: Optional[str] = Field(None, description="Why it could not be read.")
    templates: list[ComfyUITemplate] = Field(default_factory=list)


class ComfyUITemplateRef(BaseModel):
    """One template, as the list names it."""

    module: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=300)


class ComfyUITemplatesAddRequest(BaseModel):
    """``POST /comfyui/templates/add``."""

    templates: list[ComfyUITemplateRef] = Field(
        min_length=1, max_length=MAX_TEMPLATES_PER_ADD
    )


class ComfyUITemplateAdded(BaseModel):
    """One template stored as a manual workflow."""

    module: str
    name: str
    workflow_id: str
    title: str
    draft: bool = Field(
        description=(
            "PixlStash could not convert it, so it is a draft until it "
            "converts on a run or open with ComfyUI answering, or is opened "
            "in ComfyUI and saved there."
        )
    )
    problems: list[str] = Field(
        default_factory=list, description="Why it did not convert, for a draft."
    )


class ComfyUITemplateNotAdded(BaseModel):
    module: str
    name: str
    detail: str


class ComfyUITemplatesAddResponse(BaseModel):
    added: list[ComfyUITemplateAdded] = Field(default_factory=list)
    failed: list[ComfyUITemplateNotAdded] = Field(default_factory=list)


class ComfyUIRecipeModelSlot(BaseModel):
    """One model the graph loads, as the overlay's Recipe section shows it.

    ``model_id`` and ``verified`` are absent for a scoped token: which shelf row
    a file is, is a fact about the library rather than about this picture.
    ``verified`` true means the graph named the file by its digest and exactly
    one shelf model has it - the same tier the shelf's own picture counts use.
    """

    # No `extra="allow"` here, unlike its siblings in this module. This route
    # varies its answer by credential, so the model is a disclosure boundary: a
    # key some future version of the service starts returning must be declared
    # here before it reaches anybody, rather than passing through unread.

    name: str
    widget: str
    strength: Optional[float] = None
    # The precision the file was stored at, as one canonical id (`bf16`,
    # `fp8_e4m3`, `q4_k_m`, `mixed`), or null where nothing records it.
    #
    # **It crosses the disclosure boundary on the same rule as the rest**, and
    # by construction rather than by a check here: a scoped token's slot
    # carries only what `quant_from_filename(name)` derives, which is a pure
    # function of the `name` above it and so says nothing the response did not
    # already. The shelf's own column - read from the safetensors header, and
    # therefore a fact about the LIBRARY - is only ever mixed in by
    # `_resolve_against_shelf`, which the service runs for a fully-unscoped
    # owner alone.
    quant: Optional[str] = None
    model_id: Optional[int] = None
    # The name the owner gave that shelf row, for the chip to show instead of
    # the file's. A fact about the library, so it is set on the same owner-only
    # path as `model_id` and is absent for a scoped token.
    display_name: Optional[str] = None
    verified: bool = False


class ComfyUIRecipeInput(BaseModel):
    """The resolution lock: which picture one input of the run loaded.

    **Served to a fully-unscoped owner only** - a row names another picture's id
    and its content hash, which a picture-scoped token is refused everywhere
    else. ``input_picture_id`` is null once that picture has left this library,
    which does not unmake what was made from it: ``pixel_sha`` still identifies
    it.
    """

    # No `extra="allow"` here, unlike its siblings in this module. This route
    # varies its answer by credential, so the model is a disclosure boundary: a
    # key some future version of the service starts returning must be declared
    # here before it reaches anybody, rather than passing through unread.

    node_ref: str
    position: int
    pixel_sha: str
    input_picture_id: Optional[int] = None


class ComfyUIPictureWorkflowResponse(BaseModel):
    """The displayable graph a picture carries.

    Deliberately only that: what a picture was MADE with is the recipe read
    (#1313), which reads the graph that executed and answers for A1111 pictures
    too. This one serves the editor's format, for Copy, Download and paste."""

    model_config = ConfigDict(extra="allow")

    workflow: dict
    is_api_format: bool = False
    summary: Optional[str] = None
    models: list[str] = []
    loras: list[str] = []
    positive_prompt: Optional[str] = None
    negative_prompt: Optional[str] = None
    seed: Optional[int] = None


class ComfyUIPreflightResponse(BaseModel):
    """Result of checking an embedded recipe against the target ComfyUI.

    ``checked=False`` means the question could not be asked (ComfyUI
    unreachable) - NOT that the recipe passed. ``ok`` stays True in that case
    because the only thing actually known is that the check did not run.
    """

    model_config = ConfigDict(extra="allow")

    ok: bool = True
    checked: bool = False
    error: Optional[str] = None
    missing_node_classes: list[str] = []
    missing_models: list[dict] = []
    missing_input_images: list[dict] = []
    has_save_image: bool = False
    unchecked_fields: int = 0
    # Model-shaped values on loaders PixlStash cannot read, so never checked.
    unchecked_models: int = 0


class ComfyUIPictureRecipeResponse(BaseModel):
    """Whether a picture carries a replayable ComfyUI recipe, and its state.

    ``node_classes`` and ``source_is_imported`` exist for the owner's *consent*
    decision, not for display polish: the graph is attacker-authorable file
    metadata, so the confirm step has to say which node classes will run and
    whether the file came from outside this instance.
    """

    model_config = ConfigDict(extra="allow")

    available: bool = False
    reason: Optional[str] = None
    # With `reason: "pixlstash_nodes"`, the ComfyUI-PixlStash nodes a variant
    # may not run, as `{node_id, class_type, title, why}` (#1521).
    pixlstash_nodes: list[dict] = []
    # Which generator wrote the recipe: "comfyui" for an embedded API graph,
    # "a1111" for a picture whose recipe is A1111 infotext.
    source: str = "comfyui"
    summary: Optional[str] = None
    # True when the graph behind this answer was rebuilt from the picture's
    # EDITOR chunk rather than read from the API one ComfyUI executed. It is a
    # faithful rebuild or no rebuild at all, but it is a rebuild, and a reader
    # deciding whether to trust a settings value is entitled to know.
    converted_from_editor_graph: bool = False
    # Why an editor graph could not be rebuilt, one sentence each - empty for
    # every other answer. Read by the Recipe tab, which prints them under its
    # refusal to run.
    conversion_problems: list[str] = []
    # The owner's words: what a run's prompt assist added is in
    # `prompt_assist` instead (backend §25).
    positive_prompt: Optional[str] = None
    # The prompt assist stamp on the picture's prompt, `{v, family, context,
    # preset_version, joiner, parts: [{category, id, text}]}`: what was added
    # after `positive_prompt`, exactly as sent. Null where nothing was.
    prompt_assist: Optional[dict] = None
    negative_prompt: Optional[str] = None
    seed: Optional[int] = None
    # The seed as text as well as a number: ComfyUI draws seeds up to 2**64-1
    # and a JavaScript Number loses digits above 2**53, so a client rendering
    # `seed` prints the wrong one for about half of real seeds.
    seed_text: Optional[str] = None
    # The sampler settings (steps, cfg, guidance, sampler, scheduler, denoise,
    # width, height), or the A1111 fields. Read from the file, like the prompts
    # beside it.
    settings: dict = {}
    # Reconciled onto this read (#1313): everything about how a picture was made
    # answers here, so the lightbox's Recipe tab needs one call and `/workflow`
    # is asked only for the graph's bytes.
    topology_hash: Optional[str] = None
    model_slots: list[ComfyUIRecipeModelSlot] = []
    inputs: list[ComfyUIRecipeInput] = []
    # The workflow this picture's variant is in, None when the hub has not
    # filed or grouped it. `auto:<core and families digest>` or a manual group's uuid; what it
    # GROUPS is an owner-only question, asked elsewhere.
    workflow_id: Optional[str] = None
    # Which version of that workflow's document made the picture, when it is a
    # manual workflow and the version is known (`picture.run_workflow_version`):
    # the one a PixlStash Run submitted, or the one a ComfyUI-made picture's
    # editor graph equals exactly. Null otherwise. The version may since have
    # been pruned (a workflow keeps version 1 and the newest 49).
    workflow_version: Optional[int] = None
    models: list[str] = []
    loras: list[str] = []
    node_count: int = 0
    # Distinct class_type names the graph would execute, sorted.
    node_classes: list[str] = []
    # How many nodes of each class, so a second sampler pass is visible even
    # where ``node_classes`` lists its class once (#1579).
    node_class_counts: dict[str, int] = {}
    # True when the source file entered the vault from outside this instance
    # (upload, watch folder, reference folder) rather than being generated here.
    source_is_imported: bool = False
    # How it got in ("Imported file" / "Watched folder" / "Reference folder"),
    # None when it was generated here. Names the route, never the path.
    source_label: Optional[str] = None
    seed_inputs: list[dict] = []
    # Every LoRA slot a replay can swap, so "Generate variants" can offer the
    # shelf where the picture's own graph has a loader, and say so where it
    # does not. Each carries its own ``strengths`` (model / clip).
    lora_slots: list[dict] = []
    # Set only when lora_slots is empty: where a loader would be added (#1376).
    lora_insertion: Optional[ComfyUILoraInsertionResponse] = None
    # Whether the model forks and which LoRAs feed which pass (#1579); see
    # `_describe_lora_chain`. None for a recipe with no graph to read.
    lora_chain: Optional[dict] = None
    preflight: Optional[ComfyUIPreflightResponse] = None


def _recipe_extras(
    server,
    request,
    pic_id: int,
    graph: Optional[dict],
    payload: Optional[dict] = None,
) -> dict:
    """The half of a picture's recipe that is about this LIBRARY, not the file.

    Which shelf row each model is, which pictures a run actually loaded, the
    seed as text and the topology the picture is filed under. Served from the
    recipe read rather than from the workflow read (#1313): one read answers
    "what was this made with", and a caller that wants the graph's bytes asks
    the other route for them.

    ``graph`` is the API graph, or ``None`` for an A1111 picture or an editor
    graph that would not convert. Those have no graph to reduce, so their
    ``payload`` (the branch's own answer) supplies the models and LoRAs it
    already read, and each LoRA's weight where its ``lora_slots`` give one.
    """
    payload = payload or {}
    fallback_strengths = {
        slot["value"]: slot["strengths"]["model"]
        for slot in payload.get("lora_slots") or []
        if "model" in slot.get("strengths", {})
    }
    owner = server.auth.is_unscoped_owner_request(request)
    pics = server.vault.db.run_immediate_read_task(
        Picture.find, id=pic_id, select_fields=["id", "workflow_topology_hash"]
    )
    topology = getattr(pics[0], "workflow_topology_hash", None) if pics else None
    return {
        **describe_recipe(
            getattr(server, "hub", None),
            graph,
            (payload.get("models") or [], payload.get("loras") or []),
            # Not read at all for a caller who will not be served it: the rows
            # name other pictures, and one nobody is going to see is one worth
            # not fetching.
            server.vault.db.run_immediate_read_task(
                resolution_lock_in_session, picture_id=pic_id
            )
            if owner
            else [],
            owner=owner,
            fallback_strengths=fallback_strengths,
        ),
        "topology_hash": topology,
    }


def create_router(server) -> APIRouter:
    router = APIRouter()

    @router.get(
        "/comfyui/workflows",
        summary="List ComfyUI workflows",
        description="Lists discovered built-in and user workflows. A workflow is valid when it has a save node, and i2i when it has a picture input.",
        response_model=ComfyUIWorkflowListResponse,
    )
    def list_comfyui_workflows():
        workflows = []
        seen = set()
        stored = _stored_input_modes(server)
        for source, folder in _workflow_dirs():
            if not os.path.isdir(folder):
                continue
            for entry in sorted(os.listdir(folder)):
                if not entry.lower().endswith(".json"):
                    continue
                if entry in seen:
                    continue
                seen.add(entry)
                path = os.path.join(folder, entry)
                try:
                    stat = os.stat(path)
                except OSError as exc:
                    logger.warning(
                        "Failed to stat %s workflow %s: %s", source, path, exc
                    )
                    continue
                # Copied, because the description is the cache's own dict.
                described = dict(
                    _describe_workflow(
                        path,
                        source,
                        stat.st_mtime_ns,
                        stat.st_size,
                        _converted_mtime_ns(path),
                    )
                )
                picture_inputs = described.pop("picture_inputs", {})
                workflows.append(
                    {
                        "name": entry,
                        "display_name": os.path.splitext(entry)[0],
                        "source": source,
                        **described,
                        "has_selection_input": _offered_on_selection(
                            picture_inputs,
                            stored.get(entry, []),
                            described["missing_placeholders"],
                        ),
                    }
                )
        workflows.sort(key=lambda item: item.get("name", ""))
        return {"workflows": workflows}

    @router.delete(
        "/comfyui/workflows/{workflow_name}",
        include_in_schema=False,
        summary="Delete user workflow",
        description=(
            "Writes the workflow back to the watched workflows folder, moves "
            "every inbox file holding it to the system trash, then deletes it "
            "from the user workflow directory. A stored file that is not a "
            "readable workflow is moved to the trash as it is."
        ),
        response_model=ComfyUIWorkflowDeleteResponse,
    )
    def delete_comfyui_workflow(workflow_name: str):
        # Sync on purpose: the trash is file I/O, so this runs on the thread pool.
        return {
            "status": "success",
            "name": trash_user_workflow(getattr(server, "hub", None), workflow_name),
        }

    @router.get(
        "/comfyui/pixlstash-node",
        summary="Whether ComfyUI can open a PixlStash workflow",
        description=(
            "Asks the configured ComfyUI's /extensions whether the "
            "ComfyUI-PixlStash node's open_workflow.js is loaded, the script "
            "that reads ?pixlstash_workflow=<key>. can_open_workflows is null "
            "when ComfyUI cannot be asked. opens_runs says the same of "
            "open_run.js, which reads the Run popup's ?pixlstash_run=<opening>. "
            "shelf_loader_current says whether its checkpoint loader has every "
            "widget a run writes into it (shelf, weight_dtype), so an outdated "
            "pack's update can wait for it."
        ),
        response_model=ComfyUIPixlstashNodeResponse,
    )
    def get_comfyui_pixlstash_node(request: Request):
        comfyui_url = _comfyui_url(server.auth.get_user_for_request(request))
        scripts = comfyui_pixlstash_scripts(comfyui_url)
        if scripts is None:
            return {
                "can_open_workflows": None,
                "saves_back": None,
                "opens_runs": None,
                "shelf_loader_current": None,
            }
        return {
            "can_open_workflows": PACK_OPENS_WORKFLOWS in scripts,
            "saves_back": PACK_SAVES_BACK in scripts,
            "opens_runs": PACK_OPENS_RUNS in scripts,
            "shelf_loader_current": comfyui_shelf_loader_current(comfyui_url),
        }

    def _connection_or_404(user, connection_id: str) -> dict:
        entry = next(
            (e for e in comfyui_connections.read(user) if e["id"] == connection_id),
            None,
        )
        if entry is None:
            raise HTTPException(
                status_code=404, detail=f"No ComfyUI connection {connection_id!r}."
            )
        return entry

    def _current_connection(user) -> Optional[dict]:
        current = comfyui_connections.current_id(user)
        return _connection_or_404(user, current) if current else None

    def _address(request: Request, connection_id: Optional[str]) -> Optional[str]:
        """The connection's address, or ``comfyui_url`` with none named."""
        user = server.auth.get_user_for_request(request)
        if connection_id:
            return _connection_or_404(user, connection_id)["url"]
        return getattr(user, "comfyui_url", None) if user else None

    @router.get(
        "/comfyui/link",
        summary="Whether the current ComfyUI is linked to PixlStash",
        description=(
            "The link of the connection runs go to. Every connection's own "
            "link is in `GET /comfyui/connections`."
        ),
        response_model=ComfyUILinkStatus,
    )
    def get_comfyui_link(request: Request):
        server.auth.ensure_secure_when_required(request)
        user = server.auth.get_user_for_request(request)
        return comfyui_link_service.link_status(
            server, comfyui_connections.current_id(user)
        )

    @router.post(
        "/comfyui/link",
        summary="Link the current ComfyUI with a ComfyUI-only token",
        description=(
            "For a ComfyUI on this computer (or on the Docker host when "
            "PixlStash runs in Docker), from a local owner: mints a token that reaches only the routes the "
            "ComfyUI-PixlStash nodes call and works only from ComfyUI's "
            "address (bound by the check), and writes it, with the PixlStash URL "
            "ComfyUI should call (and PixlStash's certificate over HTTPS), into "
            "ComfyUI's settings for the ComfyUI-PixlStash nodes. Then checks "
            "that ComfyUI reaches PixlStash with it. Always 200: `steps` says "
            "how far it got (`reach`, `nodes`, `link`, `check`), and `reason` "
            "why a step needs the person. Any other address fails `reach` with "
            "`other_computer`, and nothing is asked of it. `exposure` says whether other "
            "computers can reach that ComfyUI. The token covers the open "
            "library; `PUT /users/me/token/{token_id}/libraries` widens it. "
            "Acts on the current connection; "
            "`POST /comfyui/connections/{connection_id}/link` links any."
        ),
        response_model=ComfyUILinkResponse,
    )
    def link_comfyui(request: Request):
        server.auth.ensure_secure_when_required(request)
        connection = _current_connection(server.auth.get_user_for_request(request))
        reply = comfyui_link_service.link(server, request, connection)
        reply["can_install_pack"] = _can_install_pack((connection or {}).get("url"))
        return reply

    def _can_install_pack(saved: Optional[str]) -> bool:
        if not saved or comfyui_pack_service.bundled_pack() is None:
            return False
        try:
            where, _pinned = comfyui_link_service.locate(saved)
        except ValueError:
            return False
        return where == "this_computer"

    @router.post(
        "/comfyui/pack/install",
        summary="Install the ComfyUI-PixlStash nodes PixlStash ships",
        description=(
            "Copies the nodes this PixlStash carries (the version it is tested "
            "with) into the saved ComfyUI's custom_nodes folder, moving any "
            "older copy to the trash, then asks ComfyUI-Manager to restart "
            "ComfyUI. Only for a ComfyUI on this computer. `restart` is "
            "`requested`, or `manual` with `detail` saying why. 409 when it "
            "cannot install here."
        ),
        response_model=ComfyUIPackInstallResponse,
    )
    def install_comfyui_pack(
        request: Request,
        connection_id: Optional[str] = Query(
            None,
            max_length=64,
            description="The connection to act on; the current one when left out.",
        ),
    ):
        saved = _address(request, connection_id)
        try:
            return comfyui_pack_service.install(saved)
        except comfyui_pack_service.PackInstallRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post(
        "/comfyui/node-packs/{pack_id}/install",
        summary="Have ComfyUI-Manager install a node pack PixlStash knows",
        description=(
            "Asks the saved ComfyUI's ComfyUI-Manager to install one pack from "
            "PixlStash's own short list, at the version pinned there, then "
            "restarts ComfyUI if nothing is running or queued on it. Nothing "
            "but the id comes from the caller. `restart` is `requested`, or "
            "`manual` with `detail` saying why. 404 for a pack not on the list; "
            "409 when Manager is missing, refuses, already lists the pack or "
            "does not finish."
        ),
        response_model=ComfyUINodePackInstallResponse,
    )
    def install_node_pack(
        pack_id: str,
        request: Request,
        connection_id: Optional[str] = Query(
            None,
            max_length=64,
            description="The connection to act on; the current one when left out.",
        ),
    ):
        saved = _address(request, connection_id)
        try:
            return node_pack_install_service.install(saved, pack_id)
        except node_pack_install_service.UnknownPack as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except node_pack_install_service.PackInstallRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get(
        "/comfyui/node-packs/{pack_id}",
        summary="Whether ComfyUI offers a known node pack's nodes",
        description=(
            "`loaded` is true once the saved ComfyUI lists every node class of "
            "the pack; false while it does not, or does not answer (as while it "
            "restarts). 404 for a pack not on PixlStash's list."
        ),
        response_model=ComfyUINodePackResponse,
    )
    def get_node_pack(
        pack_id: str,
        request: Request,
        connection_id: Optional[str] = Query(
            None,
            max_length=64,
            description="The connection to act on; the current one when left out.",
        ),
    ):
        saved = _address(request, connection_id)
        try:
            return {"loaded": node_pack_install_service.loaded(saved, pack_id)}
        except node_pack_install_service.UnknownPack as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.delete(
        "/comfyui/link",
        summary="Unlink the current ComfyUI and revoke its token",
        response_model=ComfyUILinkStatus,
    )
    def unlink_comfyui(request: Request):
        server.auth.ensure_secure_when_required(request)
        user = server.auth.get_user_for_request(request)
        return comfyui_link_service.unlink(
            server, request, comfyui_connections.current_id(user)
        )

    @router.post(
        "/comfyui/probe",
        summary="Check whether ComfyUI answers at an address",
        description=(
            "Asks `GET /system_stats` at the address from this server, which is "
            "where runs are submitted from. 200 whether or not it answered: "
            "`reachable` says which and `detail` why not. `url` is the address "
            "normalised to the form `comfyui_url` is saved in. 400 for an "
            "address that is not http(s) with a host, and for one not on this "
            "computer, which is not asked."
        ),
        response_model=ComfyUIProbeResponse,
    )
    def probe_comfyui_address(
        request: Request, payload: ComfyUIProbeRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        try:
            url = require_this_computer(payload.url)
            # Asked at the address `locate` vetted, so a second lookup cannot
            # send the probe to another computer; Comfy Cloud is its own.
            where, pinned = (
                ("cloud", url)
                if comfy_cloud.is_cloud(url)
                else comfyui_link_service.locate(url)
            )
            lookup = where is None and comfyui_link_service.unresolved_detail(url)
            if lookup:
                # Not asked, and not called another computer: try again later.
                answer = {
                    "reachable": False,
                    "url": url,
                    "version": None,
                    "detail": lookup,
                    "listens_on_network": None,
                    "gpu": None,
                    "vram_mb": None,
                }
            elif where is None:
                raise ValueError(OTHER_COMPUTER_DETAIL)
            else:
                answer = probe_comfyui(pinned)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        answer["url"] = url
        answer["can_open_workflows"] = (
            comfyui_can_open_workflows(pinned.rstrip("/"))
            if answer["reachable"]
            else None
        )
        # A listed connection keeps its newest answer for the Run on menu.
        if getattr(server, "hub_engine", None) is not None:
            try:
                comfyui_connections.save(
                    server,
                    server.auth.require_user_id(request),
                    lambda user: comfyui_connections.record_probe(user, answer),
                )
            except Exception:
                logger.exception(
                    "ComfyUI at %s answered the probe (reachable=%s) but the "
                    "answer could not be noted on its connection; the Run on "
                    "menu shows the one before until the next probe.",
                    answer["url"],
                    answer["reachable"],
                )
        return answer

    def _connection_list(user) -> dict:
        return {
            "connections": [
                {
                    **e,
                    "cloud": comfy_cloud.is_cloud(e["url"]),
                    "link": comfyui_link_service.link_status(server, e["id"]),
                    "unsupported": (
                        OTHER_COMPUTER_DETAIL if on_another_computer(e["url"]) else None
                    ),
                }
                for e in comfyui_connections.read(user)
            ],
            "current": comfyui_connections.current_id(user),
        }

    @router.get(
        "/comfyui/connections",
        summary="List the ComfyUI connections",
        description=(
            "Every ComfyUI the owner can run on, with what its newest probe "
            "said and its own link key, and `current`, the one at "
            "`comfyui_url` that runs go to. Switching is a `comfyui_url` PATCH "
            "of `/users/me/config`."
        ),
        response_model=ComfyUIConnectionList,
    )
    def list_comfyui_connections(request: Request):
        server.auth.ensure_secure_when_required(request)
        return _connection_list(server.auth.get_user_for_request(request))

    @router.post(
        "/comfyui/connections",
        summary="Add a ComfyUI connection",
        description=(
            "Adds an address, normalised as `POST /comfyui/probe` does, without "
            "switching to it; an address already listed is left as it is. "
            "Nothing is asked of it. 400 for an address that is not http(s) "
            "with a host, for one not on this computer, and for Comfy Cloud's, "
            "which is connected with a key (`POST /comfyui/connections/cloud`)."
        ),
        response_model=ComfyUIConnectionList,
    )
    def add_comfyui_connection(
        request: Request, payload: ComfyUIConnectionCreate = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        try:
            url = require_this_computer(payload.url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if comfy_cloud.is_cloud(url):
            raise HTTPException(
                status_code=400,
                detail="Comfy Cloud needs an API key: use Connect Comfy Cloud.",
            )
        require_hub(server, "No hub is attached to keep ComfyUI connections in.")

        def change(user) -> bool:
            before = user.comfyui_connections
            comfyui_connections.add(user, payload.name, url)
            return user.comfyui_connections != before

        user = comfyui_connections.save(
            server, server.auth.require_user_id(request), change
        )
        return _connection_list(user)

    @router.post(
        "/comfyui/connections/cloud",
        summary="Connect Comfy Cloud",
        description=(
            "Checks the API key with Comfy Cloud, keeps it on this machine and "
            "lists Comfy Cloud as a connection that runs go to from now on. "
            "Again with another key to replace it. The key is kept in a file "
            "only this account can read, outside the library and its backups, "
            "and no route answers with it. 400 for a key Comfy Cloud does not "
            "accept, 502 when Comfy Cloud does not answer."
        ),
        response_model=ComfyUIConnectionList,
    )
    def connect_comfy_cloud(request: Request, payload: ComfyCloudConnect = Body(...)):
        server.auth.ensure_secure_when_required(request)
        require_hub(server, "No hub is attached to keep ComfyUI connections in.")
        user_id = server.auth.require_user_id(request)
        key = payload.api_key.get_secret_value().strip()
        try:
            comfy_cloud.check_key(key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except comfy_cloud.CloudRefused as exc:
            # Never Cloud's own 401: this app's client reads one as signed out.
            refused = exc.status is not None and 400 <= exc.status < 500
            raise HTTPException(
                status_code=400 if refused else 502, detail=str(exc)
            ) from exc
        with comfy_cloud.changing:
            before = comfy_cloud.read_key()
            try:
                comfy_cloud.store_key(key)
            except OSError as exc:
                logger.exception("The Comfy Cloud key could not be stored.")
                raise HTTPException(
                    status_code=500,
                    detail=f"The key could not be stored on this computer: {exc.strerror}",
                ) from exc

            def change(user) -> bool:
                comfyui_connections.add_cloud(user)
                return True

            try:
                user = comfyui_connections.save(server, user_id, change)
            except Exception:
                # No connection, so no key is left behind for one.
                try:
                    if before is None:
                        comfy_cloud.forget_key()
                    else:
                        comfy_cloud.store_key(before)
                except OSError:
                    # Logged, so what failed first is what is raised.
                    logger.exception(
                        "The Comfy Cloud connection could not be saved, and the "
                        "key file could not be put back: it holds the new key."
                    )
                    comfy_cloud_uploads.stop_uploads(comfy_cloud.read_key())
                raise
            comfy_cloud_uploads.stop_uploads(key)
        return _connection_list(user)

    @router.get(
        "/comfyui/connections/cloud/credits",
        summary="The credits left on Comfy Cloud",
        description=(
            "Asks Comfy Cloud how many credits the connected account has left. "
            "`connected: false`, and nothing is asked, when it is not "
            "connected. `credits: null` when Comfy Cloud did not say."
        ),
        response_model=ComfyCloudCredits,
    )
    def get_comfy_cloud_credits(request: Request):
        server.auth.ensure_secure_when_required(request)
        if comfy_cloud.read_key() is None:
            return ComfyCloudCredits(connected=False)
        try:
            return ComfyCloudCredits(connected=True, credits=comfy_cloud.credits_left())
        except comfy_cloud.CloudRefused as exc:
            logger.warning("The Comfy Cloud credits are not known: %s", exc)
            return ComfyCloudCredits(connected=True)

    @router.post(
        "/comfyui/connections/cloud/loras",
        summary="Upload a LoRA from the shelf to Comfy Cloud",
        description=(
            "Sends one LoRA on the model shelf to the connected Comfy Cloud "
            "account's own models and answers at once; its progress is "
            "`uploads` on `GET /workers/progress`. Only the owner's Comfy "
            "account can see it there. 404 for a digest the shelf does not "
            "have, 400 for a file that is not a .safetensors LoRA, 409 when "
            "Comfy Cloud is not connected, no copy can be read, or it is "
            "already being uploaded."
        ),
        response_model=ComfyCloudUpload,
    )
    def upload_comfy_cloud_lora(request: Request, payload: ComfyCloudLora = Body(...)):
        server.auth.ensure_secure_when_required(request)
        hub = require_hub(server, "No hub is attached, so there is no model shelf.")
        try:
            return comfy_cloud_uploads.start_upload(
                hub, payload.sha256, on_arrived=_forget_cached_object_info
            )
        except comfy_cloud_uploads.UploadRefused as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    @router.post(
        "/comfyui/connections/cloud/loras/{upload_id}/cancel",
        summary="Cancel an upload to Comfy Cloud",
        description=(
            "Stops a running upload. Nothing is added to the account, unless "
            "Comfy Cloud already had the whole file: the upload then ends as "
            "failed and says so. `cancelled: false` when none is running."
        ),
        response_model=ComfyCloudUploadCancelled,
    )
    def cancel_comfy_cloud_lora(upload_id: str, request: Request):
        server.auth.ensure_secure_when_required(request)
        return ComfyCloudUploadCancelled(
            cancelled=comfy_cloud_uploads.cancel_upload(upload_id)
        )

    def _unlink_then(request: Request, connection_id: str, then, *, kept, doing):
        """Revoke the connection's key, then run *then*, under one hold of the
        link lock. A revoke that fails is a 500 saying what was *kept*; a
        failure of *then* after the key went is logged and raised as it is."""
        try:
            return comfyui_link_service.unlink(
                server, request, connection_id, then=then
            )
        except Exception as exc:
            if not comfyui_link_service.link_record(server, connection_id):
                logger.exception(
                    "Revoked the link key of ComfyUI connection %s, then could not %s.",
                    connection_id,
                    doing,
                )
                raise
            logger.exception(
                "Could not revoke the link key of ComfyUI connection %s; %s.",
                connection_id,
                kept,
            )
            raise HTTPException(
                status_code=500,
                detail=f"The connection's key could not be revoked, so {kept}: {exc}",
            ) from exc

    @router.patch(
        "/comfyui/connections/{connection_id}",
        summary="Rename a ComfyUI connection or change its address",
        description=(
            "A new address is normalised as `POST /comfyui/probe` does and is "
            "not probed here. Moving a linked connection revokes its key first, "
            "since the key is bound to the old address; link it again at the new "
            "one. 400 for an address that is not http(s) with a host or not on "
            "this computer, 404 for no such connection, 409 when another "
            "connection has the address."
        ),
        response_model=ComfyUIConnectionList,
    )
    def update_comfyui_connection(
        connection_id: str,
        request: Request,
        payload: ComfyUIConnectionUpdate = Body(...),
    ):
        server.auth.ensure_secure_when_required(request)
        require_hub(server, "No hub is attached to keep ComfyUI connections in.")
        if payload.name is not None and not payload.name.strip():
            raise HTTPException(status_code=400, detail="A name cannot be blank.")
        url = None
        if payload.url is not None:
            try:
                url = require_this_computer(payload.url)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        user = server.auth.get_user_for_request(request)
        before = _connection_or_404(user, connection_id)

        def change(user) -> bool:
            renamed = payload.name is not None and comfyui_connections.rename(
                user, connection_id, payload.name
            )
            moved = url is not None and comfyui_connections.set_address(
                user, connection_id, url
            )
            return renamed or moved

        # Tried on a copy first, so a refused change revokes no key.
        trial = User(**user.model_dump())
        try:
            change(trial)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        user_id = server.auth.require_user_id(request)
        if _connection_or_404(trial, connection_id)["url"] != before["url"]:
            # Revoked and moved under one hold of the link lock, so a link
            # waiting on it finds the new address and not a key's old one.
            user = _unlink_then(
                request,
                connection_id,
                lambda: comfyui_connections.save(server, user_id, change),
                kept="its address was not changed",
                doing="move it",
            )
        else:
            user = comfyui_connections.save(server, user_id, change)
        return _connection_list(user)

    @router.delete(
        "/comfyui/connections/{connection_id}",
        summary="Remove a ComfyUI connection, revoking its key",
        description=(
            "Comfy Cloud's API key is deleted with it. "
            "A linked connection's key is revoked first; if that fails the "
            "connection stays (500). Clearing the key from ComfyUI's settings "
            "is best effort. Removing the current connection hands runs to the "
            "first one left. 404 for no such connection."
        ),
        response_model=ComfyUIConnectionList,
    )
    def remove_comfyui_connection(connection_id: str, request: Request):
        server.auth.ensure_secure_when_required(request)
        require_hub(server, "No hub is attached to keep ComfyUI connections in.")
        with comfy_cloud.changing:
            connection = _connection_or_404(
                server.auth.get_user_for_request(request), connection_id
            )
            user_id = server.auth.require_user_id(request)
            on_cloud = comfy_cloud.is_cloud(connection["url"])
            before = comfy_cloud.read_key() if on_cloud else None
            if on_cloud:
                # First, so a key that cannot be deleted keeps its row, where the
                # owner can see it and try again.
                try:
                    comfy_cloud.forget_key()
                except OSError as exc:
                    logger.exception("The Comfy Cloud key could not be deleted.")
                    raise HTTPException(
                        status_code=500,
                        detail=(
                            "The API key could not be deleted, so the connection was "
                            f"kept: {exc.strerror}"
                        ),
                    ) from exc

            def drop():
                return comfyui_connections.save(
                    server,
                    user_id,
                    lambda user: comfyui_connections.remove(user, connection_id),
                )

            # Revoked and removed under one hold of the link lock, so a link
            # waiting on it cannot record a key for the removed connection.
            try:
                user = _unlink_then(
                    request, connection_id, drop, kept="it was kept", doing="remove it"
                )
            except Exception:
                # The connection stays, so its key does. One put back for a row
                # that did go is deleted at the next start-up.
                if before is not None:
                    try:
                        comfy_cloud.store_key(before)
                    except OSError:
                        # Logged, so what failed first is what is raised.
                        logger.exception(
                            "Comfy Cloud could not be removed, and its key could "
                            "not be put back: it has to be connected again."
                        )
                        comfy_cloud_uploads.stop_uploads(None)
                raise
            if on_cloud:
                comfy_cloud_uploads.stop_uploads(None)
        return _connection_list(user)

    @router.post(
        "/comfyui/connections/{connection_id}/link",
        summary="Link one ComfyUI connection with its own ComfyUI-only key",
        description=(
            "`POST /comfyui/link` for this connection at its own address, "
            "current or not. Only this connection's earlier key is replaced; "
            "every other connection keeps its own. 404 for no such connection."
        ),
        response_model=ComfyUILinkResponse,
    )
    def link_comfyui_connection(connection_id: str, request: Request):
        server.auth.ensure_secure_when_required(request)
        connection = _connection_or_404(
            server.auth.get_user_for_request(request), connection_id
        )
        reply = comfyui_link_service.link(server, request, connection)
        reply["can_install_pack"] = _can_install_pack(connection["url"])
        return reply

    @router.delete(
        "/comfyui/connections/{connection_id}/link",
        summary="Unlink one ComfyUI connection and revoke its key",
        response_model=ComfyUILinkStatus,
    )
    def unlink_comfyui_connection(connection_id: str, request: Request):
        server.auth.ensure_secure_when_required(request)
        _connection_or_404(server.auth.get_user_for_request(request), connection_id)
        return comfyui_link_service.unlink(server, request, connection_id)

    @router.post(
        "/comfyui/workflows/{workflow_name}/card",
        summary="Make a built-in workflow a manual workflow",
        description=(
            "Stores a workflow PixlStash ships as a manual workflow "
            "and returns its id so the Run popup can open on it. Start-up "
            "lists every built-in once by itself; this is the explicit way "
            "back for one the owner removed. Idempotent: a file already made "
            "a workflow answers that workflow, while it lives. A user file "
            "is not a built-in (404): data step 7 already made it a workflow."
        ),
        response_model=ComfyUIWorkflowCardResponse,
        responses={
            404: {"description": "No stored workflow has this name."},
            409: {"description": "The file is not a workflow PixlStash can store."},
            503: {"description": "No hub is attached."},
        },
    )
    def card_for_comfyui_workflow(request: Request, workflow_name: str):
        hub = require_hub(server, "The workflow library is not open.")
        name = _normalize_workflow_name(workflow_name)
        path = _builtin_path(name)
        if path is None:
            # Built-ins only: a user file is a manual workflow already (data
            # step 7), and one its owner deleted must not come back as one.
            raise HTTPException(
                status_code=404, detail="No built-in workflow has this name."
            )
        with workflow_inbox.INBOX_LOCK:
            workflow_id = workflow_origin.stored_at(
                hub, workflow_origin.BUILTIN_ORIGIN, name
            )
            if workflow_id is None:
                try:
                    workflow_id = store_builtin_workflow(hub, name, path)
                except (NotAWorkflowError, RecursionError, ValueError, OSError) as exc:
                    logger.warning(
                        "Stored workflow %s cannot be a manual workflow: %s",
                        name,
                        exc,
                    )
                    raise HTTPException(
                        status_code=409,
                        detail=f"PixlStash could not store the workflow {name}.",
                    ) from exc
                announce_changed_workflows(
                    server,
                    [workflow_id],
                    "imported",
                    origin_client_id=getattr(request.state, "origin_client_id", None),
                )
        return {"name": name, "workflow_id": workflow_id}

    # ── Templates from the owner's ComfyUI (#2000) ──────────────────────────

    def _template_listing(request: Request, *, refresh: bool = False):
        """``(comfyui_url, listing, detail)``.

        With no ComfyUI answering, the listing is the copy PixlStash ships
        and *detail* says why; otherwise *detail* is ``None``.
        """
        comfyui_url = _comfyui_url(server.auth.get_user_for_request(request))
        # Only to say which packs loaded, so the minute-old map is enough.
        object_info = _read_object_info(comfyui_url, cached=True)[0]
        try:
            # No map means ComfyUI may have stopped since its listing was
            # kept, so it is asked again rather than trusted for ten minutes:
            # a kept listing would send every graph and picture read to an
            # address nothing answers on.
            listing = comfyui_templates.read_listing(
                comfyui_url, object_info, refresh=refresh or object_info is None
            )
        except comfyui_templates.TemplatesUnavailable as exc:
            logger.info(
                "[comfyui] No templates from ComfyUI at %s, so the shipped "
                "ones are listed: %s",
                comfyui_url,
                exc,
            )
            return (
                comfyui_url,
                comfyui_templates.bundled_listing(),
                f"Nothing is answering for templates at {comfyui_url}.",
            )
        return comfyui_url, listing, None

    def _listed_template(request: Request, module: str, name: str):
        """``(base_url, template)`` for one the list holds, else a 404.

        *base_url* is ``None`` for the shipped copy. Only a listed template
        is fetched, so a name is never a path the caller made up.
        """
        comfyui_url, listing, _detail = _template_listing(request)
        template = listing.find(module, name)
        if template is None:
            raise HTTPException(
                status_code=404,
                detail="Your ComfyUI does not list that template.",
            )
        return (None if listing.bundled else comfyui_url), template

    @router.get(
        "/comfyui/templates",
        summary="The workflow templates the owner's ComfyUI serves",
        description=(
            "Every template the configured ComfyUI serves: its own "
            "(`templates/index.json`) and those of its custom-node packs "
            "(`/api/workflow_templates`), each with the files its loaders "
            "name (`properties.models`, subgraphs included) and whether the "
            "shelf holds each, matched by file name. Read live from ComfyUI "
            "and kept for ten minutes per address; `refresh` reads it again. "
            "Always 200. With no ComfyUI answering, `reachable` is false, "
            "`detail` says why, and the list is the copy of ComfyUI's own "
            "templates PixlStash ships (those that download files). Nothing "
            "is stored."
        ),
        response_model=ComfyUITemplateList,
    )
    def list_comfyui_templates(
        request: Request,
        refresh: bool = Query(False, description="Read ComfyUI again now."),
    ):
        comfyui_url, listing, detail = _template_listing(request, refresh=refresh)
        hub = getattr(server, "hub", None)
        present = comfyui_templates.present_file_names(hub) if hub else set()
        return {
            "comfyui_url": comfyui_url,
            "reachable": detail is None,
            "detail": detail,
            "templates": [
                {
                    "key": template.key,
                    "module": template.module,
                    "name": template.name,
                    "source": template.source,
                    "pack_loaded": template.pack_loaded,
                    "title": template.title,
                    "description": template.description,
                    "category": template.category,
                    "categories": template.categories,
                    "media_type": template.media_type,
                    "tags": template.tags,
                    "model_names": template.model_names,
                    "date": template.date,
                    "usage": template.usage,
                    "size": template.size,
                    "tutorial_url": template.tutorial_url,
                    "providers": template.providers,
                    "thumbnail": template.module != comfyui_templates.BUILTIN_MODULE
                    or template.thumbnail_ext is not None,
                    "files": [
                        {
                            "name": item.name,
                            "directory": item.directory,
                            "url": item.url,
                            "present": normalized_filename(item.name) in present,
                            # The live listing's own link too, where it is
                            # one `start_download` would take from it.
                            "downloadable": download_source(item.name) is not None
                            or (
                                not listing.bundled
                                and trusted_live_link(item.name, item.url)
                            ),
                        }
                        for item in template.files
                    ],
                }
                for template in listing.templates
            ],
        }

    @router.get(
        "/comfyui/templates/thumbnail",
        summary="A template's picture, from the owner's ComfyUI",
        description=(
            "The picture ComfyUI serves for one template "
            "`GET /comfyui/templates` lists, passed through so the app never "
            "asks ComfyUI itself; for a shipped one, the picture ComfyUI's "
            "template repository on GitHub serves. 404 when there is none."
        ),
        response_class=Response,
        responses={
            200: {"content": {"image/webp": {}, "image/png": {}, "image/jpeg": {}}},
            404: {"description": "No such template, or it has no picture."},
            503: {"description": "ComfyUI is not answering."},
        },
    )
    def comfyui_template_thumbnail(
        request: Request,
        module: str = Query(..., min_length=1, max_length=200),
        name: str = Query(..., min_length=1, max_length=300),
    ):
        comfyui_url, template = _listed_template(request, module, name)
        try:
            content, media_type = comfyui_templates.fetch_thumbnail(
                comfyui_url, template
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(
            content=content,
            media_type=media_type,
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post(
        "/comfyui/templates/add",
        summary="Make workflows of ComfyUI templates",
        description=(
            "Stores each template as a new manual workflow named after it, "
            "read from the owner's ComfyUI now, or from the copy PixlStash "
            "ships while none answers. Where PixlStash can convert its editor "
            "graph against ComfyUI's node list it is stored with that "
            "conversion and runs like any imported workflow. Where it cannot, "
            "or ComfyUI did not list its nodes, it is a **draft** (`draft`, "
            "with the converter's `problems`), converted the next time it is "
            "run or opened with ComfyUI answering. A template that cannot be "
            "read is named in `failed`; the rest are still stored."
        ),
        response_model=ComfyUITemplatesAddResponse,
        responses={503: {"description": "No hub is attached. Nothing is stored."}},
    )
    def add_comfyui_templates(
        request: Request, payload: ComfyUITemplatesAddRequest = Body(...)
    ):
        hub = require_hub(server, "The workflow library is not open.")
        comfyui_url, listing, _detail = _template_listing(request)
        base_url = None if listing.bundled else comfyui_url
        # Fresh, not the minute-old map: whether it runs is decided here.
        # Without it each is a draft, which converts the next time it is run
        # or opened with ComfyUI answering (`converted_manual_document`).
        object_info, error = _read_object_info(comfyui_url)
        if object_info is None:
            logger.info(
                "[comfyui] ComfyUI at %s did not list its nodes, so templates "
                "are added as drafts: %s",
                comfyui_url,
                error,
            )
        added, failed = [], []
        for ref in payload.templates:
            template = listing.find(ref.module, ref.name)
            if template is None:
                failed.append(
                    {
                        "module": ref.module,
                        "name": ref.name,
                        "detail": "Your ComfyUI does not list that template.",
                    }
                )
                continue
            try:
                graph = comfyui_templates.fetch_graph(base_url, template)
                if object_info is None:
                    converted = None
                    problems = [
                        f"ComfyUI at {comfyui_url} was not answering, so it "
                        "is a draft until it is opened with ComfyUI running."
                    ]
                else:
                    converted, problems = convert_ui_graph_to_api(graph, object_info)
                draft = converted is None
                workflow_id = store_manual_workflow(
                    hub,
                    template.title,
                    graph,
                    "import",
                    api_document=converted,
                    # A draft is a draft by this row; a converted one is an
                    # imported workflow like any other, and keeps nothing.
                    record=(
                        workflow_origin.TEMPLATE_ORIGIN,
                        f"{template.key}/{uuid.uuid4().hex}",
                        None,
                        None,
                    )
                    if draft
                    else None,
                )
            except comfyui_templates.TemplatesUnavailable as exc:
                logger.info("Template %s will not read: %s", template.key, exc)
                failed.append(
                    {
                        "module": ref.module,
                        "name": ref.name,
                        "detail": "Your ComfyUI did not hand over that template.",
                    }
                )
                continue
            except (NotAWorkflowError, WorkflowFileTooLarge) as exc:
                logger.warning("Template %s cannot be stored: %s", template.key, exc)
                failed.append(
                    {
                        "module": ref.module,
                        "name": ref.name,
                        "detail": f"PixlStash cannot store that template: {exc}",
                    }
                )
                continue
            except (RecursionError, sqlite3.Error) as exc:
                # Internal errors: logged, not echoed to the caller.
                logger.warning("Template %s cannot be stored: %s", template.key, exc)
                failed.append(
                    {
                        "module": ref.module,
                        "name": ref.name,
                        "detail": "PixlStash cannot store that template.",
                    }
                )
                continue
            keep_template_thumbnail(hub, base_url, template, workflow_id)
            logger.info(
                "Stored template %s as %s workflow %s.",
                template.key,
                "draft" if draft else "runnable",
                workflow_id,
            )
            added.append(
                {
                    "module": template.module,
                    "name": template.name,
                    "workflow_id": workflow_id,
                    "title": template.title,
                    "draft": draft,
                    "problems": problems if draft else [],
                }
            )
        if added:
            announce_changed_workflows(
                server,
                [entry["workflow_id"] for entry in added],
                "imported",
                origin_client_id=getattr(request.state, "origin_client_id", None),
            )
        return {"added": added, "failed": failed}

    @router.post(
        "/comfyui/abort",
        include_in_schema=False,
        summary="Abort ComfyUI execution",
        description="Interrupts the currently running ComfyUI prompt and clears the pending queue.",
        response_model=ComfyUIAbortResponse,
    )
    async def abort_comfyui(request: Request):
        user = server.auth.get_user_for_request(request)
        comfyui_url = _comfyui_url(user)
        result = _comfyui_abort(comfyui_url)
        return {"status": "success", **result}

    @router.post(
        "/comfyui/workflows/import",
        include_in_schema=False,
        summary="Import ComfyUI workflow",
        description=(
            "Stores a workflow JSON, UI or API format, as a new manual "
            "workflow named `name` (a document still carrying placeholder "
            "tokens is stored with them migrated to bindings). No file is "
            "written. A document whose runnable graph is already a manual "
            "workflow's saved graph (the same nodes, values and links, "
            "whatever the layout) is refused with 409 naming that workflow. "
            "A document not shaped like a ComfyUI workflow is refused with 400."
        ),
        response_model=ComfyUIWorkflowImportResponse,
        responses={
            409: {
                "description": "Already in the library: `detail` is "
                "`{code: workflow_exists, message, workflow_id, name, hidden}`."
            },
        },
    )
    def import_comfyui_workflow(request: Request, payload: dict = Body(...)):
        name = _normalize_workflow_name(payload.get("name"))
        if not name:
            raise HTTPException(status_code=400, detail="name is required")
        workflow = payload.get("workflow")
        if not isinstance(workflow, dict):
            raise HTTPException(
                status_code=400, detail="workflow must be a JSON object"
            )
        hub = require_hub(server, "The workflow library is not open.")
        try:
            check_comfy_workflow(workflow)
            existing = manual_workflow_running(
                hub,
                workflow_bindings.runnable_identity(
                    workflow_bindings.migrate_placeholders(workflow)[0]
                ),
                getattr(server.vault, "library_uuid", None),
            )
            if existing is not None:
                logger.info(
                    "Refused importing %s: it is workflow %s (%s) already.",
                    name,
                    existing["workflow_id"],
                    existing["name"],
                )
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "workflow_exists",
                        "message": f"This workflow is already here as "
                        f"{existing['name'] or 'an unnamed workflow'}.",
                        **existing,
                    },
                )
            # ponytail: two imports of one file at the same instant can both
            # pass the check; a lock or a stored identity column if that bites.
            workflow_id = store_manual_workflow(hub, _stem(name), workflow, "import")
        except WorkflowFileTooLarge as exc:
            logger.warning("Refused importing %s: %s", name, exc)
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except NotAWorkflowError as exc:
            logger.warning("Refused importing %s: %s", name, exc)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RecursionError as exc:
            logger.warning("Refused a workflow import that nests too deeply: %s", exc)
            raise HTTPException(
                status_code=400, detail="Workflow JSON nests too deeply"
            ) from exc
        announce_changed_workflows(
            server,
            [workflow_id],
            "imported",
            origin_client_id=getattr(request.state, "origin_client_id", None),
        )
        return {
            "status": "success",
            "name": _stem(name),
            "matched": False,
            "workflow_id": workflow_id,
        }

    @router.post(
        "/comfyui/workflows/convert",
        summary="Store ComfyUI's API conversion of an editor-format workflow",
        description=(
            "Takes what ComfyUI's own `graphToPrompt` returns for the workflow "
            "open on its canvas - `workflow` (editor format) and `output` (API "
            "format) - and stores the API graph on every manual workflow whose "
            "document is that editor workflow. A workflow not stored yet is "
            "stored first, as an import would. Such a workflow then runs and "
            "takes parameters from the API graph. Sent by the "
            "ComfyUI-PixlStash node's *Export to PixlStash* command, one "
            "workflow at a time. It is never a version of another workflow. "
            "A LoRA attached to a person is no part of a workflow: it is "
            "taken out of the graph that is stored, the loader for picking "
            "people comes off, and `left_out` names each one and whose it is."
        ),
        response_model=ComfyUIWorkflowConvertResponse,
        responses={
            400: {"description": "Not an editor workflow and its API graph."},
            503: {"description": "No hub is attached."},
        },
    )
    def convert_comfyui_workflow(request: Request, payload: dict = Body(...)):
        workflow = payload.get("workflow")
        output = payload.get("output")
        if not isinstance(workflow, dict) or api_graph(workflow) is not None:
            raise HTTPException(
                status_code=400, detail="workflow must be an editor-format workflow"
            )
        # The envelope an embedded prompt chunk comes in is unwrapped, so the
        # stored graph never wraps a second one.
        if isinstance(output, dict) and isinstance(output.get("prompt"), dict):
            output = output["prompt"]
        try:
            check_comfy_workflow(output)
            check_comfy_workflow(workflow)
        except NotAWorkflowError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if api_graph(output) is None:
            raise HTTPException(
                status_code=400, detail="output must be an API-format graph"
            )
        hub = require_hub(server, "The workflow library is not open.")
        name = _stem(payload.get("name") or "workflow")
        # Rule 4 of #1846, as for a graph saved over a workflow: whose LoRAs
        # the graph loads is said, and the loader for picking people comes
        # off where nobody is left in it.
        try:
            # Before anything walks it: the cap is what bounds the work.
            _within_the_cap(output)
            # Rule 4 of #1846, as for a graph saved over a workflow: a
            # person's LoRA is taken out of the graph that is stored, row by
            # row, and the loader for picking people comes off with nobody
            # left in it. Best effort where the save refuses: one that cannot
            # be taken out (ComfyUI not answering for the loader's wiring) is
            # stored as sent, named like the rest, and left out by every read.
            left_out = people_loras_in(hub, server.vault, api_graph(output))
            output = deepcopy(output)
            if left_out:
                user = server.auth.get_user_for_request(request)
                object_info = _read_object_info(_comfyui_url(user), cached=True)[0]
                _taken, kept_in = take_out_person_loras(
                    api_graph(output),
                    [(entry["node_id"], entry["field"]) for entry in left_out],
                    object_info,
                )
                for entry in kept_in:
                    logger.info(
                        "An exported workflow keeps a person's LoRA in node %s "
                        "of its stored graph; reads leave it out: %s",
                        entry.get("node_id"),
                        entry.get("message"),
                    )
            # The editor document goes without the picks too, including
            # a bypassed or muted node that is absent from the API graph.
            people = set(lora_owners(server.vault))
            by_name = adapter_digest_index(hub)[0] if people else {}
            workflow = without_peoples_picks(
                workflow,
                people,
                filenames={
                    name for name, digests in by_name.items() if digests & people
                },
            )
            take_out_empty_adapter_loaders(api_graph(output))
            migrated, _ = workflow_bindings.migrate_placeholders(workflow)
            canonical = workflow_bindings.canonical(migrated)
            matched = manual_documents_holding(hub, canonical)
            if matched:
                # Re-checked inside the write: a save may have made a new
                # version between the match and here.
                matched = (
                    set_manual_api_document(hub, matched, output, canonical) or matched
                )
                workflow_id = matched[0]
                # Deleted since it matched: keep the derived name.
                found = find_workflow(hub, workflow_id)
                name = (found.name if found else None) or name
            else:
                workflow_id = store_manual_workflow(
                    hub, name, workflow, "import", api_document=output
                )
        except WorkflowFileTooLarge as exc:
            logger.warning("Refused a conversion of %s: %s", name, exc)
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except RecursionError as exc:
            logger.warning("Refused a conversion that nests too deeply: %s", exc)
            raise HTTPException(
                status_code=400, detail="Workflow JSON nests too deeply"
            ) from exc
        logger.info("Stored ComfyUI's conversion of %s on %s.", name, workflow_id)
        announce_changed_workflows(
            server,
            matched or [workflow_id],
            "imported",
            origin_client_id=getattr(request.state, "origin_client_id", None),
        )
        return {
            "name": name,
            "matched": bool(matched),
            "workflow_id": workflow_id,
            "left_out": left_out,
        }

    @router.get(
        "/comfyui/pictures/{picture_id}/workflow",
        summary="Get the displayable ComfyUI workflow for a picture",
        description=(
            "The graph a picture carries, for SHOWING: the UI `workflow` chunk "
            "when the file has one, which is the format the ComfyUI editor "
            "opens and the only one worth copying back into it. Falls back to "
            "the `prompt` chunk for a file that carries nothing else (#628).\n\n"
            "**This is not the recipe read.** What a picture was made with - "
            "prompts, models with their strengths, settings, seed, the shelf "
            "rows and the resolution lock - is "
            "`GET /comfyui/pictures/{picture_id}/recipe`, which reads the graph "
            "that actually executed and answers for A1111 pictures too. This "
            "route exists for the bytes."
        ),
        response_model=ComfyUIPictureWorkflowResponse,
    )
    def get_picture_comfyui_workflow(request: Request, picture_id: str):
        if request_requires_metadata_strip(request):
            raise HTTPException(status_code=403, detail=GENERATION_DATA_REFUSAL)
        try:
            pic_id = int(picture_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid picture id")

        embedded_metadata = _read_embedded_metadata(server, pic_id, request)
        workflow_info = extract_comfy_workflow_info(embedded_metadata)
        if not workflow_info:
            raise HTTPException(
                status_code=404,
                detail="No ComfyUI workflow found in picture metadata",
            )
        return workflow_info

    @router.get(
        "/comfyui/pictures/{picture_id}/recipe",
        summary="Get the replayable ComfyUI recipe for a picture",
        description=(
            "Reports whether a picture carries a replayable recipe - the "
            "embedded API-format `prompt` chunk, i.e. the graph the ComfyUI "
            "server actually executed - and pre-flights it against the target "
            "ComfyUI's /object_info. A picture carrying only the editor "
            "`workflow` chunk is converted to an API prompt against that same "
            "/object_info and answers exactly like one that carried the API "
            "chunk, with `converted_from_editor_graph: true`; a graph that "
            "cannot be rebuilt exactly is NOT approximated, and answers "
            '`available: false` with `reason: "editor_graph"`, its prompt and '
            "models still filled in and `conversion_problems` naming what "
            "could not be read. That conversion needs /object_info, so it is "
            "the one case where `preflight=false` still reads ComfyUI (from a "
            "one-minute cache). "
            "A picture with no graph but with A1111 infotext answers from that "
            'instead, as `source: "a1111"` with `available: false`: its recipe '
            "is readable but not submittable to ComfyUI. "
            '`available: false` with `reason: "no_prompt_chunk"` is the normal '
            "answer for imported photos and stripped files, not an "
            "error. A `preflight` with `checked: false` means ComfyUI could not "
            "be reached, not that the recipe passed. A token that is not the "
            "owner's is answered from the file alone: ComfyUI is not asked, "
            "`preflight.checked` is false, and an editor-graph picture answers "
            '`reason: "comfyui_unreachable"`.'
        ),
        response_model=ComfyUIPictureRecipeResponse,
    )
    def get_picture_comfyui_recipe(
        request: Request,
        picture_id: str,
        preflight: bool = Query(
            True,
            description=(
                "False skips the ComfyUI `/object_info` read, so the answer "
                "costs one file read and no network. The lightbox's Recipe tab "
                "uses it: it re-reads on every filmstrip step, and a round-trip "
                "per arrow-key is not affordable. `preflight.checked` is then "
                "false, which already means the question was not asked - never "
                "that the recipe passed."
            ),
        ),
    ):
        if request_requires_metadata_strip(request):
            raise HTTPException(status_code=403, detail=GENERATION_DATA_REFUSAL)
        try:
            pic_id = int(picture_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid picture id")

        embedded_metadata = _read_embedded_metadata(server, pic_id, request)
        prompt_graph = find_comfy_api_prompt(embedded_metadata)
        user = server.auth.get_user_for_request(request)
        comfyui_url = _comfyui_url(user)
        owner = server.auth.is_unscoped_owner_request(request)

        def read_object_info(cached: bool = False) -> tuple[dict | None, str | None]:
            # What the owner's ComfyUI lists says which of the graph's nodes
            # and models it lacks, and its failure names its address; a share
            # link reading this route is told neither, so only the owner's
            # read asks it.
            if not owner:
                return None, "ComfyUI is asked only for the library's owner"
            return _read_object_info(comfyui_url, cached=cached)

        object_info: dict | None = None
        object_info_error: str | None = None
        editor_graph = None
        conversion_problems: list[str] = []
        from_editor_graph = False
        if not prompt_graph:
            # No API chunk is not the end of the question. The editor graph is
            # the same workflow in the frontend's own serialisation, and
            # ComfyUI's /object_info says how to read it - so it is converted
            # here rather than declared unreadable.
            #
            # **This is the one case `preflight=false` still costs a round
            # trip**, because without the map there is nothing to report at
            # all, not merely nothing to judge. The map is reused for a minute
            # so walking the filmstrip does not re-fetch several megabytes per
            # arrow key.
            editor_graph = find_comfy_workflow(embedded_metadata)
            if is_ui_graph(editor_graph):
                object_info, object_info_error = read_object_info(cached=True)
                prompt_graph, conversion_problems = convert_ui_graph_to_api(
                    editor_graph, object_info
                )
                from_editor_graph = prompt_graph is not None
        if not prompt_graph:
            if is_ui_graph(editor_graph):
                source_is_imported, source_label = _picture_source_origin(
                    server, pic_id
                )
                payload = _editor_graph_recipe_payload(
                    editor_graph, conversion_problems
                )
                return {
                    **payload,
                    "source_is_imported": source_is_imported,
                    "source_label": source_label,
                    **_picture_workflow(server, pic_id),
                    **_recipe_extras(server, request, pic_id, None, payload),
                    # After the extras on purpose: it replaces the stored
                    # column, which describes a different reading of this file.
                    "topology_hash": _editor_graph_topology(None, editor_graph),
                }
            # An A1111 picture carries its recipe as text, and the same fields
            # can be read off it.
            a1111 = reduce_a1111(embedded_metadata)
            if a1111 is None:
                return {"available": False, "reason": "no_prompt_chunk"}
            source_is_imported, source_label = _picture_source_origin(server, pic_id)
            payload = _a1111_recipe_payload(a1111)
            return {
                **payload,
                "source_is_imported": source_is_imported,
                "source_label": source_label,
                **_picture_workflow(server, pic_id),
                **_recipe_extras(server, request, pic_id, None, payload),
            }

        graph = sanitize_prompt_graph(prompt_graph)
        gen_info = extract_generation_info(graph)
        extras = extract_recipe_extras(graph)
        stats = summarize_comfy_workflow(graph)
        if not from_editor_graph:
            object_info, object_info_error = (
                read_object_info()
                if preflight
                else (None, "the pre-flight was not asked for")
            )
        # **A map read to REBUILD a graph does not become a pre-flight.** The
        # editor branch above reads `/object_info` whether or not the flag asked
        # for it, and from a cache up to a minute old; judging the graph against
        # that would answer `checked: true` on a request that asked for no check
        # and hand the reader a verdict about a ComfyUI that may have changed.
        # `preflight=false` keeps meaning "the question was not asked".
        judged_against = object_info if preflight else None
        judged_error = (
            object_info_error if preflight else "the pre-flight was not asked for"
        )
        preflight, seed_targets = _inspect_graph(graph, judged_against, judged_error)
        source_is_imported, source_label = _picture_source_origin(server, pic_id)
        # A ComfyUI-PixlStash node that may not run in a variant of this
        # picture (#1521): the picture loader would not read this picture, a
        # checkpoint loader names another hub's shelf row, and a loader's
        # project, set or character must be one this library has. A picture
        # or checkpoint id that says it is this library's or this shelf's is
        # one (#1912): what a graph opened in ComfyUI from here holds. The run
        # swaps a saver for SaveImage, so it is judged as swapped. Reported
        # here so the dialog can say so before the user commits to a run, and
        # offer the workflow to paste into ComfyUI instead.
        #
        # Only the unscoped owner has the ids looked up: this route serves
        # share links, and an answer that depends on whether project N exists
        # would tell one about projects outside its scope (#708's class). A
        # scoped reader is told every id is unchecked, and cannot run it anyway.
        as_run = json.loads(json.dumps(graph))
        swap_pixlstash_savers(as_run)
        refused_nodes = pixlstash_node_refusals(
            as_run,
            library_ids=(
                read_library_ids(server.vault, library_ids_named(as_run))
                if owner
                else {}
            ),
            library_uuid=getattr(server.vault, "library_uuid", None) if owner else None,
            # Made the first time it is read, so only where a loader asks.
            shelf_uuid=(
                shelf_uuid(server.hub)
                if owner
                and any(
                    isinstance(node, dict)
                    and node.get("class_type") == PIXLSTASH_CHECKPOINT_LOADER
                    for node in as_run.values()
                )
                else None
            ),
        )
        has_pixlstash_nodes = bool(refused_nodes)
        return {
            # "Same workflow, new seed" is only a meaningful offer when there
            # IS a seed to change. Without one the re-run is byte-identical,
            # the import dedupes it on pixel_sha, and the user sees nothing
            # happen at all - so report it as unavailable, with the reason.
            "available": bool(seed_targets) and not has_pixlstash_nodes,
            "reason": (
                "pixlstash_nodes"
                if has_pixlstash_nodes
                else (None if seed_targets else "no_seed_input")
            ),
            # Which nodes, and why, in the run pre-flight's shape.
            "pixlstash_nodes": refused_nodes,
            "source": "comfyui",
            # Named for the chunk it came out of, because the two are not
            # equally trustworthy: the API chunk is what ComfyUI executed, the
            # editor one is what PixlStash rebuilt from the editor's view.
            "summary": (
                f"Editor Workflow · {stats['node_count']} nodes"
                if from_editor_graph
                else f"API Workflow · {stats['node_count']} nodes"
            ),
            "converted_from_editor_graph": from_editor_graph,
            "positive_prompt": gen_info["positive_prompt"],
            "prompt_assist": gen_info.get("prompt_assist"),
            "negative_prompt": extras["negative_prompt"],
            "settings": extras["settings"],
            # The workflow this picture's variant is in, in a form the
            # owner-only workflow routes can be asked about: `auto:<digest>`
            # or a manual group's uuid. No filename, no prompt, no pixels.
            # The digest is of this graph's own shape and its base models'
            # families, which this same token can already read whole from the
            # `/workflow` sibling; a manual id is a random uuid and says only
            # that the owner grouped it with others.
            **_picture_workflow(server, pic_id),
            **_recipe_extras(server, request, pic_id, graph),
            # A rebuilt graph is keyed from the rebuild, not from the column
            # the extraction pass wrote about a chunk this picture does not
            # have. Placed after the extras so it replaces theirs.
            **(
                {"topology_hash": _editor_graph_topology(graph, editor_graph)}
                if from_editor_graph
                else {}
            ),
            "seed": gen_info["seed"],
            # The seed as text as well as a number: ComfyUI draws seeds up to
            # 2**64-1 and a JavaScript Number loses digits above 2**53, so a
            # client rendering `seed` prints the wrong one about half the time.
            "seed_text": (None if gen_info["seed"] is None else str(gen_info["seed"])),
            "models": gen_info["models"],
            "loras": gen_info["loras"],
            "node_count": stats["node_count"],
            # The consent disclosure: what will actually run, and whether the
            # file that carries it came from outside. See R3 in
            # docs/reviews/v1.9-authz-signoff.md.
            "node_classes": collect_node_classes(graph),
            "node_class_counts": dict(
                sorted(
                    Counter(
                        node["class_type"]
                        for node in graph.values()
                        if isinstance(node, dict)
                        and isinstance(node.get("class_type"), str)
                        and node["class_type"]
                    ).items(),
                    # The order `node_classes` uses.
                    key=lambda item: item[0].lower(),
                )
            ),
            "source_is_imported": source_is_imported,
            "source_label": source_label,
            "seed_inputs": seed_targets,
            "lora_slots": detect_lora_targets(graph),
            "lora_insertion": _describe_lora_insertion(
                graph, object_info, object_info_error
            ),
            # Judged, like the pre-flight, only when it was asked for: the
            # editor branch's cached map must not answer a preflight=false read.
            "lora_chain": _describe_lora_chain(graph, judged_against, judged_error),
            "preflight": preflight,
        }

    return router
