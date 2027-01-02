"""Shared-behaviour tests for ``reconcile_entity_project_change``.

Pins the single project-membership reconciliation implementation
(``pixlstash/services/project_membership_service.py``) that both the character
PATCH (``routes/characters.py::patch_character``) and the picture-set PATCH
(``routes/picture_sets.py::update_picture_set``) delegate to. The same function
is exercised for BOTH entity kinds - character-anchored (via ``Face``, excluded
with ``exclude_character_id``) and set-anchored (via ``PictureSetMember``,
excluded with ``exclude_set_id``) - across every direction:

* **added** - entity gains a project (``old=None`` -> ``new=P``);
* **changed** - entity moves between projects (``old=A`` -> ``new=B``);
* **removed** - entity leaves all projects (``old=P`` -> ``new=None``);
* **unchanged** - idempotent repair (``old=P`` -> ``new=P``) heals a missing row;
* **reference-aware retention** - a picture stays in the old project when a
  second entity assigned to that project still anchors it.

Both kinds must produce identical membership/pointer outcomes for the direction
cases, and identical retention semantics differing only in the anchor type - that
equivalence is exactly what the dedup relies on.
"""

import gc
import json
import os
import tempfile

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import select

from pixlstash.database import DBPriority
from pixlstash.db_models import (
    Character,
    Face,
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    PictureStack,
    Project,
)
from pixlstash.server import Server
from pixlstash.services.project_membership_service import (
    character_project_ids,
    picture_set_project_ids,
    reconcile_entity_project_change,
    reconcile_entity_projects_change,
    set_character_projects,
    set_picture_set_projects,
)
from tests.utils import (
    API_PREFIX,
    quiesce_background_work,
    sqlite_variable_limit,
)


@pytest.fixture
def server():
    temp_dir = tempfile.TemporaryDirectory()
    config_path = os.path.join(temp_dir.name, "server-config.json")
    with open(config_path, "w") as fh:
        fh.write(json.dumps({"port": 8000}))
    srv = Server(config_path)
    try:
        yield srv
    finally:
        srv.close()
        temp_dir.cleanup()
        gc.collect()


def _run(server, fn, *args):
    """Run *fn(session, \\*args)* on the DB worker and return its result."""
    return server.vault.db.run_task(fn, *args, priority=DBPriority.IMMEDIATE)


def _memberships(session, pic_id):
    return set(
        session.exec(
            select(PictureProjectMember.project_id).where(
                PictureProjectMember.picture_id == pic_id
            )
        ).all()
    )


def _make_anchor(session, kind, project_id, pic_id, name, face_index=0):
    """Create an entity of *kind* assigned to *project_id* anchoring *pic_id*.

    Since issue #125 the assignment is written in both representations - the
    scalar primary-project FK *and* the membership join row - via
    ``set_character_projects`` / ``set_picture_set_projects``, because
    ``projects_referencing_pictures`` now reads the join. A fixture that only set
    the FK would leave the anchor invisible and silently weaken every
    reference-aware retention assertion below.

    Returns the entity id, so the caller can pass it as the excluded (moving)
    entity to the reference-aware check.
    """
    if kind == "character":
        entity = Character(name=name)
        session.add(entity)
        session.flush()
        set_character_projects(
            session, entity, [project_id] if project_id is not None else []
        )
        session.add(
            Face(
                picture_id=pic_id,
                frame_index=0,
                face_index=face_index,
                character_id=entity.id,
                bbox=[0, 0, 10, 10],
            )
        )
    else:
        entity = PictureSet(name=name)
        session.add(entity)
        session.flush()
        set_picture_set_projects(
            session, entity, [project_id] if project_id is not None else []
        )
        session.add(PictureSetMember(set_id=entity.id, picture_id=pic_id))
    session.flush()
    return entity.id


def _exclude_kwargs(kind, entity_id):
    if kind == "character":
        return {"exclude_character_id": entity_id}
    return {"exclude_set_id": entity_id}


@pytest.mark.parametrize("kind", ["character", "set"])
def test_reconcile_adds_membership_when_project_assigned(server, kind):
    """old=None -> new=P: picture is added to the new project and repointed."""

    def scenario(session):
        p1 = Project(name=f"add-p1-{kind}")
        session.add(p1)
        session.flush()
        pic = Picture(file_path="add.jpg")
        session.add(pic)
        session.flush()
        entity_id = _make_anchor(session, kind, p1.id, pic.id, f"add-{kind}")

        result = reconcile_entity_project_change(
            session,
            picture_ids=[pic.id],
            old_project_id=None,
            new_project_id=p1.id,
            **_exclude_kwargs(kind, entity_id),
        )
        return _memberships(session, pic.id), pic.project_id, p1.id, result.changed

    memberships, pointer, p1_id, changed = _run(server, scenario)
    assert memberships == {p1_id}
    assert pointer == p1_id
    assert changed is True


@pytest.mark.parametrize("kind", ["character", "set"])
def test_reconcile_changes_project(server, kind):
    """old=A -> new=B: picture leaves A (unanchored) and joins B."""

    def scenario(session):
        p1 = Project(name=f"chg-p1-{kind}")
        p2 = Project(name=f"chg-p2-{kind}")
        session.add(p1)
        session.add(p2)
        session.flush()
        pic = Picture(file_path="chg.jpg", project_id=p1.id)
        session.add(pic)
        session.flush()
        session.add(PictureProjectMember(picture_id=pic.id, project_id=p1.id))
        entity_id = _make_anchor(session, kind, p2.id, pic.id, f"chg-{kind}")
        session.flush()

        reconcile_entity_project_change(
            session,
            picture_ids=[pic.id],
            old_project_id=p1.id,
            new_project_id=p2.id,
            **_exclude_kwargs(kind, entity_id),
        )
        return _memberships(session, pic.id), pic.project_id, p1.id, p2.id

    memberships, pointer, p1_id, p2_id = _run(server, scenario)
    assert memberships == {p2_id}
    assert pointer == p2_id


@pytest.mark.parametrize("kind", ["character", "set"])
def test_reconcile_removes_membership_when_project_cleared(server, kind):
    """old=P -> new=None: membership is dropped and the pointer falls back."""

    def scenario(session):
        p1 = Project(name=f"rm-p1-{kind}")
        session.add(p1)
        session.flush()
        pic = Picture(file_path="rm.jpg", project_id=p1.id)
        session.add(pic)
        session.flush()
        session.add(PictureProjectMember(picture_id=pic.id, project_id=p1.id))
        entity_id = _make_anchor(session, kind, None, pic.id, f"rm-{kind}")
        session.flush()

        reconcile_entity_project_change(
            session,
            picture_ids=[pic.id],
            old_project_id=p1.id,
            new_project_id=None,
            **_exclude_kwargs(kind, entity_id),
        )
        return _memberships(session, pic.id), pic.project_id

    memberships, pointer = _run(server, scenario)
    assert memberships == set()
    assert pointer is None


@pytest.mark.parametrize("kind", ["character", "set"])
def test_reconcile_unchanged_is_idempotent_repair(server, kind):
    """old=P -> new=P with a missing membership row: it is healed, none removed."""

    def scenario(session):
        p1 = Project(name=f"rep-p1-{kind}")
        session.add(p1)
        session.flush()
        # Drifted state: entity is "assigned" to p1 but the membership row and the
        # scalar pointer were never written.
        pic = Picture(file_path="rep.jpg")
        session.add(pic)
        session.flush()
        entity_id = _make_anchor(session, kind, p1.id, pic.id, f"rep-{kind}")

        result = reconcile_entity_project_change(
            session,
            picture_ids=[pic.id],
            old_project_id=p1.id,
            new_project_id=p1.id,
            **_exclude_kwargs(kind, entity_id),
        )
        return _memberships(session, pic.id), pic.project_id, p1.id, result

    memberships, pointer, p1_id, result = _run(server, scenario)
    assert memberships == {p1_id}
    assert pointer == p1_id
    assert result.memberships_added == 1
    assert result.memberships_removed == 0
    assert result.changed is True


@pytest.mark.parametrize("kind", ["character", "set"])
def test_reconcile_reference_aware_retention(server, kind):
    """old=A -> new=B, but a second entity in A anchors the picture: A is kept."""

    def scenario(session):
        p1 = Project(name=f"ref-p1-{kind}")
        p2 = Project(name=f"ref-p2-{kind}")
        session.add(p1)
        session.add(p2)
        session.flush()
        pic = Picture(file_path="ref.jpg", project_id=p1.id)
        session.add(pic)
        session.flush()
        session.add(PictureProjectMember(picture_id=pic.id, project_id=p1.id))
        # The moving entity (assigned to p1) and a second entity that also anchors
        # the picture in p1 and must keep it there.
        moving_id = _make_anchor(session, kind, p1.id, pic.id, f"ref-move-{kind}", 0)
        _make_anchor(session, kind, p1.id, pic.id, f"ref-anchor-{kind}", 1)
        session.flush()

        reconcile_entity_project_change(
            session,
            picture_ids=[pic.id],
            old_project_id=p1.id,
            new_project_id=p2.id,
            **_exclude_kwargs(kind, moving_id),
        )
        return _memberships(session, pic.id), pic.project_id, p1.id, p2.id

    memberships, pointer, p1_id, p2_id = _run(server, scenario)
    assert memberships == {p1_id, p2_id}
    assert pointer == p2_id


# ===========================================================================
# Issue #125 - multi-project entity membership
# ===========================================================================


def _entity_project_ids(session, kind, entity_id):
    if kind == "character":
        return character_project_ids(session, entity_id)
    return picture_set_project_ids(session, entity_id)


def _set_entity_projects(session, kind, entity, project_ids):
    if kind == "character":
        return set_character_projects(session, entity, project_ids)
    return set_picture_set_projects(session, entity, project_ids)


def _load_entity(session, kind, entity_id):
    return session.get(Character if kind == "character" else PictureSet, entity_id)


@pytest.mark.parametrize("kind", ["character", "set"])
def test_entity_joins_second_project_keeps_both(server, kind):
    """An entity in A that also joins B is a member of both, and its legacy
    primary-project FK settles on the lowest member id."""

    def scenario(session):
        p1 = Project(name=f"multi-a-{kind}")
        p2 = Project(name=f"multi-b-{kind}")
        session.add(p1)
        session.add(p2)
        session.flush()
        pic = Picture(file_path="multi.jpg")
        session.add(pic)
        session.flush()
        entity_id = _make_anchor(session, kind, p1.id, pic.id, f"multi-{kind}")
        entity = _load_entity(session, kind, entity_id)

        change = _set_entity_projects(session, kind, entity, [p1.id, p2.id])
        session.flush()
        reconcile_entity_projects_change(
            session,
            picture_ids=[pic.id],
            ensure_project_ids=change.target_project_ids,
            remove_project_ids=change.removed,
            **_exclude_kwargs(kind, entity_id),
        )
        return (
            _entity_project_ids(session, kind, entity_id),
            entity.project_id,
            _memberships(session, pic.id),
            pic.project_id,
            sorted([p1.id, p2.id]),
            change.added,
            change.removed,
        )

    (
        entity_projects,
        entity_primary,
        pic_memberships,
        pic_pointer,
        both,
        added,
        removed,
    ) = _run(server, scenario)
    assert entity_projects == both
    assert entity_primary == both[0]
    # The picture is anchored in BOTH projects, not just the primary one.
    assert pic_memberships == set(both)
    assert pic_pointer == both[0]
    assert added == [both[1]]
    assert removed == []


@pytest.mark.parametrize("kind", ["character", "set"])
def test_entity_leaves_one_of_two_projects(server, kind):
    """Dropping B from {A, B} removes only B's picture membership; A survives and
    the entity stays assigned to A."""

    def scenario(session):
        p1 = Project(name=f"drop-a-{kind}")
        p2 = Project(name=f"drop-b-{kind}")
        session.add(p1)
        session.add(p2)
        session.flush()
        pic = Picture(file_path="drop.jpg")
        session.add(pic)
        session.flush()
        entity_id = _make_anchor(session, kind, p1.id, pic.id, f"drop-{kind}")
        entity = _load_entity(session, kind, entity_id)
        change = _set_entity_projects(session, kind, entity, [p1.id, p2.id])
        session.flush()
        reconcile_entity_projects_change(
            session,
            picture_ids=[pic.id],
            ensure_project_ids=change.target_project_ids,
            remove_project_ids=change.removed,
            **_exclude_kwargs(kind, entity_id),
        )

        change = _set_entity_projects(session, kind, entity, [p1.id])
        session.flush()
        reconcile_entity_projects_change(
            session,
            picture_ids=[pic.id],
            ensure_project_ids=change.target_project_ids,
            remove_project_ids=change.removed,
            **_exclude_kwargs(kind, entity_id),
        )
        return (
            _entity_project_ids(session, kind, entity_id),
            entity.project_id,
            _memberships(session, pic.id),
            pic.project_id,
            p1.id,
            p2.id,
            change.removed,
        )

    entity_projects, entity_primary, memberships, pointer, p1_id, p2_id, removed = _run(
        server, scenario
    )
    assert entity_projects == [p1_id]
    assert entity_primary == p1_id
    assert removed == [p2_id]
    assert memberships == {p1_id}
    assert pointer == p1_id


@pytest.mark.parametrize("kind", ["character", "set"])
def test_entity_leaving_all_projects_unassigns_it(server, kind):
    """Clearing the membership set nulls the legacy FK and drops every picture
    membership the entity was the only anchor for."""

    def scenario(session):
        p1 = Project(name=f"clear-a-{kind}")
        p2 = Project(name=f"clear-b-{kind}")
        session.add(p1)
        session.add(p2)
        session.flush()
        pic = Picture(file_path="clear.jpg")
        session.add(pic)
        session.flush()
        entity_id = _make_anchor(session, kind, p1.id, pic.id, f"clear-{kind}")
        entity = _load_entity(session, kind, entity_id)
        change = _set_entity_projects(session, kind, entity, [p1.id, p2.id])
        session.flush()
        reconcile_entity_projects_change(
            session,
            picture_ids=[pic.id],
            ensure_project_ids=change.target_project_ids,
            remove_project_ids=change.removed,
            **_exclude_kwargs(kind, entity_id),
        )

        change = _set_entity_projects(session, kind, entity, [])
        session.flush()
        reconcile_entity_projects_change(
            session,
            picture_ids=[pic.id],
            ensure_project_ids=change.target_project_ids,
            remove_project_ids=change.removed,
            **_exclude_kwargs(kind, entity_id),
        )
        return (
            _entity_project_ids(session, kind, entity_id),
            entity.project_id,
            _memberships(session, pic.id),
            pic.project_id,
        )

    entity_projects, entity_primary, memberships, pointer = _run(server, scenario)
    assert entity_projects == []
    assert entity_primary is None
    assert memberships == set()
    assert pointer is None


@pytest.mark.parametrize("kind", ["character", "set"])
def test_secondary_membership_anchors_a_picture(server, kind):
    """Reference-aware retention must see an anchor's *secondary* project.

    The regression this pins: reading the primary-project FK instead of the join
    would miss an entity whose membership in the departed project is not its
    lowest one, and would evict the picture from a project it still belongs to.
    """

    def scenario(session):
        p1 = Project(name=f"anchor-a-{kind}")
        p2 = Project(name=f"anchor-b-{kind}")
        session.add(p1)
        session.add(p2)
        session.flush()
        pic = Picture(file_path="anchor.jpg")
        session.add(pic)
        session.flush()

        # Anchor entity: primary project p1, secondary p2.
        anchor_id = _make_anchor(session, kind, p1.id, pic.id, f"anchor-{kind}", 0)
        anchor = _load_entity(session, kind, anchor_id)
        _set_entity_projects(session, kind, anchor, [p1.id, p2.id])
        session.flush()

        # Moving entity: in p2 only, then leaves it. p2 must survive because the
        # anchor is still (secondarily) in p2.
        moving_id = _make_anchor(session, kind, p2.id, pic.id, f"moving-{kind}", 1)
        moving = _load_entity(session, kind, moving_id)
        session.add(PictureProjectMember(picture_id=pic.id, project_id=p2.id))
        session.flush()

        change = _set_entity_projects(session, kind, moving, [])
        session.flush()
        reconcile_entity_projects_change(
            session,
            picture_ids=[pic.id],
            ensure_project_ids=change.target_project_ids,
            remove_project_ids=change.removed,
            **_exclude_kwargs(kind, moving_id),
        )
        return _memberships(session, pic.id), p2.id

    memberships, p2_id = _run(server, scenario)
    assert p2_id in memberships


@pytest.mark.parametrize("kind", ["character", "set"])
def test_unknown_project_id_is_rejected(server, kind):
    """A membership write naming a non-existent project fails with 404 and leaves
    the entity untouched."""

    def scenario(session):
        p1 = Project(name=f"reject-{kind}")
        session.add(p1)
        session.flush()
        pic = Picture(file_path="reject.jpg")
        session.add(pic)
        session.flush()
        entity_id = _make_anchor(session, kind, p1.id, pic.id, f"reject-{kind}")
        entity = _load_entity(session, kind, entity_id)
        status = None
        try:
            _set_entity_projects(session, kind, entity, [p1.id, p1.id + 9999])
        except HTTPException as exc:
            status = exc.status_code
        return status, _entity_project_ids(session, kind, entity_id), p1.id

    status, entity_projects, p1_id = _run(server, scenario)
    assert status == 404
    assert entity_projects == [p1_id]


def test_pictures_put_on_a_person_join_the_projects_before_their_faces_are_read(server):
    """They wait for a face, as new files dropped on the person do, and those
    join at once. So does a stack's member without a face: a stack moves as a
    unit. A lone picture without a face was not assigned, and stays out."""
    quiesce_background_work(server)

    def seed(session):
        project = Project(name="waiting")
        person = Character(name="waiting")
        stack = PictureStack(name="waiting")
        reviewed = PictureStack(name="reviewed")
        names = ("read", "waiting", "stacked", "stacked_no_face", "no_face")
        names += ("named", "beside_named")
        pictures = {name: Picture(file_path=f"{name}.jpg") for name in names}
        session.add_all([project, person, stack, reviewed, *pictures.values()])
        session.flush()
        set_character_projects(session, person, [project.id])
        for position, name in enumerate(("stacked", "stacked_no_face")):
            pictures[name].stack_id = stack.id
            pictures[name].stack_position = position
        for position, name in enumerate(("named", "beside_named")):
            pictures[name].stack_id = reviewed.id
            pictures[name].stack_position = position
        named_face = Face(
            picture_id=pictures["named"].id,
            frame_index=0,
            face_index=0,
            character_id=person.id,
            bbox=[0, 0, 10, 10],
        )
        session.add(named_face)
        session.add(
            Face(
                picture_id=pictures["read"].id,
                frame_index=0,
                face_index=0,
                bbox=[0, 0, 10, 10],
            )
        )
        for name in ("stacked_no_face", "no_face"):
            session.add(
                Face(picture_id=pictures[name].id, frame_index=0, face_index=-1)
            )
        session.commit()
        ids = {name: pictures[name].id for name in names}
        return project.id, person.id, named_face.id, ids

    project_id, person_id, named_face_id, ids = _run(server, seed)

    def joined():
        return {
            name
            for name, pic_id in ids.items()
            if project_id in _run(server, _memberships, pic_id)
        }

    client = TestClient(server.api)
    login = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert login.status_code == 200, login.text

    assigned = client.post(
        f"{API_PREFIX}/characters/{person_id}/faces",
        json={
            "picture_ids": [
                ids[name] for name in ("read", "waiting", "stacked", "no_face")
            ]
        },
    )

    assert assigned.status_code == 200, assigned.text
    assert joined() == {"read", "waiting", "stacked", "stacked_no_face"}

    undone = client.post(f"{API_PREFIX}/operations/undo")
    assert undone.status_code == 200, undone.text
    assert joined() == set()

    # The named face is the person's already; the picture beside it waits.
    reviewed = client.post(
        f"{API_PREFIX}/characters/{person_id}/faces",
        json={
            "face_assignments": [{"picture_id": ids["named"], "face_id": named_face_id}]
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    assert joined() == {"named", "beside_named"}


def _waiting_picture(session, person, project, name):
    """A picture in *project* that waits for a face to become *person*'s."""
    picture = Picture(
        file_path=f"{name}.jpg",
        project_id=project.id,
        pending_character_id=person.id,
    )
    session.add(picture)
    session.flush()
    session.add(PictureProjectMember(project_id=project.id, picture_id=picture.id))
    return picture


def test_a_picture_that_waits_for_its_faces_follows_the_person_to_another_project(
    server,
):
    """Nothing looks at projects again once its face is found."""

    def seed(session):
        left, joined = Project(name="left"), Project(name="joined")
        person = Character(name="moving")
        session.add_all([left, joined, person])
        session.flush()
        set_character_projects(session, person, [left.id])
        picture = _waiting_picture(session, person, left, "moving")
        session.commit()
        return person.id, picture.id, joined.id

    person_id, picture_id, joined_id = _run(server, seed)
    client = TestClient(server.api)
    login = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert login.status_code == 200, login.text

    moved = client.patch(
        f"{API_PREFIX}/characters/{person_id}", json={"project_ids": [joined_id]}
    )

    assert moved.status_code == 200, moved.text
    assert _run(server, _memberships, picture_id) == {joined_id}


def test_a_picture_that_waits_for_its_faces_stays_in_the_persons_project(server):
    """A set that leaves the project does not take the person's picture along,
    nor the picture without a face that is stacked with it."""

    def scenario(session):
        project = Project(name="kept")
        person = Character(name="staying")
        stack = PictureStack(name="staying")
        session.add_all([project, person, stack])
        session.flush()
        set_character_projects(session, person, [project.id])
        picture = _waiting_picture(session, person, project, "staying")
        beside = Picture(file_path="beside.jpg", project_id=project.id)
        session.add(beside)
        session.flush()
        session.add(PictureProjectMember(project_id=project.id, picture_id=beside.id))
        session.add(Face(picture_id=beside.id, frame_index=0, face_index=-1))
        for position, member in enumerate((picture, beside)):
            member.stack_id = stack.id
            member.stack_position = position
        set_id = _make_anchor(session, "set", project.id, picture.id, "leaving")
        session.add(PictureSetMember(set_id=set_id, picture_id=beside.id))
        session.flush()
        reconcile_entity_projects_change(
            session,
            picture_ids=[picture.id, beside.id],
            ensure_project_ids=[],
            remove_project_ids=[project.id],
            exclude_set_id=set_id,
        )
        session.flush()
        return [_memberships(session, p.id) for p in (picture, beside)], project.id

    memberships, project_id = _run(server, scenario)
    assert memberships == [{project_id}, {project_id}]


def _stacks_in_a_leaving_set(server, sizes):
    """Stacks of *sizes* pictures in one project, all in one picture set.

    Returns the ids: ``(project_id, set_id, [[picture_id, …], …])``.
    """

    def seed(session):
        project = Project(name="large")
        leaving = PictureSet(name="leaving")
        session.add_all([project, leaving])
        session.flush()
        set_picture_set_projects(session, leaving, [project.id])
        stacks = []
        for size in sizes:
            stack = PictureStack(name="large")
            session.add(stack)
            session.flush()
            pictures = [
                Picture(
                    file_path=f"large_{stack.id}_{position}.jpg",
                    project_id=project.id,
                    stack_id=stack.id,
                    stack_position=position,
                )
                for position in range(size)
            ]
            session.add_all(pictures)
            session.flush()
            stacks.append([picture.id for picture in pictures])
        for picture_id in (pid for stack in stacks for pid in stack):
            session.add(PictureSetMember(set_id=leaving.id, picture_id=picture_id))
            session.add(
                PictureProjectMember(project_id=project.id, picture_id=picture_id)
            )
        session.commit()
        return project.id, leaving.id, stacks

    return _run(server, seed)


def _take_set_out(session, project_id, set_id, picture_ids):
    """Reconcile *picture_ids* after their set left the project, and return the
    ones still in it."""
    reconcile_entity_projects_change(
        session,
        picture_ids=picture_ids,
        ensure_project_ids=[],
        remove_project_ids=[project_id],
        exclude_set_id=set_id,
    )
    session.commit()
    return {pid for pid in picture_ids if project_id in _memberships(session, pid)}


def test_a_large_stack_with_many_people_and_sets_follows_its_set_out(server):
    """More pictures, people and sets in one stack than SQLite takes variables
    in one statement."""
    quiesce_background_work(server)
    project_id, set_id, [picture_ids] = _stacks_in_a_leaving_set(server, [120])

    def add_people_and_sets(session):
        for picture_id in picture_ids:
            for kind in ("character", "set"):
                _make_anchor(session, kind, None, picture_id, f"{kind}-{picture_id}")
        session.commit()

    _run(server, add_people_and_sets)

    with sqlite_variable_limit(server, 100):
        kept = _run(server, _take_set_out, project_id, set_id, picture_ids)

    assert kept == set()


def test_what_keeps_a_stack_in_a_project_is_read_once_for_all_its_pictures(server):
    """Once per picture made a stack of two thousand take half a minute."""
    quiesce_background_work(server)
    project_id, set_id, stacks = _stacks_in_a_leaving_set(server, [6, 4])
    kept_stack, left_stack = stacks

    def anchor_one_picture(session):
        _make_anchor(session, "character", project_id, kept_stack[3], "staying")
        session.commit()

    _run(server, anchor_one_picture)
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = server.vault.db._engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        kept = _run(
            server, _take_set_out, project_id, set_id, [*kept_stack, *left_stack]
        )
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert kept == set(kept_stack)
    lookups = [
        sql
        for sql in statements
        if "FROM characterprojectmember" in sql and "FROM face" in sql
    ]
    assert len(lookups) == len(stacks)


def test_a_deleted_picture_of_a_stack_keeps_only_itself_in_a_project(server):
    """What holds it does not hold the pictures the grid still shows."""
    quiesce_background_work(server)
    project_id, set_id, [picture_ids] = _stacks_in_a_leaving_set(server, [3])

    def delete_and_anchor_last(session):
        session.get(Picture, picture_ids[-1]).deleted = True
        _make_anchor(session, "set", project_id, picture_ids[-1], "staying")
        session.commit()

    _run(server, delete_and_anchor_last)

    kept = _run(server, _take_set_out, project_id, set_id, picture_ids)

    assert kept == {picture_ids[-1]}
