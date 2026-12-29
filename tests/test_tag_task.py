import errno
import os
import threading
import time
from types import SimpleNamespace

import pytest

from sqlalchemy import event
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel, Session, create_engine, select

from pixlstash.db_models.face import Face
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.tag import Tag
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.inference.model_lifecycle import ModelLifecycleManager
from pixlstash.inference.workflows.tagging import TaggingWorkflow
from pixlstash.tagger_plugins.pixlstash_tagger import (
    CENTRE_CROP_TAG_WHITELIST,
    FACE_QUALITY_CROP_TAGS,
    PixlStashTaggerPlugin,
    QUALITY_CROP_TAG_WHITELIST,
)
from pixlstash.task_runner import TaskCancelledError
from pixlstash.tasks import missing_tag_finder
from pixlstash.tasks.missing_tag_finder import MissingTagFinder
from pixlstash.tasks.tag_task import TagTask
from pixlstash.utils.tag_reset_registry import TagResetRegistry
from pixlstash.utils.unprocessable_image_registry import UnprocessableImageRegistry
from tests.utils import named_pipe


def test_centre_crop_whitelist_excludes_face_tags():
    """The faceless centre-crop fallback must not own face-specific anomaly tags.

    A centre crop has no face, so 'malformed teeth' / 'flux chin' judged from it
    would be meaningless; those stay owned by the face crop only.
    """
    # Face tags are a real subset of the full whitelist.
    assert FACE_QUALITY_CROP_TAGS
    assert FACE_QUALITY_CROP_TAGS <= QUALITY_CROP_TAG_WHITELIST
    # The centre whitelist is exactly the non-face high-res quality tags.
    assert (
        CENTRE_CROP_TAG_WHITELIST == QUALITY_CROP_TAG_WHITELIST - FACE_QUALITY_CROP_TAGS
    )
    assert {"malformed teeth", "malformed eyes", "flux chin"} <= FACE_QUALITY_CROP_TAGS
    assert not (FACE_QUALITY_CROP_TAGS & CENTRE_CROP_TAG_WHITELIST)
    # The general image-quality tags survive in the centre whitelist.
    assert "blocky" in CENTRE_CROP_TAG_WHITELIST


def _make_engine(tmp_path):
    db_path = tmp_path / "tag-task.db"
    engine = create_engine(f"sqlite:///{db_path}", echo=False, poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    SQLModel.metadata.create_all(engine)
    return engine


def test_add_tags_bulk_skips_missing_picture_ids(tmp_path):
    engine = _make_engine(tmp_path)

    with Session(engine) as session:
        picture = Picture(file_path="existing-picture.jpg")
        session.add(picture)
        session.commit()
        session.refresh(picture)

        updates = [
            {"pic_id": picture.id, "tags": ["jewelry"]},
            {"pic_id": picture.id + 9999, "tags": ["face"]},
        ]

        updated_ids = TagTask._add_tags_bulk(session, updates)

        assert updated_ids == [picture.id]

        saved_tags = session.exec(
            select(Tag.tag).where(Tag.picture_id == picture.id)
        ).all()
        assert set(saved_tags) == {"jewelry"}

        all_tag_rows = session.exec(select(Tag)).all()
        assert len(all_tag_rows) == 1


def test_add_tags_bulk_honours_human_labels(tmp_path):
    """The tagger must not drop a human-confirmed tag nor re-apply a rejected one.

    Regression for the Lightbox re-tag bug: a manually-confirmed 'watermark'
    (POS, outside the model vocabulary) vanished after a regenerate because the
    fresh tagger pass rewrote the Tag table from model output alone.
    """
    engine = _make_engine(tmp_path)

    with Session(engine) as session:
        picture = Picture(file_path="p.jpg")
        session.add(picture)
        session.commit()
        session.refresh(picture)

        # Durable human supervision: 'watermark' accepted, 'blurry' rejected.
        session.add(
            TagPrediction(
                picture_id=picture.id,
                tag="watermark",
                confidence=1.0,
                model_version="manual",
                status="CONFIRMED",
                label_state="POS",
                label_source="human",
            )
        )
        session.add(
            TagPrediction(
                picture_id=picture.id,
                tag="blurry",
                confidence=0.0,
                model_version="manual",
                status="REJECTED",
                label_state="NEG",
                label_source="human",
            )
        )
        session.commit()

        # The fresh model pass emits neither 'watermark' nor honours the rejection.
        updated_ids = TagTask._add_tags_bulk(
            session, [{"pic_id": picture.id, "tags": ["woman", "blurry"]}]
        )

        assert updated_ids == [picture.id]
        saved_tags = set(
            session.exec(select(Tag.tag).where(Tag.picture_id == picture.id)).all()
        )
        # 'watermark' is kept (human POS), 'blurry' is dropped (human NEG).
        assert saved_tags == {"woman", "watermark"}


# --- Unprocessable-registry gating (PR #750 review blockers) -----------------


class _FakeDb:
    """Minimal stand-in for the vault database `_load_pic` and marking need."""

    def __init__(self, image_root, registry=None):
        self.image_root = image_root
        self.unprocessable_images = (
            registry if registry is not None else UnprocessableImageRegistry()
        )


class _RecordingRegistry:
    def __init__(self):
        self.marked = []

    def mark_unprocessable(self, picture_id, file_path, *, reason="", error=None):
        self.marked.append((picture_id, file_path, reason))
        return True

    def mark_unreachable(self, picture_id, file_path, *, reason=""):
        return False


def _task_for(db):
    task = TagTask.__new__(TagTask)
    task._db = db
    return task


def test_a_corrupt_file_is_marked_unprocessable(tmp_path):
    """The positive direction: bytes readable, no decoder can make sense of them."""
    bad = tmp_path / "corrupt.png"
    bad.write_bytes(b"this is definitely not a PNG")
    registry = _RecordingRegistry()
    task = _task_for(_FakeDb(str(tmp_path), registry))
    pic = Picture(id=1, file_path=str(bad))

    file_path, img, read_error = task._load_pic(pic)

    assert img is None
    assert read_error is None
    task._mark_unprocessable(pic, file_path, read_error)
    assert registry.marked == [
        (1, str(bad), "tag source could not be decoded"),
    ]


def test_a_transient_load_error_is_handed_back_without_the_fallback(
    tmp_path, monkeypatch
):
    """The negative direction, and the one that matters.

    A mark suppresses the picture for EVERY batch finder until the file changes,
    so an EMFILE while the preload pool holds handles goes to the registry,
    which reads a good picture again rather than marking it at once.
    """
    import errno

    from PIL import Image as PILImage

    good = tmp_path / "good.png"
    PILImage.new("RGB", (8, 8), "red").save(good)

    def _emfile(*_args, **_kwargs):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(PILImage, "open", _emfile)
    # The shared fallback loader would hit the same wall; it must not be reached.
    monkeypatch.setattr(
        "pixlstash.tasks.tag_task.ImageUtils.load_image_or_video",
        lambda *_a, **_k: pytest.fail("transient error must not reach the fallback"),
    )
    task = _task_for(_FakeDb(str(tmp_path), _RecordingRegistry()))

    _file_path, img, read_error = task._load_pic(Picture(id=2, file_path=str(good)))

    assert img is None
    assert read_error.errno == errno.EMFILE


def test_a_mislabelled_video_is_loaded_not_suppressed(tmp_path, monkeypatch):
    """A real video named `.png` is decodable by every other pipeline (#750 B3).

    The tag path must not be stricter than the pipelines its mark suppresses, so
    a PIL failure falls back to the shared loader before concluding anything.
    """
    import numpy as np

    lying = tmp_path / "clip.png"
    lying.write_bytes(b"\x00\x00\x00\x18ftypmp42 not really a png")
    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    monkeypatch.setattr(
        "pixlstash.tasks.tag_task.ImageUtils.load_image_or_video",
        lambda *_a, **_k: frame,
    )
    registry = _RecordingRegistry()
    task = _task_for(_FakeDb(str(tmp_path), registry))

    _file_path, img, read_error = task._load_pic(Picture(id=3, file_path=str(lying)))

    assert img is not None, "the shared loader decoded it, so tagging must use it"
    assert img.size == (4, 4)
    assert read_error is None
    assert registry.marked == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_a_named_pipe_at_a_video_path_is_not_read(tmp_path):
    """Opening a named pipe to read waits for a writer, and the tag task reads
    on the background worker."""
    path = str(tmp_path / "clip.mp4")
    task = _task_for(_FakeDb(str(tmp_path), _RecordingRegistry()))

    with named_pipe(path) as freed:
        loaded = task._load_pic(Picture(id=4, file_path=path))

    assert freed == [], "the tag task opened the named pipe"
    assert loaded == (path, None, None)


def test_a_read_that_keeps_failing_for_now_is_held_at_the_registry_limit(
    tmp_path, monkeypatch
):
    """A file another program keeps open fails the same way on every read."""
    import errno

    from PIL import Image as PILImage

    from pixlstash.utils.unprocessable_image_registry import (
        UnprocessableImageRegistry,
    )

    good = tmp_path / "good.png"
    PILImage.new("RGB", (8, 8), "red").save(good)

    def _busy(*_args, **_kwargs):
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(PILImage, "open", _busy)
    registry = UnprocessableImageRegistry()
    task = _task_for(_FakeDb(str(tmp_path), registry))
    pic = Picture(id=5, file_path=str(good))

    for _ in range(UnprocessableImageRegistry.TRANSIENT_MISS_LIMIT):
        assert not registry.is_suppressed(5)
        assert task._build_quality_crop(pic, [], 64, {}) is None

    assert registry.is_suppressed(5)


@pytest.mark.parametrize("code", [errno.EMFILE, errno.ENFILE], ids=["EMFILE", "ENFILE"])
def test_a_video_read_while_out_of_file_handles_is_never_held(
    tmp_path, monkeypatch, code
):
    """OpenCV answers a video it cannot get a file handle for with no frames,
    and the registry's own open then fails for the same reason."""
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"a good video")
    monkeypatch.setattr(
        "pixlstash.tasks.tag_task.VideoUtils.extract_representative_video_frames",
        lambda *_a, **_k: [],
    )
    monkeypatch.setattr(
        "pixlstash.tasks.tag_task.ImageUtils.load_image_or_video",
        lambda *_a, **_k: None,
    )

    def _no_handles(*_args, **_kwargs):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(
        "pixlstash.utils.unprocessable_image_registry.open", _no_handles, raising=False
    )
    registry = UnprocessableImageRegistry()
    task = _task_for(_FakeDb(str(tmp_path), registry))
    pic = Picture(id=6, file_path=str(clip))

    for _ in range(UnprocessableImageRegistry.TRANSIENT_MISS_LIMIT):
        assert task._build_quality_crop(pic, [], 64, {}) is None

    assert not registry.is_suppressed(6)


# --- The per-picture crop guard (PR #750 review blocker B2) ------------------


# --- Prediction provenance ---------------------------------------------------


class _PredictionDb:
    """Runs the task's DB callables inline and records what it was asked to write."""

    def __init__(self, image_root, picture_ids):
        self.image_root = image_root
        self._picture_ids = picture_ids
        self.unprocessable_images = UnprocessableImageRegistry()
        self.prediction_calls = []
        self.tag_payloads = []
        self.cleared_sentinels = []

    def run_immediate_read_task(self, fn, *args, **kwargs):
        # Only `_fetch_faces_for_pictures` comes through here: no faces, so
        # every picture takes the centre-crop fallback.
        return {}

    def run_task(self, fn, *args, priority=None):
        name = getattr(fn, "__name__", "")
        if name in ("_add_tags_bulk", "_add_tags_unless_reset"):
            self.tag_payloads.extend(args[0])
            return list(self._picture_ids)
        if name in (
            "_write_predictions_from_tags",
            "_write_predictions_unless_reset",
        ):
            self.prediction_calls.append(args)
        if name == "_clear_sentinels":
            self.cleared_sentinels.extend(args[0])
        return None


def _prediction_task(db, workflow, pictures):
    """A TagTask wired to run one batch with no preload and no spillover."""
    task = TagTask.__new__(TagTask)
    task.id = "test-provenance"
    task._db = db
    task._pictures = pictures
    task._tagging_workflow = workflow
    task._engine_override = None
    task._cpu_spillover_enabled = False
    task._preload_thread = None
    task._preload_started_at = None
    task._preload_finished_at = None
    task._preload_lock = threading.Lock()
    task._preloaded_images = {}
    task._preloaded_crops = {}
    task._preload_key = None
    task._preload_cancel = threading.Event()
    task._cancel_event = threading.Event()
    task.on_queued = lambda: None
    return task


class _PluginWorkflow:
    """A third-party tag plugin for the full pass, PixlStash tagger for crops.

    That is the shipped arrangement whenever `active_tag_plugin` is anything
    but the built-in tagger: `tag_quality_crops` has no plugin dispatch, it
    always runs `pixlstash_tagger_service`.
    """

    is_pixlstash_tagger_enabled = True

    def __init__(self):
        self.crop_scores_requested = None
        self.full_pass_tags = ["acme_label"]
        self.crop_tags = ["blocky"]

    def active_plugin_name(self, engine_override=None):
        return engine_override or "acme_tagger"

    def full_pass_input(self, image, engine_override=None):
        return None

    def active_model_version(self, engine_override=None):
        return "acme_tagger:v1"

    def whole_face_crop(self):
        return True

    def pixlstash_tagger_image_size_quality_crop(self):
        return 32

    def tag_images(self, image_paths, out_raw_scores=None, **_kwargs):
        for path in image_paths:
            out_raw_scores[path] = {t: 0.90 for t in self.full_pass_tags}
        return {path: list(self.full_pass_tags) for path in image_paths}

    def tag_quality_crops(self, items, out_raw_scores=None, **_kwargs):
        self.crop_scores_requested = out_raw_scores is not None
        if out_raw_scores is not None:
            for key, _crop in items:
                out_raw_scores[key] = {"blocky": 0.99}
        return {key: list(self.crop_tags) for key, _crop in items}


def test_crop_confidences_are_never_stamped_with_another_models_version(tmp_path):
    """A confidence produced by model A must not be recorded as model B's.

    The crop pass is always the built-in PixlStash tagger; the prediction rows
    carry the FULL pass's `active_model_version`. Merging the crop's numbers
    into the full pass's score map therefore files the built-in tagger's
    confidences under the plugin's version - and `model_version` is the sole
    staleness key, so invalidation, comparison and re-tagging all act on a
    provenance that never existed.
    """
    path = _png(tmp_path, "provenance.png")
    picture = Picture(id=1, file_path=str(path))
    db = _PredictionDb(str(tmp_path), [1])
    workflow = _PluginWorkflow()

    task = _prediction_task(db, workflow, [picture])
    task._tag_pictures_batch()

    assert db.prediction_calls, "the plugin's own confidences still get rows"
    label_scores, tags, model_version = db.prediction_calls[0]
    assert model_version == "acme_tagger:v1"
    assert label_scores == {1: {"acme_label": 0.90}}, (
        "'blocky' came from the built-in PixlStash tagger and has been filed "
        f"under {model_version}"
    )
    # The tag set is the other half of the same row: `_write_predictions_from_tags`
    # writes a row for everything in it, so a crop tag reaching it becomes a
    # TagPrediction(tag='blocky', model_version='acme_tagger:v1') - the same
    # false provenance by a second channel, and one that outlives the pass.
    assert tags == {1: {"acme_label"}}, (
        "the prediction tag set carries a tag the full pass never emitted; it "
        f"would be written as {model_version}'s own call"
    )
    assert workflow.crop_scores_requested is False, (
        "crop confidences must not even be collected when the full pass is a "
        "different model"
    )


def test_a_crop_never_deletes_another_models_tags(tmp_path):
    """The crop may add what it found; it may not overrule a different model.

    "Crops are ground truth for the tags they own" is an argument about
    resolution and holds between two passes of the same model. Applied across
    models it strips the plugin's own whitelist tag from the picture, and
    `_resolve_pending_predictions` then reads the applied set back and flips
    the plugin's call to REJECTED under the plugin's own version.
    """
    path = _png(tmp_path, "strip.png")
    picture = Picture(id=1, file_path=str(path))
    db = _PredictionDb(str(tmp_path), [1])
    workflow = _PluginWorkflow()
    # The plugin emits the crop's own whitelist tag, at its own confidence, and
    # the crop pass runs but does not reproduce it - the case where "the crop is
    # ground truth" actually deletes something.
    workflow.full_pass_tags = ["acme_label", "blocky"]
    workflow.crop_tags = []

    task = _prediction_task(db, workflow, [picture])
    task._tag_pictures_batch()

    applied = {u["pic_id"]: set(u["tags"]) for u in db.tag_payloads}
    assert applied == {1: {"acme_label", "blocky"}}, (
        "the crop pass deleted a tag the plugin emitted, leaving the plugin's "
        "own prediction row with nothing to confirm it"
    )


def test_a_tagger_that_cannot_load_fails_the_batch(tmp_path):
    """Wrong if the failed load is reported as "no tags": the pictures keep
    their pending mark, so the finder hands them out, and the tagger is loaded
    again, on every sweep."""
    path = _png(tmp_path, "a.png")
    db = _PredictionDb(str(tmp_path), [1])
    tagger = SimpleNamespace(
        is_loaded=lambda: False,
        files_missing=lambda: False,
        download_due=lambda: False,
        download_if_due=lambda: None,
        init_or_cpu_fallback=lambda: False,
    )
    inference = SimpleNamespace(
        lifecycle=ModelLifecycleManager("cpu"),
        wd14_service=None,
        pixlstash_tagger_service=tagger,
        pixlstash_tagger_version=lambda: 7,
    )
    workflow = TaggingWorkflow(
        engine=inference,
        use_wd14=False,
        use_pixlstash_tagger=True,
        tagger_settings={"active_tag_plugin": "pixlstash_tagger"},
    )
    task = _prediction_task(db, workflow, [Picture(id=1, file_path=str(path))])

    with pytest.raises(RuntimeError, match="could not be loaded"):
        task._tag_pictures_batch()


def test_a_failed_tag_task_pauses_the_finder_but_a_stopped_one_does_not(
    monkeypatch,
):
    """Retrying a tagger that cannot load on every planner sweep would load it
    over and over; a stop to make room on the GPU, or a GPU that was full for
    a moment, says nothing about it."""
    picture = SimpleNamespace(id=1, width=64, height=48, tags=[])

    class _Db:
        unprocessable_images = SimpleNamespace(
            active_suppressed_ids=set, is_suppressed=lambda _pid: False
        )
        tag_resets = SimpleNamespace(current=lambda: 0)

        def run_immediate_read_task(self, fn, *args):
            return [picture]

    engine = SimpleNamespace(
        tagger_settings={"active_tag_plugin": "pixlstash_tagger"},
        tagging_workflow=SimpleNamespace(suggested_task_size=lambda: 8),
    )
    finder = MissingTagFinder(_Db(), engine_getter=lambda: engine)

    finder.on_task_complete(finder.find_task(), TaskCancelledError("preempted"))
    finder.on_task_complete(finder.find_task(), RuntimeError("CUDA out of memory"))
    task = finder.find_task()
    assert task is not None
    finder.on_task_complete(task, RuntimeError("the tagger could not be loaded"))
    assert finder.find_task() is None

    # Wrong if the pause never ends: tagging would wait for a restart.
    later = time.monotonic() + missing_tag_finder.RETRY_AFTER_FAILURE_S + 1
    monkeypatch.setattr(
        missing_tag_finder, "time", SimpleNamespace(monotonic=lambda: later)
    )
    assert finder.find_task() is not None, "tried again once the pause ends"


def test_a_paused_tagger_starts_again_when_it_is_resumed():
    """Wrong if a download that brings the tagger's files, or turning it back
    on, still leaves tagging waiting for the rest of the ten minutes."""
    picture = SimpleNamespace(id=1, width=64, height=48, tags=[])

    class _Db:
        unprocessable_images = SimpleNamespace(
            active_suppressed_ids=set, is_suppressed=lambda _pid: False
        )
        tag_resets = SimpleNamespace(current=lambda: 0)

        def run_immediate_read_task(self, fn, *args):
            return [picture]

    engine = SimpleNamespace(
        tagger_settings={"active_tag_plugin": "pixlstash_tagger"},
        tagging_workflow=SimpleNamespace(suggested_task_size=lambda: 8),
    )
    finder = MissingTagFinder(_Db(), engine_getter=lambda: engine)
    finder.on_task_complete(finder.find_task(), RuntimeError("no model files"))
    assert finder.find_task() is None

    finder.resume("wd14")
    assert finder.find_task() is None, "another tagger's download changes nothing"
    finder.resume("pixlstash_tagger")
    task = finder.find_task()
    assert task is not None, "the tagger whose files arrived starts at once"

    finder.on_task_complete(task, RuntimeError("no model files"))
    finder.resume()
    assert finder.find_task() is not None, "a settings save resumes every tagger"


def test_a_failed_tagger_does_not_hold_up_another(tmp_path):
    """Wrong if one tagger's failure pauses all tagging: a user whose tagger
    cannot load picks another one, and nothing is tagged for ten minutes."""
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        for picture_id, sentinel in [(1, "__tag"), (2, "__tag:wd14")]:
            session.add(Picture(id=picture_id, file_path=f"{picture_id}.png"))
            session.add(Face(picture_id=picture_id, face_index=-1))
            session.add(Tag(picture_id=picture_id, tag=sentinel))
        session.commit()

    class _Db:
        unprocessable_images = SimpleNamespace(
            active_suppressed_ids=set, is_suppressed=lambda _pid: False
        )
        tag_resets = SimpleNamespace(current=lambda: 0)

        def run_immediate_read_task(self, fn):
            with Session(engine) as session:
                return fn(session)

    settings = {"active_tag_plugin": "pixlstash_tagger"}
    inference = SimpleNamespace(
        tagger_settings=settings,
        tagging_workflow=SimpleNamespace(suggested_task_size=lambda: 8),
    )
    finder = MissingTagFinder(_Db(), engine_getter=lambda: inference)
    task = finder.find_task()
    assert task.params["picture_ids"] == [1]
    finder.on_task_complete(task, RuntimeError("the tagger could not be loaded"))

    # A retag that names another tagger goes on; then that one fails too.
    task = finder.find_task()
    assert task is not None and task.params["picture_ids"] == [2]
    finder.on_task_complete(task, RuntimeError("no such model"))
    assert finder.find_task() is None

    # The user picks another tagger in the settings.
    settings["active_tag_plugin"] = "joycaption"
    task = finder.find_task()
    assert task is not None and task.params["picture_ids"] == [1]


def test_a_picture_a_tagger_fails_on_is_left_out_of_that_taggers_work(tmp_path):
    """Wrong if the picture is handed out again on every planner sweep, if it
    pauses the tagger for the pictures around it, or if a retag of it with
    another tagger waits too."""
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        for picture_id in (1, 2, 3, 4):
            session.add(Picture(id=picture_id, file_path=f"{picture_id}.png"))
            session.add(Face(picture_id=picture_id, face_index=-1))
            session.add(Tag(picture_id=picture_id, tag="__tag"))
        session.commit()

    class _Db:
        unprocessable_images = SimpleNamespace(
            active_suppressed_ids=set, is_suppressed=lambda _pid: False
        )
        tag_resets = SimpleNamespace(current=lambda: 0)

        def run_immediate_read_task(self, fn):
            with Session(engine) as session:
                return fn(session)

    size = [2]
    inference = SimpleNamespace(
        tagger_settings={"active_tag_plugin": "stub"},
        tagging_workflow=SimpleNamespace(suggested_task_size=lambda: size[0]),
    )
    finder = MissingTagFinder(_Db(), engine_getter=lambda: inference)

    def handed_out():
        task = finder.find_task()
        if task is None:
            return []
        finder.on_task_complete(task, TaskCancelledError("fake: handed back"))
        return task.params["picture_ids"]

    def fail_on_all_but(tagged):
        task = finder.find_task()
        with Session(engine) as session:
            for picture_id in tagged:
                session.delete(
                    session.exec(select(Tag).where(Tag.picture_id == picture_id)).one()
                )
            session.commit()
        ids = task.params["picture_ids"]
        task.result = {"deferred": [i for i in ids if i not in tagged]}
        finder.on_task_complete(task, None)
        return ids

    assert fail_on_all_but({2}) == [1, 2]
    size[0] = 1
    # One picture alone says nothing about the tagger; the second in a row does.
    assert fail_on_all_but(set()) == [3]
    assert fail_on_all_but(set()) == [4]
    with Session(engine) as session:
        session.add(Picture(id=5, file_path="5.png"))
        session.add(Face(picture_id=5, face_index=-1))
        session.add(Tag(picture_id=5, tag="__tag"))
        session.commit()
    assert handed_out() == [], "the tagger failed twice in a row"
    with Session(engine) as session:
        # A retag that names another tagger.
        session.exec(select(Tag).where(Tag.picture_id == 4)).one().tag = "__tag:wd14"
        session.commit()
    assert handed_out() == [4]

    size[0] = 8
    finder.resume("stub")
    assert handed_out() == [1, 3, 5], "a resumed tagger tries them again"
    size[0] = 1
    assert fail_on_all_but(set()) == [1]
    assert handed_out() == [3], "one failure since the resume is not two in a row"


def test_a_picture_that_failed_during_the_read_is_not_handed_out_again(tmp_path):
    """Wrong if the sweep that read it before it failed hands it straight back,
    or keeps its claim: it is then never tried again before a restart."""
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        for picture_id in (1, 2):
            session.add(Picture(id=picture_id, file_path=f"{picture_id}.png"))
            session.add(Face(picture_id=picture_id, face_index=-1))
            session.add(Tag(picture_id=picture_id, tag="__tag"))
        session.commit()
    during_the_read = []

    class _Db:
        unprocessable_images = SimpleNamespace(
            active_suppressed_ids=set, is_suppressed=lambda _pid: False
        )
        tag_resets = SimpleNamespace(current=lambda: 0)

        def run_immediate_read_task(self, fn):
            with Session(engine) as session:
                pictures = fn(session)
            while during_the_read:
                during_the_read.pop()()
            return pictures

    inference = SimpleNamespace(
        tagger_settings={"active_tag_plugin": "stub"},
        tagging_workflow=SimpleNamespace(suggested_task_size=lambda: 2),
    )
    finder = MissingTagFinder(_Db(), engine_getter=lambda: inference)
    first = finder.find_task()
    assert first.params["picture_ids"] == [1, 2]
    first.result = {"deferred": [1]}
    during_the_read.append(lambda: finder.on_task_complete(first, None))

    second = finder.find_task()
    assert second.params["picture_ids"] == [2]
    finder.on_task_complete(second, TaskCancelledError("fake: handed back"))
    finder.resume()
    assert finder.find_task().params["picture_ids"] == [1, 2]


def test_a_resume_is_not_undone_by_a_task_that_ends_with_it():
    """Wrong if a settings save that lands while a failed picture is being set
    aside leaves the earlier ones set aside until a restart."""
    finder = MissingTagFinder(None, engine_getter=lambda: None)
    resumes = []

    class _ResumedMidway(dict):
        def get(self, *args):
            if not resumes:
                resumes.append(threading.Thread(target=finder.resume))
                resumes[0].start()
                resumes[0].join(0.5)
            return super().get(*args)

    finder._deferred = _ResumedMidway({"stub": frozenset({1})})
    finder.on_task_complete(
        SimpleNamespace(
            tagger="stub",
            result={"deferred": [2]},
            params={"picture_ids": [2, 3]},
        ),
        None,
    )
    resumes[0].join(5)
    assert finder._deferred == {}


def test_a_tag_task_reports_the_pictures_its_tagger_failed_on(tmp_path):
    """Wrong if the finder is not told: it hands the picture out again on
    every planner sweep."""
    db = _PredictionDb(str(tmp_path), [1])
    good, bad = (_png(tmp_path, name) for name in ("good.png", "bad.png"))
    unplugged = tmp_path / "drive" / "away.png"

    def tag_images(paths, *, out_failed_paths, **_kwargs):
        out_failed_paths.update({str(bad), str(unplugged)})
        return {}

    workflow = _PluginWorkflow()
    workflow.tag_images = tag_images
    task = _prediction_task(
        db,
        workflow,
        [
            Picture(id=1, file_path=str(good)),
            Picture(id=2, file_path=str(bad)),
            Picture(id=3, file_path=str(unplugged)),
        ],
    )

    assert task._run_task()["deferred"] == [2], (
        "a picture on an unplugged drive waits for the drive, not for a restart"
    )


def test_a_stopped_tag_task_leaves_the_rest_of_its_pictures_for_later(tmp_path):
    """Wrong if a stop waits for the whole batch, or if a picture the tagger did
    not reach loses its request for tags: after "Reset tags" it has no others."""
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        for picture_id in range(1, 5):
            path = _png(tmp_path, f"{picture_id}.png")
            session.add(Picture(id=picture_id, file_path=str(path)))
            session.add(Face(picture_id=picture_id, face_index=-1))
            session.add(Tag(picture_id=picture_id, tag="__tag:acme_tagger"))
        session.add(Tag(picture_id=2, tag="by hand"))
        session.commit()

    class _Db:
        image_root = str(tmp_path)
        unprocessable_images = UnprocessableImageRegistry()
        tag_resets = TagResetRegistry()

        def run_task(self, fn, *args, priority=None):
            with Session(engine) as session:
                return fn(session, *args)

        run_immediate_read_task = run_task

    class _StoppedWorkflow(_PluginWorkflow):
        def suggested_task_size(self):
            return 4

        def tag_images(
            self, image_paths, stop_event=None, out_failed_paths=None, **_kwargs
        ):
            task.on_cancel()  # what the runner does to a running task
            if stop_event is None or not stop_event.is_set():
                return {path: ["cat"] for path in image_paths}
            # The ways a plugin can say that it did not reach a picture. Only
            # the first is documented: the path is not in the answer.
            tagged, _left_out, empty, failed = image_paths
            out_failed_paths.add(failed)
            return {tagged: ["cat"], empty: []}

        def tag_quality_crops(self, items, **_kwargs):
            self.crops = [key for key, _crop in items]
            return {}

    workflow = _StoppedWorkflow()
    inference = SimpleNamespace(
        tagger_settings={"active_tag_plugin": "wd14"}, tagging_workflow=workflow
    )
    finder = MissingTagFinder(_Db(), engine_getter=lambda: inference)
    task = finder.find_task()
    assert task.params["picture_ids"] == [1, 2, 3, 4]
    task.on_queued()
    task.run()

    with Session(engine) as session:
        tags = {picture_id: set() for picture_id in range(1, 5)}
        for tag in session.exec(select(Tag)):
            tags[tag.picture_id].add(tag.tag)
    assert tags == {
        1: {"cat"},
        2: {"__tag:acme_tagger", "by hand"},
        3: {"__tag:acme_tagger"},
        4: {"__tag:acme_tagger"},
    }
    assert workflow.crops == [f"{tmp_path / '1.png'}#centre"]
    finder.on_task_complete(task, None)
    assert finder.find_task().params["picture_ids"] == [2, 3, 4]

    task.on_queued()
    assert not task._cancel_event.is_set(), "a task queued again is a fresh run"


@pytest.mark.parametrize("tagger", ["wd14", "pixlstash_tagger"])
def test_a_built_in_tagger_finishes_its_batch_when_the_task_is_stopped(
    tmp_path, tagger
):
    """Wrong if it gets the stop event: WD14 answers a stop with nothing, so the
    pictures it had finished would be tagged a second time."""
    seen = []

    class _BuiltInWorkflow(_PluginWorkflow):
        def active_plugin_name(self, engine_override=None):
            return tagger

        def tag_images(self, image_paths, stop_event=None, **_kwargs):
            seen.append(stop_event)
            return {path: [] for path in image_paths}

    db = _PredictionDb(str(tmp_path), [1])
    picture = Picture(id=1, file_path=str(_png(tmp_path, "one.png")))
    task = _prediction_task(db, _BuiltInWorkflow(), [picture])
    task._cancel_event.set()
    task._tag_pictures_batch()

    assert seen == [None]
    assert [update["pic_id"] for update in db.tag_payloads] == [1]


def test_a_tag_task_names_the_tagger_it_runs_when_the_settings_change():
    """Wrong if a switch of tagger during the read makes the task run the new
    tagger but name the old one: its failure then pauses the wrong tagger, and
    the failing one is handed work again at once."""
    picture = SimpleNamespace(id=1, width=64, height=48, tags=[])

    class _Engine:
        tagger_settings = {"active_tag_plugin": "pixlstash_tagger"}

        @property
        def tagging_workflow(self):
            active = self.tagger_settings["active_tag_plugin"]
            return SimpleNamespace(suggested_task_size=lambda: 8, runs=active)

    engine = _Engine()

    class _Db:
        unprocessable_images = SimpleNamespace(
            active_suppressed_ids=set, is_suppressed=lambda _pid: False
        )
        tag_resets = SimpleNamespace(current=lambda: 0)

        def run_immediate_read_task(self, fn):
            # The user saves another tagger while the read runs.
            engine.tagger_settings = {"active_tag_plugin": "wd14"}
            return [picture]

    task = MissingTagFinder(_Db(), engine_getter=lambda: engine).find_task()
    assert task._tagging_workflow.runs == task.tagger


class _FakeFace:
    def __init__(self, face_id, bbox, face_index=0):
        self.id = face_id
        self.bbox = bbox
        self.face_index = face_index


def _png(tmp_path, name, size=(64, 48)):
    from PIL import Image as PILImage

    path = tmp_path / name
    PILImage.new("RGB", size, "blue").save(path)
    return path


def test_a_malformed_bbox_costs_only_its_own_picture(tmp_path):
    """The blocker: one bad face row must not cost the batch its crops.

    `Face.bbox` is json.loads of a free-text column and is never length-checked,
    so a row that is not [x1,y1,x2,y2] raises inside the crop build. Inline in
    the caller's loop that escaped to the pass-level handler and every remaining
    picture in the task silently lost its quality crop.
    """
    task = _task_for(_FakeDb(str(tmp_path)))
    pics = [
        Picture(id=1, file_path=str(_png(tmp_path, "first.png", (128, 96)))),
        Picture(id=2, file_path=str(_png(tmp_path, "second.png"))),
        Picture(id=3, file_path=str(_png(tmp_path, "third.png", (128, 96)))),
    ]
    faces_by_pic = {
        1: [_FakeFace(11, [1, 2, 60, 50])],
        2: [_FakeFace(22, [1, 2])],  # truncated: IndexError in the max() key
        3: [_FakeFace(33, [3, 4, 64, 54])],
    }
    preloaded = {}

    built = [
        task._build_quality_crop(pic, faces_by_pic[pic.id], 32, preloaded)
        for pic in pics
    ]

    assert built[1] is None, "the malformed row yields no crop"
    assert built[0] is not None and built[2] is not None, (
        "pictures either side of the bad row must still get their crops"
    )
    assert [b[0] for b in built if b] == [
        f"{pics[0].file_path}#face11",
        f"{pics[2].file_path}#face33",
    ]


def test_a_bbox_whose_json_is_corrupt_is_survived(tmp_path):
    """Malformed bbox *JSON* raises on attribute access, before any indexing.

    This one was unguarded even before the PR: the valid_faces comprehension sat
    outside the old try, so json.loads blew up the whole pass.
    """

    class _CorruptBboxFace:
        id = 44

        @property
        def bbox(self):
            raise ValueError("Expecting value: line 1 column 1 (char 0)")

    task = _task_for(_FakeDb(str(tmp_path)))
    pic = Picture(id=4, file_path=str(_png(tmp_path, "corrupt-bbox.png")))

    assert task._build_quality_crop(pic, [_CorruptBboxFace()], 32, {}) is None


def test_no_faces_falls_back_to_a_centre_crop(tmp_path):
    """The faceless path still contributes, flagged for the reduced whitelist."""
    task = _task_for(_FakeDb(str(tmp_path)))
    pic = Picture(id=5, file_path=str(_png(tmp_path, "faceless.png")))

    key, crop, file_path, kind = task._build_quality_crop(pic, [], 32, {})

    assert kind == "centre"
    assert key == f"{file_path}#centre"
    assert crop.size == (32, 32)


def test_a_negative_face_index_is_not_a_face(tmp_path):
    """face_index < 0 is filtered out, so the picture takes the centre crop."""
    task = _task_for(_FakeDb(str(tmp_path)))
    pic = Picture(id=6, file_path=str(_png(tmp_path, "negative-index.png")))

    _key, _crop, _path, kind = task._build_quality_crop(
        pic, [_FakeFace(66, [1, 2, 40, 30], face_index=-1)], 32, {}
    )

    assert kind == "centre"


def test_an_undecodable_picture_is_marked_once_from_the_crop_pass(tmp_path):
    """The registry call still happens through the extracted seam."""
    bad = tmp_path / "broken.png"
    bad.write_bytes(b"nope")
    registry = _RecordingRegistry()
    task = _task_for(_FakeDb(str(tmp_path), registry))
    pic = Picture(id=7, file_path=str(bad))

    assert task._build_quality_crop(pic, [], 32, {}) is None
    assert registry.marked == [(7, str(bad), "tag source could not be decoded")]


def _rotated_jpeg(tmp_path, name, size=(4608, 2592), orientation=6):
    """A landscape JPEG that EXIF says is portrait - an ordinary phone photo."""
    from PIL import Image as PILImage

    path = tmp_path / name
    image = PILImage.new("RGB", size, "blue")
    exif = image.getexif()
    exif[274] = orientation
    image.save(path, exif=exif)
    return path


def test_a_rotated_photo_is_loaded_the_way_its_faces_were_measured(tmp_path):
    """Orientation 6 means 4608x2592 on disk and 2592x4608 to everyone else.

    Face bboxes are recorded against the transposed frame, because
    `load_image_bgr_reduced` transposes. This loader did not, so every rotated
    photo reached the tagger sideways and its recorded faces pointed off the
    edge of the frame it produced.
    """
    path = _rotated_jpeg(tmp_path, "phone.jpg")
    task = _task_for(_FakeDb(str(tmp_path)))

    _file_path, img, _read_error = task._load_pic(Picture(id=1, file_path=str(path)))

    assert img is not None
    assert img.size == (2592, 4608), (
        "the tagger must see the picture the way a person does, and the way the "
        f"face pass measured it; got {img.size}"
    )


def test_a_face_low_in_a_rotated_photo_still_yields_a_crop(tmp_path):
    """The exact failure from a real library, reproduced.

    Picture 4401: orientation 6, 4608x2592 stored, face bbox
    [432, 1971, 1584, 3699]. Against the untransposed frame the box's centre
    sits below the image, so the crop is refused as off-frame and the picture
    gets none.
    """
    path = _rotated_jpeg(tmp_path, "low-face.jpg")
    task = _task_for(_FakeDb(str(tmp_path)))
    pic = Picture(id=4401, file_path=str(path))
    faces = [_FakeFace(1, [432.0, 1971.0, 1584.0, 3699.0])]

    built = task._build_quality_crop(pic, faces, 448, {})

    assert built is not None, "the crop must be buildable, not warned away"
    key, crop, _source, kind = built
    assert key.endswith("#face1"), "and it must be the FACE crop, not the fallback"
    assert kind == "face", "2419px is bigger than the 448 target: not upscaled"
    # 1.4 x the 1728px long side, square: the window scales with the face.
    assert crop.size == (2419, 2419), f"a square face-sized crop; got {crop.size}"


def _face_crop_box(tmp_path, name, size, bbox, target=512, face_scale=1.4):
    """The box `_build_quality_crop` cut, recovered from a gradient image."""
    from PIL import Image as PILImage

    w, h = size
    image = PILImage.new("RGB", size)
    image.putdata(
        [
            (x % 256, y % 256, (x // 256) * 16 + y // 256)
            for y in range(h)
            for x in range(w)
        ]
    )
    path = tmp_path / name
    image.save(path)
    task = _task_for(_FakeDb(str(tmp_path)))
    built = task._build_quality_crop(
        Picture(id=1, file_path=str(path)),
        [_FakeFace(1, bbox)],
        target,
        {},
        face_scale,
    )
    expected_kind = "face"
    if face_scale and built[1].size[0] < target:
        expected_kind = "upscaled_face"
    assert built is not None and built[3] == expected_kind
    crop = built[1]
    r, g, b = crop.getpixel((0, 0))
    x0, y0 = (b // 16) * 256 + r, (b % 16) * 256 + g
    return x0, y0, x0 + crop.size[0], y0 + crop.size[1]


def test_a_face_bigger_than_the_target_is_cropped_whole(tmp_path):
    """#1648: a 400px face used to get a 320px window cut out of its middle."""
    x1, y1, x2, y2 = _face_crop_box(
        tmp_path, "big-face.png", (1200, 1000), [400, 300, 700, 700], target=320
    )
    assert (x2 - x1, y2 - y1) == (560, 560), "1.4 x the 400px long side"
    assert x1 <= 400 and y1 <= 300 and x2 >= 700 and y2 >= 700, "the whole face"


def test_a_face_at_the_edge_slides_the_square_inward(tmp_path):
    """Clipping made the crop non-square, and the square resize stretched it."""
    box = _face_crop_box(tmp_path, "edge-face.png", (800, 600), [700, 400, 800, 600])
    assert box == (520, 320, 800, 600)


def test_a_face_outside_the_frame_gets_no_crop(tmp_path):
    """Sliding would otherwise turn it into a faceless corner judged as a face."""
    task = _task_for(_FakeDb(str(tmp_path)))
    pic = Picture(id=8, file_path=str(_png(tmp_path, "off-frame.png")))

    faces = [_FakeFace(88, [5000, 5000, 5100, 5100])]
    assert task._build_quality_crop(pic, faces, 32, {}) is None


def test_a_zero_size_face_gets_no_crop(tmp_path):
    task = _task_for(_FakeDb(str(tmp_path)))
    pic = Picture(id=9, file_path=str(_png(tmp_path, "zero-face.png")))

    assert task._build_quality_crop(pic, [_FakeFace(99, [5, 5, 5, 5])], 32, {}) is None


def test_a_face_bigger_than_the_frame_takes_the_short_side(tmp_path):
    box = _face_crop_box(tmp_path, "huge-face.png", (800, 600), [100, 50, 700, 550])
    assert box == (100, 0, 700, 600)


def test_with_whole_face_crop_off_a_face_gets_the_fixed_window(tmp_path):
    """The setting's off position: a `target` square centred on the face."""
    box = _face_crop_box(
        tmp_path,
        "fixed-window.png",
        (1200, 1000),
        [400, 300, 700, 700],
        target=320,
        face_scale=None,
    )
    assert box == (390, 340, 710, 660)


@pytest.mark.parametrize(
    "params, expected",
    [({"whole_face_crop": True}, 512), ({"whole_face_crop": False}, 320), ({}, 320)],
)
def test_the_whole_face_crop_setting_picks_the_crop_input_size(params, expected):
    settings = {"plugins": {"pixlstash_tagger": {"params": params}}}
    workflow = TaggingWorkflow(
        engine=None, use_wd14=False, use_pixlstash_tagger=True, tagger_settings=settings
    )
    assert workflow.whole_face_crop() is (expected == 512)
    assert workflow.pixlstash_tagger_image_size_quality_crop() == expected


def test_whole_face_crop_is_a_user_setting_that_defaults_off():
    """Declared in the schema, so the tagger settings dialog shows it."""
    schema = {f["name"]: f for f in PixlStashTaggerPlugin().parameter_schema()}
    assert schema["whole_face_crop"]["type"] == "bool"
    assert schema["whole_face_crop"]["default"] is False


@pytest.mark.parametrize("whole_face, expected_box", [(True, 70), (False, 32)])
def test_the_tagging_pass_honours_the_whole_face_crop_setting(
    tmp_path, whole_face, expected_box
):
    """A 50px face: 1.4 x 50 = 70 with the setting on, the 32px target off.

    The crop reaches the tagger at the target size either way (#2745), so the
    window is read from what it covers: a strip only the 70px one reaches.
    """
    from PIL import Image as PILImage

    class _FaceDb(_PredictionDb):
        def run_immediate_read_task(self, fn, *args, **kwargs):
            return {1: [_FakeFace(11, [10, 10, 60, 60])]}

    class _CropWorkflow(_PluginWorkflow):
        def whole_face_crop(self):
            return whole_face

        def tag_quality_crops(self, items, out_raw_scores=None, **_kwargs):
            self.crops = [crop for _key, crop in items]
            return {}

    # Red above y=10: the 70px window spans 0..70, the 32px one 19..51.
    image = PILImage.new("RGB", (128, 96), "blue")
    image.paste("red", (0, 0, 128, 10))
    image.save(tmp_path / "setting.png")
    picture = Picture(id=1, file_path=str(tmp_path / "setting.png"))
    workflow = _CropWorkflow()

    _prediction_task(
        _FaceDb(str(tmp_path), [1]), workflow, [picture]
    )._tag_pictures_batch()

    [crop] = workflow.crops
    assert crop.size == (32, 32)
    red, _green, blue = crop.getpixel((16, 0))
    assert (red > blue) is (expected_box == 70), (red, blue)


# --- Upscaled and too-small faces (#1747) ----------------------------------


@pytest.mark.parametrize(
    "bbox, whole_face, expected, size",
    [
        # A 60px face's 84px square is resized up to 512.
        ([500, 300, 560, 360], True, "upscaled_face", (1024, 768)),
        # A 400px face's 560px square is not.
        ([200, 100, 600, 500], True, "face", (1024, 768)),
        # 47px: under the minimum. 48px: just at it.
        ([500, 300, 547, 347], True, "small_face", (1024, 768)),
        ([500, 300, 548, 348], True, "upscaled_face", (1024, 768)),
        # The fixed window keeps today's behaviour whatever the face size.
        ([500, 300, 540, 340], False, "face", (1024, 768)),
        # 1.4 x 366 = 512.4 rounds to exactly the target: not resized up.
        ([300, 200, 666, 566], True, "face", (1024, 768)),
        # 1.4 x 365 = 511: one pixel short, so it is resized up.
        ([300, 200, 665, 565], True, "upscaled_face", (1024, 768)),
        # A big face in a 400px picture shrinks to the short side: magnified.
        ([100, 50, 500, 350], True, "upscaled_face", (600, 400)),
    ],
)
def test_a_face_crop_reports_its_kind(tmp_path, bbox, whole_face, expected, size):
    task = _task_for(_FakeDb(str(tmp_path)))
    pic = Picture(id=1, file_path=str(_png(tmp_path, "kind.png", size)))
    target = 512 if whole_face else 320

    built = task._build_quality_crop(
        pic, [_FakeFace(1, bbox)], target, {}, 1.4 if whole_face else None
    )

    assert built[3] == expected
    if expected == "small_face":
        assert built[0].endswith("#centre"), "a face too small to judge gets no crop"
        assert built[1].size == (512, 512), "the native centre crop instead"


class _OwnTaggerWorkflow(_PluginWorkflow):
    """The built-in tagger on both passes, with a face-sized 512 crop."""

    def __init__(self, full_scores, crop_scores):
        super().__init__()
        self.full_scores = full_scores
        self.crop_scores = crop_scores

    def active_plugin_name(self, engine_override=None):
        return "pixlstash_tagger"

    def active_model_version(self, engine_override=None):
        return "pixlstash_tagger:test"

    def pixlstash_tagger_image_size_quality_crop(self):
        return 512

    def tag_images(self, image_paths, out_raw_scores=None, **_kwargs):
        for path in image_paths:
            out_raw_scores[path] = dict(self.full_scores)
        return {
            path: [t for t, c in self.full_scores.items() if c >= 0.5]
            for path in image_paths
        }

    def tag_quality_crops(self, items, out_raw_scores=None, **_kwargs):
        if out_raw_scores is not None:
            for key, _crop in items:
                out_raw_scores[key] = dict(self.crop_scores)
        # Like the real tagger, a crop with no tag found is left out.
        found = [t for t, c in self.crop_scores.items() if c >= 0.5]
        return {key: found for key, _crop in items if found}


def _run_with_face(tmp_path, bbox, full_scores, crop_scores):
    """One 1024x768 picture with one face; returns (applied tags, confidences)."""

    class _FaceDb(_PredictionDb):
        def run_immediate_read_task(self, fn, *args, **kwargs):
            return {1: [_FakeFace(11, bbox)]}

    picture = Picture(id=1, file_path=str(_png(tmp_path, "face.png", (1024, 768))))
    db = _FaceDb(str(tmp_path), [1])
    _prediction_task(
        db, _OwnTaggerWorkflow(full_scores, crop_scores), [picture]
    )._tag_pictures_batch()
    applied = {u["pic_id"]: set(u["tags"]) for u in db.tag_payloads}[1]
    label_scores = db.prediction_calls[0][0][1]
    return applied, label_scores


def test_an_upscaled_face_crop_does_not_own_blocky(tmp_path):
    """A 60px face resized up to 512 looks smeared; the picture is not blocky."""
    applied, scores = _run_with_face(
        tmp_path,
        [500, 300, 560, 360],
        {"person": 0.9, "blocky": 0.1},
        {"blocky": 0.99, "malformed eyes": 0.9},
    )
    assert "blocky" not in applied, "the crop's blocky came from the upscale"
    assert "malformed eyes" in applied, "face tags still come from the crop"
    assert scores["blocky"] == 0.1, "the stored confidence is the full pass's"
    assert scores["malformed eyes"] == 0.9


def test_an_upscaled_face_crop_leaves_the_full_pass_blocky(tmp_path):
    applied, _scores = _run_with_face(
        tmp_path,
        [500, 300, 560, 360],
        {"person": 0.9, "blocky": 0.8},
        {"blocky": 0.1},
    )
    assert "blocky" in applied, "the crop may not strip what it does not own"


def test_a_native_face_crop_still_owns_blocky(tmp_path):
    applied, scores = _run_with_face(
        tmp_path,
        [200, 100, 600, 500],
        {"person": 0.9, "blocky": 0.1},
        {"blocky": 0.99},
    )
    assert "blocky" in applied
    assert scores["blocky"] == 0.99


def test_a_face_too_small_to_judge_gets_no_face_tags(tmp_path):
    """A 40px face: no face crop, and the full pass's face tags are stripped."""
    applied, _scores = _run_with_face(
        tmp_path,
        [500, 300, 540, 340],
        {"person": 0.9, "malformed eyes": 0.8, "blocky": 0.1},
        {"malformed teeth": 0.9, "flux chin": 0.9, "blocky": 0.9},
    )
    assert not applied & FACE_QUALITY_CROP_TAGS, applied
    assert "blocky" in applied, "the native centre crop still owns blocky"
    assert "person" in applied


def test_a_face_too_small_to_judge_loses_face_tags_when_its_crop_finds_nothing(
    tmp_path,
):
    """`tag_quality_crops` omits a crop it found no tag on; strip regardless."""
    applied, _scores = _run_with_face(
        tmp_path,
        [500, 300, 540, 340],
        {"person": 0.9, "malformed eyes": 0.8, "blocky": 0.1},
        {"blocky": 0.1},
    )
    assert applied == {"person"}, applied


# --- The preload keeps only what the taggers read (#2745) -------------------


@pytest.mark.parametrize("plugin", ["pixlstash_tagger", "wd14", "acme_tagger"])
def test_the_preload_keeps_only_what_the_taggers_read(tmp_path, plugin):
    """No decoded original survives the preload, and every tagger input is
    bit-identical to the one the preloaded original used to produce.

    Holding the originals for the whole batch, three batches at once, is what
    filled 30 GB on a photo library.
    """
    import numpy as np
    from PIL import Image as PILImage

    from pixlstash.image_loading_dataset_prepper import ImageLoadingDatasetPrepper
    from pixlstash.inference.graphs.dinov3 import pixel_values
    from pixlstash.tagger_plugins.pixlstash_tagger import (
        PIXLSTASH_TAGGER_IMAGE_SIZE_FULL,
    )

    rng = np.random.default_rng(2745)
    path = tmp_path / "big.png"
    PILImage.fromarray(rng.integers(0, 256, (1600, 2400, 3), dtype=np.uint8)).save(path)
    original = PILImage.open(path).convert("RGB")
    picture = Picture(id=1, file_path=str(path))
    faces = [_FakeFace(7, [900, 500, 1500, 1100])]  # 1.4 x 600 = 840 > 512

    class _FacesDb(_FakeDb):
        def run_immediate_read_task(self, fn, *args, **kwargs):
            return {1: faces}

    workflow = TaggingWorkflow(
        engine=None,
        use_wd14=plugin == "wd14",
        use_pixlstash_tagger=True,
        tagger_settings={
            "active_tag_plugin": plugin,
            "plugins": {"pixlstash_tagger": {"params": {"whole_face_crop": True}}},
        },
    )
    task = _task_for(_FacesDb(str(tmp_path)))
    task.id = "test-preload"
    task._pictures = [picture]
    task._tagging_workflow = workflow
    task._engine_override = None
    task._preload_cancel = threading.Event()
    task._preload_lock = threading.Lock()
    task._preload_started_at = None

    task._preload_images()

    # The preprocessing the tagger really runs.
    target = workflow.pixlstash_tagger_image_size_quality_crop()
    native = task._build_quality_crop(picture, faces, target, {}, 1.4)
    (key, crop, _path, kind), _ = task._preloaded_crops[1]
    assert (key, kind) == (native[0], native[3])
    assert crop.size == (target, target)
    crop_size = (target, target)
    assert np.array_equal(
        pixel_values([crop], crop_size), pixel_values([native[1]], crop_size)
    )

    held = list(task._preloaded_images.values())
    if plugin == "pixlstash_tagger":
        size = PIXLSTASH_TAGGER_IMAGE_SIZE_FULL
        assert [im.size for im in held] == [(size, size)]
        assert np.array_equal(
            pixel_values(held, (size, size)), pixel_values([original], (size, size))
        )
    elif plugin == "wd14":
        prep = ImageLoadingDatasetPrepper.preprocess_image
        assert [im.size for im in held] == [(448, 448)]
        assert np.array_equal(prep(held[0]), prep(original))
    else:
        assert held == [], "a plugin that reads its own files gets no image"
    assert task._preload_key == task._crop_settings(workflow)


def test_a_preload_made_for_other_settings_is_redone_reduced(tmp_path):
    """A batch can find a preload made for another plugin, when the settings
    changed while it was queued. It is made again for the workflow that runs,
    never replaced by a native load of every picture."""
    from PIL import Image as PILImage

    from pixlstash.tagger_plugins.pixlstash_tagger import (
        PIXLSTASH_TAGGER_IMAGE_SIZE_FULL,
    )

    PILImage.new("RGB", (1200, 900), "blue").save(tmp_path / "spill.png")
    picture = Picture(id=1, file_path=str(tmp_path / "spill.png"))

    class _Recording(TaggingWorkflow):
        def tag_images(self, image_paths, preloaded_images=None, **_kwargs):
            self.full_sizes = [im.size for im in (preloaded_images or {}).values()]
            return {str(p): [] for p in image_paths}

        def tag_quality_crops(self, items, **_kwargs):
            self.crop_sizes = [crop.size for _key, crop in items]
            return {}

    workflow = _Recording(
        engine=None,
        use_wd14=False,
        use_pixlstash_tagger=True,
        tagger_settings={"active_tag_plugin": "pixlstash_tagger"},
    )
    task = _prediction_task(_PredictionDb(str(tmp_path), [1]), workflow, [picture])
    task._preload_key = ("wd14", 320, None)  # made for another plugin

    task._tag_pictures_batch()

    size = PIXLSTASH_TAGGER_IMAGE_SIZE_FULL
    assert workflow.full_sizes == [(size, size)]
    target = workflow.pixlstash_tagger_image_size_quality_crop()
    assert workflow.crop_sizes == [(target, target)]


def test_a_face_found_after_the_preload_gets_a_crop_of_its_own(tmp_path):
    """The preload reads faces when the task is queued; one written or moved
    before the batch runs must not be judged from the stale crop."""
    from PIL import Image as PILImage

    PILImage.new("RGB", (800, 600), "blue").save(tmp_path / "late.png")
    picture = Picture(id=1, file_path=str(tmp_path / "late.png"))
    faces_now = []

    class _FacesDb(_PredictionDb):
        def run_immediate_read_task(self, fn, *args, **kwargs):
            return {1: list(faces_now)}

    class _CropWorkflow(_PluginWorkflow):
        def tag_quality_crops(self, items, out_raw_scores=None, **_kwargs):
            self.crop_keys = [key for key, _crop in items]
            return {}

    workflow = _CropWorkflow()
    task = _prediction_task(_FacesDb(str(tmp_path), [1]), workflow, [picture])
    task._preload_images()  # no face yet: a centre crop
    faces_now.append(_FakeFace(9, [300, 200, 400, 300]))

    task._tag_pictures_batch()

    assert workflow.crop_keys == [f"{picture.file_path}#face9"]


def test_a_picture_that_will_not_reduce_costs_only_its_own_preload(tmp_path, caplog):
    """A reduction that raises is logged, and that picture's full pass loads
    it from disk; its crop and its neighbour's image are still preloaded."""
    from PIL import Image as PILImage

    pictures = []
    for index, colour in ((1, "red"), (2, "blue")):
        PILImage.new("RGB", (800, 600), colour).save(tmp_path / f"{colour}.png")
        pictures.append(Picture(id=index, file_path=str(tmp_path / f"{colour}.png")))

    class _RefusesRed(TaggingWorkflow):
        def full_pass_input(self, image, engine_override=None):
            if image.getpixel((0, 0)) == (255, 0, 0):
                raise ValueError("not a picture this plugin can reduce")
            return super().full_pass_input(image, engine_override)

    workflow = _RefusesRed(
        engine=None,
        use_wd14=False,
        use_pixlstash_tagger=True,
        tagger_settings={"active_tag_plugin": "pixlstash_tagger"},
    )
    task = _prediction_task(_PredictionDb(str(tmp_path), [1, 2]), workflow, pictures)

    with caplog.at_level("WARNING"):
        task._preload_images()

    assert list(task._preloaded_images) == [pictures[1].file_path]
    assert set(task._preloaded_crops) == {1, 2}
    assert "could not reduce" in caplog.text


# ---------------------------------------------------------------------------
# The WD14 loader: threads in place of torch's DataLoader
# ---------------------------------------------------------------------------


class _Items:
    """A dataset whose odd items cannot be read, like a corrupt file."""

    def __init__(self, count, block=None):
        self._count = count
        self._block = block
        self.loaded = []

    def __len__(self):
        return self._count

    def __getitem__(self, index):
        if self._block is not None and index == 2:
            assert self._block.wait(10), "the test never released the item"
        self.loaded.append(index)
        return None if index % 2 else (f"image-{index}", f"p{index}")


@pytest.mark.parametrize("workers", [0, 1, 4], ids=["inline", "one", "four"])
def test_the_tag_loader_keeps_order_and_drops_unreadable_items(workers):
    """Wrong if a batch comes back out of order, holds a ``None``, or a short
    last batch is lost. Tags are matched to pictures by order."""
    from pixlstash.image_loading_dataset_prepper import iter_batches

    batches = list(iter_batches(_Items(11), 4, workers=workers, timeout=5))

    assert batches == [
        [("image-0", "p0"), ("image-2", "p2")],
        [("image-4", "p4"), ("image-6", "p6")],
        [("image-8", "p8"), ("image-10", "p10")],
    ]


def test_a_stalled_tag_load_raises_so_the_batch_is_retried():
    """Wrong if one stuck file hangs tagging. WD14 retries on the calling
    thread when the loader raises ``RuntimeError``."""
    from pixlstash.image_loading_dataset_prepper import iter_batches

    release = threading.Event()
    try:
        with pytest.raises(RuntimeError, match="took more than"):
            list(iter_batches(_Items(6, block=release), 2, workers=2, timeout=0.2))
    finally:
        release.set()


def test_a_tag_load_stopped_early_loads_no_further_than_its_window():
    """Wrong if stopping tagging still decodes what was queued.

    Each item takes 20 ms on two threads, so when the first batch of four is
    taken the queue still holds most of the eight queued behind it. Only the
    two items already running may finish after the stop.
    """
    from pixlstash.image_loading_dataset_prepper import iter_batches

    class _Slow(_Items):
        def __getitem__(self, index):
            time.sleep(0.02)
            return super().__getitem__(index)

    items = _Slow(1000)
    batches = iter_batches(items, 4, workers=2, timeout=5)
    next(batches)
    batches.close()
    time.sleep(0.3)

    # The four taken, at most two finished ahead, and the two running.
    assert len(items.loaded) <= 4 + 2 + 2, len(items.loaded)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_a_named_pipe_is_left_out_of_the_batch_and_marked(tmp_path):
    """Opening a named pipe to read waits for a writer, and the GPU worker
    waits for the preload: no loader or plugin may open one."""
    pipe_path = str(tmp_path / "pipe.png")
    ok_path = str(_png(tmp_path, "ok.png"))
    pictures = [Picture(id=1, file_path=pipe_path), Picture(id=2, file_path=ok_path)]
    db = _PredictionDb(str(tmp_path), [2])
    db.unprocessable_images = registry = _RecordingRegistry()
    workflow = _PluginWorkflow()
    workflow.ensure_active_plugin_ready = lambda engine_override=None: None
    task = TagTask(database=db, tagging_workflow=workflow, pictures=pictures)

    with named_pipe(pipe_path) as freed:
        task.on_queued()
        task._run_task()

    assert freed == [], "the tag task opened the named pipe"
    assert [u["pic_id"] for u in db.tag_payloads] == [2]
    assert registry.marked == [(1, pipe_path, "tag source is not a regular file")]
