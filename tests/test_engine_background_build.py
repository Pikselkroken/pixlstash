"""The server builds the inference engine on a background thread.

On a first start the build downloads the taggers. While it ran on the boot
thread the server did not answer, and the desktop app gave up and restarted it
on the CPU. Directions asserted:

* the build call returns while the build is still running;
* a setting changed during the build reaches the engine once it is published;
* a failed build is logged, not raised, and leaves no engine; a finished one
  wakes the planner, which queued no model work while there was no engine.
* an engine built for a vault that closed during the build (a library switch,
  a shutdown) is closed, not published.

No weights load. The vault and the engine are stand-ins.
"""

import logging
import threading
import types

from pixlstash.tasks.task_type import TaskType
from pixlstash.vault import Vault


class _Engine:
    """Records the settings pushed into it, in order."""

    query_encoders = None

    def __init__(self):
        self.calls = []
        self.closed = False

    def close(self):
        self.closed = True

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


def test_a_vault_closed_during_the_build_drops_the_engine():
    """A library switch can close the vault while the taggers download.
    Published, the engine would keep its models in memory beside the next
    library's engine."""
    engine = _Engine()
    create_engine, inside, release = _held_build(engine)
    stand_in = _stand_in_vault(create_engine)

    try:
        thread = Vault.start_engine_build(stand_in)
        assert inside.wait(5), "the build never started"
        stand_in._closed = True
    finally:
        release.set()
    thread.join(5)

    assert stand_in._engine is None
    assert engine.closed, "the engine was dropped without releasing its models"
    assert stand_in.wakes == []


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
