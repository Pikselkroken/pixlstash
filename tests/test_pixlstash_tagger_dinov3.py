"""The DINOv3 ViT-B/16 anomaly tagger: building, loading and Grad-CAM.

A tiny random ViT stands in for the real 86M-parameter checkpoint; what is
under test is the module layout (the trainer's state-dict keys must load
strictly) and the token-to-grid reshape Grad-CAM depends on.
"""

import json
import threading

import pytest
import torch
from PIL import Image
from safetensors.torch import save_file
from torchvision import transforms

from pixlstash.inference.engine import InferenceEngine
from pixlstash.inference.model_lifecycle import ModelLifecycleManager
from pixlstash.inference.workflows.tagging import TaggingWorkflow
from pixlstash.utils.model_utils import MODEL_CONSTRUCTION_LOCK
from pixlstash.tagger_plugins.pixlstash_tagger import (
    PIXLSTASH_TAGGER_CONFIG_FILENAME,
    PIXLSTASH_TAGGER_DINOV3_ARCH,
    PIXLSTASH_TAGGER_FILENAME,
    PIXLSTASH_TAGGER_META_FILENAME,
    PIXLSTASH_TAGGER_REV_FILENAME,
    PIXLSTASH_TAGGER_REVISION,
    PixlStashTaggerService,
    _build_dinov3_tagger,
    _vit_patch_tokens_to_nchw,
)

LABELS = ["malformed hand", "waxy skin", "1girl"]

# The real dinov3_config.json, shrunk: same token layout (CLS + 4 registers,
# 16 px patches), a fraction of the width and depth.
TINY_CONFIG = {
    "model_type": "dinov3_vit",
    "hidden_size": 32,
    "intermediate_size": 64,
    "num_attention_heads": 2,
    "num_hidden_layers": 2,
    "num_register_tokens": 4,
    "patch_size": 16,
    "image_size": 64,
    "layerscale_value": 1.0,
    "pos_embed_rescale": 2.0,
    "rope_theta": 100.0,
    "key_bias": False,
    "query_bias": True,
    "value_bias": True,
    "proj_bias": True,
    "mlp_bias": True,
}


@pytest.fixture
def model_dir(tmp_path):
    """A model folder holding a random tiny ViT tagger as the downloader leaves it."""
    config_path = tmp_path / PIXLSTASH_TAGGER_CONFIG_FILENAME
    config_path.write_text(json.dumps(TINY_CONFIG))
    torch.manual_seed(0)
    reference = _build_dinov3_tagger(str(config_path), len(LABELS))
    save_file(reference.state_dict(), str(tmp_path / PIXLSTASH_TAGGER_FILENAME))
    (tmp_path / PIXLSTASH_TAGGER_META_FILENAME).write_text(
        json.dumps({"arch": PIXLSTASH_TAGGER_DINOV3_ARCH, "labels": LABELS})
    )
    return tmp_path, reference.eval()


def _service(model_dir) -> PixlStashTaggerService:
    service = PixlStashTaggerService(
        device="cpu", model_dir=str(model_dir), batch_size_fn=lambda: 2
    )
    service.init()
    return service


def test_the_trainers_state_dict_loads_strictly_and_scores_the_same(model_dir):
    folder, reference = model_dir
    keys = set(reference.state_dict())
    # pixltagger's layout; a renamed module would no longer load its checkpoints.
    for key in (
        "features.embeddings.patch_embeddings.weight",
        "features.embeddings.register_tokens",
        "features.model.layer.1.attention.q_proj.weight",
        "features.norm.weight",
        "classifier.0.weight",
        "classifier.2.weight",
    ):
        assert key in keys, key
    assert not any(k.startswith("classifier.1.") for k in keys)

    service = _service(folder)  # load_state_dict is strict
    x = torch.randn(2, 3, 64, 96)
    with torch.inference_mode():
        assert torch.equal(service._model(x), reference(x))
    assert service._model.classifier[2].out_features == len(LABELS)


def test_the_model_is_built_under_the_process_wide_construction_lock(
    model_dir, monkeypatch
):
    """A Transformers load elsewhere can switch construction to the meta device."""
    folder, _ = model_dir
    held = []
    real_build = PixlStashTaggerService._build_model

    def spy(self, arch, num_labels):
        held.append(MODEL_CONSTRUCTION_LOCK._is_owned())
        return real_build(self, arch, num_labels)

    monkeypatch.setattr(PixlStashTaggerService, "_build_model", spy)
    _service(folder)
    assert held == [True]


def test_a_missing_config_is_named_rather_than_crashing_in_transformers(model_dir):
    folder, _ = model_dir
    (folder / PIXLSTASH_TAGGER_CONFIG_FILENAME).unlink()
    service = PixlStashTaggerService(
        device="cpu", model_dir=str(folder), batch_size_fn=lambda: 2
    )
    assert service.needs_download()
    with pytest.raises(FileNotFoundError, match="DINOv3 config"):
        service.init()


def test_an_outdated_tagger_asks_for_its_update_once(model_dir, monkeypatch):
    """Wrong if the first load does not ask: a tagger that was off when the
    server started keeps its old model until a restart. Wrong too if every
    load asks: the tagger is unloaded when idle, and without a network each
    tagging run waited for minutes."""
    folder, _ = model_dir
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


def test_a_second_load_waits_for_the_update_in_progress(model_dir, monkeypatch):
    """Wrong if it loads the old files meanwhile: the tagger then keeps the
    old model after the update, while its metadata names the new one."""
    folder, _ = model_dir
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


OLD_REVISION = "0123456789abcdef0123456789abcdef01234567"


def _put_model(folder, revision, version=43):
    """Give the files in *folder* a version, and *revision* as their sidecar."""
    meta_path = folder / PIXLSTASH_TAGGER_META_FILENAME
    meta = json.loads(meta_path.read_text())
    meta_path.write_text(json.dumps({**meta, "version": version}))
    rev_path = folder / PIXLSTASH_TAGGER_REV_FILENAME
    rev_path.unlink(missing_ok=True)
    if revision is not None:
        rev_path.write_bytes(revision)


def _stamped_version(service):
    """The version a tag pass writes on the predictions of *service*."""
    engine = InferenceEngine.__new__(InferenceEngine)
    engine.pixlstash_tagger_service = service
    workflow = TaggingWorkflow(engine, use_wd14=False, use_pixlstash_tagger=True)
    return workflow.active_model_version()


@pytest.mark.parametrize(
    ("revision", "expected"),
    [
        (OLD_REVISION.encode() + b"\n", "v43-0123456789ab"),
        # Nothing here says which files these are, so no commit is claimed.
        (b"main", "v43"),
        (None, "v43"),
        (OLD_REVISION[:20].encode(), "v43"),  # its write was cut short
        # An "@" would make the rows a plugin's.
        (b"a@b", "v43"),
    ],
)
def test_predictions_are_stamped_with_the_model_files_on_disk(
    model_dir, revision, expected
):
    """Two models can share a version number; only the commit tells them apart."""
    folder, _ = model_dir
    _put_model(folder, revision)
    assert _stamped_version(_service(folder)) == expected


def test_a_model_that_could_not_be_updated_keeps_its_own_name(model_dir, monkeypatch):
    """Wrong if the pinned revision is stamped: without a network the old model
    still runs, and its numbers would pass for the new model's for good."""
    folder, _ = model_dir
    _put_model(folder, OLD_REVISION.encode())

    def offline(**kwargs):
        raise ConnectionError("no network")

    monkeypatch.setattr("huggingface_hub.hf_hub_download", offline)
    service = PixlStashTaggerService(
        device="cpu", model_dir=str(folder), batch_size_fn=lambda: 2
    )
    assert ModelLifecycleManager("cpu").ensure_tagging_ready(None, service, False, True)
    assert _stamped_version(service) == "v43-0123456789ab"


def test_the_stamped_name_is_the_loaded_models_not_the_newest_files(model_dir):
    """New files on disk do not run before the next load."""
    folder, _ = model_dir
    _put_model(folder, OLD_REVISION.encode())
    service = _service(folder)

    _put_model(folder, PIXLSTASH_TAGGER_REVISION.encode(), version=44)
    assert _stamped_version(service) == "v43-0123456789ab"

    service.unload()
    new_name = f"v44-{PIXLSTASH_TAGGER_REVISION[:12]}"
    assert _stamped_version(service) == new_name
    service.init()
    assert _stamped_version(service) == new_name


def test_patch_tokens_land_on_their_grid_cell_for_a_non_square_input():
    skip, height, width, patch = 5, 2 * 16, 3 * 16, 16
    # Token i carries the value i in every channel.
    tokens = torch.arange(skip + 6, dtype=torch.float32).view(1, -1, 1).expand(1, -1, 4)
    grid = _vit_patch_tokens_to_nchw(tokens, skip, (height, width), patch)
    assert grid.shape == (1, 4, 2, 3)
    for r in range(2):
        for c in range(3):
            assert grid[0, 0, r, c].item() == skip + r * 3 + c


def test_gradcam_runs_on_a_non_square_token_grid(model_dir, monkeypatch):
    folder, _ = model_dir
    service = _service(folder)
    service._image_size_full = 64
    non_square = transforms.Compose(
        [
            transforms.Resize((48, 80)),
            transforms.ToTensor(),
        ]
    )
    monkeypatch.setattr(service, "_get_transform", lambda size: non_square)
    cam = service._compute_gradcam(Image.new("RGB", (120, 70), (200, 90, 40)), 0)
    assert cam.shape == (64, 64)
    # Normalised to its peak, so a dead hook (an all-zero map) fails here.
    assert float(cam.min()) == 0.0 and float(cam.max()) == pytest.approx(1.0)
    assert service._model.classifier[2].weight.grad is None  # zeroed afterwards
