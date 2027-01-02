"""Unloading a model must never race a load that is still in flight.

``ModelLifecycleManager.aggressive_unload`` runs from the idle sweep and from
shutdown. Neither knows whether a tagger is halfway through
``from_pretrained``, and ``unload`` frees CUDA state unconditionally. Freeing
memory another thread is still allocating into is memory-unsafe, and it took
the whole process down: reproduced against the real JoyCaption model as
SIGSEGV (139) and as SIGABRT (134) with "terminate called without an active
exception", which is what a user saw on Ctrl-C.

These tests pin the ordering contract without loading a model, so they stay
fast: a stubbed ``_init`` holds the lock the way a real load does.
"""

import importlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import huggingface_hub
import pytest

from pixlstash.tagger_plugins.clip_service import ClipService
from pixlstash.tagger_plugins.florence2 import Florence2Service
from pixlstash.tagger_plugins.joycaption import JoyCaptionService
from pixlstash.tagger_plugins.pixlstash_tagger import (
    PixlStashTaggerPlugin,
    PixlStashTaggerService,
)
from pixlstash.tagger_plugins.sbert import SBertService
from pixlstash.tagger_plugins.wd14 import WD14Plugin, WD14Service
from pixlstash.utils.accelerator import CUDA, available_accelerator
from pixlstash.utils.model_utils import loaded_module


def _service():
    """A service whose model load is stubbed out but still takes real time."""
    service = JoyCaptionService(device="cpu", precision="nf4")
    started = threading.Event()
    finished = threading.Event()

    def _slow_init():
        started.set()
        time.sleep(0.3)
        service._model = object()
        service._processor = object()
        finished.set()

    service._init = _slow_init
    return service, started, finished


def test_unload_waits_for_an_in_flight_load():
    """The unload must not land in the middle of the load."""
    service, started, finished = _service()

    loader = threading.Thread(target=service.ensure_ready, daemon=True)
    loader.start()
    assert started.wait(5), "the stubbed load never began"

    service.unload()  # must block until the load completes

    assert finished.is_set(), (
        "unload returned while the load was still running; that is the race "
        "that frees CUDA memory out from under from_pretrained"
    )
    assert not service.is_loaded(), "the unload must still take effect"
    loader.join(timeout=5)


def test_a_load_already_holding_the_lock_can_still_unload_itself():
    """``ensure_ready`` calls ``unload`` on a precision change, under the lock.

    A plain (non-reentrant) lock would deadlock the loader against itself, so
    this pins the reentrancy the fix depends on.
    """
    service = JoyCaptionService(device="cpu", precision="nf4")
    service._init = lambda: setattr(service, "_model", object())
    service._processor = object()
    service._model = object()

    done = threading.Event()

    def _switch():
        service.ensure_ready(precision="bf16")
        done.set()

    thread = threading.Thread(target=_switch, daemon=True)
    thread.start()

    assert done.wait(5), "a precision change deadlocked on its own lock"
    assert service._precision == "bf16"


def _install_slow_load(service, monkeypatch, slow):
    """Replace *service*'s innermost load step with *slow*.

    Patched at the innermost step on purpose: the public entry point keeps its
    real body, so the lock under test is the one production takes. SBert loads
    through a module-level helper rather than a method, so it is named
    explicitly instead of guessed.
    """
    if isinstance(service, SBertService):
        monkeypatch.setattr(
            "pixlstash.tagger_plugins.sbert.load_sentence_transformer",
            lambda *a, **k: slow() or object(),
        )
        return
    patched = False
    for attribute in ("_init", "_load", "_init_locked", "_init_onnx_session"):
        if hasattr(service, attribute):
            monkeypatch.setattr(service, attribute, slow)
            patched = True
    assert patched, f"no load step found on {type(service).__name__}"
    if hasattr(service, "_load_tags"):
        monkeypatch.setattr(service, "_load_tags", lambda: None)


_SERVICES = [
    (lambda: SBertService(device="cpu"), "ensure_ready"),
    (lambda: ClipService(device="cpu"), "ensure_ready"),
    (lambda: JoyCaptionService(device="cpu", precision="nf4"), "ensure_ready"),
    (lambda: Florence2Service(device="cpu"), "ensure_ready"),
    (
        lambda: WD14Service(
            device="cpu", model_dir="/nonexistent", batch_size_fn=lambda: 1
        ),
        "init",
    ),
    (
        lambda: PixlStashTaggerService(
            device="cpu", model_dir="/nonexistent", batch_size_fn=lambda: 1
        ),
        "init",
    ),
]


@pytest.mark.parametrize(
    "factory,load_name",
    _SERVICES,
    ids=[f().__class__.__name__ for f, _ in _SERVICES],
)
def test_every_tagger_service_serialises_unload_against_load(
    factory, load_name, monkeypatch
):
    """One unguarded service is enough to crash a shutdown.

    ``aggressive_unload`` unloads every tagger, so the guarantee has to hold for
    all of them, not just the one that happened to be loading when a user hit
    Ctrl-C.
    """
    service = factory()
    started = threading.Event()
    finished = threading.Event()

    def _slow(*_args, **_kwargs):
        started.set()
        time.sleep(0.3)
        finished.set()

    _install_slow_load(service, monkeypatch, _slow)

    loader = threading.Thread(target=getattr(service, load_name), daemon=True)
    loader.start()
    assert started.wait(5), f"{type(service).__name__}: the stubbed load never began"

    service.unload()

    assert finished.is_set(), (
        f"{type(service).__name__}.unload() returned while a load was still "
        "running: that frees device memory out from under the loader"
    )
    loader.join(timeout=5)


# ---------------------------------------------------------------------------
# Two model *loads* at once
# ---------------------------------------------------------------------------
#
# Building a PyTorch model goes through a process-wide empty-weights (meta
# device) mode. With the text embedder and Florence-2 loading in parallel,
# Florence-2's tied weights stayed on the meta device and every caption failed
# with "Tensor.item() cannot be called on meta tensors" - the long-running
# `test_semantic_search` flake. Reproduced 8/8 with the loads overlapping. These
# pin the cure without loading a model: every construction path holds the one
# lock, which another thread can see.


def test_a_tagger_fetched_on_first_use_holds_up_no_other_model_load():
    from pixlstash.inference.model_lifecycle import ModelLifecycleManager

    manager = ModelLifecycleManager("cpu")
    downloading = threading.Event()
    finish_download = threading.Event()
    present = set()

    class _Tagger:
        def __init__(self, name):
            self.name = name

        def needs_download(self):
            return self.name not in present

        def download_if_due(self):
            if self.needs_download():
                self.download()

        def download(self):
            downloading.set()
            finish_download.wait(5)
            present.add(self.name)

        def is_loaded(self):
            return False

        def init(self):
            pass

        def init_or_cpu_fallback(self):
            return True

    florence = SimpleNamespace(is_loaded=lambda: False, ensure_ready=lambda: None)
    tagging = threading.Thread(
        target=manager.ensure_tagging_ready,
        args=(_Tagger("wd14"), _Tagger("pixlstash_tagger"), True, True),
    )
    tagging.start()
    try:
        assert downloading.wait(5), "the missing model was never fetched"
        captioning = threading.Thread(
            target=manager.ensure_captioning_ready, args=(florence,)
        )
        captioning.start()
        captioning.join(2)
        assert not captioning.is_alive(), "the caption model waited for the download"
    finally:
        finish_download.set()
        tagging.join(5)

    assert present == {"wd14", "pixlstash_tagger"}


@pytest.mark.parametrize("plugin_class", [WD14Plugin, PixlStashTaggerPlugin])
def test_two_downloads_at_once_fetch_each_file_once(
    monkeypatch, tmp_path, plugin_class
):
    """Wrong if a file is fetched twice: huggingface_hub deletes the finished
    file and downloads it again when both calls began at the same moment, and
    the first caller's load then finds no file."""
    fetched = []
    downloading, finish_download = threading.Event(), threading.Event()

    def _fetch(*, filename, local_dir=None, **_kwargs):
        fetched.append(filename)
        downloading.set()
        assert finish_download.wait(10), "the test never released the download"
        path = Path(local_dir or tmp_path / "hf_cache") / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("model")
        return str(path)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", _fetch)
    plugin = plugin_class()
    plugin.setup(
        device="cpu", model_dir=str(tmp_path / "models"), batch_size_fn=lambda: 1
    )
    first, second = (threading.Thread(target=plugin.download) for _ in range(2))
    first.start()
    try:
        assert downloading.wait(5), "the missing model was never fetched"
        second.start()
        second.join(0.5)  # time to begin its own download, if it does not wait
        assert second.is_alive(), "the second call returned without the files"
    finally:
        finish_download.set()
        first.join(10)
        if second.ident is not None:
            second.join(10)

    assert not plugin.needs_download()
    assert sorted(fetched) == sorted(set(fetched))


def test_a_loaded_tagger_is_not_fetched_again():
    """Wrong if it is: offline, every tagging batch waits for the network."""
    from pixlstash.inference.model_lifecycle import ModelLifecycleManager

    fetched = []

    def _tagger(name):
        return SimpleNamespace(
            is_loaded=lambda: True,
            needs_download=lambda: True,
            download_if_due=lambda: fetched.append(name),
            download=lambda: fetched.append(name),
            init=lambda: None,
        )

    assert ModelLifecycleManager("cpu").ensure_tagging_ready(
        _tagger("wd14"), _tagger("pixlstash_tagger"), True, True
    )

    assert fetched == []


def _lock_held_by_another_thread() -> bool:
    """True if MODEL_CONSTRUCTION_LOCK cannot be taken from a fresh thread."""
    from pixlstash.utils.model_utils import MODEL_CONSTRUCTION_LOCK

    got = []

    def _try():
        acquired = MODEL_CONSTRUCTION_LOCK.acquire(blocking=False)
        got.append(acquired)
        if acquired:
            MODEL_CONSTRUCTION_LOCK.release()

    probe = threading.Thread(target=_try)
    probe.start()
    probe.join(timeout=5)
    return got == [False]


def test_a_huggingface_load_holds_the_construction_lock():
    from pixlstash.utils.model_utils import from_pretrained_local_first

    seen = []

    class _Model:
        @classmethod
        def from_pretrained(cls, name, **kwargs):
            seen.append(_lock_held_by_another_thread())
            return cls()

    from_pretrained_local_first(_Model, "some/model")

    assert seen == [True]


def test_a_sentence_transformer_load_holds_the_construction_lock(monkeypatch):
    import sys
    from types import SimpleNamespace

    from pixlstash.utils.model_utils import load_sentence_transformer

    seen = []

    def _fake(*args, **kwargs):
        seen.append(_lock_held_by_another_thread())
        return object()

    monkeypatch.setitem(
        sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=_fake)
    )

    load_sentence_transformer("some/model", device="cpu", local_files_only=True)

    assert seen == [True]


def _fake_hub(monkeypatch, seen: list) -> list:
    """Stand in for the Hub; record whether the lock was held at each fetch.

    Returns the list of repo ids the fake ``snapshot_download`` has cached.
    """
    cached = []

    def _list_repo_files(repo_id, revision=None, **kwargs):
        seen.append(("list", _lock_held_by_another_thread()))
        return ["config.json", "model.safetensors", "pytorch_model.bin"]

    def _snapshot_download(repo_id, revision=None, **kwargs):
        seen.append(("download", _lock_held_by_another_thread()))
        cached.append(repo_id)
        return "example-snapshot"

    monkeypatch.setattr(huggingface_hub, "list_repo_files", _list_repo_files)
    monkeypatch.setattr(huggingface_hub, "snapshot_download", _snapshot_download)
    return cached


def test_a_first_huggingface_download_does_not_hold_the_construction_lock(
    monkeypatch,
):
    """Wrong if it does: every other model load waits for the whole download."""
    from pixlstash.utils.model_utils import from_pretrained_local_first

    seen = []
    cached = _fake_hub(monkeypatch, seen)

    class _Model:
        @classmethod
        def from_pretrained(cls, name, local_files_only=False, **kwargs):
            if not local_files_only:
                # An online load fetches whatever is missing first.
                seen.append(("download", _lock_held_by_another_thread()))
            elif not cached:
                raise OSError("not cached")
            else:
                seen.append(("build", _lock_held_by_another_thread()))
            return cls()

    from_pretrained_local_first(_Model, "example/model", revision="example-rev")

    assert seen == [("list", False), ("download", False), ("build", True)]
    assert cached == ["example/model"]


@pytest.mark.parametrize("owner_value, expected", [(None, "NO"), ("YES", "YES")])
def test_a_cached_model_load_does_not_ask_the_hub_for_kernels(owner_value, expected):
    """Wrong if it does: with no network, a downloaded model fails to load.

    transformers replaces layers with compiled ones from the Hub unless this
    variable says no. A value the owner set is kept. In a new process, because
    the variable is set when the module is first imported.
    """
    env = {k: v for k, v in os.environ.items() if k != "USE_HUB_KERNELS"}
    if owner_value is not None:
        env["USE_HUB_KERNELS"] = owner_value

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, pixlstash.utils.model_utils; print(os.environ.get('USE_HUB_KERNELS'))",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )

    assert proc.stdout.split() == [expected]


def test_a_first_sentence_transformer_download_does_not_hold_the_construction_lock(
    monkeypatch,
):
    """Wrong if it does: a search's first query waits for the whole download."""
    from pixlstash.utils.model_utils import load_sentence_transformer

    seen = []
    cached = _fake_hub(monkeypatch, seen)

    def _fake(model_name, local_files_only=False, **kwargs):
        stage = "build" if local_files_only else "download"
        seen.append((stage, _lock_held_by_another_thread()))
        return object()

    monkeypatch.setitem(
        sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=_fake)
    )

    load_sentence_transformer("all-MiniLM-L6-v2", device="cpu")

    assert seen == [("list", False), ("download", False), ("build", True)]
    assert cached == ["sentence-transformers/all-MiniLM-L6-v2"]


def test_a_studio_segformer_load_is_not_inside_the_import_lock(monkeypatch):
    """The lock is reentrant: a load nested in ``locked_ml_import`` would keep
    it held through the helper's download."""
    from pixlstash.studio_figures import room

    seen = []

    def _load(cls, name, **kwargs):
        seen.append(_lock_held_by_another_thread())
        return SimpleNamespace(eval=lambda: None)

    monkeypatch.setattr(room, "from_pretrained_local_first", _load)
    monkeypatch.setattr(room, "_models", {})

    room._segformer("example/segformer")

    assert seen == [False, False]


def test_a_tagger_load_does_not_wait_for_a_florence_download():
    """Wrong if it does: tagging stalls for Florence-2's multi-GB first fetch."""
    from pixlstash.inference.model_lifecycle import ModelLifecycleManager

    lifecycle = ModelLifecycleManager(device="cpu")
    downloading = threading.Event()
    release = threading.Event()

    def _download():
        downloading.set()
        assert release.wait(10), "the test never released the download"

    florence = SimpleNamespace(is_loaded=lambda: False, ensure_ready=_download)
    wd14_loaded = threading.Event()
    wd14 = SimpleNamespace(
        is_loaded=lambda: False,
        needs_download=lambda: False,
        init=wd14_loaded.set,
    )
    captioner = threading.Thread(
        target=lifecycle.ensure_captioning_ready, args=(florence,), daemon=True
    )
    captioner.start()
    assert downloading.wait(5), "the stand-in download never began"
    try:
        tagger = threading.Thread(
            target=lifecycle.ensure_tagging_ready,
            args=(wd14, None, True, False),
            daemon=True,
        )
        tagger.start()
        tagger.join(2)

        assert wd14_loaded.is_set(), "the WD14 load waited for the download"
    finally:
        release.set()
        captioner.join(5)


def test_a_clip_load_holds_the_construction_lock(monkeypatch):
    import sys
    from types import SimpleNamespace

    seen = []

    class _Model:
        def to(self, device):
            return self

        def half(self):
            return self

    def _create(*args, **kwargs):
        seen.append(_lock_held_by_another_thread())
        return _Model(), None, object()

    monkeypatch.setitem(
        sys.modules,
        "open_clip",
        SimpleNamespace(
            create_model_and_transforms=_create,
            get_pretrained_cfg=lambda name, tag: {
                "hf_hub": "example-org/example-clip/"
            },
            get_tokenizer=lambda name: object(),
        ),
    )
    # Nothing caches the stand-in repo, and the path is never read.
    monkeypatch.setattr(
        huggingface_hub, "hf_hub_download", lambda **_kwargs: "example-weights"
    )

    ClipService(device="cpu")._load()

    assert seen == [True]


def test_a_clip_download_does_not_hold_the_construction_lock(monkeypatch):
    """Wrong if it does: on a first run every other model load, a search's
    query encoders among them, waits for the whole download."""
    seen = []

    def _hub_download(**kwargs):
        if kwargs.get("local_files_only"):
            raise OSError("not cached")
        seen.append(_lock_held_by_another_thread())
        return "example-weights"

    model = SimpleNamespace(to=lambda device: model)
    monkeypatch.setitem(
        sys.modules,
        "open_clip",
        SimpleNamespace(
            create_model_and_transforms=lambda *a, **k: (model, None, object()),
            get_pretrained_cfg=lambda name, tag: {
                "hf_hub": "example-org/example-clip/"
            },
            get_tokenizer=lambda name: object(),
        ),
    )
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", _hub_download)

    ClipService(device="cpu")._load()

    assert seen == [False]


# A stand-in torch whose body stops half-way until the test releases it.
_SLOW_TORCH = """
import types

import slow_torch_gate as gate

gate.entered.set()
assert gate.release.wait(30), "the test never released the import"
cuda = types.SimpleNamespace(is_available=lambda: True)
"""


@pytest.fixture
def torch_importing(tmp_path, monkeypatch):
    """A stand-in torch that another thread is part-way through importing."""
    (tmp_path / "torch.py").write_text(_SLOW_TORCH)
    monkeypatch.syspath_prepend(str(tmp_path))
    gate = SimpleNamespace(entered=threading.Event(), release=threading.Event())
    monkeypatch.setitem(sys.modules, "slow_torch_gate", gate)
    # Set first so teardown puts back the real entry, or its absence.
    monkeypatch.setitem(sys.modules, "torch", None)
    del sys.modules["torch"]
    importer = threading.Thread(target=importlib.import_module, args=("torch",))
    importer.start()
    assert gate.entered.wait(5), "the stand-in's import never began"
    try:
        yield gate, importer
    finally:
        gate.release.set()
        importer.join(5)
        # Still running, it would put the stand-in into sys.modules after
        # monkeypatch has restored the real torch entry.
        assert not importer.is_alive(), "the stand-in's import never finished"


def test_loaded_module_hands_out_a_module_only_once_its_import_finishes(
    torch_importing,
):
    gate, importer = torch_importing

    assert loaded_module("torch") is None, "its body is still running"

    gate.release.set()
    importer.join(5)

    assert loaded_module("torch") is sys.modules["torch"]


def test_the_accelerator_waits_for_a_torch_another_thread_is_importing(
    torch_importing,
):
    gate, importer = torch_importing
    answers = []
    asker = threading.Thread(target=lambda: answers.append(available_accelerator()))
    asker.start()
    # An asker still running after this is waiting on the import, as it should.
    asker.join(1)
    gate.release.set()
    asker.join(5)
    importer.join(5)

    assert answers == [CUDA]
