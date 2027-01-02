"""Tests for the Tag Predictions API: list, confirm, reject, and delete."""

import gc
import json
import os
import tempfile
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from pixlstash.db_models import Operation, Picture, Tag
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.db_models.picture_set import PictureSet, PictureSetMember
from pixlstash.db_models.tag import TAG_PENDING_SENTINEL
from pixlstash.event_types import EventType
from pixlstash.server import Server
from pixlstash.tasks import TaskType
from tests.utils import bearer_client, mint_read_token, upload_pictures_and_wait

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


def _upload_picture(client):
    img_path = os.path.join(PICTURES_DIR, "Bad1.png")
    with open(img_path, "rb") as f:
        result = upload_pictures_and_wait(
            client, [("file", ("Bad1.png", f, "image/png"))]
        )
    assert result["status"] == "completed"
    return result["results"][0]["picture_id"]


def _seed_prediction(server, pic_id, tag, confidence=0.9, status="PENDING"):
    def insert(session):
        prediction = TagPrediction(
            picture_id=pic_id,
            tag=tag,
            confidence=confidence,
            model_version="test-v1",
            status=status,
            predicted_at=datetime.now(timezone.utc),
        )
        session.add(prediction)
        session.commit()

    server.vault.db.run_task(insert)


def _record_tag_events(server):
    """Record the picture ids of each CHANGED_TAGS the vault sends."""
    seen = []
    real_notify = server.vault.notify

    def notify(event_type, data=None):
        if event_type == EventType.CHANGED_TAGS:
            seen.append(list((data or {}).get("picture_ids") or []))
        return real_notify(event_type, data)

    server.vault.notify = notify
    return seen


def test_get_tag_predictions_empty():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)

        resp = client.get(f"/pictures/{pic_id}/tag_predictions")
        assert resp.status_code == 200
        assert resp.json() == []
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_confirm_prediction_adds_tag():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)
        _seed_prediction(server, pic_id, "sunny")
        tag_events = _record_tag_events(server)

        resp = client.post(f"/pictures/{pic_id}/tag_predictions/sunny/confirm")
        assert resp.status_code == 200
        assert resp.json()["status"] == "confirmed"
        # A tag-filtered grid refreshes on this event, not on the response.
        assert [pic_id] in tag_events

        resp = client.get(f"/pictures/{pic_id}/tags")
        assert resp.status_code == 200
        tags = resp.json().get("tags", [])
        assert any(t["tag"] == "sunny" for t in tags)

        resp = client.get(f"/pictures/{pic_id}/tag_predictions?status=CONFIRMED")
        assert resp.status_code == 200
        confirmed = resp.json()
        assert any(
            p["tag"] == "sunny" and p["status"] == "CONFIRMED" for p in confirmed
        )
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_reject_prediction_does_not_add_tag():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)
        _seed_prediction(server, pic_id, "rainy")
        tag_events = _record_tag_events(server)

        resp = client.post(f"/pictures/{pic_id}/tag_predictions/rainy/reject")
        assert resp.status_code == 200
        assert resp.json()["status"] == "rejected"
        assert [pic_id] in tag_events

        resp = client.get(f"/pictures/{pic_id}/tags")
        assert resp.status_code == 200
        tags = resp.json().get("tags", [])
        assert not any(t["tag"] == "rainy" for t in tags)

        resp = client.get(f"/pictures/{pic_id}/tag_predictions?status=REJECTED")
        assert resp.status_code == 200
        rejected = resp.json()
        assert any(p["tag"] == "rainy" and p["status"] == "REJECTED" for p in rejected)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_delete_tag_predictions():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)
        _seed_prediction(server, pic_id, "cloudy")

        resp = client.post(f"/pictures/{pic_id}/tag_predictions/delete")
        assert resp.status_code == 200

        resp = client.get(f"/pictures/{pic_id}/tag_predictions")
        assert resp.status_code == 200
        assert resp.json() == []
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_confirm_nonexistent_prediction_returns_404():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)

        resp = client.post(f"/pictures/{pic_id}/tag_predictions/nonexistenttag/confirm")
        assert resp.status_code == 404
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_label_thresholds_uses_saved_offset_by_default(monkeypatch):
    temp_dir, client, server = _setup()
    try:
        # The loader now lives in utils.service.anomaly_thresholds (a leaf module the
        # scorer can import without a cycle); patch the name the route actually bound.
        from pixlstash.routes import tag_predictions as tag_predictions_routes

        monkeypatch.setattr(
            tag_predictions_routes,
            "load_raw_label_thresholds",
            lambda meta_path: {"cat": 0.4, "dog": 0.2},
        )
        server.vault.set_pixlstash_tagger_threshold_offset(0.1)

        resp = client.get("/tagger/label-thresholds")
        assert resp.status_code == 200
        rows = {r["label"]: r for r in resp.json()}
        assert rows["cat"]["base_threshold"] == 0.4
        assert rows["cat"]["effective_threshold"] == 0.5
        assert rows["dog"]["effective_threshold"] == 0.3
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_label_thresholds_offset_query_overrides_saved(monkeypatch):
    temp_dir, client, server = _setup()
    try:
        # The loader now lives in utils.service.anomaly_thresholds (a leaf module the
        # scorer can import without a cycle); patch the name the route actually bound.
        from pixlstash.routes import tag_predictions as tag_predictions_routes

        monkeypatch.setattr(
            tag_predictions_routes,
            "load_raw_label_thresholds",
            lambda meta_path: {"cat": 0.4, "dog": 0.2},
        )
        # Saved offset is positive, but the preview passes its own (unsaved) value.
        server.vault.set_pixlstash_tagger_threshold_offset(0.1)

        resp = client.get("/tagger/label-thresholds", params={"offset": -0.5})
        assert resp.status_code == 200
        rows = {r["label"]: r for r in resp.json()}
        # 0.4 - 0.5 and 0.2 - 0.5 both fall below the 0.01 floor.
        assert rows["cat"]["effective_threshold"] == 0.01
        assert rows["dog"]["effective_threshold"] == 0.01

        # Out-of-range offsets are rejected by the query bounds.
        resp = client.get("/tagger/label-thresholds", params={"offset": 5})
        assert resp.status_code == 422
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


# ---------------------------------------------------------------------------
# GET /tag_predictions/labels: the label ledger in bulk (#2675)
# ---------------------------------------------------------------------------

LABELS = "/api/v1/tag_predictions/labels"

# Finders that write TagPrediction rows into the pictures seeded below.
_CONFLICTING_FINDERS = (TaskType.TAGGER, TaskType.TAG_PREDICTION_BACKFILL)


def _upload_named(client, name):
    with open(os.path.join(PICTURES_DIR, name), "rb") as f:
        result = upload_pictures_and_wait(client, [("file", (name, f, "image/png"))])
    assert result["status"] == "completed"
    return result["results"][0]["picture_id"]


@pytest.fixture(scope="module")
def ledger():
    """One server holding a small hand-written ledger, shared by the tests below.

    ``live`` carries a human POS, a human NEG, a propagated POS and an unreviewed
    row; ``scrapped`` carries a human NEG and is on the Scrapheap. Nothing below
    writes to them, except the confirm in the end-to-end test, which uses its own
    tag. The Reset tags and undo tests upload pictures of their own.
    """
    temp_dir, client, server = _setup()
    try:
        for task_type in _CONFLICTING_FINDERS:
            server.vault._planner_work_finders.pop(task_type)
        server.vault._work_planner.detach_finders(_CONFLICTING_FINDERS)
        live = _upload_named(client, "Bad1.png")
        scrapped = _upload_named(client, "Bad2.png")

        def seed(session):
            # Predictions the import's own tagging pass may have written.
            for row in session.query(TagPrediction).all():
                session.delete(row)

            def add(pic, tag, state, source, month, version=None, confidence=None):
                session.add(
                    TagPrediction(
                        picture_id=pic,
                        tag=tag,
                        confidence=0.5,
                        model_version="test-v2",
                        label_state=state,
                        label_source=source,
                        labeled_at=(
                            datetime(2026, month, 1, tzinfo=timezone.utc)
                            if source
                            else None
                        ),
                        label_model_version=version,
                        label_confidence=confidence,
                    )
                )

            add(live, "lbl-pos", "POS", "human", 1, "test-v1", 0.8)
            add(live, "lbl-neg", "NEG", "human", 3)
            add(live, "lbl-prop", "POS", "propagated", 2)
            add(live, "lbl-unreviewed", "UNKNOWN", None, 0)
            add(scrapped, "lbl-pos", "NEG", "human", 2)
            session.get(Picture, scrapped).deleted = True
            session.commit()

        server.vault.db.run_task(seed)
        yield client, server, live, scrapped
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def _labels(client, **params):
    resp = client.get(LABELS, params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _keys(body):
    return [(r["picture_id"], r["tag"], r["label_state"]) for r in body["labels"]]


def test_labels_default_is_human_verdicts_on_live_pictures(ledger):
    client, _server, live, _scrapped = ledger
    body = _labels(client, tag="lbl-pos")
    # The scrapped picture's NEG on the same tag is left out.
    assert body == {
        "total": 1,
        "labels": [
            {
                "picture_id": live,
                "tag": "lbl-pos",
                "label_state": "POS",
                "label_source": "human",
                "labeled_at": "2026-01-01T00:00:00+00:00",
                "label_model_version": "test-v1",
                "label_confidence": 0.8,
            }
        ],
    }

    everything = _keys(_labels(client))
    assert (live, "lbl-pos", "POS") in everything
    assert (live, "lbl-neg", "NEG") in everything
    # Not human, not a verdict.
    assert not [k for k in everything if k[1] in ("lbl-prop", "lbl-unreviewed")]


def test_labels_filters(ledger):
    client, _server, live, _scrapped = ledger
    assert (live, "lbl-pos", "POS") not in _keys(_labels(client, label_state="NEG"))
    assert (live, "lbl-neg", "NEG") in _keys(_labels(client, label_state="NEG"))
    assert _keys(_labels(client, label_source="propagated", tag="lbl-prop")) == [
        (live, "lbl-prop", "POS")
    ]
    assert _labels(client, label_source="model", tag="lbl-prop")["total"] == 0

    # lbl-neg was recorded at 2026-03-01T00:00:00 UTC; the bound is inclusive
    # and an offset is converted, not dropped.
    at_bound = _keys(_labels(client, labeled_since="2026-03-01T01:00:00+01:00"))
    assert (live, "lbl-neg", "NEG") in at_bound
    assert (live, "lbl-pos", "POS") not in at_bound
    after = _keys(_labels(client, labeled_since="2026-03-01T00:00:01"))
    assert (live, "lbl-neg", "NEG") not in after


def test_labels_pages_in_id_order(ledger):
    client, _server, live, _scrapped = ledger
    whole = _labels(client)
    assert whole["total"] >= 2
    # Seeded in this order, so prediction id order puts the POS first.
    keys = _keys(whole)
    assert keys.index((live, "lbl-pos", "POS")) < keys.index((live, "lbl-neg", "NEG"))
    first = _labels(client, limit=1)
    second = _labels(client, limit=1, offset=1)
    assert first["total"] == second["total"] == whole["total"]
    assert first["labels"] == whole["labels"][:1]
    assert second["labels"] == whole["labels"][1:2]


def test_labels_refuses_values_outside_the_contract(ledger):
    client, _server, _live, _scrapped = ledger
    for params in (
        {"label_state": "UNKNOWN"},
        {"label_source": "bogus"},
        {"limit": 0},
        {"limit": 5001},
        {"offset": -1},
        {"labeled_since": "yesterday"},
        # Parses, but has no UTC equivalent.
        {"labeled_since": "0001-01-01T00:00:00+01:00"},
    ):
        assert client.get(LABELS, params=params).status_code == 422, params


def test_labels_sees_a_verdict_given_through_the_api(ledger):
    client, server, live, _scrapped = ledger
    _seed_prediction(server, live, "lbl-confirmed", confidence=0.7)
    assert _labels(client, tag="lbl-confirmed")["total"] == 0

    resp = client.post(f"/pictures/{live}/tag_predictions/lbl-confirmed/confirm")
    assert resp.status_code == 200

    (row,) = _labels(client, tag="lbl-confirmed")["labels"]
    assert (row["picture_id"], row["label_state"], row["label_source"]) == (
        live,
        "POS",
        "human",
    )
    assert (row["label_model_version"], row["label_confidence"]) == ("test-v1", 0.7)
    assert row["labeled_at"].endswith("+00:00")


def test_labels_refuses_a_read_token_and_not_the_owner(ledger):
    client, server, _live, _scrapped = ledger
    reader = bearer_client(server, mint_read_token(client, "ledger-reader"))
    # Owner control first: the path resolves, so the 403 below is the refusal.
    assert client.get(LABELS).status_code == 200
    assert reader.get(LABELS).status_code == 403
    # A token scoped to a picture that has verdicts is refused all the same.
    scoped = bearer_client(
        server,
        mint_read_token(
            client, "ledger-scoped", resource_type="picture", resource_id=_live
        ),
    )
    assert scoped.get(f"/api/v1/pictures/{_live}/tag_predictions").status_code == 200
    assert scoped.get(LABELS).status_code == 403


def _tag_names(client, pic_id):
    resp = client.get(f"/pictures/{pic_id}/tags")
    assert resp.status_code == 200, resp.text
    return {t["tag"] for t in resp.json().get("tags", [])}


def _reset_tags(client, pic_id):
    # The bulk form queues no per-picture tagging pass, and the tagger's finder
    # is detached here, so nothing writes tags back before the read.
    resp = client.post("/pictures/reset_tags", json={"picture_ids": [pic_id]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["count"] == 1


def test_reset_tags_keeps_the_tags_a_person_added(ledger):
    client, server, _live, _scrapped = ledger
    pic_id = _upload_named(client, "TaggerTest.png")
    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "rt-typed"})
    assert resp.status_code == 200, resp.text

    # The tagger wrote the tag first; the person then confirmed its prediction.
    def seed(session):
        session.add(Tag(picture_id=pic_id, tag="rt-confirmed", source="model"))
        session.commit()

    server.vault.db.run_task(seed)
    _seed_prediction(server, pic_id, "rt-confirmed")
    resp = client.post(f"/pictures/{pic_id}/tag_predictions/rt-confirmed/confirm")
    assert resp.status_code == 200, resp.text

    _reset_tags(client, pic_id)

    assert {"rt-typed", "rt-confirmed"} <= _tag_names(client, pic_id)


def test_reset_tags_removes_the_taggers_tags_and_older_ones(ledger):
    client, server, _live, _scrapped = ledger
    pic_id = _upload_named(client, "TaggerTest2.png")

    def seed(session):
        session.add(Tag(picture_id=pic_id, tag="rt-model", source="model"))
        # NULL: a tag from before the source was recorded.
        session.add(Tag(picture_id=pic_id, tag="rt-older", source=None))
        session.commit()

    server.vault.db.run_task(seed)
    assert {"rt-model", "rt-older"} <= _tag_names(client, pic_id)

    _reset_tags(client, pic_id)

    assert not {"rt-model", "rt-older"} & _tag_names(client, pic_id)


def _tag_sources(server, pic_id):
    def read(session):
        rows = session.exec(select(Tag).where(Tag.picture_id == pic_id)).all()
        return {row.tag: row.source for row in rows}

    return server.vault.db.run_task(read)


def test_a_saved_tag_list_keeps_the_source_of_the_tags_it_keeps(ledger):
    """The new tag is the person's, so Reset leaves it; the kept one is not."""
    client, server, _live, _scrapped = ledger
    pic_id = _upload_named(client, "TaggerTest6.png")

    def seed(session):
        session.add(Tag(picture_id=pic_id, tag="rt-kept", source="model"))
        session.commit()

    server.vault.db.run_task(seed)
    resp = client.patch(
        f"/pictures/{pic_id}",
        json={"score": 4, "tags": ["rt-kept", "rt-new"]},
    )
    assert resp.status_code == 200, resp.text
    assert _tag_sources(server, pic_id) == {"rt-kept": "model", "rt-new": "human"}

    _reset_tags(client, pic_id)

    names = _tag_names(client, pic_id)
    assert "rt-new" in names and "rt-kept" not in names


def test_a_tag_added_to_a_selection_is_the_persons_on_every_picture(ledger):
    """Also where the tagger gave it first, so a retag keeps it there as well."""
    client, server, _live, _scrapped = ledger
    lacking = _upload_named(client, "TaggerTest.png")
    tagged = _upload_named(client, "TaggerTest2.png")
    older = _upload_named(client, "TaggerTest6.png")
    frozen = _upload_named(client, "TaggerTest3.png")

    def seed(session):
        session.add(Tag(picture_id=tagged, tag="rt-bulk", source="model"))
        session.add(Tag(picture_id=tagged, tag="rt-other", source="model"))
        session.add(Tag(picture_id=older, tag="rt-bulk", source=None))
        session.add(Tag(picture_id=frozen, tag="rt-bulk", source="model"))
        session.add(Tag(picture_id=tagged, tag="rt-not-frozen", source="model"))
        locked = PictureSet(name="rt-frozen", locked=True)
        session.add(locked)
        session.flush()
        session.add(PictureSetMember(set_id=locked.id, picture_id=frozen))
        session.commit()
        return locked.id

    set_id = server.vault.db.run_task(seed)
    ids = [lacking, tagged, older, frozen]

    def sources():
        return [_tag_sources(server, pid).get("rt-bulk") for pid in ids]

    def add(tag="rt-bulk", picture_ids=ids):
        resp = client.post(
            "/pictures/tags/bulk_add", json={"picture_ids": picture_ids, "tag": tag}
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    try:
        assert add()["picture_ids"] == [lacking]
        assert sources() == ["human", "human", "human", "model"]
        assert _tag_sources(server, tagged)["rt-other"] == "model"
        last = client.get("/operations?limit=1").json()[0]
        assert last["summary"] == "Added tag 'rt-bulk' to 1 picture"

        # Undo gives the tagger its tags back; the next add takes them again.
        assert client.post("/operations/undo").status_code == 200
        assert sources() == [None, "model", None, "model"]
        add()

        # Only a frozen picture lacks this one, so nobody sees a change to undo.
        before = client.get("/operations?limit=1").json()
        answer = add("rt-not-frozen", [tagged, frozen])
        assert (answer["count"], answer["skipped_locked"]) == (0, [frozen])
        assert _tag_sources(server, tagged)["rt-not-frozen"] == "human"
        assert client.get("/operations?limit=1").json() == before

        _reset_tags(client, tagged)
        assert "rt-bulk" in _tag_names(client, tagged)
        assert "rt-other" not in _tag_names(client, tagged)
    finally:

        def unlock(session):
            session.delete(session.get(PictureSet, set_id))
            session.commit()

        server.vault.db.run_task(unlock)


@pytest.mark.parametrize("bulk", [True, False], ids=["selection", "one-picture"])
def test_adding_a_tag_every_picture_has_makes_it_the_persons(ledger, bulk):
    """Nothing visible changes, so there is no undo step for it."""
    client, server, _live, _scrapped = ledger
    pic_id = _upload_named(client, "TaggerTest.png")
    tag = f"rt-had-{bulk}"

    def seed(session):
        session.add(Tag(picture_id=pic_id, tag=tag, source="model"))
        session.commit()

    server.vault.db.run_task(seed)
    before = client.get("/operations?limit=1").json()
    if bulk:
        body = {"picture_ids": [pic_id], "tag": tag}
        resp = client.post("/pictures/tags/bulk_add", json=body)
        assert resp.json()["count"] == 0
    else:
        resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": tag})
    assert resp.status_code == 200, resp.text

    assert _tag_sources(server, pic_id)[tag] == "human"
    assert client.get("/operations?limit=1").json() == before


def test_the_mark_of_a_waiting_picture_never_becomes_a_persons_tag(ledger):
    """A retag replaces the mark, so a kept one would stop the next retag."""
    client, server, _live, _scrapped = ledger
    pic_id = _upload_named(client, "TaggerTest.png")
    _reset_tags(client, pic_id)
    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": TAG_PENDING_SENTINEL})
    assert resp.status_code == 200, resp.text
    assert _tag_sources(server, pic_id)[TAG_PENDING_SENTINEL] is None
    _reset_tags(client, pic_id)


def test_undoing_a_confirm_gives_the_tag_back_to_the_tagger(ledger):
    client, server, _live, _scrapped = ledger
    pic_id = _upload_named(client, "TaggerTest3.png")

    def seed(session):
        session.add(Tag(picture_id=pic_id, tag="rt-undone", source="model"))
        session.commit()

    server.vault.db.run_task(seed)
    _seed_prediction(server, pic_id, "rt-undone")
    resp = client.post(f"/pictures/{pic_id}/tag_predictions/rt-undone/confirm")
    assert resp.status_code == 200, resp.text
    assert _tag_sources(server, pic_id)["rt-undone"] == "human"

    assert client.post("/api/v1/operations/undo", json={}).status_code == 200
    assert _tag_sources(server, pic_id)["rt-undone"] == "model"
    assert client.post("/api/v1/operations/redo", json={}).status_code == 200
    assert _tag_sources(server, pic_id)["rt-undone"] == "human"

    # Undone again, the confirm no longer protects the tag from Reset.
    assert client.post("/api/v1/operations/undo", json={}).status_code == 200
    _reset_tags(client, pic_id)
    assert "rt-undone" not in _tag_names(client, pic_id)


def test_undoing_a_removal_gives_a_typed_tag_back_as_the_persons(ledger):
    client, server, _live, _scrapped = ledger
    pic_id = _upload_named(client, "TaggerTest4.png")
    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "rt-removed"})
    assert resp.status_code == 200, resp.text
    (tag_id,) = [t["id"] for t in resp.json()["tags"] if t["tag"] == "rt-removed"]
    resp = client.delete(f"/pictures/{pic_id}/tags/{tag_id}")
    assert resp.status_code == 200, resp.text
    assert "rt-removed" not in _tag_sources(server, pic_id)

    assert client.post("/api/v1/operations/undo", json={}).status_code == 200

    assert _tag_sources(server, pic_id)["rt-removed"] == "human"


def test_undoing_an_older_removal_puts_the_tag_back_with_no_source(ledger):
    client, server, _live, _scrapped = ledger
    pic_id = _upload_named(client, "TaggerTest5.png")
    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "rt-older-op"})
    assert resp.status_code == 200, resp.text
    (tag_id,) = [t["id"] for t in resp.json()["tags"] if t["tag"] == "rt-older-op"]
    resp = client.delete(f"/pictures/{pic_id}/tags/{tag_id}")
    assert resp.status_code == 200, resp.text

    # An operation recorded before the source was: its state has no sources.
    def strip_sources(session):
        operation = session.exec(
            select(Operation).order_by(Operation.id.desc())
        ).first()
        for column in ("before_state", "after_state"):
            state = json.loads(getattr(operation, column))
            for facets in state.values():
                facets.pop("tag_sources", None)
            setattr(operation, column, json.dumps(state))
        session.add(operation)
        session.commit()

    server.vault.db.run_task(strip_sources)

    assert client.post("/api/v1/operations/undo", json={}).status_code == 200

    assert _tag_sources(server, pic_id)["rt-older-op"] is None
