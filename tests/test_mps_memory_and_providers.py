"""Apple Silicon: that PixlStash reaches the GPU, and survives running out of it.

The bug these guard is not "MPS is slow", it is **"MPS is invisible"**. Every
device decision in the codebase was spelled ``torch.cuda.is_available()``, which
makes "has a GPU" and "has CUDA" the same sentence, so a Mac was told it had no
GPU and ran the default tagger on the CPU at 5,939 ms per image instead of 251.

Two halves, and the second is the one worth the file:

* **Reaching it.** ``StartupChecks._check_device_and_vram`` is the real gate -
  not ``InferenceEngine.create``. Forcing CPU there sets ``forced_cpu``, which
  ``Server.build_vault`` turns into ``force_cpu=True``, which pins the device
  before any engine-side probe runs. A CUDA-only check here made every other
  accelerator change dead code, which is exactly what it did on this hardware.
* **Surviving it.** Unified memory is shared with the OS, torch's default MPS
  high-water mark is above physical RAM on an 8 GB machine, and an MPS OOM says
  none of CUDA's words - so every "free memory and retry on the CPU" path in
  the codebase was inert on a Mac. A fast tagger that silently drops a batch is
  worse than a slow one that does not.

The host is simulated throughout, the same way ``test_rocm_device_check.py``
simulates ROCm: CI's runners are CPU-only Linux, and a test that only ran on an
Apple machine would guard nothing on the branch that has to stay green.
"""

import logging
import sys
import types

import numpy as np
import pytest

import pixlstash.startup_checks as sc
from pixlstash.inference.engine import (
    _MAX_CONCURRENT_CPU,
    _MAX_CONCURRENT_GPU,
    _MAX_CONCURRENT_MPS,
    InferenceEngine,
)
from pixlstash.inference.vram_budget import (
    PIXLSTASH_TAGGER_CUDA_BASE_MB,
    PIXLSTASH_TAGGER_CUDA_PER_ITEM_MB,
    PIXLSTASH_TAGGER_MPS_BASE_MB,
    PIXLSTASH_TAGGER_MPS_PER_ITEM_MB,
    VramBudget,
)
from pixlstash.inference.workflows.tagging import TaggingWorkflow
import pixlstash.tagger_plugins.joycaption as jc
import pixlstash.utils.system_utils as su
from pixlstash.resources import ledger
from pixlstash.startup_checks import StartupCheckOutcome, StartupChecks
from pixlstash.utils import accelerator
from pixlstash.utils.accelerator import (
    CPU,
    CUDA,
    MPS,
    VALID_DEVICE_SETTINGS,
    Gpu,
    Host,
    available_accelerator,
    coreml_session_arguments,
    normalise_device,
    onnx_execution_providers,
    resolve_device,
    runs_on_cpu,
)
from pixlstash.utils.vram_utils import (
    empty_device_cache,
    is_vram_oom,
    vram_limited_batch_cap,
)
from tests.utils import fake_ort

#: Metal's recommended working set on the 8 GB machine every figure in this
#: change was measured on. Two thirds of physical RAM, which is the ratio the
#: driver publishes rather than one we chose.
RECOMMENDED_WORKING_SET_BYTES = 5461 * 1024**2

#: The two strings Apple actually produces, captured from a reproduced OOM at
#: batch 32. Neither contains "cuda" or "gpu", which is the whole reason
#: ``is_vram_oom`` could not see them.
MPS_ALLOCATOR_OOM = (
    "MPS backend out of memory (MPS allocated: 8.00 GiB, other allocations: "
    "1.02 GiB, max allowed: 9.07 GiB). Tried to allocate 512.00 MiB on private "
    "pool."
)
METAL_DRIVER_OOM = (
    "Error Domain=MTLCommandBufferErrorDomain Code=8 "
    'Caused GPU Timeout Error (kIOGPUCommandBufferCallbackErrorOutOfMemory)"'
)


#: An Apple Silicon Mac and an NVIDIA box, as ``accelerator.read_host`` would
#: describe them.
APPLE = Host(apple_silicon=True)
NVIDIA = Host(nvidia=(Gpu("Fake GPU", 16_000, 8_000, "GPU-fake", (9, 0)),))

#: Physical RAM of the 8 GB machine; two thirds of it is the working set.
EIGHT_GB_MB = 8192


@pytest.fixture
def on_a_mac(monkeypatch):
    """This process reads as an 8 GB Apple Silicon Mac."""
    monkeypatch.setattr(accelerator, "read_host", lambda: APPLE)
    monkeypatch.setattr(accelerator, "physical_memory_mb", lambda: EIGHT_GB_MB)


def _checks(device, config_path="/tmp/server_config.json"):
    return StartupChecks(
        {"default_device": device}, config_path, logging.getLogger("test")
    )


# ---------------------------------------------------------------------------
# Reaching the GPU: the start-up gate
# ---------------------------------------------------------------------------


def test_missing_coreml_is_a_warning_not_a_downgrade(patch_runtime):
    """CoreML is how ONNX Runtime reaches the Apple GPU, and its absence is
    fixable: an ONNX Runtime update brings it back, and JoyCaption keeps Metal
    through llama.cpp meanwhile. Forcing CPU for the whole server over it would
    also pin the device in the config.
    """
    patch_runtime(APPLE, fake_ort(["CPUExecutionProvider"]))
    outcome = StartupCheckOutcome()
    _checks("auto")._check_device_and_vram(outcome)

    assert not outcome.forced_cpu
    assert any("CoreMLExecutionProvider unavailable" in w for w in outcome.warnings)


def test_nvidia_smi_is_not_missing_on_a_mac(patch_runtime, monkeypatch):
    """Warning about an NVIDIA tool on Apple hardware teaches owners to scroll past.

    It is not a missing dependency there, it is the machine.
    """
    patch_runtime(APPLE, fake_ort(["CoreMLExecutionProvider"]))
    monkeypatch.setattr(sc.shutil, "which", lambda name: None)
    outcome = StartupCheckOutcome()
    _checks("auto")._check_optional_dependencies(outcome)

    assert not any("nvidia-smi" in w for w in outcome.warnings)


def test_the_two_device_allowlists_are_one_object():
    """server.py and startup_checks.py used to keep separate copies, and drifted."""
    from pixlstash import server as server_module

    assert server_module.VALID_DEVICE_SETTINGS is VALID_DEVICE_SETTINGS
    assert {CPU, CUDA, MPS, "metal", "gpu", "auto"} <= set(VALID_DEVICE_SETTINGS)


# ---------------------------------------------------------------------------
# Naming the device
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "written, expected",
    [
        ("metal", MPS),  # what the desktop UI calls it
        ("MPS", MPS),
        ("mps:0", MPS),
        ("cuda:1", CUDA),
        (None, CPU),
    ],
)
def test_device_spellings_normalise(written, expected):
    assert normalise_device(written) == expected


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_device_is_a_question_for_the_host_not_a_cpu_request(blank):
    """A blank setting means "unspecified", which the host answers.

    ``_HOST_RESOLVED_SETTINGS`` lists ``""`` alongside ``gpu`` and ``auto``, and
    :func:`resolve_device` documents it - but the value used to be washed through
    ``normalise_device``, whose trailing ``or CPU`` turns an empty string into an
    explicit CPU choice. That made the ``""`` member unreachable and the
    documented contract false: an empty config value became a silent CPU
    downgrade, which is the exact failure mode this module exists to remove.
    """
    assert resolve_device(blank, host=APPLE) == MPS
    assert resolve_device(blank, host=NVIDIA) == CUDA


def test_an_explicit_cpu_choice_is_honoured_on_an_accelerated_host():
    """The other direction of "never override the owner".

    Over-forcing the accelerator is its own regression. Someone who names the
    CPU on a machine with a GPU has a reason - thermal, a flaky driver, leaving
    the GPU for something else - and second-guessing it is the same silent
    override as ignoring Metal, pointed the other way.
    """
    assert resolve_device(CPU, host=APPLE) == CPU


def test_a_host_with_no_gpu_resolves_to_the_cpu():
    assert available_accelerator(Host()) is None
    assert resolve_device("auto", host=Host()) == CPU


def test_cuda_wins_where_both_are_present():
    """Preference order is a fact about the probe list, so pin it."""
    both = Host(nvidia=NVIDIA.nvidia, apple_silicon=True)
    assert available_accelerator(both) == CUDA


# ---------------------------------------------------------------------------
# Surviving it: OOM classification, batch caps, budgets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("message", [MPS_ALLOCATOR_OOM, METAL_DRIVER_OOM])
def test_apple_oom_messages_are_classified_as_device_pressure(message):
    """Both real strings, captured from a reproduced OOM.

    Misclassifying these is not cosmetic: ``is_vram_oom`` is what makes a batch
    retryable, so a False here is a tagging run that logs an error and gives up
    on every image it had loaded.
    """
    assert is_vram_oom(RuntimeError(message))


def test_a_wrapped_apple_oom_is_still_one():
    """``raise RuntimeError(...) from oom`` is how a plugin reports one."""
    try:
        try:
            raise RuntimeError(MPS_ALLOCATOR_OOM)
        except RuntimeError as oom:
            raise ValueError("tagger batch failed") from oom
    except ValueError as wrapped:
        assert is_vram_oom(wrapped)


def test_sqlite_out_of_memory_is_still_not_a_gpu_problem():
    """The control that keeps the vocabulary honest.

    SQLITE_NOMEM says "out of memory" too, and retrying it as transient GPU
    pressure would loop on a failure that has nothing to do with a device.
    """
    assert not is_vram_oom(RuntimeError("sqlite3.OperationalError: out of memory"))
    assert not is_vram_oom(RuntimeError("disk I/O error"))


@pytest.mark.parametrize(
    "device, expected",
    [
        (CUDA, _MAX_CONCURRENT_GPU),
        (MPS, _MAX_CONCURRENT_MPS),
        (CPU, _MAX_CONCURRENT_CPU),
    ],
)
def test_image_concurrency_is_named_per_device(device, expected):
    """The polarity bug, pinned.

    ``max_concurrent_images`` read "cpu or else", so ``"mps"`` inherited CUDA's
    64 - a batch the measured memory model puts near 10.8 GB, reproduced as a
    real OOM at 32 on an 8 GB machine. The sibling in the tagging workflow read
    "cuda or else", so the two disagreed about every device neither named.
    """
    engine = InferenceEngine.__new__(InferenceEngine)
    engine.device = device
    assert engine.max_concurrent_images() == expected


def test_the_batch_cap_applies_to_mps():
    """It read ``device != "cuda"`` and answered "unlimited" everywhere else.

    On unified memory that turned the budget off on the one memory model where
    an unbounded batch reaches the machine's own RAM.
    """
    capped = vram_limited_batch_cap(4096, MPS, base_mb=900, per_item_mb=220)
    assert 1 < capped < 10_000
    assert capped == vram_limited_batch_cap(4096, CUDA, base_mb=900, per_item_mb=220)
    # The CPU has no device memory to run out of, so it is still uncapped.
    assert vram_limited_batch_cap(4096, CPU, base_mb=900, per_item_mb=220) == 10_000


def test_an_unconfigured_mps_budget_defaults_to_the_working_set(on_a_mac):
    """``None`` must not mean "unlimited" on unified memory.

    Left alone, torch's MPS allocator hands out up to 1.7x Metal's
    recommendation, which on an 8 GB machine is more memory than the machine
    physically has - so "no budget configured" is the case that needs one most.
    """
    budget = VramBudget(MPS)
    budget.set_budget_gb(None)

    assert budget.max_vram_usage_mb == RECOMMENDED_WORKING_SET_BYTES // (1024**2)


def test_an_unconfigured_cuda_budget_is_still_unlimited(monkeypatch):
    """The control: CUDA's allocator already raises a catchable OOM at the
    card's real limit, so unlimited genuinely means unlimited there."""
    monkeypatch.setattr(accelerator, "read_host", lambda: NVIDIA)
    budget = VramBudget(CUDA)
    budget.set_budget_gb(None)

    assert budget.max_vram_usage_mb is None


def test_a_cpu_budget_is_still_ignored():
    budget = VramBudget(CPU)
    budget.set_budget_gb(4.0)
    assert budget.max_vram_usage_mb is None


# ---------------------------------------------------------------------------
# ONNX Runtime: which provider each device gets
# ---------------------------------------------------------------------------


def test_coreml_is_requested_as_mlprogram_with_a_cpu_fallback():
    """``ModelFormat: MLProgram`` is mandatory, not a preference.

    The provider's own default is ``NeuralNetwork``, which does not fall back on
    ``wd-convnext-tagger-v3`` - it fails outright with "error code: -1". A
    regression to the default would therefore lose WD14 tagging entirely on
    every Mac, which is why the option is asserted rather than assumed.
    """
    providers = onnx_execution_providers(
        MPS,
        ["CoreMLExecutionProvider", "CPUExecutionProvider"],
        coreml_cache="/tmp/pixlstash-coreml",
    )
    name, options = providers[0]
    assert name == "CoreMLExecutionProvider"
    assert options["ModelFormat"] == "MLProgram"
    # ALL and CPUAndGPU tie on throughput (183 vs 182 ms/image) but ALL costs
    # 7.1 s of first load against 2.6 s, so the Neural Engine buys nothing here.
    assert options["MLComputeUnits"] == "CPUAndGPU"
    assert options["ModelCacheDirectory"] == "/tmp/pixlstash-coreml"
    assert providers[-1] == "CPUExecutionProvider"


def test_coreml_without_a_cache_directory_omits_the_key():
    """An unset cache must not become the string "None" in a provider option."""
    providers = onnx_execution_providers(
        MPS, ["CoreMLExecutionProvider", "CPUExecutionProvider"], coreml_cache=None
    )
    assert "ModelCacheDirectory" not in providers[0][1]


def test_a_coreml_session_keeps_matmul_and_add_apart():
    """Merged into a Gemm, a layer's weight lands in the Core ML program as
    text: 1.2 GB for the tagger, parsed for 35-40 s on every start."""
    coreml = onnx_execution_providers(
        MPS, ["CoreMLExecutionProvider", "CPUExecutionProvider"]
    )

    assert coreml_session_arguments(coreml) == {
        "disabled_optimizers": ["MatMulAddFusion"]
    }
    assert coreml_session_arguments(["CPUExecutionProvider"]) == {}
    assert coreml_session_arguments([("CUDAExecutionProvider", {})]) == {}


def test_an_mps_host_without_coreml_gets_the_cpu_rather_than_nothing():
    providers = onnx_execution_providers(MPS, ["CPUExecutionProvider"])
    assert providers == ["CPUExecutionProvider"]


def test_cuda_options_are_never_handed_to_coreml():
    """``ort_cuda_provider_options`` returns CUDA-only keys.

    ``gpu_mem_limit`` and ``cudnn_conv_algo_search`` mean nothing to CoreML, and
    a provider that is handed an option it does not know can refuse the session.
    """
    providers = onnx_execution_providers(
        MPS,
        ["CoreMLExecutionProvider", "CPUExecutionProvider"],
        cuda_options={"gpu_mem_limit": 1024, "cudnn_conv_algo_search": "HEURISTIC"},
    )
    assert "gpu_mem_limit" not in providers[0][1]
    assert "cudnn_conv_algo_search" not in providers[0][1]


def test_cuda_still_gets_its_options_and_now_a_stated_fallback():
    providers = onnx_execution_providers(
        CUDA,
        ["CUDAExecutionProvider", "CPUExecutionProvider"],
        cuda_options={"gpu_mem_limit": 1024},
    )
    assert providers[0][0] == "CUDAExecutionProvider"
    assert providers[0][1]["gpu_mem_limit"] == 1024
    # ORT appends the CPU provider implicitly anyway; stating it means a reader
    # of the CUDA branch can see what happens to an op the provider cannot run.
    assert providers[-1] == "CPUExecutionProvider"


@pytest.mark.parametrize(
    ("device", "available", "loads"),
    [
        (CUDA, ["CUDAExecutionProvider", "CPUExecutionProvider"], 1),
        ("cpu", ["CUDAExecutionProvider", "CPUExecutionProvider"], 0),
        (CUDA, ["ROCMExecutionProvider", "CPUExecutionProvider"], 0),
    ],
)
def test_a_cuda_session_gets_its_cuda_libraries_loaded_first(
    monkeypatch, device, available, loads
):
    """Torch does not load ``libcurand`` on Linux, and ORT cannot start without it."""
    calls = []
    fake = types.SimpleNamespace(
        preload_dlls=lambda directory=None: calls.append(directory)
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    onnx_execution_providers(device, available)
    # "" is the nvidia wheels; the default can be an installed PyTorch's folder.
    assert calls == [""] * loads


@pytest.mark.parametrize(
    ("capability", "cuda_version", "provider", "too_old"),
    [
        ((6, 1), "13.0", "CUDA", True),
        # The CPU build: the CUDA 13 one would not help this card.
        ((7, 0), "", "CPU", True),
        # onnxruntime-gpu 1.26 has GPU code for these cards.
        ((6, 1), "12.8", "CUDA", False),
        ((7, 5), "13.0", "CUDA", False),
        (None, "13.0", "CUDA", False),
        # The models run on another GPU, so this card's age does not matter.
        ((6, 1), "", "OpenVINO", False),
        ((6, 1), "", "MIGraphX", False),
    ],
)
def test_a_card_is_too_old_only_for_cuda_13(
    monkeypatch, capability, cuda_version, provider, too_old
):
    fake = types.SimpleNamespace(
        cuda_version=cuda_version,
        get_available_providers=lambda: [f"{provider}ExecutionProvider"],
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    host = Host(nvidia=(Gpu("GTX 1080", 8_000, 7_000, "GPU-a", capability),))

    problem = accelerator.onnx_card_problem(host)

    assert bool(problem) is too_old
    if too_old:
        assert "GTX 1080 is too old" in problem
        assert "{}.{}, and 7.5 is needed".format(*capability) in problem


@pytest.mark.parametrize(
    ("total_mb", "provider", "too_small"),
    [
        (2_048, "CUDA", True),
        (2_048, "CPU", True),
        (4_096, "CUDA", False),
        # The driver did not say.
        (0, "CUDA", False),
        # The models run on another GPU.
        (2_048, "OpenVINO", False),
    ],
)
def test_a_card_with_2_gb_is_too_small_for_the_models(
    monkeypatch, total_mb, provider, too_small
):
    """The search model alone takes 1150 MB, and Florence-2 more than the card."""
    fake = types.SimpleNamespace(cuda_version="12.8")
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    available = [f"{provider}ExecutionProvider"]

    host = Host(nvidia=(Gpu("GeForce MX450", total_mb, 0, "GPU-a", (7, 5)),))
    problem = accelerator.onnx_card_problem(host, available)
    assert problem == (
        "GeForce MX450 has 2.0 GB of memory, and the models need 3 GB"
        if too_small
        else None
    )
    # An AMD card is not PixlStash's NVIDIA card, whatever its size.
    amd = Host(amd=(Gpu("Radeon Graphics", 512),))
    assert accelerator.onnx_card_problem(amd, available) is None


def test_a_session_for_a_card_too_old_runs_on_the_cpu_and_says_so(monkeypatch, caplog):
    """Such a session starts, and then every run of it fails."""
    monkeypatch.setattr(accelerator, "onnx_card_problem", lambda: "GTX 1080 is too old")
    providers = onnx_execution_providers(
        CUDA, ["CUDAExecutionProvider", "CPUExecutionProvider"]
    )
    assert providers == ["CPUExecutionProvider"]
    assert "GTX 1080 is too old. The model runs on the CPU." in caplog.text


def test_an_onnx_runtime_without_preload_still_gets_cuda(monkeypatch, caplog):
    """``preload_dlls`` exists only from ONNX Runtime 1.21."""
    monkeypatch.setitem(sys.modules, "onnxruntime", types.SimpleNamespace())
    providers = onnx_execution_providers(
        CUDA, ["CUDAExecutionProvider", "CPUExecutionProvider"]
    )
    assert providers[0][0] == "CUDAExecutionProvider"
    assert "no preload_dlls" in caplog.text


def test_a_failed_preload_still_gets_cuda(monkeypatch, caplog):
    def fail(directory=None):
        raise OSError("libcurand.so.10: cannot open shared object file")

    monkeypatch.setitem(
        sys.modules, "onnxruntime", types.SimpleNamespace(preload_dlls=fail)
    )
    providers = onnx_execution_providers(
        CUDA, ["CUDAExecutionProvider", "CPUExecutionProvider"]
    )
    assert providers[0][0] == "CUDAExecutionProvider"
    assert "libcurand" in caplog.text


def test_rocm_keeps_its_branch():
    providers = onnx_execution_providers(CUDA, ["ROCMExecutionProvider"])
    assert providers[0][0] == "ROCMExecutionProvider"


def test_migraphx_is_the_amd_provider_from_ort_1_23_on():
    """ORT 1.23 removed the ROCm provider; ``onnxruntime-migraphx`` is AMD's build."""
    providers = onnx_execution_providers(
        CUDA, ["MIGraphXExecutionProvider", "CPUExecutionProvider"]
    )
    assert providers == [("MIGraphXExecutionProvider", {}), "CPUExecutionProvider"]


def test_rocm_is_preferred_over_migraphx():
    """MIGraphX recompiles per input shape, so a build offering both uses ROCm."""
    providers = onnx_execution_providers(
        CUDA, ["MIGraphXExecutionProvider", "ROCMExecutionProvider"]
    )
    assert providers[0][0] == "ROCMExecutionProvider"


def test_forcing_cpu_pins_the_cpu_provider():
    """How --force-cpu reaches ONNX Runtime, on a host that advertises CoreML."""
    providers = onnx_execution_providers(
        CPU, ["CoreMLExecutionProvider", "CPUExecutionProvider"]
    )
    assert providers == ["CPUExecutionProvider"]


@pytest.mark.parametrize(
    "providers, expected",
    [
        (["CPUExecutionProvider"], True),
        ([], True),
        ([("CUDAExecutionProvider", {}), "CPUExecutionProvider"], False),
        (["CoreMLExecutionProvider", "CPUExecutionProvider"], False),
    ],
    ids=["cpu", "empty", "cuda", "coreml-by-name"],
)
def test_a_session_runs_on_the_cpu_only_when_the_cpu_comes_first(providers, expected):
    """An accelerated list ends in the CPU as its fallback, so the CPU's
    memory settings are for lists that start with it."""
    assert runs_on_cpu(providers) is expected


def test_the_coreml_cache_lives_under_the_user_cache_directory():
    """Not temp (never reused, never reaped promptly) and not data.

    WD14's compiled form measured 754 MB against a 377 MB ``model.onnx``, so
    this has to be somewhere a user can delete and lose nothing but the next
    start-up's two seconds.
    """
    path = accelerator.coreml_cache_dir()
    assert "coreml-cache" in path
    assert "cache" in path.lower()


# ---------------------------------------------------------------------------
# The default memory budget on unified memory
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ram_gb, expected",
    [
        (8, 4.0),  # the smallest Apple Silicon: half the machine
        (16, 8.0),  # the cap starts binding here
        (24, 8.0),
        (32, 8.0),
        (64, 8.0),
        (128, 8.0),  # and never stops
    ],
)
def test_the_unified_memory_default_budget_is_half_the_ram_capped_at_8gb(
    monkeypatch, ram_gb, expected
):
    """``min(RAM/2, 8 GB)`` - argued from physical RAM, not from Metal.

    The figure this replaces was half of Metal's *recommended working set*,
    which on an 8 GB machine is 2.67 GB. Both are defensible; the one chosen
    reflects that the memory being budgeted is the machine's only memory, so
    the question "how much may PixlStash claim" is asked of RAM rather than of
    what the driver would hand out.
    """
    monkeypatch.setattr(su, "is_apple_silicon", lambda: True)
    monkeypatch.setattr(su, "physical_memory_mb", lambda: ram_gb * 1024)

    assert su.default_max_vram_gb() == expected


def test_the_default_budget_stays_under_the_slider_ceiling(monkeypatch):
    """A default the slider cannot show is a default that gets silently clamped.

    Metal's working set is ~2/3 of RAM and the default is RAM/2, so the default
    is below the ceiling at every machine size - asserted rather than assumed,
    because the two are computed from different sources.
    """
    monkeypatch.setattr(su, "is_apple_silicon", lambda: True)
    monkeypatch.setattr(su, "physical_memory_mb", lambda: 8 * 1024)
    # 8 GB machine: Metal recommends ~5.33 GB.
    monkeypatch.setattr(su, "query_total_vram_mb", lambda: 5461)

    assert su.default_max_vram_gb() <= su.max_vram_budget_gb()


def test_the_card_path_default_is_untouched(monkeypatch):
    """The control. Changing the Mac's answer must not move anybody else's."""
    monkeypatch.setattr(su, "is_apple_silicon", lambda: False)
    monkeypatch.setattr(su, "query_total_vram_mb", lambda: 32 * 1024)

    assert su.default_max_vram_gb() == 16.0  # 50 % of a 32 GB card


def test_an_unreadable_ram_figure_falls_back_rather_than_guessing(monkeypatch):
    """``physical_memory_mb`` returns 0 for "unknown", never for "no memory"."""
    monkeypatch.setattr(su, "is_apple_silicon", lambda: True)
    monkeypatch.setattr(su, "physical_memory_mb", lambda: 0)
    monkeypatch.setattr(su, "query_total_vram_mb", lambda: 5461)

    # Falls through to the card path - which is half the accelerator-reported
    # figure (2.67 GB) raised by that path's own 4 GB floor. The floor is
    # deliberately not applied to the RAM-derived answer above, because there it
    # would hand a small machine half its total RAM; on this fallback it is the
    # pre-existing behaviour and is left alone.
    assert su.default_max_vram_gb() == 4.0


# ---------------------------------------------------------------------------
# The tagger's memory model is per device AND per dtype
# ---------------------------------------------------------------------------


def _workflow_on(device):
    engine = InferenceEngine.__new__(InferenceEngine)
    engine.device = device
    workflow = TaggingWorkflow.__new__(TaggingWorkflow)
    workflow._engine = engine
    return workflow


def test_the_tagger_memory_model_follows_the_device():
    """700 + 90n is a CUDA figure and was being charged on Apple Silicon."""
    assert _workflow_on(MPS)._pixlstash_tagger_memory_model() == (
        PIXLSTASH_TAGGER_MPS_BASE_MB,
        PIXLSTASH_TAGGER_MPS_PER_ITEM_MB,
    )
    assert _workflow_on(CUDA)._pixlstash_tagger_memory_model() == (
        PIXLSTASH_TAGGER_CUDA_BASE_MB,
        PIXLSTASH_TAGGER_CUDA_PER_ITEM_MB,
    )


def test_the_cuda_model_covers_the_float32_measurement():
    """The tagger runs float32 on ONNX Runtime. Its arena grew by about 163 MiB
    per 576 px picture on the CPU; a card adds the ~400 MiB CUDA context to the
    345 MiB of float32 weights."""
    assert PIXLSTASH_TAGGER_CUDA_BASE_MB >= 400 + 345
    assert PIXLSTASH_TAGGER_CUDA_PER_ITEM_MB >= 163


def test_the_mps_model_covers_the_vit_estimate():
    """Anchored on the numbers it was derived from, so an edit cannot drift.

    ConvNeXt measured 2347 MiB in fp32 on MPS at batch 8; the DINOv3 ViT's
    unfused attention adds 794 MiB at batch 8 in fp32 on CUDA.
    """
    fp32 = PIXLSTASH_TAGGER_MPS_BASE_MB + 8 * PIXLSTASH_TAGGER_MPS_PER_ITEM_MB
    assert 2347 + 794 <= fp32 <= (2347 + 794) * 1.15


# ---------------------------------------------------------------------------
# JoyCaption: available, but loudly expensive
# ---------------------------------------------------------------------------


def test_joycaption_warns_where_device_memory_is_the_only_memory(monkeypatch):
    """Kept selectable on Apple Silicon, but the cost is said where it is chosen.

    The constraint is **memory**, not availability: llama.cpp runs the model on
    Metal. What makes the plugin a bad bet on a small Mac is that its ~6 GB
    come out of the machine's only RAM. The warning goes in the parameter's own
    help text because that is what the Auto-tagging screen renders.
    """
    monkeypatch.setattr(jc, "is_apple_silicon", lambda: True)
    monkeypatch.setattr(jc, "physical_memory_mb", lambda: 8 * 1024)

    help_text = jc._precision_help()
    assert "system RAM" in help_text
    assert "8 GB machine" in help_text
    # It runs there, and the text must say so rather than scare it away.
    assert "will not load" not in help_text
    assert "Metal" in help_text
    # The plugin is still offered - a warning, not a removal.
    assert jc.JoyCaptionPlugin.supports_descriptions


def test_joycaption_precision_help_is_plain_on_a_card(monkeypatch):
    """The control: a CUDA box gets the straight VRAM trade, no Metal talk."""
    monkeypatch.setattr(jc, "is_apple_silicon", lambda: False)

    help_text = jc._precision_help()
    assert "system RAM" not in help_text
    assert "Metal" not in help_text
    assert "Q4_K needs about 6 GB" in help_text


@pytest.mark.parametrize("card_mb, q4_gb", [(8188, 6), (12281, 7)])
def test_joycaption_precision_help_names_the_vram_limit(monkeypatch, card_mb, q4_gb):
    """The limit that lets a batch start, so it counts every slot of this card."""
    monkeypatch.setattr(jc, "is_apple_silicon", lambda: False)
    monkeypatch.setattr(
        jc, "device_memory", lambda _device: accelerator.Gpu("card", card_mb, 0)
    )

    limits = f"VRAM limit to at least {q4_gb} GB for Q4_K and 10 GB for Q8_0"
    assert limits in jc._precision_help()
    # On a Mac the limit does not hold the model back.
    monkeypatch.setattr(jc, "is_apple_silicon", lambda: True)
    assert "VRAM limit" not in jc._precision_help()


def test_the_joycaption_warning_reaches_the_rendered_schema(monkeypatch):
    """A helper nothing calls is not a warning. Pin it to the real schema."""
    monkeypatch.setattr(jc, "is_apple_silicon", lambda: True)
    monkeypatch.setattr(jc, "physical_memory_mb", lambda: 8 * 1024)

    schema = jc.JoyCaptionPlugin().parameter_schema()
    precision = next(p for p in schema if p["name"] == "precision")
    assert "system RAM" in precision["description"]


@pytest.mark.parametrize(
    "ram_gb, precision, starts",
    [(8, "q4_k", False), (16, "q4_k", True), (16, "q8_0", True)],
)
def test_joycaption_starts_only_on_a_mac_whose_gpu_can_hold_it(
    monkeypatch, ram_gb, precision, starts
):
    """Refused before the download, and never because other apps are open."""

    class _WouldLoad(Exception):
        pass

    def _load(files):
        raise _WouldLoad

    monkeypatch.setattr(accelerator.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(accelerator.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(accelerator, "physical_memory_mb", lambda: ram_gb * 1024)
    monkeypatch.setattr(ledger, "ram", lambda: {"available_mb": 4096})
    monkeypatch.setattr(jc, "_verified_gguf", _load)

    expected = _WouldLoad if starts else RuntimeError
    with pytest.raises(expected, match=None if starts else "GPU of this Mac"):
        jc.JoyCaptionService(MPS, precision=precision)._init()


def test_joycaption_takes_one_picture_at_a_time_on_a_mac_by_default(monkeypatch):
    """Each picture more is 256 MiB more of the machine's only RAM."""
    monkeypatch.setattr(jc, "is_apple_silicon", lambda: True)
    monkeypatch.setattr(jc, "device_memory", lambda _device: None)
    plugin = jc.JoyCaptionPlugin()
    started = []
    plugin._service = types.SimpleNamespace(
        is_loaded=lambda: False, ensure_ready=lambda **kw: started.append(kw["slots"])
    )

    assert plugin.default_params()["tag_batch_size"] == 1
    plugin.init({})
    plugin.init({"tag_batch_size": 4})
    assert started == [1, 4]


# ---------------------------------------------------------------------------
# Spilling to the CPU: the recovery path has to run to the end
# ---------------------------------------------------------------------------


_ORT_CUDA_OOM = (
    "[ONNXRuntimeError] : 1 : FAIL : CUDA failure 2: out of memory ; "
    "GPU=0 ; expr=cudaMalloc((void**)&p, size);"
)
_ORT_COREML_FAIL = (
    "[ONNXRuntimeError] : 1 : FAIL : Error executing model: Unable to compute "
    "the prediction using a neural network model."
)


class _FakeClipSession:
    """One half of CLIP: a batch-of-one graph that fails on an accelerator.

    The failure is raised by ``run`` with the exception ONNX Runtime itself
    raises, because that is where a device out-of-memory lands now: the
    session allocates on the device when it runs, not when it is built.
    """

    def __init__(self, provider, message=None):
        self._provider = provider
        self._message = message
        self.rows = 0

    def get_providers(self):
        return [self._provider, "CPUExecutionProvider"]

    def run(self, _outputs, feeds):
        from onnxruntime.capi.onnxruntime_pybind11_state import Fail

        (batch,) = feeds.values()
        assert len(batch) == 1, "the export takes a batch of one"
        if self._message is not None:
            raise Fail(self._message)
        self.rows += 1
        return [np.full((1, 4), 2.0, dtype=np.float32)]


def _clip_service_on(device, message, monkeypatch):
    """A ClipService on *device* whose sessions fail there and work on the CPU.

    The sessions are faked rather than the real model loaded: it keeps the
    test off whatever accelerator the host running it actually has. A test
    that needed a Mac would guard nothing on the branch that has to stay green.
    """
    from pixlstash.tagger_plugins import clip_service as clip_module

    provider = {
        MPS: "CoreMLExecutionProvider",
        CUDA: "CUDAExecutionProvider",
    }[device]
    loads = []

    def fake_load_sessions(load_device):
        loads.append(load_device)
        assert load_device == CPU, "the retry must load the CPU sessions"
        return (
            _FakeClipSession("CPUExecutionProvider"),
            _FakeClipSession("CPUExecutionProvider"),
            object(),
        )

    monkeypatch.setattr(clip_module, "_load_sessions", fake_load_sessions)
    monkeypatch.setattr(
        clip_module, "preprocess_image", lambda image: np.zeros((3, 224, 224))
    )

    service = clip_module.ClipService(device)
    service._visual = _FakeClipSession(provider, message)
    service._textual = _FakeClipSession(provider, message)
    service._tokenizer = object()
    service.loads = loads
    return service


@pytest.mark.parametrize(
    "device, message",
    [(MPS, _ORT_COREML_FAIL), (CUDA, _ORT_CUDA_OOM)],
    ids=["mps", "cuda"],
)
def test_a_clip_batch_that_oomed_completes_on_the_cpu(device, message, monkeypatch):
    """The recovery path has to reach its `return`, not raise on the way.

    An earlier version raised from inside its own ``except`` block while it
    spilled, and left the service half-moved with the batch lost. The ONNX
    Runtime version must load the CPU sessions once, run the whole batch
    again there, and stay on the CPU.

    CUDA is parametrised in deliberately: the fallback has to work on the
    primary platform and not only on the new one.
    """
    service = _clip_service_on(device, message, monkeypatch)

    result = service.encode_image_batch([object(), object()])

    assert result is not None, "the CPU retry must produce embeddings"
    assert result.shape == (2, 4)
    np.testing.assert_allclose(np.linalg.norm(result, axis=1), 1.0, rtol=1e-6)
    assert service._visual.rows == 2, "every image must run again on the CPU"
    assert service.loads == [CPU], "the CPU sessions must be loaded exactly once"
    assert service.device == CPU, "the service must be left on the CPU it spilled to"


@pytest.mark.parametrize(
    "device, message",
    [(MPS, _ORT_COREML_FAIL), (CUDA, _ORT_CUDA_OOM)],
    ids=["mps", "cuda"],
)
def test_a_face_crop_that_oomed_completes_on_the_cpu(device, message, monkeypatch):
    """The sibling call site. A fix that only touched the batch path would
    have left face embedding broken."""
    service = _clip_service_on(device, message, monkeypatch)

    results = service.encode_image_crops([object()], pic_desc="a picture")

    assert len(results) == 1
    assert results[0] is not None
    assert service.device == CPU


@pytest.mark.parametrize(
    "device, message",
    [(MPS, _ORT_COREML_FAIL), (CUDA, _ORT_CUDA_OOM)],
    ids=["mps", "cuda"],
)
def test_a_clip_text_query_that_failed_completes_on_the_cpu(
    device, message, monkeypatch
):
    """Search goes through the text half. It must recover the same way."""
    service = _clip_service_on(device, message, monkeypatch)
    monkeypatch.setattr(
        service,
        "_tokenize",
        lambda texts: np.zeros((len(texts), 77), dtype=np.int32),
    )

    result = service.encode_text("a photo of a cat")

    assert result is not None
    assert result.shape == (4,)
    assert service.device == CPU


def test_a_clip_failure_on_the_cpu_is_not_retried(monkeypatch):
    """The control: the CPU has nowhere to spill to, so the failure is logged
    and the batch returns ``None`` instead of looping or reloading."""
    from pixlstash.tagger_plugins import clip_service as clip_module

    monkeypatch.setattr(
        clip_module,
        "_load_sessions",
        lambda _device: pytest.fail("a CPU failure must not reload the model"),
    )
    monkeypatch.setattr(
        clip_module, "preprocess_image", lambda image: np.zeros((3, 224, 224))
    )
    service = clip_module.ClipService(CPU)
    service._visual = _FakeClipSession("CPUExecutionProvider", _ORT_CUDA_OOM)
    service._textual = _FakeClipSession("CPUExecutionProvider")
    service._tokenizer = object()

    assert service.encode_image_batch([object()]) is None
    assert service.device == CPU


def test_a_tagger_that_fell_back_to_the_cpu_loads_on_its_device_after_an_unload(
    tmp_path, monkeypatch
):
    """Wrong if the second load goes straight to the CPU: one full GPU would
    then keep the tagger off the GPU until PixlStash restarts."""
    from pixlstash.tagger_plugins import pixlstash_tagger as tagger_module

    (tmp_path / tagger_module.PIXLSTASH_TAGGER_FILENAME).write_bytes(b"")
    (tmp_path / tagger_module.PIXLSTASH_TAGGER_CONFIG_FILENAME).write_text("{}")
    (tmp_path / tagger_module.PIXLSTASH_TAGGER_META_FILENAME).write_text(
        '{"labels": ["blur"], "arch": "%s"}'
        % tagger_module.PIXLSTASH_TAGGER_DINOV3_ARCH
    )
    service = tagger_module.PixlStashTaggerService(CUDA, str(tmp_path), lambda: 1)
    built_on = []

    def _build_model(device):
        built_on.append(device)
        if device == CUDA:
            raise RuntimeError(_ORT_CUDA_OOM)
        return types.SimpleNamespace(num_labels=1)

    monkeypatch.setattr(service, "_build_model", _build_model)

    assert service.init_or_cpu_fallback()
    service.unload()
    assert service.init_or_cpu_fallback()

    assert built_on == [CUDA, CPU, CUDA, CPU]


def test_the_cache_flush_accepts_the_device_being_spilled_from():
    """The seam itself, stated once so the callers above cannot be the only
    thing holding it: ``empty_device_cache`` takes the optional device that
    every spill path passes it, and forwards it."""
    # Naming a device this host does not have is the deterministic half: the
    # flush skips every other accelerator and reports that it released nothing.
    # The bare call is deliberately not asserted here - its answer depends on
    # what the machine running the suite actually has, and a test whose result
    # moves with the host is the thing this file exists to avoid.
    assert empty_device_cache(MPS) is False
    assert isinstance(empty_device_cache(CUDA), bool)


class _Process:
    """``psutil.Process()`` holding *rss* bytes."""

    def __init__(self, rss):
        self._rss = rss

    def memory_info(self):
        return types.SimpleNamespace(rss=self._rss)


def test_device_memory_telemetry_answers_on_unified_memory(on_a_mac, monkeypatch):
    """The settings screen's memory figure, which had no rung that answered here.

    NVML, then this, then ``nvidia-smi``: NVIDIA tooling at both ends, so a
    Mac fell through and the screen showed no device memory beside a budget
    slider whose ceiling *was* Metal-derived.

    "Total" is the recommended working set and "used" is this process's
    resident memory, the GPU's buffers included: an upper bound on its share.
    """
    from pixlstash.services import config_service

    monkeypatch.setattr(config_service, "read_host", lambda: APPLE)
    monkeypatch.setattr(
        config_service.psutil, "Process", lambda: _Process(1319 * 1024**2)
    )
    payload: dict = {}

    assert config_service.collect_vram_from_host(payload) is True
    assert payload["vram_total_gb"] == 5.33  # the 5461 MiB working set
    assert payload["vram_used_gb"] == 1.29
    assert 0 < payload["vram_percent"] < 100


def test_device_memory_telemetry_reads_an_amd_card_from_its_driver(monkeypatch):
    """ROCm has no per-process figure, so the card's own use is shown."""
    from pixlstash.services import config_service

    amd = Host(rocm=True, amd=(Gpu("AMD GPU (card0)", 16_384, 6_144),))
    monkeypatch.setattr(config_service, "read_host", lambda: amd)
    payload: dict = {}

    assert config_service.collect_vram_from_host(payload) is True
    assert payload["vram_total_gb"] == 16.0
    assert payload["vram_used_gb"] == 10.0


@pytest.mark.parametrize("host", [Host(), NVIDIA], ids=["no-gpu", "nvidia"])
def test_device_memory_telemetry_is_silent_where_it_has_no_answer(host, monkeypatch):
    """A host with no GPU reports nothing rather than 0 GB, and an NVIDIA card
    is left to the NVML and ``nvidia-smi`` rungs either side, so the caller
    falls through instead of publishing a figure from here."""
    from pixlstash.services import config_service

    monkeypatch.setattr(config_service, "read_host", lambda: host)
    payload: dict = {}

    assert config_service.collect_vram_from_host(payload) is False
    assert payload == {}


@pytest.mark.parametrize(
    "system, node_exists, expected",
    [("Linux", True, True), ("Linux", False, False), ("Darwin", True, False)],
    ids=["linux-amd", "linux-other", "mac"],
)
def test_an_amd_host_is_known_by_its_rocm_driver(
    system, node_exists, expected, monkeypatch
):
    """WD14 names the ONNX Runtime build to install from this, so an AMD box
    is not sent to the NVIDIA one. It must answer without any ML library."""
    monkeypatch.setattr(accelerator.platform, "system", lambda: system)
    monkeypatch.setattr(
        accelerator.os.path,
        "exists",
        lambda path: node_exists and path == "/dev/kfd",
    )

    assert accelerator.is_amd_gpu_host() is expected


# ---------------------------------------------------------------------------
# Reading the host
# ---------------------------------------------------------------------------


def _reading(uuid, name, total=16_000, free=8_000, measurable=True):
    from pixlstash.resources.ledger import DeviceReading

    return DeviceReading(
        uuid=uuid,
        name=name,
        total_mb=total,
        used_mb=total - free,
        free_mb=free,
        measurable=measurable,
        compute_capability=(8, 9),
    )


@pytest.fixture
def two_cards(monkeypatch):
    """NVML sees two NVIDIA cards, in its own order."""
    from pixlstash.resources import ledger as ledger_module

    readings = [_reading("GPU-aaa", "Card A"), _reading("GPU-bbb", "Card B")]
    fake = types.SimpleNamespace(devices=lambda: list(readings))
    monkeypatch.setattr(ledger_module, "ledger", lambda: fake)
    return readings


@pytest.mark.parametrize(
    "visible, names",
    [
        (None, ["Card A", "Card B"]),
        ("GPU-bbb", ["Card B"]),
        ("GPU-bb", ["Card B"]),
        ("1", ["Card B"]),
        ("1,0", ["Card B", "Card A"]),
        ("", []),
        ("-1", []),
        ("0,GPU-zzz,1", ["Card A"]),
        ("0,0", ["Card A"]),
        ("GPU-", []),
        ("\u00b2", []),
        ("MIG-aaa", []),
    ],
    ids=[
        "unset",
        "uuid",
        "uuid-prefix",
        "index",
        "reordered",
        "blank",
        "minus-one",
        "stops-at-unknown",
        "named-twice",
        "prefix-of-both",
        "superscript-digit",
        "mig-slice",
    ],
)
def test_the_nvidia_cards_are_the_ones_cuda_would_show(
    two_cards, monkeypatch, visible, names
):
    """``CUDA_VISIBLE_DEVICES`` as CUDA reads it: in its order, up to the first
    entry it cannot match. A blank or ``-1`` hides every card, which is how an
    owner keeps PixlStash off the GPU without touching its settings."""
    if visible is None:
        monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    else:
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", visible)

    assert [gpu.name for gpu in accelerator._nvidia_gpus()] == names


def test_a_mig_slice_is_named_as_the_reason_for_the_cpu(two_cards, monkeypatch, caplog):
    """A slice's memory is not its card's, so it is not run on; the owner is
    told why, and how to name the whole GPU instead."""
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "MIG-aaa")

    with caplog.at_level("WARNING"):
        assert accelerator._nvidia_gpus() == []

    assert "MIG slice (MIG-aaa)" in caplog.text


def test_a_card_nvml_cannot_measure_is_not_an_nvidia_card(monkeypatch):
    """The ledger's stand-in for Metal or ROCm has no NVML behind it."""
    from pixlstash.resources import ledger as ledger_module

    fake = types.SimpleNamespace(
        devices=lambda: [_reading("local", "GPU", total=0, free=0, measurable=False)]
    )
    monkeypatch.setattr(ledger_module, "ledger", lambda: fake)
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)

    assert accelerator._nvidia_gpus() == []


def _card(root, name, vendor, total=None, used=None):
    device = root / name / "device"
    device.mkdir(parents=True)
    (device / "vendor").write_text(vendor + "\n")
    if total is not None:
        (device / "mem_info_vram_total").write_text(f"{total}\n")
    if used is not None:
        (device / "mem_info_vram_used").write_text(f"{used}\n")


def test_amd_cards_are_read_from_the_amdgpu_driver(tmp_path, monkeypatch):
    """Only AMD's vendor id, and only a card that publishes its memory."""
    gib = 1024**3
    _card(tmp_path, "card0", "0x10de", total=24 * gib, used=0)  # NVIDIA
    _card(tmp_path, "card1", "0x1002", total=16 * gib, used=6 * gib)
    _card(tmp_path, "card2", "0x1002")  # an APU without the files
    monkeypatch.setattr(accelerator, "_DRM_CARDS", str(tmp_path / "card[0-9]*/device"))

    (gpu,) = accelerator._amd_gpus()

    assert (gpu.name, gpu.total_mb, gpu.free_mb) == ("AMD GPU (card1)", 16_384, 10_240)


def test_an_amd_card_with_an_unreadable_figure_is_skipped(tmp_path, monkeypatch):
    _card(tmp_path, "card0", "0x1002", total="n/a", used=0)
    monkeypatch.setattr(accelerator, "_DRM_CARDS", str(tmp_path / "card[0-9]*/device"))

    assert accelerator._amd_gpus() == []


@pytest.mark.parametrize(
    "host, device, expected",
    [
        (Host(nvidia=(Gpu("A", 8_000, 1_000), Gpu("B", 24_000, 20_000))), CUDA, "A"),
        (Host(rocm=True, amd=(Gpu("small", 4_096), Gpu("big", 16_384))), CUDA, "big"),
        (Host(rocm=True), CUDA, None),
        (APPLE, MPS, "Apple GPU"),
        (APPLE, CPU, None),
        (Host(), None, None),
    ],
    ids=["nvidia-first", "amd-largest", "amd-unreadable", "mac", "cpu", "bare"],
)
def test_device_memory_names_the_card_pixlstash_runs_on(
    on_a_mac, host, device, expected
):
    gpu = accelerator.device_memory(device, host)

    assert (gpu.name if gpu else None) == expected


def test_a_mac_has_its_working_set_and_no_separate_free_figure(on_a_mac):
    gpu = accelerator.device_memory(MPS, APPLE)

    assert gpu.total_mb == gpu.free_mb == RECOMMENDED_WORKING_SET_BYTES // 1024**2


def test_the_cuda_total_counts_every_visible_nvidia_card():
    host = Host(nvidia=(Gpu("A", 8_000, 1_000), Gpu("B", 24_000, 20_000)))

    assert accelerator.accelerator_total_memory_mb(CUDA, host) == 32_000
    assert accelerator.accelerator_total_memory_mb(None, host) == 32_000
    assert accelerator.accelerator_total_memory_mb(CPU, host) == 0
    amd = Host(rocm=True, amd=(Gpu("small", 4_096), Gpu("big", 16_384)))
    assert accelerator.accelerator_total_memory_mb(CUDA, amd) == 16_384


def test_the_host_reads_amd_memory_only_where_rocm_drives_a_card(monkeypatch):
    monkeypatch.setattr(accelerator, "_nvidia_gpus", lambda: [])
    monkeypatch.setattr(accelerator, "is_apple_silicon", lambda: False)
    monkeypatch.setattr(accelerator, "_amd_gpus", lambda: [Gpu("AMD", 8_192, 8_192)])
    monkeypatch.setattr(accelerator, "is_amd_gpu_host", lambda: False)
    assert accelerator.read_host() == Host()

    monkeypatch.setattr(accelerator, "is_amd_gpu_host", lambda: True)
    assert accelerator.read_host() == Host(rocm=True, amd=(Gpu("AMD", 8_192, 8_192),))


@pytest.mark.parametrize(
    "cards, rocm, kept",
    [
        ([Gpu("iGPU", 512, 400)], False, ()),
        ([Gpu("iGPU", 512, 400), Gpu("dGPU", 16_384, 16_000)], True, ("dGPU",)),
        ([], True, ()),
    ],
    ids=["integrated-only", "integrated-and-discrete", "none-readable"],
)
def test_an_integrated_amd_gpu_is_not_a_gpu_to_run_on(monkeypatch, cards, rocm, kept):
    """``/dev/kfd`` exists wherever amdgpu loads, a laptop's integrated GPU
    included. Run there, a Ryzen laptop with the CPU-only runtime was told to
    install a GPU build, and its batches were sized on a 512 MB carve-out."""
    monkeypatch.setattr(accelerator, "_nvidia_gpus", lambda: [])
    monkeypatch.setattr(accelerator, "is_apple_silicon", lambda: False)
    monkeypatch.setattr(accelerator, "is_amd_gpu_host", lambda: True)
    monkeypatch.setattr(accelerator, "_amd_gpus", lambda: list(cards))

    host = accelerator.read_host()

    assert host.rocm is rocm
    assert tuple(gpu.name for gpu in host.amd) == kept
    assert accelerator.available_accelerator(host) == (CUDA if rocm else None)


# ---------------------------------------------------------------------------
# Loading CUDA's libraries for ONNX Runtime
# ---------------------------------------------------------------------------


def _ort_package(root, provider_bytes=None, preload=None):
    """A stand-in onnxruntime package at *root*, with its CUDA provider file."""
    capi = root / "onnxruntime" / "capi"
    capi.mkdir(parents=True)
    if provider_bytes is not None:
        (capi / "libonnxruntime_providers_cuda.so").write_bytes(provider_bytes)
    module = types.SimpleNamespace(__file__=str(root / "onnxruntime" / "__init__.py"))
    if preload is not None:
        module.preload_dlls = preload
    return module


linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="names the Linux library"
)


@linux_only
def test_a_cpu_build_has_no_cuda_provider_to_load(tmp_path):
    ort = _ort_package(tmp_path)

    assert "not in this onnxruntime build" in accelerator.load_cuda_libraries(ort)


@linux_only
def test_a_provider_that_cannot_load_says_why(tmp_path, caplog):
    """What ``preload_dlls`` printed goes to the log; the loader's own error,
    which names the missing library, is the answer."""

    asked = []

    def preload(directory=None):
        asked.append(directory)
        print("Failed to load libcublasLt.so.13: not found")

    ort = _ort_package(tmp_path, provider_bytes=b"not a library", preload=preload)

    with caplog.at_level("INFO"):
        reason = accelerator.load_cuda_libraries(ort)

    assert asked == [""]
    assert reason and "libonnxruntime_providers_cuda.so" in reason
    assert "preload_dlls: Failed to load libcublasLt.so.13" in caplog.text


@linux_only
def test_a_provider_that_loads_is_ready_even_when_preloading_fails(tmp_path, caplog):
    """A failing preload is not the verdict: the system path may still have
    the libraries, as in the GPU Docker image."""
    # Python itself has libm mapped, so a copy of it is a library that loads.
    mapped = open("/proc/self/maps", encoding="utf-8").read().splitlines()
    libm = next(line.split()[-1] for line in mapped if line.endswith("/libm.so.6"))
    with open(libm, "rb") as fh:
        library = fh.read()

    def preload(directory=None):
        raise RuntimeError("Invalid parameter of directory")

    ort = _ort_package(tmp_path, provider_bytes=library, preload=preload)

    with caplog.at_level("WARNING"):
        assert accelerator.load_cuda_libraries(ort) is None
    assert "preload_dlls() failed: Invalid parameter of directory" in caplog.text
