"""Tests for authentication, config, picture listing, tags, and score API."""

import asyncio
import gc
import json
import logging
import os
import tempfile
import threading
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient

from pixlstash.db_models import Picture
from pixlstash.event_types import EventType
from pixlstash.server import Server
from pixlstash.tasks.base_task import TaskStatus
from pixlstash.tasks import TaskType
from pixlstash.vault import Vault
from pixlstash.utils.service import user_settings_utils
from pixlstash.utils.service.smart_score_invalidation import InteractiveRescoreRegistry
from tests.utils import upload_pictures_and_wait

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


def _patch_twice_on_one_loop(server, client, path, first, second, first_held):
    """PATCH *path* with *first*, then with *second* once *first_held* is set
    (or the first has finished), both on one event loop as the server's own
    loop serves them. ``TestClient`` gives each request a loop of its own."""

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.api),
            base_url="http://testserver/api/v1",
            cookies={"session_id": client.cookies.get("session_id")},
        ) as loop_client:
            earlier = asyncio.ensure_future(loop_client.patch(path, json=first))
            while not first_held.is_set() and not earlier.done():  # noqa: ASYNC110 - set from a thread
                await asyncio.sleep(0.01)
            later = await loop_client.patch(path, json=second)
            return await earlier, later

    return asyncio.run(scenario())


def test_logout_clears_session():
    temp_dir, client, server = _setup()
    try:
        resp = client.get("/check-session")
        assert resp.status_code == 200

        resp = client.post("/logout")
        assert resp.status_code == 200

        resp = client.get("/check-session")
        assert resp.status_code == 401
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_check_session_unauthenticated():
    temp_dir, client, server = _setup()
    try:
        client.post("/logout")
        resp = client.get("/check-session")
        assert resp.status_code == 401
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_api_token_lifecycle():
    temp_dir, client, server = _setup()
    try:
        resp = client.post("/users/me/token", json={"description": "test token"})
        assert resp.status_code == 200
        token_id = resp.json().get("token_id")
        assert token_id

        resp = client.get("/users/me/token")
        assert resp.status_code == 200
        assert any(t["id"] == token_id for t in resp.json())

        resp = client.delete(f"/users/me/token/{token_id}")
        assert resp.status_code == 200

        resp = client.get("/users/me/token")
        assert resp.status_code == 200
        assert not any(t["id"] == token_id for t in resp.json())
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_get_user_config():
    temp_dir, client, server = _setup()
    try:
        resp = client.get("/users/me/config")
        assert resp.status_code == 200
        assert isinstance(resp.json(), dict)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_patch_user_config():
    temp_dir, client, server = _setup()
    try:
        resp = client.patch("/users/me/config", json={"theme_mode": "dark"})
        assert resp.status_code == 200

        resp = client.get("/users/me/config")
        assert resp.status_code == 200
        assert resp.json().get("theme_mode") == "dark"

        # Mouse preferences (#2138): defaults, a round trip, a refusal, and a
        # blank (stored NULL) reading back as the default.
        assert resp.json()["grid_open_gesture"] == "double"
        assert resp.json()["viewer_wheel_action"] == "zoom"
        resp = client.patch(
            "/users/me/config",
            json={"grid_open_gesture": "single", "viewer_wheel_action": "browse"},
        )
        assert resp.status_code == 200
        cfg = client.get("/users/me/config").json()
        assert cfg["grid_open_gesture"] == "single"
        assert cfg["viewer_wheel_action"] == "browse"
        for bad in ({"grid_open_gesture": "triple"}, {"viewer_wheel_action": "pan"}):
            assert client.patch("/users/me/config", json=bad).status_code == 400
        resp = client.patch(
            "/users/me/config",
            json={"grid_open_gesture": "", "viewer_wheel_action": ""},
        )
        assert resp.status_code == 200
        cfg = client.get("/users/me/config").json()
        assert cfg["grid_open_gesture"] == "double"
        assert cfg["viewer_wheel_action"] == "zoom"

        # Set tabs on grid cards (#3320): on by default, and the off sticks.
        assert cfg["show_set_tabs"] is True
        resp = client.patch("/users/me/config", json={"show_set_tabs": False})
        assert resp.status_code == 200
        assert client.get("/users/me/config").json()["show_set_tabs"] is False

        # What's changed (#2145): defaults, a round trip, refusals, and a reset.
        cfg = client.get("/users/me/config").json()
        assert cfg["last_seen_version"] is None
        assert cfg["whats_changed"] is None
        resp = client.patch(
            "/users/me/config",
            json={
                "last_seen_version": " 2.0.0 ",
                "whats_changed": {
                    "done": ["click", "close", "click"],
                    "checklist": False,
                    "card": True,
                },
            },
        )
        assert resp.status_code == 200
        cfg = client.get("/users/me/config").json()
        assert cfg["last_seen_version"] == "2.0.0"
        assert cfg["whats_changed"] == {
            "done": ["click", "close"],
            "checklist": False,
            "card": True,
        }
        for bad in (
            {"last_seen_version": "v" * 65},
            {"whats_changed": {"done": ["click"], "mystery": True}},
            {"whats_changed": {"checklist": "yes"}},
            {"whats_changed": {"card": 1}},
            {"whats_changed": {"done": [3]}},
        ):
            assert client.patch("/users/me/config", json=bad).status_code == 400, bad
        resp = client.patch(
            "/users/me/config",
            json={"last_seen_version": "", "whats_changed": None},
        )
        assert resp.status_code == 200
        cfg = client.get("/users/me/config").json()
        assert cfg["last_seen_version"] is None
        assert cfg["whats_changed"] is None

        # The Guide's welcome (#2825): unset, a round trip, a refusal, a reset.
        assert cfg["guide_welcome_seen"] is None
        resp = client.patch(
            "/users/me/config", json={"guide_welcome_seen": " smart-sets "}
        )
        assert resp.status_code == 200
        assert client.get("/users/me/config").json()["guide_welcome_seen"] == (
            "smart-sets"
        )
        for bad in ({"guide_welcome_seen": "g" * 65}, {"guide_welcome_seen": 3}):
            assert client.patch("/users/me/config", json=bad).status_code == 400, bad
        resp = client.patch("/users/me/config", json={"guide_welcome_seen": ""})
        assert resp.status_code == 200
        assert client.get("/users/me/config").json()["guide_welcome_seen"] is None

        # Undesired tags (#4269): none by default, stored the way tags are
        # stored, handed to the vault's tagger, and cleared by an empty list.
        assert cfg["undesired_tags"] == []
        assert server.vault._undesired_tags == []
        resp = client.patch(
            "/users/me/config",
            json={
                "undesired_tags": ["Male_Focus", " solo ", "male  focus", ""],
            },
        )
        assert resp.status_code == 200
        cfg = client.get("/users/me/config").json()
        assert cfg["undesired_tags"] == ["male focus", "solo"]
        assert server.vault._undesired_tags == ["male focus", "solo"]
        # Too many tags, or one too long, is refused and the list is kept.
        for bad in (
            [f"test-{n}" for n in range(501)],
            ["x" * 101],
        ):
            resp = client.patch("/users/me/config", json={"undesired_tags": bad})
            assert resp.status_code == 400, len(bad)
        assert client.get("/users/me/config").json()["undesired_tags"] == [
            "male focus",
            "solo",
        ]
        # A restart or a library switch hands the stored list to the vault.
        server.vault.set_undesired_tags([])
        server.apply_user_settings_to_vault(server.vault)
        assert server.vault._undesired_tags == ["male focus", "solo"]
        resp = client.patch("/users/me/config", json={"undesired_tags": []})
        assert resp.status_code == 200
        assert client.get("/users/me/config").json()["undesired_tags"] == []
        assert server.vault._undesired_tags == []
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_initial_telemetry_choice_is_one_atomic_config_patch():
    temp_dir, client, server = _setup()
    try:
        choice = {
            "check_for_updates": True,
            "telemetry_send_install_id": True,
            "telemetry_consent_prompted": True,
        }

        resp = client.patch("/users/me/config", json=choice)

        assert resp.status_code == 200
        config = resp.json()["config"]
        for key, value in choice.items():
            assert config[key] is value
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_decline_then_delayed_opt_in_stays_out_of_new_cohort(monkeypatch):
    marked = []
    monkeypatch.setattr(
        "pixlstash.routes.config.mark_install_established",
        lambda path: marked.append(path),
    )
    temp_dir, client, server = _setup()
    try:
        decline = client.patch(
            "/users/me/config",
            json={
                "check_for_updates": False,
                "telemetry_send_install_id": False,
                "telemetry_consent_prompted": True,
            },
        )
        assert decline.status_code == 200
        assert marked == [server.server_config_path]

        # A later settings opt-in retries the idempotent demotion. This matters
        # if the config directory was temporarily unwritable at decline time.
        marked.clear()
        opt_in = client.patch(
            "/users/me/config", json={"telemetry_send_install_id": True}
        )
        assert opt_in.status_code == 200
        assert marked == [server.server_config_path]
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_opting_in_to_the_install_id_pings_without_waiting_for_the_loop(
    monkeypatch,
):
    # The loop read consent at startup, before the dialog was answered, and
    # then slept an hour: a short first session never pinged.
    sends = []
    monkeypatch.setattr(
        "pixlstash.server.maybe_send_in_background",
        lambda path, install_type, consent_enabled: sends.append(
            (path, install_type, consent_enabled)
        ),
    )
    temp_dir, client, server = _setup()
    try:
        first_choice = client.patch(
            "/users/me/config",
            json={
                "check_for_updates": True,
                "telemetry_send_install_id": True,
                "telemetry_consent_prompted": True,
            },
        )
        assert first_choice.status_code == 200
        assert len(sends) == 1
        path, install_type, consent_enabled = sends[0]
        assert path == server.server_config_path
        assert install_type in Server.INSTALL_TYPES
        assert consent_enabled is True

        # Only the off-to-on change sends: saving it again, or anything else,
        # leaves the day to the loop.
        sends.clear()
        again = client.patch(
            "/users/me/config", json={"telemetry_send_install_id": True}
        )
        assert again.status_code == 200
        unrelated = client.patch("/users/me/config", json={"max_vram_gb": 3.0})
        assert unrelated.status_code == 200
        opt_out = client.patch(
            "/users/me/config", json={"telemetry_send_install_id": False}
        )
        assert opt_out.status_code == 200
        assert sends == []

        # A later opt-in from Settings is also an off-to-on change.
        later = client.patch(
            "/users/me/config", json={"telemetry_send_install_id": True}
        )
        assert later.status_code == 200
        assert len(sends) == 1
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_patch_user_config_penalised_tags_wakes_workers_without_error():
    temp_dir, client, server = _setup()
    try:
        resp = client.patch(
            "/users/me/config",
            json={"smart_score_penalised_tags": ["artifact", "blurry"]},
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert payload.get("status") == "success"
        config = payload.get("config") or {}
        penalised = config.get("smart_score_penalised_tags")
        assert isinstance(penalised, dict)
        assert penalised.get("artifact") == 3
        assert penalised.get("blurry") == 3
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_settings_patches_run_off_the_loop_and_apply_in_the_order_they_saved(
    monkeypatch,
):
    """The first PATCH is held between saving its value and applying it, and
    the second is sent meanwhile: the running value ends at the later one."""
    temp_dir, client, server = _setup()
    try:
        loop_thread = threading.get_ident()
        saves_on_loop, applied = [], []
        first_saved, later_applied = threading.Event(), threading.Event()
        real_run_task = server.hub_engine.run_task
        real_set_cap = server.vault.set_max_vram_usage_gb

        def spy_run_task(func, *args, **kwargs):
            result = real_run_task(func, *args, **kwargs)
            if getattr(func, "__name__", "") == "update_user":
                saves_on_loop.append(threading.get_ident() == loop_thread)
                if not first_saved.is_set():
                    first_saved.set()
                    # Bounded: in turn, the later PATCH waits for this one.
                    later_applied.wait(1.0)
            return result

        def spy_set_cap(max_vram_gb):
            applied.append(max_vram_gb)
            real_set_cap(max_vram_gb)
            if max_vram_gb == 8:
                later_applied.set()

        monkeypatch.setattr(server.hub_engine, "run_task", spy_run_task)
        monkeypatch.setattr(server.vault, "set_max_vram_usage_gb", spy_set_cap)
        # A cap above the card is refused, so the size of this machine's card
        # must not decide whether the test runs.
        monkeypatch.setattr(user_settings_utils, "max_vram_budget_gb", lambda: 24.0)

        earlier, later = _patch_twice_on_one_loop(
            server,
            client,
            "/users/me/config",
            {"max_vram_gb": 2},
            {"max_vram_gb": 8},
            first_saved,
        )

        assert earlier.status_code == 200, earlier.text
        assert later.status_code == 200, later.text
        assert saves_on_loop == [False, False], "a save ran on the event loop"
        assert applied == [2, 8], "the running cap ended at the earlier PATCH's"
        assert client.get("/users/me/config").json()["max_vram_gb"] == 8
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_smart_score_stats_refresh_after_picture_change_event():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client, "Bad1.png")

        def set_smart_score(session, picture_id: int, value):
            pic = session.get(Picture, picture_id)
            assert pic is not None
            pic.smart_score = value
            session.add(pic)
            session.commit()

        # Prime cache with an unscored distribution snapshot.
        server.vault.db.run_task(set_smart_score, pic_id, None)
        first = client.get("/pictures/stats?include=picture")
        assert first.status_code == 200
        first_dist = first.json().get("smart_score_distribution") or []
        first_map = {row.get("label"): int(row.get("count") or 0) for row in first_dist}
        assert first_map.get("Unscored", 0) >= 1

        # Update smart score and notify picture change; cache should invalidate.
        server.vault.db.run_task(set_smart_score, pic_id, 4.2)
        server.vault.notify(EventType.CHANGED_PICTURES, [pic_id])

        second = client.get("/pictures/stats?include=picture")
        assert second.status_code == 200
        second_dist = second.json().get("smart_score_distribution") or []
        second_map = {
            row.get("label"): int(row.get("count") or 0) for row in second_dist
        }
        assert second_map.get("Unscored", 0) == 0
        assert second_map.get("4-5", 0) >= 1
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def _fake_vault_for_smart_score_completion(remaining_after_batch: int):
    vault = Vault.__new__(Vault)
    worker_notifications = []
    emitted_events = []

    class _DB:
        unprocessable_images = SimpleNamespace(active_suppressed_ids=set)

        @staticmethod
        def run_immediate_read_task(fn, *args, **kwargs):
            assert fn.__name__ == "count_remaining"
            return remaining_after_batch

    vault.db = _DB()
    vault.interactive_rescore_registry = InteractiveRescoreRegistry()
    vault._notify_worker_ids_processed = lambda worker_type, changed: (
        worker_notifications.append((worker_type, changed))
    )
    vault.notify = lambda event_type, data=None: emitted_events.append(
        (event_type, data)
    )

    return vault, worker_notifications, emitted_events


def test_smart_score_task_defers_picture_change_notify_until_queue_drains():
    vault, worker_notifications, emitted_events = (
        _fake_vault_for_smart_score_completion(remaining_after_batch=5)
    )

    task = SimpleNamespace(
        type="SmartScoreTask",
        status=TaskStatus.COMPLETED,
        result={"changed_count": 2},
        params={"picture_ids": [101, 102]},
    )

    Vault._on_task_completed(vault, task, None)

    assert worker_notifications
    worker_type, changed = worker_notifications[0]
    assert worker_type == TaskType.SMART_SCORE
    assert len(changed) == 2
    assert emitted_events == []


def test_smart_score_task_notifies_picture_change_when_queue_drained():
    vault, worker_notifications, emitted_events = (
        _fake_vault_for_smart_score_completion(remaining_after_batch=0)
    )

    task = SimpleNamespace(
        type="SmartScoreTask",
        status=TaskStatus.COMPLETED,
        result={"changed_count": 1},
        params={"picture_ids": [201]},
    )

    Vault._on_task_completed(vault, task, None)

    assert worker_notifications
    # The event is tagged with the changed field so the SPA can skip a grid
    # reload when it isn't sorting/filtering by smart_score.
    assert emitted_events == [
        (EventType.CHANGED_PICTURES, {"picture_ids": [201], "fields": ["smart_score"]})
    ]


def test_get_watch_folders():
    temp_dir, client, server = _setup()
    try:
        resp = client.get("/server-config/watch-folders")
        assert resp.status_code == 200
        data = resp.json()
        assert "watch_folders" in data
        assert isinstance(data["watch_folders"], list)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_get_sort_mechanisms():
    temp_dir, client, server = _setup()
    try:
        resp = client.get("/sort_mechanisms")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        assert len(data) > 0
        stack_time = next(item for item in data if item["key"] == "STACK_UPDATED_AT")
        assert stack_time["description"] == "Recently changed stacks"
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_sort_stability():
    temp_dir, client, server = _setup()
    try:
        _upload_picture(client, "Bad1.png")
        _upload_picture(client, "Bad2.png")

        resp1 = client.get("/pictures?sort=SCORE&descending=true")
        assert resp1.status_code == 200
        resp2 = client.get("/pictures?sort=SCORE&descending=true")
        assert resp2.status_code == 200

        ids1 = [p["id"] for p in resp1.json()]
        ids2 = [p["id"] for p in resp2.json()]
        assert ids1 == ids2
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_filter_pictures_by_tag():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client, "Bad1.png")
        _upload_picture(client, "Bad2.png")

        unique_tag = "unique_filter_test_tag"
        resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": unique_tag})
        assert resp.status_code == 200

        resp = client.get(f"/pictures?tag={unique_tag}")
        assert resp.status_code == 200
        pics = resp.json()
        assert len(pics) == 1
        assert pics[0]["id"] == pic_id
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_picture_metadata_fields():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)

        resp = client.get(f"/pictures/{pic_id}/metadata")
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("id") == pic_id
        assert "format" in data
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_thumbnail_returns_image():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)

        resp = client.get(f"/pictures/thumbnails/{pic_id}.webp")
        assert resp.status_code == 200
        assert "image" in resp.headers.get("content-type", "")
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_add_remove_tag_to_picture():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)

        resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "mytesttag"})
        assert resp.status_code == 200

        resp = client.get(f"/pictures/{pic_id}/tags")
        assert resp.status_code == 200
        tags = resp.json().get("tags", [])
        mytag = next((t for t in tags if t["tag"] == "mytesttag"), None)
        assert mytag, "Tag not found after adding"
        tag_id = mytag["id"]

        resp = client.delete(f"/pictures/{pic_id}/tags/{tag_id}")
        assert resp.status_code == 200

        resp = client.get(f"/pictures/{pic_id}/tags")
        assert resp.status_code == 200
        tags_after = resp.json().get("tags", [])
        assert not any(t["tag"] == "mytesttag" for t in tags_after)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_patch_picture_with_tags_key_does_not_500():
    # Regression: PATCH /pictures/{id} carrying a `tags` key used to 500 for
    # everyone - hasattr(pic, "tags") lazy-loaded the tags relationship on a
    # session-detached Picture (DetachedInstanceError) before any handler ran.
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)

        resp = client.patch(f"/pictures/{pic_id}", json={"tags": ["alpha", "beta"]})
        assert resp.status_code == 200, resp.text

        tags = client.get(f"/pictures/{pic_id}/tags").json().get("tags", [])
        assert {t["tag"] for t in tags} == {"alpha", "beta"}
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_saved_description_is_not_written_to_the_log(caplog):
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)
        with caplog.at_level(logging.DEBUG, logger="pixlstash.routes.pictures._crud"):
            resp = client.patch(
                f"/pictures/{pic_id}", json={"description": "a very private note"}
            )
        assert resp.status_code == 200, resp.text

        assert "fields: ['description']" in caplog.text
        assert "a very private note" not in caplog.text
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_get_all_tags_with_counts():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)
        client.post(f"/pictures/{pic_id}/tags", json={"tag": "countabletag"})

        resp = client.get("/tags")
        assert resp.status_code == 200
        tags = resp.json()
        assert isinstance(tags, list)
        matching = [t for t in tags if t.get("tag") == "countabletag"]
        assert matching, "Expected tag not found in /tags response"
        assert matching[0]["count"] >= 1

        # A picture in the Scrapheap is not counted, and a tag only it
        # carries is not offered.
        binned_id = _upload_picture(client, "Bad2.png")
        for tag in ("countabletag", "binnedonlytag"):
            resp = client.post(f"/pictures/{binned_id}/tags", json={"tag": tag})
            assert resp.status_code == 200, resp.text
        resp = client.delete(f"/pictures/{binned_id}")
        assert resp.status_code == 200, resp.text
        resp = client.get("/tags")
        assert resp.status_code == 200, resp.text
        counts = {t["tag"]: t["count"] for t in resp.json()}
        assert counts["countabletag"] == 1
        assert "binnedonlytag" not in counts
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_bulk_tag_fetch():
    temp_dir, client, server = _setup()
    try:
        pic_id1 = _upload_picture(client, "Bad1.png")
        pic_id2 = _upload_picture(client, "Bad2.png")
        client.post(f"/pictures/{pic_id1}/tags", json={"tag": "bulktag1"})
        client.post(f"/pictures/{pic_id2}/tags", json={"tag": "bulktag2"})

        resp = client.post(
            "/pictures/tags/bulk_fetch",
            json={"picture_ids": [pic_id1, pic_id2]},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        returned_ids = {item["id"] for item in data}
        assert pic_id1 in returned_ids
        assert pic_id2 in returned_ids
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_patch_picture_score():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)

        resp = client.patch(f"/pictures/{pic_id}", json={"score": 7})
        assert resp.status_code == 200

        resp = client.get(f"/pictures/{pic_id}/metadata")
        assert resp.status_code == 200
        assert resp.json()["score"] == 7
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_picture_patches_run_off_the_loop_and_compare_with_the_last_write(
    monkeypatch,
):
    """The first PATCH is held between reading the picture and writing its
    score, and the second, which sets the score the picture started with, is
    sent meanwhile: the picture ends at the later score."""
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)
        assert client.patch(f"/pictures/{pic_id}", json={"score": 3}).status_code == 200
        loop_thread = threading.get_ident()
        reads_on_loop = []
        first_read, later_read = threading.Event(), threading.Event()
        real_run_task = server.vault.db.run_task

        def spy_run_task(func, *args, **kwargs):
            result = real_run_task(func, *args, **kwargs)
            qualname = getattr(func, "__qualname__", "")
            if "patch_picture.<locals>._read_picture" in qualname:
                reads_on_loop.append(threading.get_ident() == loop_thread)
                if not first_read.is_set():
                    first_read.set()
                    # Bounded: in turn, the later PATCH waits for this one.
                    later_read.wait(1.0)
                else:
                    later_read.set()
            return result

        monkeypatch.setattr(server.vault.db, "run_task", spy_run_task)

        earlier, later = _patch_twice_on_one_loop(
            server,
            client,
            f"/pictures/{pic_id}",
            {"score": 5},
            {"score": 3},
            first_read,
        )

        assert earlier.status_code == 200, earlier.text
        assert later.status_code == 200, later.text
        assert reads_on_loop == [False, False], "a lookup ran on the event loop"
        assert client.get(f"/pictures/{pic_id}/metadata").json()["score"] == 3
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()
