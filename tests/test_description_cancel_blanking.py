"""A cancelled description batch must not blank the pictures it skipped.

Cancelling mid-batch makes the workflow return early with a partial result. If
``DescriptionTask`` then writes ``""`` to every picture the workflow did not
caption, those pictures are permanently uncaptionable: ``MissingDescriptionFinder``
selects only ``NULL`` or a ``__description::`` sentinel, and an empty string is
neither. So a cancel must persist nothing for the pictures it skipped, while a
genuine failure must still blank - that is what stops an uncaptionable picture
being retried for ever. Either write goes only over the description the batch
read, so a caption a person writes while the batch runs is kept.

Three tests cover the routing rather than the writes: the cancel event is the
task's own (the workflow object running a batch is not always the one the task
was constructed with), it is checked per picture in the Florence video loop, and
``BaseTask.run`` refuses a task cancelled before it started while still reporting
COMPLETED for one that returned normally.

Deliberately Server-free. An in-memory SQLite engine and a two-method stub are
everything ``DescriptionTask`` and the finder's query touch, so this file builds
no environment (CLAUDE.md, "Tests: reuse the environment, don't rebuild it") and
costs milliseconds rather than the ~1.35 s a ``Server`` does.
"""

import contextlib
import subprocess
import sys
import threading
import types

import pytest
from sqlmodel import Session, SQLModel, create_engine

from pixlstash.db_models import Picture, make_description_sentinel
from pixlstash.db_models.picture_move import PictureMove
from pixlstash.inference.workflows.description import DescriptionWorkflow
from pixlstash.tagger_plugins import registry
from pixlstash.tagger_plugins.florence2 import Florence2Service
from pixlstash.task_runner import TaskCancelledError
from pixlstash.tasks.base_task import BaseTask, TaskStatus
from pixlstash.tasks import missing_description_finder
from pixlstash.tasks.description_task import DescriptionTask
from pixlstash.tasks.missing_description_finder import MissingDescriptionFinder
from pixlstash.utils.path_utils import LibraryRootsUnavailable
from pixlstash.utils.unprocessable_image_registry import UnprocessableImageRegistry
from pixlstash.vault import Vault


class _StubDB:
    """The parts of VaultDatabase ``DescriptionTask`` uses."""

    image_root = None

    def __init__(self):
        self._engine = create_engine("sqlite://")
        SQLModel.metadata.create_all(self._engine)
        self.unprocessable_images = UnprocessableImageRegistry()

    def run_task(self, func, *args, priority=None, **kwargs):
        with Session(self._engine) as session:
            return func(session, *args, **kwargs)

    def run_immediate_read_task(self, func, *args, **kwargs):
        return self.run_task(func, *args, **kwargs)


def _seed(db, count):
    def insert(session):
        ids = []
        for n in range(count):
            pic = Picture(
                file_path=f"/nonexistent/cancel-{n}.png",
                format="png",
                width=8,
                height=8,
                pixel_sha=f"cancel-{n}",
            )
            session.add(pic)
            session.flush()
            ids.append(int(pic.id))
        session.commit()
        return ids

    return db.run_task(insert)


class _CancelledMidBatchWorkflow:
    """Captions the first picture, then takes the cancel the runner would send."""

    tagger_settings = {"active_description_plugin": "florence2"}

    def __init__(self):
        self.task = None
        self.stop_event = None

    def generate_batch(self, pictures, engine_override=None, stop_event=None):
        first = pictures[0]
        self.task.on_cancel()  # what TaskRunner.stop() does to an active task
        self.stop_event = stop_event
        return {first.id: "captioned-before-the-cancel"}

    def estimate_vram_mb(self, image_count, plugin_name=None):
        return 0


def _run_cancelled_batch(db, picture_ids):
    workflow = _CancelledMidBatchWorkflow()
    pics = [types.SimpleNamespace(id=pid, description=None) for pid in picture_ids]
    task = DescriptionTask(db, workflow, pics)
    workflow.task = task
    task._run_task()
    return task, workflow


def _descriptions(db, picture_ids):
    return db.run_immediate_read_task(
        lambda s: [s.get(Picture, pid).description for pid in picture_ids]
    )


def _selectable(db):
    return {
        p.id
        for p in db.run_immediate_read_task(
            lambda s: MissingDescriptionFinder._fetch_missing_descriptions(s, 100)
        )
    }


def test_cancelled_batch_leaves_skipped_pictures_uncaptioned_not_blank():
    """The blocker: a picture the cancel skipped keeps a NULL description, so the
    finder picks it up again. An empty string is a permanent, silent exclusion."""
    db = _StubDB()
    captioned, skipped = _seed(db, 2)

    task, workflow = _run_cancelled_batch(db, [captioned, skipped])
    got_captioned, got_skipped = _descriptions(db, [captioned, skipped])

    assert workflow.stop_event is task._cancel_event, (
        "the task must hand the workflow its own cancel event; a workflow that "
        "owns the event is the wrong object under CPU spillover, which builds a "
        "fresh DescriptionWorkflow on every access"
    )

    assert got_captioned == "captioned-before-the-cancel"
    assert got_skipped is None, (
        f"the cancelled batch wrote {got_skipped!r} to a picture it never "
        "captioned; MissingDescriptionFinder selects only NULL or a "
        "__description:: sentinel, so that picture can never be captioned again"
    )

    selectable = _selectable(db)
    assert skipped in selectable, "skipped picture must be re-queued"
    assert captioned not in selectable, "captioned picture must not be re-queued"


def test_cancelled_batch_does_not_destroy_a_pending_recaption_request():
    """A ``__description::`` sentinel is a user asking for a re-caption. A cancel
    must not consume the request by overwriting it with an empty string."""
    db = _StubDB()
    (pending,) = _seed(db, 1)

    def set_sentinel(session):
        pic = session.get(Picture, pending)
        pic.description = "__description::joycaption"
        session.add(pic)
        session.commit()

    db.run_task(set_sentinel)
    # One picture, and the workflow cancels after captioning pictures[0] - so the
    # batch that carries only this picture returns a caption for it. Give it a
    # second, unrelated picture so this one is the skipped half.
    (filler,) = _seed(db, 1)
    _run_cancelled_batch(db, [filler, pending])

    (got,) = _descriptions(db, [pending])
    assert got == "__description::joycaption", (
        f"the cancel overwrote a pending re-caption request with {got!r}"
    )
    assert pending in _selectable(db)


@pytest.mark.parametrize("per_picture", [False, True], ids=["empty", "per-picture"])
def test_a_genuine_failure_still_clears_the_description(tmp_path, per_picture):
    """Guard against over-correcting. Blanking on a real failure is deliberate -
    it is what stops a picture the model cannot caption being retried for ever -
    so the fix must key on cancellation, not on 'no caption came back'."""
    db = _StubDB()
    (failed,) = _seed(db, 1)

    class _FailingWorkflow:
        tagger_settings = {"active_description_plugin": "florence2"}
        resolve_source = staticmethod(lambda stored: stored)

        def generate_batch(self, pictures, engine_override=None, stop_event=None):
            # Florence answers None for each file it cannot open.
            return {pic.id: None for pic in pictures} if per_picture else {}

        def estimate_vram_mb(self, image_count, plugin_name=None):
            return 0

    # In a folder that is there: one that is missing is an unplugged drive.
    path = tmp_path / "failed.png"
    path.write_bytes(b"not a picture")
    pics = [types.SimpleNamespace(id=failed, description=None, file_path=str(path))]
    DescriptionTask(db, _FailingWorkflow(), pics)._run_task()

    (got,) = _descriptions(db, [failed])
    assert got == ""
    assert failed not in _selectable(db)


def test_a_captioner_that_cannot_load_leaves_the_pictures_waiting(
    tmp_path, monkeypatch
):
    """``Florence2Service`` logs a failed load and carries on unloaded, and an
    unloaded service answers every batch with no captions, as it does for files
    it cannot read. The load failure says nothing about the pictures, so they
    keep their description and stay selectable, and the task fails so the
    finder hears of it."""
    db = _StubDB()
    ids = _seed(db, 2)
    pics = []
    for pid in ids:
        path = tmp_path / f"waiting-{pid}.png"
        path.write_bytes(b"fake-picture-bytes")  # a folder that is there
        pics.append(
            types.SimpleNamespace(id=pid, description=None, file_path=str(path))
        )

    service = Florence2Service(device="cpu")

    def offline(device, dtype):
        raise OSError("fake: no cached Florence-2 weights and no network")

    monkeypatch.setattr(service, "_load_model", offline)
    engine = types.SimpleNamespace(
        tagger_settings={"active_description_plugin": "florence2"},
        ensure_captioning_ready=service.ensure_ready,
        florence_service=service,
    )
    task = DescriptionTask(
        db, DescriptionWorkflow(engine, resolve_source=lambda stored, **_: stored), pics
    )

    with contextlib.suppress(RuntimeError):
        task.run()

    assert _descriptions(db, ids) == [None, None], (
        "a captioner that failed to load blanked the batch; an empty "
        "description is never selected again, so these pictures are never "
        "captioned once the model is back"
    )
    assert set(ids) <= _selectable(db)
    assert task.status == TaskStatus.FAILED


def test_a_requested_captioner_that_cannot_load_keeps_the_request(monkeypatch):
    """A caption asked of a named plugin does not fall back to Florence-2, so
    when that plugin cannot load, the request waits for a later try."""
    db = _StubDB()
    (pid,) = _seed(db, 1)
    sentinel = make_description_sentinel("offline_captioner")

    def set_sentinel(session):
        session.get(Picture, pid).description = sentinel
        session.commit()

    db.run_task(set_sentinel)

    def offline(params):
        raise OSError("fake: no cached weights and no network")

    plugin = types.SimpleNamespace(
        supports_descriptions=True, default_params=dict, init=offline
    )
    monkeypatch.setattr(
        registry,
        "get_tagger_plugin_manager",
        lambda: types.SimpleNamespace(get_plugin=lambda name: plugin),
    )
    engine = types.SimpleNamespace(
        device="cpu",
        tagger_settings={"active_description_plugin": "florence2", "plugins": {}},
    )
    pics = [types.SimpleNamespace(id=pid, description=sentinel, file_path=None)]
    task = DescriptionTask(
        db,
        DescriptionWorkflow(engine, resolve_source=lambda stored, **_: stored),
        pics,
        engine_override="offline_captioner",
    )

    with contextlib.suppress(OSError):
        task.run()

    assert _descriptions(db, [pid]) == [sentinel], (
        "a requested captioner that failed to load blanked the picture and "
        "dropped the request"
    )


def test_a_failed_caption_task_pauses_the_finder_and_a_cancel_does_not():
    """Without a pause a captioner that cannot load is tried again on every
    planner sweep. A cancel (ComfyUI taking the GPU), a full GPU or a folder
    list that cannot be read says nothing about the captioner, so those endings
    leave the finder running."""
    db = _StubDB()
    _seed(db, 1)
    engine = types.SimpleNamespace(
        tagger_settings={"active_description_plugin": "florence2"},
        description_batch_size=lambda: 8,
        description_workflow=None,
    )
    finder = MissingDescriptionFinder(db, lambda: engine)

    task = finder.find_task()
    for ending in (
        TaskCancelledError("fake: preempted for ComfyUI"),
        RuntimeError("fake: CUDA_ERROR_OUT_OF_MEMORY"),
        LibraryRootsUnavailable("fake: the folder list cannot be read"),
    ):
        finder.on_task_complete(task, ending)
        task = finder.find_task()
        assert task is not None, f"the finder paused after {ending!r}"

    finder.on_task_complete(task, RuntimeError("fake: Florence-2 did not load"))

    assert finder.find_task() is None, (
        "the finder handed out the batch again straight after a failed task"
    )


def test_a_failed_request_for_a_named_captioner_holds_up_only_that_request(
    monkeypatch,
):
    """A request naming a captioner that fails waits on its own, so the active
    captioner keeps working through the rest, and the request is tried again
    once the wait is over."""
    clock = [1000.0]
    monkeypatch.setattr(
        missing_description_finder,
        "time",
        types.SimpleNamespace(monotonic=lambda: clock[0]),
    )
    db = _StubDB()
    requested, waiting = _seed(db, 2)

    def set_sentinel(session):
        session.get(Picture, requested).description = make_description_sentinel(
            "offline_captioner"
        )
        session.commit()

    db.run_task(set_sentinel)
    engine = types.SimpleNamespace(
        tagger_settings={"active_description_plugin": "florence2"},
        description_batch_size=lambda: 8,
        description_workflow=None,
    )
    finder = MissingDescriptionFinder(db, lambda: engine)

    task = finder.find_task()
    assert task.params["picture_ids"] == [requested]
    finder.on_task_complete(task, OSError("fake: offline_captioner did not load"))

    task = finder.find_task()
    assert task is not None and task.params["picture_ids"] == [waiting], (
        "a failed request for a named captioner held up the active captioner"
    )

    finder.on_task_complete(task, None)
    clock[0] += missing_description_finder.RETRY_AFTER_FAILURE_S
    task = finder.find_task()
    assert task is not None and task.params["picture_ids"] == [requested], (
        "the failed request was not tried again after the wait"
    )

    for _ in range(missing_description_finder.MAX_FAILED_TRIES - 1):
        finder.on_task_complete(task, OSError("fake: offline_captioner did not load"))
        clock[0] += missing_description_finder.RETRY_AFTER_FAILURE_S
        task = finder.find_task()
    assert task is not None and task.params["picture_ids"] == [waiting], (
        "a request whose captioner failed every try was tried again, or its "
        "failures stopped the active captioner"
    )


def test_a_captioner_that_keeps_failing_is_not_tried_again(monkeypatch):
    """The wait after a failed task spaces out the tries of a captioner that
    cannot load, and the count of failures in a row bounds them. A task that
    succeeds starts the count again, so failures far apart do not add up, and
    a captioner chosen after the one given up on starts at once."""
    clock = [1000.0]
    monkeypatch.setattr(
        missing_description_finder,
        "time",
        types.SimpleNamespace(monotonic=lambda: clock[0]),
    )
    db = _StubDB()
    _seed(db, 1)
    engine = types.SimpleNamespace(
        tagger_settings={"active_description_plugin": "florence2"},
        description_batch_size=lambda: 8,
        description_workflow=None,
    )
    finder = MissingDescriptionFinder(db, lambda: engine)
    tries = missing_description_finder.MAX_FAILED_TRIES

    def fail_once():
        task = finder.find_task()
        assert task is not None, (
            "the captioner was not tried again after the wait, or failures "
            "before and after a success were added up"
        )
        finder.on_task_complete(task, RuntimeError("fake: Florence-2 did not load"))
        clock[0] += missing_description_finder.RETRY_AFTER_FAILURE_S

    for _ in range(tries - 1):
        fail_once()
    finder.on_task_complete(finder.find_task(), None)
    for _ in range(tries):
        fail_once()
    assert finder.find_task() is None, (
        f"a captioner that failed {tries} times in a row was tried again"
    )

    engine.tagger_settings["active_description_plugin"] = "joycaption"
    assert finder.find_task() is not None, (
        "giving up on a captioner held back the one chosen after it"
    )


def test_a_captioner_given_up_on_holds_back_only_its_own_work(monkeypatch):
    """Once a named captioner reaches the bound, no batch that names it is
    handed out, and a picture asked of another captioner is captioned."""
    clock = [1000.0]
    monkeypatch.setattr(
        missing_description_finder,
        "time",
        types.SimpleNamespace(monotonic=lambda: clock[0]),
    )
    db = _StubDB()
    first, second = _seed(db, 2)

    def request(pid, name):
        def set_sentinel(session):
            session.get(Picture, pid).description = make_description_sentinel(name)
            session.commit()

        db.run_task(set_sentinel)

    request(first, "offline_captioner")
    request(second, "offline_captioner")
    engine = types.SimpleNamespace(
        tagger_settings={"active_description_plugin": "florence2"},
        description_batch_size=lambda: 1,
        description_workflow=None,
    )
    finder = MissingDescriptionFinder(db, lambda: engine)
    failed = OSError("fake: offline_captioner did not load")

    for _ in range(missing_description_finder.MAX_FAILED_TRIES):
        finder.on_task_complete(finder.find_task(), failed)
        clock[0] += missing_description_finder.RETRY_AFTER_FAILURE_S
    assert finder.find_task() is None, (
        "a captioner given up on was handed another batch that names it"
    )

    request(first, "other_captioner")
    task = finder.find_task()
    assert task is not None and task.params["picture_ids"] == [first], (
        "a picture asked of another captioner stayed held after the one it "
        "first named was given up on"
    )


def test_a_failed_batch_holds_back_only_the_captioner_that_ran_it():
    """The wait after a failed batch is for the captioner that ran it, so a
    captioner chosen after it, or a request naming another, starts at once."""
    db = _StubDB()
    (pid,) = _seed(db, 1)
    engine = types.SimpleNamespace(
        tagger_settings={"active_description_plugin": "florence2"},
        description_batch_size=lambda: 8,
        description_workflow=None,
    )
    finder = MissingDescriptionFinder(db, lambda: engine)
    finder.on_task_complete(
        finder.find_task(), RuntimeError("fake: Florence-2 did not load")
    )

    engine.tagger_settings["active_description_plugin"] = "joycaption"
    task = finder.find_task()
    assert task is not None, (
        "a failed batch held back the captioner chosen after the one that ran it"
    )
    finder.on_task_complete(task, TaskCancelledError("fake: preempted for ComfyUI"))

    engine.tagger_settings["active_description_plugin"] = "florence2"

    def request_other(session):
        session.get(Picture, pid).description = make_description_sentinel(
            "other_captioner"
        )
        session.commit()

    db.run_task(request_other)
    assert finder.find_task() is not None, (
        "a failed batch held back a request naming another captioner"
    )


def test_a_batch_does_not_count_for_the_captioner_active_when_it_ends(monkeypatch):
    """The active captioner can change while a batch runs; the batch's result
    counts for the captioner it ran with."""
    clock = [1000.0]
    monkeypatch.setattr(
        missing_description_finder,
        "time",
        types.SimpleNamespace(monotonic=lambda: clock[0]),
    )
    db = _StubDB()
    _seed(db, 1)
    settings = {"active_description_plugin": "joycaption"}
    engine = types.SimpleNamespace(
        tagger_settings=settings,
        description_batch_size=lambda: 8,
        description_workflow=None,
    )
    finder = MissingDescriptionFinder(db, lambda: engine)
    failed = RuntimeError("fake: JoyCaption did not load")

    for _ in range(missing_description_finder.MAX_FAILED_TRIES - 1):
        finder.on_task_complete(finder.find_task(), failed)
        clock[0] += missing_description_finder.RETRY_AFTER_FAILURE_S
    settings["active_description_plugin"] = "florence2"
    task = finder.find_task()
    settings["active_description_plugin"] = "joycaption"
    finder.on_task_complete(task, None)
    finder.on_task_complete(finder.find_task(), failed)
    clock[0] += missing_description_finder.RETRY_AFTER_FAILURE_S

    assert finder.find_task() is None, (
        "a batch Florence-2 ran was counted for the captioner active when it ended"
    )


def test_a_batch_counts_for_the_captioner_it_runs_with():
    """The workflow runs the captioner active when the batch starts, which can
    differ from the one active when the batch was handed out."""
    db = _StubDB()
    _seed(db, 1)
    settings = {"active_description_plugin": "florence2"}

    def not_loaded(pictures, engine_override=None, stop_event=None):
        raise RuntimeError("fake: JoyCaption did not load")

    engine = types.SimpleNamespace(
        tagger_settings=settings,
        description_batch_size=lambda: 8,
        description_workflow=types.SimpleNamespace(
            tagger_settings=settings, generate_batch=not_loaded
        ),
    )
    finder = MissingDescriptionFinder(db, lambda: engine)
    task = finder.find_task()
    settings["active_description_plugin"] = "joycaption"
    with pytest.raises(RuntimeError) as failed:
        task._run_task()
    finder.on_task_complete(task, failed.value)

    assert finder.find_task() is None, (
        "a batch JoyCaption ran was counted for the captioner active when it "
        "was handed out"
    )


def test_a_batch_that_fails_during_a_sweep_is_not_handed_out_again():
    """The planner frees a task's slot before it calls the finder's completion
    callback, so a sweep can read candidates while a failed batch's wait is
    recorded and its pictures released."""
    db = _StubDB()
    _seed(db, 1)
    engine = types.SimpleNamespace(
        tagger_settings={"active_description_plugin": "florence2"},
        description_batch_size=lambda: 8,
        description_workflow=None,
    )
    finder = MissingDescriptionFinder(db, lambda: engine)
    task = finder.find_task()
    read = db.run_immediate_read_task

    def read_while_the_task_fails(func, *args, **kwargs):
        pictures = read(func, *args, **kwargs)
        db.run_immediate_read_task = read
        finder.on_task_complete(task, RuntimeError("fake: Florence-2 did not load"))
        return pictures

    db.run_immediate_read_task = read_while_the_task_fails
    assert finder.find_task() is None, (
        "a batch that failed while a sweep read its candidates was handed out again"
    )


def test_the_task_runner_imports_first_in_a_fresh_process():
    """The runner imports ``pixlstash.tasks``, which imports the finder, so a
    finder that imports from the runner finds it half loaded. The rest of
    this file imports the tasks first, which hides the cycle."""
    result = subprocess.run(
        [sys.executable, "-c", "from pixlstash.task_runner import TaskRunner"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]


def test_a_picture_that_moved_while_it_was_captioned_is_tried_again(tmp_path):
    """The layout engine files a new picture a few seconds after it is imported,
    which can be while its caption task still holds the old path.

    The file is missing there because it moved, so nothing is known about the
    picture: wrong if its description is blanked, which excludes it for good.
    The move is seen once the row is repointed and also before, when only the
    journal (committed ahead of the rename) says so. A file that is gone, or is
    there and cannot be read, still blanks, or it would be retried for ever.
    A real vault, because it is what tells the task about a move."""
    names = ["filed", "moving", "deleted", "unreadable"]
    (tmp_path / "Unassigned").mkdir()
    (tmp_path / "Somebody").mkdir()
    (tmp_path / "Unassigned" / "unreadable.png").write_bytes(b"not a picture")
    for name in ("filed", "moving"):
        (tmp_path / "Somebody" / f"{name}.png").write_bytes(b"fake-picture-bytes")

    def seed(session):
        ids = []
        for name in names:
            folder = "Somebody" if name == "filed" else "Unassigned"
            pic = Picture(file_path=f"{folder}/{name}.png", pixel_sha=name)
            session.add(pic)
            session.flush()
            ids.append(int(pic.id))
        session.add(
            PictureMove(
                picture_id=ids[1],
                old_path="Unassigned/moving.png",
                new_path="Somebody/moving.png",
            )
        )
        session.commit()
        return ids

    class _NothingOpens:
        tagger_settings = {"active_description_plugin": "florence2"}
        resolve_source = staticmethod(lambda stored: stored)

        def generate_batch(self, pictures, engine_override=None, stop_event=None):
            return {pic.id: None for pic in pictures}

        def estimate_vram_mb(self, image_count, plugin_name=None):
            return 0

    with Vault(image_root=str(tmp_path), planner_finders=()) as vault:
        db = vault.db
        ids = db.run_task(seed)
        # As the finder read them, before any of it happened.
        handed = [
            types.SimpleNamespace(
                id=pid, description=None, file_path=f"Unassigned/{name}.png"
            )
            for pid, name in zip(ids, names)
        ]
        DescriptionTask(db, _NothingOpens(), handed)._run_task()
        assert dict(zip(names, _descriptions(db, ids))) == {
            "filed": None,
            "moving": None,
            "deleted": "",
            "unreadable": "",
        }
        assert _selectable(db) == set(ids[:2])
        # Skipped, not held: the next sweep reads them at the new path.
        assert not db.unprocessable_images.active_suppressed_ids()


@pytest.mark.parametrize(
    ("persons_value", "model_gives_it"),
    [
        ("fake-person-caption", "fake-caption"),
        ("fake-person-caption", None),
        (make_description_sentinel("fake-engine"), "fake-caption"),
    ],
    ids=["caption-over-caption", "blank-over-caption", "caption-over-request"],
)
def test_a_description_a_person_writes_while_the_batch_runs_is_kept(
    tmp_path, persons_value, model_gives_it
):
    """The batch reads the description before inference and writes after it,
    minutes later on a slow model. A person who types a caption in between, or
    asks for a caption from another engine, keeps what they did: the batch
    writes only where the description is still the one it read."""
    db = _StubDB()
    edited, untouched = _seed(db, 2)
    paths = [tmp_path / "edited.png", tmp_path / "untouched.png"]
    for path in paths:
        path.write_bytes(b"fake-picture-bytes")  # a folder that is there
    handed = [
        types.SimpleNamespace(id=pid, description=None, file_path=str(path))
        for pid, path in zip([edited, untouched], paths)
    ]

    class _EditedMidBatchWorkflow:
        tagger_settings = {"active_description_plugin": "florence2"}
        resolve_source = staticmethod(lambda stored: stored)

        def generate_batch(self, pictures, engine_override=None, stop_event=None):
            def write(session):
                pic = session.get(Picture, edited)
                pic.description = persons_value
                session.add(pic)
                session.commit()

            db.run_task(write)  # the person's edit lands during inference
            return {edited: model_gives_it, untouched: "fake-caption"}

        def estimate_vram_mb(self, image_count, plugin_name=None):
            return 0

    result = DescriptionTask(db, _EditedMidBatchWorkflow(), handed)._run_task()

    assert _descriptions(db, [edited, untouched]) == [persons_value, "fake-caption"]
    assert [pid for _, pid, _, _ in result["changed"]] == [untouched]


def test_a_cancel_stops_the_florence_video_loop_before_the_next_video():
    """Videos are captioned one at a time in ``_generate_batch_florence``'s first
    loop, and a video is the slowest single item there is - so the check has to
    be in that loop, not only on the still-image chunks after it."""
    stop = threading.Event()
    captioned: list[str] = []

    def generate_caption(path, _retry_on_cpu=True):
        captioned.append(path)
        stop.set()  # the cancel lands while the first video is being captioned
        return "first-video"

    engine = types.SimpleNamespace(
        tagger_settings={"active_description_plugin": "florence2"},
        ensure_captioning_ready=lambda: None,
        florence_service=types.SimpleNamespace(
            is_loaded=lambda: True,
            generate_caption=generate_caption,
            description_batch_size=lambda: 8,
            generate_captions_batch=lambda paths, stop_event=None: {},
        ),
    )
    pictures = [
        types.SimpleNamespace(id=1, file_path="/nonexistent/one.mp4"),
        types.SimpleNamespace(id=2, file_path="/nonexistent/two.mp4"),
    ]

    results = DescriptionWorkflow(
        engine, resolve_source=lambda stored: stored
    ).generate_batch(pictures, stop_event=stop)

    assert captioned == ["/nonexistent/one.mp4"], (
        "the cancelled batch captioned a second video: the stop event is not "
        "checked in the per-picture loop"
    )
    assert 2 not in results


def test_run_refuses_a_task_cancelled_before_it_started():
    """``BaseTask.on_cancel`` sets the event and ``run()`` reads it before the
    first attempt, so a task cancelled while queued and then picked up by a
    worker does no work at all."""

    class _CountingTask(BaseTask):
        def __init__(self):
            super().__init__(task_type="CountingTask")
            self.attempts = 0

        def _run_task(self):
            self.attempts += 1
            return "did the work"

    task = _CountingTask()
    task.on_cancel()

    assert task.run() is None
    assert task.attempts == 0
    assert task.status == TaskStatus.CANCELLED

    # And a requeue is a fresh run: on_queued clears the event, or the task
    # would refuse its work for the rest of the process.
    task.on_queued()
    assert task.run() == "did the work"
    assert task.attempts == 1
    assert task.status == TaskStatus.COMPLETED


def test_a_cancel_landing_after_the_work_still_reports_completed():
    """The cancel event is set by the shutdown thread and can land at any
    instant, including after ``_run_task`` has committed its rows. Reporting
    CANCELLED there would race a finished task - and ``Vault._on_task_complete``
    fires only for COMPLETED, so it would swallow the notification for work that
    is already in the database."""

    class _SelfCancellingTask(BaseTask):
        def _run_task(self):
            self.on_cancel()  # what TaskRunner.stop() does mid-flight
            return "committed before the cancel"

    task = _SelfCancellingTask(task_type="SelfCancellingTask")

    assert task.run() == "committed before the cancel"
    assert task.status == TaskStatus.COMPLETED
