"""Tests for TaggerPluginManager and first-party plugin schemas."""

import threading
from types import SimpleNamespace

import pytest
from PIL import Image

from pixlstash.db_models.tag_prediction import feeds_anomaly_score
from pixlstash.image_loading_dataset_prepper import ImageLoadingDatasetPrepper
from pixlstash.inference.workflows.tagging import TaggingWorkflow
from pixlstash.tagger_plugins import florence2, joycaption
from pixlstash.tagger_plugins.base import TaggerPlugin, TagResult
from pixlstash.tagger_plugins.pixlstash_tagger import PixlStashTaggerPlugin
from pixlstash.tagger_plugins.registry import TaggerPluginManager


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


def _workflow(monkeypatch, plugin, active="stub_tagger", tagger_version=43):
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


def test_a_plugin_that_exits_costs_its_tags_not_the_run(monkeypatch):
    """A SystemExit let out of the workflow fails the whole TagTask."""

    def _exit(*_args, **_kwargs):
        raise SystemExit(3)

    plugin = _StubTagger()
    monkeypatch.setattr(plugin, "tag_images", _exit, raising=False)
    monkeypatch.setattr(plugin, "model_version", _exit, raising=False)
    workflow = _workflow(monkeypatch, plugin)

    assert workflow.tag_images(["/tmp/a.png"]) == {}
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
