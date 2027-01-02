"""Grid rows carry the sets each picture is in (#3320).

The grid draws a coloured tab per set on each card, so ``fields=grid`` rows
carry ``set_ids``. A resource-scoped token is never told a picture's other
sets. One server for the module: each test seeds its own pictures and sets
and asserts on their ids.

The rows also carry ``thumbnail_version``, the token of the thumbnail URL the
card loads.
"""

import json
import os
import tempfile
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pixlstash.database import DBPriority
from pixlstash.db_models import Picture, PictureSet, PictureSetMember, PictureStack
from pixlstash.server import Server
from pixlstash.utils.service.filter_helpers import attach_picture_set_ids


@pytest.fixture(scope="module")
def env():
    with tempfile.TemporaryDirectory() as temp_dir:
        os.makedirs(os.path.join(temp_dir, "images"), exist_ok=True)
        config_path = os.path.join(temp_dir, "server-config.json")
        with open(config_path, "w") as f:
            json.dump({"port": 8000}, f)
        with Server(config_path) as server:
            client = TestClient(server.api)
            r = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert r.status_code == 200, r.text
            yield server, client


def _seed(server, tag):
    """Two sets and three pictures: one in both, one in one, one in none."""

    def insert(session):
        first = PictureSet(name=f"{tag} first")
        second = PictureSet(name=f"{tag} second")
        session.add(first)
        session.add(second)
        pictures = [Picture(file_path=f"{tag}_{i}.jpg", format="JPG") for i in range(3)]
        for picture in pictures:
            session.add(picture)
        session.flush()
        both, one, none = (p.id for p in pictures)
        session.add(PictureSetMember(set_id=first.id, picture_id=both))
        session.add(PictureSetMember(set_id=second.id, picture_id=both))
        session.add(PictureSetMember(set_id=second.id, picture_id=one))
        session.commit()
        return first.id, second.id, both, one, none

    return server.vault.db.run_task(insert, priority=DBPriority.IMMEDIATE)


def _owner_request():
    return SimpleNamespace(state=SimpleNamespace(token_scope=None))


def _scoped_request(set_id):
    scope = SimpleNamespace(resource_type="picture_set", resource_id=set_id)
    return SimpleNamespace(state=SimpleNamespace(token_scope=scope))


def test_grid_listing_rows_carry_their_set_ids(env):
    server, client = env
    first, second, both, one, none = _seed(server, "listing")

    rows = client.get("/pictures", params={"fields": "grid"}).json()
    by_id = {row["id"]: row for row in rows}
    assert by_id[both]["set_ids"] == sorted([first, second])
    assert by_id[one]["set_ids"] == [second]
    assert by_id[none]["set_ids"] == []

    batch = client.get("/pictures/stream", params={"fields": "grid"}).json()
    streamed = {row["id"]: row for row in batch["pictures"]}
    assert streamed[both]["set_ids"] == sorted([first, second])
    assert streamed[none]["set_ids"] == []


def test_a_full_listing_carries_no_set_ids(env):
    server, client = env
    _first, _second, both, _one, _none = _seed(server, "full")
    rows = client.get("/pictures").json()
    row = next(r for r in rows if r["id"] == both)
    assert row.get("set_ids") is None


def test_the_owner_sees_every_set_and_a_scoped_token_none(env):
    server, _client = env
    first, second, both, one, _none = _seed(server, "scope")

    owner_rows = [{"id": both}, {"id": one}]
    attach_picture_set_ids(server, _owner_request(), owner_rows)
    assert owner_rows[0]["set_ids"] == sorted([first, second])
    assert owner_rows[1]["set_ids"] == [second]

    # A link to the second set must not learn that the picture is also in the
    # first: the key is withheld whole, not narrowed.
    scoped_rows = [{"id": both}, {"id": one}]
    attach_picture_set_ids(server, _scoped_request(second), scoped_rows)
    assert all("set_ids" not in row for row in scoped_rows)


def test_grid_rows_carry_the_thumbnail_token_the_batch_answers(env):
    """A grid row's ``thumbnail_version`` is the ``?v=`` of the URL
    ``POST /pictures/thumbnails`` answers, so the grid can load each tile from
    its final URL before that answers. ``grid_lite`` rows carry it too."""
    server, client = env

    def insert(session):
        stack = PictureStack(name=None)
        session.add(stack)
        session.flush()
        pictures = [
            Picture(
                file_path=f"thumbver_{i}.jpg",
                format="JPG",
                thumbnail_width=320,
                thumbnail_height=240,
                orientation=6,
                stack_id=stack.id if i else None,
                stack_position=i - 1 if i else None,
            )
            for i in range(3)
        ]
        for picture in pictures:
            session.add(picture)
        session.commit()
        return stack.id, [p.id for p in pictures]

    stack_id, (alone, first, second) = server.vault.db.run_task(
        insert, priority=DBPriority.IMMEDIATE
    )
    answered = client.post(
        "/pictures/thumbnails", json={"ids": [alone, first, second]}
    ).json()
    token = {
        pid: answered[str(pid)]["thumbnail"].split("?v=")[1]
        for pid in (alone, first, second)
    }
    assert len(set(token.values())) == 3

    listed = {
        r["id"]: r for r in client.get("/pictures", params={"fields": "grid"}).json()
    }
    batch = client.get("/pictures/stream", params={"fields": "grid", "grid_lite": True})
    streamed = {r["id"]: r for r in batch.json()["pictures"]}
    stacked = client.get(f"/stacks/{stack_id}/pictures").json()

    assert listed[alone]["thumbnail_version"] == token[alone]
    assert streamed[alone]["thumbnail_version"] == token[alone]
    assert {r["id"]: r["thumbnail_version"] for r in stacked} == {
        first: token[first],
        second: token[second],
    }
