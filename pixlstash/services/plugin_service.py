"""Service layer for image plugin operations.

Extracted from pixlstash/routes/pictures.py to keep route handlers thin.
Provides the async orchestration for running image plugins with progress tracking.
"""

import asyncio
import threading
import uuid
from typing import TYPE_CHECKING

from fastapi import HTTPException

from pixlstash.event_types import EventType
from pixlstash.image_plugins.registry import get_image_plugin_manager
from pixlstash.image_plugins.service import (
    PluginRunNotFound,
    apply_plugin_to_pictures,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.services.edit_copies import PinnedVaultServer

if TYPE_CHECKING:
    from pixlstash.image_plugins.base import ImagePlugin
    from pixlstash.vault import Vault

logger = get_logger(__name__)


def list_plugins(vault: "Vault") -> dict:
    """Return the available image plugins.

    Neither the scanned folders nor the load errors are returned, and both
    omissions are the same rule: ``GET /pictures/plugins`` was ANY_TOKEN when
    they were dropped (it is OWNER_ONLY now, for the third-party plugin text it
    still serves), the folders are host paths under the owner's home directory,
    and an error row carries the absolute ``file`` it failed on plus exception
    text from third-party code. Nothing in the UI ever read either - the failures are in
    the server log, where they were being read from anyway. The tagger
    equivalents are served instead by ``GET /taggers/plugin-diagnostics``,
    which is LOCAL_OWNER_ONLY, because the Auto-tagging screen does show them.

    Args:
        vault: Application vault (unused currently; reserved for future
            vault-scoped plugin discovery).

    Returns:
        Dict with the single key ``plugins``.
    """
    manager = get_image_plugin_manager()
    manager.reload()
    return {"plugins": manager.list_plugins()}


async def run_plugin_on_pictures(
    server,
    name: str,
    picture_ids: list[int],
    parameters: dict,
    captions: list[str] | None = None,
    origin_client_id: str | None = None,
    stack: bool = True,
) -> dict:
    """Run a named image plugin on a list of pictures with progress tracking.

    Emits PLUGIN_PROGRESS WebSocket events throughout the run.  Returns the
    result dict from the plugin, enriched with ``status: "success"``.

    Args:
        server: Application server; the run reads and writes the vault of a
            library lease it holds until its worker exits.
        name: Plugin name to run.
        picture_ids: List of picture IDs to process.
        parameters: Plugin-specific parameter dict.
        captions: Optional per-picture captions, must match ``picture_ids`` length.
        origin_client_id: Opaque ``X-Client-Id`` of the originating tab, captured
            at request entry. Plugin output is a UI-initiated import, so it is
            echoed on the PICTURE_IMPORTED event so the originating tab can do a
            targeted grid insert instead of a full reload. Echo-matching only.
        stack: When ``True`` (default), plugin outputs are placed in the source
            picture's stack. When ``False``, the physical stacking is skipped but
            all source associations (set/project/face) are still copied.

    Raises:
        PluginRunNotFound: If the plugin, a picture or its file is not there.
        ValueError: If the plugin refuses the run, such as a still given to a
            plugin for videos only.
        HTTPException: 503 if the library is switching or unavailable.
        RuntimeError: If plugin execution fails with an unexpected error.
    """

    def _reloaded_plugin() -> "ImagePlugin | None":
        manager = get_image_plugin_manager()
        manager.reload()
        return manager.get_plugin(name)

    # Off the loop: a reload runs every plugin module, user plugins included,
    # and get_plugin waits for a reload running in another thread.
    plugin: "ImagePlugin | None" = await asyncio.to_thread(_reloaded_plugin)
    if plugin is None:
        raise PluginRunNotFound(f"Plugin not found: {name!r}")

    # The worker's own lease: a cancel releases the request's, and the worker
    # goes on importing, so a switch must wait for it and its vault stay put.
    lease = server.library_coordinator.acquire_read()
    if lease is None:
        raise HTTPException(
            status_code=503,
            detail="Library is switching or unavailable. Try again.",
        )
    vault: "Vault" = lease.vault
    pinned = PinnedVaultServer(server, vault)
    plugin_run_id = str(uuid.uuid4())

    def _emit_progress(progress_payload: dict) -> None:
        if not isinstance(progress_payload, dict):
            return
        vault.notify(
            EventType.PLUGIN_PROGRESS,
            {
                "run_id": plugin_run_id,
                "plugin": str(progress_payload.get("plugin") or name),
                "status": "running",
                **progress_payload,
            },
        )

    def _emit_error(error_payload: dict) -> None:
        if not isinstance(error_payload, dict):
            return
        vault.notify(
            EventType.PLUGIN_PROGRESS,
            {
                "run_id": plugin_run_id,
                "plugin": str(error_payload.get("plugin") or name),
                "status": "error",
                "message": str(error_payload.get("message") or "Plugin error"),
                "error": error_payload,
            },
        )

    def _run() -> dict:
        """Run the plugin, announcing the run from start to end.

        Announced from the worker thread, not the request: a cancel reaches the
        request but cannot stop this thread, which goes on to import the
        outputs, so the run's progress ends when the work does.
        """
        vault.notify(
            EventType.PLUGIN_PROGRESS,
            {
                "run_id": plugin_run_id,
                "plugin": name,
                "status": "started",
                "current": 0,
                "total": len(picture_ids),
                "progress": 0.0,
                "message": f"Starting plugin: {name}",
            },
        )
        try:
            result = apply_plugin_to_pictures(
                pinned,
                plugin,
                picture_ids,
                parameters,
                captions,
                progress_reporter=_emit_progress,
                error_reporter=_emit_error,
                stack=stack,
            )
        except (Exception, SystemExit) as exc:
            # A SystemExit's text is only its exit code, or empty for a bare
            # sys.exit(), so the type name leads it.
            message = (
                f"{type(exc).__name__}: {exc}"
                if isinstance(exc, SystemExit) and str(exc)
                else str(exc) or type(exc).__name__
            )
            if not isinstance(exc, ValueError):
                logger.warning("Plugin run failed for %r: %s", name, message)
            vault.notify(
                EventType.PLUGIN_PROGRESS,
                {
                    "run_id": plugin_run_id,
                    "plugin": name,
                    "status": "failed",
                    "message": message,
                },
            )
            if isinstance(exc, SystemExit):
                # Raised out of this thread, the worker task would hand a
                # SystemExit to the event loop and stop the server.
                raise RuntimeError(message) from exc
            raise

        vault.notify(
            EventType.PLUGIN_PROGRESS,
            {
                "run_id": plugin_run_id,
                "plugin": name,
                "status": "completed",
                "current": len(picture_ids),
                "total": len(picture_ids),
                "progress": 100.0,
                "message": f"Completed plugin: {name}",
            },
        )

        created_ids = result.get("created_picture_ids") or []
        output_ids = result.get("output_picture_ids") or []
        if created_ids:
            vault.notify(
                EventType.PICTURE_IMPORTED,
                {
                    "ids": created_ids,
                    "source": "ui",
                    "origin_client_id": origin_client_id,
                    "change_kind": "added",
                },
            )
        if output_ids:
            vault.notify(
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": output_ids,
                    "source": "ui",
                    "origin_client_id": origin_client_id,
                    "change_kind": "updated",
                },
            )
        return result

    cancelled = threading.Event()

    def _leased_run() -> dict | None:
        try:
            # A run cancelled while it waited for a thread has done nothing yet.
            if cancelled.is_set():
                return None
            return _run()
        finally:
            server.library_coordinator.release_read(lease)

    # Shielded so a cancel never drops a run still waiting for a thread, which
    # would never release its lease; the callback reads the result nobody awaits.
    worker = asyncio.ensure_future(asyncio.to_thread(_leased_run))
    worker.add_done_callback(lambda done: done.cancelled() or done.exception())
    try:
        result = await asyncio.shield(worker)
    except asyncio.CancelledError:
        cancelled.set()
        raise
    except (PluginRunNotFound, ValueError):
        raise
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc

    return {"status": "success", **result}
