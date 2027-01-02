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

import threading
import types

import pytest

from pixlstash.inference.workflows.description import DescriptionWorkflow
from pixlstash.tagger_plugins import registry
from pixlstash.tagger_plugins.base import TaggerPlugin
from pixlstash.tagger_plugins.florence2 import FLORENCE_PER_IMAGE_VRAM_MB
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
    from pixlstash.tasks.description_task import DescriptionTask
    from pixlstash.tasks.tag_task import TagTask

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


def test_a_spilled_caption_reads_its_own_librarys_picture(
    monkeypatch, install_plugins, tmp_path
):
    """Libraries are switched in-process and both can hold the same file name.
    A batch must not read the folder of another library that uses the shared
    spillover engine, before it or at the same moment."""
    from pixlstash.inference.engine import InferenceEngine
    from pixlstash.tasks.description_task import DescriptionTask

    class _PathCaptioner(_StubPlugin):
        def generate_descriptions(self, image_paths, parameters, stop_event=None):
            return {path: f"caption of {path}" for path in image_paths}

    def _bare_engine(image_root=None, **_kwargs):
        return InferenceEngine(
            "cpu", None, None, None, None, None, None, None, image_root=image_root
        )

    install_plugins(_PathCaptioner("example_captioner"))
    monkeypatch.setattr(InferenceEngine, "create", staticmethod(_bare_engine))
    monkeypatch.setattr(DescriptionTask, "_cpu_spillover_engine", None)
    acquire = DescriptionTask._acquire_cpu_spillover_engine

    def _acquire_with_another_library_right_after(image_root, settings):
        engine = acquire(image_root, settings)
        acquire(str(tmp_path / "other"), settings)
        return engine

    monkeypatch.setattr(
        DescriptionTask,
        "_acquire_cpu_spillover_engine",
        staticmethod(_acquire_with_another_library_right_after),
    )

    for library in ("first", "second"):
        root = tmp_path / library
        database = types.SimpleNamespace(
            image_root=str(root), run_immediate_read_task=lambda *_args: set()
        )
        picture = types.SimpleNamespace(id=1, file_path="a.png", description=None)
        task = DescriptionTask(
            database,
            DescriptionWorkflow(_engine("example_captioner"), str(root)),
            [picture],
        )
        task.enable_cpu_spillover()

        task._generate_descriptions_batch([picture])

        assert picture.description == f"caption of {root / 'a.png'}"


# ----------------------------------------------------------------------
# 2. estimated_vram_mb() is consulted
# ----------------------------------------------------------------------


def _engine(active_plugin, florence_loaded=False):
    """A stub with the attributes DescriptionWorkflow.estimate_vram_mb reads."""
    florence = types.SimpleNamespace(
        set_model_variant=lambda variant: None,
        description_batch_size=lambda: 4,
        is_loaded=lambda: florence_loaded,
        base_vram_mb=900,
    )
    return types.SimpleNamespace(
        device="cuda",
        florence_service=florence,
        florence_model_variant="base",
        tagger_settings={
            "active_description_plugin": active_plugin,
            "plugins": {"example_captioner": {"params": {"precision": "bf16"}}},
        },
    )


_FLORENCE_COLD_MB = 900 + FLORENCE_PER_IMAGE_VRAM_MB * 4  # base + scratch * batch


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
    engine.device = "cpu"

    assert DescriptionWorkflow(engine, image_root=None).estimate_vram_mb(8) == 0
    assert plugin.vram_asked_for is None


def test_the_vault_idle_sweep_is_the_caller(install_plugins):
    """Wiring check: the walk is reached from the *Keep models in memory = off*
    sweep, and only once every worker is idle - which is what keeps a plugin's
    unload from landing on top of its own in-flight load."""
    from pixlstash.vault import Vault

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
    from pixlstash.tagger_plugins.joycaption import (
        _BASE_VRAM_MB,
        JoyCaptionPlugin,
    )

    cold = JoyCaptionPlugin()
    assert cold._service is None, "a plugin before setup() is the case under test"
    assert cold.estimated_vram_mb(1) >= _BASE_VRAM_MB, (
        "a cold JoyCaption billed nothing for the model it is about to load"
    )

    cold.setup(device="cpu")
    cold._service._model_device = "cpu"
    assert cold.estimated_vram_mb(1) == 0, (
        "a model already sitting on the CPU occupies no VRAM"
    )


@pytest.mark.parametrize(
    "card_mb, limit_gb, holds_it",
    [
        pytest.param(24_564, None, True, id="24 GB card"),
        pytest.param(16_376, None, False, id="16 GB card"),
        pytest.param(24_564, 12, True, id="24 GB card limited to 12 GB"),
        pytest.param(0, None, False, id="unreadable card"),
    ],
)
def test_joycaption_charges_the_weights_of_the_chosen_precision_once(
    monkeypatch, card_mb, limit_gb, holds_it
):
    """BF16 was billed as NF4, half of what it loads. And weights already on
    the card were billed again, beside themselves: with NF4 resident a 12 GB
    card never had room for a second batch.

    A card that can never hold BF16 whole runs part of it from system memory,
    so it keeps the NF4 charge: the full one would be refused for ever."""
    from pixlstash.resources import arbiter as arbiter_module
    from pixlstash.tagger_plugins.joycaption import (
        _BASE_VRAM_MB,
        _PER_IMAGE_VRAM_MB,
        _UNQUANTISED_VRAM_MB,
        JoyCaptionPlugin,
    )

    monkeypatch.setattr(arbiter_fakes, "TOTAL", card_mb)
    arb, _, _ = arbiter_fakes.make(measurable=card_mb > 0, thread=False)
    arb.set_pixlstash_cap_gb(limit_gb)
    monkeypatch.setattr(arbiter_module, "_arbiter", arb)
    unquantised = _UNQUANTISED_VRAM_MB if holds_it else _BASE_VRAM_MB
    plugin = JoyCaptionPlugin()

    def charged(precision):
        """What a batch of two costs beyond its two pictures."""
        need = plugin.estimated_vram_mb(2, {"precision": precision})
        lease = arb.try_light("captions", need_mb=need)
        assert lease is not None, f"{precision} never starts on an idle card"
        lease.release()
        return need - 2 * _PER_IMAGE_VRAM_MB

    assert [charged(p) for p in ("nf4", "int8", "bf16", "fp16")] == [
        _BASE_VRAM_MB,
        _BASE_VRAM_MB,
        unquantised,
        unquantised,
    ]

    plugin.setup(device="cuda")
    service = plugin._service
    service._model = service._processor = object()
    service._precision = "nf4"
    assert charged("nf4") == 0, "weights already on the card were billed again"
    assert charged("bf16") == unquantised - _BASE_VRAM_MB
    service._precision = "bf16"
    assert charged("bf16") == 0
    assert charged("nf4") == 0, "the old weights are freed before the new ones load"


def test_joycaption_batches_follow_each_other_on_a_12_gb_card(monkeypatch):
    """The first batch loads the weights, and they stay on the card."""
    from pixlstash.tagger_plugins.joycaption import (
        _BASE_VRAM_MB,
        JoyCaptionPlugin,
    )

    monkeypatch.setattr(arbiter_fakes, "TOTAL", 12_288)
    arb, card, _ = arbiter_fakes.make(thread=False)
    arb.set_pixlstash_cap_gb(6)  # the default for this card
    plugin = JoyCaptionPlugin()
    batch = plugin.effective_batch_size()

    first = arb.try_light("captions", need_mb=plugin.estimated_vram_mb(batch))
    assert first is not None
    first.release()

    plugin.setup(device="cuda")
    plugin._service._model = plugin._service._processor = object()
    card.used_mb = _BASE_VRAM_MB
    second = arb.try_light("captions", need_mb=plugin.estimated_vram_mb(batch))
    assert second is not None, "weights already on the card were charged again"


def test_joycaption_goes_on_with_part_of_its_weights_in_system_memory(monkeypatch):
    """BF16 on a 16 GB card: the loader fills the card and leaves about 2.7 GB,
    less than a batch and the safety margin. The first batch ran in that room."""
    from pixlstash.resources import arbiter as arbiter_module
    from pixlstash.tagger_plugins.joycaption import JoyCaptionPlugin

    monkeypatch.setattr(arbiter_fakes, "TOTAL", 16_376)
    arb, card, _ = arbiter_fakes.make(thread=False)
    monkeypatch.setattr(arbiter_module, "_arbiter", arb)
    plugin = JoyCaptionPlugin()
    batch = plugin.effective_batch_size()
    plugin.setup(device="cuda")
    service = plugin._service
    service._processor, service._precision = object(), "bf16"
    service._model = types.SimpleNamespace(
        hf_device_map={"model.vision_tower": 0, "model.language_model.norm": "cpu"}
    )

    # NF4 too: the move back to it starts with the BF16 weights on the card.
    for precision in ("bf16", "nf4"):
        need = plugin.estimated_vram_mb(batch, {"precision": precision})
        card.used_mb = 16_376 - 2_700
        lease = arb.try_light("captions", need_mb=need)
        assert lease is not None, "waits for room the loader never leaves"
        lease.release()
        card.used_mb = 16_376 - 1_200
        assert arb.try_light("captions", need_mb=need) is None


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
    """On the CPU JoyCaption loads in float32, about 34 GB. A spilled batch
    ended the server with a native allocation failure on every start."""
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
    from pixlstash.tasks.description_task import DescriptionTask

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
    from pixlstash.tasks.tag_task import TagTask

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
    from pixlstash.tagger_plugins import joycaption

    def _no_load(*args, **kwargs):
        raise AssertionError("weights must not be loaded")

    monkeypatch.setattr(joycaption, "from_pretrained_local_first", _no_load)
    _free_ram(monkeypatch, 32_000)

    with pytest.raises(RuntimeError, match="RAM"):
        joycaption.JoyCaptionService("cpu", precision="bf16")._init()
