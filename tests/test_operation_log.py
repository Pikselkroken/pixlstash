"""Tests for the append-only operation log and metadata undo/redo (DAM 1.2).

Covers the three things the design rests on:

1. **Recording** - a metadata mutation appends exactly one operation carrying the
   changed facets, the batch id, and the WS-envelope provenance; a no-op
   mutation appends nothing.
2. **Undo / redo** - undo restores the recorded ``before`` state, redo restores
   ``after``, a bulk action is ONE undoable unit via its batch id, and recording
   a new operation invalidates the redo stack.
3. **The invariants** - the log is append-only (undo mutates only the lifecycle
   markers), the service never reads the origin contextvar, and a locked picture
   set is not walked around by undo.
4. **The scrapheap lifecycle** - a move to the Scrapheap and a restore out of it
   are recorded symmetrically and are reversible in both directions, a bulk move
   is one batch and one Undo, a **permanent** delete is recorded nowhere, and
   undoing a move whose picture has since been purged is refused outright
   (410) rather than half-applied.
5. **The tag-review decisions** (§21.2) - confirming and rejecting a tag
   prediction are recorded, and their undo reverses the *whole* decision: the
   Tag row, the prediction status AND the human-label ledger, with the derived
   ``anomaly_tag_uncertainty`` recomputed and the cached smart score dropped.
   A half-undo - the tag back but the rejection still on file - is the failure
   these tests exist to prevent.
6. **Read cost** - the history lookups build only the row they act on, so undo,
   redo and the undo state do not grow with the length of the history.
7. **The undo limit** - a step older than 30 days keeps its row and loses the
   recorded states, and no undo that is still allowed notices.
"""

import gc
import io
import json
import logging
import os
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine, delete, select, update

from pixlstash import auth
from pixlstash.db_models import (
    Face,
    Operation,
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    PictureStack,
    Tag,
    TagPrediction,
    is_tag_sentinel,
)
from pixlstash.server import Server
from pixlstash.services import operation_log_service, tag_prediction_service
from pixlstash.tasks import TaskType
from pixlstash.tasks.tag_task import TagTask
from pixlstash.tasks.undo_expiry_finder import UndoExpiryFinder
from tests.utils import bearer_client, mint_read_token, upload_pictures_and_wait

API = "/api/v1"


# Backfill finders whose task owns a row or column this module hand-writes.
# They are taken out of the planner for the lifetime of the module server (see
# ``_disable_conflicting_backfill``).
_CONFLICTING_FINDERS = (
    # TagTask clears the pending sentinel and adds its own labels beside any
    # seeded Tag; it also rewrites tag_prediction and anomaly_tag_uncertainty and
    # invalidates smart_score. Every `_tags()` assertion here reads that table.
    TaskType.TAGGER,
    # TagPredictionBackfillTask rewrites tag_prediction, which the review
    # decision tests seed by hand and then assert is absent again after an undo.
    TaskType.TAG_PREDICTION_BACKFILL,
    # SmartScoreTask fills any NULL smart_score. Dropping the cached score is
    # part of what an undo must do, so a sweep that refills it turns the
    # `score is None` assertion into a coin flip. It is only reachable at all
    # once the tagger stops being in flight, which detaching TAGGER causes:
    # detach_finders() marks a removed finder exhausted so its dependents are
    # not blocked for ever.
    TaskType.SMART_SCORE,
)


def _disable_conflicting_backfill(server):
    """Take the backfill finders that fight this module's fixtures out of the planner.

    These tests write ``Tag`` and ``TagPrediction`` rows straight into the vault
    and then assert on the exact tag list and the exact prediction/ledger state
    that an undo leaves behind. The tagging sweep owns those same rows: it
    adds real labels beside the seeded tag, and recomputes the two
    derived score columns beside them.

    The per-test servers this module used to build hid the race. A vault that
    had just come up had nothing to backfill and no model loaded, so the sweep
    was still in a long backoff when the test ended. The shared server is warm
    and its work pool only grows (``reset_operation_log`` never wipes
    ``picture``), so the sweep lands *inside* a test instead: a run of this file
    submits several ``TagTask`` batches, and a batch that lands between a seed
    and its assertion fails it. Two or three failures per run, never the same
    ones.

    Only these finders go, and the planner keeps running. Detaching the whole
    set the way ``tests/test_picture_mutation_scope.py`` does is not an option
    here: that module imports its library once up front, whereas nearly every
    test in this one uploads, and the import endpoint refuses a picture outright
    with ``Cannot import: no TaskType.FACE_EXTRACTION finder is registered with
    the work planner.`` Adding ``FACE_EXTRACTION`` to the tuple above was tried
    and turned 51 of these 63 tests red.

    Returns the names of the finders it removed, so ``reset_operation_log`` can
    re-check before every test that they are still gone.
    """
    for task_type in _CONFLICTING_FINDERS:
        server.vault._planner_work_finders.pop(task_type)
    # detach_finders() edits the planner's finder structures under its own lock,
    # so this is safe against the loop thread that is running right now.
    return server.vault._work_planner.detach_finders(_CONFLICTING_FINDERS)


@pytest.fixture(scope="module")
def _env():
    """One logged-in Server + TestClient shared by every test in this module.

    Building a Server (migrations, vault start-up, route registration) and
    tearing it down again costs well over a second, and minting the login
    credential costs another half-second in deliberately slow password
    hashing. Both used to be paid ~50 times over. They are paid once here
    instead, and per-test isolation comes from ``reset_operation_log`` below.
    """
    temp_dir = tempfile.TemporaryDirectory()
    try:
        os.makedirs(os.path.join(temp_dir.name, "images"), exist_ok=True)
        server_config_path = os.path.join(temp_dir.name, "server-config.json")
        with open(server_config_path, "w") as fh:
            fh.write(json.dumps({"port": 8000}))
        server = Server(server_config_path)
        disabled_finders = _disable_conflicting_backfill(server)
        try:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200
            yield client, server, disabled_finders
        finally:
            # The detachment does not need undoing: it edits this server's own
            # planner, and closing the server destroys it.
            server.close()
    finally:
        temp_dir.cleanup()
        gc.collect()


@pytest.fixture
def client(_env):
    return _env[0]


@pytest.fixture
def server(_env):
    return _env[1]


@pytest.fixture(autouse=True)
def reset_operation_log(_env):
    """Start every test from an empty operation log and an empty Scrapheap.

    This is an audit-log suite: assertions read the newest entry, count the
    entries of a type, or require that nothing at all was recorded. Sharing one
    Server would otherwise let an earlier test's entries be read as this
    test's: an assertion that passes for the wrong reason, which is worse than
    one that fails. Truncating ``operation`` (nothing references it by fk,
    and only request-driven code writes it) puts each test back on the clean
    log its assertions assume, including the derived undo/redo state, which is
    read straight off these rows.

    The Scrapheap is the other thing a test can observe globally:
    ``POST /pictures/scrapheap/restore`` with no body restores *every*
    soft-deleted picture, so pictures a previous test left scrapheaped would
    inflate its ``restored_count``. Clearing the flag is the whole reset: the
    endpoint's own query is ``Picture.deleted is True`` and nothing else.

    The third check is that the finders ``_disable_conflicting_backfill``
    removed are still gone, so a later test cannot silently run with the tagging
    sweep rewriting the rows it seeds.

    Note the reset deliberately does not wipe ``picture``: the stale-claim /
    id-reuse hazard that forces other shared-server modules to stop the
    schedulers before truncating is not reachable from here.

    All three integrity checks live here rather than in a "runs last" canary
    test on purpose: the CI gate shards tests individually, so a canary only
    guards its own shard while an autouse fixture runs ahead of every test in
    every shard. They assert the log and the Scrapheap *are* empty rather than
    comparing counts, because a leaked row is exactly what corrupts a count.
    """
    _client, server, disabled_finders = _env

    def _reset(session):
        session.exec(delete(Operation))
        session.exec(
            update(Picture)
            .where(Picture.deleted.is_(True))
            .values(deleted=False, deleted_at=None)
        )
        session.commit()

    server.vault.db.run_task(_reset)

    running = server.vault._work_planner.registered_finder_names()
    assert running.isdisjoint(disabled_finders), (
        "a backfill finder that rewrites this module's Tag / TagPrediction / "
        f"smart_score fixtures is running again: {sorted(running & disabled_finders)}"
    )
    assert _operations(server) == [], (
        "the operation log must be empty at the start of every test; the "
        "truncation above is what makes this module's shared Server safe"
    )
    assert _scrapheaped(server) == [], (
        "the Scrapheap must be empty at the start of every test, or a "
        "whole-Scrapheap restore picks up another test's pictures"
    )
    yield


_counter = [0]


def _upload(client):
    """Upload a fresh, content-distinct in-memory PNG and return its id."""
    _counter[0] += 1
    n = _counter[0]
    img = Image.new("RGB", (16 + n, 16 + n), color=(n * 7 % 256, n * 13 % 256, 40))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return upload_pictures_and_wait(
        client, [("file", (f"op{n}.png", buf.getvalue(), "image/png"))]
    )["results"][0]["picture_id"]


def _tags(server, picture_id):
    """The picture's user-visible tags.

    The pending-retag sentinel (``__tag``) is machine bookkeeping written by the
    importer, not a user tag; it is filtered out here so the assertions read as
    the user experiences them. It IS part of the recorded before/after state -
    see the round-trip assertion in the recording test.
    """
    return sorted(
        server.vault.db.run_task(
            lambda session: [
                row.tag
                for row in session.exec(
                    select(Tag).where(Tag.picture_id == picture_id)
                ).all()
                if not is_tag_sentinel(row.tag)
            ]
        )
    )


def _operations(server, **filters):
    return operation_log_service.list_operations(server.vault, limit=100, **filters)


def _scrapheaped(server):
    """The ids currently sitting in the Scrapheap, newest id last."""
    return server.vault.db.run_task(
        lambda session: sorted(
            int(pid)
            for pid in session.exec(
                select(Picture.id).where(Picture.deleted.is_(True))
            ).all()
        )
    )


def _lifecycle(server, picture_id):
    """``(deleted, deleted_at)`` straight off the row, or ``None`` if purged."""

    def _read(session):
        picture = session.get(Picture, picture_id)
        if picture is None:
            return None
        return (bool(picture.deleted), picture.deleted_at)

    return server.vault.db.run_task(_read)


def _stack_state(server, stack_id, picture_ids):
    """``(row_exists, {picture_id: stack_id})`` for the orphan-row assertions."""

    def _read(session):
        row = session.get(PictureStack, stack_id)
        pointers = {
            int(pic.id): pic.stack_id
            for pic in session.exec(
                select(Picture).where(Picture.id.in_(picture_ids))
            ).all()
        }
        return (row is not None, pointers)

    return server.vault.db.run_task(_read)


def _visible(client, picture_id):
    """Whether the picture shows up in the ordinary (non-scrapheap) listing."""
    resp = client.get(f"{API}/pictures", params={"limit": 500})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    pictures = payload["pictures"] if isinstance(payload, dict) else payload
    return picture_id in {int(pic["id"]) for pic in pictures}


def _seed_prediction(
    server, picture_id, tag, confidence=0.99, status="PENDING", model_version="test-v1"
):
    """Write the tagger prediction row a review decision adjudicates."""

    def _insert(session):
        session.add(
            TagPrediction(
                picture_id=picture_id,
                tag=tag,
                confidence=confidence,
                model_version=model_version,
                status=status,
                predicted_at=datetime.now(timezone.utc),
            )
        )
        session.commit()

    server.vault.db.run_task(_insert)


def _prediction(server, picture_id, tag):
    """The prediction row + its human-label ledger, or ``None`` if there is none.

    This is what the tagger and the training exporter read: ``label_source`` is
    what makes a POS/NEG real supervision, so an undo that leaves it set has not
    undone the decision no matter what the tag list says.
    """

    def _read(session):
        row = session.exec(
            select(TagPrediction).where(
                TagPrediction.picture_id == picture_id,
                TagPrediction.tag == tag,
            )
        ).first()
        if row is None:
            return None
        return {
            "model_version": row.model_version,
            "confidence": row.confidence,
            "status": row.status,
            "label_state": row.label_state,
            "label_source": row.label_source,
            "label_model_version": row.label_model_version,
            "label_confidence": row.label_confidence,
        }

    return server.vault.db.run_task(_read)


def _picture_scores(server, picture_id):
    """``(anomaly_tag_uncertainty, smart_score)`` - the two derived values."""

    def _read(session):
        picture = session.get(Picture, picture_id)
        return (picture.anomaly_tag_uncertainty, picture.smart_score)

    return server.vault.db.run_task(_read)


def _set_smart_score(server, picture_id, value):
    def _write(session):
        picture = session.get(Picture, picture_id)
        picture.smart_score = value
        session.add(picture)
        session.commit()

    server.vault.db.run_task(_write)


def _lock_picture(server, picture_id, name="frozen"):
    def _lock(session):
        picture_set = PictureSet(name=name, locked=True)
        session.add(picture_set)
        session.commit()
        session.refresh(picture_set)
        session.add(PictureSetMember(set_id=picture_set.id, picture_id=picture_id))
        session.commit()

    server.vault.db.run_task(_lock)


def _split_batch(server, operation_id, batch_id):
    """Move a recorded operation into ``batch_id`` after the fact.

    The recorder refuses to add to a batch another change is newer than, but a
    History written earlier can still hold such a split batch.
    """

    def _join(session):
        session.exec(
            update(Operation)
            .where(Operation.id == operation_id)
            .values(batch_id=batch_id)
        )
        session.commit()

    server.vault.db.run_task(_join)


def _purge_forever(client, ids):
    """Permanently destroy scrapheap rows through the real preview->confirm flow."""
    preview = client.post(f"{API}/pictures/scrapheap/delete-preview", json={"ids": ids})
    assert preview.status_code == 200, preview.text
    token = preview.json()["confirm_token"]
    resp = client.request(
        "DELETE",
        f"{API}/pictures/scrapheap",
        json={"picture_ids": ids, "include_protected": True, "confirm_token": token},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# Pure unit tests - no server needed
# ---------------------------------------------------------------------------


def test_diff_states_keeps_only_changed_facets():
    before = {"1": {"tags": ["a"], "score": 3, "description": "x"}}
    after = {"1": {"tags": ["a", "b"], "score": 3, "description": "x"}}
    before_delta, after_delta = operation_log_service.diff_states(before, after)
    assert before_delta == {"1": {"tags": ["a"]}}
    assert after_delta == {"1": {"tags": ["a", "b"]}}


def test_diff_states_drops_unchanged_pictures_entirely():
    state = {"1": {"tags": ["a"]}, "2": {"tags": []}}
    before_delta, after_delta = operation_log_service.diff_states(state, state)
    assert before_delta == {}
    assert after_delta == {}


def test_request_context_reads_the_request_never_a_contextvar():
    """The §15 rule at the op-log's entry point: provenance comes off the request.

    A live ``origin_client_id_var`` must not leak into the recorded operation -
    the recorder runs on the DB worker thread where that contextvar is dead, so
    reading it anywhere downstream is the silent-misattribution bug.
    """
    from pixlstash.utils.request_origin import origin_client_id_var

    class _State:
        auth_user_id = 7
        origin_client_id = "tab-from-request"

    class _Request:
        state = _State()

    token = origin_client_id_var.set("contextvar-tab-should-be-ignored")
    try:
        context = operation_log_service.request_context(_Request())
    finally:
        origin_client_id_var.reset(token)

    assert context == {
        "actor": "7",
        "source": "ui",
        "origin_client_id": "tab-from-request",
        "batch_id": None,
    }

    # No X-Client-Id on the request -> the envelope's own defaults, still not
    # the (live) contextvar.
    class _BareState:
        pass

    class _BareRequest:
        state = _BareState()

    token = origin_client_id_var.set("contextvar-tab-should-be-ignored")
    try:
        bare = operation_log_service.request_context(_BareRequest())
    finally:
        origin_client_id_var.reset(token)
    assert bare == {
        "actor": None,
        "source": "external",
        "origin_client_id": None,
        "batch_id": None,
    }


def test_request_context_takes_the_gesture_batch_id_from_the_request():
    """One gesture, one batch: the correlation id rides the request, too.

    ``fallback_batch_id`` is what a handler that is a bulk action in its own
    right passes so it stays batched when the caller sent no header; a header
    the middleware accepted wins over it, which is what makes a compound client
    gesture a single undo unit.
    """

    class _State:
        auth_user_id = 7
        origin_client_id = "tab-1"
        operation_batch_id = "cli-gesture-1"

    class _Request:
        state = _State()

    assert operation_log_service.request_context(_Request())["batch_id"] == (
        "cli-gesture-1"
    )
    assert operation_log_service.request_context(
        _Request(), fallback_batch_id="srv-abc"
    )["batch_id"] == ("cli-gesture-1")

    class _BareState:
        pass

    class _BareRequest:
        state = _BareState()

    assert operation_log_service.request_context(_BareRequest())["batch_id"] is None
    assert (
        operation_log_service.request_context(
            _BareRequest(), fallback_batch_id="srv-abc"
        )["batch_id"]
        == "srv-abc"
    )


def test_a_client_batch_id_can_never_impersonate_a_server_minted_one():
    """The namespace guard: ``cli-`` is the client's, ``srv-`` is the server's.

    A caller-supplied correlation id is a grouping hint over its own history
    (§21.2), but it must not be able to attach its requests to a batch the
    server created - so the validator only accepts the ``cli-`` namespace and
    ``new_batch_id`` only mints ``srv-``.
    """
    from pixlstash.utils.request_origin import (
        MAX_OPERATION_BATCH_ID_LENGTH,
        sanitize_operation_batch_id,
    )

    server_minted = operation_log_service.new_batch_id()
    assert server_minted.startswith(operation_log_service.SERVER_BATCH_ID_PREFIX)
    assert sanitize_operation_batch_id(server_minted) is None

    assert sanitize_operation_batch_id("cli-abcd1234") == "cli-abcd1234"
    # Rejected, never raised and never truncated: a bad header must not 500 and
    # a crafted long value must not collide with a legitimate short one.
    for rejected in (
        None,
        "",
        "srv-deadbeef",
        "abcd1234",
        "cli-",
        "cli-a",
        "cli-has spaces",
        "cli-../../etc/passwd",
        "cli-" + "a" * MAX_OPERATION_BATCH_ID_LENGTH,
    ):
        assert sanitize_operation_batch_id(rejected) is None, rejected


def test_service_module_never_reads_the_origin_contextvar():
    """Structural guard: a future edit cannot reintroduce a contextvar read.

    The same failure shape ``test_source_origin_read_from_data_only`` pins for
    the broadcaster, pinned here for the operation log - both run off the
    request's task, so both must take origin from data passed to them.
    """
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(operation_log_service))
    referenced = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} | {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }
    assert "origin_client_id_var" not in referenced, (
        "operation_log_service reads the origin contextvar. It runs on the DB "
        "worker thread where that contextvar is dead - origin must be passed in "
        "explicitly (docs/backend_architecture.md §15)."
    )
    imported = {
        alias_module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias_module in ([node.module] if node.module else [])
    }
    assert not any("request_origin" in module for module in imported)


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


def test_tag_add_records_one_undoable_operation_with_provenance(client, server):
    picture_id = _upload(client)
    resp = client.post(
        f"{API}/pictures/{picture_id}/tags",
        json={"tag": "sunset"},
        headers={"X-Client-Id": "tab-1"},
    )
    assert resp.status_code == 200, resp.text

    operations = _operations(server, op_type="pictures.tags.add")
    assert len(operations) == 1
    operation = operations[0]
    assert operation["target_ids"] == [picture_id]
    assert operation["target_count"] == 1
    assert operation["undoable"] is True
    assert operation["status"] == "applied"
    # WS-envelope provenance, carried from the request header.
    assert operation["origin_client_id"] == "tab-1"
    assert operation["source"] == "ui"

    # The recorded state is the RAW tag list, sentinel included: adding the
    # first real tag also consumes the importer's pending-retag sentinel, and
    # undo must put that back or the picture silently leaves the retag queue.
    # Who added each tag rides along, so undo and redo put it back too.
    detail = client.get(f"{API}/operations/{operation['id']}").json()
    assert detail["before"] == {str(picture_id): {"tags": ["__tag"], "tag_sources": {}}}
    assert detail["after"] == {
        str(picture_id): {"tags": ["sunset"], "tag_sources": {"sunset": "human"}}
    }


def test_a_tag_edit_dates_the_pictures_set_for_the_owner_only(
    client, server, monkeypatch
):
    """The sidebar's Recently changed order: any edit counts, tags included."""
    picture_id = _upload(client)
    set_id = client.post(f"{API}/picture_sets", json={"name": "Dated"}).json()[
        "picture_set"
    ]["id"]
    added = client.post(f"{API}/picture_sets/{set_id}/members/{picture_id}")
    assert added.status_code == 200, added.text

    def changed():
        resp = client.get(f"{API}/library/changes")
        assert resp.status_code == 200, resp.text
        return resp.json()["sets"][str(set_id)]

    before = changed()
    tagged = client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "dusk"})
    assert tagged.status_code == 200, tagged.text
    assert changed() > before

    folders = client.get(f"{API}/library/folders", params={"changed": True})
    assert folders.status_code == 200, folders.text

    # The READ belt answers first, so it is emptied for the gate to refuse alone.
    token = mint_read_token(
        client, "changes token", resource_type="picture_set", resource_id=set_id
    )
    share = bearer_client(server, token)
    assert share.get(f"{API}/pictures").status_code == 200
    assert share.get(f"{API}/library/changes").status_code == 403
    monkeypatch.setattr(auth, "READ_BLOCKED_GET_PATHS", frozenset())
    assert share.get(f"{API}/library/changes").status_code == 403


def test_no_op_mutation_records_nothing(client, server):
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "sunset"})
    before = len(_operations(server))
    # Adding the same tag again changes nothing.
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "sunset"})
    assert len(_operations(server)) == before


@pytest.mark.parametrize("failure_stage", ["capture", "record", "serialize"])
def test_recording_failure_rolls_back_the_tag_mutation(
    monkeypatch, failure_stage, client, server
):
    """The receipt is part of the write: no receipt means no domain mutation."""
    picture_id = _upload(client)
    before_operations = len(_operations(server))

    def add_tag(session, pid):
        session.add(Tag(picture_id=pid, tag="atomic"))
        session.flush()

    if failure_stage == "capture":
        real_capture = operation_log_service.capture_state_in_session
        calls = 0

        def fail_second_capture(session, picture_ids):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("after capture failed")
            return real_capture(session, picture_ids)

        monkeypatch.setattr(
            operation_log_service,
            "capture_state_in_session",
            fail_second_capture,
        )
    elif failure_stage == "record":
        monkeypatch.setattr(
            operation_log_service,
            "record_operation_in_session",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("record failed")
            ),
        )
    else:
        monkeypatch.setattr(
            operation_log_service,
            "serialize",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("serialize failed")
            ),
        )

    with pytest.raises(RuntimeError):
        operation_log_service.run_recorded_metadata_task(
            server.vault,
            add_tag,
            picture_id,
            op_type="test.atomic-tag",
            picture_ids=[picture_id],
        )

    assert _tags(server, picture_id) == []
    assert len(_operations(server)) == before_operations


def test_recorded_callback_cannot_commit_independently(client, server):
    """Fail closed if a future callback reintroduces a premature commit."""
    picture_id = _upload(client)

    def bad_callback(session, pid):
        session.add(Tag(picture_id=pid, tag="escaped"))
        session.commit()

    with pytest.raises(RuntimeError, match="attempted to commit independently"):
        operation_log_service.run_recorded_metadata_task(
            server.vault,
            bad_callback,
            picture_id,
            op_type="test.bad-commit",
            picture_ids=[picture_id],
        )

    assert _tags(server, picture_id) == []
    assert _operations(server, op_type="test.bad-commit") == []


def test_an_empty_diff_is_recorded_only_when_targets_are_declared(client, server):
    """The empty-diff escape hatch for operations with no picture facet.

    Default behaviour is unchanged - an empty diff records nothing, so a no-op
    endpoint cannot consume a Ctrl+Z. Passing ``empty_diff_target_ids`` records
    the row anyway, with empty payloads and those targets: the path the dedup
    keep-separate verdict uses, whose whole restore is its post-restore hook.
    """
    picture_id = _upload(client)

    def record(session, target_ids):
        # Serialized in-session: the row would be detached once the DB
        # worker closes the session.
        operation = operation_log_service.record_operation_in_session(
            session,
            op_type="test.no_facet",
            before={},
            after={},
            summary="No facet changed",
            empty_diff_target_ids=target_ids,
        )
        return (
            operation_log_service.serialize(operation, include_state=True)
            if operation is not None
            else None
        )

    assert server.vault.db.run_task(record, None) is None
    operation = server.vault.db.run_task(record, [picture_id])
    assert operation is not None
    assert operation["target_ids"] == [picture_id]
    assert operation["target_count"] == 1
    assert operation["before"] == {}
    assert operation["after"] == {}
    assert operation["undoable"] is True
    assert operation["summary"] == "No facet changed"
    # Undo finds it, writes no picture facet, and still reports (and
    # announces) the declared targets - their domain state is what the
    # operation's post-restore hook changes.
    undone = client.post(f"{API}/operations/undo", json={})
    assert undone.status_code == 200, undone.text
    assert undone.json()["picture_ids"] == [picture_id]
    assert [op["op_type"] for op in undone.json()["operations"]] == ["test.no_facet"]


def test_bulk_rating_is_one_operation_over_many_targets(client, server):
    ids = [_upload(client) for _ in range(3)]
    resp = client.post(
        f"{API}/pictures/apply-scores",
        json={"scores": {str(pid): 4 for pid in ids}, "only_unscored": False},
    )
    assert resp.status_code == 200, resp.text

    operations = _operations(server, op_type="pictures.score")
    assert len(operations) == 1
    assert operations[0]["target_ids"] == sorted(ids)
    assert operations[0]["target_count"] == 3


@contextmanager
def _pairs_past_the_variable_limit(server):
    """Seed 250 two-picture stacks and cap SQLite at 200 values per query.

    SQLite's default limit is 32766, so the cap stands in for seeding that many
    pictures. The planner and runner are stopped while the rows exist, because
    the pictures have no files. Yields ``[(cover_id, member_id), ...]``.
    """
    vault = server.vault
    first, pairs = 5_000_001, 250
    covers = range(first, first + pairs)
    seeded = [(cover, cover + pairs) for cover in covers]

    def _seed(session):
        session.add_all(PictureStack(id=cover) for cover in covers)
        session.flush()
        for pair in seeded:
            for position, pid in enumerate(pair):
                session.add(
                    Picture(
                        id=pid,
                        file_path=f"missing-{pid}.png",
                        stack_id=pair[0],
                        stack_position=position,
                    )
                )
        session.commit()

    def _remove(session):
        session.exec(delete(Operation))
        session.exec(delete(Picture).where(Picture.id >= first))
        session.exec(delete(PictureStack).where(PictureStack.id >= first))
        session.commit()

    def _cap(dbapi_connection, _record):
        dbapi_connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 200)

    engine = vault.db._engine
    assert vault._work_planner.stop(timeout_s=120)
    vault._task_runner.stop()
    try:
        vault.db.run_task(_seed)
        event.listen(engine, "connect", _cap)
        engine.dispose()
        try:
            yield seeded
        finally:
            event.remove(engine, "connect", _cap)
            engine.dispose()
            vault.db.run_task(_remove)
    finally:
        vault._task_runner.start()
        vault._work_planner.start()


def test_rating_and_hearting_reach_past_the_bound_variable_limit(client, server):
    """More pictures than SQLite binds per query are rated and hearted."""
    with _pairs_past_the_variable_limit(server) as pairs:
        members = [member for _, member in pairs]
        # Both ratings go to more pictures than one query can name.
        scores = {cover: 2 for cover, _ in pairs} | dict.fromkeys(members, 5)

        def stored():
            return server.vault.db.run_task(
                lambda session: {
                    int(pid): (score, position)
                    for pid, score, position in session.exec(
                        select(Picture.id, Picture.score, Picture.stack_position).where(
                            Picture.id >= pairs[0][0]
                        )
                    ).all()
                }
            )

        before = stored()
        resp = client.post(
            f"{API}/pictures/apply-scores",
            json={"scores": scores, "only_unscored": False},
        )
        assert resp.status_code == 200, resp.text
        assert {pid: score for pid, (score, _) in stored().items()} == scores
        assert client.post(f"{API}/operations/undo").status_code == 200
        assert stored() == before

        resp = client.post(
            f"{API}/pictures/favourite",
            json={"picture_ids": members, "favourite": True},
        )
        assert resp.status_code == 200, resp.text
        assert sorted(resp.json()["updated_ids"]) == members
        # A hearted picture leads its stack.
        assert {pid for pid, (_, position) in stored().items() if position == 0} == set(
            members
        )


def test_set_membership_is_recorded_and_undone(client, server):
    """The membership facet, end to end through the real endpoints."""
    picture_id = _upload(client)
    created = client.post(f"{API}/picture_sets", json={"name": "trip"})
    assert created.status_code == 200, created.text
    set_id = created.json()["picture_set"]["id"]

    resp = client.post(f"{API}/picture_sets/{set_id}/members/{picture_id}")
    assert resp.status_code == 200, resp.text

    def members(session):
        return sorted(
            int(row.picture_id)
            for row in session.exec(
                select(PictureSetMember).where(PictureSetMember.set_id == set_id)
            ).all()
        )

    assert server.vault.db.run_task(members) == [picture_id]

    operations = _operations(server, op_type="picture_sets.members.add")
    assert len(operations) == 1
    assert operations[0]["target_ids"] == [picture_id]
    assert operations[0]["summary"] == "Added 1 picture to trip"

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert server.vault.db.run_task(members) == []
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert server.vault.db.run_task(members) == [picture_id]


def test_the_undo_line_of_a_set_change_names_the_set(client, server):
    """The Set menu and the lightbox's G add in bulk; the line says which set."""
    ids = [_upload(client), _upload(client)]
    created = client.post(f"{API}/picture_sets", json={"name": "Calendar 2027"})
    set_id = created.json()["picture_set"]["id"]

    resp = client.post(
        f"{API}/picture_sets/{set_id}/members", json={"picture_ids": ids}
    )
    assert resp.status_code == 200, resp.text
    resp = client.delete(f"{API}/picture_sets/{set_id}/members/{ids[0]}")
    assert resp.status_code == 200, resp.text

    added = _operations(server, op_type="picture_sets.members.add")
    removed = _operations(server, op_type="picture_sets.members.remove")
    assert [o["summary"] for o in added] == ["Added 2 pictures to Calendar 2027"]
    assert [o["summary"] for o in removed] == ["Removed 1 picture from Calendar 2027"]


def test_set_membership_undo_and_redo_announce_set_ids(monkeypatch, client, server):
    """The add, its undo and its redo each name the picture's ``set_ids``.

    A card's set tabs read that listing-only value, which the per-card metadata
    refresh does not carry, and the grid suppresses its own window's blanket echo.
    """
    picture_id = _upload(client)
    created = client.post(f"{API}/picture_sets", json={"name": "tabs"})
    set_id = created.json()["picture_set"]["id"]
    announced: list[tuple] = []
    real_notify = server.vault.notify

    def _capture(event_type, data=None):
        if isinstance(data, dict) and data.get("fields") == ["set_ids"]:
            announced.append((data["picture_ids"], data["origin_client_id"]))
        return real_notify(event_type, data)

    monkeypatch.setattr(server.vault, "notify", _capture)
    seen = {}
    for path in (
        f"{API}/picture_sets/{set_id}/members/{picture_id}",
        f"{API}/operations/undo",
        f"{API}/operations/redo",
    ):
        announced.clear()
        resp = client.post(path, headers={"X-Client-Id": "tab-1"})
        assert resp.status_code == 200, resp.text
        seen[path] = list(announced)
    assert seen == {path: [([picture_id], "tab-1")] for path in seen}


def test_record_failure_rolls_back_set_membership(monkeypatch, client, server):
    """Membership joins cannot commit without their operation receipt."""
    picture_id = _upload(client)
    created = client.post(f"{API}/picture_sets", json={"name": "atomic-set"})
    set_id = created.json()["picture_set"]["id"]
    monkeypatch.setattr(
        operation_log_service,
        "record_operation_in_session",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("membership receipt failed")
        ),
    )

    with pytest.raises(RuntimeError, match="membership receipt failed"):
        client.post(f"{API}/picture_sets/{set_id}/members/{picture_id}")

    members = server.vault.db.run_task(
        lambda session: list(
            session.exec(
                select(PictureSetMember).where(
                    PictureSetMember.set_id == set_id,
                    PictureSetMember.picture_id == picture_id,
                )
            ).all()
        )
    )
    assert members == []
    assert _operations(server, op_type="picture_sets.members.add") == []


def _picture_memberships(server, picture_id):
    """The picture's main project, its project rows and its set rows."""

    def _read(session):
        picture = session.get(Picture, picture_id)
        projects = session.exec(
            select(PictureProjectMember.project_id).where(
                PictureProjectMember.picture_id == picture_id
            )
        ).all()
        sets = session.exec(
            select(PictureSetMember.set_id).where(
                PictureSetMember.picture_id == picture_id
            )
        ).all()
        return picture.project_id, sorted(projects), sorted(sets)

    return server.vault.db.run_task(_read)


def test_undo_and_redo_skip_a_project_deleted_since(client, server):
    """A deleted project is not written back, so redo does not fail.

    Its member rows went with the project. Redo used to put them back and
    the foreign key turned the redo into a server error.
    """
    picture_id = _upload(client)
    project_id = client.post(f"{API}/projects", json={"name": "Gone soon"}).json()["id"]
    added = client.patch(
        f"{API}/pictures/project",
        json={"picture_ids": [picture_id], "project_id": project_id, "mode": "add"},
    )
    assert added.status_code == 200, added.text
    assert client.delete(f"{API}/projects/{project_id}").status_code == 200

    assert client.post(f"{API}/operations/undo").status_code == 200
    redone = client.post(f"{API}/operations/redo")
    assert redone.status_code == 200, redone.text
    assert _picture_memberships(server, picture_id) == (None, [], [])


def test_undo_and_redo_skip_a_set_deleted_since(client, server):
    """The same for a set: undo of a removal and redo of an add both skip it."""
    picture_id = _upload(client)
    set_id = client.post(f"{API}/picture_sets", json={"name": "Gone soon"}).json()[
        "picture_set"
    ]["id"]
    added = client.post(f"{API}/picture_sets/{set_id}/members/{picture_id}")
    assert added.status_code == 200, added.text
    removed = client.delete(f"{API}/picture_sets/{set_id}/members/{picture_id}")
    assert removed.status_code == 200, removed.text
    assert client.delete(f"{API}/picture_sets/{set_id}").status_code == 200

    undone = client.post(f"{API}/operations/undo")
    assert undone.status_code == 200, undone.text
    assert _picture_memberships(server, picture_id) == (None, [], [])
    # The receipt says what was skipped, and that it left nothing to change.
    assert undone.json()["skipped"] == [
        {"kind": "set", "count": 1, "target_ids": [set_id]}
    ]
    assert undone.json()["nothing_applied"] is True
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _picture_memberships(server, picture_id) == (None, [], [])


def test_undo_and_redo_skip_a_person_deleted_since(client, server):
    """A face is not put back on a person who was deleted since."""
    picture_id = _upload(client)

    def _add_face(session):
        face = Face(picture_id=picture_id, frame_index=0, face_index=0)
        session.add(face)
        session.commit()
        session.refresh(face)
        return face.id

    face_id = server.vault.db.run_task(_add_face)
    character_id = client.post(f"{API}/characters", json={"name": "Gone soon"}).json()[
        "character"
    ]["id"]
    assigned = client.post(
        f"{API}/characters/{character_id}/faces",
        json={"face_assignments": [{"picture_id": picture_id, "face_id": face_id}]},
    )
    assert assigned.status_code == 200, assigned.text
    assert client.delete(f"{API}/characters/{character_id}").status_code == 200

    undone = client.post(f"{API}/operations/undo")
    assert undone.status_code == 200, undone.text
    assert undone.json()["skipped"] == []
    redone = client.post(f"{API}/operations/redo")
    assert redone.status_code == 200, redone.text
    face = server.vault.db.run_task(lambda session: session.get(Face, face_id))
    assert face.character_id is None
    assert redone.json()["skipped"] == [
        {"kind": "person", "count": 1, "target_ids": [character_id]}
    ]
    assert redone.json()["nothing_applied"] is True


def test_an_undo_with_nothing_skipped_takes_no_snapshot(monkeypatch, client, server):
    """Working out whether an undo changed anything reads no picture state.

    A bulk undo can cover many pictures, and a snapshot of them loads every tag
    and prediction on the one database worker. The appliers already know what
    they wrote, so the undo takes no snapshot, whether or not it skips anything.
    """
    pictures = [_upload(client) for _ in range(2)]
    for picture_id in pictures:
        added = client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "kept"})
        assert added.status_code == 200, added.text
    captured = []
    real_capture = operation_log_service.capture_state_in_session

    def _counting_capture(session, picture_ids):
        captured.append(list(picture_ids))
        return real_capture(session, picture_ids)

    monkeypatch.setattr(
        operation_log_service, "capture_state_in_session", _counting_capture
    )

    undone = client.post(f"{API}/operations/undo")

    assert undone.status_code == 200, undone.text
    assert undone.json()["skipped"] == []
    assert undone.json()["nothing_applied"] is False
    assert captured == []


def test_undo_does_not_leave_a_main_project_the_picture_is_not_in(client, server):
    """The main project falls back as a project delete does.

    The picture is in P1, is added to P2 (its main project becomes P2), and P1
    is deleted. Undoing the add takes it out of P2 and cannot put back P1, so
    it is left in no project and must have no main project either.
    """
    picture_id = _upload(client)
    first = client.post(f"{API}/projects", json={"name": "First"}).json()["id"]
    second = client.post(f"{API}/projects", json={"name": "Second"}).json()["id"]
    for project_id in (first, second):
        added = client.patch(
            f"{API}/pictures/project",
            json={"picture_ids": [picture_id], "project_id": project_id, "mode": "add"},
        )
        assert added.status_code == 200, added.text
    assert _picture_memberships(server, picture_id) == (second, [first, second], [])
    assert client.delete(f"{API}/projects/{first}").status_code == 200

    undone = client.post(f"{API}/operations/undo")
    assert undone.status_code == 200, undone.text
    assert _picture_memberships(server, picture_id) == (None, [], [])
    # Taking it out of P2 still applied, so the undo did change something.
    assert undone.json()["skipped"] == [
        {"kind": "project", "count": 1, "target_ids": [first]}
    ]
    assert undone.json()["nothing_applied"] is False
    redone = client.post(f"{API}/operations/redo")
    assert redone.status_code == 200, redone.text
    assert _picture_memberships(server, picture_id) == (second, [second], [])
    # The redo repeats only the add to P2, so P1 is no part of it.
    assert redone.json()["skipped"] == []
    assert redone.json()["nothing_applied"] is False


def test_undo_of_a_stack_does_not_leave_a_main_project_the_picture_is_not_in(
    client, server
):
    """The main project also falls back when the undone action never moved it.

    Stacking a picture of P1 with one of P2 puts both in both projects, and the
    first keeps P1 as its main project, so the step records only its
    memberships. Deleting P1 moves its main project to P2. The undo takes it
    out of P2 and cannot put back P1.
    """
    ids = [_upload(client) for _ in range(2)]
    projects = [
        client.post(f"{API}/projects", json={"name": name}).json()["id"]
        for name in ("Stacked first", "Stacked second")
    ]
    for picture_id, project_id in zip(ids, projects):
        added = client.patch(
            f"{API}/pictures/project",
            json={"picture_ids": [picture_id], "project_id": project_id, "mode": "add"},
        )
        assert added.status_code == 200, added.text
    stacked = client.post(f"{API}/stacks", json={"picture_ids": ids})
    assert stacked.status_code == 200, stacked.text
    assert _picture_memberships(server, ids[0]) == (projects[0], projects, [])
    assert client.delete(f"{API}/projects/{projects[0]}").status_code == 200
    assert _picture_memberships(server, ids[0]) == (projects[1], [projects[1]], [])

    undone = client.post(f"{API}/operations/undo")
    assert undone.status_code == 200, undone.text
    assert _picture_memberships(server, ids[0]) == (None, [], [])
    assert _picture_memberships(server, ids[1]) == (projects[1], [projects[1]], [])


def test_undo_of_a_face_move_leaves_it_unassigned_when_the_old_person_is_gone(
    client, server
):
    """A face moved from A to B ends unassigned when A is deleted and the move undone.

    Deleting A would have left the face on nobody, so that is what the undo
    writes. Redo still puts it back on B.
    """
    picture_id = _upload(client)

    def _add_face(session):
        face = Face(picture_id=picture_id, frame_index=0, face_index=0)
        session.add(face)
        session.commit()
        session.refresh(face)
        return face.id

    face_id = server.vault.db.run_task(_add_face)
    old, new = (
        client.post(f"{API}/characters", json={"name": name}).json()["character"]["id"]
        for name in ("Old person", "New person")
    )
    for character_id in (old, new):
        assigned = client.post(
            f"{API}/characters/{character_id}/faces",
            json={"face_assignments": [{"picture_id": picture_id, "face_id": face_id}]},
        )
        assert assigned.status_code == 200, assigned.text
    assert client.delete(f"{API}/characters/{old}").status_code == 200

    def _face_character(session):
        return session.get(Face, face_id).character_id

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert server.vault.db.run_task(_face_character) is None
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert server.vault.db.run_task(_face_character) == new


def test_restore_does_not_leave_a_picture_waiting_for_a_deleted_person(client, server):
    """A recorded pending person who was deleted since is not written back.

    Deleting a person clears every picture waiting for them, because SQLite
    hands the id to the next person created. A restore must clear it too.
    """
    picture_id = _upload(client)
    gone = client.post(f"{API}/characters", json={"name": "Gone soon"}).json()[
        "character"
    ]["id"]
    assert client.delete(f"{API}/characters/{gone}").status_code == 200

    def _restore_and_read(session):
        # Read inside the session and roll back, so face extraction finishing on
        # this upload cannot clear the field between the write and the read.
        operation_log_service.apply_state_in_session(
            session,
            {str(picture_id): {operation_log_service.FACET_PENDING_CHARACTER_ID: gone}},
        )
        pending = session.get(Picture, picture_id).pending_character_id
        session.rollback()
        return pending

    assert server.vault.db.run_task(_restore_and_read) is None


def test_stacking_is_recorded_and_undone(client, server):
    """The stack facet: undo unstacks, redo re-stacks the same pictures."""
    ids = [_upload(client) for _ in range(2)]
    resp = client.post(f"{API}/stacks", json={"picture_ids": ids})
    assert resp.status_code == 200, resp.text

    def stack_ids(session):
        return sorted(
            (int(row.id), row.stack_id)
            for row in session.exec(select(Picture).where(Picture.id.in_(ids))).all()
        )

    stacked = server.vault.db.run_task(stack_ids)
    assert all(stack_id is not None for _pid, stack_id in stacked)

    operations = _operations(server, op_type="stacks.create")
    assert len(operations) == 1
    assert operations[0]["target_ids"] == sorted(ids)

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert all(
        stack_id is None for _pid, stack_id in server.vault.db.run_task(stack_ids)
    )

    # Redo re-points the pictures at the same stack row.
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert server.vault.db.run_task(stack_ids) == stacked


def test_undo_of_stack_creation_deletes_the_emptied_stack_row(client, server):
    """Issue #643 (CSO finding C3): undoing a stack creation must not leave an
    orphaned empty PictureStack row behind - the mirror of undo-of-dissolve
    recreating the row."""
    ids = [_upload(client) for _ in range(2)]
    resp = client.post(f"{API}/stacks", json={"picture_ids": ids})
    assert resp.status_code == 200, resp.text
    stack_id = int(resp.json()["id"])

    row_exists, pointers = _stack_state(server, stack_id, ids)
    assert row_exists
    assert all(pointer == stack_id for pointer in pointers.values())

    assert client.post(f"{API}/operations/undo").status_code == 200

    row_exists, pointers = _stack_state(server, stack_id, ids)
    assert all(pointer is None for pointer in pointers.values())
    assert not row_exists, "undo left an orphaned empty PictureStack row"


def test_undo_keeps_a_stack_an_outside_picture_still_points_at(client, server):
    """A stack with members the restored operations never touched survives the
    cleanup: over-deletion would break a live pointer, which is worse than the
    row leak the cleanup fixes."""
    ids = [_upload(client) for _ in range(2)]
    resp = client.post(f"{API}/stacks", json={"picture_ids": ids})
    assert resp.status_code == 200, resp.text
    stack_id = int(resp.json()["id"])

    # A third picture joins the stack via the (unrecorded) add-members
    # endpoint, so it is outside the operation about to be undone.
    outsider = _upload(client)
    resp = client.post(
        f"{API}/stacks/{stack_id}/members", json={"picture_ids": [outsider]}
    )
    assert resp.status_code == 200, resp.text

    assert client.post(f"{API}/operations/undo").status_code == 200

    row_exists, pointers = _stack_state(server, stack_id, ids + [outsider])
    assert all(pointers[pid] is None for pid in ids)
    assert pointers[outsider] == stack_id
    assert row_exists, "cleanup deleted a stack that still had a member"


def _stack_order(server, stack_id):
    """The stack's ``(picture_id, position, deleted)`` rows in stack order."""

    def _read(session):
        return [
            (int(pic.id), pic.stack_position, bool(pic.deleted))
            for pic in session.exec(
                select(Picture)
                .where(Picture.stack_id == stack_id)
                .order_by(Picture.stack_position, Picture.id)
            ).all()
        ]

    return server.vault.db.run_task(_read)


def _stack_of(client, ids):
    resp = client.post(f"{API}/stacks", json={"picture_ids": ids})
    assert resp.status_code == 200, resp.text
    return int(resp.json()["id"]), resp.json()["picture_ids"]


def test_undo_and_redo_leave_every_stack_with_a_cover(client, server):
    """#4015: a cover change the log does not know of must not hide the stack.

    An older build recorded no reorder, so its history still holds this: undo
    takes the picture that became the cover out, and nothing is at position 0.
    """
    stack_id, pair = _stack_of(client, [_upload(client) for _ in range(2)])
    added = _upload(client)
    _stack_of(client, [pair[0], added])

    def _lead_unrecorded(session):
        for position, pid in enumerate([added, *pair]):
            picture = session.get(Picture, pid)
            picture.stack_position = position
            session.add(picture)
        session.commit()

    server.vault.db.run_task(_lead_unrecorded)

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _stack_order(server, stack_id) == [(pair[0], 0, False), (pair[1], 1, False)]
    assert _visible(client, pair[0])

    assert client.post(f"{API}/operations/redo").status_code == 200
    rows = _stack_order(server, stack_id)
    assert {row[0] for row in rows} == {added, *pair}
    assert [row[1] for row in rows] == [0, 1, 2]


def test_undo_over_a_changed_order_leaves_no_duplicates(client, server):
    """#4015: recorded positions are only right for the order they came from."""
    stack_id, order = _stack_of(client, [_upload(client) for _ in range(4)])
    resp = client.request(
        "DELETE",
        f"{API}/stacks/{stack_id}/members",
        json={"picture_ids": [order[3]]},
    )
    assert resp.status_code == 200, resp.text

    # A cover at 0, and a member on the position the undo is about to restore.
    def _move_unrecorded(session):
        for position, pid in zip([0, 1, 3], order[:3]):
            picture = session.get(Picture, pid)
            picture.stack_position = position
            session.add(picture)
        session.commit()

    server.vault.db.run_task(_move_unrecorded)
    assert client.post(f"{API}/operations/undo").status_code == 200
    rows = _stack_order(server, stack_id)
    assert {row[0] for row in rows} == set(order)
    assert [row[1] for row in rows] == [0, 1, 2, 3]


@pytest.mark.parametrize("route", ["order", "member"])
def test_a_reorder_is_one_undoable_step(client, server, route):
    """#4015: both reorder routes are recorded, and say so to other tabs only."""
    stack_id, order = _stack_of(client, [_upload(client) for _ in range(3)])
    moved = [order[2], order[0], order[1]]
    if route == "order":
        resp = client.patch(
            f"{API}/stacks/{stack_id}/order", json={"picture_ids": moved}
        )
    else:
        resp = client.patch(
            f"{API}/stacks/{stack_id}/members/{order[2]}", json={"position": 0}
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["picture_ids"] == moved
    recorded = _operations(server, op_type="stacks.reorder")
    assert [row["summary"] for row in recorded] == ["Changed the cover of a stack"]

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert [row[0] for row in _stack_order(server, stack_id)] == order
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert [row[0] for row in _stack_order(server, stack_id)] == moved


def test_a_move_counts_only_the_members_on_screen(client, server):
    """#4015: the position a tab sends is a place among the live members.

    Older rows can hold a Scrapheap member between two live ones.
    """
    stack_id, (a, b, c) = _stack_of(client, [_upload(client) for _ in range(3)])

    def _delete_in_place(session):
        picture = session.get(Picture, b)
        picture.deleted = True
        session.add(picture)
        session.commit()

    server.vault.db.run_task(_delete_in_place)
    resp = client.patch(f"{API}/stacks/{stack_id}/members/{a}", json={"position": 1})
    assert resp.status_code == 200, resp.text
    assert resp.json()["picture_ids"] == [c, a, b]


def test_undoing_a_merge_returns_a_deleted_member_to_its_own_stack(client, server):
    """#4015: the merge moves Scrapheap members too, so undo has to as well."""
    stack_a, _ = _stack_of(client, [_upload(client) for _ in range(2)])
    stack_b, members_b = _stack_of(client, [_upload(client) for _ in range(3)])
    gone = members_b[2]
    assert client.delete(f"{API}/pictures/{gone}").status_code == 200
    merged, _ = _stack_of(client, [_stack_order(server, stack_a)[0][0], members_b[0]])
    assert merged == stack_a
    assert gone in {row[0] for row in _stack_order(server, stack_a)}

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _stack_order(server, stack_b) == [
        (members_b[0], 0, False),
        (members_b[1], 1, False),
        (gone, 2, True),
    ]
    assert gone not in {row[0] for row in _stack_order(server, stack_a)}


def test_stack_order_changes_are_announced(client, server, monkeypatch):
    """#4015: the events that let a grid follow a reorder, a heart and an undo.

    A reorder and a heart carry the acting tab's id, so that tab skips its own
    echo. Undo carries none: that tab has not applied the change either.
    """
    emitted = []
    original = server.vault.notify

    def _record(event_type, data=None):
        if isinstance(data, dict) and data.get("fields"):
            emitted.append(
                (data["fields"], data["picture_ids"], data["origin_client_id"])
            )
            assert data["source"] == "ui"
        return original(event_type, data)

    stack_id, order = _stack_of(client, [_upload(client) for _ in range(3)])
    monkeypatch.setattr(server.vault, "notify", _record)
    tab = {"X-Client-Id": "tab-1"}

    member = f"{API}/stacks/{stack_id}/members/{order[0]}"
    assert client.patch(member, json={"position": 0}, headers=tab).status_code == 200
    assert emitted == [], "nothing moved, so there is nothing to tell"
    assert _operations(server, op_type="stacks.reorder") == []

    assert client.patch(member, json={"position": 2}, headers=tab).status_code == 200
    assert emitted == [(["stack_position"], sorted(order), "tab-1")]
    emitted.clear()

    resp = client.post(f"{API}/operations/undo", headers=tab)
    assert resp.status_code == 200, resp.text
    assert emitted == [(["stack_count", "stack_id"], sorted(order), None)]
    emitted.clear()

    resp = client.post(
        f"{API}/pictures/favourite",
        json={"picture_ids": [order[1]], "favourite": True},
        headers=tab,
    )
    assert resp.status_code == 200, resp.text
    assert emitted == [(["stack_position"], sorted(order[:2]), "tab-1")]


def test_undo_of_a_dissolve_recreates_the_row_and_redo_deletes_it_again(client, server):
    """The pre-existing dissolve-undo behaviour (row recreation) still holds,
    and its redo now removes the recreated row again - matching the forward
    dissolve, which deletes the row itself."""
    ids = [_upload(client) for _ in range(2)]
    resp = client.post(f"{API}/stacks", json={"picture_ids": ids})
    assert resp.status_code == 200, resp.text
    stack_id = int(resp.json()["id"])

    # Removing one member leaves <= 1 behind: the dissolve branch unstacks
    # the survivor too and deletes the stack row.
    resp = client.request(
        "DELETE",
        f"{API}/stacks/{stack_id}/members",
        json={"picture_ids": [ids[0]]},
    )
    assert resp.status_code == 200, resp.text
    row_exists, pointers = _stack_state(server, stack_id, ids)
    assert not row_exists
    assert all(pointer is None for pointer in pointers.values())

    # Undo recreates the row under its original id and restores both members.
    assert client.post(f"{API}/operations/undo").status_code == 200
    row_exists, pointers = _stack_state(server, stack_id, ids)
    assert row_exists, "undo of a dissolve no longer recreates the stack row"
    assert all(pointer == stack_id for pointer in pointers.values())

    # Redo replays the dissolve: members off, and the emptied row goes too.
    assert client.post(f"{API}/operations/redo").status_code == 200
    row_exists, pointers = _stack_state(server, stack_id, ids)
    assert all(pointer is None for pointer in pointers.values())
    assert not row_exists, "redo of a dissolve left the recreated row behind"


# ---------------------------------------------------------------------------
# Undo / redo
# ---------------------------------------------------------------------------


def test_undo_restores_before_state_and_redo_restores_after(client, server):
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "sunset"})
    assert _tags(server, picture_id) == ["sunset"]

    state = client.get(f"{API}/operations/undo-state").json()
    assert state["can_undo"] is True
    assert state["can_redo"] is False

    undo = client.post(f"{API}/operations/undo")
    assert undo.status_code == 200, undo.text
    assert undo.json()["picture_ids"] == [picture_id]
    assert _tags(server, picture_id) == []

    state = client.get(f"{API}/operations/undo-state").json()
    assert state["can_undo"] is False
    assert state["can_redo"] is True

    redo = client.post(f"{API}/operations/redo")
    assert redo.status_code == 200, redo.text
    assert _tags(server, picture_id) == ["sunset"]


def test_redo_after_two_undos_replays_the_older_operation_first(client, server):
    """Redo is the mirror of undo: the last one undone is the first one redone.

    Undo walks history newest-first, so after two undos the most recently
    undone operation is the OLDER one. Replaying the newer one first would lay
    its after-state over a history that has not reached it yet, and the older
    redo that follows would then roll the picture back to the middle state
    while both rows read "applied".
    """
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "one"})
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "two"})
    first, second = sorted(
        (row for row in _operations(server) if row["op_type"] == "pictures.tags.add"),
        key=lambda row: row["id"],
    )[-2:]

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _tags(server, picture_id) == []

    state = client.get(f"{API}/operations/undo-state").json()
    assert state["next_redo"]["id"] == first["id"]

    redo = client.post(f"{API}/operations/redo")
    assert redo.status_code == 200, redo.text
    assert [op["id"] for op in redo.json()["operations"]] == [first["id"]]
    assert _tags(server, picture_id) == ["one"]

    state = client.get(f"{API}/operations/undo-state").json()
    assert state["next_redo"]["id"] == second["id"]
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert sorted(_tags(server, picture_id)) == ["one", "two"]


def test_named_undo_and_redo_refuse_a_step_another_window_already_moved(client, server):
    """Two windows on one history: each names the step it shows."""
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "one"})
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "two"})
    second, first = _operations(server, op_type="pictures.tags.add")[:2]
    undo, redo = f"{API}/operations/undo", f"{API}/operations/redo"

    assert client.post(undo, json={"operation_id": second["id"]}).status_code == 200
    # This window still shows the second step as the next one to redo while the
    # other one takes back the first step too.
    assert client.post(undo).status_code == 200
    refused = client.post(redo, json={"operation_id": second["id"]})
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == "That step is not the next one to redo any more."
    assert _tags(server, picture_id) == []
    refused = client.post(undo, json={"operation_id": second["id"]})
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == "That step is already undone."

    done = client.post(redo, json={"operation_id": first["id"]})
    assert done.status_code == 200, done.text
    assert _tags(server, picture_id) == ["one"]


def test_named_redo_takes_any_member_of_the_next_batch(client, server):
    """A window names a bulk action by one of its rows, whichever it shows."""
    pictures = [_upload(client) for _ in range(2)]
    headers = {"X-Operation-Batch-Id": "cli-redo-any-member"}
    for picture_id in pictures:
        client.post(
            f"{API}/pictures/{picture_id}/tags", json={"tag": "one"}, headers=headers
        )
    newest = _operations(server, op_type="pictures.tags.add")[0]
    assert client.post(f"{API}/operations/undo").status_code == 200

    done = client.post(f"{API}/operations/redo", json={"operation_id": newest["id"]})

    assert done.status_code == 200, done.text
    assert len(done.json()["operations"]) == 2
    assert [_tags(server, picture_id) for picture_id in pictures] == [["one"], ["one"]]


def test_undo_of_bulk_rating_reverts_every_target(client, server):
    ids = [_upload(client) for _ in range(3)]
    client.post(
        f"{API}/pictures/apply-scores",
        json={"scores": {str(pid): 4 for pid in ids}, "only_unscored": False},
    )

    def scores(session):
        return sorted(
            (int(row.id), row.score)
            for row in session.exec(select(Picture).where(Picture.id.in_(ids))).all()
        )

    assert [score for _pid, score in server.vault.db.run_task(scores)] == [4, 4, 4]

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert [score for _pid, score in server.vault.db.run_task(scores)] == [
        None,
        None,
        None,
    ]


def _favourite_ids(client, ids, **params):
    """Which of *ids* the listing returns with "Favourites only" on."""
    resp = client.get(
        f"{API}/pictures", params={"limit": 500, "favourite": "1", **params}
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    pictures = payload["pictures"] if isinstance(payload, dict) else payload
    return sorted({int(pic["id"]) for pic in pictures} & set(ids))


def _favourite_count(client):
    resp = client.get(f"{API}/pictures/count", params={"favourite": "1"})
    assert resp.status_code == 200, resp.text
    return resp.json()["count"]


def test_favourite_narrows_the_listing_and_one_undo_reverts_it(client, server):
    ids = [_upload(client) for _ in range(3)]
    marked = ids[:2]
    count_before = _favourite_count(client)
    resp = client.post(
        f"{API}/pictures/favourite", json={"picture_ids": marked, "favourite": True}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["updated_ids"] == sorted(marked)
    assert _favourite_ids(client, ids) == sorted(marked)
    # The grid's projection carries the mark, so a tile can draw its heart.
    grid = client.get(f"{API}/pictures", params={"fields": "grid", "limit": 500})
    grid_rows = grid.json()
    grid_rows = grid_rows["pictures"] if isinstance(grid_rows, dict) else grid_rows
    hearts = {int(p["id"]): p["favourite"] for p in grid_rows if int(p["id"]) in ids}
    assert hearts == {pid: pid in marked for pid in ids}
    # The count the filter panel shows runs the same predicate.
    assert _favourite_count(client) == count_before + len(marked)
    # So do search's and the stats sidebar's parsers (`from_query_params`).
    stats = client.get(f"{API}/pictures/stats", params={"favourite": "1"})
    assert stats.status_code == 200, stats.text
    unfiltered = client.get(f"{API}/pictures/stats")
    assert stats.json() != unfiltered.json()

    # Marking again changes nothing and is not an operation of its own.
    again = client.post(
        f"{API}/pictures/favourite", json={"picture_ids": marked, "favourite": True}
    )
    assert again.json()["updated_ids"] == []
    assert len(_operations(server, op_type="pictures.favourite")) == 1

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _favourite_ids(client, ids) == []
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _favourite_ids(client, ids) == sorted(marked)

    unmark = client.post(
        f"{API}/pictures/favourite", json={"picture_ids": ids, "favourite": False}
    )
    assert unmark.json()["updated_ids"] == sorted(marked)
    assert _favourite_ids(client, ids) == []


def test_favourites_only_shows_a_stack_by_its_favourite_member(client, server):
    """The heart is often on a variant, not the cover: the stack must still show."""
    cover, variant = _upload(client), _upload(client)
    resp = client.post(f"{API}/stacks", json={"picture_ids": [cover, variant]})
    assert resp.status_code == 200, resp.text

    def positions(session):
        return {
            int(p.id): p.stack_position
            for p in session.exec(
                select(Picture).where(Picture.id.in_([cover, variant]))
            ).all()
        }

    by_position = sorted(
        server.vault.db.run_task(positions).items(), key=lambda kv: kv[1]
    )
    member = by_position[1][0]  # not the stack's cover
    client.post(
        f"{API}/pictures/favourite", json={"picture_ids": [member], "favourite": True}
    )
    shown = _favourite_ids(
        client, [cover, variant], fields="grid", stack_leaders_only="true"
    )
    assert shown == [member]


def test_favourite_refuses_a_malformed_body(client):
    picture_id = _upload(client)
    for body in (
        {"picture_ids": [picture_id], "favourite": "yes"},
        {"picture_ids": [], "favourite": True},
        {"picture_ids": ["abc"], "favourite": True},
        # int() would read each of these as picture 1.
        {"picture_ids": [True], "favourite": True},
        {"picture_ids": [1.9], "favourite": True},
        {"picture_ids": [str(picture_id)], "favourite": True},
    ):
        r = client.post(f"{API}/pictures/favourite", json=body)
        assert r.status_code == 400, (body, r.text)


def test_a_share_token_cannot_favourite_a_picture(client, server):
    """The negative direction with the owner's own write as its control."""
    picture_id = _upload(client)
    body = {"picture_ids": [picture_id], "favourite": True}
    for token in (
        mint_read_token(
            client,
            "favourite picture token",
            resource_type="picture",
            resource_id=picture_id,
        ),
        mint_read_token(client, "favourite global token"),
    ):
        share = bearer_client(server, token)
        assert share.get(f"{API}/pictures").status_code == 200
        assert share.post(f"{API}/pictures/favourite", json=body).status_code == 403
    assert _favourite_ids(client, [picture_id]) == []
    assert client.post(f"{API}/pictures/favourite", json=body).status_code == 200
    assert _favourite_ids(client, [picture_id]) == [picture_id]


def test_undo_is_last_in_first_out(client, server):
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "one"})
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "two"})
    assert _tags(server, picture_id) == ["one", "two"]

    client.post(f"{API}/operations/undo")
    assert _tags(server, picture_id) == ["one"]
    client.post(f"{API}/operations/undo")
    assert _tags(server, picture_id) == []


def test_named_undo_rejects_a_stale_operation_without_writes(client, server):
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "one"})
    older = _operations(server)[0]
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "two"})

    response = client.post(f"{API}/operations/{older['id']}/undo")

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    newer = _operations(server)[0]
    assert detail["code"] == "undo_not_latest"
    assert detail["operation_ids"] == [older["id"]]
    assert detail["later_change_count"] == 1
    assert detail["blocking_operation"]["id"] == newer["id"]
    assert detail["scrapheap_picture_ids"] == []
    assert "1 later change came after it" in detail["message"]
    assert "Scrapheap" not in detail["message"]
    assert _tags(server, picture_id) == ["one", "two"]
    assert [op["status"] for op in _operations(server)[:2]] == [
        "applied",
        "applied",
    ]


def _move_to_scrapheap_then_keep_working(client, server):
    """Scrapheap one picture, then make two unrelated changes on another.

    Returns ``(scrapheaped_id, move_operation)``: the mistake a user tries to
    undo after carrying on.
    """
    gone, other = _upload(client), _upload(client)
    assert client.delete(f"{API}/pictures/{gone}").status_code == 200
    move = _operations(server, op_type="pictures.scrapheap.move")[0]
    assert move["target_ids"] == [gone]
    client.post(f"{API}/pictures/{other}/tags", json={"tag": "later-one"})
    client.post(f"{API}/pictures/{other}/tags", json={"tag": "later-two"})
    return gone, move


def test_a_refused_scrapheap_undo_says_the_pictures_are_still_there(client, server):
    """The refusal must not read as data loss when the pictures are recoverable."""
    gone, move = _move_to_scrapheap_then_keep_working(client, server)

    response = client.post(f"{API}/operations/{move['id']}/undo")

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "undo_not_latest"
    assert detail["later_change_count"] == 2
    assert detail["scrapheap_picture_ids"] == [gone]
    assert "2 later changes came after it" in detail["message"]
    assert "1 picture it moved to the Scrapheap is still there" in detail["message"]
    assert _lifecycle(server, gone)[0] is True


def test_a_refused_scrapheap_undo_names_only_pictures_still_in_the_scrapheap(
    client, server
):
    """Restored or purged since: the refusal must not promise them."""
    restored, restored_move = _move_to_scrapheap_then_keep_working(client, server)
    assert (
        client.post(
            f"{API}/pictures/scrapheap/restore", json={"picture_ids": [restored]}
        ).status_code
        == 200
    )
    purged, purged_move = _move_to_scrapheap_then_keep_working(client, server)
    _purge_forever(client, [purged])

    for move in (restored_move, purged_move):
        response = client.post(f"{API}/operations/{move['id']}/undo")
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "undo_not_latest"
        assert detail["scrapheap_picture_ids"] == []
        assert "Scrapheap" not in detail["message"]


def test_a_refused_batch_undo_counts_a_later_batch_as_one_change(client, server):
    """Later steps are counted the way History shows them: one per bulk action."""
    picture_id = _upload(client)

    def add_tag(session, tag):
        session.add(Tag(picture_id=picture_id, tag=tag))
        session.flush()

    def record(tag, batch):
        operation_log_service.run_recorded_metadata_task(
            server.vault,
            add_tag,
            tag,
            op_type="test.batch",
            picture_ids=[picture_id],
            batch_id=batch,
        )

    mistake = operation_log_service.new_batch_id()
    later = operation_log_service.new_batch_id()
    record("mistake", mistake)
    record("later-a", later)
    record("later-b", later)

    response = client.post(f"{API}/operations/batches/{mistake}/undo")

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "undo_not_latest"
    assert detail["batch_id"] == mistake
    assert detail["later_change_count"] == 1
    assert _tags(server, picture_id) == ["later-a", "later-b", "mistake"]


def test_batch_undo_rejects_an_interleaved_newer_operation_without_writes(
    client, server
):
    """A latest batch id is still stale when another unit landed inside it."""
    first, second, unrelated = [_upload(client) for _ in range(3)]
    batch_id = operation_log_service.new_batch_id()

    def add_tag(session, picture_id, tag):
        session.add(Tag(picture_id=picture_id, tag=tag))
        session.flush()

    operation_log_service.run_recorded_metadata_task(
        server.vault,
        add_tag,
        first,
        "batched",
        op_type="test.batch",
        picture_ids=[first],
        batch_id=batch_id,
    )
    operation_log_service.run_recorded_metadata_task(
        server.vault,
        add_tag,
        unrelated,
        "newer",
        op_type="test.unrelated",
        picture_ids=[unrelated],
    )
    _, last = operation_log_service.run_recorded_metadata_task(
        server.vault,
        add_tag,
        second,
        "batched",
        op_type="test.batch",
        picture_ids=[second],
    )

    _split_batch(server, last["id"], batch_id)

    response = client.post(f"{API}/operations/batches/{batch_id}/undo")

    assert response.status_code == 409, response.text
    assert client.post(f"{API}/operations/undo").status_code == 409
    assert _tags(server, first) == ["batched"]
    assert _tags(server, second) == ["batched"]
    assert _tags(server, unrelated) == ["newer"]
    assert all(op["status"] == "applied" for op in _operations(server)[:3])


def test_a_gesture_cannot_join_its_batch_once_another_change_is_newer(client, server):
    """A request cannot add to a batch that another change has landed on.

    A gesture sent as several requests shares one batch id. Undo takes a batch
    only while it is whole at the top of History, so adding to it after another
    change would leave neither the batch nor that change undoable. The request is
    refused before it writes, and both stay one undo step each.
    """
    first, second, other = [_upload(client) for _ in range(3)]
    headers = {"X-Operation-Batch-Id": "cli-gesture-buried1"}
    client.post(f"{API}/pictures/{first}/tags", json={"tag": "a"}, headers=headers)
    client.post(f"{API}/pictures/{other}/tags", json={"tag": "newer"})

    response = client.post(
        f"{API}/pictures/{second}/tags", json={"tag": "a"}, headers=headers
    )

    assert response.status_code == 409, response.text
    assert _tags(server, second) == []
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _tags(server, other) == []
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _tags(server, first) == []


@pytest.mark.parametrize("address", ["operation", "batch"])
def test_concurrent_explicit_undo_has_one_winner_and_one_409(address, client, server):
    first_client = client
    second_client = TestClient(server.api)
    try:
        login = second_client.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200
        picture_id = _upload(first_client)
        batch_id = operation_log_service.new_batch_id()

        def add_tag(session, pid):
            session.add(Tag(picture_id=pid, tag="once"))
            session.flush()

        _result, operation = operation_log_service.run_recorded_metadata_task(
            server.vault,
            add_tag,
            picture_id,
            op_type="test.concurrent",
            picture_ids=[picture_id],
            batch_id=batch_id,
        )
        path = (
            f"{API}/operations/{operation['id']}/undo"
            if address == "operation"
            else f"{API}/operations/batches/{batch_id}/undo"
        )

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(
                executor.map(lambda c: c.post(path), [first_client, second_client])
            )

        assert sorted(response.status_code for response in responses) == [200, 409]
        assert _tags(server, picture_id) == []
        rows = _operations(server, batch_id=batch_id)
        assert [row["status"] for row in rows] == ["undone"]
    finally:
        second_client.close()


def test_recording_a_new_operation_invalidates_the_redo_stack(client, server):
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "one"})
    client.post(f"{API}/operations/undo")
    assert client.get(f"{API}/operations/undo-state").json()["can_redo"] is True

    # A new change moves the history on; the undone operation can no longer
    # be replayed onto it.
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "two"})
    assert client.get(f"{API}/operations/undo-state").json()["can_redo"] is False
    assert client.post(f"{API}/operations/redo").status_code == 409

    superseded = _operations(server, status="superseded")
    assert len(superseded) == 1
    # The row survives - this is an audit log, not a stack that pops.
    assert superseded[0]["op_type"] == "pictures.tags.add"


def test_undo_with_nothing_to_undo_is_409(client, server):
    assert client.post(f"{API}/operations/undo").status_code == 409
    assert client.post(f"{API}/operations/redo").status_code == 409


@contextmanager
def _hydrated_operation_ids():
    """Collect the id of every ``Operation`` the ORM builds inside the block.

    The ``load`` event fires once per row a query materialises into a session,
    so this sees every row the SQL returned, not only the one the caller kept.
    ``reset_operation_log`` empties the table before each test, so every row
    seen here belongs to the calling test.
    """
    loaded: list[int] = []

    def _on_load(target, _context):
        loaded.append(target.id)

    event.listen(Operation, "load", _on_load)
    try:
        yield loaded
    finally:
        event.remove(Operation, "load", _on_load)


def test_history_lookups_build_only_the_operation_they_act_on(client, server):
    """Undo state, undo and redo each hydrate just the row they return.

    ``Result.first()`` adds no LIMIT and an ORM result is buffered, so an
    unlimited "newest applied" lookup builds the whole applied history to keep
    one row. Two rows on each side of the history make that visible.
    """
    picture_id = _upload(client)
    for tag in ("one", "two", "three", "four"):
        response = client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": tag})
        assert response.status_code == 200, response.text
    four, three, two, one = [op["id"] for op in _operations(server)]
    for _ in range(2):
        assert client.post(f"{API}/operations/undo").status_code == 200

    with _hydrated_operation_ids() as loaded:
        state = client.get(f"{API}/operations/undo-state").json()
    assert state["next_undo"]["id"] == two
    assert state["next_redo"]["id"] in (three, four)
    assert sorted(loaded) == sorted([two, state["next_redo"]["id"]])

    with _hydrated_operation_ids() as loaded:
        response = client.post(f"{API}/operations/undo")
    assert response.status_code == 200, response.text
    assert [op["id"] for op in response.json()["operations"]] == [two]
    assert loaded == [two]

    next_redo = client.get(f"{API}/operations/undo-state").json()["next_redo"]["id"]
    with _hydrated_operation_ids() as loaded:
        response = client.post(f"{API}/operations/redo")
    assert response.status_code == 200, response.text
    assert [op["id"] for op in response.json()["operations"]] == [next_redo]
    assert loaded == [next_redo]
    assert one not in loaded


def test_stale_batch_check_builds_only_the_newest_blocking_operation(client, server):
    """The interleaved-batch refusal names, and builds, one blocking row."""
    picture_id = _upload(client)
    batch_id = operation_log_service.new_batch_id()

    def add_tag(session, tag):
        session.add(Tag(picture_id=picture_id, tag=tag))
        session.flush()

    def record(tag, op_type, batch=None):
        _result, operation = operation_log_service.run_recorded_metadata_task(
            server.vault,
            add_tag,
            tag,
            op_type=op_type,
            picture_ids=[picture_id],
            batch_id=batch,
        )
        return operation["id"]

    oldest_member = record("batched-a", "test.batch", batch_id)
    record("unrelated-older", "test.unrelated")
    newest_blocker = record("unrelated-newer", "test.unrelated")
    newest_member = record("batched-b", "test.batch")
    _split_batch(server, newest_member, batch_id)

    with _hydrated_operation_ids() as loaded:
        response = client.post(f"{API}/operations/batches/{batch_id}/undo")

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "undo_not_latest"
    assert detail["blocking_operation"]["id"] == newest_blocker
    assert detail["later_change_count"] == 2
    assert sorted(loaded) == sorted([newest_member, oldest_member, newest_blocker])


def test_batch_undo_reverts_the_whole_bulk_action_in_one_call(client, server):
    """One bulk action = one batch id = one Undo, exactly as the sweep needs.

    Recorded through the service (the sweep's own service does not exist yet),
    then reverted through the public batch endpoint.
    """
    ids = [_upload(client) for _ in range(2)]
    batch_id = operation_log_service.new_batch_id()

    def _tag_one(session, picture_id, tag):
        session.add(Tag(picture_id=picture_id, tag=tag))
        session.flush()

    for picture_id in ids:
        operation_log_service.run_recorded_metadata_task(
            server.vault,
            _tag_one,
            picture_id,
            "swept",
            op_type="test.sweep",
            picture_ids=[picture_id],
            batch_id=batch_id,
            summary="Swept",
            actor="1",
            source="ui",
            origin_client_id="tab-sweep",
        )

    assert all(_tags(server, pid) == ["swept"] for pid in ids)
    members = _operations(server, batch_id=batch_id)
    assert len(members) == 2

    resp = client.post(f"{API}/operations/batches/{batch_id}/undo")
    assert resp.status_code == 200, resp.text
    assert sorted(resp.json()["picture_ids"]) == sorted(ids)
    assert all(_tags(server, pid) == [] for pid in ids)
    assert all(
        op["status"] == "undone" for op in _operations(server, batch_id=batch_id)
    )

    # A second call has nothing left to revert.
    assert client.post(f"{API}/operations/batches/{batch_id}/undo").status_code == 409


def test_undoing_one_member_of_a_batch_reverts_the_whole_batch(client, server):
    ids = [_upload(client) for _ in range(2)]
    batch_id = operation_log_service.new_batch_id()

    def _tag_one(session, picture_id, tag):
        session.add(Tag(picture_id=picture_id, tag=tag))
        session.flush()

    for picture_id in ids:
        operation_log_service.run_recorded_metadata_task(
            server.vault,
            _tag_one,
            picture_id,
            "swept",
            op_type="test.sweep",
            picture_ids=[picture_id],
            batch_id=batch_id,
        )

    newest = _operations(server, batch_id=batch_id)[0]
    resp = client.post(f"{API}/operations/{newest['id']}/undo")
    assert resp.status_code == 200, resp.text
    # Both members reverted - a partially-undone bulk action cannot exist.
    assert len(resp.json()["operations"]) == 2
    assert all(_tags(server, pid) == [] for pid in ids)


def test_log_is_append_only_across_undo_and_redo(client, server):
    """Undo/redo move the lifecycle marker only; no row is rewritten or removed."""
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "sunset"})

    def snapshot(session):
        return [
            (
                row.id,
                row.op_type,
                row.target_ids,
                row.before_state,
                row.after_state,
                row.created_at,
            )
            for row in session.exec(select(Operation).order_by(Operation.id)).all()
        ]

    recorded = server.vault.db.run_task(snapshot)
    assert len(recorded) == 1

    client.post(f"{API}/operations/undo")
    client.post(f"{API}/operations/redo")

    assert server.vault.db.run_task(snapshot) == recorded


# ---------------------------------------------------------------------------
# The undo limit
# ---------------------------------------------------------------------------


def _age(server, days, *operation_ids):
    """Record the given operations as if they had happened ``days`` ago."""

    def _write(session):
        session.exec(
            update(Operation)
            .where(Operation.id.in_(operation_ids))
            .values(created_at=datetime.now(timezone.utc) - timedelta(days=days))
        )
        session.commit()

    server.vault.db.run_task(_write)


def _expire(server, **kwargs):
    """Run one write of the undo limit; how many operations it emptied."""
    return server.vault.db.run_task(
        operation_log_service.expire_undo_in_session,
        datetime.now(timezone.utc),
        **kwargs,
    )


def _add_tag(client, server, picture_id, tag):
    """Add a tag through the API and return the operation it recorded."""
    resp = client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": tag})
    assert resp.status_code == 200, resp.text
    return _operations(server)[0]["id"]


def _undoable(server):
    """The ids that still hold what undo needs, oldest first.

    Fails when a row is only half expired: undoable without its states, or
    holding states nothing can use any more.
    """
    rows = server.vault.db.run_task(
        lambda session: session.exec(
            select(
                Operation.id,
                Operation.undoable,
                Operation.before_state,
                Operation.after_state,
            ).order_by(Operation.id)
        ).all()
    )
    for _, undoable, before, after in rows:
        assert (before is not None, after is not None) == (undoable, undoable)
    return [operation_id for operation_id, undoable, _, _ in rows if undoable]


def test_a_step_past_the_undo_limit_stays_in_the_history(client, server):
    """The row is the library's history. Only what undo needs is emptied."""
    picture_id = _upload(client)
    old = _add_tag(client, server, picture_id, "old")
    young = _add_tag(client, server, picture_id, "young")
    _age(server, 31, old)
    _age(server, 29, young)

    def history():
        return [
            {
                key: row[key]
                for key in (
                    "id",
                    "created_at",
                    "actor",
                    "op_type",
                    "target_ids",
                    "source",
                    "status",
                    "summary",
                )
            }
            for row in _operations(server)
        ]

    recorded = history()
    assert _expire(server) == 1
    assert history() == recorded
    assert _undoable(server) == [young]
    assert _expire(server) == 0

    # The young step is undone as ever, and the old one is no longer offered.
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _tags(server, picture_id) == ["old"]
    state = client.get(f"{API}/operations/undo-state").json()
    assert (state["can_undo"], state["can_redo"]) == (False, True)
    assert client.post(f"{API}/operations/{old}/undo").status_code == 409
    assert _tags(server, picture_id) == ["old"]


def test_a_superseded_step_past_the_undo_limit_is_emptied_too(client, server):
    """Nothing can bring it back, so its states are only weight."""
    picture_id = _upload(client)
    superseded = _add_tag(client, server, picture_id, "first")
    client.post(f"{API}/operations/undo")
    applied = _add_tag(client, server, picture_id, "second")
    _age(server, 31, superseded, applied)

    assert _expire(server) == 2
    assert _undoable(server) == []


def test_the_undo_limit_never_splits_a_batch(client, server):
    """A batch is one undo step, so it expires whole or not at all."""
    picture_id = _upload(client)
    first = _add_tag(client, server, picture_id, "first")
    second = _add_tag(client, server, picture_id, "second")
    third = _add_tag(client, server, picture_id, "third")
    for operation_id in (first, second):
        _split_batch(server, operation_id, "one-gesture")

    # One of its rows is young: nothing of the batch goes.
    _age(server, 31, first)
    assert _expire(server) == 0
    assert _undoable(server) == [first, second, third]

    # All of it is old: a write with room for one row takes both.
    _age(server, 31, second, third)
    assert _expire(server, limit=1) == 2
    assert _undoable(server) == [third]
    assert _expire(server, limit=1) == 1
    assert _undoable(server) == []


def test_an_undone_step_can_be_redone_past_the_undo_limit(client, server):
    """Undoing it was a decision, and Redo is the only way back from that."""
    picture_id = _upload(client)
    kept = _add_tag(client, server, picture_id, "kept")
    undone = _add_tag(client, server, picture_id, "undone")
    client.post(f"{API}/operations/undo")
    _age(server, 31, kept, undone)

    assert _expire(server) == 1
    assert _undoable(server) == [undone]
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _tags(server, picture_id) == ["kept", "undone"]


def test_an_old_step_after_a_young_one_keeps_its_states(client, server):
    """Undoing the young step reads every later one, whatever its date says."""
    picture_id = _upload(client)
    young = _add_tag(client, server, picture_id, "young")
    misdated = _add_tag(client, server, picture_id, "misdated")
    _age(server, 31, misdated)

    assert _expire(server) == 0
    assert _undoable(server) == [young, misdated]


def test_the_planner_drains_the_steps_past_the_undo_limit(monkeypatch, client, server):
    """The finder is registered, stays quiet without work, and drains it all."""
    registered = server.vault._work_planner.registered_finder_names()
    assert "UndoExpiryFinder" in registered

    picture_id = _upload(client)
    operation_ids = [
        _add_tag(client, server, picture_id, tag) for tag in ("a", "b", "c")
    ]
    assert UndoExpiryFinder(server.vault.db).find_task() is None

    _age(server, 31, *operation_ids)
    finder = UndoExpiryFinder(server.vault.db)
    task = finder.find_task()
    monkeypatch.setattr(
        operation_log_service.expire_undo_in_session, "__defaults__", (1,)
    )
    assert task.run() == {"expired": 3}
    assert _undoable(server) == []

    # There is a new step to drain, but this finder looks only once an hour.
    _age(server, 31, _add_tag(client, server, picture_id, "d"))
    assert finder.find_task() is None
    assert UndoExpiryFinder(server.vault.db).find_task() is not None


def test_undo_refuses_to_write_a_picture_frozen_by_a_locked_set(client, server):
    """A locked set is a hard freeze; undo must not be the way around it."""
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "sunset"})
    _lock_picture(server, picture_id)

    resp = client.post(f"{API}/operations/undo")
    assert resp.status_code == 423, resp.text
    assert _tags(server, picture_id) == ["sunset"]
    # The operation stays applied - a refused undo must not half-commit.
    assert _operations(server)[0]["status"] == "applied"


def test_undo_refuses_to_change_the_members_of_a_set_locked_since(client, server):
    """A picture taken out of a set before the set was locked is in no locked
    set, so only the set's own lock can refuse putting it back."""
    keep, removed = _upload(client), _upload(client)
    created = client.post(f"{API}/picture_sets", json={"name": "locked-later"})
    set_id = created.json()["picture_set"]["id"]
    for picture_id in (keep, removed):
        client.post(f"{API}/picture_sets/{set_id}/members/{picture_id}")
    client.delete(f"{API}/picture_sets/{set_id}/members/{removed}")

    def members(session):
        return sorted(
            int(row.picture_id)
            for row in session.exec(
                select(PictureSetMember).where(PictureSetMember.set_id == set_id)
            ).all()
        )

    def lock(locked):
        resp = client.patch(f"{API}/picture_sets/{set_id}", json={"locked": locked})
        assert resp.status_code == 200, resp.text

    lock(True)
    resp = client.post(f"{API}/operations/undo")
    assert resp.status_code == 423, resp.text
    assert server.vault.db.run_task(members) == [keep]
    assert _operations(server)[0]["status"] == "applied"

    lock(False)
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert server.vault.db.run_task(members) == sorted([keep, removed])


# ---------------------------------------------------------------------------
# Scrapheap lifecycle (soft delete / restore)
# ---------------------------------------------------------------------------


def test_scrapheap_move_is_recorded_and_undo_brings_the_picture_back(client, server):
    """The core promise: a move to the Scrapheap is reversible from the log."""
    picture_id = _upload(client)
    assert _visible(client, picture_id) is True

    resp = client.delete(
        f"{API}/pictures/{picture_id}", headers={"X-Client-Id": "tab-1"}
    )
    assert resp.status_code == 200, resp.text
    deleted, deleted_at = _lifecycle(server, picture_id)
    assert deleted is True
    assert deleted_at is not None
    assert _visible(client, picture_id) is False

    operations = _operations(server, op_type="pictures.scrapheap.move")
    assert len(operations) == 1
    operation = operations[0]
    assert operation["target_ids"] == [picture_id]
    assert operation["undoable"] is True
    assert operation["summary"] == "Moved 1 picture to the Scrapheap"
    assert operation["origin_client_id"] == "tab-1"

    # The recorded facet is the soft-delete state itself, retention stamp
    # included, so undo restores the deadline rather than inventing one.
    detail = client.get(f"{API}/operations/{operation['id']}").json()
    assert detail["before"][str(picture_id)]["deleted"] == {
        "deleted": False,
        "deleted_at": None,
    }
    assert detail["after"][str(picture_id)]["deleted"]["deleted"] is True
    assert detail["after"][str(picture_id)]["deleted"]["deleted_at"] is not None

    undo = client.post(f"{API}/operations/undo")
    assert undo.status_code == 200, undo.text
    assert undo.json()["restored_picture_ids"] == [picture_id]
    assert undo.json()["scrapheaped_picture_ids"] == []
    assert _lifecycle(server, picture_id) == (False, None)
    assert _visible(client, picture_id) is True

    # Redo puts it back in the Scrapheap, with the SAME retention stamp.
    redo = client.post(f"{API}/operations/redo")
    assert redo.status_code == 200, redo.text
    assert redo.json()["scrapheaped_picture_ids"] == [picture_id]
    assert redo.json()["restored_picture_ids"] == []
    assert _lifecycle(server, picture_id) == (True, deleted_at)
    assert _visible(client, picture_id) is False


def test_scrapheap_lifecycle_announces_restored_not_added(client, server):
    """End to end: the WS envelope calls a scrapheap comeback ``restored``.

    Both the op-log undo path and the explicit restore endpoint put a card back,
    and both used to say ``added`` - which the SPA reads as "new to the vault"
    and answers with the sidebar's NEW marker on the counts that grew. That is a
    lie for a picture that has been in the library all along, so the comeback
    gets its own kind. Genuine imports keep ``added``; a re-scrapheap on redo
    keeps ``removed``.
    """
    picture_id = _upload(client)
    emitted: list[dict] = []
    real_notify = server.vault.notify

    def _capture(event_type, data=None):
        if isinstance(data, dict) and "change_kind" in data:
            emitted.append({"event": event_type, **data})
        return real_notify(event_type, data)

    server.vault.notify = _capture

    assert (
        client.delete(
            f"{API}/pictures/{picture_id}", headers={"X-Client-Id": "tab-1"}
        ).status_code
        == 200
    )
    # The move itself: the card goes away.
    assert emitted[-1]["change_kind"] == "removed"
    assert emitted[-1]["picture_ids"] == [picture_id]

    emitted.clear()
    assert client.post(f"{API}/operations/undo").status_code == 200
    undo_kinds = {
        kind["change_kind"]
        for kind in emitted
        if picture_id in (kind.get("picture_ids") or [])
    }
    assert undo_kinds == {"restored"}, emitted
    # Origin travels in ``data`` (§15) - the undo path runs on the DB worker
    # thread where the contextvar is dead.
    assert all("origin_client_id" in kind for kind in emitted)

    emitted.clear()
    assert client.post(f"{API}/operations/redo").status_code == 200
    redo_kinds = {
        kind["change_kind"]
        for kind in emitted
        if picture_id in (kind.get("picture_ids") or [])
    }
    assert redo_kinds == {"removed"}, emitted

    # …and the explicit endpoint agrees with the undo path.
    emitted.clear()
    assert (
        client.post(
            f"{API}/pictures/scrapheap/restore", json={"picture_ids": [picture_id]}
        ).status_code
        == 200
    )
    endpoint_kinds = {
        kind["change_kind"]
        for kind in emitted
        if picture_id in (kind.get("picture_ids") or [])
    }
    assert "restored" in endpoint_kinds, emitted
    assert "added" not in endpoint_kinds, emitted


def test_bulk_scrapheap_move_is_one_batch_and_one_undo(client, server):
    """Bulk = one batch id = one Undo, matching the log's grouping rule."""
    ids = [_upload(client) for _ in range(3)]
    resp = client.request("DELETE", f"{API}/pictures", json={"picture_ids": ids})
    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted_count"] == 3

    operations = _operations(server, op_type="pictures.scrapheap.move")
    assert len(operations) == 1
    operation = operations[0]
    assert operation["target_ids"] == sorted(ids)
    assert operation["target_count"] == 3
    assert operation["batch_id"]
    assert operation["summary"] == "Moved 3 pictures to the Scrapheap"
    assert all(_lifecycle(server, pid)[0] is True for pid in ids)

    # The batch endpoint reverts the whole move in one call.
    undo = client.post(f"{API}/operations/batches/{operation['batch_id']}/undo")
    assert undo.status_code == 200, undo.text
    assert sorted(undo.json()["restored_picture_ids"]) == sorted(ids)
    assert all(_lifecycle(server, pid) == (False, None) for pid in ids)

    redo = client.post(f"{API}/operations/redo")
    assert redo.status_code == 200, redo.text
    assert all(_lifecycle(server, pid)[0] is True for pid in ids)


def test_operation_pictures_adds_up_every_request_of_one_delete(client, server):
    """A delete sent in several requests counts in full, best pictures first."""
    ids = [_upload(client) for _ in range(9)]
    headers = {"X-Operation-Batch-Id": "cli-large-delete"}
    favourite, best, good = ids[1], ids[2], ids[7]

    def rate(session):
        for picture in session.exec(select(Picture).where(Picture.id.in_(ids))).all():
            picture.favourite = picture.id == favourite
            picture.score = {best: 5, good: 4, favourite: 1}.get(picture.id)
            session.add(picture)
        session.commit()

    server.vault.db.run_task(rate)
    for chunk in (ids[:6], ids[6:]):
        resp = client.request(
            "DELETE", f"{API}/pictures", json={"picture_ids": chunk}, headers=headers
        )
        assert resp.status_code == 200, resp.text

    rows = _operations(server, op_type="pictures.scrapheap.move")
    assert [row["target_count"] for row in rows] == [3, 6]
    expected = {"picture_count": 9, "favourite_count": 1, "high_score_count": 2}
    for row in rows:
        body = client.get(f"{API}/operations/{row['id']}/pictures").json()
        assert {key: body[key] for key in expected} == expected
        assert body["picture_ids"][:3] == [favourite, best, good]
        assert len(body["picture_ids"]) == 7

    # The step still reads the same once it has been undone.
    assert client.post(f"{API}/operations/undo").status_code == 200
    body = client.get(f"{API}/operations/{rows[0]['id']}/pictures").json()
    assert body["picture_count"] == 9
    assert client.get(f"{API}/operations/999999/pictures").status_code == 404


def test_operation_pictures_counts_only_what_went_to_the_scrapheap(client, server):
    """A renumbered stack sibling is in the row but was not lost."""
    ids = [_upload(client) for _ in range(3)]
    assert client.post(f"{API}/stacks", json={"picture_ids": ids}).status_code == 200
    stacked = _operations(server)[0]
    body = client.get(f"{API}/operations/{stacked['id']}/pictures").json()
    assert body["picture_count"] == 3

    leader = server.vault.db.run_task(
        lambda session: session.exec(
            select(Picture.id)
            .where(Picture.id.in_(ids))
            .where(Picture.stack_position == 0)
        ).one()
    )
    assert client.delete(f"{API}/pictures/{leader}").status_code == 200
    moved = _operations(server, op_type="pictures.scrapheap.move")[0]
    assert moved["target_count"] > 1, "the row should also name the siblings"
    body = client.get(f"{API}/operations/{moved['id']}/pictures").json()
    assert body["picture_count"] == 1
    assert body["picture_ids"] == [leader]

    # Past the undo limit the row keeps which picture left, and nothing else.
    _age(server, 31, stacked["id"], moved["id"])
    assert _expire(server) == 2
    assert client.get(f"{API}/operations/{moved['id']}/pictures").json() == body
    row = client.get(f"{API}/operations/{moved['id']}").json()
    assert row["before"] == {}
    assert row["after"] == {
        str(leader): {"deleted": row["after"][str(leader)]["deleted"]}
    }


def test_operation_pictures_counts_a_picture_once_across_a_batch(client, server):
    """Two tags added to the same pictures in one gesture are not twice as many."""
    ids = [_upload(client) for _ in range(2)]
    headers = {"X-Operation-Batch-Id": "cli-two-tags"}
    for tag in ("pier", "dusk"):
        resp = client.post(
            f"{API}/pictures/tags/bulk_add",
            json={"picture_ids": ids, "tag": tag},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
    newest = _operations(server)[0]
    body = client.get(f"{API}/operations/{newest['id']}/pictures").json()
    assert body["picture_count"] == 2


def test_a_read_token_cannot_read_an_operations_pictures(client, server, monkeypatch):
    """The step's ids can name any picture, so a share token gets none.

    Asked twice: the READ belt in ``auth.py`` answers first, so it is emptied
    for the second ask and the gate has to refuse on its own.
    """
    picture_id = _upload(client)
    resp = client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "private"})
    assert resp.status_code == 200, resp.text
    operation = _operations(server)[0]
    url = f"{API}/operations/{operation['id']}/pictures"
    assert client.get(url).json()["picture_ids"] == [picture_id]
    for token in (
        mint_read_token(
            client,
            "operation pictures token",
            resource_type="picture",
            resource_id=picture_id,
        ),
        mint_read_token(client, "operation pictures global token"),
    ):
        share = bearer_client(server, token)
        assert share.get(f"{API}/pictures").status_code == 200
        assert share.get(url).status_code == 403
        with monkeypatch.context() as patch:
            patch.setattr(auth, "READ_BLOCKED_GET_PREFIXES", ())
            assert share.get(url).status_code == 403


def test_restore_from_the_scrapheap_is_recorded_symmetrically(client, server):
    """Undoing a restore puts the pictures back - the history stays coherent."""
    ids = [_upload(client) for _ in range(2)]
    client.request("DELETE", f"{API}/pictures", json={"picture_ids": ids})
    stamps = {pid: _lifecycle(server, pid)[1] for pid in ids}
    assert all(stamp is not None for stamp in stamps.values())

    resp = client.post(f"{API}/pictures/scrapheap/restore")
    assert resp.status_code == 200, resp.text
    assert resp.json()["restored_count"] == 2
    assert all(_lifecycle(server, pid) == (False, None) for pid in ids)

    operations = _operations(server, op_type="pictures.scrapheap.restore")
    assert len(operations) == 1
    restore_op = operations[0]
    assert restore_op["target_ids"] == sorted(ids)
    assert restore_op["batch_id"]
    assert restore_op["summary"] == "Restored 2 pictures from the Scrapheap"

    # Undoing the restore is a re-scrapheap, stamp and all.
    undo = client.post(f"{API}/operations/undo")
    assert undo.status_code == 200, undo.text
    assert sorted(undo.json()["scrapheaped_picture_ids"]) == sorted(ids)
    for pid in ids:
        assert _lifecycle(server, pid) == (True, stamps[pid])

    # And redoing it restores them again.
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert all(_lifecycle(server, pid) == (False, None) for pid in ids)


def test_restore_of_an_id_that_is_not_scrapheaped_records_nothing(client, server):
    picture_id = _upload(client)
    before = len(_operations(server))
    resp = client.post(
        f"{API}/pictures/scrapheap/restore", json={"picture_ids": [picture_id]}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["restored_count"] == 0
    assert len(_operations(server)) == before


def test_undoing_a_move_whose_picture_was_purged_refuses_and_changes_nothing(
    client, server
):
    """The fail-closed edge case: a purge is permanent, so the undo is refused.

    Same contract as the locked-set guard - the WHOLE request is refused with a
    specific error, nothing is written, and the operation stays ``applied``
    rather than being marked undone over a change that did not happen.
    """
    picture_id = _upload(client)
    assert client.delete(f"{API}/pictures/{picture_id}").status_code == 200
    assert _operations(server, op_type="pictures.scrapheap.move")

    purged = _purge_forever(client, [picture_id])
    assert purged["deleted_count"] == 1
    assert _lifecycle(server, picture_id) is None

    resp = client.post(f"{API}/operations/undo")
    assert resp.status_code == 410, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "pictures_purged"
    assert detail["picture_ids"] == [picture_id]
    assert "permanently deleted" in detail["message"]

    # Refused, not half-applied.
    move = _operations(server, op_type="pictures.scrapheap.move")[0]
    assert move["status"] == "applied"
    assert move["undone_at"] is None


def test_a_partially_purged_bulk_move_refuses_the_whole_undo(client, server):
    """No silent partial success: one purged target refuses the entire batch."""
    ids = [_upload(client) for _ in range(3)]
    client.request("DELETE", f"{API}/pictures", json={"picture_ids": ids})
    _purge_forever(client, [ids[1]])
    assert _lifecycle(server, ids[1]) is None

    resp = client.post(f"{API}/operations/undo")
    assert resp.status_code == 410, resp.text
    assert resp.json()["detail"]["picture_ids"] == [ids[1]]

    # The survivors are untouched - the refusal rolled the whole thing back.
    assert _lifecycle(server, ids[0])[0] is True
    assert _lifecycle(server, ids[2])[0] is True
    assert (
        _operations(server, op_type="pictures.scrapheap.move")[0]["status"] == "applied"
    )


def test_permanent_deletes_record_no_operation(client, server):
    """Purge / Empty Scrapheap are NOT undoable and must leave no log row."""
    ids = [_upload(client) for _ in range(2)]
    client.request("DELETE", f"{API}/pictures", json={"picture_ids": ids})
    before = {op["id"] for op in _operations(server)}

    # Named selection, then "Empty Scrapheap" (no ids at all).
    _purge_forever(client, [ids[0]])
    preview = client.post(f"{API}/pictures/scrapheap/delete-preview", json=None)
    assert preview.status_code == 200, preview.text
    emptied = client.request(
        "DELETE",
        f"{API}/pictures/scrapheap",
        json={
            "include_protected": True,
            "confirm_token": preview.json()["confirm_token"],
        },
    )
    assert emptied.status_code == 200, emptied.text

    assert {op["id"] for op in _operations(server)} == before
    assert _operations(server, op_type="pictures.scrapheap.purge") == []


def _make_stack(client, count):
    """Upload *count* pictures, stack them, return ``(stack_id, ids by position)``."""
    ids = [_upload(client) for _ in range(count)]
    resp = client.post(f"{API}/stacks", json={"picture_ids": ids})
    assert resp.status_code == 200, resp.text
    return int(resp.json()["id"]), ids


def _members(server, stack_id):
    """``{picture_id: (stack_position, deleted)}`` for every row on the stack."""

    def _read(session):
        return {
            int(pic.id): (pic.stack_position, bool(pic.deleted))
            for pic in session.exec(
                select(Picture).where(Picture.stack_id == stack_id)
            ).all()
        }

    return server.vault.db.run_task(_read)


def _cover(members):
    return next(pid for pid, (pos, _deleted) in members.items() if pos == 0)


def _recorded(client, operation):
    """The stored ``(before, after)`` payloads of *operation*."""
    detail = client.get(f"{API}/operations/{operation['id']}").json()
    return detail["before"], detail["after"]


def test_scrapheap_move_of_a_stack_cover_records_only_the_cover(client, server):
    """Siblings that were only renumbered are not stored, yet undo is exact.

    ``normalize_stack_positions`` shifts every sibling down one place. Those
    shifts are rebuilt by the restore, so the row stores the moved picture alone,
    while ``target_ids`` still names every picture whose position changed (the
    dedup clear-decision and the "+N" toast read it).
    """
    stack_id, _ids = _make_stack(client, 4)
    before = _members(server, stack_id)
    cover = _cover(before)

    assert client.delete(f"{API}/pictures/{cover}").status_code == 200
    after = _members(server, stack_id)
    assert after != before, "deleting the cover should promote a sibling"

    operation = _operations(server, op_type="pictures.scrapheap.move")[0]
    recorded_before, recorded_after = _recorded(client, operation)
    assert set(recorded_before) == {str(cover)}
    assert set(recorded_after) == {str(cover)}
    renumbered = {pid for pid in before if before[pid] != after[pid]}
    assert set(operation["target_ids"]) == renumbered
    assert operation["target_count"] == len(renumbered)

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == before
    assert _lifecycle(server, cover) == (False, None)

    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _members(server, stack_id) == after


def test_removing_a_stack_cover_records_only_the_removed_picture(client, server):
    """The member-removal path renumbers the survivors the same way."""
    stack_id, _ids = _make_stack(client, 4)
    before = _members(server, stack_id)
    cover = _cover(before)

    resp = client.request(
        "DELETE", f"{API}/stacks/{stack_id}/members", json={"picture_ids": [cover]}
    )
    assert resp.status_code == 200, resp.text
    after = _members(server, stack_id)
    assert cover not in after

    operation = _operations(server, op_type="stacks.dissolve")[0]
    recorded_before, recorded_after = _recorded(client, operation)
    assert set(recorded_before) == {str(cover)}
    assert set(recorded_after) == {str(cover)}
    assert set(operation["target_ids"]) == set(before)

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == before
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _members(server, stack_id) == after


def test_bulk_move_of_several_stack_covers_undoes_and_redoes_exactly(client, server):
    """One request over the covers of two stacks: each stack rebuilt on its own."""
    first, _ = _make_stack(client, 3)
    second, _ = _make_stack(client, 3)
    before = {first: _members(server, first), second: _members(server, second)}
    covers = [_cover(before[first]), _cover(before[second])]

    resp = client.request("DELETE", f"{API}/pictures", json={"picture_ids": covers})
    assert resp.status_code == 200, resp.text
    after = {first: _members(server, first), second: _members(server, second)}

    operation = _operations(server, op_type="pictures.scrapheap.move")[0]
    recorded_before, _ = _recorded(client, operation)
    assert set(recorded_before) == {str(pid) for pid in covers}

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert {sid: _members(server, sid) for sid in before} == before
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert {sid: _members(server, sid) for sid in after} == after


def test_two_operations_on_one_stack_undo_in_their_own_order(client, server):
    """Each operation of a batch is rebuilt from the state it left behind.

    Two moves on one stack under one batch id are undone newest first in one
    call; the same two moves without a batch are undone and redone one at a time.
    """
    stack_id, _ids = _make_stack(client, 5)
    start = _members(server, stack_id)
    order = sorted(start, key=lambda pid: start[pid][0])
    headers = {"X-Operation-Batch-Id": "cli-stack-pair"}

    for pid in (order[0], order[2]):
        resp = client.delete(f"{API}/pictures/{pid}", headers=headers)
        assert resp.status_code == 200, resp.text
    end = _members(server, stack_id)
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == start
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _members(server, stack_id) == end
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == start

    assert client.delete(f"{API}/pictures/{order[1]}").status_code == 200
    middle = _members(server, stack_id)
    assert client.delete(f"{API}/pictures/{order[3]}").status_code == 200
    end = _members(server, stack_id)
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == middle
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == start
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _members(server, stack_id) == middle
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _members(server, stack_id) == end


def test_hearting_a_stack_member_restores_the_old_cover_on_undo(client, server):
    """The heart moves a member to the front; undo and redo keep the exact order."""
    stack_id, _ids = _make_stack(client, 4)
    before = _members(server, stack_id)
    order = sorted(before, key=lambda pid: before[pid][0])
    hearted = order[2]

    resp = client.post(
        f"{API}/pictures/favourite",
        json={"picture_ids": [hearted], "favourite": True},
    )
    assert resp.status_code == 200, resp.text
    after = _members(server, stack_id)
    assert _cover(after) == hearted

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == before
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _members(server, stack_id) == after


def test_a_reorder_the_restore_cannot_rebuild_keeps_every_entry(client, server):
    """A change that reorders siblings among themselves is stored in full.

    Moving the last member to the front (and rating it) can be rebuilt from
    that one entry. Swapping two other members as well cannot, so the row keeps
    the renumbered pictures' entries and the undo writes them back.
    """
    stack_id, _ids = _make_stack(client, 4)
    before = _members(server, stack_id)
    a, b, c, d = sorted(before, key=lambda pid: before[pid][0])
    target = {d: 0, a: 1, c: 2, b: 3}

    def _reorder(session):
        for pic in session.exec(select(Picture).where(Picture.id.in_(target))).all():
            pic.stack_position = target[int(pic.id)]
            if pic.id == d:
                pic.score = 5
            session.add(pic)
        session.flush()

    operation_log_service.run_recorded_metadata_task(
        server.vault,
        _reorder,
        op_type="test.stack.reorder",
        picture_ids=[d],
        expand_stacks=True,
        expand_stacks_include_deleted=True,
    )
    after = _members(server, stack_id)
    assert {pid: pos for pid, (pos, _deleted) in after.items()} == target

    operation = _operations(server, op_type="test.stack.reorder")[0]
    recorded_before, _ = _recorded(client, operation)
    assert {str(a), str(b), str(d)} <= set(recorded_before)

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == before
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _members(server, stack_id) == after


def test_a_row_with_every_renumbered_sibling_still_undoes_exactly(client, server):
    """Rows written before the slimming carry an entry per renumbered sibling.

    The row is rewritten by hand into that older shape. Undo and redo must
    still restore every member's exact position.
    """
    stack_id, _ids = _make_stack(client, 4)
    before = _members(server, stack_id)
    cover = _cover(before)
    assert client.delete(f"{API}/pictures/{cover}").status_code == 200
    after = _members(server, stack_id)
    operation = _operations(server, op_type="pictures.scrapheap.move")[0]
    recorded_before, recorded_after = _recorded(client, operation)

    def _facet(members, pid):
        return {"id": stack_id, "name": None, "position": members[pid][0]}

    for pid in before:
        if pid != cover and before[pid] != after[pid]:
            recorded_before[str(pid)] = {"stack": _facet(before, pid)}
            recorded_after[str(pid)] = {"stack": _facet(after, pid)}

    def _rewrite(session):
        row = session.get(Operation, operation["id"])
        row.before_state = json.dumps(recorded_before)
        row.after_state = json.dumps(recorded_after)
        session.add(row)
        session.commit()

    server.vault.db.run_task(_rewrite)

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == before
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _members(server, stack_id) == after


def test_a_stack_with_gaps_and_unset_positions_keeps_its_order_on_undo(client, server):
    """Legacy positions with gaps and NULLs: undo puts every member back in order."""
    stack_id, _ids = _make_stack(client, 4)
    start = _members(server, stack_id)
    a, b, c, d = sorted(start, key=lambda pid: start[pid][0])
    legacy = {a: 0, b: 3, c: 7, d: None}

    def _seed(session):
        for pic in session.exec(select(Picture).where(Picture.id.in_(legacy))).all():
            pic.stack_position = legacy[int(pic.id)]
            session.add(pic)
        session.commit()

    server.vault.db.run_task(_seed)
    before = _members(server, stack_id)

    assert client.delete(f"{API}/pictures/{a}").status_code == 200
    after = _members(server, stack_id)

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == before
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _members(server, stack_id) == after


def _seed_positions(server, positions):
    def _seed(session):
        for pic in session.exec(select(Picture).where(Picture.id.in_(positions))).all():
            pic.stack_position = positions[int(pic.id)]
            session.add(pic)
        session.commit()

    server.vault.db.run_task(_seed)


def test_a_full_row_leaves_an_unchanged_member_and_the_gaps_as_they_were(
    client, server
):
    """A stack stored in full is written back exactly, not rebuilt.

    Moving the last of ``[0, 3, 7, unset]`` to the Scrapheap renumbers the
    middle two, which the restore cannot rebuild, so the row keeps them. The
    first member is unchanged and not in the row; undo must not renumber it
    and close the gaps.
    """
    stack_id, _ids = _make_stack(client, 4)
    start = _members(server, stack_id)
    a, b, c, d = sorted(start, key=lambda pid: start[pid][0])
    _seed_positions(server, {a: 0, b: 3, c: 7, d: None})
    before = _members(server, stack_id)

    assert client.delete(f"{API}/pictures/{d}").status_code == 200
    after = _members(server, stack_id)
    assert after[a] == before[a]

    operation = _operations(server, op_type="pictures.scrapheap.move")[0]
    recorded_before, _ = _recorded(client, operation)
    assert set(recorded_before) == {str(b), str(c), str(d)}

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == before
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _members(server, stack_id) == after


def test_a_row_recorded_before_the_slimming_restores_gaps_exactly(
    client, server, monkeypatch
):
    """An older build stored every renumber and nothing else; undo writes it back.

    The recorder's slimming is switched off to write a row the way older builds
    did, over a stack with gaps and a member the move did not shift.
    """
    stack_id, _ids = _make_stack(client, 4)
    start = _members(server, stack_id)
    a, b, c, d = sorted(start, key=lambda pid: start[pid][0])
    _seed_positions(server, {a: 0, b: 3, c: 7, d: 9})
    before = _members(server, stack_id)

    monkeypatch.setattr(
        operation_log_service,
        "_slim_stack_renumbers",
        lambda _before, _after, before_delta, after_delta: (before_delta, after_delta),
    )
    assert client.delete(f"{API}/pictures/{c}").status_code == 200
    monkeypatch.undo()
    after = _members(server, stack_id)
    assert after[a] == before[a]

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == before
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _members(server, stack_id) == after


def test_undo_of_a_slimmed_removal_refuses_when_the_stack_was_locked_since(
    client, server
):
    """The row leaves the renumbered siblings out, but undo still renumbers them.

    A sibling locked after the removal freezes the stack, so the undo must be
    refused with ``423`` before anything is written, as it is for a row that
    stores every sibling. Once the set is unlocked, the undo goes through.
    """
    stack_id, _ids = _make_stack(client, 4)
    before = _members(server, stack_id)
    cover = _cover(before)
    resp = client.request(
        "DELETE", f"{API}/stacks/{stack_id}/members", json={"picture_ids": [cover]}
    )
    assert resp.status_code == 200, resp.text
    after = _members(server, stack_id)
    operation = _operations(server, op_type="stacks.dissolve")[0]
    recorded_before, _ = _recorded(client, operation)
    assert set(recorded_before) == {str(cover)}

    sibling = next(pid for pid in after if pid != cover)
    _lock_picture(server, sibling, name="locked-after-removal")
    resp = client.post(f"{API}/operations/undo")
    assert resp.status_code == 423, resp.text
    assert sibling in resp.json()["detail"]["picture_ids"]
    assert _members(server, stack_id) == after
    assert _operations(server, op_type="stacks.dissolve")[0]["status"] == "applied"

    def _unlock(session):
        session.exec(
            update(PictureSet)
            .where(PictureSet.name == "locked-after-removal")
            .values(locked=False)
        )
        session.commit()

    server.vault.db.run_task(_unlock)
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _members(server, stack_id) == before


def test_scrapheap_move_of_a_locked_picture_is_refused_and_records_nothing(
    client, server
):
    picture_id = _upload(client)
    _lock_picture(server, picture_id)

    assert client.delete(f"{API}/pictures/{picture_id}").status_code == 423
    assert _lifecycle(server, picture_id) == (False, None)
    assert _operations(server, op_type="pictures.scrapheap.move") == []


def test_scrapheap_summaries_count_the_recorded_change_not_the_request():
    """A skipped (locked / already-deleted) picture must not inflate the toast."""
    move = operation_log_service.scrapheap_move_summary
    restore = operation_log_service.scrapheap_restore_summary
    facet = operation_log_service.FACET_DELETED

    after = {
        "1": {facet: {"deleted": True, "deleted_at": "2026-07-29T00:00:00"}},
        "2": {facet: {"deleted": True, "deleted_at": "2026-07-29T00:00:00"}},
        # A stack sibling that was only renumbered is not a move.
        "3": {"stack": {"id": 1, "name": None, "position": 0}},
    }
    assert move({}, after) == "Moved 2 pictures to the Scrapheap"
    assert restore({}, after) is None

    restored = {"9": {facet: {"deleted": False, "deleted_at": None}}}
    assert restore({}, restored) == "Restored 1 picture from the Scrapheap"
    assert move({}, restored) is None


# ---------------------------------------------------------------------------
# Tag-review decisions: confirm / reject (§21.2)
# ---------------------------------------------------------------------------

# An anomaly-vocabulary tag, so the decision moves the scorer's inputs too.
ANOMALY_TAG = "watermark"


def test_reject_is_recorded_and_undo_clears_the_human_negative(client, server):
    """The reported gap: a reject raised no receipt and could not be undone.

    Undo must leave the ledger as if the reject never happened - status back to
    PENDING and ``label_source`` back to null. A row still carrying a human NEG
    is one the tagger and the training exporter would go on treating as refused,
    which is the half-undo this facet exists to prevent.
    """
    picture_id = _upload(client)
    _seed_prediction(server, picture_id, ANOMALY_TAG, confidence=0.99)

    resp = client.post(
        f"{API}/pictures/{picture_id}/tag_predictions/{ANOMALY_TAG}/reject",
        headers={"X-Client-Id": "tab-1"},
    )
    assert resp.status_code == 200, resp.text

    operations = _operations(server, op_type="pictures.tags.reject")
    assert len(operations) == 1
    operation = operations[0]
    assert operation["target_ids"] == [picture_id]
    assert operation["undoable"] is True
    assert operation["status"] == "applied"
    assert operation["summary"] == f"Removed tag '{ANOMALY_TAG}'"
    assert operation["origin_client_id"] == "tab-1"
    assert operation["source"] == "ui"

    rejected = _prediction(server, picture_id, ANOMALY_TAG)
    assert rejected["status"] == "REJECTED"
    assert rejected["label_state"] == "NEG"
    assert rejected["label_source"] == "human"
    # The tagger version/confidence the reviewer overruled is snapshotted.
    assert rejected["label_model_version"] == "test-v1"
    assert rejected["label_confidence"] == 0.99

    # The recorded facet is the prediction/ledger state, not an inverse.
    detail = client.get(f"{API}/operations/{operation['id']}").json()
    assert set(detail["before"][str(picture_id)]) == {"tag_predictions"}
    assert (
        detail["before"][str(picture_id)]["tag_predictions"][ANOMALY_TAG][
            "label_source"
        ]
        is None
    )

    assert client.post(f"{API}/operations/undo").status_code == 200
    reopened = _prediction(server, picture_id, ANOMALY_TAG)
    assert reopened["status"] == "PENDING"
    assert reopened["label_state"] == "UNKNOWN"
    assert reopened["label_source"] is None
    assert reopened["label_model_version"] is None
    assert reopened["label_confidence"] is None
    # The tagger's own live fields are never rolled back by an undo.
    assert reopened["model_version"] == "test-v1"
    assert reopened["confidence"] == 0.99

    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _prediction(server, picture_id, ANOMALY_TAG)["label_state"] == "NEG"


def test_reject_of_a_hand_added_tag_round_trips_the_synthetic_manual_row(
    client, server
):
    """A tag the tagger never predicted has its NEG parked on an invented row.

    That row is the only prediction row a user action can create, so it is also
    the only one an undo may delete - and a redo has to be able to rebuild it.
    """
    picture_id = _upload(client)
    assert (
        client.post(
            f"{API}/pictures/{picture_id}/tags", json={"tag": "sunset"}
        ).status_code
        == 200
    )
    # A content tag outside the tagger's label space: no prediction on file.
    assert _prediction(server, picture_id, "sunset") is None

    resp = client.post(f"{API}/pictures/{picture_id}/tag_predictions/sunset/reject")
    assert resp.status_code == 200, resp.text
    synthetic = _prediction(server, picture_id, "sunset")
    assert synthetic["model_version"] == "manual"
    assert synthetic["status"] == "REJECTED"
    assert synthetic["label_state"] == "NEG"

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _prediction(server, picture_id, "sunset") is None

    assert client.post(f"{API}/operations/redo").status_code == 200
    rebuilt = _prediction(server, picture_id, "sunset")
    assert rebuilt["model_version"] == "manual"
    assert rebuilt["status"] == "REJECTED"
    assert rebuilt["label_state"] == "NEG"


def test_confirm_is_recorded_and_undo_removes_the_tag_row_it_created(client, server):
    """Confirm promotes a prediction to a Tag; undo takes both back."""
    picture_id = _upload(client)
    _seed_prediction(server, picture_id, ANOMALY_TAG, confidence=0.99)
    assert _tags(server, picture_id) == []

    resp = client.post(
        f"{API}/pictures/{picture_id}/tag_predictions/{ANOMALY_TAG}/confirm"
    )
    assert resp.status_code == 200, resp.text
    assert _tags(server, picture_id) == [ANOMALY_TAG]

    operations = _operations(server, op_type="pictures.tags.confirm")
    assert len(operations) == 1
    assert operations[0]["summary"] == f"Confirmed tag '{ANOMALY_TAG}'"
    assert operations[0]["target_ids"] == [picture_id]
    confirmed = _prediction(server, picture_id, ANOMALY_TAG)
    assert confirmed["status"] == "CONFIRMED"
    assert confirmed["label_state"] == "POS"

    # Every facet that moved is recorded and comes back.
    detail = client.get(f"{API}/operations/{operations[0]['id']}").json()
    assert set(detail["before"][str(picture_id)]) == {
        "tags",
        "tag_sources",
        "tag_predictions",
    }

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _tags(server, picture_id) == []
    reopened = _prediction(server, picture_id, ANOMALY_TAG)
    assert reopened["status"] == "PENDING"
    assert reopened["label_state"] == "UNKNOWN"
    assert reopened["label_source"] is None

    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _tags(server, picture_id) == [ANOMALY_TAG]
    assert _prediction(server, picture_id, ANOMALY_TAG)["label_state"] == "POS"


def test_undo_recomputes_the_derived_uncertainty_and_drops_the_cached_score(
    client, server
):
    """Derived data is re-derived on restore, never snapshotted.

    ``anomaly_tag_uncertainty`` is a function of the labels, and ``smart_score``
    is a cache of a function of them. Restoring a snapshot of either would let
    the pair drift out of step with the rows the undo just wrote.
    """
    picture_id = _upload(client)
    _seed_prediction(server, picture_id, ANOMALY_TAG, confidence=0.99)

    assert (
        client.post(
            f"{API}/pictures/{picture_id}/tag_predictions/{ANOMALY_TAG}/confirm"
        ).status_code
        == 200
    )
    uncertainty, _score = _picture_scores(server, picture_id)
    # Tag applied: the model was 0.99 sure, so the human/model gap is 0.01.
    assert uncertainty == pytest.approx(0.01)

    # Pretend the background scorer has since filled the cache back in.
    _set_smart_score(server, picture_id, 0.5)

    assert client.post(f"{API}/operations/undo").status_code == 200
    uncertainty, score = _picture_scores(server, picture_id)
    # Tag gone again: the gap is the model's raw confidence, recomputed.
    assert uncertainty == pytest.approx(0.99)
    # And the cached score the confirm had moved is dropped for recompute.
    assert score is None


def test_removing_a_tag_chip_end_to_end_is_fully_undoable(client, server):
    """The overlay gesture the bug was reported against, start to finish.

    Removing a chip is two requests - ``tags/remove_all`` then the reject that
    makes the removal durable supervision. Each records its own operation (no
    batch id, exactly like the other single-picture tag ops), and walking both
    back leaves the tag applied with **no** rejection on file.

    This is the *unbatched* path - no ``X-Operation-Batch-Id``, as an external
    caller would issue it. The in-app gesture stamps both requests with one id
    and takes a single Ctrl+Z; see
    ``test_removing_a_tag_chip_with_a_gesture_batch_id_is_one_undo_step``.
    """
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "sunset"})
    assert _tags(server, picture_id) == ["sunset"]

    assert (
        client.post(
            f"{API}/pictures/{picture_id}/tags/remove_all", json={"tag": "sunset"}
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"{API}/pictures/{picture_id}/tag_predictions/sunset/reject"
        ).status_code
        == 200
    )
    assert _tags(server, picture_id) == []
    assert _prediction(server, picture_id, "sunset")["label_state"] == "NEG"

    recorded = _operations(server)
    assert [op["op_type"] for op in recorded] == [
        "pictures.tags.reject",
        "pictures.tags.remove_all",
        "pictures.tags.add",
    ]
    assert all(op["batch_id"] is None for op in recorded)

    # Undo is last-in-first-out: the reject, then the removal.
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _prediction(server, picture_id, "sunset") is None
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _tags(server, picture_id) == ["sunset"]
    assert _prediction(server, picture_id, "sunset") is None


def test_removing_a_tag_chip_with_a_gesture_batch_id_is_one_undo_step(client, server):
    """The fix: one user gesture, one history step, one Ctrl+Z.

    The lightbox stamps both requests of the chip delete with the same
    ``X-Operation-Batch-Id``. They still record two operations - the log stays a
    faithful record of what happened - but they share a batch, and undoing the
    newest reverts the whole batch, so a single Ctrl+Z brings the tag back AND
    clears the human NEG the reject wrote.
    """
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "sunset"})
    assert _tags(server, picture_id) == ["sunset"]

    headers = {"X-Operation-Batch-Id": "cli-gesture-abc123"}
    assert (
        client.post(
            f"{API}/pictures/{picture_id}/tags/remove_all",
            json={"tag": "sunset"},
            headers=headers,
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"{API}/pictures/{picture_id}/tag_predictions/sunset/reject",
            headers=headers,
        ).status_code
        == 200
    )
    assert _tags(server, picture_id) == []
    assert _prediction(server, picture_id, "sunset")["label_state"] == "NEG"

    gesture = _operations(server, batch_id="cli-gesture-abc123")
    assert [op["op_type"] for op in gesture] == [
        "pictures.tags.reject",
        "pictures.tags.remove_all",
    ]
    # The `pictures.tags.add` that seeded the tag is a different gesture and
    # must stay out of the batch.
    assert [op["batch_id"] for op in _operations(server)] == [
        "cli-gesture-abc123",
        "cli-gesture-abc123",
        None,
    ]

    # ONE Ctrl+Z: the tag is back and the ledger with it.
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _tags(server, picture_id) == ["sunset"]
    assert _prediction(server, picture_id, "sunset") is None
    assert all(
        op["status"] == "undone"
        for op in _operations(server, batch_id="cli-gesture-abc123")
    )


def test_the_batch_undo_endpoint_reverts_a_client_gesture_in_one_call(client, server):
    """``POST /operations/batches/{batch_id}/undo`` over a client-supplied id.

    Same unit as the implicit undo above, reached the other way - the receipt's
    Undo button knows the batch id it just created and reverts by it.
    """
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "sunset"})
    headers = {"X-Operation-Batch-Id": "cli-gesture-xyz789"}
    client.post(
        f"{API}/pictures/{picture_id}/tags/remove_all",
        json={"tag": "sunset"},
        headers=headers,
    )
    client.post(
        f"{API}/pictures/{picture_id}/tag_predictions/sunset/reject",
        headers=headers,
    )

    reverted = client.post(f"{API}/operations/batches/cli-gesture-xyz789/undo")
    assert reverted.status_code == 200, reverted.text
    assert len(reverted.json()["operations"]) == 2
    assert _tags(server, picture_id) == ["sunset"]
    assert _prediction(server, picture_id, "sunset") is None


def test_a_malformed_gesture_batch_header_is_ignored_never_a_500(client, server):
    """A header is attacker-controllable: bad values degrade, they do not fail.

    Each rejected value records an unbatched operation - exactly the behaviour
    every caller had before the header existed.
    """
    picture_id = _upload(client)
    for i, bad in enumerate(
        (
            "srv-" + "0" * 32,  # cannot impersonate a server-minted batch
            "no-namespace",
            "cli-" + "a" * 200,  # oversized
            "cli-has spaces",
            "cli-abcd\n",  # G1: a trailing LF must not pass (fullmatch, not match)
        )
    ):
        resp = client.post(
            f"{API}/pictures/{picture_id}/tags",
            json={"tag": f"t{i}"},
            headers={"X-Operation-Batch-Id": bad},
        )
        assert resp.status_code == 200, resp.text

    recorded = _operations(server, op_type="pictures.tags.add")
    assert len(recorded) == 5
    assert all(op["batch_id"] is None for op in recorded), recorded


def test_a_bulk_confirm_gesture_is_one_batch_over_many_pictures(client, server):
    """The tag-panel fan-out: N confirms, one gesture id, one undo unit.

    This is what gives the receipt its ``+N`` count and makes "confirm on all"
    reversible in one press instead of N.
    """
    picture_ids = [_upload(client) for _ in range(3)]
    for picture_id in picture_ids:
        _seed_prediction(server, picture_id, "sunset", confidence=0.99)

    headers = {"X-Operation-Batch-Id": "cli-confirm-all-1"}
    for picture_id in picture_ids:
        assert (
            client.post(
                f"{API}/pictures/{picture_id}/tag_predictions/sunset/confirm",
                headers=headers,
            ).status_code
            == 200
        )
    assert all(_tags(server, pid) == ["sunset"] for pid in picture_ids)

    batch = _operations(server, batch_id="cli-confirm-all-1")
    assert len(batch) == 3

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert all(_tags(server, pid) == [] for pid in picture_ids)
    assert all(
        _prediction(server, pid, "sunset")["label_source"] is None
        for pid in picture_ids
    )


def test_a_reject_on_a_locked_picture_is_refused_and_records_nothing(client, server):
    """The 423 fires inside the recorded task, before anything is written."""
    picture_id = _upload(client)
    _seed_prediction(server, picture_id, ANOMALY_TAG, confidence=0.99)
    _lock_picture(server, picture_id)

    rejected = client.post(
        f"{API}/pictures/{picture_id}/tag_predictions/{ANOMALY_TAG}/reject"
    )
    assert rejected.status_code == 423, rejected.text
    confirmed = client.post(
        f"{API}/pictures/{picture_id}/tag_predictions/{ANOMALY_TAG}/confirm"
    )
    assert confirmed.status_code == 423, confirmed.text

    assert _operations(server, op_type="pictures.tags.reject") == []
    assert _operations(server, op_type="pictures.tags.confirm") == []
    # The decision itself did not land either.
    assert _prediction(server, picture_id, ANOMALY_TAG)["status"] == "PENDING"
    assert _tags(server, picture_id) == []


def test_a_reject_of_an_unpredicted_tag_on_a_confirmed_one_does_not_batch(
    client, server
):
    """Two decisions are two independent steps, as for every other tag op."""
    picture_id = _upload(client)
    _seed_prediction(server, picture_id, ANOMALY_TAG, confidence=0.99)
    _seed_prediction(server, picture_id, "noise", confidence=0.98)

    for tag in (ANOMALY_TAG, "noise"):
        assert (
            client.post(
                f"{API}/pictures/{picture_id}/tag_predictions/{tag}/reject"
            ).status_code
            == 200
        )

    operations = _operations(server, op_type="pictures.tags.reject")
    assert len(operations) == 2
    assert all(op["batch_id"] is None for op in operations)

    # One Undo reverts one decision, not both.
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _prediction(server, picture_id, "noise")["label_source"] is None
    assert _prediction(server, picture_id, ANOMALY_TAG)["label_source"] == "human"


def test_undo_of_a_reject_leaves_a_later_tagger_prediction_alone(client, server):
    """Only the synthetic row a decision invents may be deleted by its undo.

    A prediction the tagger wrote *after* the operation was recorded is model
    output nobody asked to revert; silently deleting it would make undo a data
    loss path.
    """
    picture_id = _upload(client)
    _seed_prediction(server, picture_id, ANOMALY_TAG, confidence=0.99)
    assert (
        client.post(
            f"{API}/pictures/{picture_id}/tag_predictions/{ANOMALY_TAG}/reject"
        ).status_code
        == 200
    )
    # The tagger runs in the background and scores another label.
    _seed_prediction(server, picture_id, "noise", confidence=0.42)

    assert client.post(f"{API}/operations/undo").status_code == 200
    survivor = _prediction(server, picture_id, "noise")
    assert survivor is not None
    assert survivor["confidence"] == 0.42


# ---------------------------------------------------------------------------
# The tagger's write never deletes a tag it did not write (#1357)
# ---------------------------------------------------------------------------

# Outside the anomaly vocabulary, so no human-ledger row protects it.
CONTENT_TAG = "character_x"


def _tagger_write(server, picture_id, model_tags):
    """Land a tag pass's write for *picture_id*, as the queued TagTask would."""
    server.vault.db.run_task(
        TagTask._add_tags_bulk, [{"pic_id": picture_id, "tags": model_tags}]
    )


def _raw_tags(server, picture_id):
    """Every Tag row on the picture, sentinels included."""
    return sorted(
        server.vault.db.run_task(
            lambda session: session.exec(
                select(Tag.tag).where(Tag.picture_id == picture_id)
            ).all()
        )
    )


def test_a_manual_tag_added_while_tagging_is_pending_survives_the_write(client, server):
    """The reported race: the task captured the picture, the owner tagged it,
    and the task's write then deleted the tag the owner had just added."""
    picture_id = _upload(client)
    assert _raw_tags(server, picture_id) == ["__tag"]

    # The task has its batch; the owner adds a tag before the write lands.
    resp = client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": CONTENT_TAG})
    assert resp.status_code == 200, resp.text
    assert _prediction(server, picture_id, CONTENT_TAG) is None

    _tagger_write(server, picture_id, ["woman"])

    assert _raw_tags(server, picture_id) == sorted([CONTENT_TAG, "woman"])


def test_a_retag_replaces_model_tags_and_keeps_tags_other_writers_added(client, server):
    """A legitimate retag still updates the model's tags (the reset clears
    them) but keeps what arrived while it was pending - through the tag route,
    which drops the sentinel, and through a writer that leaves it in place."""
    via_route, beside_sentinel = _upload(client), _upload(client)
    for picture_id in (via_route, beside_sentinel):
        _tagger_write(server, picture_id, ["old-model-tag"])
        assert _raw_tags(server, picture_id) == ["old-model-tag"]
    tag_prediction_service.reset_pictures_tags(
        server.vault, [via_route, beside_sentinel], engine_name="some_plugin"
    )

    client.post(f"{API}/pictures/{via_route}/tags", json={"tag": CONTENT_TAG})

    def _add_beside_sentinel(session):
        session.add(Tag(picture_id=beside_sentinel, tag=CONTENT_TAG))
        session.commit()

    server.vault.db.run_task(_add_beside_sentinel)
    assert _raw_tags(server, beside_sentinel) == sorted(
        ["__tag:some_plugin", CONTENT_TAG]
    )

    for picture_id in (via_route, beside_sentinel):
        _tagger_write(server, picture_id, ["new-model-tag"])
    expected = sorted([CONTENT_TAG, "new-model-tag"])
    assert {
        "via_route": _raw_tags(server, via_route),
        "beside_sentinel": _raw_tags(server, beside_sentinel),
    } == {"via_route": expected, "beside_sentinel": expected}


def test_a_task_that_read_the_picture_before_a_retag_writes_nothing(client, server):
    """#1361: an older task finishing after a retag must neither land its tags
    nor its predictions, or the retag's own task keeps them as another
    writer's and the picture ends up with both models' output."""
    picture_id = _upload(client)
    picture = [SimpleNamespace(id=picture_id)]
    stale = TagTask(database=server.vault.db, tagging_workflow=None, pictures=picture)
    tag_prediction_service.reset_pictures_tags(
        server.vault, [picture_id], engine_name="fresh_plugin"
    )
    fresh = TagTask(database=server.vault.db, tagging_workflow=None, pictures=picture)

    written = server.vault.db.run_task(
        stale._add_tags_unless_reset,
        [{"pic_id": picture_id, "tags": ["stale-model-tag"]}],
    )
    predicted = server.vault.db.run_task(
        stale._write_predictions_unless_reset,
        {picture_id: {"stale-model-tag": 0.9}},
        {picture_id: {"stale-model-tag"}},
        "stale-model",
    )
    assert (written, predicted) == ([], 0)
    assert _raw_tags(server, picture_id) == ["__tag:fresh_plugin"]
    assert _prediction(server, picture_id, "stale-model-tag") is None

    server.vault.db.run_task(
        fresh._add_tags_unless_reset,
        [{"pic_id": picture_id, "tags": ["fresh-model-tag"]}],
    )
    assert _raw_tags(server, picture_id) == ["fresh-model-tag"]


# ---------------------------------------------------------------------------
# A restore reverses its own change, not what was written since
# ---------------------------------------------------------------------------


def test_undo_and_redo_of_a_tag_keep_what_a_retag_wrote_since(client, server):
    """Retag records no operation, so the tag edit before it is still the next
    undo. Writing the recorded list back dropped the new model tags and, before
    the tagger got there, the marker that asks for them."""
    picture_id = _upload(client)
    _tagger_write(server, picture_id, ["old-model-tag"])
    resp = client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": CONTENT_TAG})
    assert resp.status_code == 200, resp.text
    # The route for several pictures: the one for a single picture also starts
    # the real tagger, whose own tags could land between two asserts here.
    resp = client.post(f"{API}/pictures/reset_tags", json={"picture_ids": [picture_id]})
    assert resp.status_code == 200, resp.text
    # Retag keeps the tag the person added and takes the tagger's own.
    assert _raw_tags(server, picture_id) == ["__tag", CONTENT_TAG]

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _raw_tags(server, picture_id) == ["__tag"]
    _tagger_write(server, picture_id, ["new-model-tag"])

    assert client.post(f"{API}/operations/redo").status_code == 200
    assert _raw_tags(server, picture_id) == sorted([CONTENT_TAG, "new-model-tag"])
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _raw_tags(server, picture_id) == ["new-model-tag"]


def test_undo_keeps_who_added_a_tag_written_since(client, server):
    """A caption file adds the person's tags without an operation. An undo of an
    earlier edit wrote its recorded sources over theirs, so the next Retag took
    them for the tagger's own and removed them."""
    picture_id = _upload(client)
    resp = client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": CONTENT_TAG})
    assert resp.status_code == 200, resp.text

    def caption_file_sync(session):
        session.add(Tag(picture_id=picture_id, tag="by-hand", source="human"))
        session.commit()

    def sources(session):
        rows = session.exec(select(Tag).where(Tag.picture_id == picture_id)).all()
        return {row.tag: row.source for row in rows if not is_tag_sentinel(row.tag)}

    server.vault.db.run_task(caption_file_sync)

    assert client.post(f"{API}/operations/undo").status_code == 200
    assert server.vault.db.run_task(sources) == {"by-hand": "human"}
    assert client.post(f"{API}/operations/redo").status_code == 200
    assert server.vault.db.run_task(sources) == {
        CONTENT_TAG: "human",
        "by-hand": "human",
    }


def test_undo_asks_for_tagging_again_only_if_nothing_tagged_the_picture(client, server):
    """Adding a tag takes the pending marker away; its undo puts the marker
    back, unless the tagger finished in between."""
    untouched, tagged = _upload(client), _upload(client)
    for picture_id in (untouched, tagged):
        assert _raw_tags(server, picture_id) == ["__tag"]
        resp = client.post(
            f"{API}/pictures/{picture_id}/tags", json={"tag": CONTENT_TAG}
        )
        assert resp.status_code == 200, resp.text
    _tagger_write(server, tagged, ["woman"])

    for _ in range(2):
        assert client.post(f"{API}/operations/undo").status_code == 200
    assert _raw_tags(server, untouched) == ["__tag"]
    assert _raw_tags(server, tagged) == ["woman"]


def test_undo_and_redo_keep_the_sets_and_projects_joined_since(client, server):
    """A picture joins sets and projects without an operation when it is
    stacked by a tool, so undoing an earlier add must leave those in place."""
    picture_id = _upload(client)
    sets = [
        client.post(f"{API}/picture_sets", json={"name": name}).json()["picture_set"][
            "id"
        ]
        for name in ("undo-first", "undo-later")
    ]
    projects = [
        client.post(f"{API}/projects", json={"name": name}).json()["id"]
        for name in ("undo-first", "undo-later")
    ]
    resp = client.post(f"{API}/picture_sets/{sets[0]}/members/{picture_id}")
    assert resp.status_code == 200, resp.text
    resp = client.patch(
        f"{API}/pictures/project",
        json={"picture_ids": [picture_id], "project_id": projects[0]},
    )
    assert resp.status_code == 200, resp.text

    def join_later(session):
        session.add(PictureSetMember(set_id=sets[1], picture_id=picture_id))
        session.add(PictureProjectMember(project_id=projects[1], picture_id=picture_id))
        session.commit()

    def memberships(session):
        return (
            sorted(
                session.exec(
                    select(PictureSetMember.set_id).where(
                        PictureSetMember.picture_id == picture_id
                    )
                ).all()
            ),
            sorted(
                session.exec(
                    select(PictureProjectMember.project_id).where(
                        PictureProjectMember.picture_id == picture_id
                    )
                ).all()
            ),
            session.get(Picture, picture_id).project_id,
        )

    server.vault.db.run_task(join_later)
    assert server.vault.db.run_task(memberships) == (sets, projects, projects[0])

    for _ in range(2):
        assert client.post(f"{API}/operations/undo").status_code == 200
    assert server.vault.db.run_task(memberships) == (
        [sets[1]],
        [projects[1]],
        projects[1],
    )
    for _ in range(2):
        assert client.post(f"{API}/operations/redo").status_code == 200
    assert server.vault.db.run_task(memberships) == (sets, projects, projects[0])


def test_undo_leaves_no_main_project_the_picture_has_left(client, server):
    """Editing a set's projects moves its pictures without an operation, so an
    undo must not point the main project at one the picture is no longer in."""
    first, second = (
        client.post(f"{API}/projects", json={"name": name}).json()["id"]
        for name in ("undo-left", "undo-added")
    )

    def write(session, picture_id, project_ids, main):
        for row in session.exec(
            select(PictureProjectMember).where(
                PictureProjectMember.picture_id == picture_id
            )
        ).all():
            session.delete(row)
        session.flush()
        for project_id in project_ids:
            session.add(
                PictureProjectMember(project_id=project_id, picture_id=picture_id)
            )
        session.get(Picture, picture_id).project_id = main
        session.commit()

    def read(session, picture_id):
        members = session.exec(
            select(PictureProjectMember.project_id).where(
                PictureProjectMember.picture_id == picture_id
            )
        ).all()
        return sorted(members), session.get(Picture, picture_id).project_id

    # (projects, main) before the edit, the edit, after the unrecorded change,
    # and after the undo.
    cases = (
        (([first], first), ("add", second), ([second], second), ([], None)),
        (([first, second], second), ("add", first), ([first], first), ([first], first)),
        (([first, second], first), ("remove", second), ([], None), ([second], second)),
    )
    for before, (mode, project_id), since, undone in cases:
        picture_id = _upload(client)
        server.vault.db.run_task(write, picture_id, *before)
        resp = client.patch(
            f"{API}/pictures/project",
            json={"picture_ids": [picture_id], "project_id": project_id, "mode": mode},
        )
        assert resp.status_code == 200, resp.text
        server.vault.db.run_task(write, picture_id, *since)

        assert client.post(f"{API}/operations/undo").status_code == 200
        assert server.vault.db.run_task(read, picture_id) == undone, mode


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def test_list_filters_and_rejects_a_bad_status(client, server):
    picture_id = _upload(client)
    client.post(f"{API}/pictures/{picture_id}/tags", json={"tag": "sunset"})

    assert (
        client.get(f"{API}/operations", params={"status": "bogus"}).status_code == 400
    )

    applied = client.get(f"{API}/operations", params={"status": "applied"}).json()
    assert len(applied) == 1
    # The list omits the (potentially huge) before/after payloads.
    assert "before" not in applied[0]

    assert client.get(f"{API}/operations", params={"op_type": "nope"}).json() == []


def test_get_unknown_operation_is_404(client, server):
    assert client.get(f"{API}/operations/999999").status_code == 404
    assert client.post(f"{API}/operations/999999/undo").status_code == 409


def test_every_operations_route_is_declared_owner_only():
    """Both-direction authz record: the gate, not a handler, guards these.

    Arithmetic completeness - every mounted /operations route has a declaration
    and every declaration is OWNER_ONLY. The positive direction (the owner
    reaches them) is exercised by every other test in this module.
    """
    from pixlstash.authz.policy import AccessPolicy
    from pixlstash.authz.registry import ROUTE_POLICIES

    declared = {
        (method, path): policy
        for (method, path), policy in ROUTE_POLICIES.items()
        if path.startswith("/api/v1/operations")
    }
    assert set(declared) == {
        ("GET", "/api/v1/operations"),
        ("GET", "/api/v1/operations/undo-state"),
        ("GET", "/api/v1/operations/{operation_id}"),
        ("GET", "/api/v1/operations/{operation_id}/pictures"),
        ("POST", "/api/v1/operations/undo"),
        ("POST", "/api/v1/operations/redo"),
        ("POST", "/api/v1/operations/{operation_id}/undo"),
        ("POST", "/api/v1/operations/batches/{batch_id}/undo"),
    }
    assert all(policy.policy is AccessPolicy.OWNER_ONLY for policy in declared.values())


def test_operations_routes_have_no_inline_authz_check():
    """§16.1: the gate owns object authorization; handlers carry none."""
    import inspect

    from pixlstash.routes import operations as operations_routes

    source = inspect.getsource(operations_routes)
    for forbidden in (
        "enforce_picture_scope",
        "require_unscoped_owner",
        "fetch_scope_allowed_picture_ids",
        "token_scope",
    ):
        assert forbidden not in source, (
            f"{forbidden} is an inline authz check; the AuthzGate owns "
            "authorization for these routes (docs/backend_architecture.md §16.1)"
        )


# ── post-restore hooks ────────────────────────────────────────────────────────


def _register_recording_hook(op_type):
    """Register a hook that records its calls, and return the call list.

    The registry is module-global, so the hook is removed again by the caller's
    ``finally`` to keep tests independent.
    """
    calls = []

    def _hook(session, operations, direction):
        calls.append((direction, sorted(int(op.id) for op in operations)))

    operation_log_service.register_post_restore_hook(op_type, _hook)
    return calls


def test_a_post_restore_hook_runs_once_per_restore_with_its_whole_batch(client, server):
    """The generic seam a feature uses to reopen what an operation also decided.

    An operation can change state the recorded picture facets do not cover (the
    v1.9 duplicate verdict is the first). Without a hook, undo restored the
    pictures and left that decision standing. The contract asserted here is what
    the feature relies on: called once per restore, with **every** operation of
    its own op_type, with the direction, and never for a foreign op_type.
    """
    try:
        calls = _register_recording_hook("test.hooked")
        other = _register_recording_hook("test.unhooked")
        ids = [_upload(client) for _ in range(2)]
        batch_id = operation_log_service.new_batch_id()

        def _tag_one(session, picture_id, tag):
            session.add(Tag(picture_id=picture_id, tag=tag))
            session.flush()

        for picture_id in ids:
            operation_log_service.run_recorded_metadata_task(
                server.vault,
                _tag_one,
                picture_id,
                "hooked",
                op_type="test.hooked",
                picture_ids=[picture_id],
                batch_id=batch_id,
                summary="Hooked",
            )
        recorded = sorted(op["id"] for op in _operations(server, batch_id=batch_id))
        assert len(recorded) == 2
        assert calls == [], "recording must not fire a restore hook"

        assert client.post(f"{API}/operations/undo").status_code == 200
        assert calls == [("undo", recorded)], calls

        assert client.post(f"{API}/operations/redo").status_code == 200
        assert calls == [("undo", recorded), ("redo", recorded)], calls

        # A hook registered for a different op_type never saw any of it.
        assert other == []
    finally:
        operation_log_service._POST_RESTORE_HOOKS.pop("test.hooked", None)
        operation_log_service._POST_RESTORE_HOOKS.pop("test.unhooked", None)


def test_a_failing_post_restore_hook_aborts_the_whole_undo(client, server):
    """The hook runs inside the restore's transaction, so it fails closed.

    A hook that could fail *after* the state was committed would leave the
    pictures restored and the feature's own state stale - exactly the split the
    hook exists to prevent.
    """
    try:

        def _boom(session, operations, direction):
            raise RuntimeError("hook refused")

        operation_log_service.register_post_restore_hook("test.failing", _boom)
        picture_id = _upload(client)

        def _tag_one(session, pid, tag):
            session.add(Tag(picture_id=pid, tag=tag))
            session.flush()

        operation_log_service.run_recorded_metadata_task(
            server.vault,
            _tag_one,
            picture_id,
            "kept",
            op_type="test.failing",
            picture_ids=[picture_id],
            summary="Failing",
        )
        assert _tags(server, picture_id) == ["kept"]

        # The TestClient re-raises an unhandled server exception rather than
        # turning it into a 500, so the refusal surfaces here.
        with pytest.raises(RuntimeError, match="hook refused"):
            client.post(f"{API}/operations/undo")
        # Nothing was written: the tag is still there and the operation is still
        # applied, so the user can retry rather than being left half-undone.
        assert _tags(server, picture_id) == ["kept"]
        assert [op["status"] for op in _operations(server, op_type="test.failing")] == [
            "applied"
        ]
    finally:
        operation_log_service._POST_RESTORE_HOOKS.pop("test.failing", None)


def test_a_server_minted_batch_id_is_namespaced():
    """M1: an un-namespaced id is indistinguishable from a client-supplied one."""
    assert operation_log_service.new_batch_id().startswith(
        operation_log_service.SERVER_BATCH_ID_PREFIX
    )
    assert operation_log_service.new_batch_id() != operation_log_service.new_batch_id()


def test_bulk_tag_remove_is_one_undo_step_over_the_whole_selection(client, server):
    """#3323: the rail's × reaches every selected picture in one request.

    Only pictures carrying the tag change; a locked one is skipped and listed;
    each removal records the human NEG; one Ctrl+Z puts every tag back and
    clears the NEGs with it.
    """
    carrying = [_upload(client), _upload(client)]
    other = _upload(client)
    frozen = _upload(client)
    for pid in [*carrying, frozen]:
        client.post(f"{API}/pictures/{pid}/tags", json={"tag": "output"})
    client.post(f"{API}/pictures/{other}/tags", json={"tag": "portrait"})
    _lock_picture(server, frozen, name="frozen-bulk-remove")

    resp = client.post(
        f"{API}/pictures/tags/bulk_remove",
        json={"picture_ids": [*carrying, other, frozen], "tag": "output"},
        headers={"X-Operation-Batch-Id": "cli-bulk-remove-1"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == 2
    assert body["picture_ids"] == sorted(carrying)
    assert body["skipped_locked"] == [frozen]
    for pid in carrying:
        assert _tags(server, pid) == []
        assert _prediction(server, pid, "output")["label_state"] == "NEG"
    assert _tags(server, other) == ["portrait"]
    assert _tags(server, frozen) == ["output"]

    recorded = _operations(server, op_type="pictures.tags.bulk_remove")
    assert len(recorded) == 1
    assert recorded[0]["batch_id"] == "cli-bulk-remove-1"
    assert recorded[0]["summary"] == "Removed tag 'output' from 2 pictures"

    assert client.post(f"{API}/operations/undo").status_code == 200
    for pid in carrying:
        assert _tags(server, pid) == ["output"]
        assert _prediction(server, pid, "output") is None

    # The pending-retag sentinel is bookkeeping, never removed in bulk.
    refused = client.post(
        f"{API}/pictures/tags/bulk_remove",
        json={"picture_ids": carrying, "tag": "__tag"},
    )
    assert refused.status_code == 400, refused.text


def test_bulk_tag_add_is_one_undo_step_over_the_whole_selection(client, server):
    """Adding a tag to a selection is one request and one Ctrl+Z.

    Only pictures lacking the tag change; a locked one is skipped and listed;
    one undo takes the tag off every picture that gained it.
    """
    lacking = [_upload(client), _upload(client)]
    carrier = _upload(client)
    frozen = _upload(client)
    client.post(f"{API}/pictures/{carrier}/tags", json={"tag": "output"})
    _lock_picture(server, frozen, name="frozen-bulk-add")

    resp = client.post(
        f"{API}/pictures/tags/bulk_add",
        json={"picture_ids": [*lacking, carrier, frozen], "tag": "output"},
        headers={"X-Operation-Batch-Id": "cli-bulk-add-1"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == 2
    assert body["picture_ids"] == sorted(lacking)
    assert body["skipped_locked"] == [frozen]
    for pid in [*lacking, carrier]:
        assert _tags(server, pid) == ["output"]
    assert _tags(server, frozen) == []

    recorded = _operations(server, op_type="pictures.tags.bulk_add")
    assert len(recorded) == 1
    assert recorded[0]["batch_id"] == "cli-bulk-add-1"
    assert recorded[0]["summary"] == "Added tag 'output' to 2 pictures"

    assert client.post(f"{API}/operations/undo").status_code == 200
    for pid in lacking:
        assert _tags(server, pid) == []
    assert _tags(server, carrier) == ["output"]

    refused = client.post(
        f"{API}/pictures/tags/bulk_add",
        json={"picture_ids": lacking, "tag": "__tag"},
    )
    assert refused.status_code == 400, refused.text


def test_tag_summary_counts_past_the_bulk_fetch_cap(client, server):
    """The rail's coverage over a large selection: no 200-id cap, no sentinels."""
    a, b = _upload(client), _upload(client)
    client.post(f"{API}/pictures/{a}/tags", json={"tag": "output"})
    client.post(f"{API}/pictures/{b}/tags", json={"tag": "output"})
    client.post(f"{API}/pictures/{b}/tags", json={"tag": "night"})
    # Over 200 ids, most of them unknown: the summary must still see a and b.
    padding = list(range(10_000_000, 10_000_250))

    resp = client.post(
        f"{API}/pictures/tags/summary", json={"picture_ids": [*padding, a, b]}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 252
    counts = {t["tag"]: t["count"] for t in body["tags"]}
    assert counts == {"output": 2, "night": 1}


def test_a_damaged_operation_is_not_written_to_the_log(caplog):
    """An undo row holds descriptions, so only the size of a damaged one is logged."""
    damaged = '{"1": {"description": "a very private note'
    operation = Operation(op_type="test.damaged", before_state=damaged)

    with caplog.at_level(
        logging.DEBUG, logger="pixlstash.services.operation_log_service"
    ):
        data = operation_log_service.serialize(operation, include_state=True)

    assert data["before"] == {}
    assert f"Payload length: {len(damaged)}" in caplog.text
    assert "a very private note" not in caplog.text


def test_undo_reaches_past_the_bound_variable_limit():
    """A step over more pictures than SQLite binds per query is undone whole."""
    limit, count = 50, 60
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    moved = list(range(1, count + 1))
    covers = [pid + count for pid in moved]
    with Session(engine) as session:
        for pid, cover in zip(moved, covers):
            session.add(PictureStack(id=pid))
            session.flush()
            session.add(
                Picture(id=pid, stack_id=pid, stack_position=1, deleted=True),
            )
            session.add(Picture(id=cover, stack_id=pid, stack_position=0))
            session.flush()

        def _state(deleted):
            return json.dumps(
                {
                    str(pid): {
                        "deleted": {"deleted": deleted, "deleted_at": None},
                        "stack": {
                            "id": pid,
                            "name": None,
                            "position": 1,
                            "resequence": [pid],
                        },
                    }
                    for pid in moved
                }
            )

        move = Operation(
            op_type="scrapheap",
            target_type="picture",
            target_ids=json.dumps(moved),
            before_state=_state(False),
            after_state=_state(True),
        )
        later = Operation(
            op_type="score", target_type="picture", target_ids=json.dumps([1])
        )
        session.add(move)
        session.flush()
        session.add(later)
        session.commit()
        # Only now: one new picture row alone binds more values than this.
        session.connection().connection.driver_connection.setlimit(
            sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit
        )

        refusal = operation_log_service._not_latest_error(session, [move], later)
        assert refusal.detail["scrapheap_picture_ids"] == moved

        touched, _facets, lifecycle = operation_log_service._restore(
            session, [move], to_before=True
        )
        session.commit()
        assert lifecycle["restored"] == moved
        assert lifecycle["stack_siblings"] == covers
        assert set(moved) <= set(touched)
        assert (
            session.exec(select(Picture.id).where(Picture.deleted.is_(True))).all()
            == []
        )
    engine.dispose()
