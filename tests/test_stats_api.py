"""Tests for the GET /pictures/stats endpoint."""

import gc
import itertools
import json
import os
import re
import tempfile
import time
from collections import Counter

from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import delete

import pixlstash.routes.pictures as pictures_module  # noqa: F401  (kept for backward compat with other tests)
from pixlstash.utils.service import picture_stats as picture_stats_module
from pixlstash.utils.service.picture_stats import (
    STATS_TTL,
    clear_stats_cache,
    get_cached_picture_stats,
)
from pixlstash.db_models import Tag
from pixlstash.tasks import TaskType
from pixlstash.server import Server
from tests.utils import quiesce_background_work, upload_pictures_and_wait

PICTURES_DIR = os.path.join(os.path.dirname(__file__), "..", "pictures")


def _setup():
    temp_dir = tempfile.TemporaryDirectory()
    image_root = os.path.join(temp_dir.name, "images")
    os.makedirs(image_root, exist_ok=True)
    server_config_path = os.path.join(temp_dir.name, "server-config.json")
    with open(server_config_path, "w") as f:
        f.write(json.dumps({"port": 8000}))
    server = Server(server_config_path)
    client = TestClient(server.api)
    resp = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert resp.status_code == 200
    return temp_dir, client, server


def _upload_picture(client, filename="Bad1.png"):
    img_path = os.path.join(PICTURES_DIR, filename)
    with open(img_path, "rb") as f:
        result = upload_pictures_and_wait(
            client, [("file", (filename, f, "image/png"))]
        )
    assert result["status"] == "completed"
    results = result.get("results") or []
    assert results, "No pictures imported"
    return results[0]["picture_id"]


def test_stats_basic_counts():
    """Total, tagged, untagged counts are accurate and response shape is correct."""
    temp_dir, client, server = _setup()
    clear_stats_cache()
    try:
        pic_id1 = _upload_picture(client, "Bad1.png")
        _upload_picture(client, "Bad2.png")

        # Tag one picture only.
        resp = client.post(f"/pictures/{pic_id1}/tags", json={"tag": "solo_tag"})
        assert resp.status_code == 200

        clear_stats_cache()
        resp = client.get("/pictures/stats")
        assert resp.status_code == 200
        data = resp.json()

        assert data["total"] == 2
        assert data["tagged"] == 1
        assert data["untagged"] == 1
        assert data["total_tags"] == 1
        assert isinstance(data["avg_tags_per_image"], float)
        assert isinstance(data["top_tags"], list)
        assert any(t["tag"] == "solo_tag" for t in data["top_tags"])
        # By default these expensive sections are empty.
        assert data["top_cooccurrences"] == []
        assert data["confidence_histogram"] == []
        assert data["score_distribution"] == []
        assert data["smart_score_distribution"] == []
        assert data["resolution_distribution"] == []
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_tagged_average_and_total_come_from_one_pass_over_the_tags():
    """The three per-picture tag aggregates share one grouped read.

    Each grouped or distinct read of ``tag.picture_id`` scans every tag row
    in scope, so the numbers must come from one.
    """
    temp_dir, client, server = _setup()
    clear_stats_cache()
    try:
        two_tags = _upload_picture(client, "Bad1.png")
        one_tag = _upload_picture(client, "Bad2.png")
        _upload_picture(client, "Changed1.png")
        for pid, tag in ((two_tags, "a_tag"), (two_tags, "b_tag"), (one_tag, "a_tag")):
            resp = client.post(f"/pictures/{pid}/tags", json={"tag": tag})
            assert resp.status_code == 200, resp.text

        grouped = []

        def watch(_conn, _cursor, statement, _params, _context, _many):
            collapsed = " ".join(statement.split()).lower()
            # Background finders read through the same engine, and some group
            # by tag.picture_id too; only the stats reads leave out the
            # sentinel tags.
            if "tag.tag not like" in collapsed and (
                "group by tag.picture_id" in collapsed
                or "distinct tag.picture_id" in collapsed
            ):
                grouped.append(collapsed)

        engine = server.vault.db._engine
        clear_stats_cache()
        event.listen(engine, "before_cursor_execute", watch)
        try:
            data = client.get("/pictures/stats").json()
        finally:
            event.remove(engine, "before_cursor_execute", watch)

        assert (data["tagged"], data["avg_tags_per_image"], data["total_tags"]) == (
            2,
            1.5,
            3,
        )
        assert len(grouped) == 1, grouped
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_stats_tag_filter_reduces_total():
    """Passing tag= restricts the picture population used for counting."""
    temp_dir, client, server = _setup()
    clear_stats_cache()
    try:
        pic_id1 = _upload_picture(client, "Bad1.png")
        _upload_picture(client, "Bad2.png")

        client.post(f"/pictures/{pic_id1}/tags", json={"tag": "rare_filter_tag"})

        clear_stats_cache()
        resp = client.get("/pictures/stats?tag=rare_filter_tag")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 1

        clear_stats_cache()
        resp = client.get("/pictures/stats?tag=nonexistent_tag_xyz")
        assert resp.status_code == 200
        assert resp.json()["total"] == 0
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_stats_score_filter():
    """min_score/max_score params restrict the picture population."""
    temp_dir, client, server = _setup()
    clear_stats_cache()
    try:
        pic_id1 = _upload_picture(client, "Bad1.png")
        pic_id2 = _upload_picture(client, "Bad2.png")

        client.patch(f"/pictures/{pic_id1}", json={"score": 5})
        client.patch(f"/pictures/{pic_id2}", json={"score": 2})

        clear_stats_cache()
        resp = client.get("/pictures/stats?min_score=4")
        assert resp.status_code == 200
        assert resp.json()["total"] == 1

        clear_stats_cache()
        resp = client.get("/pictures/stats?max_score=3")
        assert resp.status_code == 200
        assert resp.json()["total"] == 1

        clear_stats_cache()
        resp = client.get("/pictures/stats?min_score=1&max_score=5")
        assert resp.status_code == 200
        assert resp.json()["total"] == 2
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_stats_include_picture():
    """include=picture returns score_distribution, smart_score_distribution, resolution_distribution."""
    temp_dir, client, server = _setup()
    clear_stats_cache()
    try:
        pic_id = _upload_picture(client, "Bad1.png")
        client.patch(f"/pictures/{pic_id}", json={"score": 3})

        clear_stats_cache()
        resp = client.get("/pictures/stats?include=picture")
        assert resp.status_code == 200
        data = resp.json()

        score_dist = data["score_distribution"]
        assert isinstance(score_dist, list)
        labels = [entry["label"] for entry in score_dist]
        assert "3" in labels
        entry_3 = next(e for e in score_dist if e["label"] == "3")
        assert entry_3["count"] == 1

        assert isinstance(data["smart_score_distribution"], list)
        assert len(data["smart_score_distribution"]) > 0
        assert isinstance(data["resolution_distribution"], list)
        assert len(data["resolution_distribution"]) > 0
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_unscored_histogram_bucket_matches_what_the_unscored_filter_returns():
    """The Unscored bar and ``unscored=1`` must agree, score 0 included.

    Clicking the current star again writes a literal 0 via ``POST
    /pictures/apply-scores``, and nothing normalises it back to NULL. The
    histogram used to read only the NULL group, so a score-0 picture fell into no
    bucket at all: the bars did not sum to the library and the sidebar count
    disagreed with the grid on the very first click.
    """
    temp_dir, client, server = _setup()
    clear_stats_cache()
    try:
        cleared = _upload_picture(client, "Bad1.png")
        never = _upload_picture(client, "Bad2.png")
        rated = _upload_picture(client, "Changed1.png")

        resp = client.post(
            "/pictures/apply-scores",
            json={"scores": {str(cleared): 0, str(rated): 4}, "only_unscored": False},
        )
        assert resp.status_code == 200

        clear_stats_cache()
        data = client.get("/pictures/stats?include=picture").json()
        score_dist = {e["label"]: e["count"] for e in data["score_distribution"]}
        assert score_dist["Unscored"] == 2, "score 0 belongs in Unscored with NULL"
        assert score_dist["4"] == 1
        assert sum(score_dist.values()) == data["total"], (
            "every picture lands in exactly one bar"
        )

        resp = client.get("/pictures?unscored=1&limit=100")
        assert resp.status_code == 200
        returned = {p["id"] for p in resp.json()}
        assert returned == {cleared, never}, "both NULL and 0, and nothing rated"
        assert len(returned) == score_dist["Unscored"]

        # The over-blocking direction: the rated picture is still reachable, and
        # an unfiltered listing is unaffected.
        resp = client.get("/pictures?min_score=1&limit=100")
        assert {p["id"] for p in resp.json()} == {rated}
        resp = client.get("/pictures?limit=100")
        assert {p["id"] for p in resp.json()} == {cleared, never, rated}

        # The param reaches the stats population too, so the sidebar totals track
        # the grid rather than the whole library.
        clear_stats_cache()
        assert client.get("/pictures/stats?unscored=1").json()["total"] == 2
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_stats_include_cooc():
    """include=cooc returns top_cooccurrences when two tags share a picture."""
    temp_dir, client, server = _setup()
    clear_stats_cache()
    try:
        pic_id = _upload_picture(client, "Bad1.png")
        client.post(f"/pictures/{pic_id}/tags", json={"tag": "cooc_a"})
        client.post(f"/pictures/{pic_id}/tags", json={"tag": "cooc_b"})

        clear_stats_cache()
        resp = client.get("/pictures/stats?include=cooc")
        assert resp.status_code == 200
        data = resp.json()

        cooc = data["top_cooccurrences"]
        assert isinstance(cooc, list)
        assert len(cooc) > 0
        pair = cooc[0]
        assert set(pair["tags"]) == {"cooc_a", "cooc_b"}
        assert pair["count"] == 1
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def _assert_top_pairs(top, tags_by_picture, keep=lambda a, b: True):
    """Assert *top* holds the ten most frequent tag pairs, ties in any order."""
    counts = Counter(
        pair
        for tags in tags_by_picture.values()
        for pair in itertools.combinations(sorted(tags), 2)
        if keep(*pair)
    )
    assert [p["count"] for p in top] == sorted(counts.values(), reverse=True)[:10]
    assert all(counts[tuple(p["tags"])] == p["count"] for p in top), top


def test_top_cooccurrences_are_counted_without_pairing_every_tag_row():
    """The top pairs are the most frequent, and no read joins every tag row.

    s00-s15, as many tags as the first pairing takes, each sit on their own
    three of the six pictures, so any two share at most two. z_x and z_y are
    on three pictures too but sort after them, and their pair is the only one
    on three. One picture holds 64 more tags than a mask has bits.
    """
    temp_dir, client, server = _setup()
    clear_stats_cache()
    try:
        # The tagger adds its own tags beside the ones placed below.
        server.vault._planner_work_finders.pop(TaskType.TAGGER)
        server.vault._work_planner.detach_finders([TaskType.TAGGER])
        pictures = [
            _upload_picture(client, name)
            for name in (
                "Bad1.png",
                "Bad2.png",
                "Changed1.png",
                "Reference1.png",
                "TaggerTest.png",
                "TaggerTest2.png",
            )
        ]
        quiesce_background_work(server)
        tags = {pid: set() for pid in pictures}
        trios = itertools.combinations(pictures, 3)
        for n, trio in enumerate(itertools.islice(trios, 16)):
            for pid in trio:
                tags[pid].add(f"s{n:02d}")
        for pid in pictures[:2]:
            tags[pid] |= {"a_x", "a_y"}
        for pid in pictures[3:]:
            tags[pid] |= {"z_x", "z_y"}
        tags[pictures[5]] |= {f"m{n:02d}" for n in range(64)}

        def replace(session):
            session.exec(delete(Tag).where(Tag.picture_id.in_(pictures)))
            session.add_all(
                Tag(picture_id=pid, tag=tag) for pid in pictures for tag in tags[pid]
            )
            session.commit()

        server.vault.db.run_task(replace)
        engine = server.vault.db._engine

        def read(query=""):
            """The top pairs of one stats read, and its reads joining tag rows."""
            joined = []

            def watch(_conn, _cursor, statement, _params, _context, _many):
                if re.search(r"\w+\.tag < \w+\.tag", statement):
                    joined.append(statement)

            clear_stats_cache()
            event.listen(engine, "before_cursor_execute", watch)
            try:
                data = client.get(f"/pictures/stats?include=cooc{query}").json()
            finally:
                event.remove(engine, "before_cursor_execute", watch)
            return data["top_cooccurrences"], joined

        top, joined = read()
        assert joined == []
        _assert_top_pairs(top, tags)

        # m00's picture alone: every tag can rank, more than a mask has bits.
        top, _ = read("&tag=m00")
        _assert_top_pairs(top, {pictures[5]: tags[pictures[5]]})

        def penalise(*names):
            resp = client.patch(
                "/users/me/config", json={"smart_score_penalised_tags": list(names)}
            )
            assert resp.status_code == 200, resp.text

        penalise("a_y", "s05")
        top, _ = read("&only_penalised=1")
        _assert_top_pairs(top, tags, lambda a, b: {a, b} & {"a_y", "s05"})
        top, _ = read("&only_penalised=both")
        _assert_top_pairs(top, tags, lambda a, b: {a, b} <= {"a_y", "s05"})

        # Only a_x's two pictures can hold a pair with a_x.
        penalise("a_x")
        _, joined = read("&only_penalised=1")
        assert joined == []
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_stats_include_conf():
    """include=conf returns non-empty confidence_histogram and regular_tags."""
    temp_dir, client, server = _setup()
    clear_stats_cache()
    try:
        pic_id = _upload_picture(client, "Bad1.png")
        client.post(f"/pictures/{pic_id}/tags", json={"tag": "conf_tag"})

        clear_stats_cache()
        resp = client.get("/pictures/stats?include=conf")
        assert resp.status_code == 200
        data = resp.json()

        assert isinstance(data["confidence_histogram"], list)
        assert isinstance(data["regular_tags"], list)
        assert "conf_tag" in data["regular_tags"]
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_stats_cache_holds_at_most_its_cap_dropping_the_oldest(monkeypatch):
    """Distinct query params cannot grow the cache past its cap."""
    computed = []

    def compute(vault, params):
        computed.append(params)
        return {"for": params}

    monkeypatch.setattr(picture_stats_module, "compute_picture_stats", compute)
    monkeypatch.setattr(picture_stats_module, "STATS_CACHE_MAX_ENTRIES", 2)
    clear_stats_cache()
    try:
        for key in ("a", "b", "c", "c", "a"):
            assert get_cached_picture_stats(None, key, key) == {"for": key}
        # "c" came from the cache; "a", the oldest of three, had been dropped.
        assert computed == ["a", "b", "c", "a"]
    finally:
        clear_stats_cache()


def test_a_result_computed_across_a_clear_is_not_cached(monkeypatch):
    """A clear during the compute may follow a change the result predates."""
    computed = []

    def compute(vault, params):
        computed.append(params)
        if len(computed) == 1:
            clear_stats_cache()
        return {"for": params}

    monkeypatch.setattr(picture_stats_module, "compute_picture_stats", compute)
    clear_stats_cache()
    try:
        for _ in range(2):
            assert get_cached_picture_stats(None, "a", "a") == {"for": "a"}
        assert computed == ["a", "a"]
    finally:
        clear_stats_cache()


def test_stats_cache_expires_after_ttl(monkeypatch):
    """After the TTL elapses the result is recomputed from the database."""
    temp_dir, client, server = _setup()
    clear_stats_cache()
    try:
        _upload_picture(client, "Bad1.png")

        clear_stats_cache()
        resp1 = client.get("/pictures/stats")
        assert resp1.status_code == 200
        assert resp1.json()["total"] == 1

        # Expire the cache entry by back-dating its timestamp.
        expired_ts = time.monotonic() - (STATS_TTL + 1)
        for key in list(picture_stats_module._stats_cache.keys()):
            _, data = picture_stats_module._stats_cache[key]
            picture_stats_module._stats_cache[key] = (expired_ts, data)

        _upload_picture(client, "Bad2.png")

        resp2 = client.get("/pictures/stats")
        assert resp2.status_code == 200
        assert resp2.json()["total"] == 2, (
            "Stats should be recomputed after TTL expires"
        )
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_stats_scrapheap_view_reads_deleted_only():
    """``only_deleted=true`` (what the Scrapheap panel sends) counts the heap."""
    temp_dir, client, server = _setup()
    clear_stats_cache()
    try:
        live = _upload_picture(client, "Bad1.png")
        gone = _upload_picture(client, "Bad2.png")
        assert (
            client.post(f"/pictures/{live}/tags", json={"tag": "live_tag"}).status_code
            == 200
        )
        assert (
            client.post(f"/pictures/{gone}/tags", json={"tag": "gone_tag"}).status_code
            == 200
        )
        assert client.delete(f"/pictures/{gone}").status_code == 200

        for params in ({"only_deleted": "true"}, {"character_id": "SCRAPHEAP"}):
            clear_stats_cache()
            response = client.get("/pictures/stats", params=params)
            assert response.status_code == 200, (params, response.text)
            data = response.json()
            assert data["total"] == 1, params
            assert [t["tag"] for t in data["top_tags"]] == ["gone_tag"], params

        clear_stats_cache()
        response = client.get("/pictures/stats")
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["total"] == 1
        assert [t["tag"] for t in data["top_tags"]] == ["live_tag"]
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()
