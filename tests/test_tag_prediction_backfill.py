"""Tests for the tag-prediction back-fill finder and task.

These cover the pure DB logic (no tagger model needed): which pictures the
finder selects, the matching count, and that the task writes correct prediction
rows while never touching the Tag table.
"""

import contextlib
import errno
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlalchemy import event
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel, Session, create_engine, delete, select

from pixlstash.database import VaultDatabase
from pixlstash.db_models import TAG_PENDING_SENTINEL
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.tag import Tag
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.inference.model_lifecycle import ModelLifecycleManager
from pixlstash.inference.workflows.tagging import TaggingWorkflow
from pixlstash.task_runner import TaskCancelledError
from pixlstash.tasks import missing_tag_prediction_finder
from pixlstash.tasks.base_task import TaskStatus
from pixlstash.tasks.task_type import TaskType
from pixlstash.tasks.missing_tag_prediction_finder import MissingTagPredictionFinder
from pixlstash.tasks.tag_prediction_backfill_task import (
    TAGGER_FAILURE_LIMIT,
    TagPredictionBackfillTask,
)
from pixlstash.utils.path_utils import LibraryRootsUnavailable
from pixlstash.utils.tag_reset_registry import TagResetRegistry
from pixlstash.utils.unprocessable_image_registry import UnprocessableImageRegistry
from pixlstash.vault import Vault
from tests.utils import joined_picture_path


def _make_engine(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'backfill.db'}", echo=False, poolclass=NullPool
    )

    @event.listens_for(engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    SQLModel.metadata.create_all(engine)
    return engine


def _add_picture(session, file_path, tags=(), predictions=(), deleted=False):
    pic = Picture(file_path=file_path, deleted=deleted)
    session.add(pic)
    session.commit()
    session.refresh(pic)
    for tag in tags:
        session.add(Tag(picture_id=pic.id, tag=tag))
    for tag, conf in predictions:
        session.add(
            TagPrediction(
                picture_id=pic.id, tag=tag, confidence=conf, model_version="v1"
            )
        )
    session.commit()
    return pic.id


def test_finder_selects_only_tagged_pictures_without_predictions(tmp_path):
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        # Target: real tags, no predictions.
        target = _add_picture(session, "a.jpg", tags=["dog", "park"])
        # Has predictions already.
        _add_picture(session, "b.jpg", tags=["cat"], predictions=[("cat", 0.9)])
        # Only the pending sentinel (awaiting first tagging).
        _add_picture(session, "c.jpg", tags=[TAG_PENDING_SENTINEL])
        # No tags at all (tagger found nothing).
        _add_picture(session, "d.jpg", tags=[])
        # Deleted picture.
        _add_picture(session, "e.jpg", tags=["bird"], deleted=True)

        found = MissingTagPredictionFinder._fetch_missing_predictions(session, 100)
        assert [p.id for p in found] == [target]

        count = Vault._count_missing_tag_predictions(session)
        assert count == 1


def test_backfill_writes_predictions_without_touching_tags(tmp_path):
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        pic_id = _add_picture(session, "a.jpg", tags=["dog", "park"])
        tags_before = set(
            session.exec(select(Tag.tag).where(Tag.picture_id == pic_id)).all()
        )

        # Model scored "dog" high (applied) and "cat" (not applied).
        label_scores = {pic_id: {"dog": 0.92, "cat": 0.10}}
        written = TagPredictionBackfillTask._backfill_predictions(
            session, label_scores, [pic_id], "v7"
        )
        assert written >= 2

        preds = {
            p.tag: p
            for p in session.exec(
                select(TagPrediction).where(TagPrediction.picture_id == pic_id)
            ).all()
        }
        # Applied tag -> CONFIRMED; scored-but-not-applied -> REJECTED.
        assert preds["dog"].status == "CONFIRMED"
        assert preds["cat"].status == "REJECTED"
        # "park" was applied but unscored: gets a confidence-0.0 CONFIRMED row.
        assert preds["park"].status == "CONFIRMED"
        assert preds["park"].confidence == 0.0
        assert preds["dog"].model_version == "v7"

        # The Tag table must be byte-for-byte unchanged.
        tags_after = set(
            session.exec(select(Tag.tag).where(Tag.picture_id == pic_id)).all()
        )
        assert tags_after == tags_before


def test_backfill_marks_unscored_pictures_so_they_drop_out(tmp_path):
    """A picture the model returns no scores for (decode failure) still gets a
    zero-confidence row per tag, so the finder won't reprocess it forever."""
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        pic_id = _add_picture(session, "broken.jpg", tags=["dog"])

        # No scores for this picture at all.
        written = TagPredictionBackfillTask._backfill_predictions(
            session, {}, [pic_id], "v7"
        )
        assert written == 1

        preds = session.exec(
            select(TagPrediction).where(TagPrediction.picture_id == pic_id)
        ).all()
        assert len(preds) == 1
        assert preds[0].tag == "dog"
        assert preds[0].confidence == 0.0

        # It now has a prediction, so the finder no longer selects it.
        found = MissingTagPredictionFinder._fetch_missing_predictions(session, 100)
        assert pic_id not in [p.id for p in found]
        assert Vault._count_missing_tag_predictions(session) == 0


class _RecordingWorkflow:
    """Minimal TaggingWorkflow stand-in that records the engine overrides it got.

    Mirrors the real contract: ``active_model_version`` qualifies the version
    with the plugin name for anything but the built-in tagger, so a backfill
    that failed to pin the override would stamp ``<plugin>@<version>`` here.
    """

    def __init__(self, configured_plugin):
        self._configured = configured_plugin
        self.overrides = []
        self.is_pixlstash_tagger_enabled = True

    def _resolve(self, engine_override):
        self.overrides.append(engine_override)
        return engine_override if engine_override is not None else self._configured

    def ensure_active_plugin_ready(self, engine_override=None):
        self._resolve(engine_override)

    def tag_images(self, image_paths, out_raw_scores=None, engine_override=None):
        self._resolve(engine_override)
        return {}

    def active_model_version(self, engine_override=None):
        active = self._resolve(engine_override)
        return "v7" if active == "pixlstash_tagger" else f"{active}@1.0"


class _FakeDB:
    image_root = "/images"

    def __init__(self):
        self.unprocessable_images = UnprocessableImageRegistry()

    def run_task(self, func, *args, priority=None, **kwargs):
        return 0


def _pixlstash_workflow(tagger):
    """A real `TaggingWorkflow` around a stand-in PixlStash tagger service."""
    # `ensure_tagging_ready` fetches the model first when due; this one is current.
    tagger.download_if_due = lambda: None
    inference = SimpleNamespace(
        lifecycle=ModelLifecycleManager("cpu"),
        wd14_service=None,
        pixlstash_tagger_service=tagger,
        pixlstash_tagger_version=lambda: 7,
    )
    return TaggingWorkflow(
        engine=inference,
        use_wd14=False,
        use_pixlstash_tagger=True,
        tagger_settings={"active_tag_plugin": "pixlstash_tagger"},
    )


def test_backfill_pins_to_the_pixlstash_tagger_even_when_a_plugin_is_active(tmp_path):
    """The backfill exists to recover *PixlStash tagger* confidences.

    It must not silently run whatever third-party plugin the UI has configured:
    that would stamp plugin-qualified rows, which are fenced out of anomaly
    scoring, defeating the point of the backfill.
    """
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        pic_id = _add_picture(session, "a.jpg", tags=["dog"])
        pic = session.get(Picture, pic_id)

        workflow = _RecordingWorkflow(configured_plugin="thirdparty_tagger")
        task = TagPredictionBackfillTask(
            _FakeDB(),
            workflow,
            [pic],
            resolve_source=joined_picture_path(_FakeDB.image_root),
        )
        task._run_task()

        # Every call pinned the built-in tagger, never the configured plugin.
        assert workflow.overrides == ["pixlstash_tagger"] * 3
        assert workflow.active_model_version("pixlstash_tagger") == "v7"


@pytest.mark.parametrize("scored", [True, False])
def test_backfill_drops_pictures_retagged_since_it_read_them(tmp_path, scored):
    """A retag mid-backfill must not get rows from the old pass (#1367).

    Scored: a plugin retag leaves only the sentinel, and the stale scores would
    become REJECTED built-in rows. Unscored (decode failure): a sidecar import
    replaces the tags, and the zero-confidence path would confirm them. Either
    way the dropped picture keeps no predictions, so a later sweep backfills it.
    """
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        retagged = _add_picture(session, "a.jpg", tags=["dog"])
        untouched = _add_picture(session, "b.jpg", tags=["cat"])
        pictures = [session.get(Picture, retagged), session.get(Picture, untouched)]

        class _Db(_FakeDB):
            image_root = str(tmp_path)
            tag_resets = TagResetRegistry()

            def run_task(self, func, *args, priority=None, **kwargs):
                return func(session, *args)

        class _RetagMidInference(_RecordingWorkflow):
            def tag_images(self, image_paths, out_raw_scores=None, **kwargs):
                # The reset lands while inference runs, rows first, then marked.
                session.exec(delete(Tag).where(Tag.picture_id == retagged))
                new_tag = TAG_PENDING_SENTINEL if scored else "wolf"
                session.add(Tag(picture_id=retagged, tag=new_tag))
                session.commit()
                db.tag_resets.mark_reset([retagged])
                if scored:
                    for path in image_paths:
                        out_raw_scores[path] = {"dog": 0.9, "cat": 0.8}
                return {}

        db = _Db()
        task = TagPredictionBackfillTask(
            db,
            _RetagMidInference(None),
            pictures,
            resolve_source=joined_picture_path(db.image_root),
        )
        task._run_task()

        rows = session.exec(select(TagPrediction.picture_id)).all()
        assert untouched in rows
        assert retagged not in rows


def test_backfill_holds_a_picture_on_an_unplugged_drive_rather_than_scoring_it_zero(
    tmp_path, monkeypatch
):
    """Zero-confidence rows would keep the picture out of the finder after the
    drive is back, so it gets none and is held until its folder returns. Its
    file is not opened while the drive is away."""
    opened = []
    real_open = Image.open

    def recording_open(fp, *args, **kwargs):
        opened.append(fp)
        return real_open(fp, *args, **kwargs)

    monkeypatch.setattr(Image, "open", recording_open)
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        pic_id = _add_picture(session, "a.jpg", tags=["dog"])

        class _Db(_FakeDB):
            image_root = str(tmp_path / "unplugged")

            def run_task(self, func, *args, priority=None, **kwargs):
                return func(session, *args)

        db = _Db()
        pictures = [session.get(Picture, pic_id)]
        TagPredictionBackfillTask(
            db,
            _RecordingWorkflow(None),
            pictures,
            resolve_source=joined_picture_path(db.image_root),
        ).run()

        assert session.exec(select(TagPrediction)).all() == []
        assert db.unprocessable_images.active_suppressed_ids() == {pic_id}
        assert opened == []


def test_backfill_script_stops_when_only_held_pictures_are_left(tmp_path, monkeypatch):
    """The task counts a held picture as not processed, so the script's fetch
    must leave it out, or every pass fetches and tags it again."""
    db_path = tmp_path / "vault.db"
    seed_db = VaultDatabase(str(db_path))
    try:
        seed_db.run_task(
            _add_picture, str(tmp_path / "unplugged" / "a.jpg"), tags=["dog"]
        )
    finally:
        seed_db.close()

    tagged_batches = []

    class _Tagger(_RecordingWorkflow):
        def suggested_task_size(self):
            return 8

        def tag_images(self, image_paths, out_raw_scores=None, engine_override=None):
            tagged_batches.append(image_paths)
            if len(tagged_batches) > 1:
                raise AssertionError("the script fetched the held picture again")
            return {}

    engine = SimpleNamespace(tagging_workflow=_Tagger(None), close=lambda: None)
    script_path = (
        Path(__file__).resolve().parents[1] / "scripts" / "backfill_tag_predictions.py"
    )
    spec = importlib.util.spec_from_file_location(
        "backfill_tag_predictions", script_path
    )
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(
        script, "InferenceEngine", SimpleNamespace(create=lambda **_: engine)
    )
    monkeypatch.setattr(sys, "argv", ["backfill_tag_predictions.py", str(db_path)])

    script.main()

    assert len(tagged_batches) == 1


def test_finder_captures_the_reset_generation_before_reading():
    """A retag landing during the finder's read still makes the task stale."""
    registry = TagResetRegistry()
    registry.mark_reset([99])  # before the finder ran: not stale
    picture = SimpleNamespace(id=1, file_path="a.jpg")

    class _Db:
        tag_resets = registry

        def run_immediate_read_task(self, fn, *args):
            registry.mark_reset([picture.id])
            return [picture]

    workflow = SimpleNamespace(
        is_pixlstash_tagger_enabled=True, suggested_task_size=lambda: 8
    )
    engine = SimpleNamespace(
        tagger_settings={"active_tag_plugin": "pixlstash_tagger"},
        tagging_workflow=workflow,
    )
    finder = MissingTagPredictionFinder(
        _Db(), engine_getter=lambda: engine, resolve_source=None
    )
    task = finder.find_task()

    assert registry.reset_since([picture.id, 99], task._reset_generation) == {1}


def test_a_tagger_that_cannot_load_fails_the_backfill_and_writes_nothing(tmp_path):
    """A failed load is not a batch of undecodable files: zero-confidence rows
    would keep every picture in it out of the finder for good."""
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        pic_id = _add_picture(session, "a.jpg", tags=["dog"])

        class _Db(_FakeDB):
            def run_task(self, func, *args, priority=None, **kwargs):
                return func(session, *args)

        tagger = SimpleNamespace(
            is_loaded=lambda: False, init_or_cpu_fallback=lambda: False
        )
        workflow = _pixlstash_workflow(tagger)
        task = TagPredictionBackfillTask(
            _Db(),
            workflow,
            [session.get(Picture, pic_id)],
            resolve_source=joined_picture_path(_Db.image_root),
        )
        with contextlib.suppress(RuntimeError):
            task.run()

        rows = session.exec(select(TagPrediction)).all()
        assert (task.status, rows) == (TaskStatus.FAILED, [])


def test_a_tagger_that_fails_partway_gives_zero_rows_only_to_a_file_that_will_not_decode(
    tmp_path,
):
    """A picture the tagger was given and never answered was not scored: zero
    rows would keep it out of the finder for good, so it gets none and the
    task fails, which pauses the finder."""
    Image.new("RGB", (8, 8)).save(tmp_path / "scored.png")
    Image.new("RGB", (8, 8)).save(tmp_path / "unanswered.png")
    (tmp_path / "broken.png").write_bytes(b"not a picture")
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        names = ("scored.png", "unanswered.png", "broken.png")
        ids = {name: _add_picture(session, name, tags=["dog"]) for name in names}

        class _Db(_FakeDB):
            image_root = str(tmp_path)

            def run_task(self, func, *args, priority=None, **kwargs):
                return func(session, *args)

        def answer_the_first_only(items, **kwargs):
            # As when inference fails on the batch after the first.
            first = items[0][0]
            return {first: ["dog"]}, {first: {"dog": 0.9}}

        tagger = SimpleNamespace(
            is_loaded=lambda: True,
            _image_size_full=8,
            tag_and_score_items=answer_the_first_only,
        )
        workflow = _pixlstash_workflow(tagger)
        pictures = [session.get(Picture, ids[name]) for name in names]
        task = TagPredictionBackfillTask(
            _Db(),
            workflow,
            pictures,
            resolve_source=joined_picture_path(_Db.image_root),
        )
        with contextlib.suppress(RuntimeError):
            task.run()

        rows = session.exec(
            select(TagPrediction.picture_id, TagPrediction.confidence)
        ).all()
        assert (task.status, sorted(rows)) == (
            TaskStatus.FAILED,
            [(ids["scored.png"], 0.9), (ids["broken.png"], 0.0)],
        )


def test_a_file_that_cannot_be_opened_for_now_is_read_again_rather_than_scored_zero(
    tmp_path, monkeypatch
):
    """Out of file handles, both the tagger's read and the decode check fail.
    Zero rows would keep the picture out of the finder for good, so it gets
    none and stays due, to be read again."""
    Image.new("RGB", (8, 8)).save(tmp_path / "scored.png")
    Image.new("RGB", (8, 8)).save(tmp_path / "busy.png")
    real_open = Image.open

    def open_out_of_handles(fp, *args, **kwargs):
        if str(fp).endswith("busy.png"):
            raise OSError(errno.EMFILE, "Too many open files", str(fp))
        return real_open(fp, *args, **kwargs)

    monkeypatch.setattr(Image, "open", open_out_of_handles)
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        names = ("scored.png", "busy.png")
        ids = {name: _add_picture(session, name, tags=["dog"]) for name in names}

        class _Db(_FakeDB):
            image_root = str(tmp_path)

            def run_task(self, func, *args, priority=None, **kwargs):
                return func(session, *args)

        def answer_all(items, **kwargs):
            keys = [key for key, _ in items]
            return {k: ["dog"] for k in keys}, {k: {"dog": 0.9} for k in keys}

        tagger = SimpleNamespace(
            is_loaded=lambda: True, _image_size_full=8, tag_and_score_items=answer_all
        )
        pictures = [session.get(Picture, ids[name]) for name in names]
        TagPredictionBackfillTask(
            _Db(),
            _pixlstash_workflow(tagger),
            pictures,
            resolve_source=joined_picture_path(_Db.image_root),
        ).run()

        rows = session.exec(
            select(TagPrediction.picture_id, TagPrediction.confidence)
        ).all()
        due = MissingTagPredictionFinder._fetch_missing_predictions(session, 100)
        assert (rows, [p.id for p in due]) == (
            [(ids["scored.png"], 0.9)],
            [ids["busy.png"]],
        )


def test_a_picture_the_tagger_always_fails_on_gets_zero_rows_after_the_limit(
    tmp_path, monkeypatch
):
    """The finder hands out pictures in id order, so one the tagger always
    fails on would lead every batch for good. After the limit it gets zero
    rows, as a file that does not decode does, and the backfill moves on."""
    monkeypatch.setattr(missing_tag_prediction_finder, "RETRY_AFTER_FAILURE_S", 0.0)
    names = ("bad.png", "a.png", "b.png", "c.png")
    for name in names:
        Image.new("RGB", (8, 8)).save(tmp_path / name)
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        ids = {name: _add_picture(session, name, tags=["dog"]) for name in names}

        class _Db(_FakeDB):
            image_root = str(tmp_path)
            tag_resets = TagResetRegistry()

            def run_immediate_read_task(self, fn, *args):
                return fn(session, *args)

            def run_task(self, func, *args, priority=None, **kwargs):
                return func(session, *args)

        def fail_on_bad(items, **kwargs):
            # As when the tagger cannot preprocess one picture.
            keys = [key for key, _ in items if not key.endswith("bad.png")]
            return {k: ["dog"] for k in keys}, {k: {"dog": 0.9} for k in keys}

        tagger = SimpleNamespace(
            is_loaded=lambda: True, _image_size_full=8, tag_and_score_items=fail_on_bad
        )
        workflow = _pixlstash_workflow(tagger)
        workflow.suggested_task_size = lambda: 2
        engine_state = SimpleNamespace(
            tagger_settings={"active_tag_plugin": "pixlstash_tagger"},
            tagging_workflow=workflow,
        )
        finder = MissingTagPredictionFinder(
            _Db(),
            engine_getter=lambda: engine_state,
            resolve_source=joined_picture_path(_Db.image_root),
        )
        for _ in range(TAGGER_FAILURE_LIMIT):
            task = finder.find_task()
            error = None
            try:
                task.run()
            except RuntimeError as exc:
                error = exc
            finder.on_task_complete(task, error)

        rows = session.exec(
            select(TagPrediction.picture_id, TagPrediction.confidence)
        ).all()
        expected = [(ids["bad.png"], 0.0)] + [(ids[n], 0.9) for n in names[1:]]
        assert (sorted(rows), finder.find_task()) == (sorted(expected), None)


def test_a_tagger_that_answers_none_of_several_pictures_gives_only_the_first_zero_rows(
    tmp_path,
):
    """A failed inference stops the tagger for the rest of the batch, so a
    pass that answers none of several pictures counts only the first: a fault
    in the tagger zeroes one picture, not the batch, and pictures the tagger
    can never prepare still leave the head of the queue."""
    names = ("a.png", "b.png")
    for name in names:
        Image.new("RGB", (8, 8)).save(tmp_path / name)
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        ids = [_add_picture(session, name, tags=["dog"]) for name in names]

        class _Db(_FakeDB):
            image_root = str(tmp_path)

            def run_task(self, func, *args, priority=None, **kwargs):
                return func(session, *args)

        tagger = SimpleNamespace(
            is_loaded=lambda: True,
            _image_size_full=8,
            tag_and_score_items=lambda items, **kwargs: ({}, {}),
        )
        workflow = _pixlstash_workflow(tagger)
        db, failures = _Db(), {}
        for _ in range(TAGGER_FAILURE_LIMIT):
            pictures = [session.get(Picture, pid) for pid in ids]
            task = TagPredictionBackfillTask(
                db,
                workflow,
                pictures,
                tagger_failures=failures,
                resolve_source=joined_picture_path(db.image_root),
            )
            with contextlib.suppress(RuntimeError):
                task.run()

        rows = session.exec(
            select(TagPrediction.picture_id, TagPrediction.confidence)
        ).all()
        due = MissingTagPredictionFinder._fetch_missing_predictions(session, 100)
        assert (rows, [p.id for p in due]) == ([(ids[0], 0.0)], ids[1:])


def test_a_file_that_stays_unreadable_is_held_rather_than_scored_zero(
    tmp_path, monkeypatch
):
    """A file another program keeps open fails every read. Zero rows would
    keep it out of the finder for good, so after the last read again it is
    held until its file changes."""
    Image.new("RGB", (8, 8)).save(tmp_path / "busy.png")

    def open_busy(fp, *args, **kwargs):
        raise OSError(errno.EBUSY, "Device or resource busy", str(fp))

    monkeypatch.setattr(Image, "open", open_busy)
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        busy = _add_picture(session, "busy.png", tags=["dog"])

        class _Db(_FakeDB):
            image_root = str(tmp_path)

            def run_task(self, func, *args, priority=None, **kwargs):
                return func(session, *args)

        tagger = SimpleNamespace(
            is_loaded=lambda: True,
            _image_size_full=8,
            tag_and_score_items=lambda items, **kwargs: ({}, {}),
        )
        workflow = _pixlstash_workflow(tagger)
        db = _Db()
        for _ in range(UnprocessableImageRegistry.TRANSIENT_MISS_LIMIT):
            pictures = [session.get(Picture, busy)]
            TagPredictionBackfillTask(
                db,
                workflow,
                pictures,
                resolve_source=joined_picture_path(db.image_root),
            ).run()

        rows = session.exec(select(TagPrediction)).all()
        held = db.unprocessable_images.active_suppressed_ids()
        assert (rows, held) == ([], {busy})


def test_failed_reads_with_a_good_read_between_them_do_not_hold_the_picture(
    tmp_path, monkeypatch
):
    """A network mount that fails now and then fails a few reads of the same
    picture over a long session. Only failures with no good read between them
    hold it."""
    Image.new("RGB", (8, 8)).save(tmp_path / "flaky.png")
    real_open = Image.open
    reads_fail = True

    def open_flaky(fp, *args, **kwargs):
        if reads_fail:
            raise OSError(errno.EIO, "Input/output error", str(fp))
        return real_open(fp, *args, **kwargs)

    monkeypatch.setattr(Image, "open", open_flaky)
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        flaky = _add_picture(session, "flaky.png", tags=["dog"])

        class _Db(_FakeDB):
            image_root = str(tmp_path)

            def run_task(self, func, *args, priority=None, **kwargs):
                return func(session, *args)

        def answer_all(items, **kwargs):
            keys = [key for key, _ in items]
            return {k: ["dog"] for k in keys}, {k: {"dog": 0.9} for k in keys}

        tagger = SimpleNamespace(
            is_loaded=lambda: True, _image_size_full=8, tag_and_score_items=answer_all
        )
        workflow = _pixlstash_workflow(tagger)
        db = _Db()
        limit = UnprocessableImageRegistry.TRANSIENT_MISS_LIMIT
        for fail in [True, False] + [True] * (limit - 1):
            reads_fail = fail
            pictures = [session.get(Picture, flaky)]
            TagPredictionBackfillTask(
                db,
                workflow,
                pictures,
                resolve_source=joined_picture_path(db.image_root),
            ).run()

        assert db.unprocessable_images.active_suppressed_ids() == set()


def test_a_picture_that_is_not_handed_out_again_leaves_the_failure_count(tmp_path):
    """A picture deleted, held or retagged after a failure is not handed out
    again, so its count would stay until a restart. A counting pass keeps
    only the pictures it failed on."""
    names = ("a.png", "bad.png", "c.png")
    for name in names:
        Image.new("RGB", (8, 8)).save(tmp_path / name)
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        ids = {name: _add_picture(session, name, tags=["dog"]) for name in names}

        class _Db(_FakeDB):
            image_root = str(tmp_path)

            def run_task(self, func, *args, priority=None, **kwargs):
                return func(session, *args)

        def fail_on_bad(items, **kwargs):
            keys = [key for key, _ in items if not key.endswith("bad.png")]
            return {k: ["dog"] for k in keys}, {k: {"dog": 0.9} for k in keys}

        tagger = SimpleNamespace(
            is_loaded=lambda: True, _image_size_full=8, tag_and_score_items=fail_on_bad
        )
        workflow = _pixlstash_workflow(tagger)
        db, failures = _Db(), {}
        first = [session.get(Picture, ids[name]) for name in ("a.png", "bad.png")]
        with contextlib.suppress(RuntimeError):
            TagPredictionBackfillTask(
                db,
                workflow,
                first,
                tagger_failures=failures,
                resolve_source=joined_picture_path(db.image_root),
            ).run()
        counted = dict(failures)
        # bad.png is deleted before the next pass, so only c.png is handed out.
        then = [session.get(Picture, ids["c.png"])]
        TagPredictionBackfillTask(
            db,
            workflow,
            then,
            tagger_failures=failures,
            resolve_source=joined_picture_path(db.image_root),
        ).run()

        assert (counted, failures) == ({ids["bad.png"]: 1}, {})


def test_saving_the_tagger_settings_ends_a_tagging_pause(tmp_path):
    """Wrong if turning a tagger or captioner back on in the settings leaves
    its work waiting out the rest of a pause a failed load put on it. A
    captioner that failed three times would wait until a restart."""
    with Vault(image_root=str(tmp_path)) as vault:
        tagging = vault._planner_work_finders[TaskType.TAGGER]
        backfill = vault._planner_work_finders[TaskType.TAG_PREDICTION_BACKFILL]
        tagging._paused_until = {"pixlstash_tagger": float("inf")}
        backfill._paused_until = float("inf")
        captioning = vault._planner_work_finders[TaskType.DESCRIPTION]
        captioning._failed_tries = {"florence2": 3, "joycaption": 3}
        captioning._waits_until = dict.fromkeys(captioning._failed_tries, float("inf"))

        # A finished download ends the wait of the plugin it was for.
        vault.resume_tagging("florence2")
        assert captioning._failed_tries == {"joycaption": 3}
        assert captioning._waits_until == {"joycaption": float("inf")}

        vault.set_tagger_settings({"active_tag_plugin": "pixlstash_tagger"})

        assert (tagging._paused_until, backfill._paused_until) == ({}, 0.0)
        assert (captioning._failed_tries, captioning._waits_until) == ({}, {})


def test_a_failed_backfill_pauses_the_finder_but_a_stopped_one_does_not():
    """Retrying a tagger that cannot load on every planner sweep would load it
    over and over; a stop to make room on the GPU, or a GPU that was full for
    a moment, says nothing about it."""
    picture = SimpleNamespace(id=1, file_path="a.jpg")

    class _Db:
        tag_resets = TagResetRegistry()

        def run_immediate_read_task(self, fn, *args):
            return [picture]

    workflow = SimpleNamespace(
        is_pixlstash_tagger_enabled=True, suggested_task_size=lambda: 8
    )
    engine = SimpleNamespace(
        tagger_settings={"active_tag_plugin": "pixlstash_tagger"},
        tagging_workflow=workflow,
    )
    finder = MissingTagPredictionFinder(
        _Db(), engine_getter=lambda: engine, resolve_source=None
    )

    finder.on_task_complete(finder.find_task(), TaskCancelledError("preempted"))
    finder.on_task_complete(finder.find_task(), RuntimeError("CUDA out of memory"))
    task = finder.find_task()
    assert task is not None, "a GPU that was full for a moment is no pause"
    finder.on_task_complete(
        task, LibraryRootsUnavailable("the folder list cannot be read")
    )
    task = finder.find_task()
    assert task is not None, "an unreadable folder list is no pause"
    finder.on_task_complete(task, RuntimeError("the tagger could not be loaded"))
    assert finder.find_task() is None

    # Wrong if another tagger's download, or nothing at all, ends the pause.
    finder.resume("wd14")
    assert finder.find_task() is None
    finder.resume("pixlstash_tagger")
    assert finder.find_task() is not None, "the tagger's files arrived"
