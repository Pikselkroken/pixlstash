"""Batch face assignment by picture_ids: best-face selection heuristics.

Covers the bootstrap heuristic for a character with no reference faces yet
(issue #645): single-face pictures in the batch are assigned first and then
serve as the comparison set for the multi-face pictures, so group shots pick
the same identity instead of simply the largest face.

Seeding follows the deterministic pattern of ``test_likeness_and_face_search``:
faces are inserted directly with explicit unit-ish feature vectors, so every
similarity in the assertions is arithmetic rather than a property of a real
face model.
"""

import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, select

from pixlstash.db_models import Character, Picture, Tag
from pixlstash.db_models.face import Face
from pixlstash.scoring import (
    compute_character_likeness_for_faces,
    match_faces_to_characters,
    select_reference_faces_for_character,
)
from pixlstash.server import Server
from pixlstash.services import operation_log_service
from pixlstash.utils.insightface_model_utils import DEFAULT_MODEL_PACK
from tests.utils import (
    API_PREFIX,
    quiesce_background_work,
    random_png,
    upload_pictures_and_wait,
    wait_for_faces,
)

ALONG_X = np.asarray([1, 0, 0, 0, 0, 0, 0, 0], dtype=np.float32).tobytes()
ALONG_Y = np.asarray([0, 1, 0, 0, 0, 0, 0, 0], dtype=np.float32).tobytes()
# 0.9 of the way toward +x: a strong match for ALONG_X, weak for ALONG_Y.
NEAR_X = np.asarray([0.9, 0.436, 0, 0, 0, 0, 0, 0], dtype=np.float32).tobytes()

SMALL_BBOX = [0, 0, 10, 10]
LARGE_BBOX = [0, 0, 200, 200]


def _add_face(
    server, pic_id, features, bbox, face_index=0, character_id=None, model_pack=None
):
    """Insert one Face row with explicit features and bbox; return its id."""
    holder = {}

    def _add(session):
        face = Face(
            picture_id=pic_id,
            frame_index=0,
            face_index=face_index,
            character_id=character_id,
            bbox=bbox,
            features=features,
            model_pack=model_pack,
        )
        session.add(face)
        session.commit()
        session.refresh(face)
        holder["id"] = face.id

    server.vault.db.run_task(_add)
    return holder["id"]


def _face_character_ids(server, face_ids):
    """Map face id to its current character_id, read straight from the DB."""

    def _fetch(session):
        rows = session.exec(
            select(Face.id, Face.character_id).where(Face.id.in_(list(face_ids)))
        ).all()
        return {int(fid): cid for fid, cid in rows}

    return server.vault.db.run_task(_fetch)


def _upload(client, count, seed=0):
    """Upload ``count`` noise pictures and return their picture ids."""
    images = [
        ("file", (f"img{i}.png", random_png(i), "image/png"))
        for i in range(seed, seed + count)
    ]
    import_status = upload_pictures_and_wait(client, images)
    assert import_status["status"] == "completed"
    return [r["picture_id"] for r in import_status["results"]]


def _create_character(client, name):
    resp = client.post(f"{API_PREFIX}/characters", json={"name": name})
    assert resp.status_code == 200, resp.text
    return resp.json()["character"]["id"]


def _assign_pictures(client, character_id, picture_ids):
    resp = client.post(
        f"{API_PREFIX}/characters/{character_id}/faces",
        json={"picture_ids": picture_ids},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "success"
    return body


def _stack(client, picture_ids):
    response = client.post(f"{API_PREFIX}/stacks", json={"picture_ids": picture_ids})
    assert response.status_code == 200, response.text
    return response.json()


def test_record_failure_rolls_back_face_assignment(monkeypatch):
    """A face-to-character join cannot survive without its undo receipt."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            login = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert login.status_code == 200
            picture_id = _upload(client, 1)[0]
            character_id = _create_character(client, "Atomic")
            face_id = _add_face(server, picture_id, ALONG_X, SMALL_BBOX)
            monkeypatch.setattr(
                operation_log_service,
                "record_operation_in_session",
                lambda *args, **kwargs: (_ for _ in ()).throw(
                    RuntimeError("face receipt failed")
                ),
            )

            with pytest.raises(RuntimeError, match="face receipt failed"):
                client.post(
                    f"{API_PREFIX}/characters/{character_id}/faces",
                    json={"face_ids": [face_id]},
                )

            assert _face_character_ids(server, [face_id]) == {face_id: None}
            assert (
                operation_log_service.list_operations(
                    server.vault, op_type="characters.assign"
                )
                == []
            )


def test_authoritative_face_assignment_rejects_a_mismatched_picture():
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            assert (
                client.post(
                    "/login",
                    json={"username": "testuser", "password": "testpassword"},
                ).status_code
                == 200
            )
            first, second = _upload(client, 2)
            character_id = _create_character(client, "Mismatch")
            first_face_id = _add_face(server, first, ALONG_X, SMALL_BBOX)
            second_face_id = _add_face(server, second, ALONG_X, SMALL_BBOX)
            _stack(client, [first, second])

            response = client.post(
                f"{API_PREFIX}/characters/{character_id}/faces",
                json={
                    "face_assignments": [
                        {"picture_id": second, "face_id": first_face_id}
                    ]
                },
            )

            assert response.status_code == 422, response.text
            assert _face_character_ids(server, [first_face_id, second_face_id]) == {
                first_face_id: None,
                second_face_id: None,
            }


def test_authoritative_face_assignment_is_exact_stack_atomic_and_undoable():
    """The reviewed face wins verbatim; stack siblings use normal selection."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            assert (
                client.post(
                    "/login",
                    json={"username": "testuser", "password": "testpassword"},
                ).status_code
                == 200
            )
            reference_id, reviewed_id, sibling_id = _upload(client, 3)
            character_id = _create_character(client, "Stack atomic")
            _add_face(
                server,
                reference_id,
                ALONG_X,
                SMALL_BBOX,
                character_id=character_id,
            )

            reviewed_winner = _add_face(
                server, reviewed_id, ALONG_Y, SMALL_BBOX, face_index=0
            )
            reviewed_rerank_winner = _add_face(
                server, reviewed_id, ALONG_X, LARGE_BBOX, face_index=1
            )
            sibling_bystander = _add_face(
                server, sibling_id, ALONG_Y, LARGE_BBOX, face_index=0
            )
            sibling_target = _add_face(
                server, sibling_id, NEAR_X, SMALL_BBOX, face_index=1
            )
            _stack(client, [reviewed_id, sibling_id])

            assigned = client.post(
                f"{API_PREFIX}/characters/{character_id}/faces",
                json={
                    "face_assignments": [
                        {"picture_id": reviewed_id, "face_id": reviewed_winner}
                    ]
                },
            )

            assert assigned.status_code == 200, assigned.text
            assert set(assigned.json()["face_ids"]) == {
                reviewed_winner,
                sibling_target,
            }
            assert _face_character_ids(
                server,
                [
                    reviewed_winner,
                    reviewed_rerank_winner,
                    sibling_bystander,
                    sibling_target,
                ],
            ) == {
                reviewed_winner: character_id,
                reviewed_rerank_winner: None,
                sibling_bystander: None,
                sibling_target: character_id,
            }

            undone = client.post(f"{API_PREFIX}/operations/undo")
            assert undone.status_code == 200, undone.text
            assert set(undone.json()["picture_ids"]) == {reviewed_id, sibling_id}
            assert _face_character_ids(
                server,
                [
                    reviewed_winner,
                    reviewed_rerank_winner,
                    sibling_bystander,
                    sibling_target,
                ],
            ) == {
                reviewed_winner: None,
                reviewed_rerank_winner: None,
                sibling_bystander: None,
                sibling_target: None,
            }


def test_face_search_mixed_legacy_reference_widths_returns_422():
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            assert (
                client.post(
                    "/login",
                    json={"username": "testuser", "password": "testpassword"},
                ).status_code
                == 200
            )
            first, second, candidate = _upload(client, 3)
            character_id = _create_character(client, "Mixed widths")
            _add_face(
                server,
                first,
                np.asarray([1, 0, 0, 0], dtype=np.float32).tobytes(),
                SMALL_BBOX,
                character_id=character_id,
            )
            _add_face(
                server,
                second,
                np.asarray([1, 0, 0, 0, 0, 0, 0, 0], dtype=np.float32).tobytes(),
                SMALL_BBOX,
                character_id=character_id,
            )
            _add_face(
                server,
                candidate,
                np.asarray([1, 0, 0, 0], dtype=np.float32).tobytes(),
                SMALL_BBOX,
            )

            response = client.post(
                f"{API_PREFIX}/pictures/face-search",
                params={
                    "source_character_id": character_id,
                    "exclude_character_id": character_id,
                },
            )

            assert response.status_code == 422, response.text
            assert "incompatible embedding widths [4, 8]" in response.json()["detail"]


def test_suggest_more_max_winner_is_assigned_without_softmax_reranking():
    """Search and assignment share one winning-face decision."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            assert (
                client.post(
                    "/login",
                    json={"username": "testuser", "password": "testpassword"},
                ).status_code
                == 200
            )
            picture_ids = _upload(client, 11)
            reference_ids, candidate_id = picture_ids[:10], picture_ids[10]
            character_id = _create_character(client, "Reducer parity")

            ref_a = np.asarray([1.0, 0.0], dtype=np.float32).tobytes()
            ref_b = np.asarray([0.5, 0.8660254], dtype=np.float32).tobytes()
            for index, picture_id in enumerate(reference_ids):
                _add_face(
                    server,
                    picture_id,
                    ref_a if index == 0 else ref_b,
                    SMALL_BBOX,
                    character_id=character_id,
                )
            candidate_a = _add_face(
                server, candidate_id, ref_a, SMALL_BBOX, face_index=0
            )
            candidate_b = _add_face(
                server,
                candidate_id,
                np.asarray([0.8660254, 0.5], dtype=np.float32).tobytes(),
                LARGE_BBOX,
                face_index=1,
            )

            def old_softmax_winner(session):
                refs = session.exec(
                    select(Face).where(Face.picture_id.in_(reference_ids))
                ).all()
                candidates = session.exec(
                    select(Face).where(Face.picture_id == candidate_id)
                ).all()
                scores = compute_character_likeness_for_faces(refs, candidates)
                return max(scores, key=scores.get)

            assert server.vault.db.run_task(old_softmax_winner) == candidate_b

            search = client.post(
                f"{API_PREFIX}/pictures/face-search",
                params={
                    "source_character_id": character_id,
                    "exclude_character_id": character_id,
                    "combine": "max",
                    "top_n": 100,
                },
            )
            assert search.status_code == 200, search.text
            match = next(
                row for row in search.json() if row["picture_id"] == candidate_id
            )
            assert match["face_id"] == candidate_a

            assigned = client.post(
                f"{API_PREFIX}/characters/{character_id}/faces",
                json={
                    "face_assignments": [
                        {
                            "picture_id": match["picture_id"],
                            "face_id": match["face_id"],
                        }
                    ]
                },
            )
            assert assigned.status_code == 200, assigned.text
            assert assigned.json()["face_ids"] == [candidate_a]
            assert _face_character_ids(server, [candidate_a, candidate_b]) == {
                candidate_a: character_id,
                candidate_b: None,
            }


def test_new_character_bootstraps_multi_face_pictures_from_solo_shots():
    """A brand-new character assigned a mixed batch: the solo shots are
    assigned directly and their faces become the comparison set for the group
    shot, so the group shot assigns the matching (smaller) face instead of the
    largest bystander. The multi-face picture comes first in the request to
    prove the two-pass ordering, not the request order, decides."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            group_pid, solo1_pid, solo2_pid = _upload(client, 3)
            character_id = _create_character(client, "Newcomer")

            solo1_fid = _add_face(server, solo1_pid, ALONG_X, SMALL_BBOX)
            solo2_fid = _add_face(server, solo2_pid, ALONG_X, SMALL_BBOX)
            bystander_fid = _add_face(
                server, group_pid, ALONG_Y, LARGE_BBOX, face_index=0
            )
            target_fid = _add_face(server, group_pid, NEAR_X, SMALL_BBOX, face_index=1)

            body = _assign_pictures(
                client, character_id, [group_pid, solo1_pid, solo2_pid]
            )

            assigned = _face_character_ids(
                server, [solo1_fid, solo2_fid, bystander_fid, target_fid]
            )
            assert assigned[solo1_fid] == character_id
            assert assigned[solo2_fid] == character_id
            assert assigned[target_fid] == character_id, (
                f"group shot assigned the wrong face: {assigned}, response {body}"
            )
            assert assigned[bystander_fid] is None, (
                f"largest bystander face was assigned: {assigned}"
            )
            assert set(body["face_ids"]) == {solo1_fid, solo2_fid, target_fid}


def test_new_character_all_multi_face_keeps_largest_face_fallback():
    """With no reference faces and no single-face pictures to bootstrap from,
    the largest-face fallback still applies."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            (group_pid,) = _upload(client, 1)
            character_id = _create_character(client, "Newcomer")

            largest_fid = _add_face(
                server, group_pid, ALONG_Y, LARGE_BBOX, face_index=0
            )
            smaller_fid = _add_face(server, group_pid, NEAR_X, SMALL_BBOX, face_index=1)

            body = _assign_pictures(client, character_id, [group_pid])

            assigned = _face_character_ids(server, [largest_fid, smaller_fid])
            assert assigned[largest_fid] == character_id, (
                f"largest-face fallback did not apply: {assigned}, response {body}"
            )
            assert assigned[smaller_fid] is None
            assert body["face_ids"] == [largest_fid]


def test_existing_reference_faces_still_drive_selection():
    """A character that already has reference faces keeps the pre-existing
    behaviour: the multi-face picture assigns the face most like the
    references, even when it is not the largest."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            ref_pid, group_pid = _upload(client, 2)
            character_id = _create_character(client, "Established")

            # Pre-assigned reference face: makes
            # select_reference_faces_for_character return a non-empty set.
            ref_fid = _add_face(
                server, ref_pid, ALONG_X, SMALL_BBOX, character_id=character_id
            )
            bystander_fid = _add_face(
                server, group_pid, ALONG_Y, LARGE_BBOX, face_index=0
            )
            target_fid = _add_face(server, group_pid, NEAR_X, SMALL_BBOX, face_index=1)

            body = _assign_pictures(client, character_id, [group_pid])

            assigned = _face_character_ids(server, [ref_fid, bystander_fid, target_fid])
            assert assigned[ref_fid] == character_id
            assert assigned[target_fid] == character_id, (
                f"reference-likeness selection regressed: {assigned}, response {body}"
            )
            assert assigned[bystander_fid] is None
            assert body["face_ids"] == [target_fid]


def test_assignment_reports_which_pictures_joined_waited_or_had_no_face():
    """The response says, per picture, whether it joined the person, waits
    for face extraction, or has no face. A picture where extraction found no
    face (only the sentinel row) is not counted as assigned; a picture with no
    face rows yet stays a pending assignment, not a failure."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200
            face_pid, no_face_pid, pending_pid = _upload(client, 3)
            # Face extraction must not touch the hand-placed rows below. Let it
            # finish on these pictures first (it writes the no-face sentinel),
            # so no batch found before the finders go can still name them.
            for pic_id in (face_pid, no_face_pid, pending_pid):
                assert wait_for_faces(client, pic_id, timeout_s=60), pic_id
            quiesce_background_work(server)

            def seed(session):
                for face in session.exec(
                    select(Face).where(
                        Face.picture_id.in_([face_pid, no_face_pid, pending_pid])
                    )
                ).all():
                    session.delete(face)
                # Delete before the insert: the sentinel takes the same
                # (picture, frame, face) key extraction just wrote.
                session.flush()
                session.add(
                    Face(
                        picture_id=no_face_pid,
                        frame_index=0,
                        face_index=-1,
                        bbox=None,
                    )
                )
                session.commit()

            server.vault.db.run_task(seed)
            face_fid = _add_face(server, face_pid, ALONG_X, SMALL_BBOX)
            character_id = _create_character(client, "Outcomes")

            body = _assign_pictures(
                client, character_id, [face_pid, no_face_pid, pending_pid]
            )

            assert body["face_ids"] == [face_fid]
            assert body["assigned_picture_ids"] == [face_pid]
            assert body["pending_picture_ids"] == [pending_pid]
            assert body["no_face_picture_ids"] == [no_face_pid]
            assert body["left_out_picture_ids"] == [no_face_pid]

            def pending_of(session, pic_id):
                return session.get(Picture, pic_id).pending_character_id

            assert server.vault.db.run_task(pending_of, pending_pid) == character_id, (
                "a picture not yet scanned still joins once extraction runs"
            )

            only_no_face = _assign_pictures(client, character_id, [no_face_pid])
            assert only_no_face["face_ids"] == []
            assert only_no_face["assigned_picture_ids"] == []
            assert only_no_face["pending_picture_ids"] == []
            assert only_no_face["no_face_picture_ids"] == [no_face_pid]

            again = _assign_pictures(client, character_id, [face_pid])
            assert again["already_assigned_ids"] == [face_fid]
            assert again["assigned_picture_ids"] == [face_pid]
            assert again["no_face_picture_ids"] == []

            # A stack leaves Unassigned once any member joins, so a faceless
            # cover whose partner joined is no face, but not left out.
            _stack(client, [no_face_pid, face_pid])
            stacked = _assign_pictures(
                client, _create_character(client, "Stacked"), [no_face_pid]
            )
            assert stacked["assigned_picture_ids"] == [face_pid]
            assert stacked["no_face_picture_ids"] == [no_face_pid]
            assert stacked["left_out_picture_ids"] == []


def test_only_reference_faces_of_the_same_pack_choose_the_face():
    """Embeddings of different model packs are not comparable, so a reference
    face of another pack does not pick the face: the largest one is assigned,
    unless one reference is of the same pack."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            ref_pid, group_pid = _upload(client, 2)
            character_id = _create_character(client, "Other pack")
            _add_face(
                server,
                ref_pid,
                ALONG_X,
                SMALL_BBOX,
                character_id=character_id,
                model_pack="auraface",
            )
            largest_fid = _add_face(
                server,
                group_pid,
                ALONG_Y,
                LARGE_BBOX,
                face_index=0,
                model_pack=DEFAULT_MODEL_PACK,
            )
            aligned_fid = _add_face(
                server,
                group_pid,
                NEAR_X,
                SMALL_BBOX,
                face_index=1,
                model_pack=DEFAULT_MODEL_PACK,
            )

            body = _assign_pictures(client, character_id, [group_pid])

            assert _face_character_ids(server, [largest_fid, aligned_fid]) == {
                largest_fid: character_id,
                aligned_fid: None,
            }
            assert body["face_ids"] == [largest_fid]

            # Ten five-star faces of the other pack take no place from the one
            # reference that compares.
            stale_pid, fresh_pid, second_pid = _upload(client, 3, seed=2)
            resp = client.patch(f"{API_PREFIX}/pictures/{stale_pid}", json={"score": 5})
            assert resp.status_code == 200, resp.text
            refreshed_id = _create_character(client, "Partly refreshed")
            for index in range(10):
                _add_face(
                    server,
                    stale_pid,
                    ALONG_X,
                    SMALL_BBOX,
                    face_index=index,
                    character_id=refreshed_id,
                    model_pack="auraface",
                )
            _add_face(
                server,
                fresh_pid,
                ALONG_X,
                SMALL_BBOX,
                character_id=refreshed_id,
                model_pack=DEFAULT_MODEL_PACK,
            )
            _add_face(
                server,
                second_pid,
                ALONG_Y,
                LARGE_BBOX,
                face_index=0,
                model_pack=DEFAULT_MODEL_PACK,
            )
            matching_fid = _add_face(
                server,
                second_pid,
                NEAR_X,
                SMALL_BBOX,
                face_index=1,
                model_pack=DEFAULT_MODEL_PACK,
            )
            body = _assign_pictures(client, refreshed_id, [second_pid])
            assert body["face_ids"] == [matching_fid]


def test_removing_faces_passes_over_a_face_that_is_not_there():
    """A face id gone since the page loaded, or a picture with no faces, is
    passed over, and the faces that are there are still removed."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200
            held, bare = _upload(client, 2)
            character_id = _create_character(client, "Removed")
            other_id = _create_character(client, "Someone else")
            own_face = _add_face(
                server, held, ALONG_X, SMALL_BBOX, character_id=character_id
            )
            other_face = _add_face(
                server, held, ALONG_Y, SMALL_BBOX, face_index=1, character_id=other_id
            )
            gone_face = max(own_face, other_face) + 1_000_000
            url = f"{API_PREFIX}/characters/{character_id}/faces"

            def seed(session):
                session.get(Picture, held).text_embedding = b"example-embedding"
                session.commit()

            def has_text_embedding(session):
                return session.get(Picture, held).text_embedding is not None

            server.vault.db.run_task(seed)

            resp = client.request(
                "DELETE", url, json={"face_ids": [own_face, other_face, gone_face]}
            )
            assert resp.status_code == 200, resp.text
            assert _face_character_ids(server, [own_face, other_face]) == {
                own_face: None,
                other_face: other_id,
            }, "only this person's faces are removed"
            assert not server.vault.db.run_immediate_read_task(has_text_embedding), (
                "the person's name leaves the picture's search text"
            )

            resp = client.request("DELETE", url, json={"picture_ids": [bare]})
            assert resp.status_code == 200, resp.text


# --- a picture of several people (a run loading their LoRAs) ---------------


def _vec(*values):
    return np.asarray(values, dtype=np.float32).tobytes()


@pytest.fixture
def library():
    """An in-memory vault: matching reads faces, no server needed."""
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _person(session, name, *references):
    """A person whose reference faces (one picture each) have *references*."""
    character = Character(name=name)
    session.add(character)
    session.commit()
    for features in references:
        picture = Picture(file_path=f"{name}.png", deleted=False, score=5)
        session.add(picture)
        session.commit()
        session.add(
            Face(
                picture_id=picture.id,
                face_index=0,
                character_id=character.id,
                bbox=SMALL_BBOX,
                features=features,
            )
        )
    session.commit()
    return character.id


def _group(session, *faces):
    """A picture with *faces*, each ``(features, bbox)`` or with a character."""
    picture = Picture(file_path="group.png", deleted=False)
    session.add(picture)
    session.commit()
    rows = []
    for index, (features, bbox, *named) in enumerate(faces):
        face = Face(
            picture_id=picture.id,
            face_index=index,
            bbox=bbox,
            features=features,
            character_id=named[0] if named else None,
        )
        session.add(face)
        rows.append(face)
    session.commit()
    return rows


def test_find_returns_faces_in_id_order(library):
    first, second = _group(library, (ALONG_X, SMALL_BBOX), (ALONG_Y, SMALL_BBOX))
    library.connection().exec_driver_sql("PRAGMA reverse_unordered_selects = ON")
    found = Face.find(library, picture_id=first.picture_id)
    assert [face.id for face in found] == [first.id, second.id]


def test_two_peoples_faces_are_matched_by_likeness_not_size(library):
    a = _person(library, "a", ALONG_X)
    b = _person(library, "b", ALONG_Y)
    like_b, like_a = _group(library, (ALONG_Y, LARGE_BBOX), (NEAR_X, SMALL_BBOX))
    assert match_faces_to_characters(library, [like_b, like_a], [a, b]) == {
        like_a.id: a,
        like_b.id: b,
    }


def test_the_strongest_pair_is_taken_first(library):
    """f1 is most like a (0.83), so a gets it, and b takes f2 though it is
    unlike them (0.00): b is in the run, so b gets the face left."""
    a = _person(library, "a", _vec(-0.293, 0.035, -0.956))
    b = _person(library, "b", _vec(-0.174, -0.918, -0.356))
    f1, f2 = _group(
        library,
        (_vec(-0.506, -0.452, -0.734), SMALL_BBOX),
        (_vec(0.524, 0.219, -0.823), SMALL_BBOX),
    )
    likeness = compute_character_likeness_for_faces(
        [library.exec(select(Face).where(Face.character_id == a)).one()], [f1, f2]
    )
    assert likeness[f1.id] > likeness[f2.id]
    assert match_faces_to_characters(library, [f1, f2], [a, b]) == {
        f1.id: a,
        f2.id: b,
    }


def test_the_less_obvious_person_still_gets_the_face_left(library):
    """b's face came out unlike b, but a takes the obvious one and b the rest."""
    a = _person(library, "a", ALONG_X)
    b = _person(library, "b", ALONG_Y)
    like_a, stranger = _group(
        library, (NEAR_X, SMALL_BBOX), (_vec(0, 0, 1, 0, 0, 0, 0, 0), LARGE_BBOX)
    )
    assert match_faces_to_characters(library, [like_a, stranger], [a, b]) == {
        like_a.id: a,
        stranger.id: b,
    }


def test_a_face_is_scored_only_against_references_of_its_own_pack(library):
    """b's reference faces are of another model pack. Compared across packs
    they look most like the small face (0.90, against a's 0.44); scored in
    its own pack, the small face is a's, and b takes the face left."""
    a = _person(library, "a", ALONG_Y)
    b = _person(library, "b", ALONG_X)
    small, large = _group(
        library, (NEAR_X, SMALL_BBOX), (_vec(0, 0, 1, 0, 0, 0, 0, 0), LARGE_BBOX)
    )
    for face in library.exec(select(Face)).all():
        face.model_pack = "auraface" if face.character_id == b else DEFAULT_MODEL_PACK
    library.commit()
    assert match_faces_to_characters(library, [small, large], [a, b]) == {
        small.id: a,
        large.id: b,
    }


@pytest.mark.parametrize(
    "packs",
    [[None], ["auraface"] * 10 + [DEFAULT_MODEL_PACK]],
    ids=["no-reference-records-a-pack", "one-refreshed-after-ten-stale"],
)
def test_references_that_compare_are_found(library, packs):
    """References that record no pack count as the face's own, and stale ones
    take no refreshed reference's place: the face that looks like the person is
    named, not the largest."""
    a = _person(library, "a", *[ALONG_X] * len(packs))
    small, large = _group(
        library, (NEAR_X, SMALL_BBOX), (_vec(0, 0, 1, 0, 0, 0, 0, 0), LARGE_BBOX)
    )
    small.model_pack = large.model_pack = DEFAULT_MODEL_PACK
    references = library.exec(select(Face).where(Face.character_id == a)).all()
    for face, pack in zip(references, packs, strict=True):
        face.model_pack = pack
    library.commit()
    assert match_faces_to_characters(library, [small, large], [a]) == {small.id: a}


def test_a_named_face_and_its_person_are_left_out(library):
    a = _person(library, "a", ALONG_X)
    b = _person(library, "b", ALONG_Y)
    named, free = _group(library, (NEAR_X, SMALL_BBOX, b), (ALONG_X, SMALL_BBOX))
    assert match_faces_to_characters(library, [named, free], [a, b]) == {free.id: a}


def test_one_person_with_no_references_gets_the_largest_face_left(library):
    a = _person(library, "a", ALONG_X)
    newcomer = _person(library, "newcomer")
    like_a, small, large = _group(
        library,
        (ALONG_X, LARGE_BBOX),
        (ALONG_Y, SMALL_BBOX),
        (ALONG_Y, [0, 0, 100, 100]),
    )
    assert match_faces_to_characters(
        library, [like_a, small, large], [newcomer, a]
    ) == {like_a.id: a, large.id: newcomer}


def test_people_with_no_references_take_the_largest_faces_in_turn(library):
    """Nothing to score them by, so in order, until the faces run out."""
    first = _person(library, "first")
    second = _person(library, "second")
    third = _person(library, "third")
    small, large = _group(library, (ALONG_X, SMALL_BBOX), (ALONG_Y, LARGE_BBOX))
    assert match_faces_to_characters(
        library, [small, large], [first, second, third]
    ) == {large.id: first, small.id: second}


# --- reference faces for a person with no reference cluster ----------------


@contextmanager
def _variable_limit(session, limit):
    """Lower how many parameters SQLite binds per statement, then restore it."""
    dbapi = session.connection().connection.dbapi_connection
    previous = dbapi.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
    dbapi.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)
    try:
        yield
    finally:
        dbapi.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous)


def test_references_for_a_person_on_more_pictures_than_sqlite_binds(library):
    """Lowered here to 20 parameters a statement; a desktop SQLite stops at
    32766. The oldest picture carries a penalised tag, so it goes last."""
    person = _person(library, "a")
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    pictures = []
    for day in range(40):
        picture = Picture(file_path="ref.png", created_at=start + timedelta(days=day))
        library.add(picture)
        pictures.append(picture)
    library.commit()
    faces = []
    for picture in pictures:
        face = Face(
            picture_id=picture.id,
            face_index=0,
            character_id=person,
            bbox=SMALL_BBOX,
            features=ALONG_X,
        )
        library.add(face)
        faces.append(face)
    library.add(Tag(picture_id=pictures[0].id, tag="noise"))
    library.commit()
    face_ids = [face.id for face in faces]

    with _variable_limit(library, 20):
        references = select_reference_faces_for_character(library, person)

    assert [face.id for face in references] == face_ids[1:6]
