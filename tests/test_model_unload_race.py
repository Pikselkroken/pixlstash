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
import sys
import threading
import time
from types import SimpleNamespace

import huggingface_hub
import pytest

from pixlstash.tagger_plugins.clip_service import ClipService
from pixlstash.tagger_plugins.florence2 import Florence2Service
from pixlstash.tagger_plugins.joycaption import JoyCaptionService
from pixlstash.tagger_plugins.pixlstash_tagger import PixlStashTaggerService
from pixlstash.tagger_plugins.sbert import SBertService
from pixlstash.tagger_plugins import wd14 as wd14_module
from pixlstash.tagger_plugins.wd14 import WD14Service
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
    if isinstance(service, WD14Service):
        # WD14 fetches a missing model before its load; there is none here.
        monkeypatch.setattr(service, "_variant_missing", lambda _variant: False)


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


_WD14_TAGS_CSV = "tag_id,name,category\n0,general,9\n1,1girl,0\n"


def test_a_wd14_model_switch_downloads_outside_the_lock_and_reloads(
    tmp_path, monkeypatch
):
    """#3272: another WD tagger picked in the settings is used from the next
    run. It is fetched at its pinned revision into its own folder without
    holding the load lock, which the idle sweep and shutdown take, and the
    session built from the previous model is replaced."""
    service = WD14Service(
        device="cpu", model_dir=str(tmp_path), batch_size_fn=lambda: 1
    )
    fetched = []
    sessions = []

    def _fetch(*, repo_id, filename, revision, local_dir, force_download):
        held = _lock_held_by_another_thread(service._load_lock)
        fetched.append((repo_id, filename, revision, held))
        path = os.path.join(local_dir, filename)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(_WD14_TAGS_CSV if filename.endswith(".csv") else "")
        return path

    class _Session:
        def __init__(self, path, providers):
            sessions.append(os.path.relpath(path, tmp_path))

        def get_inputs(self):
            return [SimpleNamespace(name="input", shape=["batch", 448, 448, 3])]

        def get_providers(self):
            return ["CPUExecutionProvider"]

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", _fetch)
    monkeypatch.setattr(wd14_module.ort, "InferenceSession", _Session)
    monkeypatch.setattr(wd14_module, "coreml_cache_dir", lambda: str(tmp_path))
    default = tmp_path / "SmilingWolf_wd-convnext-tagger-v3"
    default.mkdir()
    (default / "model.onnx").write_text("")
    (default / wd14_module.WD14_CSV_FILE).write_text(_WD14_TAGS_CSV)

    service.init()
    service.set_model_variant("eva02-large")
    service.init()
    service.init()

    eva02 = wd14_module.WD14_MODEL_VARIANTS["eva02-large"]
    assert fetched == [
        (eva02["repo"], "model.onnx", eva02["revision"], False),
        (eva02["repo"], wd14_module.WD14_CSV_FILE, eva02["revision"], False),
    ]
    assert sessions == [
        os.path.join("SmilingWolf_wd-convnext-tagger-v3", "model.onnx"),
        os.path.join("SmilingWolf_wd-eva02-large-tagger-v3", "model.onnx"),
    ]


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


def _lock_held_by_another_thread(lock=None) -> bool:
    """True if *lock* (default MODEL_CONSTRUCTION_LOCK) cannot be taken from a
    fresh thread."""
    from pixlstash.utils.model_utils import MODEL_CONSTRUCTION_LOCK

    if lock is None:
        lock = MODEL_CONSTRUCTION_LOCK
    got = []

    def _try():
        acquired = lock.acquire(blocking=False)
        got.append(acquired)
        if acquired:
            lock.release()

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

    load_sentence_transformer("some/model", device="cpu")

    assert seen == [True]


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
