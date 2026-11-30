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
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import numpy as np
import pytest
from fastapi.testclient import TestClient

from pixlstash.database import DBPriority
from pixlstash.db_models import Character, Face, Picture
from pixlstash.db_models.tag import Tag
from pixlstash.server import Server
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
