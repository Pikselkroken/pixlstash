"""Tests for /pictures/stream and /pictures/count endpoints.

The streaming endpoint must return ``done=True`` based on the underlying SQL
row count, NOT on the post-filter row count.  Earlier implementations counted
post-filter results and terminated streaming prematurely whenever a batch
shrank (hidden-tag drops, stack-leader dedup).  The tests in this module pin
the correct behaviour, with particular emphasis on the post-filter shrinkage
case.
"""

from __future__ import annotations

import gc
import json
import os
import tempfile
import threading
from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from pixlstash.database import DBPriority
from pixlstash.db_models import Character, Face, Picture, PictureStack, Project
from pixlstash.db_models.tag import TAG_PENDING_SENTINEL, Tag
from pixlstash.event_types import EventType
from pixlstash.scoring.likeness_ranking_cache import LikenessRankingCache
from pixlstash.server import Server
from pixlstash.tasks.base_task import TaskStatus
from pixlstash.vault import Vault
from tests.authz_guard import no_spa_fallback  # noqa: F401

# The SPA catch-all answers unmatched GETs with 200, so a wrong URL can make a
# positive assertion vacuous. See tests/authz_guard.py.
pytestmark = pytest.mark.usefixtures("no_spa_fallback")


def _setup_server():
    tmp = tempfile.TemporaryDirectory()
    image_root = os.path.join(tmp.name, "images")
    os.makedirs(image_root, exist_ok=True)
    config_path = os.path.join(tmp.name, "server-config.json")
    with open(config_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"port": 0}))
    server = Server(config_path)
    client = TestClient(server.api)
    resp = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert resp.status_code == 200
    return tmp, client, server


@pytest.fixture(scope="module")
def shared_server():
    """One logged-in server for the tests that assert on their own pictures
    alone, so the pictures the others add do not change their answers."""
    tmp, client, server = _setup_server()
    try:
        yield client, server
    finally:
        server.close()
        tmp.cleanup()
        gc.collect()


def _seed_pictures(server, total: int, hidden_every: int | None = None):
    """Insert `total` pictures.

    When ``hidden_every`` is set, every ``hidden_every``-th picture gets a
    ``hide_me`` tag attached.  Returns the list of created picture IDs in
    insertion order and the set of IDs that have a hide_me tag.
    """

    def _insert(session):
        ids: list[int] = []
        hidden_ids: set[int] = set()
        for i in range(total):
            pic = Picture(
                file_path=f"pic_{i:04d}.jpg",
                score=0,
                imported_at=datetime.now(timezone.utc),
            )
            session.add(pic)
            session.flush()
            ids.append(pic.id)
            if hidden_every and (i % hidden_every == 0):
                session.add(Tag(picture_id=pic.id, tag="hide_me"))
                hidden_ids.add(pic.id)
        session.commit()
        return ids, hidden_ids

    return server.vault.db.run_task(_insert, priority=DBPriority.IMMEDIATE)


def _seed_character_pictures(server, total: int) -> tuple[int, list[int]]:
    """Create one character with exactly *total* directly assigned pictures."""

    def _insert(session):
        character = Character(name=f"Small group {total}")
        session.add(character)
        session.flush()
        ids: list[int] = []
        for index in range(total):
            picture = Picture(
                file_path=f"character_{total}_{index}.jpg",
                score=0,
                imported_at=datetime.now(timezone.utc),
            )
            session.add(picture)
            session.flush()
            session.add(
                Face(
                    picture_id=int(picture.id),
                    face_index=0,
                    character_id=int(character.id),
                    bbox=[0, 0, 16, 16],
                )
            )
            ids.append(int(picture.id))
        session.commit()
        return int(character.id), ids

    return server.vault.db.run_task(_insert, priority=DBPriority.IMMEDIATE)


def _drain_stream(client, *, batch_limit: int, extra_params: str = ""):
    """Repeatedly call /pictures/stream until done. Returns the concatenated
    list of pictures and the number of HTTP calls made."""
    pictures: list[dict] = []
    offset = 0
    calls = 0
    # Hard safety cap to prevent runaway loops if the endpoint misbehaves.
    while calls < 100:
        url = (
            f"/pictures/stream?offset={offset}&batch_limit={batch_limit}"
            f"&fields=grid{extra_params}"
        )
        resp = client.get(url)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        pictures.extend(body["pictures"])
        calls += 1
        if body["done"]:
            break
        new_offset = body["next_offset"]
        assert new_offset > offset, (
            f"next_offset ({new_offset}) did not advance past offset ({offset})"
        )
        offset = new_offset
    else:
        raise AssertionError(
            "stream did not finish within 100 calls - done flag never True"
        )
    return pictures, calls


def test_stream_completes_for_small_batch_smaller_than_total():
    tmp, client, server = _setup_server()
    try:
        ids, _ = _seed_pictures(server, total=25)
        pictures, calls = _drain_stream(client, batch_limit=10)
        # Total returned (deduped by id) equals total inserted.
        returned_ids = {p["id"] for p in pictures}
        assert returned_ids == set(ids)
        # 25 rows at batch_limit=10 -> 3 calls (10, 10, 5 with done=True on 3rd).
        assert calls == 3
    finally:
        server.close()
        tmp.cleanup()
        gc.collect()


def test_stream_done_when_total_below_batch_limit():
    tmp, client, server = _setup_server()
    try:
        ids, _ = _seed_pictures(server, total=5)
        resp = client.get("/pictures/stream?offset=0&batch_limit=100&fields=grid")
        assert resp.status_code == 200
        body = resp.json()
        assert body["done"] is True
        assert len(body["pictures"]) == 5
        assert body["next_offset"] == 5
        _ = ids
    finally:
        server.close()
        tmp.cleanup()
        gc.collect()


@pytest.mark.parametrize("total", [1, 3])
def test_small_character_stream_emits_its_partial_final_batch(total):
    tmp, client, server = _setup_server()
    try:
        character_id, ids = _seed_character_pictures(server, total)
        count = client.get(
            "/pictures/count",
            params={"character_id": character_id, "stack_leaders_only": "true"},
        )
        assert count.status_code == 200, count.text
        assert count.json()["count"] == total
        response = client.get(
            "/pictures/stream",
            params={
                "character_id": character_id,
                "stack_leaders_only": "true",
                "fields": "grid",
                "offset": 0,
                "batch_limit": 200,
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["done"] is True
        assert body["next_offset"] == total
        assert sorted(picture["id"] for picture in body["pictures"]) == sorted(ids)
    finally:
        server.close()
        tmp.cleanup()
        gc.collect()


def test_small_character_grid_reads_bypass_a_long_writer_slice():
    """A scan bucket on the writer queue cannot hold count/stream hostage."""
    tmp, client, server = _setup_server()
    release_writer = threading.Event()
    writer_started = threading.Event()
    writer_future = None
    try:
        character_id, ids = _seed_character_pictures(server, 1)

        def long_low_slice(_session):
            writer_started.set()
            assert release_writer.wait(timeout=10)

        writer_future = server.vault.db.submit_task(
            long_low_slice, priority=DBPriority.LOW
        )
        assert writer_started.wait(timeout=2)
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            request = executor.submit(
                client.get,
                "/pictures/stream",
                params={
                    "character_id": character_id,
                    "stack_leaders_only": "true",
                    "fields": "grid",
                    "offset": 0,
                    "batch_limit": 200,
                },
            )
            response = request.result(timeout=2)
            assert response.status_code == 200, response.text
            assert [row["id"] for row in response.json()["pictures"]] == ids
            assert writer_future.done() is False
        finally:
            release_writer.set()
            executor.shutdown(wait=True)
    finally:
        release_writer.set()
        if writer_future is not None:
            writer_future.result(timeout=2)
        server.close()
        tmp.cleanup()
        gc.collect()


def test_every_grid_listing_branch_answers_while_the_writer_is_held():
    """Unassigned, likeness, scrapheap and no-project grids read off the writer.

    Each branch of ``select_pictures_for_listing`` used to queue on the single
    writer thread, so one long write (an import batch, a tag pass) or one slow
    likeness page stalled every other grid read behind it.
    """
    tmp, client, server = _setup_server()
    release_writer = threading.Event()
    writer_started = threading.Event()
    writer_future = None
    try:
        vector = np.ones(8, dtype=np.float32).tobytes()

        def _insert(session):
            character = Character(name="Reference")
            session.add(character)
            session.flush()
            named, unnamed, heaped = (
                Picture(file_path=f"{name}.jpg", score=0, imported_at=now)
                for name, now in (
                    ("named", datetime.now(timezone.utc)),
                    ("unnamed", datetime.now(timezone.utc)),
                    ("heaped", datetime.now(timezone.utc)),
                )
            )
            heaped.deleted = True
            heaped.deleted_at = datetime.now(timezone.utc)
            session.add_all([named, unnamed, heaped])
            session.flush()
            for picture, character_id in ((named, character.id), (unnamed, None)):
                session.add(
                    Face(
                        picture_id=int(picture.id),
                        face_index=0,
                        character_id=character_id,
                        bbox=[0, 0, 16, 16],
                        features=vector,
                    )
                )
            session.commit()
            return int(character.id), int(named.id), int(unnamed.id), int(heaped.id)

        character_id, named, unnamed, heaped = server.vault.db.run_task(_insert)
        unassigned = {"character_id": "UNASSIGNED", "unassigned_by": "character"}
        likeness = {
            "sort": "CHARACTER_LIKENESS",
            "reference_character_id": character_id,
        }
        branches = [
            (unassigned, {unnamed}),
            (likeness, {named, unnamed}),
            ({"only_deleted": "true"}, {heaped}),
            ({"project_id": "UNASSIGNED"}, {named, unnamed}),
        ]

        def long_low_slice(_session):
            writer_started.set()
            assert release_writer.wait(timeout=20)

        writer_future = server.vault.db.submit_task(
            long_low_slice, priority=DBPriority.LOW
        )
        assert writer_started.wait(timeout=2)
        executor = ThreadPoolExecutor(max_workers=2 * len(branches))
        try:
            pending = []
            for params, expected in branches:
                stream = executor.submit(
                    client.get,
                    "/pictures/stream",
                    params={**params, "fields": "grid", "batch_limit": 200},
                )
                count = executor.submit(
                    client.get,
                    "/pictures/count",
                    params={**params, "stack_leaders_only": "true"},
                )
                pending.append((params, expected, stream, count))
            for params, expected, stream, count in pending:
                streamed = stream.result(timeout=5)
                assert streamed.status_code == 200, (params, streamed.text)
                ids = {row["id"] for row in streamed.json()["pictures"]}
                assert ids == expected, params
                counted = count.result(timeout=5)
                assert counted.status_code == 200, (params, counted.text)
                assert counted.json()["count"] == len(expected), params
            assert writer_future.done() is False
        finally:
            release_writer.set()
            executor.shutdown(wait=True)
    finally:
        release_writer.set()
        if writer_future is not None:
            writer_future.result(timeout=2)
        server.close()
        tmp.cleanup()
        gc.collect()


def test_text_search_and_tag_reads_answer_while_the_writer_is_held(
    shared_server, monkeypatch
):
    """Text search, the tag reads and the result thumbnails skip the writer queue.

    On a library still being tagged the writer is rarely idle, so a search that
    waited behind it ran past the client's 60 s timeout (#3230).
    """
    client, server = shared_server
    monkeypatch.setattr(server.vault, "generate_text_embedding", lambda q: None)
    monkeypatch.setattr(server.vault, "generate_clip_text_embedding", lambda q: None)

    def _insert(session):
        pic = Picture(
            file_path="held_writer_teapot.jpg",
            score=1,
            imported_at=datetime.now(timezone.utc),
        )
        session.add(pic)
        session.flush()
        session.add(Tag(picture_id=pic.id, tag="heldwriterteapot"))
        # A named face, so the thumbnails also read the person's name.
        character = Character(name="Held Writer Teapot Person")
        session.add(character)
        session.flush()
        session.add(
            Face(
                picture_id=pic.id,
                frame_index=0,
                face_index=0,
                character_id=character.id,
                bbox=[0, 0, 10, 10],
            )
        )
        session.commit()
        return int(pic.id)

    picture_id = server.vault.db.run_task(_insert)
    release_writer = threading.Event()
    writer_started = threading.Event()

    def long_low_slice(_session):
        writer_started.set()
        assert release_writer.wait(timeout=20)

    writer_future = server.vault.db.submit_task(long_low_slice, priority=DBPriority.LOW)
    executor = ThreadPoolExecutor(max_workers=6)
    try:
        # Generous: the shared server's own background work may be queued ahead.
        assert writer_started.wait(timeout=20)
        search = executor.submit(
            client.get,
            "/pictures/search",
            params={"query": "heldwriterteapot", "threshold": 0.01},
        )
        tags = executor.submit(client.get, "/tags")
        bulk = executor.submit(
            client.post,
            "/pictures/tags/bulk_fetch",
            json={"picture_ids": [picture_id]},
        )
        own_tags = executor.submit(client.get, f"/pictures/{picture_id}/tags")
        score = executor.submit(client.get, f"/pictures/{picture_id}/score")
        thumbs = executor.submit(
            client.post, "/pictures/thumbnails", json={"ids": [picture_id]}
        )
        found = search.result(timeout=5)
        assert found.status_code == 200, found.text
        assert picture_id in {row["id"] for row in found.json()}
        listed = tags.result(timeout=5)
        assert listed.status_code == 200, listed.text
        assert "heldwriterteapot" in {row["tag"] for row in listed.json()}
        fetched = bulk.result(timeout=5)
        assert fetched.status_code == 200, fetched.text
        assert [t["tag"] for t in fetched.json()[0]["tags"]] == ["heldwriterteapot"]
        own = own_tags.result(timeout=5)
        assert own.status_code == 200, own.text
        assert [t["tag"] for t in own.json()["tags"]] == ["heldwriterteapot"]
        scored = score.result(timeout=5)
        assert scored.status_code == 200, scored.text
        thumbnails = thumbs.result(timeout=5)
        assert thumbnails.status_code == 200, thumbnails.text
        assert [
            face["character_name"]
            for face in thumbnails.json()[str(picture_id)]["faces"]
        ] == ["Held Writer Teapot Person"], thumbnails.text
        assert writer_future.done() is False
    finally:
        release_writer.set()
        executor.shutdown(wait=True)
        writer_future.result(timeout=5)


def test_stack_folder_project_and_person_reads_answer_while_the_writer_is_held(
    shared_server,
):
    """The stack, folder, project, person, likeness, undo and training reads skip the writer.

    They queued on the single writer thread, so during an import each one
    waited for the batch in flight before it answered (#3254, #4569).
    """
    client, server = shared_server

    def _insert(session):
        stack = PictureStack(name=None)
        project = Project(name="held writer project")
        character = Character(name="Held Writer Person")
        stranger = Character(name="Held Writer Stranger")
        session.add_all([stack, project, character, stranger])
        session.flush()
        cover, member = (
            Picture(
                file_path=f"held_writer_stack_{position}.jpg",
                score=1,
                imported_at=datetime.now(timezone.utc),
                stack_id=stack.id,
                stack_position=position,
            )
            for position in (0, 1)
        )
        session.add_all([cover, member])
        session.flush()
        session.add(
            Face(
                picture_id=int(cover.id),
                face_index=0,
                character_id=int(character.id),
                bbox=[0, 0, 16, 16],
                features=np.ones(8, dtype=np.float32).tobytes(),
            )
        )
        session.commit()
        return (
            int(stack.id),
            int(cover.id),
            int(member.id),
            int(project.id),
            int(character.id),
            int(stranger.id),
        )

    stack_id, cover_id, member_id, project_id, character_id, stranger_id = (
        server.vault.db.run_task(_insert)
    )
    upload = BytesIO()
    Image.new("RGB", (8, 8)).save(upload, format="PNG")
    likeness = {"reference_character_id": character_id}
    reads = {
        "stack": ("get", f"/stacks/{stack_id}", {}),
        "stack pictures": ("get", f"/stacks/{stack_id}/pictures", {}),
        "picture stack": ("get", f"/pictures/{cover_id}/stack", {}),
        "reference folders": ("get", "/reference-folders", {}),
        "import folders": ("get", "/import-folders", {}),
        "project": ("get", f"/projects/{project_id}", {}),
        "project sets": ("get", f"/projects/{project_id}/picture_sets", {}),
        "attachments": ("get", f"/projects/{project_id}/attachments", {}),
        "reference pictures": (
            "get",
            f"/characters/{character_id}/reference_pictures",
            {},
        ),
        "likeness unassigned": (
            "get",
            f"/pictures/{cover_id}/character_likeness",
            {"params": {**likeness, "character_id": "UNASSIGNED"}},
        ),
        # Names the person on the face, so it reaches the face and reference reads.
        "likeness": (
            "get",
            f"/pictures/{cover_id}/character_likeness",
            {"params": {**likeness, "character_id": str(character_id)}},
        ),
        "likeness batch": (
            "post",
            "/pictures/character_likeness/batch",
            {
                "json": {
                    **likeness,
                    "picture_ids": [cover_id],
                    "character_id": str(character_id),
                }
            },
        ),
        # A person with no faces answers before any face detection.
        "upload likeness": (
            "post",
            "/pictures/score_character_likeness",
            {
                "data": {"reference_character_id": str(stranger_id)},
                "files": [("files", ("held.png", upload.getvalue(), "image/png"))],
            },
        ),
        "undo state": ("get", "/operations/undo-state", {}),
        "operations": ("get", "/operations", {}),
        "training dataset": (
            "get",
            "/training/dataset",
            {"params": {"character_id": character_id}},
        ),
    }
    release_writer = threading.Event()
    writer_started = threading.Event()

    def long_low_slice(_session):
        writer_started.set()
        assert release_writer.wait(timeout=30)

    writer_future = server.vault.db.submit_task(long_low_slice, priority=DBPriority.LOW)
    executor = ThreadPoolExecutor(max_workers=len(reads))
    try:
        # Generous: the shared server's own background work may be queued ahead.
        assert writer_started.wait(timeout=20)
        pending = {
            name: executor.submit(getattr(client, method), path, **kwargs)
            for name, (method, path, kwargs) in reads.items()
        }
        _done, blocked = wait(pending.values(), timeout=5)
        assert [name for name, f in pending.items() if f in blocked] == []
        answers = {name: future.result() for name, future in pending.items()}
        for name, answer in answers.items():
            assert answer.status_code == 200, (name, answer.text)
        assert answers["stack"].json()["picture_ids"] == [cover_id, member_id]
        assert answers["picture stack"].json()["id"] == stack_id
        assert answers["project"].json()["id"] == project_id
        assert answers["reference pictures"].json() == {
            "reference_picture_ids": [cover_id]
        }
        assert answers["likeness unassigned"].json()["eligible"] is False
        assert answers["likeness"].json()["ready"] is True
        assert answers["likeness"].json()["eligible"] is True
        assert [
            r["picture_id"] for r in answers["likeness batch"].json()["results"]
        ] == [cover_id]
        assert answers["upload likeness"].json()["results"] == [
            {"index": 0, "character_likeness": None, "eligible": False}
        ]
        assert "can_undo" in answers["undo state"].json()
        assert "folders" in answers["import folders"].json()
        assert answers["training dataset"].json()["character"]["id"] == character_id
        assert writer_future.done() is False
    finally:
        release_writer.set()
        executor.shutdown(wait=True)
        writer_future.result(timeout=20)


def test_stream_continues_when_hidden_tag_post_filter_shrinks_batches():
    """Regression test: hidden-tag filtering is applied in SQL so the stream
    returns exactly the visible pictures in the correct number of batches.

    Hidden-tag filtering moved from a Python post-filter into the SQL WHERE
    clause, so ``sql_count`` (the over-fetch probe result) now reflects only
    visible rows.  40 visible pictures / batch_limit 10 = 4 batches.
    """
    tmp, client, server = _setup_server()
    try:
        # Seed 60 pictures, every 3rd one tagged "hide_me" -> 20 hidden, 40 visible.
        ids, hidden_ids = _seed_pictures(server, total=60, hidden_every=3)
        assert len(hidden_ids) == 20

        # Configure the test user to hide that tag.
        resp = client.patch("/users/me/config", json={"hidden_tags": ["hide_me"]})
        assert resp.status_code == 200

        # Drain with a small batch so batching behaviour is visible per call.
        # apply_tag_filter=true activates hidden-tag SQL filtering server-side.
        pictures, calls = _drain_stream(
            client,
            batch_limit=10,
            extra_params="&apply_tag_filter=true",
        )
        returned_ids = {p["id"] for p in pictures}
        visible_ids = set(ids) - hidden_ids
        # All visible pictures must be returned; none of the hidden ones.
        assert returned_ids == visible_ids, (
            f"missing {len(visible_ids - returned_ids)} visible pictures; "
            f"contains {len(returned_ids & hidden_ids)} hidden pictures"
        )
        # SQL WHERE filters hidden tags, so sql_count reflects 40 visible rows.
        # 40 visible / batch_limit 10 = 4 calls (each returning 10 pictures
        # except the probe on the 4th which returns exactly 10 -> done=True).
        assert calls == 4, (
            f"expected 4 stream calls (40 visible rows / batch_limit 10); got {calls}"
        )
    finally:
        server.close()
        tmp.cleanup()
        gc.collect()


def test_stream_done_includes_partial_final_batch_smaller_than_limit():
    """If the final SQL batch returns fewer rows than batch_limit, done must
    be True on that same response - without an extra empty call."""
    tmp, client, server = _setup_server()
    try:
        ids, _ = _seed_pictures(server, total=12)
        pictures, calls = _drain_stream(client, batch_limit=10)
        assert len({p["id"] for p in pictures}) == len(ids)
        # 12 rows / batch_limit 10 -> 2 calls (10 + 2 with done=True).
        assert calls == 2
    finally:
        server.close()
        tmp.cleanup()
        gc.collect()


def test_count_endpoint_returns_total():
    tmp, client, server = _setup_server()
    try:
        ids, _ = _seed_pictures(server, total=17)
        resp = client.get("/pictures/count?fields=grid")
        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == len(ids)
    finally:
        server.close()
        tmp.cleanup()
        gc.collect()


def test_count_endpoint_excludes_hidden_tagged_pictures_when_filter_enabled():
    tmp, client, server = _setup_server()
    try:
        ids, hidden_ids = _seed_pictures(server, total=20, hidden_every=4)
        assert len(hidden_ids) == 5

        client.patch("/users/me/config", json={"hidden_tags": ["hide_me"]})

        resp = client.get("/pictures/count?fields=grid&apply_tag_filter=true")
        assert resp.status_code == 200
        body = resp.json()
        # The fast SELECT COUNT(*) path does not apply the hidden-tag post-filter,
        # so the count is an upper bound. It must be at least the filtered count
        # and no more than the total unfiltered count.
        filtered_count = len(ids) - len(hidden_ids)
        assert body["count"] >= filtered_count
        assert body["count"] <= len(ids)
    finally:
        server.close()
        tmp.cleanup()
        gc.collect()


def test_apply_tag_filter_1_hides_the_hidden_tags_wherever_it_is_read(shared_server):
    """``apply_tag_filter=1`` reads as ``true`` on every route that reads the
    raw parameter, as it does where a route declares it a ``bool``."""
    client, server = shared_server
    ids, hidden_ids = _seed_pictures(server, total=8, hidden_every=4)
    resp = client.patch("/users/me/config", json={"hidden_tags": ["hide_me"]})
    assert resp.status_code == 200, resp.text
    try:
        resp = client.post("/picture_sets", json={"name": "Everything"})
        set_id = resp.json()["picture_set"]["id"]
        for pic_id in ids:
            resp = client.post(f"/picture_sets/{set_id}/members/{pic_id}")
            assert resp.status_code == 200, resp.text

        resp = client.get("/pictures?fields=grid&apply_tag_filter=1")
        assert resp.status_code == 200, resp.text
        listed = {p["id"] for p in resp.json()}
        assert set(ids) - hidden_ids <= listed
        assert not hidden_ids & listed
        resp = client.get(f"/picture_sets/{set_id}?info=true&apply_tag_filter=1")
        assert resp.status_code == 200, resp.text
        assert resp.json()["picture_count"] == len(ids) - len(hidden_ids)
        # These count the whole library, so 1 is held against true and false.
        for url in ("/characters/ALL/summary", "/projects/UNASSIGNED/summary"):
            counts = {}
            for value in ("1", "true", "false"):
                resp = client.get(f"{url}?apply_tag_filter={value}")
                assert resp.status_code == 200, (url, resp.text)
                counts[value] = resp.json()["image_count"]
            assert counts["1"] == counts["true"] < counts["false"], (url, counts)
    finally:
        client.patch("/users/me/config", json={"hidden_tags": []})


def test_a_hidden_tag_hides_every_spelling_of_it_and_no_other_tag(
    shared_server, monkeypatch
):
    """A tag typed by hand is stored as it was typed, so a hidden tag hides
    every stored spelling: underscores, spaces and capitals of any alphabet.
    A tag that only looks alike stays, as does a picture still to be tagged."""
    client, server = shared_server
    monkeypatch.setattr(server.vault, "generate_text_embedding", lambda q: None)
    monkeypatch.setattr(server.vault, "generate_clip_text_embedding", lambda q: None)
    hidden_tags = ["long_hair", "жанна", "tag"]
    hides = ["long hair", "long_hair", "Long_Hair", "LONG  hair", "ЖАННА"]
    keeps = [
        "longhair",
        "long hairstyle",
        "very long hair",
        "жан",
        TAG_PENDING_SENTINEL,
    ]

    def _insert(session):
        ids = {}
        for tag in hides + keeps:
            pic = Picture(
                file_path=f"spelled {tag}.jpg",
                score=0,
                imported_at=datetime.now(timezone.utc),
            )
            session.add(pic)
            session.flush()
            session.add(Tag(picture_id=pic.id, tag=tag))
            session.add(Tag(picture_id=pic.id, tag="samovar"))
            ids[tag] = pic.id
        session.commit()
        return ids

    ids = server.vault.db.run_task(_insert, priority=DBPriority.IMMEDIATE)
    set_id = client.post("/picture_sets", json={"name": "Spelled"}).json()[
        "picture_set"
    ]["id"]
    for pic_id in ids.values():
        resp = client.post(f"/picture_sets/{set_id}/members/{pic_id}")
        assert resp.status_code == 200, resp.text

    def shown(url):
        resp = client.get(url)
        assert resp.status_code == 200, (url, resp.text)
        body = resp.json()
        rows = body["pictures"] if isinstance(body, dict) else body
        listed = {row["id"] for row in rows}
        return [tag for tag, pic_id in ids.items() if pic_id in listed]

    def count(url):
        resp = client.get(url)
        assert resp.status_code == 200, (url, resp.text)
        body = resp.json()
        if isinstance(body, list):
            return next(s["picture_count"] for s in body if s["id"] == set_id)
        return body["image_count"]

    lists = [
        "/pictures?fields=grid&",
        "/pictures/search?query=samovar&threshold=0.01&",
        f"/picture_sets/{set_id}?",
    ]
    counts = ["/picture_sets?", "/characters/ALL/summary?"]
    counts.append("/projects/UNASSIGNED/summary?")
    before = {url: count(f"{url}apply_tag_filter=true") for url in counts}
    resp = client.patch("/users/me/config", json={"hidden_tags": hidden_tags})
    assert resp.status_code == 200, resp.text
    try:
        for url in lists:
            assert shown(f"{url}apply_tag_filter=true") == keeps, url
            assert shown(f"{url}apply_tag_filter=false") == hides + keeps, url
        for url in counts:
            after = count(f"{url}apply_tag_filter=true")
            assert before[url] - after == len(hides), url
    finally:
        client.patch("/users/me/config", json={"hidden_tags": []})


def test_descending_and_shared_only_read_as_a_declared_bool(shared_server, monkeypatch):
    """``descending=1`` sorts high to low in the listing and in search, and
    ``shared_only=false`` (or ``0``) lists every picture."""
    client, server = shared_server
    monkeypatch.setattr(server.vault, "generate_text_embedding", lambda q: None)
    monkeypatch.setattr(server.vault, "generate_clip_text_embedding", lambda q: None)

    def _insert(session):
        by_score = {}
        for score in (1, 2, 3):
            pic = Picture(
                file_path=f"scored_{score}.jpg",
                score=score,
                imported_at=datetime.now(timezone.utc),
            )
            session.add(pic)
            session.flush()
            session.add(Tag(picture_id=pic.id, tag="coffee"))
            by_score[score] = pic.id
        session.commit()
        return by_score

    by_score = server.vault.db.run_task(_insert, priority=DBPriority.IMMEDIATE)
    high_to_low = [by_score[3], by_score[2], by_score[1]]

    def ours(resp):
        assert resp.status_code == 200, resp.text
        return [p["id"] for p in resp.json() if p["id"] in high_to_low]

    assert ours(client.get("/pictures?fields=grid&sort=SCORE&descending=1")) == (
        high_to_low
    )
    search = "/pictures/search?query=coffee&threshold=0.01&sort=SCORE&descending=1"
    assert ours(client.get(search)) == high_to_low
    for value in ("false", "0"):
        listed = ours(client.get(f"/pictures?fields=grid&shared_only={value}"))
        assert sorted(listed) == sorted(high_to_low), value


def test_listing_routes_read_offset_and_limit_as_the_route_types_them():
    """Text that is not a number in ``offset`` or ``limit`` is a validation
    error on every listing route, not a 500; a value the route accepts is read
    as the route parsed it, and the stream's batch is ``batch_limit``."""
    tmp, client, server = _setup_server()
    try:
        ids, _ = _seed_pictures(server, total=3)
        for url in (
            "/pictures/count?offset=abc",
            "/pictures/count?limit=abc",
            "/pictures/stream?limit=abc",
        ):
            resp = client.get(url)
            assert resp.status_code == 422, (url, resp.text)

        resp = client.get("/pictures/count?offset=1.0&limit=1.0")
        assert resp.status_code == 200, resp.text
        assert resp.json()["count"] == len(ids)

        resp = client.get("/pictures?fields=grid&offset=1.0&limit=1.0")
        assert resp.status_code == 200, resp.text
        assert len(resp.json()) == 1

        resp = client.get("/pictures/stream?offset=1.0&batch_limit=3")
        assert resp.status_code == 200, resp.text
        assert len(resp.json()["pictures"]) == len(ids) - 1

        resp = client.get("/pictures/stream?batch_limit=3&limit=1")
        assert resp.status_code == 200, resp.text
        assert {p["id"] for p in resp.json()["pictures"]} == set(ids)

        # Out of range is refused on every route that takes them: a negative
        # LIMIT means "no limit" to SQLite, and past 2**63 - 1 the bind
        # overflows into a 500.
        int64_max = 2**63 - 1
        for route in (
            "/pictures",
            "/pictures/stream",
            "/pictures/count",
            "/pictures/search?query=cat&",
        ):
            sep = "" if route.endswith("&") else "?"
            for param, value in (
                ("offset", -1),
                ("limit", -1),
                ("offset", int64_max + 1),
                ("limit", int64_max + 1),
                ("limit", 10**30),
            ):
                url = f"{route}{sep}{param}={value}"
                resp = client.get(url)
                assert resp.status_code == 422, (url, resp.text)

        # The bound itself is accepted: it is SQLite's ceiling, not a page cap.
        resp = client.get(f"/pictures?fields=grid&limit={int64_max}")
        assert resp.status_code == 200, resp.text
        assert {p["id"] for p in resp.json()} == set(ids)
        resp = client.get(f"/pictures/count?offset={int64_max}&limit={int64_max}")
        assert resp.status_code == 200, resp.text
        assert resp.json()["count"] == len(ids)
    finally:
        server.close()
        tmp.cleanup()
        gc.collect()


def test_listing_routes_refuse_a_score_that_is_not_an_integer():
    """``1.0`` passes the routes' integer score parameters, but the listing
    reads the score from the query string: it is a 422, as on search."""
    tmp, client, server = _setup_server()
    try:
        _seed_pictures(server, total=1)
        for url in (
            "/pictures?min_score=1.0",
            "/pictures/count?max_score=1.0",
            "/pictures/stream?min_score=1.0",
        ):
            resp = client.get(url)
            assert resp.status_code == 422, (url, resp.text)
    finally:
        server.close()
        tmp.cleanup()
        gc.collect()


def test_pictures_endpoint_paginates_correctly():
    """The non-stream /pictures endpoint must return all pictures when the
    caller advances offset by limit until fewer than limit results come back.

    55 pictures at limit=10 → 5 full pages + 1 partial (5 items) = 6 calls.
    A count not divisible by limit is chosen so the loop always terminates on a
    partial page (no extra empty sentinel call needed).
    """
    tmp, client, server = _setup_server()
    try:
        ids, _ = _seed_pictures(server, total=55)
        limit, offset, all_ids, calls = 10, 0, [], 0
        while True:
            resp = client.get(
                f"/pictures?fields=grid&limit={limit}&offset={offset}"
                "&sort=IMPORTED_AT&descending=true"
            )
            assert resp.status_code == 200
            page = resp.json()
            calls += 1
            all_ids.extend(p["id"] for p in page)
            if len(page) < limit:
                break
            offset += limit
        assert set(all_ids) == set(ids), (
            f"Expected {len(ids)} unique IDs; got {len(set(all_ids))}"
        )
        # 55 pictures / limit 10 → 6 calls (pages of 10,10,10,10,10,5).
        assert calls == 6, f"Expected 6 pages for 55 pictures at limit=10; got {calls}"
    finally:
        server.close()
        tmp.cleanup()
        gc.collect()


def _likeness_vector(*values: float) -> bytes:
    vector = np.zeros(8, dtype=np.float32)
    vector[: len(values)] = values
    return vector.tobytes()


def test_likeness_sort_ranks_once_per_grid_load():
    """#2870: the count and every page of one likeness grid share one ranking.

    Covers paging against a one-shot read (with ties), compute-once, a face
    assignment invalidating the ranking, and a smart-score event not doing so.
    """
    tmp, client, server = _setup_server()
    try:
        # Background passes over these file-less pictures fire events that
        # would drop the ranking mid-test and make the compute counts flaky.
        server.vault._work_planner.stop()
        candidate_features = [
            _likeness_vector(1.0),  # identical to the reference
            _likeness_vector(1.0, 1.0),  # tie
            _likeness_vector(1.0, 1.0),  # tie
            _likeness_vector(1.0, 2.0),
            _likeness_vector(1.0, 3.0),
            _likeness_vector(1.0, 4.0),
            _likeness_vector(0.0, 1.0),  # orthogonal: 0.0
            None,  # no features: 0.0, ties with the one above
            None,
        ]

        def _insert(session):
            character = Character(name="Likeness reference")
            session.add(character)
            session.flush()
            reference = Picture(
                file_path="likeness_ref.jpg",
                score=5,
                imported_at=datetime.now(timezone.utc),
            )
            session.add(reference)
            session.flush()
            session.add(
                Face(
                    picture_id=int(reference.id),
                    face_index=0,
                    character_id=int(character.id),
                    bbox=[0, 0, 16, 16],
                    features=_likeness_vector(1.0),
                )
            )
            # Insert in reverse so id order is not insertion-of-likeness order.
            face_ids = {}
            for index, features in reversed(list(enumerate(candidate_features))):
                picture = Picture(
                    file_path=f"likeness_{index}.jpg",
                    score=0,
                    imported_at=datetime.now(timezone.utc),
                )
                session.add(picture)
                session.flush()
                face = Face(
                    picture_id=int(picture.id),
                    face_index=0,
                    bbox=[0, 0, 16, 16],
                    features=features,
                )
                session.add(face)
                session.flush()
                face_ids[int(picture.id)] = int(face.id)
            session.commit()
            return int(character.id), face_ids

        character_id, face_ids = server.vault.db.run_task(
            _insert, priority=DBPriority.IMMEDIATE
        )
        cache = server.vault.likeness_rankings
        computes = []
        original_get_or_compute = cache.get_or_compute

        def counting_get_or_compute(key, compute):
            def wrapped():
                computes.append(key)
                return compute()

            return original_get_or_compute(key, wrapped)

        cache.get_or_compute = counting_get_or_compute
        params = {
            "sort": "CHARACTER_LIKENESS",
            "reference_character_id": character_id,
            "descending": "true",
            "character_id": "UNASSIGNED",
            # The grid sends this on the count too, so both share one key.
            "stack_leaders_only": "true",
        }

        def page(offset, limit):
            response = client.get(
                "/pictures/stream",
                params={
                    **params,
                    "fields": "grid",
                    "offset": offset,
                    "batch_limit": limit,
                },
            )
            assert response.status_code == 200, response.text
            return response.json()["pictures"]

        count = client.get("/pictures/count", params=params)
        assert count.status_code == 200, count.text
        assert count.json()["count"] == len(face_ids)
        assert len(computes) == 1

        # The grid's shape: first and tail pages at once, then the middle.
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(page, 0, 3)
            tail = executor.submit(page, 6, 3)
            first, tail = first.result(timeout=10), tail.result(timeout=10)
        paged = first + page(3, 3) + tail
        assert len(computes) == 1, "every page must slice the counted ranking"

        cache.clear()
        whole = page(0, 100)
        assert [row["id"] for row in paged] == [row["id"] for row in whole]
        assert len({row["id"] for row in whole}) == len(face_ids)
        # Equal likeness is ordered by picture id, so ties are stable.
        by_score = {}
        for row in whole:
            by_score.setdefault(round(row["character_likeness"], 6), []).append(
                row["id"]
            )
        tied = [ids for ids in by_score.values() if len(ids) > 1]
        assert len(tied) == 2, by_score
        for ids in tied:
            assert ids == sorted(ids), by_score

        # A smart-score rescore event does not drop the ranking.
        computes.clear()
        server.vault.notify(
            EventType.CHANGED_PICTURES,
            {"picture_ids": [whole[0]["id"]], "fields": ["smart_score"]},
        )
        page(0, 3)
        assert computes == []
        # A face event does, even when the request's key is unchanged.
        server.vault.notify(EventType.CHANGED_FACES)
        page(0, 3)
        assert len(computes) == 1

        # Assigning the top face to a character takes it out of Unassigned.
        top_id = whole[0]["id"]
        assigned = client.post(
            f"/characters/{character_id}/faces",
            json={"face_ids": [face_ids[top_id]]},
        )
        assert assigned.status_code == 200, assigned.text
        assert top_id not in {row["id"] for row in page(0, 100)}
    finally:
        server.close()
        tmp.cleanup()
        gc.collect()


def test_likeness_cache_drops_a_ranking_computed_across_a_clear():
    """A ranking computed while the generation moves is returned, not stored."""
    cache = LikenessRankingCache()
    calls = []

    def compute_racing_a_write():
        calls.append(1)
        cache.clear()
        return [(1, 0.5)]

    assert cache.get_or_compute("key", compute_racing_a_write) == [(1, 0.5)]
    assert cache.get_or_compute("key", lambda: [(2, 0.4)]) == [(2, 0.4)]
    assert cache.get_or_compute("key", lambda: [(3, 0.3)]) == [(2, 0.4)]
    assert calls == [1]
    # A hit holds the key's lock too; no key (a whole candidate set) is kept.
    assert cache._key_locks == {}


def test_likeness_cache_ignores_only_events_that_cannot_reorder():
    cache = LikenessRankingCache()
    kept = [
        (EventType.CHANGED_TAGS, None),
        (EventType.CHANGED_PICTURES, {"fields": ["smart_score"]}),
        (EventType.CHANGED_PICTURES, {"fields": ["ocr_text", "smart_score"]}),
    ]
    dropped = [
        (EventType.CHANGED_FACES, None),
        (EventType.CHANGED_PICTURES, [1, 2]),
        (EventType.CHANGED_PICTURES, {"picture_ids": [1]}),
        (EventType.CHANGED_PICTURES, {"fields": ["smart_score", "faces"]}),
        (EventType.RESTORE_COMPLETED, None),
    ]
    for event_type, data in kept:
        generation = cache.generation
        cache.on_event(event_type, data)
        assert cache.generation == generation, (event_type, data)
    for event_type, data in dropped:
        generation = cache.generation
        cache.on_event(event_type, data)
        assert cache.generation > generation, (event_type, data)


def test_likeness_cache_computes_once_for_concurrent_misses():
    cache = LikenessRankingCache()
    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow_compute():
        calls.append(1)
        started.set()
        assert release.wait(timeout=5)
        return [(1, 0.9)]

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(cache.get_or_compute, "key", slow_compute)
        assert started.wait(timeout=5)
        second = executor.submit(cache.get_or_compute, "key", slow_compute)
        release.set()
        assert first.result(timeout=5) == second.result(timeout=5) == [(1, 0.9)]
    assert calls == [1]
    assert cache._key_locks == {}


def test_face_extraction_clears_likeness_rankings():
    """Face extraction writes faces without an event, so it clears explicitly."""
    vault = Vault.__new__(Vault)
    vault.likeness_rankings = LikenessRankingCache()
    vault._notify_worker_ids_processed = lambda *_args: None
    vault._process_pending_character_assignments = lambda _ids: None
    deferred_write = Future()
    task = SimpleNamespace(
        type="FaceExtractionTask",
        status=TaskStatus.COMPLETED,
        result={"changed": [(None, 7, None, None)], "picture_ids": [7]},
        params={},
        pending_writes=[deferred_write],
    )

    generation = vault.likeness_rankings.generation
    Vault._on_task_completed(vault, task, None)
    assert vault.likeness_rankings.generation > generation

    # The face rows land after the handler: their landing clears again.
    generation = vault.likeness_rankings.generation
    deferred_write.set_result(None)
    assert vault.likeness_rankings.generation > generation


def test_random_sort_is_stable_per_seed_and_shows_every_stack_member(
    shared_server,
):
    """Random keeps one order across pages and reloads for a seed, gives
    another order for another seed, and lists every member of a stack even
    when the grid asks for stack leaders (#3822)."""
    client, server = shared_server

    def _insert(session):
        loose = [Picture(file_path=f"random_sort/loose_{i:02d}.jpg") for i in range(40)]
        session.add_all(loose)
        stack = PictureStack()
        session.add(stack)
        session.flush()
        members = [
            Picture(
                file_path=f"random_sort/member_{i}.jpg",
                stack_id=stack.id,
                stack_position=i,
            )
            for i in range(3)
        ]
        session.add_all(members)
        session.commit()
        return [p.id for p in loose], [p.id for p in members]

    loose_ids, member_ids = server.vault.db.run_task(
        _insert, priority=DBPriority.IMMEDIATE
    )
    every_id = set(loose_ids) | set(member_ids)
    scope = "fields=grid&file_path_prefix=random_sort&sort=RANDOM"

    def listed(seed, *, limit=None, offset=0):
        page = f"&limit={limit}&offset={offset}" if limit is not None else ""
        resp = client.get(f"/pictures?{scope}&sort_seed={seed}{page}")
        assert resp.status_code == 200, resp.text
        return [p["id"] for p in resp.json()]

    whole = listed(11)
    assert set(whole) == every_id
    assert len(whole) == len(every_id)
    paged = []
    for offset in range(0, len(whole), 7):
        paged.extend(listed(11, limit=7, offset=offset))
    assert paged == whole
    assert listed(11) == whole
    other = listed(12)
    assert set(other) == every_id
    assert other != whole
    assert whole not in (sorted(whole), sorted(whole, reverse=True))

    streamed, _ = _drain_stream(
        client,
        batch_limit=9,
        extra_params="&file_path_prefix=random_sort&sort=RANDOM&sort_seed=11"
        "&stack_leaders_only=true",
    )
    assert [p["id"] for p in streamed] == whole
    count = client.get(
        "/pictures/count?stack_leaders_only=true&file_path_prefix=random_sort"
        "&sort=RANDOM&sort_seed=11"
    )
    assert count.status_code == 200, count.text
    assert count.json()["count"] == len(every_id)

    refused = client.get(f"/pictures?{scope}&sort_seed=soon")
    assert refused.status_code == 422, refused.text
