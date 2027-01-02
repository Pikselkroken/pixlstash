"""WebSocket broadcaster for PixlStash vault events.

Extracted verbatim from ``pixlstash.server`` (Phase 2, §4.1 of the backend
refactor). ``WsBroadcasterMixin`` fans the filtered subset of vault ``EventType``
values out to owner-level WebSocket clients, and owns the ``/ws/updates`` route.
``Server`` inherits the mixin so the original ``self.``-bound call sites (the
vault event listener, the route registration) are unchanged.

Load-bearing invariant (see docs/backend_architecture.md §15): the broadcaster
runs on ``self._ws_loop`` - a different task/thread than the request that emitted
the event - where the ``origin_client_id`` contextvar is **dead**. Every envelope
field (``source``, ``origin_client_id``, ``change_kind``, ``picture_ids``) is
therefore read from the event ``data`` dict ONLY, never from the contextvar. The
attribution-critical emitters capture origin synchronously at request entry and
carry it explicitly in ``data``. ``test_source_origin_read_from_data_only`` pins
this rule.
"""

import asyncio
import json
import logging
import secrets
from datetime import datetime, timezone

from fastapi import WebSocket, WebSocketDisconnect
from fastapi.websockets import WebSocketState
from starlette.concurrency import run_in_threadpool

from pixlstash.event_types import EventType
from pixlstash.pixl_logging import get_logger
from pixlstash.routes.pictures import clear_stats_cache

logger = get_logger(__name__)

# Sends that may wait on one socket at once. A send waits while the socket's
# write buffer is full, which a peer slower than a burst reaches as well as
# one that stopped reading. Past this many the socket is closed; the close
# goes out after the sends already waiting. Each waiting send holds its
# payload, so this bounds memory.
_MAX_PENDING_SENDS = 64

# How long one send may wait on its socket before the socket is closed.
_SEND_TIMEOUT_SECONDS = 2.0


_WS_SNAPSHOT_EVENT_TYPES = {
    EventType.SNAPSHOT_CREATED: "snapshot_created",
    EventType.SNAPSHOT_DELETED: "snapshot_deleted",
    EventType.RESTORE_STARTED: "restore_started",
    EventType.RESTORE_COMPLETED: "restore_completed",
    EventType.RESTORE_FAILED: "restore_failed",
}

# Why a card changed, as the wire carries it (v1.12 B4). Closed on purpose and
# degraded rather than rejected, exactly like ``CHANGE_KINDS`` below: an emit
# site naming something else still says "look again", which is the whole of the
# contract, and the reason is a hint about what to look at first.
# "regrouped" is the background family pass retiring ids; its frame's
# ``renamed`` says where each retired id went. "pictures" is the ComfyUI
# extraction filing new pictures onto the workflows in ``keys``: only their
# counts and covers moved, so a client may re-read just those.
WORKFLOW_CHANGE_REASONS = (
    "imported",
    "changed",
    "stacks",
    "recipes",
    "regrouped",
    "pictures",
)
DEFAULT_REASON = "changed"


class WsBroadcasterMixin:
    """WebSocket vault-event broadcasting for ``Server``."""

    def handle_vault_event(self, event_type: EventType, data=None):
        if event_type in (
            EventType.CHANGED_TAGS,
            EventType.CLEARED_TAGS,
            EventType.CHANGED_PICTURES,
            EventType.PICTURE_IMPORTED,
            EventType.QUALITY_UPDATED,
        ):
            clear_stats_cache()
        refresher = getattr(self, "smart_set_refresher", None)
        if refresher is not None:
            refresher.on_event(event_type, data)
        if not self._ws_loop:
            return
        coro = self._broadcast_ws_event(event_type, data)
        try:
            logger.debug("Got the following event from vault: %s", event_type)
            future = asyncio.run_coroutine_threadsafe(coro, self._ws_loop)
        except Exception as exc:
            logger.warning("Failed to dispatch websocket event: %s", exc)
            coro.close()  # prevent 'coroutine never awaited' ResourceWarning
            return
        future.add_done_callback(
            lambda done: self._log_broadcast_failure(event_type, done)
        )

    def _roll_updates_epoch(self) -> None:
        """Give every socket opened from now on a new epoch.

        A full restore calls this once its drain has closed every socket (the
        auth service's ``on_restore_drained``), not when it starts. A tab
        that reconnects between the two keeps the old epoch, and reloads once,
        when the drain closes its socket. No socket can open while the gate is
        closed, so none reads the new epoch before the restore is done.
        """
        self._updates_epoch = secrets.token_hex(8)

    async def _close_all_websockets(self) -> None:
        """Close and forget every connection after publishing a new library."""
        with self._ws_clients_lock:
            clients = list(self._ws_clients)
            self._ws_clients.clear()
        await self._close_websocket_clients(clients, "Library switched")

    async def _close_websocket_clients(self, clients, reason: str) -> None:
        """Close a group of clients with 1012 and ``reason``, on the event loop
        that owns their sockets.

        The closes run together, each waited for at most the restore drain's
        per-socket bound, so a peer that stopped reading cannot hold the rest.
        The close itself carries on past that bound
        (``AuthService.close_websocket``): it waits behind the peer's full
        buffer and goes out when the peer reads again, so the tab still gets
        the reason it acts on.
        """

        async def close_within_bound(client) -> None:
            closing = self.auth.close_websocket(client["ws"], code=1012, reason=reason)
            done, _ = await asyncio.wait(
                {closing}, timeout=self.auth._RESTORE_SOCKET_EXIT_SECONDS
            )
            if not done:
                logger.debug("WebSocket close with 1012 still waits on its peer.")

        await asyncio.gather(*(close_within_bound(client) for client in clients))

    async def _drop_stalled_websocket(self, client) -> None:
        """Take a socket that fell behind out of the registry, then close it.

        Removal comes first, so a broadcast that starts while the close waits
        sends the peer nothing more. Only the call that removes it closes it.
        """
        with self._ws_clients_lock:
            if client not in self._ws_clients:
                return
            self._ws_clients.remove(client)
        await self._close_websocket_clients([client], "Missed updates")

    def claim_websockets_for_switch(self) -> list:
        """Atomically remove and return the complete pre-publication socket set.

        Called while admission is ``SWITCHING`` and all short registration
        leases have drained, so no old-generation socket can escape this
        snapshot. Sockets registered after READY belong to the new generation
        and are deliberately absent. The updates epoch is replaced here too, so
        every socket of the new generation opens with the new one.
        """
        with self._ws_clients_lock:
            clients = list(self._ws_clients)
            self._ws_clients.clear()
            self._updates_epoch = secrets.token_hex(8)
        return clients

    def close_websocket_snapshot_for_switch(
        self, clients: list, timeout: float = 5.0
    ) -> None:
        """Synchronously close one already-claimed socket generation.

        TestClient can host separate WebSocket sessions on separate event
        loops. Keep each connection's
        owning loop instead of assuming the updates broadcaster's last loop owns
        them all. Production normally has one uvicorn loop, so this grouping is
        free there and makes the lifecycle invariant explicit everywhere.
        """
        if not clients:
            return

        clients_by_loop = {}
        for client in clients:
            loop = client.get("loop") or self._ws_loop
            if loop is not None and loop.is_running():
                clients_by_loop.setdefault(loop, []).append(client)
            else:
                logger.debug(
                    "Forgot a WebSocket without a running owner loop during switch"
                )

        futures = [
            asyncio.run_coroutine_threadsafe(
                self._close_websocket_clients(loop_clients, "Library switched"), loop
            )
            for loop, loop_clients in clients_by_loop.items()
        ]
        for future in futures:
            future.result(timeout=timeout)

    def close_all_websockets_for_switch(self, timeout: float = 5.0) -> None:
        """Claim and close every currently tracked socket (fatal-state helper)."""
        self.close_websocket_snapshot_for_switch(
            self.claim_websockets_for_switch(), timeout=timeout
        )

    def _should_send_ws_update(self, event_type: EventType, filters: dict) -> bool:
        return (
            event_type
            in (
                EventType.CHANGED_PICTURES,
                EventType.PICTURE_IMPORTED,
                EventType.PLUGIN_PROGRESS,
                EventType.CHANGED_TAGS,
                EventType.CLEARED_TAGS,
                EventType.CHANGED_CHARACTERS,
                EventType.CHANGED_FACES,
                EventType.CHANGED_DESCRIPTIONS,
                # Broadcast to every client regardless of their grid filters:
                # the library underneath them has been replaced, so their view
                # describes a library the server no longer serves and their
                # picture ids mean something else now. A filtered delivery would
                # leave the clients that happen not to match looking at a stale
                # library indefinitely.
                EventType.LIBRARY_SWITCHED,
                # Machine-level, not view-level: the GPU is full whatever the
                # client's grid filters are.
                EventType.VRAM_OOM,
                EventType.RESOURCE_LEASE,
                # Vault-wide, like VRAM_OOM: the reconciliation queue is not a
                # grid view a client's filters could exclude it from.
                EventType.EXTERNAL_MOVES_PENDING,
                # A card is not a picture, so the grid filters say nothing
                # about it: a client filtering to one character still has the
                # Workflows view open.
                EventType.CHANGED_WORKFLOWS,
                # A model is not a picture either: the shelf is machine-wide.
                EventType.MODELS_ARRIVED,
                # The purged pictures have left every grid; their files are
                # what the owner is told about.
                EventType.PURGE_FILES_KEPT,
            )
            or event_type in _WS_SNAPSHOT_EVENT_TYPES
        )

    @staticmethod
    def _source_from(data) -> str:
        """Coarse origin class for the envelope. Defaults to ``"external"``.

        Reads from the ``data`` dict ONLY - the broadcaster runs on
        ``self._ws_loop`` (a different thread/task than the request), so the
        origin contextvar is dead here and must never be consulted.
        """
        if isinstance(data, dict):
            source = data.get("source")
            if source == "user":  # legacy value migrated to "ui"
                return "ui"
            if source in ("ui", "external"):
                return source
        return "external"

    @staticmethod
    def _origin_from(data) -> str | None:
        """Originating tab's ``X-Client-Id`` from the event ``data`` dict.

        Defaults to ``None`` (background/external work). Read from ``data`` only
        for the same threading reason as ``_source_from``.
        """
        if isinstance(data, dict):
            origin = data.get("origin_client_id")
            if isinstance(origin, str):
                return origin
        return None

    @staticmethod
    def _picture_ids_from(data) -> list:
        """Picture ids from either a bare collection or an envelope dict.

        Accepts a dict carrying ``picture_ids`` (or ``ids``) alongside the
        origin/source envelope fields, or a bare ``list``/``tuple``/``set``.
        """
        if isinstance(data, dict):
            ids = data.get("picture_ids")
            if ids is None:
                ids = data.get("ids")
            return list(ids) if ids else []
        if isinstance(data, (list, tuple, set)):
            return list(data)
        return []

    #: The closed set of wire values for ``change_kind``. An emit site that sets
    #: anything else has its hint DROPPED (not rejected), and the SPA then falls
    #: back to ``"updated"`` - which for a lifecycle change leaves a stale,
    #: 404-clickable card behind. Adding a value here is therefore half of the
    #: contract; the other half is ``resolveChangeKind`` in
    #: ``frontend/src/composables/useGridRealtimeSync.js``.
    CHANGE_KINDS = ("added", "updated", "removed", "restored")

    @staticmethod
    def _change_kind_from(data) -> str | None:
        """Optional ``added``/``updated``/``removed``/``restored`` hint from ``data``."""
        if isinstance(data, dict):
            kind = data.get("change_kind")
            if kind in WsBroadcasterMixin.CHANGE_KINDS:
                return kind
        return None

    async def _broadcast_ws_event(self, event_type: EventType, data=None):
        with self._ws_clients_lock:
            clients = list(self._ws_clients)
        if not clients:
            return
        if event_type in (EventType.CHANGED_CHARACTERS, EventType.CHANGED_FACES):
            payload = {
                "type": "characters_changed",
                "event": event_type.name,
            }
        elif event_type == EventType.CHANGED_DESCRIPTIONS:
            picture_ids = self._picture_ids_from(data)
            payload = {
                "type": "descriptions_changed",
                "event": event_type.name,
                "picture_ids": picture_ids,
            }
        elif event_type in (EventType.CHANGED_TAGS, EventType.CLEARED_TAGS):
            picture_ids = self._picture_ids_from(data)
            payload = {
                "type": "tags_changed",
                "event": event_type.name,
                "picture_ids": picture_ids,
            }
        elif event_type == EventType.PICTURE_IMPORTED:
            if isinstance(data, dict):
                picture_ids = data.get("ids") or []
            else:
                picture_ids = data if isinstance(data, (list, tuple, set)) else []
            # ``source`` / ``origin_client_id`` / ``change_kind`` are added by
            # the uniform envelope below (read from ``data`` via the helpers).
            payload = {
                "type": "picture_imported",
                "event": event_type.name,
                "picture_ids": list(picture_ids),
            }
        elif event_type == EventType.PLUGIN_PROGRESS:
            progress_payload = data if isinstance(data, dict) else {}
            payload = {
                "type": "plugin_progress",
                "event": event_type.name,
                **progress_payload,
            }
        elif event_type == EventType.VRAM_OOM:
            info = data if isinstance(data, dict) else {}
            payload = {
                "type": "vram_oom",
                "event": event_type.name,
                "task_type": str(info.get("task_type") or ""),
                "attempt": int(info.get("attempt") or 0),
                "max_attempts": int(info.get("max_attempts") or 0),
                "gave_up": bool(info.get("gave_up")),
                "recovered": bool(info.get("recovered")),
                # Who else is on the card, so the toast names it. It was
                # dropped here, so the notice never named anybody.
                "other_processes": [
                    {
                        "name": str(row.get("name") or ""),
                        "used_mb": int(row.get("used_mb") or 0),
                    }
                    for row in (info.get("other_processes") or [])
                    if isinstance(row, dict)
                ],
            }
        elif event_type == EventType.RESOURCE_LEASE:
            info = data if isinstance(data, dict) else {}
            payload = {
                "type": "resource_lease",
                "event": event_type.name,
                **{
                    key: info.get(key)
                    for key in (
                        "lease_id",
                        "tenant",
                        "label",
                        "kind",
                        "state",
                        "change",
                        "worker_type",
                        "run_id",
                        "workflow_id",
                        "code",
                        "text",
                    )
                },
            }
        elif event_type == EventType.EXTERNAL_MOVES_PENDING:
            # A "look again" nudge, not a count: the buckets (unambiguous /
            # ambiguous / off-layout) are classified live, so the client
            # re-fetches GET /moves/pending rather than trusting a number
            # carried on the wire.
            payload = {
                "type": "external_moves_pending",
                "event": event_type.name,
            }
        elif event_type == EventType.CHANGED_WORKFLOWS:
            # A "look again" nudge like external_moves_pending, and for the
            # same reason: a card's counts, covers and stack are computed per
            # request over the whole vault, so anything carried here would be
            # a card the client then has to re-read anyway. It says which keys
            # to look at and why; the envelope below says which tab did it.
            info = data if isinstance(data, dict) else {}
            reason = info.get("reason")
            payload = {
                "type": "workflows_changed",
                "event": event_type.name,
                "keys": [str(key) for key in (info.get("keys") or [])],
                "reason": (
                    reason if reason in WORKFLOW_CHANGE_REASONS else DEFAULT_REASON
                ),
                # {retired id: the id that took most of its variants}, so a tab
                # holding a retired id (a selection, an open inspector) can
                # follow it. Always present, ``{}`` when nothing was retired.
                "renamed": {
                    str(old): str(new)
                    for old, new in (
                        info.get("renamed")
                        if isinstance(info.get("renamed"), dict)
                        else {}
                    ).items()
                },
            }
        elif event_type == EventType.MODELS_ARRIVED:
            # Another "look again": the shelf re-reads its rows. The ids only
            # say how many arrived; ``from_downloads`` says the Downloads
            # intake moved them, which the owner's tab announces. No names:
            # the event reaches every socket, and filenames are owner-only.
            info = data if isinstance(data, dict) else {}
            payload = {
                "type": "models_arrived",
                "event": event_type.name,
                "model_ids": [int(i) for i in (info.get("model_ids") or [])],
                "from_downloads": info.get("from_downloads") is True,
            }
        elif event_type == EventType.PURGE_FILES_KEPT:
            payload = {
                "type": "purge_files_kept",
                "event": event_type.name,
                "count": int(data["count"]),
            }
        elif event_type in _WS_SNAPSHOT_EVENT_TYPES:
            info = data if isinstance(data, dict) else {}
            payload = {
                **info,
                "type": _WS_SNAPSHOT_EVENT_TYPES[event_type],
                "event": event_type.name,
            }
        else:
            # ``data`` may be a bare id collection, or a dict carrying both the
            # ids and the names of the fields that changed. The optional
            # ``fields`` list lets the SPA skip a grid reload when the changed
            # fields don't affect its current sort/filters (e.g. a background
            # ``smart_score`` recompute while sorting by date).
            fields = None
            if isinstance(data, dict):
                picture_ids = data.get("picture_ids") or []
                fields = data.get("fields")
            elif isinstance(data, (list, tuple, set)):
                picture_ids = data
            else:
                picture_ids = []
            payload = {
                "type": "pictures_changed",
                "event": event_type.name,
                "picture_ids": list(picture_ids) if picture_ids else [],
            }
            if fields:
                payload["fields"] = list(fields)
            # A face redetect reports how many faces it added, so the tab that
            # asked can offer a more sensitive run when it found none.
            if isinstance(data, dict) and "new_faces" in data:
                payload["new_faces"] = int(data["new_faces"])
        # Uniform origin-aware envelope on EVERY event. ``source`` and
        # ``origin_client_id`` let the frontend recognise the echo of its own
        # change (origin id match) and apply a targeted grid update instead of a
        # full reload. ``change_kind`` is carried through when the emit site set
        # it. All three are read from ``data`` only (see ``_source_from``).
        payload["source"] = self._source_from(data)
        payload["origin_client_id"] = self._origin_from(data)
        change_kind = self._change_kind_from(data)
        if change_kind:
            payload["change_kind"] = change_kind
        # Encoded once, as a socket's send would encode it, because a send that
        # fails below drops its socket as dead. A plugin fills the progress
        # payload, so a value it cannot carry fails the broadcast here instead.
        # NaN and infinities fail here too: the send would carry them, but the
        # tab's JSON parser refuses the frame.
        json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        stale = []

        async def send(client) -> None:
            # A socket that falls behind is closed: it has missed this event,
            # which its tab re-reads once it reconnects.
            pending = client.get("pending_sends", 0)
            if pending >= _MAX_PENDING_SENDS:
                await self._drop_stalled_websocket(client)
                return
            client["pending_sends"] = pending + 1
            try:
                logger.debug("Sending websocket event: %s", payload)
                await asyncio.wait_for(
                    client["ws"].send_json(payload),
                    timeout=_SEND_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                await self._drop_stalled_websocket(client)
            except Exception as exc:
                # Up to _MAX_PENDING_SENDS events can be in flight to one
                # socket, and its handler drops a closed tab on its own; only
                # the call that removes it logs.
                with self._ws_clients_lock:
                    registered = client in self._ws_clients
                    if registered:
                        self._ws_clients.remove(client)
                if registered:
                    # A tab that closed is the ordinary case: Starlette raises
                    # WebSocketDisconnect on a send to a peer that went away,
                    # and RuntimeError on one to a socket already closed here.
                    ws = client["ws"]
                    gone = isinstance(exc, WebSocketDisconnect) or (
                        WebSocketState.DISCONNECTED
                        in (
                            getattr(ws, "application_state", None),
                            getattr(ws, "client_state", None),
                        )
                    )
                    logger.log(
                        logging.DEBUG if gone else logging.WARNING,
                        "Dropped a websocket client: sending %s failed: %s",
                        event_type.name,
                        exc,
                    )
            finally:
                client["pending_sends"] -= 1

        sends = []
        for client in clients:
            ws = client.get("ws")
            if not ws:
                stale.append(client)
                continue
            # The expiry timer can run late, as after the machine slept, so a
            # socket whose token has expired by the wall clock is closed
            # instead of sent to. Its handler can take a while to end, and other
            # broadcasts can start meanwhile, so it leaves the list here and only
            # the broadcast that removed it closes it.
            expires_at = client.get("expires_at")
            if (
                expires_at is not None
                and (now := datetime.now(timezone.utc)) >= expires_at
            ):
                with self._ws_clients_lock:
                    registered = client in self._ws_clients
                    if registered:
                        self._ws_clients.remove(client)
                if registered:
                    self.auth.check_websocket_expiry(client["admission_lease"], now=now)
                continue
            # The global vault-activity stream is owner-level. A resource-scoped
            # / READ token authenticates the connection but is not entitled to
            # it, so it receives no events (we never deliver vault-wide activity
            # outside a token's grant). Per-resource scoped delivery, if ever
            # wanted, would be an additive change here.
            if not client.get("owner"):
                continue
            filters = client.get("filters") or {}
            if not self._should_send_ws_update(event_type, filters):
                continue
            sends.append(send(client))
        await asyncio.gather(*sends)
        if stale:
            with self._ws_clients_lock:
                for client in stale:
                    if client in self._ws_clients:
                        self._ws_clients.remove(client)

    def register_ws_updates_route(self):
        """Register the ``/ws/updates`` WebSocket route on ``self.api``.

        Kept as a method (not an inline ``_setup_routes`` closure) so the
        broadcaster owns the full WS lifecycle. The route handler closes over
        ``self`` exactly as the original inline handler did.
        """
        # Local import avoids a server <-> ws.broadcaster import cycle
        from pixlstash.server import API_V1_PREFIX

        @self.api.websocket(f"{API_V1_PREFIX}/ws/updates")
        async def websocket_updates(websocket: WebSocket):
            check_slot = self.auth.websocket_check_slot()
            await check_slot.acquire()
            lease = self.library_coordinator.acquire_read()
            if lease is None:
                check_slot.release()
                await websocket.close(code=1013, reason="Library unavailable")
                return
            client = None
            admission_lease = None
            try:
                # The HTTP auth middleware does not run for WebSocket connections,
                # so authenticate here BEFORE accepting. Without this, any reachable
                # client - including a cross-site page via CSWSH, since the browser
                # auto-attaches the session cookie to the handshake - could
                # subscribe to live vault activity.
                if not self.auth.is_websocket_origin_allowed(
                    websocket, self.allow_origins, self.allow_origin_regex
                ):
                    await websocket.close(code=1008)
                    return
                # A token-cache miss runs bcrypt and waits on the vault, which
                # on the loop would stall every other request and stream.
                generation = self.auth.admission_generation()
                ws_auth = await run_in_threadpool(
                    self.auth.authenticate_websocket, websocket
                )
                if ws_auth is None:
                    await websocket.close(code=1008)
                    return
                admission_lease = self.auth.register_authenticated_websocket(
                    websocket, ws_auth, generation
                )
                if admission_lease is None:
                    await websocket.close(code=1012)
                    return
                await websocket.accept()
                # Always refresh _ws_loop so it tracks the currently-running event loop.
                # In production (uvicorn) this is always the same loop; in tests each
                # WebSocket session may run on a different loop than HTTP requests.
                self._ws_loop = asyncio.get_running_loop()
                # Only owner-level connections receive the global vault-activity
                # stream. A resource-scoped / READ token may connect (authenticated)
                # but is never sent events outside its grant - see
                # ``_broadcast_ws_event``.
                candidate = {
                    "ws": websocket,
                    "loop": asyncio.get_running_loop(),
                    "filters": {},
                    "owner": ws_auth.is_owner,
                    "expires_at": ws_auth.expires_at,
                    "admission_lease": admission_lease,
                    "broadcast": True,
                    "client_id": None,
                }
                with self._ws_clients_lock:
                    self._ws_clients.append(candidate)
                client = candidate
            finally:
                # A WebSocket only needs admission through authentication,
                # acceptance and tracked registration.  Every exit (including
                # injected accept/lock failures) releases exactly once.
                self.library_coordinator.release_read(lease)
                check_slot.release()
                if client is None:
                    # Admission can be granted before a later step in the
                    # leased block returns or raises - ``accept`` raises when
                    # the peer has already gone. The receive loop's ``finally``
                    # never runs on either path, so release the admission lease
                    # here. Left held, it fails every later restore's drain.
                    self.auth.unregister_authenticated_websocket(admission_lease)
            if client is None:
                return
            try:
                # The first frame. Sent after registration, so no event falls
                # between the epoch it carries and the events that follow.
                await websocket.send_json(
                    {"type": "connected", "epoch": self._updates_epoch}
                )
                # A restore or a switch can close the socket while the handler
                # is between receives; a receive after that raises.
                while websocket.application_state == WebSocketState.CONNECTED:
                    frame = await websocket.receive()
                    if frame["type"] == "websocket.disconnect":
                        raise WebSocketDisconnect(frame["code"], frame.get("reason"))
                    message = frame.get("text")
                    if message is None:
                        # The app sends only JSON text. Closing logs one line per
                        # connection, where ignoring each frame would let any
                        # token holder add log lines without limit.
                        logger.warning(
                            "Closing an updates socket that sent a binary"
                            " message: it accepts only JSON text."
                        )
                        await websocket.close(code=1003)
                        break
                    if not message:
                        continue
                    try:
                        payload = json.loads(message)
                    except Exception as exc:
                        logger.debug(
                            "Ignoring unparseable websocket message (%s).", exc
                        )
                        continue
                    if not isinstance(payload, dict):
                        logger.debug(
                            "Ignoring websocket message that is not an object."
                        )
                        continue
                    if payload.get("type") == "set_filters":
                        filters = {
                            "selected_character": payload.get("selected_character"),
                            "selected_set": payload.get("selected_set"),
                            "search_query": payload.get("search_query"),
                        }
                        client["filters"] = filters
                        # The originating tab's opaque client id. Stored for
                        # forward-looking server-side echo matching; the FE
                        # matches locally for v1. Echo-matching only - never
                        # used for authz/scoping. Cap length defensively.
                        raw_client_id = payload.get("client_id")
                        if isinstance(raw_client_id, str) and len(raw_client_id) <= 200:
                            client["client_id"] = raw_client_id
            except WebSocketDisconnect:
                logger.debug("WebSocket client disconnected normally.")
            finally:
                with self._ws_clients_lock:
                    if client is not None and client in self._ws_clients:
                        self._ws_clients.remove(client)
                self.auth.unregister_authenticated_websocket(admission_lease)

    def _log_broadcast_failure(self, event_type: EventType, future) -> None:
        """Log what a broadcast raised, since nothing reads its future.

        A broadcast cancelled with its loop, as at shutdown, is not a failure.
        A payload that cannot be built fails every event of its kind, so its
        traceback is logged once per event and exception class, and later
        failures of the same pair at DEBUG.
        """
        if future.cancelled():
            return
        exc = future.exception()
        if exc is None:
            return
        seen = self.__dict__.setdefault("_broadcast_failures_logged", set())
        key = (event_type, type(exc))
        if key in seen:
            logger.debug(
                "Broadcasting websocket event %s failed again: %s",
                event_type.name,
                exc,
            )
            return
        seen.add(key)
        logger.error(
            "Broadcasting websocket event %s failed: %s. Later failures of"
            " this event with %s are logged at DEBUG.",
            event_type.name,
            exc,
            type(exc).__name__,
            exc_info=exc,
        )
