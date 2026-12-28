"""The PixlStash tagger service on ONNX Runtime: loading, tagging, the CPU
fallback and Grad-CAM.

A tiny DINOv3 ViT with seeded random weights stands in for the real
86M-parameter checkpoint. ``test_onnx_graphs.py`` holds the graph to the
PyTorch model; these tests cover what the service does around it.
"""

import json
import threading
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from onnxruntime.capi.onnxruntime_pybind11_state import EPFail
from PIL import Image
from safetensors.numpy import save_file

from pixlstash.inference.graphs import dinov3
from pixlstash.inference.model_lifecycle import ModelLifecycleManager
from pixlstash.tagger_plugins.pixlstash_tagger import (
    PIXLSTASH_TAGGER_CONFIG_FILENAME,
    PIXLSTASH_TAGGER_DINOV3_ARCH,
    PIXLSTASH_TAGGER_FILENAME,
    PIXLSTASH_TAGGER_META_FILENAME,
    PixlStashTaggerService,
    UnknownAnomalyLabel,
)
from pixlstash.utils.accelerator import ShapeCompileError
from tests.test_onnx_graphs import REFERENCE, seeded_weights

CASE = json.loads(REFERENCE.read_text())["dinov3_tagger"]
LABELS = ["malformed_hand", "waxy skin", "1girl", "blocky", "flux chin"]
SIZE = 64
CPU = ["CPUExecutionProvider"]
COREML = [("CoreMLExecutionProvider", {}), "CPUExecutionProvider"]
REFUSAL = "CoreMLExecutionProvider could not build the graph: error code: -14"


def _pictures(count: int) -> list[tuple[str, Image.Image]]:
    rng = np.random.default_rng(5)
    return [
        (f"p{i}.png", Image.fromarray(rng.integers(0, 256, (40, 56, 3), np.uint8)))
        for i in range(count)
    ]


def _write_model(
    folder, *, labels=LABELS, arch=PIXLSTASH_TAGGER_DINOV3_ARCH, thresholds=None
):
    (folder / PIXLSTASH_TAGGER_CONFIG_FILENAME).write_text(json.dumps(CASE["config"]))
    save_file(
        seeded_weights(CASE["shapes"], CASE["weight_seed"]),
        str(folder / PIXLSTASH_TAGGER_FILENAME),
    )
    meta = {"arch": arch, "labels": labels, "label_thresholds": thresholds or {}}
    (folder / PIXLSTASH_TAGGER_META_FILENAME).write_text(json.dumps(meta))
    return folder


def _service(folder, batch=2, **options) -> PixlStashTaggerService:
    service = PixlStashTaggerService(
        device="cpu", model_dir=str(folder), batch_size_fn=lambda: batch, **options
    )
    service._image_size_full = SIZE
    service.init()
    return service


def _probabilities(folder, items, int8=True) -> np.ndarray:
    """What the graph alone gives for *items*, without the service. On the
    CPU the service runs the int8 graph unless told not to."""
    model = dinov3.Dinov3Tagger.from_files(
        str(folder / PIXLSTASH_TAGGER_FILENAME),
        str(folder / PIXLSTASH_TAGGER_CONFIG_FILENAME),
        CPU,
        int8=int8,
    )
    values = dinov3.pixel_values([image for _, image in items], (SIZE, SIZE))
    return 1.0 / (1.0 + np.exp(-model.logits(values).astype(np.float64)))


@pytest.fixture(scope="module")
def model_dir(tmp_path_factory):
    return _write_model(tmp_path_factory.mktemp("tagger"))


def test_scores_are_the_graph_s_sigmoids_across_batches(model_dir):
    """Three pictures in batches of two: every picture's scores are its own."""
    items = _pictures(3)
    expected = _probabilities(model_dir, items)

    scores = _service(model_dir).score_items(items, min_confidence=0.0)

    assert list(scores) == [key for key, _ in items]
    for row, (key, _) in zip(expected, items):
        assert scores[key]["malformed hand"] == pytest.approx(row[0], abs=1e-5)
        assert scores[key]["blocky"] == pytest.approx(row[3], abs=1e-5)


@pytest.mark.parametrize("cpu_int8", [True, False])
def test_the_cpu_int8_option_picks_the_graph_the_service_runs(model_dir, cpu_int8):
    """On by default; off, the CPU runs full precision."""
    items = _pictures(2)
    options = {} if cpu_int8 else {"cpu_int8": False}
    service = _service(model_dir, **options)

    scores = service.score_items(items, min_confidence=0.0)

    assert service._model.int8 is cpu_int8
    expected = _probabilities(model_dir, items, int8=cpu_int8)
    for row, (key, _) in zip(expected, items):
        assert scores[key]["blocky"] == pytest.approx(row[3], abs=1e-5)


@pytest.mark.parametrize(
    "providers, int8",
    [
        (["CPUExecutionProvider"], True),
        (["CUDAExecutionProvider", "CPUExecutionProvider"], False),
        (["CoreMLExecutionProvider", "CPUExecutionProvider"], False),
    ],
    ids=["cpu", "cuda", "coreml"],
)
def test_only_a_cpu_session_gets_the_int8_graph(
    model_dir, monkeypatch, providers, int8
):
    """Int8 multiplies are a CPU path: a GPU keeps its float graph."""
    service = _service(model_dir)
    monkeypatch.setattr(service, "_providers", lambda device: providers)
    asked = []

    def from_files(weights, config, given, int8=False):
        asked.append((given, int8))
        return SimpleNamespace(providers=given, prepare=lambda height, width: None)

    monkeypatch.setattr(dinov3.Dinov3Tagger, "from_files", from_files)

    service._build_model("cuda")

    assert asked == [(providers, int8)]


def test_tags_follow_each_label_s_threshold_and_the_offset(tmp_path):
    """A label's own threshold beats the default; the offset moves them all."""
    items = _pictures(1)
    prob = _probabilities(_write_model(tmp_path), items)[0]
    thresholds = {
        "malformed_hand": float(prob[0]) - 0.01,  # just passes
        "waxy skin": float(prob[1]) + 0.01,  # just fails
    }
    service = _service(_write_model(tmp_path, thresholds=thresholds))

    tags = service.tag_items(items, threshold=0.999)["p0.png"]
    raised = service.tag_items(items, threshold=0.999, threshold_offset=0.02)

    assert "malformed hand" in tags
    assert "waxy skin" not in tags
    assert "p0.png" not in raised or "malformed hand" not in raised["p0.png"]


def test_tag_and_score_gives_what_the_two_passes_give(model_dir):
    items = _pictures(3)
    service = _service(model_dir)

    tags, scores = service.tag_and_score_items(items, threshold=0.5)

    assert tags == service.tag_items(items, threshold=0.5)
    assert scores == service.score_items(items)


def test_a_convnext_checkpoint_is_refused_by_name(tmp_path):
    """Only the ONNX graph can run the tagger now; an old ConvNeXt download
    must say so rather than fail inside the graph builder."""
    folder = _write_model(tmp_path, arch="convnext_base")
    service = PixlStashTaggerService(
        device="cpu", model_dir=str(folder), batch_size_fn=lambda: 2
    )

    with pytest.raises(ValueError, match="Unsupported PixlStash tagger arch"):
        service.init()
    assert not service.is_loaded()


def test_labels_that_do_not_match_the_head_are_refused(tmp_path):
    folder = _write_model(tmp_path, labels=LABELS[:4])
    service = PixlStashTaggerService(
        device="cpu", model_dir=str(folder), batch_size_fn=lambda: 2
    )

    with pytest.raises(ValueError, match="5 outputs but its metadata lists 4"):
        service.init()


def test_a_missing_config_is_named(tmp_path):
    folder = _write_model(tmp_path)
    (folder / PIXLSTASH_TAGGER_CONFIG_FILENAME).unlink()
    service = PixlStashTaggerService(
        device="cpu", model_dir=str(folder), batch_size_fn=lambda: 2
    )
    assert service.needs_download()
    with pytest.raises(FileNotFoundError, match="DINOv3 config"):
        service.init()


class _FailingModel:
    """A model that fails every run with *error*."""

    compiles_per_shape = False

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    def logits(self, values, pad_to=None):
        self.calls += 1
        raise self.error


def test_an_outdated_tagger_asks_for_its_update_once(tmp_path, monkeypatch):
    """Wrong if the first load does not ask: a tagger that was off when the
    server started keeps its old model until a restart. Wrong too if every
    load asks: the tagger is unloaded when idle, and without a network each
    tagging run waited for minutes."""
    # A folder of its own: the module's model_dir is shared, and this test
    # changes what is in it.
    folder = _write_model(tmp_path)
    asked = []

    def offline(**kwargs):
        asked.append(kwargs["filename"])
        raise ConnectionError("no network")

    monkeypatch.setattr("huggingface_hub.hf_hub_download", offline)
    service = PixlStashTaggerService(
        device="cpu", model_dir=str(folder), batch_size_fn=lambda: 2
    )
    manager = ModelLifecycleManager("cpu")
    assert service.needs_download(), "the files do not count as out of date"

    assert manager.ensure_tagging_ready(None, service, False, True)
    assert service.is_loaded()
    assert asked == [PIXLSTASH_TAGGER_FILENAME]

    # Not again after an idle unload.
    service.unload()
    assert manager.ensure_tagging_ready(None, service, False, True)
    assert asked == [PIXLSTASH_TAGGER_FILENAME]

    # Files that are gone are still asked for.
    service.unload()
    (folder / PIXLSTASH_TAGGER_FILENAME).unlink()
    assert not manager.ensure_tagging_ready(None, service, False, True)
    assert asked == [PIXLSTASH_TAGGER_FILENAME] * 2


def test_a_second_load_waits_for_the_update_in_progress(tmp_path, monkeypatch):
    """Wrong if it loads the old files meanwhile: the tagger then keeps the
    old model after the update, while its metadata names the new one."""
    # A folder of its own: the module's model_dir is shared, and this test
    # changes what is in it.
    folder = _write_model(tmp_path)
    downloading = threading.Event()
    release = threading.Event()
    loaded_during_download = threading.Event()

    def slow_offline(**kwargs):
        downloading.set()
        assert release.wait(10), "the test never released the download"
        raise ConnectionError("no network")

    monkeypatch.setattr("huggingface_hub.hf_hub_download", slow_offline)
    service = PixlStashTaggerService(
        device="cpu", model_dir=str(folder), batch_size_fn=lambda: 2
    )
    load = service.init_or_cpu_fallback

    def watched_load():
        if downloading.is_set() and not release.is_set():
            loaded_during_download.set()
        return load()

    monkeypatch.setattr(service, "init_or_cpu_fallback", watched_load)
    manager = ModelLifecycleManager("cpu")
    results = []

    def ready():
        results.append(manager.ensure_tagging_ready(None, service, False, True))

    first = threading.Thread(target=ready)
    first.start()
    second = threading.Thread(target=ready)
    try:
        assert downloading.wait(5), "the update was never asked for"
        second.start()
        # Without a fix the second call reaches the load at once.
        assert not loaded_during_download.wait(2), "loaded the old files meanwhile"
    finally:
        release.set()
        first.join(10)
        if second.ident is not None:
            second.join(10)

    assert results == [True, True]
    assert service.is_loaded()


def test_a_gpu_out_of_memory_reruns_the_batch_on_the_cpu(model_dir, monkeypatch):
    """ONNX Runtime's arena says "Failed to allocate memory": the session is
    rebuilt on the CPU and the same batch runs there, so no picture is lost."""
    items = _pictures(3)
    expected = _probabilities(model_dir, items)
    service = _service(model_dir)
    built = []
    real_build = service._build_model
    monkeypatch.setattr(
        service,
        "_build_model",
        lambda device: built.append(device) or real_build(device),
    )
    service._device = "cuda"
    failing = _FailingModel(
        RuntimeError("Failed to allocate memory for requested buffer of size 1024")
    )
    service._model = failing

    scores = service.score_items(items, min_confidence=0.0)

    assert built == ["cpu"]
    assert service._device == "cpu"
    assert failing.calls == 1
    assert list(scores) == [key for key, _ in items]
    assert scores["p0.png"]["malformed hand"] == pytest.approx(expected[0][0], abs=1e-5)


def test_a_failed_gpu_run_reruns_the_batch_on_the_cpu(model_dir):
    """cuDNN could not set up a convolution. The pictures stayed untagged and the
    same task was handed out again at once, without end."""
    items = _pictures(3)
    expected = _probabilities(model_dir, items)
    service = _service(model_dir)
    service._device = "cuda"
    service._model = _FailingModel(EPFail("CUDNN_FE failure 11: CUDNN_BACKEND_API"))

    scores = service.score_items(items, min_confidence=0.0)

    assert service._device == "cpu"
    assert scores["p2.png"]["malformed hand"] == pytest.approx(expected[2][0], abs=1e-5)


def test_another_failure_ends_the_run_without_moving_to_the_cpu(model_dir, monkeypatch):
    service = _service(model_dir)
    monkeypatch.setattr(
        service, "_build_model", lambda device: pytest.fail("must not rebuild")
    )
    service._device = "cuda"
    service._model = _FailingModel(RuntimeError("an invalid input"))

    assert service.score_items(_pictures(3)) == {}
    assert service._device == "cuda"


@pytest.mark.filterwarnings("ignore:Specified provider 'CoreMLExecutionProvider'")
def test_a_graph_coreml_refuses_loads_the_tagger_on_the_cpu(
    model_dir, monkeypatch, caplog
):
    """CoreML failed to build the tagger at load on a Mac, and the tagger was
    switched off. Wrong if the load fails, or if a later load asks CoreML to
    compile it again."""
    refused = []
    real_prepare = dinov3.Dinov3Tagger.prepare

    def prepare(self, height, width):
        if self._fixed is not None:
            refused.append((height, width))
            raise ShapeCompileError(REFUSAL)
        real_prepare(self, height, width)

    monkeypatch.setattr(dinov3.Dinov3Tagger, "prepare", prepare)
    service = PixlStashTaggerService(
        device="mps", model_dir=str(model_dir), batch_size_fn=lambda: 2
    )
    service._image_size_full = SIZE
    monkeypatch.setattr(
        service, "_providers", lambda device: CPU if device == "cpu" else COREML
    )

    service.init()

    assert refused == [(SIZE, SIZE)]
    assert service.is_loaded() and service._device == "cpu"
    assert service._model.int8  # the CPU's graph
    assert "error code: -14" in caplog.text
    service.unload()
    service.init()
    assert refused == [(SIZE, SIZE)]
    assert service._device == "cpu"


def test_a_size_coreml_refuses_mid_run_reruns_the_batch_on_the_cpu(
    model_dir, monkeypatch
):
    """A crop size CoreML cannot build: the batch runs again on the CPU and
    no picture is lost. Wrong if the run ends, or a later load asks CoreML."""
    items = _pictures(3)
    expected = _probabilities(model_dir, items)
    service = _service(model_dir)
    built = []
    real_build = service._build_model
    monkeypatch.setattr(
        service,
        "_build_model",
        lambda device: built.append(device) or real_build(device),
    )
    service._device = service._configured_device = "mps"
    failing = _FailingModel(ShapeCompileError(REFUSAL))
    service._model = failing

    scores = service.score_items(items, min_confidence=0.0)

    assert built == ["cpu"]
    assert failing.calls == 1
    assert scores["p2.png"]["malformed hand"] == pytest.approx(expected[2][0], abs=1e-5)
    service.unload()
    assert service._device == "cpu"


class _RecordingModel:
    """Returns zero logits and records the padding it was asked for."""

    def __init__(self, compiles_per_shape: bool) -> None:
        self.compiles_per_shape = compiles_per_shape
        self.pads = []

    def logits(self, values, pad_to=None):
        self.pads.append(pad_to)
        return np.zeros((len(values), len(LABELS)), np.float32)


@pytest.mark.parametrize("compiles", [True, False])
def test_batches_are_padded_only_for_a_provider_that_compiles_per_shape(
    model_dir, compiles
):
    """CoreML and MIGraphX compile once per input shape; a short last batch
    would cost them another compile."""
    service = _service(model_dir, batch=2)
    model = _RecordingModel(compiles)
    service._model = model

    service.score_items(_pictures(3))

    assert model.pads == ([2, 2] if compiles else [None, None])


def test_a_picture_that_cannot_be_read_is_left_out(model_dir):
    class Broken:
        def convert(self, mode):
            raise OSError("truncated file")

    items = _pictures(2)
    items.insert(1, ("broken.png", Broken()))

    scores = _service(model_dir).score_items(items)

    assert list(scores) == ["p0.png", "p1.png"]


def test_gradcam_is_the_graph_s_map_resized_and_scaled_to_its_peak(model_dir):
    """As ``F.interpolate(mode="bilinear")`` did, at the full input size."""
    service = _service(model_dir)
    image = _pictures(1)[0][1]
    raw = service._model.cam(dinov3.pixel_values([image], (SIZE, SIZE)), 3)

    cam = service._compute_gradcam(image, 3)

    expected = cv2.resize(raw.astype(np.float32), (SIZE, SIZE))
    expected = (expected - expected.min()) / (expected.max() - expected.min())
    assert cam.shape == (SIZE, SIZE)
    assert float(cam.min()) == 0.0 and float(cam.max()) == pytest.approx(1.0)
    assert np.allclose(cam, expected, atol=1e-5)


def test_localising_an_unknown_label_is_refused(model_dir):
    with pytest.raises(UnknownAnomalyLabel):
        _service(model_dir).localize_anomaly(_pictures(1)[0][1], "not a label")


def test_unload_drops_the_session(model_dir):
    service = _service(model_dir)
    assert service.is_loaded()

    service.unload()

    assert not service.is_loaded()
    assert service.score_items(_pictures(1)) == {}
