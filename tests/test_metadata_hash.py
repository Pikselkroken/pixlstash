"""Tests for ``Picture.metadata_hash`` regeneration via the after-flush hook.

The hash powers the snapshot "identical-state detection" feature and the
per-picture hash-compare preview, so the hook MUST refire and the digest
MUST change for every kind of mutation the UI considers a change.

In particular: ``_before_flush_hash_tracker`` dirty-marks a picture on
Face changes (so a face edit costs a recompute), but the hash digest
itself was computed only from picture columns + tags. This file proves
both halves of the contract are in sync: a face mutation must change the
hash, not just trigger a hash recompute to the same value.
"""

import json
import tempfile
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect as sa_inspect
from sqlmodel import select

from pixlstash.database import _HASH_SKIP_COLS
from pixlstash.db_models import (
    Character,
    Face,
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    Project,
)
from pixlstash.db_models.tag import TAG_PENDING_SENTINEL, Tag
from pixlstash.db_models.snapshot import Snapshot
from pixlstash.server import Server
from pixlstash.tasks.tag_task import TagTask
from pixlstash.tasks.text_embedding_task import TextEmbeddingTask
from tests.utils import wipe_tables

API = "/api/v1"


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as tmp:
        config_path = f"{tmp}/server-config.json"
        with open(config_path, "w") as fh:
            json.dump({"disable_background_workers": True}, fh)
        with Server(config_path) as srv:
            yield srv


@pytest.fixture(scope="module")
def client(server):
    client = TestClient(server.api)
    resp = client.post(
        f"{API}/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert resp.status_code == 200, resp.text
    return client


@pytest.fixture(autouse=True)
def clean_db(server):
    server.vault.db.run_task(
        wipe_tables,
        [
            Snapshot,
            Tag,
            Face,
            PictureSetMember,
            PictureProjectMember,
            PictureSet,
            Project,
            Character,
            Picture,
        ],
    )
    yield


def _add_picture(server, filename: str = "test.jpg") -> Picture:
    def _do(session):
        pic = Picture(file_path=filename, filename=filename)
        session.add(pic)
        session.commit()
        session.refresh(pic)
        return pic

    return server.vault.db.run_task(_do)


def _hash_of(server, pic_id: int) -> str | None:
    return server.vault.db.run_immediate_read_task(
        lambda s: s.get(Picture, pic_id).metadata_hash
    )


# ---------------------------------------------------------------------------
# Picture-column mutation: SHOULD change the hash (sanity)
# ---------------------------------------------------------------------------


def test_picture_description_change_changes_hash(server):
    pic = _add_picture(server)
    initial = _hash_of(server, pic.id)
    assert initial is not None, "Hash must be populated by the after-flush hook"

    def _mutate(session):
        p = session.get(Picture, pic.id)
        p.description = "new description"
        session.commit()

    server.vault.db.run_task(_mutate)

    after = _hash_of(server, pic.id)
    assert after is not None
    assert after != initial, (
        "Picture-column mutation must produce a new metadata_hash; "
        f"got identical hashes before={initial!r} after={after!r}"
    )


def test_description_change_clears_text_embedding(server):
    """Search reads a description only through its text embedding, so an edit
    must clear it for the finder to embed the new text. Other edits keep it."""
    pic = _add_picture(server)
    stored = b"\x01" * 16

    def _set(session, **fields):
        p = session.get(Picture, pic.id)
        for name, value in fields.items():
            setattr(p, name, value)
        session.commit()

    def _embedding():
        return server.vault.db.run_immediate_read_task(
            lambda s: s.get(Picture, pic.id).text_embedding
        )

    server.vault.db.run_task(_set, description="old")
    server.vault.db.run_task(_set, text_embedding=stored)
    assert _embedding() == stored

    server.vault.db.run_task(_set, description="old", score=3)
    assert _embedding() == stored, "an unchanged description keeps the embedding"

    server.vault.db.run_task(_set, description="a red bicycle")
    assert _embedding() is None, "an edited description must clear the embedding"


def test_embedding_of_a_replaced_description_is_not_stored(server):
    """An edit that lands while a batch encodes the old text keeps the
    embedding empty, so the finder embeds the new text next."""
    pic = _add_picture(server)
    stored = b"\x02" * 16

    def _set_description(session, text):
        session.get(Picture, pic.id).description = text
        session.commit()

    class _Workflow:
        def __init__(self, edit_to=None):
            self.edit_to = edit_to

        def encode(self, pictures):
            if self.edit_to is not None:
                server.vault.db.run_task(_set_description, self.edit_to)
            return [stored for _ in pictures]

    def _run(workflow):
        snapshot = server.vault.db.run_immediate_read_task(
            lambda s: s.get(Picture, pic.id)
        )
        TextEmbeddingTask(server.vault.db, workflow, [snapshot])._run_task()
        return server.vault.db.run_immediate_read_task(
            lambda s: s.get(Picture, pic.id).text_embedding
        )

    server.vault.db.run_task(_set_description, "old caption")
    assert _run(_Workflow(edit_to="a red bicycle")) is None
    assert _run(_Workflow()) == stored, "an unchanged description is stored"


def test_embedding_of_a_renamed_person_is_not_stored(server, client):
    """A rename that lands while a batch encodes the old name keeps the
    embedding empty, so the finder embeds the new name next."""
    pic = _add_picture(server)
    stored = b"\x03" * 16

    def _link_people(session):
        people = [Character(name="Old Name"), Character(name="Somebody Else")]
        session.add_all(people)
        session.flush()
        session.add_all(
            Face(picture_id=pic.id, face_index=index, character_id=person.id)
            for index, person in enumerate([*people, people[0]])
        )
        session.commit()
        return people[0].id

    character_id = server.vault.db.run_task(_link_people)

    class _Workflow:
        def __init__(self, rename_to=None):
            self.rename_to = rename_to

        def encode(self, pictures):
            if self.rename_to is not None:
                resp = client.patch(
                    f"{API}/characters/{character_id}", json={"name": self.rename_to}
                )
                assert resp.status_code == 200, resp.text
            return [stored for _ in pictures]

    def _run(workflow):
        snapshot = server.vault.db.run_immediate_read_task(
            lambda s: s.get(Picture, pic.id)
        )
        TextEmbeddingTask(server.vault.db, workflow, [snapshot])._run_task()
        return server.vault.db.run_immediate_read_task(
            lambda s: s.get(Picture, pic.id).text_embedding
        )

    assert _run(_Workflow(rename_to="New Name")) is None
    assert _run(_Workflow()) == stored, "unchanged people are stored"


# ---------------------------------------------------------------------------
# Tag mutation: SHOULD change the hash (sanity)
# ---------------------------------------------------------------------------


def test_tag_addition_changes_hash(server):
    pic = _add_picture(server)
    initial = _hash_of(server, pic.id)
    assert initial is not None

    def _add_tag(session):
        session.add(Tag(picture_id=pic.id, tag="hello"))
        session.commit()

    server.vault.db.run_task(_add_tag)

    after = _hash_of(server, pic.id)
    assert after != initial, (
        f"Tag add must change metadata_hash; got identical "
        f"before={initial!r} after={after!r}"
    )


# ---------------------------------------------------------------------------
# Set / project membership: SHOULD change the hash - a full restore reverts
# membership, so the preview / identical-state detection must see it.
# ---------------------------------------------------------------------------


def test_set_membership_change_changes_hash(server):
    pic = _add_picture(server)
    initial = _hash_of(server, pic.id)
    assert initial is not None

    def _add_to_set(session):
        s = PictureSet(name="myset")
        session.add(s)
        session.commit()
        session.refresh(s)
        session.add(PictureSetMember(set_id=s.id, picture_id=pic.id))
        session.commit()

    server.vault.db.run_task(_add_to_set)
    after = _hash_of(server, pic.id)
    assert after != initial, (
        f"Adding a picture to a set must change its metadata_hash; "
        f"got identical before={initial!r} after={after!r}"
    )

    # Removing it again must return to the original hash (deterministic). Use
    # an ORM delete - like the real routes - so the after-flush hook fires
    # (a Core bulk delete bypasses the unit-of-work and would not recompute).
    def _remove(session):
        m = session.exec(
            select(PictureSetMember).where(PictureSetMember.picture_id == pic.id)
        ).first()
        session.delete(m)
        session.commit()

    server.vault.db.run_task(_remove)
    assert _hash_of(server, pic.id) == initial, (
        "Removing the set membership must restore the original hash"
    )


def test_project_membership_change_changes_hash(server):
    pic = _add_picture(server)
    initial = _hash_of(server, pic.id)
    assert initial is not None

    def _add_to_project(session):
        proj = Project(name="myproject")
        session.add(proj)
        session.commit()
        session.refresh(proj)
        session.add(PictureProjectMember(project_id=proj.id, picture_id=pic.id))
        session.commit()

    server.vault.db.run_task(_add_to_project)
    after = _hash_of(server, pic.id)
    assert after != initial, (
        f"Adding a picture to a project must change its metadata_hash; "
        f"got identical before={initial!r} after={after!r}"
    )


# ---------------------------------------------------------------------------
# Face mutation: SHOULD change the hash - this is the docs-2.md claim
# ---------------------------------------------------------------------------


def test_face_addition_changes_hash(server):
    """Adding a Face dirty-marks the picture (via
    ``_before_flush_hash_tracker``) - therefore the hash MUST change, not
    just recompute to the same value. If the digest doesn't include any
    face-derived state, the UI's identical-state detection silently lies
    for face-only edits."""
    pic = _add_picture(server)
    initial = _hash_of(server, pic.id)
    assert initial is not None

    def _add_face(session):
        session.add(
            Face(
                picture_id=pic.id,
                frame_index=0,
                face_index=0,
                bbox=[0, 0, 10, 10],
            )
        )
        session.commit()

    server.vault.db.run_task(_add_face)

    after = _hash_of(server, pic.id)
    assert after != initial, (
        "Adding a Face to a picture must change its metadata_hash; "
        f"got identical hashes before={initial!r} after={after!r}. "
        "The before-flush tracker dirties on Face changes but the digest "
        "ignores faces - UI 'identical to snapshot' detection lies for "
        "face-only edits."
    )


def test_face_character_assignment_changes_hash(server):
    """Re-assigning a face to a different character is a user-visible
    metadata change; the hash must reflect it."""
    pic = _add_picture(server)

    def _setup(session):
        c1 = Character(name="alice")
        c2 = Character(name="bob")
        session.add(c1)
        session.add(c2)
        session.commit()
        session.refresh(c1)
        session.refresh(c2)
        face = Face(
            picture_id=pic.id,
            frame_index=0,
            face_index=0,
            character_id=c1.id,
            bbox=[0, 0, 10, 10],
        )
        session.add(face)
        session.commit()
        session.refresh(face)
        return face.id, c2.id

    face_id, bob_id = server.vault.db.run_task(_setup)
    before = _hash_of(server, pic.id)
    assert before is not None

    def _reassign(session):
        face = session.get(Face, face_id)
        face.character_id = bob_id
        session.commit()

    server.vault.db.run_task(_reassign)

    after = _hash_of(server, pic.id)
    assert after != before, (
        "Re-assigning a face's character_id must change the picture's "
        f"metadata_hash; got identical before={before!r} after={after!r}."
    )


@pytest.mark.parametrize(
    "change",
    [
        "a face is named",
        "a named face is deleted",
        "a named face is copied",
        "the person is deleted",
        "a removal is undone",
    ],
)
def test_a_change_of_people_clears_text_embedding(server, client, change):
    """Search finds a person's pictures by name only through the text embedding,
    so every way a face gains or loses a person must clear it."""
    pic = _add_picture(server)
    stored = b"\x03" * 16

    def _seed(session):
        person = Character(name="Alice")
        session.add(person)
        session.commit()
        session.add(
            Face(
                picture_id=pic.id,
                face_index=0,
                bbox=[0, 0, 10, 10],
                character_id=None if change == "a face is named" else person.id,
            )
        )
        session.commit()
        return person.id

    def _change_face(session, act):
        act(session, session.exec(select(Face)).one())
        session.commit()

    def _embedding():
        return server.vault.db.run_immediate_read_task(
            lambda s: s.get(Picture, pic.id).text_embedding
        )

    person_id = server.vault.db.run_task(_seed)
    faces_url = f"{API}/characters/{person_id}/faces"
    if change == "a removal is undone":
        resp = client.request("DELETE", faces_url, json={"picture_ids": [pic.id]})
        assert resp.status_code == 200, resp.text

    def _embed(session):
        session.get(Picture, pic.id).text_embedding = stored
        session.commit()

    server.vault.db.run_task(_embed)
    server.vault.db.run_task(
        _change_face, lambda _s, face: setattr(face, "bbox", [0, 0, 20, 20])
    )
    assert _embedding() == stored, "a moved box names nobody new"

    if change == "a face is named":
        server.vault.db.run_task(
            _change_face, lambda _s, face: setattr(face, "character_id", person_id)
        )
    elif change == "a named face is deleted":
        server.vault.db.run_task(_change_face, lambda s, face: s.delete(face))
    elif change == "a named face is copied":
        server.vault.db.run_task(
            _change_face,
            lambda s, _face: s.add(
                Face(
                    picture_id=pic.id,
                    face_index=1,
                    bbox=[30, 0, 40, 10],
                    character_id=person_id,
                )
            ),
        )
    elif change == "the person is deleted":
        resp = client.delete(f"{API}/characters/{person_id}")
        assert resp.status_code == 200, resp.text
    else:
        resp = client.post(f"{API}/operations/undo", json={})
        assert resp.status_code == 200, resp.text
    assert _embedding() is None, change


# ---------------------------------------------------------------------------
# Which Picture columns the hash covers
# ---------------------------------------------------------------------------

# Every Picture column the hash covers. The rest must be in _HASH_SKIP_COLS:
# a value PixlStash recalculates on its own goes there, since a background
# rewrite of it would make a picture nobody changed differ from its snapshot.
# A new Picture column goes in one or the other.
_HASHED_PICTURE_COLUMNS = frozenset(
    {
        "comfyui_loras",
        "comfyui_models",
        "comfyui_positive_prompt",
        "deleted",
        "deleted_at",
        "description",
        "description_file",
        "description_file_mtime",
        "favourite",
        "format",
        "height",
        "import_source_folder",
        "imported_at",
        "is_video",
        "library_id",
        "orientation",
        "original_file_name",
        "pending_character_id",
        "project_id",
        "reference_folder_id",
        "run_workflow_id",
        "run_workflow_version",
        "score",
        "size_bytes",
        "source_picture_id",
        "stack_id",
        "stack_position",
        "tags_file",
        "tags_file_mtime",
        "width",
    }
)


def test_an_unchanged_picture_keeps_the_hash_v2_1_1_stored(server):
    """Snapshots keep the hashes of the version that took them. The expected
    digest was computed by v2.1.1. A new hashed column changes it, even while
    the column is NULL: skip the column, or reset ``metadata_hash`` in a
    migration, as 0165 did, and update the digest here."""

    def _add(session):
        pic = Picture(
            file_path="fox.jpg",
            description="a red fox",
            score=4,
            imported_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        )
        session.add(pic)
        session.commit()
        return pic.id

    pic_id = server.vault.db.run_task(_add)

    assert _hash_of(server, pic_id) == (
        "ebd927f19f3eee3a45984ab76c64d2b7609bf24dbea7c76caf9b54e4fe86f9d3"
    )


def test_every_picture_column_is_hashed_or_skipped():
    columns = {attr.key for attr in sa_inspect(Picture).column_attrs}
    assert columns - _HASH_SKIP_COLS == _HASHED_PICTURE_COLUMNS


# ---------------------------------------------------------------------------
# Writes the flush hook never sees: each must clear the hash
# ---------------------------------------------------------------------------


def _rate(session, pic_id):
    return (
        "POST",
        "/pictures/apply-scores",
        {"scores": {str(pic_id): 5}, "only_unscored": False},
    )


def _favourite(session, pic_id):
    return "POST", "/pictures/favourite", {"picture_ids": [pic_id], "favourite": True}


def _reset_description(session, pic_id):
    return "POST", "/pictures/reset_description", {"picture_ids": [pic_id]}


def _remove_tag_in_bulk(session, pic_id):
    session.add(Tag(picture_id=pic_id, tag="drop"))
    session.commit()
    return (
        "POST",
        "/pictures/tags/bulk_remove",
        {"picture_ids": [pic_id], "tag": "drop"},
    )


def _delete_second_project(session, pic_id):
    kept, deleted = Project(name="kept"), Project(name="deleted")
    session.add_all([kept, deleted])
    session.flush()
    session.add_all(
        PictureProjectMember(picture_id=pic_id, project_id=project.id)
        for project in (kept, deleted)
    )
    session.get(Picture, pic_id).project_id = kept.id
    session.commit()
    return "DELETE", f"/projects/{deleted.id}", None


def _delete_pending_character(session, pic_id):
    character = Character(name="pending")
    session.add(character)
    session.flush()
    session.get(Picture, pic_id).pending_character_id = character.id
    session.commit()
    return "DELETE", f"/characters/{character.id}", None


def _delete_set(session, pic_id):
    picture_set = PictureSet(name="s")
    session.add(picture_set)
    session.flush()
    session.add(PictureSetMember(picture_id=pic_id, set_id=picture_set.id))
    session.commit()
    return "DELETE", f"/picture_sets/{picture_set.id}", None


def _remove_tag_everywhere(session, pic_id):
    session.add(Tag(picture_id=pic_id, tag="drop"))
    session.commit()
    return "POST", f"/pictures/{pic_id}/tags/remove_all", {"tag": "drop"}


def _clear_tags(session, pic_id):
    session.add(Tag(picture_id=pic_id, tag="drop"))
    session.commit()
    return "DELETE", f"/pictures/{pic_id}/tags", None


def _changed_since_snapshot(server, pic_id, change) -> bool:
    """Snapshot the library, run ``change``, and ask the snapshot compare.

    The compare is what greys out Restore from snapshot, and it computes a
    ``NULL`` live hash, so a cleared hash passes only if it differs too.
    """
    snapshot = server.vault.snapshot_service.create_snapshot("MANUAL")
    change()
    result = server.vault.restore_service.compare_hashes(snapshot.id, [pic_id])
    return result["changed_ids"] == [pic_id]


@pytest.mark.parametrize(
    "prepare",
    [
        _rate,
        _favourite,
        _reset_description,
        _remove_tag_in_bulk,
        _remove_tag_everywhere,
        _clear_tags,
        _delete_second_project,
        _delete_pending_character,
        _delete_set,
    ],
)
def test_core_write_does_not_leave_the_old_hash(server, client, prepare):
    """Each of these requests changes a hashed input the flush hook cannot see."""
    pic_id = _add_picture(server).id
    method, url, body = server.vault.db.run_task(prepare, pic_id)

    def _request():
        resp = client.request(method, f"{API}{url}", json=body)
        assert resp.status_code == 200, resp.text

    assert _changed_since_snapshot(server, pic_id, _request), (
        "the snapshot compare still reports the picture as unchanged"
    )


def test_a_tagger_pass_that_only_drops_the_pending_marker_changes_the_picture(
    server,
):
    """A pass that finds no tags removes only the marker, with a Core delete."""
    pic_id = _add_picture(server).id

    def _mark_pending(session):
        session.add(Tag(picture_id=pic_id, tag=TAG_PENDING_SENTINEL))
        session.commit()

    server.vault.db.run_task(_mark_pending)

    def _tag_nothing():
        updated = server.vault.db.run_task(
            TagTask._add_tags_bulk, [{"pic_id": pic_id, "tags": []}]
        )
        assert updated == [pic_id]

    assert _changed_since_snapshot(server, pic_id, _tag_nothing), (
        "the snapshot compare still reports the picture as unchanged"
    )
