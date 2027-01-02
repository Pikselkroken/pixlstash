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

import pytest

from pixlstash import vault as vault_module
from pixlstash.tagger_plugins.pixlstash_tagger import PixlStashTaggerService
from pixlstash.tagger_plugins.wd14 import WD14Service
from pixlstash.tasks.task_type import TaskType
from pixlstash.vault import Vault


class _Engine:
    """Records the settings pushed into it, in order."""

    query_encoders = None
    # Not a CPU engine, so the start-up build loads no search models into it.
    device = "cuda"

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
        _undesired_tags=[],
        _tagger_settings=None,
        _create_engine=create_engine,
        _bind_engine_services=lambda: None,
        wakes=[],
    )
    stand_in.wake = lambda: stand_in.wakes.append(stand_in._engine)
    stand_in.ensure_ready = lambda **kwargs: Vault.ensure_ready(stand_in, **kwargs)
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
        Vault.set_undesired_tags(stand_in, ["test-undesired"])
    finally:
        release.set()
    thread.join(5)

    assert ("set_wd14_tagger_enabled", True) in engine.calls
    assert ("set_undesired_tags", ["test-undesired"]) in engine.calls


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


class _SearchModel:
    """A CLIP or SBERT service that records its load, or fails it."""

    def __init__(self, error=None):
        self.loaded = False
        self.error = error

    def ensure_ready(self):
        if self.error is not None:
            raise self.error
        self.loaded = True


def test_a_close_during_a_first_start_says_what_it_waits_for(monkeypatch):
    """The person who pressed Ctrl-C saw nothing for a minute."""
    create_engine, inside, release = _held_build(_Engine())
    stand_in = _stand_in_vault(create_engine)
    stand_in._changed_tags_notify_lock = threading.Lock()
    stand_in._changed_tags_flush_timer = None
    stand_in._changed_tags_pending_ids = set()
    stand_in._started = False
    stand_in._task_runner = None
    stand_in.db = None
    stand_in.stop = lambda: Vault.stop(stand_in)
    monkeypatch.setattr(
        vault_module.FaceExtractionTask, "release_detection_models", lambda: None
    )
    monkeypatch.setattr(vault_module.ImageEmbeddingTask, "release_models", lambda: None)
    waiting = threading.Event()
    monkeypatch.setattr(
        vault_module.logger,
        "info",
        lambda message, *_: "waiting for the AI model" in message and waiting.set(),
    )
    close = threading.Thread(target=Vault.close, args=(stand_in,))

    try:
        thread = Vault.start_engine_build(stand_in)
        assert inside.wait(5), "the build never started"
        close.start()
        assert waiting.wait(5), "the close waited without saying so"
    finally:
        release.set()
    thread.join(5)
    close.join(5)


def test_a_download_stopped_by_ctrl_c_is_not_an_unhandled_error(caplog):
    """huggingface_hub raises KeyboardInterrupt on the thread that downloads."""

    def create_engine():
        raise KeyboardInterrupt

    stand_in = _stand_in_vault(create_engine)
    with caplog.at_level(logging.INFO, logger="pixlstash.vault"):
        Vault._build_engine_in_background(stand_in)

    assert stand_in._engine is None
    assert [r.levelname for r in caplog.records] == ["INFO"]


@pytest.mark.parametrize("closed_during", ["taggers", "clip"])
def test_no_search_model_is_begun_after_the_close(closed_during):
    """A first start downloads CLIP and SBERT after the taggers. The close
    waits for the build, so a download begun after it only made that longer."""
    engine = _search_engine("cpu")

    def close():
        stand_in._closed = True

    def create_engine():
        if closed_during == "taggers":
            close()
        else:
            load_clip = engine.clip_service.ensure_ready
            engine.clip_service.ensure_ready = lambda: (load_clip(), close())
        return engine

    stand_in = _stand_in_vault(create_engine)
    Vault.start_engine_build(stand_in).join(5)

    assert engine.loaded() == (closed_during == "clip", False)


@pytest.mark.parametrize("closed", [False, True])
def test_the_second_tagger_is_not_downloaded_after_the_close(closed, monkeypatch):
    """WD14 downloads after the PixlStash tagger, so a close can come between."""
    begun = []
    monkeypatch.setattr(PixlStashTaggerService, "needs_download", lambda self: False)
    monkeypatch.setattr(WD14Service, "needs_download", lambda self: True)
    monkeypatch.setattr(WD14Service, "download", lambda self: begun.append("wd14"))

    stand_in = _stand_in_vault(None)
    stand_in._closed = closed
    stand_in._wd14_tagger_enabled = True
    stand_in.image_root = None
    stand_in._force_cpu = True
    stand_in._fast_captions = True
    stand_in._insightface_model_pack = "buffalo_l"

    Vault._create_engine(stand_in)

    assert begun == ([] if closed else ["wd14"])


def _search_engine(device, clip_error=None):
    """An engine with stand-in search models; ``loaded()`` says which loaded."""
    engine = _Engine()
    engine.device = device
    engine.clip_service = _SearchModel(error=clip_error)
    engine.sbert_service = _SearchModel()
    engine.loaded = lambda: (engine.clip_service.loaded, engine.sbert_service.loaded)
    return engine


def test_the_start_up_build_loads_the_search_models_on_a_cpu_host():
    """The first search after start-up no longer builds CLIP and SBERT itself.

    Built on its request thread, behind whatever model the worker was building,
    that first search could pass the app's 60 s request limit. They load before
    the engine is published, so no other model load runs beside them.
    """
    engine = _search_engine("cpu")
    loaded_when_published = []

    def create_engine():
        return engine

    stand_in = _stand_in_vault(create_engine)
    stand_in.wake = lambda: loaded_when_published.append(engine.loaded())
    Vault.start_engine_build(stand_in).join(5)

    assert stand_in._engine is engine
    assert loaded_when_published == [(True, True)]


def test_only_the_start_up_build_on_a_cpu_host_loads_the_search_models():
    """An import's build keeps its speed, and CUDA loads only through a lease."""
    engine = _search_engine("cpu")
    Vault.ensure_ready(_stand_in_vault(lambda: engine))
    assert engine.loaded() == (False, False), "an import's build loaded them"

    engine = _search_engine("cuda:0")
    Vault.start_engine_build(_stand_in_vault(lambda: engine)).join(5)
    assert engine.loaded() == (False, False), "loaded on CUDA without a lease"


def test_a_search_model_that_fails_to_load_does_not_fail_the_build(caplog):
    """Tagging and embeddings still start; the log names the model that failed."""
    engine = _search_engine("cpu", clip_error=OSError("example-missing-weights"))
    stand_in = _stand_in_vault(lambda: engine)

    with caplog.at_level(logging.ERROR, logger="pixlstash.vault"):
        Vault.start_engine_build(stand_in).join(5)

    assert stand_in._engine is engine
    assert engine.loaded() == (False, True)
    assert "Could not load CLIP for search" in caplog.text
    assert "example-missing-weights" in caplog.text


def _search_models_state(stand_in):
    return Vault.search_models_state.fget(stand_in)


def test_the_search_models_state_follows_the_build():
    """Loading until the build ends, then ready; failed if it raised, and
    loading again while the next build runs."""
    create_engine, inside, release = _held_build(_Engine())
    stand_in = _stand_in_vault(create_engine)
    stand_in._engine_build_failed = False
    assert _search_models_state(stand_in) == "loading"

    def broken():
        raise RuntimeError("no disk space")

    stand_in._create_engine = broken
    Vault.start_engine_build(stand_in).join(5)
    assert _search_models_state(stand_in) == "failed"

    stand_in._create_engine = create_engine
    try:
        thread = Vault.start_engine_build(stand_in)
        assert inside.wait(5), "the build never started"
        assert _search_models_state(stand_in) == "loading"
    finally:
        release.set()
    thread.join(5)
    assert _search_models_state(stand_in) == "ready"

    stand_in._engine = None
    stand_in._disable_background_workers = True
    assert _search_models_state(stand_in) is None
