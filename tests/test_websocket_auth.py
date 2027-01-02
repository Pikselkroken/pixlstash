"""Regression tests for WebSocket authentication and event scoping.

The HTTP auth middleware only runs for the ``http`` ASGI scope, so the
``/ws/updates`` WebSocket route must authenticate itself. These tests guard
against:

* anonymous clients subscribing to vault activity,
* cross-site WebSocket hijacking (CSWSH) via a foreign ``Origin``, and
* resource-scoped / READ tokens receiving owner-level events.
"""

import asyncio
import concurrent.futures
import contextlib
import json
import logging
import tempfile
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from anyio import ClosedResourceError
from anyio.from_thread import start_blocking_portal
from fastapi import Response
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect, WebSocketState

from pixlstash.auth import AuthService, WebSocketAuth
from pixlstash.event_types import EventType
from pixlstash.server import Server
from pixlstash.ws import broadcaster as broadcaster_module
from pixlstash.ws.broadcaster import _MAX_PENDING_SENDS
from tests.utils import ensure_share_target

API = "/api/v1"
WS_UPDATES = f"{API}/ws/updates"

# TestClient bridges the app to this thread through an anyio portal. When the
# server closes a socket and the handler then returns, the portal can tear the
# session down while this thread is still waiting on the queued close frame, so
# the client observes a cancellation instead of the frame. That is a harness
# artifact under load: uvicorn writes the close to a real socket and a real
# client reads the code. Tests therefore tolerate these on the client side and
# assert the close code where the server issues it (``_record_closes``).
_HARNESS_TEARDOWN = (
    concurrent.futures.CancelledError,
    asyncio.CancelledError,
    ClosedResourceError,
)


def _registered_ws(server, *, broadcast: bool):
    """The server-side ``WebSocket`` of the tracked client with this role."""
    with server._ws_clients_lock:
        for client in server._ws_clients:
            if client.get("ws") is not None and client.get("broadcast") is broadcast:
                return client["ws"]
    return None


def _record_closes(monkeypatch, websocket) -> list:
    """Record the code and reason of every close of a server-side ``WebSocket``.

    The drains close these sockets on the loop that owns them and their callers
    wait for that to finish, so the recorded closes are readable as soon as the
    triggering call returns. Unlike the client thread's view, this does not race
    the TestClient portal, so it is what pins the ``1012`` claim. The reason is
    pinned too: the frontend decides from it whether to reconnect
    (``useUpdatesSocket.js``).
    """
    closes: list[tuple[int, str | None]] = []
    original = websocket.close

    async def _close(code: int = 1000, reason: str | None = None):
        closes.append((code, reason))
        await original(code=code, reason=reason)

    monkeypatch.setattr(websocket, "close", _close, raising=False)
    return closes


def _capture_admission_leases(monkeypatch, server) -> list:
    """Every restore admission lease the updates handler is granted."""
    leases: list[int | None] = []
    original = server.auth.register_authenticated_websocket

    def _register(websocket, ws_auth, generation):
        lease = original(websocket, ws_auth, generation)
        leases.append(lease)
        return lease

    monkeypatch.setattr(server.auth, "register_authenticated_websocket", _register)
    return leases


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as tmp:
        config_path = f"{tmp}/server-config.json"
        with open(config_path, "w") as fh:
            json.dump({"disable_background_workers": True}, fh)
        with Server(config_path) as srv:
            yield srv


_OWNER_PASSWORD = "example-owner-password"


def _signed_in(server, **credentials) -> TestClient:
    """A TestClient holding a new session: the owner's, or *credentials*'."""
    client = TestClient(server.api, raise_server_exceptions=True)
    r = client.post(
        f"{API}/login",
        json=credentials or {"username": "owner", "password": _OWNER_PASSWORD},
    )
    assert r.status_code == 200, r.text
    return client


@pytest.fixture
def owner_client(server):
    """A TestClient logged in as the owner (carries the session cookie)."""
    return _signed_in(server)


def _read_token(owner_client, scope="READ") -> str:
    r = owner_client.post(
        f"{API}/users/me/token",
        json={"description": f"{scope.lower()} token", "scope": scope},
    )
    assert r.status_code == 200, r.text
    return r.json()["token"]


# ---------------------------------------------------------------------------
# /ws/updates handshake
# ---------------------------------------------------------------------------


def test_updates_rejects_anonymous(server):
    """An unauthenticated client must not be able to open the update stream."""
    anon = TestClient(server.api)
    with pytest.raises(WebSocketDisconnect):
        with anon.websocket_connect(WS_UPDATES):
            pass


def test_updates_rejects_foreign_origin(owner_client):
    """Even with a valid session cookie, a cross-site Origin is refused (CSWSH):
    a malicious page can ride the victim's cookie, so the Origin guard is what
    actually stops it."""
    with pytest.raises(WebSocketDisconnect):
        with owner_client.websocket_connect(
            WS_UPDATES, headers={"origin": "https://evil.example"}
        ):
            pass


def test_updates_accepts_owner_cookie(owner_client):
    """The owner's same-origin cookie session is accepted."""
    with owner_client.websocket_connect(WS_UPDATES) as ws:
        # Sending a filter message round-trips without error → handshake good.
        ws.send_json({"type": "set_filters"})


def test_updates_ignores_a_message_that_is_not_an_object(server, owner_client):
    """A frame that parses to JSON other than an object is ignored like an
    unparseable one, and the filter message after it still applies."""
    with owner_client.websocket_connect(WS_UPDATES) as ws:
        ws.send_text("[1, 2]")
        ws.send_json({"type": "set_filters", "client_id": "after-a-list"})
        deadline = time.monotonic() + 5
        client_ids = set()
        while "after-a-list" not in client_ids and time.monotonic() < deadline:
            time.sleep(0.05)
            with server._ws_clients_lock:
                client_ids = {c.get("client_id") for c in server._ws_clients}
        assert "after-a-list" in client_ids, (
            "a message that was not an object ended the handler"
        )


def test_updates_closes_on_a_binary_frame_with_one_warning(
    server, owner_client, monkeypatch, caplog
):
    """The app sends only JSON text, so a binary frame closes the socket with
    1003 (unsupported data). The frames after it log nothing more."""
    with caplog.at_level(logging.WARNING, logger=broadcaster_module.__name__):
        updates_context = owner_client.websocket_connect(WS_UPDATES)
        updates_ws = updates_context.__enter__()
        try:
            server_socket = _registered_ws(server, broadcast=True)
            assert server_socket, "the socket must be tracked before it is sent to"
            close_codes = _record_closes(monkeypatch, server_socket)
            for _ in range(3):
                updates_ws.send_bytes(b"\x00\x01")
            deadline = time.monotonic() + 5
            while not close_codes and time.monotonic() < deadline:
                time.sleep(0.05)
        finally:
            with contextlib.suppress(WebSocketDisconnect, *_HARNESS_TEARDOWN):
                updates_context.__exit__(None, None, None)

    assert close_codes == [(1003, None)]
    warnings = [
        record
        for record in caplog.records
        if record.name == broadcaster_module.__name__
        and record.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1, [record.getMessage() for record in warnings]


def test_updates_accepts_read_token_via_query(server, owner_client):
    """A READ share token authenticates the handshake via ?token= (anonymous
    is rejected, so a cookie-less client connecting here proves the token was
    honoured)."""
    token = _read_token(owner_client)
    anon = TestClient(server.api)  # no session cookie - only the token can auth
    with anon.websocket_connect(f"{WS_UPDATES}?token={token}") as ws:
        ws.send_json({"type": "set_filters"})


def test_updates_refuses_an_unknown_bearer_token(server):
    """A bearer token that matches no stored token is refused before accept,
    with the same 1008 as no credential at all."""
    anon = TestClient(server.api)
    with pytest.raises(WebSocketDisconnect) as refused:
        with anon.websocket_connect(
            WS_UPDATES, headers={"authorization": "Bearer example-unknown-token"}
        ):
            pass
    assert refused.value.code == 1008


def test_updates_checks_a_bearer_token_off_the_event_loop(
    server, owner_client, monkeypatch
):
    """A bearer token is honoured, and checking it runs on a worker thread: a
    cache miss costs a bcrypt verify and waits on the vault, which on the loop
    would stall every other request and stream for that long."""
    token = _read_token(owner_client)
    loops_seen = []
    original = server.auth.authenticate_websocket

    def _authenticate(websocket):
        try:
            loops_seen.append(asyncio.get_running_loop())
        except RuntimeError:
            loops_seen.append(None)
        return original(websocket)

    monkeypatch.setattr(server.auth, "authenticate_websocket", _authenticate)
    anon = TestClient(server.api)
    with anon.websocket_connect(
        WS_UPDATES, headers={"authorization": f"Bearer {token}"}
    ) as ws:
        ws.send_json({"type": "set_filters"})
    assert loops_seen == [None], "the handshake authenticated on the event loop"


def test_handshake_checks_run_two_at_a_time(server, monkeypatch):
    """Handshakes are checked two at once, so a burst of them cannot take the
    threads that serve sync routes, and one waiting for its check holds no
    library read lease, which a library switch would wait to drain."""
    lock = threading.Lock()
    running = 0
    peak = 0
    release = threading.Event()

    def _authenticate(websocket):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        try:
            release.wait(timeout=10)
        finally:
            with lock:
                running -= 1
        return None

    monkeypatch.setattr(server.auth, "authenticate_websocket", _authenticate)
    anon = TestClient(server.api)

    def _handshake():
        with pytest.raises(WebSocketDisconnect) as refused:
            with anon.websocket_connect(WS_UPDATES):
                pass
        return refused.value.code

    # One portal, so the three handshakes share one event loop, as on a server.
    with start_blocking_portal() as portal:
        anon.portal = portal
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            handshakes = [pool.submit(_handshake) for _ in range(3)]
            try:
                assert _wait_until(lambda: running >= 2)
                assert not _wait_until(lambda: running > 2, timeout=0.5), (
                    f"{running} handshake checks ran at once"
                )
                assert sum(server.library_coordinator._readers.values()) == 2
            finally:
                release.set()
            assert [h.result(timeout=10) for h in handshakes] == [1008] * 3
    assert peak == 2


# ---------------------------------------------------------------------------
# Event delivery is scoped: only owner connections receive the global stream
# ---------------------------------------------------------------------------


def test_broadcast_delivers_only_to_owner_clients(server):
    """A resource-scoped / READ client (owner=False) may be connected but must
    never receive the owner-level vault-activity broadcast."""

    class _FakeWS:
        def __init__(self):
            self.received = []

        async def send_json(self, payload):
            self.received.append(payload)

    owner_ws = _FakeWS()
    scoped_ws = _FakeWS()
    with server._ws_clients_lock:
        saved = list(server._ws_clients)
        server._ws_clients = [
            {"ws": owner_ws, "filters": {}, "owner": True},
            {"ws": scoped_ws, "filters": {}, "owner": False},
        ]
    try:
        asyncio.run(server._broadcast_ws_event(EventType.CHANGED_TAGS, [1, 2, 3]))
    finally:
        with server._ws_clients_lock:
            server._ws_clients = saved

    assert len(owner_ws.received) == 1, "Owner must receive the event"
    assert owner_ws.received[0]["type"] == "tags_changed"
    assert scoped_ws.received == [], "Scoped client must receive no global events"


def test_switch_cleanup_closes_and_forgets_every_live_websocket(server):
    class _ClosableWS:
        def __init__(self):
            self.closed = None

        async def close(self, code, reason):
            self.closed = (code, reason)

    first = _ClosableWS()
    second = _ClosableWS()
    with server._ws_clients_lock:
        saved = list(server._ws_clients)
        server._ws_clients = [{"ws": first}, {"ws": second}]
    try:
        asyncio.run(server._close_all_websockets())
        assert first.closed == (1012, "Library switched")
        assert second.closed == (1012, "Library switched")
        assert server._ws_clients == []
    finally:
        with server._ws_clients_lock:
            server._ws_clients = saved


def test_a_close_past_the_bound_goes_out_when_the_peer_reads_again(server, monkeypatch):
    """The wait for a close to a peer that stopped reading gives up at the
    per-socket bound, but the close itself goes out once the peer reads again,
    so that tab still gets the reason that makes it reload."""

    class _PausedWS:
        def __init__(self):
            self.reading = asyncio.Event()
            self.closed = None

        async def close(self, code, reason):
            await self.reading.wait()
            self.closed = (code, reason)

    monkeypatch.setattr(server.auth, "_RESTORE_SOCKET_EXIT_SECONDS", 0.25)

    async def close_then_read_again():
        paused = _PausedWS()
        await server._close_websocket_clients([{"ws": paused}], "Library switched")
        paused.reading.set()
        await asyncio.sleep(0.05)
        return paused.closed

    assert asyncio.run(close_then_read_again()) == (1012, "Library switched")


def test_switch_cleanup_closes_the_rest_when_some_closes_never_return(
    server, monkeypatch
):
    """Closes that never return, as to peers that stopped reading, are
    abandoned after the per-socket bound, together, so the switch still
    closes every other socket within its own wait."""

    class _StuckWS:
        async def close(self, code, reason):
            await asyncio.Event().wait()

    class _ClosableWS:
        def __init__(self):
            self.closed = None

        async def close(self, code, reason):
            self.closed = (code, reason)

    monkeypatch.setattr(server.auth, "_RESTORE_SOCKET_EXIT_SECONDS", 0.25)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        live = _ClosableWS()
        stuck = [{"ws": _StuckWS(), "loop": loop} for _ in range(8)]
        server.close_websocket_snapshot_for_switch(
            stuck + [{"ws": live, "loop": loop}], timeout=1.0
        )
        assert live.closed == (1012, "Library switched")
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


def test_broadcast_closes_a_peer_that_stopped_reading_without_holding_the_rest(
    server, monkeypatch
):
    """A send that has not returned within the per-socket bound closes that
    socket with the reason that makes the tab refetch, while a live socket after
    it gets each event at once."""
    limit = 0.25
    monkeypatch.setattr(broadcaster_module, "_SEND_TIMEOUT_SECONDS", limit)
    live = _CaptureWS()

    class _StalledWS:
        def __init__(self):
            self.closed = None
            self.live_had_when_given_up = None

        async def send_json(self, payload):
            try:
                await asyncio.Event().wait()
            finally:
                if self.live_had_when_given_up is None:
                    self.live_had_when_given_up = [p["type"] for p in live.received]

        async def close(self, code, reason):
            self.closed = (code, reason)

    stalled = _StalledWS()
    stalled_client = {"ws": stalled, "filters": {}, "owner": True}

    async def broadcast_twice():
        await asyncio.wait_for(
            asyncio.gather(
                server._broadcast_ws_event(EventType.CHANGED_TAGS, [1]),
                server._broadcast_ws_event(EventType.CHANGED_DESCRIPTIONS, [2]),
            ),
            timeout=limit * 8,
        )

    with server._ws_clients_lock:
        saved = list(server._ws_clients)
        server._ws_clients = [
            stalled_client,
            {"ws": live, "filters": {}, "owner": True},
        ]
    try:
        asyncio.run(broadcast_twice())
        with server._ws_clients_lock:
            remaining = list(server._ws_clients)
    finally:
        with server._ws_clients_lock:
            server._ws_clients = saved

    assert "tags_changed" in stalled.live_had_when_given_up
    assert [p["type"] for p in live.received] == [
        "tags_changed",
        "descriptions_changed",
    ]
    assert stalled.closed == (1012, "Missed updates")
    assert stalled_client not in remaining


def test_overlapping_broadcasts_queue_no_more_sends_for_a_stalled_peer(
    server, monkeypatch
):
    """Overlapping broadcasts hand a peer that stopped reading a bounded number
    of sends, and take it out of the registry before closing it, so a broadcast
    that starts while the close waits sends it nothing."""
    limit = 0.25
    monkeypatch.setattr(broadcaster_module, "_SEND_TIMEOUT_SECONDS", limit)
    live = _CaptureWS()
    burst = _MAX_PENDING_SENDS + 3

    class _StalledWS:
        def __init__(self):
            self.sends = 0
            self.closes = 0
            self.registered_at_close = None
            self.closing = None
            self.release = None

        async def send_json(self, payload):
            self.sends += 1
            await asyncio.Event().wait()

        async def close(self, code, reason):
            self.closes += 1
            with server._ws_clients_lock:
                self.registered_at_close = stalled_client in server._ws_clients
            self.closing.set()
            await self.release.wait()

    stalled = _StalledWS()
    stalled_client = {"ws": stalled, "filters": {}, "owner": True}

    async def scenario():
        stalled.closing = asyncio.Event()
        stalled.release = asyncio.Event()
        tasks = [
            asyncio.create_task(server._broadcast_ws_event(EventType.CHANGED_TAGS, [n]))
            for n in range(burst)
        ]
        await asyncio.wait_for(stalled.closing.wait(), timeout=limit * 8)
        sends_before_close = stalled.sends
        await server._broadcast_ws_event(EventType.CHANGED_DESCRIPTIONS, [99])
        stalled.release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=limit * 8)
        return sends_before_close

    with server._ws_clients_lock:
        saved = list(server._ws_clients)
        server._ws_clients = [
            stalled_client,
            {"ws": live, "filters": {}, "owner": True},
        ]
    try:
        sends_before_close = asyncio.run(scenario())
        with server._ws_clients_lock:
            remaining = list(server._ws_clients)
    finally:
        with server._ws_clients_lock:
            server._ws_clients = saved

    assert sends_before_close == _MAX_PENDING_SENDS
    assert stalled.sends == _MAX_PENDING_SENDS
    assert stalled.registered_at_close is False
    assert stalled.closes == 1
    assert [p["type"] for p in live.received] == ["tags_changed"] * burst + [
        "descriptions_changed"
    ]
    assert stalled_client not in remaining


def test_a_peer_slower_than_a_burst_is_not_closed(server):
    """A peer that reads, only slower than a burst, has sends waiting while
    its write buffer is full. It is not closed for that, and gets every event
    once it reads."""
    live = _CaptureWS()
    burst = 32

    class _SlowWS:
        def __init__(self):
            self.reading = asyncio.Event()
            self.received = []
            self.closed = None

        async def send_json(self, payload):
            await self.reading.wait()
            self.received.append(payload["picture_ids"])

        async def close(self, code, reason):
            self.closed = (code, reason)

    slow = _SlowWS()
    slow_client = {"ws": slow, "filters": {}, "owner": True}

    async def live_has_the_burst():
        while len(live.received) < burst:
            await asyncio.sleep(0)

    async def scenario():
        tasks = [
            asyncio.create_task(server._broadcast_ws_event(EventType.CHANGED_TAGS, [n]))
            for n in range(burst)
        ]
        await asyncio.wait_for(live_has_the_burst(), timeout=5)
        slow.reading.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)

    with server._ws_clients_lock:
        saved = list(server._ws_clients)
        server._ws_clients = [slow_client, {"ws": live, "filters": {}, "owner": True}]
    try:
        asyncio.run(scenario())
        with server._ws_clients_lock:
            remaining = list(server._ws_clients)
    finally:
        with server._ws_clients_lock:
            server._ws_clients = saved

    assert slow.closed is None
    assert slow.received == [[n] for n in range(burst)]
    assert slow_client in remaining


# ---------------------------------------------------------------------------
# Origin-aware event envelope (X-Client-Id echo for slick grid updates)
# ---------------------------------------------------------------------------


class _CaptureWS:
    """An owner WebSocket stand-in that records the payloads it is sent."""

    def __init__(self):
        self.received = []

    async def send_json(self, payload):
        self.received.append(payload)


def _broadcast_capture(server, event_type, data):
    """Run ``_broadcast_ws_event`` against a single owner client, return payload."""
    ws = _CaptureWS()
    with server._ws_clients_lock:
        saved = list(server._ws_clients)
        server._ws_clients = [{"ws": ws, "filters": {}, "owner": True}]
    try:
        asyncio.run(server._broadcast_ws_event(event_type, data))
    finally:
        with server._ws_clients_lock:
            server._ws_clients = saved
    assert len(ws.received) == 1, f"Expected one payload, got {ws.received}"
    return ws.received[0]


# Every broadcast event type that reaches owner clients. The envelope contract
# is that EACH of these carries ``source`` and ``origin_client_id``.
_BROADCAST_EVENT_TYPES = [
    EventType.CHANGED_PICTURES,
    EventType.PICTURE_IMPORTED,
    EventType.CHANGED_TAGS,
    EventType.CLEARED_TAGS,
    EventType.CHANGED_DESCRIPTIONS,
    EventType.CHANGED_CHARACTERS,
    EventType.CHANGED_FACES,
]


@pytest.mark.parametrize("event_type", _BROADCAST_EVENT_TYPES)
def test_every_broadcast_carries_envelope(server, event_type):
    """Every owner-delivered event carries ``source`` + ``origin_client_id``,
    even when emitted with a bare id list (the defaults kick in)."""
    payload = _broadcast_capture(server, event_type, [1, 2, 3])
    assert "source" in payload, f"{event_type.name} missing source"
    assert "origin_client_id" in payload, f"{event_type.name} missing origin_client_id"
    # Bare list / no envelope data → background/external defaults.
    assert payload["source"] == "external"
    assert payload["origin_client_id"] is None


def test_import_envelope_ui_source_and_origin(server):
    """A UI-initiated import carries source 'ui', the originating client id, and
    change_kind 'added'."""
    payload = _broadcast_capture(
        server,
        EventType.PICTURE_IMPORTED,
        {
            "ids": [10, 11],
            "source": "ui",
            "origin_client_id": "tab-xyz",
            "change_kind": "added",
        },
    )
    assert payload["type"] == "picture_imported"
    assert payload["picture_ids"] == [10, 11]
    assert payload["source"] == "ui"
    assert payload["origin_client_id"] == "tab-xyz"
    assert payload["change_kind"] == "added"


def test_legacy_user_source_is_migrated_to_ui(server):
    """The legacy ``source: 'user'`` value migrates to ``'ui'`` on the wire."""
    payload = _broadcast_capture(
        server,
        EventType.PICTURE_IMPORTED,
        {"ids": [1], "source": "user"},
    )
    assert payload["source"] == "ui"


def test_external_import_is_source_external_origin_null(server):
    """An externally-ingested picture (no source/origin in data) is external."""
    payload = _broadcast_capture(server, EventType.PICTURE_IMPORTED, {"ids": [42]})
    assert payload["source"] == "external"
    assert payload["origin_client_id"] is None
    assert "change_kind" not in payload  # not set for external imports


def test_delete_carries_change_kind_removed(server):
    """A delete broadcast carries change_kind 'removed' and the origin id."""
    payload = _broadcast_capture(
        server,
        EventType.CHANGED_PICTURES,
        {
            "picture_ids": [7],
            "origin_client_id": "tab-del",
            "change_kind": "removed",
        },
    )
    assert payload["type"] == "pictures_changed"
    assert payload["picture_ids"] == [7]
    assert payload["change_kind"] == "removed"
    assert payload["origin_client_id"] == "tab-del"


def test_edit_carries_change_kind_updated_and_origin(server):
    """An in-UI edit broadcast carries change_kind 'updated' and the origin id."""
    payload = _broadcast_capture(
        server,
        EventType.CHANGED_PICTURES,
        {
            "picture_ids": [3, 4],
            "origin_client_id": "tab-edit",
            "change_kind": "updated",
            "fields": ["score"],
        },
    )
    assert payload["change_kind"] == "updated"
    assert payload["origin_client_id"] == "tab-edit"
    assert payload["fields"] == ["score"]


def test_tags_changed_dict_envelope_extracts_ids(server):
    """tags_changed accepts the dict envelope and still surfaces picture_ids."""
    payload = _broadcast_capture(
        server,
        EventType.CHANGED_TAGS,
        {
            "picture_ids": [5, 6],
            "origin_client_id": "tab-tag",
            "change_kind": "updated",
        },
    )
    assert payload["type"] == "tags_changed"
    assert payload["picture_ids"] == [5, 6]
    assert payload["origin_client_id"] == "tab-tag"


def test_x_client_id_header_populates_request_state(owner_client):
    """The OriginClientMiddleware reads X-Client-Id into request.state and a
    sane (<=200 char) value survives; an oversized one is dropped."""
    # A normal request with a header should succeed (echo-matching is opaque;
    # we assert the middleware doesn't break the request pipeline).
    r = owner_client.get(f"{API}/check-session", headers={"X-Client-Id": "tab-abc"})
    assert r.status_code == 200, r.text
    # An oversized header must not break the request either (it is ignored).
    r = owner_client.get(f"{API}/check-session", headers={"X-Client-Id": "x" * 5000})
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# AuthService.authenticate_websocket / is_websocket_origin_allowed
# ---------------------------------------------------------------------------


class _FakeHandshake:
    """Minimal stand-in for a Starlette WebSocket at handshake time."""

    def __init__(self, cookies=None, query=None, headers=None, client_ip=None):
        from starlette.datastructures import Headers

        self.cookies = cookies or {}
        self.query_params = query or {}
        self.headers = Headers(headers or {})
        self.client = types.SimpleNamespace(host=client_ip) if client_ip else None
        self.url = types.SimpleNamespace(path=WS_UPDATES)


def test_authenticate_websocket_cookie_is_owner(server):
    # Seed a live session id the way /login does.
    user = server.auth.get_user()
    server.auth.active_session_ids["sess-abc"] = user.id
    try:
        ws = _FakeHandshake(cookies={"session_id": "sess-abc"})
        auth = server.auth.authenticate_websocket(ws)
        assert auth == WebSocketAuth(
            user_id=user.id, is_owner=True, session_id="sess-abc"
        )
    finally:
        server.auth.active_session_ids.pop("sess-abc", None)


def test_authenticate_websocket_anonymous_returns_none(server):
    assert server.auth.authenticate_websocket(_FakeHandshake()) is None


def test_authenticate_websocket_read_token_is_not_owner(server, owner_client):
    token = _read_token(owner_client)
    ws = _FakeHandshake(query={"token": token})
    auth = server.auth.authenticate_websocket(ws)
    assert auth is not None
    assert auth.is_owner is False, "READ token must not be owner-scoped"


def test_authenticate_websocket_rejects_token_for_inactive_library(
    server, owner_client
):
    token = _read_token(owner_client)
    original_provider = server.auth.library_uuid_provider
    server.auth.library_uuid_provider = lambda: "inactive-library"
    try:
        assert (
            server.auth.authenticate_websocket(_FakeHandshake(query={"token": token}))
            is None
        )
        assert (
            server.auth.authenticate_websocket(
                _FakeHandshake(headers={"authorization": f"Bearer {token}"})
            )
            is None
        )
    finally:
        server.auth.library_uuid_provider = original_provider


def test_authenticate_websocket_accepts_a_token_that_covers_every_library(
    server, owner_client
):
    """The handshake reads the same pin as HTTP, so it honours the same opt-out
    (#1787). The refusal above is this test's control: same token shape, same
    inactive library, without the owner having widened it."""
    minted = owner_client.post(
        f"{API}/users/me/token", json={"description": "covers all", "scope": "READ"}
    )
    assert minted.status_code == 200, minted.text
    token = minted.json()["token"]
    handshake = _FakeHandshake(headers={"authorization": f"Bearer {token}"})
    original_provider = server.auth.library_uuid_provider
    try:
        server.auth.library_uuid_provider = lambda: "inactive-library"
        assert server.auth.authenticate_websocket(handshake) is None
        server.auth.library_uuid_provider = original_provider
        widened = owner_client.put(
            f"{API}/users/me/token/{minted.json()['token_id']}/libraries",
            json={"all_libraries": True},
        )
        assert widened.status_code == 200, widened.text
        server.auth.library_uuid_provider = lambda: "inactive-library"
        assert server.auth.authenticate_websocket(handshake) is not None
    finally:
        server.auth.library_uuid_provider = original_provider


@pytest.mark.parametrize("client_ip", ["8.8.8.8", "100.64.0.1"])
def test_authenticate_websocket_rejects_remote_all_bearer(
    server, owner_client, client_ip
):
    token = _read_token(owner_client, scope="ALL")
    auth = server.auth.authenticate_websocket(
        _FakeHandshake(
            headers={"authorization": f"Bearer {token}"}, client_ip=client_ip
        )
    )
    assert auth is None


def test_token_derived_cookie_websocket_keeps_library_pin(server):
    user = server.auth.get_user()
    server.auth._register_session(
        "token-cookie",
        user.id,
        token_public_id="public-token",
        token_library_uuid="library-a",
    )
    original_provider = server.auth.library_uuid_provider
    server.auth.library_uuid_provider = lambda: "library-b"
    try:
        assert (
            server.auth.authenticate_websocket(
                _FakeHandshake(cookies={"session_id": "token-cookie"})
            )
            is None
        )
    finally:
        server.auth.library_uuid_provider = original_provider
        server.auth._forget_session("token-cookie")


def _sign_out_after_the_next_read(monkeypatch, auth, session_id):
    """End *session_id* when the session lock is next released.

    In a handshake that is right after the session was read.
    """
    lock = auth._session_lock

    @contextlib.contextmanager
    def _read_then_sign_out():
        with lock:
            yield
        auth._session_lock = lock
        auth._forget_session(session_id)

    monkeypatch.setattr(auth, "_session_lock", _read_then_sign_out())


@pytest.mark.parametrize(
    "active_library, ends",
    [("library-a", False), ("library-a", True), ("library-b", True)],
    ids=["live", "ends-mid-handshake", "ends-mid-handshake-other-library"],
)
def test_a_token_session_opens_a_socket_with_all_its_limits(
    server, monkeypatch, active_library, ends
):
    """Whose session it is, its library limit and its expiry come from one
    read. If the session ends right after it, registration refuses the socket
    (test_a_handshake_checked_across_a_sign_out_is_refused). A session that has
    already ended is refused here."""
    user = server.auth.get_user()
    expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    handshake = _FakeHandshake(cookies={"session_id": "token-cookie"})
    monkeypatch.setattr(server.auth, "library_uuid_provider", lambda: active_library)
    server.auth._register_session(
        "token-cookie",
        user.id,
        token_public_id="public-token",
        token_library_uuid="library-a",
        token_expires_at=expires_at,
    )
    try:
        if ends:
            _sign_out_after_the_next_read(monkeypatch, server.auth, "token-cookie")
        auth = server.auth.authenticate_websocket(handshake)
        assert ("token-cookie" in server.auth.active_session_ids) is not ends
        if active_library == "library-a":
            assert auth == WebSocketAuth(
                user_id=user.id,
                is_owner=True,
                library_uuid="library-a",
                session_id="token-cookie",
                expires_at=expires_at,
            )
        else:
            assert auth is None
    finally:
        server.auth._forget_session("token-cookie")
    assert server.auth.authenticate_websocket(handshake) is None


def test_origin_check(server):
    origins = ["https://app.example"]
    rx = r"^https?://(localhost)(:\d+)?$"
    # Missing Origin (non-browser) → allowed through to the auth check.
    assert server.auth.is_websocket_origin_allowed(_FakeHandshake(), origins, rx)
    # Same-origin (Origin host == Host) → allowed.
    same = _FakeHandshake(
        headers={"origin": "http://myhost:9537", "host": "myhost:9537"}
    )
    assert server.auth.is_websocket_origin_allowed(same, [], None)
    # Configured allow-list / regex → allowed.
    allowed = _FakeHandshake(headers={"origin": "https://app.example", "host": "h"})
    assert server.auth.is_websocket_origin_allowed(allowed, origins, rx)
    regexed = _FakeHandshake(headers={"origin": "http://localhost", "host": "h"})
    assert server.auth.is_websocket_origin_allowed(regexed, [], rx)
    # Foreign Origin → rejected.
    evil = _FakeHandshake(headers={"origin": "https://evil.example", "host": "h"})
    assert not server.auth.is_websocket_origin_allowed(evil, origins, rx)


# ---------------------------------------------------------------------------
# Leases and drains
# ---------------------------------------------------------------------------


def test_updates_accept_failure_releases_generation_lease(
    server, owner_client, monkeypatch
):
    from starlette.websockets import WebSocket

    async def fail_accept(_self, *args, **kwargs):
        raise RuntimeError("injected accept failure")

    monkeypatch.setattr(WebSocket, "accept", fail_accept)
    leases = _capture_admission_leases(monkeypatch, server)
    with pytest.raises(RuntimeError, match="injected accept failure"):
        with owner_client.websocket_connect(WS_UPDATES):
            pass
    assert server.library_coordinator._readers == {}
    # Wrong if the restore lease outlives the failed handshake: every later
    # restore's drain then waits for it, times out and keeps sign-in closed.
    assert leases and leases[0] is not None
    assert leases[0] not in server.auth._active_restore_websockets


def test_updates_registration_failure_releases_generation_lease(
    server, owner_client, monkeypatch
):
    class ExplodingClients(list):
        def append(self, _client):
            raise RuntimeError("injected registration failure")

    leases = _capture_admission_leases(monkeypatch, server)
    original = server._ws_clients
    server._ws_clients = ExplodingClients(original)
    try:
        with pytest.raises(RuntimeError, match="injected registration failure"):
            with owner_client.websocket_connect(WS_UPDATES):
                pass
        assert server.library_coordinator._readers == {}
        assert leases and leases[0] is not None
        assert leases[0] not in server.auth._active_restore_websockets
    finally:
        server._ws_clients = original


def test_the_connected_frame_goes_before_an_event_broadcast_at_registration(
    server, owner_client, monkeypatch
):
    """A tab reads the epoch from the first frame to decide whether to re-read
    or reload, so no event may come before it, not even one broadcast the
    moment the socket is registered."""

    class BroadcastOnRegistration(list):
        def append(self, client):
            super().append(client)
            server.handle_vault_event(EventType.CHANGED_CHARACTERS)

    monkeypatch.setattr(
        server, "_ws_clients", BroadcastOnRegistration(server._ws_clients)
    )
    with owner_client.websocket_connect(WS_UPDATES) as websocket:
        assert websocket.receive_json()["type"] == "connected"
        # The event reached this socket, so the order above was tested.
        assert websocket.receive_json()["type"] == "characters_changed"


_PEER = ("127.0.0.1", 54321)


def _peer_socket(server):
    """The tracked server-side socket of the raw ASGI client, if registered."""
    with server._ws_clients_lock:
        for client in server._ws_clients:
            if client["ws"].scope.get("client") == _PEER:
                return client["ws"]
    return None


def _drive_updates_socket(server, owner_client, second_receive) -> list[str]:
    """Run one ``/ws/updates`` handler over raw ASGI and return what it sent.

    TestClient cannot place a server close between two receives, so the app
    is driven directly: the first receive connects, the second is
    ``second_receive``, and any further receive fails the test.
    """
    cookie = "; ".join(
        f"{name}={value}" for name, value in owner_client.cookies.items()
    )
    steps = iter([second_receive])
    sent: list[str] = []
    connected = False

    async def receive():
        nonlocal connected
        if not connected:
            connected = True
            return {"type": "websocket.connect"}
        step = next(steps, None)
        if step is None:
            raise AssertionError("the handler received after its socket ended")
        return await step()

    async def send(message):
        sent.append(message["type"])

    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "scheme": "ws",
        "path": WS_UPDATES,
        "raw_path": WS_UPDATES.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver"), (b"cookie", cookie.encode())],
        "client": _PEER,
        "server": ("testserver", 80),
        "subprotocols": [],
    }
    asyncio.run(server.api(scope, receive, send))
    assert _peer_socket(server) is None, "the handler left its socket tracked"
    assert all(
        entry[0].scope.get("client") != _PEER
        for entry in server.auth._active_restore_websockets.values()
    ), "the handler left its admission lease held"
    return sent


def test_updates_handler_ends_cleanly_when_closed_between_receives(
    server, owner_client
):
    """A restore or a switch closes the socket from another task, possibly
    after uvicorn handed the handler a message; the handler must then end,
    not receive again (which raises and is logged as an application error)."""
    closed = {}

    async def close_then_message():
        closed["ws"] = _peer_socket(server)
        await closed["ws"].close(code=1012)
        return {"type": "websocket.receive", "text": '{"type": "set_filters"}'}

    sent = _drive_updates_socket(server, owner_client, close_then_message)
    assert closed["ws"] is not None, "the socket never registered"
    assert sent == ["websocket.accept", "websocket.send", "websocket.close"]


def test_updates_handler_ends_when_the_client_disconnects(server, owner_client):
    """The other way: a client's own close still ends the handler."""

    async def disconnect():
        return {"type": "websocket.disconnect", "code": 1001}

    assert _drive_updates_socket(server, owner_client, disconnect) == [
        "websocket.accept",
        "websocket.send",
    ]


def test_library_switch_terminates_the_updates_socket(
    server, owner_client, tmp_path, monkeypatch
):
    """A real socket, a real switch: the old library's subscriber is closed
    with 1012 before the switch answers, and a socket opened afterwards gets
    a new epoch, which tells a tab that missed the close to reload. The
    session check gives the same epoch, so a tab whose first socket opens
    after a switch can tell too."""
    original = server.library_registry.active_library()
    target = server.library_registry.create(str(tmp_path / "ws-switch"), "WS switch")

    try:
        context = owner_client.websocket_connect(WS_UPDATES)
        websocket = context.__enter__()
        try:
            before = websocket.receive_json()
            assert before["type"] == "connected"
            checked = owner_client.get(f"{API}/check-session")
            assert checked.json()["epoch"] == before["epoch"], checked.text
            updates_ws = _registered_ws(server, broadcast=True)
            assert updates_ws is not None, "the socket did not register for the drain"
            close_codes = _record_closes(monkeypatch, updates_ws)

            response = owner_client.post(
                f"{API}/libraries/active", json={"uuid": target.uuid}
            )
            assert response.status_code == 200, response.text
            # The switch closes the claimed generation before it returns, so the
            # code the socket was closed with is already recorded. The handler's
            # own ``finally`` may close again afterwards; only the first close
            # is the drain's.
            assert close_codes[:1] == [(1012, "Library switched")], close_codes

            with pytest.raises((WebSocketDisconnect, *_HARNESS_TEARDOWN)) as excinfo:
                websocket.receive_text()
            if isinstance(excinfo.value, WebSocketDisconnect):
                assert excinfo.value.code == 1012
        finally:
            with contextlib.suppress(*_HARNESS_TEARDOWN):
                context.__exit__(None, None, None)
        with owner_client.websocket_connect(WS_UPDATES) as after:
            epoch_after = after.receive_json()["epoch"]
            assert epoch_after != before["epoch"]
        checked = owner_client.get(f"{API}/check-session")
        assert checked.json()["epoch"] == epoch_after, checked.text
    finally:
        if server.library_registry.active_library().uuid != original.uuid:
            server.library_switch.switch_to(original.uuid)


def test_restore_barrier_terminates_every_authenticated_websocket(
    server, owner_client, monkeypatch
):
    """The updates socket drains before cutover."""
    outcome = {}

    def _close_and_drain():
        try:
            server.auth.close_auth_for_restore()
        except BaseException as exc:
            outcome["error"] = exc

    updates_context = owner_client.websocket_connect(WS_UPDATES)
    updates_ws = updates_context.__enter__()
    try:
        assert updates_ws.receive_json()["type"] == "connected"
        server_socket = _registered_ws(server, broadcast=True)
        assert server_socket, "the socket must be tracked before the barrier"
        close_codes = _record_closes(monkeypatch, server_socket)

        thread = threading.Thread(target=_close_and_drain, daemon=True)
        thread.start()

        with pytest.raises((WebSocketDisconnect, *_HARNESS_TEARDOWN)) as updates_close:
            updates_ws.receive_text()

        thread.join(timeout=10)
        assert not thread.is_alive(), "WebSocket admission leases did not drain"
        assert "error" not in outcome, outcome.get("error")
        # What the barrier sent, recorded server-side: the client threads may or
        # may not have drained the frame before the portal tore them down.
        assert close_codes[:1] == [(1012, "Database restore in progress")], close_codes
        if isinstance(updates_close.value, WebSocketDisconnect):
            assert updates_close.value.code == 1012
        assert not server.auth._active_restore_websockets
    finally:
        # TestClient, unlike uvicorn, does not hand the handler a disconnect
        # when the server closes, so the barrier cancels this handler once its
        # wait runs out. TestClient reflects that cancellation from
        # ``__exit__`` even though the client already observed the clean close.
        with contextlib.suppress(*_HARNESS_TEARDOWN):
            updates_context.__exit__(None, None, None)
        server.auth.reopen_auth_after_restore()


def test_a_full_restore_gives_the_next_socket_a_new_epoch(server, owner_client):
    """A tab that reconnects after a full restore's drain can tell it missed
    the restore. One that reconnects after the restore started, but before
    its drain, keeps the epoch: the drain closes that socket and reloads the
    tab, and a new epoch as well would reload it twice."""

    def epoch():
        with owner_client.websocket_connect(WS_UPDATES) as websocket:
            frame = websocket.receive_json()
        assert frame["type"] == "connected"
        return frame["epoch"]

    first = epoch()
    for started in (
        {"snapshot_id": 1, "resource_type": "tags"},
        {"snapshot_id": 1, "resource_type": "full"},
        # A payload without the key is broadcast, not refused.
        {"snapshot_id": 1},
    ):
        server.handle_vault_event(EventType.RESTORE_STARTED, started)
        assert epoch() == first
    server.auth.close_auth_for_restore()
    server.auth.reopen_auth_after_restore()
    assert epoch() != first


def test_a_handshake_checked_across_a_restore_is_refused(
    server, owner_client, monkeypatch
):
    """A restore that closes and reopens the gate while a handshake's
    credential is being checked refuses it with 1012, since the check read the
    state the restore replaced. The next handshake is admitted."""
    original = server.auth.authenticate_websocket

    def _check_then_restore(websocket):
        ws_auth = original(websocket)
        server.auth.close_auth_for_restore()
        server.auth.reopen_auth_after_restore()
        return ws_auth

    monkeypatch.setattr(server.auth, "authenticate_websocket", _check_then_restore)
    with pytest.raises(WebSocketDisconnect) as refused:
        with owner_client.websocket_connect(WS_UPDATES):
            pass
    assert refused.value.code == 1012

    monkeypatch.setattr(server.auth, "authenticate_websocket", original)
    with owner_client.websocket_connect(WS_UPDATES) as ws:
        ws.send_json({"type": "set_filters"})


# ---------------------------------------------------------------------------
# A socket ends with the credential that opened it
# ---------------------------------------------------------------------------


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _tracked_socket(server, client_ws, tab: str):
    """The server-side socket behind *client_ws*, once it has named itself *tab*.

    The handler stores ``client_id`` only while it is receiving, so finding it
    also shows the socket is still served.
    """
    client_ws.send_json({"type": "set_filters", "client_id": tab})

    def find():
        with server._ws_clients_lock:
            for client in server._ws_clients:
                if client.get("client_id") == tab:
                    return client["ws"]
        return None

    assert _wait_until(lambda: find() is not None), f"socket {tab!r} is not served"
    return find()


@contextlib.contextmanager
def _updates_socket(client, path=WS_UPDATES, **kwargs):
    """An updates socket whose server-side close the harness may report on exit."""
    context = client.websocket_connect(path, **kwargs)
    websocket = context.__enter__()
    try:
        yield websocket
    finally:
        with contextlib.suppress(WebSocketDisconnect, *_HARNESS_TEARDOWN):
            context.__exit__(None, None, None)


@pytest.fixture
def quick_socket_exit(server, monkeypatch):
    """TestClient does not wake a handler when the server closes its socket,
    so each ended socket would hold its handler for the full exit bound."""
    monkeypatch.setattr(server.auth, "_RESTORE_SOCKET_EXIT_SECONDS", 0.1)


def _mint(owner_client, **fields) -> dict:
    r = owner_client.post(
        f"{API}/users/me/token", json={"description": "socket test", **fields}
    )
    assert r.status_code == 200, r.text
    return r.json()


def _served(server, websocket) -> bool:
    with server._ws_clients_lock:
        return any(client["ws"] is websocket for client in server._ws_clients)


def _closed_once(server, websocket, codes, reason="Credential ended") -> bool:
    """Whether *websocket* was closed with 1008 and *reason*, once, and is no
    longer served."""
    assert _wait_until(lambda: codes and not _served(server, websocket)), (
        f"the socket outlived its credential (closes {codes})"
    )
    return codes == [(1008, reason)]


def test_signing_out_closes_the_sessions_socket(
    server, owner_client, monkeypatch, quick_socket_exit
):
    """Logout ends the session and the socket it opened (1008). Another
    session's socket is still served."""
    other = _signed_in(server)
    with _updates_socket(owner_client) as ended_ws, _updates_socket(other) as kept_ws:
        ended = _tracked_socket(server, ended_ws, "signed-out")
        ended_codes = _record_closes(monkeypatch, ended)
        kept_codes = _record_closes(
            monkeypatch, _tracked_socket(server, kept_ws, "other-session")
        )

        assert owner_client.post(f"{API}/logout").status_code == 200

        assert _closed_once(server, ended, ended_codes)
        _tracked_socket(server, kept_ws, "other-session-after")
        assert kept_codes == []


def test_changing_the_password_closes_every_session_socket(
    server, owner_client, monkeypatch, quick_socket_exit
):
    """A password change ends every session, so every cookie socket closes.
    A READ token's socket is not a session's and is still served."""
    reader = TestClient(server.api)
    token = _read_token(owner_client)
    second = _signed_in(server)
    changed = False
    try:
        with (
            _updates_socket(owner_client) as first_ws,
            _updates_socket(second) as second_ws,
            _updates_socket(
                reader, headers={"Authorization": f"Bearer {token}"}
            ) as reader_ws,
        ):
            first = _tracked_socket(server, first_ws, "first-session")
            first_codes = _record_closes(monkeypatch, first)
            second_server_ws = _tracked_socket(server, second_ws, "second-session")
            second_codes = _record_closes(monkeypatch, second_server_ws)
            reader_codes = _record_closes(
                monkeypatch, _tracked_socket(server, reader_ws, "reader")
            )

            r = owner_client.post(
                f"{API}/users/me/auth",
                json={
                    "current_password": _OWNER_PASSWORD,
                    "new_password": "example-changed-password",
                },
            )
            assert r.status_code == 200, r.text
            changed = True

            assert _closed_once(server, first, first_codes)
            assert _closed_once(server, second_server_ws, second_codes)
            _tracked_socket(server, reader_ws, "reader-after")
            assert reader_codes == []
    finally:
        if changed:
            restorer = _signed_in(
                server, username="owner", password="example-changed-password"
            )
            r = restorer.post(
                f"{API}/users/me/auth",
                json={
                    "current_password": "example-changed-password",
                    "new_password": _OWNER_PASSWORD,
                },
            )
            assert r.status_code == 200, r.text


def test_deleting_a_token_closes_its_sockets(
    server, owner_client, monkeypatch, quick_socket_exit
):
    """The token's own socket and the socket of a session it signed in both
    close when it is deleted, each once though two sweeps reach the session's.
    The owner's password session socket stays."""
    minted = _mint(owner_client, scope="ALL")
    bearer = TestClient(server.api)
    token_session = _signed_in(server, token=minted["token"])
    with (
        _updates_socket(owner_client) as owner_ws,
        _updates_socket(
            bearer, headers={"Authorization": f"Bearer {minted['token']}"}
        ) as bearer_ws,
        _updates_socket(token_session) as session_ws,
    ):
        owner_codes = _record_closes(
            monkeypatch, _tracked_socket(server, owner_ws, "owner")
        )
        by_token = _tracked_socket(server, bearer_ws, "bearer")
        bearer_codes = _record_closes(monkeypatch, by_token)
        by_session = _tracked_socket(server, session_ws, "token-session")
        session_codes = _record_closes(monkeypatch, by_session)

        r = owner_client.delete(f"{API}/users/me/token/{minted['token_id']}")
        assert r.status_code == 200, r.text

        assert _closed_once(server, by_token, bearer_codes)
        assert _closed_once(server, by_session, session_codes)
        _tracked_socket(server, owner_ws, "owner-after")
        assert owner_codes == []


def test_revoking_a_share_link_closes_its_socket(
    server, owner_client, monkeypatch, quick_socket_exit
):
    """A revoked share link's socket closes; the owner's stays."""
    # A link is only minted for a set that exists.
    ensure_share_target(server, "picture_set", 9107)
    shared = _mint(
        owner_client, scope="READ", resource_type="picture_set", resource_id=9107
    )
    viewer = TestClient(server.api)
    with (
        _updates_socket(owner_client) as owner_ws,
        _updates_socket(viewer, f"{WS_UPDATES}?token={shared['token']}") as link_ws,
    ):
        owner_codes = _record_closes(
            monkeypatch, _tracked_socket(server, owner_ws, "owner")
        )
        by_link = _tracked_socket(server, link_ws, "share-link")
        link_codes = _record_closes(monkeypatch, by_link)

        r = owner_client.delete(
            f"{API}/users/me/tokens/by-resource",
            params={"resource_type": "picture_set", "resource_id": 9107},
        )
        assert r.status_code == 200 and r.json()["deleted_count"] == 1, r.text

        assert _closed_once(server, by_link, link_codes)
        _tracked_socket(server, owner_ws, "owner-after")
        assert owner_codes == []


def test_deleting_a_shared_object_closes_its_links_socket(
    server, owner_client, monkeypatch, quick_socket_exit
):
    """Deleting the set a link shares revokes the link, and the socket opened
    with it closes then, not on its next request: the id goes to the next set
    created. The owner's socket stays."""
    r = owner_client.post(f"{API}/picture_sets", json={"name": "socket shared set"})
    assert r.status_code == 200, r.text
    set_id = r.json()["picture_set"]["id"]
    shared = _mint(
        owner_client, scope="READ", resource_type="picture_set", resource_id=set_id
    )
    viewer = TestClient(server.api)
    with (
        _updates_socket(owner_client) as owner_ws,
        _updates_socket(viewer, f"{WS_UPDATES}?token={shared['token']}") as link_ws,
    ):
        owner_codes = _record_closes(
            monkeypatch, _tracked_socket(server, owner_ws, "owner")
        )
        by_link = _tracked_socket(server, link_ws, "deleted-set-link")
        link_codes = _record_closes(monkeypatch, by_link)

        deleted = owner_client.delete(f"{API}/picture_sets/{set_id}")
        assert deleted.status_code == 200, deleted.text

        assert _closed_once(server, by_link, link_codes)
        _tracked_socket(server, owner_ws, "owner-after")
        assert owner_codes == []


def test_changing_a_tokens_libraries_closes_its_sessions_sockets(
    server, owner_client, monkeypatch, quick_socket_exit
):
    """Changing the libraries a token covers ends the sessions it signed in,
    and their sockets. The token itself still covers the open library, so its
    own socket is still served."""
    minted = _mint(owner_client, scope="ALL")
    bearer = TestClient(server.api)
    token_session = _signed_in(server, token=minted["token"])
    with (
        _updates_socket(
            bearer, headers={"Authorization": f"Bearer {minted['token']}"}
        ) as bearer_ws,
        _updates_socket(token_session) as session_ws,
    ):
        bearer_codes = _record_closes(
            monkeypatch, _tracked_socket(server, bearer_ws, "bearer")
        )
        by_session = _tracked_socket(server, session_ws, "token-session")
        session_codes = _record_closes(monkeypatch, by_session)

        r = owner_client.put(
            f"{API}/users/me/token/{minted['token_id']}/libraries",
            json={"all_libraries": True},
        )
        assert r.status_code == 200, r.text

        assert _closed_once(server, by_session, session_codes)
        _tracked_socket(server, bearer_ws, "bearer-after")
        assert bearer_codes == []


@pytest.mark.parametrize("change", ["delete", "narrow"])
def test_the_comfyui_link_key_paths_close_the_keys_sockets(
    server, owner_client, monkeypatch, quick_socket_exit, change
):
    """Start-up revokes an orphaned link key and narrows a full-access one
    (``comfyui_link_service._delete_key`` / ``_narrow``). Either way what the
    key opened with its old reach, its own socket and a session it signed in,
    closes. The owner's socket stays."""
    from pixlstash.services import comfyui_link_service

    minted = _mint(owner_client, scope="ALL")
    public_id = minted["public_id"]
    bearer = TestClient(server.api)
    token_session = _signed_in(server, token=minted["token"])
    try:
        with (
            _updates_socket(owner_client) as owner_ws,
            _updates_socket(
                bearer, headers={"Authorization": f"Bearer {minted['token']}"}
            ) as bearer_ws,
            _updates_socket(token_session) as session_ws,
        ):
            owner_codes = _record_closes(
                monkeypatch, _tracked_socket(server, owner_ws, "owner")
            )
            by_bearer = _tracked_socket(server, bearer_ws, "link-key")
            bearer_codes = _record_closes(monkeypatch, by_bearer)
            by_session = _tracked_socket(server, session_ws, "link-key-session")
            session_codes = _record_closes(monkeypatch, by_session)

            if change == "delete":
                comfyui_link_service._delete_key(server, public_id)
            else:
                comfyui_link_service._narrow(server, public_id)

            assert _closed_once(server, by_bearer, bearer_codes)
            assert _closed_once(server, by_session, session_codes)
            _tracked_socket(server, owner_ws, "owner-after")
            assert owner_codes == []
    finally:
        owner_client.delete(f"{API}/users/me/token/{minted['token_id']}")


def test_a_handshake_checked_across_a_sign_out_is_refused(
    server, owner_client, monkeypatch
):
    """A sign-out that lands while a handshake's session is being checked
    refuses the handshake, since the check read the session before it ended.
    Another session's handshake is admitted."""
    original = server.auth.authenticate_websocket
    session_id = owner_client.cookies.get("session_id")

    def _check_then_sign_out(websocket):
        ws_auth = original(websocket)
        server.auth.logout(
            Response(), types.SimpleNamespace(cookies={"session_id": session_id})
        )
        return ws_auth

    monkeypatch.setattr(server.auth, "authenticate_websocket", _check_then_sign_out)
    with pytest.raises(WebSocketDisconnect) as refused:
        with owner_client.websocket_connect(WS_UPDATES):
            pass
    assert refused.value.code == 1012

    monkeypatch.setattr(server.auth, "authenticate_websocket", original)
    with _signed_in(server).websocket_connect(WS_UPDATES) as ws:
        ws.send_json({"type": "set_filters"})


def test_a_sign_out_that_ends_no_session_refuses_no_handshake(
    server, owner_client, monkeypatch
):
    """Anyone may sign out with any cookie. One that names no live session ends
    nothing, so a handshake whose check spans it is still admitted."""
    original = server.auth.authenticate_websocket
    stranger = TestClient(server.api, cookies={"session_id": "example-not-a-session"})
    sessions_before = dict(server.auth.active_session_ids)

    def _check_then_stray_sign_out(websocket):
        ws_auth = original(websocket)
        r = stranger.post(f"{API}/logout")
        assert r.status_code == 200, r.text
        return ws_auth

    monkeypatch.setattr(
        server.auth, "authenticate_websocket", _check_then_stray_sign_out
    )
    generation = server.auth.admission_generation()
    with owner_client.websocket_connect(WS_UPDATES) as ws:
        ws.send_json({"type": "set_filters"})
    assert server.auth.admission_generation() == generation
    assert dict(server.auth.active_session_ids) == sessions_before


def test_a_token_socket_closes_when_the_token_expires(
    server, owner_client, monkeypatch, quick_socket_exit
):
    """A socket opened with a token closes (1008) when the token expires,
    an ALL token's too, which is served the owner's events. A socket whose
    token has no expiry is still served."""
    lasting = TestClient(server.api)
    lasting_token = _read_token(owner_client)
    # Two tokens to mint and three handshakes to make before the expiry.
    soon = datetime.now(timezone.utc) + timedelta(seconds=4)
    expiring = {
        scope: _mint(owner_client, scope=scope, expires_at=soon.isoformat())["token"]
        for scope in ("READ", "ALL")
    }

    with _updates_socket(
        lasting, headers={"Authorization": f"Bearer {lasting_token}"}
    ) as lasting_ws:
        lasting_codes = _record_closes(
            monkeypatch, _tracked_socket(server, lasting_ws, "lasting")
        )
        with (
            _updates_socket(
                TestClient(server.api),
                headers={"Authorization": f"Bearer {expiring['READ']}"},
            ) as read_ws,
            _updates_socket(
                TestClient(server.api),
                headers={"Authorization": f"Bearer {expiring['ALL']}"},
            ) as all_ws,
        ):
            by_read = _tracked_socket(server, read_ws, "expiring-read")
            read_codes = _record_closes(monkeypatch, by_read)
            by_all = _tracked_socket(server, all_ws, "expiring-all")
            all_codes = _record_closes(monkeypatch, by_all)
            with server._ws_clients_lock:
                assert any(c["ws"] is by_all and c["owner"] for c in server._ws_clients)

            assert _closed_once(server, by_read, read_codes, "Token expired")
            assert _closed_once(server, by_all, all_codes, "Token expired")
        _tracked_socket(server, lasting_ws, "lasting-after")
        assert lasting_codes == []


def test_a_session_signed_in_with_an_expiring_token_ends_with_the_token(
    server, owner_client, monkeypatch, quick_socket_exit
):
    """#2931: a session signed in with an ALL token that expires is that token
    for as long as it lasts. Its open socket closes (1008) when the token
    expires, and from then on it is refused on HTTP and on a new handshake. The
    owner's password session and its socket are untouched."""
    # Wider than the token test's window: this one signs in and makes two
    # requests and two handshakes before the expiry.
    soon = datetime.now(timezone.utc) + timedelta(seconds=5)
    minted = _mint(owner_client, scope="ALL", expires_at=soon.isoformat())
    token_session = _signed_in(server, token=minted["token"])
    # Before it expires the session is the owner, on HTTP as on the socket.
    assert token_session.get(f"{API}/projects").status_code == 200
    assert token_session.get(f"{API}/check-session").status_code == 200

    with (
        _updates_socket(owner_client) as owner_ws,
        _updates_socket(token_session) as session_ws,
    ):
        owner_codes = _record_closes(
            monkeypatch, _tracked_socket(server, owner_ws, "password-session")
        )
        by_session = _tracked_socket(server, session_ws, "expiring-session")
        session_codes = _record_closes(monkeypatch, by_session)

        assert _closed_once(server, by_session, session_codes, "Token expired")
        _tracked_socket(server, owner_ws, "password-session-after")
        assert owner_codes == []

    assert datetime.now(timezone.utc) >= soon
    assert token_session.get(f"{API}/projects").status_code == 401
    assert token_session.get(f"{API}/check-session").status_code == 401
    with pytest.raises(WebSocketDisconnect) as refused:
        with token_session.websocket_connect(WS_UPDATES):
            pass
    assert refused.value.code == 1008
    assert owner_client.get(f"{API}/projects").status_code == 200


def test_a_broadcast_closes_a_socket_past_its_tokens_expiry(
    server, owner_client, monkeypatch, quick_socket_exit
):
    """#2931: the expiry timer runs on the loop's clock, which stops while the
    machine sleeps, so it can fire late. A broadcast once the wall clock is past
    the token's expiry sends that socket nothing and closes it (1008), and
    closes a READ token's socket too, which is sent no events. The password
    session's socket is still sent the event. The sockets close even if the
    clock steps back before the expiry after the broadcast has read it."""
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    minted = _mint(owner_client, scope="ALL", expires_at=later.isoformat())
    token_session = _signed_in(server, token=minted["token"])
    sent = {}

    def _record_sends(websocket, tab):
        sent[tab] = []
        send_json = websocket.send_json

        async def _send_json(data, mode="text"):
            sent[tab].append(data["type"])
            await send_json(data, mode=mode)

        monkeypatch.setattr(websocket, "send_json", _send_json)

    class _TwoHoursOn(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(hours=2)

    read_token = _mint(owner_client, scope="READ", expires_at=later.isoformat())
    with (
        _updates_socket(owner_client) as owner_ws,
        _updates_socket(token_session) as session_ws,
        _updates_socket(
            TestClient(server.api),
            headers={"Authorization": f"Bearer {read_token['token']}"},
        ) as read_ws,
    ):
        _record_sends(_tracked_socket(server, owner_ws, "password"), "password")
        by_session = _tracked_socket(server, session_ws, "expired")
        _record_sends(by_session, "expired")
        session_codes = _record_closes(monkeypatch, by_session)
        by_read = _tracked_socket(server, read_ws, "expired-read")
        read_codes = _record_closes(monkeypatch, by_read)
        # The wall clock moves on, as over a sleep; the expiry timer does not.
        # Only the broadcast's clock moves: a later read in auth would find the
        # token unexpired, as after a step back.
        monkeypatch.setattr(broadcaster_module, "datetime", _TwoHoursOn)
        asyncio.run_coroutine_threadsafe(
            server._broadcast_ws_event(
                EventType.CHANGED_PICTURES, {"picture_ids": [1]}
            ),
            server._ws_loop,
        ).result(timeout=5)

        assert sent == {"password": ["pictures_changed"], "expired": []}
        assert _closed_once(server, by_session, session_codes, "Token expired")
        assert _closed_once(server, by_read, read_codes, "Token expired")


def test_overlapping_broadcasts_close_an_expired_tokens_socket_once(
    server, owner_client, monkeypatch
):
    """A socket closed for its expired token stays registered until its handler
    ends, which can take ``_RESTORE_SOCKET_EXIT_SECONDS``, and a broadcast can
    start while an earlier one still waits on a send. Only one of them
    schedules the close."""
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    minted = _mint(owner_client, scope="ALL", expires_at=later.isoformat())
    token_session = _signed_in(server, token=minted["token"])
    scheduled = []
    schedule = server.auth._schedule_websocket_termination

    def _record_schedule(websocket, *args, **kwargs):
        scheduled.append((websocket, kwargs["reason"]))
        schedule(websocket, *args, **kwargs)

    monkeypatch.setattr(
        server.auth, "_schedule_websocket_termination", _record_schedule
    )
    held, release = threading.Event(), threading.Event()

    def _hold_first_send(websocket):
        send_json = websocket.send_json

        async def _send_json(data, mode="text"):
            if not held.is_set():
                held.set()
                while not release.is_set():
                    await asyncio.sleep(0.01)
            await send_json(data, mode=mode)

        monkeypatch.setattr(websocket, "send_json", _send_json)

    class _TwoHoursOn(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(hours=2)

    def _broadcast():
        return asyncio.run_coroutine_threadsafe(
            server._broadcast_ws_event(
                EventType.CHANGED_PICTURES, {"picture_ids": [1]}
            ),
            server._ws_loop,
        )

    with _updates_socket(token_session) as session_ws:
        by_session = _tracked_socket(server, session_ws, "expired-overlap")
        with _updates_socket(owner_client) as owner_ws:
            _hold_first_send(_tracked_socket(server, owner_ws, "password-held"))
            monkeypatch.setattr(broadcaster_module, "datetime", _TwoHoursOn)
            monkeypatch.setattr("pixlstash.auth.datetime", _TwoHoursOn)
            first = _broadcast()
            try:
                assert held.wait(5), "the first broadcast never reached its send"
                _broadcast().result(timeout=5)
            finally:
                release.set()
            first.result(timeout=5)

    assert [reason for ws, reason in scheduled if ws is by_session] == ["Token expired"]


class _ClosingSocket:
    """A server-side socket that, as uvicorn does, wakes its handler on close."""

    def __init__(self):
        self.closed = asyncio.Event()
        self.application_state = WebSocketState.CONNECTED

    async def close(self, code, reason):
        if self.application_state is WebSocketState.DISCONNECTED:
            raise RuntimeError('Cannot call "send" once a close message has been sent.')
        self.application_state = WebSocketState.DISCONNECTED
        self.closed.set()


_RESTORE_CLOSE = {"code": 1012, "reason": "Database restore in progress", "lease": None}


def _auth_service(exit_seconds: float) -> AuthService:
    auth = AuthService(
        db=None, server_config={}, server_config_path="", logger=MagicMock()
    )
    auth._RESTORE_SOCKET_EXIT_SECONDS = exit_seconds
    return auth


def test_the_restore_barrier_lets_a_closed_handler_end_by_itself():
    """A handler woken by the close returns; it is not cancelled. A cancel
    raced uvicorn's queued disconnect and was logged with a traceback."""
    auth = _auth_service(exit_seconds=5.0)
    socket = _ClosingSocket()

    async def handler():
        await socket.closed.wait()
        return "ended"

    async def run():
        task = asyncio.create_task(handler())
        await asyncio.sleep(0)
        await auth._terminate_authenticated_websocket(socket, task, **_RESTORE_CLOSE)
        # Read before the loop runs again: the termination waited for the
        # handler rather than returning while it was only woken.
        return task, task.done()

    task, ended_first = asyncio.run(run())
    assert ended_first, "the termination returned before the handler ended"
    assert not task.cancelled(), "the handler was cancelled, not left to end"
    assert task.result() == "ended"


def test_the_restore_barrier_cancels_a_handler_that_does_not_end():
    """The other way: a handler that ignores the close is still cancelled."""
    auth = _auth_service(exit_seconds=0.05)
    socket = _ClosingSocket()

    async def run():
        task = asyncio.create_task(asyncio.Event().wait())
        await asyncio.sleep(0)
        await asyncio.wait_for(
            auth._terminate_authenticated_websocket(socket, task, **_RESTORE_CLOSE),
            timeout=5,
        )
        await asyncio.wait({task}, timeout=5)
        ended = task.cancelled()
        task.cancel()
        return ended

    assert asyncio.run(run()), "a handler that never ended was left running"
    assert socket.closed.is_set()


class _PeerNotReadingSocket(_ClosingSocket):
    """A socket whose peer stopped reading: as on uvicorn, the close frame is
    not written until the peer reads again, and only then is the handler
    woken. A cancelled close never writes it."""

    def __init__(self):
        super().__init__()
        self.reading = asyncio.Event()
        self.frames = []

    async def close(self, code, reason):
        if self.application_state is WebSocketState.DISCONNECTED:
            raise RuntimeError('Cannot call "send" once a close message has been sent.')
        # Starlette marks the socket closed before handing the close on.
        self.application_state = WebSocketState.DISCONNECTED
        await self.reading.wait()
        self.frames.append((code, reason))
        self.closed.set()


def test_the_restore_drain_does_not_wait_on_a_close_to_a_stalled_tab():
    """A tab that stopped reading cannot be sent its restore close within the
    bound. Its handler is not cancelled, which would drop the connection with
    no reason and send the tab down the plain reconnect path; its lease is
    released instead, so the drain goes on. When the tab reads again it gets
    the reason, and its handler ends by itself."""
    auth = _auth_service(exit_seconds=0.1)
    auth._RESTORE_DRAIN_TIMEOUT_SECONDS = 5.0
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    socket = _PeerNotReadingSocket()
    session = WebSocketAuth(user_id=1, is_owner=True, session_id="example-session")

    async def handler():
        lease = auth.register_authenticated_websocket(
            socket, session, auth.admission_generation()
        )
        try:
            await socket.closed.wait()
        finally:
            auth.unregister_authenticated_websocket(lease)

    try:
        handler_task = asyncio.run_coroutine_threadsafe(_start(handler()), loop).result(
            timeout=5
        )
        while not auth._active_restore_websockets:
            time.sleep(0.01)

        auth.close_auth_for_restore()

        assert not auth._active_restore_websockets
        assert socket.frames == [], "the close went out before the tab read"
        assert not handler_task.done(), "the handler ended while its close waited"

        loop.call_soon_threadsafe(socket.reading.set)
        asyncio.run_coroutine_threadsafe(
            asyncio.wait({handler_task}, timeout=5), loop
        ).result(timeout=10)
        assert socket.frames == [(1012, "Database restore in progress")]
        assert handler_task.done() and not handler_task.cancelled()
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


async def _start(coro):
    task = asyncio.ensure_future(coro)
    await asyncio.sleep(0)
    return task


def test_a_second_close_joins_one_still_waiting_on_its_peer():
    """A broadcast's close to a stalled tab, then a restore and a credential
    end, all reach one socket. The later ones join the first close rather than
    giving up on it and ending the handler, so the tab still gets the first
    reason and the handler is never cancelled."""
    auth = _auth_service(exit_seconds=0.05)
    socket = _PeerNotReadingSocket()

    async def run():
        handler = await _start(socket.closed.wait())
        first = auth.close_websocket(socket, code=1012, reason="Missed updates")
        terminations = [
            asyncio.create_task(
                auth._terminate_authenticated_websocket(socket, handler, **close)
            )
            for close in (
                _RESTORE_CLOSE,
                {"code": 1008, "reason": "Credential ended", "lease": None},
            )
        ]
        await asyncio.sleep(0.3)
        cancelled_while_waiting = handler.cancelled()
        socket.reading.set()
        await asyncio.wait_for(asyncio.gather(first, *terminations), timeout=5)
        return cancelled_while_waiting, handler.cancelled()

    cancelled_while_waiting, cancelled = asyncio.run(run())
    assert not cancelled_while_waiting, "a later close ended the handler"
    assert not cancelled
    assert socket.frames == [(1012, "Missed updates")]


def test_a_close_registered_under_a_reused_id_is_not_joined(monkeypatch):
    """An id can name a newer socket once the older one's close has ended
    and before its entry is dropped. The newer socket gets its own close, and
    the older close's ending does not drop the newer one's entry."""
    auth = _auth_service(exit_seconds=0.05)
    monkeypatch.setattr("pixlstash.auth.id", lambda _obj: 1, raising=False)
    older, newer = _ClosingSocket(), _PeerNotReadingSocket()

    async def run():
        first = auth.close_websocket(older, code=1012, reason="Missed updates")
        # The older close ends here; its entry is dropped by a callback that
        # runs only on the loop's next pass, after this resumes.
        await asyncio.sleep(0)
        assert first.done() and auth._closes_awaiting_peer
        second = auth.close_websocket(newer, code=1008, reason="Credential ended")
        await asyncio.sleep(0)
        still_registered = auth._close_awaiting_peer(newer) is second
        newer.reading.set()
        await asyncio.wait_for(second, timeout=5)
        return second is first, still_registered

    joined, still_registered = asyncio.run(run())
    assert not joined, "a newer socket joined an older socket's close"
    assert still_registered, "the older close dropped the newer one's entry"
    assert newer.frames == [(1008, "Credential ended")]


def test_a_handler_still_running_after_a_late_close_is_cancelled():
    """The handler bound still applies once a late close has gone out: a
    handler that ignores it is cancelled, the bound after the frame."""
    auth = _auth_service(exit_seconds=0.05)
    socket = _PeerNotReadingSocket()

    async def run():
        handler = await _start(asyncio.Event().wait())
        termination = asyncio.create_task(
            auth._terminate_authenticated_websocket(socket, handler, **_RESTORE_CLOSE)
        )
        await asyncio.sleep(0.2)
        waited = not handler.done()
        socket.reading.set()
        await asyncio.wait_for(termination, timeout=5)
        await asyncio.wait({handler}, timeout=5)
        return waited, handler.cancelled()

    waited, cancelled = asyncio.run(run())
    assert waited, "the handler was ended before its close went out"
    assert cancelled, "a handler that ignored its close was left running"
    assert socket.frames == [(1012, "Database restore in progress")]


@pytest.mark.parametrize(
    "credential, named",
    [
        ({"token_public_id": "tok-public"}, "203.0.113.7, token tok-public"),
        ({"session_id": "session-cookie-value"}, "203.0.113.7, a session"),
    ],
)
def test_a_scheduled_close_that_raises_is_logged(credential, named):
    """Nothing reads a scheduled close's future, so an error the close raises
    other than its timeout must reach the log from there, naming the socket by
    its peer and token but never by its session's cookie value."""
    auth = _auth_service(exit_seconds=0.05)
    failure = RuntimeError("send failed")

    class _FailingSocket:
        application_state = WebSocketState.CONNECTED
        client = types.SimpleNamespace(host="203.0.113.7", port=5150)

        async def close(self, code, reason):
            raise failure

    async def run():
        auth._schedule_websocket_termination(
            _FailingSocket(),
            asyncio.get_running_loop(),
            None,
            WebSocketAuth(user_id=1, is_owner=False, **credential),
            code=1008,
            reason="Credential ended",
            lease=None,
        )
        for _ in range(200):
            if auth._logger.error.called:
                return
            await asyncio.sleep(0.01)

    asyncio.run(run())
    auth._logger.error.assert_called_once()
    args, kwargs = auth._logger.error.call_args
    assert "Credential ended" in args
    assert named in args
    assert kwargs["exc_info"] is failure


def test_a_token_socket_closes_on_waking_from_a_sleep_its_token_expired_in(
    monkeypatch,
):
    """The loop's clock stops while the machine sleeps. A socket whose token
    expired during the sleep closes at the first check after waking, not the
    length of the sleep late."""
    auth = _auth_service(exit_seconds=1.0)
    auth._WEBSOCKET_EXPIRY_CHECK_SECONDS = 0.05
    closes = []

    class _RecordingSocket(_ClosingSocket):
        async def close(self, code, reason):
            closes.append((code, reason))
            await super().close(code, reason)

    class _TwoHoursLater(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(hours=2)

    socket = _RecordingSocket()
    expiring = WebSocketAuth(
        user_id=1,
        is_owner=True,
        token_public_id="tok-public",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )

    async def handler():
        lease = auth.register_authenticated_websocket(
            socket, expiring, auth.admission_generation()
        )
        await socket.closed.wait()
        auth.unregister_authenticated_websocket(lease)

    async def run():
        task = asyncio.create_task(handler())
        await asyncio.sleep(0.2)
        assert closes == [], "the socket closed before its token expired"
        monkeypatch.setattr("pixlstash.auth.datetime", _TwoHoursLater)
        await asyncio.wait({task}, timeout=2)
        task.cancel()

    asyncio.run(run())
    assert closes == [(1008, "Token expired")]


def test_a_broadcasts_check_leaves_the_sockets_timer_pending():
    """A check without ``rearm`` can run on another loop than the socket's, as
    a broadcast's does, where arming or cancelling the socket's timer is
    unsafe. A token still an hour from expiry, checked from another thread,
    leaves the socket's timer pending, to check again when it fires."""
    auth = _auth_service(exit_seconds=1.0)
    expiring = WebSocketAuth(
        user_id=1,
        is_owner=True,
        token_public_id="tok-public",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )

    async def run():
        lease = auth.register_authenticated_websocket(
            _ClosingSocket(), expiring, auth.admission_generation()
        )
        pending = auth._active_restore_websockets[lease][4]
        await asyncio.to_thread(auth.check_websocket_expiry, lease)
        kept = auth._active_restore_websockets[lease][4]
        cancelled = pending.cancelled()
        auth.unregister_authenticated_websocket(lease)
        return pending, kept, cancelled

    pending, kept, cancelled = asyncio.run(run())
    assert kept is pending, "the check armed a timer from another thread"
    assert not cancelled, "the check cancelled the socket's timer"


def test_a_close_that_cannot_be_scheduled_is_logged_with_its_traceback():
    """A socket whose loop has closed cannot have its close scheduled; the log
    names the socket and keeps the traceback of why."""
    auth = _auth_service(exit_seconds=0.05)
    loop = asyncio.new_event_loop()
    loop.close()
    socket = types.SimpleNamespace(
        client=types.SimpleNamespace(host="203.0.113.7", port=5150)
    )

    auth._schedule_websocket_termination(
        socket,
        loop,
        None,
        WebSocketAuth(user_id=1, is_owner=False, token_public_id="tok-public"),
        code=1008,
        reason="Credential ended",
        lease=None,
    )

    auth._logger.error.assert_called_once()
    args, kwargs = auth._logger.error.call_args
    assert "203.0.113.7, token tok-public" in args
    assert kwargs.get("exc_info") is True


# ---------------------------------------------------------------------------
# The HTTP authz gate must NEVER run on a WebSocket route
# ---------------------------------------------------------------------------


def test_authz_gate_noops_on_websocket_scope():
    """Regression: the HTTP authz gate must no-op on a WebSocket connection.

    The gate is mounted router-wide (``dependencies=[Depends(self.authz)]``), so
    FastAPI also attaches it to ``@router.websocket`` routes in those routers.
    WS routes are out of the HTTP gate by design (their chokepoint is
    ``authenticate_websocket``). The gate must therefore resolve harmlessly and
    enforce nothing on a WS scope: it must not crash the handshake (the old
    ``request: Request`` param did - ``TypeError: missing 'request'``) and, even
    when ENFORCING against an empty registry (which 403s any *HTTP* route as an
    undeclared miss), a WS connection must return ``None`` before that lookup.
    """
    from starlette.websockets import WebSocket

    from pixlstash.authz.gate import AuthzGate

    # enforcing=True + empty registry: an HTTP route with no declaration would be
    # denied 403 here. A WS connection must short-circuit before that.
    gate = AuthzGate(registry={}, enforcing=True)
    ws = WebSocket(
        {"type": "websocket", "path": "/api/v1/ws/updates", "headers": []},
        receive=None,
        send=None,
    )
    assert asyncio.run(gate(ws)) is None


# ---------------------------------------------------------------------------
# workflows_changed: the wire frame a workflow write raises (v1.12 B4)
#
# Here rather than beside the routes that emit it, because what the routes can
# reach is the ``data`` dict they built: a listener on the vault asserts the
# emitter's own dict back to itself and never touches the broadcaster. The
# frame documented in integration_architecture.md §8 is only observable on the
# other side of ``_broadcast_ws_event``, which is what this module's capture
# harness gives.
# ---------------------------------------------------------------------------


def test_a_workflow_change_goes_out_as_its_own_frame(server):
    """The documented shape, field by field.

    §8 promises a `workflows_changed` frame carrying `keys` and `reason`. It is
    not `pictures_changed`: a card is not a picture, its key is not a picture
    id, and a client reading this as an empty picture event would reload the
    grid it is not looking at and never the view that changed.
    """
    payload = _broadcast_capture(
        server,
        EventType.CHANGED_WORKFLOWS,
        {
            "keys": ["abc", "def"],
            "reason": "stacks",
            "source": "ui",
            "origin_client_id": "example-tab",
        },
    )
    assert payload["type"] == "workflows_changed"
    assert payload["event"] == "CHANGED_WORKFLOWS"
    assert payload["keys"] == ["abc", "def"]
    assert payload["reason"] == "stacks"
    assert payload["source"] == "ui"
    assert payload["origin_client_id"] == "example-tab"
    assert "picture_ids" not in payload


def test_a_regrouped_workflow_change_carries_where_each_retired_id_went(server):
    """`renamed` is `{old id: new id}`, strings only, and `{}` for every reason
    that did not set it, so a client can read it unconditionally (#1696)."""
    payload = _broadcast_capture(
        server,
        EventType.CHANGED_WORKFLOWS,
        {
            "keys": ["auto:old", "auto:new"],
            "reason": "regrouped",
            "renamed": {"auto:old": "auto:new"},
        },
    )
    assert payload["reason"] == "regrouped"
    assert payload["renamed"] == {"auto:old": "auto:new"}
    assert payload["source"] == "external" and payload["origin_client_id"] is None
    for data in ({"keys": ["k"], "reason": "changed"}, {"renamed": ["not", "a map"]}):
        assert (
            _broadcast_capture(server, EventType.CHANGED_WORKFLOWS, data)["renamed"]
            == {}
        )


def test_an_unknown_workflow_change_reason_degrades_rather_than_vanishes(server):
    """§8's allowlist rule, in both directions.

    `reason` is a closed set that **degrades** an unknown value to `changed`
    rather than rejecting the event: a client must be able to treat any frame
    as "look again", so an emit site naming something else must still arrive.
    """
    from pixlstash.ws.broadcaster import DEFAULT_REASON, WORKFLOW_CHANGE_REASONS

    for reason in WORKFLOW_CHANGE_REASONS:
        payload = _broadcast_capture(
            server, EventType.CHANGED_WORKFLOWS, {"keys": [], "reason": reason}
        )
        assert payload["reason"] == reason, f"{reason} was not carried through"
    for bad in ("renamed", "", None, 7):
        payload = _broadcast_capture(
            server, EventType.CHANGED_WORKFLOWS, {"keys": ["x"], "reason": bad}
        )
        assert payload["reason"] == DEFAULT_REASON, f"{bad!r} was not degraded"
        assert payload["keys"] == ["x"], "the event itself must still arrive"


def test_a_workflow_change_reaches_a_client_whatever_its_grid_filters(server):
    """A card is not a picture, so no grid filter says anything about it.

    `_should_send_ws_update` is what would drop it, and a client filtering its
    grid to one character still has the Workflows view open.
    """
    ws = _CaptureWS()
    with server._ws_clients_lock:
        saved = list(server._ws_clients)
        server._ws_clients = [
            {"ws": ws, "filters": {"character_id": 7, "rating": 5}, "owner": True}
        ]
    try:
        asyncio.run(
            server._broadcast_ws_event(
                EventType.CHANGED_WORKFLOWS, {"keys": ["k"], "reason": "changed"}
            )
        )
    finally:
        with server._ws_clients_lock:
            server._ws_clients = saved
    assert [frame["type"] for frame in ws.received] == ["workflows_changed"]
