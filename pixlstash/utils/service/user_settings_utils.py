"""User settings serialisation and patching utilities."""

import json
import math
import os
import re

from pixlstash.pixl_logging import get_logger
from pixlstash.services import comfyui_connections
from pixlstash.stacking import load_stack_cover_order, normalize_stack_cover_order
from pixlstash.training_plugins.ai_toolkit import install as ai_toolkit_install

from pixlstash.utils.system_utils import (  # noqa: F401
    default_max_vram_gb,
    max_vram_budget_gb,
)

logger = get_logger(__name__)

LAST_SEEN_VERSION_MAX_LENGTH = 64
WHATS_CHANGED_KEYS = frozenset({"done", "checklist", "card"})
WHATS_CHANGED_MAX_DONE = 16
# Only the owner writes the undesired tags; the caps keep a bad client from
# storing a list every tagging run then has to compare against.
UNDESIRED_TAGS_MAX = 500
UNDESIRED_TAG_MAX_LENGTH = 100
WHATS_CHANGED_STEP_RE = re.compile(r"[a-z0-9_-]{1,32}")


def validate_ai_toolkit_settings(repo_path: str | None, python: str | None) -> None:
    """Check the ai-toolkit paths a PUT or a check is about to use.

    ``python`` becomes argv[0] of the trainer process and ``repo_path`` is its
    working directory, so both must name real things on this host, and the
    Python must belong to the checkout: inside its ``.venv`` or ``venv``, or the
    one :func:`ai_toolkit_install.find_python` picks for it. A ``None`` value is
    not checked (it clears that setting). Both callers, ``PUT
    /training/ai-toolkit/config`` and ``/check``, pass the pair together, so a
    Python is checked against the checkout beside it and never accepted alone.

    Args:
        repo_path: The ai-toolkit checkout directory, or ``None``.
        python: The interpreter that runs the trainer, or ``None``.

    Raises:
        ValueError: With a message naming the problem, if either path is not an
            absolute path to the expected kind of file or directory, or the
            Python is not the checkout's.
    """
    if repo_path:
        if not os.path.isabs(repo_path):
            raise ValueError("ai_toolkit_repo_path must be an absolute path.")
        if not os.path.isdir(repo_path):
            raise ValueError("ai_toolkit_repo_path must be an existing directory.")
        if not ai_toolkit_install.is_checkout(repo_path):
            raise ValueError(
                "ai_toolkit_repo_path has no run.py and toolkit folder; point it at "
                "the ai-toolkit checkout."
            )
    if python:
        if not os.path.isabs(python):
            raise ValueError("ai_toolkit_python must be an absolute path.")
        if not (os.path.isfile(python) and os.access(python, os.X_OK)):
            raise ValueError("ai_toolkit_python must be an existing executable file.")
        if not repo_path:
            raise ValueError("ai_toolkit_python needs the checkout it runs in.")
        # normpath, not realpath: a venv's python is a link out of the checkout.
        chosen = os.path.normcase(os.path.normpath(python))
        found = ai_toolkit_install.find_python(repo_path)
        in_venv = any(
            chosen.startswith(
                os.path.normcase(os.path.normpath(os.path.join(repo_path, env)))
                + os.sep
            )
            for env in (".venv", "venv")
        )
        if not in_venv and chosen != os.path.normcase(os.path.normpath(found or "")):
            raise ValueError(
                "ai_toolkit_python must be the checkout's own Python: one in its "
                ".venv or venv, or the python3 on the PATH when it has neither."
            )


# The ai-toolkit keys a PATCH to /users/me/config may not write. The checkout and
# its Python are stored only by PUT /training/ai-toolkit/config, where the host
# locality rule is declared on the route; the commit is read from the checkout
# when a job starts.
AI_TOOLKIT_CONFIG_KEYS = (
    "ai_toolkit_repo_path",
    "ai_toolkit_python",
    "ai_toolkit_commit",
)


# Bounds (in pixels) for the draggable, non-docked sidebar width.
SIDEBAR_WIDTH_MIN = 220
SIDEBAR_WIDTH_MAX = 300


def _thumbnail_size(value):
    """Parse a raw thumbnail size value into an int, or return None."""
    if value is None:
        return None
    if isinstance(value, str):
        if value.lower() == "default":
            return None
        if value.isascii() and value.isdigit():
            return int(value)
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return None


def serialize_user_config(user) -> dict:
    """Serialise a User ORM object (or None) into a JSON-safe config dict."""
    from pixlstash.db_models import (
        User,
        DEFAULT_SMART_SCORE_PENALIZED_TAGS,
        DEFAULT_SMART_SCORE_PENALIZED_TAG_WEIGHT,
    )
    from pixlstash.utils.quality.smart_score_utils import smart_score_penalised_tags
    from pixlstash.utils.service.caption_utils import (
        normalize_hidden_tags,
        stored_undesired_tags,
    )

    default_user = User()
    source = user or default_user

    allowed_fields = {
        "description",
        "sort",
        "descending",
        "columns",
        "sidebar_thumbnail_size",
        "sidebar_width",
        "thumbnail_mode",
        "thumbnail_size_level",
        "show_stars",
        "show_face_bboxes",
        "show_hand_bboxes",
        "show_format",
        "show_resolution",
        "show_problem_icon",
        "show_set_tabs",
        "compact_mode",
        "sidebar_docked",
        "sidebar_pinned",
        "hide_purge_snapshot_warning",
        "date_format",
        "theme_mode",
        "comfyui_url",
        "ai_toolkit_repo_path",
        "ai_toolkit_python",
        "ai_toolkit_commit",
        "training_presets_auto_check",
        "public_url",
        "similarity_character",
        "stack_strictness",
        "apply_tag_filter",
        "keep_models_in_memory",
        "max_vram_gb",
        "check_for_updates",
        "telemetry_send_install_id",
        "telemetry_send_feature_usage",
        "telemetry_send_error_reports",
        "telemetry_send_hardware_profile",
        "telemetry_consent_prompted",
        "show_keyboard_hint",
        "grid_open_gesture",
        "viewer_wheel_action",
        "embed_watermark",
        "keep_workflow_on_export",
        "last_seen_version",
        "guide_welcome_seen",
    }

    # ``getattr(..., None)`` (not bare ``getattr``) so a source object that
    # predates a newly-added setting simply falls back to the default rather
    # than raising - keeps serialisation resilient to schema growth.
    config = {
        # Fall back to the default when the source lacks the attribute or it is
        # None. A source missing a newly-added field (e.g. a fake user in tests
        # or an ORM row read before its column migration ran) must not raise.
        key: (
            getattr(source, key, None)
            if getattr(source, key, None) is not None
            else getattr(default_user, key)
        )
        for key in allowed_fields
    }
    # Tri-state: serialise as-is, including None (undecided)
    for key in ("check_for_updates", "training_presets_auto_check"):
        config[key] = getattr(source, key, None)

    config["expand_all_stacks"] = (
        getattr(source, "show_stacks")
        if getattr(source, "show_stacks") is not None
        else getattr(default_user, "show_stacks")
    )

    allowed_sidebar_sizes = tuple(range(24, 65, 8))
    sidebar_size = _thumbnail_size(config.get("sidebar_thumbnail_size"))
    if sidebar_size is None:
        sidebar_size = default_user.sidebar_thumbnail_size
    if sidebar_size not in allowed_sidebar_sizes:
        sidebar_size = min(allowed_sidebar_sizes, key=lambda v: abs(v - sidebar_size))
    config["sidebar_thumbnail_size"] = sidebar_size

    sidebar_width = _thumbnail_size(config.get("sidebar_width"))
    if sidebar_width is None:
        sidebar_width = default_user.sidebar_width
    sidebar_width = max(SIDEBAR_WIDTH_MIN, min(SIDEBAR_WIDTH_MAX, sidebar_width))
    config["sidebar_width"] = sidebar_width

    config["smart_score_penalised_tags"] = smart_score_penalised_tags(
        getattr(source, "smart_score_penalised_tags", None),
        DEFAULT_SMART_SCORE_PENALIZED_TAGS,
        default_weight=DEFAULT_SMART_SCORE_PENALIZED_TAG_WEIGHT,
    )
    config["hidden_tags"] = normalize_hidden_tags(getattr(source, "hidden_tags", None))
    config["undesired_tags"] = stored_undesired_tags(
        getattr(source, "undesired_tags", None)
    )
    config["sort_order"] = config["sort"]
    if config.get("max_vram_gb") is None:
        config["max_vram_gb"] = default_max_vram_gb()

    # Include tagger_settings, filling in defaults for any missing entries.
    config["tagger_settings"] = _load_tagger_settings(source)
    config["whats_changed"] = _load_whats_changed(source)
    config["stack_cover_order"] = load_stack_cover_order(
        getattr(source, "stack_cover_order", None)
    )

    return config


def _load_tagger_settings(user) -> dict:
    """Return the user's tagger_settings dict, filling defaults for missing entries."""
    from pixlstash.tagger_plugins.registry import get_tagger_plugin_manager

    manager = get_tagger_plugin_manager()
    raw = getattr(user, "tagger_settings", None)
    if raw:
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            parsed = {}
    else:
        parsed = {}
    return manager.fill_defaults(parsed)


def _load_whats_changed(user) -> dict | None:
    """Return the stored What's changed progress as a dict, or None when unset."""
    raw = getattr(user, "whats_changed", None)
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        logger.warning(
            "Stored whats_changed is not JSON (%s); reading it as unset. value=%r",
            exc,
            raw,
        )
        return None
    if not isinstance(parsed, dict):
        logger.warning(
            "Stored whats_changed is not a JSON object; reading it as unset. value=%r",
            raw,
        )
        return None
    return parsed


def _normalize_short_text(value, key: str) -> str | None:
    """Validate a short text patch (last_seen_version, guide_welcome_seen).

    Blank, null or whitespace clears it.
    """
    if value in ("", None, "null"):
        return None
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    text = value.strip()
    if len(text) > LAST_SEEN_VERSION_MAX_LENGTH:
        raise ValueError(
            f"{key} must be at most {LAST_SEEN_VERSION_MAX_LENGTH} characters"
        )
    return text or None


def _normalize_whats_changed(value) -> str | None:
    """Validate a whats_changed patch and return the JSON to store, or None to clear."""
    if value in (None, "null"):
        return None
    if not isinstance(value, dict):
        raise ValueError("whats_changed must be a JSON object")
    unknown = set(value) - WHATS_CHANGED_KEYS
    if unknown:
        raise ValueError(f"whats_changed has unknown keys: {sorted(unknown)}")
    normalized = {}
    if "done" in value:
        done = value["done"]
        if not isinstance(done, list) or len(done) > WHATS_CHANGED_MAX_DONE:
            raise ValueError(
                f"whats_changed.done must be a list of at most {WHATS_CHANGED_MAX_DONE} step ids"
            )
        steps = []
        for step in done:
            if not isinstance(step, str) or not WHATS_CHANGED_STEP_RE.fullmatch(step):
                raise ValueError(
                    "whats_changed.done entries must be 1-32 characters of a-z, 0-9, _ or -"
                )
            if step not in steps:
                steps.append(step)
        normalized["done"] = steps
    for flag in ("checklist", "card"):
        if flag in value:
            if not isinstance(value[flag], bool):
                raise ValueError(f"whats_changed.{flag} must be true or false")
            normalized[flag] = value[flag]
    return json.dumps(normalized)


def apply_user_config_patch(user, patch_data) -> bool:
    """Apply a dict of config changes to a User ORM object in-place.

    Returns:
        True if any field was changed, False otherwise.

    Raises:
        ValueError: If an unknown key is provided or a value fails validation.
    """
    from pixlstash.db_models import DEFAULT_SMART_SCORE_PENALIZED_TAG_WEIGHT
    from pixlstash.utils.quality.smart_score_utils import smart_score_penalised_tags
    from pixlstash.utils.service.caption_utils import (
        normalize_hidden_tags,
        normalize_undesired_tags,
    )

    allowed_fields = {
        "description",
        "sort",
        "descending",
        "columns",
        "sidebar_thumbnail_size",
        "sidebar_width",
        "thumbnail_mode",
        "thumbnail_size_level",
        "show_stars",
        "show_face_bboxes",
        "show_hand_bboxes",
        "show_format",
        "show_resolution",
        "show_problem_icon",
        "show_set_tabs",
        "compact_mode",
        "sidebar_docked",
        "sidebar_pinned",
        "hide_purge_snapshot_warning",
        "expand_all_stacks",
        "show_stacks",
        "date_format",
        "theme_mode",
        "comfyui_url",
        "ai_toolkit_repo_path",
        "ai_toolkit_python",
        "ai_toolkit_commit",
        "training_presets_auto_check",
        "public_url",
        "similarity_character",
        "stack_strictness",
        "smart_score_penalised_tags",
        "hidden_tags",
        "apply_tag_filter",
        "undesired_tags",
        "keep_models_in_memory",
        "max_vram_gb",
        "check_for_updates",
        "telemetry_send_install_id",
        "telemetry_send_feature_usage",
        "telemetry_send_error_reports",
        "telemetry_send_hardware_profile",
        "telemetry_consent_prompted",
        "show_keyboard_hint",
        "grid_open_gesture",
        "viewer_wheel_action",
        "embed_watermark",
        "keep_workflow_on_export",
        "last_seen_version",
        "whats_changed",
        "guide_welcome_seen",
        "tagger_settings",
        "stack_cover_order",
    }

    # Every telemetry category is off unless explicitly turned on, so a blank or
    # missing value coerces to False rather than being left unset. Listed once
    # here so a category added later cannot be forgotten in the patch ladder.
    telemetry_fields = {
        "telemetry_send_install_id",
        "telemetry_send_feature_usage",
        "telemetry_send_error_reports",
        "telemetry_send_hardware_profile",
        "telemetry_consent_prompted",
    }

    allowed_date_formats = {
        "locale",
        "iso",
        "eu",
        "us",
        "british",
        "ymd-slash",
        "ymd-dot",
        "ymd-jp",
    }
    allowed_theme_modes = {"light", "dark"}
    allowed_thumbnail_modes = {"square", "justified"}
    allowed_choices = {
        "grid_open_gesture": {"double", "single"},
        "viewer_wheel_action": {"zoom", "browse"},
    }

    updated = False
    for key, value in patch_data.items():
        if key not in allowed_fields:
            raise ValueError(f"Key '{key}' does not exist in config.")
        if key in {"expand_all_stacks", "show_stacks"}:
            new_value = bool(value)
            if user.show_stacks != new_value:
                user.show_stacks = new_value
                updated = True
            continue
        if key == "similarity_character":
            if value in ("", None, "null"):
                new_value = None
            elif isinstance(value, str) and value.isdigit():
                new_value = int(value)
            else:
                new_value = value
            if user.similarity_character != new_value:
                user.similarity_character = new_value
                updated = True
            continue
        if key == "comfyui_url":
            if value in ("", None, "null"):
                new_value = None
            else:
                new_value = str(value).strip()
            if user.comfyui_url != new_value:
                # The connection list follows (#2167); clearing it makes the
                # next connection current when one remains.
                comfyui_connections.set_url(user, new_value)
                updated = True
            continue
        if key in {
            "ai_toolkit_repo_path",
            "ai_toolkit_python",
            "ai_toolkit_commit",
        }:
            # Plain string path/commit settings: coerce empty/null to None and
            # trim whitespace, exactly like comfyui_url.
            if value in ("", None, "null"):
                new_value = None
            else:
                new_value = str(value).strip()
            if getattr(user, key) != new_value:
                setattr(user, key, new_value)
                updated = True
            continue
        if key == "public_url":
            if value in ("", None, "null"):
                new_value = None
            else:
                new_value = str(value).strip().rstrip("/")
            if user.public_url != new_value:
                user.public_url = new_value
                updated = True
            continue
        if key == "smart_score_penalised_tags":
            if value in ("", None):
                new_value = None
            else:
                d = smart_score_penalised_tags(
                    value,
                    None,
                    allow_empty=True,
                    default_weight=DEFAULT_SMART_SCORE_PENALIZED_TAG_WEIGHT,
                )
                if d is None:
                    raise ValueError(
                        "smart_score_penalised_tags must be a JSON list or object"
                    )
                new_value = json.dumps(d)
            if user.smart_score_penalised_tags != new_value:
                user.smart_score_penalised_tags = new_value
                updated = True
            continue
        if key == "hidden_tags":
            if value in ("", None, "null"):
                normalized = []
            else:
                normalized = normalize_hidden_tags(value)
                if normalized is None:
                    raise ValueError("hidden_tags must be a JSON list of strings")
            new_value = json.dumps(normalized)
            if user.hidden_tags != new_value:
                user.hidden_tags = new_value
                updated = True
            continue
        if key == "undesired_tags":
            if value in ("", None, "null"):
                normalized = []
            else:
                normalized = normalize_undesired_tags(value)
                if normalized is None:
                    raise ValueError("undesired_tags must be a JSON list of strings")
                if len(normalized) > UNDESIRED_TAGS_MAX:
                    raise ValueError(
                        f"undesired_tags holds at most {UNDESIRED_TAGS_MAX} tags"
                    )
                if any(len(tag) > UNDESIRED_TAG_MAX_LENGTH for tag in normalized):
                    raise ValueError(
                        "an undesired tag is at most "
                        f"{UNDESIRED_TAG_MAX_LENGTH} characters long"
                    )
            new_value = json.dumps(normalized)
            if user.undesired_tags != new_value:
                user.undesired_tags = new_value
                updated = True
            continue
        if key == "apply_tag_filter":
            if value in ("", None, "null"):
                new_value = False
            else:
                new_value = bool(value)
            if user.apply_tag_filter != new_value:
                user.apply_tag_filter = new_value
                updated = True
            continue
        if key == "keep_models_in_memory":
            if value in ("", None, "null"):
                new_value = True
            else:
                new_value = bool(value)
            if user.keep_models_in_memory != new_value:
                user.keep_models_in_memory = new_value
                updated = True
            continue
        if key == "max_vram_gb":
            if value in ("", None, "null"):
                new_value = None
            else:
                new_value = float(value)
                if new_value <= 0:
                    raise ValueError("max_vram_gb must be greater than 0")
                ceiling = max_vram_budget_gb()
                if new_value > ceiling:
                    raise ValueError(f"max_vram_gb must not exceed {ceiling} GB")
            if user.max_vram_gb != new_value:
                user.max_vram_gb = new_value
                updated = True
            continue
        if key in telemetry_fields or key == "keep_workflow_on_export":
            # Coerce like the other boolean toggles, so a client PATCHing the
            # string "false" cannot silently enable a telemetry category or
            # start exporting workflows.
            if value in ("", None, "null", "false", "False", "0", 0):
                new_value = False
            else:
                new_value = bool(value)
            if getattr(user, key, None) != new_value:
                setattr(user, key, new_value)
                updated = True
            continue
        if key in ("check_for_updates", "training_presets_auto_check"):
            if value in ("", "null"):
                new_value = None
            elif value is None:
                new_value = None
            else:
                new_value = bool(value)
            if getattr(user, key) != new_value:
                setattr(user, key, new_value)
                updated = True
            continue
        if key == "date_format":
            if value in ("", None, "null"):
                new_value = None
            else:
                new_value = str(value)
            if new_value is not None and new_value not in allowed_date_formats:
                raise ValueError("date_format is not a supported value")
            if user.date_format != new_value:
                user.date_format = new_value
                updated = True
            continue
        if key == "theme_mode":
            if value in ("", None, "null"):
                new_value = None
            else:
                new_value = str(value)
            if new_value is not None and new_value not in allowed_theme_modes:
                raise ValueError("theme_mode is not a supported value")
            if user.theme_mode != new_value:
                user.theme_mode = new_value
                updated = True
            continue
        if key == "stack_strictness":
            if value in ("", None, "null"):
                new_value = None
            else:
                new_value = float(value)
            if user.stack_strictness != new_value:
                user.stack_strictness = new_value
                updated = True
            continue
        if key == "columns":
            new_value = int(value)
            if user.columns != new_value:
                user.columns = new_value
                updated = True
            continue
        if key == "sidebar_thumbnail_size":
            new_value = _thumbnail_size(value)
            if new_value is None:
                continue
            allowed_sizes = tuple(range(32, 65, 8))
            if new_value not in allowed_sizes:
                new_value = min(allowed_sizes, key=lambda v: abs(v - new_value))
            if user.sidebar_thumbnail_size != new_value:
                user.sidebar_thumbnail_size = new_value
                updated = True
            continue
        if key == "sidebar_width":
            new_value = _thumbnail_size(value)
            if new_value is None:
                continue
            new_value = max(SIDEBAR_WIDTH_MIN, min(SIDEBAR_WIDTH_MAX, new_value))
            if user.sidebar_width != new_value:
                user.sidebar_width = new_value
                updated = True
            continue
        if key in allowed_choices:
            # A blank patch resets to NULL, which reads back as the default.
            new_value = None if value in ("", None, "null") else str(value)
            if new_value is not None and new_value not in allowed_choices[key]:
                raise ValueError(f"{key} must be one of {sorted(allowed_choices[key])}")
            if getattr(user, key, None) != new_value:
                setattr(user, key, new_value)
                updated = True
            continue
        if key == "thumbnail_mode":
            if value in ("", None, "null"):
                # A blank patch resets to the default rather than persisting an
                # empty grid shape.
                new_value = "square"
            else:
                new_value = str(value).strip().lower()
            if new_value not in allowed_thumbnail_modes:
                raise ValueError(
                    f"thumbnail_mode must be one of {sorted(allowed_thumbnail_modes)}"
                )
            if user.thumbnail_mode != new_value:
                user.thumbnail_mode = new_value
                updated = True
            continue
        if key == "thumbnail_size_level":
            if value in ("", None, "null"):
                # A blank patch resets to the default (Medium) rather than
                # persisting an empty size.
                new_value = 3
            else:
                new_value = int(value)
            # Clamp to the supported 0..6 range instead of rejecting, mirroring
            # how the sidebar sizes snap to their allowed set.
            new_value = max(0, min(6, new_value))
            if user.thumbnail_size_level != new_value:
                user.thumbnail_size_level = new_value
                updated = True
            continue
        if key == "sidebar_docked":
            # Boolean toggle: coerce like the other boolean settings so a client
            # PATCHing the string "false" does not persist as a truthy value.
            if value in ("", None, "null"):
                new_value = False
            else:
                new_value = bool(value)
            if user.sidebar_docked != new_value:
                user.sidebar_docked = new_value
                updated = True
            continue
        if key == "sidebar_pinned":
            # Boolean toggle; pinned-open is the default state, so coerce a
            # blank/None patch back to True rather than silently unpinning.
            if value in ("", None, "null"):
                new_value = True
            else:
                new_value = bool(value)
            if user.sidebar_pinned != new_value:
                user.sidebar_pinned = new_value
                updated = True
            continue
        if key == "hide_purge_snapshot_warning":
            # Boolean toggle: coerce like the other boolean settings so a client
            # PATCHing the string "false" does not persist as a truthy value.
            if value in ("", None, "null"):
                new_value = False
            else:
                new_value = bool(value)
            if user.hide_purge_snapshot_warning != new_value:
                user.hide_purge_snapshot_warning = new_value
                updated = True
            continue
        if key in ("last_seen_version", "guide_welcome_seen"):
            new_value = _normalize_short_text(value, key)
            if getattr(user, key) != new_value:
                setattr(user, key, new_value)
                updated = True
            continue
        if key == "whats_changed":
            new_value = _normalize_whats_changed(value)
            if user.whats_changed != new_value:
                user.whats_changed = new_value
                updated = True
            continue
        if key == "tagger_settings":
            updated |= _apply_tagger_settings_patch(user, value)
            continue
        if key == "stack_cover_order":
            if value in ("", None, "null"):
                new_value = None
            else:
                order = normalize_stack_cover_order(value)
                if order is None:
                    raise ValueError(
                        "stack_cover_order must list favourite, stars, "
                        "smart_score, resolution and newest or oldest, once each"
                    )
                new_value = json.dumps(order)
            if user.stack_cover_order != new_value:
                user.stack_cover_order = new_value
                updated = True
            continue
        current_value = getattr(user, key, None)
        if current_value != value:
            setattr(user, key, value)
            updated = True
    return updated


def _check_number_param(field: dict, value) -> None:
    """Raise a ValueError when a numeric plugin setting breaks its own schema.

    The limits are named in the unit the settings form shows (``scale``).
    """
    if field.get("type") not in ("number", "integer"):
        return
    if value is None and field.get("default") is None:
        return
    label = field.get("label") or field["name"]
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError(f"{label} must be a number")
    low, high = field.get("min"), field.get("max")
    if (low is None or value >= low) and (high is None or value <= high):
        return
    scale, unit = field.get("scale") or 1, field.get("unit") or ""
    if high is None:
        limits = f"at least {low * scale:g}{unit}"
    elif low is None:
        limits = f"at most {high * scale:g}{unit}"
    else:
        limits = f"between {low * scale:g}{unit} and {high * scale:g}{unit}"
    raise ValueError(f"{label} must be {limits}")


def _apply_tagger_settings_patch(user, patch_value) -> bool:
    """Deep-merge a ``tagger_settings`` patch into the user's stored settings.

    Merges at the plugin level: existing plugin entries are updated with the
    patch's values, unknown plugin names in the patch are rejected with
    :class:`ValueError`.

    Args:
        user: User ORM object.
        patch_value: Partial or full tagger_settings dict (or JSON string).

    Returns:
        True if the stored value changed, False otherwise.

    Raises:
        ValueError: If the patch references an unknown plugin, contains an
            invalid ``active_description_plugin`` value, or gives a numeric
            parameter a value outside its schema's limits.
    """
    from pixlstash.tagger_plugins.registry import get_tagger_plugin_manager

    if isinstance(patch_value, str):
        try:
            patch_value = json.loads(patch_value)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError(f"tagger_settings must be a JSON object: {exc}") from exc
    if not isinstance(patch_value, dict):
        raise ValueError("tagger_settings must be a JSON object")

    manager = get_tagger_plugin_manager()
    known_plugins = set(manager.plugin_names())

    # Load and fill current settings.
    current = _load_tagger_settings(user)

    # Validate and apply active_description_plugin.
    if "active_description_plugin" in patch_value:
        adp = patch_value["active_description_plugin"]
        if adp is not None and adp not in known_plugins:
            raise ValueError(f"active_description_plugin '{adp}' is not a known plugin")
        if adp is not None:
            plugin = manager.get_plugin(adp)
            if plugin is None or not plugin.supports_descriptions:
                raise ValueError(f"Plugin '{adp}' does not support descriptions")
        current["active_description_plugin"] = adp

    # Validate and apply active_tag_plugin.
    # Built-in tag engines "wd14" and "pixlstash_tagger" are always valid;
    # third-party plugin names must be registered and support tags.
    _BUILTIN_TAG_PLUGINS = {"wd14", "pixlstash_tagger"}
    if "active_tag_plugin" in patch_value:
        atp = patch_value["active_tag_plugin"]
        if atp is not None and atp not in _BUILTIN_TAG_PLUGINS:
            if atp not in known_plugins:
                raise ValueError(f"active_tag_plugin '{atp}' is not a known plugin")
            plugin = manager.get_plugin(atp)
            if plugin is None or not plugin.supports_tags:
                raise ValueError(f"Plugin '{atp}' does not support tags")
        current["active_tag_plugin"] = atp

    # Validate and deep-merge per-plugin entries.
    if "plugins" in patch_value:
        for plugin_name, plugin_patch in patch_value["plugins"].items():
            if plugin_name not in known_plugins:
                raise ValueError(f"Unknown plugin '{plugin_name}' in tagger_settings")
            if not isinstance(plugin_patch, dict):
                raise ValueError(
                    f"Plugin entry for '{plugin_name}' must be a JSON object"
                )
            current_plugin = current["plugins"].setdefault(plugin_name, {})
            # Merge top-level keys (enabled, params).
            if "enabled" in plugin_patch:
                current_plugin["enabled"] = bool(plugin_patch["enabled"])
            if "params" in plugin_patch:
                plugin_obj = manager.get_plugin(plugin_name)
                schema = {
                    f["name"]: f
                    for f in (plugin_obj.parameter_schema() if plugin_obj else [])
                }
                current_params = current_plugin.setdefault("params", {})
                for param_name, param_value in plugin_patch["params"].items():
                    if schema and param_name not in schema:
                        raise ValueError(
                            f"Unknown parameter '{param_name}' for plugin '{plugin_name}'"
                        )
                    if param_name in schema:
                        _check_number_param(schema[param_name], param_value)
                    current_params[param_name] = param_value

    new_json = json.dumps(current)
    if getattr(user, "tagger_settings", None) != new_json:
        user.tagger_settings = new_json
        return True
    return False
