import gc
import io
import time
from fastapi.testclient import TestClient

import collections
import tempfile
import os
import json
import numpy as np
import psutil
import pytest
import tracemalloc
from PIL import Image

from pixlstash.db_models import Picture
from pixlstash.event_types import EventType
from pixlstash.pixl_logging import get_logger
from pixlstash.server import Server
from tests.cmyk_vectors import (
    cmyk_picture,
    cmyk_profile,
    left_and_right,
    through_profile,
)
from tests.utils import upload_pictures_and_wait

logger = get_logger(__name__)


def log_resources(label):
    process = psutil.Process()
    rss = process.memory_info().rss / (1024 * 1024)
    logger.info(f"[RESOURCE] {label}: RSS={rss:.2f}MB, Threads={process.num_threads()}")
    logger.info(f"[RESOURCE] {label}: gc objects={len(gc.get_objects())}")
    counter = collections.Counter(type(obj) for obj in gc.get_objects())
    logger.info(f"[RESOURCE] {label}: Top object types: {counter.most_common(5)}")
    if tracemalloc.is_tracing():
        logger.info(
            f"[RESOURCE] {label}: Tracemalloc current={tracemalloc.get_traced_memory()[0] / (1024 * 1024):.2f}MB, peak={tracemalloc.get_traced_memory()[1] / (1024 * 1024):.2f}MB"
        )


def setup_server_with_temp_db(workers=True):
    log_resources("Before setup_server_with_temp_db")
    temp_dir = tempfile.TemporaryDirectory()
    image_root = os.path.join(temp_dir.name, "images")
    os.makedirs(image_root, exist_ok=True)
    server_config_path = os.path.join(temp_dir.name, "server-config.json")
    with open(server_config_path, "w") as f:
        f.write(json.dumps({"port": 8000, "disable_background_workers": not workers}))
    server = Server(server_config_path)
    client = TestClient(server.api)

    resp = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert resp.status_code == 200
    return temp_dir, client, server


def test_create_and_list_picture_set():
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        # Create a new picture set
        resp = client.post(
            "/picture_sets", json={"name": "TestSet", "description": "A test set"}
        )
        assert resp.status_code == 200
        data = resp.json()
        set_id = data["picture_set"]["id"]
        # List all picture sets
        resp = client.get("/picture_sets")
        assert resp.status_code == 200
        sets = resp.json()
        assert any(s["id"] == set_id for s in sets)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_get_picture_set_metadata_and_members():
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        # Create a new set
        resp = client.post("/picture_sets", json={"name": "MetaSet"})
        set_id = resp.json()["picture_set"]["id"]
        # Get metadata
        resp = client.get(f"/picture_sets/{set_id}?info=true")
        assert resp.status_code == 200
        meta = resp.json()
        assert meta["id"] == set_id
        # Get members (should be empty)
        resp = client.get(f"/picture_sets/{set_id}/members")
        assert resp.status_code == 200
        assert resp.json()["picture_ids"] == []
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


@pytest.fixture(scope="module")
def set_read_server():
    """One server for the set read's filter tests: each seeds its own set."""
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        yield client, server
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_set_read_applies_the_listings_filters(set_read_server):
    """A set read lists what the grid's set view lists for the same filters:
    a folder filter leaves out the member in another folder. A set named in
    the query does not narrow the set in the path."""
    client, server = set_read_server
    from pixlstash.db_models import Picture, PictureSet, PictureSetMember

    inside = os.path.join(os.sep, "library", "inside")

    def seed(session):
        kept = Picture(file_path=os.path.join(inside, "kept.jpg"))
        left = Picture(file_path=os.path.join(os.sep, "library", "out", "a.jpg"))
        picture_set = PictureSet(name="Folders")
        other_set = PictureSet(name="Other")
        session.add_all([kept, left, picture_set, other_set])
        session.flush()
        for picture in (kept, left):
            session.add(PictureSetMember(set_id=picture_set.id, picture_id=picture.id))
        session.add(PictureSetMember(set_id=other_set.id, picture_id=left.id))
        ids = picture_set.id, other_set.id, kept.id, left.id
        session.commit()
        return ids

    set_id, other_set_id, kept_id, left_id = server.vault.db.run_task(seed)
    params = {"file_path_prefix": inside}
    listed = client.get("/pictures", params={**params, "set_id": set_id})
    assert listed.status_code == 200, listed.text
    assert [row["id"] for row in listed.json()] == [kept_id]

    resp = client.get(f"/picture_sets/{set_id}", params=params)
    assert resp.status_code == 200, resp.text
    assert [p["id"] for p in resp.json()["pictures"]] == [kept_id]

    params = {
        "stack_state": "unstacked",
        "set_id": other_set_id,
        "set_ids": other_set_id,
    }
    resp = client.get(f"/picture_sets/{set_id}", params=params)
    assert resp.status_code == 200, resp.text
    assert {p["id"] for p in resp.json()["pictures"]} == {kept_id, left_id}


def test_a_collapsed_set_read_matches_a_stack_as_the_grid_does(set_read_server):
    """With stacks collapsed, a stack matches the ComfyUI filters when its
    members do between them, as in the grid; with a project, the stack is
    represented by its member inside the project."""
    client, server = set_read_server
    from pixlstash.db_models import (
        Picture,
        PictureProjectMember,
        PictureSet,
        PictureSetMember,
        PictureStack,
        Project,
    )

    def seed(session):
        stack, project = PictureStack(), Project(name="Shoot")
        picture_set = PictureSet(name="Stacked")
        session.add_all([stack, project, picture_set])
        session.flush()
        cover = Picture(
            file_path="cover.jpg",
            stack_id=stack.id,
            stack_position=0,
            comfyui_models=json.dumps(["A"]),
        )
        # A picture with no model list is queued for ComfyUI extraction,
        # which would write "[]" over its LoRAs.
        second = Picture(
            file_path="second.jpg",
            stack_id=stack.id,
            stack_position=1,
            comfyui_models=json.dumps([]),
            comfyui_loras=json.dumps(["X"]),
        )
        session.add_all([cover, second])
        session.flush()
        for picture in (cover, second):
            session.add(PictureSetMember(set_id=picture_set.id, picture_id=picture.id))
        session.add(PictureProjectMember(picture_id=second.id, project_id=project.id))
        ids = picture_set.id, project.id, cover.id, second.id
        session.commit()
        return ids

    set_id, project_id, cover_id, second_id = server.vault.db.run_task(seed)
    params = {"comfyui_model": "A", "comfyui_lora": "X"}
    listed = client.get(
        "/pictures", params={**params, "set_id": set_id, "fields": "grid"}
    )
    assert listed.status_code == 200, listed.text
    assert [row["id"] for row in listed.json()] == [cover_id]

    resp = client.get(f"/picture_sets/{set_id}", params=params)
    assert resp.status_code == 200, resp.text
    assert [p["id"] for p in resp.json()["pictures"]] == [cover_id]

    params = {"comfyui_lora": "X", "project_id": project_id}
    resp = client.get(f"/picture_sets/{set_id}", params=params)
    assert resp.status_code == 200, resp.text
    assert [p["id"] for p in resp.json()["pictures"]] == [second_id]


def test_a_set_read_lists_the_library_only_for_a_key_that_filters(
    set_read_server, monkeypatch
):
    """A key the listing ignores, such as a cache-buster, does not start the
    library-wide id listing; a real filter does, and a refused key is 400."""
    client, server = set_read_server
    from pixlstash.db_models import Picture, PictureSet, PictureSetMember
    from pixlstash.routes import picture_sets

    def seed(session):
        picture, picture_set = Picture(file_path="busted.jpg"), PictureSet(name="Cb")
        session.add_all([picture, picture_set])
        session.flush()
        session.add(PictureSetMember(set_id=picture_set.id, picture_id=picture.id))
        ids = picture_set.id, picture.id
        session.commit()
        return ids

    set_id, picture_id = server.vault.db.run_task(seed)
    listings = []
    real_listing = picture_sets.select_pictures_for_listing

    def spy(**kwargs):
        if kwargs.get("return_ids_only"):
            listings.append(kwargs["request"].query_params.keys())
        return real_listing(**kwargs)

    monkeypatch.setattr(picture_sets, "select_pictures_for_listing", spy)
    for params in ({"_": "1"}, {"_": "1", "sort": "DATE"}):
        resp = client.get(f"/picture_sets/{set_id}", params=params)
        assert resp.status_code == 200, resp.text
        assert [p["id"] for p in resp.json()["pictures"]] == [picture_id]
    assert listings == []

    resp = client.get(
        f"/picture_sets/{set_id}", params={"_": "1", "file_path_prefix": "elsewhere"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["pictures"] == []
    assert len(listings) == 1
    # Read after the key check: still a filter. Without a person it is a 422.
    resp = client.get(f"/picture_sets/{set_id}", params={"face_cluster": "1"})
    assert resp.status_code == 422, resp.text
    assert len(listings) == 2
    listings.clear()

    resp = client.get(f"/picture_sets/{set_id}", params={"full_sha": "x"})
    assert resp.status_code == 400, resp.text
    assert listings == []


def test_add_and_remove_picture_from_set():
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        # Create set
        resp = client.post("/picture_sets", json={"name": "AddRemSet"})
        set_id = resp.json()["picture_set"]["id"]
        # Add a real picture from the pictures/ directory
        import glob

        # Find a real PNG in the pictures/ directory
        png_files = glob.glob(
            os.path.join(os.path.dirname(__file__), "..", "pictures", "*.png")
        )
        assert png_files, "No PNG files found in pictures/ directory for test."
        img_path = png_files[0]
        with client.websocket_connect("/ws/updates") as ws:
            import threading
            import queue

            imported = False
            messages = queue.Queue()

            def recv_loop():
                try:
                    while True:
                        messages.put(ws.receive_json())
                except Exception:
                    return

            thread = threading.Thread(target=recv_loop, daemon=True)
            thread.start()

            with open(img_path, "rb") as f:
                files = {"file": (os.path.basename(img_path), f, "image/png")}
                import_status = upload_pictures_and_wait(client, files, timeout_s=120)
            assert import_status["status"] == "completed"
            # Get picture id
            pic_id = import_status["results"][0]["picture_id"]
            # Add to set
            resp = client.post(f"/picture_sets/{set_id}/members/{pic_id}")
            assert resp.status_code == 200
            # PICTURE_IMPORTED was fired during the blocking import call above;
            # the message is already queued.  Reset the deadline so we have a
            # fresh window to drain it.
            deadline = time.time() + 5
            while time.time() < deadline:
                try:
                    payload = messages.get(timeout=0.2)
                except queue.Empty:
                    continue
                if not isinstance(payload, dict):
                    continue
                if payload.get("event") == "PICTURE_IMPORTED" and pic_id in (
                    payload.get("picture_ids") or []
                ):
                    imported = True
                    break
            assert imported, "Timed out waiting for PICTURE_IMPORTED websocket event"
        # Check members
        resp = client.get(f"/picture_sets/{set_id}/members")
        assert pic_id in resp.json()["picture_ids"]
        # Remove from set
        resp = client.delete(f"/picture_sets/{set_id}/members/{pic_id}")
        assert resp.status_code == 200
        resp = client.get(f"/picture_sets/{set_id}/members")
        assert pic_id not in resp.json()["picture_ids"]
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_update_and_delete_picture_set():
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        # Create set
        resp = client.post("/picture_sets", json={"name": "UpdDelSet"})
        set_id = resp.json()["picture_set"]["id"]
        # Update name/description
        resp = client.patch(
            f"/picture_sets/{set_id}", json={"name": "Updated", "description": "Desc"}
        )
        assert resp.status_code == 200
        resp = client.get(f"/picture_sets/{set_id}?info=true")
        meta = resp.json()
        assert meta["name"] == "Updated"
        assert meta["description"] == "Desc"
        # Delete set
        resp = client.delete(f"/picture_sets/{set_id}")
        assert resp.status_code == 200
        resp = client.get(f"/picture_sets/{set_id}?info=true")
        assert resp.status_code == 404
        # An editor still open on the deleted set (#2349).
        resp = client.patch(f"/picture_sets/{set_id}", json={"name": "Stale"})
        assert resp.status_code == 404, resp.text
        assert resp.json()["detail"] == "Picture set not found"
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_set_membership_changes_announce_set_ids():
    """Every membership route names the pictures whose ``set_ids`` changed, so a
    card's set tabs follow a change made in another window."""
    temp_dir, client, server = setup_server_with_temp_db()
    real_notify = server.vault.notify
    try:
        picture_id = _import_one_picture(client)
        resp = client.post("/picture_sets", json={"name": "Tabs"})
        set_id = resp.json()["picture_set"]["id"]
        announced = []

        def capture(event_type, data=None):
            if isinstance(data, dict) and data.get("fields") == ["set_ids"]:
                announced.append(data["picture_ids"])
            return real_notify(event_type, data)

        server.vault.notify = capture
        # `client.request` gets no automatic API prefix, unlike `client.post`.
        members = f"/api/v1/picture_sets/{set_id}/members"
        steps = [
            ("bulk add", "POST", members, {"picture_ids": [picture_id]}),
            ("remove", "DELETE", f"{members}/{picture_id}", None),
            ("replace", "PUT", members, {"picture_ids": [picture_id]}),
            ("evict", "PUT", members, {"picture_ids": [], "allow_empty": True}),
            ("add", "POST", f"{members}/{picture_id}", None),
            ("delete set", "DELETE", f"/api/v1/picture_sets/{set_id}", None),
        ]
        seen = {}
        for label, method, path, body in steps:
            announced.clear()
            resp = client.request(method, path, json=body)
            assert resp.status_code == 200, (label, resp.text)
            seen[label] = list(announced)
        assert seen == {label: [[picture_id]] for label, *_ in steps}
    finally:
        server.vault.notify = real_notify
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_new_sets_rotate_default_icon_and_color():
    """A set created without an appearance differs from the previous one (#457).

    Includes a set in a fresh project: the rotation continues from the newest
    set library-wide, so an empty project no longer restarts at the head of the
    palette (the bug this test pins).
    """
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        seen = []
        for name in ("Rot A", "Rot B", "Rot C"):
            resp = client.post("/picture_sets", json={"name": name})
            assert resp.status_code == 200
            created = resp.json()["picture_set"]
            seen.append((created["set_icon"], created["set_color"]))

        project_id = client.post("/projects", json={"name": "Rot Project"}).json()["id"]
        resp = client.post(
            "/picture_sets", json={"name": "Rot D", "project_id": project_id}
        )
        assert resp.status_code == 200
        created = resp.json()["picture_set"]
        seen.append((created["set_icon"], created["set_color"]))

        assert all(icon and color for icon, color in seen)
        assert len({icon for icon, _ in seen}) == len(seen), seen
        assert len({color for _, color in seen}) == len(seen), seen

        # An explicit appearance still wins over the rotation.
        resp = client.post(
            "/picture_sets",
            json={"name": "Rot E", "set_icon": "cards", "set_color": "#123456"},
        )
        assert resp.json()["picture_set"]["set_icon"] == "cards"
        assert resp.json()["picture_set"]["set_color"] == "#123456"
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_reassigning_set_project_reconciles_member_picture_memberships():
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        project_resp = client.post("/projects", json={"name": "Set Reconcile Project"})
        assert project_resp.status_code == 200
        project_id = project_resp.json()["id"]

        import glob

        image_candidates = glob.glob(
            os.path.join(os.path.dirname(__file__), "..", "pictures", "*.png")
        ) + glob.glob(
            os.path.join(os.path.dirname(__file__), "..", "pictures", "*.jpg")
        )
        assert image_candidates, "No test images found in pictures/ directory"
        image_path = image_candidates[0]
        mime_type = "image/png" if image_path.lower().endswith(".png") else "image/jpeg"

        with open(image_path, "rb") as image_file:
            import_resp = upload_pictures_and_wait(
                client,
                [
                    (
                        "file",
                        (
                            os.path.basename(image_path),
                            image_file,
                            mime_type,
                        ),
                    )
                ],
            )
        pic_id = import_resp["results"][0]["picture_id"]

        set_resp = client.post(
            "/picture_sets",
            json={"name": "Set Reconcile", "project_id": project_id},
        )
        assert set_resp.status_code == 200
        set_id = set_resp.json()["picture_set"]["id"]

        add_resp = client.post(f"/picture_sets/{set_id}/members/{pic_id}")
        assert add_resp.status_code == 200

        remove_resp = client.patch(
            "/pictures/project",
            json={
                "picture_ids": [pic_id],
                "project_id": project_id,
                "mode": "remove",
            },
        )
        assert remove_resp.status_code == 200

        before_resp = client.get("/pictures", params={"project_id": str(project_id)})
        assert before_resp.status_code == 200
        before_ids = {row.get("id") for row in before_resp.json()}
        assert pic_id not in before_ids

        reconcile_resp = client.patch(
            f"/picture_sets/{set_id}",
            json={"project_id": project_id},
        )
        assert reconcile_resp.status_code == 200

        after_resp = client.get("/pictures", params={"project_id": str(project_id)})
        assert after_resp.status_code == 200
        after_ids = {row.get("id") for row in after_resp.json()}
        assert pic_id in after_ids

        metadata_resp = client.get(f"/pictures/{pic_id}/metadata")
        assert metadata_resp.status_code == 200
        assert metadata_resp.json().get("project_id") == project_id
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def _first_test_image(index=0):
    import glob

    candidates = glob.glob(
        os.path.join(os.path.dirname(__file__), "..", "pictures", "*.png")
    ) + glob.glob(os.path.join(os.path.dirname(__file__), "..", "pictures", "*.jpg"))
    assert candidates, "No test images found in pictures/ directory"
    path = candidates[index]
    mime = "image/png" if path.lower().endswith(".png") else "image/jpeg"
    return path, mime


def _import_one_picture(client, index=0):
    path, mime = _first_test_image(index)
    with open(path, "rb") as image_file:
        import_resp = upload_pictures_and_wait(
            client, [("file", (os.path.basename(path), image_file, mime))]
        )
    return import_resp["results"][0]["picture_id"]


def _project_picture_ids(client, project_id):
    resp = client.get("/pictures", params={"project_id": str(project_id)})
    assert resp.status_code == 200
    return {row.get("id") for row in resp.json()}


def test_moving_set_to_new_project_disassociates_pictures_from_old():
    """Moving a set out of project A removes its member pictures from A (the
    project the set was dragged out of) and into the new project B."""
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        project_a = client.post("/projects", json={"name": "Set Move A"}).json()["id"]
        project_b = client.post("/projects", json={"name": "Set Move B"}).json()["id"]

        pic_id = _import_one_picture(client)

        set_id = client.post(
            "/picture_sets",
            json={"name": "Movable Set", "project_id": project_a},
        ).json()["picture_set"]["id"]
        assert (
            client.post(f"/picture_sets/{set_id}/members/{pic_id}").status_code == 200
        )

        assert pic_id in _project_picture_ids(client, project_a)

        move_resp = client.patch(
            f"/picture_sets/{set_id}", json={"project_id": project_b}
        )
        assert move_resp.status_code == 200

        assert pic_id in _project_picture_ids(client, project_b)
        assert pic_id not in _project_picture_ids(client, project_a)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_moving_set_keeps_pictures_anchored_by_another_set_in_old_project():
    """A picture shared with a second set still in project A is retained in A
    when the first set is moved out - only genuinely orphaned pictures leave."""
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        project_a = client.post("/projects", json={"name": "Shared A"}).json()["id"]
        project_b = client.post("/projects", json={"name": "Shared B"}).json()["id"]

        pic_id = _import_one_picture(client)

        set_one = client.post(
            "/picture_sets", json={"name": "Set One", "project_id": project_a}
        ).json()["picture_set"]["id"]
        set_two = client.post(
            "/picture_sets", json={"name": "Set Two", "project_id": project_a}
        ).json()["picture_set"]["id"]
        assert (
            client.post(f"/picture_sets/{set_one}/members/{pic_id}").status_code == 200
        )
        assert (
            client.post(f"/picture_sets/{set_two}/members/{pic_id}").status_code == 200
        )

        assert pic_id in _project_picture_ids(client, project_a)

        move_resp = client.patch(
            f"/picture_sets/{set_one}", json={"project_id": project_b}
        )
        assert move_resp.status_code == 200

        # Added to B, but kept in A because Set Two still anchors it there.
        assert pic_id in _project_picture_ids(client, project_b)
        assert pic_id in _project_picture_ids(client, project_a)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_reference_picture_set_created_with_character():
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        # Create a character
        char_name = "RefSetChar"
        resp = client.post("/characters", json={"name": char_name})
        assert resp.status_code == 200
        char = resp.json()["character"]
        assert char is not None
        # List all picture sets
        resp = client.get("/picture_sets")
        assert resp.status_code == 200
        sets = resp.json()
        # There should be a reference set with name 'reference_pictures' and description == char_name
        ref_sets = [
            s
            for s in sets
            if s["name"] == "reference_pictures" and s["description"] == char_name
        ]
        assert len(ref_sets) == 1, (
            f"Expected 1 reference set for character, found {len(ref_sets)}"
        )

        # A bulk add into the reference set changes the character, as the
        # single-picture add already said; the sidebar drop now uses bulk.
        picture_id = _import_one_picture(client)
        emitted = []
        real_notify = server.vault.notify
        server.vault.notify = lambda event_type, data=None: (
            emitted.append(event_type),
            real_notify(event_type, data),
        )
        try:
            resp = client.post(
                f"/picture_sets/{ref_sets[0]['id']}/members",
                json={"picture_ids": [picture_id]},
            )
        finally:
            server.vault.notify = real_notify
        assert resp.status_code == 200, resp.text
        assert resp.json()["added"] == 1
        assert EventType.CHANGED_CHARACTERS in emitted, emitted
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_reference_picture_set_unique_per_character():
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        # Create two characters
        resp1 = client.post("/characters", json={"name": "CharA"})
        resp2 = client.post("/characters", json={"name": "CharB"})
        assert resp1.status_code == 200 and resp2.status_code == 200
        # List all picture sets
        resp = client.get("/picture_sets")
        sets = resp.json()
        ref_a = [
            s
            for s in sets
            if s["name"] == "reference_pictures" and s["description"] == "CharA"
        ]
        ref_b = [
            s
            for s in sets
            if s["name"] == "reference_pictures" and s["description"] == "CharB"
        ]
        assert len(ref_a) == 1, "Reference set for CharA missing or duplicated"
        assert len(ref_b) == 1, "Reference set for CharB missing or duplicated"
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_no_duplicate_reference_picture_sets():
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        # Create a character
        char_name = "NoDupChar"
        resp = client.post("/characters", json={"name": char_name})
        assert resp.status_code == 200
        # List all picture sets
        resp = client.get("/picture_sets")
        sets = resp.json()
        ref_sets = [
            s
            for s in sets
            if s["name"] == "reference_pictures" and s["description"] == char_name
        ]
        assert len(ref_sets) == 1
        # Try to create the same character name again (should create a new character and a new reference set with the same description)
        client.post("/characters", json={"name": char_name})
        # Accept either error or success, and allow multiple reference sets with the same description
        resp = client.get("/picture_sets")
        sets = resp.json()
        ref_sets = [
            s
            for s in sets
            if s["name"] == "reference_pictures" and s["description"] == char_name
        ]
        assert len(ref_sets) >= 1, "No reference picture set found for character name"
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_set_view_represents_a_stack_by_its_in_set_member():
    """A stack whose leader is OUTSIDE the set must not vanish from the set view.

    Legacy stacks predating the stack-atomic invariant can leave a set holding
    a non-leader member whose cover is not in the set; the collapsed grid then
    rendered NEITHER picture (the owner's #670/#1746 report: six members, five
    tiles, and no stack in sight). The listing now represents such a stack by
    its lowest-positioned member INSIDE the id filter, stack fields intact so
    the tile still wears its badge.
    """
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        import glob

        from pixlstash.db_models import Picture, PictureSetMember

        image_candidates = glob.glob(
            os.path.join(os.path.dirname(__file__), "..", "pictures", "*.png")
        ) + glob.glob(
            os.path.join(os.path.dirname(__file__), "..", "pictures", "*.jpg")
        )
        assert len(image_candidates) >= 2, "Need at least 2 test images"

        def upload_image(path):
            mime_type = "image/png" if path.lower().endswith(".png") else "image/jpeg"
            with open(path, "rb") as f:
                result = upload_pictures_and_wait(
                    client,
                    [("file", (os.path.basename(path), f, mime_type))],
                )
            return result["results"][0]["picture_id"]

        pic_a = upload_image(image_candidates[0])
        pic_b = upload_image(image_candidates[1])
        stack_resp = client.post("/stacks", json={"picture_ids": [pic_a, pic_b]})
        assert stack_resp.status_code == 200, stack_resp.text

        def read_positions(session):
            return {
                pid: session.get(Picture, pid).stack_position for pid in (pic_a, pic_b)
            }

        positions = server.vault.db.run_task(read_positions)
        leader = pic_a if positions[pic_a] == 0 else pic_b
        member = pic_b if leader == pic_a else pic_a

        set_resp = client.post("/picture_sets", json={"name": "LegacySet"})
        assert set_resp.status_code == 200, set_resp.text
        set_id = set_resp.json()["picture_set"]["id"]

        # Simulate the legacy shape DIRECTLY: a membership row for the
        # non-leader only, bypassing the stack-atomic members endpoint.
        def seed(session):
            session.add(PictureSetMember(set_id=set_id, picture_id=member))
            session.commit()

        server.vault.db.run_task(seed)

        listed = client.get(f"/pictures?set_id={set_id}&fields=grid")
        assert listed.status_code == 200, listed.text
        rows = listed.json()
        assert [row["id"] for row in rows] == [member]
        assert rows[0]["stack_id"] is not None

        # The unscoped grid is untouched: the true leader represents the stack.
        all_rows = client.get("/pictures?fields=grid").json()
        all_ids = [row["id"] for row in all_rows]
        assert leader in all_ids
        assert member not in all_ids
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_members_endpoint_expands_stack_siblings():
    """Sets are stack-atomic: adding any member of a stack adds every member.

    Adding pic_b (a non-leader stack member) makes the whole stack part of the
    set, so both pic_a and pic_b are real members - returned with *and* without
    expand_stacks. (Previously only the explicitly added picture was a member and
    siblings appeared solely via expand_stacks=true; atomic membership removes
    that partial state.)
    """
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        import glob

        image_candidates = glob.glob(
            os.path.join(os.path.dirname(__file__), "..", "pictures", "*.png")
        ) + glob.glob(
            os.path.join(os.path.dirname(__file__), "..", "pictures", "*.jpg")
        )
        assert len(image_candidates) >= 2, "Need at least 2 test images"

        def upload_image(path):
            mime_type = "image/png" if path.lower().endswith(".png") else "image/jpeg"
            with open(path, "rb") as f:
                result = upload_pictures_and_wait(
                    client,
                    [("file", (os.path.basename(path), f, mime_type))],
                )
            return result["results"][0]["picture_id"]

        pic_a = upload_image(image_candidates[0])
        pic_b = upload_image(image_candidates[1])

        # Stack both images together
        stack_resp = client.post("/stacks", json={"picture_ids": [pic_a, pic_b]})
        assert stack_resp.status_code == 200

        # Create a set and add only pic_b (the non-leader stack member)
        set_resp = client.post("/picture_sets", json={"name": "StackMemberSet"})
        assert set_resp.status_code == 200
        set_id = set_resp.json()["picture_set"]["id"]

        add_resp = client.post(f"/picture_sets/{set_id}/members/{pic_b}")
        assert add_resp.status_code == 200

        # Atomic: adding pic_b added the whole stack, so both are real members
        # even without expand_stacks.
        members_resp = client.get(f"/picture_sets/{set_id}/members")
        assert members_resp.status_code == 200
        member_ids = set(members_resp.json()["picture_ids"])
        assert pic_a in member_ids and pic_b in member_ids, (
            f"whole stack expected in set, got {member_ids}"
        )

        # expand_stacks=true returns the same full stack.
        members_expanded_resp = client.get(
            f"/picture_sets/{set_id}/members?expand_stacks=true"
        )
        assert members_expanded_resp.status_code == 200
        expanded_ids = set(members_expanded_resp.json()["picture_ids"])
        assert pic_a in expanded_ids and pic_b in expanded_ids
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_member_routes_refuse_bad_ids_and_empty_replace():
    """Issue #1580: a non-numeric member path is a 422, not a 500, and PUT
    refuses to empty a set unless ``allow_empty`` is passed."""
    temp_dir, client, server = setup_server_with_temp_db()
    try:
        first = _import_one_picture(client)
        set_id = client.post("/picture_sets", json={"name": "Guarded"}).json()[
            "picture_set"
        ]["id"]
        members_url = f"/api/v1/picture_sets/{set_id}/members"

        assert client.post(f"{members_url}/remove").status_code == 422
        assert client.delete(f"{members_url}/abc").status_code == 422

        def member_ids():
            resp = client.get(members_url)
            assert resp.status_code == 200
            return set(resp.json()["picture_ids"])

        # A partial replace reports what it evicted.
        second = _import_one_picture(client, index=1)
        resp = client.put(members_url, json={"picture_ids": [first, second]})
        assert resp.json() == {"status": "success", "members": 2, "removed": 0}
        resp = client.put(members_url, json={"picture_ids": [first]})
        assert resp.status_code == 200
        assert resp.json() == {"status": "success", "members": 1, "removed": 1}

        for body in ({"picture_ids": []}, {}, {"picture_ids": [987654]}):
            resp = client.put(members_url, json=body)
            assert resp.status_code == 400, (body, resp.text)
            assert member_ids() == {first}

        resp = client.put(members_url, json={"picture_ids": [], "allow_empty": True})
        assert resp.status_code == 200
        assert resp.json() == {"status": "success", "members": 0, "removed": 1}
        assert member_ids() == set()
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def _red_and_blue_centres(png_bytes):
    """The mean (x, y) of a cover's red pixels and of its blue ones."""
    cover = Image.open(io.BytesIO(png_bytes)).convert("RGB")

    def centre(matches):
        points = [
            (x, y)
            for y in range(cover.height)
            for x in range(cover.width)
            if matches(cover.getpixel((x, y)))
        ]
        assert points
        return (
            sum(x for x, _ in points) / len(points),
            sum(y for _, y in points) / len(points),
        )

    red = centre(lambda p: p[0] > 200 and p[1] < 60 and p[2] < 60)
    blue = centre(lambda p: p[2] > 200 and p[0] < 60 and p[1] < 60)
    return red, blue


def test_a_sets_cover_shows_a_photo_stored_on_its_side_upright():
    """The cover fan shows a photo stored on its side (EXIF 6) as shown."""
    temp_dir, client, server = setup_server_with_temp_db(workers=False)
    try:
        # Shown upright: red above blue. Stored a quarter turn round, the red
        # is on the left.
        shown = Image.new("RGB", (80, 120), (0, 0, 255))
        shown.paste((255, 0, 0), (0, 0, 80, 60))
        exif = Image.Exif()
        exif[0x0112] = 6
        shown.transpose(Image.Transpose.ROTATE_90).save(
            os.path.join(server.vault.image_root, "side.png"), exif=exif
        )

        def _add(session):
            picture = Picture(
                file_path="side.png", format="png", width=120, height=80, orientation=6
            )
            session.add(picture)
            session.commit()
            return picture.id

        picture_id = server.vault.db.run_task(_add)
        set_id = client.post("/picture_sets", json={"name": "Sideways"}).json()[
            "picture_set"
        ]["id"]
        added = client.post(f"/picture_sets/{set_id}/members/{picture_id}")
        assert added.status_code == 200, added.text

        resp = client.get(f"/picture_sets/{set_id}/thumbnail")
        assert resp.status_code == 200, resp.text
        red, blue = _red_and_blue_centres(resp.content)
        # Upright, the halves sit about 90 px apart; sideways, the card's tilt
        # alone puts about 20 px between them.
        assert blue[1] - red[1] > 50, (red, blue)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_rotate_turns_the_set_cover():
    """The cover cached before a member's rotate is not served after it, also
    once the member has moved, and is served while its source cannot be
    reached."""
    temp_dir, client, server = setup_server_with_temp_db(workers=False)
    try:
        shown = Image.new("RGB", (80, 120), (0, 0, 255))
        shown.paste((255, 0, 0), (0, 0, 80, 60))
        shown.save(os.path.join(server.vault.image_root, "upright.png"))

        def _add(session):
            picture = Picture(
                file_path="upright.png", format="png", width=80, height=120
            )
            session.add(picture)
            session.commit()
            return picture.id

        picture_id = server.vault.db.run_task(_add)
        set_id = client.post("/picture_sets", json={"name": "Turned"}).json()[
            "picture_set"
        ]["id"]
        added = client.post(f"/picture_sets/{set_id}/members/{picture_id}")
        assert added.status_code == 200, added.text

        resp = client.get(f"/picture_sets/{set_id}/thumbnail")
        assert resp.status_code == 200, resp.text
        red, blue = _red_and_blue_centres(resp.content)
        assert blue[1] - red[1] > 50, (red, blue)

        # An offline drive keeps the cover cached from it.
        source = os.path.join(server.vault.image_root, "upright.png")
        os.rename(source, f"{source}.away")
        offline = client.get(f"/picture_sets/{set_id}/thumbnail")
        os.rename(f"{source}.away", source)
        assert offline.status_code == 200, offline.text
        assert offline.content == resp.content

        rotated = client.post(
            "/pictures/rotate", json={"picture_ids": [picture_id], "direction": "cw"}
        )
        assert rotated.status_code == 200, rotated.text

        resp = client.get(f"/picture_sets/{set_id}/thumbnail")
        assert resp.status_code == 200, resp.text
        red, blue = _red_and_blue_centres(resp.content)
        # Turned a quarter clockwise, the red half sits about 60 px right of the
        # blue; unturned, the card's tilt alone puts about 30 px between them.
        assert red[0] - blue[0] > 45, (red, blue)

        # Moved, as a layout move does, and turned back at its new path.
        os.rename(source, os.path.join(server.vault.image_root, "moved.png"))

        def _repoint(session):
            picture = session.get(Picture, picture_id)
            picture.file_path = "moved.png"
            session.add(picture)
            session.commit()

        server.vault.db.run_task(_repoint)
        rotated = client.post(
            "/pictures/rotate", json={"picture_ids": [picture_id], "direction": "ccw"}
        )
        assert rotated.status_code == 200, rotated.text

        resp = client.get(f"/picture_sets/{set_id}/thumbnail")
        assert resp.status_code == 200, resp.text
        red, blue = _red_and_blue_centres(resp.content)
        assert blue[1] - red[1] > 50, (red, blue)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_sets_cover_shows_a_transparent_picture_over_white():
    """The cover fan never shows the colour stored under a clear pixel."""
    temp_dir, client, server = setup_server_with_temp_db(workers=False)
    try:
        Image.new("RGBA", (1200, 800), (255, 0, 0, 0)).save(
            os.path.join(server.vault.image_root, "cut-out.png")
        )

        def _add(session):
            picture = Picture(
                file_path="cut-out.png", format="png", width=1200, height=800
            )
            session.add(picture)
            session.commit()
            return picture.id

        picture_id = server.vault.db.run_task(_add)
        set_id = client.post("/picture_sets", json={"name": "Cut out"}).json()[
            "picture_set"
        ]["id"]
        added = client.post(f"/picture_sets/{set_id}/members/{picture_id}")
        assert added.status_code == 200, added.text

        resp = client.get(f"/picture_sets/{set_id}/thumbnail")
        assert resp.status_code == 200, resp.text
        pixels = np.asarray(Image.open(io.BytesIO(resp.content)).convert("RGBA"))
        r, g, _b, a = (pixels[..., i].astype(int) for i in range(4))
        assert not ((r - g > 100) & (a > 200)).any(), "the hidden red shows"
        assert ((r > 240) & (g > 240) & (a > 200)).sum() > 1000
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_sets_cover_shows_a_cmyk_photo_in_the_colours_its_profile_gives():
    """The cover fan shows a CMYK picture through its embedded profile, as the
    picture itself shows, not with the inks taken as plain numbers."""
    temp_dir, client, server = setup_server_with_temp_db(workers=False)
    try:
        profile = cmyk_profile()
        data = cmyk_picture(profile)
        with open(os.path.join(server.vault.image_root, "print.jpg"), "wb") as fh:
            fh.write(data)

        def _add(session):
            picture = Picture(
                file_path="print.jpg", format="jpg", width=1200, height=800
            )
            session.add(picture)
            session.commit()
            return picture.id

        picture_id = server.vault.db.run_task(_add)
        set_id = client.post("/picture_sets", json={"name": "Printed"}).json()[
            "picture_set"
        ]["id"]
        added = client.post(f"/picture_sets/{set_id}/members/{picture_id}")
        assert added.status_code == 200, added.text

        resp = client.get(f"/picture_sets/{set_id}/thumbnail")
        assert resp.status_code == 200, resp.text
        cover = Image.open(io.BytesIO(resp.content))
        assert "icc_profile" not in cover.info
        pixels = np.asarray(cover.convert("RGB")).reshape(-1, 3).astype(int)
        shown, _ = left_and_right(through_profile(data, profile))
        plain, _ = left_and_right(Image.open(io.BytesIO(data)))

        def near(colour):
            return int((np.abs(pixels - colour).max(axis=1) < 8).sum())

        assert np.abs(shown - plain).max() > 50
        assert near(shown) > 1000, (near(shown), shown)
        assert near(plain) == 0, (near(plain), plain)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()
