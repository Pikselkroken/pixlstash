"""A LoRA on the owner's shelf, sent to their Comfy Cloud model library.

Comfy Cloud loads none of the owner's files, so a LoRA they trained runs there
only once it is in their library. :func:`start_upload` sends one, when the owner
asks for it: Cloud names a signed address on its storage host, the file is put
there without the API key, and Cloud is told to take it in. After that
``comfy_cloud.own_models`` lists it, and a run loads it by name.

**The request names a digest, never a path**: the file is looked up on the
shelf, and none of it leaves until the open file has that digest. It is digested
again as it is sent, and an upload that was written to meanwhile is never
completed, so it is not added to the library.

**An upload is one account's.** It keeps the key it started with, and
:func:`stop_uploads` ends it when that key is replaced or deleted.

One thread per upload, followed in memory, as ``services/model_downloads``
follows a download. :func:`live_uploads` is ``uploads`` on
``GET /workers/progress``.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from typing import Callable, Optional

from pixlstash.hub.db import HubDatabase
from pixlstash.pixl_logging import get_logger
from pixlstash.services import comfy_cloud
from pixlstash.services.model_folder_scanner import FILE_ADAPTER, FILE_UNKNOWN
from pixlstash.services.model_folder_scanner import STATE_PRESENT, STATE_REMOVED
from pixlstash.services.model_shelf_service import (
    fetch_locations,
    fetch_model_by_hash,
)
from pixlstash.utils.path_utils import path_is_within

logger = get_logger(__name__)

STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

LORA_FOLDER = "loras"
# The one format Cloud takes: a pickle can run code when it is loaded.
SUFFIX = ".safetensors"
# Long enough for a client on the idle 5 s poll to see the ending twice.
FINISHED_KEEP_SECONDS = 30

_uploads: dict[str, dict] = {}
_lock = threading.Lock()


_CHANGED = (
    "The file has changed since PixlStash last read it, so it was not added to "
    "Comfy Cloud."
)


class UploadRefused(ValueError):
    """The upload was refused before a byte was sent."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class _Cancelled(Exception):
    """The owner cancelled the upload."""


class _Reader:
    """The file as it is sent: counted, digested, and stopped by a cancel.

    It gives out the size it was opened with and no more, which is the size
    Cloud was told.
    """

    def __init__(self, handle, entry: dict) -> None:
        self._handle, self._entry = handle, entry
        self.digest = hashlib.sha256()

    def __len__(self) -> int:
        return self._entry["total"]

    def read(self, size: int = -1) -> bytes:
        if self._entry["_cancel"].is_set():
            raise _Cancelled()
        left = self._entry["total"] - self._entry["sent"]
        chunk = self._handle.read(left if size is None or size < 0 else min(size, left))
        self.digest.update(chunk)
        self._entry["sent"] += len(chunk)
        return chunk


def _shelf_file(hub: HubDatabase, sha256: str) -> tuple[str, str]:
    """``(path, name)``: a copy of the LoRA *sha256* that is there now, and the
    name the shelf knows it by, which is the one a run asks Cloud for."""
    row = fetch_model_by_hash(hub, sha256)
    if row is None:
        raise UploadRefused("That LoRA is not on this PixlStash's shelf.", 404)
    if row["file_kind"] == FILE_UNKNOWN:
        raise UploadRefused(
            "PixlStash has not recognised this file as a LoRA, and only a LoRA "
            "can be uploaded to Comfy Cloud."
        )
    if row["file_kind"] != FILE_ADAPTER:
        raise UploadRefused("Only a LoRA can be uploaded to Comfy Cloud.")
    name = os.path.basename(row["filename"] or "")
    if not name.lower().endswith(SUFFIX):
        raise UploadRefused(
            f"{name} is not a {SUFFIX} file, the only kind Comfy Cloud takes."
        )
    model_id = int(row["id"])
    # Every place the shelf records, whatever the last scan made of it: a folder
    # that was away then may be back, and the digest is checked before sending.
    tried, outside, found = [], False, []
    for copy in fetch_locations(hub, model_id).get(model_id, []):
        path = os.path.join(copy["folder_path"], copy["relpath"])
        if copy["state"] == STATE_REMOVED:
            continue
        if not path_is_within(path, copy["folder_path"]):
            logger.error(
                "Not uploading %r: it is outside its model folder %r.",
                copy["relpath"],
                copy["folder_path"],
            )
            outside = True
            continue
        if os.path.isfile(path):
            try:
                other_size = os.path.getsize(path) != row.get("file_size")
            except OSError as exc:
                logger.warning("Could not look at LoRA copy %s: %s", path, exc)
            else:
                found.append((other_size, copy["state"] != STATE_PRESENT, path))
                continue
        tried.append(path)
    if found:
        # The one most likely to be the file the shelf knows. shortcut: one
        # changed at the same size fails the digest and no other copy is then
        # tried, loop over them in `_run` if that happens.
        return min(found, key=lambda f: f[:2])[2], name
    logger.warning(
        "LoRA %s (%s) cannot be uploaded: the shelf records it at %s, and no file "
        "can be opened there.",
        name,
        sha256,
        tried or "no place",
    )
    if outside and not tried:
        raise UploadRefused(
            "Your model shelf has that LoRA outside its model folder, so PixlStash "
            "does not read it.",
            409,
        )
    if not tried:
        raise UploadRefused("Your model shelf records no file for that LoRA.", 409)
    raise UploadRefused(
        f"Your model shelf has it at {' and '.join(tried)}, but PixlStash cannot "
        "open that file on this computer.",
        409,
    )


def why_not(hub: HubDatabase, sha256: str) -> Optional[str]:
    """Why the shelf LoRA *sha256* cannot be uploaded, or None when it can."""
    try:
        _shelf_file(hub, sha256.strip().lower())
    except UploadRefused as exc:
        return str(exc)
    if comfy_cloud.own_models_allowed() is False:
        return comfy_cloud.NO_OWN_MODELS
    return None


def _check_file(handle, entry: dict) -> None:
    """Read *handle* through and back to its start; ValueError unless it is the
    shelf's file."""
    digest, size = hashlib.sha256(), 0
    while chunk := handle.read(1024 * 1024):
        if entry["_cancel"].is_set():
            raise _Cancelled()
        digest.update(chunk)
        size += len(chunk)
    if size != entry["total"] or digest.hexdigest() != entry["sha256"]:
        raise ValueError(_CHANGED)
    handle.seek(0)


def start_upload(
    hub: HubDatabase, sha256: str, on_arrived: Optional[Callable[[], None]] = None
) -> dict:
    """Start sending the shelf LoRA *sha256*, and return its entry.

    Args:
        hub: The hub database holding the shelf tables.
        sha256: The LoRA's digest.
        on_arrived: Called once Cloud has it.

    Raises:
        UploadRefused: Nothing was sent; ``status_code`` says why.
    """
    digest = sha256.strip().lower()
    path, name = _shelf_file(hub, digest)
    if comfy_cloud.own_models_allowed() is False:
        raise UploadRefused(comfy_cloud.NO_OWN_MODELS, 403)
    try:
        total = os.path.getsize(path)
    except OSError as exc:
        logger.warning("Could not look at LoRA copy %s: %s", path, exc)
        raise UploadRefused(
            f"Your model shelf has it at {path}, but PixlStash cannot open that "
            "file on this computer.",
            409,
        ) from exc
    entry = {
        "id": uuid.uuid4().hex,
        "file": name,
        "sha256": digest,
        "status": STATUS_RUNNING,
        "sent": 0,
        "total": total,
        "error": None,
        "ended_at": None,
        "_path": path,
        "_cancel": threading.Event(),
    }
    # With the key held still, so one replaced now finds this upload to stop.
    with comfy_cloud.changing, _lock:
        entry["_key"] = comfy_cloud.read_key()
        if entry["_key"] is None:
            raise UploadRefused("Comfy Cloud is not connected.", 409)
        # By name as well: a run finds the file by it, so two LoRAs of one name
        # on their way together would leave which one it loads to chance.
        if any(
            e["status"] == STATUS_RUNNING
            and (e["sha256"] == digest or e["file"].casefold() == name.casefold())
            for e in _uploads.values()
        ):
            raise UploadRefused(f"{name} is already being uploaded.", 409)
        _uploads[entry["id"]] = entry
    thread = threading.Thread(
        target=_run,
        args=(entry, on_arrived),
        name=f"comfy-cloud-upload-{entry['id'][:8]}",
        daemon=True,
    )
    try:
        thread.start()
    except RuntimeError as exc:
        with _lock:
            _uploads.pop(entry["id"], None)
        logger.error("Could not start the upload of %s: %s", path, exc)
        raise UploadRefused(f"The upload of {name} could not be started.", 503) from exc
    logger.info("Uploading %s to Comfy Cloud.", path)
    return _public(entry)


def _end_locked(entry: dict, status: str, error: Optional[str] = None) -> None:
    """End *entry* once: a cancel ends it at once, and its thread, which may
    still wait on Cloud, has nothing more to say. Call with the lock held."""
    if entry["status"] == STATUS_RUNNING:
        entry["status"] = status
        entry["error"] = error
        entry["ended_at"] = time.monotonic()


def _end(entry: dict, status: str, error: Optional[str] = None) -> None:
    with _lock:
        _end_locked(entry, status, error)


def _run(entry: dict, on_arrived: Optional[Callable[[], None]]) -> None:
    path = entry["_path"]
    try:
        with open(path, "rb") as handle:
            _check_file(handle, entry)
            reader = _Reader(handle, entry)
            upload_id = comfy_cloud.send_model(
                entry["file"], entry["total"], LORA_FOLDER, reader, entry["_key"]
            )
        if reader.digest.hexdigest() != entry["sha256"]:
            raise ValueError(_CHANGED)
        # The last moment a cancel can win: from here Cloud may take it in.
        with _lock:
            if entry["_cancel"].is_set():
                raise _Cancelled()
            entry["_committed"] = True
        comfy_cloud.take_in_model(
            upload_id,
            entry["file"],
            LORA_FOLDER,
            entry["_key"],
            entry["_cancel"].is_set,
        )
    except _Cancelled:
        logger.info("Upload of %s to Comfy Cloud cancelled.", path)
        _end(entry, STATUS_CANCELLED)
        return
    except (OSError, ValueError, comfy_cloud.CloudRefused) as exc:
        logger.warning("Upload of %s to Comfy Cloud failed: %s", path, exc)
        # An OSError's own text has the path in it.
        why = exc.strerror if isinstance(exc, OSError) else str(exc)
        _end(entry, STATUS_FAILED, why or "The file could not be read.")
        return
    except Exception:
        # A thread's last stop: the entry would otherwise read "running" for ever.
        logger.exception("Upload of %s to Comfy Cloud failed unexpectedly.", path)
        _end(entry, STATUS_FAILED, "something went wrong; the log says what")
        return
    logger.info("Uploaded %s to Comfy Cloud.", path)
    try:
        # Before it reads as done: a client asks again at once on that.
        if on_arrived is not None:
            on_arrived()
    finally:
        _end(entry, STATUS_DONE)


def cancel_upload(upload_id: str) -> bool:
    """Stop a running upload; False when none is. It ends here and now, even
    where its thread still waits on Cloud."""
    with _lock:
        entry = _uploads.get(upload_id)
        if entry is None or entry["status"] != STATUS_RUNNING:
            return False
        entry["_cancel"].set()
        if entry.get("_committed"):
            _end_locked(
                entry,
                STATUS_FAILED,
                "You cancelled it after the whole file was sent, so Comfy Cloud "
                "may still add it to your models.",
            )
        else:
            _end_locked(entry, STATUS_CANCELLED)
    return True


def stop_uploads(key: Optional[str]) -> None:
    """End every running upload that did not start with *key*, the one stored
    now (None once it is deleted). Call with ``comfy_cloud.changing`` held."""
    with _lock:
        for entry in _uploads.values():
            if entry["status"] == STATUS_RUNNING and entry["_key"] != key:
                entry["_cancel"].set()
                _end_locked(
                    entry,
                    STATUS_FAILED,
                    "Comfy Cloud was disconnected, or its API key changed, "
                    + (
                        "after the whole file was sent, so Comfy Cloud may still "
                        "add it to your models."
                        if entry.get("_committed")
                        else "before the file was added."
                    ),
                )


def live_uploads() -> list[dict]:
    """The uploads running, and those that ended in the last few seconds."""
    now = time.monotonic()
    with _lock:
        for key in [
            key
            for key, e in _uploads.items()
            if e["ended_at"] is not None and now - e["ended_at"] > FINISHED_KEEP_SECONDS
        ]:
            del _uploads[key]
        return [_public(e) for e in _uploads.values()]


def running_upload(file: str) -> Optional[dict]:
    """The running upload of *file*, by its own name in any case, or None."""
    name = os.path.basename((file or "").replace("\\", "/")).casefold()
    with _lock:
        for entry in _uploads.values():
            if entry["status"] == STATUS_RUNNING and entry["file"].casefold() == name:
                return _public(entry)
    return None


def _public(entry: dict) -> dict:
    shown = {
        k: v for k, v in entry.items() if not k.startswith("_") and k != "ended_at"
    }
    total = entry["total"]
    shown["percent"] = round(100 * entry["sent"] / total, 1) if total else 0
    return shown
