"""Tests for tagger_settings serialisation and patching in user_settings_utils."""

import json
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pixlstash.routes import taggers
from pixlstash.server import API_V1_PREFIX
from pixlstash.tagger_plugins.registry import get_tagger_plugin_manager
from pixlstash.utils.service.user_settings_utils import (
    serialize_user_config,
    apply_user_config_patch,
)


def _make_user(**kwargs):
    """Return a minimal fake User object with tagger_settings support."""
    user = types.SimpleNamespace(
        id=1,
        username="testuser",
        description=None,
        sort="date",
        descending=True,
        columns=4,
        sidebar_thumbnail_size=None,
        show_stars=True,
        show_face_bboxes=False,
        show_hand_bboxes=False,
        show_format=False,
        show_resolution=False,
        show_problem_icon=False,
        compact_mode=False,
        sidebar_docked=False,
        sidebar_pinned=True,
        hide_purge_snapshot_warning=False,
        sidebar_width=240,
        date_format="relative",
        theme_mode="dark",
        check_for_updates=True,
        hidden_tags=None,
        apply_tag_filter=False,
        smart_score_penalised_tags=None,
        keep_models_in_memory=True,
        max_vram_gb=None,
        tagger_settings=None,
        watermark_image=None,
        watermark_opacity=0.5,
        watermark_position="bottom_right",
        watermark_size_percent=10,
        export_caption_mode=None,
        embed_watermark=False,
        comfyui_url=None,
        public_url=None,
        stack_strictness=None,
        show_keyboard_hint=True,
        similarity_character=None,
        show_stacks=True,
    )
    for k, v in kwargs.items():
        setattr(user, k, v)
    return user


# ---------------------------------------------------------------------------
# serialize_user_config
# ---------------------------------------------------------------------------


def test_serialize_includes_tagger_settings_key():
    user = _make_user()
    config = serialize_user_config(user)
    assert "tagger_settings" in config


def test_serialize_tagger_settings_has_all_plugins():
    user = _make_user()
    config = serialize_user_config(user)
    ts = config["tagger_settings"]
    assert "plugins" in ts
    assert "active_description_plugin" in ts
    plugin_names = set(ts["plugins"].keys())
    assert {"wd14", "pixlstash_tagger", "florence2"}.issubset(plugin_names)


def test_serialize_fills_defaults_when_tagger_settings_null():
    user = _make_user(tagger_settings=None)
    config = serialize_user_config(user)
    ts = config["tagger_settings"]
    assert ts["active_description_plugin"] == "florence2"
    assert "wd14" in ts["plugins"]
    assert "enabled" in ts["plugins"]["wd14"]


def test_serialize_respects_stored_tagger_settings():
    stored = json.dumps(
        {
            "active_description_plugin": "florence2",
            "plugins": {
                "wd14": {"enabled": True, "params": {"threshold": 0.72}},
            },
        }
    )
    user = _make_user(tagger_settings=stored)
    config = serialize_user_config(user)
    ts = config["tagger_settings"]
    assert ts["plugins"]["wd14"]["enabled"] is True
    assert ts["plugins"]["wd14"]["params"]["threshold"] == 0.72


# ---------------------------------------------------------------------------
# apply_user_config_patch - tagger_settings
# ---------------------------------------------------------------------------


def test_patch_sets_plugin_enabled_flag():
    user = _make_user()
    patch = {"tagger_settings": {"plugins": {"wd14": {"enabled": True}}}}
    changed = apply_user_config_patch(user, patch)
    assert changed
    stored = json.loads(user.tagger_settings)
    assert stored["plugins"]["wd14"]["enabled"] is True


def test_patch_updates_plugin_param():
    user = _make_user()
    patch = {"tagger_settings": {"plugins": {"wd14": {"params": {"threshold": 0.42}}}}}
    apply_user_config_patch(user, patch)
    stored = json.loads(user.tagger_settings)
    assert stored["plugins"]["wd14"]["params"]["threshold"] == 0.42


def test_patch_sets_active_description_plugin():
    user = _make_user()
    patch = {"tagger_settings": {"active_description_plugin": "florence2"}}
    apply_user_config_patch(user, patch)
    stored = json.loads(user.tagger_settings)
    assert stored["active_description_plugin"] == "florence2"


def test_patch_sets_active_description_plugin_to_none():
    user = _make_user()
    patch = {"tagger_settings": {"active_description_plugin": None}}
    apply_user_config_patch(user, patch)
    stored = json.loads(user.tagger_settings)
    assert stored["active_description_plugin"] is None


def test_patch_returns_false_when_no_change():
    user = _make_user()
    # First patch to set a known state.
    apply_user_config_patch(
        user, {"tagger_settings": {"plugins": {"wd14": {"enabled": False}}}}
    )
    # Repeat the same patch - no change.
    changed = apply_user_config_patch(
        user, {"tagger_settings": {"plugins": {"wd14": {"enabled": False}}}}
    )
    assert not changed


def test_patch_rejects_unknown_plugin():
    user = _make_user()
    patch = {"tagger_settings": {"plugins": {"ghost_plugin": {"enabled": True}}}}
    with pytest.raises(ValueError, match="Unknown plugin"):
        apply_user_config_patch(user, patch)


def test_patch_rejects_unknown_param():
    user = _make_user()
    patch = {
        "tagger_settings": {"plugins": {"wd14": {"params": {"nonexistent_param": 99}}}}
    }
    with pytest.raises(ValueError, match="Unknown parameter"):
        apply_user_config_patch(user, patch)


def test_patch_rejects_unknown_active_description_plugin():
    user = _make_user()
    patch = {"tagger_settings": {"active_description_plugin": "ghost_plugin"}}
    with pytest.raises(ValueError):
        apply_user_config_patch(user, patch)


def test_patch_rejects_tag_only_plugin_as_active_description():
    user = _make_user()
    patch = {"tagger_settings": {"active_description_plugin": "wd14"}}
    with pytest.raises(ValueError):
        apply_user_config_patch(user, patch)


def test_patch_merges_without_overwriting_other_plugins():
    user = _make_user()
    # Enable pixlstash_tagger first.
    apply_user_config_patch(
        user,
        {"tagger_settings": {"plugins": {"pixlstash_tagger": {"enabled": True}}}},
    )
    # Now patch wd14 - pixlstash_tagger entry should be untouched.
    apply_user_config_patch(
        user, {"tagger_settings": {"plugins": {"wd14": {"enabled": True}}}}
    )
    stored = json.loads(user.tagger_settings)
    assert stored["plugins"]["pixlstash_tagger"]["enabled"] is True
    assert stored["plugins"]["wd14"]["enabled"] is True


def test_patch_accepts_json_string_as_tagger_settings():
    user = _make_user()
    patch_value = json.dumps({"plugins": {"wd14": {"enabled": True}}})
    apply_user_config_patch(user, {"tagger_settings": patch_value})
    stored = json.loads(user.tagger_settings)
    assert stored["plugins"]["wd14"]["enabled"] is True


def _list_taggers(user) -> dict:
    """Return what ``GET /taggers`` answers for *user*."""
    server = types.SimpleNamespace(
        auth=types.SimpleNamespace(
            ensure_secure_when_required=lambda request: None,
            get_user_for_request=lambda request: user,
        )
    )
    app = FastAPI()
    # Mounted where the server mounts it; the test client adds the prefix.
    app.include_router(taggers.create_router(server), prefix=API_V1_PREFIX)
    response = TestClient(app).get("/taggers")
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    ("saved", "shown", "other"),
    [
        ("nf4", "q4_k", "q8_0"),
        ("int8", "q8_0", "q4_k"),
        ("bf16", "q8_0", "q4_k"),
        ("fp16", "q8_0", "q4_k"),
    ],
)
def test_an_old_joycaption_precision_is_shown_as_its_option_and_stays_saved(
    saved, shown, other
):
    """2.1.1 saved precisions the dropdown no longer offers, so it was blank.

    The settings form sends every value back, and 2.1.1 loads a name it does not
    know at full 16-bit size, so only another choice may replace the saved name.
    """
    user = _make_user(
        tagger_settings=json.dumps(
            {"plugins": {"joycaption": {"params": {"precision": saved}}}}
        )
    )
    body = _list_taggers(user)

    params = body["settings"]["plugins"]["joycaption"]["params"]
    assert params["precision"] == shown
    plugin = next(p for p in body["plugins"] if p["name"] == "joycaption")
    field = next(f for f in plugin["parameter_schema"] if f["name"] == "precision")
    assert shown in [option["value"] for option in field["options"]]

    def save(params):
        apply_user_config_patch(
            user,
            {"tagger_settings": {"plugins": {"joycaption": {"params": params}}}},
        )
        stored = json.loads(user.tagger_settings)
        return stored["plugins"]["joycaption"]["params"]

    stored = save({**params, "temperature": 0.7})
    assert (stored["precision"], stored["temperature"]) == (saved, 0.7)
    assert save({**params, "precision": other})["precision"] == other


def test_a_plugin_whose_defaults_leave_out_a_setting_still_lists(monkeypatch):
    """A user's plugin may return fewer defaults than it has settings."""
    manager = get_tagger_plugin_manager()
    plugin = manager.get_plugin("joycaption")
    monkeypatch.setattr(plugin, "default_params", lambda: {})
    user = _make_user()
    settings = _list_taggers(user)["settings"]
    assert settings["plugins"]["joycaption"]["params"] == {}
