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
from sqlmodel import Session, SQLModel, create_engine, select

from pixlstash.db_models import Face, Picture, PictureSetMember, PictureStack
from pixlstash.server import Server
from pixlstash.services.stack_membership import expand_picture_ids_to_stacks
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


def _expand_one(unrelated, chosen=0):
    """Expand one picture of a stack of three, one of them in the Scrapheap.

    The first *chosen* of the *unrelated* pictures are expanded with it. Returns
    the pictures found, by default and with ``include_deleted``, and the SQLite
    steps the default took.
    """
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        others = [Picture(file_path=f"other{i}.png") for i in range(unrelated)]
        session.add_all(others)
        stack = PictureStack()
        session.add(stack)
        session.flush()
        seed, live, deleted = (
            Picture(file_path=f"{name}.png", stack_id=stack.id, deleted=name == "gone")
            for name in ("seed", "live", "gone")
        )
        session.add_all([seed, live, deleted])
        session.commit()
        ids = {seed.id: "seed", live.id: "live", deleted.id: "gone"}
        seeds = [seed.id, *(other.id for other in others[:chosen])]
        steps = []
        connection = session.connection().connection.driver_connection
        connection.set_progress_handler(lambda: steps.append(1), 1)
        found = expand_picture_ids_to_stacks(session, seeds)
        connection.set_progress_handler(None, 1)
        everyone = expand_picture_ids_to_stacks(session, seeds, include_deleted=True)
        return (
            [ids.get(i, i) for i in found],
            [ids.get(i, i) for i in everyone],
            len(steps),
        )


def test_finding_a_pictures_stack_does_not_read_the_whole_library():
    found, everyone, steps = _expand_one(unrelated=20)
    larger_found, _, larger_steps = _expand_one(unrelated=200)

    assert found == larger_found == ["seed", "live"]
    assert everyone == ["seed", "live", "gone"]
    assert larger_steps == steps


def test_a_large_choice_with_one_stack_does_not_read_the_whole_library():
    found, _, steps = _expand_one(unrelated=100, chosen=100)
    larger_found, _, larger_steps = _expand_one(unrelated=300, chosen=100)

    assert found == larger_found
    assert len(found) == 102
    assert larger_steps == steps


def test_a_stack_just_made_is_found_before_it_is_saved():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        stack = PictureStack()
        seed, mate = Picture(file_path="seed.png"), Picture(file_path="mate.png")
        session.add_all([stack, seed, mate])
        session.commit()
        ids = [seed.id, mate.id]
        seed.stack_id = mate.stack_id = stack.id
        session.add_all([seed, mate])

        assert expand_picture_ids_to_stacks(session, ids[:1]) == ids


def _expand_covers(live_mates=0, deleted_mates=0, unrelated=0):
    """Expand 30 pictures, each of a stack of its own with these other members.

    Returns how many pictures were found and the SQLite steps that took.
    """
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(Picture(file_path=f"other{i}.png") for i in range(unrelated))
        stacks = [PictureStack() for _ in range(30)]
        session.add_all(stacks)
        session.flush()
        covers = []
        for stack in stacks:
            cover, *mates = (
                Picture(
                    file_path=f"{stack.id}-{i}.png",
                    stack_id=stack.id,
                    deleted=i > live_mates,
                )
                for i in range(1 + live_mates + deleted_mates)
            )
            covers.append(cover)
            session.add_all([cover, *mates])
        session.commit()
        ids = [cover.id for cover in covers]
        steps = []
        connection = session.connection().connection.driver_connection
        connection.set_progress_handler(lambda: steps.append(1), 1)
        found = expand_picture_ids_to_stacks(session, ids)
        connection.set_progress_handler(None, 1)
        return len(found), len(steps)


def test_expanding_a_few_stacks_does_not_read_the_whole_library():
    found, steps = _expand_covers(live_mates=1, unrelated=200)
    larger_found, larger_steps = _expand_covers(live_mates=1, unrelated=2000)

    assert found == larger_found == 60
    assert larger_steps == steps


def test_expanding_most_of_a_library_does_not_read_its_deleted_pictures():
    found, steps = _expand_covers(deleted_mates=40)
    larger_found, larger_steps = _expand_covers(deleted_mates=80)

    assert found == larger_found == 30
    assert larger_steps <= steps
