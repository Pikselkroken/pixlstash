"""The skin-detail image plugin, and the picture context the plugin service gives opted-in plugins.

The plugin reads no database: these tests hand it the context dict a real picture produces, built from the
synthetic canonical face in ``test_skin_detail``. The service test swaps out the loading and saving steps, so
only the context hand-off is exercised.
"""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from pixlstash.image_plugins import base as base_mod
from pixlstash.image_plugins import service as plugin_service
from pixlstash.image_plugins.base import ImagePlugin
from pixlstash.skin_detail import geometry as G
from pixlstash.skin_detail.apply import new_layer
from tests.utils import synthetic_face_landmarks, synthetic_face_picture

PLUGIN_PATH = (
    Path(__file__).resolve().parent.parent
    / "pixlstash"
    / "image_plugins"
    / "built-in"
    / "skin_detail.py"
)


def _plugin_class():
    spec = importlib.util.spec_from_file_location("skin_detail_plugin", PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SkinDetailPlugin


def _face():
    lm = synthetic_face_landmarks()
    return lm, G.fit_face(lm.lm68, lm.lm106, None)


def _picture_image():
    _lm, fitted = _face()
    # RGB for PIL
    return Image.fromarray(synthetic_face_picture(fitted)[..., ::-1].copy())


def _mole_layer(fitted):
    u, v = G.map_point(fitted, (250, 200))
    layer = new_layer(
        "moles",
        moles=[dict(id="m1", u=float(u), v=float(v), d_mm=2.0)],
    )
    return {
        "layer_id": 1,
        "kind": "moles",
        "strength": 0.5,
        "layer": layer,
        "map_path": None,
    }


def _context(people):
    return {"picture_id": 7, "people": people}


def _person(name, sets, faces=None, unfitted=None):
    return {
        "name": name,
        "faces": faces if faces is not None else [_face()[0]],
        "unfitted": unfitted or [],
        "sets": sets,
    }


def test_the_plugin_declares_its_context_and_its_people_parameter():
    cls = _plugin_class()
    plugin = cls()
    assert issubclass(cls, ImagePlugin)
    assert plugin.name == "skin_detail"
    assert plugin.needs_picture_context is True
    schema = plugin.plugin_schema()
    assert [p["name"] for p in schema["parameters"]] == ["people"]
    assert schema["parameters"][0]["default"] == ""


def test_the_base_class_leaves_every_other_plugin_without_a_context():
    assert ImagePlugin.needs_picture_context is False


def test_the_plugin_refuses_a_call_with_no_context():
    plugin = _plugin_class()()
    with pytest.raises(ValueError, match="picture context"):
        plugin.run([_picture_image()], parameters={})


def test_a_picture_with_no_person_who_has_a_set_comes_back_as_it_went_in():
    plugin = _plugin_class()()
    image = _picture_image()
    errors = []
    out = plugin.run(
        [image],
        parameters={},
        error_callback=errors.append,
        picture_context=[_context({})],
    )
    assert out[0] is image
    assert errors == []
    # A person on the picture who has no set yet is listed, and still nothing is drawn or re-encoded.
    no_set = {"3": {"name": "Alder", "faces": [], "unfitted": [], "sets": []}}
    out = plugin.run(
        [image],
        parameters={},
        error_callback=errors.append,
        picture_context=[_context(no_set)],
    )
    assert out[0] is image
    assert errors == []


def test_the_default_draws_each_persons_first_set_and_changes_the_face():
    plugin = _plugin_class()()
    image = _picture_image()
    _lm, fitted = _face()
    people = {
        "3": _person(
            "Alder",
            [
                {
                    "set_id": 1,
                    "name": "Everyday",
                    "colour": 0,
                    "layers": [_mole_layer(fitted)],
                }
            ],
        ),
    }
    errors = []
    out = plugin.run(
        [image],
        parameters={},
        error_callback=errors.append,
        picture_context=[_context(people)],
    )
    assert errors == []
    before = np.asarray(image)
    after = np.asarray(out[0])
    assert after.shape == before.shape
    assert np.any(after != before)


def test_a_face_that_could_not_be_measured_is_reported_and_left_as_it_was():
    plugin = _plugin_class()()
    image = _picture_image()
    _lm, fitted = _face()
    people = {
        "3": _person(
            "Alder",
            [
                {
                    "set_id": 1,
                    "name": "Everyday",
                    "colour": 0,
                    "layers": [_mole_layer(fitted)],
                }
            ],
            faces=[],
            unfitted=["No face was found in its box on the picture."],
        )
    }
    errors = []
    plugin.run(
        [image],
        parameters={},
        error_callback=errors.append,
        picture_context=[_context(people)],
    )
    assert len(errors) == 1
    assert errors[0]["index"] == 0
    assert errors[0]["message"] == (
        "A face of Alder was left as it was: No face was found in its box on the picture."
    )


def test_a_set_the_person_does_not_have_fails_the_run_in_plain_words():
    plugin = _plugin_class()()
    people = {
        "3": _person(
            "Alder", [{"set_id": 1, "name": "Everyday", "colour": 0, "layers": []}]
        ),
    }
    params = {"people": json.dumps({"3": {"set_id": 99, "strengths": {}}})}
    with pytest.raises(ValueError, match="is not one of this person's sets"):
        plugin.run(
            [_picture_image()],
            parameters=params,
            picture_context=[_context(people)],
        )


def test_a_strength_outside_the_approved_range_fails_the_run():
    plugin = _plugin_class()()
    _lm, fitted = _face()
    layer = _mole_layer(fitted)
    people = {
        "3": _person(
            "Alder", [{"set_id": 1, "name": "Everyday", "colour": 0, "layers": [layer]}]
        ),
    }
    params = {"people": json.dumps({"3": {"set_id": 1, "strengths": {"1": 0.9}}})}
    with pytest.raises(ValueError, match="outside"):
        plugin.run(
            [_picture_image()],
            parameters=params,
            picture_context=[_context(people)],
        )


def test_people_that_are_not_json_are_refused():
    plugin = _plugin_class()()
    with pytest.raises(ValueError, match="not valid JSON"):
        plugin.run(
            [_picture_image()],
            parameters={"people": "{not json"},
            picture_context=[_context({})],
        )


def test_the_service_passes_a_context_only_to_a_plugin_that_asks_for_one(monkeypatch):
    calls = []

    class Plain(ImagePlugin):
        name = "plain"
        display_name = "Plain"

        def parameter_schema(self):
            return []

        def run(
            self,
            images,
            parameters=None,
            progress_callback=None,
            error_callback=None,
            captions=None,
        ):
            calls.append(("plain", sorted(parameters or {})))
            return list(images)

    class Contextual(Plain):
        name = "contextual"
        needs_picture_context = True

        def run(
            self,
            images,
            parameters=None,
            progress_callback=None,
            error_callback=None,
            captions=None,
            picture_context=None,
        ):
            calls.append(("contextual", picture_context))
            return list(images)

    image = _picture_image()
    loaded = [
        (
            SimpleNamespace(id=1, created_at=None, description=""),
            image,
            "PNG",
            "/nonexistent.png",
        )
    ]
    monkeypatch.setattr(
        plugin_service, "_load_input_images", lambda server, ids: loaded
    )
    monkeypatch.setattr(
        plugin_service,
        "_picture_contexts",
        lambda server, ids, images: [_context({}) for _ in images],
    )
    server = object()
    plugin_service.apply_plugin_to_pictures(server, Plain(), [1], {}, captions=[""])
    plugin_service.apply_plugin_to_pictures(
        server, Contextual(), [1], {}, captions=[""]
    )
    assert calls[0] == ("plain", [])
    name, got = calls[1]
    assert name == "contextual"
    assert got == [_context({})]


def test_the_plugin_base_default_is_not_changed_for_a_third_party_plugin():
    # A third-party plugin keeps its run(): it never sees the keyword and never has to declare it.
    assert "needs_picture_context" in base_mod.ImagePlugin.__dict__
    assert base_mod.ImagePlugin.needs_picture_context is False
