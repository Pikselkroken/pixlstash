import asyncio
import json
import tempfile
import os
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import select, func

from pixlstash.server import Server
from pixlstash.db_models.character import Character
from pixlstash.db_models.face import Face
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.picture_likeness import PictureLikeness
from pixlstash.db_models.tag import Tag
from pixlstash.routes.pictures import _likeness_search as _likeness_search_module
from pixlstash.routes import _helpers as search_helpers
from pixlstash.routes._helpers import (
    SEARCH_UPLOAD_MAX_BYTES,
    SEARCH_UPLOAD_MAX_FILES,
    SearchUploadLengthMiddleware,
)
from pixlstash.scoring.character_likeness import count_pictures_by_character_likeness
from pixlstash.services import search_query_service
from pixlstash.services.face_clusters import model_pack_of
from pixlstash.tasks import SourceFaceLikenessTask, TaskType
from pixlstash.vault import Vault
from tests.utils import (
    API_PREFIX,
    poll_until_zero,
    random_png,
    upload_pictures_and_wait,
    wait_for_faces,
)


def _wait_for_image_embeddings(server, picture_ids, timeout_s=120):
    """Block until all given pictures have a stored image_embedding."""
    id_set = list(picture_ids)

    def _count_missing(session):
        result = session.exec(
            select(func.count())
            .select_from(Picture)
            .where(Picture.id.in_(id_set))
            .where(Picture.image_embedding.is_(None))
        ).one()
        return result[0] if isinstance(result, tuple) else (result or 0)

    poll_until_zero(server, _count_missing, "image embeddings", timeout_s=timeout_s)


def _photo_stored_on_its_side() -> bytes:
    """A JPEG stored on its side with EXIF orientation 6: sky over grass, with
    a sun at the top left, once it is turned to show."""
    upright = np.zeros((512, 384, 3), dtype=np.uint8)
    upright[:256] = (90, 150, 235)
    upright[256:] = (40, 140, 50)
    yy, xx = np.ogrid[:512, :384]
    upright[(yy - 90) ** 2 + (xx - 90) ** 2 < 50**2] = (255, 220, 60)
    # Orientation 6 is "turn 90 degrees clockwise to show", so the stored
    # frame is the upright one turned 90 degrees anticlockwise.
    stored = Image.fromarray(upright).transpose(Image.Transpose.ROTATE_90)
    exif = Image.Exif()
    exif[0x0112] = 6
    buf = BytesIO()
    stored.save(buf, format="JPEG", exif=exif, quality=95)
    return buf.getvalue()


def test_likeness_search_basic():
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            response = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert response.status_code == 200

            sideways = _photo_stored_on_its_side()
            images = [
                ("file", ("img1.png", random_png(0), "image/png")),
                ("file", ("img2.png", random_png(1), "image/png")),
                ("file", ("side.jpg", sideways, "image/jpeg")),
            ]
            import_status = upload_pictures_and_wait(client, images)
            assert import_status["status"] == "completed"
            picture_ids = [r["picture_id"] for r in import_status["results"]]

            # Wait for CLIP image embeddings to be computed before querying.
            _wait_for_image_embeddings(server, picture_ids)

            # POST to likeness-search
            resp = client.post(
                f"{API_PREFIX}/pictures/likeness-search"
                f"?source_picture_ids={picture_ids[0]}&top_n=10&threshold=0.01"
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert isinstance(data, list)
            # Should include the source image itself
            ids = [r["picture_id"] for r in data]
            assert picture_ids[0] in ids

            # The same photo uploaded as the query is read upright, as the
            # library read it, so it finds itself.
            resp = client.post(
                f"{API_PREFIX}/pictures/likeness-search",
                params={"top_n": 10, "threshold": 0.01},
                files=[("files", ("side.jpg", sideways, "image/jpeg"))],
            )
            assert resp.status_code == 200, resp.text
            top = resp.json()[0]
            assert top["picture_id"] == picture_ids[2], resp.json()
            assert top["likeness"] > 0.99, top


def test_score_character_likeness_basic():
    """The stateless gate-scoring endpoint returns one result per uploaded file
    without importing anything, and reports frames as ineligible when there is
    nothing to score against."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            response = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert response.status_code == 200

            # A reference character with no reference faces yet.
            resp = client.post(f"{API_PREFIX}/characters", json={"name": "Gate Ref"})
            assert resp.status_code == 200, resp.text
            character_id = resp.json()["character"]["id"]

            files = [
                ("files", ("a.png", random_png(0), "image/png")),
                ("files", ("b.png", random_png(1), "image/png")),
            ]
            resp = client.post(
                f"{API_PREFIX}/pictures/score_character_likeness",
                files=files,
                data={"reference_character_id": character_id},
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["reference_character_id"] == character_id

            results = data["results"]
            assert len(results) == 2
            assert [r["index"] for r in results] == [0, 1]
            # Nothing imported: the uploaded frames never become vault pictures.
            for r in results:
                assert {"index", "character_likeness", "eligible"} <= set(r)
                # The character has no reference faces (and the random-noise
                # frames have no detectable face), so nothing is scorable.
                assert r["eligible"] is False
                assert r["character_likeness"] is None

            # Scoring must not have imported the frames as pictures.
            def _picture_count(session):
                result = session.exec(select(func.count()).select_from(Picture)).one()
                return result[0] if isinstance(result, tuple) else (result or 0)

            assert server.vault.db.run_task(_picture_count) == 0


def test_score_character_likeness_combine_param():
    """The gate-scoring endpoint accepts a valid `combine` strategy and rejects
    an unknown one with 400."""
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

            resp = client.post(f"{API_PREFIX}/characters", json={"name": "Gate Ref"})
            assert resp.status_code == 200, resp.text
            character_id = resp.json()["character"]["id"]

            # A valid combine strategy passes validation. (It may still 503 in
            # an environment without an inference engine, so assert only that it
            # is not rejected as a bad request - the happy path is covered by
            # test_score_character_likeness_basic.)
            resp = client.post(
                f"{API_PREFIX}/pictures/score_character_likeness",
                files=[("files", ("a.png", random_png(0), "image/png"))],
                data={"reference_character_id": character_id, "combine": "max"},
            )
            assert resp.status_code != 400, resp.text

            # An unknown combine strategy is rejected with 400 before any
            # scoring or inference is attempted.
            resp = client.post(
                f"{API_PREFIX}/pictures/score_character_likeness",
                files=[("files", ("a.png", random_png(0), "image/png"))],
                data={"reference_character_id": character_id, "combine": "bogus"},
            )
            assert resp.status_code == 400, resp.text
            assert "combine" in resp.json()["detail"].lower()


def test_compute_character_likeness_combine_modes():
    """compute_character_likeness_for_faces reduces across reference faces per
    the combine strategy, and defaults to the legacy softmax behaviour."""
    import types
    import numpy as np
    from pixlstash.scoring import compute_character_likeness_for_faces

    def face(vec, fid=None):
        return types.SimpleNamespace(
            features=np.asarray(vec, dtype=np.float32).tobytes(), id=fid
        )

    # Candidate strongly matches reference A, weakly matches reference B.
    refs = [face([1.0, 0.0, 0.0]), face([0.0, 1.0, 0.0])]
    cands = [face([0.9, 0.1, 0.0], fid=42)]

    def score(mode=None):
        kwargs = {} if mode is None else {"combine": mode}
        return compute_character_likeness_for_faces(refs, cands, **kwargs)[42]

    sim_a, sim_b = score("max"), score("min")
    assert sim_a > sim_b  # max picks the strong reference, min the weak one
    assert abs(score("mean") - (sim_a + sim_b) / 2.0) < 1e-5
    # softmax (the default) leans toward the best match: between mean and max.
    assert score("mean") < score("softmax") <= sim_a
    # Omitting combine must equal the explicit softmax default (backward compat).
    assert abs(score() - score("softmax")) < 1e-9


def test_score_character_likeness_requires_auth():
    """The scoring endpoint rejects unauthenticated requests."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                f"{API_PREFIX}/pictures/score_character_likeness",
                files=[("files", ("a.png", random_png(0), "image/png"))],
                data={"reference_character_id": 1},
            )
            assert resp.status_code == 401, resp.text


def _face_features(seed: int) -> bytes:
    """Deterministic synthetic face feature vector (float32 bytes)."""
    rng = np.random.default_rng(seed)
    return rng.normal(size=8).astype(np.float32).tobytes()


def _add_face(server, pic_id, char_id, seed, face_index=0):
    """Insert a Face row with synthetic features directly into the DB."""

    def _add(session):
        session.add(
            Face(
                picture_id=pic_id,
                frame_index=0,
                face_index=face_index,
                character_id=char_id,
                bbox=[0, 0, 10, 10],
                features=_face_features(seed),
            )
        )
        session.commit()

    server.vault.db.run_task(_add)


def _seed_likeness_stack_scenario(client, server):
    """Seed the character-view stack scenario for CHARACTER_LIKENESS tests.

    Layout (character X = the viewed character, R = the likeness reference):

    - stack 1: leader ``a`` (position 0, NO face for X) + child ``b`` (X face).
      Scoped-leader semantics must represent this stack by ``b``; the naive
      global-leader clause dropped it entirely.
    - stack 2: leader ``d`` (position 0, X face) + child ``e`` (no face).
      Must still be represented by ``d`` (no over-blocking).
    - ``c``: unstacked picture with an X face.
    - ``r``: unstacked picture with R's reference face.

    Returns:
        (x_id, ref_id, ids) where ids is a dict of picture ids by key a-e, r.
    """
    images = [
        ("file", (f"{key}.png", random_png(i), "image/png"))
        for i, key in enumerate(["a", "b", "c", "d", "e", "r"])
    ]
    import_status = upload_pictures_and_wait(client, images)
    assert import_status["status"] == "completed"
    ids = dict(
        zip(
            ["a", "b", "c", "d", "e", "r"],
            [r["picture_id"] for r in import_status["results"]],
        )
    )

    resp = client.post(f"{API_PREFIX}/characters", json={"name": "Viewed X"})
    assert resp.status_code == 200, resp.text
    x_id = resp.json()["character"]["id"]
    resp = client.post(f"{API_PREFIX}/characters", json={"name": "Likeness Ref"})
    assert resp.status_code == 200, resp.text
    ref_id = resp.json()["character"]["id"]

    # Stack 1: a is the position-0 leader, b the child.
    resp = client.post(
        f"{API_PREFIX}/stacks", json={"picture_ids": [ids["a"], ids["b"]]}
    )
    assert resp.status_code == 200, resp.text
    # Stack 2: d is the position-0 leader, e the child.
    resp = client.post(
        f"{API_PREFIX}/stacks", json={"picture_ids": [ids["d"], ids["e"]]}
    )
    assert resp.status_code == 200, resp.text

    _add_face(server, ids["r"], ref_id, seed=1)
    _add_face(server, ids["b"], x_id, seed=2)
    _add_face(server, ids["c"], x_id, seed=3)
    _add_face(server, ids["d"], x_id, seed=4)

    return x_id, ref_id, ids


def test_character_likeness_stack_scoped_leader_listing_and_count():
    """CHARACTER_LIKENESS with stack_leaders_only uses scoped-leader semantics:
    a stack whose global leader has no face for the viewed character is
    represented by its lowest-positioned in-scope member instead of vanishing,
    while stacks whose leader IS in scope are still returned (no over-blocking).
    The count helper agrees with the listing."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            x_id, ref_id, ids = _seed_likeness_stack_scenario(client, server)

            # fields=grid implies stack_leaders_only on /pictures.
            resp = client.get(
                f"{API_PREFIX}/pictures",
                params={
                    "sort": "CHARACTER_LIKENESS",
                    "reference_character_id": ref_id,
                    "character_id": x_id,
                    "fields": "grid",
                    "descending": "true",
                },
            )
            assert resp.status_code == 200, resp.text
            rows = resp.json()
            listed_ids = [row["id"] for row in rows]
            # The grid's likeness pill reads this field. ``GridPicture`` is the
            # enforced response model and drops any key it does not declare,
            # which is how the pill went missing.
            assert all(isinstance(row.get("character_likeness"), float) for row in rows)

            # Stack 1 is represented by exactly its in-scope member b (the
            # stack must not be dropped), stack 2 by its actual leader d, and
            # the unstacked picture c is listed as itself.
            assert ids["b"] in listed_ids, "stack with out-of-scope leader was dropped"
            assert ids["d"] in listed_ids, "stack with in-scope leader was over-blocked"
            assert ids["c"] in listed_ids
            assert ids["a"] not in listed_ids
            assert ids["e"] not in listed_ids
            assert sorted(listed_ids) == sorted([ids["b"], ids["c"], ids["d"]])

            # The count helper must yield exactly what the listing yields.
            count = count_pictures_by_character_likeness(
                server, x_id, stack_leaders_only=True
            )
            assert count == len(listed_ids)


def test_pictures_count_character_likeness_matches_stream():
    """/pictures/count with sort=CHARACTER_LIKENESS returns an integer (not
    null) equal to the likeness stream row count, and agrees with the normal
    (sort-less) count for the same character view."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            x_id, ref_id, ids = _seed_likeness_stack_scenario(client, server)

            params = {
                "sort": "CHARACTER_LIKENESS",
                "reference_character_id": ref_id,
                "descending": "true",
                "character_id": x_id,
                "stack_leaders_only": "true",
            }
            resp = client.get(f"{API_PREFIX}/pictures/count", params=params)
            assert resp.status_code == 200, resp.text
            likeness_count = resp.json()["count"]
            assert isinstance(likeness_count, int)

            # The likeness stream must deliver exactly that many rows.
            resp = client.get(
                f"{API_PREFIX}/pictures/stream",
                params={**params, "fields": "grid", "batch_limit": 1000},
            )
            assert resp.status_code == 200, resp.text
            stream = resp.json()
            assert stream["done"] is True
            assert len(stream["pictures"]) == likeness_count == 3
            assert all(
                isinstance(row.get("character_likeness"), float)
                for row in stream["pictures"]
            )

            # The normal (sort-less) count the frontend grid uses must agree
            # with the likeness count for the same character view.
            resp = client.get(
                f"{API_PREFIX}/pictures/count",
                params={"character_id": x_id, "stack_leaders_only": "true"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["count"] == likeness_count


def test_face_search_basic():
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            response = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert response.status_code == 200

            images = [
                ("file", ("img1.png", random_png(0), "image/png")),
                ("file", ("img2.png", random_png(1), "image/png")),
            ]
            import_status = upload_pictures_and_wait(client, images)
            assert import_status["status"] == "completed"
            picture_ids = [r["picture_id"] for r in import_status["results"]]

            # Poll until face extraction has had a chance to run (may be empty for
            # random-noise images, which is a valid outcome).
            all_faces = wait_for_faces(client, picture_ids[0], timeout_s=60)
            # Exclude sentinel records (face_index == -1), which have no embedding.
            faces = [f for f in all_faces if f.get("face_index", 0) != -1]
            if not faces:
                # No real faces detected in random noise images - nothing to assert
                return
            face_id = faces[0]["id"]

            # POST to face-search using the stored face embedding
            resp = client.post(
                f"{API_PREFIX}/pictures/face-search?source_face_id={face_id}&top_n=10"
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert isinstance(data, list)
            assert data
            # Every match names the face that produced its score, so a caller
            # assigning the results does not have to redo the comparison.
            assert all(row.get("face_id") for row in data), data


# ── Character-scoped face search ("Suggest more pictures of Alice", #636) ──


def _vector_features(vec) -> bytes:
    """Pack an explicit vector as float32 bytes, the way Face.features stores it."""
    return np.asarray(vec, dtype=np.float32).tobytes()


def _add_face_with_features(server, pic_id, char_id, features, face_index=0):
    """Insert one Face row with the given raw features and return its id."""
    holder = {}

    def _add(session):
        face = Face(
            picture_id=pic_id,
            frame_index=0,
            face_index=face_index,
            character_id=char_id,
            bbox=[0, 0, 10, 10],
            features=features,
        )
        session.add(face)
        session.commit()
        session.refresh(face)
        holder["id"] = face.id

    server.vault.db.run_task(_add)
    return holder["id"]


def _seed_character_face_search_scenario(client, server):
    """Seed a character with two reference faces plus un-assigned candidates.

    All embeddings are explicit unit-ish vectors so every similarity in the
    assertions is arithmetic rather than a property of a real face model:

    - ``alice`` reference faces point along +x (cosine 1.0 with each other).
    - ``near``  is 0.98 of the way to +x  → a strong match.
    - ``far``   points along +y           → cosine 0.0, a non-match.
    - ``two_faces`` holds both a +y face and a 0.9-to-+x face, so the endpoint
      has to name the *second* one as the winner.

    Returns:
        ``(alice_id, ids, face_ids)``.
    """
    keys = ["ref1", "ref2", "near", "far", "two_faces"]
    images = [
        ("file", (f"{key}.png", random_png(i), "image/png"))
        for i, key in enumerate(keys)
    ]
    import_status = upload_pictures_and_wait(client, images)
    assert import_status["status"] == "completed"
    ids = dict(zip(keys, [r["picture_id"] for r in import_status["results"]]))

    resp = client.post(f"{API_PREFIX}/characters", json={"name": "Alice"})
    assert resp.status_code == 200, resp.text
    alice_id = resp.json()["character"]["id"]

    along_x = _vector_features([1, 0, 0, 0, 0, 0, 0, 0])
    along_y = _vector_features([0, 1, 0, 0, 0, 0, 0, 0])

    face_ids = {}
    # Alice's own pictures: these are the reference faces AND the rows that
    # exclude_character_id must remove from the results.
    face_ids["ref1"] = _add_face_with_features(server, ids["ref1"], alice_id, along_x)
    face_ids["ref2"] = _add_face_with_features(server, ids["ref2"], alice_id, along_x)
    # Un-assigned candidates.
    face_ids["near"] = _add_face_with_features(
        server, ids["near"], None, _vector_features([0.98, 0.199, 0, 0, 0, 0, 0, 0])
    )
    face_ids["far"] = _add_face_with_features(server, ids["far"], None, along_y)
    face_ids["two_faces_wrong"] = _add_face_with_features(
        server, ids["two_faces"], None, along_y, face_index=0
    )
    face_ids["two_faces_right"] = _add_face_with_features(
        server,
        ids["two_faces"],
        None,
        _vector_features([0.9, 0.436, 0, 0, 0, 0, 0, 0]),
        face_index=1,
    )

    return alice_id, ids, face_ids


def _face_search(client, **params):
    """POST /pictures/face-search with query params; return the parsed body."""
    resp = client.post(f"{API_PREFIX}/pictures/face-search", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_face_search_by_character_ranks_and_excludes_assigned():
    """source_character_id searches with a character's reference faces, and
    exclude_character_id drops the pictures already assigned to them, which is
    what makes the result set the un-assigned candidates only (#636).

    Asserts both directions: the strong match is found and ranked above the
    non-match (no over-blocking), and the already-assigned references are gone.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            alice_id, ids, _face_ids = _seed_character_face_search_scenario(
                client, server
            )

            # Without the exclusion, Alice's own reference pictures come back
            # (they match themselves perfectly).
            data = _face_search(
                client, source_character_id=alice_id, top_n=500, threshold=0.5
            )
            by_id = {row["picture_id"]: row for row in data}
            assert ids["ref1"] in by_id, data
            assert ids["near"] in by_id, data

            # With it, only the un-assigned candidates remain.
            data = _face_search(
                client,
                source_character_id=alice_id,
                exclude_character_id=alice_id,
                top_n=500,
                threshold=0.5,
            )
            by_id = {row["picture_id"]: row for row in data}
            assert ids["ref1"] not in by_id, "already-assigned picture was not excluded"
            assert ids["ref2"] not in by_id, "already-assigned picture was not excluded"
            # In-scope candidates still arrive: over-blocking is its own bug.
            assert ids["near"] in by_id, data
            assert ids["two_faces"] in by_id, data
            # The non-match is below the threshold.
            assert ids["far"] not in by_id, data
            # Ranked by likeness: the 0.98 match beats the 0.9 one.
            assert by_id[ids["near"]]["likeness"] > by_id[ids["two_faces"]]["likeness"]
            assert [row["picture_id"] for row in data].index(ids["near"]) == 0


def test_face_search_names_the_best_matching_face():
    """The reported face_id is the face that produced the picture's score, not
    just the picture's first face - a bulk assignment writes to that row."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            alice_id, ids, face_ids = _seed_character_face_search_scenario(
                client, server
            )

            data = _face_search(
                client,
                source_character_id=alice_id,
                exclude_character_id=alice_id,
                top_n=500,
                threshold=0.5,
            )
            by_id = {row["picture_id"]: row for row in data}
            assert by_id[ids["two_faces"]]["face_id"] == face_ids["two_faces_right"], (
                "the wrong face of a two-face picture was named as the match"
            )
            assert by_id[ids["near"]]["face_id"] == face_ids["near"]


def test_face_search_reference_scores_expose_per_reference_agreement():
    """`include_reference_scores` returns the winning face's similarity to EVERY
    reference, which is the only thing that can answer "how many of this
    person's reference faces agree?".

    `likeness` alone cannot: it is the `combine` (max, for a character query),
    so a candidate that resembles exactly one reference perfectly outranks one
    that resembles all of them well. The two references here are deliberately
    orthogonal, which makes that difference arithmetic rather than a judgement
    about a face model.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            keys = ["ref_x", "ref_y", "only_x", "both"]
            images = [
                ("file", (f"{key}.png", random_png(i), "image/png"))
                for i, key in enumerate(keys)
            ]
            import_status = upload_pictures_and_wait(client, images)
            assert import_status["status"] == "completed"
            ids = dict(zip(keys, [r["picture_id"] for r in import_status["results"]]))

            resp = client.post(f"{API_PREFIX}/characters", json={"name": "Bea"})
            assert resp.status_code == 200, resp.text
            bea_id = resp.json()["character"]["id"]

            # Two references pointing 90° apart: the same person shot in two
            # conditions the model does not reconcile.
            _add_face_with_features(
                server, ids["ref_x"], bea_id, _vector_features([1, 0, 0, 0, 0, 0, 0, 0])
            )
            _add_face_with_features(
                server, ids["ref_y"], bea_id, _vector_features([0, 1, 0, 0, 0, 0, 0, 0])
            )
            # Matches one reference perfectly and the other not at all.
            _add_face_with_features(
                server,
                ids["only_x"],
                None,
                _vector_features([1, 0, 0, 0, 0, 0, 0, 0]),
            )
            # Matches both, less well than `only_x` matches its one: cos 45° to
            # each, so max() ranks it BELOW the single-reference match.
            half = float(np.sqrt(0.5))
            _add_face_with_features(
                server,
                ids["both"],
                None,
                _vector_features([half, half, 0, 0, 0, 0, 0, 0]),
            )

            # Off by default: no existing consumer pays for the extra floats.
            data = _face_search(
                client,
                source_character_id=bea_id,
                exclude_character_id=bea_id,
                top_n=500,
                threshold=0.5,
            )
            assert all(row.get("reference_likeness") is None for row in data), data

            data = _face_search(
                client,
                source_character_id=bea_id,
                exclude_character_id=bea_id,
                top_n=500,
                threshold=0.5,
                include_reference_scores=True,
            )
            by_id = {row["picture_id"]: row for row in data}
            assert ids["only_x"] in by_id, data
            assert ids["both"] in by_id, data

            for row in data:
                refs = row["reference_likeness"]
                assert len(refs) == 2, row
                # `likeness` is the combine of the row; for a character query
                # that is max, so the two must agree.
                assert row["likeness"] == pytest.approx(max(refs), abs=1e-4), row

            # The single-reference match scores HIGHER overall...
            assert by_id[ids["only_x"]]["likeness"] > by_id[ids["both"]]["likeness"]

            # ...yet only one of its references agrees at a 0.70 cut, while the
            # weaker overall match satisfies both. That inversion is exactly
            # what the agreement filter exists to express.
            def _agreeing(picture_key, cut):
                return sum(
                    1 for v in by_id[ids[picture_key]]["reference_likeness"] if v >= cut
                )

            assert _agreeing("only_x", 0.70) == 1
            assert _agreeing("both", 0.70) == 2


def test_face_search_rejects_more_than_one_source_id():
    """The three source ids are mutually exclusive; asking with two is a 400."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            resp = client.post(
                f"{API_PREFIX}/pictures/face-search",
                params={"source_character_id": 1, "source_face_id": 2},
            )
            assert resp.status_code == 400, resp.text
            assert "exactly one source" in resp.json()["detail"]


def test_face_search_by_character_still_scope_filters_for_a_share_token():
    """A resource-scoped share token searching by character gets only the
    pictures inside its grant.

    `/pictures/face-search` is in READ_SAFE_POST_PATHS, so a share token really
    does reach this handler, and source_character_id accepts any character id.
    The scope filter is what keeps that from becoming a whole-library read.
    Asserted in both directions: the out-of-scope match is gone AND the in-scope
    one still arrives, because over-blocking is its own regression.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            alice_id, ids, _face_ids = _seed_character_face_search_scenario(
                client, server
            )

            # A set holding only `near`; `two_faces` is deliberately left out.
            resp = client.post(
                f"{API_PREFIX}/picture_sets", json={"name": "Shared few"}
            )
            assert resp.status_code == 200, resp.text
            set_id = resp.json().get("id") or resp.json().get("picture_set", {}).get(
                "id"
            )
            assert set_id, resp.text
            resp = client.post(
                f"{API_PREFIX}/picture_sets/{set_id}/members/{ids['near']}"
            )
            assert resp.status_code in (200, 201), resp.text

            resp = client.post(
                f"{API_PREFIX}/users/me/token",
                json={
                    "description": "set share",
                    "scope": "READ",
                    "resource_type": "picture_set",
                    "resource_id": set_id,
                },
            )
            assert resp.status_code == 200, resp.text
            token = resp.json()["token"]

            anon = TestClient(server.api)
            resp = anon.post(
                f"{API_PREFIX}/pictures/face-search",
                params={
                    "source_character_id": alice_id,
                    "top_n": 500,
                    "threshold": 0.5,
                },
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200, resp.text
            returned = {row["picture_id"] for row in resp.json()}
            assert ids["near"] in returned, "in-scope match was over-blocked"
            assert ids["two_faces"] not in returned, "out-of-scope picture leaked"
            assert ids["ref1"] not in returned, "out-of-scope picture leaked"


def test_face_search_character_without_reference_faces_is_422():
    """A character with no face carrying an embedding cannot be searched with,
    and says so rather than returning a silently empty result."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            resp = client.post(f"{API_PREFIX}/characters", json={"name": "Empty"})
            assert resp.status_code == 200, resp.text
            empty_id = resp.json()["character"]["id"]

            resp = client.post(
                f"{API_PREFIX}/pictures/face-search",
                params={"source_character_id": empty_id},
            )
            assert resp.status_code == 422, resp.text
            assert "reference face" in resp.json()["detail"]


# ── Set-scoped likeness search ("Suggest more pictures for a set", #1489) ──
#
# One server for every set test (CLAUDE.md: reuse the environment). The
# embedding, tagging and face-model refresh sweeps are detached for the module's
# lifetime, because the embeddings, tags and faces below are hand-written and
# each sweep would overwrite or delete them; the planner itself keeps running so
# the import still works.

_SET_KEYS = ["m1", "m2", "m3", "near", "far", "bare", "odd"]


def _unit(vec) -> bytes:
    arr = np.asarray(vec, dtype=np.float32)
    return (arr / np.linalg.norm(arr)).tobytes()


def _set_embedding(server, pic_id, blob):
    def _write(session):
        picture = session.get(Picture, pic_id)
        picture.image_embedding = blob
        session.add(picture)
        session.commit()

    server.vault.db.run_task(_write)


def _add_tags(server, pic_id, tags):
    def _write(session):
        existing = set(
            session.exec(select(Tag.tag).where(Tag.picture_id == pic_id)).all()
        )
        for tag in tags:
            if tag not in existing:
                session.add(Tag(picture_id=pic_id, tag=tag))
        session.commit()

    server.vault.db.run_task(_write)


def _create_set(client, name, picture_ids):
    resp = client.post(f"{API_PREFIX}/picture_sets", json={"name": name})
    assert resp.status_code == 200, resp.text
    set_id = resp.json().get("id") or resp.json().get("picture_set", {}).get("id")
    assert set_id, resp.text
    if picture_ids:
        resp = client.post(
            f"{API_PREFIX}/picture_sets/{set_id}/members",
            json={"picture_ids": list(picture_ids)},
        )
        assert resp.status_code in (200, 201), resp.text
    return set_id


def _set_share_token(client, set_id):
    resp = client.post(
        f"{API_PREFIX}/users/me/token",
        json={
            "description": "set share",
            "scope": "READ",
            "resource_type": "picture_set",
            "resource_id": set_id,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


@pytest.fixture(scope="module")
def set_env():
    """Seed three set members around +x, two candidates and one unembedded
    picture, then the sets the tests query.

    - ``m1`` = +x, ``m2``/``m3`` = 0.9 towards +x either side, so the centroid
      is exactly +x and the members' own similarities are 1.0, 0.9, 0.9.
    - ``near`` is 0.98 towards +x; ``far`` is orthogonal to it.
    - ``bare`` has no embedding at all.
    - Tags: ``beach`` on every member, ``sunset`` on two of three (both
      signature tags), ``dog`` on one (not). Every member also carries both
      tagging sentinels, which must never count as signature tags.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            hand_written = (
                TaskType.IMAGE_EMBEDDING,
                TaskType.TAGGER,
                TaskType.FACE_MODEL_REFRESH,
            )
            for task_type in hand_written:
                server.vault._planner_work_finders.pop(task_type, None)
            server.vault._work_planner.detach_finders(hand_written)
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            images = [
                ("file", (f"{key}.png", random_png(i), "image/png"))
                for i, key in enumerate(_SET_KEYS)
            ]
            import_status = upload_pictures_and_wait(client, images)
            assert import_status["status"] == "completed"
            ids = dict(
                zip(_SET_KEYS, [r["picture_id"] for r in import_status["results"]])
            )

            _set_embedding(server, ids["m1"], _unit([1, 0, 0, 0, 0, 0, 0, 0]))
            _set_embedding(server, ids["m2"], _unit([0.9, 0.436, 0, 0, 0, 0, 0, 0]))
            _set_embedding(server, ids["m3"], _unit([0.9, -0.436, 0, 0, 0, 0, 0, 0]))
            _set_embedding(server, ids["near"], _unit([0.98, 0, 0.199, 0, 0, 0, 0, 0]))
            _set_embedding(server, ids["far"], _unit([0, 0, 0, 1, 0, 0, 0, 0]))
            # A narrower embedding, as a member embedded by an older CLIP model.
            _set_embedding(server, ids["odd"], _unit([1, 0, 0, 0]))

            sentinels = ["__tag", "__tag:wd14"]
            _add_tags(server, ids["m1"], ["beach", "sunset", "dog", *sentinels])
            _add_tags(server, ids["m2"], ["beach", "sunset", *sentinels])
            _add_tags(server, ids["m3"], ["beach", *sentinels])
            _add_tags(server, ids["near"], ["beach", "sunset"])
            _add_tags(server, ids["far"], ["beach", "dog"])

            sets = {
                "main": _create_set(
                    client, "Beach", [ids[k] for k in ("m1", "m2", "m3")]
                ),
                "other": _create_set(client, "Other", [ids["far"]]),
                "shared": _create_set(client, "Shared", [ids["m1"], ids["near"]]),
                "unembedded": _create_set(client, "Unembedded", [ids["bare"]]),
                "empty": _create_set(client, "Empty", []),
                "single": _create_set(client, "Single", [ids["m1"]]),
                "mixed": _create_set(
                    client, "Mixed", [ids[k] for k in ("m1", "m2", "m3", "odd")]
                ),
            }
            yield client, server, ids, sets


def _likeness_search(client, headers=None, **params):
    return client.post(
        f"{API_PREFIX}/pictures/likeness-search", params=params, headers=headers
    )


def test_likeness_search_by_set_ranks_and_excludes_members(set_env):
    client, _server, ids, sets = set_env

    # Without the exclusion the members come back: they match their centroid.
    resp = _likeness_search(client, source_set_id=sets["main"], top_n=500)
    assert resp.status_code == 200, resp.text
    returned = [row["picture_id"] for row in resp.json()]
    assert ids["m1"] in returned

    resp = _likeness_search(
        client, source_set_id=sets["main"], exclude_set_id=sets["main"], top_n=500
    )
    assert resp.status_code == 200, resp.text
    returned = [row["picture_id"] for row in resp.json()]
    for key in ("m1", "m2", "m3"):
        assert ids[key] not in returned, f"set member {key} was not excluded"
    assert ids["near"] in returned and ids["far"] in returned
    assert returned.index(ids["near"]) < returned.index(ids["far"])
    # The centroid is +x, so `near` scores its own x component, not a min
    # across members (which the multi-picture source path would have forced).
    near = next(r for r in resp.json() if r["picture_id"] == ids["near"])
    assert near["likeness"] == pytest.approx(0.98, abs=1e-3)


def test_likeness_search_by_set_returns_the_set_cohesion(set_env):
    client, _server, ids, sets = set_env

    resp = _likeness_search(
        client, source_set_id=sets["main"], exclude_set_id=sets["main"], top_n=500
    )
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert rows
    # Leave-one-out: each member against the centroid of the OTHER two. m1
    # sits exactly on the others' mean (1.0); m2 and m3 sit well off theirs,
    # so the median is theirs - lower than the 0.9 they score against a
    # centroid they helped build.
    members = np.stack(
        [
            np.frombuffer(_unit(v), dtype=np.float32)
            for v in (
                [1, 0, 0, 0, 0, 0, 0, 0],
                [0.9, 0.436, 0, 0, 0, 0, 0, 0],
                [0.9, -0.436, 0, 0, 0, 0, 0, 0],
            )
        ]
    )
    others = members.sum(axis=0) - members
    loo = (members * others).sum(axis=1) / np.linalg.norm(others, axis=1)
    expected = float(np.median(loo))
    assert expected < 0.85
    for row in rows:
        assert row["cohesion"] == pytest.approx(expected, abs=1e-4), row

    # A one-picture set has nothing to compare against: no cohesion, rather
    # than a 1.0 that would seat the caller's cut above every candidate.
    resp = _likeness_search(
        client, source_set_id=sets["single"], exclude_set_id=sets["single"]
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()
    assert all("cohesion" not in row for row in resp.json())

    # A plain picture-sourced search carries no set fields at all.
    resp = _likeness_search(client, source_picture_ids=ids["m1"], top_n=500)
    assert resp.status_code == 200, resp.text
    assert all("cohesion" not in row for row in resp.json())


def test_likeness_search_by_set_counts_signature_tags(set_env):
    client, _server, ids, sets = set_env

    resp = _likeness_search(
        client,
        source_set_id=sets["main"],
        exclude_set_id=sets["main"],
        include_tag_counts=True,
        top_n=500,
    )
    assert resp.status_code == 200, resp.text
    by_id = {row["picture_id"]: row for row in resp.json()}
    # beach + sunset; `dog` is on one member of three, sentinels never count.
    assert by_id[ids["near"]]["tags_total"] == 2
    assert by_id[ids["near"]]["tags_matched"] == 2
    assert by_id[ids["far"]]["tags_matched"] == 1

    # Off by default.
    resp = _likeness_search(
        client, source_set_id=sets["main"], exclude_set_id=sets["main"], top_n=500
    )
    assert all("tags_matched" not in row for row in resp.json())


def test_likeness_search_by_set_ignores_tag_sentinels(set_env):
    _client, server, ids, _sets = set_env
    member_ids = {ids["m1"], ids["m2"], ids["m3"]}

    signature = search_query_service.fetch_signature_tags(server.vault.db, member_ids)
    assert signature == ["beach", "sunset"]
    # The sentinels really are on every member, so leaving the filter out
    # would have made both of them signature tags.
    tags_per_member = [
        set(
            server.vault.db.run_task(
                lambda s, pid=pid: s.exec(
                    select(Tag.tag).where(Tag.picture_id == pid)
                ).all()
            )
        )
        for pid in member_ids
    ]
    assert all({"__tag", "__tag:wd14"} <= tags for tags in tags_per_member)


def test_likeness_search_by_set_with_no_embedded_members_is_422(set_env):
    client, _server, _ids, sets = set_env

    for key in ("unembedded", "empty"):
        resp = _likeness_search(client, source_set_id=sets[key])
        assert resp.status_code == 422, resp.text
        assert "embedding" in resp.json()["detail"]


def test_likeness_search_rejects_more_than_one_source(set_env):
    client, _server, ids, sets = set_env

    resp = _likeness_search(
        client, source_set_id=sets["main"], source_picture_ids=ids["m1"]
    )
    assert resp.status_code == 400, resp.text
    assert "source_set_id" in resp.json()["detail"]


def test_likeness_search_by_set_refuses_an_out_of_scope_set_for_a_share_token(
    set_env,
):
    """A picture_set token may name only its own set as source or exclusion.

    The positive control sits beside each negative: the same token, same
    request, its own set, gets 200 - so the 403 is the set-scope check and not
    the READ-token belt refusing the route.
    """
    client, server, _ids, sets = set_env
    token = _set_share_token(client, sets["shared"])
    headers = {"Authorization": f"Bearer {token}"}
    anon = TestClient(server.api)

    for param in ("source_set_id", "exclude_set_id"):
        base = {} if param == "source_set_id" else {"source_set_id": sets["shared"]}
        resp = _likeness_search(anon, headers, **base, **{param: sets["shared"]})
        assert resp.status_code == 200, (param, resp.text)
        resp = _likeness_search(anon, headers, **base, **{param: sets["other"]})
        assert resp.status_code == 403, (param, resp.text)
        # No existence oracle: an unknown set is refused the same way.
        resp = _likeness_search(anon, headers, **base, **{param: 999_999})
        assert resp.status_code == 403, (param, resp.text)


def test_likeness_search_by_set_still_scope_filters_results_for_a_share_token(
    set_env,
):
    client, server, ids, sets = set_env
    token = _set_share_token(client, sets["shared"])
    anon = TestClient(server.api)

    resp = _likeness_search(
        anon,
        {"Authorization": f"Bearer {token}"},
        source_set_id=sets["shared"],
        top_n=500,
    )
    assert resp.status_code == 200, resp.text
    returned = {row["picture_id"] for row in resp.json()}
    assert ids["near"] in returned, "in-scope match was over-blocked"
    assert ids["m2"] not in returned, "out-of-scope picture leaked"
    assert ids["far"] not in returned, "out-of-scope picture leaked"


def test_likeness_search_by_set_uses_only_the_members_a_project_token_sees(set_env):
    """A picture taken out of a project stays in the project's sets. For a
    project token, the centroid, cohesion and signature tags come from the
    members in the project, so ``m3`` changes nothing the link is told."""
    client, server, ids, _sets = set_env
    resp = client.post(f"{API_PREFIX}/projects", json={"name": "Shoot"})
    assert resp.status_code == 200, resp.text
    project_id = resp.json()["id"]
    set_id = _create_set(client, "Shoot picks", [ids[k] for k in ("m1", "m2", "m3")])
    resp = client.patch(
        f"{API_PREFIX}/picture_sets/{set_id}", json={"project_ids": [project_id]}
    )
    assert resp.status_code == 200, resp.text
    for key, mode in (("near", "add"), ("m3", "remove")):
        resp = client.patch(
            f"{API_PREFIX}/pictures/project",
            json={"picture_ids": [ids[key]], "project_id": project_id, "mode": mode},
        )
        assert resp.status_code == 200, resp.text
    resp = client.post(
        f"{API_PREFIX}/users/me/token",
        json={
            "description": "project share",
            "scope": "READ",
            "resource_type": "project",
            "resource_id": project_id,
        },
    )
    assert resp.status_code == 200, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['token']}"}

    def near(search_client, headers=None):
        resp = _likeness_search(
            search_client,
            headers,
            source_set_id=set_id,
            exclude_set_id=set_id,
            include_tag_counts=True,
            top_n=500,
        )
        assert resp.status_code == 200, resp.text
        row = next(r for r in resp.json() if r["picture_id"] == ids["near"])
        return row["likeness"], row["cohesion"], row["tags_total"]

    # m1 and m2: the centroid leans towards m2, the two agree at 0.9, and
    # `dog` is on half of them.
    assert near(TestClient(server.api), headers) == (
        pytest.approx(0.955, abs=1e-3),
        pytest.approx(0.9, abs=1e-3),
        3,
    )
    # All three: the centroid is +x and `dog` is on one member of three.
    assert near(client) == (
        pytest.approx(0.98, abs=1e-3),
        pytest.approx(0.78, abs=1e-2),
        2,
    )


def test_likeness_search_by_set_survives_mixed_embedding_widths(set_env):
    """A set (and a library) spanning a CLIP model change still searches: the
    odd-width member is left out of the centroid and out of the candidates."""
    client, _server, ids, sets = set_env

    resp = _likeness_search(
        client, source_set_id=sets["mixed"], exclude_set_id=sets["mixed"], top_n=500
    )
    assert resp.status_code == 200, resp.text
    returned = [row["picture_id"] for row in resp.json()]
    assert ids["near"] in returned
    assert ids["odd"] not in returned


@pytest.mark.parametrize(
    "person", ["³", "nobody", pytest.param(str(2**63), id="past-64-bits")]
)
def test_character_likeness_answers_a_person_id_that_is_no_number(set_env, person):
    """A person filter that names no one answers as an unknown id does. A
    reference that names no one is refused, as "nobody" already was. The
    filter, and a reference past 64 bits, were a 500."""
    client, _server, ids, _sets = set_env
    path = f"{API_PREFIX}/pictures/{ids['m1']}/character_likeness"
    answers = []
    for character_id in (person, "987654321"):
        r = client.get(
            path, params={"reference_character_id": 1, "character_id": character_id}
        )
        assert r.status_code == 200, r.text
        answers.append(r.json())
    assert answers[0] == answers[1]
    batch = f"{API_PREFIX}/pictures/character_likeness/batch"
    for r in (
        client.get(path, params={"reference_character_id": person}),
        client.post(
            batch, json={"reference_character_id": person, "picture_ids": [ids["m1"]]}
        ),
        client.post(
            batch,
            json={
                "reference_character_id": 1,
                "picture_ids": [ids["m1"]],
                "character_id": person,
            },
        ),
        client.post(
            f"{API_PREFIX}/pictures/score_character_likeness",
            files=[("files", ("a.png", random_png(0), "image/png"))],
            data={"reference_character_id": person},
        ),
    ):
        assert r.status_code == 422, (r.request.url, r.text)


def test_picture_faces_score_likeness_to_a_source_face(set_env):
    """``source_face_id`` answers "which face here is most like that one".

    Not comparable means null, never a score: a hand-drawn box has no
    embedding, and another model pack's embedding is in another space. A share
    token may only name a face it can reach.
    """
    client, server, ids, sets = set_env
    near_x = [0.8, 0.6, 0, 0]

    def _write(session):
        def add(key, index, vec, pack="buffalo_l"):
            face = Face(
                picture_id=ids[key],
                # Clear of the rows face extraction writes.
                face_index=40 + index,
                bbox=[index, 0, index + 10, 10],
                features=_unit(vec) if vec else None,
                model_pack=pack,
            )
            session.add(face)
            session.flush()
            return face.id

        made = {
            "source": add("m1", 0, [1, 0, 0, 0]),
            "outside": add("far", 0, [1, 0, 0, 0]),
            "alike": add("near", 0, near_x),
            "unlike": add("near", 1, [0, 1, 0, 0]),
            "drawn": add("near", 2, None),
            "other_pack": add("near", 3, near_x, "auraface"),
        }
        session.commit()
        return made

    made = server.vault.db.run_task(_write)
    url = f"{API_PREFIX}/pictures/{ids['near']}/faces"

    def scores(who, source, headers=None):
        resp = who.get(url, params={"source_face_id": source}, headers=headers)
        assert resp.status_code == 200, resp.text
        assert all("features" not in row for row in resp.json()["faces"])
        return {row["id"]: row["likeness"] for row in resp.json()["faces"]}

    try:
        got = scores(client, made["source"])
        assert got[made["alike"]] == pytest.approx(0.8, abs=1e-4)
        assert got[made["unlike"]] == pytest.approx(0.0, abs=1e-4)
        assert got[made["drawn"]] is None
        assert got[made["other_pack"]] is None

        # A source that is gone, or has no embedding, compares with nothing.
        assert set(scores(client, 987654).values()) == {None}
        assert set(scores(client, made["drawn"]).values()) == {None}

        plain = client.get(url).json()["faces"]
        assert all("likeness" not in row for row in plain)

        # "Shared" holds m1 and near, not far.
        token = _set_share_token(client, sets["shared"])
        headers = {"Authorization": f"Bearer {token}"}
        anon = TestClient(server.api)
        in_scope = scores(anon, made["source"], headers)
        assert in_scope[made["alike"]] == pytest.approx(0.8, abs=1e-4)
        refusals = [
            anon.get(url, params={"source_face_id": source}, headers=headers)
            for source in (made["outside"], 987654, 2**70)
        ]
        assert [r.status_code for r in refusals] == [403, 403, 403]
        # Word for word the same, or the refusal says which faces exist.
        assert len({r.text for r in refusals}) == 1, [r.text for r in refusals]
    finally:

        def _remove(session):
            for face_id in made.values():
                session.delete(session.get(Face, face_id))
            session.commit()

        server.vault.db.run_task(_remove)


def test_batch_character_likeness_reads_a_zero_padded_person_id(set_env):
    """Leading zeros name the same person, however many, even past the 4,300
    digits int() accepts."""
    client, _server, ids, _sets = set_env
    answers = []
    for character_id in ("1", "0" * 5000 + "1"):
        r = client.post(
            f"{API_PREFIX}/pictures/character_likeness/batch",
            json={
                "reference_character_id": 1,
                "picture_ids": [ids["m1"]],
                "character_id": character_id,
            },
        )
        assert r.status_code == 200, r.text
        answers.append(r.json())
    assert answers[0] == answers[1]


@pytest.mark.parametrize(
    "person", ["³", "nobody", pytest.param(str(2**63), id="past-64-bits")]
)
def test_face_and_likeness_search_refuse_a_person_id_that_is_no_number(set_env, person):
    """Each refuses "nobody" already. Past 64 bits each was a 500."""
    client, _server, ids, _sets = set_env
    face = f"{API_PREFIX}/pictures/face-search"
    likeness = f"{API_PREFIX}/pictures/likeness-search"
    source = {"source_picture_id": ids["m1"]}
    for path, params, status in (
        (face, {**source, "character_id": person}, 400),
        (face, {**source, "exclude_character_id": person}, 422),
        (face, {"source_character_id": person}, 422),
        (likeness, {**source, "character_id": person}, 400),
    ):
        r = client.post(path, params=params)
        assert r.status_code == status, (path, params, r.text)


def test_face_cluster_filter_lists_the_cluster_views_clusters(set_env):
    """``face_cluster=N`` narrows a person's grid to the cluster view's
    "Cluster N", in the view's order (largest first), on both the plain and
    the likeness-sorted path, and the count and the stats agree."""
    client, server, ids, sets = set_env
    resp = client.post(f"{API_PREFIX}/characters", json={"name": "Ida"})
    assert resp.status_code == 200, resp.text
    ida = resp.json()["character"]["id"]
    big = ["m1", "m2", "m3"]
    small = ["near", "far"]
    vectors = {
        "m1": [1, 0, 0, 0, 0, 0, 0, 0],
        "m2": [0.95, 0.3, 0, 0, 0, 0, 0, 0],
        "m3": [0.95, -0.3, 0, 0, 0, 0, 0, 0],
        "near": [0, 0, 0, 1, 0, 0, 0, 0],
        "far": [0, 0, 0, 0.95, 0.3, 0, 0, 0],
        "bare": [0, 0, 0, 0, 0, 0, 1, 0],  # matches no one: unclustered
    }
    face_ids = [
        _add_face_with_features(server, ids[k], ida, _unit(v))
        for k, v in vectors.items()
    ]
    try:

        def listed(**params):
            resp = client.get(
                f"{API_PREFIX}/pictures",
                params={"character_id": ida, "fields": "id", **params},
            )
            assert resp.status_code == 200, resp.text
            return sorted(row["id"] for row in resp.json())

        def view_clusters(threshold=0.45):
            resp = client.get(
                f"{API_PREFIX}/face-clusters",
                params={"character_id": ida, "threshold": threshold},
            )
            assert resp.status_code == 200, resp.text
            return [
                sorted(m["picture_id"] for m in c["members"])
                for c in resp.json()["clusters"]
            ]

        assert view_clusters() == [
            sorted(ids[k] for k in big),
            sorted(ids[k] for k in small),
        ]
        assert listed(face_cluster=1) == sorted(ids[k] for k in big)
        assert listed(face_cluster=2) == sorted(ids[k] for k in small)
        assert listed(face_cluster=3) == []
        assert ids["bare"] in listed()

        # At another strictness the numbering is that strictness's, as in the
        # view. Strict 0.95 splits the big cluster, so the default would differ.
        strict = view_clusters(0.95)
        assert strict != view_clusters()
        for n, members in enumerate(strict, start=1):
            assert listed(face_cluster=n, face_cluster_threshold=0.95) == members
        resp = client.get(
            f"{API_PREFIX}/pictures",
            params={
                "character_id": ida,
                "face_cluster": 1,
                "face_cluster_threshold": 2,
            },
        )
        assert resp.status_code == 422, resp.text

        # The stream, a text search and the likeness groups narrow too.
        resp = client.get(
            f"{API_PREFIX}/pictures/stream",
            params={"character_id": ida, "face_cluster": 2, "fields": "grid"},
        )
        assert resp.status_code == 200, resp.text
        assert sorted(p["id"] for p in resp.json()["pictures"]) == sorted(
            ids[k] for k in small
        )
        # Search, the likeness groups and the stats read it too: without a
        # person they refuse it rather than ignore it. (The fixture's
        # embeddings are not CLIP's, so a text search finds nothing to narrow.)
        for path, extra in (
            ("search", {"query": "picture"}),
            ("likeness-groups", {}),
            ("stats", {}),
        ):
            resp = client.get(
                f"{API_PREFIX}/pictures/{path}", params={"face_cluster": 1, **extra}
            )
            assert resp.status_code == 422, (path, resp.text)
        resp = client.get(
            f"{API_PREFIX}/pictures/likeness-groups",
            params={"character_id": ida, "face_cluster": 2},
        )
        assert resp.status_code == 200, resp.text
        # Rows only where likeness edges exist, which the background work
        # decides; whatever comes back is in the cluster.
        assert {row["id"] for row in resp.json()} <= {ids[k] for k in small}

        # A share token sees its own pictures but never the owner's grouping.
        # A fresh client, so no owner session rides along with the token.
        token = _set_share_token(client, sets["main"])
        shared = {"Authorization": f"Bearer {token}"}
        anon = TestClient(server.api)
        person = {"character_id": ida, "fields": "id"}
        resp = anon.get(f"{API_PREFIX}/pictures", params=person, headers=shared)
        assert resp.status_code == 200, resp.text
        assert {row["id"] for row in resp.json()} == {ids[k] for k in big}
        resp = anon.get(
            f"{API_PREFIX}/pictures",
            params={**person, "face_cluster": 1},
            headers=shared,
        )
        assert resp.status_code == 403, resp.text
        resp = anon.get(
            f"{API_PREFIX}/pictures/stats",
            params={"character_id": ida},
            headers=shared,
        )
        assert resp.status_code == 200, resp.text
        resp = anon.get(
            f"{API_PREFIX}/pictures/stats",
            params={"character_id": ida, "face_cluster": 1},
            headers=shared,
        )
        assert resp.status_code == 403, resp.text
        # Cached before the pick below, which renumbers no cluster.
        resp = client.get(
            f"{API_PREFIX}/pictures/stats",
            params={"character_id": ida, "face_cluster": 2},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["total"] == len(small)

        # Picking the small cluster as the reference leaves the numbers alone.
        resp = client.put(
            f"{API_PREFIX}/characters/{ida}/reference-cluster",
            json={"picture_ids": [ids[k] for k in small]},
        )
        assert resp.status_code == 200, resp.text
        assert view_clusters()[1] == listed(face_cluster=2)
        assert listed(face_cluster=2) == sorted(ids[k] for k in small)
        assert listed(face_cluster=1) == sorted(ids[k] for k in big)

        # The likeness sort narrows to the cluster too.
        likeness = {
            "sort": "CHARACTER_LIKENESS",
            "reference_character_id": ida,
            "face_cluster": 1,
        }
        assert listed(**likeness) == sorted(ids[k] for k in big)
        resp = client.get(
            f"{API_PREFIX}/pictures/count",
            params={"character_id": ida, "face_cluster": 1},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["count"] == len(big)
        resp = client.get(
            f"{API_PREFIX}/pictures/stats",
            params={"character_id": ida, "face_cluster": 1},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["total"] == len(big)

        # A cluster belongs to one person.
        resp = client.get(f"{API_PREFIX}/pictures", params={"face_cluster": 1})
        assert resp.status_code == 422, resp.text
    finally:

        def _drop(session):
            for face_id in face_ids:
                session.delete(session.get(Face, face_id))
            session.commit()

        server.vault.db.run_task(_drop)


def test_likeness_groups_in_the_scrapheap_group_only_the_heap():
    """``only_deleted=true`` (what the Scrapheap view sends) or ``1`` groups
    the heap's pictures; without it the groups are the live library's.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with open(server_config_path, "w") as f:
            json.dump({"port": 8000, "disable_background_workers": True}, f)
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            def seed(session):
                ids = {}
                for key, deleted in (
                    ("live", False),
                    ("live_b", False),
                    ("gone", True),
                    ("gone_b", True),
                ):
                    pic = Picture(
                        file_path=f"{key}.png", width=64, height=64, deleted=deleted
                    )
                    session.add(pic)
                    session.flush()
                    ids[key] = pic.id
                for x, y in (("live", "live_b"), ("gone", "gone_b")):
                    a, b = sorted((ids[x], ids[y]))
                    session.add(
                        PictureLikeness(
                            picture_id_a=a, picture_id_b=b, likeness=0.95, metric="test"
                        )
                    )
                session.commit()
                return ids

            ids = server.vault.db.run_task(seed)

            def grouped(**params):
                resp = client.get(
                    f"{API_PREFIX}/pictures/likeness-groups",
                    params={"threshold": 0.9, **params},
                )
                assert resp.status_code == 200, resp.text
                return sorted(row["id"] for row in resp.json())

            assert grouped(only_deleted="true") == sorted((ids["gone"], ids["gone_b"]))
            assert grouped(only_deleted="1") == sorted((ids["gone"], ids["gone_b"]))
            assert grouped() == sorted((ids["live"], ids["live_b"]))


def test_likeness_groups_read_each_pair_as_two_ids():
    """The groups need only the two picture ids of each pair above the
    threshold, so the read builds no ``PictureLikeness`` objects: one a pair
    costs about 1.5 kB and 20 microseconds, and the table can hold millions.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with open(server_config_path, "w") as f:
            json.dump({"port": 8000, "disable_background_workers": True}, f)
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            def seed(session):
                pics = [
                    Picture(file_path=f"{i}.png", width=64, height=64) for i in range(4)
                ]
                session.add_all(pics)
                session.flush()
                ids = [pic.id for pic in pics]
                for a, b, likeness in ((0, 1, 0.95), (1, 2, 0.92), (2, 3, 0.5)):
                    session.add(
                        PictureLikeness(
                            picture_id_a=ids[a],
                            picture_id_b=ids[b],
                            likeness=likeness,
                            metric="test",
                        )
                    )
                session.commit()
                return ids

            ids = server.vault.db.run_task(seed)
            loaded = []

            def on_load(target, context):
                loaded.append(target)

            event.listen(PictureLikeness, "load", on_load)
            try:
                resp = client.get(
                    f"{API_PREFIX}/pictures/likeness-groups",
                    params={"threshold": 0.9},
                )
            finally:
                event.remove(PictureLikeness, "load", on_load)

            assert resp.status_code == 200, resp.text
            assert loaded == []
            assert sorted(row["id"] for row in resp.json()) == ids[:3]


def test_likeness_group_members_follow_the_stored_smart_score():
    """Members with equal stars are ordered by the ``smart_score`` the grid
    sorts by and show it as ``smartScore``. A picture not yet scored shows
    none and sorts as 0.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with open(server_config_path, "w") as f:
            json.dump({"port": 8000, "disable_background_workers": True}, f)
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200

            def seed(session):
                # Newest first would put them in the reverse order.
                pics = [
                    Picture(
                        file_path=f"{day}.png",
                        width=64,
                        height=64,
                        created_at=datetime(2026, 1, day, tzinfo=timezone.utc),
                        smart_score=smart_score,
                    )
                    for day, smart_score in ((1, 3.0), (2, 1.0), (3, None))
                ]
                session.add_all(pics)
                session.flush()
                ids = [pic.id for pic in pics]
                for a, b in ((0, 1), (1, 2)):
                    session.add(
                        PictureLikeness(
                            picture_id_a=ids[a],
                            picture_id_b=ids[b],
                            likeness=0.95,
                            metric="test",
                        )
                    )
                session.commit()
                return ids

            ids = server.vault.db.run_task(seed)
            resp = client.get(
                f"{API_PREFIX}/pictures/likeness-groups", params={"threshold": 0.9}
            )

            assert resp.status_code == 200, resp.text
            rows = resp.json()
            assert [row["id"] for row in rows] == ids
            assert [row["smartScore"] for row in rows] == [3.0, 1.0, None]


def _on_event_loop() -> bool:
    """Whether the calling thread is running an asyncio event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def test_likeness_search_runs_off_the_event_loop(set_env, monkeypatch):
    """The handler is a plain ``def``, so FastAPI runs it on a threadpool worker.

    Its query encode (which waits its turn behind other searches' encodes), its
    database reads and its scoring would otherwise block every request the
    server is handling.
    """
    client, _server, ids, _sets = set_env
    calls = []

    def spy_encode(server, pil_image):
        calls.append(("encode", _on_event_loop()))
        # The +x unit vector the set members are seeded around.
        return np.array([1, 0, 0, 0, 0, 0, 0, 0], dtype=np.float32)

    real_fetch = search_query_service.fetch_candidate_clip_embeddings

    def spy_fetch(*args, **kwargs):
        calls.append(("fetch", _on_event_loop()))
        return real_fetch(*args, **kwargs)

    monkeypatch.setattr(_likeness_search_module, "_encode_query_image", spy_encode)
    monkeypatch.setattr(
        search_query_service, "fetch_candidate_clip_embeddings", spy_fetch
    )
    resp = client.post(
        f"{API_PREFIX}/pictures/likeness-search",
        params={"top_n": 500},
        files=[("files", ("query.png", random_png(0), "image/png"))],
    )

    assert resp.status_code == 200, resp.text
    assert [name for name, _ in calls] == ["encode", "fetch"], calls
    assert calls == [("encode", False), ("fetch", False)], "work ran on the event loop"
    # The spy's vector is what the ranking used: m1 is exactly +x.
    rows = resp.json()
    assert rows[0]["picture_id"] == ids["m1"], rows[:3]
    assert rows[0]["likeness"] == pytest.approx(1.0, abs=1e-3), rows[0]


# ---------------------------------------------------------------------------
# Upload caps on the READ-reachable similarity routes (DC-1)
# ---------------------------------------------------------------------------

_CAPPED_SEARCH_PATHS = (
    "/pictures/face-search",
    "/pictures/likeness-search",
    "/characters/likeness-search",
)


@pytest.mark.parametrize("path", _CAPPED_SEARCH_PATHS)
def test_search_upload_count_is_capped(set_env, path):
    """More files than the cap is refused before any file is read, and a single
    file under the cap still gets past the cap (over-blocking is a regression)."""
    client, _server, _ids, _sets = set_env
    too_many = [
        ("files", (f"q{i}.png", b"x", "image/png"))
        for i in range(SEARCH_UPLOAD_MAX_FILES + 1)
    ]
    resp = client.post(f"{API_PREFIX}{path}", files=too_many)
    assert resp.status_code == 413, resp.text

    resp = client.post(
        f"{API_PREFIX}{path}", files=[("files", ("q.png", b"x", "image/png"))]
    )
    assert resp.status_code != 413, resp.text


@pytest.mark.parametrize("path", _CAPPED_SEARCH_PATHS)
def test_search_upload_bytes_are_capped(set_env, path):
    """One byte past the per-file cap is refused; a file of exactly the cap is
    read and then fails on decoding (a 400), not on size."""
    client, _server, _ids, _sets = set_env
    over = b"x" * (SEARCH_UPLOAD_MAX_BYTES + 1)
    resp = client.post(
        f"{API_PREFIX}{path}", files=[("files", ("big.png", over, "image/png"))]
    )
    assert resp.status_code == 413, resp.text

    at_cap = b"x" * SEARCH_UPLOAD_MAX_BYTES
    resp = client.post(
        f"{API_PREFIX}{path}", files=[("files", ("cap.png", at_cap, "image/png"))]
    )
    assert resp.status_code != 413, resp.text


def _png(width: int, height: int) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), (120, 80, 40)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.parametrize("path", _CAPPED_SEARCH_PATHS)
def test_search_image_pixel_cap_is_checked_before_decode(set_env, path, monkeypatch):
    """N3. An image over the per-image pixel cap is refused on its header size,
    so a small file that inflates to a huge bitmap is never decoded. Tested with a
    lowered cap so the image stays small."""
    client, _server, _ids, _sets = set_env
    monkeypatch.setattr(search_helpers, "SEARCH_UPLOAD_MAX_PIXELS", 10_000)
    resp = client.post(
        f"{API_PREFIX}{path}",
        files=[("files", ("wide.png", _png(200, 200), "image/png"))],
    )
    assert resp.status_code == 413, resp.text
    assert "too large in pixels" in resp.json()["detail"]


@pytest.mark.parametrize("path", _CAPPED_SEARCH_PATHS)
def test_search_pixel_budget_is_per_request(set_env, path, monkeypatch):
    """N3. Images within the per-image cap are still refused once their running
    total exceeds the per-request budget; two that fit the budget still pass."""
    client, _server, _ids, _sets = set_env
    monkeypatch.setattr(search_helpers, "SEARCH_UPLOAD_MAX_TOTAL_PIXELS", 50_000)
    small = _png(150, 150)  # 22,500 px each
    resp = client.post(
        f"{API_PREFIX}{path}",
        files=[
            ("files", ("a.png", small, "image/png")),
            ("files", ("b.png", small, "image/png")),
        ],
    )
    assert resp.status_code != 413, resp.text
    resp = client.post(
        f"{API_PREFIX}{path}",
        files=[("files", (f"{i}.png", small, "image/png")) for i in range(3)],
    )
    assert resp.status_code == 413, resp.text


def _run_upload_middleware(path: str, headers: list, method: str = "POST"):
    """Drive the Content-Length gate on a fake ASGI scope; return (reached_app, sent)."""
    reached = []
    sent = []

    async def app(scope, receive, send):
        reached.append(True)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": method, "path": path, "headers": headers}
    asyncio.run(SearchUploadLengthMiddleware(app)(scope, receive, send))
    return bool(reached), sent


def _status(sent):
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


@pytest.mark.parametrize("path", _CAPPED_SEARCH_PATHS)
def test_search_upload_refuses_missing_or_oversize_content_length(path):
    """N3. A search upload must declare a length, and the declared length must fit
    the count and per-file caps, before the multipart body is parsed. Refused
    requests never reach the app."""
    full = f"/api/v1{path}"
    reached, sent = _run_upload_middleware(full, [])
    assert not reached and _status(sent) == 411
    limit = SEARCH_UPLOAD_MAX_FILES * SEARCH_UPLOAD_MAX_BYTES
    reached, sent = _run_upload_middleware(
        full, [(b"content-length", str(limit + 10_000_000).encode())]
    )
    assert not reached and _status(sent) == 413
    reached, sent = _run_upload_middleware(full, [(b"content-length", b"abc")])
    assert not reached and _status(sent) == 400
    reached, sent = _run_upload_middleware(
        full, [(b"content-length", str(limit // 2).encode())]
    )
    assert reached and not sent


@pytest.mark.parametrize("path", _CAPPED_SEARCH_PATHS)
def test_search_upload_refuses_a_transfer_encoding(path):
    """A chunked body is framed by its chunks, not by a Content-Length sent
    beside it, so that length bounds nothing. httptools refuses the pair, but
    h11 hands both headers to the app."""
    full = f"/api/v1{path}"
    length = (b"content-length", b"10")
    reached, sent = _run_upload_middleware(
        full, [length, (b"transfer-encoding", b"chunked")]
    )
    assert not reached and _status(sent) == 411
    reached, sent = _run_upload_middleware(full, [length])
    assert reached and not sent


def test_search_upload_length_gate_leaves_other_routes_alone():
    """N3. Imports and every other route stream large bodies on purpose, so the
    length gate must not touch them, even without a declared length."""
    reached, sent = _run_upload_middleware("/api/v1/pictures/import", [])
    assert reached and not sent


def test_search_upload_gate_ignores_a_trailing_slash():
    """Hardening. A trailing slash must not step round the length gate if routing
    stops redirecting it."""
    reached, sent = _run_upload_middleware("/api/v1/pictures/face-search/", [])
    assert not reached and _status(sent) == 411


# ── Faces of two InsightFace packs (#763) ──

_E1 = [1, 0, 0, 0, 0, 0, 0, 0]
_E2 = [0, 1, 0, 0, 0, 0, 0, 0]
_E3 = [0, 0, 1, 0, 0, 0, 0, 0]
_E4 = [0, 0, 0, 1, 0, 0, 0, 0]
_STALE_PACK = "auraface"


@pytest.fixture(scope="module")
def pack_env():
    """A person whose faces span a pack switch, and three faces nobody named.

    The person has ``ref_active`` (the active pack, e1) and ``ref_stale``
    (another pack, e2). ``same`` is e1 in the active pack, the control;
    ``cross`` is e1 in the other pack; ``via_stale`` is e2 in the active pack,
    which only the person's stale face resembles. The face refresh is detached
    so the stale faces stay as seeded.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            refresh = (TaskType.FACE_MODEL_REFRESH,)
            server.vault._planner_work_finders.pop(refresh[0], None)
            server.vault._work_planner.detach_finders(refresh)
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200
            active = model_pack_of(server.vault)
            assert active and active != _STALE_PACK
            seeds = {
                "ref_active": (True, _E1, active),
                "ref_stale": (True, _E2, _STALE_PACK),
                "same": (False, _E1, active),
                "cross": (False, _E1, _STALE_PACK),
                "via_stale": (False, _E2, active),
            }
            import_status = upload_pictures_and_wait(
                client,
                [
                    ("file", (f"{key}.png", random_png(i), "image/png"))
                    for i, key in enumerate(seeds)
                ],
            )
            assert import_status["status"] == "completed"
            ids = dict(zip(seeds, [r["picture_id"] for r in import_status["results"]]))
            resp = client.post(f"{API_PREFIX}/characters", json={"name": "Two packs"})
            assert resp.status_code == 200, resp.text
            person = resp.json()["character"]["id"]

            def _seed(session):
                for key, (named, vec, pack) in seeds.items():
                    session.add(
                        Face(
                            picture_id=ids[key],
                            frame_index=0,
                            face_index=0,
                            character_id=person if named else None,
                            bbox=[0, 0, 10, 10],
                            features=_unit(vec),
                            model_pack=pack,
                        )
                    )
                session.commit()

            server.vault.db.run_task(_seed)
            yield client, server, ids, person


def test_photo_likeness_compares_only_faces_of_the_active_pack(pack_env, monkeypatch):
    """An uploaded photo's face is embedded by the active pack, so the person's
    stale-pack e2 face must not make an e2 photo look like them, on the person
    search or the gate score. An e1 photo, which their active face matches, is
    the control."""
    client, server, _ids, person = pack_env
    files = [("files", ("q.png", random_png(9), "image/png"))]

    def likeness(vec):
        face = SimpleNamespace(
            bbox=[0, 0, 10, 10], embedding=np.asarray(vec, dtype=np.float32)
        )
        monkeypatch.setattr(
            server.vault._task_runner,
            "submit_and_wait",
            lambda task, _timeout: [[face] for _ in task._bgr_images],
        )
        r = client.post(f"{API_PREFIX}/characters/likeness-search", files=files)
        assert r.status_code == 200, r.text
        found = {row["character_id"]: row["likeness"] for row in r.json()}
        r = client.post(
            f"{API_PREFIX}/pictures/score_character_likeness",
            files=files,
            data={"reference_character_id": person},
        )
        assert r.status_code == 200, r.text
        (frame,) = r.json()["results"]
        return round(found.get(person, 0.0), 1), round(frame["character_likeness"], 1)

    assert (likeness(_E1), likeness(_E2)) == ((1.0, 1.0), (0.0, 0.0))


def test_gate_score_reads_uploads_upright_and_within_the_pixel_cap(
    pack_env, monkeypatch
):
    """The gate's uploads are turned by their EXIF orientation before faces are
    looked for, as the other upload searches are, and an image over the
    per-image pixel cap is refused before it is decoded."""
    client, server, _ids, person = pack_env
    shapes = []

    def detect(task, _timeout):
        shapes.extend(img.shape for img in task._bgr_images)
        return [[] for _ in task._bgr_images]

    monkeypatch.setattr(server.vault._task_runner, "submit_and_wait", detect)
    r = client.post(
        f"{API_PREFIX}/pictures/score_character_likeness",
        files=[("files", ("side.jpg", _photo_stored_on_its_side(), "image/jpeg"))],
        data={"reference_character_id": person},
    )
    assert r.status_code == 200, r.text
    assert shapes == [(512, 384, 3)]

    monkeypatch.setattr(search_helpers, "SEARCH_UPLOAD_MAX_PIXELS", 10_000)
    r = client.post(
        f"{API_PREFIX}/pictures/score_character_likeness",
        files=[("files", ("wide.png", _png(200, 200), "image/png"))],
        data={"reference_character_id": person},
    )
    assert r.status_code == 413, r.text
    assert "too large in pixels" in r.json()["detail"]


def test_stored_likeness_scores_no_face_across_packs(pack_env):
    """Stored faces compare within one pack: the person's references are their
    active-pack faces, and a candidate face of another pack scores as a face
    with no embedding does. The grid sort, the set sort, the single route and
    the batch agree, the batch id for id with the single route."""
    client, _server, ids, person = pack_env
    keys = ("same", "cross", "via_stale")
    reference = {"reference_character_id": person}
    r = client.get(
        f"{API_PREFIX}/pictures/stream",
        params={
            **reference,
            "sort": "CHARACTER_LIKENESS",
            "descending": "true",
            "fields": "grid",
            "batch_limit": 1000,
        },
    )
    assert r.status_code == 200, r.text
    grid = {row["id"]: row["character_likeness"] for row in r.json()["pictures"]}
    set_id = _create_set(client, "Two packs", [ids[key] for key in keys])
    r = client.get(
        f"{API_PREFIX}/picture_sets/{set_id}",
        params={**reference, "sort": "CHARACTER_LIKENESS"},
    )
    assert r.status_code == 200, r.text
    in_set = {row["id"]: row["character_likeness"] for row in r.json()["pictures"]}
    r = client.post(
        f"{API_PREFIX}/pictures/character_likeness/batch",
        json={**reference, "picture_ids": [ids[key] for key in keys]},
    )
    assert r.status_code == 200, r.text
    batch = {row["picture_id"]: row for row in r.json()["results"]}

    def answers(key):
        r = client.get(
            f"{API_PREFIX}/pictures/{ids[key]}/character_likeness", params=reference
        )
        assert r.status_code == 200, r.text
        single, many = r.json(), batch[ids[key]]
        return [round(grid[ids[key]], 1), round(in_set[ids[key]], 1)] + [
            (round(row["character_likeness"], 1), row["eligible"])
            for row in (single, many)
        ]

    assert {key: answers(key) for key in keys} == {
        "same": [1.0, 1.0, (1.0, True), (1.0, True)],
        "cross": [0.0, 0.0, (0.0, False), (0.0, False)],
        "via_stale": [0.0, 0.0, (0.0, True), (0.0, True)],
    }


def test_stale_faces_take_no_reference_slot(pack_env, monkeypatch):
    """A person with more stale-pack faces than the reference limit is still
    compared through their one active-pack face: the stale faces, rated five
    stars and more central to the reference cluster, take no reference slot.
    The grid, the set sort, the single route, the batch, the photo score and
    face search all find the active face's picture, and so does the single
    route once the person has a reference cluster."""
    client, server, _ids, _person = pack_env
    import_status = upload_pictures_and_wait(
        client,
        [("file", (f"c{i}.png", random_png(20 + i), "image/png")) for i in range(12)],
    )
    assert import_status["status"] == "completed"
    *stale, fresh = [r["picture_id"] for r in import_status["results"]]
    resp = client.post(f"{API_PREFIX}/characters", json={"name": "Crowded"})
    assert resp.status_code == 200, resp.text
    person = resp.json()["character"]["id"]
    active = model_pack_of(server.vault)

    def _seed(session):
        for picture_id in stale:
            session.get(Picture, picture_id).score = 5
        for picture_id, vec, pack in [(p, _E3, _STALE_PACK) for p in stale] + [
            (fresh, _E4, active)
        ]:
            session.add(
                Face(
                    picture_id=picture_id,
                    frame_index=0,
                    face_index=0,
                    character_id=person,
                    bbox=[0, 0, 10, 10],
                    features=_unit(vec),
                    model_pack=pack,
                )
            )
        session.commit()

    server.vault.db.run_task(_seed)
    reference = {"reference_character_id": person}

    def score(row):
        value = row.get("character_likeness")
        return None if value is None else round(value, 1)

    def single():
        r = client.get(
            f"{API_PREFIX}/pictures/{fresh}/character_likeness", params=reference
        )
        assert r.status_code == 200, r.text
        return score(r.json()), r.json()["eligible"]

    answers = {}
    r = client.get(
        f"{API_PREFIX}/pictures/stream",
        params={
            **reference,
            "sort": "CHARACTER_LIKENESS",
            "descending": "true",
            "fields": "grid",
            "batch_limit": 1000,
        },
    )
    assert r.status_code == 200, r.text
    answers["grid"] = {row["id"]: score(row) for row in r.json()["pictures"]}.get(fresh)
    set_id = _create_set(client, "Crowded", stale + [fresh])
    r = client.get(
        f"{API_PREFIX}/picture_sets/{set_id}",
        params={**reference, "sort": "CHARACTER_LIKENESS"},
    )
    assert r.status_code == 200, r.text
    answers["set"] = {row["id"]: score(row) for row in r.json()["pictures"]}.get(fresh)
    answers["single"] = single()
    r = client.post(
        f"{API_PREFIX}/pictures/character_likeness/batch",
        json={**reference, "picture_ids": [fresh]},
    )
    assert r.status_code == 200, r.text
    (row,) = r.json()["results"]
    answers["batch"] = score(row), row["eligible"]
    face = SimpleNamespace(
        bbox=[0, 0, 10, 10], embedding=np.asarray(_E4, dtype=np.float32)
    )
    monkeypatch.setattr(
        server.vault._task_runner,
        "submit_and_wait",
        lambda task, _timeout: [[face] for _ in task._bgr_images],
    )
    r = client.post(
        f"{API_PREFIX}/pictures/score_character_likeness",
        files=[("files", ("q.png", random_png(9), "image/png"))],
        data=reference,
    )
    assert r.status_code == 200, r.text
    (frame,) = r.json()["results"]
    answers["photo"] = score(frame), frame["eligible"]
    r = client.post(
        f"{API_PREFIX}/pictures/face-search",
        params={"source_character_id": person, "top_n": 500, "threshold": 0.5},
    )
    answers["face search"] = (
        r.status_code,
        [row["picture_id"] for row in r.json()] if r.status_code == 200 else None,
    )
    r = client.put(
        f"{API_PREFIX}/characters/{person}/reference-cluster",
        json={"picture_ids": stale + [fresh]},
    )
    assert r.status_code == 200, r.text
    answers["cluster"] = single()

    assert answers == {
        "grid": 1.0,
        "set": 1.0,
        "single": (1.0, True),
        "batch": (1.0, True),
        "photo": (1.0, True),
        "face search": (200, [fresh]),
        "cluster": (1.0, True),
    }


def test_a_stale_reference_cluster_gives_no_reference(pack_env):
    """While every face on a person's reference cluster is still of another
    pack, the person has no reference: their faces outside the cluster, which
    may be another identity, do not stand in for it."""
    client, _server, ids, person = pack_env
    cluster = f"{API_PREFIX}/characters/{person}/reference-cluster"
    r = client.put(cluster, json={"picture_ids": [ids["ref_stale"]]})
    assert r.status_code == 200, r.text
    try:
        r = client.get(
            f"{API_PREFIX}/pictures/{ids['same']}/character_likeness",
            params={"reference_character_id": person},
        )
        assert r.status_code == 200, r.text
        assert (r.json()["character_likeness"], r.json()["eligible"]) == (0.0, False)
    finally:
        # pack_env is shared by the module: the later tests expect no cluster.
        assert client.put(cluster, json={"picture_ids": []}).status_code == 200


def test_set_sort_keeps_pictures_whose_faces_are_of_another_pack(pack_env):
    """A set whose faces are all of another pack than the person's references
    still lists its pictures, at 0.0, as the grid sort scores them."""
    client, _server, ids, person = pack_env
    set_id = _create_set(client, "Stale only", [ids["cross"]])
    r = client.get(
        f"{API_PREFIX}/picture_sets/{set_id}",
        params={"reference_character_id": person, "sort": "CHARACTER_LIKENESS"},
    )
    assert r.status_code == 200, r.text
    listed = {row["id"]: row.get("character_likeness") for row in r.json()["pictures"]}
    assert listed == {ids["cross"]: 0.0}


_E5 = [0, 0, 0, 0, 1, 0, 0, 0]


@pytest.fixture(scope="module")
def legacy_person(pack_env):
    """A person whose one face (e5) records no pack, and two e5 faces nobody
    named: ``legacy``, which records no pack either, and ``active``, of the
    active pack."""
    client, server, _ids, _person = pack_env
    seeds = {
        "ref": (True, None),
        "legacy": (False, None),
        "active": (False, model_pack_of(server.vault)),
    }
    import_status = upload_pictures_and_wait(
        client,
        [
            ("file", (f"legacy-{key}.png", random_png(40 + i), "image/png"))
            for i, key in enumerate(seeds)
        ],
    )
    assert import_status["status"] == "completed"
    ids = dict(zip(seeds, [r["picture_id"] for r in import_status["results"]]))
    resp = client.post(f"{API_PREFIX}/characters", json={"name": "No pack"})
    assert resp.status_code == 200, resp.text
    person = resp.json()["character"]["id"]

    def _seed(session):
        for key, (named, pack) in seeds.items():
            session.add(
                Face(
                    picture_id=ids[key],
                    frame_index=0,
                    face_index=0,
                    character_id=person if named else None,
                    bbox=[0, 0, 10, 10],
                    features=_unit(_E5),
                    model_pack=pack,
                )
            )
        session.commit()

    server.vault.db.run_task(_seed)
    return ids, person


def test_references_with_no_pack_score_faces_of_the_active_pack(
    pack_env, legacy_person
):
    """A person whose faces record no pack is compared with faces of the
    active pack, as an uploaded photo is: the active e5 face scores as the
    legacy e5 face does on the grid sort, the set sort, the single route and
    the batch."""
    client = pack_env[0]
    ids, person = legacy_person
    keys = ("legacy", "active")
    reference = {"reference_character_id": person}
    r = client.get(
        f"{API_PREFIX}/pictures/stream",
        params={
            **reference,
            "sort": "CHARACTER_LIKENESS",
            "descending": "true",
            "fields": "grid",
            "batch_limit": 1000,
        },
    )
    assert r.status_code == 200, r.text
    grid = {row["id"]: row["character_likeness"] for row in r.json()["pictures"]}
    set_id = _create_set(client, "No pack", [ids[key] for key in keys])
    r = client.get(
        f"{API_PREFIX}/picture_sets/{set_id}",
        params={**reference, "sort": "CHARACTER_LIKENESS"},
    )
    assert r.status_code == 200, r.text
    in_set = {row["id"]: row["character_likeness"] for row in r.json()["pictures"]}
    r = client.post(
        f"{API_PREFIX}/pictures/character_likeness/batch",
        json={**reference, "picture_ids": [ids[key] for key in keys]},
    )
    assert r.status_code == 200, r.text
    batch = {row["picture_id"]: row for row in r.json()["results"]}

    def answers(key):
        r = client.get(
            f"{API_PREFIX}/pictures/{ids[key]}/character_likeness", params=reference
        )
        assert r.status_code == 200, r.text
        single, many = r.json(), batch[ids[key]]
        return [round(grid[ids[key]], 1), round(in_set[ids[key]], 1)] + [
            (round(row["character_likeness"], 1), row["eligible"])
            for row in (single, many)
        ]

    assert {key: answers(key) for key in keys} == {
        "legacy": [1.0, 1.0, (1.0, True), (1.0, True)],
        "active": [1.0, 1.0, (1.0, True), (1.0, True)],
    }


def test_person_search_finds_a_person_whose_faces_record_no_pack(
    pack_env, legacy_person, monkeypatch
):
    """The person search keeps a person whose faces all record no pack while
    another person has faces of the active pack, as it does when the search is
    scoped to that person alone."""
    client, server, _ids, _person = pack_env
    _legacy_ids, person = legacy_person
    face = SimpleNamespace(
        bbox=[0, 0, 10, 10], embedding=np.asarray(_E5, dtype=np.float32)
    )
    monkeypatch.setattr(
        server.vault._task_runner,
        "submit_and_wait",
        lambda task, _timeout: [[face] for _ in task._bgr_images],
    )
    r = client.post(
        f"{API_PREFIX}/characters/likeness-search",
        files=[("files", ("q.png", random_png(9), "image/png"))],
    )
    assert r.status_code == 200, r.text
    found = {row["character_id"]: round(row["likeness"], 1) for row in r.json()}
    assert found.get(person) == 1.0


def test_faces_with_no_pack_do_not_stand_in_for_faces_of_another_pack(
    pack_env, legacy_person
):
    """A person with one face of another pack and one that records no pack has
    no reference for the active pack, with and without a reference cluster:
    only a person whose faces all record no pack is read as one pack."""
    client, server, _ids, _person = pack_env
    ids, _legacy = legacy_person
    import_status = upload_pictures_and_wait(
        client,
        [
            ("file", (f"mixed-{i}.png", random_png(60 + i), "image/png"))
            for i in range(2)
        ],
    )
    assert import_status["status"] == "completed"
    mixed = [r["picture_id"] for r in import_status["results"]]
    resp = client.post(f"{API_PREFIX}/characters", json={"name": "Mixed packs"})
    assert resp.status_code == 200, resp.text
    person = resp.json()["character"]["id"]

    def _seed(session):
        for picture_id, pack in zip(mixed, (_STALE_PACK, None)):
            session.add(
                Face(
                    picture_id=picture_id,
                    frame_index=0,
                    face_index=0,
                    character_id=person,
                    bbox=[0, 0, 10, 10],
                    features=_unit(_E5),
                    model_pack=pack,
                )
            )
        session.commit()

    server.vault.db.run_task(_seed)

    def answers():
        r = client.get(
            f"{API_PREFIX}/pictures/{ids['active']}/character_likeness",
            params={"reference_character_id": person},
        )
        assert r.status_code == 200, r.text
        search = client.post(
            f"{API_PREFIX}/pictures/face-search",
            params={"source_character_id": person, "top_n": 500, "threshold": 0.5},
        )
        found = search.json() if search.status_code == 200 else []
        return r.json()["character_likeness"], r.json()["eligible"], found

    without_cluster = answers()
    r = client.put(
        f"{API_PREFIX}/characters/{person}/reference-cluster",
        json={"picture_ids": mixed},
    )
    assert r.status_code == 200, r.text
    assert (without_cluster, answers()) == ((0.0, False, []), (0.0, False, []))


def test_grid_ranking_cache_keeps_reference_packs_apart(pack_env, legacy_person):
    """Two people whose reference faces have equal embeddings, one recording
    no pack and one the active pack, rank the grid differently: the ``legacy``
    face scores against the first and 0.0 against the second. The ranking
    cached for one does not answer for the other."""
    client, server, _ids, _person = pack_env
    ids, legacy = legacy_person
    resp = client.post(f"{API_PREFIX}/characters", json={"name": "Active e5"})
    assert resp.status_code == 200, resp.text
    active = resp.json()["character"]["id"]

    def _name_active_face(session, character_id):
        face = session.exec(
            select(Face).where(
                Face.picture_id == ids["active"], Face.features.is_not(None)
            )
        ).one()
        face.character_id = character_id
        session.commit()

    def legacy_score(person):
        r = client.get(
            f"{API_PREFIX}/pictures/stream",
            params={
                "reference_character_id": person,
                "sort": "CHARACTER_LIKENESS",
                "descending": "true",
                "fields": "grid",
                "batch_limit": 1000,
            },
        )
        assert r.status_code == 200, r.text
        grid = {row["id"]: row["character_likeness"] for row in r.json()["pictures"]}
        return round(grid[ids["legacy"]], 1)

    cache = server.vault.likeness_rankings
    server.vault.db.run_task(_name_active_face, active)
    try:
        cache.clear()
        first, warm = legacy_score(legacy), legacy_score(active)
        cache.clear()
        cold = legacy_score(active)
        assert (first, warm, cold) == (1.0, 0.0, 0.0)
    finally:
        # legacy_person is shared by the module: its ``active`` face is
        # unnamed. The write sends no event, so the cache is cleared by hand.
        server.vault.db.run_task(_name_active_face, None)
        cache.clear()


def test_source_face_likeness_assigns_within_one_pack(tmp_path):
    """A generated picture's face takes a person only from a source face of its
    own pack: Alice's stale-pack e1 face names no active-pack e1 face. Bob's
    same-pack face is the control. Carol's one face records no pack, so it is
    compared with the generated picture's faces and names its e3 match."""
    with Vault(image_root=str(tmp_path)) as vault:

        def seed(session):
            alice, bob = Character(name="Alice"), Character(name="Bob")
            carol = Character(name="Carol")
            source = Picture(file_path="source.png", format="png")
            target = Picture(file_path="target.png", format="png")
            session.add_all([alice, bob, carol, source, target])
            session.flush()
            target.source_picture_id = source.id
            for index, (picture, character, vec, pack) in enumerate(
                [
                    (source, alice, _E1, _STALE_PACK),
                    (source, bob, _E2, "buffalo_l"),
                    (target, None, _E1, "buffalo_l"),
                    (target, None, _E2, "buffalo_l"),
                    (source, carol, _E3, None),
                    (target, None, _E3, "buffalo_l"),
                ]
            ):
                session.add(
                    Face(
                        picture_id=picture.id,
                        face_index=index,
                        character_id=character.id if character else None,
                        features=_unit(vec),
                        model_pack=pack,
                    )
                )
            session.commit()
            return target.id, bob.id, carol.id

        target, bob, carol = vault.db.run_task(seed)
        SourceFaceLikenessTask(vault.db, [target]).run()
        named = vault.db.run_immediate_read_task(
            lambda session: session.exec(
                select(Face.face_index, Face.character_id).where(
                    Face.picture_id == target
                )
            ).all()
        )
        assert sorted(named) == [(2, None), (3, bob), (5, carol)]
