"""In-place rotate: the EXIF-orientation facet and its undo (#950, §21.5).

``POST /pictures/rotate`` turns a photo by rewriting one EXIF field and copying
every pixel byte through. What makes it undoable - where a crop or a re-encode is
not - is that the operation log stores the **whole prior state**: the orientation
the file had, absolutely, and nothing else.

The assertions here are the ones that fail if that stops being true:

1. **Only the orientation is recorded.** Every other consequence of a rotate -
   the face and detection boxes, the pixel digest, the thumbnail dimensions - is
   derived, and a derived value in the recorded state is a second source of truth
   waiting to drift. A test asserting the boxes come back is not enough on its
   own: they could come back *because they were snapshotted*, which is the
   failure. So the box assertion and the "state contains only orientation"
   assertion are made together, on the same operation.
2. **Undo is idempotent.** A recorded *delta* ("this was turned left") would pass
   a single-undo test and turn the picture twice on a retried one. Applying the
   recorded state twice must leave the file byte-identical.
3. **Undo does not walk around a locked set.** The freeze lives at
   ``apply_state_in_session``; an empty-diff design would have skipped it.
4. **Authorization in both directions, at both layers.** The route is
   ``PICTURE_SCOPED`` on ``body_ids="picture_ids"``, so *write-enabled* is
   settled by the auth middleware (a READ token cannot POST here at all) and
   *reaches this picture* by the gate. Section 6 asserts each layer's negative
   next to the positive it must not over-block, and pins that a batch mixing an
   in-scope and an out-of-scope id is refused **whole**.
"""

import gc
import io
import json
import os
import secrets
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from passlib.hash import bcrypt
from PIL import Image, PngImagePlugin
from PIL.PngImagePlugin import PngInfo
from sqlalchemy import event
from sqlalchemy.orm import selectinload
from sqlmodel import delete, select

from pixlstash.db_models import (
    Character,
    Detection,
    Face,
    Operation,
    Picture,
    PictureSet,
    PictureSetMember,
    User,
    UserToken,
)
from pixlstash.db_models.reference_folder import ReferenceFolder
from pixlstash.inference.anime_face_detector import AnimeFaceDetector
from pixlstash.routes.pictures import _thumbnails
from pixlstash.server import Server
from pixlstash.services import operation_log_service
from pixlstash.tasks import TaskType
from pixlstash.tasks.detection_task import DetectionTask
from pixlstash.tasks.drawn_face_task import DrawnFaceTask
from pixlstash.tasks.face_extraction_task import FaceExtractionTask
from pixlstash.tasks.face_model_refresh_task import FaceModelRefreshTask
from pixlstash.tasks.image_embedding_task import ImageEmbeddingTask
from pixlstash.tasks.missing_drawn_face_finder import MissingDrawnFaceFinder
from pixlstash.tasks.missing_face_extraction_finder import MissingFaceExtractionFinder
from pixlstash.tasks.missing_thumbnail_finder import MissingThumbnailFinder
from pixlstash.tasks.ocr_task import OcrTask
from pixlstash.tasks.thumbnail_generation_task import ThumbnailGenerationTask
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.orientation import (
    read_orientation,
    write_orientation,
)
from pixlstash.utils.insightface_model_utils import DEFAULT_MODEL_PACK
from tests.utils import (
    closure_vars,
    exif_that_does_not_write_back,
    upload_pictures_and_wait,
)

API = "/api/v1"


# The two finders whose whole job is to undo what a rotate does to the derived
# columns. ``apply_orientation`` NULLs them precisely so these sweeps re-derive
# them, which makes "the column is NULL" a state with a background thread racing
# to end it - the sweep interval floors at 0.05 s while there is work, and the
# uploads this module makes keep the planner in exactly that fast cycle.
#
# That is not a product bug to fix, it is the product working; the assertions
# below just cannot be read from a live planner. Detached, the NULL stands still
# and "the rotate NULLed it" is what the assertion actually observes.
_REGENERATION_FINDERS = (
    # ThumbnailGenerationTask selects on `thumbnail_width IS NULL` and writes the
    # regenerated bitmap's dimensions back. On a loaded runner it landed between
    # the rotate's response and the row read, and shard 8 of the CI gate failed
    # on `assert 48 is None` - 48 being the width of the *re*-derived 48x64
    # bitmap, not the stale 64x48 one, so the sweep was demonstrably the writer.
    TaskType.THUMBNAIL_GENERATION,
    # ImageEmbeddingTask selects on `image_embedding IS NULL` and owns the
    # perceptual hash beside it - the same race, one assertion further down.
    TaskType.IMAGE_EMBEDDING,
    # OrientationTask selects on `orientation IS NULL`. The tests that clear the
    # orientation to stand for "priming found no file" race it: it read 1 from
    # the file and stored it before the rotate, so shard 1 of the CI gate saw
    # the picture turned instead of skipped (`assert [] == [2]`). The import
    # reads the orientation itself, so no upload here waits on this finder.
    TaskType.ORIENTATION,
    # LikenessParametersTask fills an empty perceptual hash from the file, so a
    # hash the rotate cleared comes back before the row is read.
    TaskType.LIKENESS_PARAMETERS,
)


def _disable_regeneration_finders(server):
    """Take the re-derivation sweeps out of this module's planner.

    The planner keeps running: ``POST /pictures/import`` refuses a picture
    outright unless a ``TaskType.FACE_EXTRACTION`` finder is registered
    (``vault.worker_unavailable_reason``), and nearly every test here uploads.
    Only the finders above go, and none is consulted by the import path.

    Thumbnail columns are still populated - the import writes them itself
    (``ImageUtils`` renders the bitmap from the uploaded bytes), so a picture
    still arrives with dimensions for the rotate to clear.

    Returns the names of the finders it removed, so ``reset_operation_log`` can
    re-check before every test that they are still gone.
    """
    for task_type in _REGENERATION_FINDERS:
        server.vault._planner_work_finders.pop(task_type)
    # detach_finders() edits the planner's finder structures under its own lock,
    # so this is safe against the loop thread that is running right now.
    return server.vault._work_planner.detach_finders(_REGENERATION_FINDERS)


# ---------------------------------------------------------------------------
# One server for the whole module (see CLAUDE.md: rebuild the assertion, not the
# environment). Per-test isolation is the operation-log truncation below.
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def _env():
    temp_dir = tempfile.TemporaryDirectory()
    try:
        os.makedirs(os.path.join(temp_dir.name, "images"), exist_ok=True)
        server_config_path = os.path.join(temp_dir.name, "server-config.json")
        with open(server_config_path, "w") as handle:
            handle.write(json.dumps({"port": 8000}))
        server = Server(server_config_path)
        disabled_finders = _disable_regeneration_finders(server)
        try:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200
            yield client, server, disabled_finders
        finally:
            # The detachment does not need undoing: it edits this server's own
            # planner, and closing the server destroys it.
            server.close()
    finally:
        temp_dir.cleanup()
        gc.collect()


@pytest.fixture
def client(_env):
    return _env[0]


@pytest.fixture
def server(_env):
    return _env[1]


@pytest.fixture(autouse=True)
def reset_operation_log(_env):
    """Every test starts from an empty log.

    These assertions read "the newest operation" and "the recorded state", so an
    earlier test's rows would be read as this test's - an assertion passing for
    the wrong reason. Truncating ``operation`` is the whole reset: nothing
    references it by foreign key and only request-driven code writes it.

    ``picture`` is deliberately not wiped. Each test uploads its own picture and
    asserts on that id, and wiping would force the schedulers to be stopped first
    (SQLite reuses ids, and a finder that has claimed one never releases it).

    The second check is that the re-derivation finders are still detached, so a
    later test cannot silently run with a sweep refilling the columns a rotate
    NULLs. It lives here rather than in a "runs last" canary because the CI gate
    shards tests individually - a canary would only guard its own shard.
    """
    _client, server, disabled_finders = _env

    def _reset(session):
        session.exec(delete(Operation))
        session.commit()

    server.vault.db.run_task(_reset)
    running = server.vault._work_planner.registered_finder_names()
    assert running.isdisjoint(disabled_finders), (
        "a finder that re-derives the columns a rotate NULLs is running again: "
        f"{sorted(running & disabled_finders)}"
    )
    assert _operations(server) == [], (
        "the operation log must be empty at the start of every test; the "
        "truncation above is what makes this module's shared Server safe"
    )
    yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_counter = [0]


def _upload(client, fmt="JPEG", size=(64, 48)):
    """Upload a fresh, content-distinct picture and return its id."""
    _counter[0] += 1
    n = _counter[0]
    image = Image.new("RGB", size, color=(n * 7 % 256, n * 13 % 256, 40))
    buf = io.BytesIO()
    image.save(buf, format=fmt)
    ext = "jpg" if fmt == "JPEG" else fmt.lower()
    mime = "image/jpeg" if fmt == "JPEG" else f"image/{fmt.lower()}"
    result = upload_pictures_and_wait(
        client, [("file", (f"rot{n}.{ext}", buf.getvalue(), mime))]
    )
    return result["results"][0]["picture_id"]


def _operations(server, **filters):
    return operation_log_service.list_operations(server.vault, limit=100, **filters)


def _recorded_state(server):
    """``(before_state, after_state)`` of the newest operation, as dicts."""

    def _read(session):
        row = session.exec(select(Operation).order_by(Operation.id.desc())).first()
        assert row is not None, "expected an operation to have been recorded"
        return json.loads(row.before_state or "{}"), json.loads(row.after_state or "{}")

    return server.vault.db.run_task(_read)


def _picture_row(server, picture_id):
    def _read(session):
        picture = session.get(Picture, picture_id)
        return {
            "orientation": picture.orientation,
            "width": picture.width,
            "height": picture.height,
            "pixel_sha": picture.pixel_sha,
            "size_bytes": picture.size_bytes,
            "thumbnail_width": picture.thumbnail_width,
            "file_path": picture.file_path,
            "image_embedding": picture.image_embedding,
            "perceptual_hash": picture.perceptual_hash,
        }

    return server.vault.db.run_task(_read)


def _file_path(server, picture_id):
    return ImageUtils.resolve_picture_path(
        server.vault.image_root, _picture_row(server, picture_id)["file_path"]
    )


def _file_bytes(server, picture_id):
    with open(_file_path(server, picture_id), "rb") as handle:
        return handle.read()


def _seed_face(server, picture_id, bbox, detail_bbox=None):
    def _write(session):
        face = Face(
            picture_id=picture_id, bbox=bbox, detail_bbox=detail_bbox, face_index=0
        )
        session.add(face)
        session.commit()
        session.refresh(face)
        return face.id

    return server.vault.db.run_task(_write)


def _seed_detection(server, picture_id, bbox):
    def _write(session):
        detection = Detection(picture_id=picture_id, bbox=bbox, label="cat", score=0.9)
        session.add(detection)
        session.commit()
        session.refresh(detection)
        return detection.id

    return server.vault.db.run_task(_write)


def _face_bbox(server, face_id):
    return server.vault.db.run_task(lambda s: s.get(Face, face_id).bbox)


def _face_detail_bbox(server, face_id):
    return server.vault.db.run_task(lambda s: s.get(Face, face_id).detail_bbox)


def _detection_bbox(server, detection_id):
    return server.vault.db.run_task(lambda s: s.get(Detection, detection_id).bbox)


def _lock_picture(server, picture_id, name="frozen"):
    def _lock(session):
        picture_set = PictureSet(name=name, locked=True)
        session.add(picture_set)
        session.commit()
        session.refresh(picture_set)
        session.add(PictureSetMember(set_id=picture_set.id, picture_id=picture_id))
        session.commit()

    server.vault.db.run_task(_lock)


def _rotate(client, picture_ids, direction="cw"):
    return client.post(
        f"{API}/pictures/rotate",
        json={"picture_ids": list(picture_ids), "direction": direction},
    )


# ---------------------------------------------------------------------------
# 1. What gets recorded
# ---------------------------------------------------------------------------


def test_rotate_records_only_the_orientation(client, server):
    """The stop condition: a derived value appearing in the recorded state."""
    picture_id = _upload(client)
    assert _picture_row(server, picture_id)["orientation"] == 1

    resp = _rotate(client, [picture_id], "cw")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["rotated_picture_ids"] == [picture_id]
    assert body["unsupported_picture_ids"] == []
    assert body["skipped_picture_ids"] == []
    assert (body["batch_id"] or "").startswith("srv-")

    before, after = _recorded_state(server)
    key = str(picture_id)
    assert before == {key: {"orientation": 1}}, (
        "before_state must carry the orientation and nothing else - a bbox, a "
        "pixel_sha or a thumbnail dimension here is a derived value snapshotted, "
        "which is the second source of truth §21 exists to prevent"
    )
    assert after == {key: {"orientation": 6}}

    assert _operations(server)[0]["op_type"] == "pictures.rotate"
    assert _operations(server)[0]["summary"] == "Rotated 1 picture right"


def test_the_direction_is_not_in_the_op_type(client, server):
    """All three directions record one op_type; only the value differs."""
    recorded = {}
    for direction, expected in (("cw", 6), ("ccw", 8), ("180", 3)):
        picture_id = _upload(client)
        assert _rotate(client, [picture_id], direction).status_code == 200
        _before, after = _recorded_state(server)
        recorded[direction] = (
            _operations(server)[0]["op_type"],
            after[str(picture_id)]["orientation"],
        )
        assert expected == recorded[direction][1]
    assert {op_type for op_type, _ in recorded.values()} == {"pictures.rotate"}


def test_rotate_rewrites_the_file_and_re_derives_what_follows(client, server):
    """The pixels are copied through; the container key and thumbnail are not."""
    picture_id = _upload(client)
    before = _picture_row(server, picture_id)
    assert before["thumbnail_width"] is not None, (
        "the import populates the thumbnail dimensions; without them the NULL "
        "asserted below would prove nothing about the rotate"
    )
    original_pixels = Image.open(_file_path(server, picture_id)).tobytes()

    assert _rotate(client, [picture_id], "cw").status_code == 200

    after = _picture_row(server, picture_id)
    assert read_orientation(_file_path(server, picture_id)) == 6
    assert after["orientation"] == 6
    # RAW dimensions describe the stored bitmap, which did not move.
    assert (after["width"], after["height"]) == (before["width"], before["height"])
    assert Image.open(_file_path(server, picture_id)).tobytes() == original_pixels, (
        "an in-place rotate must not re-encode the image"
    )
    # Derived, and re-derived: the container's bytes changed.
    assert after["pixel_sha"] != before["pixel_sha"]
    assert after["size_bytes"] == os.path.getsize(_file_path(server, picture_id))
    assert after["thumbnail_width"] is None, (
        "the thumbnail dimensions must be NULLed so MissingThumbnailFinder "
        "regenerates the bitmap"
    )


def test_rotate_requeues_the_embedding_and_perceptual_hash(client, server):
    """Both describe the decoded image, which now decodes at a new rotation.

    Left stale they are worse than absent: the near-duplicate tiers would compare
    a turned picture against its own pre-turn neighbours and mis-group it. The
    repair is the codebase's standard one - NULL the column and let the finder
    that selects on it queue the work.
    """
    picture_id = _upload(client)

    def _seed(session):
        picture = session.get(Picture, picture_id)
        picture.image_embedding = b"\x01" * 8
        picture.perceptual_hash = "deadbeefdeadbeef"
        session.add(picture)
        session.commit()

    server.vault.db.run_task(_seed)
    assert _picture_row(server, picture_id)["perceptual_hash"] is not None

    assert _rotate(client, [picture_id], "cw").status_code == 200

    after = _picture_row(server, picture_id)
    assert after["image_embedding"] is None, (
        "MissingImageEmbeddingFinder selects on image_embedding IS NULL; leaving "
        "it set strands a stale embedding of the pre-rotate decode"
    )
    assert after["perceptual_hash"] is None


# ---------------------------------------------------------------------------
# 1b. A rotate that lands while a background task has the picture in memory
# ---------------------------------------------------------------------------

_OLD_BOX = [2, 2, 12, 10]
_SEEN_BOX = [30, 6, 50, 26]


def _held_picture(server):
    """A 64x48 JPEG on disk with a row, that no background sweep picks up."""
    _counter[0] += 1
    name = f"turned{_counter[0]}.jpg"
    path = ImageUtils.resolve_picture_path(server.vault.image_root, name)
    Image.new("RGB", (64, 48), (90, 120, 40)).save(path, format="JPEG")

    def _write(session):
        picture = Picture(
            file_path=name, format="jpg", width=64, height=48, orientation=1
        )
        session.add(picture)
        session.flush()
        server.vault.db.unprocessable_images.mark_unprocessable(picture.id, path)
        session.commit()
        return picture.id

    return server.vault.db.run_task(_write)


def _derived(server, picture_id):
    """Everything the tasks below store for a picture."""

    def _read(session):
        picture = session.get(Picture, picture_id)
        return {
            "thumbnail": (picture.thumbnail_width, picture.thumbnail_height),
            "text": picture.ocr_text,
            "embedding": (picture.image_embedding, picture.perceptual_hash),
            "checked": picture.drawn_faces_checked,
            "faces": session.exec(
                select(Face.face_index, Face.bbox_, Face.model_pack)
                .where(Face.picture_id == picture_id)
                .order_by(Face.face_index)
            ).all(),
            "detections": session.exec(
                select(Detection.label, Detection.bbox_).where(
                    Detection.picture_id == picture_id
                )
            ).all(),
        }

    return server.vault.db.run_task(_read)


def _thumbnail_run(server, monkeypatch, picture_id, read):
    render = ImageUtils.render_thumbnail
    monkeypatch.setattr(
        ImageUtils,
        "render_thumbnail",
        staticmethod(lambda img, **kwargs: (read(), render(img, **kwargs))[1]),
    )
    return ThumbnailGenerationTask(
        server.vault.db,
        _offered(server, MissingThumbnailFinder.fetch_missing, picture_id),
        server.vault.library_picture_path,
    )


def _embedding_run(server, monkeypatch, picture_id, read):
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", True)
    workflow = SimpleNamespace(
        is_ready=lambda: True,
        ensure_ready=lambda: None,
        reduce_for_preprocess=lambda images: images,
        preprocess_images=lambda images: images,
        encode_images=lambda images, tensors=None: (
            read(),
            np.ones((len(images), 4), dtype=np.float32),
        )[1],
    )
    offered = _offered(
        server,
        lambda session, limit: ImageEmbeddingTask.fetch_work(session, limit=limit),
        picture_id,
    )
    task = ImageEmbeddingTask(
        server.vault.db, workflow, [(row.id, row.file_path) for row in offered]
    )
    task.on_queued()
    return task


def _text_run(server, monkeypatch, picture_id, read):
    server.vault.db.run_task(
        lambda session: (
            setattr(session.get(Picture, picture_id), "text_score", 0.9),
            session.commit(),
        )
    )

    class Reader:
        def read_text(self, paths):
            read()
            word = {"text": "OPEN", "box": [0.1, 0.1, 0.5, 0.2]}
            return {path: [[word]] for path in paths}

    return OcrTask(
        server.vault.db,
        Reader(),
        _offered(server, OcrTask.find_unread_pictures, picture_id),
    )


def _objects_run(server, monkeypatch, picture_id, read):
    _seed_detection(server, picture_id, _OLD_BOX)

    class Engine:
        def detect_objects(self, paths, prompt=None):
            read()
            return {path: [("dog", _SEEN_BOX, 0.9)] for path in paths}

    return DetectionTask(server.vault.db, Engine(), _loaded(server, picture_id))


def _drawn_faces_run(server, monkeypatch, picture_id, read):
    _seed_face(server, picture_id, _OLD_BOX)
    monkeypatch.setattr(
        AnimeFaceDetector, "session", classmethod(lambda cls, engine, cpu=False: None)
    )
    monkeypatch.setattr(
        AnimeFaceDetector,
        "detect",
        staticmethod(lambda session, img: (read(), [[*_SEEN_BOX, 0.9]])[1]),
    )
    return DrawnFaceTask(
        server.vault.db,
        None,
        _offered(server, MissingDrawnFaceFinder.fetch_missing, picture_id),
    )


def _stub_face_model(monkeypatch, task, read):
    monkeypatch.setattr(task, "_init_insightface_app", lambda: None)
    task._insightface_app = SimpleNamespace(det_model=None, models={})
    found = SimpleNamespace(
        bbox=np.array(_SEEN_BOX, dtype="float32"),
        embedding=np.ones(512, dtype="float32"),
    )
    monkeypatch.setattr(
        FaceExtractionTask,
        "detect_faces_in_images",
        staticmethod(
            lambda app, images, det_thresh=None: (read(), [[found] for _ in images])[1]
        ),
    )
    return task


def _faces_run(server, monkeypatch, picture_id, read):
    task = FaceExtractionTask(
        server.vault.db,
        _FACE_ENGINE,
        _offered(
            server, MissingFaceExtractionFinder.fetch_missing_features, picture_id
        ),
    )
    return _stub_face_model(monkeypatch, task, read)


def _refreshed_faces_run(server, monkeypatch, picture_id, read):
    def _seed(session):
        session.add(
            Face(
                picture_id=picture_id,
                face_index=0,
                bbox=_OLD_BOX,
                features=np.ones(512, dtype="float32").tobytes(),
                model_pack="an-older-pack",
            )
        )
        session.commit()

    server.vault.db.run_task(_seed)
    task = FaceModelRefreshTask(
        server.vault.db, _FACE_ENGINE, _loaded(server, picture_id)
    )
    return _stub_face_model(monkeypatch, task, read)


_FACE_ENGINE = SimpleNamespace(
    insightface_model_pack=DEFAULT_MODEL_PACK, keep_models_in_memory=True
)


def _offered(server, query, picture_id):
    """*picture_id* as the task's own finder loads it, detached."""
    pictures = server.vault.db.run_immediate_read_task(query, 10_000)
    return [picture for picture in pictures if picture.id == picture_id]


def _loaded(server, picture_id):
    return server.vault.db.run_immediate_read_task(
        lambda session: session.exec(
            select(Picture)
            .where(Picture.id == picture_id)
            .options(selectinload(Picture.faces))
        ).all()
    )


@pytest.mark.parametrize("turned", [True, False], ids=["turned", "left-alone"])
@pytest.mark.parametrize(
    "make_task",
    [
        pytest.param(_thumbnail_run, id="thumbnail"),
        pytest.param(_embedding_run, id="embedding"),
        pytest.param(_text_run, id="text"),
        pytest.param(_objects_run, id="objects"),
        pytest.param(_drawn_faces_run, id="drawn-faces"),
        pytest.param(_faces_run, id="faces"),
        pytest.param(_refreshed_faces_run, id="refreshed-faces"),
    ],
)
def test_a_result_read_before_a_rotate_is_not_stored_after_it(
    client, server, monkeypatch, make_task, turned
):
    """A rotate turns the stored boxes and clears the rest, but a task that has
    already read the file holds a result for the picture as it was. Stored
    after the turn it stays wrong: no finder offers the picture again."""
    picture_id = _held_picture(server)
    before = []

    def read():
        if before:
            return
        if turned:
            assert _rotate(client, [picture_id], "cw").status_code == 200
            # The turn rewrote the file, which lifts the hold on the sweeps.
            server.vault.db.unprocessable_images.mark_unprocessable(
                picture_id, _file_path(server, picture_id)
            )
        before.append(_derived(server, picture_id))

    task = make_task(server, monkeypatch, picture_id, read)
    task._run_task()
    for write in getattr(task, "pending_writes", None) or []:
        write.result()

    assert before, "the task never read the picture"
    if turned:
        assert _derived(server, picture_id) == before[0]
    else:
        assert _derived(server, picture_id) != before[0]


@pytest.mark.parametrize(
    "make_task",
    [
        pytest.param(_text_run, id="text"),
        pytest.param(_objects_run, id="objects"),
        pytest.param(_refreshed_faces_run, id="refreshed-faces"),
    ],
)
def test_a_run_turned_while_it_waits_in_the_queue_is_stored(
    client, server, monkeypatch, make_task
):
    """A person starts these and nothing starts them again. The file was read
    after the turn, so the result fits the picture."""
    picture_id = _held_picture(server)
    task = make_task(server, monkeypatch, picture_id, lambda: None)
    assert _rotate(client, [picture_id], "cw").status_code == 200
    server.vault.db.unprocessable_images.mark_unprocessable(
        picture_id, _file_path(server, picture_id)
    )
    before = _derived(server, picture_id)

    task._run_task()

    assert _derived(server, picture_id) != before


def test_filling_in_the_orientation_does_not_count_as_a_rotate(server, monkeypatch):
    """A library older than the column gets it filled in by a background task.
    Objects a person asked for meanwhile would be lost for good: nothing runs
    that detection again."""
    picture_id = _held_picture(server)

    def _store(orientation):
        def _write(session):
            session.get(Picture, picture_id).orientation = orientation
            session.commit()

        server.vault.db.run_task(_write)

    _store(None)
    task = _objects_run(server, monkeypatch, picture_id, lambda: _store(1))
    task._run_task()

    assert [label for label, _ in _derived(server, picture_id)["detections"]] == ["dog"]


# ---------------------------------------------------------------------------
# 2. Undo
# ---------------------------------------------------------------------------


def test_undo_restores_the_boxes_without_ever_recording_them(client, server):
    """Boxes come back because they are re-derived, not because they were saved."""
    picture_id = _upload(client)
    face_bbox = [10, 5, 20, 15]
    detail_bbox = [11, 6, 19, 14]
    detection_bbox = [0, 0, 30, 12]
    face_id = _seed_face(server, picture_id, face_bbox, detail_bbox)
    detection_id = _seed_detection(server, picture_id, detection_bbox)

    assert _rotate(client, [picture_id], "cw").status_code == 200
    assert _face_bbox(server, face_id) != face_bbox, (
        "face boxes live in EXIF-corrected space, so a rotate must move them"
    )
    turned = _face_detail_bbox(server, face_id)
    assert turned != detail_bbox, "the face detailer's box turns with the face"
    box = _face_bbox(server, face_id)
    assert box[0] <= turned[0] and box[1] <= turned[1]
    assert turned[2] <= box[2] and turned[3] <= box[3]
    assert _detection_bbox(server, detection_id) != detection_bbox

    before, after = _recorded_state(server)
    for state in (before, after):
        assert set(state[str(picture_id)]) == {"orientation"}, (
            "the boxes must not appear in the recorded state - if they do, the "
            "restore below proves nothing about re-derivation"
        )

    resp = client.post(f"{API}/operations/undo")
    assert resp.status_code == 200, resp.text
    assert _face_bbox(server, face_id) == face_bbox
    assert _face_detail_bbox(server, face_id) == detail_bbox
    assert _detection_bbox(server, detection_id) == detection_bbox
    assert read_orientation(_file_path(server, picture_id)) == 1


def test_old_segment_boxes_are_turned_with_the_first_orientation(client, server):
    """A photo whose orientation was never read still has its Segment boxes in
    the file's own frame. Rotate reads it first, so it turns them first too, and
    undo goes back to the boxes as shown."""
    picture_id = _upload(client)
    path = _file_path(server, picture_id)
    row = _picture_row(server, picture_id)
    width, height = row["width"], row["height"]
    write_orientation(path, 6)
    detection_id = _seed_detection(server, picture_id, [0, 0, 8, 4])

    def _clear(session):
        picture = session.get(Picture, picture_id)
        picture.orientation = None
        session.add(picture)
        session.commit()

    server.vault.db.run_task(_clear)

    assert _rotate(client, [picture_id], "cw").status_code == 200
    assert _detection_bbox(server, detection_id) == [
        width - 8,
        height - 4,
        width,
        height,
    ]
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert _detection_bbox(server, detection_id) == [height - 4, 0, height, 8]


def test_detail_face_reads_the_turned_box_without_detecting(
    client, server, monkeypatch
):
    """Detail face answers the stored, turned box and never runs the detector."""
    picture_id = _upload(client)
    face_id = _seed_face(server, picture_id, [10, 5, 20, 15], [11, 6, 19, 14])
    assert _rotate(client, [picture_id], "cw").status_code == 200

    def no_detection(*_args, **_kwargs):
        raise AssertionError("Detail face ran face detection on a stored box")

    monkeypatch.setattr(server.vault._task_runner, "submit_and_wait", no_detection)
    resp = client.post(f"{API}/pictures/{picture_id}/faces/detail-boxes")
    assert resp.status_code == 200, resp.text
    (face,) = resp.json()["faces"]
    assert face["face_id"] == face_id
    assert face["bbox"] == _face_detail_bbox(server, face_id)
    assert face["detected"] is True


def test_applying_a_recorded_state_twice_is_a_no_op(client, server):
    """Idempotence - the property a stored delta could not have."""
    picture_id = _upload(client)
    assert _rotate(client, [picture_id], "ccw").status_code == 200
    before, _after = _recorded_state(server)
    image_root = server.vault.image_root

    def _apply(session):
        operation_log_service.apply_state_in_session(
            session, before, "undo an operation", image_root=image_root
        )
        session.commit()

    server.vault.db.run_task(_apply)
    once = _file_bytes(server, picture_id)
    assert read_orientation(_file_path(server, picture_id)) == 1

    server.vault.db.run_task(_apply)
    assert _file_bytes(server, picture_id) == once, (
        "a second application of the same recorded state must change nothing; a "
        "delta ('turned left') would have turned the picture a second time"
    )
    assert _picture_row(server, picture_id)["orientation"] == 1


def test_redo_turns_it_back(client, server):
    picture_id = _upload(client)
    assert _rotate(client, [picture_id], "cw").status_code == 200
    assert client.post(f"{API}/operations/undo").status_code == 200
    assert read_orientation(_file_path(server, picture_id)) == 1

    assert client.post(f"{API}/operations/redo").status_code == 200
    assert read_orientation(_file_path(server, picture_id)) == 6
    assert _picture_row(server, picture_id)["orientation"] == 6


def test_undo_of_a_rotate_on_a_locked_picture_is_refused(client, server):
    """The freeze lives at the restore sink; an empty-diff design would skip it."""
    picture_id = _upload(client)
    assert _rotate(client, [picture_id], "cw").status_code == 200
    _lock_picture(server, picture_id, name="frozen-rotate")

    resp = client.post(f"{API}/operations/undo")
    assert resp.status_code == 423, resp.text
    assert read_orientation(_file_path(server, picture_id)) == 6, (
        "a refused undo must not half-apply: the file stays as the rotate left it"
    )
    assert _operations(server)[0]["status"] == "applied"


def test_rotating_a_locked_picture_is_refused(client, server):
    picture_id = _upload(client)
    _lock_picture(server, picture_id, name="frozen-forward")

    resp = _rotate(client, [picture_id], "cw")
    assert resp.status_code == 423, resp.text
    assert read_orientation(_file_path(server, picture_id)) == 1
    assert _operations(server) == []


def test_a_rotate_refused_for_its_batch_leaves_the_file_unturned(client, server):
    """A rotate that may not join its batch is refused before the file is turned.

    A rollback restores the database row but not the file, so a refusal after
    the turn would leave the file and its recorded orientation disagreeing.
    """
    first, second, other = [_upload(client) for _ in range(3)]
    headers = {"X-Operation-Batch-Id": "cli-rotate-buried1"}
    body = {"picture_ids": [first], "direction": "cw"}
    assert (
        client.post(f"{API}/pictures/rotate", json=body, headers=headers).status_code
        == 200
    )
    assert _rotate(client, [other], "cw").status_code == 200

    body = {"picture_ids": [second], "direction": "cw"}
    resp = client.post(f"{API}/pictures/rotate", json=body, headers=headers)

    assert resp.status_code == 409, resp.text
    assert read_orientation(_file_path(server, second)) == 1
    assert _picture_row(server, second)["orientation"] == 1


# ---------------------------------------------------------------------------
# 3. Which pictures are eligible
# ---------------------------------------------------------------------------


def test_a_reference_folder_picture_is_reported_unsupported(client, server):
    """Someone else's file on a possibly read-only mount is never rewritten."""
    picture_id = _upload(client)

    def _attach(session):
        folder = ReferenceFolder(folder="/tmp/pixlstash-ref-rotate", label="ref")
        session.add(folder)
        session.commit()
        session.refresh(folder)
        picture = session.get(Picture, picture_id)
        picture.reference_folder_id = folder.id
        session.add(picture)
        session.commit()

    server.vault.db.run_task(_attach)

    resp = _rotate(client, [picture_id], "cw")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["unsupported_picture_ids"] == [picture_id]
    assert body["rotated_picture_ids"] == []
    assert body["batch_id"] is None
    assert read_orientation(_file_path(server, picture_id)) == 1
    assert _operations(server) == [], "a rotate that changed nothing records nothing"


def test_a_picture_whose_file_is_not_there_keeps_no_orientation(
    client, server, tmp_path
):
    """Its drive may only be unplugged, and the backfill reads the file once
    it is back only while the column is still empty."""
    picture_id = _upload(client)

    def _unplug(session):
        picture = session.get(Picture, picture_id)
        picture.file_path = str(tmp_path / "drive" / "gone.jpg")
        picture.orientation = None
        session.add(picture)
        session.commit()

    server.vault.db.run_task(_unplug)

    resp = _rotate(client, [picture_id], "cw")
    assert resp.status_code == 200, resp.text
    assert resp.json()["skipped_picture_ids"] == [picture_id]
    assert _picture_row(server, picture_id)["orientation"] is None


def test_a_file_that_comes_back_after_priming_is_not_turned(
    client, server, monkeypatch
):
    """Priming read no orientation, so the recorded state would give an undo
    nothing to write back."""
    picture_id = _upload(client)
    path = _file_path(server, picture_id)

    def _clear(session):
        picture = session.get(Picture, picture_id)
        picture.orientation = None
        session.add(picture)
        session.commit()

    server.vault.db.run_task(_clear)
    os.rename(path, path + ".away")
    run_recorded = operation_log_service.run_recorded_metadata_task

    def _drive_back(*args, **kwargs):
        os.rename(path + ".away", path)
        return run_recorded(*args, **kwargs)

    monkeypatch.setattr(
        operation_log_service, "run_recorded_metadata_task", _drive_back
    )

    resp = _rotate(client, [picture_id], "cw")
    assert resp.status_code == 200, resp.text
    assert resp.json()["skipped_picture_ids"] == [picture_id]
    assert read_orientation(path) == 1


def test_a_png_rotates_in_place_too(client, server):
    """The eXIf chunk path, and the IDAT bytes copied through untouched."""
    picture_id = _upload(client, fmt="PNG")
    original_pixels = Image.open(_file_path(server, picture_id)).tobytes()

    resp = _rotate(client, [picture_id], "180")
    assert resp.status_code == 200, resp.text
    assert resp.json()["rotated_picture_ids"] == [picture_id]
    assert read_orientation(_file_path(server, picture_id)) == 3
    assert Image.open(_file_path(server, picture_id)).tobytes() == original_pixels


def test_a_bad_direction_is_refused(client, server):
    picture_id = _upload(client)
    resp = _rotate(client, [picture_id], "sideways")
    assert resp.status_code == 400, resp.text
    assert _operations(server) == []


# ---------------------------------------------------------------------------
# 4. Cache version
# ---------------------------------------------------------------------------


def test_the_batch_thumbnail_endpoint_serves_a_version_carrying_the_orientation(
    client, server
):
    """Through the real endpoint, because the helper alone proves nothing.

    ``POST /pictures/thumbnails`` loads pictures with an explicit
    ``select_fields`` allowlist, and the rows outlive that session - so a field
    the handler reads but the allowlist omits is DEFERRED, and reading it raises
    ``DetachedInstanceError`` for every picture in the batch. ``getattr(pic, …,
    None)`` does not soften it: SQLAlchemy raises that, not ``AttributeError``.

    This shipped broken and was caught by hand, because the sibling test below
    calls ``thumbnail_cache_version`` inside a DB task on a session-bound row - it
    exercises the formula and never the endpoint that has to produce it. Assert
    on the response.
    """
    picture_id = _upload(client)

    def _set_dims(session):
        picture = session.get(Picture, picture_id)
        picture.thumbnail_width = 320
        picture.thumbnail_height = 240
        session.add(picture)
        session.commit()

    server.vault.db.run_task(_set_dims)

    def _thumbnail_url():
        resp = client.post(f"{API}/pictures/thumbnails", json={"ids": [picture_id]})
        assert resp.status_code == 200, resp.text
        entry = resp.json().get(str(picture_id))
        assert entry is not None, (
            f"the endpoint returned no entry for picture {picture_id}; a deferred "
            f"field read on a detached row is logged and swallowed per picture, "
            f"so the symptom is a missing entry rather than a 500"
        )
        return entry["thumbnail"]

    before = _thumbnail_url()
    assert "v=320x240" in before

    assert _rotate(client, [picture_id], "180").status_code == 200
    server.vault.db.run_task(_set_dims)  # a regenerated 180° bitmap is the same size

    assert _thumbnail_url() != before, (
        "the served URL must change after a 180° rotate, or the browser paints "
        "the pre-rotate bitmap from an identical URL for up to an hour"
    )


def test_a_180_rotate_changes_the_thumbnail_cache_version(client, server):
    """W and H are unchanged by a 180° turn, so the version needs the orientation.

    Thumbnails are served ``max-age=3600``. On dimensions alone the URL would be
    byte-identical after the rotate and the browser would paint the pre-rotate
    bitmap for up to an hour.

    This is the formula; the endpoint test above is the one that proves a client
    can actually obtain it.
    """
    picture_id = _upload(client)

    def _version(session):
        picture = session.get(Picture, picture_id)
        # Pin the dimensions so the comparison isolates the orientation: a
        # regenerated 180° thumbnail genuinely has the same width and height.
        picture.thumbnail_width = 320
        picture.thumbnail_height = 240
        session.add(picture)
        session.commit()
        return ImageUtils.thumbnail_cache_version(
            320, 240, picture.orientation, file_path=None
        )

    before = server.vault.db.run_task(_version)
    assert before == "320x240"

    assert _rotate(client, [picture_id], "180").status_code == 200
    after = server.vault.db.run_task(_version)
    assert after != before, (
        "a 180° rotate leaves the thumbnail's width and height unchanged, so the "
        "cache version must carry the orientation or the browser serves a stale "
        "bitmap from an identical URL"
    )
    assert after == "320x240o3"


def test_a_rotate_before_the_thumbnail_is_processed_changes_the_url(client, server):
    """A turn changes the served URL even while the bitmap's size is unknown.

    The rotate NULLs ``thumbnail_width`` / ``thumbnail_height`` until the
    sweep regenerates the bitmap, so the version falls back to ``"0"``. With the
    orientation dropped there, a picture not yet processed, or a second turn
    inside that window, kept the same URL and the grid painted the old bitmap
    (#2324's rotate spec, which runs with the sweep off, caught it).
    """
    picture_id = _upload(client)

    def _thumbnail_url():
        resp = client.post(f"{API}/pictures/thumbnails", json={"ids": [picture_id]})
        assert resp.status_code == 200, resp.text
        return resp.json()[str(picture_id)]["thumbnail"]

    first = _thumbnail_url()
    assert _rotate(client, [picture_id], "cw").status_code == 200
    second = _thumbnail_url()
    assert _rotate(client, [picture_id], "cw").status_code == 200
    third = _thumbnail_url()

    assert len({first, second, third}) == 3, (
        f"each turn must give the thumbnail a new URL, got {first}, {second}, {third}"
    )


def _statements_of_the_request(server, monkeypatch, send):
    """Send one request; return its response and the SQL its own reads ran.

    The shared server's sweeps read a new picture's faces too, embeddings and
    all, on task-runner threads and on the writer thread, so the engine sees
    more than this request. The request's thread is learned from the first
    call the route makes, and only that thread's statements are kept: every
    read of the batch route runs inline on it (``run_immediate_read_task``).
    The face-read assertion below fails if a read ever moves off it.
    """
    db = server.vault.db
    request_threads = set()
    statements = []
    scope_lookup = _thumbnails.fetch_scope_allowed_picture_ids

    def _learning_scope_lookup(*args, **kwargs):
        request_threads.add(threading.current_thread())
        return scope_lookup(*args, **kwargs)

    def _record(_conn, _cursor, statement, _parameters, _context, _executemany):
        if threading.current_thread() in request_threads:
            statements.append(" ".join(statement.split()))

    monkeypatch.setattr(
        _thumbnails, "fetch_scope_allowed_picture_ids", _learning_scope_lookup
    )
    event.listen(db._engine, "before_cursor_execute", _record)
    try:
        response = send()
    finally:
        event.remove(db._engine, "before_cursor_execute", _record)
    return response, statements


def test_batch_thumbnail_metadata_omits_face_features(client, server, monkeypatch):
    """The overlay batch reads the face columns it sends, and not the embedding.

    Every face row carries its embedding (``features``, 2 KiB), and an overlay
    entry sends none of it: the id, the box mapped into bitmap space, the
    character and the frame. A grid page asks for a few hundred thumbnails at
    once, so loading whole face rows read every embedding on the page only to
    drop it.

    The entries are asserted whole because a column projection fails quietly
    here: a face column the overlay reads but the projection leaves out raises
    on the detached row, the box read swallows that, and the face is simply
    missing from the response.
    """
    picture_id = _upload(client)
    stand_in_embedding = bytes(range(256)) * 8  # the size of a real one

    def _seed(session):
        picture = session.get(Picture, picture_id)
        # A 2x bitmap, so a mapped box differs from the stored one.
        picture.thumbnail_width = picture.width * 2
        picture.thumbnail_height = picture.height * 2
        character = Character(name="test-character")
        session.add(character)
        session.flush()
        # Ids and (frame_index, face_index) both ascend: two indexes on `face`
        # lead with picture_id and either may serve the read, so the order the
        # list comparison below expects is the same under both.
        faces = [
            Face(
                picture_id=picture_id,
                frame_index=0,
                face_index=0,
                bbox=[2, 2, 6, 4],
                character_id=character.id,
                features=stand_in_embedding,
                # The current pack: any other makes the model-refresh sweep
                # re-detect this picture and delete the face as undetected.
                model_pack=DEFAULT_MODEL_PACK,
            ),
            # A later video frame's face, with no embedding and no character.
            Face(
                picture_id=picture_id, frame_index=2, face_index=0, bbox=[8, 4, 12, 10]
            ),
            # A row with no box is never an overlay. Its own frame, so it cannot
            # collide with the no-face row the extraction sweep may add.
            Face(picture_id=picture_id, frame_index=5, face_index=-1, bbox=None),
        ]
        for face in faces:
            session.add(face)
            session.flush()
        detection = Detection(
            picture_id=picture_id, bbox=[1, 1, 3, 3], label="cat", score=0.9
        )
        session.add(detection)
        session.flush()
        seeded = ([face.id for face in faces], detection.id, character.id)
        session.commit()
        return seeded

    face_ids, detection_id, character_id = server.vault.db.run_task(_seed)
    embedded_id, video_frame_id, _no_box_id = face_ids

    response, statements = _statements_of_the_request(
        server,
        monkeypatch,
        lambda: client.post(f"{API}/pictures/thumbnails", json={"ids": [picture_id]}),
    )
    assert response.status_code == 200, response.text
    entry = response.json()[str(picture_id)]
    assert entry["faces"] == [
        {
            "id": embedded_id,
            "bbox": [4, 4, 12, 8],
            "character_id": character_id,
            "character_name": "test-character",
            "frame_index": 0,
        },
        {
            "id": video_frame_id,
            "bbox": [16, 8, 24, 20],
            "character_id": None,
            "character_name": None,
            "frame_index": 2,
        },
    ]
    assert entry["detections"] == [
        {
            "id": detection_id,
            "bbox": [2, 2, 6, 6],
            "label": "cat",
            "score": 0.9,
            "frame_index": 0,
        }
    ]

    assert any(" FROM face " in f"{statement} " for statement in statements), (
        f"the capture never saw the request read its faces: {statements}"
    )
    embedding_reads = [s for s in statements if "face.features" in s]
    assert embedding_reads == [], (
        f"the overlay batch loaded the face embeddings it never sends: {embedding_reads}"
    )


def test_the_thumbnail_route_regenerates_a_turned_bitmap_on_the_next_request(
    client, server
):
    """The stored bitmap is stale the moment the file is turned, so serve a new one.

    ``apply_orientation`` NULLs the dimensions to re-queue ``ThumbnailGenerationTask``
    and leaves the ``_thumb.webp`` on disk. Until that sweep lands, ``GET
    /pictures/thumbnails/{id}.webp`` used to hand the pre-rotate bitmap back -
    its source-newer-than-thumbnail check ran only for reference-folder
    pictures - and the grid painted the photo the wrong way round, correcting
    itself later when the sweep announced. This module has that sweep detached
    (``_REGENERATION_FINDERS``), so a bitmap that comes back turned can only
    have been rebuilt by the route.

    The 64x48 source thumbnails to a landscape bitmap; a quarter turn makes it
    portrait, which is the cheapest thing to assert on the response bytes.
    """
    picture_id = _upload(client)

    def _served_size():
        resp = client.get(f"{API}/pictures/thumbnails/{picture_id}.webp")
        assert resp.status_code == 200, resp.text
        with Image.open(io.BytesIO(resp.content)) as bitmap:
            return bitmap.size

    before_w, before_h = _served_size()
    assert before_w > before_h, "expected the 64x48 source to thumbnail landscape"

    assert _rotate(client, [picture_id], "cw").status_code == 200

    after_w, after_h = _served_size()
    assert after_w < after_h, (
        f"the thumbnail route served {after_w}x{after_h} after a quarter turn - "
        f"the pre-rotate bitmap. The grid paints that until the background sweep "
        f"gets round to the picture, which is the wrong-then-right refresh."
    )


def test_the_thumbnail_route_keeps_no_lock_for_a_build_that_has_finished(
    client, server
):
    """A build's lock leaves the route's lock map once no request holds it."""
    clear = server._clear_thumbnail_runtime_cache
    locks = closure_vars(clear)["thumbnail_generation_locks"]
    picture_ids = [_upload(client) for _ in range(3)]
    for picture_id in picture_ids:
        row = _picture_row(server, picture_id)
        os.remove(
            ImageUtils.get_thumbnail_path(server.vault.image_root, row["file_path"])
        )
        resp = client.get(f"{API}/pictures/thumbnails/{picture_id}.webp")
        assert resp.status_code == 200, resp.text

    gc.collect()
    assert [i for i in picture_ids if i in locks] == []


def test_a_rotated_png_is_SERVED_turned_because_no_browser_turns_it(client, server):
    """The bug that made the whole feature look broken on a ComfyUI library.

    An in-place rotate writes the EXIF tag and leaves the pixels, which is only
    correct where the renderer applies the tag. Measured 2026-08-18 by writing a
    tag with `write_orientation` and reading `naturalWidth`/`naturalHeight`
    back: Chromium 148 and Firefox 150 both apply it for JPEG and both IGNORE it
    for PNG, exactly as they ignore WebP's. So a rotated PNG showed a turned
    thumbnail beside an unturned full view - and around five-sixths of a ComfyUI
    library is PNG.

    The fix is in the media route, so the assertion has to be on the RESPONSE
    BYTES rather than on the file or the column: those are both correct either
    way, which is precisely why nothing caught this. A landscape source served
    portrait is the whole claim.

    JPEG is the control in the sibling test below: it must keep streaming
    untouched, because turning it here as well would turn it twice on screen.
    """
    picture_id = _upload(client, fmt="PNG", size=(64, 48))

    def _served_size():
        resp = client.get(f"{API}/pictures/{picture_id}.png")
        assert resp.status_code == 200, resp.text
        with Image.open(io.BytesIO(resp.content)) as served:
            return served.size

    assert _served_size() == (64, 48)

    assert _rotate(client, [picture_id], "cw").status_code == 200

    assert _served_size() == (48, 64), (
        "the media route served the PNG unturned. No browser applies a PNG's "
        "eXIf orientation, so this response is the only thing that can turn it "
        " - the lightbox shows these bytes beside an already-turned thumbnail"
    )


def test_a_rotated_jpeg_is_still_streamed_untouched(client, server):
    """The control, and the reason `BROWSER_ORIENTED_FORMATS` is not just empty.

    The browser DOES apply a JPEG's orientation, so transposing it server-side
    as well would turn it twice on screen. The bytes must come back with their
    stored (unturned) dimensions and their orientation tag intact.
    """
    picture_id = _upload(client, fmt="JPEG", size=(64, 48))
    assert _rotate(client, [picture_id], "cw").status_code == 200

    resp = client.get(f"{API}/pictures/{picture_id}.jpeg")
    assert resp.status_code == 200, resp.text
    with Image.open(io.BytesIO(resp.content)) as served:
        assert served.size == (64, 48), (
            "the JPEG came back transposed; the browser will turn it again"
        )
        assert served.getexif().get(0x0112) == 6, (
            "the orientation tag was stripped, so the browser has nothing to "
            "apply and the picture renders flat"
        )


def test_a_served_rotated_png_keeps_its_comfyui_provenance(client, server):
    """A re-encode drops PNG text chunks, and this response is what gets saved.

    `workflow` / `prompt` are how this library recovers a picture's graph, and
    "Save image as" in the lightbox hands the user exactly these bytes. Losing
    them would be a worse bug than the unturned view this branch fixes.
    """
    _counter[0] += 1
    image = Image.new("RGB", (64, 48), color=(11, 22, 33))
    info = PngInfo()
    info.add_text("workflow", '{"nodes": []}')
    buf = io.BytesIO()
    image.save(buf, format="PNG", pnginfo=info)
    result = upload_pictures_and_wait(
        client, [("file", ("provenance.png", buf.getvalue(), "image/png"))]
    )
    picture_id = result["results"][0]["picture_id"]

    assert _rotate(client, [picture_id], "ccw").status_code == 200

    resp = client.get(f"{API}/pictures/{picture_id}.png")
    assert resp.status_code == 200, resp.text
    with Image.open(io.BytesIO(resp.content)) as served:
        assert served.size == (48, 64), "expected the turned render"
        assert served.text.get("workflow") == '{"nodes": []}', (
            "the transposing render dropped the PNG text chunks, so a saved "
            "copy of a rotated picture loses its ComfyUI graph"
        )


def test_a_served_png_turned_by_its_xmp_carries_the_xmp_without_the_turn(
    client, server
):
    _counter[0] += 1
    image = Image.new("RGB", (64, 48), color=(_counter[0] * 7 % 256, 99, 21))
    info = PngInfo()
    info.add_itxt(
        "XML:com.adobe.xmp",
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:tiff="http://ns.adobe.com/tiff/1.0/" tiff:Orientation="6">'
        "<dc:description>a cat</dc:description></rdf:Description></rdf:RDF>"
        "</x:xmpmeta>",
        lang="x-default",
        tkey="XMP",
    )
    buf = io.BytesIO()
    image.save(buf, format="PNG", pnginfo=info)
    result = upload_pictures_and_wait(
        client, [("file", ("xmp-turned.png", buf.getvalue(), "image/png"))]
    )
    picture_id = result["results"][0]["picture_id"]

    resp = client.get(f"{API}/pictures/{picture_id}.png")
    assert resp.status_code == 200, resp.text
    with Image.open(io.BytesIO(resp.content)) as served:
        served.load()
        assert served.size == (48, 64), "expected the turned render"
        assert served.getexif().get(0x0112) is None
        xmp = served.info["XML:com.adobe.xmp"]
        assert "a cat" in xmp
        assert isinstance(xmp, PngImagePlugin.iTXt), "expected an iTXt chunk"
        assert (xmp.lang, xmp.tkey) == ("x-default", "XMP")


def test_a_served_png_turned_by_a_text_exif_chunk_keeps_that_exif(client, server):
    """Pillow hands a tEXt chunk keyed ``exif`` over as bytes, not text."""
    _counter[0] += 1
    image = Image.new("RGB", (64, 48), color=(_counter[0] * 7 % 256, 44, 55))
    exif = Image.Exif()
    exif[0x0112] = 6
    exif[0x0110] = "PixlCam 9000"  # Model
    info = PngInfo()
    info.add_text("exif", exif.tobytes())
    buf = io.BytesIO()
    image.save(buf, format="PNG", pnginfo=info)
    result = upload_pictures_and_wait(
        client, [("file", ("exif-text.png", buf.getvalue(), "image/png"))]
    )
    picture_id = result["results"][0]["picture_id"]

    resp = client.get(f"{API}/pictures/{picture_id}.png")
    assert resp.status_code == 200, resp.text
    with Image.open(io.BytesIO(resp.content)) as served:
        served.load()
        assert served.size == (48, 64), "expected the turned render"
        assert served.getexif().get(0x0110) == "PixlCam 9000"
        assert served.getexif().get(0x0112, 1) == 1, (
            "the served copy kept the orientation it was turned by"
        )


def test_a_served_png_whose_exif_does_not_write_back_is_served_turned(client, server):
    """Pillow parses the block but raises when it writes the turned one back.
    The orientation in the XMP has to go as well, or a viewer reads it there."""
    _counter[0] += 1
    image = Image.new("RGB", (64, 48), color=(_counter[0] * 7 % 256, 66, 77))
    raw = exif_that_does_not_write_back(6)
    info = PngInfo()
    info.add_text("Raw profile type exif", f"\nexif\n{len(raw):8}\n{raw.hex()}\n")
    info.add_itxt(
        "XML:com.adobe.xmp",
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description xmlns:tiff="http://ns.adobe.com/tiff/1.0/" '
        'tiff:Orientation="6"/></rdf:RDF></x:xmpmeta>',
    )
    buf = io.BytesIO()
    image.save(buf, format="PNG", pnginfo=info)
    result = upload_pictures_and_wait(
        client, [("file", ("exif-no-write-back.png", buf.getvalue(), "image/png"))]
    )
    picture_id = result["results"][0]["picture_id"]

    resp = client.get(f"{API}/pictures/{picture_id}.png")
    assert resp.status_code == 200, resp.text
    with Image.open(io.BytesIO(resp.content)) as served:
        served.load()
        assert served.size == (48, 64), "expected the turned render"
        assert served.getexif().get(0x0112, 1) == 1, (
            "the served copy kept the orientation it was turned by"
        )


def test_the_grid_projection_carries_the_orientation(client, server):
    """The lightbox's cache-buster is built from a grid row, so it has to be in one.

    ``mediaVersion`` (frontend/src/utils/media.js) keys the full-size media
    URL's ``?v=`` on the orientation, and the grid's ``prefetchFullImage`` and
    the lightbox's neighbour preloads build that URL from the same row. Drop the
    field from ``Picture.grid_fields()`` - or from ``GridPicture``, which SILENTLY
    strips anything it does not declare - and all three go back to agreeing on
    one unchanging URL, so a turned picture opens on the prefetched pre-rotate
    bytes.
    """
    picture_id = _upload(client)

    def _grid_row():
        resp = client.get(f"{API}/pictures", params={"fields": "grid"})
        assert resp.status_code == 200, resp.text
        rows = [row for row in resp.json() if row["id"] == picture_id]
        assert rows, f"picture {picture_id} is not in the grid listing"
        return rows[0]

    assert "orientation" in _grid_row(), (
        "the grid projection dropped `orientation`; GridPicture drops any key it "
        "does not declare, so this fails silently at the response model too"
    )

    assert _rotate(client, [picture_id], "cw").status_code == 200
    assert _grid_row()["orientation"] == 6


def test_a_listing_asked_for_size_and_models_returns_them(client, server):
    """The stats rail reads several pictures' size and models this way (#2161).

    ``GridPicture`` drops every key it does not declare, so a projection that
    names a column the model lacks comes back without it and the rail's Total
    size and Models rows silently go missing.
    """
    picture_id = _upload(client)
    resp = client.get(
        f"{API}/pictures",
        params=[("id", picture_id), ("fields", "id,size_bytes,comfyui_models")],
    )
    assert resp.status_code == 200, resp.text
    rows = [row for row in resp.json() if row["id"] == picture_id]
    assert rows, f"picture {picture_id} is not in the listing"
    stored = _picture_row(server, picture_id)["size_bytes"]
    assert stored and rows[0]["size_bytes"] == stored
    assert "comfyui_models" in rows[0]

    # The grid projection does not carry them.
    grid = client.get(f"{API}/pictures", params={"fields": "grid"})
    assert grid.status_code == 200, grid.text
    grid_row = next(row for row in grid.json() if row["id"] == picture_id)
    assert grid_row.get("size_bytes") is None


# ---------------------------------------------------------------------------
# 5. Concurrency
# ---------------------------------------------------------------------------


def test_two_concurrent_rotates_do_not_lose_one(client, server):
    """The current orientation is read on the DB queue, not in the handler.

    Read in the handler, two clockwise rotates arriving together would both see
    1, both write 6, and one turn would vanish. Read inside the recorded task -
    which the DB queue serialises - the second sees 6 and writes 3.
    """
    picture_id = _upload(client)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            future.result()
            for future in [
                pool.submit(_rotate, client, [picture_id], "cw") for _ in range(2)
            ]
        ]
    assert [resp.status_code for resp in results] == [200, 200]
    assert all(resp.json()["rotated_picture_ids"] == [picture_id] for resp in results)

    assert read_orientation(_file_path(server, picture_id)) == 3, (
        "two clockwise quarter turns must compose: 1 -> 6 -> 3"
    )
    assert _picture_row(server, picture_id)["orientation"] == 3
    assert len(_operations(server, op_type="pictures.rotate")) == 2


# ---------------------------------------------------------------------------
# 6. Authorization, both directions
# ---------------------------------------------------------------------------


def _shared_set(client, server, picture_ids, name):
    """Create a picture set holding ``picture_ids`` and return its id."""
    set_id = client.post(f"{API}/picture_sets", json={"name": name}).json()[
        "picture_set"
    ]["id"]

    def _add(session):
        for picture_id in picture_ids:
            session.add(PictureSetMember(set_id=set_id, picture_id=picture_id))
        session.commit()

    server.vault.db.run_task(_add)
    return set_id


def _mint_read_token(client, set_id):
    minted = client.post(
        f"{API}/users/me/token",
        json={
            "description": "set read",
            "scope": "READ",
            "resource_type": "picture_set",
            "resource_id": set_id,
        },
    )
    assert minted.status_code == 200, minted.text
    return minted.json()["token"]


def _forge_write_token(server, set_id):
    """Mint a *write-enabled* picture-set-scoped token by writing the hub row.

    ``create_token`` refuses any scope but ``ALL``/``READ``, so a write-enabled
    resource-scoped token has no mint path through the API today - the shape is
    nonetheless fully honoured downstream, and it is the principal this route's
    ``PICTURE_SCOPED`` declaration exists for. The auth middleware builds a
    ``TokenScope`` for **every** non-``ALL`` scope and admits a non-GET only for
    a scope in ``auth.WRITE_ENABLED_SCOPES``, and ``enforce_picture_scope`` reads
    ``resource_type``/``resource_id`` and never ``scope`` - so this row exercises
    exactly the "write-enabled, and does the grant reach the picture" path the
    gate is being asked to decide. Forged rather than minted for the same reason
    ``tests/test_snapshots_auth.py`` forges: the row is the thing under test.

    **The write-ness is now declared rather than accidental (issue #962).** The
    middleware used to refuse a non-GET only when ``scope == "READ"``, so this
    forged ``"WRITE"`` reached the route by skipping a comparison rather than by
    satisfying one. It now keys on ``auth.WRITE_ENABLED_SCOPES``, which names
    ``"WRITE"`` for exactly this shape; an unrecognised scope is refused. So
    this row still writes, and it does so because something says it may.
    """
    token_value = secrets.token_urlsafe(32)

    def _add(session):
        owner = session.exec(select(User)).first()
        assert owner is not None, "owner user must exist for the token to match"
        session.add(
            UserToken(
                user_id=owner.id,
                library_uuid=server._active_library_uuid(),
                token_hash=bcrypt.hash(token_value),
                token_prefix=token_value[:8],
                created_at=datetime.now(timezone.utc),
                description="write-enabled picture-set token (test only)",
                scope="WRITE",
                resource_type="picture_set",
                resource_id=set_id,
            )
        )
        session.commit()

    server.hub_engine.run_task(_add)
    return token_value


def _as(server, token):
    """A client that presents ``token`` as a bearer credential."""
    scoped = TestClient(server.api)
    scoped.headers["Authorization"] = f"Bearer {token}"
    return scoped


def test_a_write_enabled_grant_that_reaches_the_picture_can_rotate_it(client, server):
    """The positive the PICTURE_SCOPED declaration exists for.

    The in-place write is a metadata-only orientation splice - pixels byte for
    byte identical, exactly reversible, refused at the sink for a reference
    folder - so a write-enabled grant that already reaches the picture is
    entitled to it, the same as every other per-picture mutation here.
    """
    picture_id = _upload(client)
    set_id = _shared_set(client, server, [picture_id], "write-grant")
    scoped = _as(server, _forge_write_token(server, set_id))

    resp = scoped.post(
        f"{API}/pictures/rotate",
        json={"picture_ids": [picture_id], "direction": "cw"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["rotated_picture_ids"] == [picture_id]
    assert read_orientation(_file_path(server, picture_id)) == 6, (
        "the grant covers this picture, so the orientation must actually change"
    )
    assert _picture_row(server, picture_id)["orientation"] == 6


def test_a_write_enabled_grant_that_excludes_the_picture_is_refused_by_the_gate(
    client, server
):
    """The gate's negative: write-enabled, but this picture is not in the grant."""
    granted_id = _upload(client)
    outside_id = _upload(client)
    set_id = _shared_set(client, server, [granted_id], "write-grant-partial")
    scoped = _as(server, _forge_write_token(server, set_id))

    # Positive control: the credential works and the route resolves, so the 403
    # below is a membership refusal and not a dead path or a bad token. The
    # middleware runs ahead of routing and answers a nonexistent path with the
    # same 403, which is what this control rules out.
    allowed = scoped.post(
        f"{API}/pictures/rotate",
        json={"picture_ids": [granted_id], "direction": "cw"},
    )
    assert allowed.status_code == 200, allowed.text

    refused = scoped.post(
        f"{API}/pictures/rotate",
        json={"picture_ids": [outside_id], "direction": "cw"},
    )
    assert refused.status_code == 403, refused.text
    assert read_orientation(_file_path(server, outside_id)) == 1, (
        "a refused rotate must not touch the file"
    )
    assert _picture_row(server, outside_id)["orientation"] == 1


def test_a_mixed_batch_is_refused_whole_and_rotates_neither(client, server):
    """One out-of-scope id poisons the whole batch - no partial application.

    The gate resolves ``picture_ids`` element by element and raises on the first
    id outside the grant, *before* the handler body runs, so there is no window
    in which the in-scope picture is already turned. A partial application here
    would be a bug: the caller's next retry would turn it a second time.
    """
    granted_id = _upload(client)
    outside_id = _upload(client)
    set_id = _shared_set(client, server, [granted_id], "write-grant-mixed")
    scoped = _as(server, _forge_write_token(server, set_id))

    refused = scoped.post(
        f"{API}/pictures/rotate",
        json={"picture_ids": [granted_id, outside_id], "direction": "cw"},
    )
    assert refused.status_code == 403, refused.text
    assert read_orientation(_file_path(server, granted_id)) == 1, (
        "the in-scope picture must NOT have been rotated: a mixed batch is "
        "refused as a whole, never partially applied"
    )
    assert read_orientation(_file_path(server, outside_id)) == 1
    assert _operations(server) == [], "a wholly refused batch records nothing"

    # And the order of the ids does not decide it.
    refused_reversed = scoped.post(
        f"{API}/pictures/rotate",
        json={"picture_ids": [outside_id, granted_id], "direction": "cw"},
    )
    assert refused_reversed.status_code == 403, refused_reversed.text
    assert read_orientation(_file_path(server, granted_id)) == 1
    assert _operations(server) == []


def test_a_read_only_token_is_refused_by_the_middleware_not_the_gate(client, server):
    """The other layer: READ tokens never reach the gate on this route.

    ``POST /pictures/rotate`` is deliberately absent from
    ``READ_SAFE_POST_PATHS``, so the auth middleware refuses a READ token's POST
    before routing. That is what makes *write-enabled* the operative condition
    and leaves the gate to answer only *does this grant reach this picture*. The
    ``"Token is read-only"`` body is how the two refusals are told apart - the
    gate's says "not authorised to access this picture".
    """
    picture_id = _upload(client)
    set_id = _shared_set(client, server, [picture_id], "read-only-share")
    token = _mint_read_token(client, set_id)
    scoped = _as(server, token)

    # Positive control: the credential is live and the picture is in its grant,
    # so the refusal below is about the *method*, not a dead path or a bad token.
    reachable = scoped.get(f"{API}/pictures/{picture_id}/metadata")
    assert reachable.status_code == 200, reachable.text

    refused = scoped.post(
        f"{API}/pictures/rotate",
        json={"picture_ids": [picture_id], "direction": "cw"},
    )
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"] == "Token is read-only", (
        "the READ refusal must come from the auth middleware's non-GET block, "
        "not from the gate - if this ever reads as a membership refusal the "
        "route has been added to READ_SAFE_POST_PATHS"
    )

    # The ?token= query-param path bypasses the header and must refuse identically.
    refused_query = TestClient(server.api).post(
        f"{API}/pictures/rotate",
        params={"token": token},
        json={"picture_ids": [picture_id], "direction": "cw"},
    )
    assert refused_query.status_code == 403, refused_query.text
    assert refused_query.json()["detail"] == "Token is read-only"

    assert read_orientation(_file_path(server, picture_id)) == 1
    assert _operations(server) == []


def test_the_owner_is_not_over_blocked(client, server):
    """Over-blocking is its own regression; the owner path stays open."""
    picture_id = _upload(client)
    assert _rotate(client, [picture_id], "cw").status_code == 200
    assert read_orientation(_file_path(server, picture_id)) == 6


@contextmanager
def _captured_notifications(server):
    """Collect the picture-change events the vault broadcasts inside the block."""
    emitted: list[dict] = []
    real_notify = server.vault.notify

    def _capture(event_type, data=None):
        if isinstance(data, dict) and "change_kind" in data:
            emitted.append({"event": event_type, **data})
        return real_notify(event_type, data)

    server.vault.notify = _capture
    try:
        yield emitted
    finally:
        server.vault.notify = real_notify


def _assert_announced_a_turn(emitted, picture_id, what):
    announcements = [
        event
        for event in emitted
        if picture_id in (event.get("picture_ids") or [])
        and event.get("change_kind") == "updated"
    ]
    assert announcements, f"the {what} announced nothing about the rotated picture"
    fields = [set(event.get("fields") or []) for event in announcements]
    assert any("pixels" in names for names in fields), (
        f"a {what} must name `pixels`, or a receiving client refreshes the "
        "card's metadata and goes on painting the pre-rotate thumbnail"
    )
    # `orientation` is what separates a turn from the three byte rewrites that
    # turn nothing (the thumbnail regeneration task, the layout move route and
    # its task). Only a turn redefines the coordinate space the face and object
    # boxes are drawn in, drops the text, and moves the `?v=o<n>` the lightbox
    # builds its <img> from - so a client that cannot tell them apart either
    # re-reads all of that for every background batch or none of it for a turn.
    assert any("orientation" in names for names in fields), (
        f"a {what} must name `orientation` as well, or the client cannot tell "
        "it from a thumbnail regeneration that rewrote the same bytes"
    )


def test_undo_announces_a_turn(client, server):
    """A bare ``updated`` leaves the grid painting the pre-rotate bitmap.

    A rotate rewrites the FILE, so the card's thumbnail URL changes - and that
    URL comes from the batch-thumbnail endpoint, never from
    ``GET /pictures/{id}/metadata``. The client's targeted refresh re-reads
    metadata, so without the field being named it repaints the same stale tile
    and the undo looks like it did nothing.
    """
    picture_id = _upload(client)
    assert _rotate(client, [picture_id], "cw").status_code == 200

    with _captured_notifications(server) as emitted:
        assert client.post(f"{API}/operations/undo").status_code == 200

    _assert_announced_a_turn(emitted, picture_id, "orientation restore")


def test_the_rotate_itself_announces_a_turn(client, server):
    """The forward rotate names the fields for the same reason its undo does.

    The client that *issued* the rotate refreshes its own card and its own open
    lightbox, so this event is for everybody else: another tab, and any surface
    that only learns of the turn over the socket. A bare ``updated`` sends them
    to ``GET /pictures/{id}/metadata``, which carries no thumbnail URL and no
    reason to rebuild the lightbox's ``?v=o<n>`` - so the picture stays the way
    it was until the view is reloaded.
    """
    picture_id = _upload(client)

    with _captured_notifications(server) as emitted:
        assert _rotate(client, [picture_id], "cw").status_code == 200

    _assert_announced_a_turn(emitted, picture_id, "rotate")
