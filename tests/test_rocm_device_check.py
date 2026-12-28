"""StartupChecks._check_device_and_vram: which device the server ends up on.

We own no AMD hardware, so these tests describe the host instead of asking it:
an ``accelerator.Host`` with an NVIDIA card, a ROCm GPU, or nothing. They
verify that the device check labels ROCm as experimental, names the ONNX
Runtime build the GPU needs, and falls back to CPU cleanly when the GPU's
memory cannot be read.

The same fakes cover the other half of the decision - what happens when the
device the owner *named* is not there. An unset default may fall back; a named
one may not be quietly swapped, and the refusal has to say how to boot.
"""

import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pixlstash.startup_checks import StartupCheckOutcome, StartupChecks
from pixlstash.utils.accelerator import (
    CUDA_PIP_COMMANDS,
    MIGRAPHX_PIP_COMMANDS,
    Gpu,
    Host,
    pip_steps,
)
from tests.utils import fake_ort

NVIDIA = Host(nvidia=(Gpu("Fake GPU", 16_000, 8_000, "GPU-fake", (9, 0)),))
ROCM = Host(rocm=True, amd=(Gpu("AMD GPU (card0)", 16_000, 8_000),))
#: ROCm's device node is there, but sysfs has no memory figures for the card.
ROCM_UNREADABLE = Host(rocm=True)
BARE = Host()


def _checks(device="cuda"):
    cfg = {"default_device": device}
    return StartupChecks(cfg, "/tmp/server_config.json", logging.getLogger("test"))


def test_rocm_passes_and_labels_experimental(patch_runtime, monkeypatch):
    # ROCm host with only the CPU ONNX Runtime: the GPU is found, but no model
    # can reach it, which is worth a warning that names the fix.
    monkeypatch.delenv("PIXLSTASH_INSTALL_TYPE", raising=False)
    patch_runtime(ROCM, fake_ort(["CPUExecutionProvider"]))
    outcome = StartupCheckOutcome()
    _checks("cuda")._check_device_and_vram(outcome)

    assert not outcome.forced_cpu
    assert not outcome.hard_failures
    notes = " ".join(outcome.notes)
    warnings = " ".join(outcome.warnings)
    assert "ROCm (experimental, unverified) inference" in notes
    assert "models run on CPU" in warnings
    # Not a CUDA warning: the AMD build is the fix, and it says so.
    assert "CUDAExecutionProvider unavailable" not in warnings
    assert "pip install onnxruntime-migraphx" in warnings


def test_the_desktop_app_points_an_amd_gpu_at_its_download(patch_runtime, monkeypatch):
    # The desktop runtime is not the user's to pip-install into: the fix there
    # is ROCm, then the AMD GPU download in Settings.
    monkeypatch.setenv("PIXLSTASH_INSTALL_TYPE", "electron")
    patch_runtime(ROCM, fake_ort(["CPUExecutionProvider"]))
    outcome = StartupCheckOutcome()
    _checks("cuda")._check_device_and_vram(outcome)

    (warning,) = outcome.warnings
    assert "models run on CPU" in warning
    assert "ROCm 7 with MIGraphX" in warning
    assert "AMD GPU download" in warning
    assert "pip" not in warning


def test_rocm_with_the_amd_onnx_runtime_names_its_provider(patch_runtime):
    # #458: an AMD ORT build puts the models on the GPU.
    patch_runtime(ROCM, fake_ort(["MIGraphXExecutionProvider", "CPUExecutionProvider"]))
    outcome = StartupCheckOutcome()
    _checks("cuda")._check_device_and_vram(outcome)

    notes = " ".join(outcome.notes)
    assert "models will try MIGraphXExecutionProvider" in notes
    assert not outcome.warnings


def test_rocm_memory_that_cannot_be_read_falls_back_to_cpu(patch_runtime):
    patch_runtime(ROCM_UNREADABLE, fake_ort(["CPUExecutionProvider"]))
    outcome = StartupCheckOutcome()
    _checks("auto")._check_device_and_vram(outcome)  # auto => graceful CPU fallback

    assert outcome.forced_cpu
    assert not outcome.hard_failures
    assert any("Unable to read ROCm memory" in w for w in outcome.warnings)


def test_cuda_path_unchanged(patch_runtime):
    # Regression: an NVIDIA host reports CUDA, not ROCm.
    patch_runtime(NVIDIA, fake_ort(["CUDAExecutionProvider", "CPUExecutionProvider"]))
    outcome = StartupCheckOutcome()
    _checks("cuda")._check_device_and_vram(outcome)

    notes = " ".join(outcome.notes)
    assert "GPU check passed (8000 MB free VRAM); using CUDA inference" in notes
    assert "experimental" not in notes
    assert not outcome.warnings


def test_a_cuda_host_with_the_cpu_onnx_runtime_is_told_the_models_run_on_cpu(
    patch_runtime,
):
    """Every model runs on ONNX Runtime now, so its CPU build leaves the card
    idle: the warning must say so, not that PyTorch still uses the GPU."""
    patch_runtime(NVIDIA, fake_ort(["CPUExecutionProvider"]))
    outcome = StartupCheckOutcome()
    _checks("auto")._check_device_and_vram(outcome)

    assert not outcome.forced_cpu
    (warning,) = outcome.warnings
    assert "CUDAExecutionProvider unavailable" in warning
    assert "The models will run on CPU." in warning
    assert "PyTorch" not in warning


@pytest.mark.parametrize(
    ("installed", "said"),
    [
        # What `pip install -U pixlstash` leaves on an NVIDIA machine: the CPU
        # build's files over the GPU build's, and both packages listed.
        (("onnxruntime", "onnxruntime-gpu"), "Each update of PixlStash"),
        (("onnxruntime",), "Detected CPU-only ONNX Runtime."),
        ((), "Verify ONNX Runtime installation"),
    ],
)
def test_the_cpu_onnx_runtime_on_nvidia_gets_the_whole_fix(
    patch_runtime, monkeypatch, installed, said
):
    """Both builds have to go before the GPU one comes back: with only
    `onnxruntime` removed, pip takes `onnxruntime-gpu` as installed and its
    files stay gone. And the GPU build alone cannot load without the CUDA
    wheels, so every message names them all, as the README does."""
    from pixlstash import startup_checks

    def distribution(name):
        if name not in installed:
            raise startup_checks.metadata.PackageNotFoundError(name)
        return SimpleNamespace(version="1.32.0")

    monkeypatch.setattr(startup_checks.metadata, "distribution", distribution)
    patch_runtime(NVIDIA, fake_ort(["CPUExecutionProvider"]))
    outcome = StartupCheckOutcome()
    _checks("auto")._check_device_and_vram(outcome)

    (warning,) = outcome.warnings
    assert said in warning
    assert warning.count(pip_steps(CUDA_PIP_COMMANDS)) == 1


def test_the_readme_lists_the_commands_the_messages_name():
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")

    for commands in (CUDA_PIP_COMMANDS, MIGRAPHX_PIP_COMMANDS):
        assert "\n" + "\n".join(commands) + "\n" in readme


def test_cuda_libraries_that_cannot_load_are_named_with_the_fix(patch_runtime):
    """The provider is compiled in, but CUDA's own libraries are not in the
    process: without torch nothing else loads them, and every session would
    fall back to the CPU without a word."""
    patch_runtime(
        NVIDIA,
        fake_ort(["CUDAExecutionProvider", "CPUExecutionProvider"]),
        cuda_libraries="libcublasLt.so.13: cannot open shared object file",
    )
    outcome = StartupCheckOutcome()
    _checks("auto")._check_device_and_vram(outcome)

    (warning,) = outcome.warnings
    assert "libcublasLt.so.13" in warning
    assert "The models will run on CPU." in warning
    # One ONNX Runtime release: another can need another CUDA generation.
    assert (
        'pip install "onnxruntime-gpu~=1.32.0" "nvidia-cuda-runtime~=13.0"' in warning
    )
    assert '"nvidia-cudnn-cu13~=9.0"' in warning
    # The `cuda` extra would also bring cuFFT, which no model uses.
    assert "[cuda" not in warning


def test_cuda_libraries_are_not_loaded_where_the_provider_is_absent(
    patch_runtime, monkeypatch
):
    from pixlstash import startup_checks

    patch_runtime(NVIDIA, fake_ort(["CPUExecutionProvider"]))
    asked = []
    monkeypatch.setattr(
        startup_checks, "load_cuda_libraries", lambda ort: asked.append(ort)
    )
    _checks("auto")._check_device_and_vram(StartupCheckOutcome())

    assert asked == []


@pytest.mark.parametrize("device", ["auto", "cuda"])
def test_a_card_too_old_for_cuda_13_is_named_and_kept_for_joycaption(
    patch_runtime, monkeypatch, device
):
    """Every check before this one passes on a GTX 10 with driver 580, and then
    every model fails. llama.cpp's own build still runs on it."""
    gtx = Host(nvidia=(Gpu("GTX 1080", 8_000, 7_000, "GPU-p", (6, 1)),))
    ort = fake_ort(["CUDAExecutionProvider", "CPUExecutionProvider"])
    ort.cuda_version = "13.0"
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    patch_runtime(gtx, ort)
    outcome = StartupCheckOutcome()
    _checks(device)._check_device_and_vram(outcome)

    (warning,) = outcome.warnings
    assert "GTX 1080 is too old for ONNX Runtime with CUDA 13" in warning
    assert "The models will run on CPU" in warning
    # This 8 GB card is too small for JoyCaption at any limit Settings offers.
    assert (
        "a card with 10 GB or more if PixlStash's VRAM limit is at least 8" in warning
    )
    assert ("default_device is set to cuda" in warning) is (device == "cuda")
    assert "using CUDA inference for JoyCaption only." in " ".join(outcome.notes)
    assert not outcome.forced_cpu
    assert not outcome.hard_failures


# ---------------------------------------------------------------------------
# An explicit device is a request, not a hint
# ---------------------------------------------------------------------------

CONFIG_PATH = "/tmp/server_config.json"


def _checks_with_config(cfg):
    return StartupChecks(cfg, CONFIG_PATH, logging.getLogger("test"))


@pytest.mark.parametrize("configured", ["cuda", "gpu"])
def test_an_explicit_gpu_is_never_rewritten_to_cpu(patch_runtime, configured):
    """The owner named a device; booting on a different one silently is a lie.

    ``gpu`` is the same request spelled differently - the check normalises it to
    ``cuda`` - so it has to refuse too, and the config must survive unchanged
    either way rather than being persisted as ``cpu``.
    """
    patch_runtime(BARE, fake_ort(["CPUExecutionProvider"]))
    cfg = {"default_device": configured}
    outcome = StartupCheckOutcome()
    _checks_with_config(cfg)._check_device_and_vram(outcome)

    assert cfg["default_device"] == configured
    assert not outcome.forced_cpu
    assert outcome.hard_failures


@pytest.mark.parametrize("host", [BARE, ROCM_UNREADABLE], ids=["no-gpu", "no-memory"])
def test_the_refusal_says_how_to_boot(patch_runtime, host):
    """A refusal with no way out strands the owner with a server that will not start.

    Whether the GPU is missing or cannot be measured, the hard failure has to
    carry the file to edit and the values that work; otherwise the only remedy
    is reading this source.
    """
    patch_runtime(host, fake_ort(["CPUExecutionProvider"]))
    outcome = StartupCheckOutcome()
    _checks_with_config({"default_device": "cuda"})._check_device_and_vram(outcome)

    assert len(outcome.hard_failures) == 1
    failure = outcome.hard_failures[0]
    assert CONFIG_PATH in failure
    assert "`default_device`" in failure
    assert "`cpu`" in failure and "`auto`" in failure


def test_an_unset_default_still_falls_back_quietly(patch_runtime):
    """The positive control: falling back for someone with no preference is the point.

    Without it the refusal above could be satisfied by refusing everything,
    which would strand every machine that has no GPU.
    """
    patch_runtime(BARE, fake_ort(["CPUExecutionProvider"]))
    cfg = {"default_device": "auto"}
    outcome = StartupCheckOutcome()
    _checks_with_config(cfg)._check_device_and_vram(outcome)

    assert not outcome.hard_failures
    assert outcome.forced_cpu
    # Still "auto", so the next boot re-checks after a driver or CUDA upgrade.
    assert cfg["default_device"] == "auto"
