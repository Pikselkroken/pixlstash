"""How a stack picks its cover (#3318).

A new stack is sorted once in the creator's default order (favourite, stars,
smart score, resolution, newest unless changed in Settings › Stacks). After
that the cover moves only when someone acts: hearting a member makes it the
cover, and an edit's result (a filter's or a ComfyUI run's) leads its stack.
"""

import gc
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from pixlstash.database import DBPriority
from pixlstash.db_models import Picture, PictureLikeness, PictureStack
from pixlstash.db_models.tag import DEFAULT_SMART_SCORE_PENALIZED_TAGS
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.image_plugins import service as image_plugin_service
from pixlstash.server import Server
from pixlstash.services import comfyui_service
from pixlstash.stacking import (
    DEFAULT_STACK_COVER_ORDER,
    normalize_stack_cover_order,
    parse_stack_tags_from_filename,
)
from pixlstash.tasks.smart_score_task import SmartScoreTask
from pixlstash.utils.service.label_ledger import HUMAN, POS

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def env():
    temp_dir = tempfile.TemporaryDirectory()
    os.makedirs(os.path.join(temp_dir.name, "images"), exist_ok=True)
    config_path = os.path.join(temp_dir.name, "server-config.json")
    with open(config_path, "w") as f:
        f.write(json.dumps({"port": 8000, "disable_background_workers": True}))
    server = Server(config_path)
    client = TestClient(server.api)
    resp = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert resp.status_code == 200
    try:
        yield client, server
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


@pytest.fixture(autouse=True)
def default_order(env):
    """Every test starts, and leaves, on the shipped default order."""
    client, _server = env
    resp = client.patch("/users/me/config", json={"stack_cover_order": None})
    assert resp.status_code == 200, resp.text
    yield
    client.patch("/users/me/config", json={"stack_cover_order": None})


def _insert(server, rows):
    """Insert loose pictures; each row may set favourite, score, size, age."""

    def insert(session):
        ids = []
        for row in rows:
            side = row.get("side", 100)
            picture = Picture(
                file_path=f"/vault/cover_{datetime.now().timestamp()}_{len(ids)}.png",
                format="png",
                width=side,
                height=side,
                size_bytes=100,
                favourite=row.get("favourite", False),
                score=row.get("score"),
                created_at=_T0 + timedelta(days=row.get("day", 0)),
            )
            session.add(picture)
            session.flush()
            ids.append(int(picture.id))
        session.commit()
        return ids

    return server.vault.db.run_task(insert, priority=DBPriority.IMMEDIATE)


def _order(server, stack_id):
    def read(session):
        return [
            int(pid)
            for pid in session.exec(
                select(Picture.id)
                .where(Picture.stack_id == stack_id)
                .order_by(Picture.stack_position)
            ).all()
        ]

    return server.vault.db.run_task(read, priority=DBPriority.IMMEDIATE)


def _stack(client, picture_ids):
    resp = client.post("/stacks", json={"picture_ids": picture_ids})
    assert resp.status_code == 200, resp.text
    return resp.json()["id"], resp.json()["picture_ids"]


def test_a_stack_tag_with_an_odd_digit_in_a_file_name_is_ignored():
    """A watch-folder file name "stack_³" passes ``isdigit()``, not ``int()``."""
    assert parse_stack_tags_from_filename("a__stack_³__src_7.png") == (None, 7)
    assert parse_stack_tags_from_filename("a__stack_12.png") == (12, None)


def test_an_order_names_every_signal_once():
    assert normalize_stack_cover_order(list(DEFAULT_STACK_COVER_ORDER)) == list(
        DEFAULT_STACK_COVER_ORDER
    )
    oldest_first = ["oldest", "resolution", "smart_score", "stars", "favourite"]
    assert normalize_stack_cover_order(oldest_first) == oldest_first
    for bad in (
        None,
        "favourite",
        ["favourite", "stars", "smart_score", "resolution"],
        ["favourite", "stars", "smart_score", "resolution", "newest", "oldest"],
        ["favourite", "favourite", "smart_score", "resolution", "newest"],
        ["favourite", "stars", "smart_score", "resolution", 3],
    ):
        assert normalize_stack_cover_order(bad) is None, bad


def test_the_setting_reads_as_the_default_and_refuses_a_bad_order(env):
    client, _server = env
    resp = client.get("/users/me/config")
    assert resp.status_code == 200
    assert resp.json()["stack_cover_order"] == list(DEFAULT_STACK_COVER_ORDER)

    resp = client.patch("/users/me/config", json={"stack_cover_order": ["stars"]})
    assert resp.status_code in (400, 422), resp.text
    assert client.get("/users/me/config").json()["stack_cover_order"] == list(
        DEFAULT_STACK_COVER_ORDER
    )

    order = ["stars", "favourite", "smart_score", "resolution", "oldest"]
    resp = client.patch("/users/me/config", json={"stack_cover_order": order})
    assert resp.status_code == 200, resp.text
    assert client.get("/users/me/config").json()["stack_cover_order"] == order


def test_a_new_stack_leads_with_its_favourite(env):
    """The reported case: a favourite among the members becomes the cover."""
    client, server = env
    starred, favourite, big = _insert(
        server, [{"score": 5}, {"favourite": True}, {"side": 400}]
    )
    _stack_id, ordered = _stack(client, [starred, big, favourite])
    assert ordered == [favourite, starred, big]


def test_a_new_stack_follows_the_order_set_in_settings(env):
    client, server = env
    # Resolution first: no ranking that ignores the setting puts the big,
    # unstarred, unhearted picture ahead of the other two.
    order = ["resolution", "stars", "favourite", "smart_score", "oldest"]
    assert (
        client.patch("/users/me/config", json={"stack_cover_order": order}).status_code
        == 200
    )
    big, starred, favourite = _insert(
        server,
        [{"side": 400}, {"score": 4, "day": 2}, {"favourite": True, "day": 1}],
    )
    _stack_id, ordered = _stack(client, [favourite, starred, big])
    assert ordered == [big, starred, favourite]

    # With every other signal level, the date direction decides.
    first, second = _insert(server, [{"day": 0}, {"day": 5}])
    _stack_id, ordered = _stack(client, [second, first])
    assert ordered == [first, second]
    assert (
        client.patch("/users/me/config", json={"stack_cover_order": None}).status_code
        == 200
    )
    first, second = _insert(server, [{"day": 0}, {"day": 5}])
    _stack_id, ordered = _stack(client, [first, second])
    assert ordered == [second, first]


def test_adding_to_a_stack_never_moves_its_cover(env):
    client, server = env
    cover, other, favourite = _insert(server, [{}, {}, {"favourite": True}])
    stack_id, ordered = _stack(client, [cover, other])
    leader = ordered[0]
    resp = client.post(f"/stacks/{stack_id}/members", json={"picture_ids": [favourite]})
    assert resp.status_code == 200, resp.text
    assert _order(server, stack_id)[0] == leader
    _stack(client, [leader, favourite])  # one existing stack: an append too
    assert _order(server, stack_id)[0] == leader


def test_a_merge_of_two_stacks_is_sorted_in_the_order(env):
    client, server = env
    a1, a2, b1, b2 = _insert(server, [{}, {}, {}, {"favourite": True}])
    stack_a, _ = _stack(client, [a1, a2])
    _stack_b, _ = _stack(client, [b1, b2])
    resp = client.post("/stacks", json={"picture_ids": [a1, b1]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == stack_a
    assert resp.json()["picture_ids"][0] == b2


def test_a_stack_and_its_likeness_group_rank_by_the_stored_smart_score(env):
    """Both score with the owner's penalised-tag table, as the grid's score does.

    The flawed picture is otherwise the better one, and the owner penalises
    only watermarks, so its stored Smart score is the higher of the two.
    """
    client, server = env
    flaw = "bad anatomy"
    assert flaw in DEFAULT_SMART_SCORE_PENALIZED_TAGS
    resp = client.patch(
        "/users/me/config", json={"smart_score_penalised_tags": {"watermark": 3}}
    )
    assert resp.status_code == 200, resp.text
    try:
        flawed, plain = _insert(server, [{}, {}])
        embedding = np.random.default_rng(7).random(512, dtype=np.float32).tobytes()

        def prepare(session):
            for picture_id, aesthetic in ((flawed, 7.0), (plain, 5.0)):
                pic = session.get(Picture, picture_id)
                pic.image_embedding = embedding
                pic.aesthetic_score = aesthetic
                session.add(pic)
            session.add(
                TagPrediction(
                    picture_id=flawed,
                    tag=flaw,
                    confidence=1.0,
                    model_version="test-v1",
                    status="PENDING",
                    predicted_at=datetime.now(timezone.utc),
                    label_state=POS,
                    label_source=HUMAN,
                )
            )
            low, high = sorted((flawed, plain))
            session.add(
                PictureLikeness(
                    picture_id_a=low, picture_id_b=high, likeness=0.99, metric="test"
                )
            )
            session.commit()

        def read_scores(session):
            return {
                int(pid): score
                for pid, score in session.exec(
                    select(Picture.id, Picture.smart_score).where(
                        Picture.id.in_([flawed, plain])
                    )
                ).all()
            }

        server.vault.db.run_task(prepare, priority=DBPriority.IMMEDIATE)
        task = SmartScoreTask(
            server.vault, [SimpleNamespace(id=flawed), SimpleNamespace(id=plain)]
        )
        assert task._run_task()["changed_count"] == 2
        stored = server.vault.db.run_task(read_scores, priority=DBPriority.IMMEDIATE)
        assert stored[flawed] > stored[plain]

        # Read the groups first: a group whose pictures all share one stack is
        # left out of them.
        resp = client.get("/pictures/likeness-groups", params={"threshold": 0.9})
        assert resp.status_code == 200, resp.text
        shown = {
            item["id"]: item["smartScore"]
            for item in resp.json()
            if item["id"] in stored
        }
        assert shown == pytest.approx(stored)

        _stack_id, ordered = _stack(client, [plain, flawed])
        assert ordered[0] == flawed
    finally:
        client.patch("/users/me/config", json={"smart_score_penalised_tags": None})


def test_hearting_a_member_makes_it_the_cover_and_unhearting_moves_nothing(env):
    client, server = env
    first, second, third = _insert(server, [{}, {}, {}])
    stack_id, ordered = _stack(client, [first, second, third])
    cover, middle, last = ordered

    resp = client.post(
        "/pictures/favourite", json={"picture_ids": [last], "favourite": True}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["covers_changed"] == [
        {"stack_id": stack_id, "picture_id": last, "previous_cover_id": cover}
    ]
    assert _order(server, stack_id) == [last, cover, middle]

    # The latest heart wins; the earlier favourite keeps its heart.
    resp = client.post(
        "/pictures/favourite", json={"picture_ids": [middle], "favourite": True}
    )
    assert resp.json()["covers_changed"][0]["picture_id"] == middle
    assert _order(server, stack_id) == [middle, last, cover]

    resp = client.post(
        "/pictures/favourite", json={"picture_ids": [middle], "favourite": False}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["covers_changed"] == []
    assert _order(server, stack_id) == [middle, last, cover]

    # Hearting the cover itself, or a loose picture, moves nothing.
    (loose,) = _insert(server, [{}])
    resp = client.post(
        "/pictures/favourite", json={"picture_ids": [middle, loose], "favourite": True}
    )
    assert resp.json()["covers_changed"] == []
    assert _order(server, stack_id) == [middle, last, cover]


def test_one_undo_takes_back_both_the_heart_and_the_cover(env):
    client, server = env
    first, second = _insert(server, [{}, {}])
    stack_id, ordered = _stack(client, [first, second])
    resp = client.post(
        "/pictures/favourite", json={"picture_ids": [ordered[1]], "favourite": True}
    )
    assert resp.json()["covers_changed"]
    assert _order(server, stack_id) == [ordered[1], ordered[0]]

    assert client.post("/operations/undo").status_code == 200
    assert _order(server, stack_id) == ordered

    def heart(session):
        return session.get(Picture, ordered[1]).favourite

    assert not server.vault.db.run_task(heart, priority=DBPriority.IMMEDIATE)


def test_putting_back_a_deleted_cover_never_lets_it_lead(env):
    """*Keep the old cover* after the old cover went to the Scrapheap."""
    client, server = env
    first, second, third = _insert(server, [{}, {}, {}])
    stack_id, ordered = _stack(client, [first, second, third])

    def scrap(session):
        pic = session.get(Picture, ordered[0])
        pic.deleted = True
        session.add(pic)
        session.commit()

    server.vault.db.run_task(scrap, priority=DBPriority.IMMEDIATE)
    resp = client.patch(
        f"/stacks/{stack_id}/members/{ordered[0]}", json={"position": 0}
    )
    assert resp.status_code == 200, resp.text
    assert _order(server, stack_id)[-1] == ordered[0]
    assert resp.json()["picture_ids"][-1] == ordered[0]


def test_a_stack_without_positions_never_leads_with_a_deleted_member(env):
    """A stack read before it has any order is sorted then, live members first."""
    client, server = env
    live, scrapped = _insert(server, [{}, {"favourite": True}])

    def make_unordered_stack(session):
        stack = PictureStack()
        session.add(stack)
        session.flush()
        for picture_id in (live, scrapped):
            pic = session.get(Picture, picture_id)
            pic.stack_id = stack.id
            pic.stack_position = None
            pic.deleted = picture_id == scrapped
            session.add(pic)
        session.commit()
        return int(stack.id)

    stack_id = server.vault.db.run_task(
        make_unordered_stack, priority=DBPriority.IMMEDIATE
    )
    resp = client.get(f"/stacks/{stack_id}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["picture_ids"][0] == live
    assert _order(server, stack_id) == [live, scrapped]


def test_a_bulk_heart_reports_every_stack_whose_cover_moved(env):
    client, server = env
    a1, a2, b1, b2, c1 = _insert(server, [{}, {}, {}, {}, {}])
    stack_a, order_a = _stack(client, [a1, a2])
    stack_b, order_b = _stack(client, [b1, b2])
    resp = client.post(
        "/pictures/favourite",
        json={"picture_ids": [order_a[1], order_b[1], c1], "favourite": True},
    )
    changed = {c["stack_id"]: c for c in resp.json()["covers_changed"]}
    assert set(changed) == {stack_a, stack_b}
    assert _order(server, stack_a)[0] == order_a[1]
    assert _order(server, stack_b)[0] == order_b[1]


@pytest.mark.parametrize(
    "place",
    [
        comfyui_service._assign_outputs_to_stack_front,
        image_plugin_service._assign_outputs_to_stack_top,
    ],
    ids=["comfyui-run", "filter"],
)
def test_an_edit_lands_first_in_its_stack_whichever_way_it_is_made(env, place):
    client, server = env
    cover, other, first_out, second_out = _insert(server, [{}, {}, {}, {}])
    stack_id, ordered = _stack(client, [cover, other])
    place(server, stack_id, [first_out, second_out])
    assert _order(server, stack_id) == [first_out, second_out, *ordered]

    def stack_exists(session):
        return session.get(PictureStack, stack_id) is not None

    assert server.vault.db.run_task(stack_exists, priority=DBPriority.IMMEDIATE)
