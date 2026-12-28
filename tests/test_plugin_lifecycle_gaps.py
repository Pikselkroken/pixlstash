"""The host must actually use the plugin lifecycle methods it declares (#967).

Two gaps this pins, both "the contract declares a method and nothing calls it":

* ``unload()`` is abstract on ``TaggerPlugin`` - every plugin implements it and
  nothing used to call it, so a plugin's model stayed resident for the life of
  the process and *Keep models in memory = off* could not free it. That is a
  multi-GB problem for a VLM captioner. The registry walk now runs from the
  vault's idle sweep, which is the process-wide decision; hanging it off
  ``InferenceEngine.close()`` would have made reaping a throwaway CPU spillover
  engine unload the *GPU* engine's plugins, because the registry is bound to
  the vault's engine and the spillover reap runs before every batch.
* ``estimated_vram_mb()`` existed and was never called: the description gate
  charged the Florence-2 figure whichever plugin was about to run, so it billed
  for a model that was not loading and nothing for the one that was.

Deliberately Server-free and model-free: stub plugins and a stub engine are
everything these paths touch (CLAUDE.md, "reuse the environment"), so the file
costs milliseconds.
"""

import math
import threading
import time
import types

import pytest

from pixlstash.inference.workflows.description import DescriptionWorkflow
from pixlstash.inference.workflows.tagging import TaggingWorkflow
from pixlstash.resources import arbiter as arbiter_module
from pixlstash.tagger_plugins import joycaption, registry
from pixlstash.tagger_plugins.base import TaggerPlugin
from pixlstash.task_runner import TaskRunner
from pixlstash.tasks.base_task import BaseTask, QueueType, TaskPriority
from pixlstash.tasks.description_task import DescriptionTask
from pixlstash.tasks.detection_task import DetectionTask
from pixlstash.tasks.ocr_task import OcrTask
from pixlstash.tasks.tag_task import TagTask
from pixlstash.vault import Vault
from tests import arbiter_fakes


class _StubPlugin(TaggerPlugin):
    """A plugin that records what the host asked of it."""

    def __init__(
        self,
        name,
        loaded=True,
        raises=False,
        vram=0,
        batch=1,
        supports_descriptions=True,
    ):
        self.name = name
        self.display_name = name
        self.supports_descriptions = supports_descriptions
        self.unload_calls = 0
        self._loaded = loaded
        self._raises = raises
        self._vram = vram
        self._batch = batch
        self.vram_asked_for = None

    def parameter_schema(self):
        return [
            {
                "name": "precision",
                "label": "Precision",
                "type": "string",
                "default": "nf4",
            }
        ]

    def needs_download(self, parameters=None):
        return False

    def init(self, parameters):
        self._loaded = True

    def unload(self):
        self.unload_calls += 1
        if self._raises:
            raise RuntimeError(f"{self.name} refuses to unload")
        self._loaded = False

    def is_loaded(self):
        return self._loaded

    def effective_batch_size(self, parameters=None):
        return self._batch

    def estimated_vram_mb(self, image_count, parameters=None):
        self.vram_asked_for = (image_count, parameters)
        if self._raises:
            raise RuntimeError(f"{self.name} cannot estimate")
        return self._vram

    def generate_descriptions(self, image_paths, parameters, stop_event=None):
        return {path: "a caption" for path in image_paths}


@pytest.fixture
def install_plugins(monkeypatch):
    """Install *plugins* as the process-wide registry for one test."""

    def _install(*plugins):
        manager = registry.TaggerPluginManager(user_dir=None, first_party=[])
        manager.reload()
        manager._plugins = {plugin.name: plugin for plugin in plugins}
        monkeypatch.setattr(registry, "_manager", manager)
        return manager

    return _install


# ----------------------------------------------------------------------
# 1. unload() reaches third-party plugins
# ----------------------------------------------------------------------


def test_the_idle_sweep_releases_a_loaded_plugin(install_plugins):
    """The blocker: a resident plugin model that nothing could ever free."""
    captioner = _StubPlugin("example_captioner")
    install_plugins(captioner)

    registry.unload_loaded_tagger_plugins()

    assert captioner.unload_calls == 1, (
        "the registry walk left the plugin resident; 'Keep models in memory = "
        "off' then cannot free a multi-GB VLM"
    )
    assert not captioner.is_loaded()


def test_a_plugin_that_holds_nothing_is_not_unloaded(install_plugins):
    """``is_loaded()`` gates the call, which is what keeps the walk off a
    built-in wrapper whose service the engine has already released - and off a
    wrapper with no service bound at all, whose ``unload()`` would raise."""
    cold = _StubPlugin("example_cold", loaded=False)
    install_plugins(cold)

    registry.unload_loaded_tagger_plugins()

    assert cold.unload_calls == 0


def test_an_unbound_builtin_wrapper_is_skipped_rather_than_raising(install_plugins):
    """The real shape of the case above: ``WD14Plugin.unload()`` goes through a
    ``service`` property that raises when nothing is bound, and ``is_loaded()``
    is what stops it being reached."""
    from pixlstash.tagger_plugins.wd14 import WD14Plugin

    wrapper = WD14Plugin()
    assert wrapper._service is None, "an unbound wrapper is the case under test"
    assert not wrapper.is_loaded()
    with pytest.raises(RuntimeError):
        wrapper.unload()  # what the walk must never reach

    install_plugins(wrapper)
    registry.unload_loaded_tagger_plugins()  # must not raise


def test_one_plugin_raising_does_not_strand_the_rest(install_plugins):
    """Guarded per plugin: one bad plugin must not keep the library resident."""
    bad = _StubPlugin("example_bad", raises=True)
    good = _StubPlugin("example_good")
    install_plugins(bad, good)

    registry.unload_loaded_tagger_plugins()

    assert bad.unload_calls == 1
    assert good.unload_calls == 1, "the plugin after the raising one was stranded"


def test_a_plugin_that_exits_while_unloading_does_not_strand_the_rest(
    install_plugins, monkeypatch
):
    """Let out, the SystemExit also stops ``Vault.unload_models`` before the
    face and embedding models and fails its DeviceReleaseTask."""

    def _exit():
        raise SystemExit(3)

    quitter = _StubPlugin("example_quitter")
    good = _StubPlugin("example_good")
    monkeypatch.setattr(quitter, "unload", _exit)
    install_plugins(quitter, good)

    registry.unload_loaded_tagger_plugins()

    assert good.unload_calls == 1, "the plugin after the exiting one was stranded"


def test_unload_never_builds_the_registry(monkeypatch):
    """An unload that imports every plugin module to find something to free is
    the opposite of the thing being asked for."""
    monkeypatch.setattr(registry, "_manager", None)

    def _explode(*args, **kwargs):
        raise AssertionError("the unload walk loaded the plugin registry")

    monkeypatch.setattr(registry, "TaggerPluginManager", _explode)

    registry.unload_loaded_tagger_plugins()

    assert registry._manager is None


def test_a_half_built_registry_is_left_alone(install_plugins):
    """``get_tagger_plugin_manager`` publishes the singleton *before* it loads,
    so there is a window where the manager exists and holds nothing. Walking it
    would block on the import lock and then re-enter ``reload()``."""
    manager = install_plugins(_StubPlugin("example_captioner"))
    manager._loaded = False

    def _explode():
        raise AssertionError("the unload walk re-entered reload()")

    manager.reload = _explode

    registry.unload_loaded_tagger_plugins()


def test_closing_a_spillover_engine_does_not_touch_the_registry(install_plugins):
    """``DescriptionTask``/``TagTask`` reap an idle CPU engine before every
    batch. The registry is bound to the *vault's* engine, so a per-engine
    unload walk would free the GPU model the batch is about to use."""
    from pixlstash.inference.model_lifecycle import ModelLifecycleManager

    captioner = _StubPlugin("example_captioner")
    install_plugins(captioner)

    ModelLifecycleManager(device="cpu").aggressive_unload()

    assert captioner.unload_calls == 0, (
        "closing one engine unloaded the process-wide registry; that is the "
        "GPU engine's Florence-2 and JoyCaption on the spillover reap path"
    )


@pytest.mark.parametrize("task_name", ["TagTask", "DescriptionTask"])
def test_a_spillover_engine_runs_the_configured_plugins(monkeypatch, task_name):
    """The CPU spillover engine is built with no plugin settings, so a spilled
    batch ran the default tagger and captioner: a WD14 owner got PixlStash
    tagger tags (#2748). It runs the settings of the workflow that spilled,
    on a reused engine too."""
    from pixlstash.inference.engine import InferenceEngine

    task_cls = {"TagTask": TagTask, "DescriptionTask": DescriptionTask}[task_name]

    def _bare_engine(**_kwargs):
        # What `create` builds without settings, minus the models.
        return InferenceEngine(
            "cpu", None, None, None, None, None, vram_budget=None, lifecycle=None
        )

    monkeypatch.setattr(InferenceEngine, "create", staticmethod(_bare_engine))
    monkeypatch.setattr(task_cls, "_cpu_spillover_engine", None)

    def _settings(tag_plugin, description_plugin):
        return {
            "active_tag_plugin": tag_plugin,
            "active_description_plugin": description_plugin,
            "plugins": {"pixlstash_tagger": {"params": {"whole_face_crop": True}}},
        }

    engine = task_cls._acquire_cpu_spillover_engine(
        "/home/me", _settings("wd14", "joycaption")
    )
    assert engine.tagging_workflow.active_plugin_name() == "wd14"
    assert engine.tagging_workflow.whole_face_crop()
    assert engine.description_workflow.tagger_settings["active_description_plugin"] == (
        "joycaption"
    )

    reused = task_cls._acquire_cpu_spillover_engine(
        "/home/me", _settings("pixlstash_tagger", "florence2")
    )
    assert reused is engine
    assert reused.tagging_workflow.active_plugin_name() == "pixlstash_tagger"
    assert reused.description_workflow.tagger_settings["active_description_plugin"] == (
        "florence2"
    )


def test_a_reused_cpu_copy_reads_the_pictures_of_the_open_library(monkeypatch):
    """After a library switch it looked in the old folder, found no picture and
    stored an empty description, so the picture was never described."""
    cpu_copy = types.SimpleNamespace(
        image_root="/home/me/old", set_tagger_settings=lambda settings: None
    )
    monkeypatch.setattr(DescriptionTask, "_cpu_spillover_engine", cpu_copy)
    engine = DescriptionTask._acquire_cpu_spillover_engine("/home/me/new", {})
    assert engine is cpu_copy
    assert engine.image_root == "/home/me/new"


@pytest.mark.parametrize("task_class", [TagTask, DescriptionTask])
def test_one_cpu_copy_serves_every_batch_that_moves_to_the_cpu(monkeypatch, task_class):
    """A batch of more than 8 s closed the copy when it ended, and so did a wait
    of more than 8 s before the next one: each batch loaded the model again."""
    from pixlstash.inference.engine import InferenceEngine

    loaded, closed = [], []

    def an_hour_passes():
        monkeypatch.setattr(
            task_class, "_cpu_spillover_last_used_at", time.perf_counter() - 3600
        )

    class _CpuCopy:
        def __init__(self):
            loaded.append(self)

        def set_tagger_settings(self, settings):
            pass

        def set_undesired_tags(self, tags):
            pass

        def close(self):
            closed.append(self)

        @property
        def workflow(self):
            an_hour_passes()  # in the batch, which reads this when it begins
            return workflow

        tagging_workflow = description_workflow = workflow

    workflow = types.SimpleNamespace(
        tagger_settings={},
        undesired_tags=(),
        generate_batch=lambda pictures, **_kwargs: {},
        active_plugin_name=lambda override: "pixlstash_tagger",
        pixlstash_tagger_image_size_quality_crop=lambda: 448,
        whole_face_crop=lambda: False,
    )
    monkeypatch.setattr(InferenceEngine, "create", lambda **_kwargs: _CpuCopy())
    monkeypatch.setattr(task_class, "_cpu_spillover_engine", None)
    db = types.SimpleNamespace(
        image_root="/home/me", run_immediate_read_task=lambda *_args: set()
    )

    def run_a_batch(on_the_cpu):
        task = task_class(db, workflow, [])
        task._cpu_spillover_enabled = on_the_cpu
        if task_class is TagTask:
            task._tag_pictures_batch()
        else:
            task._generate_descriptions_batch([])

    run_a_batch(on_the_cpu=True)
    assert closed == [], "closed after a long batch"
    run_a_batch(on_the_cpu=False)
    assert closed == [], "closed by a GPU batch right after it was used"
    an_hour_passes()
    run_a_batch(on_the_cpu=True)
    assert len(loaded) == 1, "loaded again after a long wait"

    an_hour_passes()
    run_a_batch(on_the_cpu=False)
    assert closed == loaded, "kept although the batches are back on the GPU"


@pytest.mark.parametrize("task_class", [TagTask, DescriptionTask])
def test_unloading_every_model_closes_the_cpu_copies_too(
    monkeypatch, install_plugins, task_class
):
    """Only the next task of the same kind closed one, so the copy of the last
    task stayed in RAM with *Keep models in memory* off."""
    install_plugins()
    closed = []
    cpu_copy = types.SimpleNamespace(close=lambda: closed.append(True))
    monkeypatch.setattr(task_class, "_cpu_spillover_engine", cpu_copy)
    monkeypatch.setattr(task_class, "_cpu_spillover_last_used_at", time.perf_counter())
    engine = types.SimpleNamespace(aggressive_unload=lambda: None)
    Vault._release_models(types.SimpleNamespace(_engine=engine))
    assert closed == [True]


# ----------------------------------------------------------------------
# 2. estimated_vram_mb() is consulted
# ----------------------------------------------------------------------


_FLORENCE_COLD_MB = 2200  # what the stub service below answers


def _engine(active_plugin):
    """A stub with the attributes DescriptionWorkflow.estimate_vram_mb reads."""
    florence = types.SimpleNamespace(
        set_model_variant=lambda variant: None,
        estimated_vram_mb=lambda answers: _FLORENCE_COLD_MB,
    )
    return types.SimpleNamespace(
        device="cuda",
        plugin_device="cuda",
        florence_service=florence,
        pixlstash_tagger_service=types.SimpleNamespace(is_loaded=lambda: False),
        florence_model_variant="base",
        tagger_settings={
            "active_description_plugin": active_plugin,
            "plugins": {"example_captioner": {"params": {"precision": "bf16"}}},
        },
    )


def test_estimate_asks_the_active_description_plugin(install_plugins):
    """The blocker: charging the Florence figure for a run that never loads
    Florence lets the scheduler start a second model alongside and OOM."""
    plugin = _StubPlugin("example_captioner", vram=7000, batch=2)
    install_plugins(plugin)
    workflow = DescriptionWorkflow(_engine("example_captioner"), image_root=None)

    assert workflow.estimate_vram_mb(8) == 7000
    assert plugin.vram_asked_for[0] == 2, (
        "the estimate must be capped at the plugin's own batch size; only one "
        "batch is resident at a time"
    )
    assert plugin.vram_asked_for[1]["precision"] == "bf16", (
        "the plugin must be asked with the parameters it will actually run with"
    )


def test_estimate_follows_an_engine_override(install_plugins):
    """A batch dispatched to an overridden plugin is billed for that plugin."""
    plugin = _StubPlugin("example_captioner", vram=7000, batch=8)
    install_plugins(plugin)
    workflow = DescriptionWorkflow(_engine("florence2"), image_root=None)

    assert workflow.estimate_vram_mb(4, plugin_name="example_captioner") == 7000
    assert workflow.estimate_vram_mb(4) == _FLORENCE_COLD_MB, (
        "with no override the configured active plugin decides, and that is "
        "Florence-2 here"
    )


def test_detection_is_still_billed_for_florence(install_plugins):
    """DetectionTask borrows this estimate but always runs Florence-2, whatever
    plugin is configured to caption - so it names the plugin explicitly."""
    plugin = _StubPlugin("example_captioner", vram=7000, batch=8)
    install_plugins(plugin)
    workflow = DescriptionWorkflow(_engine("example_captioner"), image_root=None)

    assert workflow.estimate_vram_mb(8, plugin_name="florence2") == _FLORENCE_COLD_MB
    assert plugin.vram_asked_for is None


def test_a_plugin_that_cannot_caption_is_billed_for_florence(install_plugins):
    """``generate_batch`` falls back to Florence-2 for this plugin, so the
    Florence figure is the one that describes what will actually load."""
    install_plugins(
        _StubPlugin("example_captioner", vram=7000, supports_descriptions=False)
    )
    workflow = DescriptionWorkflow(_engine("example_captioner"), image_root=None)

    assert workflow.estimate_vram_mb(8) == _FLORENCE_COLD_MB


@pytest.mark.parametrize("declines", ["returns_zero", "raises"])
def test_a_plugin_that_declines_to_answer_leaves_the_old_estimate(
    install_plugins, declines
):
    """Unchanged behaviour, and deliberately so (#967): the plugin *does* run
    here, so the Florence figure is wrong - but the host cannot invent a number
    for a model it knows nothing about, and a plugin that overrides the method
    gets a correct budget. ``plugin_template.py`` says as much to authors."""
    plugin = _StubPlugin("example_captioner", raises=(declines == "raises"), vram=0)
    install_plugins(plugin)
    workflow = DescriptionWorkflow(_engine("example_captioner"), image_root=None)

    assert workflow.estimate_vram_mb(8) == _FLORENCE_COLD_MB
    assert plugin.vram_asked_for is not None, "the plugin must still be asked"


def test_estimate_stays_zero_on_cpu(install_plugins):
    """No VRAM to budget: the plugin must not be consulted at all."""
    plugin = _StubPlugin("example_captioner", vram=7000)
    install_plugins(plugin)
    engine = _engine("example_captioner")
    engine.device = engine.plugin_device = "cpu"

    assert DescriptionWorkflow(engine, image_root=None).estimate_vram_mb(8) == 0
    assert plugin.vram_asked_for is None


def test_a_plugin_keeps_the_gpu_that_onnx_runtime_cannot_use(install_plugins):
    """An NVIDIA card too old for ONNX Runtime still runs JoyCaption: it is set
    up on the card and charged for it, and Florence-2, on the CPU, is not."""
    plugin = _StubPlugin("example_captioner", vram=7000)
    plugin.supports_tags = True
    plugin.tag_images = lambda image_paths, **_kwargs: {p: [] for p in image_paths}
    set_up_on = []
    plugin.setup = set_up_on.append
    install_plugins(plugin)
    engine = _engine("example_captioner")
    engine.device = "cpu"
    captions = DescriptionWorkflow(engine, image_root=None)
    tagging = TaggingWorkflow(
        engine=engine,
        use_wd14=False,
        use_pixlstash_tagger=False,
        tagger_settings={"active_tag_plugin": "example_captioner"},
    )

    captions.generate_batch([types.SimpleNamespace(id=1, file_path="/tmp/a.png")])
    tagging.ensure_active_plugin_ready()
    tagging.tag_images(["/tmp/a.png"])

    assert set_up_on == ["cuda", "cuda", "cuda"]
    assert captions.estimate_vram_mb(8) == 7000
    assert captions.estimate_vram_mb(8, plugin_name="florence2") == 0


def test_a_model_already_on_the_cpu_gets_no_second_copy():
    """On that card a refused task moves to the CPU only if a plugin runs it:
    the other models are there already, and a copy would fill RAM twice."""
    engine = _engine("florence2")
    engine.device = "cpu"
    captions = DescriptionWorkflow(engine, image_root=None)
    tagging = TaggingWorkflow(
        engine=engine,
        use_wd14=True,
        use_pixlstash_tagger=False,
        tagger_settings={"active_tag_plugin": "wd14"},
    )
    moved = {}
    for name, task in {
        "segment": DetectionTask(None, engine, []),
        "ocr": OcrTask(None, engine, []),
        "caption": DescriptionTask(None, captions, []),
        "tag": TagTask(None, tagging, []),
        "plugin caption": DescriptionTask(None, captions, [], engine_override="x"),
        "plugin tag": TagTask(None, tagging, [], engine_override="x"),
    }.items():
        task.enable_cpu_spillover()
        moved[name] = task._cpu_spillover_enabled

    assert [name for name, on_copy in moved.items() if on_copy] == [
        "plugin caption",
        "plugin tag",
    ]


def test_the_vault_idle_sweep_is_the_caller(install_plugins):
    """Wiring check: the walk is reached from the *Keep models in memory = off*
    sweep, and only once every worker is idle - which is what keeps a plugin's
    unload from landing on top of its own in-flight load."""
    captioner = _StubPlugin("example_captioner")
    install_plugins(captioner)

    fake_vault = types.SimpleNamespace(
        _keep_models_in_memory=False,
        _engine=types.SimpleNamespace(aggressive_unload=lambda: None),
        _last_aggressive_unload_at=0.0,
        AGGRESSIVE_UNLOAD_INTERVAL=Vault.AGGRESSIVE_UNLOAD_INTERVAL,
        _disable_background_workers=True,
        _aggressive_unload_lock=threading.Lock(),
        _task_runner=types.SimpleNamespace(has_active_gpu_tasks=lambda: False),
    )
    # The sweep's unload is the vault's own, shared with making room on the GPU.
    # With no worker running it is unloaded inline.
    fake_vault.unload_models = lambda: Vault.unload_models(fake_vault)
    fake_vault._release_models = lambda: Vault._release_models(fake_vault)
    fake_vault._unload_models_on_worker = lambda when=None: (
        Vault._unload_models_on_worker(fake_vault, when)
    )
    busy = {"tagging": {"running": True, "status": "running", "remaining": 5}}

    Vault._maybe_aggressive_unload(fake_vault, busy)
    assert captioner.unload_calls == 0, "a busy worker must not lose its model"

    # An interactive task runs outside the planner's in-flight counts, so the
    # snapshot reads idle while a caption batch is executing; the runner's own
    # active set is what keeps the model under it (#1162).
    fake_vault._task_runner = types.SimpleNamespace(has_active_gpu_tasks=lambda: True)
    Vault._maybe_aggressive_unload(fake_vault, {})
    assert captioner.unload_calls == 0, "a running task must not lose its model"

    fake_vault._task_runner = types.SimpleNamespace(
        has_active_gpu_tasks=lambda: False, gpu_worker_alive=lambda: False
    )
    Vault._maybe_aggressive_unload(fake_vault, {})
    assert captioner.unload_calls == 1


def test_joycaption_charges_for_a_cold_start():
    """The shipped VLM is the case the budget exists for: it used to return 0
    while its weights were merely not loaded yet, which - now that the host
    reads 0 as "no answer" - would bill ~1 GB of Florence for the 8 GB it is
    about to allocate."""
    from pixlstash.tagger_plugins.joycaption import _WEIGHTS, JoyCaptionPlugin

    cold = JoyCaptionPlugin()
    assert cold._service is None, "a plugin before setup() is the case under test"
    assert cold.estimated_vram_mb(1) > _WEIGHTS["q4_k"].size_mb, (
        "a cold JoyCaption billed nothing for the model it is about to load"
    )

    cold.setup(device="cpu")
    cold._service._model_device = "cpu"
    assert cold.estimated_vram_mb(1) == 0, (
        "a model already sitting on the CPU occupies no VRAM"
    )


class _OnTheCard:
    """The runner and the real arbiter on a card of *total_mb*, with JoyCaption
    as the captioner and the tagger. Only its server is a stand-in."""

    def __init__(self, monkeypatch, install_plugins, total_mb, limit_gb):
        monkeypatch.setattr(arbiter_fakes, "TOTAL", total_mb)
        monkeypatch.setattr(joycaption.JoyCaptionService, "_init", self._start)
        self.plugin = joycaption.JoyCaptionPlugin()
        self.plugin.setup("cuda")
        install_plugins(self.plugin)
        self.arbiter, self.card, _ = arbiter_fakes.make(used_mb=600)
        self.arbiter.set_pixlstash_cap_gb(limit_gb)
        monkeypatch.setattr(arbiter_module, "_arbiter", self.arbiter)
        self.runner = TaskRunner(
            name="on-the-card",
            resource_arbiter=self.arbiter,
            unload_models=self._unload,
        )
        self.unloads = 0
        self.starts_on = "cuda"
        self.built_in_tagger_loaded = False

    def _start(self, *_service):
        server = types.SimpleNamespace(running=True)
        server.is_running = lambda: server.running
        server.stop = lambda: setattr(server, "running", False)
        self.plugin.service._server = server
        self.plugin.service._model_device = self.starts_on

    def _unload(self):
        self.unloads += 1
        self.plugin.unload()
        self.card.used_mb = 600
        return True

    def load(self, precision, used_mb):
        """Run a batch at *precision*, which leaves *used_mb* used on the card."""
        self.plugin.init({"precision": precision})
        self.card.used_mb = used_mb

    def task(self, kind, precision):
        """A batch of *kind*, not asked for or queued yet."""
        settings = {
            "active_description_plugin": "joycaption",
            "active_tag_plugin": "joycaption",
            "plugins": {
                "joycaption": {"params": {"precision": precision, "tag_batch_size": 4}}
            },
        }
        engine = _engine("joycaption")
        engine.tagger_settings = settings
        built_in = engine.pixlstash_tagger_service
        built_in.is_loaded = lambda: self.built_in_tagger_loaded
        pictures = [types.SimpleNamespace(id=n) for n in range(8)]
        if kind == "caption":
            workflow = DescriptionWorkflow(engine, image_root=None)
            task = DescriptionTask(None, workflow, pictures)
        else:
            override = None
            if kind == "tag by hand":
                settings["active_tag_plugin"] = "pixlstash_tagger"
                override = "joycaption"
            workflow = TaggingWorkflow(engine, False, False, tagger_settings=settings)
            task = TagTask(None, workflow, pictures, engine_override=override)
        task._runner_generations = (0, 0)
        return task

    def ask(self, kind, precision):
        """The lease a batch of *kind* gets, or None when it has to wait."""
        task = self.task(kind, precision)
        run_now, lease = self.runner._admit(task, self.runner._gpu_queue)
        self.runner._cancel_requeued("the test has its answer")
        assert run_now is (lease is not None)
        return lease


class _GpuBatch(BaseTask):
    """A batch of another model, such as the text embeddings."""

    queue_type = QueueType.GPU
    priority = TaskPriority.MEDIUM

    def __init__(self, need_mb, priority):
        super().__init__(task_type="Example")
        self.priority = priority
        self._runner_generations = (0, 0)
        self.estimated_vram_mb = lambda: need_mb

    def _run_task(self):
        return {}


@pytest.fixture
def on_the_card(monkeypatch, install_plugins):
    return lambda total_mb, limit_gb: _OnTheCard(
        monkeypatch, install_plugins, total_mb, limit_gb
    )


@pytest.mark.parametrize("kind", ["caption", "tag", "tag by hand"])
@pytest.mark.parametrize(
    "total_mb, limit_gb, precision, model_mb",
    [
        (8188, 6, "q4_k", 6100),
        (12281, 6, "q4_k", 6100),
        (12281, 10, "q4_k", 6900),
        (12281, 10, "q8_0", 10100),
        (16375, 14, "q8_0", 10100),
    ],
)
def test_the_second_batch_runs_with_the_model_already_on_the_card(
    on_the_card, kind, total_mb, limit_gb, precision, model_mb
):
    """The model was charged again while it was on the card, so the second batch
    asked for room that the first one had just filled and waited for ever.

    The limits are the highest that Settings offers for each card, and 6 GB, the
    default of a 12 GB card.
    """
    host = on_the_card(total_mb, limit_gb)
    first = host.ask(kind, precision)
    assert first is not None and first.need_mb > 5000
    host.load(precision, used_mb=600 + model_mb)
    first.release()

    second = host.ask(kind, precision)

    assert second is not None, "the second batch waits for its own model's memory"
    assert second.need_mb == 0
    assert host.unloads == 0, "its own model was unloaded to make room for it"


@pytest.mark.parametrize("kind", ["caption", "tag", "tag by hand"])
@pytest.mark.parametrize(
    "total_mb, said",
    [
        (
            8188,
            "JoyCaption needs a VRAM limit of at least 6 GB. The limit is 4 GB. "
            "Raise it in Settings, under GPU & compute. If Settings does not offer "
            "that much, choose a smaller model.",
        ),
        # A higher limit does not help here, so none is suggested.
        (
            6144,
            "JoyCaption needs 6.0 GB of GPU memory. PixlStash can use at most "
            "5.0 GB of this GPU, whatever the VRAM limit is. Choose a smaller model.",
        ),
    ],
)
def test_a_joycaption_batch_that_never_fits_tells_the_app_what_helps(
    on_the_card, kind, total_mb, said
):
    """With the default limit of an 8 GB card it waited for ever, and only the log
    said so."""
    host = on_the_card(total_mb, 4)

    host.runner._admit(host.task(kind, "q4_k"), host.runner._gpu_queue)
    told = host.arbiter.snapshot()["never_fits"]
    host.runner._cancel_requeued("the test has its answer")

    assert [entry["text"] for entry in told] == [said]


@pytest.mark.parametrize("limit_gb, loads", [(4, False), (6, True)])
def test_a_tag_batch_that_never_fits_does_not_load_joycaption_early(
    on_the_card, limit_gb, loads
):
    """It took 6 GB of the card over a limit of 4 GB, for a batch that never ran."""
    host = on_the_card(8188, limit_gb)
    task = host.task("tag", "q4_k")

    task._preload_model()

    assert host.plugin.is_loaded() is loads
    assert task._model_preload_done.is_set(), "the queue waits for ever"


def test_face_crops_are_charged_beside_a_loaded_joycaption(on_the_card, monkeypatch):
    """After a switch to JoyCaption the built-in tagger can still be loaded. It
    then tags the face crops of each batch, which was charged nothing."""
    monkeypatch.setattr(
        TaggingWorkflow, "effective_pixlstash_tagger_batch_size", lambda _self: 6
    )
    host = on_the_card(12281, 8)
    host.load("q4_k", used_mb=600 + 700 + 6900)
    held = host.plugin.loaded_vram_mb()
    host.built_in_tagger_loaded = True

    batch = host.ask("tag by hand", "q4_k")

    assert batch.need_mb == 6 * 90
    assert batch.need_mb + batch.loaded_mb == held, "the limit sees one JoyCaption"


def test_a_server_that_ended_is_charged_in_full_again(on_the_card):
    """Crashed or stopped between two batches, it has to be loaded again."""
    host = on_the_card(12281, 10)
    host.load("q4_k", used_mb=600 + 6900)
    host.plugin.service._server.running = False
    host.runner._no_unload = (math.inf, 0)

    assert host.ask("caption", "q4_k") is None, "another program took its room"
    host.card.used_mb = 600
    assert host.ask("caption", "q4_k").need_mb > 5000


def test_another_size_is_charged_the_difference(on_the_card):
    host = on_the_card(16375, 14)
    whole = host.ask("caption", "q8_0")
    whole.release()
    host.load("q4_k", used_mb=600 + 6900)
    held = host.plugin.loaded_vram_mb()

    assert host.ask("caption", "q8_0").need_mb == whole.need_mb - held > 3000


def test_another_size_that_does_not_fit_has_the_old_one_unloaded(on_the_card, caplog):
    """Other models fill the rest of the card. The old size goes with them, so
    the new one is charged in full."""
    caplog.set_level("INFO", logger="pixlstash.task_runner")
    host = on_the_card(16375, 14)
    whole = host.ask("caption", "q8_0")
    whole.release()
    host.load("q4_k", used_mb=600 + 6900 + 5000)
    added = whole.need_mb - host.plugin.loaded_vram_mb()

    assert host.ask("caption", "q8_0").need_mb == whole.need_mb
    assert host.unloads == 1
    assert f"needs {added} MB, " in caplog.text


@pytest.mark.parametrize("queued", ["caption", "tag"])
def test_other_work_does_not_unload_joycaption_while_it_still_has_batches(
    on_the_card, monkeypatch, queued
):
    """Its queued batch was counted as if the model had to be loaded again. That
    never fits beside itself, so each batch of embeddings unloaded it."""
    host = on_the_card(12281, 10)
    host.load("q4_k", used_mb=600 + 6900 + 3000)
    monkeypatch.setattr(host.runner, "_requeue", lambda *_: None)
    batch = host.task(queued, "q4_k")
    host.runner._gpu_queue.put((batch.priority, 0, batch))
    embeddings = _GpuBatch(need_mb=1500, priority=batch.priority)

    assert host.runner._admit(embeddings, host.runner._gpu_queue) == (False, None)
    assert host.unloads == 0, "JoyCaption is loaded again for its next batch"

    host.runner._gpu_queue.get_nowait()
    run_now, _lease = host.runner._admit(embeddings, host.runner._gpu_queue)
    assert run_now, "with nothing else queued it gets the room"
    assert host.unloads == 1


def test_the_vram_limit_counts_a_model_that_is_already_loaded(on_the_card):
    """Only the check against free memory leaves the loaded part out."""
    host = on_the_card(24564, 8)
    host.load("q4_k", used_mb=600 + 6900)

    assert host.ask("caption", "q8_0") is None, "10 GB is over a limit of 8 GB"
    held = host.plugin.loaded_vram_mb()
    assert host.arbiter.why_refused(10000, loaded_mb=held)[0] == "limit"
    batch = host.ask("caption", "q4_k")
    assert batch is not None, "the loaded model is within the limit"
    assert host.arbiter.try_light("DetectionTask", need_mb=2200) is None, (
        "a second model beside it is over the limit"
    )
    batch.release()
    assert host.arbiter.try_light("DetectionTask", need_mb=2200) is not None


def test_a_model_loaded_on_the_cpu_takes_nothing_off_the_charge(on_the_card):
    """Its figure is 0 there, so Florence-2 is charged, and in full."""
    host = on_the_card(12281, 10)
    host.starts_on = "cpu"
    host.load("q4_k", used_mb=600)

    assert host.ask("caption", "q4_k").need_mb == _FLORENCE_COLD_MB


def test_a_plugin_that_cannot_say_what_it_holds_is_charged_in_full(
    install_plugins, monkeypatch, caplog
):
    plugin = _StubPlugin("example_captioner", vram=7000)
    install_plugins(plugin)
    assert registry.plugin_loaded_vram_mb("example_captioner") == 0
    assert registry.plugin_loaded_vram_mb("missing_plugin") == 0
    assert "WARNING" not in [r.levelname for r in caplog.records], "neither is a fault"

    def _broken():
        raise RuntimeError("example: the driver went away")

    monkeypatch.setattr(plugin, "loaded_vram_mb", _broken)
    assert registry.plugin_loaded_vram_mb("example_captioner") == 0
    assert "example: the driver went away" in caplog.text


# ----------------------------------------------------------------------
# 3. A plugin too large for system RAM is never spilled to the CPU
# ----------------------------------------------------------------------


def _ram_heavy(name):
    plugin = _StubPlugin(name)
    plugin.cpu_spillover = False
    return plugin


def _free_ram(monkeypatch, available_mb):
    from pixlstash.resources import ledger

    monkeypatch.setattr(
        ledger, "ram", lambda: {"total_mb": 0, "available_mb": available_mb}
    )


def test_joycaption_lists_nothing_quietly_before_the_first_download(
    monkeypatch, caplog
):
    """No cache is normal on a first start. Any other error is a fault, and the
    log says which."""
    import huggingface_hub

    from pixlstash.tagger_plugins.joycaption import JoyCaptionPlugin

    def failing_scan(error):
        def scan():
            raise error

        return scan

    missing = huggingface_hub.CacheNotFound("example-no-cache", cache_dir="absent")
    monkeypatch.setattr(huggingface_hub, "scan_cache_dir", failing_scan(missing))
    with caplog.at_level("INFO"):
        assert JoyCaptionPlugin().list_downloaded_artifacts() == []
    assert caplog.text == ""

    unreadable = PermissionError("example-unreadable-cache")
    monkeypatch.setattr(huggingface_hub, "scan_cache_dir", failing_scan(unreadable))
    assert JoyCaptionPlugin().list_downloaded_artifacts() == []
    assert "example-unreadable-cache" in caplog.text


def test_joycaption_does_not_spill_to_the_cpu():
    """On the CPU JoyCaption takes about a minute a picture. When it loaded in
    float32 through transformers, a spilled batch ended the server with a
    native allocation failure on every start."""
    from pixlstash.tagger_plugins.joycaption import JoyCaptionPlugin

    assert JoyCaptionPlugin.cpu_spillover is False
    assert TaggerPlugin.cpu_spillover is True, "the default keeps spilling"


@pytest.mark.parametrize(
    "active, override, allowed",
    [
        ("example_captioner", None, False),
        ("florence2", "example_captioner", False),
        ("example_captioner", "florence2", True),
        ("missing_plugin", None, True),
    ],
)
def test_description_task_asks_the_plugin_it_will_run(
    install_plugins, active, override, allowed
):
    install_plugins(_ram_heavy("example_captioner"), _StubPlugin("florence2"))
    workflow = DescriptionWorkflow(_engine(active), image_root=None)
    task = DescriptionTask(None, workflow, [], engine_override=override)

    assert task.allow_cpu_spillover() is allowed


@pytest.mark.parametrize(
    "active, override, allowed",
    [
        ("example_tagger", None, False),
        ("wd14", "example_tagger", False),
        ("example_tagger", "wd14", True),
        ("example_tagger", "", True),
    ],
)
def test_tag_task_asks_the_plugin_it_will_run(
    install_plugins, active, override, allowed
):
    from pixlstash.inference.workflows.tagging import TaggingWorkflow

    install_plugins(_ram_heavy("example_tagger"), _StubPlugin("wd14"))
    workflow = TaggingWorkflow(
        None,
        use_wd14=False,
        use_pixlstash_tagger=False,
        tagger_settings={"active_tag_plugin": active},
    )
    task = TagTask(None, workflow, [], engine_override=override)

    assert task.allow_cpu_spillover() is allowed


def test_a_failed_plugin_lookup_waits_for_the_gpu(monkeypatch):
    """Unsure is not a licence to load an unknown model into RAM."""

    def _broken():
        raise RuntimeError("registry is broken")

    monkeypatch.setattr(registry, "get_tagger_plugin_manager", _broken)

    assert registry.plugin_allows_cpu_spillover("example_captioner") is False
    assert registry.plugin_allows_cpu_spillover("") is True


@pytest.mark.parametrize("free_mb, allowed", [(32_000, False), (64_000, True)])
def test_a_model_larger_than_free_ram_waits_for_the_gpu(
    install_plugins, monkeypatch, free_mb, allowed
):
    """Any plugin, not only JoyCaption: its VRAM figure is the RAM floor."""
    install_plugins(_StubPlugin("example_captioner", vram=30_000))
    _free_ram(monkeypatch, free_mb)

    assert registry.plugin_allows_cpu_spillover("example_captioner") is allowed


def test_a_plugin_can_say_it_grows_on_the_cpu(install_plugins, monkeypatch):
    """Quantised on the card, float32 on the CPU: the CPU figure decides."""
    plugin = _StubPlugin("example_captioner", vram=5_000)
    plugin.estimated_cpu_ram_mb = lambda parameters=None: 34_000
    install_plugins(plugin)
    _free_ram(monkeypatch, 32_000)

    assert registry.plugin_allows_cpu_spillover("example_captioner") is False


def test_unknown_need_or_missing_psutil_still_spills(monkeypatch):
    """Unchanged behaviour where nothing is known either way."""
    from pixlstash.resources import ledger

    _free_ram(monkeypatch, 1_000)
    assert ledger.fits_in_ram(0, "example") is True

    monkeypatch.setattr(ledger, "psutil", None)
    assert ledger.fits_in_ram(30_000, "example") is True


def test_zero_free_ram_refuses(monkeypatch):
    """0 MB free is the worst memory pressure, not an unreadable reading."""
    from pixlstash.resources.ledger import fits_in_ram

    _free_ram(monkeypatch, 0)

    assert fits_in_ram(30_000, "example") is False


def test_joycaption_refuses_a_cpu_load_that_would_not_fit(monkeypatch):
    """The backstop for hosts with no CUDA, which never spill: a normal
    exception the workflow falls back from, not a native abort."""
    from pixlstash.resources.ledger import _RAM_HEADROOM_MB
    from pixlstash.tagger_plugins import joycaption, llama_server

    def _no_load(*args, **kwargs):
        raise AssertionError("nothing may be fetched or started")

    monkeypatch.setattr(joycaption, "_verified_gguf", _no_load)
    monkeypatch.setattr(llama_server, "install", _no_load)
    monkeypatch.setattr(joycaption, "LlamaServer", _no_load)
    _free_ram(monkeypatch, joycaption.footprint_mb("q4_k", 1) + _RAM_HEADROOM_MB - 1)

    with pytest.raises(RuntimeError, match="RAM"):
        joycaption.JoyCaptionService("cpu", precision="q4_k")._init()
