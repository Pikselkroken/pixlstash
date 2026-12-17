"""The server builds the inference engine on a background thread.

On a first start the build downloads the taggers. While it ran on the boot
thread the server did not answer, and the desktop app gave up and restarted it
on the CPU. Directions asserted:

* the build call returns while the build is still running;
* a setting changed during the build reaches the engine once it is published;
* a failed build is logged, not raised, and leaves no engine; a finished one
  wakes the planner, which queued no model work while there was no engine.
* a vault closed during the build (a library switch, a shutdown) waits for it
  and releases its models on the closing thread, before the next library
  starts; on Metal a release beside another thread's model work kills the
  process. A build that would start after the close does not run.

No weights load. The vault and the engine are stand-ins.
"""

import logging
import threading
import types

from pixlstash import vault as vault_module
from pixlstash.tasks.task_type import TaskType
from pixlstash.vault import Vault


class _Engine:
    """Records the settings pushed into it, in order."""

    query_encoders = None

    def __init__(self, events=None):
        self.calls = []
        self.closed = False
        self.events = [] if events is None else events

    def close(self):
        self.closed = True
        self.events.append(("engine closed", threading.current_thread().name))

    def __getattr__(self, name):
        if not name.startswith("set_"):
            raise AttributeError(name)
        return lambda value: self.calls.append((name, value))


def _stand_in_vault(create_engine):
    """A stand-in ``self`` for the Vault methods under test."""
    stand_in = types.SimpleNamespace(
        _engine=None,
        _closed=False,
        _engine_build_lock=threading.Lock(),
        _disable_background_workers=False,
        _planner_finders=None,
        _max_vram_gb=None,
        _wd14_tagger_enabled=False,
        _pixlstash_tagger_enabled=True,
        _wd14_threshold=None,
        _pixlstash_tagger_threshold_offset=0.0,
        _keep_models_in_memory=False,
        _tagger_settings=None,
        _create_engine=create_engine,
        _bind_engine_services=lambda: None,
        wakes=[],
    )
    stand_in.wake = lambda: stand_in.wakes.append(stand_in._engine)
    stand_in.ensure_ready = lambda: Vault.ensure_ready(stand_in)
    stand_in._reapply_engine_settings = lambda: Vault._reapply_engine_settings(stand_in)
    stand_in._build_engine_in_background = lambda: Vault._build_engine_in_background(
        stand_in
    )
    return stand_in


def _held_build(engine):
    """An engine build that waits for ``release``, and an event set inside it."""
    inside = threading.Event()
    release = threading.Event()

    def create_engine():
        inside.set()
        assert release.wait(5), "the test never released the build"
        return engine

    return create_engine, inside, release


def test_the_build_call_returns_while_the_engine_builds():
    """The server starts answering before the taggers have downloaded."""
    engine = _Engine()
    create_engine, inside, release = _held_build(engine)
    stand_in = _stand_in_vault(create_engine)

    try:
        thread = Vault.start_engine_build(stand_in)
        assert inside.wait(5), "the build never started"
        assert stand_in._engine is None
        assert thread.is_alive()
    finally:
        release.set()
    thread.join(5)

    assert stand_in._engine is engine
    assert stand_in.wakes == [engine], "the planner was not woken after publish"


def test_a_setting_changed_during_the_build_reaches_the_engine():
    """The engine read its settings when the build started. A change made
    while it built found no engine, so the published engine is given it."""
    engine = _Engine()
    create_engine, inside, release = _held_build(engine)
    stand_in = _stand_in_vault(create_engine)

    try:
        thread = Vault.start_engine_build(stand_in)
        assert inside.wait(5), "the build never started"
        Vault.set_wd14_tagger_enabled(stand_in, True)
    finally:
        release.set()
    thread.join(5)

    assert ("set_wd14_tagger_enabled", True) in engine.calls


def test_a_setting_changed_during_a_lazy_build_reaches_the_engine():
    """``get_worker_future`` is the other place an engine is built."""
    engine = _Engine()
    create_engine, inside, release = _held_build(engine)
    stand_in = _stand_in_vault(create_engine)
    stand_in._planner_watchers_lock = threading.Lock()
    stand_in._planner_watchers = {}
    stand_in._planner_attr_current_value = lambda *_: (False, None)
    wait = threading.Thread(
        target=Vault.get_worker_future,
        args=(stand_in, TaskType.TAGGER, object, 1, "tags"),
    )

    try:
        wait.start()
        assert inside.wait(5), "the build never started"
        Vault.set_wd14_tagger_enabled(stand_in, True)
    finally:
        release.set()
    wait.join(5)

    assert ("set_wd14_tagger_enabled", True) in engine.calls


def test_a_vault_closed_during_the_build_waits_and_releases_it(monkeypatch):
    """A library switch can close the vault while the taggers download. The
    close waits for the build and releases its models itself, so nothing is
    flushed from the build thread beside the next library's model loads."""
    events = []
    engine = _Engine(events)
    create_engine, inside, release = _held_build(engine)

    def build_and_record():
        built = create_engine()
        events.append(("built", threading.current_thread().name))
        return built

    stand_in = _stand_in_vault(build_and_record)
    stand_in._changed_tags_notify_lock = threading.Lock()
    stand_in._changed_tags_flush_timer = None
    stand_in._changed_tags_pending_ids = set()
    stand_in._started = False
    stand_in._task_runner = None
    stand_in.db = None
    stand_in.stop = lambda: Vault.stop(stand_in)
    monkeypatch.setattr(
        vault_module.FaceExtractionTask,
        "release_detection_models",
        lambda: events.append(("detection released", threading.current_thread().name)),
    )
    monkeypatch.setattr(vault_module.ImageEmbeddingTask, "release_models", lambda: None)
    monkeypatch.setattr(vault_module.cuda_checkpoint, "suspended", lambda: False)
    close = threading.Thread(
        target=Vault.close, args=(stand_in,), name="library-switch"
    )

    try:
        thread = Vault.start_engine_build(stand_in)
        assert inside.wait(5), "the build never started"
        close.start()
        close.join(0.2)
        assert close.is_alive(), "close returned while the engine was building"
        assert events == []
    finally:
        release.set()
    thread.join(5)
    close.join(5)

    assert events == [
        ("built", "engine-build"),
        ("detection released", "library-switch"),
        ("engine closed", "library-switch"),
    ]
    assert stand_in._engine is None
    assert stand_in.wakes == []

    def no_build():
        raise AssertionError("an engine was built for a closed vault")

    stand_in._create_engine = no_build
    Vault.ensure_ready(stand_in)
    assert stand_in._engine is None


def test_a_failed_build_is_logged_and_leaves_no_engine(caplog):
    """A failed build no longer stops the server: the library opens without
    tagging, and the log says why."""

    def create_engine():
        raise RuntimeError("example-download-failure")

    stand_in = _stand_in_vault(create_engine)

    with caplog.at_level(logging.ERROR, logger="pixlstash.vault"):
        Vault.start_engine_build(stand_in).join(5)

    assert stand_in._engine is None
    assert stand_in.wakes == []
    assert "Could not build the inference engine" in caplog.text
    assert "example-download-failure" in caplog.text
