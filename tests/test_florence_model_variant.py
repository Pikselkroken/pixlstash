#!/usr/bin/env python3
"""Tests for the configurable Florence-2 checkpoint (issue #512).

These tests never load a model: they exercise the variant plumbing only -
the service's variant switch, the VRAM figure the gate charges, the plugin
parameter schema, and the engine property that reads the user's setting.
"""

from types import SimpleNamespace

import onnxruntime
import pytest
from onnxruntime.capi.onnxruntime_pybind11_state import Fail
from PIL import Image

from pixlstash.inference import vram_budget
from pixlstash.inference.engine import InferenceEngine
from pixlstash.inference.workflows.description import DescriptionWorkflow
from pixlstash.tagger_plugins import florence2
from pixlstash.tagger_plugins.florence2 import (
    DEFAULT_FLORENCE_VARIANT,
    FLORENCE_BASE_VRAM_MB,
    FLORENCE_LARGE_FT_VRAM_MB,
    FLORENCE_MODEL_VARIANTS,
    Florence2Plugin,
    Florence2Service,
)
from pixlstash.tasks.detection_task import DetectionTask
from pixlstash.tasks.ocr_task import OcrTask
from tests import arbiter_fakes


def _service(**kwargs) -> Florence2Service:
    return Florence2Service(device="cpu", **kwargs)


class _FakeOnnx:
    """Stands in for :class:`Florence2Onnx`; records the providers it got.

    ``fail_on`` names a provider whose sessions refuse to build. ``only_cpu``
    has every session open on the CPU, whatever was asked for.
    """

    built: list = []
    fail_on: str | None = None
    only_cpu = False

    def __init__(self, paths, providers, stage_depths, text_providers=None):
        names = [p if isinstance(p, str) else p[0] for p in providers]
        if _FakeOnnx.fail_on in names:
            raise Fail(f"{_FakeOnnx.fail_on} could not build the session")
        self.vision = names
        self.text = [
            p if isinstance(p, str) else p[0] for p in (text_providers or providers)
        ]
        self.stage_depths = stage_depths
        _FakeOnnx.built.append(self)

    @property
    def providers(self):
        return ["CPUExecutionProvider"] if _FakeOnnx.only_cpu else self.vision


@pytest.fixture
def fake_onnx(monkeypatch):
    """Load the service without model files, under a chosen provider list."""
    _FakeOnnx.built = []
    _FakeOnnx.fail_on = None
    _FakeOnnx.only_cpu = False
    monkeypatch.setattr(florence2, "Florence2Onnx", _FakeOnnx)
    monkeypatch.setattr(
        florence2, "hub_files_local_first", lambda repo, files, rev: list(files)
    )

    def available(providers):
        monkeypatch.setattr(onnxruntime, "get_available_providers", lambda: providers)

    return available


class TestVariantRegistry:
    def test_default_is_base(self):
        assert DEFAULT_FLORENCE_VARIANT == "base"
        assert FLORENCE_MODEL_VARIANTS[DEFAULT_FLORENCE_VARIANT]["model"].endswith(
            "Florence-2-base"
        )

    def test_every_variant_pins_a_revision(self):
        # An unpinned HuggingFace ref is a silent supply-chain change.
        for key, spec in FLORENCE_MODEL_VARIANTS.items():
            assert spec.get("revision"), f"variant {key!r} has no pinned revision"
            assert spec.get("model")
            assert isinstance(spec.get("vram_mb"), int)
            assert spec.get("label")


class TestServiceVariantSwitch:
    def test_defaults_to_base(self):
        svc = _service()
        assert svc.model_variant == "base"
        assert svc.base_vram_mb == FLORENCE_BASE_VRAM_MB
        assert svc._model_name == "onnx-community/Florence-2-base"

    def test_switch_updates_model_revision_and_vram(self):
        svc = _service()
        svc.set_model_variant("large-ft")
        assert svc.model_variant == "large-ft"
        assert svc._model_name == "onnx-community/Florence-2-large-ft"
        assert svc._model_revision == FLORENCE_MODEL_VARIANTS["large-ft"]["revision"]
        assert svc.base_vram_mb == FLORENCE_LARGE_FT_VRAM_MB

    def test_switch_unloads_a_resident_checkpoint(self):
        svc = _service()
        svc._model = object()
        svc._model_device = "cpu"
        assert svc.is_loaded()
        svc.set_model_variant("large-ft")
        assert not svc.is_loaded()
        assert svc._model is None
        assert svc._model_device is None

    def test_switching_to_the_same_variant_keeps_the_model_loaded(self):
        svc = _service()
        svc._model = object()
        svc.set_model_variant("base")
        assert svc.is_loaded()

    def test_unknown_variant_is_ignored_not_applied(self):
        svc = _service()
        svc.set_model_variant("does-not-exist")
        assert svc.model_variant == "base"
        assert svc._model_name == "onnx-community/Florence-2-base"

    def test_empty_variant_falls_back_to_default(self):
        svc = _service()
        svc.set_model_variant("large-ft")
        svc.set_model_variant("")
        assert svc.model_variant == DEFAULT_FLORENCE_VARIANT

    def test_state_info_reports_the_variant(self):
        svc = _service()
        svc.set_model_variant("large-ft")
        info = svc.state_info()
        assert info["florence_variant"] == "large-ft"
        assert info["florence_model"] == "onnx-community/Florence-2-large-ft"


class TestVramGateFollowsTheVariant:
    @pytest.mark.parametrize(
        "variant,expected",
        [("base", FLORENCE_BASE_VRAM_MB), ("large-ft", FLORENCE_LARGE_FT_VRAM_MB)],
    )
    def test_description_batch_size_charges_the_selected_footprint(
        self, variant, expected
    ):
        seen: list[int] = []

        def vram_cap(base_mb, per_item_mb):
            seen.append(base_mb)
            return 8

        svc = Florence2Service(device="cuda", vram_cap_fn=vram_cap)
        svc.set_model_variant(variant)
        svc.description_batch_size()
        assert seen == [expected]

    @pytest.mark.parametrize("variant", ["base", "large-ft"])
    def test_the_largest_batch_for_a_small_card_is_admitted_on_it(
        self, monkeypatch, variant
    ):
        """Wrong if a batch is sized to use memory the scheduler keeps free:
        it refuses that batch, and every caption is made on the CPU."""
        monkeypatch.setattr(vram_budget, "query_total_vram_mb", lambda: 4096)
        monkeypatch.setattr(arbiter_fakes, "TOTAL", 4096)
        budget = vram_budget.VramBudget("cuda")
        budget.set_budget_gb(4.0)
        svc = Florence2Service(device="cuda", vram_cap_fn=budget.limited_batch_cap)
        svc.set_model_variant(variant)
        arbiter, _fake, _usage = arbiter_fakes.make(used_mb=300)

        assert svc.description_batch_size() > 1
        need_mb = svc.estimated_vram_mb(32)
        assert arbiter.try_light("Captions", need_mb=need_mb) is not None

    def test_a_loaded_model_is_charged_the_room_it_works_in(self):
        """The memory a run works in is given back after it, so the next run
        needs it again: 240 MB for one short caption on Base, measured."""
        svc = Florence2Service(device="cuda")
        svc._model = object()
        assert 240 <= svc.estimated_vram_mb(1) < FLORENCE_BASE_VRAM_MB

    @pytest.mark.parametrize(
        "task_class, variant, count, card_mb, measured_mb",
        [
            (OcrTask, "base", 1, 4096, 1187),
            (OcrTask, "base", 3, 4096, 2155),
            (OcrTask, "large-ft", 1, 4096, 2865),
            (OcrTask, "large-ft", 2, 6144, 3825),
            (DetectionTask, "large-ft", 1, 4096, 2393),
            (DetectionTask, "large-ft", 1, 3900, 2393),
        ],
    )
    def test_a_run_with_beams_is_charged_what_it_takes(
        self, monkeypatch, task_class, variant, count, card_mb, measured_mb
    ):
        """Measured on a 4 GB card: pages with the longest answer reading allows,
        and detections of 450 tokens. Wrong if a page is charged like captions,
        because its answers are longer. Wrong if the batch size limits the beams:
        all three of a picture run, also where the batch is one or two. A card
        never gives more than its size less the 1 GB that stays free."""
        monkeypatch.setattr(vram_budget, "query_total_vram_mb", lambda: card_mb)
        budget = vram_budget.VramBudget("cuda")
        budget.set_budget_gb(card_mb / 1024)
        engine = SimpleNamespace(
            device="cuda",
            florence_model_variant=variant,
            florence_service=Florence2Service(
                device="cuda", vram_cap_fn=budget.limited_batch_cap
            ),
        )
        engine.description_workflow = DescriptionWorkflow(engine, image_root=None)
        pictures = [SimpleNamespace(id=n, file_path="a.png") for n in range(count)]

        need_mb = task_class(None, engine, pictures).estimated_vram_mb()
        assert measured_mb <= need_mb <= card_mb - 1024


class TestDeviceFallback:
    def test_cuda_loads_every_graph_on_the_card(self, fake_onnx):
        fake_onnx(["CUDAExecutionProvider", "CPUExecutionProvider"])
        svc = Florence2Service(device="cuda")
        svc.ensure_ready()

        (model,) = _FakeOnnx.built
        assert model.vision[0] == "CUDAExecutionProvider"
        assert model.text[0] == "CUDAExecutionProvider"
        assert model.stage_depths == (1, 1, 9, 1)
        assert svc._model_device == "cuda"
        assert svc._last_fallback_reason is None

    def test_cuda_without_its_provider_loads_cpu_and_records_reason(self, fake_onnx):
        fake_onnx(["CPUExecutionProvider"])
        svc = Florence2Service(device="cuda")
        svc.ensure_ready()

        assert svc.is_loaded()
        assert len(_FakeOnnx.built) == 1
        assert svc._model_device == "cpu"
        assert svc._last_fallback_reason.startswith("cuda_unavailable:")

    def test_a_card_that_opens_no_session_gets_the_cpu_model(self, fake_onnx, caplog):
        """ONNX Runtime can open a session on the CPU where CUDA was asked
        for. That session holds the graph for the card, in float16."""
        fake_onnx(["CUDAExecutionProvider", "CPUExecutionProvider"])
        _FakeOnnx.only_cpu = True
        svc = Florence2Service(device="cuda")
        with caplog.at_level("WARNING"):
            svc.ensure_ready()

        card, cpu = _FakeOnnx.built
        assert card.vision[0] == "CUDAExecutionProvider"
        assert cpu.vision == cpu.text == ["CPUExecutionProvider"]
        assert svc._model is cpu
        assert svc._model_device == "cpu"
        assert svc._last_fallback_reason.startswith("cuda_unavailable:")
        assert "[FLORENCE_FALLBACK] cuda_unavailable" in caplog.text

    def test_a_gpu_that_cannot_build_the_sessions_falls_back_to_cpu(self, fake_onnx):
        fake_onnx(["CUDAExecutionProvider", "CPUExecutionProvider"])
        _FakeOnnx.fail_on = "CUDAExecutionProvider"
        svc = Florence2Service(device="cuda")
        svc.ensure_ready()

        assert [m.vision for m in _FakeOnnx.built] == [["CPUExecutionProvider"]]
        assert svc._model_device == "cpu"
        assert svc._last_fallback_reason.startswith("init_gpu_load_failed:")

    def test_a_failed_cpu_load_leaves_the_service_unloaded(self, fake_onnx):
        fake_onnx(["CPUExecutionProvider"])
        _FakeOnnx.fail_on = "CPUExecutionProvider"
        svc = Florence2Service(device="cpu")
        svc.ensure_ready()

        assert not svc.is_loaded()

    @pytest.mark.parametrize(
        "device, provider",
        [("mps", "CoreMLExecutionProvider"), ("cuda", "MIGraphXExecutionProvider")],
    )
    def test_shape_compiling_providers_get_the_vision_encoder_only(
        self, fake_onnx, device, provider
    ):
        # They compile per input shape, and the decoder's input grows by one
        # token per step.
        fake_onnx([provider, "CPUExecutionProvider"])
        svc = Florence2Service(device=device)
        svc.ensure_ready()

        (model,) = _FakeOnnx.built
        assert model.vision[0] == provider
        assert model.text == ["CPUExecutionProvider"]
        assert svc._model_device == device
        assert svc._last_fallback_reason is None

    def test_mps_without_coreml_loads_cpu_and_records_reason(self, fake_onnx):
        fake_onnx(["CPUExecutionProvider"])
        svc = Florence2Service(device="mps")
        svc.ensure_ready()

        assert svc._model_device == "cpu"
        assert svc._last_fallback_reason.startswith("mps_unavailable:")

    def test_force_cpu_loads_on_the_cpu(self, fake_onnx):
        fake_onnx(["CUDAExecutionProvider", "CPUExecutionProvider"])
        svc = Florence2Service(device="cuda", force_cpu_fn=lambda: True)
        svc.ensure_ready()

        assert [m.vision for m in _FakeOnnx.built] == [["CPUExecutionProvider"]]
        assert svc._last_fallback_reason is None

    @pytest.mark.parametrize(
        "device, error",
        [
            (
                "cuda",
                RuntimeError(
                    "Failed to allocate memory for requested buffer of size 1024"
                ),
            ),
            ("cuda", Fail("Non-zero status code returned while running Conv node")),
            ("mps", RuntimeError("MPS backend out of memory")),
        ],
    )
    def test_a_device_failure_retries_the_caption_on_cpu(
        self, monkeypatch, tmp_path, device, error
    ):
        path = tmp_path / "sample.png"
        Image.new("RGB", (8, 8), "white").save(path)
        svc = Florence2Service(device=device)
        svc._model = object()
        svc._model_device = device
        calls = 0
        fallback_causes = []

        def caption(images):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise error
            return ["Recovered on CPU."]

        def reload_cpu(cause=None):
            fallback_causes.append(cause)
            svc._model_device = "cpu"
            return True

        monkeypatch.setattr(svc, "_caption_images", caption)
        monkeypatch.setattr(svc, "_reload_on_cpu", reload_cpu)

        assert svc.generate_caption(str(path)) == "Recovered on CPU."
        assert calls == 2
        assert fallback_causes == [error]

    def test_a_model_bug_on_the_cpu_is_not_retried(self):
        svc = Florence2Service(device="mps")
        svc._model_device = "cpu"
        assert not svc._is_device_error(RuntimeError("MPS backend out of memory"))
        assert not svc._is_device_error(Fail("Non-zero status code"))

    def test_a_model_bug_on_metal_is_not_retried(self):
        svc = Florence2Service(device="mps")
        svc._model_device = "mps"
        assert not svc._is_device_error(KeyError("pixel_values"))

    def test_an_answer_that_cannot_be_parsed_leaves_out_only_its_picture(
        self, tmp_path
    ):
        paths = []
        for name in ("box", "polygon"):
            path = tmp_path / f"{name}.png"
            Image.new("RGB", (100, 100), "white").save(path)
            paths.append(str(path))

        class Model:
            def generate(self, images, prompt, *, max_new_tokens, num_beams):
                return [
                    "</s><s>dog<loc_0><loc_0><loc_999><loc_999></s>",
                    "</s><s>dog<poly><loc_0><loc_0><loc_9><loc_9></poly></s>",
                ]

        svc = Florence2Service(device="cpu")
        svc._model = Model()
        svc._model_device = "cpu"

        found = svc.detect_objects(paths, prompt="dog")
        assert list(found) == [paths[0]]
        assert found[paths[0]][0][0] == "dog"

    @pytest.mark.parametrize("device, runs", [("cuda", [2, 2, 1]), ("cpu", [5])])
    def test_a_beam_counts_as_an_answer_in_the_batch(self, tmp_path, device, runs):
        """Six answers fit on the card, and each picture decodes with three
        beams. All five pictures at once would take fifteen."""
        paths = []
        for index in range(5):
            path = tmp_path / f"p{index}.png"
            Image.new("RGB", (100, 100), "white").save(path)
            paths.append(str(path))
        seen = []

        class Model:
            def generate(self, images, prompt, *, max_new_tokens, num_beams):
                assert num_beams == 3
                seen.append(len(images))
                return ["</s><s>dog<loc_0><loc_0><loc_999><loc_999></s>"] * len(images)

        svc = Florence2Service(device=device, vram_cap_fn=lambda base_mb, item_mb: 6)
        svc._model = Model()
        svc._model_device = device

        assert list(svc.detect_objects(paths)) == paths
        assert seen == runs

    def test_mps_batches_are_charged_against_the_memory_budget(self):
        seen = []

        def vram_cap(base_mb, per_item_mb):
            seen.append(base_mb)
            return 3

        svc = Florence2Service(device="mps", vram_cap_fn=vram_cap)
        assert svc.description_batch_size() == 3
        assert seen == [FLORENCE_BASE_VRAM_MB]


class TestPluginSchema:
    def test_model_variant_is_a_select_defaulting_to_base(self):
        plugin = Florence2Plugin()
        field = next(
            f for f in plugin.parameter_schema() if f["name"] == "model_variant"
        )
        assert field["type"] == "select"
        assert field["default"] == DEFAULT_FLORENCE_VARIANT
        values = [opt["value"] for opt in field["options"]]
        assert values == list(FLORENCE_MODEL_VARIANTS)

    def test_default_params_include_the_variant(self):
        assert Florence2Plugin().default_params()["model_variant"] == (
            DEFAULT_FLORENCE_VARIANT
        )


class TestEngineReadsTheSetting:
    @staticmethod
    def _variant_for(settings: dict) -> str:
        return InferenceEngine.florence_model_variant.fget(
            SimpleNamespace(_tagger_settings=settings)
        )

    def test_reads_the_configured_variant(self):
        settings = {"plugins": {"florence2": {"params": {"model_variant": "large-ft"}}}}
        assert self._variant_for(settings) == "large-ft"

    def test_defaults_when_unset(self):
        assert self._variant_for({}) == DEFAULT_FLORENCE_VARIANT
        assert self._variant_for({"plugins": {}}) == DEFAULT_FLORENCE_VARIANT
        assert (
            self._variant_for({"plugins": {"florence2": {"params": {}}}})
            == DEFAULT_FLORENCE_VARIANT
        )

    def test_defaults_on_a_malformed_settings_blob(self):
        assert self._variant_for({"plugins": {"florence2": None}}) == (
            DEFAULT_FLORENCE_VARIANT
        )
        assert self._variant_for({"plugins": {"florence2": {"params": None}}}) == (
            DEFAULT_FLORENCE_VARIANT
        )
        assert (
            self._variant_for(
                {"plugins": {"florence2": {"params": {"model_variant": None}}}}
            )
            == DEFAULT_FLORENCE_VARIANT
        )
