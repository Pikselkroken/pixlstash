import os
import tempfile
from datetime import datetime, timedelta, timezone

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image
from io import BytesIO
from sqlalchemy import update
from sqlmodel import select

from pixlstash.db_models import Tag
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.scoring import fetch_smart_score_data, resolve_penalised_tag_weights
from pixlstash.server import Server
from pixlstash.tasks import smart_score_task
from pixlstash.tasks.smart_score_task import SmartScoreTask
from pixlstash.utils.service.smart_score_invalidation import (
    anchor_set_signature,
    invalidate_on_anchor_change,
)
from tests.utils import quiesce_background_work, upload_pictures_and_wait


def _png_bytes(seed: int) -> bytes:
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 256, (128, 128, 3), dtype=np.uint8)
    img = Image.fromarray(arr)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_batch_apply_scores_updates_only_unscored_pictures():
    """Batch endpoint should skip already-scored pictures when only_unscored is true."""

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)

            login_resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert login_resp.status_code == 200

            first_import = upload_pictures_and_wait(
                client,
                [("file", ("batch-score-a.png", _png_bytes(1), "image/png"))],
            )
            second_import = upload_pictures_and_wait(
                client,
                [("file", ("batch-score-b.png", _png_bytes(2), "image/png"))],
            )

            pic_a = first_import["results"][0]["picture_id"]
            pic_b = second_import["results"][0]["picture_id"]

            set_existing_resp = client.patch(f"/pictures/{pic_a}", json={"score": 2})
            assert set_existing_resp.status_code == 200

            apply_resp = client.post(
                "/pictures/apply-scores",
                json={
                    "scores": {
                        str(pic_a): 5,
                        str(pic_b): 3,
                        "999999999": 4,
                    },
                    "only_unscored": True,
                },
            )
            assert apply_resp.status_code == 200
            payload = apply_resp.json()
            assert payload["status"] == "success"
            assert payload["updated_ids"] == [pic_b]
            assert payload["updated_count"] == 1
            assert payload["skipped_ids"] == [pic_a]
            assert payload["skipped_count"] == 1
            assert payload["missing_ids"] == [999999999]
            assert payload["missing_count"] == 1
            assert payload["reset_triggered"] is False

            meta_a = client.get(f"/pictures/{pic_a}/metadata")
            meta_b = client.get(f"/pictures/{pic_b}/metadata")
            assert meta_a.status_code == 200
            assert meta_b.status_code == 200
            assert meta_a.json().get("score") == 2
            assert meta_b.json().get("score") == 3


def test_batch_apply_scores_resets_smart_scores_for_anchor_transitions():
    """A batch crossing anchor boundaries should trigger one smart-score reset pass."""

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)

            login_resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert login_resp.status_code == 200

            first_import = upload_pictures_and_wait(
                client,
                [("file", ("batch-anchor-a.png", _png_bytes(3), "image/png"))],
            )
            second_import = upload_pictures_and_wait(
                client,
                [("file", ("batch-anchor-b.png", _png_bytes(4), "image/png"))],
            )

            pic_a = first_import["results"][0]["picture_id"]
            pic_b = second_import["results"][0]["picture_id"]

            def seed_smart_scores(session, ids: list[int]) -> None:
                for pid in ids:
                    pic = session.get(Picture, pid)
                    assert pic is not None
                    pic.smart_score = 4.0
                    # Only an embedded picture can be an anchor (#2875).
                    pic.image_embedding = np.ones(4, dtype=np.float32).tobytes()
                    session.add(pic)
                session.commit()

            server.vault.db.run_task(seed_smart_scores, [pic_a, pic_b])

            apply_resp = client.post(
                "/pictures/apply-scores",
                json={
                    "scores": {
                        str(pic_a): 5,
                        str(pic_b): 4,
                    },
                    "only_unscored": True,
                },
            )
            assert apply_resp.status_code == 200
            payload = apply_resp.json()
            assert payload["updated_count"] == 2
            assert payload["reset_triggered"] is True

            def fetch_score_snapshot(
                session, ids: list[int]
            ) -> dict[int, tuple[int | None, float | None]]:
                rows = session.exec(select(Picture).where(Picture.id.in_(ids))).all()
                return {
                    int(row.id): (row.score, row.smart_score)
                    for row in rows
                    if row.id is not None
                }

            snapshot = server.vault.db.run_task(fetch_score_snapshot, [pic_a, pic_b])
            assert snapshot[pic_a][0] == 5
            assert snapshot[pic_b][0] == 4
            assert snapshot[pic_a][1] is None
            assert snapshot[pic_b][1] is None


def test_batch_apply_scores_accepts_zero_score_value():
    """Batch endpoint should accept score=0 to match single PATCH toggle behavior."""

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)

            login_resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert login_resp.status_code == 200

            imported = upload_pictures_and_wait(
                client,
                [("file", ("batch-score-zero.png", _png_bytes(5), "image/png"))],
            )
            pic_id = imported["results"][0]["picture_id"]

            set_existing_resp = client.patch(f"/pictures/{pic_id}", json={"score": 3})
            assert set_existing_resp.status_code == 200

            apply_resp = client.post(
                "/pictures/apply-scores",
                json={
                    "scores": {str(pic_id): 0},
                    "only_unscored": False,
                },
            )
            assert apply_resp.status_code == 200
            payload = apply_resp.json()
            assert payload["updated_count"] == 1
            assert payload["updated_ids"] == [pic_id]

            meta = client.get(f"/pictures/{pic_id}/metadata")
            assert meta.status_code == 200
            assert meta.json().get("score") == 0


def test_rating_resets_smart_scores_only_when_the_anchor_lists_move():
    """#2875: a rating resets the library only when the scorer's anchors change.

    205 good anchors (200 rated 5, five older ones rated 4) fill the scorer's
    top-200 list, so rating an even older picture 4 crosses the anchor
    boundary without changing what the scorer learns from. A Smart score
    batch already in flight must not store scores from the old anchors.
    """

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            # Nothing may rescore (or null) smart scores behind the test.
            server.vault._work_planner.stop()
            client = TestClient(server.api)
            login_resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert login_resp.status_code == 200

            now = datetime.now(timezone.utc)

            def seed(session):
                def picture(name, score, age_days, embedded=True):
                    pic = Picture(
                        file_path=f"{name}.png",
                        score=score,
                        created_at=now - timedelta(days=age_days),
                        image_embedding=(
                            np.full(4, age_days, dtype=np.float32).tobytes()
                            if embedded
                            else None
                        ),
                    )
                    session.add(pic)
                    session.flush()
                    return int(pic.id)

                fives = [picture(f"five-{i}", 5, i) for i in range(200)]
                fours = [picture(f"four-{i}", 4, 300 + i) for i in range(5)]
                older = picture("older", 0, 400)
                bare = picture("bare", 0, 1, embedded=False)
                session.commit()
                return fives, fours, older, bare

            fives, fours, older, bare = server.vault.db.run_task(seed)

            def seed_smart_scores(session):
                session.exec(update(Picture).values(smart_score=4.0))
                session.commit()

            def smart_scores(session):
                return set(session.exec(select(Picture.smart_score)).all())

            def rate(picture_id, score):
                resp = client.post(
                    "/pictures/apply-scores",
                    json={"scores": {str(picture_id): score}, "only_unscored": False},
                )
                assert resp.status_code == 200, resp.text
                return resp.json()["reset_triggered"]

            def patch(picture_id, score):
                resp = client.patch(f"/pictures/{picture_id}", json={"score": score})
                assert resp.status_code == 200, resp.text

            # The scorer and the check read the same anchors.
            good, _bad, _candidates, _config = fetch_smart_score_data(
                server, None, candidate_ids=[], penalised_tags={}
            )
            task_good = server.vault.db.run_immediate_read_task(
                SmartScoreTask._fetch_score_data, []
            )[0]
            signature_good, _ = server.vault.db.run_immediate_read_task(
                anchor_set_signature
            )
            assert len(good) == len(task_good) == len(signature_good) == 200
            assert [bytes(row[0]) for row in good] == [
                bytes(row[0]) for row in task_good
            ]
            assert [pid for pid, _score in signature_good] == fives

            server.vault.db.run_task(seed_smart_scores)

            # Boundary crossed, anchor lists unchanged: no reset.
            assert rate(older, 4) is False
            # No embedding, so never an anchor: no reset.
            assert rate(bare, 5) is False
            patch(bare, 4)
            assert server.vault.db.run_task(smart_scores) == {4.0}

            # A new bad anchor: reset, inside the rating's own request.
            patch(older, 1)
            assert server.vault.db.run_task(smart_scores) == {None}

            # Undoing it removes that anchor again: reset.
            server.vault.db.run_task(seed_smart_scores)
            undo = client.post("/operations/undo")
            assert undo.status_code == 200, undo.text
            assert server.vault.db.run_task(smart_scores) == {None}

            # An in-list anchor's score change (5 -> 4) moves the list: reset.
            server.vault.db.run_task(seed_smart_scores)
            assert rate(fives[0], 4) is True
            assert server.vault.db.run_task(smart_scores) == {None}

            # A Smart score batch that read the anchors before a rating moved
            # them stores nothing, so its pictures stay owed; a rating that
            # leaves the anchors as they were lets the batch store.
            batch = fives[1:3]

            def score_batch_around(rating):
                before = server.vault.db.run_immediate_read_task(
                    SmartScoreTask._fetch_score_data, batch
                )[4]
                reset = rating()
                persisted = server.vault.db.run_task(
                    SmartScoreTask._persist_scores, dict.fromkeys(batch, 3.0), before
                )
                return reset, persisted

            assert score_batch_around(lambda: rate(fives[0], 5)) == (True, [])
            assert server.vault.db.run_task(smart_scores) == {None}
            assert score_batch_around(lambda: rate(older, 3)) == (False, batch)

            # One session can commit several resets, as bulk auto-stacking
            # does once per group: each one counts.
            def reset_and_commit(session, score):
                with invalidate_on_anchor_change(session, context="test") as outcome:
                    session.get(Picture, fives[0]).score = score
                session.commit()
                assert outcome["reset"] is True

            def score_batch_between_two_resets(session):
                reset_and_commit(session, 4)
                before = SmartScoreTask._fetch_score_data(session, batch)[4]
                reset_and_commit(session, 5)
                return SmartScoreTask._persist_scores(
                    session, dict.fromkeys(batch, 3.0), before
                )

            assert server.vault.db.run_task(score_batch_between_two_resets) == []


def _seed_watermarked_picture(server) -> int:
    """An unscored picture whose Smart score charges a ``watermark`` flaw."""

    def seed(session):
        pic = Picture(
            file_path="watermarked.png",
            image_embedding=np.random.default_rng(0)
            .random(512, dtype=np.float32)
            .tobytes(),
        )
        session.add(pic)
        session.flush()
        session.add(Tag(picture_id=pic.id, tag="watermark"))
        session.add(
            TagPrediction(
                picture_id=pic.id,
                tag="watermark",
                confidence=0.95,
                model_version="test-v1",
                status="PENDING",
                predicted_at=datetime.now(timezone.utc),
            )
        )
        session.commit()
        return int(pic.id)

    return server.vault.db.run_task(seed)


def _score_with_save_mid_batch(server, client, monkeypatch, pic_id, change=None):
    """Run one Smart score batch over the owed pictures.

    *change* is saved through the settings route after the batch has resolved
    its settings and before it reads the library. Returns the picture's stored
    score and the ids still owed afterwards.
    """

    def resolve_then_save(auth_service):
        weights = resolve_penalised_tag_weights(auth_service)
        if change is not None:
            resp = client.patch("/users/me/config", json=change)
            assert resp.status_code == 200, resp.text
        return weights

    monkeypatch.setattr(
        smart_score_task, "resolve_penalised_tag_weights", resolve_then_save
    )

    def owed(session):
        return SmartScoreTask.find_pictures_missing_smart_score(session, 50)

    SmartScoreTask(server.vault, server.vault.db.run_task(owed))._run_task()
    stored = server.vault.db.run_task(lambda s: s.get(Picture, pic_id).smart_score)
    return stored, [pic.id for pic in server.vault.db.run_task(owed)]


def _forget_smart_score(server, pic_id):
    def forget(session):
        session.exec(
            update(Picture).where(Picture.id == pic_id).values(smart_score=None)
        )
        session.commit()

    server.vault.db.run_task(forget)


def test_a_weight_change_mid_batch_leaves_the_batch_unstored(monkeypatch):
    """A batch scored with the old penalised-tag weights stores nothing.

    The change clears stored scores only, so it cannot reach the batch's
    pictures while they are still unscored.
    """

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            login_resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert login_resp.status_code == 200
            quiesce_background_work(server)
            pic_id = _seed_watermarked_picture(server)
            light = {"smart_score_penalised_tags": {"watermark": 1}}
            heavy = {"smart_score_penalised_tags": {"watermark": 5}}
            assert client.patch("/users/me/config", json=light).status_code == 200

            def score(change=None):
                return _score_with_save_mid_batch(
                    server, client, monkeypatch, pic_id, change
                )

            assert score(heavy) == (None, [pic_id])
            stored, owed = score()
            assert stored is not None and owed == []

            # Saving the same weights again clears nothing.
            _forget_smart_score(server, pic_id)
            stored, owed = score(heavy)
            assert stored is not None and owed == []


def test_a_tagger_offset_change_mid_batch_leaves_the_batch_unstored(monkeypatch):
    """A batch scored with the old tagger threshold offset stores nothing."""

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            login_resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert login_resp.status_code == 200
            quiesce_background_work(server)
            pic_id = _seed_watermarked_picture(server)
            raised = {
                "tagger_settings": {
                    "plugins": {
                        "pixlstash_tagger": {"params": {"threshold_offset": 0.15}}
                    }
                }
            }

            def score(change=None):
                return _score_with_save_mid_batch(
                    server, client, monkeypatch, pic_id, change
                )

            assert score(raised) == (None, [pic_id])
            stored, owed = score()
            assert stored is not None and owed == []

            # Saving the same offset again clears nothing.
            _forget_smart_score(server, pic_id)
            stored, owed = score(raised)
            assert stored is not None and owed == []
