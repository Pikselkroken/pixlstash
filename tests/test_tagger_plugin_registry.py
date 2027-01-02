"""Tests for TaggerPluginManager and first-party plugin schemas."""

import json
import threading
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from huggingface_hub import _CACHED_NO_EXIST
from PIL import Image

from pixlstash.db_models.tag_prediction import feeds_anomaly_score
from pixlstash.image_loading_dataset_prepper import ImageLoadingDatasetPrepper
from pixlstash.inference.workflows.tagging import TaggingWorkflow
from pixlstash.routes import taggers as taggers_routes
from pixlstash.tagger_plugins import florence2, joycaption
from pixlstash.tagger_plugins.base import TaggerPlugin, TagResult
from pixlstash.tagger_plugins.pixlstash_tagger import PixlStashTaggerPlugin
from pixlstash.tagger_plugins.registry import TaggerPluginManager
from pixlstash.tagger_plugins.wd14 import WD14Service
from pixlstash.utils.image_processing.orientation import ORIENTATION_TAG
from pixlstash.utils.service.caption_utils import normalize_undesired_tags


EXPECTED_PLUGINS = {"wd14", "pixlstash_tagger", "florence2", "joycaption"}
EXPECTED_SCHEMA_KEYS = {
    "name",
    "display_name",
    "description",
    "author",
    "license",
    "models",
    "supports_tags",
    "supports_descriptions",
    "requires_download",
    "parameters",
    "downloaded_artifacts",
    "is_loaded",
}


@pytest.fixture()
def manager():
    mgr = TaggerPluginManager()
    mgr.reload()
    return mgr


def test_all_three_plugins_registered(manager):
    assert set(manager.plugin_names()) == EXPECTED_PLUGINS


def test_plugin_schemas_have_required_keys(manager):
    for schema in manager.list_plugins():
        assert EXPECTED_SCHEMA_KEYS.issubset(schema.keys()), (
            f"Plugin '{schema.get('name')}' schema missing keys: "
            f"{EXPECTED_SCHEMA_KEYS - schema.keys()}"
        )


def test_plugin_schema_fields_are_correct_types(manager):
    for schema in manager.list_plugins():
        assert isinstance(schema["name"], str) and schema["name"]
        assert isinstance(schema["display_name"], str)
        assert isinstance(schema["author"], str) and schema["author"]
        assert isinstance(schema["license"], str) and schema["license"]
        assert isinstance(schema["models"], list)
        assert isinstance(schema["supports_tags"], bool)
        assert isinstance(schema["supports_descriptions"], bool)
        assert isinstance(schema["requires_download"], bool)
        assert isinstance(schema["parameters"], list)
        assert isinstance(schema["downloaded_artifacts"], list)
        assert isinstance(schema["is_loaded"], bool)


def test_each_parameter_has_required_keys(manager):
    for schema in manager.list_plugins():
        for param in schema["parameters"]:
            for required_key in ("name", "label", "type", "default"):
                assert required_key in param, (
                    f"Plugin '{schema['name']}' param '{param.get('name')}' "
                    f"missing key '{required_key}'"
                )


def test_wd14_supports_tags_not_descriptions(manager):
    plugin = manager.get_plugin("wd14")
    assert plugin is not None
    assert plugin.supports_tags is True
    assert plugin.supports_descriptions is False


def test_pixlstash_tagger_supports_tags_not_descriptions(manager):
    plugin = manager.get_plugin("pixlstash_tagger")
    assert plugin is not None
    assert plugin.supports_tags is True
    assert plugin.supports_descriptions is False


def test_florence2_supports_descriptions_not_tags(manager):
    plugin = manager.get_plugin("florence2")
    assert plugin is not None
    assert plugin.supports_tags is False
    assert plugin.supports_descriptions is True


def test_is_loaded_false_before_init(manager):
    """Plugins must return False from is_loaded() before setup() is called."""
    for name in manager.plugin_names():
        plugin = manager.get_plugin(name)
        assert plugin.is_loaded() is False, (
            f"Plugin '{name}' unexpectedly reports is_loaded=True before init"
        )


def test_default_params_match_schema_defaults(manager):
    for name in manager.plugin_names():
        plugin = manager.get_plugin(name)
        defaults = plugin.default_params()
        for field in plugin.parameter_schema():
            assert field["name"] in defaults
            assert defaults[field["name"]] == field["default"]


def test_default_tagger_settings_structure(manager):
    settings = manager.default_tagger_settings()
    assert "active_description_plugin" in settings
    assert "plugins" in settings
    # Florence-2 should be set as the default active description plugin.
    assert settings["active_description_plugin"] == "florence2"
    # All registered plugins appear in the plugins dict.
    assert set(settings["plugins"].keys()) == EXPECTED_PLUGINS
    # Tag plugins have an "enabled" key; description-only plugins do not.
    for name, entry in settings["plugins"].items():
        plugin = manager.get_plugin(name)
        if plugin.supports_tags:
            assert "enabled" in entry
        if not plugin.supports_tags:
            assert "enabled" not in entry


def test_fill_defaults_adds_missing_plugin(manager):
    partial = {"active_description_plugin": "florence2", "plugins": {}}
    filled = manager.fill_defaults(partial)
    assert set(filled["plugins"].keys()) == EXPECTED_PLUGINS


def test_fill_defaults_preserves_existing_values(manager):
    partial = {
        "active_description_plugin": "florence2",
        "plugins": {
            "wd14": {"enabled": True, "params": {"threshold": 0.99}},
        },
    }
    filled = manager.fill_defaults(partial)
    assert filled["plugins"]["wd14"]["enabled"] is True
    assert filled["plugins"]["wd14"]["params"]["threshold"] == 0.99


def test_fill_defaults_preserves_unknown_plugin_names(manager):
    """Downgrade safety: unknown plugin entries must survive fill_defaults."""
    partial = {
        "active_description_plugin": None,
        "plugins": {
            "legacy_tagger": {"enabled": False, "params": {}},
        },
    }
    filled = manager.fill_defaults(partial)
    assert "legacy_tagger" in filled["plugins"]


def test_joycaption_supports_both_capabilities(manager):
    plugin = manager.get_plugin("joycaption")
    assert plugin is not None
    assert plugin.supports_tags is True
    assert plugin.supports_descriptions is True


def test_joycaption_schema_has_precision_parameter(manager):
    plugin = manager.get_plugin("joycaption")
    names = [f["name"] for f in plugin.parameter_schema()]
    assert "precision" in names
    assert "temperature" in names
    assert "description_prompt" in names
    assert "tag_prompt" in names


def test_tag_plugin_names_contains_tag_capable(manager):
    tag_names = manager.tag_plugin_names()
    assert "wd14" in tag_names
    assert "pixlstash_tagger" in tag_names
    assert "joycaption" in tag_names
    assert "florence2" not in tag_names


def test_description_plugin_names_contains_florence2(manager):
    desc_names = manager.description_plugin_names()
    assert "florence2" in desc_names
    assert "joycaption" in desc_names
    assert "wd14" not in desc_names
    assert "pixlstash_tagger" not in desc_names


def test_list_errors_is_empty_when_all_loaded(manager):
    assert manager.list_errors() == []


def test_joycaption_schema_has_required_parameters(manager):
    plugin = manager.get_plugin("joycaption")
    names = [f["name"] for f in plugin.parameter_schema()]
    assert "precision" in names
    assert "temperature" in names
    assert "description_prompt" in names
    assert "tag_prompt" in names


def test_joycaption_is_not_loaded_before_init(manager):
    plugin = manager.get_plugin("joycaption")
    assert plugin.is_loaded() is False


def test_joycaption_needs_download_until_every_weight_shard_is_cached(
    manager, tmp_path, monkeypatch
):
    """An interrupted download leaves the config cached without every shard."""
    index = tmp_path / "model.safetensors.index.json"
    index.write_text(
        json.dumps(
            {"weight_map": {"a": "model-1.safetensors", "b": "model-2.safetensors"}}
        )
    )
    cached = {
        "config.json": "config",
        index.name: str(index),
        "model-1.safetensors": "shard",
        "model-2.safetensors": "shard",
    }
    monkeypatch.setattr(
        "huggingface_hub.try_to_load_from_cache",
        lambda repo_id, filename, revision=None: cached.get(filename),
    )
    plugin = manager.get_plugin("joycaption")
    assert plugin.needs_download() is False

    del cached["model-2.safetensors"]
    assert plugin.needs_download() is True

    # What the cache answers for a file it recorded as missing from the repo.
    cached["model-2.safetensors"] = _CACHED_NO_EXIST
    assert plugin.needs_download() is True


# --- Plugin-sourced tag predictions ----------------------------------------------
# No shipped plugin exercises this path: wd14 and pixlstash_tagger both take
# built-in routes through TaggingWorkflow, and the description plugins produce no
# tags.  A stub stands in for the third-party plugin the path exists for.


class _StubTagger(TaggerPlugin):
    """Minimal third-party tag plugin: two scored tags and one unscored."""

    name = "stub_tagger"
    supports_tags = True
    requires_download = False

    def __init__(self, version: str = "2026-01") -> None:
        self._version = version

    def model_version(self) -> str:
        return self._version

    def parameter_schema(self):
        return []

    def needs_download(self, parameters=None) -> bool:
        return False

    def init(self, parameters) -> None:
        pass

    def unload(self) -> None:
        pass

    def is_loaded(self) -> bool:
        return True

    def tag_images(self, image_paths, parameters, preloaded=None, stop_event=None):
        return {
            path: [
                TagResult("watermark", 0.8),
                TagResult("sunset", 0.25),
                TagResult("unscored", None),
            ]
            for path in image_paths
        }


def _workflow(
    monkeypatch, plugin, active="stub_tagger", tagger_version=43, undesired=()
):
    """A TaggingWorkflow whose registry resolves *plugin* by name."""
    manager = SimpleNamespace(get_plugin=lambda n: plugin if n == plugin.name else None)
    monkeypatch.setattr(
        "pixlstash.tagger_plugins.registry.get_tagger_plugin_manager",
        lambda: manager,
    )
    engine = SimpleNamespace(
        device="cpu", pixlstash_tagger_version=lambda: tagger_version
    )
    return TaggingWorkflow(
        engine=engine,
        use_wd14=False,
        use_pixlstash_tagger=(active == "pixlstash_tagger"),
        tagger_settings={"active_tag_plugin": active},
        undesired_tags=frozenset(undesired),
    )


def test_plugin_confidences_reach_the_caller(monkeypatch):
    """The workflow used to reduce results to bare tags and drop every score."""
    workflow = _workflow(monkeypatch, _StubTagger())
    scores = {}

    tags = workflow.tag_images(["/tmp/a.png"], out_raw_scores=scores)

    assert tags["/tmp/a.png"] == ["sunset", "unscored", "watermark"]
    # A tag the plugin declined to score contributes nothing, rather than a 0.0
    # the caller would be unable to tell from a real zero.
    assert scores["/tmp/a.png"] == {"watermark": 0.8, "sunset": 0.25}


def test_a_plugin_that_cannot_load_fails_rather_than_finding_no_tags(monkeypatch):
    """Wrong if the failure reads as "no tags": the pictures keep their pending
    mark and the plugin is loaded again on every planner sweep."""

    class _Unloadable(_StubTagger):
        def init(self, parameters) -> None:
            raise OSError("weights missing")

    workflow = _workflow(monkeypatch, _Unloadable())
    with pytest.raises(OSError, match="weights missing"):
        workflow.tag_images(["/tmp/a.png"])


@pytest.mark.parametrize("answers_none", [False, True])
def test_one_picture_a_plugin_cannot_take_costs_the_others_nothing(
    monkeypatch, answers_none
):
    """Wrong if one bad picture fails the batch: tagging with the plugin then
    pauses for ten minutes, and the same batch fails again after that."""

    class _Picky(_StubTagger):
        def tag_images(self, image_paths, parameters, **_kwargs):
            if "/tmp/bad.png" in image_paths and not answers_none:
                raise ValueError("cannot take bad.png")
            return {
                path: None if "bad" in path else [TagResult(tag="cat")]
                for path in image_paths
            }

    workflow = _workflow(monkeypatch, _Picky())
    failed: set = set()
    tags = workflow.tag_images(
        ["/tmp/a.png", "/tmp/bad.png", "/tmp/c.png"], out_failed_paths=failed
    )
    assert tags == {"/tmp/a.png": ["cat"], "/tmp/c.png": ["cat"]}
    assert failed == {"/tmp/bad.png"}

    failed = set()
    assert workflow.tag_images(["/tmp/bad.png"], out_failed_paths=failed) == {}
    assert failed == {"/tmp/bad.png"}, "alone, it says nothing about the plugin"

    # Every one of two or more: the plugin is at fault, not the pictures.
    monkeypatch.setattr(
        _Picky,
        "tag_images",
        lambda self, image_paths, **_kwargs: (
            dict.fromkeys(image_paths) if answers_none else 1 / 0
        ),
    )
    with pytest.raises(RuntimeError if answers_none else ZeroDivisionError):
        workflow.tag_images(["/tmp/a.png", "/tmp/c.png"])


@pytest.mark.parametrize("answers_none", [False, True])
def test_a_stop_does_not_blame_the_plugin_for_the_pictures_it_never_saw(
    monkeypatch, answers_none
):
    """Wrong if two bad pictures and a stop before the third read as "failed on
    all": tagging then pauses for ten minutes, and the two are not set aside."""
    stop = threading.Event()

    class _Stopped(_StubTagger):
        def tag_images(self, image_paths, parameters, **_kwargs):
            if answers_none:
                stop.set()
                return {"/tmp/a.png": None, "/tmp/b.png": None}
            if image_paths == ["/tmp/b.png"]:
                stop.set()
            raise ValueError("cannot take it")

    failed: set = set()
    tags = _workflow(monkeypatch, _Stopped()).tag_images(
        ["/tmp/a.png", "/tmp/b.png", "/tmp/c.png"],
        stop_event=stop,
        out_failed_paths=failed,
    )
    assert tags == {}
    assert failed == {"/tmp/a.png", "/tmp/b.png"}


def test_a_plugin_that_finds_the_gpu_full_is_not_asked_picture_by_picture(
    monkeypatch,
):
    """Wrong if the error is swallowed: the task runner waits and tries again
    on a full GPU, and the pictures are not at fault."""
    calls = []

    class _NoRoom(_StubTagger):
        def tag_images(self, image_paths, parameters, **_kwargs):
            calls.append(image_paths)
            raise RuntimeError("CUDA out of memory")

    with pytest.raises(RuntimeError, match="out of memory"):
        _workflow(monkeypatch, _NoRoom()).tag_images(["/tmp/a.png", "/tmp/b.png"])
    assert calls == [["/tmp/a.png", "/tmp/b.png"]]


def test_a_missing_tagger_plugin_fails_rather_than_finding_no_tags(monkeypatch):
    """Wrong if a plugin that is gone reads as "no tags": the finder never
    pauses on it, and hands the same pictures out on every planner sweep."""
    workflow = _workflow(monkeypatch, _StubTagger(), active="removed_tagger")
    with pytest.raises(RuntimeError, match="removed_tagger"):
        workflow.tag_images(["/tmp/a.png"])


class _ThreadThatRunsAtOnce:
    def __init__(self, target, **_kwargs):
        self._target = target

    def start(self):
        self._target()


@pytest.mark.parametrize("download_fails", [False, True])
def test_a_finished_tagger_download_resumes_its_tagging(monkeypatch, download_fails):
    """Wrong if a download that brings a paused tagger's files leaves its
    tagging waiting out the rest of the pause, or if a failed one ends it."""

    class _Plugin:
        def needs_download(self):
            return True

        def download(self):
            if download_fails:
                raise OSError("the network is down")

    resumed = []
    server = SimpleNamespace(
        auth=SimpleNamespace(ensure_secure_when_required=lambda _request: None),
        vault=SimpleNamespace(resume_tagging=resumed.append),
    )
    monkeypatch.setattr(
        taggers_routes,
        "get_tagger_plugin_manager",
        lambda: SimpleNamespace(get_plugin=lambda _name: _Plugin()),
    )
    monkeypatch.setattr(
        taggers_routes, "threading", SimpleNamespace(Thread=_ThreadThatRunsAtOnce)
    )
    app = FastAPI()
    # Under the server's prefix: the test client adds it to every path.
    app.include_router(taggers_routes.create_router(server), prefix="/api/v1")

    response = TestClient(app).post("/taggers/wd14/download")

    assert response.json() == {"status": "started"}
    assert resumed == ([] if download_fails else ["wd14"])


def test_undesired_tags_are_dropped_from_a_plugins_tags_not_its_scores(monkeypatch):
    """The setting removes a tag from what is applied (#4269). The score stays:
    it is the model's own call, and the prediction row is resolved REJECTED
    against the applied tags."""
    workflow = _workflow(monkeypatch, _StubTagger(), undesired={"watermark"})
    scores = {}

    tags = workflow.tag_images(["/tmp/a.png"], out_raw_scores=scores)

    assert tags["/tmp/a.png"] == ["sunset", "unscored"]
    assert scores["/tmp/a.png"] == {"watermark": 0.8, "sunset": 0.25}


def test_undesired_tags_match_wd14s_output_and_the_quality_crops(monkeypatch):
    """WD14 and the crop pass go through their own code paths; the setting
    applies to both, and ``male focus`` matches a raw ``male_focus``."""
    engine = SimpleNamespace(
        device="cpu",
        lifecycle=SimpleNamespace(ensure_tagging_ready=lambda *_args: True),
        wd14_service=SimpleNamespace(
            tag_images=lambda paths, **_kwargs: {
                path: ["male_focus", "1girl", "solo"] for path in paths
            }
        ),
        pixlstash_tagger_service=SimpleNamespace(
            is_loaded=lambda: True,
            tag_quality_crop_items=lambda items, **_kwargs: {
                key: ["blurry", "blocky"] for key, _image in items
            },
        ),
    )
    workflow = TaggingWorkflow(
        engine=engine,
        use_wd14=True,
        use_pixlstash_tagger=False,
        tagger_settings={"active_tag_plugin": "wd14"},
        undesired_tags=frozenset({"male focus", "blurry"}),
    )

    assert workflow.tag_images(["/tmp/a.png"]) == {"/tmp/a.png": ["1girl", "solo"]}
    assert workflow.tag_quality_crops([("face", None)]) == {"face": ["blocky"]}


def test_an_undesired_tag_typed_with_a_double_space_still_matches():
    """Wrong if ``male  focus`` is saved and shown but blocks nothing: the
    saved form and the compared form must be the same."""
    saved = normalize_undesired_tags(["male  focus", " Solo_ "])
    engine = SimpleNamespace(
        device="cpu",
        lifecycle=SimpleNamespace(ensure_tagging_ready=lambda *_args: True),
        wd14_service=SimpleNamespace(
            tag_images=lambda paths, **_kwargs: {
                path: ["male_focus", "solo", "1girl"] for path in paths
            }
        ),
        pixlstash_tagger_service=None,
    )
    workflow = TaggingWorkflow(
        engine=engine,
        use_wd14=True,
        use_pixlstash_tagger=False,
        tagger_settings={"active_tag_plugin": "wd14"},
        undesired_tags=frozenset(saved),
    )

    assert saved == ["male focus", "solo"]
    assert workflow.tag_images(["/tmp/a.png"]) == {"/tmp/a.png": ["1girl"]}


def test_wd14_no_longer_drops_tags_of_its_own(tmp_path):
    """WD14 used to drop a built-in list (``male_focus``, ``solo``, ``meme``)
    before anything else saw its output (#4269). It now returns every tag over
    its threshold, and the user's setting decides."""
    service = WD14Service("cpu", str(tmp_path), lambda: 1)
    service._general_tags = ["male_focus", "solo", "meme", "1girl"]
    service._input_name = "input"
    service._ort_sess = SimpleNamespace(
        run=lambda _outputs, _feeds: [np.array([[0.0] * 4 + [0.99, 0.98, 0.97, 0.1]])]
    )

    result = service._run_batch([("/tmp/a.png", np.zeros((448, 448, 3)))])

    assert result == {"/tmp/a.png": ["male_focus", "solo", "meme"]}


def test_plugin_predictions_are_stamped_with_the_plugin_and_version(monkeypatch):
    workflow = _workflow(monkeypatch, _StubTagger("2026-01"))
    assert workflow.active_model_version() == "stub_tagger@2026-01"


def test_a_plugin_that_declares_no_version_is_stamped_unknown(monkeypatch):
    """The default from the ABC. Such rows never go stale - documented, not silent."""
    workflow = _workflow(monkeypatch, _StubTagger(""))
    assert workflow.active_model_version() == "stub_tagger@unknown"


def test_a_plugin_whose_version_raises_does_not_break_tagging(monkeypatch):
    plugin = _StubTagger()
    monkeypatch.setattr(plugin, "model_version", lambda: 1 / 0, raising=False)
    workflow = _workflow(monkeypatch, plugin)
    assert workflow.active_model_version() == "stub_tagger@unknown"


def test_a_plugin_that_exits_fails_like_one_that_raises(monkeypatch):
    """Wrong if the workflow answers "no tags": the pictures keep their pending
    mark and are handed out again on every planner sweep. The task runner fails
    the task on a SystemExit as on any error, and tagging then pauses."""

    def _exit(*_args, **_kwargs):
        raise SystemExit(3)

    plugin = _StubTagger()
    monkeypatch.setattr(plugin, "tag_images", _exit, raising=False)
    monkeypatch.setattr(plugin, "model_version", _exit, raising=False)
    workflow = _workflow(monkeypatch, plugin)

    with pytest.raises(SystemExit):
        workflow.tag_images(["/tmp/a.png"])
    assert workflow.active_model_version() == "stub_tagger@unknown"


def test_the_built_in_tagger_keeps_its_bare_version(monkeypatch):
    """Unqualified on purpose: it is what feeds_anomaly_score() lets through, and
    changing it would orphan every prediction row already in a vault."""
    workflow = _workflow(
        monkeypatch, _StubTagger(), active="pixlstash_tagger", tagger_version=43
    )
    assert workflow.active_model_version() == "v43"
    assert feeds_anomaly_score(workflow.active_model_version())


class _WholePictureBoxProcessor:
    """A Florence-2 processor stand-in: it records the size of each image it
    is fed, reads no text, and detects one box over the whole picture at the
    size it is told."""

    tokenizer = SimpleNamespace(pad_token_id=0)

    def __init__(self):
        self.fed = []

    def __call__(self, text, images, **_kwargs):
        self.fed.extend(image.size for image in images)
        return {"input_ids": None, "pixel_values": None}

    def batch_decode(self, generated, **_kwargs):
        return [""] * len(generated)

    def post_process_generation(self, _text, task, image_size):
        return {task: {"bboxes": [[0, 0, *image_size]], "labels": ["page"]}}


def test_florence_detection_boxes_land_on_the_upright_picture(tmp_path):
    """Detection reads a photo stored on its side upright, and measures its
    boxes in the upright picture's pixels, as face boxes are."""
    path = str(tmp_path / "sideways.jpg")
    exif = Image.Exif()
    exif[0x0112] = 6  # stored landscape, shown portrait
    Image.new("RGB", (2560, 1920), "white").save(path, quality=90, exif=exif)
    florence = florence2.Florence2Service(device="cpu")
    florence._processor = processor = _WholePictureBoxProcessor()
    florence._model = SimpleNamespace(generate=lambda **_kwargs: [0])

    boxes = florence.detect_objects([path])

    assert (processor.fed, boxes) == (
        [(768, 1024)],
        {path: [("page", [0, 0, 1920, 2560], None)]},
    )


@pytest.fixture
def sideways_photo(tmp_path):
    """A photo stored 40x20 with EXIF orientation 6, so it is shown 20x40."""
    path = str(tmp_path / "sideways.jpg")
    exif = Image.Exif()
    exif[0x0112] = 6  # stored landscape, shown portrait
    Image.new("RGB", (40, 20), "black").save(path, quality=90, exif=exif)
    return path


def test_a_picture_tagged_outside_the_preload_is_turned_upright(sideways_photo):
    """A picture the tag preload did not hold is loaded by the built-in
    tagger's own fallback or the WD14 dataset; both turn a photo stored on its
    side upright, as the preload does."""
    path = sideways_photo
    seen = []

    def tag_items(items, **_kwargs):
        seen.extend(image.size for _key, image in items)
        return {}

    workflow = TaggingWorkflow(
        engine=SimpleNamespace(
            pixlstash_tagger_service=SimpleNamespace(
                is_loaded=lambda: True, tag_items=tag_items, _image_size_full=448
            )
        ),
        use_wd14=False,
        use_pixlstash_tagger=True,
    )

    workflow._tag_images_custom([path])
    prepped, _path = ImageLoadingDatasetPrepper([path])[0]

    assert seen == [(20, 40)]
    # A portrait picture is padded to a square at its sides, not above and below.
    white = prepped == 255
    assert white.all(axis=(0, 2)).any() and not white.all(axis=(1, 2)).any()


def test_tag_scores_and_the_tagger_plugin_turn_a_picture_upright(sideways_photo):
    """The tag score pass and the built-in tagger plugin load a picture the
    preload did not hold themselves; both turn a photo stored on its side
    upright, as the preload does."""
    seen = []

    def record(items, **_kwargs):
        seen.extend(image.size for _key, image in items)
        return {}

    service = SimpleNamespace(
        is_loaded=lambda: True,
        score_items=record,
        tag_and_score_items=lambda items, **_kwargs: (record(items), {}),
        _image_size_full=448,
    )
    workflow = TaggingWorkflow(
        engine=SimpleNamespace(
            pixlstash_tagger_service=service,
            wd14_service=None,
            lifecycle=SimpleNamespace(ensure_tagging_ready=lambda *_args: True),
        ),
        use_wd14=False,
        use_pixlstash_tagger=True,
    )
    plugin = PixlStashTaggerPlugin()
    plugin.bind_service(service)

    workflow.score_images_custom([sideways_photo])
    plugin.tag_images([sideways_photo], {})

    assert seen == [(20, 40), (20, 40)]


def test_the_captioners_decode_a_large_jpeg_at_a_reduced_scale(tmp_path, monkeypatch):
    """Florence-2 and JoyCaption shrink a picture to 512 or 640 pixels before
    the model reads it, so a large JPEG is decoded at a reduced scale rather
    than at full size first."""
    path = str(tmp_path / "large.jpg")
    Image.new("RGB", (2560, 1920), "white").save(path, quality=90)
    decoded = []
    for module in (florence2, joycaption):

        def resize(image, max_dim, _resize=module._resize_to_max_dim):
            decoded.append(image.size)
            return _resize(image, max_dim)

        monkeypatch.setattr(module, "_resize_to_max_dim", resize)
    florence = florence2.Florence2Service(device="cpu")
    florence._model = object()
    florence._infer_single = lambda image: "caption"
    describer = joycaption.JoyCaptionPlugin()
    describer._service = SimpleNamespace(
        generate_caption=lambda image, *_args: "caption",
        generate_captions_batch=lambda images, *_args: ["tag"] * len(images),
    )

    # With no processor the batch falls back to one picture at a time, so a
    # set: a full-size decode on either path still shows.
    def sizes(call):
        decoded.clear()
        call()
        return set(decoded)

    assert [
        sizes(lambda: florence.generate_caption(path)),
        sizes(lambda: florence.generate_captions_batch([path])),
        sizes(lambda: describer.tag_images([path], {})),
        sizes(lambda: describer.generate_descriptions([path], {})),
    ] == [{(1280, 960)}] * 4


def test_florence_reads_and_detects_in_a_large_jpeg_decoded_at_a_reduced_scale(
    tmp_path, monkeypatch
):
    """Text reading and object detection decode a large JPEG at a reduced
    scale too, and a detection box still comes back in the picture's own size,
    upright, also when the reduced decode is square or the picture is a TIFF,
    which opens turned."""
    upright = str(tmp_path / "upright.jpg")
    turned = str(tmp_path / "turned.jpg")
    Image.new("RGB", (2560, 2048), "white").save(upright, quality=90)
    exif = Image.Exif()
    exif[ORIENTATION_TAG] = 6
    Image.new("RGB", (2560, 2048), "white").save(turned, quality=90, exif=exif)
    decoded = []

    def resize(image, max_dim, _resize=florence2._resize_to_max_dim):
        decoded.append(image.size)
        return _resize(image, max_dim)

    class Processor:
        tokenizer = SimpleNamespace(pad_token_id=0)

        def __call__(self, text, images, **_kwargs):
            return {"input_ids": None, "pixel_values": None}

        def batch_decode(self, generated, **_kwargs):
            return [""] * len(generated)

        def post_process_generation(self, _text, task, image_size):
            if task == "<OCR_WITH_REGION>":
                return {}
            return {task: {"bboxes": [[0, 0, *image_size]], "labels": ["page"]}}

    monkeypatch.setattr(florence2, "_resize_to_max_dim", resize)
    florence = florence2.Florence2Service(device="cpu")
    florence._processor = Processor()
    florence._model = SimpleNamespace(generate=lambda **_kwargs: [0, 0])

    florence.read_text([upright])
    boxes = florence.detect_objects([upright, turned])

    assert decoded == [(1280, 1024), (1280, 1024), (1024, 1280)]
    assert boxes == {
        upright: [("page", [0, 0, 2560, 2048], None)],
        turned: [("page", [0, 0, 2048, 2560], None)],
    }

    # 72 x 65 decodes at 1/8 as 9 x 9, which a quarter turn leaves 9 x 9.
    square = str(tmp_path / "square.jpg")
    tiff = str(tmp_path / "turned.tif")
    Image.new("RGB", (72, 65), "white").save(square, quality=90, exif=exif)
    Image.new("RGB", (72, 65), "white").save(tiff, exif=exif)
    decoded.clear()
    boxes = florence.detect_objects([square, tiff], max_dim=8)

    assert decoded[0] == (9, 9)
    assert boxes == {
        square: [("page", [0, 0, 65, 72], None)],
        tiff: [("page", [0, 0, 65, 72], None)],
    }


def test_florence_loads_a_caption_batch_side_by_side(tmp_path, monkeypatch):
    """Florence-2 loads a caption batch's pictures on a small pool, so the
    worker waits for the slowest picture rather than for all of them in turn.
    Two pictures meet at the barrier only if they are loaded at once."""
    paths = [str(tmp_path / name) for name in ("a.jpg", "b.jpg")]
    for path in paths:
        Image.new("RGB", (64, 48), "white").save(path)
    together = threading.Barrier(2, timeout=5)
    met = []

    def resize(image, max_dim, _resize=florence2._resize_to_max_dim):
        if len(met) < 2:
            together.wait()
            met.append(image.size)
        return _resize(image, max_dim)

    monkeypatch.setattr(florence2, "_resize_to_max_dim", resize)
    florence = florence2.Florence2Service(device="cpu")
    florence._model = object()
    florence._infer_single = lambda image: "caption"

    florence.generate_captions_batch(paths)

    assert met == [(64, 48), (64, 48)]
