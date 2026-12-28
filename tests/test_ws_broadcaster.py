"""Unit tests for the WebSocket broadcaster (pixlstash/ws/broadcaster.py).

Pins the load-bearing §15 invariant (docs/backend_architecture.md): the
broadcaster runs on a different task than the request, where the
``origin_client_id`` contextvar is dead, so it must derive every envelope field
from the event ``data`` dict ONLY - never from the contextvar. A relocation is
exactly the kind of change that could silently reintroduce a contextvar read,
so this test guards against it directly.
"""

import asyncio
import concurrent.futures
import logging
import threading
import time
from pathlib import Path

import pytest
from fastapi import WebSocket, WebSocketDisconnect
from fastapi.websockets import WebSocketState

from pixlstash.event_types import EventType
from pixlstash.utils.request_origin import origin_client_id_var
from pixlstash.utils.service import picture_stats
from pixlstash.ws.broadcaster import WsBroadcasterMixin


def test_source_from_defaults_to_external_and_reads_data():
    assert WsBroadcasterMixin._source_from(None) == "external"
    assert WsBroadcasterMixin._source_from({}) == "external"
    assert WsBroadcasterMixin._source_from({"source": "ui"}) == "ui"
    # Legacy "user" migrates to "ui".
    assert WsBroadcasterMixin._source_from({"source": "user"}) == "ui"
    # Unknown values fall back to the external default.
    assert WsBroadcasterMixin._source_from({"source": "bogus"}) == "external"


def test_origin_from_defaults_to_none_and_reads_data():
    assert WsBroadcasterMixin._origin_from(None) is None
    assert WsBroadcasterMixin._origin_from({}) is None
    assert WsBroadcasterMixin._origin_from({"origin_client_id": "tab-1"}) == "tab-1"
    # Non-string origins are ignored.
    assert WsBroadcasterMixin._origin_from({"origin_client_id": 123}) is None


def test_change_kind_and_picture_ids_read_from_data():
    assert WsBroadcasterMixin._change_kind_from({"change_kind": "removed"}) == "removed"
    assert WsBroadcasterMixin._change_kind_from({"change_kind": "bogus"}) is None
    assert WsBroadcasterMixin._change_kind_from([1, 2]) is None

    # Every declared wire value survives the allowlist. The gate DROPS an
    # unrecognised value rather than raising, so a kind missing from
    # ``CHANGE_KINDS`` fails silently and the SPA falls back to "updated" -
    # which for a lifecycle change leaves a 404-clickable card behind.
    for kind in WsBroadcasterMixin.CHANGE_KINDS:
        assert WsBroadcasterMixin._change_kind_from({"change_kind": kind}) == kind
    # ``restored`` in particular: a scrapheap undo/restore is NOT an import.
    assert (
        WsBroadcasterMixin._change_kind_from({"change_kind": "restored"}) == "restored"
    )

    assert WsBroadcasterMixin._picture_ids_from({"picture_ids": [1, 2]}) == [1, 2]
    assert WsBroadcasterMixin._picture_ids_from({"ids": [3]}) == [3]
    assert WsBroadcasterMixin._picture_ids_from([4, 5]) == [4, 5]
    assert WsBroadcasterMixin._picture_ids_from(None) == []


def test_broadcaster_ignores_contextvar_reads_data_only():
    """The §15 invariant: even with the origin contextvar set, the envelope
    helpers derive nothing from it - only from ``data``."""
    token = origin_client_id_var.set("contextvar-tab-should-be-ignored")
    try:
        # No origin in data -> None, despite the contextvar being live.
        assert WsBroadcasterMixin._origin_from({}) is None
        assert WsBroadcasterMixin._source_from({}) == "external"
        # An explicit data origin wins and is unaffected by the contextvar.
        assert (
            WsBroadcasterMixin._origin_from({"origin_client_id": "data-tab"})
            == "data-tab"
        )
    finally:
        origin_client_id_var.reset(token)


def test_operation_log_undo_emits_origin_in_data_not_from_the_contextvar():
    """The same §15 invariant for the operation log's undo/redo emissions.

    Undo runs on the DB worker thread, so the ``origin_client_id`` contextvar is
    dead there exactly as it is on the broadcaster's loop. The op-log therefore
    receives the origin explicitly from the handler and puts it in the event
    ``data`` dict; a contextvar read anywhere on that path would silently
    misattribute every undo to whichever tab last touched the contextvar. This
    pins the *producer* side of the contract the assertions above pin for the
    consumer.
    """
    from pixlstash.event_types import EventType
    from pixlstash.services import operation_log_service

    emitted: list[tuple] = []

    class _Vault:
        def notify(self, event_type, data=None):
            emitted.append((event_type, data))

    token = origin_client_id_var.set("contextvar-tab-should-be-ignored")
    try:
        operation_log_service._emit(
            _Vault(), [1, 2], {operation_log_service.FACET_TAGS}, "undo-tab"
        )
        # Nothing was emitted with the contextvar's value...
        operation_log_service._emit(_Vault(), [3], {"score"}, None)
    finally:
        origin_client_id_var.reset(token)

    assert emitted, "undo emitted no event"
    with_origin = [
        data for _event, data in emitted if data.get("picture_ids") == [1, 2]
    ]
    assert with_origin
    for data in with_origin:
        assert data["origin_client_id"] == "undo-tab"
        # And the broadcaster derives the envelope from exactly this dict.
        assert WsBroadcasterMixin._origin_from(data) == "undo-tab"
        assert WsBroadcasterMixin._source_from(data) == "ui"

    # An undo with no originating tab defaults to no origin - never the
    # contextvar's live value.
    without_origin = [
        data for _event, data in emitted if data.get("picture_ids") == [3]
    ]
    assert without_origin
    for data in without_origin:
        assert data["origin_client_id"] is None
        assert WsBroadcasterMixin._origin_from(data) is None

    # A tag restoration announces both the tag and the grid event.
    assert EventType.CHANGED_TAGS in {event for event, _data in emitted}


def test_operation_log_emit_announces_the_scrapheap_lifecycle():
    """The producer side of the ``change_kind`` contract for scrapheap undo/redo.

    ``_emit`` splits one restoration into three announcements: pictures the
    restoration puts BACK are ``restored``, pictures it moves INTO the scrapheap
    are ``removed``, and everything else is an ordinary ``updated``.

    ``restored`` must not be ``added``. Both bring a card back, but the SPA
    reads ``added`` as "new to the vault" and flashes the sidebar's NEW marker
    on the counts that grew - a lie for a picture that was in the library the
    whole time (the reported bug). The value must also survive the broadcaster's
    allowlist, or the hint is dropped and the grid falls back to ``updated``.
    """
    from pixlstash.event_types import EventType
    from pixlstash.services import operation_log_service

    emitted: list[tuple] = []

    class _Vault:
        def notify(self, event_type, data=None):
            emitted.append((event_type, data))

    operation_log_service._emit(
        _Vault(),
        [1, 2, 3],
        {operation_log_service.FACET_DELETED},
        "undo-tab",
        lifecycle={"scrapheaped": [3], "restored": [1]},
    )

    # Picture 2 is announced twice on purpose (see the stack-facet test below),
    # so pick the ordinary announcement by its absence of a ``fields`` list
    # rather than by "the last one with these ids".
    by_ids = {
        tuple(data["picture_ids"]): data
        for _event, data in emitted
        if not data.get("fields")
    }
    assert by_ids[(1,)]["change_kind"] == "restored"
    assert by_ids[(3,)]["change_kind"] == "removed"
    assert by_ids[(2,)]["change_kind"] == "updated"

    for data in by_ids.values():
        # Every kind survives the envelope gate - a dropped hint is the silent
        # failure mode this whole test exists to catch.
        assert WsBroadcasterMixin._change_kind_from(data) == data["change_kind"]
        assert data["origin_client_id"] == "undo-tab"
        assert WsBroadcasterMixin._source_from(data) == "ui"

    assert all(
        event == EventType.CHANGED_PICTURES
        for event, data in emitted
        if data["change_kind"] in ("restored", "removed")
    )


def test_operation_log_emit_announces_the_surviving_stack_members_count():
    """A lifecycle move changes the live member count of the stacks it touched.

    The members that did NOT move render that count as their stack badge, and
    they carry no facet diff, so they are not even in ``picture_ids``: undoing a
    "Keep cover only" whose union was a no-op put four copies back and announced
    nothing at all about the cover, which went on drawing itself as a stack of
    one. ``lifecycle["stack_siblings"]`` names them and they get their own
    ``fields=["stack_count"]`` announcement.

    It is ADDITIVE: the blanket no-``fields`` ``updated`` still goes out for
    anything in ``picture_ids``, so a facet change that may affect any view
    keeps its conservative treatment.
    """
    from pixlstash.event_types import EventType
    from pixlstash.services import operation_log_service

    emitted: list[tuple] = []

    class _Vault:
        def notify(self, event_type, data=None):
            emitted.append((event_type, data))

    operation_log_service._emit(
        _Vault(),
        [1, 2, 3],
        {operation_log_service.FACET_DELETED},
        "undo-tab",
        lifecycle={"scrapheaped": [3], "restored": [1], "stack_siblings": [7]},
    )

    stack_events = [
        data for _event, data in emitted if data.get("fields") == ["stack_count"]
    ]
    assert len(stack_events) == 1, emitted
    stack = stack_events[0]
    # The survivors, and only them: the moved pictures already carry a lifecycle
    # kind of their own, and merging the two would tell the grid a vanished
    # picture was merely updated and leave a 404-clickable card behind.
    assert stack["picture_ids"] == [7]
    assert stack["change_kind"] == "updated"
    assert stack["origin_client_id"] == "undo-tab"
    assert WsBroadcasterMixin._source_from(stack) == "ui"
    assert all(
        event == EventType.CHANGED_PICTURES
        for event, data in emitted
        if data.get("fields") == ["stack_count"]
    )
    # The conservative announcement over the touched-but-unmoved picture is
    # still there, unnarrowed.
    assert any(
        data["picture_ids"] == [2] and not data.get("fields")
        for _event, data in emitted
    )


def test_operation_log_emit_stays_silent_about_stacks_when_nothing_is_stacked():
    """No stack siblings, no stack announcement.

    An ordinary metadata undo (a tag edit, a score) cannot change any stack's
    live member count, so the extra event would be pure churn: every receiving
    tab would issue a stack read for nothing.
    """
    from pixlstash.services import operation_log_service

    emitted: list[tuple] = []

    class _Vault:
        def notify(self, event_type, data=None):
            emitted.append((event_type, data))

    operation_log_service._emit(
        _Vault(),
        [1, 2, 3],
        {operation_log_service.FACET_SCORE},
        "undo-tab",
        lifecycle={"scrapheaped": [], "restored": [], "stack_siblings": []},
    )

    assert emitted, "an undo must still announce itself"
    assert not [data for _event, data in emitted if data.get("fields")]


def test_a_face_redetect_carries_how_many_faces_it_added():
    """The tab that asked reads `new_faces` to offer a more sensitive run."""
    sent = []

    class _Ws:
        async def send_json(self, payload):
            sent.append(payload)

    hub = WsBroadcasterMixin()
    hub._ws_clients_lock = threading.Lock()
    hub._ws_clients = [{"ws": _Ws(), "owner": True}]
    data = {"picture_ids": [7], "fields": ["faces"], "new_faces": 0}
    asyncio.run(hub._broadcast_ws_event(EventType.CHANGED_PICTURES, data))
    del data["new_faces"]
    asyncio.run(hub._broadcast_ws_event(EventType.CHANGED_PICTURES, data))

    assert sent[0]["new_faces"] == 0
    assert "new_faces" not in sent[1]


def test_models_arrived_says_whether_the_downloads_intake_moved_them():
    """The owner's tab raises its notice only for the Downloads intake."""
    sent = []

    class _Ws:
        async def send_json(self, payload):
            sent.append(payload)

    hub = WsBroadcasterMixin()
    hub._ws_clients_lock = threading.Lock()
    hub._ws_clients = [{"ws": _Ws(), "owner": True}]
    asyncio.run(
        hub._broadcast_ws_event(
            EventType.MODELS_ARRIVED, {"model_ids": [3], "from_downloads": True}
        )
    )
    asyncio.run(hub._broadcast_ws_event(EventType.MODELS_ARRIVED, {"model_ids": [4]}))

    assert sent[0]["from_downloads"] is True
    assert sent[1]["from_downloads"] is False


@pytest.mark.parametrize(
    "event", [EventType.RESTORE_COMPLETED, EventType.CHANGED_CHARACTERS]
)
def test_an_event_that_moves_the_counts_drops_the_cached_stats(monkeypatch, event):
    """A restore puts back tags and scores; naming a face adds to a person."""
    computed: list[int] = []

    def compute(vault, params):
        computed.append(1)
        return {"count": len(computed)}

    monkeypatch.setattr(picture_stats, "compute_picture_stats", compute)
    picture_stats.clear_stats_cache()
    before = picture_stats.get_cached_picture_stats(None, None, "sidebar")
    hub = WsBroadcasterMixin()
    hub._ws_loop = None

    hub.handle_vault_event(event)

    assert picture_stats.get_cached_picture_stats(None, None, "sidebar") != before


def _hub_with(ws):
    hub = WsBroadcasterMixin()
    hub._ws_clients_lock = threading.Lock()
    hub._ws_clients = [{"ws": ws, "owner": True}]
    return hub


def test_a_broadcast_that_raises_is_logged_with_its_event(caplog):
    """The broadcast runs on the websocket loop from a worker thread; its
    exception lands on a future no caller holds, so it must log itself."""

    class _Ws:
        async def send_json(self, payload):
            raise AssertionError("an event that cannot be built is not sent")

    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()
    hub = _hub_with(_Ws())
    hub._ws_loop = loop
    try:
        with caplog.at_level(logging.ERROR, logger="pixlstash.ws.broadcaster"):
            hub.handle_vault_event(
                EventType.MODELS_ARRIVED, {"model_ids": ["not-an-id"]}
            )
            deadline = time.monotonic() + 5
            while not caplog.records and time.monotonic() < deadline:
                time.sleep(0.01)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        runner.join(5)
        loop.close()

    (record,) = caplog.records
    assert "MODELS_ARRIVED" in record.getMessage()
    assert isinstance(record.exc_info[1], ValueError)


def test_a_client_whose_send_fails_is_dropped_with_a_log(caplog):
    class _Ws:
        async def send_json(self, payload):
            raise RuntimeError("example-send-refused")

    hub = _hub_with(_Ws())
    with caplog.at_level(logging.WARNING, logger="pixlstash.ws.broadcaster"):
        asyncio.run(hub._broadcast_ws_event(EventType.CHANGED_PICTURES, [7]))

    assert hub._ws_clients == []
    (record,) = caplog.records
    assert "CHANGED_PICTURES" in record.getMessage()
    assert "example-send-refused" in record.getMessage()


@pytest.mark.parametrize(
    ("raised", "state"),
    [
        (WebSocketDisconnect(1006), WebSocketState.CONNECTED),
        (RuntimeError("example-closed"), WebSocketState.DISCONNECTED),
    ],
    ids=["peer-gone", "closed-here"],
)
def test_a_tab_that_closed_is_dropped_at_debug(caplog, raised, state):
    """A send to a tab that closed is ordinary, so it adds no warning."""

    class _Ws:
        application_state = state

        async def send_json(self, payload):
            raise raised

    hub = _hub_with(_Ws())
    with caplog.at_level(logging.DEBUG, logger="pixlstash.ws.broadcaster"):
        asyncio.run(hub._broadcast_ws_event(EventType.CHANGED_PICTURES, [7]))

    assert hub._ws_clients == []
    dropped = [r for r in caplog.records if "Dropped" in r.getMessage()]
    assert [r.levelno for r in dropped] == [logging.DEBUG]


def test_a_payload_that_cannot_be_built_logs_its_traceback_once(caplog):
    """A builder bug fails every event of its kind; one traceback says so."""
    hub = WsBroadcasterMixin()

    def failed(exc):
        future = concurrent.futures.Future()
        future.set_exception(exc)
        return future

    with caplog.at_level(logging.DEBUG, logger="pixlstash.ws.broadcaster"):
        for _ in range(3):
            hub._log_broadcast_failure(
                EventType.MODELS_ARRIVED, failed(ValueError("example-bad-id"))
            )
        hub._log_broadcast_failure(
            EventType.MODELS_ARRIVED, failed(TypeError("example-bad-type"))
        )

    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert [type(r.exc_info[1]) for r in errors] == [ValueError, TypeError]
    repeats = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert len(repeats) == 2
    assert all(r.exc_info is None for r in repeats)


def test_a_client_whose_sends_fail_together_is_logged_once(caplog):
    class _Ws:
        async def send_json(self, payload):
            await asyncio.sleep(0)
            raise RuntimeError("example-send-refused")

    hub = _hub_with(_Ws())

    async def two_events():
        await asyncio.gather(
            hub._broadcast_ws_event(EventType.CHANGED_PICTURES, [7]),
            hub._broadcast_ws_event(EventType.CHANGED_PICTURES, [8]),
        )

    with caplog.at_level(logging.WARNING, logger="pixlstash.ws.broadcaster"):
        asyncio.run(two_events())

    assert hub._ws_clients == []
    assert len(caplog.records) == 1


@pytest.mark.parametrize(
    "value",
    [Path("example-output.png"), "example-\udcff.png", float("nan"), float("inf")],
    ids=["path", "surrogate", "nan", "infinity"],
)
def test_a_plugin_value_a_socket_cannot_send_drops_no_tab(value):
    """A plugin fills the progress payload. A value the socket cannot send,
    or the tab cannot parse, fails that broadcast, and the tab still gets the
    next event."""
    frames = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        if "text" in message:
            # The ASGI server encodes a text frame as strict UTF-8.
            frames.append(message["text"].encode("utf-8"))

    async def broadcast():
        ws = WebSocket({"type": "websocket"}, receive, send)
        await ws.accept()
        hub = _hub_with(ws)
        with pytest.raises((TypeError, ValueError)):
            await hub._broadcast_ws_event(EventType.PLUGIN_PROGRESS, {"output": value})
        await hub._broadcast_ws_event(
            EventType.PLUGIN_PROGRESS, {"output": "example-output.png"}
        )
        return hub

    hub = asyncio.run(broadcast())

    assert len(hub._ws_clients) == 1
    (frame,) = frames
    assert b"example-output.png" in frame
