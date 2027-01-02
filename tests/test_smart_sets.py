"""Smart picture sets (#2148): sets whose members come from a saved filter.

One server for the module. Every test makes its own pictures and sets and
asserts on their ids, and each rule names a tag no other test uses, so what
earlier tests left behind does not matter. Background workers are off so no
tagger rewrites the seeded tags; the refresh is called directly, except in the
tests of when a library event schedules it.
"""

import contextlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, inspect
from sqlmodel import Session, SQLModel, create_engine, select

from pixlstash.database import DBPriority
from pixlstash.db_models import (
    Face,
    Operation,
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    PictureStack,
    Project,
    Tag,
)
from pixlstash.event_types import EventType
from pixlstash.routes import picture_sets
from pixlstash.server import Server
from pixlstash.services.project_membership_service import set_picture_set_projects
from pixlstash.services.restore import resource_restore
from pixlstash.services.set_lock_service import set_change_lock
from pixlstash.services.smart_sets import (
    SmartFilterError,
    apply_members_in_session,
    new_smart,
    normalise_filter,
)
from pixlstash.utils.service import smart_set_refresher
from pixlstash.utils.service.filter_helpers import narrow_project_fields
from pixlstash.utils.service.smart_set_refresher import refresh_smart_sets


@pytest.fixture(scope="module")
def env():
    with tempfile.TemporaryDirectory() as temp_dir:
        os.makedirs(os.path.join(temp_dir, "images"), exist_ok=True)
        config_path = os.path.join(temp_dir, "server-config.json")
        with open(config_path, "w") as f:
            json.dump({"port": 8000, "disable_background_workers": True}, f)
        with Server(config_path) as server:
            client = TestClient(server.api)
            r = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert r.status_code == 200, r.text
            yield server, client


@pytest.fixture
def no_timed_refresh(env, monkeypatch):
    """Only the test itself refreshes.

    The module's refresher runs passes of its own, in whichever library is open
    when its timer fires, and that can be the event of an earlier test. Keep it
    out: no new events reach it, a pending pass is dropped, a running one ends.
    The next event after the test schedules a pass as usual.
    """
    server, _ = env
    refresher = server.smart_set_refresher
    monkeypatch.setattr(server, "smart_set_refresher", None)
    deadline = time.monotonic() + 10
    while True:
        with refresher._lock:
            if refresher._timer is not None:
                refresher._timer.cancel()
                refresher._timer = None
            refresher._rerun = False
            if not refresher._running:
                break
        assert time.monotonic() < deadline, "the module's refresh pass never ended"
        time.sleep(0.01)


def _pictures(server, tag, scores):
    """One picture per score, each tagged ``tag``; their ids in order."""

    def insert(session):
        ids = []
        for score in scores:
            token = uuid.uuid4().hex
            pic = Picture(
                file_path=f"/tmp/pixlstash-smart-test/{token}.png",
                format="png",
                width=64,
                height=64,
                pixel_sha=token,
                score=score,
            )
            session.add(pic)
            session.flush()
            session.add(Tag(picture_id=pic.id, tag=tag))
            ids.append(int(pic.id))
        session.commit()
        return ids

    return server.vault.db.run_task(insert)


def _set_score(server, picture_id, score):
    def write(session):
        session.get(Picture, picture_id).score = score
        session.commit()

    server.vault.db.run_task(write)


def _stack(server, *picture_ids):
    """Stack the pictures in the database: the route also evens out their
    projects and sets."""

    def write(session):
        stack = PictureStack()
        session.add(stack)
        session.flush()
        for picture_id in picture_ids:
            session.get(Picture, picture_id).stack_id = stack.id
        session.commit()

    server.vault.db.run_task(write)


def _smart(client, name, query, **extra):
    r = client.post(
        "/picture_sets", json={"name": name, "smart_filter": query, **extra}
    )
    assert r.status_code == 200, r.text
    return r.json()["picture_set"]["id"]


def _members(client, set_id, **params):
    r = client.get(f"/picture_sets/{set_id}/members", params=params)
    assert r.status_code == 200, r.text
    return set(r.json()["picture_ids"])


def _row(client, set_id):
    return next(s for s in client.get("/picture_sets").json() if s["id"] == set_id)


def _refresh(server, caplog, set_id):
    """Refresh one smart set; a write that raised and was logged fails the test."""
    with caplog.at_level(logging.WARNING, logger=smart_set_refresher.__name__):
        refresh_smart_sets(server, [set_id])
    failed = f"Smart set {set_id} was not refreshed"
    assert not [r for r in caplog.records if r.getMessage().startswith(failed)]


def test_the_rule_keeps_only_what_says_which_pictures():
    stored = normalise_filter(
        "tag=portrait&min_score=4&sort=DATE&descending=true&fields=grid"
        "&project_id=3&apply_tag_filter=true&query=cat&only_deleted=true"
    )
    assert stored == "tag=portrait&min_score=4"
    for nothing in ("", "sort=DATE&fields=grid", "project_id=2"):
        with pytest.raises(SmartFilterError):
            normalise_filter(nothing)


@pytest.mark.parametrize(
    ("bad", "refusal"),
    [
        ("favourite=maybe", "Invalid boolean 'maybe'"),
        ("unscored=%201", "Invalid boolean ' 1'"),
        ("min_score=high", "Invalid min_score"),
        ("max_score=4.5", "Invalid max_score"),
        ("inbox=soon", "Invalid inbox"),
        ("inbox=7d&character_id=3&face_cluster=1", "needs one person's character_id"),
        ("set_mode=maybe", "Invalid set_mode"),
        ("tag_confidence_above=hat", "Invalid tag confidence 'hat'"),
        ("tag_confidence_below=hat%3A1.5", "Invalid tag confidence 'hat:1.5'"),
        ("character_id=3&face_cluster=x", "Invalid face_cluster 'x'"),
        ("character_id=3&face_cluster=0", "face_cluster counts from 1"),
        (
            "character_id=3&face_cluster=1&face_cluster_threshold=2",
            "face_cluster counts from 1",
        ),
        ("face_cluster=1", "needs one person's character_id"),
        ("character_id=%C2%B3&face_cluster=1", "needs one person's character_id"),
        pytest.param(
            f"character_id={'1' * 5000}&face_cluster=1",
            "needs one person's character_id",
            id="character_id-5000-digits",
        ),
        (f"character_ids={2**63}", "Invalid character_ids"),
        ("character_ids=1_0", "Invalid character_ids"),
    ],
)
def test_a_rule_holding_a_value_the_listing_refuses_is_not_saved(bad, refusal):
    """Saved, it would fail every refresh, with only a warning logged. Each is
    refused for its own value, not for another key in the rule."""
    with pytest.raises(SmartFilterError, match=re.escape(refusal)):
        normalise_filter(f"tag=portrait&{bad}")


def test_a_rule_keeps_the_values_the_grid_sends():
    rule = (
        "tag=portrait&favourite=1&unscored=1&min_score=2&max_score=4"
        "&inbox=7d&set_ids=3&set_ids=4&set_mode=intersection"
        "&tag_confidence_above=hat%3A0.80"
    )
    assert normalise_filter(rule) == rule
    cluster = "character_id=3&face_cluster=2&face_cluster_threshold=0.55"
    assert normalise_filter(cluster) == cluster


def test_a_smart_set_holds_what_its_filter_matches_and_follows_it(env):
    server, client = env
    low, high, top = _pictures(server, "smart-follow", [2, 4, 5])
    set_id = _smart(
        client,
        "Best follow",
        "tag=smart-follow&min_score=4&sort=DATE",
        smart_summary="Tag smart-follow · Score 4+",
    )

    assert _members(client, set_id) == {high, top}
    row = _row(client, set_id)
    assert row["picture_count"] == 2
    assert row["smart"]["filter"] == "tag=smart-follow&min_score=4"
    assert row["smart"]["summary"] == "Tag smart-follow · Score 4+"
    assert row["smart"]["custom"] is False

    _set_score(server, low, 5)
    _set_score(server, top, 1)
    refresh_smart_sets(server)
    assert _members(client, set_id) == {low, high}


def test_an_empty_filter_is_refused(env):
    _, client = env
    r = client.post(
        "/picture_sets", json={"name": "Nothing", "smart_filter": "sort=DATE"}
    )
    assert r.status_code == 400, r.text


def test_a_rule_reads_no_column_but_the_id(env):
    """A rule can match the whole library, and a refresh repeats it every time.
    "No character" is listed by its own finder, so it is read too."""
    server, _ = env
    ids = set(_pictures(server, "smart-id-only", [3, 4]))
    caller = threading.get_ident()
    read = set()

    def record(picture, _context):
        # Background tasks load pictures of their own.
        if threading.get_ident() == caller:
            read.update(Picture.scalar_fields() - inspect(picture).unloaded)

    event.listen(Picture, "load", record)
    try:
        for rule in ("tag=smart-id-only", "tag=smart-id-only&character_id=UNASSIGNED"):
            assert smart_set_refresher.rule_picture_ids(server, rule, []) == ids
    finally:
        event.remove(Picture, "load", record)
    assert read <= {"id"}


def test_the_owners_edits_win_until_reset(env):
    server, client = env
    a, b, outsider = _pictures(server, "smart-edits", [5, 5, 1])
    set_id = _smart(client, "Edited", "tag=smart-edits&min_score=4")
    assert _members(client, set_id) == {a, b}

    assert client.delete(f"/picture_sets/{set_id}/members/{a}").status_code == 200
    r = client.post(f"/picture_sets/{set_id}/members", json={"picture_ids": [outsider]})
    assert r.status_code == 200, r.text
    refresh_smart_sets(server)
    # Taken out stays out, put in stays in, though the filter says otherwise.
    assert _members(client, set_id) == {b, outsider}
    assert _row(client, set_id)["smart"]["custom"] is True

    # A rule row (b, never touched by hand) leaves when the filter stops
    # matching it.
    _set_score(server, b, 1)
    refresh_smart_sets(server)
    assert _members(client, set_id) == {outsider}

    r = client.patch(f"/picture_sets/{set_id}", json={"smart_reset": True})
    assert r.status_code == 200, r.text
    assert _members(client, set_id) == {a}
    assert _row(client, set_id)["smart"]["custom"] is False


def test_adding_a_picture_the_filter_holds_makes_it_the_owners(env):
    server, client = env
    a, b = _pictures(server, "smart-claim", [5, 5])
    set_id = _smart(client, "Claimed", "tag=smart-claim&min_score=4")
    r = client.post(f"/picture_sets/{set_id}/members", json={"picture_ids": [a]})
    assert r.status_code == 200, r.text
    _set_score(server, a, 1)
    _set_score(server, b, 1)
    refresh_smart_sets(server)
    assert _members(client, set_id) == {a}


@contextlib.contextmanager
def _member_rows_loaded(set_id):
    """The pictures whose member row of this set is loaded as an object."""
    loaded = []

    def record(member, _context):
        if member.set_id == set_id:
            loaded.append(int(member.picture_id))

    event.listen(PictureSetMember, "load", record)
    try:
        yield loaded
    finally:
        event.remove(PictureSetMember, "load", record)


@pytest.mark.parametrize("size", [20, 200])
def test_a_refresh_loads_only_the_member_rows_near_a_change(env, caplog, size):
    """Its cost follows what changed, not the size of the set."""
    server, client = env
    tag = f"smart-rows-{size}"
    leaves, owned, joins, *_ = pictures = _pictures(
        server, tag, [5, 5, 1] + [5] * (size - 2)
    )
    set_id = _smart(client, tag, f"tag={tag}&min_score=4")
    r = client.post(f"/picture_sets/{set_id}/members", json={"picture_ids": [owned]})
    assert r.status_code == 200, r.text
    held = set(pictures) - {joins}
    assert _members(client, set_id) == held

    with _member_rows_loaded(set_id) as loaded:
        _refresh(server, caplog, set_id)
    assert loaded == []
    assert _members(client, set_id) == held

    with _member_rows_loaded(set_id) as loaded:
        _set_score(server, leaves, 1)
        _set_score(server, owned, 1)
        _set_score(server, joins, 5)
        _refresh(server, caplog, set_id)
    # The owner's row is between the two that change.
    assert loaded == [leaves, owned]
    # It stays, though the rule no longer matches it.
    assert _members(client, set_id) == held - {leaves} | {joins}


def test_a_refresh_writes_only_when_a_picture_joins_or_leaves(env, monkeypatch, caplog):
    """A write holds up every other save, and most refreshes change nothing."""
    server, client = env
    a, b = _pictures(server, "smart-no-write", [5, 1])
    set_id = _smart(client, "No write", "tag=smart-no-write&min_score=4")
    run_task = server.vault.db.run_task
    writes = []

    def recorded(func, *args, **kwargs):
        if func is apply_members_in_session and args[0] == set_id:
            writes.append(set_id)
        return run_task(func, *args, **kwargs)

    monkeypatch.setattr(server.vault.db, "run_task", recorded)
    _refresh(server, caplog, set_id)
    assert writes == []
    assert _members(client, set_id) == {a}

    _set_score(server, b, 5)
    _refresh(server, caplog, set_id)
    assert writes == [set_id]
    assert _members(client, set_id) == {a, b}


@pytest.mark.parametrize(("size", "by_id"), [(20, False), (200, True)])
def test_the_write_of_a_refresh_looks_up_only_what_changed(
    env, monkeypatch, no_timed_refresh, caplog, size, by_id
):
    """Its cost follows what changed, not the size of the set. A few rows are read
    as a range for less than a lookup costs."""
    server, client = env
    tag = f"smart-write-{size}"
    leaves, *others, joins = _pictures(server, tag, [5] * (size - 1) + [1])
    set_id = _smart(client, tag, f"tag={tag}&min_score=4")
    looked_up = set()

    def record(_conn, _cursor, statement, parameters, _context, executemany):
        if statement.startswith("INSERT INTO _pixlstash_"):
            looked_up.update(
                p[0] for p in (parameters if executemany else [parameters])
            )

    write = smart_set_refresher.apply_members_in_session

    def recorded(session, *args):
        connection = session.connection()
        event.listen(connection, "before_cursor_execute", record)
        try:
            return write(session, *args)
        finally:
            event.remove(connection, "before_cursor_execute", record)

    monkeypatch.setattr(smart_set_refresher, "apply_members_in_session", recorded)
    _set_score(server, leaves, 1)
    _set_score(server, joins, 5)
    _refresh(server, caplog, set_id)
    assert looked_up == ({leaves, joins} if by_id else set())
    assert _members(client, set_id) == {joins, *others}


@pytest.mark.parametrize(("leave", "rows_read"), [(2, 2), (40, 60)])
def test_the_write_of_a_refresh_reads_the_rows_the_cheaper_way(
    env, no_timed_refresh, caplog, leave, rows_read
):
    """Each by its id when few change, all from the first to the last when that is
    most of the set."""
    server, client = env
    tag = f"smart-cheaper-{leave}"
    first, *others, last = _pictures(server, tag, [5] * 60)
    set_id = _smart(client, tag, f"tag={tag}&min_score=4")
    leaving = {first, last, *others[: leave - 2]}
    for pid in leaving:
        _set_score(server, pid, 1)
    with _member_rows_loaded(set_id) as loaded:
        _refresh(server, caplog, set_id)
    assert len(loaded) == rows_read
    assert _members(client, set_id) == set(others) - leaving


def _join_in_project(joining, in_project, unrelated=0):
    """Write that a stack's pictures join a set in a project.

    ``joining`` pictures are one stack, of which the last ``in_project`` are in
    the project, and so are ``unrelated`` pictures of another stack. Returns how
    many pictures joined and the SQLite steps that took.
    """
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        project, stack, other = Project(name="Project"), PictureStack(), PictureStack()
        picture_set = PictureSet(name="Set", smart=new_smart("min_score=4"))
        session.add_all([project, stack, other, picture_set])
        session.flush()
        others = [
            Picture(file_path=f"other{i}.png", stack_id=other.id)
            for i in range(unrelated)
        ]
        stacked = [
            Picture(file_path=f"{i}.png", stack_id=stack.id) for i in range(joining)
        ]
        session.add_all(others + stacked)
        session.flush()
        session.add_all(
            PictureProjectMember(picture_id=p.id, project_id=project.id)
            for p in others + stacked[joining - in_project :]
        )
        set_picture_set_projects(session, picture_set, [project.id])
        session.commit()
        ids, set_id, project_id = [p.id for p in stacked], picture_set.id, project.id
        steps = []
        connection = session.connection().connection.driver_connection
        connection.set_progress_handler(lambda: steps.append(1), 1)
        joined = apply_members_in_session(
            session, set_id, ids, [], set(ids), [project_id]
        )
        connection.set_progress_handler(None, 1)
    return len(joined), len(steps)


@pytest.mark.parametrize("joining", [1, 2])
def test_joining_a_set_does_not_read_its_whole_project(joining):
    """Of two pictures, the first joins for the other one of its stack."""
    joined, steps = _join_in_project(joining, in_project=1, unrelated=20)
    larger_joined, larger_steps = _join_in_project(joining, in_project=1, unrelated=200)
    assert joined == larger_joined == joining
    assert larger_steps == steps


def test_joining_a_set_costs_no_more_for_each_picture_of_a_larger_stack():
    """Each picture of the stack may join for the one that is in the project, so
    that one is looked for once, not once for each picture."""
    joined, steps = _join_in_project(joining=20, in_project=1)
    larger_joined, larger_steps = _join_in_project(joining=200, in_project=1)
    assert (joined, larger_joined) == (20, 200)
    assert larger_steps < 11 * steps


def test_adding_by_hand_loads_only_the_rows_it_claims(env):
    server, client = env
    claimed, *others = _pictures(server, "smart-claim-rows", [5] * 20)
    set_id = _smart(client, "Claim rows", "tag=smart-claim-rows&min_score=4")

    with _member_rows_loaded(set_id) as loaded:
        r = client.post(
            f"/picture_sets/{set_id}/members", json={"picture_ids": [claimed]}
        )
    assert r.status_code == 200, r.text
    assert set(loaded) == {claimed}

    def owners(session):
        return set(
            session.exec(
                select(PictureSetMember.picture_id).where(
                    PictureSetMember.set_id == set_id,
                    PictureSetMember.smart_auto.is_(False),
                )
            ).all()
        )

    assert server.vault.db.run_task(owners) == {claimed}
    assert _members(client, set_id) == {claimed, *others}


def test_replacing_members_keeps_the_filters_rows_the_filters(env):
    server, client = env
    a, b = _pictures(server, "smart-replace", [5, 5])
    set_id = _smart(client, "Replaced", "tag=smart-replace&min_score=4")
    r = client.put(f"/picture_sets/{set_id}/members", json={"picture_ids": [a, b]})
    assert r.status_code == 200, r.text
    assert _row(client, set_id)["smart"]["custom"] is False
    _set_score(server, a, 1)
    refresh_smart_sets(server)
    assert _members(client, set_id) == {b}


def test_reset_leaves_an_ordinary_set_alone(env):
    server, client = env
    (a,) = _pictures(server, "smart-ordinary", [5])
    r = client.post("/picture_sets", json={"name": "Ordinary"})
    set_id = r.json()["picture_set"]["id"]
    client.post(f"/picture_sets/{set_id}/members", json={"picture_ids": [a]})
    r = client.patch(f"/picture_sets/{set_id}", json={"smart_reset": True})
    assert r.status_code == 200, r.text
    assert _members(client, set_id) == {a}


def test_a_smart_set_follows_a_smart_set_its_filter_names(env):
    server, client = env
    a, b = _pictures(server, "smart-chain", [5, 1])
    inner = _smart(client, "Inner", "tag=smart-chain&min_score=4")
    outer = _smart(client, "Outer", f"set_id={inner}")
    assert _members(client, outer) == {a}
    _set_score(server, b, 5)
    # Refreshing the inner set alone (what a PATCH of it does) reaches the
    # outer one too, on a second pass.
    refresh_smart_sets(server, [inner])
    assert _members(client, inner) == {a, b}
    assert _members(client, outer) == {a, b}


def test_a_refresh_runs_a_rule_once_when_no_member_can_change_it(
    env, monkeypatch, no_timed_refresh
):
    """Every rule run is a listing, and a pass that changed a set is followed
    by another."""
    server, client = env
    (a,) = _pictures(server, "smart-once", [1])
    rule = "tag=smart-once&min_score=4"
    set_id = _smart(client, "Once", rule)
    evaluate = smart_set_refresher.rule_picture_ids
    runs = []

    def recorded(server_, query, project_ids):
        runs.append(query)
        return evaluate(server_, query, project_ids)

    monkeypatch.setattr(smart_set_refresher, "rule_picture_ids", recorded)
    _set_score(server, a, 5)
    refresh_smart_sets(server)
    assert _members(client, set_id) == {a}
    assert runs.count(rule) == 1


@pytest.mark.parametrize(
    ("rule", "names"),
    [("character_id=UNASSIGNED", "set_id"), ("inbox=all", "set_ids")],
)
def test_a_rule_that_reads_members_follows_a_set_refreshed_after_it(env, rule, names):
    """A picture that joins a later set is in a set now, so it leaves the set of
    unassigned pictures, and with that the set whose rule names that one."""
    server, client = env
    tag = f"smart-later-{uuid.uuid4().hex}"
    (a,) = _pictures(server, tag, [1])
    matches = f"tag={tag}&min_score=4"
    unassigned = _smart(client, "Unassigned", f"{matches}&{rule}")
    named = _smart(client, "Its pictures", f"{matches}&{names}={unassigned}")
    later = _smart(client, "Later", matches)

    _set_score(server, a, 5)
    refresh_smart_sets(server)
    assert _members(client, later) == {a}
    assert _members(client, unassigned) == set()
    assert _members(client, named) == set()


def test_a_set_follows_a_picture_that_a_later_set_brings_into_its_project(env):
    """A picture joins a set with its whole stack, and the set's projects with
    it: a rule matched in one of those projects can match more after that."""
    server, client = env
    (scored,) = _pictures(server, "smart-brings", [1])
    (mate,) = _pictures(server, "smart-brought", [1])
    project = client.post("/projects", json={"name": "Brought"}).json()["id"]
    r = client.patch(
        "/pictures/project", json={"picture_ids": [scored], "project_id": project}
    )
    assert r.status_code == 200, r.text
    follows = _smart(client, "Follows", "tag=smart-brought", project_ids=[project])
    brings = _smart(
        client, "Brings", "tag=smart-brings&min_score=4", project_ids=[project]
    )

    _stack(server, scored, mate)
    _set_score(server, scored, 5)
    refresh_smart_sets(server)
    assert _members(client, brings) == {scored, mate}
    assert _members(client, follows) == {scored, mate}


def test_putting_back_a_removed_picture_lets_the_filter_keep_it(env):
    server, client = env
    (a,) = _pictures(server, "smart-putback", [5])
    set_id = _smart(client, "Put back", "tag=smart-putback")
    client.delete(f"/picture_sets/{set_id}/members/{a}")
    client.post(f"/picture_sets/{set_id}/members", json={"picture_ids": [a]})
    refresh_smart_sets(server)
    assert _members(client, set_id) == {a}
    assert _row(client, set_id)["smart"]["removed"] == []


def test_undoing_a_removal_gives_the_picture_back_to_the_rule(env):
    server, client = env
    (a,) = _pictures(server, "smart-undo-removal", [5])
    set_id = _smart(client, "Undo removal", "tag=smart-undo-removal&min_score=4")
    assert client.delete(f"/picture_sets/{set_id}/members/{a}").status_code == 200

    r = client.post("/operations/undo")
    assert r.status_code == 200, r.text
    assert _members(client, set_id) == {a}
    assert _row(client, set_id)["smart"]["removed"] == []
    assert _row(client, set_id)["smart"]["custom"] is False

    r = client.post("/operations/redo")
    assert r.status_code == 200, r.text
    assert _members(client, set_id) == set()
    assert _row(client, set_id)["smart"]["removed"] == [a]
    client.post("/operations/undo")

    # The row is the rule's again, so it leaves when the rule stops matching.
    _set_score(server, a, 1)
    refresh_smart_sets(server)
    assert _members(client, set_id) == set()


def test_undoing_a_hand_add_of_a_rule_row_gives_it_back_to_the_rule(env, monkeypatch):
    server, client = env
    (a,) = _pictures(server, "smart-undo-claim", [5])
    set_id = _smart(client, "Undo claim", "tag=smart-undo-claim&min_score=4")
    r = client.post(f"/picture_sets/{set_id}/members", json={"picture_ids": [a]})
    assert r.status_code == 200, r.text
    assert _row(client, set_id)["smart"]["custom"] is True

    r = client.post("/operations/undo")
    assert r.status_code == 200, r.text
    assert _row(client, set_id)["smart"]["custom"] is False
    _set_score(server, a, 1)
    refresh_smart_sets(server)
    assert _members(client, set_id) == set()

    # Redo puts back the owner's row the rule took out after the undo, and
    # tells the grid to draw the card's set tabs again.
    announced = []
    real_notify = server.vault.notify

    def _capture(event_type, data=None):
        if isinstance(data, dict) and data.get("fields") == ["set_ids"]:
            announced.append(data["picture_ids"])
        return real_notify(event_type, data)

    monkeypatch.setattr(server.vault, "notify", _capture)
    r = client.post("/operations/redo")
    assert r.status_code == 200, r.text
    assert _members(client, set_id) == {a}
    assert announced == [[a]]
    assert _row(client, set_id)["smart"]["custom"] is True


def test_undoing_a_claim_on_a_deleted_smart_set_says_it_was_skipped(env):
    server, client = env
    (a,) = _pictures(server, "smart-undo-gone", [5])
    set_id = _smart(client, "Undo gone", "tag=smart-undo-gone&min_score=4")
    r = client.post(f"/picture_sets/{set_id}/members", json={"picture_ids": [a]})
    assert r.status_code == 200, r.text
    assert client.delete(f"/picture_sets/{set_id}").status_code == 200

    r = client.post("/operations/undo")
    assert r.status_code == 200, r.text
    assert r.json()["skipped"] == [{"kind": "set", "count": 1, "target_ids": [set_id]}]
    assert r.json()["nothing_applied"] is True


def test_an_ordinary_set_is_not_recorded_as_a_smart_set(env):
    server, client = env
    (a,) = _pictures(server, "smart-plain-set", [5])
    r = client.post("/picture_sets", json={"name": "Plain"})
    assert r.status_code == 200, r.text
    set_id = r.json()["picture_set"]["id"]
    r = client.post(f"/picture_sets/{set_id}/members", json={"picture_ids": [a]})
    assert r.status_code == 200, r.text

    recorded = server.vault.db.run_task(
        lambda session: (
            session.exec(select(Operation).order_by(Operation.id.desc()))
            .first()
            .after_state
        )
    )
    assert json.loads(recorded) == {str(a): {"sets": [set_id]}}


def test_an_undo_leaves_a_smart_set_it_did_not_touch_alone(env):
    server, client = env
    (a,) = _pictures(server, "smart-undo-other", [5])
    claimed = _smart(client, "Undo claimed", "tag=smart-undo-other")
    r = client.post(f"/picture_sets/{claimed}/members", json={"picture_ids": [a]})
    assert r.status_code == 200, r.text
    # A rule row the refresh writes after the hand edit stays the rule's.
    other = _smart(client, "Undo other", "tag=smart-undo-other")
    assert _members(client, other) == {a}

    r = client.post("/operations/undo")
    assert r.status_code == 200, r.text
    assert _row(client, claimed)["smart"]["custom"] is False
    assert _row(client, other)["smart"]["custom"] is False


def test_a_locked_smart_set_is_a_snapshot(env):
    server, client = env
    a, b = _pictures(server, "smart-lock", [5, 2])
    set_id = _smart(client, "Frozen", "tag=smart-lock&min_score=4")
    assert (
        client.patch(f"/picture_sets/{set_id}", json={"locked": True}).status_code
        == 200
    )

    _set_score(server, b, 5)
    refresh_smart_sets(server)
    assert _members(client, set_id) == {a}
    r = client.patch(f"/picture_sets/{set_id}", json={"smart_reset": True})
    assert r.status_code == 200, r.text  # nothing to reset, so not an edit

    # Unlocking brings it up to date at once.
    assert (
        client.patch(f"/picture_sets/{set_id}", json={"locked": False}).status_code
        == 200
    )
    assert _members(client, set_id) == {a, b}


def test_a_locked_custom_set_refuses_a_reset(env):
    server, client = env
    a, b = _pictures(server, "smart-lockreset", [5, 5])
    set_id = _smart(client, "Frozen custom", "tag=smart-lockreset")
    client.delete(f"/picture_sets/{set_id}/members/{a}")
    client.patch(f"/picture_sets/{set_id}", json={"locked": True})
    r = client.patch(f"/picture_sets/{set_id}", json={"smart_reset": True})
    assert r.status_code == 423, r.text
    client.patch(f"/picture_sets/{set_id}", json={"locked": False})
    assert _members(client, set_id) == {b}


def test_a_stored_rule_the_listing_refuses_is_logged_once(env, caplog):
    """A rule saved before the listing refused one of its values fails every
    refresh the same way: one warning, without a traceback."""
    server, client = env
    [picture] = _pictures(server, "smart-refused", [5])
    set_id = _smart(client, "Refused", "tag=smart-refused")

    def store_refused_rule(session):
        picture_set = session.get(PictureSet, set_id)
        picture_set.smart = {
            **picture_set.smart,
            "filter": "tag=smart-refused&tag_confidence_below=hat%3A1.5",
        }
        session.commit()

    server.vault.db.run_task(store_refused_rule)
    with caplog.at_level(logging.WARNING, logger=smart_set_refresher.__name__):
        refresh_smart_sets(server, [set_id])
        refresh_smart_sets(server, [set_id])
    warnings = [r for r in caplog.records if r.name == smart_set_refresher.__name__]
    assert len(warnings) == 1
    assert warnings[0].exc_info is None
    assert _members(client, set_id) == {picture}


def test_a_rule_refused_again_after_a_refresh_succeeds_is_logged_again(env, caplog):
    server, client = env
    _pictures(server, "smart-refused-again", [5])
    accepted = "tag=smart-refused-again"
    refused = f"{accepted}&tag_confidence_below=hat%3A1.5"
    set_id = _smart(client, "Refused again", accepted)

    def store(rule):
        def write(session):
            picture_set = session.get(PictureSet, set_id)
            picture_set.smart = {**picture_set.smart, "filter": rule}
            session.commit()

        server.vault.db.run_task(write)

    with caplog.at_level(logging.WARNING, logger=smart_set_refresher.__name__):
        for rule in (refused, accepted, refused):
            store(rule)
            refresh_smart_sets(server, [set_id])
    warnings = [
        r.getMessage() for r in caplog.records if r.name == smart_set_refresher.__name__
    ]
    refusal = (
        f"Smart set {set_id} is not refreshed in library "
        f"{server.vault.library_uuid}: the listing refuses its filter {refused!r}:"
    )
    assert len(warnings) == 2
    assert all(warning.startswith(refusal) for warning in warnings)


def test_the_set_list_says_why_the_refresh_refused_a_stored_rule(env):
    """The owner sees why a smart set stopped changing: the listing's own
    refusal from the last refresh, gone once the rule is accepted again, and
    the save check's refusal for a rule no refresh has tried yet."""
    server, client = env
    accepted = "tag=smart-refused-list"
    refused = f"{accepted}&tag_confidence_below=hat%3A1.5"
    set_id = _smart(client, "Refused in the list", accepted)
    assert _row(client, set_id)["smart"]["refused"] is None

    def store(rule):
        def write(session):
            picture_set = session.get(PictureSet, set_id)
            picture_set.smart = {**picture_set.smart, "filter": rule}
            session.commit()

        server.vault.db.run_task(write)

    store(refused)
    refresh_smart_sets(server, [set_id])
    reason = _row(client, set_id)["smart"]["refused"]
    assert reason.startswith("Invalid tag confidence 'hat:1.5'")
    store(accepted)
    assert _row(client, set_id)["smart"]["refused"] is None
    store(refused)
    refresh_smart_sets(server, [set_id])
    store(accepted)
    refresh_smart_sets(server, [set_id])
    # As after a restart: no refresh has seen this rule, and it is refused.
    store(refused)
    assert _row(client, set_id)["smart"]["refused"].startswith(
        "Invalid tag confidence 'hat:1.5'"
    )


def test_a_refused_rule_is_logged_once_in_each_library(
    env, caplog, tmp_path, no_timed_refresh
):
    """Set ids start again in each library, so a set with the same id and rule
    in another library is another set: its refusal is logged there too, and
    each line names its library."""
    server, _ = env
    refused = "tag=smart-refused-library&tag_confidence_below=hat%3A1.5"

    def add_refused_set(session, set_id=None):
        picture_set = PictureSet(
            id=set_id,
            name="Refused in each library",
            smart={"filter": refused, "removed": []},
        )
        session.add(picture_set)
        session.commit()
        return int(picture_set.id)

    original = server.library_registry.active_library()
    with caplog.at_level(logging.WARNING, logger=smart_set_refresher.__name__):
        set_id = server.vault.db.run_task(add_refused_set)
        refresh_smart_sets(server, [set_id])
        # The module's server is shared: forget the library this test adds.
        other = server.library_registry.create(str(tmp_path / "other"), "Other")
        try:
            server.library_switch.switch_to(other.uuid)
            assert server.vault.db.run_task(add_refused_set, set_id) == set_id
            refresh_smart_sets(server, [set_id])
            refresh_smart_sets(server, [set_id])
        finally:
            server.library_switch.switch_to(original.uuid)
            server.library_registry.forget(other.id)
        refresh_smart_sets(server, [set_id])
    logged = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith(f"Smart set {set_id} is not refreshed")
    ]
    assert len(logged) == 2
    for message, library in zip(logged, (original, other)):
        assert message.startswith(
            f"Smart set {set_id} is not refreshed in library {library.uuid}: "
            f"the listing refuses its filter {refused!r}:"
        )


def test_a_sets_projects_scope_its_filter(env):
    server, client = env
    inside, outside = _pictures(server, "smart-project", [5, 5])
    r = client.post("/projects", json={"name": "Smart scope"})
    assert r.status_code == 200, r.text
    project_id = r.json()["id"]
    r = client.patch(
        "/pictures/project", json={"picture_ids": [inside], "project_id": project_id}
    )
    assert r.status_code == 200, r.text

    set_id = _smart(
        client,
        "Scoped",
        f"tag=smart-project&project_id={project_id}",
        project_ids=[project_id],
    )
    assert _members(client, set_id) == {inside}
    assert "project_id" not in _row(client, set_id)["smart"]["filter"]

    # Out of every project, the filter covers the whole library.
    client.patch(f"/picture_sets/{set_id}", json={"project_ids": []})
    assert _members(client, set_id) == {inside, outside}


def test_a_face_cluster_rule_is_refreshed(env):
    server, client = env
    a, b, c, apart = _pictures(server, "smart-cluster", [3, 3, 3, 3])
    r = client.post("/characters", json={"name": "Smart cluster"})
    assert r.status_code == 200, r.text
    person = r.json()["character"]["id"]
    looks = {a: [1, 0, 0], b: [0.95, 0.3, 0], c: [0.95, -0.3, 0], apart: [0, 0, 1]}

    def add_faces(session):
        for picture_id, look in looks.items():
            features = np.asarray(look, dtype=np.float32)
            session.add(
                Face(
                    picture_id=picture_id,
                    frame_index=0,
                    face_index=0,
                    character_id=person,
                    bbox=[0, 0, 10, 10],
                    features=(features / np.linalg.norm(features)).tobytes(),
                )
            )
        session.commit()

    server.vault.db.run_task(add_faces)
    set_id = _smart(client, "One look", f"character_id={person}&face_cluster=1")
    assert _members(client, set_id) == {a, b, c}


@pytest.mark.parametrize(
    "person",
    [
        "³",
        pytest.param("1" * 5000, id="5000-digits"),
        pytest.param(str(2**63), id="past-64-bits"),
    ],
)
def test_a_person_id_that_is_no_number_is_answered_as_any_other(
    env, monkeypatch, person
):
    """``isdigit()`` passes all three. The listing, a search and the likeness
    groups each turned them into a number, which was a 500."""
    server, client = env
    # No text encoder, so the search needs no model.
    monkeypatch.setattr(server.vault, "generate_text_embedding", lambda _q: None)
    monkeypatch.setattr(server.vault, "generate_clip_text_embedding", lambda _q: None)
    for path, extra in (
        ("/pictures", {"fields": "id"}),
        ("/pictures/search", {"query": "picture"}),
        ("/pictures/likeness-groups", {}),
    ):
        answers = []
        for character_id in (person, "nobody"):
            r = client.get(path, params={"character_id": character_id, **extra})
            assert r.status_code == 200, (path, r.text)
            answers.append(r.json())
        assert answers[0] == answers[1], path


@pytest.mark.parametrize(
    "person", [pytest.param(str(2**63), id="past-64-bits"), "٣", " 1", "1_0"]
)
def test_a_character_ids_value_that_is_no_person_id_is_ignored(
    env, monkeypatch, person
):
    """``int()`` would read the last three as people 3, 1 and 10, and the
    first is past what a database id holds."""
    server, client = env
    # A tag of its own: the stats keep an answer for a minute per query.
    tag = f"smart-ignored-{uuid.uuid4().hex}"
    _pictures(server, tag, [5])
    # No text encoder, so the search needs no model.
    monkeypatch.setattr(server.vault, "generate_text_embedding", lambda _q: None)
    monkeypatch.setattr(server.vault, "generate_clip_text_embedding", lambda _q: None)
    for path, extra in (
        ("/pictures", {"tag": tag, "fields": "id"}),
        ("/pictures/search", {"query": "picture"}),
        ("/pictures/stats", {"tag": tag}),
    ):
        answers = []
        for params in ({**extra, "character_ids": person}, extra):
            r = client.get(path, params=params)
            assert r.status_code == 200, (path, r.text)
            answers.append(r.json())
        assert answers[0] == answers[1], path


@pytest.mark.parametrize("person", [pytest.param(str(2**63), id="past-64-bits"), "٣"])
def test_the_stats_refuse_a_person_id_that_is_no_number(env, person):
    """The stats refuse "nobody" already. The first is past what a database
    id holds, and ``int()`` would read the second as person 3."""
    _, client = env
    for character_id in (person, "nobody"):
        r = client.get("/pictures/stats", params={"character_id": character_id})
        assert (r.status_code, r.json().get("detail")) == (
            400,
            "Invalid character_id",
        ), character_id


@pytest.mark.parametrize(
    "person", ["³", "nobody", pytest.param(str(2**63), id="past-64-bits")]
)
def test_the_likeness_sort_answers_a_person_id_that_is_no_number(env, person):
    """A person matches no face, as without the sort; a reference must name
    someone."""
    _, client = env
    likeness = {"sort": "CHARACTER_LIKENESS"}
    r = client.get("/pictures/count", params={**likeness, "character_id": person})
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 0
    r = client.get(
        "/pictures",
        params={**likeness, "character_id": person, "reference_character_id": "1"},
    )
    assert r.status_code == 200, r.text
    assert r.json() == []
    r = client.get("/pictures", params={**likeness, "reference_character_id": person})
    assert r.status_code == 400, r.text


def test_the_likeness_sort_refuses_reference_person_zero(env):
    """No person has id 0. Read as no reference, a 0 would have the count
    count every picture with a face while the listing stays empty. A set's
    listing refuses it the same way."""
    _, client = env
    params = {"sort": "CHARACTER_LIKENESS", "reference_character_id": "0"}
    r = client.post("/picture_sets", json={"name": f"Zero likeness {uuid.uuid4()}"})
    set_id = r.json()["picture_set"]["id"]
    for path in ("/pictures", "/pictures/count", f"/picture_sets/{set_id}"):
        r = client.get(path, params=params)
        assert r.status_code == 400, (path, r.text)


@pytest.mark.parametrize(
    "person", ["³", "nobody", pytest.param(str(2**63), id="past-64-bits")]
)
def test_a_sets_likeness_sort_answers_a_person_id_that_is_no_number(env, person):
    """A person matches no face, and a reference must name someone, as the
    listing answers them."""
    server, client = env
    alike, other = _pictures(server, "set-likeness", [3, 3])
    r = client.post("/characters", json={"name": f"Set likeness {uuid.uuid4()}"})
    assert r.status_code == 200, r.text
    reference = r.json()["character"]["id"]

    def add_faces(session):
        for picture_id, character_id in ((alike, reference), (other, None)):
            session.add(
                Face(
                    picture_id=picture_id,
                    frame_index=0,
                    face_index=0,
                    character_id=character_id,
                    bbox=[0, 0, 10, 10],
                    features=np.ones(3, dtype=np.float32).tobytes(),
                )
            )
        session.commit()

    server.vault.db.run_task(add_faces)
    r = client.post("/picture_sets", json={"name": f"Set likeness {uuid.uuid4()}"})
    set_id = r.json()["picture_set"]["id"]
    r = client.post(
        f"/picture_sets/{set_id}/members", json={"picture_ids": [alike, other]}
    )
    assert r.status_code in (200, 201), r.text

    def pictures(**params):
        r = client.get(
            f"/picture_sets/{set_id}", params={"sort": "CHARACTER_LIKENESS", **params}
        )
        assert r.status_code == 200, (params, r.text)
        return [picture["id"] for picture in r.json()["pictures"]]

    assert pictures(character_id=person, reference_character_id=reference) == []
    assert pictures(character_id=reference, reference_character_id=reference) == [alike]
    r = client.get(
        f"/picture_sets/{set_id}",
        params={"sort": "CHARACTER_LIKENESS", "reference_character_id": person},
    )
    assert (r.status_code, r.json().get("detail")) == (
        400,
        "reference_character_id must be a person's id",
    )


def test_a_rule_whose_person_id_is_no_number_refreshes_to_nothing(env, caplog):
    server, client = env
    _pictures(server, "smart-no-person", [5])
    set_id = _smart(client, "No person", "tag=smart-no-person&character_id=%C2%B3")
    _refresh(server, caplog, set_id)
    assert _members(client, set_id) == set()


def test_a_pass_writes_nothing_once_the_sets_projects_changed(env, monkeypatch, caplog):
    """A pass reads a set's projects before it runs the rule. When the set is
    moved to another project before the pass writes, what the rule matched in
    the old project must not join the set, or the new project with it."""
    server, client = env
    (late,) = _pictures(server, "smart-moved", [1])
    old, new = (
        client.post("/projects", json={"name": f"Moved set {n}"}).json()["id"]
        for n in (1, 2)
    )
    r = client.patch(
        "/pictures/project", json={"picture_ids": [late], "project_id": old}
    )
    assert r.status_code == 200, r.text
    set_id = _smart(client, "Moved", "tag=smart-moved&min_score=4", project_ids=[old])
    assert _members(client, set_id) == set()
    _set_score(server, late, 5)

    evaluate = smart_set_refresher.rule_picture_ids
    moved = []

    def evaluate_then_move(server_, query, project_ids):
        found = evaluate(server_, query, project_ids)
        if not moved:
            moved.append(True)

            # The route's own write, not the route: its refresh waits for this
            # pass, so calling it from inside the pass would never return.
            def move(session):
                set_picture_set_projects(
                    session, session.get(PictureSet, set_id), [new]
                )
                session.commit()

            server.vault.db.run_task(move)
        return found

    monkeypatch.setattr(smart_set_refresher, "rule_picture_ids", evaluate_then_move)
    _refresh(server, caplog, set_id)

    def projects_of_late(session):
        return {
            int(row.project_id)
            for row in session.query(PictureProjectMember).filter(
                PictureProjectMember.picture_id == late
            )
        }

    assert _members(client, set_id) == set()
    assert server.vault.db.run_task(projects_of_late) == {old}


@pytest.mark.parametrize("step", ["rule_picture_ids", "member_changes_in_session"])
def test_a_picture_taken_out_of_the_sets_project_during_a_pass_stays_out(
    env, monkeypatch, no_timed_refresh, caplog, step
):
    """A pass matches the rule in the set's projects and compares the members
    before it writes. A picture taken out of the projects after either step
    must not join the set, or go back into the project with it. A picture of
    its stack that is in the Scrapheap stays in the project, and does not count."""
    server, client = env
    tag = f"smart-taken-out-{step}"
    taken, scrapped = _pictures(server, tag, [1, 1])
    project = client.post("/projects", json={"name": tag}).json()["id"]
    r = client.patch(
        "/pictures/project",
        json={"picture_ids": [taken, scrapped], "project_id": project},
    )
    assert r.status_code == 200, r.text
    _stack(server, taken, scrapped)
    r = client.delete(f"/pictures/{scrapped}")
    assert r.status_code == 200, r.text
    set_id = _smart(client, tag, f"tag={tag}&min_score=4", project_ids=[project])
    assert _members(client, set_id) == set()
    _set_score(server, taken, 5)

    run_step = getattr(smart_set_refresher, step)
    taken_out = []

    def take_out_after(*args):
        found = run_step(*args)
        if not taken_out:
            taken_out.append(True)
            r = client.patch(
                "/pictures/project",
                json={"picture_ids": [taken], "project_id": project, "mode": "remove"},
            )
            assert r.status_code == 200, r.text
        return found

    monkeypatch.setattr(smart_set_refresher, step, take_out_after)
    _refresh(server, caplog, set_id)

    def projects_of_taken(session):
        return {
            int(row.project_id)
            for row in session.query(PictureProjectMember).filter(
                PictureProjectMember.picture_id == taken
            )
        }

    assert _members(client, set_id) == set()
    assert server.vault.db.run_task(projects_of_taken) == set()


def test_a_set_locked_during_a_pass_keeps_its_members(env, monkeypatch, caplog):
    """A pass compares in a read before it writes. A set locked in between is
    a snapshot, so the write must leave it as it is."""
    server, client = env
    a, b = _pictures(server, "smart-locked-late", [5, 1])
    set_id = _smart(client, "Locked late", "tag=smart-locked-late&min_score=4")
    assert _members(client, set_id) == {a}

    compare = smart_set_refresher.member_changes_in_session
    changes_found = []

    def compare_then_lock(session, compared_id, *args):
        changes = compare(session, compared_id, *args)
        if compared_id == set_id and any(changes):
            changes_found.append(changes)

            # Not the route: its refresh waits for this pass.
            def lock(session):
                session.get(PictureSet, set_id).locked = True
                session.commit()

            server.vault.db.run_task(lock)
        return changes

    monkeypatch.setattr(
        smart_set_refresher, "member_changes_in_session", compare_then_lock
    )
    _set_score(server, a, 1)
    _set_score(server, b, 5)
    _refresh(server, caplog, set_id)
    assert len(changes_found) == 1
    assert _members(client, set_id) == {a}


def test_a_large_change_lets_other_saves_in_between(
    env, monkeypatch, no_timed_refresh, caplog
):
    """A new filter can change most of the library, and a write holds up every
    other save until it commits. So the change is written in portions."""
    server, client = env
    pictures = _pictures(server, "smart-portions", [5] * 5 + [1] * 3)
    set_id = _smart(client, "Portions", "tag=smart-portions&min_score=4")
    monkeypatch.setattr(smart_set_refresher, "WRITE_PORTION", 2)
    write = smart_set_refresher.apply_members_in_session
    order = []

    def recorded(session, written_id, join, leave, *args):
        if written_id == set_id:
            order.append((len(join), len(leave)))
            if len(order) == 1:
                server.vault.db.submit_task(
                    lambda _session: order.append("a save"),
                    priority=DBPriority.IMMEDIATE,
                )
        return write(session, written_id, join, leave, *args)

    monkeypatch.setattr(smart_set_refresher, "apply_members_in_session", recorded)
    for pid in pictures[:5]:
        _set_score(server, pid, 1)
    for pid in pictures[5:]:
        _set_score(server, pid, 5)
    _refresh(server, caplog, set_id)
    assert order == [(2, 2), "a save", (1, 2), (0, 1)]
    assert _members(client, set_id) == set(pictures[5:])


def test_a_change_that_fails_partway_is_finished_by_the_next_refresh(
    env, monkeypatch, no_timed_refresh, caplog
):
    server, client = env
    held, joined, failed = _pictures(server, "smart-partway", [5, 1, 1])
    set_id = _smart(client, "Partway", "tag=smart-partway&min_score=4")
    monkeypatch.setattr(smart_set_refresher, "WRITE_PORTION", 1)
    _set_score(server, joined, 5)
    _set_score(server, failed, 5)
    events = _refresh_events(monkeypatch, server)
    write = smart_set_refresher.apply_members_in_session

    def fails(session, written_id, join, *args):
        if join == [failed]:
            raise OSError("the disk is full")
        return write(session, written_id, join, *args)

    with monkeypatch.context() as patch:
        patch.setattr(smart_set_refresher, "apply_members_in_session", fails)
        assert refresh_smart_sets(server, [set_id]) == [joined]
    assert _members(client, set_id) == {held, joined}
    assert {tuple(e["picture_ids"]) for e in events} == {(joined,)}

    events.clear()
    caplog.clear()
    _refresh(server, caplog, set_id)
    assert _members(client, set_id) == {held, joined, failed}
    assert {tuple(e["picture_ids"]) for e in events} == {(failed,)}


def _after_first_portion(server, monkeypatch, set_id, action):
    """Write one picture per portion and run ``action`` after the first portion
    of ``set_id``. Returns the list of what each portion wrote."""
    monkeypatch.setattr(smart_set_refresher, "WRITE_PORTION", 1)
    run_task = server.vault.db.run_task
    writes = []

    def recorded(func, *args, **kwargs):
        written = run_task(func, *args, **kwargs)
        if func is apply_members_in_session and args[0] == set_id:
            writes.append(written)
            if len(writes) == 1:
                action()
        return written

    monkeypatch.setattr(server.vault.db, "run_task", recorded)
    return writes


def _lock_by_patch(_server, client, set_id, _snapshot_id):
    r = client.patch(f"/picture_sets/{set_id}", json={"locked": True})
    assert r.status_code == 200, r.text


def _lock_by_restore(server, _client, set_id, snapshot_id):
    server.vault.restore_service.restore_resource(snapshot_id, "picture_set", set_id)


@pytest.mark.parametrize(
    ("module", "lock"),
    [(picture_sets, _lock_by_patch), (resource_restore, _lock_by_restore)],
    ids=["patch", "restore"],
)
def test_a_lock_waits_for_the_whole_running_change(
    env, monkeypatch, no_timed_refresh, caplog, module, lock
):
    """A locked set is a snapshot. A lock that arrives when a part of a change
    is written is answered after the rest, and nothing changes after that."""
    server, client = env
    tag = f"smart-lock-waits{lock.__name__}"
    set_id = _smart(client, tag, f"tag={tag}&min_score=4")

    def set_locked(session, locked):
        session.get(PictureSet, set_id).locked = locked
        session.commit()

    # The snapshot holds the set locked and without pictures, so restoring it
    # changes the set's own row and no member.
    server.vault.db.run_task(set_locked, True)
    snapshot_id = server.vault.snapshot_service.create_snapshot("MANUAL").id
    server.vault.db.run_task(set_locked, False)
    a, b, c, d = _pictures(server, tag, [5, 5, 1, 1])
    _refresh(server, caplog, set_id)
    assert _members(client, set_id) == {a, b}
    for pid, score in ((a, 1), (b, 1), (c, 5), (d, 5)):
        _set_score(server, pid, score)

    asked = threading.Event()

    def ask(asked_id):
        asked.set()
        return set_change_lock(asked_id)

    monkeypatch.setattr(module, "set_change_lock", ask)
    at_answer = []

    def request():
        lock(server, client, set_id, snapshot_id)
        at_answer.append(_members(client, set_id))

    thread = threading.Thread(target=request, daemon=True)

    def send_the_lock():
        thread.start()
        deadline = time.monotonic() + 10
        while thread.is_alive() and not asked.is_set():
            assert time.monotonic() < deadline, "the lock request never came"
            time.sleep(0.01)
        # Time to be answered too early, if nothing holds it back.
        thread.join(0.5)

    writes = _after_first_portion(server, monkeypatch, set_id, send_the_lock)
    _refresh(server, caplog, set_id)
    thread.join(10)
    assert writes == [[c, a], [d, b]]
    assert at_answer == [{c, d}]
    assert _row(client, set_id)["locked"] is True
    assert _members(client, set_id) == {c, d}


def test_a_lock_does_not_wait_for_another_sets_change(
    env, monkeypatch, no_timed_refresh, caplog
):
    """A pass goes over every smart set; a lock waits for its own set only."""
    server, client = env
    ids = _pictures(server, "smart-lock-other", [1, 1])
    changing = _smart(client, "Changing", "tag=smart-lock-other&min_score=4")
    other = _smart(client, "Locked meanwhile", "tag=smart-lock-other&min_score=5")
    for pid in ids:
        _set_score(server, pid, 4)

    thread = threading.Thread(
        target=_lock_by_patch, args=(server, client, other, None), daemon=True
    )
    locked_in_between = []

    def lock_the_other():
        thread.start()
        thread.join(5)
        locked_in_between.append(_row(client, other)["locked"])

    writes = _after_first_portion(server, monkeypatch, changing, lock_the_other)
    _refresh(server, caplog, changing)
    thread.join(10)
    assert locked_in_between == [True]
    assert len(writes) == 2
    assert _members(client, changing) == set(ids)


def _take_out(session, set_id, leaves, joins):
    picture_set = session.get(PictureSet, set_id)
    picture_set.smart = {**picture_set.smart, "removed": [leaves, joins]}
    session.delete(session.get(PictureSetMember, (set_id, leaves)))


def _add_by_hand(session, set_id, _leaves, joins):
    session.add(PictureSetMember(set_id=set_id, picture_id=joins, smart_auto=False))


def _claim(session, set_id, leaves, _joins):
    session.get(PictureSetMember, (set_id, leaves)).smart_auto = False


@pytest.mark.parametrize(
    ("by_hand", "expected"),
    [
        # smart_auto of the leaving and of the joining picture's row; None is no row.
        (_take_out, (None, None)),
        (_add_by_hand, (None, False)),
        (_claim, (False, True)),
    ],
)
def test_a_change_by_hand_during_a_pass_is_kept(
    env, monkeypatch, no_timed_refresh, caplog, by_hand, expected
):
    """A pass compares in a read before it writes. What the owner did to those
    pictures in between wins over what the read found."""
    server, client = env
    tag = f"smart-by-hand{by_hand.__name__}"
    leaves, joins = _pictures(server, tag, [5, 1])
    set_id = _smart(client, tag, f"tag={tag}&min_score=4")
    assert _members(client, set_id) == {leaves}

    compare = smart_set_refresher.member_changes_in_session
    changed = []

    def compare_then_change(session, *args):
        changes = compare(session, *args)
        if not changed:
            changed.append(True)

            # Not the route: its refresh waits for this pass.
            def change(session):
                by_hand(session, set_id, leaves, joins)
                session.commit()

            server.vault.db.run_task(change)
        return changes

    monkeypatch.setattr(
        smart_set_refresher, "member_changes_in_session", compare_then_change
    )
    _set_score(server, leaves, 1)
    _set_score(server, joins, 5)
    _refresh(server, caplog, set_id)

    def smart_auto(session):
        return tuple(
            getattr(session.get(PictureSetMember, (set_id, pid)), "smart_auto", None)
            for pid in (leaves, joins)
        )

    assert server.vault.db.run_task(smart_auto) == expected


def _make_stack(client, *picture_ids):
    r = client.post("/stacks", json={"picture_ids": picture_ids})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _enlarge_stack(client, stack_id, picture_id):
    r = client.post(f"/stacks/{stack_id}/members", json={"picture_ids": [picture_id]})
    assert r.status_code == 200, r.text


def _take_out_of_stack(client, stack_id, picture_id):
    r = client.request(
        "DELETE",
        f"/api/v1/stacks/{stack_id}/members",
        json={"picture_ids": [picture_id]},
    )
    assert r.status_code == 200, r.text


def _scrap(client, _first, picture_id):
    r = client.delete(f"/pictures/{picture_id}")
    assert r.status_code == 200, r.text


@pytest.mark.parametrize(
    ("scores", "stacked", "score", "change", "expected"),
    [
        # The first picture gets ``score``, so it joins or leaves. The first
        # ``stacked`` pictures are a stack, which ``change`` makes or changes with
        # the last picture. Then the pictures the set should hold.
        pytest.param([1, 1], 0, 5, _make_stack, {0, 1}, id="joins-made"),
        pytest.param([1, 1, 1], 2, 5, _enlarge_stack, {0, 1, 2}, id="joins-enlarged"),
        pytest.param([1, 1], 2, 5, _take_out_of_stack, {0}, id="joins-taken-apart"),
        pytest.param([1, 1], 2, 5, _scrap, {0}, id="joins-mate-scrapped"),
        pytest.param([5, 5], 0, 1, _make_stack, {0, 1}, id="leaves-made"),
        pytest.param([5, 1, 5], 2, 1, _enlarge_stack, {0, 1, 2}, id="leaves-enlarged"),
    ],
)
def test_a_stack_changed_during_a_pass_is_whole_when_the_set_is_locked(
    env,
    monkeypatch,
    no_timed_refresh,
    caplog,
    scores,
    stacked,
    score,
    change,
    expected,
):
    """A pass reads the stacks before it writes. A stack made or changed in
    between joins or leaves as it is now: a lock right after would keep half a
    stack, as no refresh repairs a locked set."""
    server, client = env
    tag = f"smart-stack-{uuid.uuid4().hex}"
    pictures = _pictures(server, tag, scores)
    first = _make_stack(client, *pictures[:stacked]) if stacked else pictures[0]
    set_id = _smart(client, tag, f"tag={tag}&min_score=4")

    compare = smart_set_refresher.member_changes_in_session
    changed = []

    def compare_then_change(session, *args):
        changes = compare(session, *args)
        if not changed:
            changed.append(True)
            change(client, first, pictures[-1])
        return changes

    monkeypatch.setattr(
        smart_set_refresher, "member_changes_in_session", compare_then_change
    )
    _set_score(server, pictures[0], score)
    _refresh(server, caplog, set_id)
    assert changed
    _lock_by_patch(server, client, set_id, None)
    members = _members(client, set_id, include_deleted=True)
    assert members == {pictures[i] for i in expected}


def test_a_stack_enlarged_between_two_portions_stays_whole(
    env, monkeypatch, no_timed_refresh, caplog
):
    """The first portion takes the stack out. A picture of the set that is put in
    that stack then brings all of it back, and the next portion leaves it."""
    server, client = env
    leaves, mate, stays = pictures = _pictures(server, "smart-stack-later", [5, 1, 5])
    stack_id = _make_stack(client, leaves, mate)
    set_id = _smart(client, "Stack later", "tag=smart-stack-later&min_score=4")
    assert _members(client, set_id) == set(pictures)
    writes = _after_first_portion(
        server,
        monkeypatch,
        set_id,
        lambda: _enlarge_stack(client, stack_id, stays),
    )
    _set_score(server, leaves, 1)
    _refresh(server, caplog, set_id)
    assert len(writes) == 2
    assert _members(client, set_id) == set(pictures)


def test_a_large_change_writes_each_stack_once(
    env, monkeypatch, no_timed_refresh, caplog
):
    """The pictures of a stack go in one portion, however far apart they are: a
    write takes whole stacks, so one portion could write all the others. What a
    portion wrote of a stack that was cut is not given to the next one."""
    server, client = env
    pictures = _pictures(server, "smart-stack-once", [5, 1, 1, 1, 1, 1])
    _stays, a1, b1, a2, b2, b3 = pictures
    _make_stack(client, a1, a2)
    _make_stack(client, b1, b2, b3)
    set_id = _smart(client, "Stack once", "tag=smart-stack-once&min_score=4")
    monkeypatch.setattr(smart_set_refresher, "WRITE_PORTION", 2)
    run_task = server.vault.db.run_task
    given = []

    def recorded(func, *args, **kwargs):
        if func is apply_members_in_session and args[0] == set_id:
            given.append((args[1], args[2]))
        return run_task(func, *args, **kwargs)

    monkeypatch.setattr(server.vault.db, "run_task", recorded)
    for score in (5, 1):
        _set_score(server, a1, score)
        _set_score(server, b1, score)
        _refresh(server, caplog, set_id)
    portions = [[a1, a2], [b1, b2], []]
    assert given == [(p, []) for p in portions] + [([], p) for p in portions]


@pytest.mark.parametrize("stays", [0, 60])
def test_a_change_by_hand_between_two_portions_is_kept(
    env, monkeypatch, no_timed_refresh, caplog, stays
):
    """Each portion reads its rows again, as a range or by id: what the owner did
    after the one before wins over what the refresh found."""
    server, client = env
    tag = f"smart-between-{stays}"
    left, claimed, taken_out, *others, added, joins = _pictures(
        server, tag, [5] * (3 + stays) + [1, 1]
    )
    set_id = _smart(client, tag, f"tag={tag}&min_score=4")

    def by_hand(session):
        session.get(PictureSetMember, (set_id, claimed)).smart_auto = False
        session.delete(session.get(PictureSetMember, (set_id, taken_out)))
        session.add(PictureSetMember(set_id=set_id, picture_id=joins))
        session.commit()

    for pid in (left, claimed, taken_out):
        _set_score(server, pid, 1)
    for pid in (added, joins):
        _set_score(server, pid, 5)
    # Not the route: its refresh waits for this one.
    writes = _after_first_portion(
        server, monkeypatch, set_id, lambda: server.vault.db.run_task(by_hand)
    )
    _refresh(server, caplog, set_id)
    assert writes == [[added, left], [], []]

    def rows(session):
        return dict(
            session.exec(
                select(PictureSetMember.picture_id, PictureSetMember.smart_auto).where(
                    PictureSetMember.set_id == set_id
                )
            ).all()
        )

    assert server.vault.db.run_task(rows) == {
        claimed: False,
        added: True,
        joins: False,
        **dict.fromkeys(others, True),
    }


def test_a_library_event_refreshes_smart_sets(env, monkeypatch):
    server, client = env
    a, b = _pictures(server, "smart-event", [5, 1])
    set_id = _smart(client, "Live", "tag=smart-event&min_score=4")
    monkeypatch.setattr(smart_set_refresher, "REFRESH_WINDOW_S", 0.05)

    r = client.patch(f"/pictures/{b}", json={"score": 5})
    assert r.status_code == 200, r.text
    deadline = time.monotonic() + 10
    while _members(client, set_id) != {a, b} and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _members(client, set_id) == {a, b}

    def rule_rows(session):
        return {
            int(m.picture_id)
            for m in session.query(PictureSetMember)
            .filter(PictureSetMember.set_id == set_id)
            .filter(PictureSetMember.smart_auto.is_(True))
        }

    assert server.vault.db.run_task(rule_rows) == {a, b}


def test_a_second_refresh_waits_for_the_one_running(env, monkeypatch):
    """A route refreshes a set right after it saves it. While a background pass
    runs, that refresh waits for the pass instead of evaluating beside it."""
    server, client = env
    _pictures(server, "smart-serialised", [5])
    set_id = _smart(client, "Serialised", "tag=smart-serialised")

    evaluate = smart_set_refresher.rule_picture_ids
    inside = threading.Semaphore(0)
    release = threading.Event()
    entered = []

    def evaluate_and_hold(server_, query, project_ids):
        # The module's own refresher may run a pass here too; hold only ours.
        if threading.current_thread() not in (first, second):
            return evaluate(server_, query, project_ids)
        entered.append(threading.current_thread().name)
        inside.release()
        assert release.wait(10)
        return evaluate(server_, query, project_ids)

    monkeypatch.setattr(smart_set_refresher, "rule_picture_ids", evaluate_and_hold)
    first = threading.Thread(target=refresh_smart_sets, args=(server, [set_id]))
    second = threading.Thread(target=refresh_smart_sets, args=(server, [set_id]))
    try:
        first.start()
        assert inside.acquire(timeout=10)
        second.start()
        # The second caller must not reach the rule while the first holds it.
        assert not inside.acquire(timeout=0.5)
        assert entered == [first.name]

        release.set()
        assert inside.acquire(timeout=10)
        first.join(10)
        second.join(10)
        assert entered == [first.name, second.name]
    finally:
        release.set()
        first.join(10)
        second.join(10)


def test_an_ordinary_set_does_not_wait_for_a_running_refresh(env):
    """Every set edit refreshes; an ordinary set must not queue behind a pass."""
    server, client = env
    r = client.post("/picture_sets", json={"name": "Ordinary, not waiting"})
    assert r.status_code == 200, r.text
    set_id = r.json()["picture_set"]["id"]
    done = threading.Event()

    def refresh():
        refresh_smart_sets(server, [set_id])
        done.set()

    with smart_set_refresher._refresh_lock:
        threading.Thread(target=refresh, daemon=True).start()
        assert done.wait(10)


def test_events_during_a_refresh_wait_for_it_then_refresh_once(monkeypatch):
    monkeypatch.setattr(smart_set_refresher, "REFRESH_WINDOW_S", 0.01)
    started = threading.Semaphore(0)
    release = threading.Event()
    calls = []

    def refresh(server):
        calls.append(server)
        started.release()
        release.wait(10)

    monkeypatch.setattr(smart_set_refresher, "refresh_smart_sets", refresh)
    refresher = smart_set_refresher.SmartSetRefresher("server")
    try:
        refresher.on_event(EventType.CHANGED_TAGS)
        assert started.acquire(timeout=10)
        for _ in range(5):
            refresher.on_event(EventType.CHANGED_TAGS)
        # Twenty windows: a refresh started beside the first would show here.
        time.sleep(0.2)
        assert len(calls) == 1

        release.set()
        assert started.acquire(timeout=10)
        time.sleep(0.2)
        assert len(calls) == 2
    finally:
        release.set()
        refresher.close()


def test_a_scoped_caller_does_not_see_the_rule():
    payload = {"smart": {"filter": "character_id=3", "removed": []}}
    narrow_project_fields(payload, [1], visible={1})
    assert payload["smart"] is None


def test_deleting_a_sets_project_refreshes_the_set(env):
    """A set's projects scope its rule. Deleting one takes the set out of it,
    so the set holds at once what the rule matches without that project."""
    server, client = env
    inside, outside = _pictures(server, "smart-project-deleted", [5, 5])
    project_id = client.post("/projects", json={"name": "Deleted scope"}).json()["id"]
    r = client.patch(
        "/pictures/project", json={"picture_ids": [inside], "project_id": project_id}
    )
    assert r.status_code == 200, r.text
    set_id = _smart(
        client, "Deleted scope", "tag=smart-project-deleted", project_ids=[project_id]
    )
    assert _members(client, set_id) == {inside}

    r = client.delete(f"/projects/{project_id}")
    assert r.status_code == 200, r.text
    # In no project now, the rule covers the whole library.
    assert _members(client, set_id) == {inside, outside}


def test_deleting_a_project_does_not_load_its_sets_again(env, monkeypatch):
    """The commit expires every set the delete loaded, so the smart set ids are
    read before it; read after it, each set is selected again by its id."""
    server, client = env
    project_id = client.post("/projects", json={"name": "Read once"}).json()["id"]
    for name in ("Read once A", "Read once B"):
        _smart(client, name, "tag=smart-read-once", project_ids=[project_id])
    monkeypatch.setattr(
        "pixlstash.routes.projects.refresh_smart_sets", lambda *_args: []
    )
    reloads = []

    def record(_conn, _cursor, statement, *_args):
        if "from pictureset where pictureset.id = ?" in " ".join(
            statement.lower().split()
        ):
            reloads.append(statement)

    engine = server.vault.db._engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        r = client.delete(f"/projects/{project_id}")
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert r.status_code == 200, r.text
    assert reloads == []


def test_a_failed_refresh_after_a_project_delete_is_logged(env, monkeypatch, caplog):
    """The delete has committed by then, so the route still answers it."""
    server, client = env
    project_id = client.post("/projects", json={"name": "Refresh fails"}).json()["id"]
    set_id = _smart(
        client, "Refresh fails", "tag=smart-refresh-fails", project_ids=[project_id]
    )

    def fail(server_, set_ids=None, origin_client_id=None):
        raise RuntimeError("refresh broke")

    monkeypatch.setattr("pixlstash.routes.projects.refresh_smart_sets", fail)
    with caplog.at_level(logging.WARNING, logger="pixlstash.routes.projects"):
        r = client.delete(f"/projects/{project_id}")

    assert r.status_code == 200, r.text
    assert server.vault.db.run_task(lambda s: s.get(Project, project_id)) is None
    [record] = [r for r in caplog.records if "refresh broke" in r.getMessage()]
    assert f"[{set_id}]" in record.getMessage()
    assert f"project {project_id}" in record.getMessage()


def _refresh_events(monkeypatch, server):
    """The CHANGED_PICTURES events smart-set refreshes send from now on."""
    events = []
    real_notify = server.vault.notify

    def capture(event_type, data=None):
        if (
            event_type == EventType.CHANGED_PICTURES
            and isinstance(data, dict)
            and data.get("source") == smart_set_refresher.SMART_SET_SOURCE
        ):
            events.append(data)
        return real_notify(event_type, data)

    monkeypatch.setattr(server.vault, "notify", capture)
    return events


def test_a_refresh_a_route_runs_names_the_tab_that_asked(
    env, monkeypatch, no_timed_refresh
):
    """Creating, resetting and the project delete each refresh smart sets, and
    the tab that asked sees its own change: the events carry its client id, so
    it does not take its own change for one from outside the app."""
    server, client = env
    tab = {"X-Client-Id": "test-tab-smart-origin"}
    a, b = _pictures(server, "smart-origin", [5, 5])
    project_id = client.post("/projects", json={"name": "Origin scope"}).json()["id"]
    r = client.patch(
        "/pictures/project", json={"picture_ids": [a], "project_id": project_id}
    )
    assert r.status_code == 200, r.text
    events = _refresh_events(monkeypatch, server)

    r = client.post(
        "/picture_sets",
        json={
            "name": "Origin",
            "smart_filter": "tag=smart-origin",
            "project_ids": [project_id],
        },
        headers=tab,
    )
    assert r.status_code == 200, r.text
    set_id = r.json()["picture_set"]["id"]
    assert _members(client, set_id) == {a}
    created = list(events)

    assert client.delete(f"/picture_sets/{set_id}/members/{a}").status_code == 200
    events.clear()
    r = client.patch(f"/picture_sets/{set_id}", json={"smart_reset": True}, headers=tab)
    assert r.status_code == 200, r.text
    assert _members(client, set_id) == {a}
    reset = list(events)

    events.clear()
    r = client.delete(f"/projects/{project_id}", headers=tab)
    assert r.status_code == 200, r.text
    assert _members(client, set_id) == {a, b}
    deleted = list(events)

    for route, sent in (("create", created), ("reset", reset), ("delete", deleted)):
        assert sent, f"{route} sent no refresh event"
        assert {e.get("origin_client_id") for e in sent} == {"test-tab-smart-origin"}, (
            route,
            sent,
        )


def test_a_background_refresh_names_no_tab(env, monkeypatch):
    server, client = env
    (a,) = _pictures(server, "smart-no-origin", [1])
    set_id = _smart(client, "No origin", "tag=smart-no-origin&min_score=4")
    events = _refresh_events(monkeypatch, server)
    _set_score(server, a, 5)

    refresh_smart_sets(server)

    assert _members(client, set_id) == {a}
    assert events
    assert all(e.get("origin_client_id") is None for e in events)
