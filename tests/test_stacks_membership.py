"""Tests for stack-atomic project & set membership.

Stacks are a single unit for grouping membership: a project/set change applied to
any member (e.g. a collapsed-stack leader) applies to every member, and a picture
joining a stack reconciles the stack to the union of its members' memberships.
"""

import gc
import json
import os
import tempfile
from contextlib import ExitStack

from fastapi.testclient import TestClient
from sqlmodel import select

from pixlstash.db_models import Face, Picture, PictureSetMember
from pixlstash.server import Server
from tests.utils import upload_pictures_and_wait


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


def _import_pictures(client, names):
    """Import the given image filenames from the repo ``pictures/`` dir and
    return their new picture ids in order."""
    pictures_dir = os.path.join(os.path.dirname(__file__), "..", "pictures")
    # The handles must all stay open across the one multipart upload, so they
    # are closed together on exit rather than per-file.
    with ExitStack() as open_files:
        files = []
        for name in names:
            path = os.path.join(pictures_dir, name)
            fh = open_files.enter_context(open(path, "rb"))
            mime = "image/png" if name.lower().endswith(".png") else "image/jpeg"
            files.append(("file", (name, fh, mime)))
        result = upload_pictures_and_wait(client, files)
    ids = [r["picture_id"] for r in result["results"] if r.get("picture_id")]
    assert len(ids) == len(names), f"Expected {len(names)} imports, got {ids}"
    return ids


def _project_picture_ids(client, project_id):
    resp = client.get("/pictures", params={"project_id": str(project_id)})
    assert resp.status_code == 200
    return {row.get("id") for row in resp.json()}


def _stack(client, picture_ids):
    resp = client.post("/stacks", json={"picture_ids": picture_ids})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _set_member_ids(server, set_id):
    def q(session):
        return [
            int(m)
            for m in session.exec(
                select(PictureSetMember.picture_id).where(
                    PictureSetMember.set_id == set_id
                )
            ).all()
        ]

    return set(server.vault.db.run_task(q))


def test_adding_collapsed_stack_to_project_adds_every_member():
    temp_dir, client, server = _setup()
    try:
        project_id = client.post("/projects", json={"name": "P"}).json()["id"]
        ids = _import_pictures(
            client, ["Reference1.png", "Reference2.png", "Reference3.png"]
        )
        _stack(client, ids)
        leader = ids[0]

        # Act on the leader id only (as a collapsed-stack action would).
        resp = client.patch(
            "/pictures/project",
            json={"picture_ids": [leader], "project_id": project_id},
        )
        assert resp.status_code == 200, resp.text

        in_project = _project_picture_ids(client, project_id)
        for pid in ids:
            assert pid in in_project, f"{pid} should be in project (atomic stack add)"
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_removing_collapsed_stack_from_project_removes_every_member():
    """Bug 1: removing a collapsed stack from a project must remove all members."""
    temp_dir, client, server = _setup()
    try:
        project_id = client.post("/projects", json={"name": "P"}).json()["id"]
        ids = _import_pictures(
            client, ["Reference1.png", "Reference2.png", "Reference3.png"]
        )
        _stack(client, ids)
        leader = ids[0]

        client.patch(
            "/pictures/project", json={"picture_ids": ids, "project_id": project_id}
        )
        assert _project_picture_ids(client, project_id) >= set(ids)

        # Remove acting on the leader id only.
        resp = client.patch(
            "/pictures/project",
            json={"picture_ids": [leader], "project_id": project_id, "mode": "remove"},
        )
        assert resp.status_code == 200, resp.text

        in_project = _project_picture_ids(client, project_id)
        for pid in ids:
            assert pid not in in_project, (
                f"{pid} should be removed (atomic stack remove)"
            )
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_adding_collapsed_stack_to_set_adds_every_member():
    temp_dir, client, server = _setup()
    try:
        set_id = client.post("/picture_sets", json={"name": "S"}).json()["picture_set"][
            "id"
        ]
        ids = _import_pictures(
            client, ["Reference1.png", "Reference2.png", "Reference3.png"]
        )
        _stack(client, ids)

        # Add the leader only.
        resp = client.post(f"/picture_sets/{set_id}/members/{ids[0]}")
        assert resp.status_code == 200, resp.text

        members = _set_member_ids(server, set_id)
        assert members == set(ids), f"all members expected in set, got {members}"
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_removing_collapsed_stack_from_set_removes_every_member():
    temp_dir, client, server = _setup()
    try:
        set_id = client.post("/picture_sets", json={"name": "S"}).json()["picture_set"][
            "id"
        ]
        ids = _import_pictures(
            client, ["Reference1.png", "Reference2.png", "Reference3.png"]
        )
        _stack(client, ids)
        client.post(f"/picture_sets/{set_id}/members", json={"picture_ids": ids})
        assert _set_member_ids(server, set_id) == set(ids)

        # Remove the leader only.
        resp = client.delete(f"/picture_sets/{set_id}/members/{ids[0]}")
        assert resp.status_code == 200, resp.text
        assert _set_member_ids(server, set_id) == set()
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def _post_ok(client, path, **kwargs):
    resp = client.post(path, **kwargs)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _make_set(client, name, picture_id):
    """A set holding *picture_id* and the live rest of its stack."""
    set_id = _post_ok(client, "/picture_sets", json={"name": name})["picture_set"]["id"]
    _post_ok(client, f"/picture_sets/{set_id}/members/{picture_id}")
    return set_id


def test_a_restored_picture_joins_what_its_stack_was_added_to_meanwhile():
    """Adding a stack leaves its Scrapheap members out, so they catch up when
    they come back. Undo takes that back with the restore."""
    temp_dir, client, server = _setup()
    try:
        left_project, project_id = (
            client.post("/projects", json={"name": name}).json()["id"]
            for name in ("Left meanwhile", "Joined")
        )

        def move_to_project(picture_id, target):
            resp = client.patch(
                "/pictures/project",
                json={"picture_ids": [picture_id], "project_id": target},
            )
            assert resp.status_code == 200, resp.text

        ids = _import_pictures(
            client, ["Reference1.png", "Reference2.png", "Reference3.png"]
        )
        _stack(client, ids)
        early, late, kept = ids
        left_set = _make_set(client, "Left meanwhile", early)
        assert _set_member_ids(server, left_set) == set(ids)
        move_to_project(early, left_project)
        assert _project_picture_ids(client, left_project) == set(ids)

        assert client.delete(f"/pictures/{early}").status_code == 200
        resp = client.delete(f"/picture_sets/{left_set}/members/{kept}")
        assert resp.status_code == 200, resp.text
        move_to_project(kept, None)
        assert client.delete(f"/pictures/{late}").status_code == 200
        joined_set = _make_set(client, "Joined", kept)
        rule_set = _make_set(client, "Joined by a rule", kept)
        locked_set = _make_set(client, "Locked", kept)
        resp = client.patch(f"/picture_sets/{locked_set}", json={"locked": True})
        assert resp.status_code == 200, resp.text
        move_to_project(kept, project_id)

        def mark_as_rule_row(session):
            session.get(PictureSetMember, (rule_set, kept)).smart_auto = True
            session.commit()

        server.vault.db.run_task(mark_as_rule_row)

        restored = _post_ok(
            client, "/pictures/scrapheap/restore", json={"picture_ids": [early, late]}
        )
        assert restored["restored_count"] == 2

        assert _set_member_ids(server, joined_set) == set(ids)
        assert _project_picture_ids(client, project_id) == set(ids)
        assert _project_picture_ids(client, "UNASSIGNED") == set()
        assert _set_member_ids(server, locked_set) == {kept}, "a locked set is kept"
        assert _set_member_ids(server, left_set) == {early}, (
            "no other picture is put back into the set the stack was taken out of"
        )
        assert _project_picture_ids(client, left_project) == {early}

        def returned_row(session):
            return (
                session.get(PictureSetMember, (rule_set, late)).smart_auto,
                session.get(PictureSetMember, (joined_set, late)).smart_auto,
                session.get(Picture, late).project_id,
            )

        assert server.vault.db.run_task(returned_row) == (True, False, project_id)

        # Undo moves the whole stack's positions back, so a lock refuses it.
        resp = client.patch(f"/picture_sets/{locked_set}", json={"locked": False})
        assert resp.status_code == 200, resp.text
        _post_ok(client, "/operations/undo")
        assert _set_member_ids(server, joined_set) == {kept}
        assert _project_picture_ids(client, project_id) == {kept}
        assert server.vault.db.run_task(
            lambda s: (s.get(Picture, late).deleted, s.get(Picture, late).project_id)
        ) == (True, None)

        # One at a time, the first to return is live when the second does.
        for pid in (early, late):
            _post_ok(client, "/pictures/scrapheap/restore", json={"picture_ids": [pid]})
        assert _set_member_ids(server, joined_set) == set(ids)
        assert _set_member_ids(server, left_set) == {early}
        assert _project_picture_ids(client, left_project) == {early}
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def _add_face(server, picture_id, character_id=None):
    def add(session):
        session.add(
            Face(
                picture_id=picture_id,
                frame_index=0,
                face_index=0,
                character_id=character_id,
                bbox=[0, 0, 20, 20],
            )
        )
        session.commit()

    server.vault.db.run_task(add)


def _face_character_ids(server, picture_ids):
    def q(session):
        return {
            int(pid): char_id
            for pid, char_id in session.exec(
                select(Face.picture_id, Face.character_id).where(
                    Face.picture_id.in_(picture_ids)
                )
            ).all()
        }

    return server.vault.db.run_task(q)


def test_dragging_stack_to_character_moves_every_member():
    """Dragging a collapsed stack (leader id only) onto a character assigns every
    member's face to that character, not just the leader's."""
    temp_dir, client, server = _setup()
    try:
        ids = _import_pictures(
            client, ["Reference1.png", "Reference2.png", "Reference3.png"]
        )
        for pid in ids:
            _add_face(server, pid)

        old_char = client.post("/characters", json={"name": "Old"}).json()["character"][
            "id"
        ]
        new_char = client.post("/characters", json={"name": "New"}).json()["character"][
            "id"
        ]

        # Start with the whole stack on the old character.
        for pid in ids:
            resp = client.post(
                f"/characters/{old_char}/faces", json={"picture_ids": [pid]}
            )
            assert resp.status_code == 200, resp.text

        _stack(client, ids)
        assert all(v == old_char for v in _face_character_ids(server, ids).values())

        # Drag the collapsed stack (leader id only) onto the new character.
        resp = client.post(
            f"/characters/{new_char}/faces", json={"picture_ids": [ids[0]]}
        )
        assert resp.status_code == 200, resp.text

        char_by_pic = _face_character_ids(server, ids)
        assert all(char_by_pic[pid] == new_char for pid in ids), (
            f"all members should move to new character, got {char_by_pic}"
        )
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_stacking_unions_project_membership():
    """A picture joining a stack reconciles the stack to the union of members'
    project memberships (so the stack is consistent again)."""
    temp_dir, client, server = _setup()
    try:
        project_id = client.post("/projects", json={"name": "P"}).json()["id"]
        ids = _import_pictures(
            client, ["Reference1.png", "Reference2.png", "Reference3.png"]
        )
        # Put only the first two in the project; the third stays out.
        client.patch(
            "/pictures/project",
            json={"picture_ids": ids[:2], "project_id": project_id},
        )

        # Stacking all three should union → all three end up in the project.
        _stack(client, ids)

        in_project = _project_picture_ids(client, project_id)
        for pid in ids:
            assert pid in in_project, f"{pid} should be in project after union"
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()
